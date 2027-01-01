"""Read-only migration planning and evidence commands."""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path
from typing import Annotated

import typer
import yaml
from cloudwright.exporter.text import plain_text
from cloudwright.importer.inventory import InventoryMigrationInput
from cloudwright.migration import (
    AcceptanceCriterion,
    CriterionResult,
    EvidenceEvaluator,
    EvidenceInput,
    EvidencePack,
    MigrationAssessment,
    MigrationPlanner,
    MigrationProject,
    validate_migration_size,
)
from cloudwright.migration.demo import run_demo
from cloudwright.migration.limits import MAX_MIGRATION_FILE_BYTES
from cloudwright.migration.packs import list_packs
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from cloudwright_cli.output import (
    emit_stream,
    emit_success,
    is_json_mode,
    should_stream,
    validate_output_path,
)
from cloudwright_cli.utils import handle_error

migrate_app = typer.Typer(
    help="Plan migrations and check cutover evidence without changing systems.",
    no_args_is_help=True,
)
console = Console()


def _emit_machine(ctx: typer.Context, data: dict) -> None:
    if should_stream(ctx):
        emit_stream({"data": data})
    else:
        emit_success(ctx, data)


def _read_bounded_regular_file(path: Path, label: str) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"{label} must be a readable regular file: {exc.strerror}") from exc

    try:
        file_info = os.fstat(descriptor)
        if not stat.S_ISREG(file_info.st_mode):
            raise ValueError(f"{label} must be a regular file")
        if file_info.st_size > MAX_MIGRATION_FILE_BYTES:
            raise ValueError(f"{label} file has {file_info.st_size} bytes; max allowed is {MAX_MIGRATION_FILE_BYTES}")

        chunks: list[bytes] = []
        remaining = MAX_MIGRATION_FILE_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(65_536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    finally:
        os.close(descriptor)

    raw = b"".join(chunks)
    if len(raw) > MAX_MIGRATION_FILE_BYTES:
        raise ValueError(f"{label} file exceeds the {MAX_MIGRATION_FILE_BYTES}-byte limit")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} file must be UTF-8 text") from exc


def _read_mapping(path: Path, label: str) -> dict:
    data = yaml.safe_load(_read_bounded_regular_file(path, label))
    if not isinstance(data, dict):
        raise ValueError(f"{label} file must contain a mapping")
    return data


def _load_project(project_file: Path, *, pack: str | None = None) -> MigrationProject:
    project_data = _read_mapping(project_file, "migration project")
    validate_migration_size(project_data, pack=pack)
    return MigrationProject.model_validate(project_data)


def _load_verification_inputs(
    project_file: Path,
    evidence_file: Path,
    *,
    pack: str | None = None,
) -> tuple[MigrationProject, EvidenceInput]:
    project_data = _read_mapping(project_file, "migration project")
    evidence_data = _read_mapping(evidence_file, "migration evidence")
    validate_migration_size(project_data, evidence_data, pack=pack)
    return MigrationProject.model_validate(project_data), EvidenceInput.model_validate(evidence_data)


def _confirm_output_overwrite(path: Path, directory_descriptor: int, ctx: typer.Context) -> bool:
    try:
        os.stat(path.name, dir_fd=directory_descriptor, follow_symlinks=False)
    except FileNotFoundError:
        return True
    if is_json_mode(ctx):
        return False
    return typer.confirm(f"File {path} already exists. Overwrite?", default=False)


def _write_yaml(ctx: typer.Context, model, output: Path | None) -> None:
    if output is None:
        return
    path = validate_output_path(output)
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        directory_descriptor = os.open(path.parent, directory_flags)
    except OSError as exc:
        raise ValueError(f"output directory cannot be opened safely: {exc.strerror}") from exc

    temporary_name: str | None = None
    temporary_descriptor: int | None = None
    try:
        if not stat.S_ISDIR(os.fstat(directory_descriptor).st_mode):
            raise ValueError("output parent must be a directory")
        if not _confirm_output_overwrite(path, directory_descriptor, ctx):
            raise ValueError(f"output file already exists: {path}")

        create_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        for _ in range(10):
            candidate = f".{path.name}.{secrets.token_hex(8)}.tmp"
            try:
                temporary_descriptor = os.open(candidate, create_flags, 0o600, dir_fd=directory_descriptor)
                temporary_name = candidate
                break
            except FileExistsError:
                continue
        if temporary_descriptor is None or temporary_name is None:
            raise ValueError("could not allocate a temporary output file")

        temporary_file = os.fdopen(temporary_descriptor, "w", encoding="utf-8")
        temporary_descriptor = None
        with temporary_file:
            temporary_file.write(model.to_yaml())
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(
            temporary_name,
            path.name,
            src_dir_fd=directory_descriptor,
            dst_dir_fd=directory_descriptor,
        )
        temporary_name = None
    finally:
        if temporary_descriptor is not None:
            os.close(temporary_descriptor)
        if temporary_name is not None:
            try:
                os.unlink(temporary_name, dir_fd=directory_descriptor)
            except FileNotFoundError:
                pass
        try:
            os.close(directory_descriptor)
        except OSError:
            pass


