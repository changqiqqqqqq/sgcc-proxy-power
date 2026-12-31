from __future__ import annotations

"""OCR 表格识别：把图片 / 扫描件 PDF 中的代理购电价格表识别为二维表格。

优先使用轻量离线引擎 `rapidocr-onnxruntime`（纯 CPU ONNX 推理，内置 PP-OCRv4 中文模型），
不可用时回退 `paddleocr`。扫描件 PDF 渲染优先使用 `pypdfium2`（pdfplumber 自带），
回退 `fitz`（PyMuPDF）。
"""

import logging
import os
import re
from dataclasses import dataclass
from typing import Any

import numpy as np

LOGGER = logging.getLogger(__name__)

_ocr_backend: tuple[str, Any] | None = None


def ocr_available() -> bool:
    """检查当前环境是否安装了可用的 OCR 引擎。"""
    for mod in ("rapidocr_onnxruntime", "paddleocr"):
        try:
            __import__(mod)
            return True
        except Exception:
            continue
    return False


def get_ocr() -> tuple[str, Any]:
    """延迟初始化 OCR 引擎，返回 (backend_name, engine_instance)。"""
    global _ocr_backend
    if _ocr_backend is not None:
        return _ocr_backend

    try:
        from rapidocr_onnxruntime import RapidOCR

        _ocr_backend = ("rapidocr", RapidOCR())
        LOGGER.info("Initialized RapidOCR (onnxruntime) engine")
        return _ocr_backend
    except Exception as exc:
        LOGGER.debug("RapidOCR unavailable, trying PaddleOCR: %s", exc)

    os.environ.setdefault("FLAGS_use_mkldnn", "0")
    from paddleocr import PaddleOCR

    engine = PaddleOCR(
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        lang="ch",
        enable_mkldnn=False,
    )
    _ocr_backend = ("paddleocr", engine)
    LOGGER.info("Initialized PaddleOCR engine")
    return _ocr_backend


@dataclass
class OcrBox:
    x1: float
    y1: float
    x2: float
    y2: float
    text: str
    score: float = 1.0

    @property
    def cx(self) -> float:
        return (self.x1 + self.x2) / 2

    @property
    def cy(self) -> float:
        return (self.y1 + self.y2) / 2

    @property
    def width(self) -> float:
        return max(0.0, self.x2 - self.x1)

    @property
    def height(self) -> float:
        return max(0.0, self.y2 - self.y1)


def ocr_image(image: np.ndarray, *, min_score: float = 0.45) -> list[OcrBox]:
    """对一块 RGB 图片做 OCR，返回过滤低置信度后的文本框列表。"""
    backend, engine = get_ocr()
    boxes: list[OcrBox] = []

    if backend == "rapidocr":
        result, _elapse = engine(image)
        if not result:
            return boxes
        for item in result:
            quad, text, score = item[0], str(item[1] or "").strip(), float(item[2])
            if not text or score < min_score:
                continue
            xs = [float(p[0]) for p in quad]
            ys = [float(p[1]) for p in quad]
            boxes.append(OcrBox(min(xs), min(ys), max(xs), max(ys), text, score))
        return boxes

    result = engine.predict(image)
    if not result:
        return boxes
    r = result[0]
    texts = r["rec_texts"]
    rec_boxes = r["rec_boxes"]
    scores = r.get("rec_scores") or [1.0] * len(texts)
    for i in range(len(texts)):
        text = str(texts[i] or "").strip()
        score = float(scores[i]) if i < len(scores) else 1.0
        if not text or score < min_score:
            continue
        x1, y1, x2, y2 = rec_boxes[i]
        boxes.append(OcrBox(float(x1), float(y1), float(x2), float(y2), text, score))
    return boxes


