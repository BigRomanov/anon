"""Review service: the queue and every reviewer action, shared by the CLI and the review app.

Decisions are made per entity, so one decision clears every occurrence of a value across the client's
documents. Any decision that changes the map (type, public flag, fake, merge, split) marks documents
already verified with the old map as ``stale``; ``anon apply`` produces them again.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, get_args

from anon import keys, pipeline, workspace
from anon import rules as rules_mod
from anon.detect import ID_TYPES, Detection, EntityType
from anon.fakes.checksums import aba_valid, iban_valid, luhn_valid
from anon.fakes.identifiers import FakeGenerationError
from anon.fakes.names import INITIAL
from anon.fakes.render import FakeFactory, RenderError
from anon.ir import DocumentIR
from anon.policy import Policy
from anon.resolve import Resolver, normalize
from anon.vault import Entity, Vault, VaultError

ENTITY_TYPES: tuple[str, ...] = tuple(t for t in get_args(EntityType) if t != "signature")
ACCOUNT_LIKE = {"account_id", "masked_account", "iban", "card_number"}
NAME_TYPES = {"person", "investing_entity"}
MASK_CHARS = re.compile(r"[*xX•#]")


class ReviewError(Exception):
    pass


@dataclass
class Group:
    """Pending occurrences of one entity."""

    entity: Entity
    occurrences: list[dict[str, Any]]
    aliases: list[str]
    documents: list[str]
    preview: str | None = None
    preview_error: str | None = None

    @property
    def action(self) -> str:
        return self.occurrences[0]["action"]

    @property
    def confidence(self) -> float:
        return min(o["confidence"] for o in self.occurrences)

    @property
    def reasons(self) -> list[str]:
        return sorted({o["reason"] for o in self.occurrences if o["reason"]})

    @property
    def surfaces(self) -> list[str]:
        return sorted({o["surface"] for o in self.occurrences if o["surface"]})


@dataclass
class Context:
    """Where an occurrence sits, for display. Shows original text: local review only."""

    doc_path: str
    format: str
    label: str
    before: str = ""
    match: str = ""
    after: str = ""
    page: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    grid: list[list[str]] = field(default_factory=list)
    grid_rows: list[str] = field(default_factory=list)
    grid_cols: list[str] = field(default_factory=list)
    highlight: tuple[int, int] | None = None


class _PreviewStore:
    """Read-through view of the vault that keeps new fakes and tokens in memory, so previews never
    write mappings for values a reviewer may still reject."""

    def __init__(self, vault: Vault) -> None:
        self._vault = vault
        self._fakes: dict[tuple[str, str], str] = {}
        self._tokens: dict[tuple[str, str], str] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._vault, name)

    def get_fake(self, entity_id: str, form: str = "full") -> str | None:
        return self._fakes.get((entity_id, form)) or self._vault.get_fake(entity_id, form)

    def set_fake(self, entity_id: str, value: str, form: str = "full") -> None:
        self._fakes[(entity_id, form)] = value

    def is_fake_taken(self, value: str) -> bool:
        return value in self._fakes.values() or self._vault.is_fake_taken(value)

    def get_token(self, kind: str, original: str) -> str | None:
        return self._tokens.get((kind, original)) or self._vault.get_token(kind, original)

    def set_token(self, kind: str, original: str, fake: str) -> None:
        self._tokens[(kind, original)] = fake

    def is_token_taken(self, kind: str, fake: str) -> bool:
        return any(k == kind and fake in (o, f) for (k, o), f in self._tokens.items()) or \
            self._vault.is_token_taken(kind, fake)


class ReviewService:
    def __init__(self, ws: workspace.ClientWorkspace, vault: Vault, policy: Policy | None = None,
                 secret: bytes | None = None) -> None:
        self.ws = ws
        self.vault = vault
        self.policy = policy or Policy.load(ws.policy_path)
        self.secret = secret if secret is not None else keys.hmac_secret(ws.name)
        self._irs: dict[str, DocumentIR] = {}

    # -- queue ---------------------------------------------------------------------------------

    def queue(self, with_preview: bool = True) -> list[Group]:
        paths = {d["doc_id"]: d["path"] for d in self.vault.documents()}
        by_entity: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for occ in self.vault.occurrences(status="pending"):
            by_entity[occ["entity_id"]].append(occ)
        groups = []
        for eid, occs in by_entity.items():
            entity = self.vault.get_entity(eid)
            if entity is None:
                continue
            group = Group(entity, occs, self.vault.aliases(eid), sorted({paths[o["doc_id"]] for o in occs}))
            if with_preview:
                group.preview, group.preview_error = self.preview(group)
            groups.append(group)
        return sorted(groups, key=lambda g: (g.confidence, g.entity.type, g.surfaces[:1]))

    def preview(self, group: Group) -> tuple[str | None, str | None]:
        """The replacement the first occurrence would get, computed without writing to the vault."""
        if group.action != "replace":
            return None, None
        occ = group.occurrences[0]
        store = _PreviewStore(self.vault)
        factory = FakeFactory(store, self.secret)
        glyphs = pipeline.entity_fonts(self.vault).get(group.entity.id) or [None]
        try:
            return factory.render(group.entity.id, group.entity.type, occ["surface"], glyphs), None
        except (RenderError, FakeGenerationError) as exc:
            return None, str(exc)

    def failed_documents(self) -> list[dict[str, Any]]:
        return [d for d in self.vault.documents() if d["state"] == "failed"]

    def override_gate(self, doc_id: str, gate: str, page: int | None = None) -> str:
        """Accept a failed visual or structural check for the current candidate file only.

        Pages are 1-based for people; stored 0-based. If the map changes, the candidate changes and the
        override no longer applies. The leak scan and re-detection cannot be overridden here.
        """
        doc = self.vault.document(doc_id) or next((d for d in self.vault.documents() if d["path"] == doc_id), None)
        if doc is None:
            raise ReviewError(f"Unknown document {doc_id}.")
        if gate not in pipeline.OVERRIDABLE_GATES:
            raise ReviewError(f"Only {', '.join(pipeline.OVERRIDABLE_GATES)} can be overridden.")
        result = doc["gates"].get(gate)
        if doc["state"] != "failed" or not result or result["passed"]:
            raise ReviewError(f"{doc['path']} has no failed {gate} to override.")
        failing = result.get("pages", [])
        if page is not None and page - 1 not in failing:
            raise ReviewError(f"Page {page} did not fail {gate}.")
        targets = [page - 1] if page is not None else (failing if gate == "visual_diff" else [None])
        for target in targets:
            self.vault.add_gate_override(doc["doc_id"], gate, target, result["candidate"])
        return f"Override recorded for {doc['path']} ({gate}); run `anon apply` to write it to output/."

    def candidate_path(self, doc: dict[str, Any]) -> Path | None:
        folder = self.ws.work / doc["doc_id"]
        files = sorted(folder.glob(f"*{Path(doc['path']).suffix}")) if folder.exists() else []
        return files[0] if files else None

    # -- decisions -----------------------------------------------------------------------------

    def _refresh(self) -> None:
        for doc in self.vault.documents():
            pipeline.refresh_state(self.vault, doc["doc_id"])

    def _entity(self, entity_id: str) -> Entity:
        entity = self.vault.get_entity(entity_id)
        if entity is None or entity.status != "active":
            raise ReviewError(f"No active entity {entity_id}.")
        return entity

    def decide(self, occurrence_ids: list[int], accept: bool) -> int:
        """Accept the proposal, or keep the original text, at these occurrences."""
        known = {o["id"] for o in self.vault.occurrences()}
        unknown = set(occurrence_ids) - known
        if unknown:
            raise ReviewError(f"Unknown occurrence ids: {', '.join(map(str, sorted(unknown)))}.")
        if accept:
            self.vault.set_occurrence_status(occurrence_ids, "accepted")
        else:
            self.vault.set_occurrence_status(occurrence_ids, "rejected", "keep")
        self._refresh()
        return len(occurrence_ids)

    def decide_entity(self, entity_id: str, accept: bool) -> int:
        self._entity(entity_id)
        ids = [o["id"] for o in self.vault.occurrences(status="pending", entity_id=entity_id)]
        return self.decide(ids, accept) if ids else 0

    def accept_all(self) -> int:
        ids = [o["id"] for o in self.vault.occurrences(status="pending")]
        return self.decide(ids, True) if ids else 0

    def _action_for(self, entity: Entity) -> str:
        det = Detection(block_id="review", start=0, end=0, text="", type=entity.type,  # type: ignore[arg-type]
                        role=entity.role, is_public=entity.is_public, confidence=1.0, detector="review")
        action = self.policy.decide(det).action
        return "replace" if action == "review" else action

    def _redecide(self, entity_id: str) -> None:
        entity = self._entity(entity_id)
        self.vault.set_entity_occurrences(entity_id, "accepted", self._action_for(entity))
        self.vault.mark_stale([entity_id])
        self._refresh()

    def change_type(self, entity_id: str, type: str, role: str | None = None) -> None:
        entity = self._entity(entity_id)
        if entity.type == "signature" or type not in ENTITY_TYPES:
            raise ReviewError(f"Cannot change {entity.type} to {type!r}; types: {', '.join(ENTITY_TYPES)}.")
        self.vault.set_entity_type(entity_id, type)
        if role is not None:
            self.vault.set_entity_role(entity_id, role or None)
        for alias in self.vault.aliases(entity_id):
            self.vault.set_alias_normalized(entity_id, alias, normalize(type, alias))
        self.vault.clear_fakes(entity_id)
        self._redecide(entity_id)

    def mark_public(self, entity_id: str, add_to_global: bool = False) -> None:
        entity = self._entity(entity_id)
        if entity.type == "signature":
            raise ReviewError("Signatures cannot be public.")
        if add_to_global:
            if entity.type not in rules_mod.GLOBAL_TYPES:
                raise ReviewError(f"Only {', '.join(rules_mod.GLOBAL_TYPES)} can go on the global public list; "
                                  "add a client rule instead.")
            for alias in self.vault.aliases(entity_id):
                rules_mod.add_global(alias, entity.type, entity.role)
        self.vault.set_entity_public(entity_id, True)
        self.vault.clear_fakes(entity_id)
        self._redecide(entity_id)

    def mark_private(self, entity_id: str) -> None:
        self._entity(entity_id)
        self.vault.set_entity_public(entity_id, False)
        self._redecide(entity_id)

    def merge(self, source_id: str, target_id: str) -> None:
        source, target = self._entity(source_id), self._entity(target_id)
        if source_id == target_id:
            raise ReviewError("Cannot merge an entity into itself.")
        if source.type != target.type and not {source.type, target.type} <= ACCOUNT_LIKE:
            raise ReviewError(f"Cannot merge a {source.type} into a {target.type}; change the type first.")
        if source.is_public != target.is_public:
            raise ReviewError("Cannot merge a public entity with a private one.")
        self.vault.merge_entities(source_id, target_id)
        self._refresh()

    def split(self, entity_id: str, surface: str) -> str:
        """Separate a wrongly merged alias into its own entity, whose occurrences go back to review."""
        self._entity(entity_id)
        try:
            new = self.vault.split_alias(entity_id, surface)
        except VaultError as exc:
            raise ReviewError(str(exc)) from exc
        ids = [o["id"] for o in self.vault.occurrences(entity_id=new.id)]
        self.vault.set_occurrence_status(ids, "pending")
        self._refresh()
        return new.id

    # -- fakes ---------------------------------------------------------------------------------

    def _render_check(self, entity: Entity) -> None:
        """Render every occurrence of the entity with the current map; raise if any does not fit."""
        factory = FakeFactory(_PreviewStore(self.vault), self.secret)
        glyphs = pipeline.entity_fonts(self.vault).get(entity.id) or [None]
        for surface in {o["surface"] for o in self.vault.occurrences(entity_id=entity.id) if o["surface"]}:
            factory.render(entity.id, entity.type, surface, glyphs)

    def edit_fake(self, entity_id: str, value: str) -> None:
        """Set an entity's fake by hand. It is checked for format, collisions and font fit."""
        entity = self._entity(entity_id)
        value = value.strip()
        if not value:
            raise ReviewError("The fake value is empty.")
        if entity.type in NAME_TYPES:
            self._edit_name(entity, value)
        elif entity.type in ID_TYPES or entity.type == "masked_account":
            self._edit_id(entity, value)
        elif entity.type == "address":
            self._set_fake_checked(entity, value)
        else:
            raise ReviewError(f"A {entity.type} fake is derived from other values; edit those instead.")
        self.vault.audit({"event": "fake_edited", "entity_id": entity_id})

    def _set_fake_checked(self, entity: Entity, value: str) -> None:
        old = self.vault.get_fake(entity.id)
        if normalize(entity.type, value) in {normalize(entity.type, a) for a in self.vault.aliases(entity.id)}:
            raise ReviewError("The fake equals the original value.")
        try:
            self.vault.set_fake(entity.id, value)
            self._render_check(entity)
        except (VaultError, RenderError, FakeGenerationError) as exc:
            if old is None:
                self.vault.clear_fakes(entity.id)
            else:
                self.vault.set_fake(entity.id, old)
            raise ReviewError(str(exc)) from exc
        self.vault.mark_stale([entity.id])
        self._refresh()

    def _edit_id(self, entity: Entity, value: str) -> None:
        aliases = self.vault.aliases(entity.id)
        full = [a for a in aliases if not MASK_CHARS.search(a)]
        template = re.sub(r"[^A-Za-z0-9]", "", max(full or aliases, key=len)).upper()
        compact = re.sub(r"[^A-Za-z0-9]", "", value).upper()
        if full:
            if len(compact) != len(template):
                raise ReviewError(f"The fake needs {len(template)} letters and digits, like the original.")
            if any(a.isdigit() != b.isdigit() for a, b in zip(template, compact, strict=True)):
                raise ReviewError("Digits and letters must sit in the same positions as in the original.")
        checks = {"iban": iban_valid, "card_number": luhn_valid, "routing_number": aba_valid}
        check = checks.get(entity.type)
        if check is not None and not check(compact):
            raise ReviewError(f"The fake is not a valid {entity.type.replace('_', ' ')} (checksum).")
        self._set_fake_checked(entity, compact)

    def _name_tokens(self, entity: Entity, surface: str) -> list[tuple[str, str]]:
        factory = FakeFactory(self.vault, self.secret)
        tokens = (factory._person_tokens(surface) if entity.type == "person" else factory._entity_tokens(surface))
        return [(w, k) for w, k in tokens if k != INITIAL]

    def _edit_name(self, entity: Entity, value: str) -> None:
        surface = max(self.vault.aliases(entity.id), key=lambda a: len(self._name_tokens(entity, a)))
        tokens = self._name_tokens(entity, surface)
        new_words = [w for w, _ in self._name_tokens(entity, value)]
        if len(new_words) != len(tokens):
            words = " ".join(w for w, _ in tokens)
            raise ReviewError(f"Give one fake word for each name word of {surface!r} ({words}), in the same order.")
        same = [w for (w, _), fake in zip(tokens, new_words, strict=True) if w.lower() == fake.lower()]
        if same:
            raise ReviewError(f"{same[0]!r} is an original word; every word must change.")
        old = {(k, w.lower()): self.vault.get_token(k, w.lower()) for w, k in tokens}
        try:
            for (word, kind), fake in zip(tokens, new_words, strict=True):
                self.vault.override_token(kind, word.lower(), fake.lower())
            self._render_check(entity)
        except (VaultError, RenderError, FakeGenerationError) as exc:
            for (kind, word), fake in old.items():
                if fake is None:
                    self.vault.delete_token(kind, word)
                else:
                    self.vault.override_token(kind, word, fake)
            raise ReviewError(str(exc)) from exc
        # Every entity whose name uses one of these words now renders differently.
        words = {w.lower() for w, _ in tokens}
        affected = {eid for eid, etype, alias, _ in self.vault.private_aliases_with_types()
                    if etype in NAME_TYPES | {"email"} and words & {t.lower() for t in re.findall(r"[A-Za-z]+", alias)}}
        self.vault.mark_stale(sorted(affected))
        self._refresh()

    # -- missed values and rules ---------------------------------------------------------------

    def rescan(self) -> int:
        return sum(pipeline.rescan_document(self.ws, self.vault, doc, self.policy) for doc in self.vault.documents()
                   if doc["state"] != "ingested")

    def add_span(self, text: str, type: str, role: str | None = None) -> tuple[str, int]:
        """Add a value the detectors missed. Every occurrence in the client's documents is found and
        replaced. Returns (entity id, number of new occurrences)."""
        text = text.strip()
        if len(text) < 3:
            raise ReviewError("The value must be at least 3 characters long.")
        if type not in ENTITY_TYPES or self.policy.categories.get(
                self.policy.category(Detection(block_id="x", start=0, end=0, text=text, type=type,  # type: ignore[arg-type]
                                               role=role, confidence=1, detector="review"))) == "keep":
            raise ReviewError(f"{type!r} is not a private type that gets replaced.")
        det = Detection(block_id="review", start=0, end=0, text=text, type=type,  # type: ignore[arg-type]
                        role=role, confidence=1.0, detector="review", reason="added by reviewer")
        entity_id = Resolver(self.vault).resolve(det, None)  # type: ignore[arg-type]
        entity = self._entity(entity_id)
        if entity.is_public:
            raise ReviewError(f"{text!r} is a known public value; mark that entity private instead.")
        self.vault.audit({"event": "span_added", "entity_id": entity_id, "type": type})
        found = self.rescan()
        self.vault.mark_stale([entity_id])
        self._refresh()
        return entity_id, found

    def add_rule(self, pattern: str, action: str, pattern_kind: str = "exact", entity_type: str | None = None,
                 role: str | None = None, scope: str = "client") -> str:
        """Store a rule and apply it to the documents already detected. Returns a short summary."""
        rule = rules_mod.Rule(pattern.strip(), pattern_kind, action, entity_type, role, scope)
        try:
            rules_mod.validate(rule)
        except rules_mod.RuleError as exc:
            raise ReviewError(str(exc)) from exc
        if scope == "global":
            rules_mod.add_global(rule.pattern, entity_type or "organization", role, pattern_kind)
        else:
            self.vault.add_rule(rule.pattern, pattern_kind, action, entity_type, role)
        compiled = rule.compile()
        changed = 0
        if action == "public":
            for entity in self.vault.entities():
                aliases = self.vault.aliases(entity.id)
                if not entity.is_public and aliases and all(compiled.fullmatch(a) for a in aliases):
                    self.mark_public(entity.id)
                    changed += 1
        elif action == "allow":
            ids = [o["id"] for o in self.vault.occurrences(status="pending")
                   if o["surface"] and o["detector"] != "vault" and compiled.fullmatch(o["surface"])]
            if ids:
                self.decide(ids, accept=False)
            changed = len(ids)
        found = self.rescan()
        return f"{changed} entit{'y' if changed == 1 else 'ies'}/item(s) updated, {found} new occurrence(s)"

    def rules(self) -> list[rules_mod.Rule]:
        return rules_mod.from_vault(self.vault.rules()) + rules_mod.load_global()

    def delete_rule(self, rule_id: int) -> None:
        try:
            self.vault.delete_rule(rule_id)
        except VaultError as exc:
            raise ReviewError(str(exc)) from exc

    # -- context -------------------------------------------------------------------------------

    def _ir(self, doc: dict[str, Any]) -> DocumentIR:
        if doc["doc_id"] not in self._irs:
            self._irs[doc["doc_id"]] = pipeline.EXTRACTORS[doc["format"]](self.ws.originals / doc["path"],
                                                                         doc["doc_id"])
        return self._irs[doc["doc_id"]]

    def original_path(self, doc_id: str) -> Path:
        doc = self.vault.document(doc_id)
        if doc is None:
            raise ReviewError(f"Unknown document {doc_id}.")
        return self.ws.originals / doc["path"]

    def context(self, occ: dict[str, Any], window: int = 160) -> Context:
        doc = self.vault.document(occ["doc_id"])
        if doc is None:
            raise ReviewError(f"Unknown document {occ['doc_id']}.")
        loc = occ["locator"]
        if "block" not in loc:  # signature: a region on a page
            return Context(doc["path"], doc["format"], f"page {loc['page'] + 1}", page=loc["page"],
                           bbox=tuple(loc["bbox"]))  # type: ignore[arg-type]
        ir = self._ir(doc)
        block = next(b for b in ir.blocks if b.id == loc["block"])
        text, _ = ir.block_text(block)
        a, b = loc["start"], loc["end"]
        ctx = Context(doc["path"], doc["format"], block.label, before=text[max(0, a - window):a], match=text[a:b],
                      after=text[b:b + window])
        spans = [ir.span(sid) for sid, _, _ in loc["pieces"]]
        if spans and spans[0].loc.kind == "pdf":
            boxes = [s.loc.bbox for s in spans if s.loc.bbox]  # type: ignore[union-attr]
            ctx.page = spans[0].loc.page  # type: ignore[union-attr]
            if boxes:
                ctx.bbox = (min(x[0] for x in boxes), min(x[1] for x in boxes),
                            max(x[2] for x in boxes), max(x[3] for x in boxes))
        elif spans and spans[0].loc.kind in ("xlsx", "csv"):
            _grid(ir, spans[0], ctx)
        return ctx


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n


