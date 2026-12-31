from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .price_db import AGENT_ENERGY_PRICE_FIELDS, DEFAULT_UNIT, PriceDB

DIMENSION_FIELDS = ["region", "month", "usage_type1", "usage_type2", "voltage_level"]

# 与《各省代理购电价格_合并.xlsx》保持一致的 26 个数值字段（内部名为英文）。
VALUE_FIELDS = [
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
    "demand_price",
    "capacity_price",
]

ROW_FIELDS = DIMENSION_FIELDS + VALUE_FIELDS

# 导出/展示用的中文表头，顺序与合并表一致。
EXPORT_HEADERS = [
    ("region", "地区"),
    ("month", "月份"),
    ("usage_type1", "用电类型一"),
    ("usage_type2", "用电类型二"),
    ("voltage_level", "电压等级"),
    ("proxy_price", "代理购电价格"),
    ("proxy_sharp", "代理购电价格-尖峰时段"),
    ("proxy_high", "代理购电价格-高峰时段"),
    ("proxy_flat", "代理购电价格-平时段"),
    ("proxy_low", "代理购电价格-低谷时段"),
    ("proxy_deep", "代理购电价格-深谷时段"),
    ("proxy_month_avg", "代理购电价格-当月平均购电价格"),
    ("proxy_capacity_comp", "代理购电价格-容量补偿电价"),
    ("proxy_history_dev", "代理购电价格-历史偏差电费折价"),
    ("loss_fee", "上网环节线损费用"),
    ("loss_sharp", "上网环节线损电价-尖峰时段"),
    ("loss_high", "上网环节线损电价-高峰时段"),
    ("loss_flat", "上网环节线损电价-平时段"),
    ("loss_low", "上网环节线损电价-低谷时段"),
    ("loss_deep", "上网环节线损电价-深谷时段"),
    ("transmission_price", "电度输配电价"),
    ("system_run_fee", "系统运行费用"),
    ("gov_fund", "政府性基金及附加"),
    ("other_fee", "其它"),
    ("total_sharp", "尖峰时段"),
    ("total_high", "高峰时段"),
    ("total_flat", "平时段"),
    ("total_low", "低谷时段"),
    ("total_deep", "深谷时段"),
    ("demand_price", "需量电价"),
    ("capacity_price", "容量电价"),
]

# 电压等级写法归一化（保留原文展示，归一值用于筛选）。
VOLTAGE_ALIASES = {
    "不满1千伏": "不满1千伏",
    "不满1kv": "不满1千伏",
    "1～10千伏": "1-10千伏",
    "1-10千伏": "1-10千伏",
    "1～10（20）千伏": "1-10（20）千伏",
    "1-10(20)千伏": "1-10（20）千伏",
    "1-10（20）千伏": "1-10（20）千伏",
    "1~10(20)千伏": "1-10（20）千伏",
    "1~10（20）千伏": "1-10（20）千伏",
    "10千伏": "1-10千伏",
    "35千伏": "35千伏",
    "35～110千伏": "35-110千伏",
    "35-110千伏": "35-110千伏",
    "35千伏及以上": "35千伏及以上",
    "110千伏": "110千伏",
    "110（66）千伏": "110（66）千伏",
    "110～220千伏": "110-220千伏",
    "110千伏及以上": "110千伏及以上",
    "220千伏": "220千伏",
    "220千伏及以上": "220千伏及以上",
    "220（330）千伏": "220（330）千伏",
    "330千伏": "330千伏",
    "66千伏": "66千伏",
}


def normalize_voltage(value: str) -> str:
    text = re.sub(r"\s+", "", str(value or ""))
    text = text.replace("～", "-").replace("~", "-").replace("—", "-").replace("（", "(").replace("）", ")")
    for src, dst in VOLTAGE_ALIASES.items():
        if text == src.replace("～", "-").replace("（", "(").replace("）", ")"):
            return dst
    # 兜底：截断的"220千伏及"之类按前缀匹配
    for suffix in ("及以上", "以下"):
        for src, dst in VOLTAGE_ALIASES.items():
            base = src.replace("～", "-").replace("（", "(").replace("）", ")")
            if base.endswith(suffix) and text == base[: -len(suffix)] + suffix[: len(text) - (len(base) - len(suffix))]:
                return dst
    if text in {"220千伏及", "220千伏及以"}:
        return "220千伏及以上"
    return str(value or "").strip()


def normalize_usage_type1(value: str) -> str:
    text = str(value or "").strip()
    if "两部" in text:
        return "两部制"
    if "单一" in text:
        return "单一制"
    return text


