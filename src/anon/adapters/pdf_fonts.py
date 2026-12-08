"""PDF font decoding and encoding through the font's ToUnicode CMap.

Rewriting text in place requires the reverse direction too: encoding a fake string with the font's
own codes. Only characters the font already maps can be encoded, which is why fakes are chosen from
the font's glyph set.

A ToUnicode map can promise more than a subset font holds (reportlab maps all of ASCII and embeds only
the glyphs it used), so the embedded TrueType or CFF program is read with fontTools and codes whose glyph
is missing or empty are not offered for encoding.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field

import pikepdf

_HEX = re.compile(rb"<([0-9A-Fa-f]+)>")


def _hex_to_str(h: bytes) -> str:
    raw = bytes.fromhex(h.decode())
    return raw.decode("utf-16-be", errors="replace") if len(raw) % 2 == 0 else raw.decode("latin-1")


def parse_tounicode(data: bytes) -> tuple[dict[bytes, str], int]:
    """Return code -> unicode and the code byte width (1 or 2)."""
    mapping: dict[bytes, str] = {}
    width = 1
    space = re.search(rb"begincodespacerange\s*<([0-9A-Fa-f]+)>", data)
    if space:
        width = len(space.group(1)) // 2

    for block in re.findall(rb"beginbfchar(.*?)endbfchar", data, re.DOTALL):
        pairs = _HEX.findall(block)
        for src, dst in zip(pairs[::2], pairs[1::2], strict=False):
            mapping[bytes.fromhex(src.decode())] = _hex_to_str(dst)

    for block in re.findall(rb"beginbfrange(.*?)endbfrange", data, re.DOTALL):
        for line in re.finditer(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(\[[^\]]*\]|<[0-9A-Fa-f]+>)", block):
            lo, hi, dst = line.groups()
            lo_i, hi_i = int(lo, 16), int(hi, 16)
            n = len(lo) // 2
            if dst.startswith(b"["):
                for i, d in enumerate(_HEX.findall(dst)):
                    mapping[(lo_i + i).to_bytes(n, "big")] = _hex_to_str(d)
            else:
                base = bytes.fromhex(dst[1:-1].decode())
                base_i = int.from_bytes(base, "big")
                for i in range(hi_i - lo_i + 1):
                    value = (base_i + i).to_bytes(len(base), "big")
                    mapping[(lo_i + i).to_bytes(n, "big")] = _hex_to_str(value.hex().encode())
    return mapping, width


@dataclass
class PdfFont:
    resource: str
    base_font: str
    code_width: int
    to_unicode: dict[bytes, str]
    widths: dict[bytes, float] = field(default_factory=dict)
    default_width: float = 500.0
    drawable: frozenset[bytes] | None = None     # codes with a real glyph; None when the program is unreadable
    from_unicode: dict[str, bytes] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for code, text in sorted(self.to_unicode.items()):
            if self.drawable is not None and code not in self.drawable and not text.isspace():
                continue
            if text and text != "\x00" and len(text) == 1 and text not in self.from_unicode:
                self.from_unicode[text] = code

    @property
    def glyphs(self) -> frozenset[str]:
        return frozenset(self.from_unicode)

    def char_widths(self) -> dict[str, float]:
        """Advance width (1/1000 em) of every character the font can encode."""
        return {ch: self.widths.get(code, self.default_width) for ch, code in self.from_unicode.items()}

    def text_width(self, text: str) -> float:
        return sum(self.widths.get(self.from_unicode[ch], self.default_width) for ch in text)

    def codes(self, raw: bytes) -> list[bytes]:
        w = self.code_width
        return [raw[i:i + w] for i in range(0, len(raw) - w + 1, w)]

    def decode(self, raw: bytes) -> str:
        return "".join(self.to_unicode.get(c, c.decode("latin-1")) for c in self.codes(raw))

    def can_encode(self, text: str) -> bool:
        return all(ch in self.from_unicode for ch in text)

    def encode(self, text: str) -> bytes:
        missing = sorted({ch for ch in text if ch not in self.from_unicode})
        if missing:
            raise KeyError(f"Font {self.base_font} cannot encode {missing!r}")
        return b"".join(self.from_unicode[ch] for ch in text)

    def width(self, raw: bytes) -> float:
        """Advance width in glyph space units (1/1000 em)."""
        return sum(self.widths.get(c, self.default_width) for c in self.codes(raw))


_STANDARD_ENCODING_FONTS = ("/WinAnsiEncoding", "/MacRomanEncoding", "/StandardEncoding")
STANDARD_14 = {
    "Helvetica", "Helvetica-Bold", "Helvetica-Oblique", "Helvetica-BoldOblique", "Times-Roman", "Times-Bold",
    "Times-Italic", "Times-BoldItalic", "Courier", "Courier-Bold", "Courier-Oblique", "Courier-BoldOblique",
    "Symbol", "ZapfDingbats",
}
_ALIASES = {"Arial": "Helvetica", "Arial,Bold": "Helvetica-Bold", "Arial,Italic": "Helvetica-Oblique",
            "Arial,BoldItalic": "Helvetica-BoldOblique", "TimesNewRoman": "Times-Roman",
            "TimesNewRoman,Bold": "Times-Bold", "CourierNew": "Courier"}


def _glyph_has_outline(tt, name: str) -> bool:
    if "glyf" in tt:
        glyph = tt["glyf"][name]
        return glyph.numberOfContours != 0
    if "CFF " in tt:
        from fontTools.pens.boundsPen import BoundsPen

        glyphs = tt.getGlyphSet()
        pen = BoundsPen(glyphs)
        glyphs[name].draw(pen)
        return pen.bounds is not None
    return True


def _drawable_codes(font: pikepdf.Dictionary, codes: list[bytes]) -> frozenset[bytes] | None:
    """Codes whose glyph exists and has an outline in the embedded font program (None if unknown)."""
    try:
        from fontTools.ttLib import TTFont
    except ImportError:  # pragma: no cover
        return None
    try:
        type0 = font.get("/Subtype") == "/Type0"
        target = font.DescendantFonts[0] if type0 else font
        descriptor = target.get("/FontDescriptor")
        if descriptor is None:
            return None
        program = descriptor.get("/FontFile2") or descriptor.get("/FontFile3")
        if program is None:
            return None
        data = program.read_bytes()
        if descriptor.get("/FontFile3") is not None and program.get("/Subtype") in ("/Type1C", "/CIDFontType0C"):
            return _drawable_cff(data, codes, type0)
        tt = TTFont(io.BytesIO(data), lazy=True)
        order = tt.getGlyphOrder()
        if type0:
            gid_map = target.get("/CIDToGIDMap")
            table = gid_map.read_bytes() if isinstance(gid_map, pikepdf.Stream) else None

            def gid(code: bytes) -> int:
                cid = int.from_bytes(code, "big")
                return int.from_bytes(table[2 * cid:2 * cid + 2], "big") if table else cid
        else:
            cmaps = {(t.platformID, t.platEncID): t.cmap for t in tt["cmap"].tables} if "cmap" in tt else {}
            reverse = {n: i for i, n in enumerate(order)}

            def gid(code: bytes) -> int:
                c = code[0]
                for key, offset in (((3, 0), 0xF000), ((3, 0), 0), ((1, 0), 0)):
                    name = cmaps.get(key, {}).get(c + offset)
                    if name is not None:
                        return reverse.get(name, 0)
                return c if not cmaps else 0
        out = set()
        for code in codes:
            g = gid(code)
            if 0 < g < len(order) and _glyph_has_outline(tt, order[g]):
                out.add(code)
        return frozenset(out)
    except Exception:  # noqa: BLE001  unreadable or unusual programs: fall back to trusting ToUnicode
        return None


def _drawable_cff(data: bytes, codes: list[bytes], cid_keyed: bool) -> frozenset[bytes] | None:
    from fontTools.cffLib import CFFFontSet

    cff = CFFFontSet()
    cff.decompile(io.BytesIO(data), None)
    top = cff[cff.fontNames[0]]
    charset = top.charset
    if not cid_keyed:
        return None   # simple CFF fonts are addressed through their encoding; trust ToUnicode
    out = set()
    for code in codes:
        cid = int.from_bytes(code, "big")
        name = f"cid{cid:05d}"
        if name in charset or (cid < len(charset) and cid > 0):
            out.add(code)
    return frozenset(out)


def _standard_widths(base_font: str) -> dict[bytes, float]:
    """Adobe core-font metrics for a standard font that comes without a /Widths array."""
    name = _ALIASES.get(base_font, base_font)
    if name not in STANDARD_14:
        return {}
    from reportlab.pdfbase.pdfmetrics import getFont

    return {bytes([code]): float(w) for code, w in enumerate(getFont(name).widths)}


def load_font(resource: str, font: pikepdf.Dictionary) -> PdfFont:
    base_font = str(font.get("/BaseFont", "?")).lstrip("/")
    if "/ToUnicode" in font:
        mapping, width = parse_tounicode(font.ToUnicode.read_bytes())
    else:
        # Simple font with a standard encoding and no ToUnicode: treat codes as Latin-1.
        mapping, width = {bytes([i]): chr(i) for i in range(32, 256)}, 1

    widths: dict[bytes, float] = {}
    default = 500.0
    if font.get("/Subtype") == "/Type0":
        descendant = font.DescendantFonts[0]
        default = float(descendant.get("/DW", 1000))
        w = list(descendant.get("/W", []))
        i = 0
        while i < len(w):
            first = int(w[i])
            if isinstance(w[i + 1], pikepdf.Array):
                for j, value in enumerate(w[i + 1]):
                    widths[(first + j).to_bytes(2, "big")] = float(value)
                i += 2
            else:
                last, value = int(w[i + 1]), float(w[i + 2])
                for code in range(first, last + 1):
                    widths[code.to_bytes(2, "big")] = value
                i += 3
        width = 2
    elif "/Widths" in font:
        first = int(font.get("/FirstChar", 0))
        for j, value in enumerate(font.Widths):
            widths[bytes([first + j])] = float(value)
    else:
        widths = _standard_widths(base_font.split("+", 1)[-1])
    drawable = _drawable_codes(font, list(mapping)) if "+" in base_font else None   # subset fonts only
    return PdfFont(resource, base_font, width, mapping, widths, default, drawable)
