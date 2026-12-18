from __future__ import annotations

import gc
import json
import os
from io import BytesIO
from pathlib import Path

import numpy as np
import pymupdf as fitz
from PIL import Image, ImageOps

from .offline_ocr import _detect_two_column_gutter, _malloc_trim, _rgb_to_png_bytes, extract_page_offline
from .schema import (
    ColumnsBlock,
    DocumentIR,
    DocumentPage,
    HeaderColumnsBlock,
    ImageBlock,
    ParagraphBlock,
    TableBlock,
    TableCell,
    TextRun,
)

VISION_PROMPT = """Bạn là chuyên gia số hóa tài liệu hành chính, hóa đơn, hợp đồng và biểu mẫu tiếng Việt.
Hãy phân tích hình ảnh trang tài liệu này và trả về JSON theo đúng cấu trúc `DocumentIR` (chỉ trả về JSON hợp lệ, không markdown) để tái tạo lại file Word (.docx) và Excel (.xlsx) GIỐNG HỆT BẢN GỐC, KHÔNG HƯ FORMAT VÀ KHÔNG LỖI FONT TIẾNG VIỆT UTF-8.

Quy tắc bắt buộc:
1. Giữ nguyên 100% dấu tiếng Việt UTF-8, dấu chấm điền khuyết (.....), số hiệu, ngày tháng.
2. Nếu đầu trang có bố cục 2 cột không viền (ví dụ: bên trái là TÊN CÔNG TY / Số hiệu, bên phải là CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM / Độc lập - Tự do - Hạnh phúc / ngày tháng), dùng block `type: "header_columns"` với `left_lines` và `right_lines` (căn `center`).
3. Tiêu đề chính, phụ đề nghiêng, dòng "Kính gửi: ...", các mục 1., 2., đoạn văn: dùng block `type: "paragraph"` với `align` (`left` | `center` | `right` | `justify`), `first_line_indent_pt` (thụt đầu dòng ~18pt nếu đoạn văn có thụt đầu dòng), `box_border: true` (nếu đoạn/tên được đóng khung hộp 4 cạnh), `is_footer: true` (nếu là số trang/chú thích chân trang ở cuối trang), và mảng `runs` phân tách rõ `bold`, `italic`, `underline`, `size_pt`.
4. Với MỌI bảng biểu: dùng block `type: "table"`, `bordered: true`, xác định chính xác tỷ lệ cột `col_widths_pct` (tổng ~100), và đặt đúng `rowspan` / `colspan` cho các ô gộp (ví dụ ô "STT" gộp 2 dòng -> `rowspan: 2`, ô "Đánh giá" gộp 5 cột -> `colspan: 5`, ô "Tổng cộng" gộp 4 cột -> `colspan: 4`). Lưu ý: hàng bên dưới chỉ liệt kê các ô KHÔNG bị ô phía trên gộp đè lên.
5. Nếu ô bảng trống (như hàng trống để điền), giữ nguyên chuỗi rỗng `""` để không mất dòng.
"""

def _resolve_page_range(total_pages: int, page_from: int | None, page_to: int | None) -> tuple[int, int]:
    start = 1 if page_from is None else max(1, page_from)
    end = total_pages if page_to is None else min(total_pages, page_to)
    if start > total_pages or start > end:
        raise ValueError(f"Khoảng trang không hợp lệ ({start}–{end} trên tổng {total_pages} trang)")
    return start, end


def _open_pdf(pdf_bytes: bytes | None, file_path: str | Path | None = None):
    if file_path is not None:
        try:
            return fitz.open(str(file_path))
        except Exception as exc:
            gc.collect()
            raise ValueError(f"INVALID_PDF: {exc}") from exc
    if not pdf_bytes:
        raise ValueError("INVALID_PDF: Empty PDF payload")
    try:
        return fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        raise ValueError(f"INVALID_PDF: {exc}") from exc


