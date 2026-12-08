"""Orchestration: ingest, detect, review decisions, apply (rewrite + verify)."""

from __future__ import annotations

import hashlib
import json
import shutil
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from anon import rules as rules_mod
from anon import verify, workspace
from anon.adapters import csv as csv_adapter
from anon.adapters import pdf as pdf_adapter
from anon.adapters import xlsx as xlsx_adapter
from anon.detect import Detection, columns, llm, merge, regex, signatures
from anon.detect.vault_match import VaultMatcher
from anon.fakes.identifiers import FakeGenerationError
from anon.fakes.render import FakeFactory, RenderError
from anon.ir import DocumentIR
from anon.policy import Policy
from anon.resolve import Resolver
from anon.vault import Vault

FORMATS = {".pdf": "pdf", ".xlsx": "xlsx", ".csv": "csv"}
EXTRACTORS = {"pdf": pdf_adapter.extract, "xlsx": xlsx_adapter.extract, "csv": csv_adapter.extract}


class PipelineError(Exception):
    pass


# -- ingest ----------------------------------------------------------------------------------------


def _index_path() -> Path:
    return workspace.data_root() / "global" / "document_index.json"


def _load_index() -> dict[str, str]:
    path = _index_path()
    return json.loads(path.read_text()) if path.exists() else {}


def ingest(ws: workspace.ClientWorkspace, vault: Vault, paths: list[Path]) -> list[str]:
    """Copy originals into the workspace and register them. Returns new doc ids."""
    index = _load_index()
    new_ids = []
    for path in paths:
        suffix = path.suffix.lower()
        if suffix == ".xls":
            raise PipelineError(f"{path.name}: legacy .xls files are not supported; save as .xlsx first.")
        if suffix not in FORMATS:
            raise PipelineError(f"{path.name}: unsupported format {suffix or '(none)'}.")
        data = path.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        owner = index.get(sha)
        if owner and owner != ws.name:
            raise PipelineError(f"{path.name} already belongs to client {owner!r}.")
        if vault.has_document_hash(sha):
            continue
        target = ws.originals / path.name
        n = 1
        while target.exists():
            target = ws.originals / f"{path.stem}-{n}{path.suffix}"
            n += 1
        target.write_bytes(data)
        target.chmod(0o444)
        new_ids.append(vault.register_document(sha, target.name, FORMATS[suffix]))
        index[sha] = ws.name
    workspace.ensure_data_root()
    _index_path().write_text(json.dumps(index, indent=1, sort_keys=True))
    return new_ids


# -- detect ----------------------------------------------------------------------------------------


def _pieces(ir: DocumentIR, det: Detection) -> list[list[Any]]:
    block = next(b for b in ir.blocks if b.id == det.block_id)
    _, offsets = ir.block_text(block)
    return [[sid, max(det.start, s) - s, min(det.end, e) - s] for s, e, sid in offsets
            if s < det.end and det.start < e]


def _fonts(ir: DocumentIR, pieces: list[list[Any]]) -> list[dict[str, float] | None]:
    """For each piece, the characters its PDF font can draw with their widths (None: any character)."""
    out = []
    for sid, _, _ in pieces:
        font = ir.span(sid).font
        out.append(dict(sorted(font.widths.items())) if font else None)
    return out


def load_rules(vault: Vault) -> rules_mod.RuleMatcher:
    return rules_mod.RuleMatcher(rules_mod.from_vault(vault.rules()) + rules_mod.load_global())


def _run_detectors(ir: DocumentIR, matcher: VaultMatcher, rule_matcher: rules_mod.RuleMatcher,
                   classifier: llm.Classifier | None, known_private: list[str],
                   known_public: list[str]) -> list[Detection]:
    found: list[Detection] = list(columns.detect(ir))
    allowed: dict[str, list[tuple[int, int]]] = {}
    for block in ir.blocks:
        text, _ = ir.block_text(block)
        if not text.strip():
            continue
        found += regex.detect(block.id, text)
        found += matcher.detect(block.id, text)
        found += rule_matcher.detect(block.id, text)
        allowed[block.id] = rule_matcher.allowed(block.id, text)
        if classifier is not None:
            findings = classifier.classify(block.label, text, known_private, known_public)
            found += llm.to_detections(block.id, text, findings)
    return rules_mod.drop_allowed(found, allowed)


