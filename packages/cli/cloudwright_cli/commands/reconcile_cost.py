from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from cloudwright.reconciliation import (
    MAX_INPUT_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_SOURCES,
    ReconciliationInputError,
    ReconciliationReport,
    read_reconciliation_manifest,
    reconcile_aws_focus,
)
from rich.table import Table

from cloudwright_cli.output import emit_error, emit_success, is_json_mode, out_console


def _read_local(path: Path, max_bytes: int) -> bytes:
    try:
        with path.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
    except OSError:
        raise ReconciliationInputError("A reconciliation input file could not be read.") from None
    if len(raw) > max_bytes:
        raise ReconciliationInputError("Reconciliation inputs exceed the allowed size.")
    return raw


def reconcile_files(mapping: Path, actual: list[Path]) -> ReconciliationReport:
    if not 1 <= len(actual) <= MAX_SOURCES:
        raise ReconciliationInputError(f"Supply between 1 and {MAX_SOURCES} actual CSV inputs.")
    request = read_reconciliation_manifest(_read_local(mapping, MAX_MANIFEST_BYTES))
    budget = MAX_INPUT_BYTES
    sources = []
    for file in actual:
        raw = _read_local(file, budget)
        budget -= len(raw)
        try:
            sources.append(raw.decode("utf-8"))
        except UnicodeError:
            raise ReconciliationInputError("Actual CSV inputs must be UTF-8.") from None
    return reconcile_aws_focus(sources, request)


def reconcile_cost(
    ctx: typer.Context,
    mapping: Annotated[Path, typer.Argument(help="JSON manifest with billing scope, resource mappings and forecasts.")],
    actual: Annotated[list[Path], typer.Option("--actual", help="Local AWS FOCUS CSV. Repeat for disjoint exports.")],
) -> None:
    """Compare a scoped forecast with local billed and effective AWS charges."""
    try:
        report = reconcile_files(mapping, actual)
    except ReconciliationInputError as exc:
        emit_error(ctx, exc, code="reconciliation_input")

    if is_json_mode(ctx):
        emit_success(ctx, report.model_dump(mode="json"))
        return
    table = Table(title=f"AWS FOCUS Reconciliation ({report.currency})")
    for column in ("Coverage", "Actual rows", "Billed actual", "Effective actual", "Forecast"):
        table.add_column(column, justify="left" if column == "Coverage" else "right")
    for label, summary in (("Matched", report.matched), ("Unmatched", report.unmatched), ("Total", report.total)):
        table.add_row(
            label, str(summary.actual_rows), f"{summary.billed:f}", f"{summary.effective:f}", f"{summary.forecast:f}"
        )
    out_console.print(table)
    out_console.print(f"Coverage {report.coverage} · {report.period_start} to {report.period_end} (exclusive)")
    out_console.print(f"Billed actual minus forecast {report.variance.actual_minus_forecast:+f}")
    drivers = Table(title="Variance Drivers")
    drivers.add_column("Driver")
    drivers.add_column(report.currency, justify="right")
    for label, value in (
        ("Matched billed minus forecast", report.variance.matched_actual_minus_forecast),
        ("Usage", report.variance.usage),
        ("Rate", report.variance.rate),
        ("Discount", report.variance.discount),
        ("Unmapped billed spend", report.variance.unmapped_spend),
        ("Unmatched forecast", report.variance.unmatched_forecast),
        ("Unexplained matched balance", report.variance.unexplained),
    ):
        drivers.add_row(label, "Unavailable" if value is None else f"{value:f}")
    out_console.print(drivers)
