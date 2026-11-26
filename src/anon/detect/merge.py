"""Merge detections from all layers into one decision per character range."""

from __future__ import annotations

from anon.detect import Detection

# Higher wins when two detections overlap.
DETECTOR_RANK = {"vault": 5, "rule": 4, "regex": 3, "column": 2, "llm": 1}
ACCOUNT_LIKE = {"account_id", "masked_account", "iban", "card_number", "ssn", "ein"}


def _compatible(a: Detection, b: Detection) -> bool:
    if a.type == b.type:
        return True
    return a.type in ACCOUNT_LIKE and b.type in ACCOUNT_LIKE


def merge(detections: list[Detection]) -> list[Detection]:
    """Resolve overlaps. Conflicting private types lower confidence so the span goes to review."""
    ordered = sorted(
        detections,
        key=lambda d: (d.block_id, -(d.end - d.start), -DETECTOR_RANK.get(d.detector, 0), -d.confidence),
    )
    kept: list[Detection] = []
    for det in ordered:
        clash = next((k for k in kept if k.overlaps(det)), None)
        if clash is None:
            kept.append(det)
            continue
        if det.is_public and not clash.is_public and clash.detector != "vault":
            # A public reading competes with a private one: let a human decide.
            idx = kept.index(clash)
            kept[idx] = clash.model_copy(update={
                "confidence": min(clash.confidence, 0.5),
                "reason": f"{clash.reason}; {det.detector} says public {det.type}",
            })
        elif not _compatible(det, clash) and not det.is_public and DETECTOR_RANK.get(det.detector, 0) >= 3:
            idx = kept.index(clash)
            kept[idx] = clash.model_copy(update={
                "confidence": min(clash.confidence, 0.6),
                "reason": f"{clash.reason}; {det.detector} says {det.type}",
            })
    return sorted(kept, key=lambda d: (d.block_id, d.start))
