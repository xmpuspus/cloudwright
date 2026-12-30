"""Drift detection — compare design spec against deployed infrastructure."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table

from cloudwright_cli.output import emit_success, err_console, is_json_mode
from cloudwright_cli.utils import handle_error

console = Console()


def drift(
    ctx: typer.Context,
    spec_file: Annotated[str, typer.Argument(help="Path to the design ArchSpec YAML")],
    infra_file: Annotated[str, typer.Argument(help="Path to Terraform .tfstate or CloudFormation template")],
    fmt: Annotated[
        str, typer.Option("--format", "-f", help="Format: inventory, terraform-state, terraform, cloudformation, auto")
    ] = "auto",
    remediate: Annotated[
        bool,
        typer.Option(
            "--remediate",
            help="Show cost/quality delta and terraform plan preview to close drift (read-only).",
        ),
    ] = False,
    run_plan: Annotated[
        bool,
        typer.Option("--run-plan", help="With --remediate: attempt a real terraform plan (needs credentials)."),
    ] = False,
    observed_at: Annotated[str | None, typer.Option(help="Select or supply an RFC 3339 observation time.")] = None,
    max_age_hours: Annotated[int | None, typer.Option(min=0, help="Maximum age for a current observation.")] = None,
) -> None:
    """Compare design spec against deployed infrastructure to detect drift."""
    try:
        from cloudwright.drift import detect_drift

        if not Path(spec_file).exists():
            err_console.print(f"[red]Error:[/red] Design spec not found: {spec_file}")
            raise typer.Exit(1)
        if not Path(infra_file).exists():
            err_console.print(f"[red]Error:[/red] Infrastructure file not found: {infra_file}")
            raise typer.Exit(1)

        if fmt in {"inventory", "terraform-state"} or (fmt == "auto" and observed_at is not None):
            if run_plan:
                raise ValueError("Inventory drift can produce a local remediation summary without requesting a plan.")
            _run_inventory_drift(ctx, spec_file, infra_file, fmt, observed_at, max_age_hours, remediate)
            return

        with console.status("Detecting drift..."):
            report = detect_drift(spec_file, infra_file, infra_format=fmt)

        if remediate:
            _run_remediate(ctx, report, run_plan=run_plan)
            return

        if is_json_mode(ctx):
            result = {
                "evidence_kind": "imported-design-projection",
                "drift_score": report.drift_score,
                "drifted_components": report.drifted_components,
                "extra_components": report.extra_components,
                "missing_components": report.missing_components,
                "diff": report.diff.model_dump(),
                "summary": report.summary,
            }
            emit_success(ctx, {"drift": result})
            return

        score_color = "green" if report.drift_score == 0 else "yellow" if report.drift_score < 0.3 else "red"

        console.print(Rule("[bold]Cloudwright Drift Detection[/bold]"))
        console.print(
            Panel(
                f"[{score_color}]Drift Score: {report.drift_score:.0%}[/{score_color}]\n[dim]{report.summary}[/dim]",
                title=f"[dim]{Path(spec_file).name}[/dim] vs [dim]{Path(infra_file).name}[/dim]",
            )
        )

        if report.drift_score == 0:
            return

        if report.missing_components:
            console.print(f"\n[bold red]Missing from deployment ({len(report.missing_components)})[/bold red]")
            for cid in report.missing_components:
                console.print(f"  [red]-[/red] {cid}")

        if report.extra_components:
            console.print(f"\n[bold yellow]Extra in deployment ({len(report.extra_components)})[/bold yellow]")
            for cid in report.extra_components:
                console.print(f"  [yellow]+[/yellow] {cid}")

        if report.drifted_components:
            table = Table(title=f"Configuration Drift ({len(report.drifted_components)} components)")
            table.add_column("Component", style="cyan")
            table.add_column("Field")
            table.add_column("Design", style="green")
            table.add_column("Deployed", style="red")
            for change in report.diff.changed:
                table.add_row(change.component_id, change.field, change.old_value, change.new_value)
            console.print()
            console.print(table)

        if report.diff.compliance_impact:
            console.print("\n[bold red]Compliance Impact[/bold red]")
            for impact in report.diff.compliance_impact:
                console.print(f"  [red]![/red] {impact}")

    except typer.Exit:
        raise
    except Exception as e:
        handle_error(ctx, e)


def _run_inventory_drift(
    ctx: typer.Context,
    spec_file: str,
    infra_file: str,
    fmt: str,
    observed_at: str | None,
    max_age_hours: int | None,
    remediate: bool,
) -> None:
    from cloudwright.importer.inventory import DatedInventory
    from cloudwright.importer.terraform_state import TerraformStateImporter
    from cloudwright.inventory_drift import compare_inventory
    from cloudwright.remediation import preview_inventory_remediation
    from cloudwright.spec import ArchSpec

    approved = ArchSpec.from_file(Path(spec_file))
    when = datetime.fromisoformat(observed_at) if observed_at else None
    if fmt == "terraform-state" or (fmt == "auto" and Path(infra_file).suffix == ".tfstate"):
        if when is None:
            raise ValueError("Reading Terraform state as an observation requires --observed-at.")
        source = TerraformStateImporter().read_observation(
            infra_file, observed_at=when, provider=approved.provider, region=approved.region
        )
    else:
        source = DatedInventory.model_validate_json(Path(infra_file).read_bytes())
    report = compare_inventory(
        source,
        approved=approved,
        observed_at=when,
        max_age=timedelta(hours=max_age_hours) if max_age_hours is not None else None,
    )
    preview = preview_inventory_remediation(report) if remediate else None
    if is_json_mode(ctx):
        emit_success(
            ctx, {"drift": report.model_dump(mode="json") | {"complete": report.complete}, "remediation": preview}
        )
        return
    print(f"Inventory observed {report.observed_at.isoformat()} in {report.provider}/{report.region}")
    print(f"Coverage: {report.coverage}. Evidence {'complete' if report.complete else 'incomplete'}.")
    for row in report.resources:
        print(f"{row.identity} ({row.service}): {row.status}")
        for field in row.attributes:
            found = str(field.observed) if field.known else "unobserved"
            print(f"  {field.attribute}: approved {field.approved}, observed {found}")
    if preview is not None:
        print(f"Remediation preview: {preview['status']}")


def _run_remediate(ctx: typer.Context, report: Any, *, run_plan: bool) -> None:
    from cloudwright.remediation import remediate as compute_remediation

    with console.status("Computing remediation plan..."):
        result = compute_remediation(report.deployed_spec, report.design_spec, run_plan=run_plan)

    if is_json_mode(ctx):
        emit_success(ctx, {"remediation": result})
        return

    console.print(Rule("[bold]Cloudwright Remediation Preview[/bold]"))
    console.print(Panel(result["summary"], title="Summary"))

    drift_items = result["drift"]
    if drift_items:
        table = Table(title=f"Changes to close drift ({len(drift_items)})")
        table.add_column("Action", style="cyan")
        table.add_column("Component")
        table.add_column("Detail")
        for item in drift_items:
            action = item["change"]
            cid = item.get("id", "")
            detail = ""
            if action == "modify":
                detail = f"{item.get('field')}: {item.get('from')} -> {item.get('to')}"
            elif action == "add":
                detail = item.get("service", "")
            elif action == "remove":
                detail = item.get("service", "")
            color = {"add": "green", "remove": "red", "modify": "yellow"}.get(action, "white")
            table.add_row(f"[{color}]{action}[/{color}]", cid, detail)
        console.print()
        console.print(table)
    else:
        console.print("[green]No drift changes required.[/green]")

    cd = result["cost_delta"]
    sign = "+" if cd["delta"] >= 0 else ""
    console.print(
        f"\n[bold]Cost delta:[/bold] {sign}${cd['delta']:,.2f}/mo (${cd['current']:,.2f} -> ${cd['desired']:,.2f})"
    )

    qd = result["quality_delta"]
    q_sign = "+" if qd["delta"] >= 0 else ""
    q_color = "green" if qd["delta"] >= 0 else "red"
    console.print(
        f"[bold]Quality delta:[/bold] [{q_color}]{q_sign}{qd['delta']:.1f} pts[/{q_color}] "
        f"(grade {qd['current_grade']} -> {qd['desired_grade']})"
    )

    plan = result["plan"]
    plan_color = "green" if plan.get("ok") else "red"
    if run_plan:
        preview = plan.get("preview")
        if preview is not None:
            plan_label = f"preview {preview['status']}"
        else:
            plan_label = "preview passed" if plan.get("plan_ran") else "preview outcome unavailable"
    else:
        plan_label = "valid" if plan.get("validated") else "not validated"
    console.print(f"[bold]Plan ([/bold]{plan['tool']}[bold]):[/bold] [{plan_color}]{plan_label}[/{plan_color}]")
    for msg in plan.get("messages", []):
        console.print(f"  [dim]{msg}[/dim]")
