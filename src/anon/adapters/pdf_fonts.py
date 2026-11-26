"""PDF font decoding and encoding through the font's ToUnicode CMap.

Rewriting text in place requires the reverse direction too: encoding a fake string with the font's
own codes. Only characters the font already maps can be encoded, which is why fakes are chosen from
the font's glyph set.
"""

from __future__ import annotations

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
    from_unicode: dict[str, bytes] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for code, text in sorted(self.to_unicode.items()):
            if text and text != "\x00" and len(text) == 1 and text not in self.from_unicode:
                self.from_unicode[text] = code

    @property
    def glyphs(self) -> frozenset[str]:
        return frozenset(self.from_unicode)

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
    return PdfFont(resource, base_font, width, mapping, widths, default)
