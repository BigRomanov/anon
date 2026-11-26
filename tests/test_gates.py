from __future__ import annotations

from pathlib import Path

from anon import verify
from fixtures.synth import build


def test_leak_scan_catches_original_document(tmp_path: Path) -> None:
    build(tmp_path)
    aliases = [("e1", "person", "Megan Smith", "megan smith"),
               ("e2", "account_id", "8860901913", "8860901913")]
    for name, fmt in (("capital_call_1.pdf", "pdf"), ("holdings.xlsx", "xlsx"), ("transactions.csv", "csv")):
        result = verify.leak_scan(tmp_path / name, fmt, aliases, public=[])
        assert not result.passed, name


def test_leak_scan_finds_ids_with_other_separators(tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    path.write_text("acct\n8860 901 913\n")
    result = verify.leak_scan(path, "csv", [("e", "account_id", "8860-901913", "8860901913")], public=[])
    assert not result.passed


def test_leak_scan_ignores_public_names(tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    path.write_text("fund\nSmith Capital Partners IV\n")
    result = verify.leak_scan(path, "csv", [("e", "person", "Smith", "smith")], public=["Smith Capital Partners IV"])
    assert result.passed
