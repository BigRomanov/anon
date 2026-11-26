from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from anon import keys, workspace
from anon.cli import app
from anon.vault import Vault

runner = CliRunner()


def test_init_creates_workspace_vault_and_secrets(data_root: Path) -> None:
    result = runner.invoke(app, ["init", "acme"])
    assert result.exit_code == 0, result.output
    ws = workspace.client_workspace("acme")
    for sub in ("originals", "output", "work", "reports"):
        assert (ws.root / sub).is_dir()
    assert ws.policy_path.exists()
    with Vault.open(ws.vault_path, keys.vault_key("acme")) as vault:
        assert vault.meta("client") == "acme"
    assert len(keys.hmac_secret("acme")) == 32


def test_first_client_becomes_active_and_use_switches() -> None:
    runner.invoke(app, ["init", "acme"])
    runner.invoke(app, ["init", "globex"])
    assert workspace.get_active_client() == "acme"
    result = runner.invoke(app, ["use", "globex"])
    assert result.exit_code == 0
    assert workspace.get_active_client() == "globex"
    listing = runner.invoke(app, ["clients"]).output
    assert "* globex" in listing and "  acme" in listing


def test_init_twice_fails() -> None:
    runner.invoke(app, ["init", "acme"])
    result = runner.invoke(app, ["init", "acme"])
    assert result.exit_code == 1
    assert "already exists" in result.output


def test_use_unknown_client_fails() -> None:
    result = runner.invoke(app, ["use", "nobody"])
    assert result.exit_code == 1


@pytest.mark.parametrize("name", ["Acme", "../evil", "a b", "", "-x"])
def test_invalid_client_names_rejected(name: str) -> None:
    with pytest.raises(workspace.WorkspaceError):
        workspace.validate_client_name(name)


def test_data_root_inside_git_repo_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setenv("ANON_DATA_ROOT", str(repo / "data"))
    result = runner.invoke(app, ["init", "acme"])
    assert result.exit_code == 1
    assert "inside the git repository" in result.output


def test_status_prints_active_client_banner() -> None:
    runner.invoke(app, ["init", "acme"])
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0
    assert "[client: acme]" in result.output
    assert "No documents yet." in result.output


def test_status_without_active_client_fails() -> None:
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 1
    assert "No active client" in result.output
