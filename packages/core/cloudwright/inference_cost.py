"""Offline inference pricing for a common workload and separately measured GPU limits."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Nonnegative = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
Positive = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
Fraction = Annotated[Decimal, Field(ge=0, le=1, allow_inf_nan=False)]
Count = Annotated[int, Field(ge=0, strict=True)]
Replicas = Annotated[int, Field(ge=1, strict=True)]
MICRO = Decimal(1_000_000)
SECONDS_PER_HOUR = Decimal(3600)
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Latency(InputModel):
    p99_ms: Positive | None = None
    ttft_p99_ms: Positive | None = None
    tpot_p99_ms: Positive | None = None


class InferenceWorkload(InputModel):
    successes: Count
    period_hours: Positive
    input_tokens_per_attempt: Count
    output_tokens_per_attempt: Count
    cached_input_fraction: Fraction = Decimal(0)
    attempts_per_success: Annotated[Decimal, Field(ge=1, allow_inf_nan=False)] = Decimal(1)
    peak_multiplier: Annotated[Decimal, Field(ge=1, allow_inf_nan=False)] = Decimal(1)
    peak_in_flight: Count | None = None
    latency_limits: Latency = Field(default_factory=Latency)


class RateSnapshot(InputModel):
    source: Annotated[str, Field(min_length=1, max_length=500)]
    as_of: date
    currency: Currency


class HostedPricing(RateSnapshot):
    input_per_million: Nonnegative
    output_per_million: Nonnegative
    cached_input_per_million: Nonnegative | None = None
    latency: Latency = Field(default_factory=Latency)


class OperatingPoint(InputModel):
    source: Annotated[str, Field(min_length=1, max_length=500)]
    completed_requests: Count | None = None
    qps_per_replica: Positive | None = None
    attempts_per_replica_in_period: Positive | None = None
    max_in_flight_per_replica: Replicas | None = None
    latency: Latency = Field(default_factory=Latency)
    raw_latency: Latency | None = None
    percentile_method: Literal["assumed", "p99", "early_stopping_p99"]

    @model_validator(mode="after")
    def check_capacity_unit(self) -> OperatingPoint:
        if (self.qps_per_replica is None) == (self.attempts_per_replica_in_period is None):
            raise ValueError("Provide capacity in requests per second or attempts per workload period")
        return self


class GPUQuote(RateSnapshot):
    hourly_rate_per_replica: Nonnegative
    billed_hours: Positive
    replicas: Replicas
    busy_fraction: Fraction = Decimal(1)
    operating_point: OperatingPoint | None = None


class InferenceComparison(InputModel):
    workload: InferenceWorkload
    hosted: HostedPricing
    gpu: GPUQuote


class MLPerfMeasurement(InputModel):
    source: Annotated[str, Field(min_length=1, max_length=500)]
    summary: dict
    max_in_flight_per_replica: Replicas | None = None


class InferenceRequest(InputModel):
    comparison: InferenceComparison
    measurement: MLPerfMeasurement | None = None

    @model_validator(mode="after")
    def check_measurement(self) -> InferenceRequest:
        if self.measurement is not None and self.comparison.gpu.operating_point is not None:
            raise ValueError("Supply a GPU quote without an embedded operating point when giving an MLPerf result")
        return self

    def evaluate(self) -> InferenceCosts:
        comparison = self.comparison
        if self.measurement is not None:
            point = mlperf_server_operating_point(
                self.measurement.summary,
                source=self.measurement.source,
                max_in_flight_per_replica=self.measurement.max_in_flight_per_replica,
            )
            comparison = comparison.model_copy(
                update={"gpu": comparison.gpu.model_copy(update={"operating_point": point})}
            )
        return compare_inference_costs(comparison)


class Feasibility(InputModel):
    status: Literal["within_limits", "over_limit", "unknown"]
    exceeded: tuple[str, ...] = ()
    unmeasured: tuple[str, ...] = ()


class InferenceCosts(InputModel):
    inputs: InferenceComparison
    hosted_total: Nonnegative | None
    gpu_total: Nonnegative
    hosted_cost_per_1000_successes: Nonnegative | None
    gpu_cost_per_1000_successes: Nonnegative | None
    hosted_feasibility: Feasibility
    gpu_feasibility: Feasibility
    gpu_capacity_successes: Nonnegative | None
    theoretical_crossing_successes: Nonnegative | None
    theoretical_crossing_successes_per_second: Nonnegative | None
    feasible_crossing_successes: Nonnegative | None
    crossing_feasibility: Feasibility


def mlperf_server_operating_point(
    summary: dict,
    *,
    source: str,
    max_in_flight_per_replica: int | None = None,
) -> OperatingPoint:
    """Read an MLPerf single-replica result with explicit early-stopping percentiles."""
    if summary.get("complete") is not True or summary.get("n_samples_failed") != 0:
        raise ValueError("An operating point requires a complete run with no failed requests")
    try:
        early = {
            f"{metric}_p99_ms": Decimal(str(summary[metric]["early_stopping_percentiles"]["99.0"])) / MICRO
            for metric in ("ttft", "tpot")
        }
        raw = {
            f"{metric}_p99_ms": Decimal(str(summary[metric]["percentiles"]["99.0"])) / MICRO
            for metric in ("ttft", "tpot")
        }
        return OperatingPoint(
            source=source,
            completed_requests=summary["n_samples_completed"],
            qps_per_replica=summary["qps"],
            max_in_flight_per_replica=max_in_flight_per_replica,
            latency=Latency.model_validate(early),
            raw_latency=Latency.model_validate(raw),
            percentile_method="early_stopping_p99",
        )
    except (ArithmeticError, KeyError, TypeError) as exc:
        raise ValueError("Invalid MLPerf Server operating point") from exc


def _constraints(checks: list[tuple[str, Decimal | int | None, Decimal | int | None]]) -> Feasibility:
    exceeded = tuple(name for name, value, limit in checks if value is not None and limit is not None and value > limit)
    unmeasured = tuple(name for name, value, limit in checks if value is None or limit is None)
    status = "over_limit" if exceeded else "unknown" if unmeasured else "within_limits"
    return Feasibility(status=status, exceeded=exceeded, unmeasured=unmeasured)


def _latency_checks(observation: Latency, limits: Latency) -> list[tuple[str, Decimal | None, Decimal]]:
    return [
        (metric, getattr(observation, metric), limit)
        for metric, limit in limits.model_dump().items()
        if limit is not None
    ]


def compare_inference_costs(inputs: InferenceComparison) -> InferenceCosts:
    """Price the same successes, then bound any crossing by measured or assumed capacity."""
    workload, hosted, gpu = inputs.workload, inputs.hosted, inputs.gpu
    if hosted.currency != gpu.currency:
        raise ValueError("Hosted and GPU rate currencies must match")

    cached_tokens = workload.input_tokens_per_attempt * workload.cached_input_fraction
    hosted_per_success = None
    if not cached_tokens or hosted.cached_input_per_million is not None:
        uncached_tokens = workload.input_tokens_per_attempt - cached_tokens
        hosted_per_success = (
            (
                uncached_tokens * hosted.input_per_million
                + cached_tokens * (hosted.cached_input_per_million or 0)
                + workload.output_tokens_per_attempt * hosted.output_per_million
            )
            * workload.attempts_per_success
            / MICRO
        )
    hosted_total = hosted_per_success * workload.successes if hosted_per_success is not None else None
    if workload.successes == 0:
        hosted_total = Decimal(0)
    gpu_total = gpu.hourly_rate_per_replica * gpu.billed_hours * gpu.replicas

    seconds = workload.period_hours * SECONDS_PER_HOUR
    point = gpu.operating_point
    capacity = None
    gpu_latency = Latency()
    concurrency_limit = None
    if point is not None:
        active_seconds = min(workload.period_hours, gpu.billed_hours) * SECONDS_PER_HOUR * gpu.busy_fraction
        if point.qps_per_replica is not None:
            attempts = point.qps_per_replica * active_seconds
        else:
            attempts = point.attempts_per_replica_in_period * active_seconds / seconds
        capacity = attempts * gpu.replicas
        capacity /= workload.attempts_per_success * workload.peak_multiplier
        gpu_latency = point.latency
        if point.max_in_flight_per_replica is not None:
            concurrency_limit = point.max_in_flight_per_replica * gpu.replicas

    hosted_checks = _latency_checks(hosted.latency, workload.latency_limits)
    gpu_checks = _latency_checks(gpu_latency, workload.latency_limits)
    if workload.peak_in_flight is not None:
        gpu_checks.append(("peak_in_flight", workload.peak_in_flight, concurrency_limit))
    hosted_feasibility = _constraints(hosted_checks if workload.successes else [])
    gpu_feasibility = _constraints(
        [("successes", workload.successes, capacity), *gpu_checks] if workload.successes else []
    )

    crossing = gpu_total / hosted_per_success if hosted_per_success else None
    if crossing is None:
        crossing_feasibility = Feasibility(status="unknown", unmeasured=("positive_hosted_unit_price",))
    else:
        crossing_feasibility = _constraints([("gpu_successes", crossing, capacity), *gpu_checks, *hosted_checks])

    return InferenceCosts(
        inputs=inputs,
        hosted_total=hosted_total,
        gpu_total=gpu_total,
        hosted_cost_per_1000_successes=hosted_per_success * 1000
        if workload.successes and hosted_per_success is not None
        else None,
        gpu_cost_per_1000_successes=gpu_total * 1000 / workload.successes if workload.successes else None,
        hosted_feasibility=hosted_feasibility,
        gpu_feasibility=gpu_feasibility,
        gpu_capacity_successes=capacity,
        theoretical_crossing_successes=crossing,
        theoretical_crossing_successes_per_second=crossing / seconds if crossing is not None else None,
        feasible_crossing_successes=crossing if crossing_feasibility.status == "within_limits" else None,
        crossing_feasibility=crossing_feasibility,
    )
