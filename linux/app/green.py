from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

LOGGER = logging.getLogger(__name__)


def _value(item: dict[str, Any], *names: str, default: Any = "") -> Any:
    for name in names:
        if name in item and item[name] not in (None, ""):
            return item[name]
    return default


SCHEMA = """
CREATE TABLE IF NOT EXISTS green_trade (
  trade_date TEXT NOT NULL, province TEXT NOT NULL, avg5 REAL, avg10 REAL,
  avg_price REAL, high_price REAL, low_price REAL, volume REAL, change_value REAL,
  kline_type TEXT NOT NULL DEFAULT '', fetched_at TEXT NOT NULL,
  PRIMARY KEY (trade_date, province, kline_type)
);
CREATE TABLE IF NOT EXISTS green_listing (
  listing_id TEXT PRIMARY KEY, project_name TEXT, province TEXT, project_type TEXT,
  certificate_type TEXT, production_month TEXT, price REAL, quantity REAL,
  remaining_quantity REAL, listed_at TEXT, seller TEXT, seller_id TEXT,
  fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS green_purchase (
  record_id TEXT PRIMARY KEY, buyer TEXT, project_type TEXT, quantity REAL,
  unit_price REAL, contact TEXT, phone TEXT, production_date TEXT,
  remark TEXT, published_at TEXT, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS green_summary (
  key TEXT PRIMARY KEY, value TEXT NOT NULL, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS green_flow (
  year TEXT NOT NULL, direction TEXT NOT NULL, province TEXT NOT NULL,
  month TEXT NOT NULL, quantity REAL, price REAL, annual_quantity REAL,
  rank TEXT, fetched_at TEXT NOT NULL,
  PRIMARY KEY (year, direction, province, month)
);
CREATE TABLE IF NOT EXISTS green_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL,
  finished_at TEXT, status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
  trade_rows INTEGER NOT NULL DEFAULT 0, listing_rows INTEGER NOT NULL DEFAULT 0,
  flow_rows INTEGER NOT NULL DEFAULT 0
);
"""


class GreenStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def replace_trade(self, rows: list[dict[str, Any]]) -> int:
        for row in rows:
            self.conn.execute("""INSERT OR REPLACE INTO green_trade
              (trade_date,province,avg5,avg10,avg_price,high_price,low_price,volume,change_value,kline_type,fetched_at)
              VALUES (?,?,?,?,?,?,?,?,?,?,?)""", tuple(row.get(k) for k in (
                "trade_date", "province", "avg5", "avg10", "avg_price", "high_price", "low_price", "volume", "change_value", "kline_type", "fetched_at")))
        self.conn.commit()
        return len(rows)

    def replace_listing(self, rows: list[dict[str, Any]]) -> int:
        for row in rows:
            self.conn.execute("""INSERT OR REPLACE INTO green_listing
              (listing_id,project_name,province,project_type,certificate_type,production_month,price,quantity,remaining_quantity,listed_at,seller,seller_id,fetched_at)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", tuple(row.get(k) for k in (
                "listing_id", "project_name", "province", "project_type", "certificate_type", "production_month", "price", "quantity", "remaining_quantity", "listed_at", "seller", "seller_id", "fetched_at")))
        self.conn.commit()
        return len(rows)

    def replace_flow(self, rows: list[dict[str, Any]]) -> int:
        for row in rows:
            self.conn.execute("""INSERT OR REPLACE INTO green_flow
              (year,direction,province,month,quantity,price,annual_quantity,rank,fetched_at)
              VALUES (?,?,?,?,?,?,?,?,?)""", tuple(row.get(k) for k in (
                "year", "direction", "province", "month", "quantity", "price", "annual_quantity", "rank", "fetched_at")))
        self.conn.commit()
        return len(rows)

    def replace_summary(self, values: dict[str, Any], fetched_at: str) -> None:
        for key, value in values.items():
            self.conn.execute("INSERT OR REPLACE INTO green_summary(key,value,fetched_at) VALUES (?,?,?)", (key, json.dumps(value, ensure_ascii=False), fetched_at))
        self.conn.commit()

    def rows(self, table: str, limit: int = 500) -> list[dict[str, Any]]:
        if table not in {"green_trade", "green_purchase", "green_listing", "green_flow", "green_summary"}:
            raise ValueError("invalid table")
        order = {"green_trade": "trade_date DESC, province", "green_purchase": "published_at DESC", "green_listing": "listed_at DESC", "green_flow": "year DESC, direction, province, month", "green_summary": "key"}[table]
        return [dict(r) for r in self.conn.execute(f"SELECT * FROM {table} ORDER BY {order} LIMIT ?", (limit,)).fetchall()]

    def latest(self) -> dict[str, Any]:
        def count(table: str) -> int:
            return int(self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        fetched = self.conn.execute("SELECT MAX(finished_at) FROM green_runs WHERE status='success'").fetchone()[0]
        summary = {}
        for row in self.conn.execute("SELECT key,value FROM green_summary ORDER BY key").fetchall():
            try:
                summary[row["key"]] = json.loads(row["value"])
            except (TypeError, json.JSONDecodeError):
                summary[row["key"]] = row["value"]
        return {"trade_rows": count("green_trade"), "purchase_rows": count("green_purchase"), "listing_rows": count("green_listing"), "flow_rows": count("green_flow"), "fetched_at": fetched or "", "summary": summary}

    def replace_purchase(self, rows: list[dict[str, Any]]) -> int:
        for row in rows:
            self.conn.execute("""INSERT OR REPLACE INTO green_purchase
              (record_id,buyer,project_type,quantity,unit_price,contact,phone,production_date,remark,published_at,fetched_at)
              VALUES (?,?,?,?,?,?,?,?,?,?,?)""", tuple(row.get(k) for k in ("record_id","buyer","project_type","quantity","unit_price","contact","phone","production_date","remark","published_at","fetched_at")))
        self.conn.commit()
        return len(rows)


class GreenCollector:
    def __init__(self, store: GreenStore, legacy_base: str, power_base: str, timeout: int = 30):
        self.store = store
        self.legacy_base = legacy_base.rstrip("/")
        self.power_base = power_base.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "sgcc-proxy-power/1.1", "Content-Type": "application/json", "Accept": "application/json"})

    def _post(self, url: str, payload: dict[str, Any]) -> Any:
        response = self.session.post(url, json=payload, timeout=self.timeout)
        response.raise_for_status()
        body = response.json()
        return body.get("data", body) if isinstance(body, dict) else body

    def collect(self, year: str = "") -> dict[str, Any]:
        started = datetime.now().astimezone().isoformat(timespec="seconds")
        run_id = self.store.conn.execute("INSERT INTO green_runs(started_at,status) VALUES (?,?)", (started, "running")).lastrowid
        fetched = started
        try:
            trade = self._collect_trade(year, fetched)
            purchase = self._collect_purchase(fetched)
            listing = self._collect_listing(fetched)
            flow = self._collect_flow(year or str(datetime.now().year), fetched)
            self._collect_summary(year or str(datetime.now().year), fetched)
            finished = datetime.now().astimezone().isoformat(timespec="seconds")
            self.store.conn.execute("UPDATE green_runs SET finished_at=?,status=?,message=?,trade_rows=?,listing_rows=?,flow_rows=? WHERE id=?", (finished, "success", "采集完成", trade, listing, flow, run_id))
            self.store.conn.commit()
            return {"ok": True, "trade_rows": trade, "purchase_rows": purchase, "listing_rows": listing, "flow_rows": flow, "fetched_at": finished}
        except Exception as exc:
            LOGGER.exception("green data collection failed")
            finished = datetime.now().astimezone().isoformat(timespec="seconds")
            self.store.conn.execute("UPDATE green_runs SET finished_at=?,status=?,message=? WHERE id=?", (finished, "failed", str(exc), run_id))
            self.store.conn.commit()
            return {"ok": False, "message": str(exc), **self.store.latest()}

    def _collect_trade(self, year: str, fetched: str) -> int:
        provinces = self._post(f"{self.legacy_base}/greenTradeCommon/listProvice", {})
        names = [str(_value(x, "geogrregionname", "provinceName", "name")) for x in (provinces or []) if isinstance(x, dict)]
        rows: list[dict[str, Any]] = []
        for province in names:
            data = self._post(f"{self.legacy_base}/homeData/greenHomeData/queryDataByYear", {"productYear": year, "tradeYear": year, "dataType": 0, "provinceName": province})
            for item in data or []:
                if not isinstance(item, dict):
                    continue
                rows.append({"trade_date": _value(item, "date", "dateStr", "tradeDate"), "province": _value(item, "provinceName", "province", default=province), "avg5": _value(item, "mA5", "avg5"), "avg10": _value(item, "mA10", "avg10"), "avg_price": _value(item, "avgPrice", "averagePrice", "price"), "high_price": _value(item, "maxPrice", "highPrice"), "low_price": _value(item, "minPrice", "lowPrice"), "volume": _value(item, "totalNum", "tradeNum", "volume", "quantity"), "change_value": _value(item, "chainBase", "changeValue", "change"), "kline_type": _value(item, "klineType", "dataType", default="day"), "fetched_at": fetched})
        return self.store.replace_trade(rows)

    def _collect_listing(self, fetched: str) -> int:
        rows: list[dict[str, Any]] = []
        page = 1
        while page <= 200:
            data = self._post(f"{self.legacy_base}/greenHangBrand/wxQueryHangBrandList", {"page": page, "size": 100})
            records = data.get("records", []) if isinstance(data, dict) else []
            if not records:
                break
            for item in records:
                if not isinstance(item, dict):
                    continue
                unique = "|".join(str(_value(item, *keys, default="")) for keys in (("participantid", "sellerId"), ("projectCode",), ("productDate", "powerProductionMonth"), ("price",), ("sfQrTime", "createTime", "hangTime")))
                listing_id = str(_value(item, "id", "hangId", default=unique))
                rows.append({"listing_id": listing_id, "project_name": _value(item, "projectName", "name"), "province": _value(item, "geogrregionname", "provinceName", "province"), "project_type": _value(item, "projecttype", "projectType"), "certificate_type": _value(item, "greenType", "certificateType", "subsidyType"), "production_month": _value(item, "productDate", "powerProductionMonth", "productionMonth"), "price": _value(item, "price"), "quantity": _value(item, "greenNum", "quantity", "hangNum"), "remaining_quantity": _value(item, "syGreenNum", "surplusNum", "remainingQuantity"), "listed_at": _value(item, "sfQrTime", "createTime", "hangTime", "publishTime"), "seller": _value(item, "participantname", "sellerName", "companyName"), "seller_id": _value(item, "participantid", "sellerId"), "fetched_at": fetched})
            if len(records) < 100:
                break
            page += 1
        return self.store.replace_listing(rows)

    def _collect_purchase(self, fetched: str) -> int:
        rows: list[dict[str, Any]] = []
        page = 1
        while page <= 200:
            data = self._post(f"{self.legacy_base}/greenPurchase/findListAll", {"page": page, "size": 100})
            records = data.get("records", []) if isinstance(data, dict) else []
            if not records:
                break
            for item in records:
                if not isinstance(item, dict):
                    continue
                rows.append({"record_id": str(_value(item, "id", default=f"{page}-{len(rows)}")), "buyer": _value(item, "memberName", "buyerName"), "project_type": _value(item, "projectType"), "quantity": _value(item, "number", "quantity"), "unit_price": _value(item, "unitPrice", "price"), "contact": _value(item, "userName", "contact"), "phone": _value(item, "vendorPhone", "phone"), "production_date": _value(item, "productDate", "productionDate"), "remark": _value(item, "remerk", "remark"), "published_at": _value(item, "fbTime", "publishTime"), "fetched_at": fetched})
            if len(records) < 100:
                break
            page += 1
        return self.store.replace_purchase(rows)

    def _collect_summary(self, year: str, fetched: str) -> None:
        labels = {
            "totalInventory": "绿证库存总量",
            "greenListing": "挂牌在售数量",
            "hfThisMonth": "本月核发量",
            "hfAnnualCumulative": "年度核发累计",
            "traderThisMonth": "本月交易量",
            "traderAnnualCumulative": "年度交易累计",
            "avgThisMonth": "本月参考均价",
            "avgAnnualCumulative": "年度参考均价",
        }
        try:
            data = self._post(f"{self.power_base}/queryTitleStatics", {"years": year})
        except Exception:
            LOGGER.exception("gz summary collection failed")
            return
        if not isinstance(data, dict):
            return
        values = {label: data.get(key) for key, label in labels.items() if data.get(key) not in (None, "")}
        if values:
            self.store.replace_summary(values, fetched)

    def _collect_flow(self, year: str, fetched: str) -> int:
        rows: list[dict[str, Any]] = []
        for direction, endpoint in (("流入", "queryInProvincialFlowDirection"), ("流出", "queryOutProvincialFlowDirection")):
            data = self._post(f"{self.power_base}/{endpoint}", {"years": year})
            values = data if isinstance(data, list) else data.get("records", data.get("list", [])) if isinstance(data, dict) else []
            for item in values or []:
                if not isinstance(item, dict):
                    continue
                province = _value(item, "province", "provinceName", "regionName", default=item.get("provinceCode", ""))
                rank = _value(item, "rankingLevel", "rank", "rankName")
                annual = _value(item, "quantity", "total", "yearQuantity", "annualQuantity")
                quantities = item.get("flowQuantity") if isinstance(item.get("flowQuantity"), list) else []
                prices = item.get("flowPrice") if isinstance(item.get("flowPrice"), list) else []
                price_by_month = {p.get("month"): p.get("quotaValue") for p in prices if isinstance(p, dict)}
                if quantities:
                    for quota in quantities:
                        if not isinstance(quota, dict):
                            continue
                        rows.append({"year": str(_value(quota, "year", default=year)), "direction": direction, "province": province, "month": _value(quota, "month", "monthName"), "quantity": quota.get("quotaValue"), "price": price_by_month.get(quota.get("month")), "annual_quantity": annual, "rank": rank, "fetched_at": fetched})
                else:
                    rows.append({"year": year, "direction": direction, "province": province, "month": _value(item, "month", "monthName"), "quantity": _value(item, "quantity", "greenQuantity", "certNum"), "price": _value(item, "price", "referencePrice"), "annual_quantity": annual, "rank": rank, "fetched_at": fetched})
        return self.store.replace_flow(rows)


def export_workbook(store: GreenStore) -> Path:
    from openpyxl import Workbook
    wb = Workbook()
    first = wb.active
    first.title = "采集概览"
    latest = store.latest()
    first.append(["指标", "值"])
    for key, value in latest.items():
        first.append([key, value])
    sheets = [("交易行情", "green_trade"), ("绿证求购动态", "green_purchase"), ("实时挂牌", "green_listing"), ("广州分省流向", "green_flow")]
    for title, table in sheets:
        ws = wb.create_sheet(title)
        rows = store.rows(table, 200000)
        if not rows:
            ws.append(["暂无数据"])
            continue
        headers = list(rows[0])
        ws.append(headers)
        for row in rows:
            ws.append([row.get(h, "") for h in headers])
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
    handle, path = tempfile.mkstemp(prefix="绿证绿电数据-", suffix=".xlsx")
    os.close(handle)
    Path(path).unlink(missing_ok=True)
    wb.save(path)
    return Path(path)
