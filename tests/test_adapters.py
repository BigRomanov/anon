from __future__ import annotations

import zipfile
from pathlib import Path

import pikepdf

from anon.adapters import csv as csv_adapter
from anon.adapters import pdf as pdf_adapter
from anon.adapters import xlsx as xlsx_adapter
from anon.adapters.pdf_fonts import PdfFont, parse_tounicode

# -- CSV -----------------------------------------------------------------------------------------


def test_csv_round_trip_is_byte_exact_except_replacements(tmp_path: Path) -> None:
    raw = '﻿Name;Note\r\n"Smith, John";"said ""hi"""\r\nJane Doe;plain\r\n'.encode()
    src, dst = tmp_path / "in.csv", tmp_path / "out.csv"
    src.write_bytes(raw)
    ir = csv_adapter.extract(src, "d")
    spans = {s.id: s for s in ir.spans}
    assert spans["r1c0"].text == "Smith, John"
    assert spans["r1c1"].text == 'said "hi"'
    assert spans["r1c0"].column_header == "Name"
    csv_adapter.rewrite(src, dst, {"r1c0": (spans["r1c0"].loc, "Carter, Dan"),
                                   "r2c0": (spans["r2c0"].loc, "Ann Lee")})
    assert dst.read_bytes() == '﻿Name;Note\r\n"Carter, Dan";"said ""hi"""\r\nAnn Lee;plain\r\n'.encode()


def test_csv_quotes_new_value_when_needed(tmp_path: Path) -> None:
    src, dst = tmp_path / "in.csv", tmp_path / "out.csv"
    src.write_bytes(b"a,b\nx,y\n")
    ir = csv_adapter.extract(src, "d")
    span = next(s for s in ir.spans if s.id == "r1c0")
    csv_adapter.rewrite(src, dst, {span.id: (span.loc, "1,2")})
    assert dst.read_bytes() == b'a,b\n"1,2",y\n'


# -- XLSX ----------------------------------------------------------------------------------------


def _xlsx_with_rich_text(path: Path) -> None:
    from openpyxl import Workbook
    from openpyxl.cell.rich_text import CellRichText, TextBlock
    from openpyxl.cell.text import InlineFont

    wb = Workbook()
    ws = wb.active
    ws["A1"] = "Investor"
    ws["A2"] = CellRichText([TextBlock(InlineFont(b=True), "Megan "), "Smith"])
    wb.save(path)


def test_xlsx_rich_text_runs_keep_formatting(tmp_path: Path) -> None:
    src, dst = tmp_path / "in.xlsx", tmp_path / "out.xlsx"
    _xlsx_with_rich_text(src)
    ir = xlsx_adapter.extract(src, "d")
    span = next(s for s in ir.spans if s.text == "Megan Smith")
    assert span.column_header == "Investor"
    xlsx_adapter.rewrite(src, dst, {span.id: (span.loc, "Laura Carter")})
    out = xlsx_adapter.extract(dst, "d")
    assert any(s.text == "Laura Carter" for s in out.spans)
    with zipfile.ZipFile(src) as a, zipfile.ZipFile(dst) as b:
        assert a.namelist() == b.namelist()
        unchanged = [n for n in a.namelist() if n != span.loc.part]
        assert all(a.read(n) == b.read(n) for n in unchanged)
        assert b"<b" in b.read(span.loc.part)   # the bold run survived


def test_xlsx_sheet_rename_updates_formulas(tmp_path: Path) -> None:
    from openpyxl import Workbook

    src, dst = tmp_path / "in.xlsx", tmp_path / "out.xlsx"
    wb = Workbook()
    wb.active.title = "Smith"
    other = wb.create_sheet("Summary")
    other["A1"] = "=Smith!B2*2"
    wb.save(src)
    ir = xlsx_adapter.extract(src, "d")
    span = next(s for s in ir.spans if s.loc.selector == "sheet_name" and s.text == "Smith")
    xlsx_adapter.rewrite(src, dst, {span.id: (span.loc, "Carter")})
    with zipfile.ZipFile(dst) as zf:
        assert b'name="Carter"' in zf.read("xl/workbook.xml")
        assert b"Carter!B2" in zf.read("xl/worksheets/sheet2.xml")
        assert b"Smith" not in zf.read("xl/worksheets/sheet2.xml")


