"""Local project history and portable backups."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import typer
from cloudwright.history import HistoryArchive, HistoryEvent, ProjectHistory

from cloudwright_cli.decorators import cloudwright_command
from cloudwright_cli.output import emit_error, emit_success, is_json_mode, should_stream, validate_output_path

history_app = typer.Typer(help="Read, record and restore local project history.", no_args_is_help=True)


@history_app.callback()
def select_project(
    ctx: typer.Context,
    project: Annotated[str, typer.Option("--project", help="History project to access.")],
    database: Annotated[Path, typer.Option("--database", help="Local project history database.")] = Path(
        ".cloudwright/history.sqlite"
    ),
) -> None:
    ctx.ensure_object(dict)
    ctx.obj["history_project"] = project
    ctx.obj["history_database"] = database


def _store(ctx: typer.Context, *, read_only: bool = False) -> ProjectHistory:
    return ProjectHistory(
        validate_output_path(ctx.obj["history_database"]), ctx.obj["history_project"], read_only=read_only
    )


def _read(path: Path, *, limit: int = 16 * 1024 * 1024) -> bytes:
    with path.open("rb") as handle:
        content = handle.read(limit + 1)
    if len(content) > limit:
        raise ValueError("History input exceeds the file size limit")
    return content


def _report(ctx: typer.Context, value: dict) -> None:
    if is_json_mode(ctx):
        emit_success(ctx, {"history": value})
    else:
        print(json.dumps(value, indent=2, ensure_ascii=False))


@history_app.command("record")
@cloudwright_command()
def record(ctx: typer.Context, event_file: Path) -> None:
    """Append a project event from a local JSON file."""
    event = HistoryEvent.model_validate_json(_read(event_file))
    _report(ctx, _store(ctx).append(event).model_dump(mode="json"))


@history_app.command("show")
@cloudwright_command()
def show(ctx: typer.Context, digest: str) -> None:
    """Read a history record and the status of any paired review."""
    store = _store(ctx, read_only=True)
    record = store.get(digest)
    result = record.model_dump(mode="json")
    if record.event.kind == "review":
        result["status"] = store.review_status(digest)
    _report(ctx, result)


@history_app.command("timeline")
@cloudwright_command()
def timeline(ctx: typer.Context, scope: Annotated[str | None, typer.Option(help="Filter by project scope.")] = None):
    """Browse the local history timeline in an interactive terminal."""
    if is_json_mode(ctx) or should_stream(ctx) or not (sys.stdin.isatty() and sys.stdout.isatty()):
        emit_error(
            ctx, ValueError("The timeline requires an interactive terminal."), code="terminal_required", exit_code=2
        )
    try:
        from cloudwright_cli.terminal_history import HistoryApp
    except ModuleNotFoundError as exc:
        if exc.name != "textual":
            raise
        emit_error(
            ctx,
            RuntimeError("The terminal interface is not installed."),
            code="tui_unavailable",
            action="Install cloudwright-ai-cli[tui] and try again.",
            exit_code=2,
        )
        return
    HistoryApp(_store(ctx, read_only=True), scope=scope).run()


@history_app.command("design")
@cloudwright_command()
def design(ctx: typer.Context, digest: str) -> None:
    """Reconstruct the ArchSpec associated with a history record."""
    spec = _store(ctx, read_only=True).design(digest)
    if is_json_mode(ctx):
        _report(ctx, {"design": spec.model_dump(mode="json")})
    else:
        typer.echo(spec.to_yaml(), nl=False)


@history_app.command("export")
@cloudwright_command()
def export(ctx: typer.Context, output: Path) -> None:
    """Save a portable project backup to a new local file."""
    archive = _store(ctx, read_only=True).export()
    destination = validate_output_path(output)
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(archive.model_dump_json(indent=2) + "\n")
    _report(ctx, {"records": len(archive.records), "schema_version": archive.schema_version})


@history_app.command("link")
@cloudwright_command()
def link(ctx: typer.Context, digest: str, workspace_url: str) -> None:
    """Generate a project history link for a pull request."""
    store = _store(ctx, read_only=True)
    record = store.get(digest)
    url = urlsplit(workspace_url)
    if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None or url.password is not None:
        raise ValueError("Workspace URL must be HTTP or HTTPS without credentials")
    query = dict(parse_qsl(url.query))
    query.update(project=store.project, history=record.digest)
    _report(ctx, {"url": urlunsplit(url._replace(query=urlencode(query)))})


@history_app.command("restore")
@cloudwright_command()
def restore(ctx: typer.Context, archive_file: Path) -> None:
    """Restore a backup as one transaction in this project's history."""
    archive = HistoryArchive.model_validate_json(_read(archive_file))
    _report(ctx, {"inserted_records": _store(ctx).restore(archive), "schema_version": archive.schema_version})