def pdf_bytes_to_page_pngs(
    pdf_bytes: bytes | None = None,
    dpi: int = 180,
    max_pages: int | None = None,
    page_from: int | None = None,
    page_to: int | None = None,
    file_path: str | Path | None = None,
) -> list[tuple[int, bytes]]:
    """Render selected PDF pages into (1-based page_num, PNG bytes) using PyMuPDF."""
    doc = _open_pdf(pdf_bytes, file_path)
    images: list[tuple[int, bytes]] = []
    zoom = dpi / 72.0
    mat = fitz.Matrix(zoom, zoom)
    try:
        start, end = _resolve_page_range(len(doc), page_from, page_to)
        for pno in range(start, end + 1):
            if max_pages is not None and len(images) >= max_pages:
                break
            pix = doc[pno - 1].get_pixmap(matrix=mat, alpha=False)
            images.append((pno, pix.tobytes("png")))
            del pix
    finally:
        doc.close()
    if not images:
        raise ValueError("INVALID_PDF: No pages found")
    return images


def _sanitize_pdf_text(txt: str) -> str:
    txt = txt.replace("\uf3c5", "📍")
    return "".join(ch for ch in txt if not ("\ue000" <= ch <= "\uf8ff"))


def _collect_pdf_drawings(page) -> tuple[list[fitz.Rect], list[float]]:
    """Detect vector-outlined bold glyph rects and horizontal divider rules."""
    bold_rects: list[fitz.Rect] = []
    h_rules: list[float] = []
    pw = page.rect.width or 595.0
    for dr in page.get_drawings():
        r = fitz.Rect(dr["rect"])
        fill = dr.get("fill")
        stroke = dr.get("color")
        is_dark_fill = isinstance(fill, (tuple, list)) and len(fill) >= 3 and max(fill[:3]) < 0.45
        is_nonwhite_stroke = isinstance(stroke, (tuple, list)) and len(stroke) >= 3 and min(stroke[:3]) < 0.85
        if 0 < r.height <= 3.5 and r.width >= pw * 0.45 and (is_dark_fill or is_nonwhite_stroke):
            h_rules.append(r.y0)
        elif is_dark_fill and len(dr.get("items", [])) >= 8 and 5.0 <= r.height <= 36.0:
            bold_rects.append(r)
    return bold_rects, sorted(h_rules)


def _is_span_bold(span: dict, bold_rects: list[fitz.Rect]) -> bool:
    flags = int(span.get("flags", 0))
    font_name = (span.get("font") or "").lower()
    if bool(flags & 16) or "bold" in font_name or "black" in font_name or "heavy" in font_name:
        return True
    srect = fitz.Rect(span["bbox"])
    for br in bold_rects:
        if srect.intersects(br):
            inter = srect & br
            if inter.height >= min(srect.height, br.height) * 0.45:
                return True
    return False


def _line_to_runs(line: dict, bold_rects: list[fitz.Rect]) -> list[TextRun]:
    runs: list[TextRun] = []
    for s in line.get("spans", []):
        txt = _sanitize_pdf_text(s.get("text", ""))
        if not txt:
            continue
        flags = int(s.get("flags", 0))
        font_name = (s.get("font") or "").lower()
        bold = _is_span_bold(s, bold_rects)
        italic = bool(flags & 2) or "italic" in font_name or "oblique" in font_name
        size_pt = round(float(s.get("size", 11.5)), 1)
        if runs and runs[-1].bold == bold and runs[-1].italic == italic and abs(runs[-1].size_pt - size_pt) < 0.5:
            runs[-1].text += txt
        else:
            runs.append(TextRun(text=txt, bold=bold, italic=italic, size_pt=size_pt))
    return runs


