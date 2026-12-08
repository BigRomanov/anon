"""Command-line entry point: ``anon <command>``."""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer

from anon import keys, pipeline, review, workspace
from anon import ui
from anon import rules as rules_mod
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
rules_app = typer.Typer(help="Client rules and the global public-entity list.", no_args_is_help=True)
app.add_typer(rules_app, name="rules")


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
        typer.echo(f"{pending} item(s) wait for review: run `anon review` (or `anon review list`).")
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


WARNING = "Shows original values: do not paste this output into AI tools."


def _service(client: str | None) -> tuple[review.ReviewService, Vault]:
    ws, vault = _session(client)
    return review.ReviewService(ws, vault), vault


def _review_action(ctx: typer.Context, action: Callable[[review.ReviewService], str]) -> None:
    try:
        service, vault = _service(ctx.obj)
        with vault:
            message = action(service)
    except (*ERRORS, review.ReviewError, rules_mod.RuleError) as exc:
        _fail(str(exc))
    typer.echo(message)


@review_app.callback()
def review_main(ctx: typer.Context, client: ClientOption = None,
                port: Annotated[int, typer.Option(help="Local port for the review app.")] = 8501) -> None:
    """Open the review app in the browser (or use a subcommand)."""
    ctx.obj = client
    if ctx.invoked_subcommand is not None:
        return
    try:
        ws = workspace.resolve_client(client)
    except workspace.WorkspaceError as exc:
        _fail(str(exc))
    _banner(ws.name)
    typer.secho("The review app shows original values. Use a browser profile without AI extensions.",
                fg=typer.colors.YELLOW, err=True)
    raise typer.Exit(ui.launch(ws.name, port))


@review_app.command("list")
def review_list(ctx: typer.Context) -> None:
    """List pending review items, grouped by entity."""
    try:
        service, vault = _service(ctx.obj)
        with vault:
            groups = service.queue()
            failed = service.failed_documents()
    except ERRORS as exc:
        _fail(str(exc))
    if not groups and not failed:
        typer.echo("Nothing to review.")
        return
    typer.secho(WARNING, fg=typer.colors.YELLOW, err=True)
    for g in groups:
        ids = ",".join(str(o["id"]) for o in g.occurrences)
        surfaces = " | ".join(repr(s) for s in g.surfaces) or f"({g.entity.type})"
        proposal = f"-> {g.preview!r}" if g.preview else (f"!! {g.preview_error}" if g.preview_error else "")
        typer.echo(f"{g.entity.id} [{ids}] {g.entity.type:<16} {g.action:<7} {surfaces} {proposal}  "
                   f"conf {g.confidence:.2f}  {'; '.join(g.reasons)}  in {', '.join(g.documents)}")
    for doc in failed:
        problems = {name: gate["problems"] for name, gate in doc["gates"].items() if not gate["passed"]}
        typer.secho(f"FAILED {doc['path']}: {problems}", fg=typer.colors.RED)
    typer.echo("Decide with `anon review accept|reject <ids>` or per entity with --entity; see `anon review --help`.")


IdsArgument = Annotated[list[int] | None, typer.Argument(help="Occurrence ids from `anon review list`.")]
AllOption = Annotated[bool, typer.Option("--all", help="Apply to every pending item.")]
EntityOption = Annotated[str | None, typer.Option("--entity", "-e", help="Every pending item of this entity.")]
EntityArgument = Annotated[str, typer.Argument(help="Entity id from `anon review list`.")]


def _decide(ctx: typer.Context, ids: list[int] | None, all_: bool, entity: str | None, accept: bool) -> None:
    verb = "Accepted" if accept else "Kept original at"

    def run(service: review.ReviewService) -> str:
        if all_ and accept:
            n = service.accept_all()
        elif all_:
            raise review.ReviewError("Rejecting everything is not supported; reject by id or entity.")
        elif entity:
            n = service.decide_entity(entity, accept)
        else:
            n = service.decide(ids or [], accept)
        return f"{verb} {n} item(s)."
    _review_action(ctx, run)


@review_app.command("accept")
def review_accept(ctx: typer.Context, ids: IdsArgument = None, all_: AllOption = False,
                  entity: EntityOption = None) -> None:
    """Accept the proposed action (replace or remove)."""
    _decide(ctx, ids, all_, entity, True)


@review_app.command("reject")
def review_reject(ctx: typer.Context, ids: IdsArgument = None, entity: EntityOption = None) -> None:
    """Keep the original text at these occurrences."""
    _decide(ctx, ids, False, entity, False)


@review_app.command("public")
def review_public(ctx: typer.Context, entity: EntityArgument,
                  global_: Annotated[bool, typer.Option("--global", help="Also add to the global public list.")]
                  = False) -> None:
    """Mark an entity public: keep it everywhere in this client's documents."""
    _review_action(ctx, lambda s: (s.mark_public(entity, global_), f"{entity} is public.")[1])


