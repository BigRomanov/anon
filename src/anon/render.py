"""Page rendering for the visual diff gate and the review app (pypdfium2, Apache-2.0/BSD-3)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pypdfium2 as pdfium

Box = tuple[float, float, float, float]


@dataclass(frozen=True)
class PixelMap:
    """Maps PDF user-space boxes onto a rendered page image (crop box, /Rotate applied)."""

    scale: float
    left: float
    bottom: float
    width: float          # crop box size, unrotated, in points
    height: float
    rotation: int         # clockwise degrees: 0, 90, 180 or 270

    def point(self, x: float, y: float) -> tuple[float, float]:
        u, v = (x - self.left) * self.scale, (self.bottom + self.height - y) * self.scale
        w, h = self.width * self.scale, self.height * self.scale
        if self.rotation == 90:
            return h - v, u
        if self.rotation == 180:
            return w - u, h - v
        if self.rotation == 270:
            return v, w - u
        return u, v

    def rect(self, box: Box, pad_pt: float = 0.0) -> tuple[int, int, int, int]:
        x0, y0, x1, y1 = box[0] - pad_pt, box[1] - pad_pt, box[2] + pad_pt, box[3] + pad_pt
        corners = [self.point(x, y) for x in (x0, x1) for y in (y0, y1)]
        us, vs = [c[0] for c in corners], [c[1] for c in corners]
        return int(min(us)), int(min(vs)), int(np.ceil(max(us))), int(np.ceil(max(vs)))


def page_count(path: Path) -> int:
    pdf = pdfium.PdfDocument(str(path))
    try:
        return len(pdf)
    finally:
        pdf.close()


def render_page(path: Path, page: int, dpi: float = 150) -> tuple[np.ndarray, PixelMap]:
    """RGB pixels of one page and the map from user space to those pixels."""
    scale = dpi / 72
    pdf = pdfium.PdfDocument(str(path))
    try:
        p = pdf[page]
        left, bottom, right, top = p.get_cropbox()
        rotation = p.get_rotation() % 360
        image = p.render(scale=scale, may_draw_forms=True).to_numpy()[..., :3].copy()
    finally:
        pdf.close()
    return image, PixelMap(scale, left, bottom, right - left, top - bottom, rotation)
