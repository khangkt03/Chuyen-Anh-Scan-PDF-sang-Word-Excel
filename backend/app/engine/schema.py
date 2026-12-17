from __future__ import annotations

from typing import Literal, Union
from pydantic import BaseModel, Field


class TextRun(BaseModel):
    text: str = ""
    bold: bool = False
    italic: bool = False
    underline: bool = False
    size_pt: float = 12.5


class ParagraphBlock(BaseModel):
    type: Literal["paragraph"] = "paragraph"
    align: Literal["left", "center", "right", "justify"] = "left"
    space_before_pt: float = 0.0
    space_after_pt: float = 4.0
    indent_left_pt: float = 0.0
    first_line_indent_pt: float = 0.0
    bottom_border: bool = False
    box_border: bool = False
    is_footer: bool = False
    runs: list[TextRun] = Field(default_factory=list)


class HeaderColumnsBlock(BaseModel):
    type: Literal["header_columns"] = "header_columns"
    left_width_pct: float = 40.0
    left_lines: list[ParagraphBlock] = Field(default_factory=list)
    right_lines: list[ParagraphBlock] = Field(default_factory=list)


class TableCell(BaseModel):
    text: str = ""
    bold: bool = False
    italic: bool = False
    align: Literal["left", "center", "right"] = "left"
    rowspan: int = 1
    colspan: int = 1
    bg_hex: str | None = None
    runs: list[TextRun] = Field(default_factory=list)


class TableBlock(BaseModel):
    type: Literal["table"] = "table"
    col_widths_pct: list[float] = Field(default_factory=list)
    bordered: bool = True
    rows: list[list[TableCell]] = Field(default_factory=list)


class ImageBlock(BaseModel):
    type: Literal["image"] = "image"
    data_url: str = ""
    width_pct: float = 40.0
    align: Literal["left", "center", "right"] = "center"
    caption: str = ""


class ColumnsBlock(BaseModel):
    type: Literal["columns"] = "columns"
    left_width_pct: float = 48.0
    left_blocks: list[Union[HeaderColumnsBlock, ParagraphBlock, TableBlock, ImageBlock]] = Field(default_factory=list)
    right_blocks: list[Union[HeaderColumnsBlock, ParagraphBlock, TableBlock, ImageBlock]] = Field(default_factory=list)


Block = Union[HeaderColumnsBlock, ColumnsBlock, ParagraphBlock, TableBlock, ImageBlock]


class DocumentPage(BaseModel):
    page_number: int = 1
    orientation: Literal["portrait", "landscape"] = "portrait"
    width_cm: float = 21.0
    height_cm: float = 29.7
    blocks: list[Block] = Field(default_factory=list)


class DocumentIR(BaseModel):
    title: str = "Tài liệu đã chuyển đổi"
    font_name: str = "Times New Roman"
    font_size: float | None = None
    engine_used: str = "gemini-vision"
    warnings: list[str] = Field(default_factory=list)
    pages: list[DocumentPage] = Field(default_factory=list)