def _matcher(vault: Vault) -> VaultMatcher:
    return VaultMatcher(vault.private_aliases_with_types())


def _known(vault: Vault) -> tuple[list[str], list[str]]:
    private = sorted({surface for _, etype, surface, _ in vault.private_aliases_with_types()
                      if etype in ("person", "investing_entity")})
    global_public = [r.pattern for r in rules_mod.load_global() if r.pattern_kind == "exact"]
    return private, sorted(set(vault.public_aliases()) | set(global_public))


def _occurrence_row(ir: DocumentIR, vault: Vault, resolver: Resolver, policy: Policy, det: Detection,
                    doc_id: str) -> dict[str, Any]:
    entity_id = resolver.resolve(det, doc_id)
    entity = vault.get_entity(entity_id)
    if entity is not None and not entity.is_public and det.is_public:
        det = det.model_copy(update={"is_public": False, "confidence": min(det.confidence, 0.5),
                                     "reason": det.reason + "; vault knows this as private"})
    elif entity is not None and entity.is_public and not det.is_public and det.detector != "vault":
        det = det.model_copy(update={"is_public": True, "reason": det.reason + "; vault knows this as public"})
    decision = policy.decide(det)
    status = decision.status
    if status == "auto" and vault.occurrences(status="pending", entity_id=entity_id):
        # The entity is still waiting for a reviewer: a later, more confident match must not pre-empt that.
        status = "pending"
    pieces = _pieces(ir, det)
    return {
        "entity_id": entity_id,
        "locator": {"block": det.block_id, "start": det.start, "end": det.end, "pieces": pieces,
                    "fonts": _fonts(ir, pieces)},
        "action": decision.action, "surface": det.text, "confidence": det.confidence,
        "detector": det.detector, "status": status, "reason": det.reason,
    }


def detect_document(ws: workspace.ClientWorkspace, vault: Vault, doc: dict[str, Any],
                    classifier: llm.Classifier | None, policy: Policy) -> dict[str, int]:
    path = ws.originals / doc["path"]
    ir = EXTRACTORS[doc["format"]](path, doc["doc_id"])
    private, public = _known(vault)
    rule_matcher = load_rules(vault)
    first = merge.merge(_run_detectors(ir, _matcher(vault), rule_matcher, classifier, private, public))

    resolver = Resolver(vault)
    for det in first:
        resolver.resolve(det, doc["doc_id"])

    # Second pass: values first learned on a later page or block (e.g. a name in the metadata).
    matcher = _matcher(vault)
    second = []
    for block in ir.blocks:
        text, _ = ir.block_text(block)
        second += [d for d in matcher.detect(block.id, text) if not any(d.overlaps(f) for f in first)]
    final = merge.merge(first + second)

    rows, counts = [], defaultdict(int)
    for det in final:
        row = _occurrence_row(ir, vault, resolver, policy, det, doc["doc_id"])
        rows.append(row)
        counts[row["status"]] += 1

    if doc["format"] == "pdf":
        import pikepdf

        with pikepdf.open(path) as pdf:
            for page_no, streams in enumerate(pdf_adapter.page_contents(pdf)):
                for cand in signatures.detect(page_no, streams):
                    entity = vault.add_entity("signature")
                    sig = Detection(block_id=f"page-{page_no}", start=0, end=0, text="", type="signature",
                                    confidence=0.8, detector="signature", reason=f"{cand.kind} near {cand.cue!r}")
                    decision = policy.decide(sig)
                    rows.append({
                        "entity_id": entity.id,
                        "locator": {"page": page_no, "stream": cand.stream, "op_start": cand.op_start,
                                    "op_end": cand.op_end, "kind": cand.kind, "bbox": list(cand.bbox)},
                        "action": decision.action, "surface": "", "confidence": sig.confidence,
                        "detector": "signature", "status": decision.status, "reason": sig.reason,
                    })
                    counts[decision.status] += 1

    vault.replace_occurrences(doc["doc_id"], rows)
    refresh_state(vault, doc["doc_id"])
    return dict(counts)


