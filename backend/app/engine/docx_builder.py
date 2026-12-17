from __future__ import annotations

from io import BytesIO
from docx import Document
from docx.enum.section import WD_ORIENT, WD_SECTION
from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt

from .schema import (
    ColumnsBlock,
    DocumentIR,
    HeaderColumnsBlock,
    ImageBlock,
    ParagraphBlock,
    TableBlock,
    TableCell,
    TextRun,
)

ALIGN_MAP = {
    "left": WD_ALIGN_PARAGRAPH.LEFT,
    "center": WD_ALIGN_PARAGRAPH.CENTER,
    "right": WD_ALIGN_PARAGRAPH.RIGHT,
    "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
}


def normalize_table_grid(rows: list[list[TableCell]]) -> tuple[int, int, list[list[TableCell | None]]]:
    """Place cells into a rectangular (num_rows x num_cols) matrix respecting rowspan/colspan."""
    if not rows:
        return 0, 0, []

    grid: list[list[TableCell | None]] = []
    occupied: set[tuple[int, int]] = set()
    max_cols = 0

    for r_idx, row in enumerate(rows):
        while len(grid) <= r_idx:
            grid.append([])
        c_idx = 0
        for cell in row:
            while (r_idx, c_idx) in occupied:
                c_idx += 1
            rs = max(1, cell.rowspan)
            cs = max(1, cell.colspan)
            while len(grid) < r_idx + rs:
                grid.append([])
            max_cols = max(max_cols, c_idx + cs)
            for rr in range(r_idx, r_idx + rs):
                while len(grid[rr]) < max_cols:
                    grid[rr].append(None)
                for cc in range(c_idx, c_idx + cs):
                    occupied.add((rr, cc))
            grid[r_idx][c_idx] = cell
            c_idx += cs

    num_rows = len(grid)
    for rr in range(num_rows):
        while len(grid[rr]) < max_cols:
            grid[rr].append(None)

    return num_rows, max_cols, grid


def _set_run_font(run, font_name: str, spec: TextRun) -> None:
    run.font.name = font_name
    r_pr = run._element.get_or_add_rPr()
    r_fonts = r_pr.find(qn("w:rFonts"))
    if r_fonts is None:
        r_fonts = OxmlElement("w:rFonts")
        r_pr.insert(0, r_fonts)
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        r_fonts.set(qn(attr), font_name)
    run.bold = spec.bold
    run.italic = spec.italic
    run.underline = spec.underline
    run.font.size = Pt(spec.size_pt)


def _populate_paragraph(p, block: ParagraphBlock, font_name: str) -> None:
    p.alignment = ALIGN_MAP.get(block.align, WD_ALIGN_PARAGRAPH.LEFT)
    pf = p.paragraph_format
    pf.space_before = Pt(block.space_before_pt)
    pf.space_after = Pt(block.space_after_pt)
    pf.line_spacing = 1.15
    if block.indent_left_pt > 0:
        pf.left_indent = Pt(block.indent_left_pt)
    if block.first_line_indent_pt > 0:
        pf.first_line_indent = Pt(block.first_line_indent_pt)
    if block.bottom_border:
        p_pr = p._p.get_or_add_pPr()
        p_bdr = parse_xml(
            f'<w:pBdr {nsdecls("w")}>'
            '<w:bottom w:val="single" w:sz="6" w:space="3" w:color="CBD5E1"/>'
            "</w:pBdr>"
        )
        p_pr.append(p_bdr)

    runs = block.runs if block.runs else [TextRun(text="")]
    for r in runs:
        run = p.add_run(r.text)
        _set_run_font(run, font_name, r)


