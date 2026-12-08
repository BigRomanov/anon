"""Verification gates. A file reaches output/ only if every gate passes.

Gate 1, the leak scan, searches every readable layer of the output for every private alias in the
client vault. It has no override: it is what protects against AI-tool exposure.
"""

from __future__ import annotations

import re
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pikepdf

from anon.adapters import csv as csv_adapter
from anon.adapters import pdf as pdf_adapter
from anon.adapters import xlsx as xlsx_adapter
from anon.detect import ID_TYPES, regex
from anon.ir import DocumentIR
from anon.resolve import normalize

MIN_TOKEN_LEN = 3


@dataclass
class GateResult:
    name: str
    passed: bool
    problems: list[str] = field(default_factory=list)
    details: dict[str, object] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {"passed": self.passed, "problems": self.problems, **self.details}


def extract(path: Path, format: str, doc_id: str = "check") -> DocumentIR:
    return {"pdf": pdf_adapter.extract, "xlsx": xlsx_adapter.extract, "csv": csv_adapter.extract}[format](path, doc_id)


def readable_layers(path: Path, format: str) -> str:
    """Everything an AI tool could read from the file, as one string."""
    parts = [path.name]
    parts += [s.text for s in extract(path, format).spans]
    if format == "pdf":
        with pikepdf.open(path) as pdf:
            for obj in pdf.objects:
                if isinstance(obj, pikepdf.Stream):
                    try:
                        parts.append(obj.read_bytes().decode("latin-1"))
                    except pikepdf.PdfError:
                        continue
                elif isinstance(obj, pikepdf.Dictionary):
                    parts += [str(v) for v in obj.values() if isinstance(v, pikepdf.String)]
    elif format == "xlsx":
        with zipfile.ZipFile(path) as zf:
            parts += [zf.read(n).decode("utf-8", "replace") for n in zf.namelist()]
    else:
        parts.append(path.read_bytes().decode("utf-8", "replace"))
    return "\n".join(parts)


def _digit_runs(text: str) -> set[str]:
    return {re.sub(r"[^A-Za-z0-9]", "", m.group()).upper()
            for m in re.finditer(r"[A-Za-z0-9](?:[A-Za-z0-9 .\-/]*[A-Za-z0-9])?", text)}


def _without(text: str, keep: list[str]) -> str:
    for value in sorted(keep, key=len, reverse=True):
        if value:
            text = re.sub(re.escape(value), " ", text, flags=re.IGNORECASE)
    return text


def leak_scan(path: Path, format: str, aliases: list[tuple[str, str, str, str]], public: list[str]) -> GateResult:
    text = _without(readable_layers(path, format), public)
    lowered = text.lower()
    compact = {re.sub(r"[^A-Z0-9]", "", run) for run in _digit_runs(text)}
    problems = []
    for eid, etype, surface, norm in aliases:
        if etype in ID_TYPES and sum(c.isdigit() for c in norm) >= 6:
            if norm in compact or any(norm in run for run in compact):
                problems.append(f"{etype} of {eid} still present")
        elif len(surface) >= MIN_TOKEN_LEN and re.search(rf"(?<!\w){re.escape(surface.lower())}(?!\w)", lowered):
            problems.append(f"{etype} of {eid} still present")
    return GateResult("leak_scan", not problems, sorted(set(problems)))


def redetect(path: Path, format: str, rendered: set[str], tokens: list[str], public: list[str],
             kept_types: set[str], allowed: Callable[[str], list[str]] | None = None) -> GateResult:
    """Gate 2: nothing private-looking remains that is not one of our fakes; no lone original name token.

    ``allowed`` returns the phrases of a text that reviewer ``allow`` rules exempt from this gate.
    """
    ir = extract(path, format)
    rendered_norm = {re.sub(r"[^A-Za-z0-9]", "", r).upper() for r in rendered}
    problems = []
    for block in ir.blocks:
        text, _ = ir.block_text(block)
        if allowed is not None:
            text = _without(text, allowed(text))
        for det in regex.detect(block.id, text):
            if det.type in kept_types:
                continue
            norm = normalize(det.type, det.text)
            if det.text not in rendered and re.sub(r"[^A-Za-z0-9]", "", norm).upper() not in rendered_norm:
                problems.append(f"unexplained {det.type} in {block.label}")
    text = "\n".join(s.text for s in ir.spans)
    text = _without(text, public + sorted(rendered) + (allowed(text) if allowed is not None else []))
    for token in tokens:
        if len(token) >= MIN_TOKEN_LEN and re.search(rf"(?<![\w]){re.escape(token)}(?![\w])", text, re.IGNORECASE):
            problems.append("original name token still present")
    return GateResult("redetection", not problems, sorted(set(problems)))


