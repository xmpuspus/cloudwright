"""Reconcile selected local AWS FOCUS charges with a scoped forecast."""

from __future__ import annotations

import csv
import io
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation, localcontext
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_ROWS = 50_000
MAX_SOURCES = 16
MAX_MANIFEST_BYTES = 512 * 1024
_ZERO = Decimal(0)
_REQUIRED_COLUMNS = frozenset(
    {
        "BilledCost",
        "EffectiveCost",
        "BillingAccountId",
        "SubAccountId",
        "BillingCurrency",
        "BillingPeriodStart",
        "BillingPeriodEnd",
        "ProviderName",
        "RegionId",
        "ResourceId",
        "ServiceName",
    }
)
Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
ForecastNumber = Annotated[Decimal, Field(ge=0, max_digits=36, decimal_places=18)]


class ReconciliationInputError(ValueError):
    """A sanitized error suitable for command and API responses."""


class BillingScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    billing_account_id: Identifier = Field(repr=False)
    sub_account_id: Identifier | None = Field(repr=False)
    region: Identifier | None
    currency: Currency
    period_start: date
    period_end: date
    coverage: Literal["excerpt", "complete_period"] = "excerpt"

    @model_validator(mode="after")
    def check_period(self) -> BillingScope:
        if self.period_start >= self.period_end:
            raise ValueError("The billing period must have an exclusive end after its start.")
        return self


class ResourceMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service: Identifier
    resource_id: Identifier = Field(repr=False)
    component_id: Identifier = Field(repr=False)


class ForecastLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    monthly: ForecastNumber
    quantity: ForecastNumber | None = None
    unit: Identifier | None = None
    unit_price: ForecastNumber | None = None

    @model_validator(mode="after")
    def check_rate_inputs(self) -> ForecastLine:
        pieces = (self.quantity, self.unit, self.unit_price)
        if any(value is not None for value in pieces) and any(value is None for value in pieces):
            raise ValueError("Supply the forecast quantity, unit and unit price together.")
        if self.quantity is not None and self.unit_price is not None:
            with localcontext() as context:
                context.prec = 80
                if self.quantity * self.unit_price != self.monthly:
                    raise ValueError("Forecast quantity times unit price must equal its total charge.")
        return self


class ReconciliationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: BillingScope
    mappings: list[ResourceMapping] = Field(default_factory=list, max_length=2_000, repr=False)
    forecasts: dict[Identifier, ForecastLine] = Field(default_factory=dict, max_length=2_000, repr=False)

    @model_validator(mode="after")
    def validate_mappings(self) -> ReconciliationRequest:
        keys = {(item.service, item.resource_id) for item in self.mappings}
        if len(keys) != len(self.mappings):
            raise ValueError("Each service and resource pair may be mapped only once.")
        if any(item.component_id not in self.forecasts for item in self.mappings):
            raise ValueError("Each resource mapping must point to a declared forecast.")
        return self


class ReconciliationSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mapping: ReconciliationRequest
    csv_sources: list[str] = Field(min_length=1, max_length=MAX_SOURCES, repr=False)


