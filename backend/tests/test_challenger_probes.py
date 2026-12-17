from __future__ import annotations

import concurrent.futures
import os
import re
import zipfile
import xml.etree.ElementTree as ET
from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app import db
from app.engine.docx_builder import build_docx_bytes
from app.engine.offline_ocr import extract_page_offline
from app.engine.schema import (
    DocumentIR,
    DocumentPage,
    HeaderColumnsBlock,
    ParagraphBlock,
    TableBlock,
    TableCell,
)
from app.engine.vision_ocr import normalize_image_to_png, process_document
from app.main import app

SAMPLE_DIR = Path(r"D:\Project\OCR Project\Mẫu để test")
CONG_VAN_PATH = SAMPLE_DIR / "mau-cong-van-giai-trinh-ho-so-xac-minh-hd-mua-ban-thuc-te.webp"
PHIEU_KHAO_SAT_PATH = SAMPLE_DIR / "thumb_1200_1694.png"
W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _all_text(ir: DocumentIR) -> str:
    parts: list[str] = []
    for page in ir.pages:
        for block in page.blocks:
            if isinstance(block, HeaderColumnsBlock):
                parts.extend("".join(r.text for r in l.runs) for l in block.left_lines)
                parts.extend("".join(r.text for r in l.runs) for l in block.right_lines)
            elif isinstance(block, ParagraphBlock):
                parts.append("".join(r.text for r in block.runs))
            elif isinstance(block, TableBlock):
                for row in block.rows:
                    parts.extend("".join(r.text for r in c.runs) if c.runs else c.text for c in row)
    return " ".join("\n".join(parts).split())


