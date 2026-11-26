"""Command-line entry point: ``anon <command>``."""

from __future__ import annotations

import os
from collections import defaultdict
from pathlib import Path
from typing import Annotated

import typer

from anon import keys, pipeline, workspace
from anon.detect.llm import OpenAIClassifier
from anon.fakes.render import FakeFactory
from anon.policy import Policy
from anon.vault import Vault, VaultError

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Document anonymizer.")

ClientOption = Annotated[str | None, typer.Option("--client", "-c", help="Override the active client.")]
DocsArgument = Annotated[list[str] | None, typer.Argument(help="Document ids or file names (default: all).")]
NoLlmOption = Annotated[bool, typer.Option("--no-llm", help="Skip the OpenAI classifier (regex, columns, vault only).")]
ERRORS = (workspace.WorkspaceError, VaultError, keys.MissingSecretError, pipeline.PipelineError)

review_app = typer.Typer(help="List and decide review items.", invoke_without_command=True)
app.add_typer(review_app, name="review")
map_app = typer.Typer(help="Inspect the original-to-fake map.")
app.add_typer(map_app, name="map")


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


def _session(client: str | None) -> tuple[workspace.ClientWorkspace, Vault]:
    ws = workspace.resolve_client(client)
    _banner(ws.name)
    return ws, open_vault(ws)


def _select(vault: Vault, docs: list[str] | None, states: set[str] | None = None) -> list[dict]:
    selected = vault.documents()
    if docs:
        wanted = set(docs)
        selected = [d for d in selected if d["doc_id"] in wanted or d["path"] in wanted]
        missing = wanted - {d["doc_id"] for d in selected} - {d["path"] for d in selected}
        if missing:
            raise pipeline.PipelineError(f"Unknown documents: {', '.join(sorted(missing))}")
    if states is not None:
        selected = [d for d in selected if d["state"] in states]
    return selected


def _classifier(ws: workspace.ClientWorkspace, no_llm: bool) -> OpenAIClassifier | None:
    if no_llm:
        return None
    if not os.environ.get("OPENAI_API_KEY"):
        raise pipeline.PipelineError("OPENAI_API_KEY is not set. Set it (ZDR project key) or pass --no-llm.")
    return OpenAIClassifier(cache_dir=ws.work / "llm-cache")


@app.command()
def ingest(paths: Annotated[list[Path], typer.Argument(help="Files to add.")], client: ClientOption = None) -> None:
    """Copy original documents into the client workspace and register them."""
    try:
        ws, vault = _session(client)
        with vault:
            new = pipeline.ingest(ws, vault, paths)
    except ERRORS as exc:
        _fail(str(exc))
    typer.echo(f"Ingested {len(new)} new document(s); {len(paths) - len(new)} already known.")


def _detect(ws: workspace.ClientWorkspace, vault: Vault, docs: list[str] | None, no_llm: bool) -> None:
    classifier = _classifier(ws, no_llm)
    policy = Policy.load(ws.policy_path)
    for doc in _select(vault, docs, {"ingested", "detected", "needs_review", "approved", "failed", "stale"}):
        counts = pipeline.detect_document(ws, vault, doc, classifier, policy)
        summary = ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "nothing found"
        typer.echo(f"{doc['path']}: {summary}")


@app.command()
def detect(docs: DocsArgument = None, no_llm: NoLlmOption = False, client: ClientOption = None) -> None:
    """Extract, detect and resolve entities; fill the review queue."""
    try:
        ws, vault = _session(client)
        with vault:
            _detect(ws, vault, docs, no_llm)
    except ERRORS as exc:
        _fail(str(exc))


def _apply(ws: workspace.ClientWorkspace, vault: Vault, docs: list[str] | None) -> int:
    policy = Policy.load(ws.policy_path)
    factory = FakeFactory(vault, keys.hmac_secret(ws.name))
    failures = 0
    for doc in _select(vault, docs, {"approved", "failed", "stale"}):
        result = pipeline.apply_document(ws, vault, doc, factory, policy)
        if result.passed:
            typer.echo(f"{doc['path']} -> output/{result.output.name}")  # type: ignore[union-attr]
        else:
            failures += 1
            failed = {name: g["problems"] for name, g in result.gates.items() if not g["passed"]}
            typer.secho(f"{doc['path']}: FAILED {failed}", fg=typer.colors.RED)
    return failures


@app.command()
def apply(docs: DocsArgument = None, client: ClientOption = None) -> None:
    """Rewrite approved documents, run the verification gates, write passing files to output/."""
    try:
        ws, vault = _session(client)
        with vault:
            failures = _apply(ws, vault, docs)
    except ERRORS as exc:
        _fail(str(exc))
    if failures:
        raise typer.Exit(1)


