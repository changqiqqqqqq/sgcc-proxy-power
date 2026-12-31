"""Unified electricity price database adapter (MySQL for production, SQLite for local dev).

Both `sgcc-proxy-power` and `heli-storage-investment` share this module and the same
database schema (`heli_data_center` in MySQL, or a local `.sqlite3` file in dev).

DSN examples:
- MySQL:  mysql://heli_price:secret@127.0.0.1:3306/heli_data_center?charset=utf8mb4
- SQLite: sqlite:///D:/project/python/heli/data/heli_data_center.sqlite3
- Local path: /data/heli_data_center.sqlite3  (auto-treated as SQLite)

All energy prices in the database (both `spot_daily_prices` and energy columns in
`price_rows`) are stored in **元/MWh**. Basic demand/capacity tariffs (`demand_price`,
`capacity_price`) keep their original units (元/kW·月, 元/kVA·月).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence
from urllib.parse import parse_qs, unquote, urlparse


DEFAULT_DB_NAME = "heli_data_center"
DEFAULT_UNIT = "元/MWh"
DAY = timedelta(days=1)

# 24 energy price columns in `price_rows` (stored in 元/MWh).
AGENT_ENERGY_PRICE_FIELDS = (
    "proxy_price",
    "proxy_sharp",
    "proxy_high",
    "proxy_flat",
    "proxy_low",
    "proxy_deep",
    "proxy_month_avg",
    "proxy_capacity_comp",
    "proxy_history_dev",
    "loss_fee",
    "loss_sharp",
    "loss_high",
    "loss_flat",
    "loss_low",
    "loss_deep",
    "transmission_price",
    "system_run_fee",
    "gov_fund",
    "other_fee",
    "total_sharp",
    "total_high",
    "total_flat",
    "total_low",
    "total_deep",
)

# 2 basic tariff columns in `price_rows` (元/kW·月, 元/kVA·月 — NOT multiplied by 1000).
AGENT_BASIC_PRICE_FIELDS = (
    "demand_price",
    "capacity_price",
)

AGENT_VALUE_FIELDS = AGENT_ENERGY_PRICE_FIELDS + AGENT_BASIC_PRICE_FIELDS


def spot_series_id(region: str, trading_type: str, source: str, category: str = "") -> str:
    """Stable ID compatible with legacy `price_library.zip` and `hidden_prices`."""
    key = [region, trading_type, source, category or ""]
    key_bytes = json.dumps(key, ensure_ascii=False).encode("utf-8")
    return f"spot-{hashlib.sha256(key_bytes).hexdigest()[:16]}"


def agent_series_id(region: str, usage_type1: str, usage_type2: str, voltage_level: str) -> str:
    """Stable ID compatible with legacy `price_library.zip` and `hidden_prices`."""
    key = [region, usage_type1, usage_type2, voltage_level]
    key_bytes = json.dumps(key, ensure_ascii=False).encode("utf-8")
    return f"agent-{hashlib.sha256(key_bytes).hexdigest()[:16]}"


def compute_periods(days: Sequence[date], *, max_days: int = 365) -> list[dict[str, Any]]:
    """Collapse sorted dates into continuous ranges (capped to `max_days` per range)."""
    if not days:
        return []
    ordered = sorted(set(days))
    ranges: list[tuple[date, date]] = []
    start = end = ordered[0]
    for day in ordered[1:]:
        if day != end + DAY:
            ranges.append((start, end))
            start = day
        end = day
    ranges.append((start, end))
    result: list[dict[str, Any]] = []
    for start, end in ranges:
        if max_days > 0:
            start = max(start, end - (max_days - 1) * DAY)
        result.append({
            "start": start.isoformat(),
            "end": end.isoformat(),
            "days": (end - start).days + 1,
        })
    return sorted(result, key=lambda period: (period["days"], period["end"]), reverse=True)


def resolve_price_db_url(explicit: str | Path | None = None, *env_names: str) -> str:
    """Resolve DB URL from explicit arg, service-specific env vars, or `HELI_PRICE_DB_URL`."""
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    for name in (*env_names, "HELI_PRICE_DB_URL"):
        val = os.getenv(name, "").strip()
        if val:
            return val
    return ""


def parse_db_url(dsn_or_path: str | Path) -> dict[str, Any]:
    """Parse a MySQL/SQLite DSN or local file path into connection kwargs."""
    raw = str(dsn_or_path).strip()
    if not raw:
        raise ValueError("Database URL or path must not be empty")

    if raw.startswith(("mysql://", "mysql+pymysql://")):
        parsed = urlparse(raw)
        qs = parse_qs(parsed.query)
        database = parsed.path.lstrip("/") or DEFAULT_DB_NAME
        return {
            "backend": "mysql",
            "host": parsed.hostname or "127.0.0.1",
            "port": parsed.port or 3306,
            "user": unquote(parsed.username or "root"),
            "password": unquote(parsed.password or ""),
            "database": database,
            "charset": (qs.get("charset") or ["utf8mb4"])[0],
            "connect_timeout": int((qs.get("connect_timeout") or ["10"])[0]),
        }

    if raw.startswith("sqlite://"):
        if raw in ("sqlite:///:memory:", "sqlite://:memory:"):
            return {"backend": "sqlite", "path": ":memory:"}
        rest = raw[len("sqlite://"):]
        # sqlite:///D:/foo/bar.db  (Windows absolute) -> D:/foo/bar.db
        # sqlite:////data/foo.db   (POSIX absolute)   -> /data/foo.db
        if rest.startswith("/") and len(rest) >= 3 and rest[2] == ":":
            path = rest[1:]
        elif rest.startswith("//"):
            path = rest[1:]
        elif rest.startswith("/"):
            path = rest[1:] if os.name == "nt" and len(rest) > 2 and rest[2] == ":" else rest
        else:
            path = rest
        return {"backend": "sqlite", "path": unquote(path)}

    return {"backend": "sqlite", "path": raw}


def _adapt_sql(sql: str, backend: str) -> str:
    """Convert `?` placeholders to `%s` for MySQL while preserving quoted literals."""
    if backend != "mysql":
        return sql
    out: list[str] = []
    in_single = False
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        if ch == "'" and (i == 0 or sql[i - 1] != "\\"):
            in_single = not in_single
            out.append(ch)
        elif ch == "?" and not in_single:
            out.append("%s")
        elif ch == "%" and not in_single:
            out.append("%%")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _schema_statements(backend: str) -> list[str]:
    is_mysql = backend == "mysql"
    suffix = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci" if is_mysql else ""
    auto_pk = "BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY" if is_mysql else "INTEGER PRIMARY KEY AUTOINCREMENT"
    num_type = "DOUBLE" if is_mysql else "REAL"
    value_cols = ",\n    ".join(f"{name} {num_type}" for name in AGENT_VALUE_FIELDS)
    text_default = "" if is_mysql else " DEFAULT ''"

    return [
        f"""
        CREATE TABLE IF NOT EXISTS price_rows (
            region VARCHAR(64) NOT NULL,
            month VARCHAR(7) NOT NULL,
            usage_type1 VARCHAR(32) NOT NULL DEFAULT '',
            usage_type2 VARCHAR(64) NOT NULL DEFAULT '',
            voltage_level VARCHAR(64) NOT NULL DEFAULT '',
            voltage_norm VARCHAR(64) NOT NULL DEFAULT '',
            {value_cols},
            unit VARCHAR(16) NOT NULL DEFAULT '{DEFAULT_UNIT}',
            source_file VARCHAR(255) NOT NULL DEFAULT '',
            network VARCHAR(16) NOT NULL DEFAULT '',
            parse_status VARCHAR(16) NOT NULL DEFAULT 'success',
            parse_confidence {num_type} NOT NULL DEFAULT 1,
            parsed_at VARCHAR(32) NOT NULL DEFAULT '',
            PRIMARY KEY (region, month, usage_type1, usage_type2, voltage_level)
        ){suffix}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS parse_files (
            source_file VARCHAR(255) PRIMARY KEY,
            region VARCHAR(64) NOT NULL DEFAULT '',
            month VARCHAR(7) NOT NULL DEFAULT '',
            status VARCHAR(16) NOT NULL DEFAULT '',
            row_count INTEGER NOT NULL DEFAULT 0,
            errors TEXT NOT NULL{text_default},
            warnings TEXT NOT NULL{text_default},
            parsed_at VARCHAR(32) NOT NULL DEFAULT ''
        ){suffix}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS spot_series (
            id VARCHAR(32) PRIMARY KEY,
            province_id VARCHAR(16) NOT NULL DEFAULT '',
            region VARCHAR(64) NOT NULL,
            trading_type VARCHAR(16) NOT NULL,
            source VARCHAR(64) NOT NULL DEFAULT '',
            category VARCHAR(64) NOT NULL DEFAULT '',
            unit VARCHAR(16) NOT NULL DEFAULT '{DEFAULT_UNIT}',
            updated_at BIGINT NOT NULL,
            UNIQUE (region, trading_type, source, category)
        ){suffix}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS spot_daily_prices (
            series_id VARCHAR(32) NOT NULL,
            trade_date VARCHAR(10) NOT NULL,
            prices_json TEXT NOT NULL,
            updated_at BIGINT NOT NULL,
            PRIMARY KEY (series_id, trade_date),
            CONSTRAINT fk_spot_series FOREIGN KEY (series_id) REFERENCES spot_series(id) ON DELETE CASCADE
        ){suffix}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS tou_schedules (
            id {auto_pk},
            region VARCHAR(64) NOT NULL,
            effective_from VARCHAR(10) NOT NULL,
            effective_to VARCHAR(10) NOT NULL DEFAULT '2099-12-31',
            months_json VARCHAR(64) NOT NULL DEFAULT '[]',
            slots_json TEXT NOT NULL,
            policy_label VARCHAR(128) NOT NULL DEFAULT '',
            policy_url VARCHAR(512) NOT NULL DEFAULT '',
            updated_at BIGINT NOT NULL
        ){suffix}
        """,
    ]


_INDEX_STATEMENTS = [
    ("idx_price_rows_region", "CREATE INDEX idx_price_rows_region ON price_rows(region, month)"),
    ("idx_price_rows_source_file", "CREATE INDEX idx_price_rows_source_file ON price_rows(source_file)"),
    ("idx_spot_daily_date", "CREATE INDEX idx_spot_daily_date ON spot_daily_prices(trade_date)"),
    ("idx_tou_region_dates", "CREATE INDEX idx_tou_region_dates ON tou_schedules(region, effective_from, effective_to)"),
]


class PriceDB:
    """Thread-safe dual-backend (MySQL / SQLite) connection wrapper."""

    def __init__(self, dsn_or_path: str | Path, *, auto_init: bool = True):
        self.spec = parse_db_url(dsn_or_path)
        self.backend: str = self.spec["backend"]
        self.lock = threading.RLock()
        self._conn = self._open_connection()
        if auto_init:
            self.init_schema()

    def _open_connection(self):
        if self.backend == "sqlite":
            path = self.spec["path"]
            if path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(path, check_same_thread=False, timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            return conn

        try:
            import pymysql
            import pymysql.cursors
        except ImportError as exc:
            raise RuntimeError(
                "PyMySQL is required for MySQL backend. Install with: pip install PyMySQL"
            ) from exc

        return pymysql.connect(
            host=self.spec["host"],
            port=self.spec["port"],
            user=self.spec["user"],
            password=self.spec["password"],
            database=self.spec["database"],
            charset=self.spec["charset"],
            connect_timeout=self.spec["connect_timeout"],
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=False,
        )

    def _ensure_conn(self):
        if self.backend == "mysql":
            self._conn.ping(reconnect=True)
        return self._conn

    def close(self) -> None:
        with self.lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    @contextmanager
    def transaction(self):
        with self.lock:
            conn = self._ensure_conn()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def execute(self, sql: str, params: Sequence[Any] = (), *, commit: bool = False) -> int:
        adapted = _adapt_sql(sql, self.backend)
        with self.lock:
            conn = self._ensure_conn()
            cur = conn.cursor()
            try:
                cur.execute(adapted, tuple(params))
                rowcount = cur.rowcount
                if commit:
                    conn.commit()
                return rowcount
            except Exception:
                if commit:
                    conn.rollback()
                raise
            finally:
                cur.close()

    def executemany(self, sql: str, rows: Iterable[Sequence[Any]], *, commit: bool = False) -> int:
        batch = [tuple(r) for r in rows]
        if not batch:
            return 0
        adapted = _adapt_sql(sql, self.backend)
        with self.lock:
            conn = self._ensure_conn()
            cur = conn.cursor()
            try:
                cur.executemany(adapted, batch)
                rowcount = cur.rowcount
                if commit:
                    conn.commit()
                return rowcount
            except Exception:
                if commit:
                    conn.rollback()
                raise
            finally:
                cur.close()

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        adapted = _adapt_sql(sql, self.backend)
        with self.lock:
            conn = self._ensure_conn()
            cur = conn.cursor()
            try:
                cur.execute(adapted, tuple(params))
                row = cur.fetchone()
                return dict(row) if row is not None else None
            finally:
                cur.close()

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        adapted = _adapt_sql(sql, self.backend)
        with self.lock:
            conn = self._ensure_conn()
            cur = conn.cursor()
            try:
                cur.execute(adapted, tuple(params))
                rows = cur.fetchall()
                return [dict(r) for r in rows]
            finally:
                cur.close()

    def build_upsert_sql(
        self,
        table: str,
        columns: Sequence[str],
        conflict_keys: Sequence[str],
    ) -> str:
        cols = ", ".join(columns)
        placeholders = ", ".join(["?"] * len(columns))
        update_cols = [c for c in columns if c not in conflict_keys]
        if self.backend == "mysql":
            if update_cols:
                updates = ", ".join(f"{c} = VALUES({c})" for c in update_cols)
                return f"INSERT INTO {table} ({cols}) VALUES ({placeholders}) ON DUPLICATE KEY UPDATE {updates}"
            return f"INSERT IGNORE INTO {table} ({cols}) VALUES ({placeholders})"

        conflict = ", ".join(conflict_keys)
        if update_cols:
            updates = ", ".join(f"{c} = excluded.{c}" for c in update_cols)
            return f"INSERT INTO {table} ({cols}) VALUES ({placeholders}) ON CONFLICT({conflict}) DO UPDATE SET {updates}"
        return f"INSERT OR IGNORE INTO {table} ({cols}) VALUES ({placeholders})"

    def upsert_many(
        self,
        table: str,
        columns: Sequence[str],
        rows: Iterable[Sequence[Any]],
        conflict_keys: Sequence[str],
        *,
        commit: bool = True,
    ) -> int:
        sql = self.build_upsert_sql(table, columns, conflict_keys)
        return self.executemany(sql, rows, commit=commit)

    def _column_exists(self, table: str, column: str) -> bool:
        if self.backend == "sqlite":
            rows = self.fetchall(f"PRAGMA table_info({table})")
            return any(r["name"] == column for r in rows)
        row = self.fetchone(
            """
            SELECT COUNT(*) AS c FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ? AND COLUMN_NAME = ?
            """,
            (table, column),
        )
        return bool(row and row["c"])

    def init_schema(self) -> None:
        with self.lock:
            conn = self._ensure_conn()
            cur = conn.cursor()
            try:
                for stmt in _schema_statements(self.backend):
                    cur.execute(stmt)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()

            # Backward-compatible column upgrades on existing tables.
            if not self._column_exists("price_rows", "unit"):
                self.execute(
                    f"ALTER TABLE price_rows ADD COLUMN unit VARCHAR(16) NOT NULL DEFAULT '{DEFAULT_UNIT}'",
                    commit=True,
                )
            if not self._column_exists("spot_series", "province_id"):
                self.execute(
                    "ALTER TABLE spot_series ADD COLUMN province_id VARCHAR(16) NOT NULL DEFAULT ''",
                    commit=True,
                )

            # Create indexes idempotently across SQLite and MySQL 5.7/8.0.
            for idx_name, stmt in _INDEX_STATEMENTS:
                if self.backend == "sqlite":
                    self.execute(stmt.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1), commit=True)
                else:
                    exists = self.fetchone(
                        """
                        SELECT COUNT(*) AS c FROM information_schema.STATISTICS
                        WHERE TABLE_SCHEMA = DATABASE() AND INDEX_NAME = ?
                        """,
                        (idx_name,),
                    )
                    if not (exists and exists["c"]):
                        self.execute(stmt, commit=True)
