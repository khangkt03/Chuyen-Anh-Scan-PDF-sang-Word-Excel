from __future__ import annotations

import re
from io import BytesIO
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from openpyxl import load_workbook
from openpyxl.cell.rich_text import CellRichText, TextBlock
from PIL import Image, ImageDraw, ImageFont

from app.engine.docx_builder import build_docx_bytes, normalize_table_grid
from app.engine.schema import (
    DocumentIR,
    HeaderColumnsBlock,
    ParagraphBlock,
    TableBlock,
    TableCell,
)
from app.engine.vision_ocr import normalize_image_to_png, process_document
from app.engine.xlsx_builder import build_xlsx_bytes

SAMPLE_DIR = Path(r"D:\Project\OCR Project\Mẫu để test")
CONG_VAN_PATH = SAMPLE_DIR / "mau-cong-van-giai-trinh-ho-so-xac-minh-hd-mua-ban-thuc-te.webp"
PHIEU_KHAO_SAT_PATH = SAMPLE_DIR / "thumb_1200_1694.png"

EN_US_GARBLED_ARTIFACTS = (
    "CONG HöA",
    "Hgnh phüc",
    "MÅU PHIÉU",
    "Råt kém",
    "Bic lip",
    "Dién thoai",
    "Mä sé thug",
    "HQ vå ten",
    "Chirc vu cang tåc",
)

RATING_HEADERS = ["Rất kém", "Kém", "Bình thường", "Khá tốt", "Rất tốt"]


def _norm(text: str) -> str:
    return " ".join((text or "").split())


def _paragraph_text(p: ParagraphBlock) -> str:
    return "".join(r.text for r in p.runs)


def _cell_text(c: TableCell) -> str:
    if c.runs:
        return "".join(r.text for r in c.runs)
    return c.text


def _extract_all_text(ir: DocumentIR) -> str:
    parts: list[str] = []
    for page in ir.pages:
        for block in page.blocks:
            if isinstance(block, HeaderColumnsBlock):
                parts.extend(_paragraph_text(line) for line in block.left_lines)
                parts.extend(_paragraph_text(line) for line in block.right_lines)
            elif isinstance(block, ParagraphBlock):
                parts.append(_paragraph_text(block))
            elif isinstance(block, TableBlock):
                for row in block.rows:
                    parts.extend(_cell_text(cell) for cell in row)
    return "\n".join(parts)


def _assert_valid_utf8_and_no_garbled(text: str) -> None:
    encoded = text.encode("utf-8")
    assert encoded.decode("utf-8") == text
    assert "\ufffd" not in text
    for artifact in EN_US_GARBLED_ARTIFACTS:
        assert artifact not in text, f"Unexpected en-US garbled OCR artifact found: {artifact!r}"


def _assert_docx_table_grid_and_widths(tbl, expected_cols: int) -> list[int]:
    tbl_grid = tbl._tbl.find(qn("w:tblGrid"))
    assert tbl_grid is not None, "Missing <w:tblGrid> element"
    grid_cols = tbl_grid.findall(qn("w:gridCol"))
    assert len(grid_cols) == expected_cols
    grid_widths = [int(gc.get(qn("w:w")) or 0) for gc in grid_cols]
    assert all(w > 0 for w in grid_widths), f"Expected positive <w:gridCol> widths, got {grid_widths}"

    for r_idx, row in enumerate(tbl.rows):
        for c_idx in range(expected_cols):
            tc_pr = row.cells[c_idx]._tc.tcPr
            assert tc_pr is not None, f"Missing tcPr at ({r_idx}, {c_idx})"
            tc_w = tc_pr.find(qn("w:tcW"))
            assert tc_w is not None, f"Missing <w:tcW> at ({r_idx}, {c_idx})"
            w_val = int(tc_w.get(qn("w:w")) or 0)
            assert w_val > 0, f"Expected non-zero <w:tcW> at ({r_idx}, {c_idx}), got {w_val}"
    return grid_widths


