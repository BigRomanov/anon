"""Data root, per-client workspaces and the active-client setting.

Client data never lives inside a git repository: the data root defaults to ``~/anon-data`` and can be
overridden with the ``ANON_DATA_ROOT`` environment variable.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DATA_ROOT = Path.home() / "anon-data"
CLIENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
CLIENT_SUBDIRS = ("originals", "output", "work", "reports")

DEFAULT_POLICY = """\
# Client policy overrides. Keys not listed here use the global defaults.
categories:
  person.investor: replace
  person.public_staff: keep
  entity.investing_private: replace
  account_number: replace
  tax_id: replace
  address.private: replace
  contact.private: replace
  dob: replace
  signature: remove
  entity.public: keep
  investment: keep
  amount: keep
  date: keep
thresholds:
  auto_accept: 0.90
  review_below: 0.90
  ignore_below: 0.20
"""


class WorkspaceError(Exception):
    pass


def data_root() -> Path:
    return Path(os.environ.get("ANON_DATA_ROOT", DEFAULT_DATA_ROOT)).expanduser().resolve()


def _inside_git_repo(path: Path) -> Path | None:
    for parent in (path, *path.parents):
        if (parent / ".git").exists():
            return parent
    return None


def ensure_data_root() -> Path:
    root = data_root()
    repo = _inside_git_repo(root)
    if repo is not None:
        raise WorkspaceError(
            f"Data root {root} is inside the git repository {repo}. "
            "Client data must live outside any repository; set ANON_DATA_ROOT elsewhere."
        )
    (root / "clients").mkdir(parents=True, exist_ok=True)
    (root / "global").mkdir(exist_ok=True)
    return root


def validate_client_name(name: str) -> str:
    if not CLIENT_NAME_RE.match(name):
        raise WorkspaceError(
            f"Invalid client name {name!r}: use lowercase letters, digits, '-' or '_' (max 64 chars)."
        )
    return name


@dataclass(frozen=True)
class ClientWorkspace:
    name: str
    root: Path

    @property
    def originals(self) -> Path:
        return self.root / "originals"

    @property
    def output(self) -> Path:
        return self.root / "output"

    @property
    def work(self) -> Path:
        return self.root / "work"

    @property
    def reports(self) -> Path:
        return self.root / "reports"

    @property
    def vault_path(self) -> Path:
        return self.root / "vault.db"

    @property
    def policy_path(self) -> Path:
        return self.root / "policy.yaml"


def client_workspace(name: str) -> ClientWorkspace:
    validate_client_name(name)
    return ClientWorkspace(name=name, root=data_root() / "clients" / name)


def create_client_workspace(name: str) -> ClientWorkspace:
    ensure_data_root()
    ws = client_workspace(name)
    if ws.root.exists():
        raise WorkspaceError(f"Client {name!r} already exists at {ws.root}.")
    ws.root.mkdir()
    for sub in CLIENT_SUBDIRS:
        (ws.root / sub).mkdir()
    ws.policy_path.write_text(DEFAULT_POLICY)
    return ws


def list_clients() -> list[str]:
    clients_dir = data_root() / "clients"
    if not clients_dir.exists():
        return []
    return sorted(p.name for p in clients_dir.iterdir() if (p / "vault.db").exists())


def _config_path() -> Path:
    return data_root() / "config.toml"


def get_active_client() -> str | None:
    path = _config_path()
    if not path.exists():
        return None
    return tomllib.loads(path.read_text()).get("active_client")


def set_active_client(name: str) -> None:
    ws = client_workspace(name)
    if not ws.vault_path.exists():
        raise WorkspaceError(f"Client {name!r} does not exist. Run `anon init {name}` first.")
    ensure_data_root()
    _config_path().write_text(f'active_client = "{name}"\n')


def resolve_client(explicit: str | None) -> ClientWorkspace:
    """Return the workspace for ``explicit`` or, if None, the active client."""
    name = explicit or get_active_client()
    if name is None:
        raise WorkspaceError("No active client. Run `anon use <client>` or pass --client.")
    ws = client_workspace(name)
    if not ws.vault_path.exists():
        raise WorkspaceError(f"Client {name!r} does not exist. Run `anon init {name}` first.")
    return ws