@review_app.command("private")
def review_private(ctx: typer.Context, entity: EntityArgument) -> None:
    """Mark an entity private: replace it everywhere."""
    _review_action(ctx, lambda s: (s.mark_private(entity), f"{entity} is private.")[1])


@review_app.command("type")
def review_type(ctx: typer.Context, entity: EntityArgument, type: Annotated[str, typer.Argument()],
                role: Annotated[str | None, typer.Option(help="e.g. investor, beneficiary, public_staff")] = None) -> None:
    """Change an entity's type (and role); policy and fakes are recomputed."""
    _review_action(ctx, lambda s: (s.change_type(entity, type, role), f"{entity} is now {type}.")[1])


@review_app.command("merge")
def review_merge(ctx: typer.Context, source: EntityArgument, target: EntityArgument) -> None:
    """Fold SOURCE into TARGET: they are the same person, entity or account."""
    _review_action(ctx, lambda s: (s.merge(source, target), f"Merged {source} into {target}.")[1])


@review_app.command("split")
def review_split(ctx: typer.Context, entity: EntityArgument,
                 surface: Annotated[str, typer.Argument(help="The alias to separate.")]) -> None:
    """Separate a wrongly merged alias into a new entity; its items return to review."""
    _review_action(ctx, lambda s: f"New entity {s.split(entity, surface)}.")


@review_app.command("fake")
def review_fake(ctx: typer.Context, entity: EntityArgument, value: Annotated[str, typer.Argument()]) -> None:
    """Set an entity's fake by hand (checked for format, collisions and font fit)."""
    _review_action(ctx, lambda s: (s.edit_fake(entity, value), f"Fake for {entity} updated.")[1])


@review_app.command("add")
def review_add(ctx: typer.Context, text: Annotated[str, typer.Argument(help="The missed value, as it appears.")],
               type: Annotated[str, typer.Option("--type", "-t")] = "person",
               role: Annotated[str | None, typer.Option()] = None) -> None:
    """Add a value the detectors missed; every occurrence in the client's documents is replaced."""
    def run(service: review.ReviewService) -> str:
        entity_id, found = service.add_span(text, type, role)
        return f"{entity_id}: {found} new occurrence(s) found."
    _review_action(ctx, run)


@review_app.command("override")
def review_override(ctx: typer.Context, doc: Annotated[str, typer.Argument(help="Document id or file name.")],
                    gate: Annotated[str, typer.Argument(help="visual_diff or structural_diff")],
                    page: Annotated[int | None, typer.Option(help="Only this page (1-based).")] = None) -> None:
    """Accept a failed visual or structural check for the current output only (the leak scan has no override)."""
    _review_action(ctx, lambda s: s.override_gate(doc, gate, page))


@rules_app.callback()
def rules_main(ctx: typer.Context, client: ClientOption = None) -> None:
    ctx.obj = client


@rules_app.command("list")
def rules_list(ctx: typer.Context) -> None:
    """List client rules and the global public list."""
    def run(service: review.ReviewService) -> str:
        rows = [f"{r.scope:<6} {r.id!s:>4}  {r.action:<7} {r.pattern_kind:<10} {r.pattern!r}"
                f"{'  ' + r.entity_type if r.entity_type else ''}{'/' + r.role if r.role else ''}"
                for r in service.rules()]
        return "\n".join(rows) or "No rules."
    typer.secho(WARNING, fg=typer.colors.YELLOW, err=True)
    _review_action(ctx, run)


@rules_app.command("add")
def rules_add(ctx: typer.Context, pattern: Annotated[str, typer.Argument()],
              action: Annotated[str, typer.Option(help="public, private or allow")] = "public",
              kind: Annotated[str, typer.Option(help="exact, normalized or regex")] = "exact",
              type: Annotated[str | None, typer.Option("--type", "-t")] = None,
              role: Annotated[str | None, typer.Option()] = None,
              global_: Annotated[bool, typer.Option("--global", help="Global public list (public only).")]
              = False) -> None:
    """Add a rule and apply it to documents already detected."""
    _review_action(ctx, lambda s: s.add_rule(pattern, action, kind, type, role, "global" if global_ else "client"))


@rules_app.command("remove")
def rules_remove(ctx: typer.Context, rule: Annotated[str, typer.Argument(help="Client rule id, or a global pattern.")],
                 global_: Annotated[bool, typer.Option("--global")] = False) -> None:
    """Remove a client rule by id, or a pattern from the global public list."""
    def run(service: review.ReviewService) -> str:
        if global_:
            rules_mod.remove_global(rule)
        else:
            if not rule.isdigit():
                raise review.ReviewError("Client rules are removed by id.")
            service.delete_rule(int(rule))
        return "Removed. Run `anon detect` to re-evaluate documents."
    _review_action(ctx, run)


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
    typer.secho(WARNING, fg=typer.colors.YELLOW, err=True)
    for eid, surfaces in by_entity.items():
        fake = fakes[eid] or "(token-mapped)"
        typer.echo(f"{eid} {types[eid]:<16} {' | '.join(surfaces)}  ->  {fake}")


if __name__ == "__main__":
    app()
