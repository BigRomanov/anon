"""Hand-built PDFs that exercise the layout cases reportlab never emits.

The page content is written by hand, with an embedded Bitstream Vera subset borrowed from a reportlab
page that draws the alphabet (so the subset has every letter):

- a TJ array with kerning inside the private name and more text after it in the same operator
- preset character spacing, word spacing and horizontal scaling, with the ' and " operators
- a scaled text matrix with a second Tj continuing on the same line
- text inside a Form XObject, which inherits the character and word spacing set before it (pdfium does
  not carry horizontal scaling into forms, unlike the spec, so the fixture resets Tz first)
- text drawn through a rotated CTM, and a page with /Rotate 90
"""

from __future__ import annotations

from pathlib import Path

import pikepdf
from reportlab.lib.pagesizes import LETTER
from reportlab.pdfgen.canvas import Canvas

from anon.adapters.pdf_fonts import load_font
from fixtures import synth  # noqa: F401  (registers the Vera fonts)

NAME = "Harriet Quill"
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ abcdefghijklmnopqrstuvwxyz 0123456789 .,:;-'@()"


def _base(path: Path, pages: int, text: str = ALPHABET) -> None:
    canvas = Canvas(str(path), pagesize=LETTER)
    for _ in range(pages):
        canvas.setFont("Vera", 10)
        canvas.drawString(72, 40, text)
        canvas.showPage()
    canvas.save()


def _string(font, text: str) -> str:
    return "<" + font.encode(text).hex() + ">"


def build_fidelity(path: Path) -> None:
    _base(path, 2)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        page = pdf.pages[0]
        resource = next(k for k, v in page.Resources.Font.items() if "Vera" in str(v.BaseFont))
        font = load_font(resource, page.Resources.Font[resource])

        def s(text: str) -> str:
            return _string(font, text)

        form = pdf.make_stream(
            f"BT {resource} 10 Tf 0 0 Td {s('Beneficiary ' + NAME)} Tj {s(' (form)')} Tj ET".encode(),
            Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form, BBox=[0, 0, 300, 20],
            Resources=pikepdf.Dictionary(Font=page.Resources.Font),
        )
        page.Resources.XObject = pikepdf.Dictionary(Fx1=form)
        content = "\n".join([
            f"BT {resource} 11 Tf 72 720 Td [{s('Investor: ')} -40 {s('Harr')} 30 {s('iet Quill')} "
            f"{s(', account on file since 2019.')}] TJ ET",
            f"BT {resource} 10 Tf 0.4 Tc 1.5 Tw 95 Tz 14 TL 72 690 Td {s('Line one stays')} Tj "
            f"{s(NAME + ' signed below')} ' 2 0.2 {s('Contact ' + NAME + ' today')} \" 100 Tz ET",
            f"BT 2 0 0 2 72 600 Tm {resource} 6 Tf {s(NAME)} Tj {s(' - scaled text')} Tj ET",
            "q 1 0 0 1 72 540 cm /Fx1 Do Q",
            f"q 0 1 -1 0 520 300 cm BT {resource} 10 Tf 0 0 Td {s(NAME + ' rotated')} Tj ET Q",
            f"BT {resource} 10 Tf 72 40 Td {s(ALPHABET)} Tj ET",
        ])
        page.Contents = pdf.make_stream(content.encode())

        second = pdf.pages[1]
        second.Rotate = 90
        second.Contents = pdf.make_stream(
            f"BT {resource} 12 Tf 72 400 Td {s('Page two for ' + NAME + ', with more text')} Tj ET\n"
            f"BT {resource} 10 Tf 72 40 Td {s(ALPHABET)} Tj ET".encode())
        pdf.save(path)


def build_tiny_subset(path: Path, text: str = "Ulf Qvist") -> None:
    """A PDF whose embedded font program holds only the glyphs of ``text``, while its ToUnicode map still
    promises all of ASCII (as many producers do). No fake name can be drawn with it."""
    import io

    from fontTools.ttLib import TTFont
    from fontTools.ttLib.tables._g_l_y_f import Glyph

    canvas = Canvas(str(path), pagesize=LETTER)
    canvas.setFont("Vera", 12)
    canvas.drawString(72, 700, text)
    canvas.save()
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        font = next(v for v in pdf.pages[0].Resources.Font.values() if "Vera" in str(v.BaseFont))
        program = font.FontDescriptor.FontFile2
        tt = TTFont(io.BytesIO(program.read_bytes()))
        cmap = tt["cmap"].tables[0].cmap
        used = {cmap[ord(c)] for c in text if ord(c) in cmap} | {".notdef"}
        for name in tt.getGlyphOrder():
            if name not in used:
                tt["glyf"][name] = Glyph()      # empty outline: the code maps, but nothing is drawn
        out = io.BytesIO()
        tt.save(out)
        program.write(out.getvalue())
        program.Length1 = len(out.getvalue())
        pdf.save(path)