def rescan_document(ws: workspace.ClientWorkspace, vault: Vault, doc: dict[str, Any], policy: Policy) -> int:
    """Add occurrences of values the vault or the rules now know, without re-running the LLM.

    Used after a reviewer adds a missed span, splits an alias or creates a rule. Existing occurrences
    and their review decisions are left as they are. Returns the number of new occurrences.
    """
    ir = EXTRACTORS[doc["format"]](ws.originals / doc["path"], doc["doc_id"])
    existing = [o["locator"] for o in vault.occurrences(doc["doc_id"]) if "block" in o["locator"]]
    rule_matcher = load_rules(vault)
    matcher = _matcher(vault)
    found: list[Detection] = []
    allowed: dict[str, list[tuple[int, int]]] = {}
    for block in ir.blocks:
        text, _ = ir.block_text(block)
        found += matcher.detect(block.id, text)
        found += rule_matcher.detect(block.id, text)
        allowed[block.id] = rule_matcher.allowed(block.id, text)
    found = rules_mod.drop_allowed(merge.merge(found), allowed)
    new = [d for d in found if not any(loc["block"] == d.block_id and loc["start"] < d.end and d.start < loc["end"]
                                       for loc in existing)]
    resolver = Resolver(vault)
    rows = [_occurrence_row(ir, vault, resolver, policy, det, doc["doc_id"]) for det in new]
    if rows:
        vault.add_occurrences(doc["doc_id"], rows)
        if doc["state"] == "verified":
            vault.set_document_state(doc["doc_id"], "stale")
    refresh_state(vault, doc["doc_id"])
    return len(rows)


def refresh_state(vault: Vault, doc_id: str) -> str:
    doc = vault.document(doc_id)
    if doc is None:
        return "missing"
    pending = vault.occurrences(doc_id, status="pending")
    if pending:
        state = "needs_review"
    elif doc["state"] in ("ingested", "detected", "needs_review"):
        state = "approved"
    else:  # approved, failed, stale and verified documents keep their state
        return doc["state"]
    vault.set_document_state(doc_id, state)
    return state


# -- apply -----------------------------------------------------------------------------------------


@dataclass
class ApplyResult:
    doc_id: str
    output: Path | None
    gates: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.output is not None


def entity_fonts(vault: Vault) -> dict[str, list[dict[str, float] | None]]:
    """Entity id -> the font of every known occurrence (character -> width), for glyph and width fitting."""
    out: dict[str, list[dict[str, float] | None]] = defaultdict(list)
    for occ in vault.occurrences():
        out[occ["entity_id"]] += occ["locator"].get("fonts") or []
    return out


def _distribute(pieces: list[list[Any]], surface: str, fake: str, ir: DocumentIR) -> list[tuple[str, int, int, str]]:
    """Split one replacement over the spans it covers, aligning on word boundaries where possible."""
    if len(pieces) == 1:
        sid, a, b = pieces[0]
        return [(sid, a, b, fake)]
    lengths = [b - a for _, a, b in pieces]
    fake_words, total = fake.split(" "), sum(lengths) or 1
    out, pos = [], 0
    if len(fake_words) == len(pieces):
        return [(sid, a, b, w) for (sid, a, b), w in zip(pieces, fake_words, strict=True)]
    for i, (sid, a, b) in enumerate(pieces):
        take = len(fake) - pos if i == len(pieces) - 1 else round(lengths[i] / total * len(fake))
        out.append((sid, a, b, fake[pos:pos + take].strip()))
        pos += take
    return out


def map_file_name(name: str, vault: Vault, factory: FakeFactory) -> str:
    stem, dot, ext = name.rpartition(".")
    text = stem.replace("_", " ")
    matches = sorted(VaultMatcher(vault.private_aliases_with_types()).detect("filename", text),
                     key=lambda d: (d.start, -(d.end - d.start)))
    out, pos = [], 0
    for det in matches:
        if det.start < pos:
            continue
        entity_id = det.reason.removeprefix("known alias of ")
        out.append(stem[pos:det.start])
        out.append(factory.render(entity_id, det.type, stem[det.start:det.end], [None]).replace(" ", "_")
                   if "_" in stem else factory.render(entity_id, det.type, stem[det.start:det.end], [None]))
        pos = det.end
    out.append(stem[pos:])
    return "".join(out) + dot + ext


OVERRIDABLE_GATES = ("visual_diff", "structural_diff")
SIGNATURE_PAD_PT = 2.0      # stroke width around a removed signature path


