from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from cloudwright import Architect, ArchSpec
from cloudwright.alternatives import CorrectionOptions, DemandFloor, compare_corrections
from rich.console import Console
from rich.table import Table
from rich.text import Text

from cloudwright_cli.output import emit_error, emit_success, err_console, is_json_mode

console = Console()


def compare(
    ctx: typer.Context,
    spec_file: Annotated[Path, typer.Argument(help="Path to spec YAML file", exists=True)],
    providers: Annotated[str | None, typer.Option(help="Comma-separated target providers")] = None,
    corrections: Annotated[bool, typer.Option("--corrections", help="Rank offline budget corrections.")] = False,
    baseline: Annotated[
        Path | None, typer.Option(help="Approved sizing reference for corrections.", exists=True)
    ] = None,
    candidate: Annotated[
        list[Path] | None, typer.Option(help="Recheck an edited architecture. Repeat as needed.")
    ] = None,
    budget: Annotated[float | None, typer.Option(help="Monthly ceiling in USD for corrections.")] = None,
    minimum_count: Annotated[
        list[str] | None, typer.Option(help="Demand floor, such as web=2 or cluster.node_count=4.")
    ] = None,
    region: Annotated[
        list[str] | None, typer.Option(help="Permitted region for corrections. Repeat as needed.")
    ] = None,
    compliance: Annotated[
        list[str] | None, typer.Option(help="Assess a control framework in every correction.")
    ] = None,
    pricing_tier: Annotated[str, typer.Option(help="Pricing tier for all correction estimates.")] = "on_demand",
    workload_profile: Annotated[str | None, typer.Option(help="Workload profile for all correction estimates.")] = None,
    assume_zero_transfer: Annotated[
        bool, typer.Option("--assume-zero-transfer", help="Treat unmeasured transfers as zero in every estimate.")
    ] = False,
) -> None:
    """Compare cloud providers or rank offline architecture corrections."""
    if corrections:
        if providers is not None:
            emit_error(ctx, ValueError("--providers and --corrections select separate comparison modes"), exit_code=2)
        _compare_corrections(
            ctx,
            spec_file,
            baseline,
            candidate or [],
            budget,
            minimum_count or [],
            region or [],
            compliance or [],
            pricing_tier,
            workload_profile,
            assume_zero_transfer,
        )
        return
    if any(
        flag is not None for flag in (baseline, candidate, budget, minimum_count, region, compliance, workload_profile)
    ) or (assume_zero_transfer or pricing_tier != "on_demand"):
        emit_error(ctx, ValueError("Select --corrections to use budget, demand, or candidate options"), exit_code=2)
    if providers is None:
        emit_error(ctx, ValueError("Select --providers or --corrections"), exit_code=2)
    target_providers = [p.strip() for p in providers.split(",") if p.strip()]
    if not target_providers:
        err_console.print("[red]Error:[/red] --providers requires at least one provider")
        raise typer.Exit(1)

    spec = ArchSpec.from_file(spec_file)

    with console.status("Generating alternatives..."):
        alts = Architect().compare(spec, target_providers)

    all_providers = [spec.provider] + [a.provider for a in alts]
    alt_map = {spec.provider: spec}
    for alt in alts:
        if alt.spec:
            alt_map[alt.provider] = alt.spec

    if is_json_mode(ctx):
        origin_total = spec.cost_estimate.monthly_total if spec.cost_estimate else 0.0
        origin_confidence = spec.cost_estimate.pricing_confidence if spec.cost_estimate else "-"
        origin_confidence_detail = spec.cost_estimate.pricing_confidence_detail if spec.cost_estimate else ""
        data = {
            "baseline": spec.provider,
            "providers": {
                spec.provider: {
                    "monthly_total": origin_total,
                    "pricing_confidence": origin_confidence,
                    "pricing_confidence_detail": origin_confidence_detail,
                    "components": [c.model_dump() for c in spec.components],
                }
            },
        }
        for alt in alts:
            data["providers"][alt.provider] = {
                "monthly_total": alt.monthly_total,
                "pricing_confidence": alt.pricing_confidence,
                "pricing_confidence_detail": alt.pricing_confidence_detail,
                "key_differences": alt.key_differences,
                "components": [c.model_dump() for c in alt.spec.components] if alt.spec else [],
            }
        emit_success(ctx, {"comparison": data})
        return

    # Side-by-side service comparison
    table = Table(title=f"Provider Comparison — {spec.name}")
    table.add_column("Component", style="cyan")
    table.add_column("Original Label")
    for p in all_providers:
        table.add_column(p.upper())

    for comp in spec.components:
        row = [comp.id, comp.label]
        for p in all_providers:
            s = alt_map.get(p)
            if s:
                mapped = next((c for c in s.components if c.id == comp.id), None)
                row.append(mapped.service if mapped else "-")
            else:
                row.append("-")
        table.add_row(*row)

    console.print(table)

    # Monthly totals
    totals_table = Table(title="Monthly Cost Totals", show_header=True)
    totals_table.add_column("Provider")
    totals_table.add_column("Monthly Total", justify="right")
    totals_table.add_column("Confidence", justify="center")
    totals_table.add_column("Key Differences", style="dim")

    origin_total = spec.cost_estimate.monthly_total if spec.cost_estimate else 0.0
    origin_confidence = spec.cost_estimate.pricing_confidence if spec.cost_estimate else "-"
    totals_table.add_row(
        spec.provider.upper(),
        f"${origin_total:,.2f}" if origin_total else "-",
        origin_confidence,
        "(baseline)",
    )
    for alt in alts:
        diffs = ", ".join(alt.key_differences[:3]) if alt.key_differences else ""
        totals_table.add_row(
            alt.provider.upper(),
            f"${alt.monthly_total:,.2f}" if alt.monthly_total else "-",
            alt.pricing_confidence,
            diffs,
        )

    console.print(totals_table)
    console.print(
        "[dim]Non-AWS estimates typically rely on formula/fallback pricing rather than "
        "real catalog data. Check the Confidence column before treating totals as comparable.[/dim]"
    )


