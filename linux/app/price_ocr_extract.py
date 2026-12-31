from __future__ import annotations

"""OCR 代理购电价格表解析器：支持图片（PNG/JPG）与扫描件 PDF。

包含两种模式：
1. `GenericOcrTableExtractor`（通用）：RapidOCR 识别 → 二维表格重建 → 表头关键词动态映射
   → 电压等级行解析 + 合并单元格补全 + 单位自动检测（分/千瓦时 → 元/千瓦时） + 勾稽校验。
2. `OcrTableExtractor`（省专属布局，如云南长图）：按配置坐标区间精确映射。
"""

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from .price_extract import BaseExtractor, canonical_voltage, clean_cell, cross_check, detect_month
from .price_generic import build_column_map, is_formula_row, is_unit_row
from .price_ocr import (
    OcrBox,
    assign_columns,
    cluster_rows,
    crop_regions_with_offsets,
    deduplicate_boxes,
    load_image,
    ocr_image,
    pdf_page_count,
    pdf_page_to_image,
)
from .prices import ParseResult, PriceRow, normalize_usage_type1, parse_number

LOGGER = logging.getLogger(__name__)

_ENERGY_FIELDS = (
    "proxy_price", "proxy_sharp", "proxy_high", "proxy_flat", "proxy_low", "proxy_deep",
    "loss_fee", "loss_sharp", "loss_high", "loss_flat", "loss_low", "loss_deep",
    "transmission_price", "system_run_fee", "gov_fund", "other_fee",
    "total_sharp", "total_high", "total_flat", "total_low", "total_deep",
)


def _extract_boxes_from_file(
    path: Path,
    *,
    is_image: bool,
    max_pages: int = 8,
    max_width: int = 2200,
) -> list[tuple[int, list[OcrBox]]]:
    """返回每页/每图的 (image_width, boxes) 列表。"""
    pages: list[tuple[int, list[OcrBox]]] = []
    if is_image:
        arr = load_image(str(path), max_width=max_width)
        img_w = int(arr.shape[1])
        raw_boxes: list[OcrBox] = []
        for yoff, block in crop_regions_with_offsets(arr, max_side=2500, overlap=80):
            for box in ocr_image(block):
                box.y1 += yoff
                box.y2 += yoff
                raw_boxes.append(box)
        pages.append((img_w, deduplicate_boxes(raw_boxes)))
        return pages

    total = min(pdf_page_count(str(path)), max_pages)
    for page_no in range(total):
        arr = pdf_page_to_image(str(path), page_no, zoom=2.0)
        img_w = int(arr.shape[1])
        raw_boxes = []
        for yoff, block in crop_regions_with_offsets(arr, max_side=2500, overlap=80):
            for box in ocr_image(block):
                box.y1 += yoff
                box.y2 += yoff
                raw_boxes.append(box)
        pages.append((img_w, deduplicate_boxes(raw_boxes)))
    return pages


