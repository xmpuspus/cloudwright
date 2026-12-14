from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

import typer
import yaml
from cloudwright import ArchSpec
from cloudwright.change_review import ChangeReviewOptions

from cloudwright_cli.output import emit_error, is_json_mode, should_stream


def _load(ctx: typer.Context, path: Path, role: str) -> ArchSpec:
    try:
        return ArchSpec.from_file(path)
    except FileNotFoundError:
        emit_error(ctx, ValueError(f"{role} file was not found."), code="file_not_found", exit_code=2)
    except (OSError, ValueError, yaml.YAMLError):
        emit_error(
            ctx, ValueError(f"{role} file is unreadable or is not an ArchSpec."), code="invalid_spec", exit_code=2
        )
    raise AssertionError("emit_error must exit")


def tui(
    ctx: typer.Context,
    spec: Annotated[Path, typer.Argument(help="Current architecture in YAML or JSON")],
    base: Annotated[Path | None, typer.Option("--base", help="Optional baseline architecture")] = None,
    compliance: Annotated[str, typer.Option("--compliance", help="Comma-separated policy frameworks")] = "soc2",
    no_color: Annotated[bool, typer.Option("--no-color", help="Use a monochrome terminal")] = False,
) -> None:
    """Review and edit an architecture in an interactive terminal."""
    if is_json_mode(ctx) or should_stream(ctx) or not (sys.stdin.isatty() and sys.stdout.isatty()):
        emit_error(
            ctx,
            ValueError("The TUI requires an interactive terminal."),
            code="terminal_required",
            action="Use cloudwright check or diff in scripts and pipes.",
            exit_code=2,
        )

    current = _load(ctx, spec, "Current architecture")
    baseline = _load(ctx, base, "Baseline") if base is not None else None
    try:
        options = ChangeReviewOptions(compliance=[item.strip() for item in compliance.split(",") if item.strip()])
    except ValueError:
        emit_error(ctx, ValueError("Unknown compliance framework."), exit_code=2)
        return

    try:
        from cloudwright_cli.terminal_review import TerminalReview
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

    TerminalReview(
        current,
        baseline,
        options,
        current_path=spec,
        baseline_path=base,
        no_color=no_color,
        chat_enabled=not (ctx.obj and ctx.obj.get("dry_run")),
    ).run()
