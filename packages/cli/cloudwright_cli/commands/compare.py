from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from cloudwright import ArchSpec
from cloudwright.alternatives import CorrectionOptions, DemandFloor, compare_corrections
from cloudwright.cost import CostEngine
from cloudwright.providers import PROVIDERS
from cloudwright.spec import Alternative
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from cloudwright_cli.output import emit_error, emit_success, err_console, is_json_mode

console = Console()


def read_providers(names: str, option: str) -> list[str]:
    providers = [name.strip().lower() for name in names.split(",") if name.strip()]
    if unknown := [name for name in providers if name not in PROVIDERS]:
        raise typer.BadParameter(f"Unknown: {', '.join(unknown)}. Use {', '.join(PROVIDERS)}.", param_hint=option)
    return providers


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
    target_providers = read_providers(providers, "--providers")
    if not target_providers:
        err_console.print("[red]Error:[/red] --providers requires at least one provider")
        raise typer.Exit(1)

    spec = ArchSpec.from_file(spec_file)

    engine = CostEngine()
    with console.status("Pricing provider alternatives..."):
        quote = engine.estimate(spec, require_known=True)
        alternatives = engine.compare_providers(spec, target_providers, require_known=True)
    complete = not (quote.unpriced_components or quote.omitted_transfer_connections)
    baseline = Alternative(
        provider=spec.provider,
        monthly_total=quote.monthly_total if complete else None,
        total_complete=complete,
        priced_subtotal=None if complete else quote.monthly_total,
        spec=spec,
        pricing_confidence=quote.pricing_confidence,
        pricing_confidence_detail=quote.pricing_confidence_detail,
    )
    comparisons = [baseline, *alternatives]
    regions = {alt.provider: alt.spec.cost_estimate.region for alt in alternatives} | {spec.provider: quote.region}

    if is_json_mode(ctx):
        data = {
            "baseline": spec.provider,
            "providers": {
                alt.provider: {
                    "region": regions[alt.provider],
                    "monthly_total": alt.monthly_total,
                    "total_complete": alt.total_complete,
                    "priced_subtotal": alt.priced_subtotal,
                    "pricing_confidence": alt.pricing_confidence,
                    "pricing_confidence_detail": alt.pricing_confidence_detail,
                    "key_differences": alt.key_differences,
                    "components": [c.model_dump() for c in alt.spec.components] if alt.spec else [],
                }
                for alt in comparisons
            },
        }
        emit_success(ctx, {"comparison": data})
        return

    # Side-by-side service comparison
    table = Table(title=f"Provider Comparison — {escape(spec.name)}")
    table.add_column("Component", style="cyan")
    table.add_column("Original Label")
    for alt in comparisons:
        table.add_column(alt.provider.upper())

    for comp in spec.components:
        row = [comp.id, escape(comp.label)]
        for alt in comparisons:
            mapped = next((c for c in alt.spec.components if c.id == comp.id), None) if alt.spec else None
            row.append(escape(mapped.service) if mapped else "-")
        table.add_row(*row)

    console.print(table)

    # Monthly totals
    totals_table = Table(title="Monthly Cost Totals", show_header=True)
    totals_table.add_column("Provider")
    totals_table.add_column("Region")
    totals_table.add_column("Monthly Total", justify="right")
    totals_table.add_column("Priced Subtotal", justify="right")
    totals_table.add_column("Confidence", justify="center")
    totals_table.add_column("Key Differences", style="dim", overflow="fold")

    for alt in comparisons:
        diffs = "(baseline)" if alt is baseline else ", ".join(alt.key_differences)
        totals_table.add_row(
            alt.provider.upper(),
            escape(regions[alt.provider]),
            f"${alt.monthly_total:,.2f}" if alt.monthly_total is not None else "Unknown",
            f"${alt.priced_subtotal:,.2f}" if alt.priced_subtotal is not None else "-",
            alt.pricing_confidence,
            escape(diffs),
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
