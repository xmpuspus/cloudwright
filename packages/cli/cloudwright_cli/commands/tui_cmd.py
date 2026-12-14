from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

import typer
import yaml
from cloudwright import ArchSpec
from cloudwright.calm_review import CalmReviewInputs
from cloudwright.change_review import ChangeReviewOptions
from cloudwright.reconciliation import ReconciliationInputError

from cloudwright_cli.commands.inference_cmd import load_inference_files
from cloudwright_cli.commands.reconcile_cost import reconcile_files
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
    calm: Annotated[bool, typer.Option("--calm", help="Check CALM schema and the trusted project pattern")] = False,
    require: Annotated[
        list[str] | None, typer.Option("--require", help="Require a review check such as calm-pattern")
    ] = None,
    calm_pattern: Annotated[Path | None, typer.Option(help="Trusted CALM pattern file to evaluate")] = None,
    calm_sha256: Annotated[str | None, typer.Option(help="Independently approved pattern SHA-256")] = None,
    calm_map: Annotated[Path | None, typer.Option(help="Versioned CALM relationship map")] = None,
    billing_map: Annotated[Path | None, typer.Option(help="Scoped billing reconciliation manifest")] = None,
    billing_actual: Annotated[
        list[Path] | None, typer.Option("--billing-actual", help="Local AWS FOCUS CSV. Repeat for disjoint files.")
    ] = None,
    inference_workload: Annotated[Path | None, typer.Option(help="JSON inference workload and dated rates")] = None,
    inference_mlperf: Annotated[Path | None, typer.Option(help="Local MLPerf Server measurement JSON")] = None,
    inference_source: Annotated[str | None, typer.Option(help="Label or URL of the MLPerf measurement")] = None,
    inference_max_in_flight: Annotated[
        int | None, typer.Option(min=1, help="Assumed concurrent requests per measured GPU")
    ] = None,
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
        options = ChangeReviewOptions(
            compliance=[item.strip() for item in compliance.split(",") if item.strip()],
            calm=calm,
            requirements=require or [],
        )
    except ValueError:
        emit_error(ctx, ValueError("Unsupported compliance framework or review requirement."), exit_code=2)
        return
    calm_inputs = None
    if calm_pattern is not None or calm_sha256 is not None or calm_map is not None:
        try:
            calm_inputs = CalmReviewInputs.from_files(calm_pattern, calm_sha256, calm_map)
        except (OSError, ValueError) as exc:
            emit_error(ctx, exc, code="invalid_calm_input", exit_code=2)
            return

    billing = None
    if billing_map is not None or billing_actual:
        try:
            if billing_map is None or not billing_actual:
                raise ReconciliationInputError("Supply both --billing-map and --billing-actual.")
            billing = reconcile_files(billing_map, billing_actual)
        except ReconciliationInputError as exc:
            emit_error(ctx, exc, code="reconciliation_input", exit_code=2)
            return

    inference = None
    if any(
        option is not None
        for option in (inference_workload, inference_mlperf, inference_source, inference_max_in_flight)
    ):
        try:
            if inference_workload is None:
                raise ValueError("Provide --inference-workload with its measurement options.")
            inference = load_inference_files(
                inference_workload, inference_mlperf, inference_source, inference_max_in_flight
            )
        except (OSError, ValueError) as exc:
            emit_error(ctx, exc, code="inference_input", exit_code=2)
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

    terminal = TerminalReview(
        current,
        baseline,
        options,
        current_path=spec,
        baseline_path=base,
        no_color=no_color,
        chat_enabled=not (ctx.obj and ctx.obj.get("dry_run")),
        calm_inputs=calm_inputs,
        billing=billing,
        inference=inference,
    )
    terminal.run()
    if options.requirements and (
        terminal.report is None
        or terminal.report_revision != terminal.revision
        or terminal.report.decision != "satisfied"
    ):
        raise typer.Exit(1)