def structural_diff(original: DocumentIR, output: DocumentIR, expected: dict[int, str]) -> GateResult:
    """Gate 4: same structure; every span equals the original or its planned replacement.

    PDF rewriting may split a show operator into several (unchanged text, fitted fake), so PDFs are
    compared per page on the text with layout whitespace removed, which is what a reader extracts.
    """
    problems = []
    if [b.label for b in original.blocks] != [b.label for b in output.blocks]:
        problems.append("block structure changed")
    if original.format == "pdf":
        planned = [expected.get(i, s.text) for i, s in enumerate(original.spans)]
        by_id = {s.id: planned[i] for i, s in enumerate(original.spans)}
        out_ids = {s.id: s.text for s in output.spans}
        for block, out_block in zip(original.blocks, output.blocks, strict=False):
            if block.id == "metadata":
                for sid in block.span_ids:
                    if sid != "meta-xmp" and out_ids.get(sid) != by_id[sid]:
                        problems.append(f"metadata {sid.removeprefix('meta/')} differs from plan")
                continue
            want = re.sub(r"\s+", "", "".join(by_id[sid] for sid in block.span_ids))
            got = re.sub(r"\s+", "", "".join(out_ids[sid] for sid in out_block.span_ids))
            if want != got:
                problems.append(f"{block.label}: text differs from plan")
        return GateResult("structural_diff", not problems, problems[:20])
    if len(original.spans) != len(output.spans):
        problems.append(f"span count changed: {len(original.spans)} -> {len(output.spans)}")
    else:
        for i, (a, b) in enumerate(zip(original.spans, output.spans, strict=True)):
            if b.text != expected.get(i, a.text):
                problems.append(f"span {i} differs from plan")
    return GateResult("structural_diff", not problems, problems[:20])


VISUAL_DPI = 150
PIXEL_THRESHOLD = 96       # per-channel difference that counts as changed; anti-aliasing phase noise stays below ~70
PIXEL_TOLERANCE = 3        # changed pixels allowed per page outside the allowed boxes (anti-aliasing noise)
BOX_PAD_PT = 1.0           # replaced text may extend this far past its original box


def changed_pixels(a, b, threshold: int = PIXEL_THRESHOLD, shift: int = 1):
    """Pixels that differ between two renders, ignoring sub-pixel placement noise.

    A pixel counts as changed only if no pixel of the other image within ``shift`` pixels matches it, in
    both directions. Glyphs a renderer snapped differently by a fraction of a pixel are not changes; new
    or missing ink, and anything that moved by more than one pixel (0.5 pt at 150 dpi), still is.
    """
    import numpy as np

    a16, b16 = a.astype(np.int16), b.astype(np.int16)

    def unmatched(x, y):
        best = np.full(x.shape[:2], 255, dtype=np.int16)
        padded = np.pad(y, ((shift, shift), (shift, shift), (0, 0)), mode="edge")
        h, w = x.shape[:2]
        for dy in range(2 * shift + 1):
            for dx in range(2 * shift + 1):
                window = padded[dy:dy + h, dx:dx + w]
                best = np.minimum(best, np.abs(x - window).max(axis=2))
        return best > threshold

    return unmatched(b16, a16) | unmatched(a16, b16)


def visual_diff(original: Path, output: Path, allowed: dict[int, list[tuple[float, float, float, float]]],
                dpi: float = VISUAL_DPI) -> GateResult:
    """Gate 3: pages render identically except inside the boxes of replaced text and removed signatures.

    ``allowed`` maps a page number to user-space boxes where differences are expected. A fake that does
    not fit its box, or any other unplanned change, shows up as changed pixels outside them.
    """
    import numpy as np

    from anon import render

    problems, pages, boxes = [], [], {}
    count = render.page_count(original)
    if render.page_count(output) != count:
        return GateResult("visual_diff", False, ["page count differs"])
    for page in range(count):
        a, pixmap = render.render_page(original, page, dpi)
        b, _ = render.render_page(output, page, dpi)
        if a.shape != b.shape:
            problems.append(f"page {page + 1}: size differs")
            pages.append(page)
            continue
        changed = changed_pixels(a, b)
        for box in allowed.get(page, []):
            x0, y0, x1, y1 = pixmap.rect(box, BOX_PAD_PT)
            changed[max(0, y0):max(0, y1), max(0, x0):max(0, x1)] = False
        n = int(changed.sum())
        if n > PIXEL_TOLERANCE:
            ys, xs = np.nonzero(changed)
            region = [int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1]
            problems.append(f"page {page + 1}: {n} pixels changed outside replaced text")
            pages.append(page)
            boxes[str(page)] = region
    return GateResult("visual_diff", not problems, problems, {"pages": pages, "regions": boxes, "dpi": dpi})