def _render_assessment(assessment: MigrationAssessment) -> None:
    transition = assessment.transition
    state = "Complete" if transition.complete else "Incomplete"
    console.print(
        Panel(
            f"{len(transition.waves)} waves | {len(assessment.assurance.criteria)} gates | {state}",
            title=Text(plain_text(assessment.project_name)),
            border_style="green" if transition.complete else "yellow",
        )
    )
    console.print(Text(f"Assessment ID: {assessment.assessment_id}"), soft_wrap=True)
    if transition.warnings:
        console.print("Plan warnings")
        for warning in transition.warnings:
            console.print(Text(f"- {plain_text(warning)}"))

    waves = Table(title="Migration waves")
    waves.add_column("Wave")
    waves.add_column("Actions")
    waves.add_column("Prerequisites")
    waves.add_column("Gates")
    for wave in transition.waves:
        waves.add_row(
            wave.name,
            Text(
                "\n".join(
                    f"{plain_text(action.source_name)} — {action.source_asset_id} ({action.disposition})"
                    for action in wave.actions
                )
            ),
            "\n".join(wave.prerequisites) or "None",
            str(len(wave.gate_ids)),
        )
    console.print(waves)

    economics = transition.economics
    change_label = "Monthly increase" if economics.monthly_delta > 0 else "Monthly savings"
    title = "Migration economics"
    if any(warning.startswith(MigrationPlanner.COST_WARNING_PREFIX) for warning in transition.warnings):
        title += "\nConditional estimates\nMissing inputs treated as zero"
    costs = Table(title=title)
    costs.add_column("Measure")
    costs.add_column("Amount", justify="right")
    for label, value in (
        ("Current monthly cost", economics.current_monthly_cost),
        ("Target monthly cost", economics.target_monthly_cost),
        (change_label, abs(economics.monthly_delta)),
        ("One-time implementation cost", economics.one_time_cost),
        ("Dual-run cost", economics.dual_run_cost),
        ("Less decommission credit", economics.decommission_credit),
        ("Net migration cost", economics.net_migration_cost),
    ):
        costs.add_row(label, Text(f"{plain_text(economics.currency)} {value:,.2f}"))
    if economics.payback_months is not None:
        costs.add_row("Payback", f"{economics.payback_months:,.2f} months")
    console.print(costs)


def _required_observation(criterion: AcceptanceCriterion) -> str:
    if criterion.comparator == "true":
        condition = "is true"
    elif criterion.comparator == "zero":
        condition = "= 0"
    else:
        operator = {"eq": "=", "gte": ">=", "lte": "<="}[criterion.comparator]
        condition = f"{operator} {plain_text(repr(criterion.target_value))}"
    target = f"{plain_text(criterion.metric)} {condition} {plain_text(criterion.unit)}".rstrip()
    return f"Need {target} from {plain_text(criterion.required_evidence)}"


