"""Phase 4: width fitting, segment rewriting, fallback font, visual diff gate and its overrides."""

from __future__ import annotations

import json
from pathlib import Path

import pikepdf
import pytest
from typer.testing import CliRunner

from anon import cli, keys, pipeline, review, verify, workspace
from anon.adapters import pdf as pdf_adapter
from anon.fakes.render import FakeFactory, width_score
from anon.vault import Vault
from fixtures.fidelity import NAME, build_fidelity, build_tiny_subset

runner = CliRunner()


def invoke(*args: str) -> str:
    result = runner.invoke(cli.app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def page_text(path: Path) -> str:
    ir = pdf_adapter.extract(path, "d")
    return "\n".join(ir.block_text(b)[0] for b in ir.blocks)


def edits_for(path: Path, old: str, new: str) -> dict:
    """Edits replacing every occurrence of ``old`` inside single spans."""
    out = {}
    for span in pdf_adapter.extract(path, "d").spans:
        if span.loc.kind == "pdf" and old in span.text:
            a = span.text.index(old)
            out[span.id] = (span.loc, [(a, a + len(old), new)])
    return out


def gate(src: Path, dst: Path, regions: list[pdf_adapter.Region]) -> verify.GateResult:
    allowed: dict[int, list] = {}
    for r in regions:
        allowed.setdefault(r.page, []).append(r.bbox)
    return verify.visual_diff(src, dst, allowed)


@pytest.fixture
def fidelity_pdf(tmp_path: Path) -> Path:
    path = tmp_path / "fidelity.pdf"
    build_fidelity(path)
    return path


# -- rewriter --------------------------------------------------------------------------------------------


def test_similar_width_fake_passes_visual_diff_in_every_layout(fidelity_pdf: Path, tmp_path: Path) -> None:
    out = tmp_path / "out.pdf"
    regions = pdf_adapter.rewrite(fidelity_pdf, out, edits_for(fidelity_pdf, NAME, "Hattie Quill"), [], {})
    assert len(regions) == 7                   # TJ, ', ", scaled Tm, form XObject, rotated CTM, rotated page
    text = page_text(out)
    assert NAME not in text and text.count("Hattie Quill") == 7
    for unchanged in ("Investor: ", ", account on file since 2019.", "Line one stays", " - scaled text",
                      "(form)", " rotated", ", with more text"):
        assert unchanged in text
    result = gate(fidelity_pdf, out, regions)
    assert result.passed, result.problems
    assert all(r.overflow_pt <= verify.BOX_PAD_PT for r in regions)
    assert any(r.scale != 1.0 for r in regions)                 # fitted, not drawn at natural width


def test_unchanged_text_keeps_bytes_and_kerning(fidelity_pdf: Path, tmp_path: Path) -> None:
    out = tmp_path / "out.pdf"
    pdf_adapter.rewrite(fidelity_pdf, out, edits_for(fidelity_pdf, NAME, "Hattie Quill"), [], {})
    with pikepdf.open(fidelity_pdf) as a, pikepdf.open(out) as b:
        resource = next(iter(a.pages[0].Resources.Font.keys()))
        font = pdf_adapter.load_font(resource, a.pages[0].Resources.Font[resource])
        ops = list(pikepdf.parse_content_stream(b.pages[0]))
    shown = [font.decode(bytes(x)) for op in ops if str(op.operator) == "TJ" for x in op.operands[0]
             if isinstance(x, pikepdf.String)]
    assert "Investor: " in shown and ", account on file since 2019." in shown
    # Word spacing, character spacing and scaling set before the edited operators are restored after them.
    names = [str(op.operator) for op in ops]
    assert names.count("Tz") % 2 == 0 and "'" not in names and '"' not in names


def test_much_wider_fake_overflows_and_fails_visual_diff(fidelity_pdf: Path, tmp_path: Path) -> None:
    out = tmp_path / "out.pdf"
    regions = pdf_adapter.rewrite(fidelity_pdf, out, edits_for(fidelity_pdf, NAME, "Maximiliana Featherstonehaugh"),
                                  [], {})
    assert all(r.scale == pdf_adapter.TZ_RANGE[0] or r.scale == pdf_adapter.TZ_RANGE[1] for r in regions)
    assert any(r.overflow_pt > 10 for r in regions)
    result = gate(fidelity_pdf, out, regions)
    assert not result.passed
    assert 0 in result.details["pages"] and "0" in result.details["regions"]


def test_fit_stays_within_design_limits() -> None:
    factor, dc, rest = pdf_adapter.fit(target=100.0, natural=101.0, chars=10, th=1.0)
    assert factor == pytest.approx(100 / 101) and dc == 0 and rest == pytest.approx(0)
    factor, dc, rest = pdf_adapter.fit(target=100.0, natural=80.0, chars=10, th=1.0)
    assert factor == pdf_adapter.TZ_RANGE[1] and dc == pdf_adapter.MAX_TC and rest > 0
    assert pdf_adapter.fit(target=100.0, natural=100.0, chars=10, th=1.0) == (1.0, 0.0, 0.0)


def test_visual_diff_catches_an_unplanned_change(fidelity_pdf: Path, tmp_path: Path) -> None:
    out = tmp_path / "out.pdf"
    # Replace the name but declare no allowed region: every changed pixel is unplanned.
    pdf_adapter.rewrite(fidelity_pdf, out, edits_for(fidelity_pdf, NAME, "Hattie Quill"), [], {})
    assert not verify.visual_diff(fidelity_pdf, out, {}).passed
    assert verify.visual_diff(fidelity_pdf, fidelity_pdf, {}).passed


def test_output_is_deterministic(fidelity_pdf: Path, tmp_path: Path) -> None:
    edits = edits_for(fidelity_pdf, NAME, "Hattie Quill")
    pdf_adapter.rewrite(fidelity_pdf, tmp_path / "a.pdf", edits, [], {})
    pdf_adapter.rewrite(fidelity_pdf, tmp_path / "b.pdf", edits, [], {})
    assert (tmp_path / "a.pdf").read_bytes() == (tmp_path / "b.pdf").read_bytes()


def test_width_score_prefers_similar_width_in_every_font() -> None:
    regular = {c: 600.0 for c in "abcdefghijklmnopqrstuvwxyz"} | {"m": 900.0, "i": 300.0}
    bold = {c: 650.0 for c in "abcdefghijklmnopqrstuvwxyz"} | {"m": 950.0, "i": 320.0}
    score = width_score("mia", [regular, bold])
    assert score("mia") == 0
    assert score("ima") == 0 and score("aaa") > 0 and score("mmm") > score("aaa")


# -- pipeline --------------------------------------------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path):
    invoke("init", "acme")
    ws = workspace.client_workspace("acme")
    yield ws
    workspace.WorkspaceError  # noqa: B018


def run_with(ws: workspace.ClientWorkspace, files: list[Path], name: str) -> tuple[review.ReviewService, Vault]:
    invoke("ingest", *map(str, files))
    invoke("detect", "--no-llm")
    vault = Vault.open(ws.vault_path, keys.vault_key("acme"))
    service = review.ReviewService(ws, vault)
    service.add_span(name, "person")
    service.accept_all()
    return service, vault


def apply_all(service: review.ReviewService, vault: Vault) -> dict[str, pipeline.ApplyResult]:
    factory = FakeFactory(vault, service.secret)
    return {d["path"]: pipeline.apply_document(service.ws, vault, d, factory, service.policy)
            for d in vault.documents() if d["state"] in ("approved", "failed", "stale")}


def test_fidelity_document_verifies_end_to_end(client, fidelity_pdf: Path) -> None:
    service, vault = run_with(client, [fidelity_pdf], NAME)
    try:
        [result] = apply_all(service, vault).values()
        assert result.passed, result.gates
        assert result.gates["visual_diff"]["passed"]
        report = json.loads((client.reports / f"{result.doc_id}.json").read_text())
        assert report["fitting"]["regions"] == 7 and not report["fitting"]["overflows"]
        assert NAME not in json.dumps(report)
    finally:
        vault.close()


def test_override_applies_to_this_exact_output_only(client, fidelity_pdf: Path) -> None:
    service, vault = run_with(client, [fidelity_pdf], NAME)
    try:
        eid = next(e for e, t, s, _ in vault.private_aliases_with_types() if s == NAME)
        service.edit_fake(eid, "Maximiliana Featherstonehaugh")
        [result] = apply_all(service, vault).values()
        assert not result.passed and not result.gates["visual_diff"]["passed"]
        with pytest.raises(review.ReviewError):
            service.override_gate(result.doc_id, "leak_scan")
        service.override_gate(result.doc_id, "visual_diff")
        [result] = apply_all(service, vault).values()
        assert result.passed and result.gates["visual_diff"]["overridden"]

        service.edit_fake(eid, "Maximiliana Fortescue-Smythe".replace("-", ""))   # new output: override is void
        [result] = apply_all(service, vault).values()
        assert not result.passed
    finally:
        vault.close()


def test_fallback_font_when_subset_cannot_draw_any_fake(client, tmp_path: Path) -> None:
    tiny = tmp_path / "tiny.pdf"
    build_tiny_subset(tiny)
    service, vault = run_with(client, [tiny], "Ulf Qvist")
    try:
        [result] = apply_all(service, vault).values()
        assert result.passed, result.gates
        report = json.loads((client.reports / f"{result.doc_id}.json").read_text())
        [fb] = report["fitting"]["fallbacks"]
        assert fb["fallback"] == "Helvetica"
        text = page_text(result.output)
        assert "Ulf Qvist" not in text and "Qvist" not in text and text.strip()
        with pikepdf.open(result.output) as pdf:
            assert "/AnonFbHelvetica" in pdf.pages[0].Resources.Font
    finally:
        vault.close()


def test_cli_override_command(client, fidelity_pdf: Path) -> None:
    service, vault = run_with(client, [fidelity_pdf], NAME)
    eid = next(e for e, t, s, _ in vault.private_aliases_with_types() if s == NAME)
    service.edit_fake(eid, "Maximiliana Featherstonehaugh")
    vault.close()
    assert runner.invoke(cli.app, ["apply"]).exit_code == 1
    assert runner.invoke(cli.app, ["review", "override", "fidelity.pdf", "leak_scan"]).exit_code == 1
    invoke("review", "override", "fidelity.pdf", "visual_diff", "--page", "1")
    assert runner.invoke(cli.app, ["apply"]).exit_code == 1          # page 2 still differs
    invoke("review", "override", "fidelity.pdf", "visual_diff")
    invoke("apply")
    assert "verified" in invoke("status")


def test_review_app_shows_visual_diff_and_overrides(client, fidelity_pdf: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from streamlit.testing.v1 import AppTest

    from anon import ui

    service, vault = run_with(client, [fidelity_pdf], NAME)
    eid = next(e for e, t, s, _ in vault.private_aliases_with_types() if s == NAME)
    service.edit_fake(eid, "Maximiliana Featherstonehaugh")
    apply_all(service, vault)
    vault.close()

    monkeypatch.setenv(ui.CLIENT_ENV, "acme")
    app = AppTest.from_file(str(ui.APP), default_timeout=90).run()
    app.sidebar.radio(key="page").set_value("Failed documents").run()
    assert not app.exception
    assert sum(e.type == "image" for e in app.main) == 2     # per failing page: original and output side by side
    page_buttons = [b for b in app.button if b.key and b.key.startswith("ov-")]
    assert len(page_buttons) == 2                        # both pages differ
    for page in (0, 1):
        next(b for b in app.button if b.key and b.key.startswith("ov-") and b.key.endswith(f"-{page}")).click().run()
        assert not app.exception
    assert any("verified" in m.value for m in app.sidebar.markdown)
