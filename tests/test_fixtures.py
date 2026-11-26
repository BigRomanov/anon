"""The synthetic fixtures must actually contain every planted value, or later leak tests prove nothing."""

from __future__ import annotations

import csv
import json
import zipfile
from pathlib import Path

import pytest
from pypdf import PdfReader

from fixtures.synth import build


@pytest.fixture(scope="module")
def fixtures_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("synth")
    build(out)
    return out


def _pdf_text(path: Path) -> str:
    reader = PdfReader(path)
    text = "\n".join(page.extract_text() for page in reader.pages)
    meta = " ".join(str(v) for v in (reader.metadata or {}).values())
    return text + "\n" + meta


def _xlsx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        return "\n".join(zf.read(n).decode("utf-8", "replace") for n in zf.namelist() if n.endswith(".xml"))


def _csv_text(path: Path) -> str:
    with path.open(newline="") as fh:
        return "\n".join(",".join(row) for row in csv.reader(fh))


def test_build_is_deterministic(tmp_path: Path, fixtures_dir: Path) -> None:
    build(tmp_path)
    assert (tmp_path / "manifest.json").read_text() == (fixtures_dir / "manifest.json").read_text()
    assert (tmp_path / "transactions.csv").read_bytes() == (fixtures_dir / "transactions.csv").read_bytes()


def test_every_planted_value_is_present(fixtures_dir: Path) -> None:
    manifest = json.loads((fixtures_dir / "manifest.json").read_text())
    readers = {".pdf": _pdf_text, ".xlsx": _xlsx_text, ".csv": _csv_text}
    for name, values in manifest["files"].items():
        path = fixtures_dir / name
        text = readers[path.suffix](path)
        for value in values["private"] + values["public"]:
            assert value in text, f"{value!r} missing from {name}"


def test_pdf_fonts_are_subset_embedded(fixtures_dir: Path) -> None:
    reader = PdfReader(fixtures_dir / "capital_call_1.pdf")
    fonts = reader.pages[0]["/Resources"]["/Font"]
    names = [fonts[key].get_object()["/BaseFont"] for key in fonts]
    assert any("+" in str(name) for name in names)


def test_pdf_metadata_holds_investor_name(fixtures_dir: Path) -> None:
    manifest = json.loads((fixtures_dir / "manifest.json").read_text())
    first = manifest["investors"][0]
    author = PdfReader(fixtures_dir / "capital_call_1.pdf").metadata["/Author"]
    assert author == f"{first['given']} {first['surname']}"


def test_xlsx_has_chart_comment_and_numeric_account(fixtures_dir: Path) -> None:
    with zipfile.ZipFile(fixtures_dir / "holdings.xlsx") as zf:
        names = zf.namelist()
        assert any(n.startswith("xl/charts/") for n in names)
        assert any("comments" in n for n in names)
        sheet = zf.read("xl/worksheets/sheet1.xml").decode()
    manifest = json.loads((fixtures_dir / "manifest.json").read_text())
    account = manifest["investors"][0]["account"].replace("-", "")
    assert f"<v>{account}</v>" in sheet