def _extract_native_pdf_pages(
    pdf_bytes: bytes | None = None,
    max_pages: int | None = None,
    page_from: int | None = None,
    page_to: int | None = None,
    file_path: str | Path | None = None,
) -> list[DocumentPage] | None:
    """If PDF has selectable text/tables, extract cleanly with PyMuPDF preserving layout, bold outlines, and rules."""
    doc = _open_pdf(pdf_bytes, file_path)
    try:
        if page_from is not None or page_to is not None:
            start, end = _resolve_page_range(len(doc), page_from, page_to)
            start_idx, end_idx = start - 1, end
        else:
            start_idx = 0
            end_idx = len(doc) if max_pages is None else min(len(doc), max_pages)

        total_chars = sum(len(doc[i].get_text("text").strip()) for i in range(start_idx, end_idx))
        if total_chars < 30:
            doc.close()
            return None  # Scanned PDF -> use image OCR

        # Detect scanned PDFs with a hidden OCR text layer (e.g. full-page or 2-up spread JBIG2/raster images)
        for i in range(start_idx, end_idx):
            page = doc[i]
            page_area = (page.rect.width or 595.0) * (page.rect.height or 842.0)
            if page_area > 0:
                img_area = 0.0
                for img_info in page.get_images(full=True):
                    rects = page.get_image_rects(int(img_info[0]))
                    for r in rects:
                        img_area += max(0.0, r.width) * max(0.0, r.height)
                if img_area >= page_area * 0.65:
                    doc.close()
                    return None
    except Exception:
        doc.close()
        raise

    pages: list[DocumentPage] = []
    for i in range(start_idx, end_idx):
        page = doc[i]
        pw = page.rect.width or 595.0
        ph = page.rect.height or 842.0
        tables = page.find_tables()
        table_rects = [fitz.Rect(t.bbox) for t in tables.tables] if tables else []
        bold_rects, h_rules = _collect_pdf_drawings(page)

        raw_lines: list[dict] = []
        text_dict = page.get_text("dict")
        for b in text_dict.get("blocks", []):
            if b.get("type") != 0:
                continue
            rect = fitz.Rect(b["bbox"])
            if any(rect.intersects(tr) for tr in table_rects):
                continue
            for line in b.get("lines", []):
                runs = _line_to_runs(line, bold_rects)
                if not any(r.text.strip() for r in runs):
                    continue
                x0, y0, x1, y1 = line["bbox"]
                raw_lines.append({"x0": x0, "y0": y0, "x1": x1, "y1": y1, "runs": runs})

        # Group text lines that share the same vertical baseline (2-column rows vs single lines)
        raw_lines.sort(key=lambda ln: (round(ln["y0"], 1), ln["x0"]))
        rows_by_y: list[list[dict]] = []
        for ln in raw_lines:
            if rows_by_y and abs(ln["y0"] - rows_by_y[-1][0]["y0"]) <= 4.5:
                rows_by_y[-1].append(ln)
            else:
                rows_by_y.append([ln])

        items: list[tuple[float, object, dict]] = []
        for row_idx, row_lines in enumerate(rows_by_y):
            row_lines.sort(key=lambda ln: ln["x0"])
            y0 = min(ln["y0"] for ln in row_lines)
            y1 = max(ln["y1"] for ln in row_lines)
            next_y0 = min(ln["y0"] for ln in rows_by_y[row_idx + 1]) if row_idx + 1 < len(rows_by_y) else y1 + 30.0
            has_rule = any((y1 - 2.0) <= ry <= min(y1 + 14.0, next_y0) for ry in h_rules)

            # Merge segments that are close together (< 28pt gap) on the same line
            merged_segs: list[dict] = []
            for ln in row_lines:
                if merged_segs and (ln["x0"] - merged_segs[-1]["x1"]) < 28.0:
                    prev = merged_segs[-1]
                    if prev["runs"] and ln["runs"] and not prev["runs"][-1].text.endswith(" ") and not ln["runs"][0].text.startswith(" "):
                        prev["runs"].append(TextRun(text=" ", size_pt=prev["runs"][-1].size_pt))
                    prev["runs"].extend(ln["runs"])
                    prev["x1"] = max(prev["x1"], ln["x1"])
                else:
                    merged_segs.append({"x0": ln["x0"], "x1": ln["x1"], "runs": list(ln["runs"])})

            if len(merged_segs) == 2:
                left_seg, right_seg = merged_segs[0], merged_segs[1]
                right_w = right_seg["x1"] - right_seg["x0"]
                right_align = "right" if (right_seg["x1"] >= pw * 0.78 and right_w < pw * 0.28) else "left"
                left_pct = 28.0 if right_align == "left" else 72.0
                right_pct = 100.0 - left_pct
                tbl = TableBlock(
                    bordered=False,
                    col_widths_pct=[left_pct, right_pct],
                    rows=[[
                        TableCell(runs=left_seg["runs"], align="left"),
                        TableCell(runs=right_seg["runs"], align=right_align),
                    ]],
                )
                items.append((y0, tbl, {"is_2col": True, "has_rule": has_rule, "left_pct": left_pct, "y0": y0, "y1": y1}))
            else:
                # Flatten into single paragraph
                comb_runs: list[TextRun] = []
                for idx_s, seg in enumerate(merged_segs):
                    if idx_s > 0:
                        comb_runs.append(TextRun(text="   ", size_pt=seg["runs"][0].size_pt))
                    comb_runs.extend(seg["runs"])
                x0 = merged_segs[0]["x0"]
                x1 = merged_segs[-1]["x1"]
                mid = (x0 + x1) / 2.0
                is_centered = abs(mid - pw / 2.0) <= 22.0 and (x1 - x0) < pw * 0.78
                align = "center" if is_centered else "left"
                max_sz = max(r.size_pt for r in comb_runs)
                pb = ParagraphBlock(
                    align=align,
                    space_before_pt=4.0 if max_sz >= 11.5 else 0.0,
                    space_after_pt=4.0,
                    bottom_border=has_rule,
                    runs=comb_runs,
                )
                items.append((y0, pb, {"is_2col": False, "x0": x0, "x1": x1, "y0": y0, "y1": y1, "max_sz": max_sz}))

        if tables:
            for t in tables.tables:
                rows = []
                for r_idx, row in enumerate(t.extract()):
                    rows.append([
                        TableCell(text=(c or "").strip(), bold=(r_idx == 0), align="center" if r_idx == 0 else "left")
                        for c in row
                    ])
                if rows:
                    items.append((t.bbox[1], TableBlock(rows=rows), {"is_2col": False}))

        # Preserve embedded logos, diagrams, and screenshots as crisp ImageBlocks
        seen_xrefs: set[int] = set()
        for img_info in page.get_images(full=True):
            xref = int(img_info[0])
            if xref in seen_xrefs:
                continue
            seen_xrefs.add(xref)
            rects = page.get_image_rects(xref)
            if not rects:
                continue
            r = rects[0]
            if r.width < 22 or r.height < 18 or (r.width * r.height) > (pw * page.rect.height * 0.92):
                continue
            try:
                extracted = doc.extract_image(xref)
                img_bytes = extracted.get("image")
                ext_name = extracted.get("ext", "png").lower()
                if not img_bytes:
                    continue
                if ext_name not in ("png", "jpeg", "jpg", "webp"):
                    img_bytes = normalize_image_to_png(img_bytes)
                    ext_name = "png"
                mime = "image/jpeg" if ext_name in ("jpg", "jpeg") else f"image/{ext_name}"
                b64 = base64.b64encode(img_bytes).decode("ascii")
                width_pct = round(max(10.0, min(95.0, (r.width / pw) * 100.0)), 1)
                mid_x = (r.x0 + r.x1) / 2.0
                align = "left" if mid_x < pw * 0.35 else ("right" if mid_x > pw * 0.65 else "center")
                items.append((r.y0, ImageBlock(data_url=f"data:{mime};base64,{b64}", width_pct=width_pct, align=align), {"is_2col": False}))
            except Exception:
                continue

        items.sort(key=lambda x: x[0])

        # Coalesce consecutive wrapped body lines into smooth paragraphs & consecutive 2-col skill rows
        blocks = []
        prev_meta: dict | None = None
        for _, blk, meta in items:
            # Wrapped continuation of right cell in a [28, 72] key-value table (e.g. KỸ NĂNG)
            if (
                isinstance(blk, ParagraphBlock)
                and blocks
                and isinstance(blocks[-1], TableBlock)
                and not blocks[-1].bordered
                and prev_meta
                and prev_meta.get("is_2col")
                and prev_meta.get("left_pct") == 28.0
                and meta.get("x0", 0) >= pw * 0.22
                and 0.0 <= (meta.get("y0", 0) - prev_meta.get("y1", 0)) <= 14.0
            ):
                right_cell = blocks[-1].rows[-1][1]
                right_cell.runs.append(TextRun(text=" ", size_pt=blk.runs[0].size_pt))
                right_cell.runs.extend(blk.runs)
                prev_meta["y1"] = meta.get("y1", prev_meta.get("y1", 0))
                continue
            if isinstance(blk, ParagraphBlock) and blocks and isinstance(blocks[-1], ParagraphBlock) and prev_meta and not prev_meta.get("is_2col"):
                prev_pb: ParagraphBlock = blocks[-1]
                cur_txt = "".join(r.text for r in blk.runs).lstrip()
                prev_txt = "".join(r.text for r in prev_pb.runs).rstrip()
                all_bold_cur = all(r.bold for r in blk.runs if r.text.strip())
                is_bullet_cont = prev_txt.lstrip().startswith(("•", "-", "*")) and not cur_txt.startswith(("•", "-", "*"))
                same_indent = abs(meta.get("x0", 0) - prev_meta.get("x0", 0)) <= 12.0 or bool(cur_txt and not cur_txt.startswith(("•", "-", "*")))
                dy = meta.get("y0", 0) - prev_meta.get("y1", 0)
                can_merge = (
                    prev_pb.align == "left"
                    and blk.align == "left"
                    and not prev_pb.bottom_border
                    and not blk.bottom_border
                    and (not all_bold_cur or is_bullet_cont)
                    and prev_meta.get("x1", 0) >= pw * 0.72
                    and not cur_txt.startswith(("•", "-", "*"))
                    and not prev_txt.endswith((".", ":", ";"))
                    and 0.0 <= dy <= meta.get("max_sz", 10.0) * 1.3
                    and same_indent
                )
                if can_merge:
                    prev_pb.runs.append(TextRun(text=" ", size_pt=blk.runs[0].size_pt))
                    prev_pb.runs.extend(blk.runs)
                    prev_meta = meta
                    continue
            if isinstance(blk, TableBlock) and not blk.bordered and blocks and isinstance(blocks[-1], TableBlock) and not blocks[-1].bordered and prev_meta and prev_meta.get("is_2col") and meta.get("is_2col") and prev_meta.get("left_pct") == meta.get("left_pct") == 28.0:
                blocks[-1].rows.extend(blk.rows)
                prev_meta = meta
                continue
            blocks.append(blk)
            prev_meta = meta

        orientation = "landscape" if pw > ph * 1.12 else "portrait"
        width_cm = round(pw * 2.54 / 72.0, 2)
        height_cm = round(ph * 2.54 / 72.0, 2)
        pages.append(
            DocumentPage(
                page_number=i + 1,
                orientation=orientation,
                width_cm=width_cm,
                height_cm=height_cm,
                blocks=blocks,
            )
        )

    doc.close()
    return pages