def test_cong_van_header_dots_italic_date_and_diacritics(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    ir = process_document(CONG_VAN_PATH.read_bytes(), CONG_VAN_PATH.name, api_key=None)
    blocks = ir.pages[0].blocks
    headers = [b for b in blocks if isinstance(b, HeaderColumnsBlock)]
    assert len(headers) == 1
    hdr = headers[0]

    left_texts = [" ".join("".join(r.text for r in l.runs).split()) for l in hdr.left_lines]
    assert any(re.search(r"CÔNG TY\s*\.{3,}", t) for t in left_texts), f"Missing trailing dots on CÔNG TY: {left_texts}"
    assert any(re.search(r"Số:\s*\.{3,}/CV-", t) for t in left_texts), f"Missing dots between Số: and /CV-: {left_texts}"

    date_line = next((l for l in hdr.right_lines if "ngày" in "".join(r.text for r in l.runs).lower()), None)
    assert date_line is not None
    assert any(r.italic for r in date_line.runs), f"Expected italic on header date line: {date_line.runs}"

    full_text = _all_text(ir)
    assert "rủi ro" in full_text, "Expected 'rủi ro' in OCR text (not 'rúi ro')"
    assert "đại diện" in full_text, "Expected 'đại diện' in OCR text (not 'đại điện')"


def test_phieu_khao_sat_quan_li_diacritic_and_q2_bold(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    ir = process_document(PHIEU_KHAO_SAT_PATH.read_bytes(), PHIEU_KHAO_SAT_PATH.name, api_key=None)
    full_text = _all_text(ir)
    assert "Phần 2: Khảo sát về quản lí" in full_text, "Expected 'quản lí' with acute accent in Phần 2"

    paragraphs = [b for b in ir.pages[0].blocks if isinstance(b, ParagraphBlock)]
    q2_cont = next(
        (p for p in paragraphs if "xin vui lòng đánh giá" in "".join(r.text for r in p.runs).lower()),
        None,
    )
    assert q2_cont is not None
    assert any(r.bold for r in q2_cont.runs), f"Expected bold on wrapped Q2 line: {q2_cont.runs}"


def test_docx_vmerge_continue_cells_match_grid_widths():
    tbl = TableBlock(
        col_widths_pct=[10.0, 30.0, 60.0],
        bordered=True,
        rows=[
            [
                TableCell(text="STT", rowspan=2, bold=True, align="center"),
                TableCell(text="Danh mục", rowspan=2, bold=True, align="center"),
                TableCell(text="Đánh giá", bold=True, align="center"),
            ],
            [TableCell(text="Tốt", bold=True, align="center")],
        ],
    )
    ir = DocumentIR(pages=[DocumentPage(page_number=1, blocks=[tbl])])
    docx_bytes = build_docx_bytes(ir)
    with zipfile.ZipFile(BytesIO(docx_bytes)) as zf:
        root = ET.fromstring(zf.read("word/document.xml"))
    tbl_el = root.find(f".//{W_NS}tbl")
    grid_widths = [int(gc.attrib[f"{W_NS}w"]) for gc in tbl_el.findall(f"./{W_NS}tblGrid/{W_NS}gridCol")]
    trs = tbl_el.findall(f"./{W_NS}tr")
    row1_tcs = trs[1].findall(f"./{W_NS}tc")
    row1_widths = [int(tc.find(f"./{W_NS}tcPr/{W_NS}tcW").attrib[f"{W_NS}w"]) for tc in row1_tcs]
    assert row1_widths == grid_widths, f"vMerge continue tcW mismatch: row1={row1_widths} != grid={grid_widths}"


def test_tall_page_compact_bordered_table_detected(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    img = Image.new("RGB", (1200, 2400), (255, 255, 255))
    d = ImageDraw.Draw(img)
    d.rectangle([100, 300, 900, 368], outline=(0, 0, 0), width=2)
    d.line([100, 334, 900, 334], fill=(0, 0, 0), width=2)
    d.line([300, 300, 300, 368], fill=(0, 0, 0), width=2)
    d.line([600, 300, 600, 368], fill=(0, 0, 0), width=2)
    d.text((120, 310), "STT", fill=(0, 0, 0))
    d.text((320, 310), "Ten", fill=(0, 0, 0))
    d.text((620, 310), "Gia", fill=(0, 0, 0))
    d.text((120, 344), "1", fill=(0, 0, 0))
    d.text((320, 344), "SP A", fill=(0, 0, 0))
    d.text((620, 344), "100", fill=(0, 0, 0))

    buf = BytesIO()
    img.save(buf, format="PNG")
    ir = process_document(buf.getvalue(), "tall_compact_table.png", api_key=None)
    tables = [b for b in ir.pages[0].blocks if isinstance(b, TableBlock)]
    assert len(tables) == 1, f"Expected 1 TableBlock on tall page, got blocks={ir.pages[0].blocks}"


def test_top_4col_row_not_collapsed_into_2col_header_columns(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    img = Image.new("RGB", (800, 300), (255, 255, 255))
    d = ImageDraw.Draw(img)
    for x, val in zip([40, 160, 400, 580], ["STT", "Hang hoa", "So luong", "Thanh tien"]):
        d.text((x, 40), val, fill=(0, 0, 0))
    buf = BytesIO()
    img.save(buf, format="PNG")
    ir = process_document(buf.getvalue(), "four_col_top_row.png", api_key=None)
    assert not any(isinstance(b, HeaderColumnsBlock) for b in ir.pages[0].blocks), (
        f"4-column top row should not collapse into 2-col HeaderColumnsBlock: {ir.pages[0].blocks}"
    )


def test_edge_cases_exif_modes_cwd_concurrent_and_api_errors(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "challenger_test.db")

    # EXIF orientation=6
    img = Image.new("RGB", (400, 150), (255, 255, 255))
    ImageDraw.Draw(img).text((20, 40), "EXIF", fill=(0, 0, 0))
    exif = img.getexif()
    exif[0x0112] = 6
    b_exif = BytesIO()
    img.save(b_exif, format="JPEG", exif=exif)
    norm = Image.open(BytesIO(normalize_image_to_png(b_exif.getvalue())))
    assert norm.size == (150, 400)

    # Grayscale L & 1-bit modes + CWD != backend/
    orig_cwd = os.getcwd()
    try:
        os.chdir(r"C:\Windows\Temp")
        for mode in ("L", "1"):
            im = Image.new("RGB", (500, 160), (255, 255, 255))
            ImageDraw.Draw(im).text((30, 50), "TEST", fill=(0, 0, 0))
            buf = BytesIO()
            im.convert(mode).save(buf, format="PNG")
            ir = process_document(buf.getvalue(), f"{mode}.png", api_key=None)
            assert ir.engine_used == "local-vietocr"
    finally:
        os.chdir(orig_cwd)

    # Concurrent calls
    png_b = normalize_image_to_png(b_exif.getvalue())
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        pages = [f.result() for f in [ex.submit(extract_page_offline, png_b, i) for i in range(1, 4)]]
    assert [p.page_number for p in pages] == [1, 2, 3]

    # Corrupt payloads return HTTP 400, not 500
    with TestClient(app) as client:
        for fname, payload in [("empty.png", b""), ("corrupt.png", b"bad"), ("corrupt.pdf", b"%PDF-bad")]:
            resp = client.post("/api/convert", files={"file": (fname, payload)})
            assert resp.status_code == 400
