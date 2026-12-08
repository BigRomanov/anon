"""Review app. Started by ``anon review``; shows original values, so it only listens on 127.0.0.1."""

from __future__ import annotations

import html
import os
from collections.abc import Callable
from typing import Any

import pandas as pd
import streamlit as st

from anon import keys, pipeline, review, workspace
from anon import rules as rules_mod
from anon.fakes.render import FakeFactory
from anon.ui import CLIENT_ENV
from anon.vault import Vault, VaultError

ERRORS = (review.ReviewError, rules_mod.RuleError, VaultError, pipeline.PipelineError, workspace.WorkspaceError)
PAGES = ("Queue", "Failed documents", "Add missed value", "Rules", "Map")


def act(fn: Callable[[], Any], ok: str) -> None:
    """Run a reviewer action, remember its outcome for the next run, and redraw."""
    try:
        result = fn()
    except ERRORS as exc:
        st.session_state["flash"] = ("error", str(exc))
    else:
        st.session_state["flash"] = ("success", result if isinstance(result, str) else ok)
    st.rerun()


def flash() -> None:
    kind, message = st.session_state.pop("flash", (None, None))
    if kind == "error":
        st.error(message)
    elif kind == "success":
        st.success(message)


def snippet(before: str, match: str, after: str, color: str) -> str:
    def esc(text: str) -> str:
        return html.escape(text).replace("\n", "<br>")
    return (f"<div style='font-family:monospace;font-size:0.85em;line-height:1.5'>…{esc(before)}"
            f"<mark style='background:{color}'>{esc(match)}</mark>{esc(after)}…</div>")


def apply_ready(ws: workspace.ClientWorkspace, vault: Vault, service: review.ReviewService) -> str:
    factory = FakeFactory(vault, service.secret)
    ok, failed = 0, 0
    for doc in vault.documents():
        if doc["state"] in ("approved", "failed", "stale"):
            result = pipeline.apply_document(ws, vault, doc, factory, service.policy)
            ok += result.passed
            failed += not result.passed
    return f"{ok} document(s) verified and written to output/, {failed} failed."


# -- queue ------------------------------------------------------------------------------------------


def show_context(service: review.ReviewService, occ: dict[str, Any], preview: str | None) -> None:
    ctx = service.context(occ)
    st.caption(f"{ctx.doc_path} · {ctx.label}")
    if ctx.page is not None:
        st.image(review.page_crop(service.original_path(occ["doc_id"]), ctx.page, ctx.bbox),
                 width="stretch")
    if ctx.grid:
        frame = pd.DataFrame(ctx.grid, index=ctx.grid_rows, columns=ctx.grid_cols)
        r, c = ctx.highlight or (-1, -1)
        styles = pd.DataFrame("", index=frame.index, columns=frame.columns)
        if r >= 0:
            styles.iat[r, c] = "background-color: #ffd54f"
        st.dataframe(frame.style.apply(lambda _: styles, axis=None), width="stretch")
    if ctx.match:
        st.markdown("**Original**")
        st.markdown(snippet(ctx.before, ctx.match, ctx.after, "#ffd54f"), unsafe_allow_html=True)
        if preview:
            st.markdown("**Becomes**")
            st.markdown(snippet(ctx.before, preview, ctx.after, "#a5d6a7"), unsafe_allow_html=True)


def entity_label(vault: Vault, entity_id: str) -> str:
    entity = vault.get_entity(entity_id)
    aliases = vault.aliases(entity_id)
    return f"{entity.type if entity else '?'} · {aliases[0] if aliases else entity_id}"