def normalize_image_to_png(raw_bytes: bytes) -> bytes:
    """Convert any image (webp, jpg, png, bmp, tiff) into clean RGB PNG bytes with white background."""
    if not raw_bytes:
        raise ValueError("INVALID_IMAGE: Empty image payload")
    try:
        img = Image.open(BytesIO(raw_bytes))
        img.load()
        img = ImageOps.exif_transpose(img)
    except Exception as exc:
        raise ValueError(f"INVALID_IMAGE: {exc}") from exc

    has_alpha = img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info)
    if has_alpha:
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, rgba).convert("RGB")
    elif img.mode != "RGB":
        img = img.convert("RGB")

    out = BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def _extract_page_with_gemini(png_bytes: bytes, page_num: int, api_key: str, model: str) -> DocumentPage:
    from google import genai
    from google.genai import types

    with Image.open(BytesIO(png_bytes)) as im:
        img_w, img_h = im.size
    is_landscape = img_w > img_h * 1.12

    client = genai.Client(api_key=api_key)
    prompt = f"{VISION_PROMPT}\nĐây là trang số {page_num}. Hãy trả về JSON của một `DocumentPage`."
    candidates = [model]
    if model != "gemini-2.5-flash-lite":
        candidates.append("gemini-2.5-flash-lite")

    last_exc: Exception | None = None
    response = None
    for idx, mdl in enumerate(candidates):
        use_schema = True
        for attempt in range(2):
            try:
                cfg = types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=DocumentPage if use_schema else None,
                    temperature=0.1,
                )
                response = client.models.generate_content(
                    model=mdl,
                    contents=[types.Part.from_bytes(data=png_bytes, mime_type="image/png"), prompt],
                    config=cfg,
                )
                if response.text:
                    data = json.loads(response.text)
                    page = DocumentPage.model_validate(data)
                    _sanitize_blocks(page.blocks)
                    page.page_number = page_num
                    page.orientation = "landscape" if is_landscape else "portrait"
                    page.width_cm = 29.7 if is_landscape else 21.0
                    page.height_cm = 21.0 if is_landscape else 29.7
                    return page
                reason = str(response.candidates[0].finish_reason) if response.candidates else "UNKNOWN"
                raise RuntimeError(f"GEMINI_BLOCKED:{reason}")
            except Exception as exc:
                last_exc = exc
                msg = str(exc)
                if "RECITATION" in msg:
                    raise
                if use_schema and ("400" in msg or "INVALID_ARGUMENT" in msg or "schema" in msg.lower()):
                    use_schema = False
                    continue
                if ("429" in msg or "RESOURCE_EXHAUSTED" in msg or "503" in msg) and attempt == 0:
                    import time as _t
                    _t.sleep(1.2)
                    continue
                break
        if idx < len(candidates) - 1:
            continue

    assert last_exc is not None
    raise last_exc


