"""End to end on the synthetic client: ingest, detect, review, apply, verify."""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path

import pikepdf
import pytest
from pypdf import PdfReader
from typer.testing import CliRunner

from anon import cli, keys, verify, workspace
from anon.vault import Vault
from fixtures.synth import build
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
    return src


def originals(src: Path) -> list[str]:
    return [str(p) for p in sorted(src.iterdir()) if p.suffix != ".json"]


def run_all(src: Path, files: list[str] | None = None) -> workspace.ClientWorkspace:
    invoke("ingest", *(files or originals(src)))
    invoke("detect")
    invoke("review", "accept", "--all")
    invoke("apply")
    return workspace.client_workspace("acme")


def output_text(path: Path) -> str:
    """Text as a reader extracts it (blocks joined with layout separators), then every other layer."""
    fmt = {".pdf": "pdf", ".xlsx": "xlsx", ".csv": "csv"}[path.suffix]
    ir = verify.extract(path, fmt)
    blocks = "\n".join(ir.block_text(b)[0] for b in ir.blocks)
    return blocks + "\n" + verify.readable_layers(path, fmt)


def test_all_documents_verified_and_private_values_gone(synthetic: Path) -> None:
    ws = run_all(synthetic)
    outputs = sorted(ws.output.iterdir())
    assert len(outputs) == 5
    manifest = json.loads((synthetic / "manifest.json").read_text())
    for name, values in manifest["files"].items():
        out = ws.output / name
        text = output_text(out)
        for value in values["private"]:
            assert value not in text, f"{value!r} leaked into {out.name}"
        for value in values["public"]:
            assert value in text, f"public {value!r} missing from {out.name}"
    assert "verified" in invoke("status")


def test_fakes_are_consistent_across_formats(synthetic: Path) -> None:
    ws = run_all(synthetic)
    manifest = json.loads((synthetic / "manifest.json").read_text())
    first = manifest["investors"][0]

    pdf_text = output_text(ws.output / "capital_call_1.pdf")
    fake_name = re.search(r"To: (.+)", pdf_text).group(1).strip()
    fake_surname = fake_name.split()[-1]
    assert f"Dear {fake_name}, please fund your share" in pdf_text    # bold run inside a regular sentence
    assert f"{fake_surname} Family Trust" in pdf_text
    assert f"{fake_name.split()[0].lower()}.{fake_surname.lower()}@gmail.com" in pdf_text
    assert PdfReader(ws.output / "capital_call_1.pdf").metadata["/Author"] == fake_name

    csv_text = (ws.output / "transactions.csv").read_text()
    assert fake_name in csv_text
    fake_account = re.search(rf"(\d{{4}}-\d{{6}}),{re.escape(fake_name)}", csv_text).group(1)
    assert f"****{fake_account[-4:]}" in pdf_text

    xlsx = output_text(ws.output / "holdings.xlsx")
    assert fake_name in xlsx and fake_account.replace("-", "") in xlsx
    assert first["given"] not in xlsx


def test_masked_account_links_regardless_of_order(synthetic: Path) -> None:
    pdf_first = [str(synthetic / "capital_call_1.pdf")]
    ws = run_all(synthetic, pdf_first)
    invoke("ingest", str(synthetic / "transactions.csv"))
    invoke("detect")
    invoke("apply")
    pdf_text = output_text(ws.output / "capital_call_1.pdf")
    csv_text = (ws.output / "transactions.csv").read_text()
    masked_tail = re.search(r"\*\*\*\*(\d{4})", pdf_text).group(1)
    first_account = csv_text.splitlines()[1].split(",")[1]
    assert first_account.endswith(masked_tail)


def test_signature_removed_line_and_label_kept(synthetic: Path) -> None:
    ws = run_all(synthetic)
    with pikepdf.open(ws.output / "capital_call_1.pdf") as pdf:
        ops = [str(i.operator) for i in pikepdf.parse_content_stream(pdf.pages[0])]
    assert "c" not in ops            # the Bezier ink strokes are gone
    assert ops.count("l") == 1       # the signature line stays
    assert "Acknowledged by:" in output_text(ws.output / "capital_call_1.pdf")


def test_xlsx_keeps_chart_and_untouched_parts(synthetic: Path) -> None:
    ws = run_all(synthetic)
    with zipfile.ZipFile(synthetic / "holdings.xlsx") as a, zipfile.ZipFile(ws.output / "holdings.xlsx") as b:
        assert a.namelist() == b.namelist()
        changed = [n for n in a.namelist() if a.read(n) != b.read(n)]
    assert any(n.startswith("xl/charts/") for n in b.namelist())
    assert set(changed) <= {"xl/worksheets/sheet1.xml", "docProps/core.xml", "xl/comments/comment1.xml"}


def test_pending_items_block_apply(synthetic: Path) -> None:
    invoke("ingest", *originals(synthetic))
    invoke("detect")
    assert "signature" in invoke("review", "list")
    result = runner.invoke(cli.app, ["apply"])
    assert result.exit_code == 0
    ws = workspace.client_workspace("acme")
    assert not any(p.suffix == ".pdf" for p in ws.output.iterdir())


def test_rejected_item_is_kept_as_reviewed(synthetic: Path) -> None:
    invoke("ingest", str(synthetic / "capital_call_1.pdf"))
    invoke("detect")
    with Vault.open(workspace.client_workspace("acme").vault_path, keys.vault_key("acme")) as vault:
        email = next(o for o in vault.occurrences() if o["type"] == "email")
    invoke("review", "reject", str(email["id"]))
    invoke("review", "accept", "--all")
    invoke("apply")
    assert email["surface"] in output_text(workspace.client_workspace("acme").output / "capital_call_1.pdf")


def test_unreviewed_leak_fails_the_gate(synthetic: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If a rewriter silently skipped a value, the leak scan must stop the file."""
    from anon.adapters import csv as csv_adapter

    monkeypatch.setattr(csv_adapter, "rewrite", lambda src, dst, values: dst.write_bytes(src.read_bytes()))
    invoke("ingest", str(synthetic / "transactions.csv"))
    invoke("detect")
    result = runner.invoke(cli.app, ["apply"])
    assert result.exit_code == 1
    assert "leak_scan" in result.output
    assert not (workspace.client_workspace("acme").output / "transactions.csv").exists()


def test_ingest_refuses_document_of_another_client(synthetic: Path) -> None:
    invoke("ingest", str(synthetic / "transactions.csv"))
    invoke("init", "globex")
    result = runner.invoke(cli.app, ["ingest", "--client", "globex", str(synthetic / "transactions.csv")])
    assert result.exit_code == 1
    assert "belongs to client 'acme'" in result.output


def test_ingest_rejects_xls(tmp_path: Path, synthetic: Path) -> None:
    legacy = tmp_path / "old.xls"
    legacy.write_bytes(b"\xd0\xcf\x11\xe0")
    result = runner.invoke(cli.app, ["ingest", str(legacy)])
    assert result.exit_code == 1
    assert ".xls" in result.output


def test_detect_without_api_key_needs_no_llm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    invoke("init", "acme")
    result = runner.invoke(cli.app, ["detect"])
    assert result.exit_code == 1
    assert "--no-llm" in result.output
    assert runner.invoke(cli.app, ["detect", "--no-llm"]).exit_code == 0