# -- PDF fonts -----------------------------------------------------------------------------------

CMAP_2BYTE = b"""
begincodespacerange <0000> <FFFF> endcodespacerange
2 beginbfchar
<0003> <0020>
<0010> <0041>
endbfchar
1 beginbfrange
<0020> <0039> <0061>
endbfrange
1 beginbfrange
<0040> <0041> [<0053> <004D>]
endbfrange
"""


def test_parse_tounicode_two_byte() -> None:
    mapping, width = parse_tounicode(CMAP_2BYTE)
    assert width == 2
    assert mapping[b"\x00\x03"] == " "
    assert mapping[b"\x00\x10"] == "A"
    assert mapping[b"\x00\x21"] == "b"
    assert mapping[b"\x00\x40"] == "S"
    font = PdfFont("/F1", "XYZ+Test", width, mapping)
    raw = font.encode("Sam ab")
    assert font.decode(raw) == "Sam ab"
    assert not font.can_encode("Sam!")


def _type0_pdf(path: Path) -> None:
    pdf = pikepdf.new()
    tounicode = pdf.make_stream(CMAP_2BYTE)
    descendant = pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.CIDFontType2,
                                    BaseFont=pikepdf.Name("/ABCDEF+Test"), DW=500,
                                    CIDSystemInfo=pikepdf.Dictionary(Registry="Adobe", Ordering="Identity",
                                                                     Supplement=0))
    font = pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type0,
                              BaseFont=pikepdf.Name("/ABCDEF+Test"), Encoding=pikepdf.Name("/Identity-H"),
                              DescendantFonts=[descendant], ToUnicode=tounicode)
    enc = PdfFont("/F1", "t", 2, parse_tounicode(CMAP_2BYTE)[0])
    stream = (b"BT /F1 12 Tf 72 700 Td [<" + enc.encode("Sam").hex().encode() + b"> -120 <"
              + enc.encode(" ab").hex().encode() + b">] TJ ET")
    page = pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792],
                              Resources=pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font)),
                              Contents=pdf.make_stream(stream))
    pdf.pages.append(pikepdf.Page(page))
    pdf.save(path)


def test_type0_tj_extract_and_rewrite(tmp_path: Path) -> None:
    src, dst = tmp_path / "in.pdf", tmp_path / "out.pdf"
    _type0_pdf(src)
    ir = pdf_adapter.extract(src, "d")
    [span] = [s for s in ir.spans if s.source == "text"]
    assert span.text == "Sam ab"
    pdf_adapter.rewrite(src, dst, {span.id: (span.loc, [(0, 3, "Ama"), (4, 6, "ba")])}, [], {})
    out = "".join(s.text for s in pdf_adapter.extract(dst, "d").spans if s.source == "text")
    assert out == "Ama ba"
    with pikepdf.open(dst) as pdf:
        tjs = [i for i in pikepdf.parse_content_stream(pdf.pages[0]) if str(i.operator) == "TJ"]
    numbers = [float(x) for tj in tjs for x in tj.operands[0] if not isinstance(x, pikepdf.String)]
    assert -120 in numbers                          # kerning between the strings is kept


def test_pdf_metadata_replaced_and_full_rewrite(tmp_path: Path) -> None:
    src, dst = tmp_path / "in.pdf", tmp_path / "out.pdf"
    _type0_pdf(src)
    with pikepdf.open(src, allow_overwriting_input=True) as pdf:
        pdf.docinfo["/Author"] = "Megan Smith"
        pdf.save(src)
    ir = pdf_adapter.extract(src, "d")
    assert any(s.text == "Megan Smith" and s.source == "metadata" for s in ir.spans)
    pdf_adapter.rewrite(src, dst, {}, [], {"/Author": "Laura Carter"})
    assert b"Megan" not in dst.read_bytes()
