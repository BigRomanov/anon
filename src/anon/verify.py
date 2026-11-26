"""Verification gates. A file reaches output/ only if every gate passes.

Gate 1, the leak scan, searches every readable layer of the output for every private alias in the
client vault. It has no override: it is what protects against AI-tool exposure.
"""

from __future__ import annotations

import re
from collections.abc import Callable
import zipfile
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

    def as_dict(self) -> dict[str, object]:
        return {"passed": self.passed, "problems": self.problems}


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
    """Gate 4: same structure; every span equals the original or its planned replacement."""
    problems = []
    if [b.label for b in original.blocks] != [b.label for b in output.blocks]:
        problems.append("block structure changed")
    if len(original.spans) != len(output.spans):
        problems.append(f"span count changed: {len(original.spans)} -> {len(output.spans)}")
    else:
        for i, (a, b) in enumerate(zip(original.spans, output.spans, strict=True)):
            want = expected.get(i, a.text)
            if a.loc.kind == "pdf_meta" and a.loc.key == "xmp":  # type: ignore[union-attr]
                continue
            if b.text != want:
                problems.append(f"span {i} differs from plan")
    return GateResult("structural_diff", not problems, problems[:20])
