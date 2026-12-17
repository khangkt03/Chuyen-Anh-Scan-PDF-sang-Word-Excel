from io import BytesIO
from pathlib import Path

from docx import Document
from openpyxl import load_workbook

from app.engine.docx_builder import build_docx_bytes, normalize_table_grid
from app.engine.schema import (
    DocumentIR,
    DocumentPage,
    HeaderColumnsBlock,
    ParagraphBlock,
    TableBlock,
    TableCell,
    TextRun,
)
from app.engine.vision_ocr import normalize_image_to_png
from app.engine.xlsx_builder import build_xlsx_bytes


def _make_cong_van_ir() -> DocumentIR:
    return DocumentIR(
        title="Công văn giải trình",
        pages=[
            DocumentPage(
                page_number=1,
                blocks=[
                    HeaderColumnsBlock(
                        left_width_pct=38.0,
                        left_lines=[
                            ParagraphBlock(align="center", runs=[TextRun(text="CÔNG TY ........", bold=True, size_pt=12)]),
                            ParagraphBlock(align="center", runs=[TextRun(text="Số: ...../CV-......", size_pt=12)]),
                        ],
                        right_lines=[
                            ParagraphBlock(align="center", runs=[TextRun(text="CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM", bold=True, size_pt=12)]),
                            ParagraphBlock(align="center", runs=[TextRun(text="Độc lập – Tự do – Hạnh phúc", bold=True, size_pt=12)]),
                            ParagraphBlock(align="center", runs=[TextRun(text="..........., ngày..... tháng..... năm ..... 202...", italic=True, size_pt=12)]),
                        ],
                    ),
                    ParagraphBlock(align="center", space_before_pt=6, runs=[TextRun(text="CÔNG VĂN GIẢI TRÌNH", bold=True, size_pt=13.5)]),
                    ParagraphBlock(align="center", space_after_pt=8, runs=[TextRun(text="Về hồ sơ xác minh hoạt động mua bán thực tế", italic=True, size_pt=12.5)]),
                    ParagraphBlock(runs=[TextRun(text="Kính gửi: ", bold=True), TextRun(text="Cục Thuế ..............")]),
                    TableBlock(
                        col_widths_pct=[6, 11, 10, 10, 11, 13, 12, 13, 14],
                        rows=[
                            [
                                TableCell(text="STT", bold=True, align="center"),
                                TableCell(text="Ký hiệu HĐ", bold=True, align="center"),
                                TableCell(text="Số hóa đơn", bold=True, align="center"),
                                TableCell(text="Ngày HĐ", bold=True, align="center"),
                                TableCell(text="Tiền hàng", bold=True, align="center"),
                                TableCell(text="Tiền thuế GTGT", bold=True, align="center"),
                                TableCell(text="Tổng cộng", bold=True, align="center"),
                                TableCell(text="Tên hàng hóa", bold=True, align="center"),
                                TableCell(text="Thanh toán", bold=True, align="center"),
                            ],
                            [TableCell(text="") for _ in range(9)],
                            [
                                TableCell(text="Tổng cộng", bold=True, colspan=4, align="left"),
                                TableCell(text=""),
                                TableCell(text=""),
                                TableCell(text=""),
                                TableCell(text=""),
                                TableCell(text=""),
                            ],
                        ],
                    ),
                ],
            )
        ],
    )


def _make_phieu_khao_sat_ir() -> DocumentIR:
    return DocumentIR(
        title="Mẫu phiếu khảo sát",
        pages=[
            DocumentPage(
                page_number=1,
                blocks=[
                    ParagraphBlock(align="center", runs=[TextRun(text="PHỤ LỤC 01:", bold=True, size_pt=12.5)]),
                    ParagraphBlock(align="center", runs=[TextRun(text="MẪU PHIẾU KHẢO SÁT VỀ QUẢN LÝ TÀI CHÍNH", bold=True, size_pt=12.5)]),
                    TableBlock(
                        col_widths_pct=[7, 25, 13.6, 13.6, 13.6, 13.6, 13.6],
                        rows=[
                            [
                                TableCell(text="STT", bold=True, align="center", rowspan=2),
                                TableCell(text="Danh mục", bold=True, align="center", rowspan=2),
                                TableCell(text="Đánh giá", bold=True, align="center", colspan=5),
                            ],
                            [
                                TableCell(text="Rất kém", bold=True, align="center"),
                                TableCell(text="Kém", bold=True, align="center"),
                                TableCell(text="Bình thường", bold=True, align="center"),
                                TableCell(text="Khá tốt", bold=True, align="center"),
                                TableCell(text="Rất tốt", bold=True, align="center"),
                            ],
                            [
                                TableCell(text="1", bold=True, align="center"),
                                TableCell(text="Nguồn NSNN"),
                                TableCell(text=""),
                                TableCell(text=""),
                                TableCell(text=""),
                                TableCell(text=""),
                                TableCell(text=""),
                            ],
                        ],
                    ),
                ],
            )
        ],
    )


