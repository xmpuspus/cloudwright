from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

import typer
from cloudwright import ArchSpec
from cloudwright.cost import CostEngine
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from cloudwright_cli.commands.compare import read_providers
from cloudwright_cli.output import emit_success, err_console, is_json_mode

console = Console()


def cost(
    ctx: typer.Context,
    spec_file: Annotated[Path, typer.Argument(help="Path to spec YAML file", exists=True)],
    compare: Annotated[str | None, typer.Option(help="Comma-separated providers to compare")] = None,
    pricing_tier: Annotated[
        str | None, typer.Option(help="Pricing tier (on_demand, reserved_1yr, reserved_3yr, spot)")
    ] = None,
    workload_profile: Annotated[
        str | None,
        typer.Option(
            "--workload-profile",
            "-w",
            help="Workload sizing profile (small, medium, large, enterprise). "
            "Sets realistic defaults for request volumes, storage, node counts, and data transfer.",
        ),
    ] = None,
    saved: Annotated[bool, typer.Option("--saved", help="Use the quote embedded in the file.")] = False,
    carbon: Annotated[
        bool,
        typer.Option("--carbon", help="Include a CO2e carbon footprint estimate."),
    ] = False,
    focus: Annotated[
        bool,
        typer.Option("--focus", help="Output forecast rows with legacy FOCUS CSV columns."),
    ] = False,
    output: Annotated[
        Path | None,
        typer.Option("-o", "--output", help="Write FOCUS CSV to this file instead of stdout."),
    ] = None,
) -> None:
    """Show cost breakdown for an architecture spec."""
    if workload_profile:
        from cloudwright.cost import VALID_WORKLOAD_PROFILES

        if workload_profile not in VALID_WORKLOAD_PROFILES:
            console.print(
                f"[red]Invalid workload profile:[/red] {workload_profile!r}. "
                f"Choose from: {', '.join(sorted(VALID_WORKLOAD_PROFILES))}"
            )
            raise typer.Exit(1)

    providers = read_providers(compare, "--compare") if compare else []
    spec = ArchSpec.from_file(spec_file)
    tier = pricing_tier or "on_demand"

    if saved:
        if spec.cost_estimate is None:
            raise typer.BadParameter("This architecture has no saved quote.", param_hint="--saved")
        if pricing_tier or workload_profile or compare:
            raise typer.BadParameter(
                "Saved quotes cannot be repriced or compared across providers.", param_hint="--saved"
            )
        tier = spec.cost_estimate.pricing_tier or tier
    else:
        spec = CostEngine().price(spec, pricing_tier=tier, workload_profile=workload_profile, require_known=True)

    # --focus: emit FOCUS CSV and exit
    if focus:
        from cloudwright.focus import to_focus_csv

        csv_text = to_focus_csv(spec.cost_estimate, pricing_tier=tier)
        if output:
            output.write_text(csv_text, encoding="utf-8")
            console.print(f"Forecast CSV written to {output}")
        else:
            sys.stdout.write(csv_text)
        err_console.print("FOCUS CSV amounts are modeled estimates, not invoiced charges.")
        if spec.cost_estimate.unpriced_components:
            parts = escape(", ".join(spec.cost_estimate.unpriced_components))
            err_console.print(
                f"[yellow]Warning:[/yellow] the CSV has no row for {parts}, because the price is unknown."
            )
        omitted = len(spec.cost_estimate.omitted_transfer_connections)
        if omitted:
            noun = "connection" if omitted == 1 else "connections"
            err_console.print(f"[yellow]Warning:[/yellow] the estimate excludes transfer costs for {omitted} {noun}.")
        return

    if is_json_mode(ctx):
        estimate = spec.cost_estimate.model_dump(exclude_none=True)
        if spec.cost_estimate.unpriced_components or spec.cost_estimate.omitted_transfer_connections:
            estimate["priced_subtotal"] = estimate["monthly_total"]
            estimate["total_complete"] = False
        if spec.cost_estimate.unpriced_components:
            estimate["monthly_total"] = None
        payload: dict = {"estimate": estimate, "source": "saved" if saved else "current"}
        if providers:
            alternatives = CostEngine().compare_providers(
                spec, providers, pricing_tier=tier, workload_profile=workload_profile, require_known=True
            )
            payload["alternatives"] = [
                {**alt.model_dump(exclude={"spec"}), "region": alt.spec.cost_estimate.region} for alt in alternatives
            ]
        if carbon:
            from cloudwright.carbon import estimate_carbon

            payload["carbon"] = estimate_carbon(spec)
        emit_success(ctx, payload)
        return

    if providers:
        _print_multi_cloud_table(spec, providers, tier, workload_profile)
    else:
        _print_single_cost_table(spec)

    if carbon:
        from cloudwright.carbon import estimate_carbon

        _print_carbon_table(spec, estimate_carbon(spec))