def _sanitize_blocks(blocks: list) -> None:
    """Clamp negative or extreme layout offsets returned by Vision LLM."""
    for blk in blocks:
        if isinstance(blk, ParagraphBlock):
            blk.space_before_pt = max(0.0, min(60.0, float(blk.space_before_pt or 0.0)))
            blk.space_after_pt = max(0.0, min(60.0, float(blk.space_after_pt or 0.0)))
            blk.indent_left_pt = max(0.0, min(72.0, float(blk.indent_left_pt or 0.0)))
            blk.first_line_indent_pt = max(0.0, min(72.0, float(blk.first_line_indent_pt or 0.0)))
        elif isinstance(blk, HeaderColumnsBlock):
            _sanitize_blocks(blk.left_lines)
            _sanitize_blocks(blk.right_lines)
        elif isinstance(blk, ColumnsBlock):
            _sanitize_blocks(blk.left_blocks)
            _sanitize_blocks(blk.right_blocks)


def _count_blocks_chars(blocks: list) -> int:
    total = 0
    for blk in blocks:
        if isinstance(blk, ParagraphBlock):
            total += sum(len(r.text.strip()) for r in blk.runs)
        elif isinstance(blk, HeaderColumnsBlock):
            total += _count_blocks_chars(blk.left_lines) + _count_blocks_chars(blk.right_lines)
        elif isinstance(blk, ColumnsBlock):
            total += _count_blocks_chars(blk.left_blocks) + _count_blocks_chars(blk.right_blocks)
        elif isinstance(blk, TableBlock):
            for row in blk.rows:
                for cell in row:
                    total += len((cell.text or "").strip()) + sum(len(r.text.strip()) for r in cell.runs)
    return total


