from datetime import date
from decimal import Decimal

from cloudwright.forecast_accuracy import PeriodCosts, assess_budget, measure_forecast


def period(components, month=1, currency="USD", **kwargs):
    return PeriodCosts(
        period_start=date(2026, month, 1),
        period_end=date(2026, month + 1, 1),
        currency=currency,
        components=components,
        **kwargs,
    )


def test_signed_variance_and_absolute_error_use_mapped_actuals():
    measure = measure_forecast(
        period({"web": "100", "db": "30"}),
        period({"web": "120"}, unmatched_rows=1, unallocated_cost=Decimal("20")),
    )
    assert measure.signed_variance == Decimal("20")
    assert measure.absolute_error == Decimal("20")
    assert measure.sample_size == 1
    assert measure.forecast_coverage == Decimal("0.5")
    assert measure.actual_coverage == Decimal("1")
    assert measure.unmatched_actual_rows == 1
    assert measure.unmatched_forecast_components == ["db"]
    assert measure.components[0].absolute_error == Decimal("20")


def test_low_forecast_meets_budget_without_proving_accuracy():
    forecast, actual = period({"web": "1"}), period({"web": "120"})
    measure = measure_forecast(forecast, actual)
    assert assess_budget(forecast, Decimal("500"))["status"] == "met"
    assert measure.absolute_error == Decimal("119")
    assert assess_budget(forecast, Decimal("0"))["status"] == "violated"
    assert measure_forecast(forecast, actual) == measure


def test_zero_actual_has_real_absolute_error_and_no_percentage():
    measure = measure_forecast(period({"web": "1"}), period({"web": "0"}))
    assert measure.signed_variance == Decimal("-1")
    assert measure.absolute_error == Decimal("1")
    assert measure.weighted_absolute_error is None
    assert measure.percentage_reason


def test_missing_or_incompatible_references_cannot_create_an_error_value():
    forecast = period({"web": "10"})
    for actual, status in [
        (None, "missing-reference"),
        (period({"db": "10"}), "unmatched"),
        (period({"web": "10"}, month=2), "incompatible-period"),
        (period({"web": "10"}, currency="PHP"), "incompatible-currency"),
    ]:
        result = measure_forecast(forecast, actual)
        assert result.status == status
        assert result.absolute_error is None


def test_component_errors_expose_offsets_hidden_by_total():
    measure = measure_forecast(period({"db": "30", "web": "100"}), period({"db": "10", "web": "120"}))
    assert measure.signed_variance == 0
    assert measure.absolute_error == 0
    assert measure.component_absolute_error == 40
    assert measure.sample_size == 2


def test_benchmark_budget_and_accuracy_are_independent():
    from pathlib import Path
    from runpy import run_path

    root = Path(__file__).parents[3]
    flow = run_path(str(root / "benchmark" / "evaluate.py"))
    evaluate = flow["evaluate_cost_accuracy"]
    budget = flow["evaluate_budget_compliance"]
    result = {
        "tool": "cloudwright",
        "forecast": period({"web": "1"}).model_dump(mode="json"),
        "actuals": period({"web": "120"}).model_dump(mode="json"),
        "expected": {"max_monthly_cost": 500},
    }
    assessment = evaluate(result)
    assert assessment["absolute_error"] == "119"
    assert budget(result)["status"] == "met"
    result["expected"]["max_monthly_cost"] = 0
    assert budget(result)["status"] == "violated"
    assert evaluate(result) == assessment


def test_benchmark_report_marks_historical_budget_scores_unavailable():
    from pathlib import Path
    from runpy import run_path

    root = Path(__file__).parents[3]
    report = run_path(str(root / "benchmark" / "report.py"))
    scores = {"tool": "cloudwright", "case_id": "1", "scores": {"cost_accuracy": {"score": 100}}}
    assert report["avg_score"]([scores], "cost_accuracy") is None
    lines = report["build_report"]([scores])
    assert "| Cost Accuracy | N/A | N/A | N/A |" in lines
    assert "historical" in lines
