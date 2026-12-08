"""Text PDF adapter: interprets content streams to find every text-showing operator.

The interpreter tracks the graphics and text state (CTM, text matrix, font, leading, spacing), so
each span knows the exact operator that draws it and roughly where on the page it sits. It also
records vector paths and images, which the signature detector uses.
"""

from __future__ import annotations

import functools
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
    """One text-showing operator with the state it was drawn with. ``x0..y1`` is the device-space box."""

    op_index: int
    stream: str
    text: str
    font: PdfFont
    size: float
    x0: float
    y0: float
    x1: float
    y1: float
    font_name: str = ""
    char_spacing: float = 0.0
    word_spacing: float = 0.0
    hscale: float = 1.0
    rise: float = 0.0
    matrix: Matrix = IDENTITY            # text space -> device space at the start of the operator
    baseline: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)   # start x, y and end x, y


DESCENT, ASCENT = -0.3, 1.0              # glyph extent around the baseline, in multiples of the font size


def text_box(m: Matrix, x_from: float, x_to: float, size: float, rise: float) -> tuple[float, float, float, float]:
    """Device-space box of text between two baseline positions (text space units)."""
    corners = [apply(m, x, rise + dy * size) for x in (x_from, x_to) for dy in (DESCENT, ASCENT)]
    xs, ys = [c[0] for c in corners], [c[1] for c in corners]
    return min(xs), min(ys), max(xs), max(ys)


def is_space(code: bytes) -> bool:
    """Word spacing applies to the single-byte code 32 only."""
    return code == b" "


def glyph_advance(font: PdfFont, code: bytes, size: float, tc: float, tw: float, th: float) -> float:
    w = font.widths.get(code, font.default_width) / 1000 * size
    return (w + tc + (tw if is_space(code) else 0.0)) * th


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
    font_name: str = ""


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
    state: _TextState | None = None,
) -> None:
    """Walk one content stream. A Form XObject inherits the graphics state at its ``Do``, including the
    text state (font, Tc, Tw, Tz, TL, Ts), so ``state`` carries it in."""
    font_cache = {} if font_cache is None else font_cache
    content = out.setdefault(stream_name, StreamContent())
    ops = pikepdf.parse_content_stream(stream_owner)
    fonts = resources.get("/Font", pikepdf.Dictionary())
    xobjects = resources.get("/XObject", pikepdf.Dictionary())

    stack: list[tuple[Matrix, _TextState]] = []
    ts = _TextState(**vars(state)) if state is not None else _TextState()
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
        m = mul(tm, ctm)
        advance = 0.0
        for raw, adj in zip(raw_strings, adjustments, strict=True):
            advance -= adj / 1000 * ts.size * ts.hscale
            for code in font.codes(raw):
                advance += glyph_advance(font, code, ts.size, ts.char_spacing, ts.word_spacing, ts.hscale)
        tm = mul((1, 0, 0, 1, advance, 0), tm)
        start, end = apply(m, 0, ts.rise), apply(m, advance, ts.rise)
        text = "".join(font.decode(r) for r in raw_strings)
        box = text_box(m, 0, advance, ts.size, ts.rise)
        content.runs.append(TextRun(index, stream_name, text, font, ts.size, *box, font_name=ts.font_name,
                                    char_spacing=ts.char_spacing, word_spacing=ts.word_spacing,
                                    hscale=ts.hscale, rise=ts.rise, matrix=m,
                                    baseline=(start[0], start[1], end[0], end[1])))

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
            ts.font, ts.size, ts.font_name = font_for(str(args[0])), _num(args[1]), str(args[0])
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
                          mul(form_matrix, ctm), font_cache, ts)  # type: ignore[arg-type]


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
    same_line = abs(prev.baseline[1] - run.baseline[1]) < 0.5 * max(run.size, 1)
    if not same_line:
        return "\n"
    gap = run.baseline[0] - prev.baseline[2]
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
                                      size=run.size, glyphs=run.font.glyphs, widths=run.font.char_widths()),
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


# Width fitting limits (design 6.4): horizontal scaling within 97-103 %, character spacing within 0.3 pt.
TZ_RANGE = (0.97, 1.03)
MAX_TC = 0.3


class RewriteError(Exception):
    pass