def _set_table_borders(table, bordered: bool) -> None:
    tbl_pr = table._tbl.tblPr
    val = "single" if bordered else "none"
    sz = "4" if bordered else "0"
    color = "000000" if bordered else "auto"
    borders_xml = (
        f'<w:tblBorders {nsdecls("w")}>'
        f'<w:top w:val="{val}" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'<w:left w:val="{val}" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'<w:bottom w:val="{val}" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'<w:right w:val="{val}" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'<w:insideH w:val="{val}" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'<w:insideV w:val="{val}" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        "</w:tblBorders>"
    )
    existing = tbl_pr.find(qn("w:tblBorders"))
    if existing is not None:
        tbl_pr.remove(existing)
    tbl_pr.append(parse_xml(borders_xml))


def _set_cell_margins(cell, top=60, bottom=60, left=100, right=100) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    tc_mar = OxmlElement("w:tcMar")
    for side, val in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(val))
        node.set(qn("w:type"), "dxa")
        tc_mar.append(node)
    tc_pr.append(tc_mar)


def _set_cell_shading(cell, bg_hex: str | None) -> None:
    if not bg_hex:
        return
    clean = bg_hex.lstrip("#")
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{clean}"/>')
    tc_pr.append(shd)


def _cm_to_dxa(cm_val: float) -> int:
    return max(1, int(round(cm_val * 566.929133858)))


def _set_table_grid(table, col_widths_dxa: list[int]) -> None:
    tbl = table._tbl
    tbl_pr = tbl.tblPr
    total_w = sum(col_widths_dxa)

    existing_w = tbl_pr.find(qn("w:tblW"))
    if existing_w is not None:
        tbl_pr.remove(existing_w)
    tbl_w = OxmlElement("w:tblW")
    tbl_w.set(qn("w:w"), str(total_w))
    tbl_w.set(qn("w:type"), "dxa")
    tbl_pr.append(tbl_w)

    existing_layout = tbl_pr.find(qn("w:tblLayout"))
    if existing_layout is not None:
        tbl_pr.remove(existing_layout)
    tbl_layout = OxmlElement("w:tblLayout")
    tbl_layout.set(qn("w:type"), "fixed")
    tbl_pr.append(tbl_layout)

    existing_grid = tbl.find(qn("w:tblGrid"))
    if existing_grid is not None:
        tbl.remove(existing_grid)
    tbl_grid = OxmlElement("w:tblGrid")
    for w_dxa in col_widths_dxa:
        grid_col = OxmlElement("w:gridCol")
        grid_col.set(qn("w:w"), str(w_dxa))
        tbl_grid.append(grid_col)
    tbl_pr.addnext(tbl_grid)


def _set_tc_width_dxa(tc_el, width_dxa: int) -> None:
    tc_pr = tc_el.get_or_add_tcPr()
    existing = tc_pr.find(qn("w:tcW"))
    if existing is not None:
        tc_pr.remove(existing)
    tc_w = OxmlElement("w:tcW")
    tc_w.set(qn("w:w"), str(max(1, int(width_dxa))))
    tc_w.set(qn("w:type"), "dxa")
    tc_pr.append(tc_w)


def _set_cell_width_dxa(cell, width_dxa: int) -> None:
    _set_tc_width_dxa(cell._tc, width_dxa)


def _render_boxed_paragraph(container, block: ParagraphBlock, font_name: str) -> None:
    """Render a bordered callout/box paragraph as a snug 1x1 Word table (pdf2docx style)."""
    tbl = container.add_table(rows=1, cols=1)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER if block.align == "center" else (
        WD_TABLE_ALIGNMENT.RIGHT if block.align == "right" else WD_TABLE_ALIGNMENT.LEFT
    )
    tbl.autofit = True
    tbl_pr = tbl._tbl.tblPr
    tbl_pr.append(
        parse_xml(
            f'<w:tblBorders {nsdecls("w")}>'
            '<w:top w:val="single" w:sz="6" w:space="0" w:color="0F172A"/>'
            '<w:left w:val="single" w:sz="6" w:space="0" w:color="0F172A"/>'
            '<w:bottom w:val="single" w:sz="6" w:space="0" w:color="0F172A"/>'
            '<w:right w:val="single" w:sz="6" w:space="0" w:color="0F172A"/>'
            "</w:tblBorders>"
        )
    )
    cell = tbl.cell(0, 0)
    _set_cell_margins(cell, top=35, bottom=35, left=110, right=110)
    p = cell.paragraphs[0]
    inner = ParagraphBlock(
        align=block.align,
        space_before_pt=0.0,
        space_after_pt=0.0,
        runs=block.runs,
    )
    _populate_paragraph(p, inner, font_name)