def parse_demand_floors(entries: list[str]) -> list[DemandFloor]:
    floors = []
    for entry in entries:
        target, equals, minimum = entry.partition("=")
        component, separator, field = target.partition(".")
        if not equals or not component:
            raise ValueError("Demand floors use component=number or component.field=number")
        floors.append(DemandFloor(component_id=component, field=field if separator else "count", minimum=int(minimum)))
    return floors


def _compare_corrections(
    ctx: typer.Context,
    spec_file: Path,
    baseline: Path | None,
    candidates: list[Path],
    budget: float | None,
    minimum_counts: list[str],
    regions: list[str],
    compliance: list[str],
    pricing_tier: str,
    workload_profile: str | None,
    assume_zero_transfer: bool,
) -> None:
    try:
        options = CorrectionOptions(
            budget_monthly=budget,
            demand_floors=parse_demand_floors(minimum_counts),
            regions=regions,
            compliance=compliance,
            pricing_tier=pricing_tier,
            assume_zero_transfer=assume_zero_transfer,
            **({"workload_profile": workload_profile} if workload_profile is not None else {}),
        )
        edits = {path.stem: ArchSpec.from_file(path) for path in candidates}
        if len(edits) != len(candidates):
            raise ValueError("Use unique filenames for edited candidates")
        report = compare_corrections(
            ArchSpec.from_file(spec_file),
            options,
            baseline=ArchSpec.from_file(baseline) if baseline else None,
            candidates=edits,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        emit_error(ctx, exc, exit_code=2)
        return
    if is_json_mode(ctx):
        emit_success(ctx, {"comparison": report.model_dump(mode="json")})
        return
    table = Table(title="Costed corrections")
    for column in ("Choice", "USD / month", "Change / month", "Edits", "Result"):
        table.add_column(column)
    for row in [report.current, *report.candidates]:
        table.add_row(
            Text(row.id),
            f"{row.monthly_total:,.2f}" if row.monthly_total is not None else "Unknown",
            f"{row.delta_monthly:+,.2f}" if row.delta_monthly is not None else "Unknown",
            str(row.edit_count),
            Text("\n".join(finding.reason for finding in row.rejected_because)) if row.rejected_because else "Eligible",
        )
    console.print(table)
    typer.echo(f"Preferred correction is {report.preferred_id}." if report.preferred_id else "No eligible corrections.")