def _render_fake(factory: FakeFactory, occ: dict[str, Any], fonts: list[dict[str, float] | None]) -> tuple[str, bool]:
    """The fake for an occurrence, and whether it needs the fallback font (no fake fits the subset)."""
    try:
        return factory.render(occ["entity_id"], occ["type"], occ["surface"], fonts or [None]), False
    except (RenderError, FakeGenerationError):
        if not any(f is not None for f in fonts):
            raise
    # No fake can be drawn with the embedded subset: choose one for the standard fallback font instead.
    return factory.render(occ["entity_id"], occ["type"], occ["surface"], [pdf_adapter.fallback_metrics()]), True


def apply_document(ws: workspace.ClientWorkspace, vault: Vault, doc: dict[str, Any], factory: FakeFactory,
                   policy: Policy) -> ApplyResult:
    if doc["state"] not in ("approved", "failed", "verified", "stale"):
        raise PipelineError(f"{doc['path']} is {doc['state']}; resolve its review items first.")
    src = ws.originals / doc["path"]
    ir = EXTRACTORS[doc["format"]](src, doc["doc_id"])
    occurrences = [o for o in vault.occurrences(doc["doc_id"]) if o["status"] in ("auto", "accepted")]
    fonts = entity_fonts(vault)

    edits: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
    removals: list[tuple[int, str, int, int]] = []
    removal_boxes: dict[int, list[tuple[float, float, float, float]]] = defaultdict(list)
    rendered: set[str] = set()
    problems: list[str] = []
    fallback_entities: set[str] = set()
    for occ in occurrences:
        loc = occ["locator"]
        if occ["action"] == "remove":
            removals.append((loc["page"], loc["stream"], loc["op_start"], loc["op_end"]))
            x0, y0, x1, y1 = loc["bbox"]
            pad = SIGNATURE_PAD_PT
            removal_boxes[loc["page"]].append((x0 - pad, y0 - pad, x1 + pad, y1 + pad))
            continue
        if occ["action"] != "replace":
            continue
        try:
            fake, fallback = _render_fake(factory, occ, fonts.get(occ["entity_id"], []))
        except (RenderError, FakeGenerationError) as exc:
            problems.append(f"{occ['type']} occurrence {occ['id']}: {exc}")
            continue
        if fallback:
            fallback_entities.add(occ["entity_id"])
        rendered.add(fake)
        for sid, a, b, text in _distribute(loc["pieces"], occ["surface"], fake, ir):
            edits[sid].append((a, b, text))

    new_text: dict[str, str] = {}
    for sid, changes in edits.items():
        text = ir.span(sid).text
        for a, b, value in sorted(changes, reverse=True):
            text = text[:a] + value + text[b:]
        new_text[sid] = text

    out_name = map_file_name(doc["path"], vault, factory)
    work_dir = ws.work / doc["doc_id"]
    work_dir.mkdir(parents=True, exist_ok=True)
    candidate = work_dir / out_name
    if problems:
        gates = {"render": {"passed": False, "problems": problems}}
        vault.set_document_state(doc["doc_id"], "failed", gates)
        write_report(ws, vault, doc, None, gates, [])
        return ApplyResult(doc["doc_id"], None, gates)

    regions: list[pdf_adapter.Region] = []
    spans = {sid: (ir.span(sid).loc, value) for sid, value in new_text.items()}
    if doc["format"] == "csv":
        csv_adapter.rewrite(src, candidate, spans)  # type: ignore[arg-type]
    elif doc["format"] == "xlsx":
        xlsx_adapter.rewrite(src, candidate, spans)  # type: ignore[arg-type]
    else:
        pdf_edits = {sid: (ir.span(sid).loc, sorted(e)) for sid, e in edits.items() if ir.span(sid).loc.kind == "pdf"}
        meta = {v[0].key: v[1] for v in spans.values() if v[0].kind == "pdf_meta"}  # type: ignore[union-attr]
        try:
            regions = pdf_adapter.rewrite(src, candidate, pdf_edits, removals, meta)  # type: ignore[arg-type]
        except pdf_adapter.RewriteError as exc:
            gates = {"render": {"passed": False, "problems": [str(exc)]}}
            vault.set_document_state(doc["doc_id"], "failed", gates)
            write_report(ws, vault, doc, None, gates, [])
            return ApplyResult(doc["doc_id"], None, gates)

    allowed: dict[int, list[tuple[float, float, float, float]]] = defaultdict(list, removal_boxes)
    for region in regions:
        allowed[region.page].append(region.bbox)
    gates = run_gates(vault, policy, doc, ir, candidate, new_text, rendered, allowed, src)
    gates = apply_overrides(vault, doc["doc_id"], gates, _sha256(candidate))
    passed = all(g["passed"] for g in gates.values())
    output = ws.output / out_name if passed else None
    if output is not None:
        shutil.copyfile(candidate, output)
    vault.set_document_state(doc["doc_id"], "verified" if passed else "failed", gates)
    write_report(ws, vault, doc, output, gates, regions)
    return ApplyResult(doc["doc_id"], output, gates)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def apply_overrides(vault: Vault, doc_id: str, gates: dict[str, Any], candidate_sha: str) -> dict[str, Any]:
    """Reviewer overrides for the visual and structural gates, valid only for this exact candidate file."""
    overrides = vault.gate_overrides(doc_id, candidate_sha)
    for name, gate in gates.items():
        gate["candidate"] = candidate_sha
        if gate["passed"] or name not in OVERRIDABLE_GATES or name not in overrides:
            continue
        pages = overrides[name]
        failing = set(gate.get("pages", [])) if name == "visual_diff" else set()
        if None in pages or failing <= pages:
            gate["passed"], gate["overridden"] = True, True
    return gates