@dataclass
class Fallback:
    """A standard font used when the embedded subset cannot draw a fake (design 7.2)."""

    base_font: str

    @property
    def resource(self) -> str:
        return "/AnonFb" + self.base_font.replace("-", "")

    def widths(self) -> list[float]:
        return _standard_widths(self.base_font)

    def encode(self, text: str) -> bytes:
        try:
            return text.encode("cp1252")
        except UnicodeEncodeError as exc:
            raise RewriteError(f"Fallback font cannot draw {text!r}") from exc

    def width(self, code: bytes) -> float:
        return self.widths()[code[0]]

    def dictionary(self, pdf: pikepdf.Pdf) -> pikepdf.Object:
        widths = self.widths()
        return pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name("/" + self.base_font),
            Encoding=pikepdf.Name.WinAnsiEncoding, FirstChar=32, LastChar=255,
            Widths=pikepdf.Array(widths[32:256]),
        ))


@functools.cache
def _standard_widths(base_font: str) -> list[float]:
    from reportlab.pdfbase.pdfmetrics import getFont  # Adobe core-font metrics (AFM), WinAnsi order

    return [float(w) for w in getFont(base_font).widths]


def fallback_metrics(base_font: str = "Helvetica") -> dict[str, float]:
    """Characters a fallback font can draw, with widths: used to choose fakes when the subset can't."""
    widths = _standard_widths(base_font)
    out = {}
    for code in range(32, 256):
        try:
            ch = bytes([code]).decode("cp1252")
        except UnicodeDecodeError:
            continue
        if ch.isprintable():
            out[ch] = widths[code]
    return out


def fallback_for(base_font: str) -> Fallback:
    name = base_font.split("+", 1)[-1].lower()
    bold = "bold" in name or "black" in name or "heavy" in name
    italic = "italic" in name or "oblique" in name
    if any(k in name for k in ("courier", "mono", "consol")):
        family = ("Courier", "Courier-Bold", "Courier-Oblique", "Courier-BoldOblique")
    elif any(k in name for k in ("times", "serif", "georgia", "garamond", "roman", "cambria", "book")) \
            and "sans" not in name:
        family = ("Times-Roman", "Times-Bold", "Times-Italic", "Times-BoldItalic")
    else:
        family = ("Helvetica", "Helvetica-Bold", "Helvetica-Oblique", "Helvetica-BoldOblique")
    return Fallback(family[bold + 2 * italic])


@dataclass
class _Glyph:
    code: bytes
    text: str
    start: int            # character offset of ``text`` inside the operator's text
    kern_before: float    # TJ adjustment right before this glyph, thousandths of text space


def _glyphs(instr: pikepdf.ContentStreamInstruction, font: PdfFont) -> tuple[list[_Glyph], float]:
    items = list(instr.operands[0]) if str(instr.operator) == "TJ" else [instr.operands[-1]]
    glyphs, pending, pos = [], 0.0, 0
    for item in items:
        if isinstance(item, pikepdf.String):
            for code in font.codes(bytes(item)):
                text = font.decode(code)
                glyphs.append(_Glyph(code, text, pos, pending))
                pending, pos = 0.0, pos + len(text)
        else:
            pending += _num(item)
    return glyphs, pending


def _op(operator: str, *operands: object) -> pikepdf.ContentStreamInstruction:
    def conv(v: object) -> object:
        return round(v, 5) if isinstance(v, float) else v
    return pikepdf.ContentStreamInstruction([conv(o) for o in operands], pikepdf.Operator(operator))


def _show(items: list[object]) -> pikepdf.ContentStreamInstruction:
    array = pikepdf.Array([pikepdf.String(i) if isinstance(i, bytes) else round(i, 4) for i in items])  # type: ignore[arg-type]
    return pikepdf.ContentStreamInstruction([array], pikepdf.Operator("TJ"))


@dataclass
class Region:
    """One replaced stretch of text: where it was, and how the fake was fitted into it."""

    page: int
    stream: str
    op_index: int
    bbox: tuple[float, float, float, float]
    width: float              # original advance, text space
    scale: float              # horizontal scaling factor applied (1.0 = none)
    char_spacing: float       # extra character spacing applied, text space
    overflow_pt: float        # how far the fake extends past the original box, device space
    fallback: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {"page": self.page, "stream": self.stream, "op": self.op_index, "bbox": list(self.bbox),
                "scale": round(self.scale, 4), "char_spacing": round(self.char_spacing, 4),
                "overflow_pt": round(self.overflow_pt, 2), "fallback": self.fallback}