def cluster_rows(boxes: list[OcrBox], y_tol: float | None = None) -> list[list[OcrBox]]:
    """按 y 中心聚类成行。y_tol 默认取框中位高度的 0.55。"""
    if not boxes:
        return []
    heights = sorted(b.height for b in boxes if b.height > 0)
    median_h = heights[len(heights) // 2] if heights else 20.0
    tol = y_tol if y_tol is not None else max(10.0, median_h * 0.55)
    ordered = sorted(boxes, key=lambda b: b.cy)
    rows: list[list[OcrBox]] = []
    row_centers: list[float] = []
    for box in ordered:
        placed = False
        for idx, center in enumerate(row_centers):
            if abs(center - box.cy) <= tol:
                rows[idx].append(box)
                row_centers[idx] = (center * (len(rows[idx]) - 1) + box.cy) / len(rows[idx])
                placed = True
                break
        if not placed:
            rows.append([box])
            row_centers.append(box.cy)
    paired = sorted(zip(row_centers, rows), key=lambda p: p[0])
    return [sorted(r, key=lambda b: b.x1) for _c, r in paired]


def assign_columns(rows: list[list[OcrBox]], image_width: int = 0) -> list[list[str]]:
    """把多行 OCR 框分配到统一的列网格，输出二维文本表。

    改进点：
    - 忽略跨列宽标题/注释框（宽 > 图宽 38%）对列网格中心的干扰；
    - 列合并阈值按图像宽度自适应，兼顾低清图与高清长图。
    """
    all_boxes = [b for row in rows for b in row]
    if not all_boxes:
        return []

    max_x = max(b.x2 for b in all_boxes)
    width = float(image_width) if image_width > 0 else max_x
    # 过滤掉跨多列的长标题/注释行，仅用单元格框确定列中心
    cell_boxes = [b for b in all_boxes if b.width <= width * 0.35]
    if not cell_boxes:
        cell_boxes = all_boxes

    # 优先使用数值单元格与短文本单元格的 x 中心聚类列网格
    num_re = re.compile(r"^-?\d+(?:\.\d+)?$")
    numeric_boxes = [b for b in cell_boxes if num_re.match(b.text.replace(",", ""))]
    anchor_boxes = cell_boxes
    if len(numeric_boxes) >= 8:
        # 结合所有短框聚类，但用自适应间距阈值避免相邻列误合并
        widths = sorted(b.width for b in numeric_boxes if b.width > 0)
        med_num_w = widths[len(widths) // 2] if widths else 40.0
        col_gap = max(24.0, min(width * 0.045, med_num_w * 0.85))
    else:
        col_gap = max(28.0, width * 0.035)

    centers = sorted(b.cx for b in anchor_boxes)
    col_centers: list[float] = []
    col_counts: list[int] = []
    for cx in centers:
        if not col_centers or cx - col_centers[-1] > col_gap:
            col_centers.append(cx)
            col_counts.append(1)
        else:
            n = col_counts[-1]
            col_centers[-1] = (col_centers[-1] * n + cx) / (n + 1)
            col_counts[-1] = n + 1

    n_cols = len(col_centers)

    def col_of(cx: float) -> int:
        best, best_d = 0, float("inf")
        for i, cc in enumerate(col_centers):
            d = abs(cc - cx)
            if d < best_d:
                best, best_d = i, d
        return best

    table: list[list[str]] = []
    for row in rows:
        cells = [""] * n_cols
        for box in sorted(row, key=lambda b: b.x1):
            ci = col_of(box.cx)
            cells[ci] = (cells[ci] + " " + box.text) if cells[ci] else box.text
        table.append(cells)
    return table


def boxes_to_table(boxes: list[OcrBox], image_width: int = 0) -> list[list[str]]:
    """OCR 框 → 二维表格文本。"""
    rows = cluster_rows(boxes)
    return assign_columns(rows, image_width=image_width)


def load_image(path: str, *, max_width: int = 0) -> np.ndarray:
    from PIL import Image

    with Image.open(path) as im:
        rgb = im.convert("RGB")
        if max_width > 0 and rgb.width > max_width:
            new_h = max(1, int(rgb.height * (max_width / rgb.width)))
            rgb = rgb.resize((max_width, new_h), Image.Resampling.LANCZOS)
        return np.array(rgb)


def pdf_page_count(path: str) -> int:
    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(path)
        try:
            return len(doc)
        finally:
            doc.close()
    except Exception:
        import fitz  # PyMuPDF fallback

        doc = fitz.open(path)
        try:
            return doc.page_count
        finally:
            doc.close()


def pdf_page_to_image(path: str, page_no: int, zoom: float = 2.0) -> np.ndarray:
    """把 PDF 某页渲染成 RGB numpy 图片（优先 pypdfium2，回退 PyMuPDF）。"""
    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(path)
        try:
            page = doc[page_no]
            bitmap = page.render(scale=zoom)
            pil_img = bitmap.to_pil().convert("RGB")
            return np.array(pil_img)
        finally:
            doc.close()
    except Exception:
        import fitz  # PyMuPDF fallback

        doc = fitz.open(path)
        try:
            page = doc[page_no]
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
            arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
            if pix.n == 4:
                arr = arr[:, :, :3]
            return arr.copy()
        finally:
            doc.close()


def crop_regions_with_offsets(
    image: np.ndarray,
    max_side: int = 2500,
    overlap: int = 80,
) -> list[tuple[int, np.ndarray]]:
    """按高度把超长图片切块，并保留重叠区防止表格行被腰斩。返回 [(y_offset, block), ...]。"""
    h, _w = image.shape[:2]
    if h <= max_side:
        return [(0, image)]
    blocks: list[tuple[int, np.ndarray]] = []
    step = max(200, max_side - overlap)
    y = 0
    while y < h:
        end = min(h, y + max_side)
        blocks.append((y, image[y:end, :]))
        if end >= h:
            break
        y += step
    return blocks


def crop_regions(image: np.ndarray, max_side: int = 3800) -> list[np.ndarray]:
    """兼容旧调用签名。"""
    return [blk for _y, blk in crop_regions_with_offsets(image, max_side=max_side, overlap=0)]


def deduplicate_boxes(boxes: list[OcrBox], y_tol: float = 12.0, x_tol: float = 20.0) -> list[OcrBox]:
    """去除重叠切片导致的重复 OCR 框。"""
    kept: list[OcrBox] = []
    for box in boxes:
        dup = False
        for prev in kept:
            if abs(prev.cy - box.cy) <= y_tol and abs(prev.cx - box.cx) <= x_tol and prev.text == box.text:
                dup = True
                break
        if not dup:
            kept.append(box)
    return kept