def _detect_fen_unit(full_text: str, rows: list[PriceRow]) -> bool:
    """判断表格是否以“分/千瓦时”为单位（如广东电网公告）。"""
    compact = re.sub(r"\s+", "", full_text)
    if "分/千瓦时" in compact or "分/kWh" in compact or "分/度" in compact:
        return True
    # 兜底：若平段/高峰电价中位数 > 10 且 < 300，判定为分/kWh（正常元/kWh 均在 0.1~3.0 之间）
    samples = []
    for r in rows:
        for k in ("total_flat", "total_high", "proxy_price"):
            v = r.values.get(k)
            if v is not None and v > 0:
                samples.append(v)
    if samples:
        samples.sort()
        med = samples[len(samples) // 2]
        if 10.0 < med < 300.0:
            return True
    return False


class GenericOcrTableExtractor(BaseExtractor):
    """通用 OCR 价格表解析器，适用于各省图片公告与扫描件 PDF。"""

    def __init__(self, region: str = "", *, is_image: bool = True, network: str = ""):
        if region:
            self.region = region
        if network:
            self.network = network
        self.is_image = is_image

    def extract(self, pdf, path: Path, result: ParseResult) -> None:
        raise NotImplementedError("GenericOcrTableExtractor uses parse()")

    def parse(self, path: Path) -> ParseResult:
        result = ParseResult(source_file=str(path), region=self.region, month="", status="failed")
        try:
            pages = _extract_boxes_from_file(path, is_image=self.is_image)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("generic ocr load failed: %s", path)
            result.errors.append(f"OCR 加载异常：{exc}")
            return result

        all_text = " ".join(b.text for _w, boxes in pages for b in boxes)
        result.month = detect_month(all_text[:1500], path.name)

        try:
            for img_w, boxes in pages:
                if not boxes:
                    continue
                self._parse_page_boxes(boxes, img_w, result)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("generic ocr parse failed: %s", path)
            result.errors.append(f"OCR 解析异常：{exc}")
            return result

        if result.rows:
            # 若原文为分/千瓦时，先归一化为元/千瓦时（后续 PriceStore 统一 ×1000 存 元/MWh）
            if _detect_fen_unit(all_text, result.rows):
                for row in result.rows:
                    for field_name in _ENERGY_FIELDS:
                        v = row.values.get(field_name)
                        if v is not None:
                            row.values[field_name] = round(v / 100.0, 6)
            # 数值合理性守卫：过滤 OCR 漏小数点/粘连导致的离谱值，绝不污染生产库
            cleaned_rows: list[PriceRow] = []
            for row in result.rows:
                for field_name in _ENERGY_FIELDS:
                    v = row.values.get(field_name)
                    if v is not None and (v < -1.0 or v > 5.0):
                        result.warnings.append(f"OCR 忽略异常值 {field_name}={v}（{row.voltage_level}）")
                        row.values[field_name] = None
                for field_name in ("demand_price", "capacity_price"):
                    v = row.values.get(field_name)
                    if v is not None and (v < 0.0 or v > 200.0):
                        result.warnings.append(f"OCR 忽略异常基本电价 {field_name}={v}（{row.voltage_level}）")
                        row.values[field_name] = None
                valid_count = sum(1 for v in row.values.values() if v is not None)
                if valid_count >= 2:
                    cleaned_rows.append(row)
            result.rows = cleaned_rows
            for row in result.rows:
                result.warnings.extend(cross_check(row))
            if result.rows:
                result.status = "partial" if (result.warnings or result.errors) else "success"
            else:
                result.errors.append("OCR 提取值均超出合理电价范围")
        elif not result.errors:
            result.errors.append("OCR 未识别到有效代理购电价格表")
        return result

    def _parse_page_boxes(self, boxes: list[OcrBox], img_w: int, result: ParseResult) -> None:
        clustered = cluster_rows(boxes)
        page_text = "".join(b.text for row in clustered for b in row)
        # 跳过 1.5 倍惩罚电价页或纯信息公开表页
        head_text = page_text[:300]
        if ("1.5倍" in head_text or "1.5 倍" in head_text) and "代理购电" in head_text:
            return

        table = assign_columns(clustered, image_width=img_w)
        if not table:
            return

        # 找表头区间（包含“电压等级”或至少 2 个价格字段关键词的行）
        header_start = None
        data_start = None
        for idx, raw_row in enumerate(table):
            cells = [clean_cell(c) for c in raw_row]
            joined = "".join(cells)
            if "1.5倍" in joined and "代理购电" in joined:
                break
            if header_start is None:
                if "电压等级" in joined or ("用电分类" in joined) or ("代理购电" in joined and ("输配" in joined or "高峰" in joined)):
                    header_start = idx
                    continue
            else:
                if is_formula_row(cells) or is_unit_row(cells):
                    continue
                if re.search(r"千伏|千$", joined) and sum(1 for c in cells if parse_number(c) is not None) >= 2:
                    data_start = idx
                    break
                if idx - header_start > 8:
                    break

        if header_start is None or data_start is None:
            return

        header_rows = [[clean_cell(c) for c in r] for r in table[header_start:data_start]]
        col_map = build_column_map(header_rows)
        # 至少需要识别出 2 个价格列（例如 proxy_price/transmission_price 或 峰/平/谷）
        if len(col_map) < 2:
            return

        # 定位电压等级列
        voltage_col = None
        for r in header_rows:
            for ci, cell in enumerate(r):
                if "电压" in cell:
                    voltage_col = ci
                    break
            if voltage_col is not None:
                break

        usage1 = ""
        usage2 = self.usage_type2
        merged_fill: dict[str, float] = {}
        fill_fields = ("proxy_price", "loss_fee", "system_run_fee", "gov_fund")

        for raw_row in table[data_start:]:
            cells = [clean_cell(c) for c in raw_row]
            joined = "".join(cells)
            if not joined:
                continue
            # 遇到 1.5 倍表、信息公开表、注/备注区立即结束主表
            if ("1.5倍" in joined and "代理购电" in joined) or ("信息公开" in joined and "表" in joined):
                break
            if joined.startswith(("注：", "注:", "备注", "说明：", "说明:")):
                break
            if is_formula_row(cells) or is_unit_row(cells):
                continue

            if "两部" in joined:
                usage1 = "两部制"
            elif "单一" in joined:
                usage1 = "单一制"
            if "大工业" in joined:
                usage2 = "大工业用电"
            elif "一般工商业" in joined:
                usage2 = "一般工商业"
            elif "工商业" in joined:
                usage2 = "工商业"

            # 找电压等级单元格
            voltage_raw = ""
            if voltage_col is not None and voltage_col < len(cells) and "千" in cells[voltage_col]:
                voltage_raw = cells[voltage_col]
            else:
                for c in cells[:4]:
                    if re.search(r"千伏|千$", c):
                        voltage_raw = c
                        break
            if not voltage_raw:
                # 可能是整表合并单元格单独成行（如合并的代理购电价）
                for ci, field_name in col_map.items():
                    if field_name in fill_fields and ci < len(cells):
                        val = parse_number(cells[ci])
                        if val is not None:
                            merged_fill[field_name] = val
                continue

            voltage = canonical_voltage(re.sub(r"[（(、，,;；]+$", "", voltage_raw))
            if not voltage or "千" not in voltage:
                continue

            values: dict[str, float | None] = {}
            for ci, field_name in col_map.items():
                if ci < len(cells):
                    # 同列若有多个空格分隔的片段，取第一个合法数值避免粘连
                    raw_cell = cells[ci].split()[0] if cells[ci].strip() else ""
                    val = parse_number(raw_cell)
                    if val is not None:
                        values[field_name] = val

            if len(values) < 2:
                continue

            # 向下补全合并单元格
            for f in fill_fields:
                if values.get(f) is not None:
                    merged_fill[f] = values[f]
                elif f in merged_fill:
                    values[f] = merged_fill[f]

            result.rows.append(
                PriceRow(
                    region=self.region,
                    month=result.month,
                    usage_type1=normalize_usage_type1(usage1),
                    usage_type2=usage2,
                    voltage_level=voltage,
                    values=values,
                )
            )


@dataclass
class ColumnLayout:
    """一省价格表的列布局（按 x 坐标区间映射字段）。"""

    columns: list[tuple[str, float, float]] = field(default_factory=list)
    voltage_x: tuple[float, float] = (0, 0)
    usage_keywords: tuple[str, str] = ("两部", "单一")
    proxy_price_merged: bool = True
    info_avg: tuple[str, ...] = ("平均购电价", "平均上网电价", "代理购电价格")
    info_dev: tuple[str, ...] = ("偏差",)


class OcrTableExtractor(BaseExtractor):
    """OCR 省份专属布局基类（如云南长图）。"""

    LAYOUT: ColumnLayout = ColumnLayout()
    IS_IMAGE = True

    def extract(self, pdf, path: Path, result: ParseResult) -> None:
        raise NotImplementedError("OCR 解析器走 parse")

    def parse(self, path: Path) -> ParseResult:
        result = ParseResult(source_file=str(path), region=self.region, month="", status="failed")
        try:
            pages = _extract_boxes_from_file(path, is_image=self.IS_IMAGE, max_width=0)
            boxes = [b for _w, page_boxes in pages for b in page_boxes]
            result.month = self._detect_month(path, boxes)
            rows = cluster_rows(boxes)
            self._parse_rows(rows, result)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("ocr parse failed: %s", path)
            result.errors.append(f"OCR 解析异常：{exc}")
            return result
        if result.rows:
            for row in result.rows:
                result.warnings.extend(cross_check(row))
            result.status = "partial" if (result.warnings or result.errors) else "success"
        elif not result.errors:
            result.errors.append("OCR 未提取到数据行")
        return result

    def _detect_month(self, path: Path, boxes) -> str:
        text = path.name + " " + " ".join(b.text for b in boxes[:40])
        m = re.search(r"(20\d\d)\s*年\s*(\d{1,2})\s*月", text)
        if m:
            return f"{m.group(1)}-{int(m.group(2)):02d}"
        return ""

    def _col_field(self, cx: float) -> str | None:
        for name, x1, x2 in self.LAYOUT.columns:
            if x1 <= cx <= x2:
                return name
        return None

    def _parse_rows(self, rows, result: ParseResult) -> None:
        vx1, vx2 = self.LAYOUT.voltage_x
        proxy_merged_value: float | None = None
        px1 = px2 = 0.0
        for name, x1, x2 in self.LAYOUT.columns:
            if name == "proxy_price":
                px1, px2 = x1, x2
        for row in rows:
            nums = [b for b in row if px1 <= b.cx <= px2 and parse_number(b.text) is not None]
            all_nums = [b for b in row if parse_number(b.text) is not None]
            if len(nums) == 1 and len(all_nums) == 1:
                proxy_merged_value = parse_number(nums[0].text)
                break

        usage1 = ""
        merged: dict[str, float | None] = {}
        in_main_table = False
        for row in rows:
            line = "".join(b.text for b in row)
            if "代理购电" in line and ("电价表" in line or "价格表" in line):
                in_main_table = "1.5" not in line and "1.5倍" not in line.replace(" ", "")
                continue
            if "1.5" in line and "代理购电" in line:
                in_main_table = False
                continue
            if "信息" in line and ("公开" in line or "价格表" in line):
                in_main_table = False
                continue
            if not in_main_table:
                continue
            if self.LAYOUT.usage_keywords[0] in line:
                usage1 = "两部制"
            elif self.LAYOUT.usage_keywords[1] in line:
                usage1 = "单一制"
            vbox = next((b for b in row if vx1 <= b.cx <= vx2 and "千伏" in b.text), None)
            if vbox is None:
                continue
            voltage = canonical_voltage(vbox.text)
            if not voltage or "千" not in voltage:
                continue
            values: dict[str, float | None] = {}
            for b in row:
                field_name = self._col_field(b.cx)
                if not field_name:
                    continue
                num = parse_number(b.text)
                if num is None:
                    continue
                if field_name not in values:
                    values[field_name] = num
            if values.get("proxy_price") is None:
                values["proxy_price"] = proxy_merged_value
            for f in ("loss_fee", "system_run_fee", "gov_fund"):
                if values.get(f) is None and f in merged:
                    values[f] = merged[f]
                if values.get(f) is not None:
                    merged[f] = values[f]
            result.rows.append(
                PriceRow(
                    region=self.region,
                    month=result.month,
                    usage_type1=usage1,
                    usage_type2=self.usage_type2,
                    voltage_level=voltage,
                    values=values,
                )
            )


class YunnanOcrExtractor(OcrTableExtractor):
    """云南电网：长图 PNG，主表 10 列（其中4分项+分时4+容需量2），代理购电价合并。"""

    region = "云南省"
    network = "csg"
    IS_IMAGE = True
    LAYOUT = ColumnLayout(
        voltage_x=(300, 440),
        columns=[
            ("proxy_price", 585, 735),
            ("loss_fee", 750, 850),
            ("transmission_price", 880, 1000),
            ("gov_fund", 1000, 1140),
            ("system_run_fee", 1140, 1280),
            ("total_high", 1400, 1500),
            ("total_flat", 1520, 1620),
            ("total_low", 1640, 1750),
            ("demand_price", 1780, 1870),
            ("capacity_price", 1900, 1990),
        ],
        proxy_price_merged=True,
    )


OCR_EXTRACTORS: dict[str, type[OcrTableExtractor]] = {
    "云南省": YunnanOcrExtractor,
}