def fit(target: float, natural: float, chars: int, th: float) -> tuple[float, float, float]:
    """Scaling factor, extra Tc and remaining difference (text space) to draw ``natural`` in ``target``."""
    if natural <= 0 or chars == 0:
        return 1.0, 0.0, target - natural
    factor = min(max(target / natural, TZ_RANGE[0]), TZ_RANGE[1])
    if abs(factor - 1.0) < 1e-4:
        factor = 1.0
    scaled = natural * factor
    dc = min(max((target - scaled) / (chars * th * factor), -MAX_TC), MAX_TC)
    if abs(dc) < 1e-4:
        dc = 0.0
    return factor, dc, target - (scaled + chars * dc * th * factor)


def rewrite_operator(instr: pikepdf.ContentStreamInstruction, run: TextRun,
                     edits: list[tuple[int, int, str]], page: int,
                     use_fallback: dict[str, Fallback]) -> tuple[list[pikepdf.ContentStreamInstruction], list[Region]]:
    """Replace character ranges of one show operator.

    The operator is split into segments: unchanged text is drawn with its original bytes, spacing and kerning,
    so it renders exactly as before; each replaced range is drawn with the fake, fitted to the original width
    with Tz and Tc, and followed by a kerning adjustment that puts the text position back where the original
    left it. ``use_fallback`` collects the fallback fonts this operator needs (resource -> font).
    """
    font, size, tc, tw, th = run.font, run.size, run.char_spacing, run.word_spacing, run.hscale
    glyphs, tail = _glyphs(instr, font)
    op = str(instr.operator)
    out: list[pikepdf.ContentStreamInstruction] = []
    if op == '"':
        out += [_op("Tw", instr.operands[0]), _op("Tc", instr.operands[1]), _op("T*")]
    elif op == "'":
        out.append(_op("T*"))

    def adv(g: _Glyph) -> float:
        return glyph_advance(font, g.code, size, tc, tw, th)

    def kern(k: float) -> float:
        return -k / 1000 * size * th

    # Glyph index ranges covered by each edit.
    regions: list[tuple[int, int, str]] = []
    for a, b, value in sorted(edits):
        idx = [i for i, g in enumerate(glyphs) if g.start < b and a < g.start + max(len(g.text), 1)]
        if not idx:
            continue
        i, j = idx[0], idx[-1]
        new = glyphs[i].text[:max(0, a - glyphs[i].start)] + value + glyphs[j].text[max(0, b - glyphs[j].start):]
        if regions and i <= regions[-1][1]:
            raise RewriteError("Overlapping edits in one operator")
        regions.append((i, j, new))

    reports: list[Region] = []
    cur: list[object] = []
    pos = 0.0          # text-space x of the current point, relative to the operator start

    def flush() -> None:
        if cur:  # adjustments alone are kept too: they move the text position
            out.append(_show(cur))
        cur.clear()

    def add_glyph(g: _Glyph, with_kern: bool = True) -> None:
        nonlocal pos
        if with_kern and g.kern_before:
            cur.append(g.kern_before)
            pos += kern(g.kern_before)
        if cur and isinstance(cur[-1], bytes):
            cur[-1] = cur[-1] + g.code
        else:
            cur.append(g.code)
        pos += adv(g)

    k = 0
    for i, j, new in regions:
        while k < i:
            add_glyph(glyphs[k])
            k += 1
        if glyphs[i].kern_before:
            cur.append(glyphs[i].kern_before)
            pos += kern(glyphs[i].kern_before)
        flush()
        target = sum(adv(glyphs[n]) for n in range(i, j + 1)) + sum(kern(glyphs[n].kern_before)
                                                                    for n in range(i + 1, j + 1))
        if font.can_encode(new):
            codes, fb = font.codes(font.encode(new)), None
            natural = sum(glyph_advance(font, c, size, tc, tw, th) for c in codes)
        else:
            fb = fallback_for(font.base_font)
            raw = fb.encode(new)
            codes = [raw[n:n + 1] for n in range(len(raw))]
            natural = sum((fb.width(c) / 1000 * size + tc + (tw if is_space(c) else 0)) * th for c in codes)
            use_fallback[fb.resource] = fb
        factor, dc, rest = fit(target, natural, len(codes), th)
        if factor != 1.0:
            out.append(_op("Tz", th * factor * 100))
        if dc:
            out.append(_op("Tc", tc + dc))
        if fb is not None:
            out.append(_op("Tf", pikepdf.Name(fb.resource), size))
        compensation = -rest / (size * th * factor) * 1000 if size else 0.0
        out.append(_show([b"".join(codes)] + ([compensation] if abs(compensation) > 1e-6 else [])))
        if fb is not None:
            out.append(_op("Tf", pikepdf.Name(run.font_name), size))
        if dc:
            out.append(_op("Tc", tc))
        if factor != 1.0:
            out.append(_op("Tz", th * 100))
        device_per_unit = abs(complex(run.matrix[0], run.matrix[1])) or 1.0
        reports.append(Region(page, run.stream, run.op_index, text_box(run.matrix, pos, pos + target, size, run.rise),
                              target, factor, dc, max(0.0, -rest) * device_per_unit, fb.base_font if fb else None))
        pos += target
        k = j + 1
    while k < len(glyphs):
        add_glyph(glyphs[k])
        k += 1
    if tail:
        cur.append(tail)
    flush()
    return out, reports