def _ocr_region_smart(png_bytes: bytes, page_num: int, effective_key: str, model: str) -> tuple[DocumentPage, str, str | None]:
    if not effective_key:
        return extract_page_offline(png_bytes, page_num), "local-vietocr", None
    try:
        pg = _extract_page_with_gemini(png_bytes, page_num, effective_key, model)
        gem_chars = _count_blocks_chars(pg.blocks)
        if gem_chars < 45:
            off_pg = extract_page_offline(png_bytes, page_num)
            off_chars = _count_blocks_chars(off_pg.blocks)
            if off_chars >= max(60, gem_chars * 3):
                return (
                    off_pg,
                    "local-vietocr-fallback",
                    f"Trang {page_num}: Vision AI bỏ sót nội dung, đã tự chuyển sang Offline VietOCR.",
                )
        return pg, "gemini-vision", None
    except Exception as exc:
        msg = str(exc)
        print(f"[VisionOCR] page={page_num} fallback error ({type(exc).__name__}): {msg[:240]}")
        if "RECITATION" in msg:
            warn = f"Trang {page_num}: Vision AI bị chặn bộ lọc bản quyền (RECITATION), đã tự chuyển sang Offline VietOCR."
        elif "429" in msg or "RESOURCE_EXHAUSTED" in msg:
            warn = f"Trang {page_num}: Gemini API hết hạn mức (429), đã tự chuyển sang Offline VietOCR."
        else:
            warn = f"Trang {page_num}: Vision AI tạm gián đoạn ({type(exc).__name__}), đã chuyển sang Offline VietOCR."
        return extract_page_offline(png_bytes, page_num), "local-vietocr-fallback", warn