def parse_number(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip().replace(",", "").replace("，", "")
    if text in {"", "-", "—", "/", "\\", "--", "无"}:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


@dataclass
class PriceRow:
    region: str
    month: str
    usage_type1: str
    usage_type2: str
    voltage_level: str
    values: dict[str, float | None] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        row = {
            "region": self.region,
            "month": self.month,
            "usage_type1": self.usage_type1,
            "usage_type2": self.usage_type2,
            "voltage_level": self.voltage_level,
            "voltage_norm": normalize_voltage(self.voltage_level),
        }
        for name in VALUE_FIELDS:
            row[name] = self.values.get(name)
        return row


@dataclass
class ParseResult:
    source_file: str
    region: str
    month: str
    status: str  # success / partial / failed
    rows: list[PriceRow] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


SCHEMA = f"""
CREATE TABLE IF NOT EXISTS price_rows (
    region TEXT NOT NULL,
    month TEXT NOT NULL,
    usage_type1 TEXT NOT NULL DEFAULT '',
    usage_type2 TEXT NOT NULL DEFAULT '',
    voltage_level TEXT NOT NULL DEFAULT '',
    voltage_norm TEXT NOT NULL DEFAULT '',
    {", ".join(f"{name} REAL" for name in VALUE_FIELDS)},
    source_file TEXT NOT NULL DEFAULT '',
    network TEXT NOT NULL DEFAULT '',
    parse_status TEXT NOT NULL DEFAULT 'success',
    parse_confidence REAL NOT NULL DEFAULT 1,
    parsed_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (region, month, usage_type1, usage_type2, voltage_level)
);
CREATE TABLE IF NOT EXISTS parse_files (
    source_file TEXT PRIMARY KEY,
    region TEXT NOT NULL DEFAULT '',
    month TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    row_count INTEGER NOT NULL DEFAULT 0,
    errors TEXT NOT NULL DEFAULT '',
    warnings TEXT NOT NULL DEFAULT '',
    parsed_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_price_rows_region ON price_rows(region, month);
"""


class PriceStore:
    SUMMARY_TTL_SECONDS = 60.0

    def __init__(self, db_target: str | Path, *, auto_init: bool = True):
        self.db_target = db_target
        self.db_path = Path(db_target) if isinstance(db_target, Path) else None
        self.db = PriceDB(db_target, auto_init=auto_init)
        self.lock = self.db.lock
        self._summary_cache: tuple[float, dict[str, Any]] | None = None

    def invalidate_cache(self) -> None:
        with self.lock:
            self._summary_cache = None

    @property
    def backend(self) -> str:
        return self.db.backend

    def close(self) -> None:
        self.db.close()

    @staticmethod
    def _to_storage_values(data: dict[str, Any], input_unit: str) -> list[Any]:
        scale = 1000.0 if input_unit == "元/kWh" else 1.0
        energy_set = set(AGENT_ENERGY_PRICE_FIELDS)
        result: list[Any] = []
        for name in VALUE_FIELDS:
            val = data.get(name)
            if val is not None and name in energy_set and scale != 1.0:
                val = round(float(val) * scale, 6)
            result.append(val)
        return result

    def save_result(self, result: ParseResult, network: str = "", *, input_unit: str = "元/kWh") -> None:
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        price_columns = [
            "region", "month", "usage_type1", "usage_type2", "voltage_level", "voltage_norm",
            *VALUE_FIELDS,
            "unit", "source_file", "network", "parse_status", "parse_confidence", "parsed_at",
        ]
        price_conflict = ("region", "month", "usage_type1", "usage_type2", "voltage_level")
        file_columns = ("source_file", "region", "month", "status", "row_count", "errors", "warnings", "parsed_at")

        with self.db.transaction():
            if result.rows:
                self.db.execute(
                    "DELETE FROM price_rows WHERE source_file = ?",
                    (result.source_file,),
                )
                batch = []
                for row in result.rows:
                    data = row.as_dict()
                    batch.append((
                        data["region"], data["month"], data["usage_type1"], data["usage_type2"],
                        data["voltage_level"], data["voltage_norm"],
                        *self._to_storage_values(data, input_unit),
                        DEFAULT_UNIT,
                        result.source_file, network, result.status,
                        1.0 if result.status == "success" else 0.5, now,
                    ))
                self.db.upsert_many("price_rows", price_columns, batch, price_conflict, commit=False)
            self.db.upsert_many(
                "parse_files",
                file_columns,
                [(
                    result.source_file, result.region, result.month, result.status,
                    len(result.rows), " | ".join(result.errors), " | ".join(result.warnings), now,
                )],
                ("source_file",),
                commit=False,
            )
        self.invalidate_cache()

    def delete_source(self, source_file: str) -> None:
        with self.db.transaction():
            self.db.execute("DELETE FROM price_rows WHERE source_file = ?", (source_file,))
            self.db.execute("DELETE FROM parse_files WHERE source_file = ?", (source_file,))
        self.invalidate_cache()

    def file_status(self, source_file: str) -> dict[str, Any] | None:
        return self.db.fetchone("SELECT * FROM parse_files WHERE source_file = ?", (source_file,))

    def all_file_status(self) -> dict[str, dict[str, Any]]:
        rows = self.db.fetchall("SELECT * FROM parse_files")
        return {row["source_file"]: row for row in rows}

    def refresh_voltage_norms(self) -> int:
        rows = self.db.fetchall(
            "SELECT region, month, usage_type1, usage_type2, voltage_level, voltage_norm FROM price_rows"
        )
        updates = []
        for row in rows:
            norm = normalize_voltage(row["voltage_level"])
            if norm != row["voltage_norm"]:
                updates.append((
                    norm,
                    row["region"], row["month"], row["usage_type1"], row["usage_type2"], row["voltage_level"],
                ))
        if updates:
            self.db.executemany(
                """
                UPDATE price_rows SET voltage_norm = ?
                WHERE region = ? AND month = ? AND usage_type1 = ? AND usage_type2 = ? AND voltage_level = ?
                """,
                updates,
                commit=True,
            )
        return len(updates)

    def query(
        self,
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
    ) -> tuple[int, list[dict[str, Any]]]:
        clauses: list[str] = []
        params: list[Any] = []
        if region:
            clauses.append("region = ?")
            params.append(region)
        if month:
            clauses.append("month = ?")
            params.append(month)
        if year:
            clauses.append("month LIKE ?")
            params.append(f"{year}-%")
        if network:
            clauses.append("network = ?")
            params.append(network.lower())
        if usage_type1:
            clauses.append("usage_type1 = ?")
            params.append(usage_type1)
        if usage_type2:
            clauses.append("usage_type2 = ?")
            params.append(usage_type2)
        if voltage:
            clauses.append("(voltage_level = ? OR voltage_norm = ?)")
            params.extend([voltage, voltage])
        if keyword:
            like = f"%{keyword}%"
            clauses.append("(region LIKE ? OR usage_type2 LIKE ? OR voltage_level LIKE ? OR month LIKE ?)")
            params.extend([like, like, like, like])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        total_row = self.db.fetchone(f"SELECT COUNT(*) AS c FROM price_rows {where}", params)
        total = int(total_row["c"]) if total_row else 0
        rows = self.db.fetchall(
            f"""SELECT * FROM price_rows {where}
                ORDER BY region, month DESC, usage_type1 DESC, voltage_level
                LIMIT ? OFFSET ?""",
            params + [limit, offset],
        )
        return total, rows

    def iter_all(self) -> Iterable[dict[str, Any]]:
        rows = self.db.fetchall(
            "SELECT * FROM price_rows ORDER BY region, month, usage_type1 DESC, voltage_level"
        )
        for row in rows:
            yield row

    def summary(self) -> dict[str, Any]:
        now = time.monotonic()
        with self.lock:
            if self._summary_cache is not None and (now - self._summary_cache[0]) < self.SUMMARY_TTL_SECONDS:
                return dict(self._summary_cache[1])
        regions = [r["region"] for r in self.db.fetchall(
            "SELECT DISTINCT region FROM price_rows ORDER BY region"
        )]
        months = [r["month"] for r in self.db.fetchall(
            "SELECT DISTINCT month FROM price_rows ORDER BY month DESC"
        )]
        years = sorted({m[:4] for m in months if len(m) >= 4 and m[:4].isdigit()}, reverse=True)
        usage = [r["usage_type1"] for r in self.db.fetchall(
            "SELECT DISTINCT usage_type1 FROM price_rows WHERE usage_type1 != '' ORDER BY usage_type1"
        )]
        usage2 = [r["usage_type2"] for r in self.db.fetchall(
            "SELECT DISTINCT usage_type2 FROM price_rows WHERE usage_type2 != '' ORDER BY usage_type2"
        )]
        voltages = [r["voltage_norm"] for r in self.db.fetchall(
            "SELECT DISTINCT voltage_norm FROM price_rows WHERE voltage_norm != '' ORDER BY voltage_norm"
        )]
        networks = [r["network"] for r in self.db.fetchall(
            "SELECT DISTINCT network FROM price_rows WHERE network != '' ORDER BY network"
        )]
        row_count_row = self.db.fetchone("SELECT COUNT(*) AS c FROM price_rows")
        row_count = int(row_count_row["c"]) if row_count_row else 0
        files = self.db.fetchall(
            "SELECT status, COUNT(*) AS c FROM parse_files GROUP BY status"
        )
        result = {
            "regions": regions,
            "months": months,
            "years": years,
            "usage_types": usage,
            "usage_types2": usage2,
            "voltages": voltages,
            "networks": networks,
            "row_count": row_count,
            "unit": DEFAULT_UNIT,
            "files": {row["status"]: row["c"] for row in files},
        }
        with self.lock:
            self._summary_cache = (now, result)
        return dict(result)