def _font_resources(owner: pikepdf.Object, page: pikepdf.Page, is_page: bool) -> pikepdf.Dictionary:
    if is_page:
        if "/Resources" not in page.obj:
            page.obj.Resources = page.resources  # materialize inherited resources on the page
        resources = page.obj.Resources
    else:
        if "/Resources" not in owner:
            owner.Resources = pikepdf.Dictionary()
        resources = owner.Resources
    if "/Font" not in resources:
        resources.Font = pikepdf.Dictionary()
    return resources.Font


def rewrite(
    src: Path,
    dst: Path,
    span_edits: dict[str, tuple[PdfLoc, list[tuple[int, int, str]]]],
    removals: list[tuple[int, str, int, int]],
    metadata: dict[str, str],
) -> list[Region]:
    """Write ``src`` to ``dst`` with the given character ranges of show operators replaced, signature ops
    removed and metadata values replaced. Returns the replaced regions with their fitting.

    Saved as a full rewrite with a deterministic /ID, so earlier incremental revisions are dropped and the
    same input and map always give the same bytes.
    """
    regions: list[Region] = []
    with pikepdf.open(src) as pdf:
        contents = page_contents(pdf)
        fallback_objs: dict[str, pikepdf.Object] = {}
        for page_no, page in enumerate(pdf.pages):
            edits = {(loc.stream, loc.op_index): e for loc, e in span_edits.values() if loc.page == page_no}
            cuts = [(s, a, b) for p, s, a, b in removals if p == page_no]
            if not edits and not cuts:
                continue
            runs = {(name, run.op_index): run for name, c in contents[page_no].items() for run in c.runs}
            for stream_name, owner in _owners(page).items():
                stream_edits = {i: e for (s, i), e in edits.items() if s == stream_name}
                stream_cuts = [(a, b) for s, a, b in cuts if s == stream_name]
                if not stream_edits and not stream_cuts:
                    continue
                ops = list(pikepdf.parse_content_stream(owner))
                removed = {i for a, b in stream_cuts for i in range(a, b + 1)}
                new_ops: list[pikepdf.ContentStreamInstruction] = []
                needed: dict[str, Fallback] = {}
                for index, instr in enumerate(ops):
                    if index in removed:
                        continue
                    if index in stream_edits:
                        replaced, found = rewrite_operator(instr, runs[(stream_name, index)], stream_edits[index],
                                                           page_no, needed)
                        new_ops += replaced
                        regions += found
                    else:
                        new_ops.append(instr)
                if needed:
                    font_dict = _font_resources(owner, page, stream_name == "page")
                    for resource, fb in needed.items():
                        if resource not in fallback_objs:
                            fallback_objs[resource] = fb.dictionary(pdf)
                        font_dict[resource] = fallback_objs[resource]
                data = pikepdf.unparse_content_stream(new_ops)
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
        pdf.save(dst, deterministic_id=True)
    return regions