def _extract_page_smart(
    png_bytes: bytes,
    page_num: int,
    effective_key: str,
    model: str,
    on_page_stage=None,
) -> tuple[DocumentPage, str, str | None]:
    if not effective_key:
        return extract_page_offline(png_bytes, page_num), "local-vietocr", None

    orig_rgb = np.asarray(Image.open(BytesIO(png_bytes)).convert("RGB"))
    orig_h, orig_w = orig_rgb.shape[:2]
    if orig_w > orig_h * 1.12:
        split_x = _detect_two_column_gutter(orig_rgb)
        if split_x is not None:
            left_pg, left_eng, left_warn = _ocr_region_smart(
                _rgb_to_png_bytes(orig_rgb[:, :split_x]), page_num, effective_key, model
            )
            if on_page_stage:
                on_page_stage(page_num, 75)
            right_pg, right_eng, right_warn = _ocr_region_smart(
                _rgb_to_png_bytes(orig_rgb[:, split_x:]), page_num, effective_key, model
            )
            eng = (
                "local-vietocr-fallback"
                if "local-vietocr-fallback" in (left_eng, right_eng)
                else "gemini-vision"
            )
            warn = left_warn or right_warn
            return (
                DocumentPage(
                    page_number=page_num,
                    orientation="landscape",
                    width_cm=29.7,
                    height_cm=21.0,
                    blocks=[
                        ColumnsBlock(
                            left_width_pct=round((split_x / float(orig_w)) * 100.0, 1),
                            left_blocks=left_pg.blocks,
                            right_blocks=right_pg.blocks,
                        )
                    ],
                ),
                eng,
                warn,
            )

    return _ocr_region_smart(png_bytes, page_num, effective_key, model)


def inspect_document_pages(
    file_bytes: bytes | None = None,
    filename: str = "",
    page_from: int | None = None,
    page_to: int | None = None,
    file_path: str | Path | None = None,
) -> list[dict]:
    """Quickly inspect selected page numbers and orientations without running OCR."""
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        doc = _open_pdf(file_bytes, file_path)
        try:
            start, end = _resolve_page_range(len(doc), page_from, page_to)
            meta: list[dict] = []
            for pno in range(start, end + 1):
                rect = doc[pno - 1].rect
                pw = rect.width or 595.0
                ph = rect.height or 842.0
                is_land = pw > ph * 1.12
                meta.append(
                    {
                        "page_number": pno,
                        "orientation": "landscape" if is_land else "portrait",
                        "width_cm": round(pw * 2.54 / 72.0, 2),
                        "height_cm": round(ph * 2.54 / 72.0, 2),
                    }
                )
            return meta
        finally:
            doc.close()

    if file_path is not None and not file_bytes:
        try:
            with Image.open(file_path) as raw_im:
                raw_im = ImageOps.exif_transpose(raw_im)
                w, h = raw_im.size
        except Exception as exc:
            raise ValueError(f"INVALID_IMAGE: {exc}") from exc
    else:
        png_bytes = normalize_image_to_png(file_bytes or b"")
        with Image.open(BytesIO(png_bytes)) as im:
            w, h = im.size
    is_land = w > h * 1.12
    return [
        {
            "page_number": 1,
            "orientation": "landscape" if is_land else "portrait",
            "width_cm": 29.7 if is_land else 21.0,
            "height_cm": 21.0 if is_land else 29.7,
        }
    ]


