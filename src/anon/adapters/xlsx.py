"""XLSX adapter and rewriter working directly on the OOXML parts.

openpyxl is never used to write: it drops charts, images and other parts it does not model. Instead
each text-bearing XML element is addressed by (part, selector, index), and only the parts that change
are re-serialized; every other zip member is copied byte for byte.
"""

from __future__ import annotations

import re
import zipfile
from collections.abc import Iterator
from pathlib import Path

from lxml import etree

from anon.ir import Block, CellLoc, DocumentIR, Span

NS = {
    "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "tc": "http://schemas.microsoft.com/office/spreadsheetml/2018/threadedcomments",
    "cp": "http://schemas.openxmlformats.org/package/2006/metadata/core-properties",
    "dc": "http://purl.org/dc/elements/1.1/",
    "ep": "http://schemas.openxmlformats.org/officeDocument/2006/extended-properties",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
}

# selector name -> (part pattern, xpath of the elements, how text is read)
SELECTORS: dict[str, tuple[str, str]] = {
    "shared_string": (r"xl/sharedStrings\.xml", "//m:si"),
    "inline_string": (r"xl/worksheets/sheet\d+\.xml", "//m:c[@t='inlineStr']/m:is"),
    "cell_value": (r"xl/worksheets/sheet\d+\.xml", "//m:c[not(@t) or @t='n' or @t='str']/m:v"),
    "header_footer": (r"xl/worksheets/sheet\d+\.xml", "//m:headerFooter/*"),
    "comment": (r"xl/comments.*\.xml", "//m:comment/m:text"),
    "threaded_comment": (r"xl/threadedComments/.*\.xml", "//tc:threadedComment/tc:text"),
    "chart_cache": (r"xl/charts/chart\d+\.xml", "//c:strCache/c:pt/c:v"),
    "chart_title": (r"xl/charts/chart\d+\.xml", "//c:title//a:t"),
    "drawing_text": (r"xl/drawings/drawing\d+\.xml", "//a:t"),
    "core_property": (r"docProps/core\.xml", "/cp:coreProperties/*"),
    "app_property": (r"docProps/app\.xml", "/ep:Properties/ep:Company|/ep:Properties/ep:Manager"),
    "pivot_item": (r"xl/pivotCache/pivotCache(Definition|Records)\d+\.xml", "//m:s"),
}
RUN_TEXT = {"shared_string", "inline_string", "comment"}   # text spread over <t> runs


def _texts(selector: str, el: etree._Element) -> list[etree._Element]:
    """Elements whose .text holds the content (several for rich text)."""
    if selector in RUN_TEXT:
        return el.findall(".//m:t", NS)
    return [el]


def element_text(selector: str, el: etree._Element) -> str:
    if selector == "pivot_item":
        return el.get("v", "")
    if selector == "threaded_comment":
        return el.text or ""
    return "".join(t.text or "" for t in _texts(selector, el))


def set_element_text(selector: str, el: etree._Element, value: str) -> None:
    """Write ``value`` back, keeping rich-text runs: the first run takes the new text."""
    if selector == "pivot_item":
        el.set("v", value)
        return
    targets = _texts(selector, el)
    if not targets:
        return
    old = [t.text or "" for t in targets]
    if len(targets) == 1:
        targets[0].text = value
    else:
        # Distribute over runs in proportion to the old run lengths.
        total, pos = sum(len(o) for o in old) or 1, 0
        for i, (t, o) in enumerate(zip(targets, old, strict=True)):
            take = len(value) - pos if i == len(targets) - 1 else round(len(o) / total * len(value))
            t.text = value[pos:pos + take]
            pos += take
    for t in targets:
        if t.text and (t.text != t.text.strip()):
            t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")


def _sheet_names(zf: zipfile.ZipFile) -> dict[str, str]:
    """Worksheet part path -> sheet name."""
    wb = etree.fromstring(zf.read("xl/workbook.xml"))
    rels = etree.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    targets = {r.get("Id"): r.get("Target") for r in rels.findall("rel:Relationship", NS)}
    out = {}
    for sheet in wb.findall("m:sheets/m:sheet", NS):
        target = targets[sheet.get(f"{{{NS['r']}}}id")].lstrip("/")
        out[target if target.startswith("xl/") else f"xl/{target}"] = sheet.get("name")
    return out


def _column(ref: str) -> str:
    return re.match(r"[A-Z]+", ref).group(0)  # type: ignore[union-attr]


def _iter_selected(zf: zipfile.ZipFile) -> Iterator[tuple[str, str, int, etree._Element, etree._Element]]:
    for part in zf.namelist():
        for selector, (pattern, xpath) in SELECTORS.items():
            if re.fullmatch(pattern, part):
                root = etree.fromstring(zf.read(part))
                for i, el in enumerate(root.xpath(xpath, namespaces=NS)):
                    yield part, selector, i, el, root