def test_cong_van_docx_and_xlsx_preserve_format():
    ir = _make_cong_van_ir()
    docx_bytes = build_docx_bytes(ir)
    doc = Document(BytesIO(docx_bytes))

    assert len(doc.tables) == 2  # 1 header_columns + 1 data table
    header_tbl = doc.tables[0]
    assert "CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM" in header_tbl.cell(0, 1).text
    assert "CÔNG TY" in header_tbl.cell(0, 0).text

    data_tbl = doc.tables[1]
    assert len(data_tbl.rows) == 3
    assert len(data_tbl.columns) == 9
    assert data_tbl.cell(2, 0).text == "Tổng cộng"
    # Merged cells share the same _tc element
    assert data_tbl.cell(2, 0)._tc is data_tbl.cell(2, 3)._tc

    xlsx_bytes = build_xlsx_bytes(ir)
    wb = load_workbook(BytesIO(xlsx_bytes))
    assert "Bang_1" in wb.sheetnames
    ws = wb["Bang_1"]
    assert ws.cell(row=1, column=6).value == "Tiền thuế GTGT"
    assert "A3:D3" in [str(r) for r in ws.merged_cells.ranges]


def test_multi_level_rowspan_colspan_table():
    ir = _make_phieu_khao_sat_ir()
    table_block = ir.pages[0].blocks[2]
    num_rows, num_cols, grid = normalize_table_grid(table_block.rows)
    assert (num_rows, num_cols) == (3, 7)
    assert grid[2][1].text == "Nguồn NSNN"

    docx_bytes = build_docx_bytes(ir)
    doc = Document(BytesIO(docx_bytes))
    tbl = doc.tables[0]
    assert tbl.cell(0, 0)._tc is tbl.cell(1, 0)._tc  # STT rowspan=2
    assert tbl.cell(0, 2)._tc is tbl.cell(0, 6)._tc  # Đánh giá colspan=5
    assert tbl.cell(1, 2).text == "Rất kém"

    xlsx_bytes = build_xlsx_bytes(ir)
    wb = load_workbook(BytesIO(xlsx_bytes))
    ws = wb["Bang_1"]
    merged = [str(r) for r in ws.merged_cells.ranges]
    assert "A1:A2" in merged
    assert "B1:B2" in merged
    assert "C1:G1" in merged


def test_sample_images_normalize_to_png():
    sample_dir = Path(r"D:\Project\OCR Project\Mẫu để test")
    for p in sample_dir.iterdir():
        if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}:
            png = normalize_image_to_png(p.read_bytes())
            assert png[:8] == b"\x89PNG\r\n\x1a\n"


def test_docx_tblgrid_widths_xlsx_rich_text_and_corrupt_image_error():
    import pytest
    from docx.oxml.ns import qn
    from openpyxl.cell.rich_text import CellRichText, TextBlock

    ir = _make_cong_van_ir()
    doc = Document(BytesIO(build_docx_bytes(ir)))
    data_tbl = doc.tables[1]

    tbl_grid = data_tbl._tbl.find(qn("w:tblGrid"))
    assert tbl_grid is not None
    grid_cols = tbl_grid.findall(qn("w:gridCol"))
    assert len(grid_cols) == 9
    grid_widths = [int(gc.get(qn("w:w"))) for gc in grid_cols]
    assert all(w > 0 for w in grid_widths)

    merged_w = int(data_tbl.cell(2, 0)._tc.tcPr.find(qn("w:tcW")).get(qn("w:w")))
    assert merged_w >= sum(grid_widths[:4]) - 20
    assert merged_w > grid_widths[0] * 2

    wb = load_workbook(BytesIO(build_xlsx_bytes(ir)), rich_text=True)
    ws_main = wb["Van_ban_chinh"]
    assert any(m.max_col >= 9 for m in ws_main.merged_cells.ranges)

    kinh_gui_val = next(
        ws_main.cell(row=r, column=1).value
        for r in range(1, ws_main.max_row + 1)
        if "Kính gửi:" in str(ws_main.cell(row=r, column=1).value or "")
    )
    assert isinstance(kinh_gui_val, CellRichText)
    assert any(isinstance(b, TextBlock) and b.font and b.font.b and "Kính gửi" in b.text for b in kinh_gui_val)
    assert any(isinstance(b, TextBlock) and (not b.font or not b.font.b) and "Cục Thuế" in b.text for b in kinh_gui_val)

    ws_tbl = wb["Bang_1"]
    assert ws_tbl.column_dimensions["A"].width < ws_tbl.column_dimensions["I"].width

    with pytest.raises(ValueError):
        normalize_image_to_png(b"not-a-valid-image-payload")