def iter_document_pages(
    file_bytes: bytes | None = None,
    filename: str = "",
    api_key: str | None = None,
    model: str = "gemini-2.5-flash",
    page_from: int | None = None,
    page_to: int | None = None,
    on_page_stage=None,
    file_path: str | Path | None = None,
):
    """Yield (DocumentPage, engine_used, warning) one page at a time for streaming progress."""
    ext = Path(filename).suffix.lower()
    effective_key = (api_key or os.getenv("GEMINI_API_KEY") or "").strip()

    if ext == ".pdf" and not effective_key:
        native_pages = _extract_native_pdf_pages(
            file_bytes, page_from=page_from, page_to=page_to, file_path=file_path
        )
        if native_pages:
            for pg in native_pages:
                yield pg, "pdf-native", None
            return

    low_ram = os.getenv("LOW_RAM_MODE", "").strip().lower() in ("1", "true", "yes")
    if ext == ".pdf":
        doc = _open_pdf(file_bytes, file_path)
        zoom = (140 if low_ram else 180) / 72.0
        mat = fitz.Matrix(zoom, zoom)
        try:
            start, end = _resolve_page_range(len(doc), page_from, page_to)
            for pno in range(start, end + 1):
                if on_page_stage:
                    on_page_stage(pno, 20)
                pix = doc[pno - 1].get_pixmap(matrix=mat, alpha=False)
                png = pix.tobytes("png")
                del pix
                if on_page_stage:
                    on_page_stage(pno, 45)
                yield _extract_page_smart(png, pno, effective_key, model, on_page_stage=on_page_stage)
                del png
                if low_ram:
                    gc.collect()
                    _malloc_trim()
        finally:
            doc.close()
        return

    if on_page_stage:
        on_page_stage(1, 25)
    raw_img = Path(file_path).read_bytes() if (file_bytes is None and file_path is not None) else (file_bytes or b"")
    png = normalize_image_to_png(raw_img)
    del raw_img
    if on_page_stage:
        on_page_stage(1, 50)
    yield _extract_page_smart(png, 1, effective_key, model, on_page_stage=on_page_stage)
    del png
    if low_ram:
        gc.collect()
        _malloc_trim()


def process_document(
    file_bytes: bytes | None = None,
    filename: str = "",
    api_key: str | None = None,
    model: str = "gemini-2.5-flash",
    page_from: int | None = None,
    page_to: int | None = None,
    file_path: str | Path | None = None,
) -> DocumentIR:
    """Convert uploaded PDF or Image bytes into a structured DocumentIR."""
    pages: list[DocumentPage] = []
    warnings: list[str] = []
    engine_used = "local-vietocr"

    for pg, pg_engine, warn in iter_document_pages(
        file_bytes,
        filename,
        api_key=api_key,
        model=model,
        page_from=page_from,
        page_to=page_to,
        file_path=file_path,
    ):
        pages.append(pg)
        if pg_engine == "pdf-native":
            engine_used = "pdf-native"
        elif pg_engine == "local-vietocr-fallback":
            engine_used = "local-vietocr-fallback"
        elif engine_used != "local-vietocr-fallback":
            engine_used = pg_engine
        if warn:
            warnings.append(warn)

    return DocumentIR(
        title=Path(filename).stem,
        font_name="Times New Roman",
        engine_used=engine_used,
        warnings=warnings,
        pages=pages,
    )