def show_actions(service: review.ReviewService, vault: Vault, group: review.Group) -> None:
    entity = group.entity
    st.subheader(entity.type.replace("_", " "))
    st.caption(entity.id)
    st.markdown(
        f"- proposed: **{group.action}**\n"
        f"- {'public' if entity.is_public else 'private'}{f', role {entity.role}' if entity.role else ''}\n"
        f"- confidence {group.confidence:.2f}, {len(group.occurrences)} pending in {len(group.documents)} document(s)"
    )
    if group.preview:
        st.markdown(f"Fake: `{group.preview}`")
    if group.preview_error:
        st.warning(group.preview_error)
    for reason in group.reasons:
        st.caption(reason)

    accept, keep = st.columns(2)
    if accept.button("Accept", type="primary", width="stretch", key="accept"):
        act(lambda: service.decide_entity(entity.id, True), "Accepted.")
    if keep.button("Keep original", width="stretch", key="keep"):
        act(lambda: service.decide_entity(entity.id, False), "Original kept.")

    if entity.type != "signature":
        with st.expander("Public or private"):
            to_global = st.checkbox("Also add to the global public list", key="to_global",
                                    disabled=entity.type not in rules_mod.GLOBAL_TYPES)
            left, right = st.columns(2)
            if left.button("Mark public", key="public", disabled=entity.is_public):
                act(lambda: service.mark_public(entity.id, to_global), "Marked public.")
            if right.button("Mark private", key="private", disabled=not entity.is_public):
                act(lambda: service.mark_private(entity.id), "Marked private.")

        with st.expander("Change type or role"):
            types = list(review.ENTITY_TYPES)
            new_type = st.selectbox("Type", types, index=types.index(entity.type) if entity.type in types else 0)
            role = st.text_input("Role", value=entity.role or "", help="investor, beneficiary, public_staff, …")
            if st.button("Apply type", key="type"):
                act(lambda: service.change_type(entity.id, new_type, role), "Type changed.")

        with st.expander("Edit fake"):
            value = st.text_input("Fake value", value=group.preview or "", key=f"fake-{entity.id}")
            if st.button("Save fake", key="fake"):
                act(lambda: service.edit_fake(entity.id, value), "Fake updated.")

        with st.expander("Merge or split"):
            others = [e.id for e in vault.entities() if e.id != entity.id and e.type == entity.type
                      and e.is_public == entity.is_public]
            labels = [entity_label(vault, eid) for eid in others]
            target = st.selectbox("Same as", range(len(others)), format_func=lambda i: labels[i])
            if st.button("Merge into it", key="merge", disabled=not others):
                act(lambda: service.merge(entity.id, others[target]), "Merged.")
            alias = st.selectbox("Alias to separate", group.aliases)
            if st.button("Split alias", key="split", disabled=len(group.aliases) < 2):
                act(lambda: f"Split into {service.split(entity.id, alias)}.", "Split.")

        with st.expander("Make rule"):
            rule_form(service, group.surfaces[0] if group.surfaces else "", entity.type, entity.role, "q")


def queue_page(service: review.ReviewService, vault: Vault) -> None:
    groups = service.queue()
    if not groups:
        st.success("Nothing to review.")
        return
    labels = [f"{g.entity.type} · {(g.surfaces or ['(region)'])[0][:40]} · {len(g.occurrences)}× · "
              f"{g.confidence:.2f}" for g in groups]
    if st.session_state.get("group", 0) >= len(groups):
        st.session_state["group"] = 0
    left, middle, right = st.columns([1.3, 2.5, 1.5])
    with left:
        st.markdown(f"**{len(groups)} item(s)**")
        index = st.radio("Items", range(len(groups)), format_func=lambda i: labels[i], key="group",
                         label_visibility="collapsed")
    group = groups[index]
    with middle:
        names = [f"{o['id']} · {o['surface'] or o['type']}" for o in group.occurrences]
        pick = st.selectbox("Occurrence", range(len(names)), format_func=lambda i: names[i])
        show_context(service, group.occurrences[pick], group.preview)
    with right:
        show_actions(service, vault, group)


# -- other pages ------------------------------------------------------------------------------------


def failed_page(ws: workspace.ClientWorkspace, vault: Vault, service: review.ReviewService) -> None:
    failed = service.failed_documents()
    if not failed:
        st.success("No failed documents.")
        return
    for doc in failed:
        with st.container(border=True):
            st.markdown(f"**{doc['path']}**")
            for name, gate in doc["gates"].items():
                if gate["passed"]:
                    continue
                st.markdown(f"- {name}: " + "; ".join(gate["problems"]))
                candidate = service.candidate_path(doc)
                if name == "visual_diff" and candidate is not None:
                    for page_key, region in gate.get("regions", {}).items():
                        page = int(page_key)
                        st.image(review.diff_crop(service.original_path(doc["doc_id"]), candidate, page, region,
                                                  gate.get("dpi", 150)),
                                 caption=f"page {page + 1}: original (left), output with changes in red (right)")
                        if st.button(f"Accept page {page + 1} as it is", key=f"ov-{doc['doc_id']}-{page}"):
                            act(lambda d=doc, pg=page: service.override_gate(d["doc_id"], "visual_diff", pg + 1)
                                and apply_ready(ws, vault, service), "Override recorded.")
                elif name == "structural_diff":
                    if st.button("Accept structure as it is", key=f"ov-{doc['doc_id']}-structure"):
                        act(lambda d=doc: service.override_gate(d["doc_id"], "structural_diff")
                            and apply_ready(ws, vault, service), "Override recorded.")
    st.info("Fix the cause (edit the fake, add the missed value, change a type, or add an allow rule) and apply "
            "again, or accept a visual or structural difference for this exact output. The leak scan has no override.")
    if st.button("Apply again", type="primary"):
        act(lambda: apply_ready(ws, vault, service), "Applied.")


