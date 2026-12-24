"""本地账号认证：注册（邮箱/手机号）、登录、签名会话 Cookie。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import logging
import os
import re
import secrets
import sqlite3
import string
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

LOGGER = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"^[\w.+-]+@[\w-]+(\.[\w-]+)+$")
PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
SESSION_COOKIE = "sgcc_session"
SESSION_MAX_AGE = 7 * 24 * 3600  # 7 天
CAPTCHA_TTL = 300  # 验证码 5 分钟有效
PBKDF2_ITERATIONS = 120_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account TEXT NOT NULL UNIQUE,
  account_type TEXT NOT NULL CHECK (account_type IN ('email','phone')),
  password_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  last_login_at TEXT
);
CREATE TABLE IF NOT EXISTS captchas (
  id TEXT PRIMARY KEY,
  code TEXT NOT NULL,
  expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS verification_codes (
  account TEXT PRIMARY KEY,
  code TEXT NOT NULL,
  expires_at REAL NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0
);
"""

CODE_TTL = 600  # 注册验证码 10 分钟有效
CODE_RESEND_INTERVAL = 60  # 重发间隔 60 秒
CODE_MAX_ATTEMPTS = 5


def _smtp_config() -> dict[str, Any]:
    return {
        "host": os.getenv("SGCC_SMTP_HOST", "").strip(),
        "port": int(os.getenv("SGCC_SMTP_PORT", "465") or 465),
        "user": os.getenv("SGCC_SMTP_USER", "").strip(),
        "password": os.getenv("SGCC_SMTP_PASSWORD", "").strip(),
        "from_addr": os.getenv("SGCC_SMTP_FROM", "").strip() or os.getenv("SGCC_SMTP_USER", "").strip(),
        "use_ssl": os.getenv("SGCC_SMTP_SSL", "true").strip().lower() not in {"0", "false", "no"},
    }


def send_email_code(to_addr: str, code: str) -> bool:
    """通过 SMTP 发送验证码；未配置 SMTP 时返回 False。"""
    cfg = _smtp_config()
    if not cfg["host"] or not cfg["user"]:
        return False
    import smtplib
    from email.message import EmailMessage

    message = EmailMessage()
    message["Subject"] = "能源工作台注册验证码"
    message["From"] = cfg["from_addr"]
    message["To"] = to_addr
    message.set_content(f"你的注册验证码是：{code}\n10 分钟内有效。若非本人操作请忽略此邮件。")
    try:
        if cfg["use_ssl"]:
            with smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=15) as smtp:
                smtp.login(cfg["user"], cfg["password"])
                smtp.send_message(message)
        else:
            with smtplib.SMTP(cfg["host"], cfg["port"], timeout=15) as smtp:
                smtp.starttls()
                smtp.login(cfg["user"], cfg["password"])
                smtp.send_message(message)
        return True
    except Exception:
        LOGGER.exception("send email code failed")
        return False


def send_sms_code(phone: str, code: str) -> bool:
    """短信发送通道：未配置短信网关时返回 False。

    预留 SGCC_SMS_WEBHOOK：配置后向该 URL POST JSON
    {"phone": ..., "code": ...}，便于接入任意短信服务。
    """
    webhook = os.getenv("SGCC_SMS_WEBHOOK", "").strip()
    if not webhook:
        return False
    try:
        import requests

        response = requests.post(webhook, json={"phone": phone, "code": code}, timeout=15)
        return response.ok
    except Exception:
        LOGGER.exception("send sms code failed")
        return False


def detect_account_type(account: str) -> str | None:
    account = account.strip()
    if EMAIL_RE.match(account):
        return "email"
    if PHONE_RE.match(account):
        return "phone"
    return None


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2${PBKDF2_ITERATIONS}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iterations, salt_b64, digest_b64 = stored.split("$")
        if scheme != "pbkdf2":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