def _render_coverage(
    evidence_pack: EvidencePack, assessment: MigrationAssessment, criteria: dict[str, AcceptanceCriterion]
) -> None:
    groups: dict[int | None, list[CriterionResult]] = {wave.order: [] for wave in assessment.transition.waves}
    for result in evidence_pack.results:
        groups.setdefault(criteria[result.criterion_id].wave, []).append(result)

    table = Table("Scope", "Recorded", "Passed", "Failed", "Missing", "Exceptions", title="Evidence coverage")
    wave_numbers = sorted(number for number in groups if number is not None)
    for number in [*wave_numbers, None]:
        scope = "Project-wide" if number is None else f"Wave {number}"
        results = groups.get(number, [])
        if not results:
            table.add_row(scope, "No criteria", "—", "—", "—", "—")
            continue
        recorded = sum(result.actual is not None for result in results)
        passed = sum(result.passed for result in results)
        blocking = sum(not result.passed and result.blocking for result in results)
        advisory = len(results) - passed - blocking
        exceptions = []
        if blocking:
            exceptions.append(f"{blocking} blocking")
        if advisory:
            exceptions.append(f"{advisory} advisory")
        table.add_row(
            scope,
            f"{recorded}/{len(results)}",
            str(passed),
            str(recorded - passed),
            str(len(results) - recorded),
            "\n".join(exceptions) or "—",
        )
    console.print(table)


def _render_evidence(evidence_pack: EvidencePack, assessment: MigrationAssessment) -> None:
    title = "Ready to close" if evidence_pack.closed else "Blocked"
    color = "green" if evidence_pack.closed else "red"
    console.print(
        Panel(
            (
                f"{evidence_pack.passed} passed | {evidence_pack.failed} failed | "
                f"{evidence_pack.missing} missing | {evidence_pack.blocking_failures} blocking"
            ),
            title=title,
            border_style=color,
        )
    )
    criteria = {criterion.id: criterion for criterion in assessment.assurance.criteria}
    _render_coverage(evidence_pack, assessment, criteria)
    exceptions = [result for result in evidence_pack.results if not result.passed]
    if exceptions:
        table = Table(title="Evidence exceptions")
        table.add_column("Gate")
        table.add_column("Status")
        table.add_column("Detail")
        for result in exceptions:
            criterion = criteria[result.criterion_id]
            scope = f"Wave {criterion.wave}" if criterion.wave is not None else "Project-wide"
            outcome = "Missing" if result.actual is None else "Failed"
            impact = "Blocking" if result.blocking else "Advisory"
            detail = _required_observation(criterion)
            if result.actual is not None:
                detail = f"{plain_text(result.detail)}\n{detail}"
            table.add_row(Text(f"{scope}\n{result.criterion_id}"), f"{outcome}\n{impact}", Text(detail))
        console.print(table)


@migrate_app.command("packs")
def packs(ctx: typer.Context) -> None:
    """List installed migration domain packs."""
    try:
        summaries = list_packs()
        if is_json_mode(ctx):
            _emit_machine(ctx, {"packs": [summary.as_dict() for summary in summaries]})
            return
        table = Table(title="Migration domain packs")
        table.add_column("Name")
        table.add_column("Title")
        table.add_column("Version")
        table.add_column("Jurisdiction")
        for summary in summaries:
            table.add_row(summary.name, summary.title, summary.version, summary.jurisdiction or "General")
        console.print(table)
    except typer.Exit:
        raise
    except Exception as exc:
        handle_error(ctx, exc)


@migrate_app.command("inventory")
def import_inventory(
    ctx: typer.Context,
    inventory_file: Annotated[Path, typer.Argument(help="Dated inventory YAML or JSON file")],
    project_file: Annotated[Path, typer.Argument(help="Migration project used for targets and evidence scope")],
    observed_at: Annotated[str | None, typer.Option(help="Exact snapshot timestamp with timezone")] = None,
    review_file: Annotated[Path | None, typer.Option("--review", help="Reviewed dependencies and mappings")] = None,
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="Write a draft migration project YAML file")
    ] = None,
) -> None:
    """Import local inventory and prepare a migration project for review."""
    try:
        request = InventoryMigrationInput(
            inventory=_read_mapping(inventory_file, "dated inventory"),
            project=_read_mapping(project_file, "migration project"),
            observed_at=observed_at,
            review=_read_mapping(review_file, "inventory review") if review_file else None,
        )
        draft = request.build()
        if draft.project:
            _write_yaml(ctx, draft.project, output)
        if is_json_mode(ctx):
            _emit_machine(ctx, draft.as_dict())
            return
        intake = draft.intake
        console.print(f"Inventory at {intake.observed_at.isoformat()}: {intake.coverage}", markup=False)
        console.print(f"Snapshot digest: {intake.snapshot_digest}", markup=False)
        if intake.dependencies:
            dependencies = Table(title="Inventory dependencies")
            dependencies.add_column("Dependency")
            dependencies.add_column("Origin")
            dependencies.add_column("Decision")
            dependencies.add_column("ID")
            for row in intake.dependencies:
                decision = row.decision or "pending"
                if not row.source_observed or not row.target_observed:
                    decision += " (endpoint unobserved)"
                dependencies.add_row(Text(f"{row.source} → {row.target}"), row.origin, decision, row.id)
            console.print(dependencies)
        for warning in intake.blockers():
            console.print(warning, markup=False)
        if intake.unmapped_assets:
            console.print("Unmapped assets: " + ", ".join(intake.unmapped_assets), markup=False)
        if draft.project is None:
            console.print("No observed assets are available for a project draft.")
        elif output:
            console.print(f"Draft project written to {output}", markup=False)
    except typer.Exit:
        raise
    except Exception as exc:
        handle_error(ctx, exc)


