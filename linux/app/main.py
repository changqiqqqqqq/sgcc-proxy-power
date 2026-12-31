from __future__ import annotations

import inspect
import json
import logging
import os
import tempfile
import threading
import zipfile
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import uvicorn
from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from . import __version__
from .catalog import CatalogStore, safe_name
from .config import Settings
from .scheduler import ScheduleController
from .service import AppService
from .green import GreenCollector, GreenStore, export_workbook
from .auth import SCHEMA, AuthStore, render_captcha_svg, send_sms_code, send_email_code
from contextlib import closing
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from heli_auth.http import Gateway, PAGE, ROOT, check_origin
from heli_auth import Failure
from heli_auth.core import send_mail
import secrets
import sqlite3


PROJECT_DIR = Path(__file__).resolve().parents[1]
LEGACY_WEB_FILE = PROJECT_DIR / "web" / "legacy.html"
GREEN_WEB_FILE = PROJECT_DIR / "web" / "green.html"
ENERGY_WEB_FILE = PROJECT_DIR / "web" / "energy.html"
AUTH_WEB_FILE = PROJECT_DIR / "web" / "auth.html"
WEB_DIST = PROJECT_DIR / "web" / "dist"
WEB_DATA = WEB_DIST / "data"
HELI_WEB_DIR = PROJECT_DIR / "web" / "heli"
SEED_CATALOG = PROJECT_DIR / "seed" / "catalog.json"
SEED_CSG_CATALOG = PROJECT_DIR / "seed" / "csg_catalog.json"