def test_offline_cong_van_ocr_accuracy_and_layout(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    assert CONG_VAN_PATH.exists(), f"Missing sample file: {CONG_VAN_PATH}"

    ir = process_document(CONG_VAN_PATH.read_bytes(), CONG_VAN_PATH.name, api_key=None)
    assert ir.engine_used == "local-vietocr"
    assert len(ir.pages) == 1

    blocks = ir.pages[0].blocks
    full_text = _norm(_extract_all_text(ir))
    _assert_valid_utf8_and_no_garbled(full_text)

    for expected_phrase in (
        "CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM",
        "Độc lập",
        "Tự do",
        "Hạnh phúc",
        "CÔNG VĂN GIẢI TRÌNH",
        "Về hồ sơ xác minh hoạt động mua bán thực tế",
        "Kính gửi:",
        "Tên doanh nghiệp:",
        "Điện thoại:",
        "Mã số thuế:",
        "Về hóa đơn hàng hóa dịch vụ mua vào",
        "Tiền thuế GTGT",
        "Tổng cộng",
        "Về kê khai thuế GTGT",
    ):
        assert expected_phrase in full_text, f"Missing Vietnamese phrase {expected_phrase!r} in OCR output"

    # 1. 2-column borderless header
    headers = [b for b in blocks if isinstance(b, HeaderColumnsBlock)]
    assert len(headers) == 1, f"Expected 1 HeaderColumnsBlock, got {len(headers)}"
    hdr = headers[0]
    left_txt = _norm(" ".join(_paragraph_text(l) for l in hdr.left_lines))
    right_txt = _norm(" ".join(_paragraph_text(l) for l in hdr.right_lines))
    assert "CÔNG TY" in left_txt
    assert "Số:" in left_txt
    assert re.search(r"\.{3,}", left_txt), f"Expected dotted fill in header left column: {left_txt!r}"
    assert "CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM" in right_txt
    assert "Hạnh phúc" in right_txt
    assert "ngày" in right_txt and "tháng" in right_txt and "năm" in right_txt

    # 2. Centered title, italic subtitle, inline bold Kính gửi:, and dotted fill lines
    paragraphs = [b for b in blocks if isinstance(b, ParagraphBlock)]
    title_p = next((p for p in paragraphs if "CÔNG VĂN GIẢI TRÌNH" in _paragraph_text(p)), None)
    assert title_p is not None
    assert title_p.align == "center"
    assert any(r.bold for r in title_p.runs)

    subtitle_p = next((p for p in paragraphs if "Về hồ sơ xác minh hoạt động mua bán thực tế" in _paragraph_text(p)), None)
    assert subtitle_p is not None
    assert subtitle_p.align == "center"
    assert any(r.italic for r in subtitle_p.runs)

    kinh_gui_p = next((p for p in paragraphs if "Kính gửi:" in _paragraph_text(p)), None)
    assert kinh_gui_p is not None
    assert len(kinh_gui_p.runs) >= 2, f"Expected inline split runs for Kính gửi:, got {kinh_gui_p.runs}"
    assert kinh_gui_p.runs[0].bold is True
    assert "Kính gửi" in kinh_gui_p.runs[0].text
    assert any(not r.bold and r.text.strip() for r in kinh_gui_p.runs[1:])

    dotted_paragraphs = [p for p in paragraphs if re.search(r"\.{3,}", _paragraph_text(p))]
    assert len(dotted_paragraphs) >= 4, "Expected dotted fill lines preserved across form fields"

    # 3. 9-column TableBlock with 4 rows and Tổng cộng colspan=4
    tables = [b for b in blocks if isinstance(b, TableBlock)]
    assert len(tables) == 1, f"Expected 1 TableBlock, got {len(tables)}"
    tbl_block = tables[0]
    assert tbl_block.bordered is True
    num_rows, num_cols, grid = normalize_table_grid(tbl_block.rows)
    assert (num_rows, num_cols) == (4, 9)

    expected_headers = [
        "STT",
        "Ký hiệu HĐ",
        "Số hóa đơn",
        "Ngày HĐ",
        "Tiền hàng",
        "Tiền thuế GTGT",
        "Tổng cộng",
        "Tên hàng hóa",
        "Thanh toán",
    ]
    actual_headers = [_norm(_cell_text(grid[0][c])) for c in range(9)]
    assert actual_headers == expected_headers

    # Rows 1-2 must preserve empty fillable cells
    for r_idx in (1, 2):
        assert all(_norm(_cell_text(grid[r_idx][c])) == "" for c in range(9))

    total_cell = grid[3][0]
    assert total_cell is not None
    assert "Tổng cộng" in _norm(_cell_text(total_cell))
    assert total_cell.colspan == 4
    assert all(grid[3][c] is None for c in range(1, 4))

    # 4. Verify generated .docx
    doc = Document(BytesIO(build_docx_bytes(ir)))
    assert len(doc.tables) == 2
    docx_hdr = doc.tables[0]
    assert "CÔNG TY" in docx_hdr.cell(0, 0).text
    assert "CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM" in docx_hdr.cell(0, 1).text

    docx_tbl = doc.tables[1]
    assert len(docx_tbl.rows) == 4
    assert len(docx_tbl.columns) == 9
    grid_widths = _assert_docx_table_grid_and_widths(docx_tbl, expected_cols=9)
    assert "Tổng cộng" in docx_tbl.cell(3, 0).text
    for c in range(4):
        assert docx_tbl.cell(3, 0)._tc is docx_tbl.cell(3, c)._tc
    assert docx_tbl.cell(3, 0)._tc is not docx_tbl.cell(3, 4)._tc
    merged_w = int(docx_tbl.cell(3, 0)._tc.tcPr.find(qn("w:tcW")).get(qn("w:w")))
    assert merged_w >= sum(grid_widths[:4]) - 20

    # 5. Verify generated .xlsx
    wb = load_workbook(BytesIO(build_xlsx_bytes(ir)), rich_text=True)
    assert "Bang_1" in wb.sheetnames
    ws_tbl = wb["Bang_1"]
    assert [_norm(str(ws_tbl.cell(row=1, column=c + 1).value or "")) for c in range(9)] == expected_headers
    assert "A4:D4" in [str(r) for r in ws_tbl.merged_cells.ranges]
    assert "Tổng cộng" in str(ws_tbl.cell(row=4, column=1).value or "")

    ws_main = wb["Van_ban_chinh"]
    main_merges = list(ws_main.merged_cells.ranges)
    assert any(m.max_col >= 9 for m in main_merges), "Expected Van_ban_chinh blocks to span >= 9 columns"

    kinh_gui_excel = next(
        (
            ws_main.cell(row=r, column=1).value
            for r in range(1, ws_main.max_row + 1)
            if "Kính gửi:" in str(ws_main.cell(row=r, column=1).value or "")
        ),
        None,
    )
    assert isinstance(kinh_gui_excel, CellRichText), "Expected mixed inline formatting to render as CellRichText"
    bold_segments = [part for part in kinh_gui_excel if isinstance(part, TextBlock) and part.font and part.font.b]
    regular_segments = [part for part in kinh_gui_excel if isinstance(part, TextBlock) and (not part.font or not part.font.b)]
    assert bold_segments and regular_segments


def test_offline_phieu_khao_sat_ocr_and_multilevel_tables(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    assert PHIEU_KHAO_SAT_PATH.exists(), f"Missing sample file: {PHIEU_KHAO_SAT_PATH}"

    ir = process_document(PHIEU_KHAO_SAT_PATH.read_bytes(), PHIEU_KHAO_SAT_PATH.name, api_key=None)
    assert ir.engine_used == "local-vietocr"
    assert len(ir.pages) == 1

    blocks = ir.pages[0].blocks
    full_text = _norm(_extract_all_text(ir))
    _assert_valid_utf8_and_no_garbled(full_text)

    for expected_phrase in (
        "PHỤ LỤC 01",
        "MẪU PHIẾU KHẢO SÁT VỀ QUẢN LÝ TÀI CHÍNH",
        "Họ và tên",
        "Đơn vị công tác",
        "Chức vụ công tác",
        "Đánh giá",
        "Rất kém",
        "Kém",
        "Bình thường",
        "Khá tốt",
        "Rất tốt",
        "Nguồn NSNN",
        "Nguồn thu sự nghiệp",
        "Nguồn thu khác",
        "Tính đầy đủ",
        "Tính rõ ràng, minh bạch",
        "Tính hợp lý",
        "Tính đồng bộ, nhất quán",
        "Tính công khai",
        "Nội dung đánh giá",
        "Nguồn NSNN cấp",
        "Nguồn thu học phí",
    ):
        assert expected_phrase in full_text, f"Missing Vietnamese phrase {expected_phrase!r} in OCR output"

    # Must NOT produce a false 2-column header on stacked titles/fields
    assert not any(isinstance(b, HeaderColumnsBlock) for b in blocks)

    paragraphs = [b for b in blocks if isinstance(b, ParagraphBlock)]
    for field_prefix in ("Họ và tên", "Đơn vị công tác", "Chức vụ công tác"):
        matching = [p for p in paragraphs if field_prefix in _paragraph_text(p)]
        assert matching, f"Missing paragraph for {field_prefix!r}"
        assert any(re.search(r"\.{3,}", _paragraph_text(p)) for p in matching), (
            f"Expected dotted fill line on {field_prefix!r}"
        )

    # All 3 multi-level tables (7 columns each)
    tables = [b for b in blocks if isinstance(b, TableBlock)]
    assert len(tables) == 3, f"Expected 3 TableBlocks, got {len(tables)}"

    expected_specs = [
        (5, "Danh mục", True, ["Nguồn NSNN", "Nguồn thu sự nghiệp", "Nguồn thu khác"]),
        (7, "Danh mục", True, ["Tính đầy đủ", "Tính rõ ràng, minh bạch", "Tính hợp lý", "Tính đồng bộ, nhất quán", "Tính công khai"]),
        (4, "Nội dung đánh giá", False, ["Nguồn NSNN cấp", "Nguồn thu học phí"]),
    ]

    for idx, (tbl_block, (exp_rows, col1_hdr, expect_danh_gia, exp_items)) in enumerate(
        zip(tables, expected_specs), start=1
    ):
        num_rows, num_cols, grid = normalize_table_grid(tbl_block.rows)
        assert (num_rows, num_cols) == (exp_rows, 7), f"Table {idx} shape {(num_rows, num_cols)} != {(exp_rows, 7)}"
        assert _norm(_cell_text(grid[0][0])) == "STT"
        assert grid[0][0].rowspan == 2
        assert _norm(_cell_text(grid[0][1])) == col1_hdr
        assert grid[0][1].rowspan == 2
        assert grid[0][2] is not None and grid[0][2].colspan == 5
        if expect_danh_gia:
            assert "Đánh giá" in _norm(_cell_text(grid[0][2]))
        assert [_norm(_cell_text(grid[1][c])) for c in range(2, 7)] == RATING_HEADERS
        for offset, exp_label in enumerate(exp_items, start=2):
            assert _norm(_cell_text(grid[offset][0])) == str(offset - 1)
            assert exp_label in _norm(_cell_text(grid[offset][1]))

    # Verify generated .docx
    doc = Document(BytesIO(build_docx_bytes(ir)))
    assert len(doc.tables) == 3
    for idx, docx_tbl in enumerate(doc.tables, start=1):
        _assert_docx_table_grid_and_widths(docx_tbl, expected_cols=7)
        assert docx_tbl.cell(0, 0)._tc is docx_tbl.cell(1, 0)._tc, f"Table {idx} STT rowspan=2 broken"
        assert docx_tbl.cell(0, 1)._tc is docx_tbl.cell(1, 1)._tc, f"Table {idx} col 1 rowspan=2 broken"
        for c in range(2, 7):
            assert docx_tbl.cell(0, 2)._tc is docx_tbl.cell(0, c)._tc, f"Table {idx} cols 2..6 colspan=5 broken"
        assert [_norm(docx_tbl.cell(1, c).text) for c in range(2, 7)] == RATING_HEADERS

    # Verify generated .xlsx
    wb = load_workbook(BytesIO(build_xlsx_bytes(ir)))
    for idx in (1, 2, 3):
        sheet_name = f"Bang_{idx}"
        assert sheet_name in wb.sheetnames
        ws = wb[sheet_name]
        merged = [str(r) for r in ws.merged_cells.ranges]
        assert "A1:A2" in merged
        assert "B1:B2" in merged
        assert "C1:G1" in merged
        assert [_norm(str(ws.cell(row=2, column=c).value or "")) for c in range(3, 8)] == RATING_HEADERS


def test_transparent_rgba_png_white_composited_and_ocr_safe(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")

    img = Image.new("RGBA", (900, 180), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font_path = Path(r"C:\Windows\Fonts\times.ttf")
    font = ImageFont.truetype(str(font_path), 38) if font_path.exists() else ImageFont.load_default()
    draw.text((40, 60), "CÔNG VĂN GIẢI TRÌNH", fill=(15, 23, 42, 255), font=font)

    buf = BytesIO()
    img.save(buf, format="PNG")
    rgba_bytes = buf.getvalue()

    normalized_png = normalize_image_to_png(rgba_bytes)
    norm_img = Image.open(BytesIO(normalized_png))
    assert norm_img.mode == "RGB"
    assert norm_img.getpixel((5, 5)) == (255, 255, 255)

    ir = process_document(rgba_bytes, "transparent_sample.png", api_key=None)
    assert ir.engine_used == "local-vietocr"
    text = _norm(_extract_all_text(ir))
    _assert_valid_utf8_and_no_garbled(text)
    assert "CÔNG VĂN GIẢI TRÌNH" in text
