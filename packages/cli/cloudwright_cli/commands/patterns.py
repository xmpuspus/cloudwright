"""Manage project CALM pattern approvals in the configured local store."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Literal

import typer
from cloudwright.pattern_hub import (
    PUBLIC_HUB,
    FinosPatternHub,
    PatternDocument,
    PatternNotFound,
    PatternRef,
    PatternUnavailable,
    workshop_pattern,
)
from cloudwright.pattern_store import PatternAccessDenied, PatternStore, ProjectPatternConfig

from cloudwright_cli.output import emit_error, emit_success, is_json_mode

patterns_app = typer.Typer(help="Manage approved CALM patterns for the configured local project.", no_args_is_help=True)


def _hub() -> FinosPatternHub:
    return FinosPatternHub(os.environ.get("CLOUDWRIGHT_PATTERN_HUB_ORIGIN", PUBLIC_HUB))


@contextmanager
def _errors(ctx: typer.Context) -> Iterator[None]:
    try:
        yield
    except PatternAccessDenied as exc:
        emit_error(ctx, exc, code="pattern_access_denied", exit_code=2)
    except (PatternNotFound, PatternUnavailable) as exc:
        emit_error(ctx, exc, code="pattern_unavailable", exit_code=1)
    except (OSError, sqlite3.Error):
        emit_error(
            ctx, ValueError("Could not access the local pattern store or file."), code="pattern_input", exit_code=2
        )
    except ValueError as exc:
        emit_error(ctx, exc, code="pattern_input", exit_code=2)


def _store(*, read_only: bool = True) -> tuple[PatternStore, ProjectPatternConfig]:
    config = ProjectPatternConfig.from_environment()
    if config is None:
        raise ValueError("Configure the local pattern database, project, actor, and name first.")
    return PatternStore(config.path, read_only=read_only), config


def _output(ctx: typer.Context, field: str, result: dict) -> None:
    if is_json_mode(ctx):
        emit_success(ctx, {field: result})
    else:
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))


@patterns_app.command("init")
def initialize(ctx: typer.Context) -> None:
    """Create the configured local project and its first maintainer."""
    with _errors(ctx):
        store, config = _store(read_only=False)
        store.initialize_project(config.project, config.actor)
        _output(ctx, "project", {"name": config.project})


@patterns_app.command()
def grant(ctx: typer.Context, actor: str, role: Literal["maintainer", "reviewer"]) -> None:
    """Grant local project access to an actor."""
    with _errors(ctx):
        store, config = _store(read_only=False)
        store.grant(config.project, config.actor, actor, role)
        _output(ctx, "membership", {"project": config.project, "role": role})


@patterns_app.command()
def revoke(ctx: typer.Context, actor: str) -> None:
    """Revoke local project access for an actor."""
    with _errors(ctx):
        store, config = _store(read_only=False)
        store.revoke(config.project, config.actor, actor)
        _output(ctx, "membership", {"project": config.project, "status": "revoked"})


@patterns_app.command()
def discover(ctx: typer.Context, name: str, namespace: str = "workshop") -> None:
    """List exact versions of a named pattern from the configured Hub."""
    with _errors(ctx):
        _output(ctx, "discovery", asdict(_hub().discover(namespace, name)))


@patterns_app.command()
def approve(
    ctx: typer.Context,
    version: str,
    sha256: str,
    namespace: str = "workshop",
    lookup_id: str = "2",
    path: Path | None = None,
    bundled: bool = False,
) -> None:
    """Approve an exact version and canonical hash from the Hub, a file, or the bundled copy."""
    with _errors(ctx):
        store, config = _store(read_only=False)
        store.require_maintainer(config.project, config.actor)
        ref = PatternRef(namespace, lookup_id, version)
        if bundled and path is not None:
            raise ValueError("Select only one local pattern source.")
        if bundled:
            document = workshop_pattern()
            if document.ref != ref:
                raise ValueError("The bundled pattern is workshop lookup 2 version 1.0.0.")
        elif path is not None:
            document = PatternDocument.from_file(ref, path)
        else:
            document = _hub().fetch(ref)
        _output(ctx, "pattern", store.approve(config.project, config.actor, config.name, document, sha256).receipt())


@patterns_app.command()
def lookup(ctx: typer.Context, version: str | None = None, refresh: bool = False) -> None:
    """Read the active approval and optionally verify its version with the Hub."""
    with _errors(ctx):
        store, config = _store()
        pin = store.resolve(config.project, config.actor, config.name)
        if version is not None and pin.ref.version != version:
            raise PatternNotFound("The selected version is not the active approval for this project.")
        if not refresh:
            _output(ctx, "pattern", {**pin.receipt(), "refresh_status": "local_pinned"})
            return
        checked = store.refresh(config.project, config.actor, config.name, _hub())
        if checked.pin.sequence != pin.sequence:
            raise PatternUnavailable("The project approval changed during lookup. Read the current approval again.")
        _output(ctx, "pattern", checked.receipt())
        if checked.status == "refresh_failed":
            raise typer.Exit(1)


@patterns_app.command()
def rollback(ctx: typer.Context, version: str, sha256: str) -> None:
    """Restore an earlier approved version with its original canonical hash."""
    with _errors(ctx):
        store, config = _store(read_only=False)
        _output(ctx, "pattern", store.rollback(config.project, config.actor, config.name, version, sha256).receipt())


@patterns_app.command()
def archive(ctx: typer.Context) -> None:
    """Clear the configured active approval and retain its history."""
    with _errors(ctx):
        store, config = _store(read_only=False)
        store.archive(config.project, config.actor, config.name)
        _output(ctx, "pattern", {"project": config.project, "name": config.name, "status": "archived"})


@patterns_app.command()
def history(ctx: typer.Context) -> None:
    """Export redacted pattern approval history for the configured project."""
    with _errors(ctx):
        store, config = _store()
        _output(ctx, "history", store.history(config.project, config.actor))