def add_page(service: review.ReviewService) -> None:
    st.markdown("Add a private value the detectors missed. Every occurrence in this client's documents is "
                "found and replaced.")
    with st.form("add"):
        text = st.text_input("Value, exactly as it appears")
        types = [t for t in review.ENTITY_TYPES if t != "organization"]
        type = st.selectbox("Type", types)
        role = st.text_input("Role (optional)")
        if st.form_submit_button("Add", type="primary"):
            def run() -> str:
                entity_id, found = service.add_span(text, type, role or None)
                return f"Added {entity_id}: {found} new occurrence(s)."
            act(run, "Added.")


def rule_form(service: review.ReviewService, pattern: str, type: str | None, role: str | None, key: str) -> None:
    with st.form(f"rule-{key}"):
        text = st.text_input("Pattern", value=pattern)
        kind = st.selectbox("Match", rules_mod.PATTERN_KINDS)
        action = st.selectbox("Action", rules_mod.ACTIONS,
                              help="public: keep everywhere · private: replace everywhere · allow: not sensitive "
                                   "here, also ignored by the re-detection gate")
        types = [None, *review.ENTITY_TYPES]
        entity_type = st.selectbox("Type", types, index=types.index(type) if type in types else 0)
        role_text = st.text_input("Role", value=role or "")
        scope = st.checkbox("Global (public rules only)")
        if st.form_submit_button("Add rule"):
            act(lambda: service.add_rule(text, action, kind, entity_type, role_text or None,
                                         "global" if scope else "client"), "Rule added.")


def rules_page(service: review.ReviewService) -> None:
    rules = service.rules()
    if rules:
        st.dataframe(pd.DataFrame([{"scope": r.scope, "id": r.id, "action": r.action, "match": r.pattern_kind,
                                    "pattern": r.pattern, "type": r.entity_type, "role": r.role} for r in rules]),
                     width="stretch", hide_index=True)
        client_ids = [r.id for r in rules if r.scope == "client"]
        if client_ids:
            rule_id = st.selectbox("Client rule", client_ids)
            if st.button("Delete rule"):
                act(lambda: service.delete_rule(rule_id), "Rule deleted. Run `anon detect` to re-evaluate.")
    else:
        st.info("No rules yet.")
    st.markdown("**New rule**")
    rule_form(service, "", None, None, "page")


def map_page(vault: Vault) -> None:
    rows = []
    for entity in vault.entities():
        if entity.type == "signature":
            continue
        rows.append({"entity": entity.id, "type": entity.type, "public": entity.is_public, "role": entity.role,
                     "aliases": " | ".join(vault.aliases(entity.id)),
                     "fake": vault.get_fake(entity.id) or ("" if entity.is_public else "(from name tokens)")})
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)


# -- main -------------------------------------------------------------------------------------------


def main() -> None:
    st.set_page_config(page_title="anon review", layout="wide")
    client = os.environ.get(CLIENT_ENV)
    try:
        ws = workspace.resolve_client(client)
        vault = Vault.open(ws.vault_path, keys.vault_key(ws.name), actor="review-app")
    except (*ERRORS, keys.MissingSecretError) as exc:
        st.error(str(exc))
        return
    try:
        service = review.ReviewService(ws, vault)
        with st.sidebar:
            st.markdown(f"### Client: `{ws.name}`")
            st.warning("Original values are shown. Do not screenshot or paste them into AI tools.")
            page = st.radio("View", PAGES, key="page")
            st.markdown("**Documents**")
            for state, count in sorted(vault.document_states().items()):
                st.markdown(f"- {state}: {count}")
            if st.button("Apply approved documents"):
                act(lambda: apply_ready(ws, vault, service), "Applied.")
        flash()
        if page == "Queue":
            queue_page(service, vault)
        elif page == "Failed documents":
            failed_page(ws, vault, service)
        elif page == "Add missed value":
            add_page(service)
        elif page == "Rules":
            rules_page(service)
        else:
            map_page(vault)
    finally:
        vault.close()


main()
