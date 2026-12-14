"""Review two ArchSpec files and evaluate explicitly required checks."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Annotated

import typer
import yaml
from cloudwright import ArchSpec
from cloudwright.calm_review import CalmReviewInputs
from cloudwright.change_review import ChangeReview, ChangeReviewOptions, review_change

from cloudwright_cli.output import emit_error, emit_success, is_json_mode


def check(
    ctx: typer.Context,
    base: Annotated[Path | None, typer.Argument(help="Baseline architecture file.")] = None,
    head: Annotated[Path | None, typer.Argument(help="Proposed architecture file.")] = None,
    compliance: Annotated[list[str] | None, typer.Option(help="Framework to assess. Repeat for more than one.")] = None,
    require: Annotated[
        list[str] | None, typer.Option(help="Require no-introduced-blockers, preview, or calm-pattern.")
    ] = None,
    pricing_tier: Annotated[str, typer.Option(help="Tier to use for both quotes.")] = "on_demand",
    workload_profile: Annotated[str | None, typer.Option(help="Workload defaults to use for both quotes.")] = None,
    saved: Annotated[bool, typer.Option(help="Use the two quotes embedded in the files.")] = False,
    well_architected: Annotated[bool, typer.Option(help="Include AWS Well-Architected checks.")] = False,
    base_sha: Annotated[str | None, typer.Option(help="Full Git object ID of the baseline.")] = None,
    head_sha: Annotated[str | None, typer.Option(help="Full Git object ID of the proposal.")] = None,
    calm: Annotated[
        bool, typer.Option("--calm", help="Check CALM schema and any configured approved pattern.")
    ] = False,
    calm_pattern: Annotated[Path | None, typer.Option(help="Trusted CALM pattern file to evaluate.")] = None,
    calm_sha256: Annotated[str | None, typer.Option(help="Independently approved pattern SHA-256.")] = None,
    calm_map: Annotated[Path | None, typer.Option(help="Versioned relationship map for this comparison.")] = None,
) -> None:
    """Compare two revisions without invoking an LLM or an infrastructure preview."""
    if base is None or head is None:
        emit_error(
            ctx, ValueError("Supply baseline and proposed architecture files."), code="missing_revision", exit_code=2
        )
    try:
        options = ChangeReviewOptions(
            compliance=compliance,
            requirements=require or [],
            pricing_tier=pricing_tier,
            workload_profile=workload_profile,
            saved=saved,
            well_architected=well_architected,
            calm=calm,
        )
        calm_inputs = None
        if calm_pattern is not None or calm_sha256 is not None or calm_map is not None:
            calm_inputs = CalmReviewInputs.from_files(calm_pattern, calm_sha256, calm_map)
        baseline = ArchSpec.from_file(base)
        proposal = ArchSpec.from_file(head)
        result = review_change(
            baseline, proposal, options, base_git_sha=base_sha, head_git_sha=head_sha, calm_inputs=calm_inputs
        )
    except (TypeError, ArithmeticError):
        emit_error(
            ctx,
            ValueError("An architecture configuration value could not be evaluated."),
            code="invalid_configuration",
            exit_code=2,
        )
        return
    except (OSError, ValueError, yaml.YAMLError, sqlite3.Error, RuntimeError, RecursionError) as exc:
        emit_error(ctx, exc, exit_code=2)
        return

    if is_json_mode(ctx):
        emit_success(ctx, {"review": result.model_dump(mode="json")})
    else:
        _print_review(result)
    if result.cost.pricing_failed:
        typer.echo("One or both pricing calculations failed.", err=True)
        raise typer.Exit(2)
    if result.decision in {"violated", "missing-evidence"}:
        typer.echo(f"Policy result: {result.decision}.", err=True)
        raise typer.Exit(1)
    if result.introduced_blockers:
        typer.echo(f"Advisory review found {result.introduced_blockers} introduced blocking findings.", err=True)


def _print_review(report: ChangeReview) -> None:
    typer.echo(report.summary_line())
    for change in report.changes:
        path = ".".join(change.path)
        before = json.dumps(change.before, ensure_ascii=False)
        after = json.dumps(change.after, ensure_ascii=False)
        typer.echo(f"{change.operation} {path!r}: {before} → {after}")
    for item in report.findings:
        finding = item.after or item.before
        if finding and item.disposition in {"introduced", "worsened", "resolved"}:
            typer.echo(f"{item.disposition} {finding.code}: {finding.message}")
    if report.decision == "missing-evidence":
        for item in report.checks:
            if item.status != "passed":
                typer.echo(f"{item.name}: {item.status}. {item.reason}")
