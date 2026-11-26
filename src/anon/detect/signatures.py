"""Signature detection in text PDFs: ink-like vector paths and images next to a signature cue.

Signatures are removed, never replaced. Detection is heuristic, so every candidate goes to review
until the heuristic has proven itself.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from anon.adapters.pdf import StreamContent, TextRun

CUE = re.compile(r"(?i)\b(signature|signed|sign here|acknowledged by|accepted by|by:|authori[sz]ed signatory)")
MAX_HEIGHT = 60.0
MIN_CURVES = 2
NEAR = 40.0


@dataclass
class SignatureCandidate:
    page: int
    stream: str
    kind: str                       # "path" or "image"
    op_start: int
    op_end: int
    bbox: tuple[float, float, float, float]
    cue: str


def _near(bbox: tuple[float, float, float, float], run: TextRun) -> bool:
    x0, y0, x1, y1 = bbox
    left_of = run.x1 <= x0 + NEAR and x0 - run.x1 < 250 and abs(run.y0 - y0) < NEAR
    below = y0 - run.y1 < NEAR and run.y1 <= y1 and run.x0 < x1 + NEAR and run.x1 > x0 - NEAR
    return left_of or below


def detect(page: int, streams: dict[str, StreamContent]) -> list[SignatureCandidate]:
    cues = [r for c in streams.values() for r in c.runs if CUE.search(r.text)]
    found = []
    for content in streams.values():
        for path in content.paths:
            height = path.bbox[3] - path.bbox[1]
            if path.curves >= MIN_CURVES and height < MAX_HEIGHT:
                cue = next((r for r in cues if _near(path.bbox, r)), None)
                if cue:
                    found.append(SignatureCandidate(page, path.stream, "path", path.start, path.end, path.bbox, cue.text))
        for image in content.images:
            height = image.bbox[3] - image.bbox[1]
            cue = next((r for r in cues if _near(image.bbox, r)), None)
            if cue and height < MAX_HEIGHT * 2:
                found.append(SignatureCandidate(page, image.stream, "image", image.op_index, image.op_index,
                                                image.bbox, cue.text))
    return found
