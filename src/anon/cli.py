"""Command-line entry point: ``anon <command>``."""

from __future__ import annotations

from typing import Annotated

import typer

from anon import keys, workspace
from anon.vault import Vault, VaultError

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Document anonymizer.")

ClientOption = Annotated[str | None, typer.Option("--client", "-c", help="Override the active client.")]


def _fail(message: str) -> None:
    typer.secho(message, fg=typer.colors.RED, err=True)
    raise typer.Exit(1)


def _banner(client: str) -> None:
    typer.secho(f"[client: {client}]", fg=typer.colors.CYAN, err=True)


def open_vault(ws: workspace.ClientWorkspace) -> Vault:
    return Vault.open(ws.vault_path, keys.vault_key(ws.name), actor="cli")


@app.command()
def init(client: Annotated[str, typer.Argument(help="Client name, e.g. acme-family-office.")]) -> None:
    """Create a client workspace, its encrypted vault and its keychain secrets."""
    try:
        ws = workspace.create_client_workspace(client)
        keys.create_client_secrets(client)
        Vault.create(ws.vault_path, keys.vault_key(client), client).close()
    except (workspace.WorkspaceError, VaultError) as exc:
        _fail(str(exc))
    if workspace.get_active_client() is None:
        workspace.set_active_client(client)
    typer.echo(f"Created client {client!r} at {ws.root}")


@app.command()
def clients() -> None:
    """List clients on this machine; the active one is marked with *."""
    active = workspace.get_active_client()
    names = workspace.list_clients()
    if not names:
        typer.echo("No clients yet. Run `anon init <client>`.")
    for name in names:
        typer.echo(f"{'*' if name == active else ' '} {name}")


@app.command()
def use(client: Annotated[str, typer.Argument(help="Client to make active.")]) -> None:
    """Set the active client."""
    try:
        workspace.set_active_client(client)
    except workspace.WorkspaceError as exc:
        _fail(str(exc))
    typer.echo(f"Active client: {client}")


@app.command()
def status(client: ClientOption = None) -> None:
    """Show document counts per state for the client."""
    try:
        ws = workspace.resolve_client(client)
        _banner(ws.name)
        with open_vault(ws) as vault:
            states = vault.document_states()
    except (workspace.WorkspaceError, VaultError, keys.MissingSecretError) as exc:
        _fail(str(exc))
    if not states:
        typer.echo("No documents yet.")
    for state, count in sorted(states.items()):
        typer.echo(f"{state:>14}  {count}")


if __name__ == "__main__":
    app()
