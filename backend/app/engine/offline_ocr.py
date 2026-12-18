from __future__ import annotations

import contextlib
import ctypes
import gc
import json
import math
import os
import re
import sys
import threading
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort
from PIL import Image
from rapidocr import RapidOCR

from .schema import (
    Block,
    ColumnsBlock,
    DocumentPage,
    HeaderColumnsBlock,
    ParagraphBlock,
    TableBlock,
    TableCell,
    TextRun,
)

MODELS_DIR = Path(__file__).resolve().parent.parent.parent / "models"
RAPID_DET_PATH = MODELS_DIR / "rapidocr" / "PP-OCRv6_det_small.onnx"
VIETOCR_DIR = MODELS_DIR / "vietocr_onnx"

_ENGINE_LOCK = threading.Lock()
_OCR_PAGE_LOCK = threading.RLock()
_DET_ENGINE: RapidOCR | None = None
_REC_ENGINES: tuple[ort.InferenceSession, ort.InferenceSession, list[str]] | None = None


def _is_low_ram() -> bool:
    return os.getenv("LOW_RAM_MODE", "").strip().lower() in ("1", "true", "yes")


def _malloc_trim() -> None:
    if sys.platform.startswith("linux"):
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass


def _get_det_engine() -> RapidOCR:
    global _DET_ENGINE
    if _DET_ENGINE is not None:
        return _DET_ENGINE
    with _ENGINE_LOCK:
        if _DET_ENGINE is not None:
            return _DET_ENGINE
        if not RAPID_DET_PATH.exists():
            raise RuntimeError(f"Missing RapidOCR det model: {RAPID_DET_PATH}")
        low_ram = _is_low_ram()
        params: dict[str, object] = {
            "Global.use_det": True,
            "Global.use_cls": False,
            "Global.use_rec": False,
            "Global.log_level": "warning",
            "Det.model_path": str(RAPID_DET_PATH),
            "Det.limit_side_len": 960 if low_ram else 1600,
            "Det.limit_type": "max",
            "Det.unclip_ratio": 1.8,
        }
        if low_ram:
            params["EngineConfig.onnxruntime.enable_cpu_mem_arena"] = False
            params["EngineConfig.onnxruntime.intra_op_num_threads"] = 1
            params["EngineConfig.onnxruntime.inter_op_num_threads"] = 1
        _DET_ENGINE = RapidOCR(params=params)
        return _DET_ENGINE


def _release_det_engine() -> None:
    global _DET_ENGINE
    with _ENGINE_LOCK:
        _DET_ENGINE = None


def _get_rec_engines() -> tuple[ort.InferenceSession, ort.InferenceSession, list[str]]:
    global _REC_ENGINES
    if _REC_ENGINES is not None:
        return _REC_ENGINES
    with _ENGINE_LOCK:
        if _REC_ENGINES is not None:
            return _REC_ENGINES
        enc_path = VIETOCR_DIR / "encoder.onnx"
        dec_path = VIETOCR_DIR / "decoder.onnx"
        vocab_path = VIETOCR_DIR / "vocab.json"
        if not (enc_path.exists() and dec_path.exists() and vocab_path.exists()):
            raise RuntimeError(f"Missing VietOCR ONNX models in {VIETOCR_DIR}")

        low_ram = _is_low_ram()
        so = ort.SessionOptions()
        so.intra_op_num_threads = 1
        so.inter_op_num_threads = 1
        if low_ram:
            so.enable_cpu_mem_arena = False
            so.enable_mem_pattern = False
            so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
        enc = ort.InferenceSession(str(enc_path), sess_options=so, providers=["CPUExecutionProvider"])
        dec = ort.InferenceSession(str(dec_path), sess_options=so, providers=["CPUExecutionProvider"])
        vocab = json.loads(vocab_path.read_text(encoding="utf-8"))
        _REC_ENGINES = (enc, dec, vocab)
        return _REC_ENGINES


def _release_rec_engines() -> None:
    global _REC_ENGINES
    with _ENGINE_LOCK:
        _REC_ENGINES = None


def _get_engines() -> tuple[RapidOCR, ort.InferenceSession, ort.InferenceSession, list[str]]:
    det_engine = _get_det_engine()
    enc, dec, vocab = _get_rec_engines()
    return (det_engine, enc, dec, vocab)


