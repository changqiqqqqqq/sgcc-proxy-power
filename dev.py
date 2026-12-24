"""从仓库根目录启动独立开发环境。无需安装其他河狸项目。"""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import venv

ROOT = Path(__file__).resolve().parent / "linux"
WEB = ROOT / "frontend"
ENV = ROOT / ".dev-env"
DATA = ROOT / ".dev-data"


def run(args, cwd=ROOT):
    subprocess.run(args, cwd=cwd, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup-only", action="store_true", help="只准备依赖和前端")
    parser.add_argument("--rebuild", action="store_true", help="重装依赖")
    parser.add_argument("--admin", help="首次初始化本地管理员邮箱，密码交互输入")
    parser.add_argument("--port", type=int, default=18766)
    args = parser.parse_args()
    if sys.version_info < (3, 10):
        parser.error("需要 Python 3.10 或更高版本")
    node, npm = shutil.which("node"), shutil.which("npm")
    if not node or not (npm or shutil.which("pnpm")):
        parser.error("请安装 Node.js 22.14+ 及 npm 或 pnpm")
    os.environ.pop("PYTHONPATH", None)
    os.environ.pop("PYTHONHOME", None)
    python = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        venv.create(ENV, with_pip=True)
    os.environ.update(AUTH_MODE="local", AUTH_DB_TYPE="sqlite", AUTH_PRODUCT_ID="proxy_power",
                      AUTH_SQLITE_PATH=str(DATA / "heli-auth.sqlite3"), AUTH_PYTHON=str(python),
                      AUTH_SECURE_COOKIE="0", SGCC_DATA_DIR=str(DATA), SGCC_PORT=str(args.port))
    os.environ.update(SGCC_HOST="127.0.0.1", SGCC_SCAN_ENABLED="false",
                      SGCC_SCAN_ON_START="false", SGCC_GREEN_ENABLED="false")
    manager = [npm] if npm else [shutil.which("pnpm"), "dlx", "npm@10.9.11"]
    install = ["ci", "--no-audit", "--no-fund", "--ignore-scripts"]
    stamp = ENV / "inputs.sha256"
    inputs = [ROOT / "requirements.txt", WEB / "package.json", WEB / "package-lock.json"]
    wheels = list((ROOT / "auth-dist").glob("heli_auth-*.whl"))
    if len(wheels) != 1:
        parser.error("请检查当前分支的 auth-dist，仓库应包含一个认证包")
    fingerprint = hashlib.sha256()
    for path in inputs + wheels:
        fingerprint.update(path.read_bytes())
    version = fingerprint.hexdigest()
    if args.rebuild or not stamp.exists() or stamp.read_text() != version:
        run([python, "-m", "pip", "install", "--disable-pip-version-check", "-r", "requirements.txt"])
        run([python, "-m", "pip", "check"])
        run(manager + install, WEB)
        stamp.write_text(version)
    elif not (WEB / "node_modules").is_dir():
        run(manager + install, WEB)
    run([python, "-c", "import heli_auth"])
    run(manager + ["run", "build", "--", "--outDir", "../web/dist"], WEB)
    if not (ROOT / "web/dist/index.html").is_file():
        parser.error("未生成前端入口")
    if args.admin:
        run([python, "-m", "heli_auth", "bootstrap", "proxy_power", DATA / "auth.db", "--email", args.admin])
    if not args.setup_only:
        print(f"本地开发 http://127.0.0.1:{args.port}/login", flush=True)
        run([python, "-m", "app.main"])


if __name__ == "__main__":
    main()