def _render_header_columns(container, block: HeaderColumnsBlock, usable_cm: float, font_name: str) -> None:
    table = container.add_table(rows=1, cols=2)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    _set_table_borders(table, bordered=False)

    left_w = usable_cm * (block.left_width_pct / 100.0)
    right_w = usable_cm - left_w
    widths_dxa = [_cm_to_dxa(left_w), _cm_to_dxa(right_w)]
    _set_table_grid(table, widths_dxa)

    for col_idx, lines in enumerate((block.left_lines, block.right_lines)):
        cell = table.cell(0, col_idx)
        _set_cell_width_dxa(cell, widths_dxa[col_idx])
        cell.vertical_alignment = WD_ALIGN_VERTICAL.TOP
        _set_cell_margins(cell, top=20, bottom=40, left=40, right=40)
        if not lines:
            continue
        first_p_used = False
        for line in lines:
            if line.box_border:
                _render_boxed_paragraph(cell, line, font_name)
                first_p_used = True
            else:
                p = cell.paragraphs[0] if not first_p_used else cell.add_paragraph()
                first_p_used = True
                _populate_paragraph(p, line, font_name)
        if len(cell._tc) > 0 and cell._tc[-1].tag == qn("w:tbl"):
            trail_p = cell.add_paragraph()
            trail_p.paragraph_format.space_before = Pt(0)
            trail_p.paragraph_format.space_after = Pt(0)


def _render_table(doc: Document, block: TableBlock, usable_cm: float, font_name: str) -> None:
    num_rows, num_cols, grid = normalize_table_grid(block.rows)
    if num_rows == 0 or num_cols == 0:
        return

    table = doc.add_table(rows=num_rows, cols=num_cols)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    _set_table_borders(table, bordered=block.bordered)

    if len(block.col_widths_pct) == num_cols and sum(block.col_widths_pct) > 0:
        total = sum(block.col_widths_pct)
        col_widths_cm = [usable_cm * (w / total) for w in block.col_widths_pct]
    else:
        col_widths_cm = [usable_cm / num_cols for _ in range(num_cols)]

    col_widths_dxa = [_cm_to_dxa(w) for w in col_widths_cm]
    _set_table_grid(table, col_widths_dxa)

    for r_idx in range(num_rows):
        for c_idx in range(num_cols):
            cell_spec = grid[r_idx][c_idx]
            if cell_spec is None:
                continue

            word_cell = table.cell(r_idx, c_idx)
            word_cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            _set_cell_margins(word_cell)
            _set_cell_shading(word_cell, cell_spec.bg_hex)

            p = word_cell.paragraphs[0]
            p.alignment = ALIGN_MAP.get(cell_spec.align, WD_ALIGN_PARAGRAPH.LEFT)
            p.paragraph_format.space_before = Pt(1)
            p.paragraph_format.space_after = Pt(1)
            p.paragraph_format.line_spacing = 1.1

            runs = cell_spec.runs if cell_spec.runs else [
                TextRun(
                    text=cell_spec.text,
                    bold=cell_spec.bold,
                    italic=cell_spec.italic,
                    size_pt=11.5,
                )
            ]
            for r in runs:
                run = p.add_run(r.text)
                _set_run_font(run, font_name, r)

            rs = max(1, cell_spec.rowspan)
            cs = max(1, cell_spec.colspan)
            end_r = min(num_rows - 1, r_idx + rs - 1)
            end_c = min(num_cols - 1, c_idx + cs - 1)

            if rs > 1 or cs > 1:
                word_cell.merge(table.cell(end_r, end_c))

    # Sync <w:tcW> on every <w:tc> (including <w:vMerge/> continue cells) to match <w:tblGrid>.
    for tr in table._tbl.findall(qn("w:tr")):
        c_idx = 0
        tr_pr = tr.find(qn("w:trPr"))
        if tr_pr is not None:
            grid_before = tr_pr.find(qn("w:gridBefore"))
            if grid_before is not None and grid_before.get(qn("w:val")):
                c_idx += int(grid_before.get(qn("w:val")))
        for tc in tr.findall(qn("w:tc")):
            tc_pr = tc.find(qn("w:tcPr"))
            grid_span_el = tc_pr.find(qn("w:gridSpan")) if tc_pr is not None else None
            grid_span = int(grid_span_el.get(qn("w:val"))) if grid_span_el is not None and grid_span_el.get(qn("w:val")) else 1
            spanned_dxa = sum(col_widths_dxa[c_idx : min(num_cols, c_idx + grid_span)])
            if spanned_dxa > 0:
                _set_tc_width_dxa(tc, spanned_dxa)
            c_idx += grid_span