@migrate_app.command("plan")
def plan_migration(
    ctx: typer.Context,
    project_file: Annotated[Path, typer.Argument(help="Migration project YAML or JSON file")],
    output: Annotated[Path | None, typer.Option("--output", "-o", help="Write assessment YAML")] = None,
    pack: Annotated[str | None, typer.Option("--pack", help="Override the project's domain pack")] = None,
) -> None:
    """Build dependency-ordered waves, economics, and acceptance gates."""
    try:
        project = _load_project(project_file, pack=pack)
        assessment = MigrationPlanner().plan(project, pack_name=pack)
        _write_yaml(ctx, assessment, output)
        if is_json_mode(ctx):
            _emit_machine(ctx, {"assessment": assessment.as_dict()})
            return
        _render_assessment(assessment)
        if output:
            console.print(Text(f"Assessment written to {plain_text(str(output))}"))
    except typer.Exit:
        raise
    except Exception as exc:
        handle_error(ctx, exc)


@migrate_app.command("verify")
def verify_migration(
    ctx: typer.Context,
    project_file: Annotated[Path, typer.Argument(help="Migration project YAML or JSON file")],
    evidence_file: Annotated[Path, typer.Argument(help="Evidence YAML or JSON file")],
    output: Annotated[Path | None, typer.Option("--output", "-o", help="Write evidence-pack YAML")] = None,
    pack: Annotated[str | None, typer.Option("--pack", help="Override the project's domain pack")] = None,
) -> None:
    """Check recorded evidence and block closure when required gates fail."""
    try:
        project, evidence = _load_verification_inputs(project_file, evidence_file, pack=pack)
        assessment = MigrationPlanner().plan(project, pack_name=pack)
        evidence_pack = EvidenceEvaluator().evaluate(assessment, evidence)
        _write_yaml(ctx, evidence_pack, output)
        if is_json_mode(ctx):
            _emit_machine(ctx, {"evidence_pack": evidence_pack.as_dict()})
        else:
            if not assessment.transition.complete:
                console.print("Transition plan incomplete")
                blockers = [
                    warning
                    for warning in assessment.transition.warnings
                    if not warning.startswith(MigrationPlanner.COST_WARNING_PREFIX)
                ]
                for reason in blockers or ["Review the migration plan for unresolved work."]:
                    console.print(Text(f"- {plain_text(reason)}"))
            _render_evidence(evidence_pack, assessment)
            if output:
                console.print(Text(f"Evidence pack written to {plain_text(str(output))}"))
        if not evidence_pack.closed:
            raise typer.Exit(2)
    except typer.Exit:
        raise
    except Exception as exc:
        handle_error(ctx, exc)


@migrate_app.command("demo")
def migration_demo(ctx: typer.Context) -> None:
    """Run the packaged PH telco proof project entirely offline."""
    try:
        result = run_demo("ph_telco")
        if is_json_mode(ctx):
            _emit_machine(
                ctx,
                {
                    "assessment": result.assessment.as_dict(),
                    "evidence_pack": result.evidence_pack.as_dict(),
                },
            )
            return
        console.print(
            f"[bold]Packaged proof project:[/bold] {result.project.name} "
            f"({len(result.assessment.transition.waves)} waves)"
        )
        _render_assessment(result.assessment)
        _render_evidence(result.evidence_pack, result.assessment)
    except typer.Exit:
        raise
    except Exception as exc:
        handle_error(ctx, exc)