def _unique_fields(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in items:
        if key in result:
            raise ReconciliationInputError("Reconciliation JSON contains a duplicate field.")
        result[key] = value
    return result


def _read_document(data: bytes) -> object:
    try:
        return json.loads(data, object_pairs_hook=_unique_fields)
    except (ValueError, UnicodeError, RecursionError) as exc:
        if isinstance(exc, ReconciliationInputError):
            raise
        raise ReconciliationInputError("Reconciliation input must be valid JSON.") from None


def read_reconciliation_manifest(data: bytes) -> ReconciliationRequest:
    """Parse a local manifest without including its billing values in errors."""
    if len(data) > MAX_MANIFEST_BYTES:
        raise ReconciliationInputError("The reconciliation manifest exceeds the allowed size.")
    try:
        return ReconciliationRequest.model_validate(_read_document(data))
    except ValidationError:
        raise ReconciliationInputError("The reconciliation manifest has invalid scope, mapping or forecasts.") from None


def read_reconciliation_submission(data: bytes) -> ReconciliationSubmission:
    """Parse an API body without reflecting confidential request values."""
    try:
        return ReconciliationSubmission.model_validate(_read_document(data))
    except ValidationError:
        raise ReconciliationInputError(
            "Supply valid reconciliation scope, mappings, forecasts and CSV inputs."
        ) from None


class ChargeComparison(BaseModel):
    billed: Decimal
    effective: Decimal
    forecast: Decimal
    actual_rows: int
    forecast_components: int


class Variance(BaseModel):
    actual_minus_forecast: Decimal
    matched_actual_minus_forecast: Decimal | None
    usage: Decimal | None
    rate: Decimal | None
    discount: Decimal | None
    unmapped_spend: Decimal
    unmatched_forecast: Decimal
    unexplained: Decimal


class ForecastComparison(BaseModel):
    reference: str
    forecast: Decimal
    matched_actual_rows: int
    billed: Decimal | None
    effective: Decimal | None


class ReconciliationReport(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    forecast_source: Literal["forecast"] = "forecast"
    actual_source: Literal["aws_focus"] = "aws_focus"
    currency: Currency
    period_start: date
    period_end: date
    source_coverage: Literal["excerpt", "complete_period"]
    coverage: Literal["partial", "complete"]
    matched: ChargeComparison
    unmatched: ChargeComparison
    total: ChargeComparison
    forecasts: list[ForecastComparison]
    variance: Variance


@dataclass(frozen=True)
class _Charge:
    billed: Decimal
    effective: Decimal
    category: str | None
    unit: str | None
    quantity: Decimal | None
    list_unit_price: Decimal | None
    list_cost: Decimal | None
    contracted_cost: Decimal | None


def _normalized(value: str) -> str | None:
    value = value.strip()
    return None if not value or value.upper() == "NULL" else value


def _number(row: dict[str, str | None], name: str, *, required: bool = False) -> Decimal | None:
    value = row.get(name)
    if value is None:
        if required:
            raise ReconciliationInputError(f"{name} is required on every actual row.")
        return None
    if len(value) <= 80:
        try:
            number = Decimal(value)
        except InvalidOperation:
            pass
        else:
            if number.is_finite() and -18 <= number.as_tuple().exponent <= 18 and number.adjusted() < 18:
                return number
    raise ReconciliationInputError(f"{name} must contain a finite decimal within the supported precision.")


def _period_boundary(value: str | None) -> date:
    try:
        parsed = datetime.fromisoformat(value or "")
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc)
    except ValueError as exc:
        raise ReconciliationInputError("Billing period boundaries must be ISO dates or UTC timestamps.") from exc
    if parsed.time() != time.min:
        raise ReconciliationInputError("Billing period boundaries must be at midnight UTC.")
    return parsed.date()


def _scope_matches(row: dict[str, str | None], scope: BillingScope) -> None:
    if row["ProviderName"] != "AWS":
        raise ReconciliationInputError("Actual charges must come from an AWS FOCUS extract.")
    if row["BillingCurrency"] != scope.currency:
        raise ReconciliationInputError("Actual rows and forecasts must use the same declared billing currency.")
    if row["BillingAccountId"] != scope.billing_account_id or row["SubAccountId"] != scope.sub_account_id:
        raise ReconciliationInputError("An actual row is outside the declared billing account or sub-account.")
    if row["RegionId"] != scope.region:
        raise ReconciliationInputError("An actual row is outside the declared region.")
    if (
        _period_boundary(row["BillingPeriodStart"]) != scope.period_start
        or _period_boundary(row["BillingPeriodEnd"]) != scope.period_end
    ):
        raise ReconciliationInputError("An actual row is outside the declared billing period.")


def _read_actuals(
    csv_sources: list[str], request: ReconciliationRequest
) -> tuple[dict[str, list[_Charge]], list[_Charge]]:
    mapping = {(item.service, item.resource_id): item.component_id for item in request.mappings}
    groups: dict[str, list[_Charge]] = defaultdict(list)
    unmatched: list[_Charge] = []
    seen_ids: set[str] = set()
    seen_rows: set[tuple[tuple[str, str | None], ...]] = set()
    rows_without_id: set[tuple[tuple[str, str | None], ...]] = set()
    count = 0
    for source in csv_sources:
        reader = csv.DictReader(io.StringIO(source.removeprefix("\ufeff"), newline=""), strict=True)
        header = reader.fieldnames or []
        if "CostBasis" in header or ("PricingConfidence" in header and "ChargeType" in header):
            raise ReconciliationInputError("Cloudwright forecast CSV cannot be imported as actual charges.")
        if len(header) != len(set(header)) or not _REQUIRED_COLUMNS.issubset(header):
            raise ReconciliationInputError("Actual CSV must contain the AWS FOCUS billing and mapping columns.")
        for raw in reader:
            count += 1
            if count > MAX_ROWS or None in raw or None in raw.values():
                raise ReconciliationInputError("Actual CSV exceeds the row limit or contains a malformed row.")
            row = {key: _normalized(value) for key, value in raw.items()}
            _scope_matches(row, request.scope)
            billed, effective = _number(row, "BilledCost", required=True), _number(row, "EffectiveCost", required=True)
            if billed is None or effective is None:
                raise ReconciliationInputError("BilledCost and EffectiveCost are required.")
            row_id = row.pop("Id", None)
            signature = tuple(sorted(row.items()))
            if (row_id and row_id in seen_ids) or signature in (rows_without_id if row_id else seen_rows):
                raise ReconciliationInputError("Duplicate actual rows found across the imported CSV inputs.")
            if row_id:
                seen_ids.add(row_id)
            else:
                rows_without_id.add(signature)
            seen_rows.add(signature)
            charge = _Charge(
                billed=billed,
                effective=effective,
                category=row.get("ChargeCategory"),
                unit=row.get("PricingUnit"),
                quantity=_number(row, "PricingQuantity"),
                list_unit_price=_number(row, "ListUnitPrice"),
                list_cost=_number(row, "ListCost"),
                contracted_cost=_number(row, "ContractedCost"),
            )
            component = mapping.get((row["ServiceName"], row["ResourceId"]))
            (groups[component] if component is not None else unmatched).append(charge)
    if not count:
        raise ReconciliationInputError("Actual CSV inputs contain no charge rows.")
    return groups, unmatched


def _sum_charges(rows: list[_Charge], forecasts: list[ForecastLine]) -> ChargeComparison:
    return ChargeComparison(
        billed=sum((row.billed for row in rows), _ZERO),
        effective=sum((row.effective for row in rows), _ZERO),
        forecast=sum((item.monthly for item in forecasts), _ZERO),
        actual_rows=len(rows),
        forecast_components=len(forecasts),
    )


def _usage_and_rate(rows: list[_Charge], forecast: ForecastLine) -> tuple[Decimal | None, Decimal | None]:
    if forecast.quantity is None or forecast.unit_price is None:
        return None, None
    usage_rows = [row for row in rows if row.category == "Usage"]
    if not usage_rows:
        return None, None
    quantity = _ZERO
    list_cost = _ZERO
    for row in usage_rows:
        if (
            row.unit != forecast.unit
            or row.quantity is None
            or row.quantity < 0
            or row.list_unit_price is None
            or row.list_cost != row.quantity * row.list_unit_price
        ):
            return None, None
        quantity += row.quantity
        list_cost += row.list_cost
    return (quantity - forecast.quantity) * forecast.unit_price, list_cost - quantity * forecast.unit_price


def _discount(row: _Charge) -> Decimal | None:
    if row.category != "Usage" or row.list_cost is None or row.contracted_cost is None:
        return None
    if row.list_cost < 0 or row.contracted_cost < 0 or row.contracted_cost > row.list_cost:
        return None
    if row.billed != row.contracted_cost:
        return None
    return row.contracted_cost - row.list_cost


def _sum_supported(changes: list[Decimal | None]) -> Decimal | None:
    supported = [value for value in changes if value is not None]
    return sum(supported, _ZERO) if supported else None


def reconcile_aws_focus(csv_sources: list[str], request: ReconciliationRequest) -> ReconciliationReport:
    """Return Decimal bill totals and release-safe details from untrusted local contents."""
    if not 1 <= len(csv_sources) <= MAX_SOURCES:
        raise ReconciliationInputError(f"Supply between 1 and {MAX_SOURCES} actual CSV inputs.")
    if sum(len(source.encode("utf-8")) for source in csv_sources) > MAX_INPUT_BYTES:
        raise ReconciliationInputError("Actual CSV inputs exceed the allowed source size.")
    try:
        groups, unmatched_rows = _read_actuals(csv_sources, request)
    except csv.Error as exc:
        raise ReconciliationInputError("Actual inputs contain invalid CSV.") from exc
    with localcontext() as context:
        context.prec = 80
        matched_rows = [row for rows in groups.values() for row in rows]
        matched = _sum_charges(matched_rows, [request.forecasts[key] for key in groups])
        unmatched = _sum_charges(unmatched_rows, [item for key, item in request.forecasts.items() if key not in groups])
        total = _sum_charges(matched_rows + unmatched_rows, list(request.forecasts.values()))
        drivers = (
            [_usage_and_rate(rows, request.forecasts[key]) for key, rows in groups.items()]
            if request.scope.coverage == "complete_period"
            else []
        )
        usage = _sum_supported([item[0] for item in drivers])
        rate = _sum_supported([item[1] for item in drivers])
        discount = _sum_supported([_discount(row) for row in matched_rows])
        matched_variance = matched.billed - matched.forecast
        explained = sum((item for item in (usage, rate, discount) if item is not None), _ZERO)

        forecasts = []
        for index, (key, item) in enumerate(sorted(request.forecasts.items()), start=1):
            rows = groups.get(key, [])
            forecast_actual = _sum_charges(rows, [item])
            forecasts.append(
                ForecastComparison(
                    reference=f"forecast-{index}",
                    forecast=item.monthly,
                    matched_actual_rows=len(rows),
                    billed=forecast_actual.billed if rows else None,
                    effective=forecast_actual.effective if rows else None,
                )
            )

        return ReconciliationReport(
            currency=request.scope.currency,
            period_start=request.scope.period_start,
            period_end=request.scope.period_end,
            source_coverage=request.scope.coverage,
            coverage=(
                "complete"
                if request.scope.coverage == "complete_period"
                and matched_rows
                and not unmatched.actual_rows
                and not unmatched.forecast_components
                else "partial"
            ),
            matched=matched,
            unmatched=unmatched,
            total=total,
            forecasts=forecasts,
            variance=Variance(
                actual_minus_forecast=total.billed - total.forecast,
                matched_actual_minus_forecast=matched_variance if matched_rows else None,
                usage=usage,
                rate=rate,
                discount=discount,
                unmapped_spend=unmatched.billed,
                unmatched_forecast=unmatched.forecast,
                unexplained=matched_variance - explained,
            ),
        )