def _configure_section(section, orientation: str, width_cm: float, height_cm: float) -> float:
    if orientation == "landscape":
        section.orientation = WD_ORIENT.LANDSCAPE
        pw = max(width_cm, height_cm)
        ph = min(width_cm, height_cm)
    else:
        section.orientation = WD_ORIENT.PORTRAIT
        pw = min(width_cm, height_cm)
        ph = max(width_cm, height_cm)
    section.page_width = Cm(pw)
    section.page_height = Cm(ph)
    section.top_margin = Cm(1.5 if orientation == "landscape" else 1.8)
    section.bottom_margin = Cm(1.5 if orientation == "landscape" else 1.8)
    section.left_margin = Cm(1.6 if orientation == "landscape" else 2.0)
    section.right_margin = Cm(1.6 if orientation == "landscape" else 1.8)
    return pw - (3.2 if orientation == "landscape" else 3.8)


def _render_image_block(container, block: ImageBlock, usable_cm: float, first_p=None) -> bool:
    import base64

    if not block.data_url.startswith("data:image/"):
        return False
    try:
        _, b64 = block.data_url.split(",", 1)
        img_bytes = base64.b64decode(b64)
        p = first_p if first_p is not None else container.add_paragraph()
        p.alignment = ALIGN_MAP.get(block.align, WD_ALIGN_PARAGRAPH.CENTER)
        p.paragraph_format.space_before = Pt(2)
        p.paragraph_format.space_after = Pt(4)
        w_cm = max(1.2, min(usable_cm, usable_cm * (block.width_pct / 100.0)))
        p.add_run().add_picture(BytesIO(img_bytes), width=Cm(w_cm))
        return True
    except Exception:
        return False


def _render_columns_block(container, block: ColumnsBlock, usable_cm: float, font_name: str) -> None:
    table = container.add_table(rows=1, cols=2)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    _set_table_borders(table, bordered=False)

    left_w = usable_cm * (block.left_width_pct / 100.0)
    right_w = usable_cm - left_w
    widths_dxa = [_cm_to_dxa(left_w), _cm_to_dxa(right_w)]
    _set_table_grid(table, widths_dxa)

    for col_idx, (col_blocks, col_w_cm) in enumerate(((block.left_blocks, left_w), (block.right_blocks, right_w))):
        cell = table.cell(0, col_idx)
        _set_cell_width_dxa(cell, widths_dxa[col_idx])
        cell.vertical_alignment = WD_ALIGN_VERTICAL.TOP
        _set_cell_margins(cell, top=20, bottom=20, left=180, right=180)
        first_p_used = False
        inner_w = max(4.0, col_w_cm - 0.65)
        for sub in col_blocks:
            if isinstance(sub, ParagraphBlock):
                if sub.box_border:
                    _render_boxed_paragraph(cell, sub, font_name)
                    first_p_used = True
                else:
                    p = cell.paragraphs[0] if not first_p_used else cell.add_paragraph()
                    first_p_used = True
                    _populate_paragraph(p, sub, font_name)
            elif isinstance(sub, HeaderColumnsBlock):
                _render_header_columns(cell, sub, inner_w, font_name)
                first_p_used = True
            elif isinstance(sub, TableBlock):
                _render_table(cell, sub, inner_w, font_name)
                first_p_used = True
            elif isinstance(sub, ImageBlock):
                p = cell.paragraphs[0] if not first_p_used else None
                if _render_image_block(cell, sub, inner_w, first_p=p):
                    first_p_used = True
        if len(cell._tc) > 0 and cell._tc[-1].tag == qn("w:tbl"):
            trail_p = cell.add_paragraph()
            trail_p.paragraph_format.space_before = Pt(0)
            trail_p.paragraph_format.space_after = Pt(0)


