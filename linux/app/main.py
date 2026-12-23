from __future__ import annotations

import hmac
import inspect
import json
import logging
import os
import tempfile
import zipfile
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from urllib.parse import quote

import uvicorn
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from . import __version__
from .catalog import CatalogStore, safe_name
from .config import Settings
from .scheduler import ScheduleController
from .service import AppService
from .green import GreenCollector, GreenStore, export_workbook
from .auth import AuthStore, SESSION_COOKIE, SESSION_MAX_AGE, render_captcha_svg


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
            item["local_url"] = f"/files/{quote(local, safe='/')}" if local else ""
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
    auth_secret = os.getenv("SGCC_AUTH_SECRET") or settings.admin_token or "sgcc-local-dev-secret"
    auth_store = AuthStore(settings.data_dir / "auth.db", auth_secret)
    auth_enabled = os.getenv("SGCC_AUTH_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}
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
        auth_store.close()

    app = FastAPI(title="95598 代理购电资料服务", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.service = service
    app.state.scheduler = schedule
    app.state.schedule = schedule
    app.state.green_schedule = green_schedule
    # Keep green data collection active for both uvicorn and embedded TestClient
    # callers; start() is idempotent and lifespan will stop it on shutdown.
    green_schedule.start()

    def require_admin(x_admin_token: str = Header(default="")) -> None:
        if settings.admin_token and not hmac.compare_digest(x_admin_token, settings.admin_token):
            raise HTTPException(status_code=401, detail="管理令牌错误")

    def current_user(request: Request) -> dict[str, Any] | None:
        token = request.cookies.get(SESSION_COOKIE, "")
        return auth_store.verify_token(token) if token else None

    def guard_page(request: Request) -> RedirectResponse | None:
        if not auth_enabled:
            return None
        if auth_store.user_count() == 0:
            return None  # 首次使用放行，方便注册首个账号
        if current_user(request) is None:
            return RedirectResponse(url=f"/login?next={request.url.path}", status_code=303)
        return None

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        if current_user(request):
            return RedirectResponse(url="/energy", status_code=303)
        if not AUTH_WEB_FILE.is_file():
            raise HTTPException(status_code=500, detail="登录页面缺失")
        return HTMLResponse(AUTH_WEB_FILE.read_text(encoding="utf-8"))

    @app.get("/register", response_class=HTMLResponse)
    def register_page(request: Request):
        if current_user(request):
            return RedirectResponse(url="/energy", status_code=303)
        return RedirectResponse(url="/login?mode=register", status_code=303)

    @app.get("/api/auth/captcha")
    def auth_captcha():
        captcha_id, code = auth_store.create_captcha()
        return {"captcha_id": captcha_id, "svg": render_captcha_svg(code)}

    def _check_captcha(payload: dict[str, Any]) -> None:
        if not auth_store.verify_captcha(str(payload.get("captcha_id", "")), str(payload.get("captcha", ""))):
            raise HTTPException(status_code=400, detail="验证码错误或已过期")

    def _set_session(response: Response, user: dict[str, Any]) -> None:
        response.set_cookie(SESSION_COOKIE, auth_store.issue_token(user), max_age=SESSION_MAX_AGE, httponly=True, samesite="lax")

    @app.post("/api/auth/send-code")
    def auth_send_code(payload: dict[str, Any] = Body(default_factory=dict)):
        try:
            result = auth_store.send_register_code(str(payload.get("account", "")))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        message = "验证码已发送，请查收" if result["sent"] else "发送通道未配置，验证码已在界面显示（开发模式）"
        return {"ok": True, "sent": result["sent"], "account_type": result["account_type"], "dev_code": result.get("dev_code"), "message": message}

    @app.post("/api/auth/register")
    def auth_register(payload: dict[str, Any] = Body(default_factory=dict)):
        _check_captcha(payload)
        account = str(payload.get("account", "")).strip()
        if not auth_store.verify_register_code(account, str(payload.get("code", ""))):
            raise HTTPException(status_code=400, detail="注册验证码错误或已过期")
        try:
            user = auth_store.create_user(account, str(payload.get("password", "")))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        from fastapi.responses import JSONResponse
        response = JSONResponse({"ok": True, "user": {"account": user["account"], "account_type": user["account_type"]}})
        _set_session(response, user)
        return response

    @app.post("/api/auth/login")
    def auth_login(payload: dict[str, Any] = Body(default_factory=dict)):
        _check_captcha(payload)
        user = auth_store.authenticate(str(payload.get("account", "")), str(payload.get("password", "")))
        if not user:
            raise HTTPException(status_code=401, detail="账号或密码错误")
        from fastapi.responses import JSONResponse
        response = JSONResponse({"ok": True, "user": {"account": user["account"], "account_type": user["account_type"]}})
        _set_session(response, user)
        return response

    @app.post("/api/auth/logout")
    def auth_logout():
        from fastapi.responses import JSONResponse
        response = JSONResponse({"ok": True})
        response.delete_cookie(SESSION_COOKIE)
        return response

    @app.get("/api/auth/me")
    def auth_me(request: Request):
        return {"ok": True, "user": current_user(request), "auth_enabled": auth_enabled, "needs_setup": auth_store.user_count() == 0}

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
<script>
window.addEventListener('message',function(e){
  if(e.origin!==window.location.origin||!e.data||e.data.type!=='heli-theme')return;
  var want=e.data.theme==='light'?'light':'dark';
  localStorage.setItem('compute-power-visual-theme',want);
  var shell=document.querySelector('.standalone-energy-shell');
  var btn=document.querySelector('.standalone-energy-theme');
  if(shell&&btn&&shell.getAttribute('data-theme')!==want){btn.click();}
});
</script></head>"""
        return HTMLResponse(html.replace("</head>", embed_patch, 1))

    @app.get("/", response_class=HTMLResponse)
    @app.get("/energy", response_class=HTMLResponse)
    def index(request: Request):
        denied = guard_page(request)
        if denied:
            return denied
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
        denied = guard_page(request)
        if denied:
            return denied
        if not LEGACY_WEB_FILE.is_file():
            raise HTTPException(status_code=404, detail="兼容管理页面缺失")
        return HTMLResponse(LEGACY_WEB_FILE.read_text(encoding="utf-8"))

    @app.get("/green", response_class=HTMLResponse)
    def green_index(request: Request):
        denied = guard_page(request)
        if denied:
            return denied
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

    @app.post("/api/export", dependencies=[Depends(require_admin)])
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

    @app.get("/files/{relative_path:path}")
    def file_download(relative_path: str):
        target = (settings.download_dir / relative_path).resolve()
        try:
            target.relative_to(settings.download_dir.resolve())
        except ValueError:
            raise HTTPException(status_code=400, detail="文件路径无效")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="文件不存在")
        return FileResponse(target, filename=target.name)

    # ---------------- 代理购电价格数据 ----------------

    def _price_store():
        from .prices import PriceStore

        return PriceStore(settings.data_dir / "prices.db")

    @app.get("/api/prices/summary")
    def price_summary():
        store = _price_store()
        try:
            return {"ok": True, **store.summary()}
        finally:
            store.close()

    def _price_map_payload(*, month: str = "", field: str = "price", usage_type1: str = "", voltage: str = ""):
        """Aggregate the multidimensional price table for map consumers."""
        from collections import defaultdict

        field_sources = {"price": "proxy_price", "peak": "proxy_high", "normal": "proxy_flat", "valley": "proxy_low"}
        if field not in field_sources:
            raise HTTPException(status_code=400, detail=f"不支持的价格指标：{field}")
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
                month = str(row.get("month") or "").strip()
                if not region or not month:
                    continue
                bucket = grouped[(region, month)]
                for output, source in field_sources.items():
                    value = row.get(source) if isinstance(row.get(source), (int, float)) and row.get(source) > 0 else None
                    if value is not None:
                        bucket[output].append(float(value))
            result: dict[str, dict[str, dict[str, float | int]]] = defaultdict(dict)
            for (region, month), values in grouped.items():
                item: dict[str, float | int] = {key: sum(items) / len(items) if items else 0 for key, items in values.items()}
                for key in field_sources:
                    item.setdefault(key, 0)
                item["subRegions"] = max((len(items) for items in values.values()), default=1)
                result[region][month] = item
            return {"ok": True, "data": result}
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
        return {"ok": True, "month": month, "field": field, "unit": "元/kWh", "defaults": {"usage_type1": usage_type1, "voltage": voltage}, "range": {"min": min(values) if values else 0, "max": max(values) if values else 0}, "regions": rows}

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

    @app.post("/api/prices/parse", dependencies=[Depends(require_admin)])
    async def price_parse(payload: dict[str, Any] = Body(default_factory=dict)):
        """解析本地已下载目录中的价格文件入库。payload: {region?, year?}"""
        from .price_extract import EXTRACTORS
        from .parse_prices import NETWORK_OF, SOURCE_DIRS, iter_region_files

        year = int(payload.get("year") or 2026)
        region_filter = str(payload.get("region") or "").strip()
        regions = [region_filter] if region_filter else list(EXTRACTORS)
        crawl_base = payload.get("crawl_base") or os.getenv("SGCC_CRAWL_BASE", "")
        if not crawl_base:
            raise HTTPException(status_code=400, detail="未配置爬取目录（SGCC_CRAWL_BASE）")
        store = _price_store()
        results = []
        try:
            for region in regions:
                files = iter_region_files(Path(crawl_base), region, year)
                for path in files:
                    from .price_extract import parse_file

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
            return {"ok": True, "files": store.all_file_status()}
        finally:
            store.close()

    return app


app = create_app()


def main() -> None:
    settings = app.state.settings
    uvicorn.run(app, host=settings.host, port=settings.port, workers=1, access_log=True)


if __name__ == "__main__":
    main()