def _recognize_single_crop(tight: np.ndarray, is_italic: bool = False) -> str:
    enc, dec, vocab = _get_rec_engines()
    h, w = tight.shape[:2]
    if h < 4 or w < 2:
        return ""

    if is_italic:
        # Mild gamma brightening helps italic hooks (e.g. ủ) stay separated from adjacent letters
        proc = np.clip(((tight.astype(np.float32) / 255.0) ** 0.75) * 255.0, 0, 255).astype(np.uint8)
        interp = Image.Resampling.BILINEAR
    else:
        proc = tight
        interp = Image.Resampling.LANCZOS

    uw = max(32, min(512, int(round(32 * float(w) / float(h)))))
    pil = Image.fromarray(proc).resize((uw, 32), interp)
    inp = np.transpose(np.asarray(pil, dtype=np.float32) / 255.0, (2, 0, 1))[None, ...]

    memory = enc.run(None, {"img": inp})[0]
    tgt = [1]  # <sos>
    max_steps = min(130, max(36, uw // 2 + 16))
    repeat = 0
    last = -1
    vocab_len = len(vocab)

    for _ in range(max_steps):
        logits = dec.run(
            None,
            {"tgt": np.array(tgt, dtype=np.int64)[:, None], "memory": memory},
        )[0]
        nxt = int(np.argmax(logits[0]))
        if nxt == 2:  # <eos>
            break
        ch = vocab[nxt - 4] if 4 <= nxt < 4 + vocab_len else ""
        if nxt == last:
            repeat += 1
            limit = 22 if ch in (".", " ") else 8
            if repeat >= limit:
                break
        else:
            repeat = 0
            last = nxt
        if (
            len(tgt) >= 24
            and ch not in (".", " ")
            and (
                len(set(tgt[-14:])) <= 5
                or (len(tgt) >= 32 and len(set(tgt[-22:])) <= 8)
            )
            and sum(1 for tid in tgt[-14:] if 4 <= tid < 4 + vocab_len and vocab[tid - 4] in (".", " ")) <= 4
        ):
            while len(tgt) > 1 and (4 <= tgt[-1] < 4 + vocab_len and vocab[tgt[-1] - 4] != "."):
                tgt.pop()
            break
        tgt.append(nxt)

    return "".join(vocab[i - 4] for i in tgt[1:] if 4 <= i < 4 + vocab_len).strip()


def _recognize_crop(crop_rgb: np.ndarray, scale: float = 1.0) -> str:
    if crop_rgb.size == 0 or crop_rgb.shape[0] < 4 or crop_rgb.shape[1] < 2:
        return ""

    gray = cv2.cvtColor(crop_rgb, cv2.COLOR_RGB2GRAY)
    ys, xs = np.where(gray < 215)
    if len(xs) == 0 or len(ys) == 0:
        return ""

    # Detect italic slant on the crop so italic lines use tight top-crop + gamma brightening
    i_pos, i_neg = _italic_score(gray, 0, 0, gray.shape[1], gray.shape[0])
    is_it = i_pos > -0.05 and (i_pos - i_neg) > 0.20
    pt, pb, px = (0, 1, 3) if is_it else (2, 2, 3)

    x0 = max(0, int(xs.min()) - px)
    x1 = min(crop_rgb.shape[1], int(xs.max()) + 1 + px)
    y0 = max(0, int(ys.min()) - pt)
    y1 = min(crop_rgb.shape[0], int(ys.max()) + 1 + pb)
    tight = crop_rgb[y0:y1, x0:x1]
    h, w = tight.shape[:2]
    if h < 4 or w < 2:
        return ""

    # Only split ultra-wide lines (>530px at h=32) at a clean zero-ink inter-word gap so glyphs are never sliced
    if 32.0 * w / h > 530.0 and w > 80:
        t_gray = cv2.cvtColor(tight, cv2.COLOR_RGB2GRAY)
        col_ink = np.any(t_gray < 220, axis=0)
        lo, hi = int(w * 0.35), int(w * 0.65)
        best_s, best_e = 0, 0
        cur_s: int | None = None
        for idx in range(lo, hi):
            if not col_ink[idx]:
                if cur_s is None:
                    cur_s = idx
            else:
                if cur_s is not None and idx - cur_s > best_e - best_s:
                    best_s, best_e = cur_s, idx
                cur_s = None
        if cur_s is not None and hi - cur_s > best_e - best_s:
            best_s, best_e = cur_s, hi
        if best_e - best_s >= max(4, int(round(0.16 * h))):
            split_x = (best_s + best_e) // 2
            left_txt = _recognize_crop(tight[:, :split_x], scale=scale)
            right_txt = _recognize_crop(tight[:, split_x:], scale=scale)
            return f"{left_txt} {right_txt}".strip()

    return _recognize_single_crop(tight, is_italic=is_it)


def _clean_viet_text(text: str) -> str:
    if not text:
        return ""
    text = re.sub(
        r"Độc\s*lập\s*[?\-–]\s*Tự\s*do\s*[?\-–]\s*Hạnh\s*phúc",
        "Độc lập – Tự do – Hạnh phúc",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\b(Ký hiệu|Ngày|Số)\s+HD\b", r"\1 HĐ", text)
    return re.sub(r"\s{2,}", " ", text).strip()


def _cluster_1d(coords: list[int], tol: int) -> list[int]:
    if not coords:
        return []
    coords = sorted(coords)
    groups: list[list[int]] = [[coords[0]]]
    for c in coords[1:]:
        if c - groups[-1][-1] <= tol:
            groups[-1].append(c)
        else:
            groups.append([c])
    return [int(round(sum(g) / len(g))) for g in groups]


@dataclass
class _DetectedTable:
    bbox: tuple[int, int, int, int]
    grid_xs: list[int]
    grid_ys: list[int]
    cells: list[tuple[int, int, int, int]]  # (r, c, rowspan, colspan)


def _detect_tables(work_rgb: np.ndarray, gray: np.ndarray, scale: float) -> list[_DetectedTable]:
    h_img, w_img = gray.shape
    adaptive = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 15, 10)
    _, dark = cv2.threshold(gray, 200, 255, cv2.THRESH_BINARY_INV)
    raw_ink = cv2.bitwise_or(adaptive, dark)

    h_k = max(20, min(48, w_img // 25))
    v_k = max(18, min(32, h_img // 50))
    h_mask = cv2.morphologyEx(raw_ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (h_k, 1)))
    v_mask = cv2.morphologyEx(raw_ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, v_k)))
    hv = cv2.dilate(cv2.bitwise_or(h_mask, v_mask), np.ones((3, 3), np.uint8), iterations=1)

    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(hv)
    tol = max(4, round(min(w_img, h_img) * 0.005))
    min_h = max(24, round(30 * scale))
    pad_edge = max(3, round(3 * scale))
    strip_half = max(2, round(2 * scale))
    tables: list[_DetectedTable] = []

    for lid in range(1, num_labels):
        x, y, w, h, _ = stats[lid]
        if w < w_img * 0.20 or h < min_h:
            continue

        sub_h = h_mask[y : y + h, x : x + w]
        sub_v = v_mask[y : y + h, x : x + w]
        ys_raw = np.where(np.sum(sub_h > 0, axis=1) > w * 0.15)[0] + y
        xs_raw = np.where(np.sum(sub_v > 0, axis=0) > h * 0.15)[0] + x
        grid_ys = _cluster_1d(ys_raw.tolist(), tol)
        grid_xs = _cluster_1d(xs_raw.tolist(), tol)

        R = len(grid_ys) - 1
        C = len(grid_xs) - 1
        if R < 2 or C < 2:
            continue

        occ = [[False] * C for _ in range(R)]
        cells: list[tuple[int, int, int, int]] = []

        for r in range(R):
            for c in range(C):
                if occ[r][c]:
                    continue
                cs = 1
                while c + cs < C:
                    gx = grid_xs[c + cs]
                    y0_s, y1_s = grid_ys[r] + pad_edge, grid_ys[r + 1] - pad_edge
                    if y1_s <= y0_s:
                        break
                    strip = raw_ink[y0_s:y1_s, max(0, gx - strip_half) : min(w_img, gx + strip_half + 1)]
                    if float(np.mean(np.max(strip, axis=1) > 0)) >= 0.78:
                        break
                    cs += 1

                rs = 1
                while r + rs < R:
                    gy = grid_ys[r + rs]
                    x0_s, x1_s = grid_xs[c] + pad_edge, grid_xs[c + cs] - pad_edge
                    if x1_s <= x0_s:
                        break
                    strip = raw_ink[max(0, gy - strip_half) : min(h_img, gy + strip_half + 1), x0_s:x1_s]
                    if float(np.mean(np.max(strip, axis=0) > 0)) >= 0.78:
                        break
                    rs += 1

                for rr in range(r, r + rs):
                    for cc in range(c, c + cs):
                        occ[rr][cc] = True
                cells.append((r, c, rs, cs))

        tables.append(
            _DetectedTable(
                bbox=(grid_xs[0], grid_ys[0], grid_xs[-1], grid_ys[-1]),
                grid_xs=grid_xs,
                grid_ys=grid_ys,
                cells=cells,
            )
        )

    tables.sort(key=lambda t: t.bbox[1])
    return tables


def _sample_bg_hex(crop_rgb: np.ndarray, gray_crop: np.ndarray) -> str | None:
    if crop_rgb.size == 0:
        return None
    bg_mask = gray_crop > 175
    if int(np.sum(bg_mask)) < 25:
        return None
    med = np.median(crop_rgb[bg_mask], axis=0)
    r, g, b = int(med[0]), int(med[1]), int(med[2])
    if r >= 242 and g >= 242 and b >= 242:
        return None
    return f"#{r:02X}{g:02X}{b:02X}"


def _build_table_block(
    tbl: _DetectedTable,
    cell_boxes: dict[tuple[int, int], list[tuple[int, int, int, int]]],
    work_rgb: np.ndarray,
    gray: np.ndarray,
    scale: float,
) -> TableBlock:
    C = len(tbl.grid_xs) - 1
    total_w = max(1, tbl.grid_xs[-1] - tbl.grid_xs[0])
    col_widths_pct = [round((tbl.grid_xs[i + 1] - tbl.grid_xs[i]) / total_w * 100.0, 1) for i in range(C)]

    inset = max(2, int(round(1.5 * scale)))
    row_dict: dict[int, list[tuple[int, TableCell, bool]]] = {}

    for r, c, rs, cs in tbl.cells:
        x0 = tbl.grid_xs[c] + inset
        y0 = tbl.grid_ys[r] + inset
        x1 = tbl.grid_xs[c + cs] - inset
        y1 = tbl.grid_ys[r + rs] - inset

        boxes = cell_boxes.get((r, c), [])
        lines_txt: list[str] = []

        if boxes and x1 > x0 and y1 > y0:
            # Group boxes inside the cell by horizontal line
            sorted_b = sorted(boxes, key=lambda b: ((b[1] + b[3]) / 2, b[0]))
            med_h = float(np.median([b[3] - b[1] for b in sorted_b]))
            line_groups: list[list[tuple[int, int, int, int]]] = []
            for b in sorted_b:
                cy = (b[1] + b[3]) / 2
                if line_groups and abs(cy - np.mean([(x[1] + x[3]) / 2 for x in line_groups[-1]])) < 0.5 * med_h:
                    line_groups[-1].append(b)
                else:
                    line_groups.append([b])

            for lg in line_groups:
                lg.sort(key=lambda b: b[0])
                parts = []
                for bx0, by0, bx1, by1 in lg:
                    cx0 = max(x0, bx0)
                    cy0 = max(y0, by0)
                    cx1 = min(x1, bx1)
                    cy1 = min(y1, by1)
                    if cx1 > cx0 and cy1 > cy0:
                        t = _recognize_crop(work_rgb[cy0:cy1, cx0:cx1], scale=scale)
                        if t:
                            parts.append(t)
                if parts:
                    lines_txt.append(" ".join(parts))
        elif x1 > x0 and y1 > y0:
            # Tiny-cell fallback (e.g. single-digit STT "1"-"5" missed by detector)
            # Use generous inset so 2-3px table border edges never trigger false recognition on empty cells
            fb_in = max(4, int(round(3.5 * scale)))
            fx0, fy0 = tbl.grid_xs[c] + fb_in, tbl.grid_ys[r] + fb_in
            fx1, fy1 = tbl.grid_xs[c + cs] - fb_in, tbl.grid_ys[r + rs] - fb_in
            if fx1 > fx0 and fy1 > fy0:
                cell_gray = gray[fy0:fy1, fx0:fx1]
                ys_ink, xs_ink = np.where(cell_gray < 190)
                if len(xs_ink) >= int(16 * scale * scale):
                    ink_h = int(ys_ink.max() - ys_ink.min() + 1)
                    ink_w = int(xs_ink.max() - xs_ink.min() + 1)
                    if ink_h >= int(7 * scale) and ink_w >= int(3 * scale):
                        t = _recognize_crop(work_rgb[fy0:fy1, fx0:fx1], scale=scale)
                        if t:
                            lines_txt.append(t)

        # Join wrapped multi-line cell crops cleanly
        if len(lines_txt) == 2 and lines_txt[0].upper() == "ST" and lines_txt[1].upper() == "T":
            cell_text = "STT"
        else:
            cell_text = _clean_viet_text(" ".join(lines_txt))

        has_ink = False
        bg_hex = None
        fb_in = max(4, int(round(3.5 * scale)))
        ix0, iy0 = tbl.grid_xs[c] + fb_in, tbl.grid_ys[r] + fb_in
        ix1, iy1 = tbl.grid_xs[c + cs] - fb_in, tbl.grid_ys[r + rs] - fb_in
        if ix1 > ix0 and iy1 > iy0:
            has_ink = int(np.sum(gray[iy0:iy1, ix0:ix1] < 190)) >= int(16 * scale * scale)
            bg_hex = _sample_bg_hex(work_rgb[iy0:iy1, ix0:ix1], gray[iy0:iy1, ix0:ix1])

        cell_obj = TableCell(
            text=cell_text,
            rowspan=rs,
            colspan=cs,
            bg_hex=bg_hex,
        )
        row_dict.setdefault(r, []).append((c, cell_obj, has_ink))

    # Multi-level header normalization: if row 0 is a 2-row header (has rowspan>=2 and colspan>=2)
    # and cell (0,0) ("STT") sits above an empty cell (1,0) with no ink, merge (0,0) with (1,0).
    row0_items = row_dict.get(0, [])
    has_rs2 = any(cell.rowspan >= 2 for _, cell, _ in row0_items)
    has_cs2 = any(cell.colspan >= 2 for _, cell, _ in row0_items)
    if has_rs2 and has_cs2 and 1 in row_dict:
        c0_0 = next(((idx, cell) for idx, (c, cell, _) in enumerate(row0_items) if c == 0), None)
        c1_0 = next(
            ((idx, cell, ink) for idx, (c, cell, ink) in enumerate(row_dict[1]) if c == 0),
            None,
        )
        if c0_0 and c1_0 and c0_0[1].rowspan == 1 and c1_0[1].rowspan == 1 and c1_0[1].colspan == 1:
            if not c1_0[1].text and not c1_0[2]:
                c0_0[1].rowspan = 2
                row_dict[1].pop(c1_0[0])

    header_rows = 2 if (has_rs2 or has_cs2) else 1
    rows: list[list[TableCell]] = []
    for r in sorted(row_dict.keys()):
        row_cells: list[TableCell] = []
        for c, cell, _ in sorted(row_dict[r], key=lambda item: item[0]):
            txt = cell.text
            if r < header_rows:
                cell.bold = True
                cell.align = "center"
            elif txt.lower().startswith("tổng cộng"):
                cell.bold = True
                cell.align = "left"
            elif c == 0 and txt.isdigit():
                cell.bold = True
                cell.align = "center"
            else:
                cell.align = "left"
            row_cells.append(cell)
        rows.append(row_cells)

    return TableBlock(col_widths_pct=col_widths_pct, bordered=True, rows=rows)


def _detect_dot_run(
    gray: np.ndarray, y0: int, y1: int, x_start: int, x_end: int, scale: float
) -> tuple[int, int, int] | None:
    """Detect dot-leader run on baseline band [x_start, x_end]. Returns (dot_x0, dot_x1, dot_count) or None."""
    h_img, w_img = gray.shape
    xs = max(0, x_start)
    xe = min(w_img, x_end)
    if xe - xs < int(14 * scale):
        return None
    lh = max(8, y1 - y0)
    low_y0 = max(0, y0 + int(lh * 0.55))
    low_y1 = min(h_img, y1)
    mid_y0 = max(0, y0 + int(lh * 0.15))
    mid_y1 = min(h_img, y0 + int(lh * 0.52))
    if low_y1 <= low_y0:
        return None

    low_dark = gray[low_y0:low_y1, xs:xe] < 215
    col_has_low = np.any(low_dark, axis=0)
    active_cols = np.where(col_has_low)[0]
    if len(active_cols) < int(6 * scale):
        return None

    dx0 = int(active_cols[0])
    dx1 = int(active_cols[-1]) + 1
    span = dx1 - dx0
    if span < int(14 * scale):
        return None

    # Ensure mid/upper x-height band is empty (rejects real text/lowercase letters)
    if mid_y1 > mid_y0:
        mid_col_cov = float(np.mean(np.any(gray[mid_y0:mid_y1, xs + dx0 : xs + dx1] < 205, axis=0)))
        if mid_col_cov > 0.05:
            return None

    # Require at least 3 discrete dot blobs in the baseline band
    n_blobs, _, stats, _ = cv2.connectedComponentsWithStats(low_dark[:, dx0:dx1].astype(np.uint8))
    dot_blobs = sum(
        1 for i in range(1, n_blobs)
        if stats[i, cv2.CC_STAT_WIDTH] <= int(6 * scale) and stats[i, cv2.CC_STAT_HEIGHT] <= int(6 * scale)
    )
    if dot_blobs < 3:
        return None

    col_cov = float(np.mean(col_has_low[dx0:dx1]))
    if not (0.08 <= col_cov <= 0.78):
        return None

    dot_count = max(3, min(32, int(round(span / (4.5 * scale)))))
    return (xs + dx0, xs + dx1, dot_count)


def _find_inbox_dot_spans(
    gray: np.ndarray, bx0: int, by0: int, bx1: int, by1: int, scale: float
) -> list[tuple[int, int, int]]:
    """Find all baseline dot-leader spans [(abs_x0, abs_x1, dot_count), ...] inside a detected box."""
    sub = gray[by0:by1, bx0:bx1]
    if sub.size == 0:
        return []
    ys_ink = np.where(np.any(sub < 210, axis=1))[0]
    if len(ys_ink) == 0:
        return []
    iy0 = int(ys_ink.min())
    iy1 = int(ys_ink.max()) + 1
    ink_h = max(8, iy1 - iy0)

    up_y0 = iy0 + int(0.10 * ink_h)
    up_y1 = iy0 + int(0.68 * ink_h)
    low_y0 = iy0 + int(0.70 * ink_h)
    low_y1 = iy1
    if up_y1 <= up_y0 or low_y1 <= low_y0:
        return []

    up_ink = np.any(sub[up_y0:up_y1, :] < 222, axis=0)
    low_dark = sub[low_y0:low_y1, :] < 215
    min_gap = max(10, int(round(10 * scale)))

    # Collect contiguous intervals where upper/mid x-height band has no ink
    spans: list[tuple[int, int, int]] = []
    cur_s: int | None = None
    w_box = sub.shape[1]
    for idx in range(w_box + 1):
        has_up = up_ink[idx] if idx < w_box else True
        if not has_up:
            if cur_s is None:
                cur_s = idx
        else:
            if cur_s is not None:
                if idx - cur_s >= min_gap:
                    # Collect discrete small dot blobs in lower baseline band, excluding strokes touching next char
                    n_blobs, _, stats, _ = cv2.connectedComponentsWithStats(
                        low_dark[:, cur_s:idx].astype(np.uint8)
                    )
                    max_dot = max(5, int(round(6 * scale)))
                    dot_boxes = [
                        (
                            cur_s + int(stats[i, cv2.CC_STAT_LEFT]),
                            cur_s + int(stats[i, cv2.CC_STAT_LEFT]) + int(stats[i, cv2.CC_STAT_WIDTH]),
                        )
                        for i in range(1, n_blobs)
                        if stats[i, cv2.CC_STAT_WIDTH] <= max_dot
                        and stats[i, cv2.CC_STAT_HEIGHT] <= max_dot
                        and (
                            idx >= w_box
                            or cur_s + int(stats[i, cv2.CC_STAT_LEFT]) + int(stats[i, cv2.CC_STAT_WIDTH])
                            <= idx - max(2, int(round(2 * scale)))
                        )
                    ]
                    if len(dot_boxes) >= 3:
                        dx0 = min(b[0] for b in dot_boxes)
                        dx1 = max(b[1] for b in dot_boxes)
                        span_w = dx1 - dx0
                        col_cov = float(np.mean(np.any(low_dark[:, dx0:dx1], axis=0)))
                        if span_w >= min_gap and 0.08 <= col_cov <= 0.80:
                            dot_count = max(3, min(32, int(round(span_w / (4.5 * scale)))))
                            spans.append((bx0 + max(0, dx0 - 1), bx0 + min(w_box, dx1 + 1), dot_count))
                cur_s = None
    return spans


def _has_real_text_ink(gray: np.ndarray, bx0: int, by0: int, bx1: int, by1: int, scale: float) -> bool:
    sub = gray[by0:by1, bx0:bx1]
    if sub.size == 0 or sub.shape[1] < max(4, int(4 * scale)):
        return False
    h = sub.shape[0]
    up = sub[int(0.15 * h) : int(0.72 * h), :] < 210
    return int(np.sum(np.any(up, axis=0))) >= max(3, int(3 * scale)) and int(np.sum(up)) >= int(8 * scale * scale)


def _recognize_with_internal_dots(
    work_rgb: np.ndarray, gray: np.ndarray, bx0: int, by0: int, bx1: int, by1: int, scale: float
) -> tuple[str, list[tuple[int, int]]]:
    """Split a box around leading/internal/trailing dot-leader spans so VietOCR only reads clean text.
    Returns (reconstructed_text, word_x_ranges_for_metrics).
    """
    dot_spans = _find_inbox_dot_spans(gray, bx0, by0, bx1, by1, scale)
    if not dot_spans:
        return _recognize_crop(work_rgb[by0:by1, bx0:bx1], scale=scale), [(bx0, bx1)]

    # Build alternating text / dot-count segments, merging very short internal segments
    # with their left neighbor via a clean white spacer so leading punctuation ('/') stays sharp
    segs: list[tuple[str, int, int]] = []  # ("text", x0, x1) or ("dots", dot_cnt, 0)
    cur_x = bx0
    for dx0, dx1, dot_cnt in dot_spans:
        if dx0 - cur_x >= max(6, int(round(6 * scale))) and _has_real_text_ink(gray, cur_x, by0, dx0, by1, scale):
            segs.append(("text", cur_x, dx0))
        segs.append(("dots", dot_cnt, 0))
        cur_x = max(cur_x, dx1)
    if bx1 - cur_x >= max(6, int(round(6 * scale))) and _has_real_text_ink(gray, cur_x, by0, bx1, by1, scale):
        segs.append(("text", cur_x, bx1))

    if (
        len(segs) >= 3
        and segs[0][0] == "text"
        and segs[1][0] == "dots"
        and segs[2][0] == "text"
        and (segs[2][2] - segs[2][1]) < int(45 * scale)
    ):
        spacer = np.full((by1 - by0, max(4, int(round(4 * scale))), 3), 255, dtype=np.uint8)
        tail_pad = np.full((by1 - by0, max(4, int(round(3 * scale))), 3), 255, dtype=np.uint8)
        stitched = np.hstack([work_rgb[by0:by1, segs[0][1] : segs[0][2]], spacer, work_rgb[by0:by1, segs[2][1] : segs[2][2]], tail_pad])
        combined = _recognize_crop(stitched, scale=scale)
        word_ranges = [(segs[0][1], segs[0][2]), (segs[2][1], segs[2][2])]
        dots_mid = "." * segs[1][1]
        if " " in combined:
            head, tail = combined.rsplit(" ", 1)
            out = f"{head}{dots_mid}{tail}"
        else:
            out = f"{combined} {dots_mid}"
        for kind, a, b in segs[3:]:
            if kind == "dots":
                out += "." * a if out.endswith((":", "-")) else f" {'.' * a}"
            else:
                t = _recognize_crop(work_rgb[by0:by1, a:b], scale=scale)
                if t:
                    word_ranges.append((a, b))
                    out += f" {t.lstrip('.- ')}"
        return out.strip(), word_ranges

    parts: list[str] = []
    word_ranges = []
    for kind, a, b in segs:
        if kind == "dots":
            parts.append("." * a)
        else:
            txt = _recognize_crop(work_rgb[by0:by1, a:b], scale=scale)
            if txt:
                word_ranges.append((a, b))
                parts.append(txt.strip(".- ") if not parts else txt.lstrip(".- "))

    if not parts:
        return _recognize_crop(work_rgb[by0:by1, bx0:bx1], scale=scale), [(bx0, bx1)]

    out = ""
    for p in parts:
        if not out:
            out = p
        elif set(p) == {"."}:
            out += p if out.endswith(":") else f" {p}"
        elif set(out[-1:]) == {"."} and p[0] in (",", ")", ".", "/"):
            out += p
        else:
            out += f" {p}"
    return out.strip(), (word_ranges or [(bx0, bx1)])


def _stroke_bold_score(gray: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> float:
    crop = gray[max(0, y0) : max(0, y1), max(0, x0) : max(0, x1)]
    if crop.size == 0:
        return 0.0
    ink = (crop < 190).astype(np.uint8)
    if int(np.sum(ink)) < 8:
        return 0.0
    dist = cv2.distanceTransform(ink, cv2.DIST_L2, 3)
    return float(np.mean(dist[ink > 0]))


def _italic_score(gray: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> tuple[float, float]:
    crop = gray[max(0, y0) : max(0, y1), max(0, x0) : max(0, x1)]
    h, w = crop.shape
    if h < 8 or w < 15:
        return (0.0, 0.0)
    ink = (crop < 190).astype(np.float32)
    s0 = float(np.var(ink.sum(axis=0)))
    m_pos = np.float32([[1, 0.22, -0.11 * h], [0, 1, 0]])
    m_neg = np.float32([[1, -0.22, 0.11 * h], [0, 1, 0]])
    s_pos = float(np.var(cv2.warpAffine(ink, m_pos, (w, h), flags=cv2.INTER_LINEAR).sum(axis=0)))
    s_neg = float(np.var(cv2.warpAffine(ink, m_neg, (w, h), flags=cv2.INTER_LINEAR).sum(axis=0)))
    return ((s_pos - s0) / (s0 + 1e-6), (s_neg - s0) / (s0 + 1e-6))


@dataclass
class _TextLine:
    x0: int
    y0: int
    x1: int
    y1: int
    text: str
    bold_score: float
    italic_pos: float
    italic_neg: float

    @property
    def y_center(self) -> float:
        return (self.y0 + self.y1) / 2.0

    @property
    def x_center(self) -> float:
        return (self.x0 + self.x1) / 2.0


def _is_all_caps(text: str) -> bool:
    letters = [ch for ch in text if ch.isalpha()]
    if len(letters) < 4:
        return False
    return sum(1 for ch in letters if ch.isupper()) / len(letters) >= 0.78


def _make_paragraph(
    line: _TextLine,
    body_bold_med: float,
    left_margin: float,
    work_w: int,
    gray: np.ndarray,
    force_align: str | None = None,
) -> ParagraphBlock:
    txt = line.text
    is_caps = _is_all_caps(txt)
    is_motto = "Độc lập – Tự do – Hạnh phúc" in txt
    is_section_heading = bool(re.match(r"^(Phần\s+\d+:|(\d+)\.\s+[A-ZÀ-Ỹ])", txt))
    is_italic = line.italic_pos > -0.05 and (line.italic_pos - line.italic_neg) > 0.20

    if force_align:
        align = force_align
    else:
        lw = line.x1 - line.x0
        is_flush_left = line.x0 <= left_margin + 0.05 * work_w
        if not is_flush_left and abs(line.x_center - work_w / 2.0) < 0.06 * work_w and lw < 0.78 * work_w:
            align = "center"
        elif line.x0 > 0.55 * work_w and lw < 0.40 * work_w:
            align = "right"
        else:
            align = "left"

    size_pt = 13.0 if (is_caps and align == "center" and len(txt) < 40) else 12.0

    # Check inline bold prefix (e.g. "Kính gửi: Cục Thuế ........") before whole-line bold
    colon_idx = txt.find(":")
    if not is_caps and not is_section_heading and not is_italic and 2 <= colon_idx <= 28:
        prefix = txt[: colon_idx + 1]
        rest = txt[colon_idx + 1 :].lstrip()
        prefix_ratio = (colon_idx + 1) / max(1, len(txt))
        split_x = line.x0 + int((line.x1 - line.x0) * min(0.65, max(0.20, prefix_ratio)))
        b_pre = _stroke_bold_score(gray, line.x0, line.y0, split_x, line.y1)
        b_rest = _stroke_bold_score(gray, split_x, line.y0, line.x1, line.y1)
        has_dots_only = bool(rest) and all(c in ". " for c in rest)
        if rest and not has_dots_only and (prefix.lower() == "kính gửi:" or (b_rest > 0 and b_pre >= b_rest * 1.06)):
            return ParagraphBlock(
                align=align,
                runs=[
                    TextRun(text=prefix + " ", bold=True, size_pt=size_pt),
                    TextRun(text=rest, bold=False, size_pt=size_pt),
                ],
            )

    is_bold = (
        is_caps
        or is_motto
        or is_section_heading
        or (body_bold_med > 0 and line.bold_score >= body_bold_med * 1.10)
    )
    if is_italic and not is_caps and not is_section_heading:
        is_bold = False

    return ParagraphBlock(
        align=align,
        runs=[TextRun(text=txt, bold=is_bold, italic=is_italic, size_pt=size_pt)],
    )


def _detect_two_column_gutter(orig_rgb: np.ndarray) -> int | None:
    """Detect a clean vertical whitespace gutter near the center of a landscape 2-column/2-up page."""
    h, w = orig_rgb.shape[:2]
    if w <= h * 1.12:
        return None
    gray = cv2.cvtColor(orig_rgb, cv2.COLOR_RGB2GRAY)
    ink = (gray < 210).astype(np.uint8)
    col_sums = ink.sum(axis=0)
    x_start = int(w * 0.40)
    x_end = int(w * 0.60)
    if x_end <= x_start + 20:
        return None

    # Find widest contiguous run of near-zero ink columns in the central 40%..60% band
    max_ink_allowed = max(2, int(h * 0.008))
    best_len = 0
    best_mid = None
    cur_start = None
    for x in range(x_start, x_end):
        if col_sums[x] <= max_ink_allowed:
            if cur_start is None:
                cur_start = x
        else:
            if cur_start is not None:
                run_len = x - cur_start
                if run_len > best_len:
                    best_len = run_len
                    best_mid = (cur_start + x) // 2
                cur_start = None
    if cur_start is not None:
        run_len = x_end - cur_start
        if run_len > best_len:
            best_len = run_len
            best_mid = (cur_start + x_end) // 2

    if best_mid is None or best_len < max(16, int(w * 0.015)):
        return None
    if col_sums[:best_mid].sum() < 80 or col_sums[best_mid:].sum() < 80:
        return None
    return best_mid


def _rgb_to_png_bytes(rgb: np.ndarray) -> bytes:
    buf = BytesIO()
    Image.fromarray(rgb).save(buf, format="PNG")
    return buf.getvalue()


def extract_page_offline(png_bytes: bytes, page_num: int, _allow_split: bool = True) -> DocumentPage:
    """Offline Vietnamese OCR + table merge + layout reconstruction."""
    pil_img = Image.open(BytesIO(png_bytes)).convert("RGB")
    orig_rgb = np.asarray(pil_img)
    orig_h, orig_w = orig_rgb.shape[:2]
    is_landscape = orig_w > orig_h * 1.12

    if _allow_split and is_landscape:
        split_x = _detect_two_column_gutter(orig_rgb)
        if split_x is not None:
            left_w_pct = round((split_x / float(orig_w)) * 100.0, 1)
            left_png = _rgb_to_png_bytes(orig_rgb[:, :split_x])
            right_png = _rgb_to_png_bytes(orig_rgb[:, split_x:])
            del orig_rgb, pil_img
            left_pg = extract_page_offline(left_png, page_num, _allow_split=False)
            del left_png
            right_pg = extract_page_offline(right_png, page_num, _allow_split=False)
            del right_png
            return DocumentPage(
                page_number=page_num,
                orientation="landscape",
                width_cm=29.7,
                height_cm=21.0,
                blocks=[
                    ColumnsBlock(
                        left_width_pct=left_w_pct,
                        left_blocks=left_pg.blocks,
                        right_blocks=right_pg.blocks,
                    )
                ],
            )

    low_ram = _is_low_ram()
    lock_ctx = _OCR_PAGE_LOCK if low_ram else contextlib.nullcontext()
    with lock_ctx:
        upscale_thresh = 600 if low_ram else 1000
        scale = 2.0 if orig_w < upscale_thresh else 1.0
        work_rgb = (
            cv2.resize(orig_rgb, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
            if scale != 1.0
            else orig_rgb
        )
        work_h, work_w = work_rgb.shape[:2]
        gray = cv2.cvtColor(work_rgb, cv2.COLOR_RGB2GRAY)

        # Step 1: Table grid & merge detection
        detected_tables = _detect_tables(work_rgb, gray, scale)

        # Phase 1: Text box detection (mutually exclusive with Rec engines in low_ram mode)
        if low_ram:
            _release_rec_engines()
        det_engine = _get_det_engine()
        det_res = det_engine(work_rgb)
        raw_boxes: list[tuple[int, int, int, int]] = []
        if det_res.boxes is not None:
            for poly in det_res.boxes:
                xs = [int(p[0]) for p in poly]
                ys = [int(p[1]) for p in poly]
                bx0 = max(0, min(xs))
                by0 = max(0, min(ys))
                bx1 = min(work_w, max(xs))
                by1 = min(work_h, max(ys))
                if bx1 > bx0 + 2 and by1 > by0 + 2:
                    raw_boxes.append((bx0, by0, bx1, by1))
        del det_res
        if low_ram:
            _release_det_engine()
            gc.collect()
            _malloc_trim()

        # Partition boxes into table cells vs outside tables
        table_cell_boxes: list[dict[tuple[int, int], list[tuple[int, int, int, int]]]] = [
            {} for _ in detected_tables
        ]
        outside_boxes: list[tuple[int, int, int, int]] = []

        for box in raw_boxes:
            cx = (box[0] + box[2]) / 2.0
            cy = (box[1] + box[3]) / 2.0
            matched = False
            for t_idx, tbl in enumerate(detected_tables):
                tx0, ty0, tx1, ty1 = tbl.bbox
                if tx0 <= cx <= tx1 and ty0 <= cy <= ty1:
                    for r, c, rs, cs in tbl.cells:
                        if (
                            tbl.grid_xs[c] <= cx <= tbl.grid_xs[c + cs]
                            and tbl.grid_ys[r] <= cy <= tbl.grid_ys[r + rs]
                        ):
                            table_cell_boxes[t_idx].setdefault((r, c), []).append(box)
                            matched = True
                            break
                    if matched:
                        break
            if not matched:
                outside_boxes.append(box)

        # Phase 2: Recognition & layout reconstruction (releases VietOCR Rec ONNX after page)
        positioned_blocks: list[tuple[float, Block]] = []
        try:
            for t_idx, tbl in enumerate(detected_tables):
                t_block = _build_table_block(tbl, table_cell_boxes[t_idx], work_rgb, gray, scale)
                positioned_blocks.append((float(tbl.bbox[1]), t_block))

            # Group outside boxes into horizontal bands -> lines (splitting top 25% on wide gaps)
            if outside_boxes:
                med_h = float(np.median([b[3] - b[1] for b in outside_boxes]))
                sorted_out = sorted(outside_boxes, key=lambda b: ((b[1] + b[3]) / 2.0, b[0]))
                bands: list[list[tuple[int, int, int, int]]] = []
                for b in sorted_out:
                    cy = (b[1] + b[3]) / 2.0
                    if bands and abs(cy - np.mean([(x[1] + x[3]) / 2.0 for x in bands[-1]])) < 0.55 * med_h:
                        bands[-1].append(b)
                    else:
                        bands.append([b])

                # Split bands in top 25% across wide horizontal gap (> 0.06 * work_w),
                # but track segment count per band so 3+ column top rows don't collapse into 2-col HeaderColumnsBlock.
                segments: list[tuple[list[tuple[int, int, int, int]], int, int, int]] = []
                for band in bands:
                    band.sort(key=lambda b: b[0])
                    band_cy = float(np.mean([(b[1] + b[3]) / 2.0 for b in band]))
                    if band_cy < 0.25 * work_h and len(band) > 1:
                        splits: list[list[tuple[int, int, int, int]]] = [[band[0]]]
                        for b in band[1:]:
                            if b[0] - splits[-1][-1][2] > 0.06 * work_w:
                                splits.append([b])
                            else:
                                splits[-1].append(b)
                        if len(splits) >= 3:
                            # 3+ horizontal columns on a single top row -> tabular row, not 2-col header
                            segments.append((band, 0, work_w, len(splits)))
                        else:
                            for idx_s, seg in enumerate(splits):
                                s_left = 0 if idx_s == 0 else (splits[idx_s - 1][-1][2] + seg[0][0]) // 2
                                s_right = work_w if idx_s == len(splits) - 1 else (seg[-1][2] + splits[idx_s + 1][0][0]) // 2
                                segments.append((seg, s_left, s_right, len(splits)))
                    else:
                        segments.append((band, 0, work_w, 1))

                lines: list[_TextLine] = []
                line_band_splits: dict[int, int] = {}
                for seg, bound_left, bound_right, n_splits in segments:
                    seg.sort(key=lambda b: b[0])
                    seg_y0 = min(b[1] for b in seg)
                    seg_y1 = max(b[3] for b in seg)
                    parts: list[str] = []
                    word_spans_for_metrics: list[tuple[int, int]] = []

                    for i, (bx0, by0, bx1, by1) in enumerate(seg):
                        raw_t, w_ranges = _recognize_with_internal_dots(work_rgb, gray, bx0, by0, bx1, by1, scale)
                        t = _clean_viet_text(raw_t)
                        word_spans_for_metrics.extend(w_ranges)
                        if not t:
                            continue
                        if parts:
                            prev_x1 = seg[i - 1][2]
                            dot_gap = _detect_dot_run(gray, seg_y0, seg_y1, prev_x1 + 2, bx0 - 2, scale)
                            if dot_gap:
                                dots = "." * dot_gap[2]
                                if parts[-1].endswith("."):
                                    parts.append(f"{dots} {t}")
                                else:
                                    parts.append(f" {dots} {t}")
                            else:
                                parts.append(f" {t}")
                        else:
                            # Check leading dots before first box
                            lead = _detect_dot_run(gray, seg_y0, seg_y1, max(bound_left, bx0 - int(80 * scale)), bx0 - 2, scale)
                            if lead:
                                dots = "." * lead[2]
                                t_clean = t.lstrip(".- ")
                                sep = ", " if ("," in t[:4] or t_clean.lower().startswith("ngày")) else " "
                                parts.append(f"{dots}{sep}{t_clean}")
                            else:
                                parts.append(t)

                    if not parts:
                        continue
                    full_text = _clean_viet_text("".join(parts))

                    # Check trailing dots after last box
                    last_x1 = seg[-1][2]
                    trail = _detect_dot_run(
                        gray,
                        seg_y0,
                        seg_y1,
                        last_x1 + 2,
                        min(bound_right, int(work_w * 0.94)),
                        scale,
                    )
                    if trail and (trail[0] - last_x1) <= int(65 * scale) and not full_text.endswith("..."):
                        dots = "." * trail[2]
                        full_text = f"{full_text.rstrip('.')} {dots}" if not full_text.endswith(":") else f"{full_text}{dots}"

                    lx0 = min(b[0] for b in seg)
                    lx1 = max(b[2] for b in seg)
                    # Measure stroke boldness and italic shear on actual word spans (excluding dot leaders)
                    m_x0 = min(r[0] for r in word_spans_for_metrics) if word_spans_for_metrics else lx0
                    m_x1 = max(r[1] for r in word_spans_for_metrics) if word_spans_for_metrics else lx1
                    b_score = _stroke_bold_score(gray, m_x0, seg_y0, m_x1, seg_y1)
                    i_pos, i_neg = _italic_score(gray, m_x0, seg_y0, m_x1, seg_y1)
                    ln_obj = _TextLine(
                        x0=lx0,
                        y0=seg_y0,
                        x1=lx1,
                        y1=seg_y1,
                        text=full_text,
                        bold_score=b_score,
                        italic_pos=i_pos,
                        italic_neg=i_neg,
                    )
                    lines.append(ln_obj)
                    line_band_splits[id(ln_obj)] = n_splits

                body_scores = [ln.bold_score for ln in lines if not _is_all_caps(ln.text) and ln.bold_score > 0]
                # Use 25th percentile as regular-text stroke baseline so bold-heavy forms (e.g. surveys) calibrate cleanly
                body_bold_med = float(np.percentile(body_scores, 25)) if body_scores else 0.0
                left_margin = float(np.percentile([ln.x0 for ln in lines], 15)) if lines else 0.0

                # Step 3: 2-Column Borderless Header Detection (top 25% cluster, disjoint x, y overlap, max 2 cols/band)
                top_candidates = sorted([ln for ln in lines if ln.y_center < 0.25 * work_h], key=lambda l: l.y0)
                top_lines: list[_TextLine] = []
                for ln in top_candidates:
                    if top_lines and (ln.y0 - max(t.y1 for t in top_lines)) > 1.15 * med_h:
                        break
                    top_lines.append(ln)
                has_multi_col_row = any(line_band_splits.get(id(ln), 1) >= 3 for ln in top_lines)
                left_hdr = sorted([ln for ln in top_lines if ln.x_center < 0.45 * work_w], key=lambda l: l.y_center)
                right_hdr = sorted([ln for ln in top_lines if ln.x_center > 0.42 * work_w], key=lambda l: l.y_center)
                header_used: set[int] = set()

                if not has_multi_col_row and left_hdr and right_hdr:
                    disjoint_x = max(ln.x1 for ln in left_hdr) < min(ln.x0 for ln in right_hdr)
                    has_y_overlap = any(
                        abs(l_ln.y_center - r_ln.y_center) < 0.8 * med_h
                        for l_ln in left_hdr
                        for r_ln in right_hdr
                    )
                    if disjoint_x and has_y_overlap:
                        mid_x = (max(ln.x1 for ln in left_hdr) + min(ln.x0 for ln in right_hdr)) / 2.0
                        left_pct = round(max(25.0, min(55.0, mid_x / work_w * 100.0)), 1)
                        right_paragraphs: list[ParagraphBlock] = []
                        for ln in right_hdr:
                            p = _make_paragraph(ln, body_bold_med, left_margin, work_w, gray, force_align="center")
                            # Vietnamese official document right-header date line (ngày... tháng... năm...) is italic
                            if re.search(r"ngày.*tháng.*năm", ln.text, flags=re.IGNORECASE):
                                for run in p.runs:
                                    run.italic = True
                                    run.bold = False
                            right_paragraphs.append(p)
                        hdr_block = HeaderColumnsBlock(
                            left_width_pct=left_pct,
                            left_lines=[
                                _make_paragraph(ln, body_bold_med, left_margin, work_w, gray, force_align="center")
                                for ln in left_hdr
                            ],
                            right_lines=right_paragraphs,
                        )
                        positioned_blocks.append((float(min(ln.y0 for ln in left_hdr + right_hdr)), hdr_block))
                        for ln in left_hdr + right_hdr:
                            header_used.add(id(ln))

                # Step 3b: Detect horizontal divider rules & closed rectangular text boxes (outside detected tables)
                h_rules_y: list[float] = []
                box_rects: list[tuple[int, int, int, int]] = []
                _, bin_inv = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
                h_kern = cv2.getStructuringElement(cv2.MORPH_RECT, (max(40, int(work_w * 0.16)), 1))
                h_mask = cv2.morphologyEx(bin_inv, cv2.MORPH_OPEN, h_kern)
                num_lbl, _, stats, _ = cv2.connectedComponentsWithStats(h_mask)
                for lbl in range(1, num_lbl):
                    rx, ry, rw, rh, _ = stats[lbl]
                    if rw >= int(work_w * 0.15) and rh <= int(10 * scale):
                        rcy = ry + rh / 2.0
                        in_tbl = any(
                            tb_y0 - 4 <= rcy <= tb_y1 + 4
                            for tb_y0, tb_y1 in ((t.bbox[1], t.bbox[3]) for t in detected_tables)
                        )
                        if not in_tbl:
                            h_rules_y.append(rcy)

                contours, _ = cv2.findContours(bin_inv, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
                for cnt in contours:
                    bx, by, bw, bh = cv2.boundingRect(cnt)
                    if bw >= max(50, int(work_w * 0.08)) and bw <= int(work_w * 0.75) and int(med_h * 0.9) <= bh <= int(med_h * 4.2):
                        in_tbl = any(
                            tb_x0 - 6 <= bx and bx + bw <= tb_x1 + 6 and tb_y0 - 6 <= by and by + bh <= tb_y1 + 6
                            for tb_x0, tb_y0, tb_x1, tb_y1 in (t.bbox for t in detected_tables)
                        )
                        if in_tbl:
                            continue
                        # Verify all 4 edges have dark border pixels (true closed box, not underline)
                        top_d = np.mean(bin_inv[by : min(work_h, by + 3), bx : bx + bw] > 0)
                        bot_d = np.mean(bin_inv[max(0, by + bh - 3) : by + bh, bx : bx + bw] > 0)
                        lft_d = np.mean(bin_inv[by : by + bh, bx : min(work_w, bx + 3)] > 0)
                        rgt_d = np.mean(bin_inv[by : by + bh, max(0, bx + bw - 3) : bx + bw] > 0)
                        if top_d > 0.55 and bot_d > 0.55 and lft_d > 0.55 and rgt_d > 0.55:
                            box_rects.append((bx, by, bx + bw, by + bh))

                def _in_box(lx0: int, ly0: int, lx1: int, ly1: int) -> bool:
                    cx, cy = (lx0 + lx1) / 2.0, (ly0 + ly1) / 2.0
                    return any(bx0 <= cx <= bx1 and by0 <= cy <= by1 for bx0, by0, bx1, by1 in box_rects)

                # Step 4: Detect contiguous 2-column borderless blocks in body (e.g. Author | Chapter lists)
                body_lines = [ln for ln in lines if id(ln) not in header_used]
                body_bands = [b for b in bands if float(np.mean([(x[1] + x[3]) / 2.0 for x in b])) >= 0.25 * work_h]
                two_col_band_y: set[int] = set()
                two_col_rows: list[tuple[float, str, str, float, bool]] = []
                for band in body_bands:
                    band.sort(key=lambda b: b[0])
                    if len(band) < 2:
                        continue
                    splits_b: list[list[tuple[int, int, int, int]]] = [[band[0]]]
                    for b in band[1:]:
                        if b[0] - splits_b[-1][-1][2] > 0.055 * work_w:
                            splits_b.append([b])
                        else:
                            splits_b[-1].append(b)
                    if len(splits_b) == 2:
                        l_seg, r_seg = splits_b[0], splits_b[1]
                        l_txt = _clean_viet_text(" ".join(_recognize_with_internal_dots(work_rgb, gray, *bx, scale)[0] for bx in l_seg))
                        r_txt = _clean_viet_text(" ".join(_recognize_with_internal_dots(work_rgb, gray, *bx, scale)[0] for bx in r_seg))
                        if l_txt and r_txt:
                            by0 = min(b[1] for b in band)
                            lx0_s, ly0_s = min(b[0] for b in l_seg), min(b[1] for b in l_seg)
                            lx1_s, ly1_s = max(b[2] for b in l_seg), max(b[3] for b in l_seg)
                            mid = (lx1_s + r_seg[0][0]) / 2.0
                            two_col_rows.append((float(by0), l_txt, r_txt, mid, _in_box(lx0_s, ly0_s, lx1_s, ly1_s)))
                            two_col_band_y.add(by0)

                if len(two_col_rows) >= 2:
                    avg_mid = float(np.mean([r[3] for r in two_col_rows]))
                    left_pct_b = round(max(30.0, min(70.0, avg_mid / work_w * 100.0)), 1)
                    positioned_blocks.append((
                        two_col_rows[0][0],
                        HeaderColumnsBlock(
                            left_width_pct=left_pct_b,
                            left_lines=[
                                ParagraphBlock(align="left", space_after_pt=4.0, box_border=r[4], runs=[TextRun(text=r[1], bold=False, size_pt=12.0)])
                                for r in two_col_rows
                            ],
                            right_lines=[
                                ParagraphBlock(align="left", space_after_pt=4.0, runs=[TextRun(text=r[2], bold=False, size_pt=12.0)])
                                for r in two_col_rows
                            ],
                        ),
                    ))
                    body_lines = [ln for ln in body_lines if ln.y0 not in two_col_band_y]

                right_edge = max((ln.x1 for ln in body_lines), default=0)
                text_span = max(1.0, float(right_edge) - left_margin)
                table_ys = [float(pos) for pos, blk in positioned_blocks if isinstance(blk, TableBlock)]

                prev_ln: _TextLine | None = None
                prev_first_x0: float = 0.0
                prev_p_entry: tuple[float, ParagraphBlock] | None = None
                for ln in body_lines:
                    p_block = _make_paragraph(ln, body_bold_med, left_margin, work_w, gray)
                    if _in_box(ln.x0, ln.y0, ln.x1, ln.y1):
                        p_block.box_border = True
                    elif any(0 <= (ry - ln.y1) <= 1.6 * med_h for ry in h_rules_y):
                        p_block.bottom_border = True

                    is_footer_line = ln.y_center > 0.85 * work_h and len(ln.text.strip()) <= 24
                    if is_footer_line:
                        p_block.is_footer = True
                        p_block.space_before_pt = 18.0
                        if ln.x0 < 0.25 * work_w and ln.x1 < 0.45 * work_w:
                            p_block.align = "left"
                        elif ln.x1 > 0.72 * work_w:
                            p_block.align = "right"
                        else:
                            p_block.align = "center"

                    can_merge = False
                    if prev_ln is not None and prev_p_entry is not None and not is_footer_line and not p_block.bottom_border and not p_block.box_border:
                        prev_p = prev_p_entry[1]
                        has_table_between = any(prev_ln.y0 < ty < ln.y0 for ty in table_ys)
                        prev_txt = "".join(r.text for r in prev_p.runs).rstrip()
                        cur_txt = "".join(r.text for r in p_block.runs).lstrip()
                        dy = float(ln.y0 - prev_ln.y1)
                        same_style = (
                            len(prev_p.runs) == 1
                            and len(p_block.runs) == 1
                            and prev_p.runs[0].bold == p_block.runs[0].bold
                            and prev_p.runs[0].italic == p_block.runs[0].italic
                        )
                        prev_is_indented_start = left_margin + 0.018 * work_w <= prev_first_x0 <= left_margin + 0.16 * work_w
                        prev_near_left = prev_first_x0 <= left_margin + 0.04 * work_w or prev_is_indented_start
                        can_merge = (
                            not has_table_between
                            and not prev_p.box_border
                            and not prev_p.is_footer
                            and prev_near_left
                            and not _is_all_caps(prev_txt)
                            and p_block.align == "left"
                            and same_style
                            and text_span >= 0.45 * work_w
                            and prev_ln.x1 >= right_edge - 0.16 * text_span
                            and 0.0 <= dy <= 1.25 * med_h
                            and ln.x0 <= left_margin + 0.04 * work_w
                            and "..." not in prev_txt
                            and "..." not in cur_txt
                            and not prev_txt.endswith(":")
                            and not re.match(r"^(\d+[\.\)]|[-\•\*]|Chương|Điều|Phần|Khoản)\b", cur_txt)
                        )
                    if can_merge and prev_p_entry is not None:
                        cur_txt = "".join(r.text for r in p_block.runs).lstrip()
                        prev_p_entry[1].runs[0].text = prev_p_entry[1].runs[0].text.rstrip() + " " + cur_txt
                        prev_p_entry[1].align = "justify"
                        if prev_first_x0 >= left_margin + 0.018 * work_w:
                            prev_p_entry[1].first_line_indent_pt = 18.0
                        prev_ln = ln
                        continue

                    if prev_ln is not None and not is_footer_line:
                        dy_gap = float(ln.y0 - prev_ln.y1)
                        if dy_gap > 1.3 * med_h:
                            p_block.space_before_pt = round(min(48.0, (dy_gap / max(1.0, med_h)) * 7.5), 1)

                    positioned_blocks.append((float(ln.y0), p_block))
                    prev_ln = ln
                    prev_first_x0 = float(ln.x0)
                    prev_p_entry = (float(ln.y0), p_block)
        finally:
            if low_ram:
                _release_rec_engines()
                gc.collect()
                _malloc_trim()

        del work_rgb, gray, pil_img, orig_rgb

    positioned_blocks.sort(key=lambda item: item[0])
    if low_ram:
        gc.collect()
        _malloc_trim()
    return DocumentPage(
        page_number=page_num,
        orientation="landscape" if is_landscape else "portrait",
        width_cm=29.7 if is_landscape else 21.0,
        height_cm=21.0 if is_landscape else 29.7,
        blocks=[blk for _, blk in positioned_blocks],
    )