class AuthStore:
    def __init__(self, path: Path, secret: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self.serializer = URLSafeTimedSerializer(secret, salt="sgcc-auth-session")

    def close(self) -> None:
        self.conn.close()

    # ---------- 用户 ----------
    def create_user(self, account: str, password: str) -> dict[str, Any]:
        account = account.strip()
        account_type = detect_account_type(account)
        if account_type is None:
            raise ValueError("请输入有效的邮箱地址或手机号")
        if len(password) < 8:
            raise ValueError("密码至少需要 8 位")
        exists = self.conn.execute("SELECT 1 FROM users WHERE account=?", (account,)).fetchone()
        if exists:
            raise ValueError("该账号已注册，请直接登录")
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        cursor = self.conn.execute(
            "INSERT INTO users(account,account_type,password_hash,created_at) VALUES (?,?,?,?)",
            (account, account_type, hash_password(password), now),
        )
        self.conn.commit()
        return {"id": cursor.lastrowid, "account": account, "account_type": account_type}

    def authenticate(self, account: str, password: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM users WHERE account=?", (account.strip(),)).fetchone()
        if not row or not verify_password(password, row["password_hash"]):
            return None
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        self.conn.execute("UPDATE users SET last_login_at=? WHERE id=?", (now, row["id"]))
        self.conn.commit()
        return {"id": row["id"], "account": row["account"], "account_type": row["account_type"]}

    def user_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    # ---------- 会话 ----------
    def issue_token(self, user: dict[str, Any]) -> str:
        return self.serializer.dumps({"uid": user["id"], "account": user["account"]})

    def verify_token(self, token: str) -> dict[str, Any] | None:
        try:
            data = self.serializer.loads(token, max_age=SESSION_MAX_AGE)
        except (BadSignature, SignatureExpired):
            return None
        row = self.conn.execute("SELECT id,account,account_type FROM users WHERE id=?", (data.get("uid"),)).fetchone()
        if not row:
            return None
        return {"id": row["id"], "account": row["account"], "account_type": row["account_type"]}

    # ---------- 图形验证码 ----------
    def create_captcha(self) -> tuple[str, str]:
        """返回 (captcha_id, svg_text)。"""
        self.conn.execute("DELETE FROM captchas WHERE expires_at<?", (time.time(),))
        code = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(4))
        captcha_id = secrets.token_urlsafe(16)
        self.conn.execute(
            "INSERT INTO captchas(id,code,expires_at) VALUES (?,?,?)",
            (captcha_id, code, time.time() + CAPTCHA_TTL),
        )
        self.conn.commit()
        return captcha_id, code

    def verify_captcha(self, captcha_id: str, code: str) -> bool:
        self.conn.execute("BEGIN IMMEDIATE")
        row = self.conn.execute("SELECT code,expires_at FROM captchas WHERE id=?", (captcha_id,)).fetchone()
        self.conn.execute("DELETE FROM captchas WHERE id=?", (captcha_id,))
        self.conn.commit()
        if not row or row["expires_at"] < time.time():
            return False
        return code.isascii() and hmac.compare_digest(row["code"].lower(), code.strip().lower())

    # ---------- 注册验证码 ----------
    def send_register_code(self, account: str) -> dict[str, Any]:
        """发送注册验证码。发送失败时使验证码失效。"""
        account = account.strip()
        account_type = detect_account_type(account)
        if account_type is None:
            raise ValueError("请输入有效的邮箱地址或手机号")
        exists = self.conn.execute("SELECT 1 FROM users WHERE account=?", (account,)).fetchone()
        if exists:
            raise ValueError("该账号已注册，请直接登录")
        recent = self.conn.execute("SELECT expires_at FROM verification_codes WHERE account=?", (account,)).fetchone()
        if recent and recent["expires_at"] - CODE_TTL + CODE_RESEND_INTERVAL > time.time():
            raise ValueError(f"验证码已发送，请 {CODE_RESEND_INTERVAL} 秒后再重试")
        code = "".join(secrets.choice(string.digits) for _ in range(6))
        self.conn.execute(
            "INSERT OR REPLACE INTO verification_codes(account,code,expires_at,attempts) VALUES (?,?,?,0)",
            (account, code, time.time() + CODE_TTL),
        )
        self.conn.commit()
        if account_type == "email":
            sent = send_email_code(account, code)
        else:
            sent = send_sms_code(account, code)
        result: dict[str, Any] = {"sent": sent, "account_type": account_type}
        if not sent:
            self.conn.execute("DELETE FROM verification_codes WHERE account=?", (account,))
            self.conn.commit()
            raise ValueError("验证码发送失败")
        return result

    def verify_register_code(self, account: str, code: str) -> bool:
        row = self.conn.execute("SELECT code,expires_at,attempts FROM verification_codes WHERE account=?", (account.strip(),)).fetchone()
        if not row or row["expires_at"] < time.time():
            return False
        if row["attempts"] >= CODE_MAX_ATTEMPTS:
            return False
        ok = hmac.compare_digest(row["code"], (code or "").strip())
        if ok:
            self.conn.execute("DELETE FROM verification_codes WHERE account=?", (account.strip(),))
        else:
            self.conn.execute("UPDATE verification_codes SET attempts=attempts+1 WHERE account=?", (account.strip(),))
        self.conn.commit()
        return ok


def render_captcha_svg(code: str) -> str:
    """生成带干扰线的 SVG 验证码（无需 Pillow）。"""
    rnd = secrets.SystemRandom()
    width, height = 132, 44
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">']
    for _ in range(4):
        x1, y1, x2, y2 = (rnd.randint(0, width) for _ in range(4))
        color = f"#{rnd.randint(0, 0xFFFFFF):06x}"
        parts.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="1" opacity="0.5"/>')
    x = 14
    for char in code:
        y = rnd.randint(28, 36)
        rotate = rnd.randint(-18, 18)
        size = rnd.randint(22, 27)
        color = f"hsl({rnd.randint(150, 200)},45%,{rnd.randint(30, 55)}%)"
        parts.append(f'<text x="{x}" y="{y}" font-family="Consolas,monospace" font-size="{size}" font-weight="700" fill="{color}" transform="rotate({rotate} {x} {y})">{char}</text>')
        x += 28
    for _ in range(24):
        cx, cy = rnd.randint(0, width), rnd.randint(0, height)
        parts.append(f'<circle cx="{cx}" cy="{cy}" r="1" fill="#94a3b8" opacity="0.6"/>')
    parts.append("</svg>")
    return "".join(parts)