def _col_letters(n: int) -> str:
    out = ""
    while n:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return out


def _grid(ir: DocumentIR, span: Any, ctx: Context, rows: int = 2, cols: int = 3) -> None:
    """Cell neighbourhood around a spreadsheet or CSV span."""
    cells: dict[tuple[int, int], str] = {}
    loc = span.loc
    if loc.kind == "xlsx":
        if not loc.cell:
            return
        for s in ir.spans:
            if s.loc.kind == "xlsx" and s.loc.sheet == loc.sheet and s.loc.cell and s.loc.value_type != "comment":
                m = re.fullmatch(r"([A-Z]+)(\d+)", s.loc.cell)
                if m:
                    cells[(int(m.group(2)), _col_index(m.group(1)))] = s.text
        m = re.fullmatch(r"([A-Z]+)(\d+)", loc.cell)
        if not m:
            return
        r0, c0 = int(m.group(2)), _col_index(m.group(1))
        row_label, col_label = str, _col_letters
    else:
        for s in ir.spans:
            if s.loc.kind == "csv":
                cells[(s.loc.row + 1, s.loc.col + 1)] = s.text
        r0, c0 = loc.row + 1, loc.col + 1
        row_label, col_label = str, _col_letters
    row_range = range(max(1, r0 - rows), r0 + rows + 1)
    col_range = range(max(1, c0 - cols), c0 + cols + 1)
    ctx.grid = [[cells.get((r, c), "") for c in col_range] for r in row_range]
    ctx.grid_rows = [row_label(r) for r in row_range]
    ctx.grid_cols = [col_label(c) for c in col_range]
    ctx.highlight = (r0 - row_range.start, c0 - col_range.start)


