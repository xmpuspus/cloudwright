"""Measure forecast error against comparable mapped actual charges."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, model_validator

_ZERO = Decimal("0")


class PeriodCosts(BaseModel):
    period_start: date
    period_end: date
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    components: dict[str, Decimal]
    unallocated_cost: Decimal = _ZERO
    unmatched_rows: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def valid_period(self) -> PeriodCosts:
        if self.period_start >= self.period_end:
            raise ValueError("Period end must follow period start.")
        return self

    @property
    def total(self) -> Decimal:
        return sum(self.components.values(), self.unallocated_cost)


class ComponentError(BaseModel):
    component: str
    forecast: Decimal
    actual: Decimal
    signed_variance: Decimal
    absolute_error: Decimal


class ForecastAccuracy(BaseModel):
    status: Literal[
        "measured", "missing-forecast", "missing-reference", "incompatible-period", "incompatible-currency", "unmatched"
    ]
    currency: str | None = None
    sample_size: int = 0
    forecast_coverage: Decimal | None = None
    actual_coverage: Decimal | None = None
    unmatched_forecast_components: list[str] = Field(default_factory=list)
    unmatched_actual_components: list[str] = Field(default_factory=list)
    unmatched_forecast_rows: int = 0
    unmatched_actual_rows: int = 0
    matched_forecast: Decimal | None = None
    matched_actuals: Decimal | None = None
    signed_variance: Decimal | None = None
    absolute_error: Decimal | None = None
    component_absolute_error: Decimal | None = None
    weighted_absolute_error: Decimal | None = None
    percentage_reason: str | None = None
    components: list[ComponentError] = Field(default_factory=list)


def measure_forecast(forecast: PeriodCosts | None, actual: PeriodCosts | None) -> ForecastAccuracy:
    if forecast is None:
        return ForecastAccuracy(status="missing-forecast")
    if actual is None:
        return ForecastAccuracy(status="missing-reference", currency=forecast.currency)
    if (forecast.period_start, forecast.period_end) != (actual.period_start, actual.period_end):
        return ForecastAccuracy(status="incompatible-period")
    if forecast.currency != actual.currency:
        return ForecastAccuracy(status="incompatible-currency")

    predicted = forecast.components
    observed = actual.components
    matched = sorted(predicted.keys() & observed.keys())
    coverage = {
        "currency": forecast.currency,
        "sample_size": len(matched),
        "forecast_coverage": Decimal(len(matched)) / len(predicted) if predicted else None,
        "actual_coverage": Decimal(len(matched)) / len(observed) if observed else None,
        "unmatched_forecast_components": sorted(predicted.keys() - observed.keys()),
        "unmatched_actual_components": sorted(observed.keys() - predicted.keys()),
        "unmatched_forecast_rows": forecast.unmatched_rows,
        "unmatched_actual_rows": actual.unmatched_rows,
    }
    if not matched:
        return ForecastAccuracy(status="unmatched", **coverage)

    errors = []
    for component in matched:
        difference = observed[component] - predicted[component]
        errors.append(
            ComponentError(
                component=component,
                forecast=predicted[component],
                actual=observed[component],
                signed_variance=difference,
                absolute_error=abs(difference),
            )
        )
    forecast_total = sum((item.forecast for item in errors), _ZERO)
    actual_total = sum((item.actual for item in errors), _ZERO)
    variance = actual_total - forecast_total
    component_error = sum((item.absolute_error for item in errors), _ZERO)
    denominator = sum((abs(item.actual) for item in errors), _ZERO)
    return ForecastAccuracy(
        status="measured",
        **coverage,
        matched_forecast=forecast_total,
        matched_actuals=actual_total,
        signed_variance=variance,
        absolute_error=abs(variance),
        component_absolute_error=component_error,
        weighted_absolute_error=component_error / denominator if denominator else None,
        percentage_reason=None if denominator else "Matched actual charges have zero absolute total.",
        components=errors,
    )


def assess_budget(forecast: PeriodCosts | None, limit: Decimal | None) -> dict:
    if forecast is None or limit is None:
        return {"status": "unknown", "limit": limit, "forecast": forecast.total if forecast else None}
    return {"status": "met" if forecast.total <= limit else "violated", "limit": limit, "forecast": forecast.total}