def _print_single_cost_table(spec: ArchSpec) -> None:
    if not spec.cost_estimate:
        console.print("[yellow]No cost estimate in spec. Run 'cloudwright design' to generate one.[/yellow]")
        return

    est = spec.cost_estimate
    region_note = ""
    if est.region_multiplier != 1.0:
        region_note = f" (region multiplier: {est.region_multiplier:.2f}x vs us-east-1)"

    title = f"Cost Breakdown — {escape(spec.name)}{region_note}"
    if est.unpriced_components:
        console.print(f"Total unknown. No price for {escape(', '.join(est.unpriced_components))}.")
    if est.omitted_transfer_connections:
        console.print(f"Transfer volumes were unavailable for {len(est.omitted_transfer_connections)} connections.")
    if est.unpriced_components or est.omitted_transfer_connections:
        title += " (priced subtotal)"
    table = Table(title=title, show_footer=True)
    table.add_column("Component", style="cyan")
    table.add_column("Service")
    table.add_column("Monthly", justify="right", footer=f"${est.monthly_total:,.2f}")
    table.add_column("Confidence", justify="center")
    table.add_column("Notes", style="dim")

    comp_map = {c.id: c for c in spec.components}
    conf_styles = {"high": "green", "medium": "yellow"}
    for item in est.breakdown:
        comp = comp_map.get(item.component_id)
        svc_label = comp.service if comp else item.service
        conf_style = conf_styles.get(item.confidence, "red")
        table.add_row(
            escape(item.component_id),
            escape(svc_label),
            f"${item.monthly:,.2f}",
            f"[{conf_style}]{escape(item.confidence)}[/{conf_style}]",
            escape(item.notes),
        )

    console.print(table)

    prices_as_of = est.prices_as_of or est.as_of
    console.print(f"[dim]Prices as of {escape(prices_as_of)}. {escape(est.pricing_confidence_detail)}.[/dim]")

    if est.pricing_confidence != "high":
        console.print(
            "[yellow]Pricing confidence: low[/yellow] — one or more services used formula/fallback "
            "pricing, not real catalog data. Treat totals as rough estimates."
        )


def _print_multi_cloud_table(
    spec: ArchSpec, providers: list[str], pricing_tier: str, workload_profile: str | None
) -> None:
    all_providers = list(dict.fromkeys([spec.provider, *providers]))
    alternatives_map: dict = {spec.provider: spec}

    engine = CostEngine()
    with console.status("Computing alternatives..."):
        alts = engine.compare_providers(
            spec, providers, pricing_tier=pricing_tier, workload_profile=workload_profile, require_known=True
        )
        for alt in alts:
            if alt.spec:
                alternatives_map[alt.provider] = alt.spec

    table = Table(title=f"Multi-Cloud Comparison — {escape(spec.name)}")
    table.add_column("Component", style="cyan")

    for p in all_providers:
        table.add_column(p.upper(), justify="right")

    comp_ids = [c.id for c in spec.components]
    for cid in comp_ids:
        row = [cid]
        for p in all_providers:
            s = alternatives_map.get(p)
            if s and s.cost_estimate:
                item = next((i for i in s.cost_estimate.breakdown if i.component_id == cid), None)
                row.append(f"${item.monthly:,.2f}" if item else "-")
            else:
                row.append("-")
        table.add_row(*row)

    totals = []
    subtotals = []
    confidences = []
    for p in all_providers:
        s = alternatives_map.get(p)
        estimate = s.cost_estimate if s else None
        if estimate is None:
            totals.append("-")
            subtotals.append("-")
            confidences.append("-")
            continue
        complete = not (estimate.unpriced_components or estimate.omitted_transfer_connections)
        amount = f"${estimate.monthly_total:,.2f}"
        totals.append(amount if complete else "Unknown")
        subtotals.append("-" if complete else amount)
        confidences.append(estimate.pricing_confidence)
    table.add_section()
    table.add_row("[bold]TOTAL[/bold]", *totals)
    if "Unknown" in totals:
        table.add_row("Priced subtotal", *subtotals)
    table.add_row("[dim]Confidence[/dim]", *[f"[dim]{c}[/dim]" for c in confidences])

    console.print(table)
    console.print(
        "[dim]A subtotal excludes unpriced components and unknown transfers. See the Confidence row above.[/dim]"
    )


def _print_carbon_table(spec: ArchSpec, carbon: dict) -> None:
    table = Table(title=f"Carbon Estimate — {escape(spec.name)} ({escape(carbon['region'])})")
    table.add_column("Component", style="cyan")
    table.add_column("Service")
    table.add_column("Power basis")
    table.add_column("Watts", justify="right")
    table.add_column("kWh/mo", justify="right")
    table.add_column("kgCO2e/mo", justify="right")

    for item in carbon["breakdown"]:
        table.add_row(
            item["component_id"],
            escape(item["service"]),
            item["power_basis"],
            f"{item['watts']:.1f}",
            f"{item['kwh_per_month']:.2f}",
            f"{item['kg_co2e_per_month']:.3f}",
        )

    console.print(table)
    console.print(
        f"[bold]Total:[/bold] {carbon['total_kg_co2e_per_month']:.3f} kgCO2e/month  "
        f"[dim](grid: {carbon['grid_intensity_g_per_kwh']} gCO2e/kWh, "
        f"PUE: {carbon['assumptions']['pue']})[/dim]"
    )
    assumptions = carbon["assumptions"]
    region_note = " (default region)" if assumptions["region_defaulted"] else ""
    console.print(f"Grid factor: {assumptions['grid_intensity_basis']}{region_note}")
    console.print(f"[dim]{assumptions['scope']} {assumptions['disclaimer']}[/dim]")