def _outlined(image: Any, box: tuple[int, int, int, int], margin_px: int) -> Any:
    from PIL import ImageDraw

    ImageDraw.Draw(image).rectangle([box[0] - 3, box[1] - 3, box[2] + 3, box[3] + 3], outline=(220, 30, 30), width=3)
    crop = (max(0, box[0] - margin_px), max(0, box[1] - margin_px),
            min(image.width, box[2] + margin_px), min(image.height, box[3] + margin_px))
    return image.crop(crop)


def page_crop(pdf_path: Path, page: int, bbox: tuple[float, float, float, float] | None, scale: float = 2.0,
              margin: float = 90.0) -> Any:
    """PIL image of the page region around ``bbox`` with the box outlined (the whole page if no box)."""
    from PIL import Image

    from anon import render

    pixels, pixmap = render.render_page(pdf_path, page, dpi=72 * scale)
    image = Image.fromarray(pixels)
    if bbox is None:
        return image
    return _outlined(image, pixmap.rect(bbox), int(margin * scale))


def diff_crop(original: Path, candidate: Path, page: int, region: list[int], dpi: float, margin_px: int = 120) -> Any:
    """Original and candidate side by side around a visual-diff region, changed pixels in red."""
    from PIL import Image

    from anon import render

    a, _ = render.render_page(original, page, dpi)
    b, _ = render.render_page(candidate, page, dpi)
    marked = b.copy()
    if a.shape == b.shape:
        from anon.verify import changed_pixels

        marked[changed_pixels(a, b)] = (220, 30, 30)
    box = (region[0], region[1], region[2], region[3])
    left = _outlined(Image.fromarray(a), box, margin_px)
    right = _outlined(Image.fromarray(marked), box, margin_px)
    out = Image.new("RGB", (left.width + right.width + 10, max(left.height, right.height)), "white")
    out.paste(left, (0, 0))
    out.paste(right, (left.width + 10, 0))
    return out
