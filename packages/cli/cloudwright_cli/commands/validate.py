from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from cloudwright import ArchSpec, Validator
from cloudwright.exporter.text import quoted_names
from cloudwright.validator import COVERED_FRAMEWORKS, uncovered_frameworks
from rich.console import Console
from rich.rule import Rule
from rich.text import Text

from cloudwright_cli.output import emit_stream, emit_success, err_console, is_json_mode, print_error, should_stream

console = Console()


def validate(
    ctx: typer.Context,
    spec_file: Annotated[Path, typer.Argument(help="Path to spec YAML file", exists=True)],
    compliance: Annotated[
        str | None, typer.Option(help="Comma-separated compliance frameworks (hipaa, pci-dss, soc2, fedramp, gdpr)")
    ] = None,
    well_architected: Annotated[bool, typer.Option("--well-architected", help="Run well-architected review")] = False,
    report: Annotated[
        Path | None, typer.Option("--report", help="Write a markdown compliance report to this path")
    ] = None,
    pdf_report: Annotated[Path | None, typer.Option("--pdf", help="Write a PDF compliance report to this path")] = None,
) -> None:
    """Validate an architecture spec against compliance frameworks or well-architected principles."""
    frameworks = [name.strip() for name in (compliance or "").split(",") if name.strip()]
    if well_architected:
        frameworks.append("well-architected")
    if not frameworks:
        err_console.print("[yellow]Specify --compliance and/or --well-architected.[/yellow]")
        raise typer.Exit(1)

    spec = ArchSpec.from_file(spec_file)

    wa = "well-architected" in frameworks
    compliance_only = [f for f in frameworks if f != "well-architected"]

    with console.status("Running validation..."):
        results = Validator().validate(spec, compliance_only, well_architected=wa)
    not_covered = uncovered_frameworks(compliance_only)

    if report and results:
        from cloudwright.exporter.compliance_report import render_all

        report.write_text(render_all(spec, results, not_covered))
        console.print(f"[green]Compliance report written to {report}[/green]")

    if pdf_report and results:
        from cloudwright.exporter.compliance_report import render_pdf

        for r in results:
            if len(results) > 1:
                out_path = pdf_report.parent / f"{pdf_report.stem}_{r.framework}{pdf_report.suffix}"
            else:
                out_path = pdf_report
            render_pdf(spec, r, str(out_path), not_covered)
            console.print(f"[green]PDF compliance report written to {out_path}[/green]")

    if is_json_mode(ctx):
        if should_stream(ctx):
            for result in results:
                for check in result.checks:
                    emit_stream(
                        {
                            "framework": result.framework,
                            "check": check.name,
                            "passed": check.passed,
                            "detail": check.detail,
                            "recommendation": check.recommendation,
                        }
                    )
            if not_covered:
                emit_stream({"not_covered": not_covered})
        else:
            data = {"results": [r.model_dump(exclude_none=True) for r in results], "not_covered": not_covered}
            emit_success(ctx, data)
        if not_covered:
            raise typer.Exit(1)
        return

    any_failed = False
    for result in results:
        title = _framework_title(result.framework)
        console.print(Rule(f"[bold]{title}[/bold]"))

        passed_count = sum(1 for c in result.checks if c.passed)
        total = len(result.checks)

        for check in result.checks:
            status = Text("[PASS]", style="green") if check.passed else Text("[FAIL]", style="red")
            line = Text()
            line.append_text(status)
            line.append(f" {check.name}")
            if check.detail:
                line.append(f" — {check.detail}", style="dim")
            console.print(line)

            if not check.passed and check.recommendation:
                console.print(f"       [dim]Recommendation: {check.recommendation}[/dim]")
                any_failed = True

        pct = int(result.score * 100) if result.score <= 1 else int(result.score)
        console.print(f"Score: {passed_count}/{total} ({pct}%)\n")

    if not_covered:
        print_error(
            f"Not checked: {quoted_names(not_covered)}. Cloudwright has checks for {', '.join(COVERED_FRAMEWORKS)}."
        )
    if any_failed or not_covered:
        raise typer.Exit(1)


def _framework_title(framework: str) -> str:
    titles = {
        "hipaa": "HIPAA Compliance Review",
        "pci-dss": "PCI-DSS Compliance Review",
        "soc2": "SOC 2 Compliance Review",
        "well-architected": "Well-Architected Review",
    }
    return titles.get(framework.lower(), f"{framework.upper()} Review")
