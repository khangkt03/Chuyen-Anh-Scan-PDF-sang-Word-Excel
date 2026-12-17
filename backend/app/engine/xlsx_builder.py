from __future__ import annotations

import math
from io import BytesIO
from openpyxl import Workbook
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .docx_builder import normalize_table_grid
from .schema import DocumentIR, HeaderColumnsBlock, ParagraphBlock, TableBlock, TextRun

THIN_SIDE = Side(style="thin", color="334155")
CELL_BORDER = Border(left=THIN_SIDE, right=THIN_SIDE, top=THIN_SIDE, bottom=THIN_SIDE)


def _cell_text(cell) -> str:
    if cell.runs:
        return "".join(r.text for r in cell.runs)
    return cell.text


def _apply_runs_to_cell(cell, runs: list[TextRun], font_name: str, size: float = 11.0) -> str:
    non_empty = [r for r in runs if r.text]
    full_text = "".join(r.text for r in runs)
    if not non_empty:
        cell.value = full_text
        cell.font = Font(name=font_name, size=size)
        return full_text

    styles = {(bool(r.bold), bool(r.italic), bool(r.underline)) for r in non_empty}
    if len(styles) == 1:
        b, i, u = next(iter(styles))
        cell.value = full_text
        cell.font = Font(
            name=font_name,
            size=size,
            bold=b,
            italic=i,
            underline="single" if u else None,
        )
    else:
        rich_blocks = [
            TextBlock(
                InlineFont(
                    rFont=font_name,
                    sz=size,
                    b=bool(r.bold),
                    i=bool(r.italic),
                    u="single" if r.underline else None,
                ),
                r.text,
            )
            for r in non_empty
        ]
        cell.value = CellRichText(*rich_blocks)
        cell.font = Font(name=font_name, size=size)
    return full_text


def _flatten_paragraph_lines(lines: list[ParagraphBlock]) -> list[TextRun]:
    out: list[TextRun] = []
    for idx, line in enumerate(lines):
        if idx > 0:
            # Inherit preceding run style for newline so uniform blocks stay plain str + cell.font
            prev = out[-1] if out else TextRun()
            out.append(TextRun(text="\n", bold=prev.bold, italic=prev.italic, underline=prev.underline))
        if line.runs:
            out.extend(line.runs)
        else:
            out.append(TextRun(text=""))
    return out


def _estimate_row_height(text: str, col_chars: float, min_height: float = 20.0) -> float:
    if not text:
        return min_height
    usable_chars = max(6.0, col_chars - 2.0)
    total_lines = 0
    for seg in text.split("\n"):
        total_lines += max(1, math.ceil(len(seg) / usable_chars))
    return max(min_height, min(180.0, total_lines * 15.0 + 6.0))


def _table_col_widths(block: TableBlock, num_cols: int) -> list[float]:
    if len(block.col_widths_pct) == num_cols and sum(block.col_widths_pct) > 0:
        total = sum(block.col_widths_pct)
        return [round(max(6.0, min(48.0, (w / total) * 110.0)), 1) for w in block.col_widths_pct]
    return [18.0 for _ in range(num_cols)]


