import json
from decimal import Decimal
from pathlib import Path

import pytest
from cloudwright.inference_cost import (
    GPUQuote,
    HostedPricing,
    InferenceComparison,
    InferenceWorkload,
    Latency,
    OperatingPoint,
    compare_inference_costs,
    mlperf_server_operating_point,
)
from pydantic import ValidationError

FIXTURES = Path(__file__).parent / "fixtures" / "inference"
SCENARIOS = json.loads((FIXTURES / "ai.json").read_text(), parse_float=Decimal)
HOURS = 730
SECONDS = HOURS * 3600
RATE = {"as_of": "2026-12-14", "currency": "USD"}


def arithmetic(successes, *, latency=500):
    fixture = SCENARIOS["arithmetic"]
    attempts = fixture["attempts_per_success"]
    return InferenceComparison(
        workload=InferenceWorkload(
            successes=successes,
            period_hours=HOURS,
            input_tokens_per_attempt=fixture["input_tokens"],
            output_tokens_per_attempt=fixture["output_tokens"],
            cached_input_fraction=fixture["free_input_cached_fraction"],
            attempts_per_success=attempts,
            latency_limits=Latency(p99_ms=fixture["latency_ms_limit"]),
        ),
        hosted=HostedPricing(
            source="Synthetic hosted rates",
            **RATE,
            input_per_million=fixture["input_usd_per_million"],
            output_per_million=fixture["output_usd_per_million"],
            cached_input_per_million=0,
            latency=Latency(p99_ms=latency),
        ),
        gpu=GPUQuote(
            source="Synthetic GPU rates",
            **RATE,
            hourly_rate_per_replica=Decimal(420) / HOURS,
            billed_hours=HOURS,
            replicas=1,
            operating_point=OperatingPoint(
                source="Synthetic capacity assumption",
                attempts_per_replica_in_period=fixture["assumed_capacity_per_month"] * attempts,
                latency=Latency(p99_ms=latency),
                percentile_method="assumed",
            ),
        ),
    )


@pytest.mark.parametrize("index", range(3))
def test_synthetic_totals_and_feasible_crossing(index):
    fixture = SCENARIOS["arithmetic"]
    report = compare_inference_costs(
        arithmetic(fixture["successes_per_month"][index], latency=fixture["synthetic_p99_ms"][index])
    )
    assert report.hosted_total == fixture["monthly_usd_hosted"][index]
    assert report.gpu_total == fixture["monthly_usd_gpu"]
    assert report.hosted_cost_per_1000_successes == Decimal("4.20")
    assert report.gpu_capacity_successes == fixture["assumed_capacity_per_month"]
    assert report.theoretical_crossing_successes == 100_000
    assert report.feasible_crossing_successes == 100_000


@pytest.mark.parametrize("index", range(3))
def test_public_rates_and_independent_gpu_measurement(index):
    fixture = SCENARIOS["public_scenario"]
    benchmark = json.loads((FIXTURES / fixture["benchmark_file"]).read_text(), parse_float=Decimal)
    point = mlperf_server_operating_point(benchmark, source="MLPerf v6.1 H200 Llama 3.1-8B Server")
    assert point.completed_requests == 40104
    assert round(point.qps_per_replica, 2) == Decimal("57.63")
    assert round(point.latency.ttft_p99_ms, 2) == Decimal("1495.94")
    assert round(point.latency.tpot_p99_ms, 2) == Decimal("61.22")
    assert point.raw_latency.ttft_p99_ms != point.latency.ttft_p99_ms
    assert point.percentile_method == "early_stopping_p99"

    limits = fixture["benchmark_early_stop_p99_ms_limits"]
    rate = {"as_of": fixture["rate_snapshot"], "currency": fixture["rate_currency"]}
    inputs = InferenceComparison(
        workload=InferenceWorkload(
            successes=fixture["steady_successes_per_second"][index] * SECONDS,
            period_hours=fixture["hours"],
            input_tokens_per_attempt=fixture["assumed_input_tokens"],
            output_tokens_per_attempt=fixture["assumed_output_tokens"],
            attempts_per_success=fixture["attempts_per_success"],
            cached_input_fraction=fixture["cache_hit_rate"],
            peak_multiplier=fixture["assumed_peak_multiplier"],
            latency_limits=Latency(ttft_p99_ms=limits["ttft"], tpot_p99_ms=limits["tpot"]),
        ),
        hosted=HostedPricing(
            source=fixture["hosted_model"],
            **rate,
            input_per_million=fixture["input_per_M"],
            output_per_million=fixture["output_per_M"],
        ),
        gpu=GPUQuote(
            source=fixture["gpu_proxy"],
            **rate,
            hourly_rate_per_replica=fixture["per_gpu_hour"],
            billed_hours=fixture["hours"],
            replicas=1,
            busy_fraction=fixture["assumed_utilization_limit"],
            operating_point=point.model_copy(update={"max_in_flight_per_replica": fixture["assumed_max_in_flight"]}),
        ),
    )
    report = compare_inference_costs(inputs)
    assert report.hosted_total == fixture["monthly_usd_hosted"][index]
    assert report.gpu_total == fixture["monthly_usd_gpu"]
    assert round(report.theoretical_crossing_successes_per_second, 2) == Decimal("95.67")
    assert report.gpu_feasibility.status == "within_limits"
    assert report.hosted_feasibility.status == "unknown"
    assert report.feasible_crossing_successes is None
    assert report.crossing_feasibility.exceeded == ("gpu_successes",)


def test_retry_cache_overload_and_unknown_capacity():
    source = arithmetic(100_000)
    report = compare_inference_costs(
        source.model_copy(update={"workload": source.workload.model_copy(update={"cached_input_fraction": Decimal(0)})})
    )
    assert report.hosted_total == 480
    report = compare_inference_costs(
        source.model_copy(update={"workload": source.workload.model_copy(update={"attempts_per_success": Decimal(2)})})
    )
    assert report.hosted_total == 700
    assert report.gpu_capacity_successes == 150_000

    assert compare_inference_costs(arithmetic(350_000)).gpu_feasibility.exceeded == ("successes",)
    report = compare_inference_costs(
        source.model_copy(update={"gpu": source.gpu.model_copy(update={"operating_point": None})})
    )
    assert report.gpu_feasibility.status == "unknown"
    assert report.feasible_crossing_successes is None
    assert report.theoretical_crossing_successes == 100_000


def test_zero_load_and_replica_configuration():
    zero = compare_inference_costs(arithmetic(0))
    assert zero.hosted_total == 0
    assert zero.gpu_total == 420
    assert zero.gpu_cost_per_1000_successes is None
    assert zero.hosted_cost_per_1000_successes is None
    with pytest.raises(ValidationError):
        GPUQuote.model_validate(zero.inputs.gpu.model_dump() | {"replicas": 1.5})


def test_concurrency_latency_and_unknown_cache_rate():
    source = arithmetic(100_000, latency=1200)
    point = OperatingPoint.model_validate(source.gpu.operating_point.model_dump() | {"max_in_flight_per_replica": 10})
    source = InferenceComparison.model_validate(
        source.model_dump()
        | {
            "workload": source.workload.model_dump() | {"peak_in_flight": 11},
            "gpu": source.gpu.model_dump() | {"operating_point": point},
            "hosted": source.hosted.model_dump() | {"cached_input_per_million": None},
        }
    )
    report = compare_inference_costs(source)
    assert report.gpu_feasibility.exceeded == ("p99_ms", "peak_in_flight")
    assert report.hosted_total is None
    assert report.hosted_feasibility.exceeded == ("p99_ms",)
