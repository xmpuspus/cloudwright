from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated

import typer
from cloudwright import Architect, Constraints
from cloudwright.ascii_diagram import render_ascii, render_next_steps
from cloudwright.designer import (
    TEMPLATE_MIN_CONFIDENCE,
    _build_constraint_prompt,
    _default_region,
    _design_input,
    _match_template_for_design,
    _normalize_provider,
)
from cloudwright.llm import configured_provider
from cloudwright.prompts import DESIGN_REASONING_SYSTEM, DESIGN_SYSTEM
from cloudwright.validator import Validator
from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table

from cloudwright_cli.completions import complete_compliance as _complete_compliance
from cloudwright_cli.completions import complete_provider as _complete_provider
from cloudwright_cli.output import emit_dry_run, emit_error, emit_success, is_json_mode

console = Console()
_PROVIDER_NAMES = {
    "aws": r"aws|amazon web services",
    "gcp": r"gcp|google cloud(?: platform)?",
    "azure": r"(?:microsoft )?azure",
    "databricks": r"databricks",
}


def _designer_default_provider(description: str) -> str | None:
    named = [
        provider
        for provider, names in _PROVIDER_NAMES.items()
        if re.search(rf"\b(?:{names})\b", description, flags=re.IGNORECASE)
    ]
    if len(named) == 1:
        return named[0]
    if not named:
        return "aws"
    return None


def design(
    ctx: typer.Context,
    description: Annotated[str, typer.Argument(help="Natural language architecture description")],
    provider: Annotated[
        str | None,
        typer.Option(
            help="Cloud provider (new designs use the named provider or AWS)", autocompletion=_complete_provider
        ),
    ] = None,
    region: Annotated[str | None, typer.Option(help="Primary region (defaults to the provider's usual region)")] = None,
    budget: Annotated[float | None, typer.Option(help="Monthly budget in USD")] = None,
    availability: Annotated[float | None, typer.Option(help="Availability target as a fraction or percent")] = None,
    compliance: Annotated[
        list[str] | None,
        typer.Option(
            help="Compliance frameworks (hipaa, pci-dss, soc2, fedramp, gdpr)", autocompletion=_complete_compliance
        ),
    ] = None,
    pricing_tier: Annotated[
        str, typer.Option(help="Pricing tier (on_demand, reserved_1yr, reserved_3yr, spot)")
    ] = "on_demand",
    workload_profile: Annotated[
        str | None, typer.Option(help="Workload sizing profile (small, medium, large, enterprise)")
    ] = None,
    output: Annotated[Path | None, typer.Option("--output", "-o", help="Write YAML to file")] = None,
    yaml_output: Annotated[bool, typer.Option("--yaml")] = False,
) -> None:
    """Design a cloud architecture from a natural language description."""
    system = Architect._select_system_prompt(description)
    try:
        provider = _normalize_provider(provider)
    except ValueError as e:
        emit_error(ctx, e)
    if provider is None and system == DESIGN_SYSTEM:
        provider = _designer_default_provider(description)
    if region is None and provider is not None:
        region = _default_region(provider)
    constraints = Constraints(
        regions=[region] if region else [],
        budget_monthly=budget,
        availability=availability,
        compliance=compliance or [],
    )

    # Dry-run: show what the LLM call would look like
    if ctx.obj and ctx.obj.get("dry_run"):
        details = {
            "constraints": constraints.model_dump(exclude_none=True),
            "pricing_tier": pricing_tier,
            "workload_profile": workload_profile,
            "user_prompt_preview": _design_input(description, constraints),
        }
        template = _match_template_for_design(description, provider) if system == DESIGN_SYSTEM else None
        if template is not None and template[1] >= TEMPLATE_MIN_CONFIDENCE:
            emit_dry_run(ctx, {**details, "template": template[0]["name"], "stages": []})
        if configured_provider() == "openai":
            from cloudwright.llm.openai import FAST_MODEL, GENERATE_MODEL
        else:
            from cloudwright.llm.anthropic import FAST_MODEL, GENERATE_MODEL

        two_stage = system == DESIGN_SYSTEM
        prompt = (DESIGN_REASONING_SYSTEM if two_stage else system) + _build_constraint_prompt(
            constraints, provider=provider, include_locations=False
        )
        max_tokens = 4000 if two_stage else 10000
        stages = [
            {"name": "reasoning" if two_stage else "generation", "model": GENERATE_MODEL, "max_tokens": max_tokens}
        ]
        if two_stage:
            stages.append({"name": "projection", "model": FAST_MODEL, "max_tokens": 10000})
        emit_dry_run(
            ctx,
            {
                **details,
                "model": GENERATE_MODEL,
                "estimated_tokens": len(prompt + details["user_prompt_preview"]) // 4,
                "max_tokens": max_tokens,
                "system_prompt_preview": prompt[:200],
                "stages": stages,
            },
        )

    try:
        architect = Architect(defer_provider=True)
        with console.status("Designing architecture..."):
            spec = architect.design(
                description,
                constraints=constraints,
                provider=provider,
                pricing_tier=pricing_tier,
                workload_profile=workload_profile,
            )
    except RuntimeError as e:
        action = "Set ANTHROPIC_API_KEY or OPENAI_API_KEY" if "No LLM provider" in str(e) else ""
        emit_error(ctx, e, action=action)
    except ValueError as e:
        emit_error(ctx, e)

    if is_json_mode(ctx):
        emit_success(
            ctx,
            {
                "spec": spec.model_dump(exclude_none=True),
                "yaml": spec.to_yaml(),
                "requirements": spec.metadata.get("requirements", []),
            },
        )
        return

    yaml_str = spec.to_yaml()

    if yaml_output:
        console.print(
            Panel(
                Syntax(yaml_str, "yaml", theme="monokai", word_wrap=True),
                title=f"[bold cyan]{spec.name}[/bold cyan]",
                subtitle=f"{spec.provider.upper()} / {spec.region}",
            )
        )
        _print_cost_table(spec)
        _print_requirements(spec)
        if output:
            output.write_text(yaml_str)
            console.print(f"[green]Saved to {output}[/green]")
        return

    # Default: ASCII diagram + auto-save + next steps
    console.print(render_ascii(spec))
    _print_cost_table(spec)
    _print_requirements(spec)

    _print_compliance_flags(spec)

    from cloudwright_cli.utils import auto_save_spec

    save_path = auto_save_spec(spec, output)
    console.print(f"[dim]Saved: {save_path}[/dim]")
    console.print(f"[dim]{render_next_steps()}[/dim]")


