from __future__ import annotations

import concurrent.futures
import logging
import threading
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

from .catalog import CatalogStore, merge_scan_results
from .csg import CSGScanner
from .config import Settings
from .downloader import Downloader
from .scanner import Scanner


LOGGER = logging.getLogger(__name__)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class AppService:
    def __init__(
        self,
        settings: Settings,
        store: CatalogStore | None = None,
        scanner: Scanner | None = None,
        csg_scanner: CSGScanner | None = None,
        downloader: Downloader | None = None,
    ) -> None:
        self.settings = settings
        self.store = store or CatalogStore(settings.catalog_file, settings.download_dir, settings.report_file)
        self.scanner = scanner or Scanner(settings)
        self.csg_scanner = csg_scanner or CSGScanner(settings)
        self.downloader = downloader or Downloader(settings, self.store)
        self.download_after_scan = settings.download_after_scan
        self.lock = threading.RLock()
        self.scan_thread: threading.Thread | None = None
        self.download_thread: threading.Thread | None = None
        self.parse_thread: threading.Thread | None = None
        initial = self.store.snapshot()
        self.runtime: dict[str, Any] = {
            "phase": "idle",
            "message": "服务已启动。",
            "scan_running": False,
            "download_running": False,
            "parse_running": False,
            "scan_completed": 0,
            "scan_total": 32,
            "download_completed": 0,
            "download_total": 0,
            "parse_completed": 0,
            "parse_total": 0,
            "parse_parsed": 0,
            "parse_skipped": 0,
            "parse_failed": 0,
            "parse_message": "",
            "current_province": "",
            "current_item": "",
            "last_error": "",
            "counts": initial.get("summary", {}),
            "last_scan": initial.get("scanned_at", ""),
            "updated_at": now_iso(),
        }

    def _update(self, **values: Any) -> None:
        with self.lock:
            self.runtime.update(values)
            self.runtime["updated_at"] = now_iso()

    def status(self) -> dict[str, Any]:
        with self.lock:
            runtime = deepcopy(self.runtime)
        runtime.update({
            "ok": True,
        })
        return runtime

    def scan(self) -> dict[str, Any]:
        with self.lock:
            if self.scan_thread and self.scan_thread.is_alive():
                return {"ok": False, "message": "扫描任务正在运行。"}
            self.runtime.update({
                "phase": "scanning",
                "message": "正在从 95598 获取各省代理购电目录…",
                "scan_running": True,
                "scan_completed": 0,
                "scan_total": 32,
                "current_province": "",
                "last_error": "",
                "updated_at": now_iso(),
            })
            self.scan_thread = threading.Thread(target=self._scan_worker, name="sgcc-scan", daemon=True)
            self.scan_thread.start()
        return {"ok": True, "message": "扫描任务已启动。"}

    def _scan_progress(self, completed: int, total: int, result: dict[str, Any]) -> None:
        province = str(result.get("province") or "")
        count = len(result.get("items") or [])
        self._update(
            scan_completed=completed,
            scan_total=32,
            current_province=province,
            message=f"正在扫描 {province}：读取 {count} 条资料（{completed}/32）",
        )

    def _csg_scan_progress(self, completed: int, total: int, result: dict[str, Any]) -> None:
        self._scan_progress(27 + completed, 27 + total, result)

    def _scan_worker(self) -> None:
        try:
            scan_errors: list[str] = []
            try:
                sgcc = self.scanner.scan(self._scan_progress)
            except Exception as exc:
                sgcc = {"schema_version": "1.0", "source": "95598.cn", "results": []}
                scan_errors.append(f"国家电网扫描失败：{exc}")
                LOGGER.exception("sgcc catalog scan failed")
            try:
                csg = self.csg_scanner.scan(self._csg_scan_progress)
                fresh = {
                    **sgcc,
                    "source": "国家电网 + 南方电网",
                    "results": list(sgcc.get("results") or []) + list(csg.get("results") or []),
                    "csg_scanned_at": csg.get("scanned_at", ""),
                }
            except Exception as exc:
                scan_errors.append(f"南方电网扫描失败：{exc}")
                LOGGER.exception("csg catalog scan failed")
                fresh = {**sgcc, "source": "国家电网 + 南方电网", "results": list(sgcc.get("results") or [])}
            if scan_errors:
                fresh["errors"] = scan_errors
            fresh_item_total = sum(len(x.get("items") or []) for x in fresh.get("results", []))
            if fresh_item_total == 0:
                raise RuntimeError("本次扫描没有返回任何资料，已保留上一次有效目录")
            previous = self.store.load()
            merged = merge_scan_results(previous, fresh)
            item_total = sum(len(x.get("items") or []) for x in merged.get("results", []))
            stale_count = sum(bool(x.get("stale")) for x in merged.get("results", []))
            snapshot = self.store.save(merged)
            message = f"目录扫描完成：共 {item_total} 条资料。"
            if stale_count or scan_errors:
                details = []
                if stale_count:
                    details.append(f"{stale_count} 个省份沿用上次目录")
                details.extend(scan_errors)
                message = f"目录扫描部分完成：共 {item_total} 条资料；" + "；".join(details)
            self._update(
                phase="warning" if stale_count or scan_errors else "complete",
                message=message,
                scan_running=False,
                scan_completed=len(merged.get("results", [])),
                scan_total=len(merged.get("results", [])),
                current_province="",
                counts=snapshot.get("summary", {}),
                last_scan=snapshot.get("scanned_at", ""),
            )
            LOGGER.info("catalog scan completed: %s items", item_total)
            if self.download_after_scan:
                self.download_missing()
        except Exception as exc:
            LOGGER.exception("catalog scan failed")
            self._update(
                phase="error",
                message=f"目录扫描失败：{exc}",
                scan_running=False,
                current_province="",
                last_error=str(exc),
            )

    def download_item(self, item_id: str) -> dict[str, Any]:
        if self.download_thread and self.download_thread.is_alive():
            return {"ok": False, "message": "下载任务正在运行。"}
        item = self.store.get_item(item_id)
        if item is None:
            return {"ok": False, "message": "没有找到该资料。"}
        if item.get("local_status") == "acquired":
            return {"ok": False, "message": "该资料已在本地。"}
        return self._start_download([item])

    def download_selected(self, item_ids: list[str]) -> dict[str, Any]:
        if self.download_thread and self.download_thread.is_alive():
            return {"ok": False, "message": "已有下载任务运行中"}
        items = []
        seen: set[str] = set()
        for item_id in item_ids:
            if item_id in seen:
                continue
            seen.add(item_id)
            item = self.store.get_item(item_id)
            if item and item.get("downloadable") and item.get("local_status") != "acquired":
                items.append(item)
        if not items:
            return {"ok": True, "message": "所选文件均已获取", "count": 0}
        return self._start_download(items)

    def parse_selected(self, item_ids: list[str]) -> dict[str, Any]:
        """解析所选已下载文件中的代理购电价格数据并入库。"""
        from .price_extract import extractor_for_region, parse_file
        from .prices import PriceStore

        items = []
        seen: set[str] = set()
        for iid in item_ids:
            if iid in seen:
                continue
            seen.add(iid)
            item = self.store.get_item(iid)
            if item:
                items.append(item)
        if not items:
            return {"ok": False, "message": "没有找到所选资料。"}

        store = PriceStore(self.settings.resolved_price_db_target)
        results = []
        parsed = skipped = failed = 0
        try:
            for item in items:
                title = str(item.get("title") or "")
                local_file = str(item.get("local_file") or "")
                province = str(item.get("province") or "")
                fmt = str(item.get("format") or item.get("type") or "").lower()
                entry = {"item_id": item.get("item_id"), "title": title, "province": province}
                if not local_file or item.get("local_status") != "acquired":
                    entry.update(status="skipped", reason="文件尚未下载")
                    skipped += 1
                elif extractor_for_region(province) is None:
                    entry.update(status="skipped", reason=f"暂无 {province} 的解析模板")
                    skipped += 1
                elif fmt not in ("pdf", "image", "png", "jpg", "jpeg"):
                    entry.update(status="skipped", reason=f"暂不支持 {fmt or '该'} 格式")
                    skipped += 1
                else:
                    source = (self.settings.download_dir / local_file).resolve()
                    try:
                        source.relative_to(self.settings.download_dir.resolve())
                    except ValueError:
                        source = None
                    if source is None or not source.is_file():
                        entry.update(status="failed", reason="本地文件不存在")
                        failed += 1
                    else:
                        result = parse_file(source, province)
                        store.save_result(result, network=str(item.get("network") or "sgcc"))
                        entry.update(
                            status=result.status,
                            month=result.month,
                            rows=len(result.rows),
                            reason="；".join(result.errors[:2]) if result.errors else "",
                        )
                        if result.status == "failed":
                            failed += 1
                        else:
                            parsed += 1
                results.append(entry)
        finally:
            store.close()
        message = f"解析完成：成功 {parsed}，跳过 {skipped}，失败 {failed}。"
        LOGGER.info("parse selected: %s", message)
        return {"ok": True, "message": message, "parsed": parsed, "skipped": skipped, "failed": failed, "results": results}

    def parse_downloaded(
        self,
        province: str | None = None,
        year: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """后台增量解析本地已下载目录中的代理购电价格资料并入库。"""
        from .price_extract import extractor_for_region
        from .prices import PriceStore

        with self.lock:
            if self.parse_thread and self.parse_thread.is_alive():
                return {"ok": False, "message": "价格解析任务正在运行。", "started": False}

        snapshot = self.store.snapshot()
        store = PriceStore(self.settings.resolved_price_db_target)
        try:
            existing_files = store.all_file_status()
        finally:
            store.close()

        province_filter = (province or "").strip()
        year_filter = (year or "").strip()
        root_dir = self.settings.download_dir.resolve()
        targets: list[dict[str, Any]] = []
        skipped_already = 0
        skipped_unsupported = 0

        from .price_extract import IMAGE_EXTENSIONS, detect_month

        # 统计已有文本 PDF 成功入库的 (region, month)，用于跳过同省同月冗余图片副本
        success_pdf_rm: set[tuple[str, str]] = set()
        for src_path, info in existing_files.items():
            if (
                info.get("status") == "success"
                and int(info.get("row_count") or 0) > 0
                and Path(src_path).suffix.lower() == ".pdf"
                and info.get("region")
                and info.get("month")
            ):
                success_pdf_rm.add((str(info["region"]), str(info["month"])))

        for group in snapshot.get("provinces", []):
            prov_name = str(group.get("province") or "")
            if province_filter and province_filter not in prov_name:
                continue
            for item in group.get("items", []):
                if item.get("local_status") != "acquired" or not item.get("local_file"):
                    continue
                fmt = str(item.get("format") or item.get("type") or "").lower()
                if fmt not in ("pdf", "image", "png", "jpg", "jpeg"):
                    continue
                if year_filter:
                    haystack = f"{item.get('title') or ''} {item.get('publish_time') or ''}"
                    if year_filter not in haystack:
                        continue
                item_prov = str(item.get("province") or prov_name)
                if extractor_for_region(item_prov, fmt=fmt) is None:
                    skipped_unsupported += 1
                    continue
                source = (self.settings.download_dir / str(item["local_file"])).resolve()
                try:
                    source.relative_to(root_dir)
                except ValueError:
                    continue
                if not source.is_file():
                    continue
                prev = existing_files.get(str(source))
                if not force and prev:
                    if prev.get("status") == "success" and int(prev.get("row_count") or 0) > 0:
                        skipped_already += 1
                        continue
                    if prev.get("status") == "skipped":
                        skipped_already += 1
                        continue
                # 同省同月已有文本 PDF 成功入库时，跳过图片副本
                if not force and source.suffix.lower() in IMAGE_EXTENSIONS:
                    item_month = detect_month(str(item.get("title") or ""), source.name)
                    if item_month and (item_prov, item_month) in success_pdf_rm:
                        skipped_already += 1
                        continue
                targets.append({
                    "item_id": item.get("item_id"),
                    "title": str(item.get("title") or source.name),
                    "province": item_prov,
                    "network": str(item.get("network") or group.get("network") or "sgcc"),
                    "source": source,
                })

        # 优先解析文本 PDF，再解析图片文件
        targets.sort(key=lambda t: (1 if Path(t["source"]).suffix.lower() in IMAGE_EXTENSIONS else 0, str(t["source"])))

        if not targets:
            msg = f"没有待解析的新资料（已入库 {skipped_already} 份，暂不支持模板 {skipped_unsupported} 份）。"
            self._update(
                parse_running=False,
                parse_completed=0,
                parse_total=0,
                parse_message=msg,
            )
            return {
                "ok": True,
                "started": False,
                "count": 0,
                "skipped_already": skipped_already,
                "skipped_unsupported": skipped_unsupported,
                "message": msg,
            }

        with self.lock:
            if self.parse_thread and self.parse_thread.is_alive():
                return {"ok": False, "message": "价格解析任务正在运行。", "started": False}
            self.runtime.update({
                "parse_running": True,
                "parse_completed": 0,
                "parse_total": len(targets),
                "parse_parsed": 0,
                "parse_skipped": skipped_already + skipped_unsupported,
                "parse_failed": 0,
                "parse_message": f"正在解析 {len(targets)} 份已下载价格资料…",
                "updated_at": now_iso(),
            })
            self.parse_thread = threading.Thread(
                target=self._parse_worker,
                args=(targets, skipped_already + skipped_unsupported),
                name="sgcc-parse",
                daemon=True,
            )
            self.parse_thread.start()
        return {
            "ok": True,
            "started": True,
            "count": len(targets),
            "skipped_already": skipped_already,
            "skipped_unsupported": skipped_unsupported,
            "message": f"已启动后台解析：待处理 {len(targets)} 份资料。",
        }

    def _parse_worker(self, targets: list[dict[str, Any]], initial_skipped: int = 0) -> None:
        from .price_extract import parse_file
        from .prices import PriceStore

        parsed = failed = completed = 0
        total = len(targets)
        store = PriceStore(self.settings.resolved_price_db_target)
        try:
            for target in targets:
                completed += 1
                title = str(target["title"])
                province = str(target["province"])
                source = Path(target["source"])
                try:
                    result = parse_file(source, province)
                    store.save_result(result, network=str(target.get("network") or "sgcc"))
                    if result.status == "failed":
                        failed += 1
                    else:
                        parsed += 1
                except Exception as exc:
                    failed += 1
                    LOGGER.warning("解析失败 %s：%s", source.name, exc)
                self._update(
                    parse_completed=completed,
                    parse_total=total,
                    parse_parsed=parsed,
                    parse_skipped=initial_skipped,
                    parse_failed=failed,
                    parse_message=f"正在解析 {province}（{completed}/{total}）：成功 {parsed}，失败 {failed} · {title}",
                )
            self._update(
                parse_running=False,
                parse_completed=completed,
                parse_total=total,
                parse_parsed=parsed,
                parse_skipped=initial_skipped,
                parse_failed=failed,
                parse_message=f"价格解析完成：成功 {parsed} 份，失败 {failed} 份，跳过 {initial_skipped} 份。",
            )
            LOGGER.info("background parse completed: parsed=%s failed=%s skipped=%s", parsed, failed, initial_skipped)
        except Exception as exc:
            LOGGER.exception("background parse failed")
            self._update(
                parse_running=False,
                parse_message=f"价格解析任务出错：{exc}",
            )
        finally:
            store.close()

    def download_missing(self, province: str | None = None, network: str | None = None) -> dict[str, Any]:
        if self.download_thread and self.download_thread.is_alive():
            return {"ok": False, "message": "下载任务正在运行。"}
        snapshot = self.store.snapshot()
        items = [
            item
            for group in snapshot.get("provinces", [])
            if not province or province in str(group.get("province", ""))
            if not network or str(group.get("network") or "sgcc").lower() == network.lower()
            for item in group.get("items", [])
            if item.get("downloadable") and item.get("local_status") != "acquired"
        ]
        if not items:
            return {"ok": False, "message": "没有待下载资料。"}
        return self._start_download(items)

    def _start_download(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        with self.lock:
            if self.download_thread and self.download_thread.is_alive():
                return {"ok": False, "message": "下载任务正在运行。"}
            self.runtime.update({
                "phase": "downloading",
                "message": f"准备下载 {len(items)} 条资料…",
                "download_running": True,
                "download_completed": 0,
                "download_total": len(items),
                "current_item": "",
                "last_error": "",
                "updated_at": now_iso(),
            })
            self.download_thread = threading.Thread(target=self._download_worker, args=(items,), name="sgcc-download", daemon=True)
            self.download_thread.start()
        return {"ok": True, "message": f"已开始下载 {len(items)} 条资料。"}

    def _download_worker(self, items: list[dict[str, Any]]) -> None:
        success = failed = completed = 0
        try:
            csg_urls = {
                str(item.get("url") or "")
                for item in items
                if str(item.get("network") or "").lower() == "csg"
                and str(item.get("format") or item.get("type") or "").lower() in {"html", "htm"}
            }
            csg_items = [item for item in items if str(item.get("url") or "") in csg_urls]
            remaining_items = [item for item in items if str(item.get("url") or "") not in csg_urls]
            if csg_items:
                from .csg import download_html_documents

                def csg_progress(index: int, total: int, record: dict[str, Any]) -> None:
                    nonlocal success, failed, completed
                    completed += 1
                    if record.get("status") == "acquired":
                        success += 1
                    else:
                        failed += 1
                    self.store.update_download(record)
                    self._update(
                        download_completed=completed,
                        current_item=str(record.get("title") or ""),
                        message=f"保存南网公告 {index}/{total}：成功 {success}，失败 {failed}",
                    )

                download_html_documents(csg_items, self.settings, csg_progress)
            with concurrent.futures.ThreadPoolExecutor(max_workers=self.settings.download_workers) as executor:
                futures = {executor.submit(self.downloader.download_item, item): item for item in remaining_items}
                for future in concurrent.futures.as_completed(futures):
                    completed += 1
                    item = futures[future]
                    try:
                        record = future.result()
                    except Exception as exc:
                        record = {"status": "failed", "error": str(exc)}
                    if record.get("status") == "acquired":
                        success += 1
                    else:
                        failed += 1
                    self._update(
                        download_completed=completed,
                        current_item=str(item.get("title") or ""),
                        message=f"下载进度 {completed}/{len(items)}：成功 {success}，失败 {failed}",
                    )
            self._update(
                phase="complete" if not failed else "download_complete",
                message=f"下载完成：成功 {success}，失败 {failed}。",
                download_running=False,
                current_item="",
                counts=self.store.snapshot().get("summary", {}),
            )
            if success > 0:
                try:
                    self.parse_downloaded(force=False)
                except Exception:
                    LOGGER.exception("auto parse after download failed")
        except Exception as exc:
            LOGGER.exception("download job failed")
            self._update(
                phase="error",
                message=f"下载任务失败：{exc}",
                download_running=False,
                current_item="",
                last_error=str(exc),
            )