@app.command()
def run(docs: DocsArgument = None, no_llm: NoLlmOption = False, client: ClientOption = None) -> None:
    """Detect, then apply every document that needs no review."""
    try:
        ws, vault = _session(client)
        with vault:
            _detect(ws, vault, docs, no_llm)
            failures = _apply(ws, vault, docs)
            pending = len(vault.occurrences(status="pending"))
    except ERRORS as exc:
        _fail(str(exc))
    if pending:
        typer.echo(f"{pending} item(s) wait for review: run `anon review`.")
    if failures:
        raise typer.Exit(1)


@app.command()
def verify(docs: DocsArgument = None, client: ClientOption = None) -> None:
    """Re-run the leak scan on files already in output/."""
    from anon import verify as gates

    try:
        ws, vault = _session(client)
        with vault:
            aliases = vault.private_aliases_with_types()
            public = vault.public_aliases()
            outputs = {p.name: p for p in ws.output.iterdir()}
            bad = 0
            for name, path in sorted(outputs.items()):
                fmt = pipeline.FORMATS.get(path.suffix.lower())
                if fmt is None:
                    continue
                result = gates.leak_scan(path, fmt, aliases, public)
                bad += not result.passed
                typer.echo(f"{name}: {'ok' if result.passed else result.problems}")
    except ERRORS as exc:
        _fail(str(exc))
    if bad:
        raise typer.Exit(1)


@review_app.callback()
def review_list(ctx: typer.Context, client: ClientOption = None) -> None:
    """List pending review items, grouped by entity."""
    ctx.obj = client
    if ctx.invoked_subcommand is not None:
        return
    try:
        _ws, vault = _session(client)
        with vault:
            pending = vault.occurrences(status="pending")
            paths = {d["doc_id"]: d["path"] for d in vault.documents()}
    except ERRORS as exc:
        _fail(str(exc))
    if not pending:
        typer.echo("Nothing to review.")
        return
    typer.secho("Shows original values: do not paste this output into AI tools.", fg=typer.colors.YELLOW, err=True)
    groups: dict[str, list[dict]] = defaultdict(list)
    for occ in pending:
        groups[occ["entity_id"]].append(occ)
    for occs in groups.values():
        first = occs[0]
        ids = ",".join(str(o["id"]) for o in occs)
        where = sorted({paths[o["doc_id"]] for o in occs})
        typer.echo(f"[{ids}] {first['type']:<16} {first['action']:<7} {first['surface']!r:<32} "
                   f"conf {first['confidence']:.2f}  {first['reason']}  in {', '.join(where)}")
    typer.echo("Accept with `anon review accept <ids>` (or --all); keep the original with `anon review reject <ids>`.")


def _decide(client: str | None, ids: list[int], all_: bool, status: str, action: str | None) -> None:
    try:
        _ws, vault = _session(client)
        with vault:
            targets = [o["id"] for o in vault.occurrences(status="pending")] if all_ else ids
            vault.set_occurrence_status(targets, status, action)
            for doc in vault.documents():
                pipeline.refresh_state(vault, doc["doc_id"])
    except ERRORS as exc:
        _fail(str(exc))
    typer.echo(f"{status.capitalize()} {len(targets)} item(s).")


IdsArgument = Annotated[list[int] | None, typer.Argument(help="Occurrence ids from `anon review`.")]
AllOption = Annotated[bool, typer.Option("--all", help="Apply to every pending item.")]


@review_app.command("accept")
def review_accept(ctx: typer.Context, ids: IdsArgument = None, all_: AllOption = False) -> None:
    """Accept the proposed action (replace or remove)."""
    _decide(ctx.obj, ids or [], all_, "accepted", None)


@review_app.command("reject")
def review_reject(ctx: typer.Context, ids: IdsArgument = None, all_: AllOption = False) -> None:
    """Keep the original text at these occurrences."""
    _decide(ctx.obj, ids or [], all_, "rejected", "keep")


@map_app.command("show")
def map_show(client: ClientOption = None) -> None:
    """Print every private entity with its aliases and fake."""
    try:
        _ws, vault = _session(client)
        with vault:
            rows = vault.private_aliases_with_types()
            by_entity: dict[str, list[str]] = defaultdict(list)
            types: dict[str, str] = {}
            for eid, etype, surface, _ in rows:
                by_entity[eid].append(surface)
                types[eid] = etype
            fakes = {eid: vault.get_fake(eid) for eid in by_entity}
    except ERRORS as exc:
        _fail(str(exc))
    typer.secho("Shows original values: do not paste this output into AI tools.", fg=typer.colors.YELLOW, err=True)
    for eid, surfaces in by_entity.items():
        fake = fakes[eid] or "(token-mapped)"
        typer.echo(f"{eid} {types[eid]:<16} {' | '.join(surfaces)}  ->  {fake}")


if __name__ == "__main__":
    app()
