from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

from cloudwright_cli.output import emit_success, is_json_mode
from cloudwright_cli.utils import handle_error

console = Console()


def plan(
    ctx: typer.Context,
    spec_file: Annotated[Path, typer.Argument(help="Path to ArchSpec YAML file", exists=True)],
    target: Annotated[
        str,
        typer.Option("--target", "-t", help="terraform | pulumi-python | pulumi-ts"),
    ] = "terraform",
    no_plan: Annotated[
        bool,
        typer.Option("--no-plan", help="Validate the Terraform configuration without requesting a plan"),
    ] = False,
    timeout: Annotated[int, typer.Option("--timeout", help="Seconds allowed for each tool subprocess")] = 180,
) -> None:
    """Validate or preview exported infrastructure.

    Terraform validation needs no cloud credentials. Initialization can
    download dependencies. Terraform plans and Pulumi previews can contact
    provider APIs and require credentials. Nothing is applied.
    """
    try:
        from cloudwright import ArchSpec
        from cloudwright.planner import plan as run_plan

        spec = ArchSpec.from_file(spec_file)
        result = run_plan(spec, target=target, run_plan=not no_plan, timeout=timeout)

        if is_json_mode(ctx):
            emit_success(ctx, result.as_dict())
            if not result.ok:
                raise typer.Exit(1)
            return

        console.print(f"\nPlan ({result.tool}): {spec_file.name}\n")
        for label, step in (
            ("Initialization", result.initialization),
            ("Validation", result.validation),
            ("Preview", result.preview),
        ):
            if step is not None:
                status = f"{step.status} ({step.reason})" if step.reason else step.status
                console.print(f"  {label} {status}: {step.message}", markup=False, highlight=False)
        if result.summary is not None:
            s = result.summary
            console.print(
                f"\n  Resource diff: [green]+{s['add']}[/green] "
                f"[yellow]~{s['change']}[/yellow] [red]-{s['destroy']}[/red]"
            )
        if result.output_tail:
            console.print("\n[dim]--- tool output (tail) ---[/dim]")
            console.print(result.output_tail, markup=False, highlight=False, style="dim")

        if not result.ok:
            raise typer.Exit(1)

    except typer.Exit:
        raise
    except Exception as e:
        handle_error(ctx, e)