def build_xlsx_bytes(ir: DocumentIR) -> bytes:
    """Build a clean, format-preserving Excel (.xlsx) workbook from DocumentIR."""
    wb = Workbook()
    ws_main = wb.active
    ws_main.title = "Van_ban_chinh"
    font_name = ir.font_name or "Times New Roman"
    font_size = float(ir.font_size) if ir.font_size else 11.0

    table_col_counts: list[int] = []
    for page in ir.pages:
        for block in page.blocks:
            if isinstance(block, TableBlock):
                _, nc, _ = normalize_table_grid(block.rows)
                if nc > 0:
                    table_col_counts.append(nc)
    max_sheet_cols = max([7] + table_col_counts)

    main_col_widths: dict[int, float] = {}
    row_cursor = 1
    table_count = 0

    for page in ir.pages:
        for block in page.blocks:
            if isinstance(block, HeaderColumnsBlock):
                left_end = max(2, min(max_sheet_cols - 2, round(max_sheet_cols * (block.left_width_pct / 100.0))))
                right_start = left_end + 1

                left_cell = ws_main.cell(row=row_cursor, column=1)
                right_cell = ws_main.cell(row=row_cursor, column=right_start)
                left_txt = _apply_runs_to_cell(left_cell, _flatten_paragraph_lines(block.left_lines), font_name, font_size)
                right_txt = _apply_runs_to_cell(right_cell, _flatten_paragraph_lines(block.right_lines), font_name, font_size)

                left_cell.alignment = Alignment(horizontal="center", vertical="top", wrap_text=True)
                right_cell.alignment = Alignment(horizontal="center", vertical="top", wrap_text=True)
                ws_main.merge_cells(start_row=row_cursor, start_column=1, end_row=row_cursor, end_column=left_end)
                ws_main.merge_cells(
                    start_row=row_cursor,
                    start_column=right_start,
                    end_row=row_cursor,
                    end_column=max_sheet_cols,
                )

                h_left = _estimate_row_height(left_txt, left_end * 14.0, min_height=42.0)
                h_right = _estimate_row_height(right_txt, (max_sheet_cols - left_end) * 14.0, min_height=42.0)
                ws_main.row_dimensions[row_cursor].height = max(h_left, h_right)
                row_cursor += 2

            elif isinstance(block, ParagraphBlock):
                text = "".join(r.text for r in block.runs)
                if not text.strip():
                    row_cursor += 1
                    continue
                c = ws_main.cell(row=row_cursor, column=1)
                _apply_runs_to_cell(c, block.runs, font_name, font_size)
                c.alignment = Alignment(
                    horizontal=block.align if block.align != "justify" else "left",
                    vertical="center",
                    wrap_text=True,
                )
                ws_main.merge_cells(
                    start_row=row_cursor,
                    start_column=1,
                    end_row=row_cursor,
                    end_column=max_sheet_cols,
                )
                ws_main.row_dimensions[row_cursor].height = _estimate_row_height(
                    text, max_sheet_cols * 14.0, min_height=20.0
                )
                row_cursor += 1

            elif isinstance(block, TableBlock):
                table_count += 1
                num_rows, num_cols, grid = normalize_table_grid(block.rows)
                if num_rows == 0 or num_cols == 0:
                    continue

                col_widths = _table_col_widths(block, num_cols)
                for c_idx, w in enumerate(col_widths, start=1):
                    main_col_widths[c_idx] = max(main_col_widths.get(c_idx, 0.0), w)

                ws_tbl = wb.create_sheet(title=f"Bang_{table_count}")
                for target_ws, start_r in ((ws_main, row_cursor), (ws_tbl, 1)):
                    row_heights: dict[int, float] = {}
                    for r_idx in range(num_rows):
                        for c_idx in range(num_cols):
                            excel_cell = target_ws.cell(row=start_r + r_idx, column=c_idx + 1)
                            if block.bordered:
                                excel_cell.border = CELL_BORDER
                            spec = grid[r_idx][c_idx]
                            if spec is None:
                                continue

                            runs = spec.runs if spec.runs else [
                                TextRun(text=spec.text, bold=spec.bold, italic=spec.italic)
                            ]
                            txt = _apply_runs_to_cell(excel_cell, runs, font_name, font_size)
                            excel_cell.alignment = Alignment(
                                horizontal=spec.align, vertical="center", wrap_text=True
                            )
                            if spec.bg_hex:
                                excel_cell.fill = PatternFill(
                                    start_color=spec.bg_hex.lstrip("#"),
                                    end_color=spec.bg_hex.lstrip("#"),
                                    fill_type="solid",
                                )

                            rs = max(1, spec.rowspan)
                            cs = max(1, spec.colspan)
                            end_c = min(num_cols, c_idx + cs)
                            spanned_w = sum(col_widths[c_idx:end_c])

                            if rs > 1 or cs > 1:
                                target_ws.merge_cells(
                                    start_row=start_r + r_idx,
                                    start_column=c_idx + 1,
                                    end_row=start_r + r_idx + rs - 1,
                                    end_column=end_c,
                                )

                            if txt:
                                needed_h = _estimate_row_height(txt, spanned_w, min_height=22.0)
                                per_row_h = max(22.0, needed_h / rs)
                                for rr in range(r_idx, min(num_rows, r_idx + rs)):
                                    row_heights[rr] = max(row_heights.get(rr, 22.0), per_row_h)

                    for r_idx in range(num_rows):
                        target_ws.row_dimensions[start_r + r_idx].height = row_heights.get(r_idx, 22.0)

                    for col_i, col_w in enumerate(col_widths, start=1):
                        target_ws.column_dimensions[get_column_letter(col_i)].width = col_w

                row_cursor += num_rows + 1

    for col_i in range(1, max_sheet_cols + 1):
        col_letter = get_column_letter(col_i)
        ws_main.column_dimensions[col_letter].width = main_col_widths.get(col_i, 18.0)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
