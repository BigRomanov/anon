"""Document IR: format-independent text spans with locators back into the original file.

Adapters turn a file into a :class:`DocumentIR`; detectors work on its text; rewriters use the
locators to change exactly the planned characters and nothing else.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Source = Literal["text", "ocr", "metadata", "annotation", "form", "attachment", "filename", "comment"]


class FontInfo(BaseModel):
    resource: str                 # font resource name on the page, e.g. /F3+0
    base_font: str                # e.g. AAAAAA+BitstreamVeraSans-Roman
    size: float
    glyphs: frozenset[str] = frozenset()   # characters the font can encode and render
    widths: dict[str, float] = {}           # advance width of each of those characters, 1/1000 em


class PdfLoc(BaseModel):
    kind: Literal["pdf"] = "pdf"
    page: int
    stream: str                   # "page" or the name path of a Form XObject
    op_index: int                 # index of the text-showing operator in the parsed stream
    string_index: int = 0         # index of the string operand inside a TJ array
    bbox: tuple[float, float, float, float] | None = None


class PdfMetaLoc(BaseModel):
    kind: Literal["pdf_meta"] = "pdf_meta"
    key: str                      # /Author, /Title, ... or "xmp"


class CellLoc(BaseModel):
    kind: Literal["xlsx"] = "xlsx"
    part: str                     # zip member, e.g. xl/sharedStrings.xml
    selector: str                 # name of the element selector used for this part (see adapters.xlsx)
    element: int                  # index of the target element among the selector's matches
    sheet: str | None = None
    cell: str | None = None       # A1 reference
    value_type: Literal["string", "number", "comment", "property", "sheet_name"] = "string"


class CsvLoc(BaseModel):
    kind: Literal["csv"] = "csv"
    row: int
    col: int
    byte_start: int               # raw field, including any quotes
    byte_end: int
    quoted: bool = False


class FileNameLoc(BaseModel):
    kind: Literal["filename"] = "filename"


Locator = PdfLoc | PdfMetaLoc | CellLoc | CsvLoc | FileNameLoc


class Span(BaseModel):
    """One addressable run of text. Detections refer to character offsets inside ``text``."""

    id: str
    text: str
    loc: Locator = Field(discriminator="kind")
    source: Source = "text"
    font: FontInfo | None = None
    column_header: str | None = None   # tabular formats: header of the span's column
    sep_before: str = "\n"             # how block_text joins this span to the previous one


class Block(BaseModel):
    """A unit of context sent to detectors: a PDF page, a sheet, a CSV file, metadata."""

    id: str
    label: str
    span_ids: list[str]


class DocumentIR(BaseModel):
    doc_id: str
    format: Literal["pdf", "xlsx", "csv"]
    file_name: str
    spans: list[Span]
    blocks: list[Block]

    def span(self, span_id: str) -> Span:
        return self._index()[span_id]

    def _index(self) -> dict[str, Span]:
        cache = self.__dict__.get("_span_index")
        if cache is None:
            cache = {s.id: s for s in self.spans}
            self.__dict__["_span_index"] = cache
        return cache

    def block_text(self, block: Block) -> tuple[str, list[tuple[int, int, str]]]:
        """Joined text of a block and (start, end, span_id) offsets of each span within it."""
        parts: list[str] = []
        offsets: list[tuple[int, int, str]] = []
        pos = 0
        for i, sid in enumerate(block.span_ids):
            span = self.span(sid)
            if i:
                parts.append(span.sep_before)
                pos += len(span.sep_before)
            offsets.append((pos, pos + len(span.text), sid))
            parts.append(span.text)
            pos += len(span.text)
        return "".join(parts), offsets
