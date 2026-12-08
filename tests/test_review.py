"""Phase 3: the review queue, reviewer actions and rules, end to end on the synthetic client."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from anon import cli, keys, pipeline, review, rules, verify, workspace
from anon.fakes.render import FakeFactory
from anon.vault import Vault
from fixtures.synth import BENEFICIARY, STAFF, build
from stub_llm import StubClassifier

runner = CliRunner()


def invoke(*args: str) -> str:
    result = runner.invoke(cli.app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


@pytest.fixture
def synthetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    src = tmp_path / "synthetic"
    build(src)
    monkeypatch.setattr(cli, "_classifier", lambda ws, no_llm: StubClassifier(src / "manifest.json"))
    invoke("init", "acme")
    invoke("ingest", *[str(p) for p in sorted(src.iterdir()) if p.suffix != ".json"])
    invoke("detect")
    return src


@pytest.fixture
def session(synthetic: Path):
    ws = workspace.client_workspace("acme")
    vault = Vault.open(ws.vault_path, keys.vault_key("acme"))
    yield review.ReviewService(ws, vault), vault
    vault.close()


def apply_all(service: review.ReviewService, vault: Vault) -> dict[str, bool]:
    factory = FakeFactory(vault, service.secret)
    return {doc["path"]: pipeline.apply_document(service.ws, vault, doc, factory, service.policy).passed
            for doc in vault.documents() if doc["state"] in ("approved", "failed", "stale")}


def text_of(path: Path) -> str:
    ir = verify.extract(path, pipeline.FORMATS[path.suffix])
    blocks = "\n".join(ir.block_text(b)[0] for b in ir.blocks)
    return blocks + "\n" + verify.readable_layers(path, pipeline.FORMATS[path.suffix])


def group_for(service: review.ReviewService, surface: str) -> review.Group:
    return next(g for g in service.queue() if surface in g.surfaces)


# -- the exit criterion: a full synthetic client through review ---------------------------------------


def test_full_client_through_review(session, synthetic: Path) -> None:
    service, vault = session
    groups = service.queue()
    staff = group_for(service, STAFF)
    assert len(staff.documents) == 3                      # one decision covers all three PDFs
    assert staff.preview and staff.preview != STAFF
    assert {g.entity.type for g in groups} == {"person", "signature", "ein"}   # trust EINs: regex below 0.90
    assert sum(g.entity.type == "signature" for g in groups) == 3

    service.mark_public(staff.entity.id, add_to_global=True)
    entity_id, found = service.add_span(BENEFICIARY, "person", "beneficiary")
    assert found == 2                                     # the PDF line and the spreadsheet comment
    assert service.accept_all() == 6                      # signatures and EINs
    assert service.queue() == []

    assert all(apply_all(service, vault).values())
    assert set(vault.document_states()) == {"verified"}
    out = service.ws.output
    pdf, xlsx = text_of(out / "capital_call_1.pdf"), text_of(out / "holdings.xlsx")
    assert BENEFICIARY not in pdf and BENEFICIARY not in xlsx
    assert f"Prepared by: {STAFF}" in pdf
    assert [r.pattern for r in rules.load_global()] == [STAFF]


def test_global_public_list_carries_to_another_client(session, synthetic: Path, tmp_path: Path) -> None:
    service, _ = session
    service.mark_public(group_for(service, STAFF).entity.id, add_to_global=True)

    other = tmp_path / "beta.csv"
    other.write_text(f"Contact,Investor\n{STAFF},Rhea Vance\n")
    invoke("init", "beta")
    invoke("ingest", "--client", "beta", str(other))
    invoke("detect", "--client", "beta", "--no-llm")
    with Vault.open(workspace.client_workspace("beta").vault_path, keys.vault_key("beta")) as vault:
        staff = [o for o in vault.occurrences() if o["surface"] == STAFF]
    assert staff and all(o["action"] == "keep" and o["status"] == "auto" for o in staff)


def test_preview_writes_nothing_to_the_vault(session) -> None:
    service, vault = session
    before = (vault.token_map(), vault.fake_values())
    assert group_for(service, STAFF).preview
    assert (vault.token_map(), vault.fake_values()) == before


def test_reject_keeps_value_and_document_verifies(session) -> None:
    service, vault = session
    service.decide_entity(group_for(service, STAFF).entity.id, accept=False)
    service.accept_all()
    assert all(apply_all(service, vault).values())
    assert STAFF in text_of(service.ws.output / "capital_call_2.pdf")


# -- individual actions ----------------------------------------------------------------------------------


def test_change_type_recomputes_policy(session) -> None:
    service, vault = session
    staff = group_for(service, STAFF)
    service.change_type(staff.entity.id, "person", role="public_staff")
    occs = vault.occurrences(entity_id=staff.entity.id)
    assert {(o["action"], o["status"]) for o in occs} == {("keep", "accepted")}
    with pytest.raises(review.ReviewError):
        service.change_type(staff.entity.id, "spaceship")


def test_edit_fake_account_checks_format_and_restales(session, synthetic: Path) -> None:
    service, vault = session
    service.mark_public(group_for(service, STAFF).entity.id)
    service.accept_all()
    apply_all(service, vault)
    manifest = json.loads((synthetic / "manifest.json").read_text())
    account = manifest["investors"][0]["account"]
    eid = next(e for e, t, s, _ in vault.private_aliases_with_types() if t == "account_id" and s == account)

    with pytest.raises(review.ReviewError, match="letters and digits"):
        service.edit_fake(eid, "123")
    with pytest.raises(review.ReviewError, match="equals the original"):
        service.edit_fake(eid, account)
    service.edit_fake(eid, "9999-000001")
    assert vault.get_fake(eid) == "9999000001"
    assert vault.document_states().get("stale")

    assert all(apply_all(service, vault).values())
    assert "9999-000001" in (service.ws.output / "transactions.csv").read_text()
    assert "****0001" in text_of(service.ws.output / "capital_call_1.pdf")


def test_edit_fake_name_overrides_tokens_everywhere(session, synthetic: Path) -> None:
    service, vault = session
    investor = json.loads((synthetic / "manifest.json").read_text())["investors"][0]
    name = f"{investor['given']} {investor['surname']}"
    eid = next(e for e, t, s, _ in vault.private_aliases_with_types() if t == "person" and s == name)

    with pytest.raises(review.ReviewError, match="one fake word"):
        service.edit_fake(eid, "Prince")
    service.edit_fake(eid, "Rowan Ashby")
    service.mark_public(group_for(service, STAFF).entity.id)
    service.accept_all()
    assert all(apply_all(service, vault).values())
    out = service.ws.output
    assert "Rowan Ashby" in (out / "transactions.csv").read_text()
    pdf = text_of(out / "capital_call_1.pdf")
    assert "To: Rowan Ashby" in pdf and "Ashby Family Trust" in pdf and "rowan.ashby@gmail.com" in pdf


def test_merge_and_split(session) -> None:
    service, vault = session
    persons = [e for e in vault.entities() if e.type == "person" and not e.is_public]
    a, b = persons[0], persons[1]
    alias_b = vault.aliases(b.id)[0]
    service.merge(b.id, a.id)
    assert alias_b in vault.aliases(a.id)
    assert vault.get_entity(b.id).status == "merged"

    new_id = service.split(a.id, alias_b)
    assert vault.aliases(new_id) == [alias_b]
    assert all(o["status"] == "pending" for o in vault.occurrences(entity_id=new_id))
    with pytest.raises(review.ReviewError):
        service.merge(new_id, next(e.id for e in vault.entities() if e.type == "account_id"))


def test_add_span_refuses_public_types(session) -> None:
    service, _ = session
    with pytest.raises(review.ReviewError):
        service.add_span("Some Fund LP", "organization")
    with pytest.raises(review.ReviewError):
        service.add_span("ab", "person")


# -- rules -----------------------------------------------------------------------------------------------


def test_private_rule_finds_value_everywhere(session) -> None:
    service, vault = session
    summary = service.add_rule(BENEFICIARY, "private", entity_type="person", role="beneficiary")
    assert "2 new occurrence" in summary
    found = [o for o in vault.occurrences() if o["surface"] == BENEFICIARY]
    assert len(found) == 2 and {o["detector"] for o in found} <= {"rule", "vault"}
    assert len({o["entity_id"] for o in found}) == 1


def test_public_rule_marks_matching_entities(session) -> None:
    service, vault = session
    eid = group_for(service, STAFF).entity.id
    service.add_rule(STAFF, "public", entity_type="person", role="public_staff")
    assert vault.get_entity(eid).is_public
    assert all(o["action"] == "keep" for o in vault.occurrences(entity_id=eid))
    assert not any(STAFF in g.surfaces for g in service.queue())


def test_rule_validation() -> None:
    with pytest.raises(rules.RuleError):
        rules.validate(rules.Rule("Jane Doe", action="private", scope="global", entity_type="person"))
    with pytest.raises(rules.RuleError):
        rules.validate(rules.Rule("Jane", action="private"))          # no type
    with pytest.raises(rules.RuleError):
        rules.validate(rules.Rule("[unclosed", pattern_kind="regex"))
    with pytest.raises(rules.RuleError):
        rules.validate(rules.Rule("a*", pattern_kind="regex"))          # matches empty text
    rules.validate(rules.Rule("Purchase Price", action="allow"))


def test_normalized_rule_ignores_punctuation_and_case() -> None:
    matcher = rules.RuleMatcher([rules.Rule("Northbridge Fund Services", "normalized")])
    found = list(matcher.detect("b", "c/o NORTHBRIDGE FUND-SERVICES, Boston"))
    assert [d.text for d in found] == ["NORTHBRIDGE FUND-SERVICES"]
    assert found[0].is_public and found[0].detector == "rule"


def test_allow_rule_exempts_phrase_from_redetection_only(tmp_path: Path) -> None:
    path = tmp_path / "t.csv"
    path.write_text("Item,Amount\nPurchase Price,100\n")
    allow = rules.RuleMatcher([rules.Rule("Purchase Price", action="allow")])
    assert not verify.redetect(path, "csv", set(), ["price"], [], set()).passed
    assert verify.redetect(path, "csv", set(), ["price"], [], set(), allow.allowed_phrases).passed
    # The leak scan has no override: a full private alias is still a leak.
    aliases = [("ent_1", "person", "Purchase Price", "purchase price")]
    assert not verify.leak_scan(path, "csv", aliases, []).passed


# -- CLI -------------------------------------------------------------------------------------------------


def test_cli_review_flow(synthetic: Path) -> None:
    listing = invoke("review", "list")
    staff_line = next(line for line in listing.splitlines() if STAFF in line)
    entity_id = staff_line.split()[0]
    assert "public" in invoke("review", "public", entity_id, "--global")
    assert "2 new occurrence" in invoke("review", "add", BENEFICIARY, "--type", "person")
    invoke("rules", "add", "Purchase Price", "--action", "allow")
    assert "Purchase Price" in invoke("rules", "list")
    invoke("review", "accept", "--all")
    invoke("apply")
    assert "Nothing to review." in invoke("review", "list")
    assert set(invoke("status").split()) >= {"verified", "5"}

    result = runner.invoke(cli.app, ["review", "type", entity_id, "spaceship"])
    assert result.exit_code == 1


def test_review_without_subcommand_launches_local_app(synthetic: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(cli.ui, "launch", lambda client, port: calls.append((client, port)) or 0)
    invoke("review")
    assert calls == [("acme", 8501)]
    command = cli.ui.command(8501)
    assert command[command.index("--server.address") + 1] == "127.0.0.1"
    assert command[command.index("--browser.gatherUsageStats") + 1] == "false"


# -- app -------------------------------------------------------------------------------------------------


def test_review_app_renders_queue_and_accepts(synthetic: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from streamlit.testing.v1 import AppTest

    from anon import ui

    ws = workspace.client_workspace("acme")
    with Vault.open(ws.vault_path, keys.vault_key("acme")) as vault:
        count = len(review.ReviewService(ws, vault).queue(with_preview=False))
    monkeypatch.setenv(ui.CLIENT_ENV, "acme")
    app = AppTest.from_file(str(ui.APP), default_timeout=60).run()
    assert not app.exception
    assert any(f"{count} item(s)" in m.value for m in app.markdown)
    app.button(key="accept").click().run()
    assert not app.exception
    assert any("Accepted" in s.value for s in app.success)
    assert any(f"{count - 1} item(s)" in m.value for m in app.markdown)

    for page in review_app_pages():
        app.sidebar.radio(key="page").set_value(page).run()
        assert not app.exception, page


def review_app_pages() -> list[str]:
    from anon.ui.app import PAGES
    return list(PAGES)


def test_page_crop_outlines_the_span(session) -> None:
    service, vault = session
    occ = next(o for o in vault.occurrences() if o["surface"] == STAFF)
    ctx = service.context(occ)
    assert ctx.page == 0 and ctx.bbox is not None and ctx.match == STAFF
    image = review.page_crop(service.original_path(occ["doc_id"]), ctx.page, ctx.bbox)
    assert 100 < image.width < 1300 and 50 < image.height < 1700
    red = sum(1 for px in image.get_flattened_data() if px[0] > 200 and px[1] < 60 and px[2] < 60)
    assert red > 50


def test_spreadsheet_context_shows_neighbouring_cells(session) -> None:
    service, vault = session
    doc = next(d for d in vault.documents() if d["path"] == "holdings.xlsx")
    occ = next(o for o in vault.occurrences(doc["doc_id"]) if o["type"] == "investing_entity")
    ctx = service.context(occ)
    r, c = ctx.highlight
    assert ctx.grid[r][c] == occ["surface"]
    assert "Investing entity" in [cell for row in ctx.grid for cell in row]
    assert re.fullmatch(r"[A-Z]+", ctx.grid_cols[c])


def test_vault_migrates_from_v2(tmp_path: Path, secret) -> None:
    path = tmp_path / "v.db"
    keys.create_client_secrets("mig")
    vault = Vault.create(path, keys.vault_key("mig"), "mig")
    vault._conn.execute("ALTER TABLE rules DROP COLUMN entity_type")
    vault._conn.execute("ALTER TABLE rules DROP COLUMN role")
    vault._conn.execute("DROP TABLE gate_overrides")
    vault._conn.execute("UPDATE meta SET value = '2' WHERE key = 'schema_version'")
    vault._conn.commit()
    vault.close()
    with Vault.open(path, keys.vault_key("mig")) as vault:
        rule_id = vault.add_rule("Acme Holdings", "exact", "private", "investing_entity", None)
        assert vault.rules()[0]["id"] == rule_id and vault.meta("schema_version") == "4"
        assert vault.gate_overrides("doc_x", "sha") == {}
