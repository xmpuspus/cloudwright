from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Annotated

import typer
from cloudwright.inference_cost import InferenceComparison, compare_inference_costs, mlperf_server_operating_point
from rich.console import Console
from rich.table import Table

from cloudwright_cli.output import emit_success, is_json_mode


def _read_object(path: Path) -> dict:
    with path.open("rb") as handle:
        data = handle.read(2_000_001)
    if len(data) > 2_000_000:
        raise ValueError("Inference input files are limited to 2 MB")
    value = json.loads(data, parse_float=Decimal)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object in the inference input file")
    return value


def inference_cost(
    ctx: typer.Context,
    workload: Annotated[Path, typer.Argument(help="JSON workload and dated hosted/GPU rates")],
    mlperf_result: Annotated[
        Path | None, typer.Option("--mlperf-result", help="Local MLPerf Server results for a single GPU")
    ] = None,
    measurement_source: Annotated[
        str | None, typer.Option("--measurement-source", help="Name or URL of the MLPerf measurement")
    ] = None,
    max_in_flight: Annotated[
        int | None, typer.Option("--max-in-flight", min=1, help="Assumed concurrent attempts per GPU")
    ] = None,
) -> None:
    """Compare hosted and GPU inference pricing without running a benchmark."""
    source = _read_object(workload)
    if mlperf_result:
        if not measurement_source:
            raise ValueError("Provide --measurement-source with --mlperf-result")
        gpu = source.get("gpu")
        if not isinstance(gpu, dict) or gpu.get("operating_point") is not None:
            raise ValueError("Provide a GPU quote without an embedded operating point when using --mlperf-result")
        point = mlperf_server_operating_point(
            _read_object(mlperf_result), source=measurement_source, max_in_flight_per_replica=max_in_flight
        )
        gpu["operating_point"] = point.model_dump()
    elif measurement_source or max_in_flight is not None:
        raise ValueError("Provide --mlperf-result with its measurement options")

    report = compare_inference_costs(InferenceComparison.model_validate(source))
    if is_json_mode(ctx):
        emit_success(ctx, {"inference": report.model_dump(mode="json")})
        return

    hosted, gpu = report.inputs.hosted, report.inputs.gpu
    display = Console(markup=False)
    table = Table(title=f"Inference costs for {report.inputs.workload.successes:,} successful requests")
    for name in ("Mode", "Rates as of", f"Total ({hosted.currency})", "Per 1,000 successes", "Feasibility"):
        table.add_column(name)
    table.add_row(
        hosted.source,
        str(hosted.as_of),
        _amount(report.hosted_total),
        _amount(report.hosted_cost_per_1000_successes),
        report.hosted_feasibility.status.replace("_", " "),
    )
    table.add_row(
        gpu.source,
        str(gpu.as_of),
        _amount(report.gpu_total),
        _amount(report.gpu_cost_per_1000_successes),
        report.gpu_feasibility.status.replace("_", " "),
    )
    display.print(table)
    display.print(
        f"Hosted input/output rates per million tokens: {hosted.input_per_million}/{hosted.output_per_million}. "
        f"Cached input: {_amount(hosted.cached_input_per_million)}. GPU rate per hour: {gpu.hourly_rate_per_replica}. "
        f"GPU billing: {gpu.replicas} × {gpu.billed_hours} hours. Busy fraction: {gpu.busy_fraction}."
    )
    display.print(
        f"Theoretical price crossing: {_amount(report.theoretical_crossing_successes_per_second)} successes per second."
    )
    feasible = report.feasible_crossing_successes
    crossing_text = "unavailable" if feasible is None else f"{_amount(feasible)} successes in the workload period"
    display.print(f"Feasible crossing: {crossing_text}")
    if gpu.operating_point:
        point = gpu.operating_point
        display.print(
            f"GPU operating point: {point.source}. {_amount(point.qps_per_replica)} requests/s per GPU. "
            f"Latency method: {point.percentile_method}.",
            markup=False,
        )


def _amount(value: Decimal | None) -> str:
    return "unavailable" if value is None else f"{value:,.2f}"
