"""Review two ArchSpec files and evaluate explicitly required checks."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated

import typer
from cloudwright import ArchSpec
from cloudwright.calm_review import CalmReviewInputs
from cloudwright.change_review import (
    ChangeReview,
    ChangeReviewOptions,
    GitShas,
    InvalidReviewPricing,
    option_problem,
    review_change,
    review_plan_only,
    validate_review_pricing,
)
from cloudwright.exporter.text import plain_text
from cloudwright.terraform_plan import MAX_METADATA_BYTES, MAX_PLAN_BYTES, TerraformPlanReview, review_saved_plan
from pydantic import ValidationError

from cloudwright_cli.output import _friendly_message, emit_error, emit_success, is_json_mode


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
    terraform_plan: Annotated[Path | None, typer.Option(help="Saved Terraform plan JSON file.")] = None,
    terraform_plan_metadata: Annotated[
        Path | None, typer.Option(help="Producer metadata accompanying the plan.")
    ] = None,
    terraform_only: Annotated[bool, typer.Option(help="Assess saved-plan evidence without an ArchSpec pair.")] = False,
) -> None:
    """Compare two revisions without invoking an LLM or an infrastructure preview."""
    plan_only = (
        base is None
        and head is None
        and (terraform_only or terraform_plan is not None or terraform_plan_metadata is not None)
    )
    if terraform_only and not plan_only:
        emit_error(
            ctx,
            ValueError("Terraform-only review does not take architecture files."),
            code="invalid_input",
            exit_code=2,
        )
    if not plan_only and (base is None or head is None):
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
        GitShas(base_sha=base_sha, head_sha=head_sha)
    except ValidationError as exc:
        # Apart from the file loads, so that a bad option does not read as a bad file.
        field, reason = option_problem(exc)
        flag = "require" if field == "requirements" else field.replace("_", "-")
        _fail(ctx, ValueError(f"Invalid --{flag}: {reason}"), "validation_error")
    try:
        calm_inputs = None
        if calm_pattern is not None or calm_sha256 is not None or calm_map is not None:
            calm_inputs = CalmReviewInputs.from_local_options(calm_pattern, calm_sha256, calm_map)
        plan = None
        if plan_only or terraform_plan or terraform_plan_metadata:
            plan = review_saved_plan(
                _read_bounded(terraform_plan, MAX_PLAN_BYTES),
                _read_bounded(terraform_plan_metadata, MAX_METADATA_BYTES),
                expected_revision=head_sha,
            )
        if plan_only:
            result = review_plan_only(plan, options, head_git_sha=head_sha)
        else:
            baseline = ArchSpec.from_file(base)
            proposal = ArchSpec.from_file(head)
            validate_review_pricing(baseline, proposal, saved=options.saved)
            result = review_change(
                baseline,
                proposal,
                options,
                base_git_sha=base_sha,
                head_git_sha=head_sha,
                calm_inputs=calm_inputs,
                terraform_plan=plan,
            )
    except InvalidReviewPricing as exc:
        _fail(ctx, exc, code="invalid_configuration")
    except (TypeError, ArithmeticError):
        _fail(ctx, ValueError("An architecture configuration value could not be evaluated."), "invalid_configuration")
    except Exception as exc:
        # A crash would exit 1, which a caller reads as a violated policy.
        _fail(ctx, exc)

    if is_json_mode(ctx):
        emit_success(ctx, {"review": result.model_dump(mode="json")})
    elif isinstance(result, ChangeReview):
        _print_review(result)
    else:
        typer.echo(result.summary_line())
        _print_plan(result.terraform_plan)
    if plan is not None and plan.status in {"invalid", "unsupported"}:
        _note(ctx, f"Terraform plan result: {plan.status}. {plan.reason}")
        raise typer.Exit(2)
    if isinstance(result, ChangeReview) and result.cost.pricing_failed:
        _note(ctx, "One or both pricing calculations failed.")
        raise typer.Exit(2)
    if result.decision in {"violated", "missing-evidence"}:
        _note(ctx, f"Policy result: {result.decision}.")
        raise typer.Exit(1)
    if isinstance(result, ChangeReview) and result.introduced_blockers:
        _note(ctx, f"Advisory review found {result.introduced_blockers} introduced blocking findings.")


def _note(ctx: typer.Context, text: str) -> None:
    # The summary line already tells a person. JSON mode keeps the note for a job log.
    if is_json_mode(ctx):
        typer.echo(text, err=True)


def _fail(ctx: typer.Context, exc: Exception, code: str | None = None) -> None:
    if not is_json_mode(ctx):
        # The message can quote the file.
        exc = ValueError(plain_text(_friendly_message(exc)))
    emit_error(ctx, exc, code=code, exit_code=2)


def _read_bounded(path: Path | None, limit: int) -> bytes | None:
    if path is None:
        return None
    with path.open("rb") as stream:
        return stream.read(limit + 1)


def _print_plan(plan: TerraformPlanReview) -> None:
    if plan.counts is not None:
        counts = plan.counts
        typer.echo(
            f"Terraform examined {plan.examined_resources} resource entries. "
            f"{counts.create} create, {counts.update} update, {counts.delete} delete, "
            f"{counts.replace} replace, {counts.move} move."
        )


def _print_review(report: ChangeReview) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        # A console such as cp1252 cannot write all design text, and a crash would exit 1.
        sys.stdout.reconfigure(errors="backslashreplace")
    summary = report.summary_line()
    if report.pricing_inputs.saved:
        summary += " Cost basis: saved quotes (not repriced)."
    typer.echo(summary)
    for change in report.changes:
        # After plain_text, which would escape the ">" of the arrow.
        path = plain_text(repr(".".join(change.path))).replace("→", "->")
        before = plain_text(json.dumps(change.before, ensure_ascii=False))
        after = plain_text(json.dumps(change.after, ensure_ascii=False))
        typer.echo(f"{change.operation} {path}: {before} -> {after}")
    for item in report.findings:
        finding = item.after or item.before
        if finding and item.disposition in {"introduced", "worsened", "resolved"}:
            typer.echo(f"{item.disposition} {plain_text(finding.code)}: {plain_text(finding.message)}")
    if report.terraform_plan is not None:
        preview = next(check for check in report.checks if check.name == "preview")
        typer.echo(f"Terraform preview: {preview.status}. {preview.reason}")
        _print_plan(report.terraform_plan)
    if report.decision == "missing-evidence":
        for item in report.checks:
            # The summary line already holds the failed and unavailable checks.
            if item.status in {"partial", "skipped"}:
                typer.echo(f"{item.name}: {item.status}. {item.reason}")
