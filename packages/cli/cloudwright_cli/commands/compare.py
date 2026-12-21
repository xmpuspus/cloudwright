from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from cloudwright import ArchSpec
from cloudwright.cost import CostEngine
from cloudwright.design_constraints import design_options
from cloudwright.spec import Alternative
from rich.console import Console
from rich.table import Table

from cloudwright_cli.output import emit_success, err_console, is_json_mode

console = Console()


def compare(
    ctx: typer.Context,
    spec_file: Annotated[Path, typer.Argument(help="Path to spec YAML file", exists=True)],
    providers: Annotated[str, typer.Option(help="Comma-separated target providers")],
) -> None:
    """Compare an architecture across multiple cloud providers."""
    target_providers = [p.strip() for p in providers.split(",") if p.strip()]
    if not target_providers:
        err_console.print("[red]Error:[/red] --providers requires at least one provider")
        raise typer.Exit(1)

    spec = ArchSpec.from_file(spec_file)

    engine = CostEngine()
    workload = design_options(spec).workload_profile
    with console.status("Pricing provider alternatives..."):
        quote = engine.estimate(spec, workload_profile=workload, require_known=True)
        alternatives = engine.compare_providers(spec, target_providers, workload_profile=workload, require_known=True)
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

    if is_json_mode(ctx):
        data = {
            "baseline": spec.provider,
            "providers": {
                alt.provider: {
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
    table = Table(title=f"Provider Comparison — {spec.name}")
    table.add_column("Component", style="cyan")
    table.add_column("Original Label")
    for alt in comparisons:
        table.add_column(alt.provider.upper())

    for comp in spec.components:
        row = [comp.id, comp.label]
        for alt in comparisons:
            mapped = next((c for c in alt.spec.components if c.id == comp.id), None) if alt.spec else None
            row.append(mapped.service if mapped else "-")
        table.add_row(*row)

    console.print(table)

    # Monthly totals
    totals_table = Table(title="Monthly Cost Totals", show_header=True)
    totals_table.add_column("Provider")
    totals_table.add_column("Monthly Total", justify="right")
    totals_table.add_column("Priced Subtotal", justify="right")
    totals_table.add_column("Confidence", justify="center")
    totals_table.add_column("Key Differences", style="dim")

    for alt in comparisons:
        diffs = "(baseline)" if alt is baseline else ", ".join(alt.key_differences[:3])
        totals_table.add_row(
            alt.provider.upper(),
            f"${alt.monthly_total:,.2f}" if alt.monthly_total is not None else "Unknown",
            f"${alt.priced_subtotal:,.2f}" if alt.priced_subtotal is not None else "-",
            alt.pricing_confidence,
            diffs,
        )

    console.print(totals_table)
    console.print(
        "[dim]Non-AWS estimates typically rely on formula/fallback pricing rather than "
        "real catalog data. Check the Confidence column before treating totals as comparable.[/dim]"
    )