def _override_ir_font_size(ir: DocumentIR, size_pt: float) -> None:
    def _walk(blocks):
        for blk in blocks:
            if isinstance(blk, HeaderColumnsBlock):
                for line in blk.left_lines + blk.right_lines:
                    for r in line.runs:
                        r.size_pt = size_pt
            elif isinstance(blk, ParagraphBlock):
                for r in blk.runs:
                    r.size_pt = size_pt
            elif isinstance(blk, TableBlock):
                for row in blk.rows:
                    for cell in row:
                        for r in cell.runs:
                            r.size_pt = size_pt
            elif isinstance(blk, ColumnsBlock):
                for col in blk.columns:
                    _walk(col)

    for page in ir.pages:
        _walk(page.blocks)


def build_docx_bytes(ir: DocumentIR) -> bytes:
    """Build a format-preserving Vietnamese Word (.docx) document from DocumentIR."""
    if ir.font_size:
        _override_ir_font_size(ir, float(ir.font_size))
    doc = Document()
    normal_style = doc.styles["Normal"]
    normal_style.font.name = ir.font_name
    normal_style.font.size = Pt(float(ir.font_size) if ir.font_size else 12.5)

    first_page = ir.pages[0] if ir.pages else None
    cur_orient = first_page.orientation if first_page else "portrait"
    cur_w = first_page.width_cm if first_page else 21.0
    cur_h = first_page.height_cm if first_page else 29.7
    usable_cm = _configure_section(doc.sections[0], cur_orient, cur_w, cur_h)

    for p_idx, page in enumerate(ir.pages):
        if p_idx > 0:
            if page.orientation != cur_orient:
                new_sec = doc.add_section(WD_SECTION.NEW_PAGE)
                cur_orient = page.orientation
                usable_cm = _configure_section(new_sec, page.orientation, page.width_cm, page.height_cm)
            else:
                doc.add_page_break()
        for block in page.blocks:
            if isinstance(block, HeaderColumnsBlock):
                _render_header_columns(doc, block, usable_cm, ir.font_name)
                spacer = doc.add_paragraph()
                spacer.paragraph_format.space_before = Pt(0)
                spacer.paragraph_format.space_after = Pt(4)
            elif isinstance(block, ColumnsBlock):
                _render_columns_block(doc, block, usable_cm, ir.font_name)
            elif isinstance(block, ParagraphBlock):
                if block.box_border:
                    _render_boxed_paragraph(doc, block, ir.font_name)
                else:
                    p = doc.add_paragraph()
                    _populate_paragraph(p, block, ir.font_name)
            elif isinstance(block, TableBlock):
                _render_table(doc, block, usable_cm, ir.font_name)
                spacer = doc.add_paragraph()
                spacer.paragraph_format.space_before = Pt(0)
                spacer.paragraph_format.space_after = Pt(4)
            elif isinstance(block, ImageBlock):
                _render_image_block(doc, block, usable_cm)

    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()