def configure_logging(settings: Settings) -> None:
    settings.prepare()
    root = logging.getLogger()
    if root.handlers:
        return
    root.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    file_handler = RotatingFileHandler(settings.log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(formatter)
    root.addHandler(console)
    root.addHandler(file_handler)


def _seed_catalog(settings: Settings) -> None:
    if settings.catalog_file.exists() or not SEED_CATALOG.exists():
        return
    settings.catalog_file.parent.mkdir(parents=True, exist_ok=True)
    base = json.loads(SEED_CATALOG.read_text(encoding="utf-8"))
    if SEED_CSG_CATALOG.exists():
        try:
            csg = json.loads(SEED_CSG_CATALOG.read_text(encoding="utf-8"))
            base["results"] = list(base.get("results") or []) + list(csg.get("results") or [])
            base["source"] = "国家电网 + 南方电网"
        except (OSError, UnicodeError, json.JSONDecodeError):
            pass
    settings.catalog_file.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")


async def _invoke(value):
    result = value()
    if inspect.isawaitable(result):
        return await result
    return result


def _decorate_files(snapshot: dict[str, Any]) -> dict[str, Any]:
    for province in snapshot.get("provinces", []):
        for item in province.get("items", []):
            local = str(item.get("local_file") or "")
            iid = str(item.get("item_id") or "")
            if local and iid:
                item["local_url"] = f"/api/files/{quote(iid, safe='')}"
                item["download_url"] = f"/api/files/{quote(iid, safe='')}?download=1"
            elif local:
                item["local_url"] = f"/files/{quote(local, safe='/')}"
                item["download_url"] = f"/files/{quote(local, safe='/')}?download=1"
            else:
                item["local_url"] = ""
                item["download_url"] = ""
    return snapshot


def create_app(settings: Settings | None = None, service=None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.prepare()
    configure_logging(settings)
    injected_service = service is not None
    if service is None:
        _seed_catalog(settings)
        store = CatalogStore(settings.catalog_file, settings.download_dir, settings.report_file)
        service = AppService(settings, store=store)
    def schedule_changed(state: dict[str, Any]) -> None:
        service.download_after_scan = bool(state["download_after_scan"])

    schedule = ScheduleController(
        service.scan,
        settings.schedule_file,
        enabled=settings.scan_enabled and not injected_service,
        cron=settings.scan_cron,
        timezone=settings.timezone,
        download_after_scan=settings.download_after_scan,
        on_change=schedule_changed,
    )
    green_store = GreenStore(settings.data_dir / "green.db")
    business = settings.data_dir / "auth.db"
    with closing(sqlite3.connect(business)) as connection:
        connection.executescript(SCHEMA)
    gateway = Gateway("proxy_power", business)
    def deliver(account, code):
        if "@" in account and os.getenv("AUTH_SMTP_HOST"):
            return send_mail(account, code)
        sent = send_email_code(account, code) if "@" in account else send_sms_code(account, code)
        if not sent:
            raise Failure(503, "验证通道不可用，请联系管理员")
    gateway.auth.deliver = deliver
    green_collector = GreenCollector(
        green_store,
        settings.green_legacy_base,
        settings.green_power_base,
        settings.green_timeout_seconds,
    )
    green_schedule = ScheduleController(
        green_collector.collect,
        settings.data_dir / "green-schedule.json",
        enabled=settings.green_enabled,
        cron=settings.green_cron,
        timezone=settings.timezone,
        download_after_scan=False,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        schedule.start()
        if settings.scan_on_start:
            service.scan()
        yield
        schedule.stop()
        green_schedule.stop()
        green_store.close()
        _close_shared_price_store()

    app = FastAPI(title="95598 代理购电资料服务", version=__version__, lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.state.settings = settings
    app.state.service = service
    app.state.scheduler = schedule
    app.state.schedule = schedule
    app.state.green_schedule = green_schedule
    # Keep green data collection active for both uvicorn and embedded TestClient
    # callers; start() is idempotent and lifespan will stop it on shutdown.
    green_schedule.start()

    @app.get("/login")
    @app.get("/register")
    def login_page():
        return HTMLResponse(AUTH_WEB_FILE.read_text("utf8"), headers={"Cache-Control":"no-store"})

    @app.get("/account-center")
    def account_center():
        return HTMLResponse(PAGE.read_text("utf8"), headers={"Cache-Control":"no-store"})

    captcha_secret = secrets.token_hex(32)

    @app.get("/api/auth/captcha")
    def captcha():
        with closing(AuthStore(business,captcha_secret)) as store:
            identifier, code = store.create_captcha()
        return JSONResponse({"captcha_id":identifier,"svg":render_captcha_svg(code)},
                            headers={"Cache-Control":"no-store"})

    def authenticate(action, body, cookie, address):
        if action in ("login","register"):
            with closing(AuthStore(business,captcha_secret)) as store:
                if not store.verify_captcha(str(body.get("captcha_id","")),str(body.get("captcha",""))):
                    return 400, {"error":"图形验证码错误或已过期"}, None
        if "account" in body:
            body["email"] = body["account"]
        return gateway.request(action,body,cookie,address)

    public = {"/login","/register","/api/health","/api/auth/captcha","/heli/theme.js",
              "/heli/heali-energy-logo.png","/favicon.ico"}
    auth_routes = {"/api/auth/"+op:op for op in ("login","register","logout","me")}
    auth_routes["/api/auth/send-code"] = "code"
    pages = {"/","/energy","/legacy","/catalog","/green","/account-center"}

    @app.middleware("http")
    async def authorize(request: Request, call_next):
        raw_path = request.scope["path"]
        used_prefix = raw_path == "/proxy-power" or raw_path.startswith("/proxy-power/")
        if used_prefix:
            request.scope["path"] = "/" + raw_path[len("/proxy-power"):].lstrip("/")
        path = request.scope["path"]
        address = request.client.host if request.client else ""
        cookie = request.headers.get("cookie", "")
        if request.method not in ("GET", "HEAD"):
            try:
                check_origin(request.headers)
            except Failure as exc:
                return JSONResponse({"error": str(exc)}, status_code=exc.status)
        if path in public or path.startswith("/heli/vendor/") or path.startswith("/assets/"):
            response = await call_next(request)
            if path.startswith("/heli/vendor/") or path.startswith("/assets/"):
                response.headers.setdefault("Cache-Control", "public, max-age=604800, immutable")
            if used_prefix:
                loc = response.headers.get("location", "")
                if loc.startswith("/") and not loc.startswith("/proxy-power/"):
                    response.headers["location"] = "/proxy-power" + loc
            return response
        if path.startswith(ROOT) or path in auth_routes:
            action = auth_routes.get(path, path.rsplit("/",1)[1])
            if request.method != "POST" and not (path=="/api/auth/me" and request.method=="GET"):
                return JSONResponse({"error":"请使用 POST"}, status_code=405)
            try:
                raw = await request.body()
                if len(raw)>16384:
                    raise ValueError
                body = json.loads(raw or b"{}")
                if not isinstance(body,dict):
                    raise ValueError
            except ValueError:
                return JSONResponse({"error":"请求无效"}, status_code=400)
            status, value, header = await run_in_threadpool(authenticate,action,body,cookie,address)
            if status != 200:
                value["detail"] = value["error"]
            if path == "/api/auth/me":
                value.update(auth_enabled=True,needs_setup=False)
            response = JSONResponse(value,status_code=status,headers={"Cache-Control":"no-store"})
            if header:
                response.headers["Set-Cookie"] = header
            return response
        status, result, _ = await run_in_threadpool(gateway.request,"me",{},cookie,address)
        if status != 200:
            return JSONResponse(result,status_code=status)
        user = result["user"]
        if not user:
            if path in pages:
                return RedirectResponse("/login?next="+quote(path,safe="/"),status_code=303)
            return JSONResponse({"detail":"请登录并申请访问"},status_code=401)
        request.state.principal = user
        response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    def require_admin(request: Request) -> None:
        if not request.state.principal["admin"]:
            raise HTTPException(status_code=403, detail="需要资料中心管理员权限")

    if WEB_DIST.is_dir():
        app.mount("/assets", StaticFiles(directory=WEB_DIST / "assets"), name="frontend-assets")
    if WEB_DATA.is_dir():
        app.mount("/data", StaticFiles(directory=WEB_DATA), name="frontend-data")
    if HELI_WEB_DIR.is_dir():
        app.mount("/heli", StaticFiles(directory=HELI_WEB_DIR), name="heli-assets")

    def _render_energy_embed() -> HTMLResponse:
        frontend_index = WEB_DIST / "index.html"
        if not frontend_index.is_file():
            raise HTTPException(status_code=404, detail="能源地图页面缺失")
        html = frontend_index.read_text(encoding="utf-8")
        embed_patch = """<style>
.standalone-energy-nav{display:none!important}
.standalone-energy-shell,.standalone-energy-main,.standalone-energy-map{height:100vh!important;min-height:100vh!important}
</style>
</head>"""
        return HTMLResponse(html.replace("</head>", embed_patch, 1))

    @app.get("/", response_class=HTMLResponse)
    @app.get("/energy", response_class=HTMLResponse)
    def index(request: Request):
        if request.query_params.get("embed") == "1":
            return _render_energy_embed()
        if ENERGY_WEB_FILE.is_file():
            return HTMLResponse(ENERGY_WEB_FILE.read_text(encoding="utf-8"))
        frontend_index = WEB_DIST / "index.html"
        if frontend_index.is_file():
            return HTMLResponse(frontend_index.read_text(encoding="utf-8"))
        if LEGACY_WEB_FILE.is_file():
            return HTMLResponse(LEGACY_WEB_FILE.read_text(encoding="utf-8"))
        raise HTTPException(status_code=500, detail="管理页面缺失")

    @app.get("/legacy", response_class=HTMLResponse)
    @app.get("/catalog", response_class=HTMLResponse)
    def legacy_index(request: Request):
        if not LEGACY_WEB_FILE.is_file():
            raise HTTPException(status_code=404, detail="兼容管理页面缺失")
        return HTMLResponse(LEGACY_WEB_FILE.read_text(encoding="utf-8"))

    @app.get("/green", response_class=HTMLResponse)
    def green_index(request: Request):
        if not GREEN_WEB_FILE.is_file():
            raise HTTPException(status_code=500, detail="绿证绿电页面缺失")
        return HTMLResponse(GREEN_WEB_FILE.read_text(encoding="utf-8"))

    @app.get("/api/health")
    def health():
        return {"ok": True, "service": "sgcc-proxy-power", "version": __version__}

    @app.get("/api/green/summary")
    def green_summary():
        return {"ok": True, **green_store.latest(), "schedule": green_schedule.snapshot()}

    @app.get("/api/green/trade")
    def green_trade(limit: int = 500):
        return {"ok": True, "rows": green_store.rows("green_trade", min(max(limit, 1), 200000))}

    @app.get("/api/green/listing")
    def green_listing(limit: int = 500):
        return {"ok": True, "rows": green_store.rows("green_listing", min(max(limit, 1), 200000))}

    @app.get("/api/green/purchase")
    def green_purchase(limit: int = 500):
        return {"ok": True, "rows": green_store.rows("green_purchase", min(max(limit, 1), 200000))}

    @app.get("/api/green/flow")
    def green_flow(limit: int = 500):
        return {"ok": True, "rows": green_store.rows("green_flow", min(max(limit, 1), 200000))}

    @app.post("/api/green/refresh", dependencies=[Depends(require_admin)])
    def green_refresh():
        return green_collector.collect()

    @app.get("/api/green/schedule")
    def green_schedule_status():
        return {"ok": True, "schedule": green_schedule.snapshot()}

    @app.post("/api/green/schedule", dependencies=[Depends(require_admin)])
    def green_schedule_update(payload: dict[str, Any] = Body(default_factory=dict)):
        try:
            value = green_schedule.update(payload)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"ok": True, "message": "绿证绿电定时采集设置已保存。", "schedule": value}

    @app.get("/api/green/export")
    def green_export():
        path = export_workbook(green_store)
        return FileResponse(path, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename="绿证绿电数据.xlsx", background=BackgroundTask(lambda: path.unlink(missing_ok=True)))

    @app.get("/api/status")
    async def status():
        value = await _invoke(service.status)
        schedule_state = schedule.snapshot()
        value.update({
            "scheduled": schedule_state["enabled"],
            "scan_cron": schedule_state["cron"],
            "schedule": schedule_state,
        })
        return value

    @app.get("/api/schedule")
    def schedule_status():
        return {"ok": True, "schedule": schedule.snapshot()}

    @app.get("/api/catalog")
    def catalog():
        store = getattr(service, "store", None)
        if store is None:
            return {"ok": True, "provinces": [], "summary": {}}
        return _decorate_files(store.snapshot())

    @app.get("/api/provinces")
    def provinces():
        snapshot = catalog()
        summaries = []
        for province in snapshot.get("provinces", []):
            summary = {key: value for key, value in province.items() if key != "items"}
            summaries.append(summary)
        return {"ok": True, "scanned_at": snapshot.get("scanned_at", ""), "summary": snapshot.get("summary", {}), "provinces": summaries}

    @app.post("/api/scan", dependencies=[Depends(require_admin)])
    async def scan():
        return await _invoke(service.scan)

    @app.post("/api/schedule", dependencies=[Depends(require_admin)])
    def update_schedule(payload: dict[str, Any] = Body(default_factory=dict)):
        try:
            value = schedule.update(payload)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"ok": True, "message": "定时设置已保存。", "schedule": value}

    @app.post("/api/download/missing", dependencies=[Depends(require_admin)])
    async def download_missing(payload: dict[str, Any] = Body(default_factory=dict)):
        province = str(payload.get("province") or "") or None
        network = str(payload.get("network") or "") or None
        if network:
            try:
                return await _invoke(lambda: service.download_missing(province, network))
            except TypeError:
                return await _invoke(lambda: service.download_missing(province))
        return await _invoke(lambda: service.download_missing(province))

    @app.post("/api/download/{item_id}", dependencies=[Depends(require_admin)])
    async def download_item(item_id: str):
        return await _invoke(lambda: service.download_item(item_id))

    @app.post("/api/download-selected", dependencies=[Depends(require_admin)])
    async def download_selected(payload: dict[str, Any] = Body(default_factory=dict)):
        item_ids = [str(value) for value in payload.get("item_ids", []) if str(value)] if isinstance(payload.get("item_ids"), list) else []
        if not item_ids:
            raise HTTPException(status_code=400, detail="请至少选择一个文件")
        method = getattr(service, "download_selected", None)
        if method is None:
            raise HTTPException(status_code=501, detail="当前服务未启用批量下载")
        return await _invoke(lambda: method(item_ids))

    @app.post("/api/export")
    def export_selected(payload: dict[str, Any] = Body(default_factory=dict)):
        item_ids = {str(value) for value in payload.get("item_ids", []) if str(value)} if isinstance(payload.get("item_ids"), list) else set()
        if not item_ids:
            raise HTTPException(status_code=400, detail="请至少选择一个文件")
        snapshot = catalog()
        selected = [
            {
                **item,
                "province": item.get("province") or province.get("province") or "未知省份",
                "network": item.get("network") or province.get("network") or "sgcc",
            }
            for province in snapshot.get("provinces", [])
            for item in province.get("items", [])
            if str(item.get("item_id") or "") in item_ids
        ]
        if len(selected) != len(item_ids):
            raise HTTPException(status_code=400, detail="部分所选文件已不在当前目录，请刷新页面后重试")
        missing = [item for item in selected if item.get("local_status") != "acquired" or not item.get("local_file")]
        if missing:
            raise HTTPException(status_code=409, detail=f"所选文件中有 {len(missing)} 个尚未获取，请先下载后再导出")
        export_dir = settings.data_dir / "exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(prefix="95598-selected-", suffix=".zip", dir=export_dir)
        os.close(handle)
        used: set[str] = set()
        try:
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                for item in selected:
                    source = (settings.download_dir / str(item["local_file"])).resolve()
                    try:
                        source.relative_to(settings.download_dir.resolve())
                    except ValueError:
                        raise HTTPException(status_code=400, detail="文件路径无效")
                    if not source.is_file():
                        raise HTTPException(status_code=409, detail=f"本地文件不存在：{item.get('title')}")
                    grid = "南方电网" if str(item.get("network") or "sgcc").lower() == "csg" else "国家电网"
                    province = safe_name(str(item.get("province") or "未知省份"))
                    filename = safe_name(source.name)
                    arcname = f"{grid}/{province}/{filename}"
                    stem, suffix, number = Path(filename).stem, Path(filename).suffix, 2
                    while arcname.lower() in used:
                        arcname = f"{grid}/{province}/{stem}_{number}{suffix}"
                        number += 1
                    used.add(arcname.lower())
                    archive.write(source, arcname)
        except Exception:
            Path(temporary).unlink(missing_ok=True)
            raise
        filename = f"95598代理购电资料_{len(selected)}个.zip"
        return FileResponse(
            temporary,
            media_type="application/zip",
            filename=filename,
            background=BackgroundTask(lambda: Path(temporary).unlink(missing_ok=True)),
        )

    def _resolve_download_target(relative_path: str) -> Path:
        root = settings.download_dir.resolve()
        candidates = [relative_path]
        decoded = unquote(relative_path)
        if decoded != relative_path:
            candidates.append(decoded)
        for rel in candidates:
            cleaned = rel.lstrip("/\\")
            target = (settings.download_dir / cleaned).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                raise HTTPException(status_code=400, detail="文件路径无效")
            if target.is_file():
                return target
        raise HTTPException(status_code=404, detail="文件不存在")

    @app.get("/api/files/{item_id}")
    def api_file_download(item_id: str, download: bool = False):
        store = getattr(service, "store", None)
        if store is None:
            raise HTTPException(status_code=404, detail="文件服务不可用")
        item = store.get_item(item_id)
        if not item or item.get("local_status") != "acquired" or not item.get("local_file"):
            raise HTTPException(status_code=404, detail="本地文件不存在或尚未获取")
        target = _resolve_download_target(str(item["local_file"]))
        disposition = "attachment" if download else "inline"
        return FileResponse(target, filename=target.name, content_disposition_type=disposition)

    @app.get("/files/{relative_path:path}")
    def file_download(relative_path: str, inline: bool = False):
        target = _resolve_download_target(relative_path)
        disposition = "inline" if inline else "attachment"
        return FileResponse(target, filename=target.name, content_disposition_type=disposition)

    # ---------------- 代理购电价格数据 ----------------

    _shared_price_store = None
    _shared_price_lock = threading.RLock()
    _price_map_cache: dict[tuple[str, str, str, str], tuple[float, dict[str, Any]]] = {}
    _PRICE_MAP_TTL_SECONDS = 60.0

    class _PooledPriceStoreProxy:
        """Reuse one long-lived PriceStore across requests; ignore per-request close()."""

        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        def close(self) -> None:
            return None

    def _close_shared_price_store() -> None:
        nonlocal _shared_price_store
        with _shared_price_lock:
            if _shared_price_store is not None:
                _shared_price_store.close()
                _shared_price_store = None
            _price_map_cache.clear()

    def _price_store():
        nonlocal _shared_price_store
        with _shared_price_lock:
            if _shared_price_store is None:
                from .prices import PriceStore

                _shared_price_store = PriceStore(settings.resolved_price_db_target)
            return _PooledPriceStoreProxy(_shared_price_store)

    @app.get("/api/prices/summary")
    def price_summary():
        store = _price_store()
        try:
            return {"ok": True, **store.summary()}
        finally:
            store.close()

    def _price_map_payload(*, month: str = "", field: str = "price", usage_type1: str = "", voltage: str = ""):
        """Aggregate the multidimensional price table for map consumers (with 60s TTL cache)."""
        import time
        from collections import defaultdict

        field_sources = {"price": "proxy_price", "peak": "proxy_high", "normal": "proxy_flat", "valley": "proxy_low"}
        if field not in field_sources:
            raise HTTPException(status_code=400, detail=f"不支持的价格指标：{field}")
        cache_key = (month.strip(), field, usage_type1.strip(), voltage.strip())
        now = time.monotonic()
        with _shared_price_lock:
            cached = _price_map_cache.get(cache_key)
            if cached is not None and (now - cached[0]) < _PRICE_MAP_TTL_SECONDS:
                return cached[1]
        store = _price_store()
        try:
            grouped: dict[tuple[str, str], dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
            aliases = {
                "陕西省榆林地区": "陕西省",
                "内蒙古东部地区": "内蒙古自治区",
                "河北省南部": "河北省",
                "河北省北部": "河北省",
                "广东省珠三角五市": "广东省",
                "广东省东西两翼地区": "广东省",
                "广东省粤北山区": "广东省",
                "广东省惠州市": "广东省",
                "广东省江门市": "广东省",
            }
            _total, rows = store.query(month=month.strip(), usage_type1=usage_type1.strip(), voltage=voltage.strip(), limit=200000)
            for row in rows:
                region = aliases.get(str(row.get("region") or "").strip(), str(row.get("region") or "").strip())
                row_month = str(row.get("month") or "").strip()
                if not region or not row_month:
                    continue
                bucket = grouped[(region, row_month)]
                for output, source in field_sources.items():
                    value = row.get(source) if isinstance(row.get(source), (int, float)) and row.get(source) > 0 else None
                    if value is not None:
                        bucket[output].append(float(value))
            result: dict[str, dict[str, dict[str, float | int]]] = defaultdict(dict)
            for (region, row_month), values in grouped.items():
                item: dict[str, float | int] = {key: sum(items) / len(items) if items else 0 for key, items in values.items()}
                for key in field_sources:
                    item.setdefault(key, 0)
                item["subRegions"] = max((len(items) for items in values.values()), default=1)
                result[region][row_month] = item
            payload = {"ok": True, "data": dict(result)}
            with _shared_price_lock:
                _price_map_cache[cache_key] = (now, payload)
            return payload
        finally:
            store.close()

    @app.get("/api/prices/map-data")
    def price_map_data(month: str = "", field: str = "price", usage_type1: str = "", voltage: str = ""):
        return _price_map_payload(month=month, field=field, usage_type1=usage_type1, voltage=voltage)

    @app.get("/api/prices/map")
    def price_map(month: str = "", field: str = "price", usage_type1: str = "", voltage: str = ""):
        payload = _price_map_payload(month=month, field=field, usage_type1=usage_type1, voltage=voltage)
        values = [item[field] for months in payload["data"].values() for item in months.values() if item[field] > 0]
        rows = []
        for region, months in payload["data"].items():
            item = months.get(month) if month else next(iter(months.values()), None)
            if item and item[field] > 0:
                rows.append({"name": region, "aliases": [region], "value": item[field], "rows": item["subRegions"]})
        return {"ok": True, "month": month, "field": field, "unit": "元/MWh", "defaults": {"usage_type1": usage_type1, "voltage": voltage}, "range": {"min": min(values) if values else 0, "max": max(values) if values else 0}, "regions": rows}

    @app.get("/api/prices/filters")
    def price_filters():
        store = _price_store()
        try:
            return {"ok": True, **store.summary(), "fields": ["price", "peak", "normal", "valley"]}
        finally:
            store.close()

    @app.get("/api/prices/region/{region}")
    def price_region(region: str, month: str = "", usage_type1: str = "", voltage: str = ""):
        store = _price_store()
        try:
            _total, rows = store.query(region=region.strip(), month=month.strip(), usage_type1=usage_type1.strip(), voltage=voltage.strip(), limit=200000)
            return {"ok": True, "region": region, "month": month, "rows": rows}
        finally:
            store.close()

    @app.get("/api/prices/query")
    def price_query(
        region: str = "",
        month: str = "",
        usage_type1: str = "",
        voltage: str = "",
        network: str = "",
        year: str = "",
        usage_type2: str = "",
        keyword: str = "",
        limit: int = 500,
        offset: int = 0,
    ):
        store = _price_store()
        try:
            total, rows = store.query(
                region=region.strip(),
                month=month.strip(),
                usage_type1=usage_type1.strip(),
                voltage=voltage.strip(),
                network=network.strip(),
                year=year.strip(),
                usage_type2=usage_type2.strip(),
                keyword=keyword.strip(),
                limit=min(max(1, limit), 5000),
                offset=max(0, offset),
            )
            return {"ok": True, "total": total, "rows": rows}
        finally:
            store.close()

    @app.get("/api/prices/export")
    def price_export(
        region: str = "",
        month: str = "",
        usage_type1: str = "",
        voltage: str = "",
        network: str = "",
        year: str = "",
        usage_type2: str = "",
        keyword: str = "",
    ):
        import openpyxl

        from .prices import EXPORT_HEADERS

        store = _price_store()
        try:
            _total, rows = store.query(
                region=region.strip(),
                month=month.strip(),
                usage_type1=usage_type1.strip(),
                voltage=voltage.strip(),
                network=network.strip(),
                year=year.strip(),
                usage_type2=usage_type2.strip(),
                keyword=keyword.strip(),
                limit=200000,
            )
        finally:
            store.close()
        if not rows:
            raise HTTPException(status_code=404, detail="没有符合条件的数据")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "各省数据"
        ws.append([header for _name, header in EXPORT_HEADERS])
        for row in rows:
            ws.append([row.get(name) if row.get(name) is not None else 0 for name, _h in EXPORT_HEADERS])
        export_dir = settings.data_dir / "exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(prefix="代理购电价格-", suffix=".xlsx", dir=export_dir)
        os.close(handle)
        wb.save(temporary)
        return FileResponse(
            temporary,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename=f"代理购电价格_{len(rows)}行.xlsx",
            background=BackgroundTask(lambda: Path(temporary).unlink(missing_ok=True)),
        )

    @app.post("/api/prices/parse-downloaded", dependencies=[Depends(require_admin)])
    async def price_parse_downloaded(payload: dict[str, Any] = Body(default_factory=dict)):
        """后台增量解析本地已下载目录中的价格资料并入库。"""
        province = str(payload.get("province") or payload.get("region") or "").strip() or None
        year = str(payload.get("year") or "").strip() or None
        force = bool(payload.get("force", False))
        return await _invoke(lambda: service.parse_downloaded(province=province, year=year, force=force))

    @app.post("/api/prices/parse", dependencies=[Depends(require_admin)])
    async def price_parse(payload: dict[str, Any] = Body(default_factory=dict)):
        """解析本地已下载目录中的价格文件入库。payload: {region?, year?, force?}"""
        from .price_extract import parse_file, supported_regions
        from .parse_prices import NETWORK_OF, iter_region_files

        region_filter = str(payload.get("region") or payload.get("province") or "").strip()
        crawl_base = payload.get("crawl_base") or os.getenv("SGCC_CRAWL_BASE", "")
        if not crawl_base:
            year_str = str(payload.get("year") or "").strip() or None
            return await _invoke(
                lambda: service.parse_downloaded(
                    province=region_filter or None,
                    year=year_str,
                    force=bool(payload.get("force", False)),
                )
            )
        year = int(payload.get("year") or 2026)
        regions = [region_filter] if region_filter else supported_regions()
        store = _price_store()
        results = []
        try:
            for region in regions:
                files = iter_region_files(Path(crawl_base), region, year)
                for path in files:
                    result = parse_file(path, region)
                    store.save_result(result, network=NETWORK_OF.get(region, "sgcc"))
                    results.append({
                        "file": path.name,
                        "region": region,
                        "month": result.month,
                        "status": result.status,
                        "rows": len(result.rows),
                        "errors": result.errors,
                    })
        finally:
            store.close()
        return {"ok": True, "parsed": len(results), "results": results}

    @app.post("/api/prices/parse-selected", dependencies=[Depends(require_admin)])
    async def price_parse_selected(payload: dict[str, Any] = Body(default_factory=dict)):
        """解析目录中所选的已下载文件入库。"""
        item_ids = [str(value) for value in payload.get("item_ids", []) if str(value)] if isinstance(payload.get("item_ids"), list) else []
        if not item_ids:
            raise HTTPException(status_code=400, detail="请至少选择一个文件")
        return await _invoke(lambda: service.parse_selected(item_ids))

    @app.get("/api/prices/files")
    def price_files():
        store = _price_store()
        try:
            raw_files = store.all_file_status()
            root = settings.download_dir.resolve()
            by_relative: dict[str, dict[str, Any]] = {}
            by_name: dict[str, dict[str, Any]] = {}
            for key, info in raw_files.items():
                normalized = str(key).replace("\\", "/")
                try:
                    rel = Path(key).resolve().relative_to(root).as_posix()
                    by_relative[rel] = info
                except (OSError, ValueError):
                    pass
                marker = "/downloads/"
                if marker in normalized:
                    by_relative.setdefault(normalized.split(marker, 1)[1], info)
                name = Path(normalized).name
                if name:
                    by_name.setdefault(name, info)
            return {"ok": True, "files": raw_files, "by_relative": by_relative, "by_name": by_name}
        finally:
            store.close()

    return app


app = create_app()


def main() -> None:
    settings = app.state.settings
    uvicorn.run(app, host=settings.host, port=settings.port, workers=1, access_log=True)


if __name__ == "__main__":
    main()