def extract(path: Path, doc_id: str) -> DocumentIR:
    spans: list[Span] = []
    with zipfile.ZipFile(path) as zf:
        sheets = _sheet_names(zf)
        shared = [element_text("shared_string", si) for si in
                  etree.fromstring(zf.read("xl/sharedStrings.xml")).findall("m:si", NS)] \
            if "xl/sharedStrings.xml" in zf.namelist() else []

        # Cell -> displayed text, and header (first row) per sheet/column, for context.
        headers: dict[tuple[str, str], str] = {}
        shared_owner: dict[int, tuple[str, str]] = {}
        for part, sheet in sheets.items():
            root = etree.fromstring(zf.read(part))
            for c in root.iterfind(".//m:sheetData/m:row/m:c", NS):
                ref, t = c.get("r"), c.get("t")
                v = c.find("m:v", NS)
                if t == "s" and v is not None:
                    shared_owner.setdefault(int(v.text), (sheet, ref))
                if re.fullmatch(r"[A-Z]+1", ref):
                    if t == "s" and v is not None:
                        text = shared[int(v.text)]
                    elif t == "inlineStr":
                        text = element_text("inline_string", c.find("m:is", NS))
                    else:
                        text = v.text if v is not None else ""
                    headers[(sheet, _column(ref))] = text

        for part, selector, i, el, _root in _iter_selected(zf):
            text = element_text(selector, el)
            if not text.strip():
                continue
            sheet = cell = None
            value_type = {"cell_value": "number", "comment": "comment", "threaded_comment": "comment",
                          "core_property": "property", "app_property": "property"}.get(selector, "string")
            if selector == "shared_string":
                sheet, cell = shared_owner.get(i, (None, None))
                if sheet is None:
                    continue
            elif selector in ("inline_string", "cell_value"):
                sheet, cell = sheets.get(part), el.getparent().get("r")
            elif selector == "comment":
                cell = el.getparent().get("ref")
            header = None
            if sheet and cell and not re.fullmatch(r"[A-Z]+1", cell):
                header = headers.get((sheet, _column(cell)))
            spans.append(Span(
                id=f"{part}#{selector}#{i}",
                text=text,
                loc=CellLoc(part=part, selector=selector, element=i, sheet=sheet, cell=cell,
                            value_type=value_type),  # type: ignore[arg-type]
                source="comment" if value_type == "comment" else "metadata" if value_type == "property" else "text",
                column_header=header,
            ))
        for part, sheet in sheets.items():
            spans.append(Span(id=f"sheetname#{sheet}", text=sheet,
                              loc=CellLoc(part="xl/workbook.xml", selector="sheet_name", element=0,
                                          sheet=sheet, value_type="sheet_name"),
                              source="metadata"))

    by_sheet: dict[str, list[str]] = {}
    other: list[str] = []
    for span in spans:
        target = by_sheet.setdefault(span.loc.sheet, []) if span.loc.sheet and span.loc.cell else other  # type: ignore[union-attr]
        target.append(span.id)
    blocks = [Block(id=f"sheet-{name}", label=f"sheet {name}", span_ids=ids) for name, ids in by_sheet.items()]
    if other:
        blocks.append(Block(id="workbook-other", label="comments, charts and properties", span_ids=other))
    return DocumentIR(doc_id=doc_id, format="xlsx", file_name=path.name, spans=spans, blocks=blocks)


def rewrite(src: Path, dst: Path, new_values: dict[str, tuple[CellLoc, str]]) -> None:
    """Copy ``src`` to ``dst``, changing only the addressed elements (span id -> (loc, value))."""
    by_part: dict[str, list[tuple[CellLoc, str]]] = {}
    sheet_renames: dict[str, str] = {}
    for loc, value in new_values.values():
        if loc.selector == "sheet_name":
            sheet_renames[loc.sheet] = value  # type: ignore[index]
        else:
            by_part.setdefault(loc.part, []).append((loc, value))

    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            edits = by_part.get(info.filename)
            if edits or (sheet_renames and info.filename.endswith(".xml")):
                root = etree.fromstring(data)
                for loc, value in edits or []:
                    xpath = SELECTORS[loc.selector][1]
                    set_element_text(loc.selector, root.xpath(xpath, namespaces=NS)[loc.element], value)
                if sheet_renames:
                    _rename_sheets(root, info.filename, sheet_renames)
                standalone = b'standalone="yes"' in data[:200]
                data = etree.tostring(root, xml_declaration=True, encoding="UTF-8",
                                      standalone=True if standalone else None)
            zout.writestr(info, data)


def _rename_sheets(root: etree._Element, part: str, renames: dict[str, str]) -> None:
    if part == "xl/workbook.xml":
        for sheet in root.findall("m:sheets/m:sheet", NS):
            if sheet.get("name") in renames:
                sheet.set("name", renames[sheet.get("name")])
    for el in root.iter():
        if el.text and "!" in el.text:
            for old, new in renames.items():
                el.text = el.text.replace(f"'{old}'!", f"'{new}'!").replace(f"{old}!", f"{new}!")
