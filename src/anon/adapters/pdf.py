"""Text PDF adapter: interprets content streams to find every text-showing operator.

The interpreter tracks the graphics and text state (CTM, text matrix, font, leading, spacing), so
each span knows the exact operator that draws it and roughly where on the page it sits. It also
records vector paths and images, which the signature detector uses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import pikepdf

from anon.adapters.pdf_fonts import PdfFont, load_font
from anon.ir import Block, DocumentIR, FontInfo, PdfLoc, PdfMetaLoc, Span

Matrix = tuple[float, float, float, float, float, float]
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

TEXT_SHOW_OPS = {"Tj", "TJ", "'", '"'}
PATH_CONSTRUCT_OPS = {"m", "l", "c", "v", "y", "h", "re"}
PATH_PAINT_OPS = {"S", "s", "f", "F", "f*", "B", "B*", "b", "b*", "n"}
METADATA_KEYS = ("/Author", "/Title", "/Subject", "/Keywords", "/Creator", "/Producer")


def mul(a: Matrix, b: Matrix) -> Matrix:
    return (
        a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3],
        a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
        a[4] * b[0] + a[5] * b[2] + b[4], a[4] * b[1] + a[5] * b[3] + b[5],
    )


def apply(m: Matrix, x: float, y: float) -> tuple[float, float]:
    return m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5]


def _num(v: object) -> float:
    return float(v) if isinstance(v, (int, float, Decimal)) else float(str(v))


@dataclass
class TextRun:
    op_index: int
    stream: str
    text: str
    font: PdfFont
    size: float
    x0: float
    y0: float
    x1: float
    y1: float


@dataclass
class PathObject:
    stream: str
    start: int            # first construction operator index
    end: int              # painting operator index (inclusive)
    curves: int
    bbox: tuple[float, float, float, float]


@dataclass
class ImageObject:
    stream: str
    op_index: int
    name: str
    bbox: tuple[float, float, float, float]


@dataclass
class StreamContent:
    runs: list[TextRun] = field(default_factory=list)
    paths: list[PathObject] = field(default_factory=list)
    images: list[ImageObject] = field(default_factory=list)


@dataclass
class _TextState:
    font: PdfFont | None = None
    size: float = 0.0
    leading: float = 0.0
    char_spacing: float = 0.0
    word_spacing: float = 0.0
    hscale: float = 1.0
    rise: float = 0.0


def strings_of(op: pikepdf.ContentStreamInstruction) -> list[bytes]:
    """The string operands of a text-showing operator, in order."""
    if op.operator == pikepdf.Operator("TJ"):
        return [bytes(item) for item in op.operands[0] if isinstance(item, pikepdf.String)]
    return [bytes(op.operands[-1])]


def interpret(
    stream_owner: pikepdf.Object,
    resources: pikepdf.Dictionary,
    stream_name: str,
    out: dict[str, StreamContent],
    ctm: Matrix = IDENTITY,
    font_cache: dict[int, PdfFont] | None = None,
) -> None:
    font_cache = {} if font_cache is None else font_cache
    content = out.setdefault(stream_name, StreamContent())
    ops = pikepdf.parse_content_stream(stream_owner)
    fonts = resources.get("/Font", pikepdf.Dictionary())
    xobjects = resources.get("/XObject", pikepdf.Dictionary())

    stack: list[tuple[Matrix, _TextState]] = []
    ts = _TextState()
    tm = tlm = IDENTITY
    path_start: int | None = None
    path_curves = 0
    path_points: list[tuple[float, float]] = []

    def font_for(name: str) -> PdfFont:
        obj = fonts[name]
        key = obj.objgen[0] or id(obj)
        if key not in font_cache:
            font_cache[key] = load_font(name, obj)
        return font_cache[key]

    def show(raw_strings: list[bytes], adjustments: list[float], index: int) -> None:
        nonlocal tm
        font = ts.font
        if font is None:
            return
        start = apply(mul(tm, ctm), 0, ts.rise)
        advance = 0.0
        for raw, adj in zip(raw_strings, adjustments, strict=True):
            advance -= adj / 1000 * ts.size * ts.hscale
            for code in font.codes(raw):
                w = font.widths.get(code, font.default_width) / 1000 * ts.size
                spacing = ts.char_spacing + (ts.word_spacing if code in (b" ", b"\x00 ") else 0)
                advance += (w + spacing) * ts.hscale
        tm = mul((1, 0, 0, 1, advance, 0), tm)
        end = apply(mul(tm, ctm), 0, ts.rise)
        text = "".join(font.decode(r) for r in raw_strings)
        content.runs.append(TextRun(index, stream_name, text, font, ts.size,
                                    start[0], start[1], end[0], start[1] + ts.size))

    for index, instr in enumerate(ops):
        op = str(instr.operator)
        args = instr.operands
        if op == "q":
            stack.append((ctm, _TextState(**vars(ts))))
        elif op == "Q" and stack:
            ctm, ts = stack.pop()
        elif op == "cm":
            ctm = mul(tuple(_num(a) for a in args), ctm)  # type: ignore[arg-type]
        elif op == "BT":
            tm = tlm = IDENTITY
        elif op == "Tf":
            ts.font, ts.size = font_for(str(args[0])), _num(args[1])
        elif op == "TL":
            ts.leading = _num(args[0])
        elif op == "Tc":
            ts.char_spacing = _num(args[0])
        elif op == "Tw":
            ts.word_spacing = _num(args[0])
        elif op == "Tz":
            ts.hscale = _num(args[0]) / 100
        elif op == "Ts":
            ts.rise = _num(args[0])
        elif op == "Tm":
            tm = tlm = tuple(_num(a) for a in args)  # type: ignore[assignment]
        elif op in ("Td", "TD"):
            tx, ty = _num(args[0]), _num(args[1])
            if op == "TD":
                ts.leading = -ty
            tm = tlm = mul((1, 0, 0, 1, tx, ty), tlm)
        elif op == "T*":
            tm = tlm = mul((1, 0, 0, 1, 0, -ts.leading), tlm)
        elif op in ("'", '"'):
            if op == '"':
                ts.word_spacing, ts.char_spacing = _num(args[0]), _num(args[1])
            tm = tlm = mul((1, 0, 0, 1, 0, -ts.leading), tlm)
            show([bytes(args[-1])], [0.0], index)
        elif op == "Tj":
            show([bytes(args[0])], [0.0], index)
        elif op == "TJ":
            raws, adjs, pending = [], [], 0.0
            for item in args[0]:
                if isinstance(item, pikepdf.String):
                    raws.append(bytes(item))
                    adjs.append(pending)
                    pending = 0.0
                else:
                    pending += _num(item)
            show(raws, adjs, index)
        elif op in PATH_CONSTRUCT_OPS:
            if path_start is None:
                path_start, path_curves, path_points = index, 0, []
            nums = [_num(a) for a in args]
            if op == "re":
                x, y, w, h = nums
                path_points += [apply(ctm, x, y), apply(ctm, x + w, y + h)]
            else:
                path_points += [apply(ctm, nums[i], nums[i + 1]) for i in range(0, len(nums), 2)]
                path_curves += op in ("c", "v", "y")
        elif op in PATH_PAINT_OPS:
            if path_start is not None and path_points:
                xs, ys = [p[0] for p in path_points], [p[1] for p in path_points]
                content.paths.append(PathObject(stream_name, path_start, index, path_curves,
                                                (min(xs), min(ys), max(xs), max(ys))))
            path_start = None
        elif op == "Do":
            name = str(args[0])
            xobj = xobjects.get(name)
            if xobj is None:
                continue
            if xobj.get("/Subtype") == "/Image":
                corners = [apply(ctm, x, y) for x, y in ((0, 0), (1, 0), (0, 1), (1, 1))]
                xs, ys = [c[0] for c in corners], [c[1] for c in corners]
                content.images.append(ImageObject(stream_name, index, name, (min(xs), min(ys), max(xs), max(ys))))
            elif xobj.get("/Subtype") == "/Form":
                form_matrix = tuple(_num(v) for v in xobj.get("/Matrix", [1, 0, 0, 1, 0, 0]))
                interpret(xobj, xobj.get("/Resources", resources), f"{stream_name}{name}", out,
                          mul(form_matrix, ctm), font_cache)  # type: ignore[arg-type]


def page_contents(pdf: pikepdf.Pdf) -> list[dict[str, StreamContent]]:
    pages = []
    font_cache: dict[int, PdfFont] = {}
    for page in pdf.pages:
        out: dict[str, StreamContent] = {}
        interpret(page.obj, page.obj.get("/Resources", pikepdf.Dictionary()), "page", out, font_cache=font_cache)
        pages.append(out)
    return pages


def _separator(prev: TextRun | None, run: TextRun) -> str:
    if prev is None:
        return ""
    same_line = abs(prev.y0 - run.y0) < 0.5 * max(run.size, 1)
    if not same_line:
        return "\n"
    gap = run.x0 - prev.x1
    return "" if gap < 0.15 * run.size else " "


def extract(path: Path, doc_id: str) -> DocumentIR:
    spans: list[Span] = []
    blocks: list[Block] = []
    with pikepdf.open(path) as pdf:
        for page_no, streams in enumerate(page_contents(pdf)):
            ids = []
            prev: TextRun | None = None
            for stream_name, content in streams.items():
                for run in content.runs:
                    span = Span(
                        id=f"p{page_no}-{stream_name}-{run.op_index}",
                        text=run.text,
                        loc=PdfLoc(page=page_no, stream=stream_name, op_index=run.op_index,
                                   bbox=(run.x0, run.y0, run.x1, run.y1)),
                        font=FontInfo(resource=run.font.resource, base_font=run.font.base_font,
                                      size=run.size, glyphs=run.font.glyphs),
                        sep_before=_separator(prev, run) if prev is not None else "\n",
                    )
                    spans.append(span)
                    ids.append(span.id)
                    prev = run
            blocks.append(Block(id=f"page-{page_no}", label=f"page {page_no + 1}", span_ids=ids))

        meta_ids = []
        for key in METADATA_KEYS:
            value = pdf.docinfo.get(key)
            if value is not None and str(value).strip():
                span = Span(id=f"meta{key}", text=str(value), loc=PdfMetaLoc(key=key), source="metadata")
                spans.append(span)
                meta_ids.append(span.id)
        if "/Metadata" in pdf.Root:
            xmp = pdf.Root.Metadata.read_bytes().decode("utf-8", "replace")
            spans.append(Span(id="meta-xmp", text=xmp, loc=PdfMetaLoc(key="xmp"), source="metadata"))
            meta_ids.append("meta-xmp")
        if meta_ids:
            blocks.append(Block(id="metadata", label="document metadata", span_ids=meta_ids))
    return DocumentIR(doc_id=doc_id, format="pdf", file_name=path.name, spans=spans, blocks=blocks)


# -- rewriting -----------------------------------------------------------------------------------


def _owners(page: pikepdf.Page) -> dict[str, pikepdf.Object]:
    """Stream name -> object owning that content stream (the page itself or a Form XObject)."""
    owners: dict[str, pikepdf.Object] = {"page": page.obj}

    def walk(resources: pikepdf.Dictionary, prefix: str) -> None:
        for name, xobj in resources.get("/XObject", pikepdf.Dictionary()).items():
            if xobj.get("/Subtype") == "/Form":
                owners[f"{prefix}{name}"] = xobj
                walk(xobj.get("/Resources", pikepdf.Dictionary()), f"{prefix}{name}")

    walk(page.obj.get("/Resources", pikepdf.Dictionary()), "page")
    return owners


def _distribute(old_parts: list[str], new_text: str) -> list[str]:
    """Split ``new_text`` over string operands in proportion to the old operand lengths."""
    if len(old_parts) == 1:
        return [new_text]
    total = sum(len(p) for p in old_parts) or 1
    out, pos = [], 0
    for i, part in enumerate(old_parts):
        take = len(new_text) - pos if i == len(old_parts) - 1 else round(len(part) / total * len(new_text))
        out.append(new_text[pos:pos + take])
        pos += take
    return out


def _rewrite_operator(instr: pikepdf.ContentStreamInstruction, font: PdfFont, new_text: str):
    op = str(instr.operator)
    if op == "TJ":
        items = list(instr.operands[0])
        string_positions = [i for i, it in enumerate(items) if isinstance(it, pikepdf.String)]
        old_parts = [font.decode(bytes(items[i])) for i in string_positions]
        for i, part in zip(string_positions, _distribute(old_parts, new_text), strict=True):
            items[i] = pikepdf.String(font.encode(part))
        return pikepdf.ContentStreamInstruction([pikepdf.Array(items)], instr.operator)
    operands = list(instr.operands)
    operands[-1] = pikepdf.String(font.encode(new_text))
    return pikepdf.ContentStreamInstruction(operands, instr.operator)


def rewrite(
    src: Path,
    dst: Path,
    span_text: dict[str, tuple[PdfLoc, str]],
    removals: list[tuple[int, str, int, int]],
    metadata: dict[str, str],
) -> None:
    """Write ``src`` to ``dst`` with new text for the given show operators, signature ops removed and
    metadata values replaced. Saved as a full rewrite, so earlier incremental revisions are dropped."""
    with pikepdf.open(src) as pdf:
        contents = page_contents(pdf)
        for page_no, page in enumerate(pdf.pages):
            edits = {(loc.stream, loc.op_index): text for loc, text in span_text.values() if loc.page == page_no}
            cuts = [(s, a, b) for p, s, a, b in removals if p == page_no]
            if not edits and not cuts:
                continue
            fonts = {(name, run.op_index): run.font for name, c in contents[page_no].items() for run in c.runs}
            for stream_name, owner in _owners(page).items():
                stream_edits = {i: t for (s, i), t in edits.items() if s == stream_name}
                stream_cuts = [(a, b) for s, a, b in cuts if s == stream_name]
                if not stream_edits and not stream_cuts:
                    continue
                ops = list(pikepdf.parse_content_stream(owner))
                for index, text in stream_edits.items():
                    ops[index] = _rewrite_operator(ops[index], fonts[(stream_name, index)], text)
                removed = {i for a, b in stream_cuts for i in range(a, b + 1)}
                ops = [instr for i, instr in enumerate(ops) if i not in removed]
                data = pikepdf.unparse_content_stream(ops)
                if stream_name == "page":
                    page.contents_coalesce()
                    page.obj.Contents.write(data)
                else:
                    owner.write(data)

        for key, value in metadata.items():
            if key == "xmp":
                if "/Metadata" in pdf.Root:
                    pdf.Root.Metadata.write(value.encode("utf-8"))
            else:
                pdf.docinfo[pikepdf.Name(key)] = value
        pdf.save(dst)