def write_report(ws: workspace.ClientWorkspace, vault: Vault, doc: dict[str, Any], output: Path | None,
                 gates: dict[str, Any], regions: list[pdf_adapter.Region]) -> Path:
    """Per-document JSON report. It holds entity ids, types and fakes only, never original values."""
    occurrences = vault.occurrences(doc["doc_id"])
    actions: dict[str, int] = defaultdict(int)
    for occ in occurrences:
        actions[occ["action"] if occ["status"] != "rejected" else "kept_by_reviewer"] += 1
    replaced = sorted({(o["entity_id"], o["type"]) for o in occurrences if o["action"] == "replace"
                       and o["status"] in ("auto", "accepted")})
    report = {
        "doc_id": doc["doc_id"], "format": doc["format"], "output": output.name if output else None,
        "state": "verified" if output else "failed", "actions": dict(actions),
        "replaced_entities": [{"entity": e, "type": t, "fake": vault.get_fake(e)} for e, t in replaced],
        "reviewed": sum(o["status"] in ("accepted", "rejected") for o in occurrences),
        "fitting": {
            "regions": len(regions),
            "scaled": sum(r.scale != 1.0 for r in regions),
            "fallbacks": [r.as_dict() for r in regions if r.fallback],
            "overflows": [r.as_dict() for r in regions if r.overflow_pt > verify.BOX_PAD_PT],
        },
        "gates": gates,
    }
    path = ws.reports / f"{doc['doc_id']}.json"
    path.write_text(json.dumps(report, indent=1, sort_keys=True))
    return path


def run_gates(vault: Vault, policy: Policy, doc: dict[str, Any], ir: DocumentIR, candidate: Path,
              new_text: dict[str, str], rendered: set[str],
              allowed: dict[int, list[tuple[float, float, float, float]]] | None = None,
              original: Path | None = None) -> dict[str, Any]:
    # Values kept on purpose (public, or rejected by a reviewer) are not leaks in this document.
    kept = [o["surface"] for o in vault.occurrences(doc["doc_id"]) if o["action"] == "keep" and o["surface"]]
    public = vault.public_aliases() + kept
    rendered = rendered | set(kept)
    kept_types = {t for t in ("routing_number", "ssn", "ein", "iban", "card_number", "phone", "email",
                              "masked_account", "dob")
                  if policy.categories.get(_category_for(t), "replace") == "keep"}
    output_ir = verify.extract(candidate, doc["format"])
    index = {s.id: i for i, s in enumerate(ir.spans)}
    expected = {index[sid]: text for sid, text in new_text.items()}
    results = [
        verify.leak_scan(candidate, doc["format"], vault.private_aliases_with_types(), public),
        verify.redetect(candidate, doc["format"], rendered, vault.original_tokens(), public, kept_types,
                        load_rules(vault).allowed_phrases),
        verify.structural_diff(ir, output_ir, expected),
    ]
    if doc["format"] == "pdf" and original is not None:
        results.insert(2, verify.visual_diff(original, candidate, allowed or {}))
    return {r.name: r.as_dict() for r in results}


def _category_for(type: str) -> str:
    from anon.policy import TYPE_CATEGORY

    return TYPE_CATEGORY.get(type, type)