def _print_compliance_flags(spec) -> None:
    results = Validator().validate(spec, well_architected=True)
    if not results:
        return
    wa = results[0]
    total = len(wa.checks)
    passed = sum(1 for c in wa.checks if c.passed)
    console.print(
        f"[dim]Well-Architected: {passed}/{total} checks passed  |  "
        "Run 'cloudwright validate --compliance hipaa' for full report[/dim]"
    )


def _print_cost_table(spec) -> None:
    estimate = spec.cost_estimate
    if estimate is None:
        console.print("Current cost estimate unavailable.")
        return

    partial = estimate.unpriced_components or estimate.omitted_transfer_connections
    table = Table(title="Cost Estimate (priced subtotal)" if partial else "Cost Estimate", show_footer=True)
    table.add_column("Component", style="cyan")
    table.add_column("Service")
    table.add_column("Monthly", justify="right", footer=f"${estimate.monthly_total:,.2f}")
    table.add_column("Notes", style="dim")

    comp_map = {c.id: c for c in spec.components}
    for item in estimate.breakdown:
        service = comp_map.get(item.component_id, None)
        svc_label = service.service if service else item.service
        table.add_row(
            item.component_id,
            svc_label,
            f"${item.monthly:,.2f}",
            item.notes,
        )

    console.print(table)
    console.print(
        f"Pricing confidence: {estimate.pricing_confidence}. {estimate.pricing_confidence_detail}",
        markup=False,
        highlight=False,
    )


def _print_requirements(spec) -> None:
    requirements = spec.metadata.get("requirements")
    if not requirements:
        return
    table = Table(title="Design Requirements")
    table.add_column("Requirement")
    table.add_column("Status")
    table.add_column("Reason")
    for item in requirements:
        table.add_row(item["name"].title(), item["status"], item["reason"])
    console.print(table)
