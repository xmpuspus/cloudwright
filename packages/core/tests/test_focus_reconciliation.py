from __future__ import annotations

import csv
import hashlib
import io
from decimal import Decimal
from pathlib import Path

import pytest
from cloudwright.focus import to_focus_csv
from cloudwright.reconciliation import (
    ReconciliationInputError,
    ReconciliationRequest,
    reconcile_aws_focus,
)
from cloudwright.spec import ComponentCost, CostEstimate
from pydantic import ValidationError

EXAMPLES = Path(__file__).resolve().parents[3] / "examples/finops-reconciliation"


@pytest.fixture
def request_model():
    return ReconciliationRequest.model_validate_json((EXAMPLES / "aws-mapping.json").read_bytes())


@pytest.fixture
def sample():
    return (EXAMPLES / "aws-four.csv").read_text()


def _transform(source, change):
    reader = csv.DictReader(io.StringIO(source))
    headers, rows = change(reader.fieldnames, list(reader))
    result = io.StringIO()
    writer = csv.DictWriter(result, headers, lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return result.getvalue()


def test_exact_four_rows_keep_decimals_signed_credits_and_unmatched_forecasts(request_model, sample):
    assert hashlib.sha256((EXAMPLES / "aws-four.csv").read_bytes()).hexdigest() == (
        "483c1d8ec433200a1f1a430533f948f1e49a4134f13a5a53664b197d6f9cf43f"
    )
    report = reconcile_aws_focus([sample], request_model)
    assert report.coverage == "partial"
    assert (report.matched.actual_rows, report.unmatched.actual_rows, report.total.actual_rows) == (2, 2, 4)
    assert (report.matched.billed, report.unmatched.billed, report.total.billed) == (
        Decimal("3.624"),
        Decimal("-0.9897"),
        Decimal("2.6343"),
    )
    assert (report.matched.effective, report.unmatched.effective, report.total.effective) == (4, -1, 3)
    assert report.matched.forecast == Decimal("3.60")
    assert report.unmatched.forecast == Decimal("1.25")
    assert report.forecasts[2].billed is None
    assert report.variance.matched_actual_minus_forecast == Decimal("0.024")
    assert report.variance.unmapped_spend == Decimal("-0.9897")
    assert report.variance.actual_minus_forecast == Decimal("-2.2157")
    assert report.variance.usage is None and report.variance.rate is None
    assert report.variance.discount == 0
    assert report.variance.unexplained == Decimal("0.024")

    public = report.model_dump_json()
    for model in request_model.mappings:
        assert model.resource_id not in public
        assert model.component_id not in public
    assert request_model.scope.billing_account_id not in public
    assert request_model.scope.sub_account_id not in public


def test_large_excerpt_independent_decimal_replay(request_model):
    path = EXAMPLES / "aws-sample.csv"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == (
        "5881ca954e655749cefb82ade1e54e52ec1fd727bbaf4aa37640a7d0cc2cc327"
    )
    with path.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    billed = sum(Decimal(row["BilledCost"]) for row in rows)
    effective = sum(Decimal(row["EffectiveCost"]) for row in rows)
    mapped = {item.resource_id for item in request_model.mappings}
    matched = sum(Decimal(row["BilledCost"]) for row in rows if row["ResourceId"] in mapped)
    report = reconcile_aws_focus([path.read_text()], request_model)

    assert report.total.actual_rows == len(rows) == 225
    assert report.total.billed == billed == Decimal("13.61648254970")
    assert report.total.effective == effective == Decimal("13.00000000000")
    assert report.matched.billed == matched
    assert report.unmatched.billed == billed - matched


@pytest.mark.parametrize("drop_id", [False, True])
def test_duplicates_are_rejected_across_files_even_if_rows_are_reordered(request_model, sample, drop_id):
    reversed_rows = _transform(
        sample, lambda header, rows: ([field for field in header if not drop_id or field != "Id"], reversed(rows))
    )
    assert reconcile_aws_focus([sample], request_model) == reconcile_aws_focus([reversed_rows], request_model)
    for sources in ([sample, reversed_rows], [reversed_rows, sample]):
        with pytest.raises(ReconciliationInputError, match="Duplicate"):
            reconcile_aws_focus(sources, request_model)


def test_source_and_mapping_order_leave_serialized_report_identical(request_model, sample):
    first = _transform(sample, lambda header, rows: (header, rows[:2]))
    second = _transform(sample, lambda header, rows: (header, rows[2:]))
    original = reconcile_aws_focus([first, second], request_model)
    alternate_mapping_order = request_model.model_copy(update={"mappings": request_model.mappings[::-1]})
    assert reconcile_aws_focus([second, first], alternate_mapping_order).model_dump_json() == original.model_dump_json()


@pytest.mark.parametrize(
    ("column", "invalid", "message"),
    [
        ("BillingCurrency", "EUR", "currency"),
        ("BillingAccountId", "external-billing-secret", "billing account"),
        ("SubAccountId", "external-subaccount-secret", "sub-account"),
        ("RegionId", "us-west-2", "region"),
        ("BillingPeriodEnd", "2025-10-01", "billing period"),
        ("ProviderName", "Other", "AWS FOCUS"),
        ("BilledCost", "NaN", "finite decimal"),
        ("EffectiveCost", "NULL", "required"),
    ],
)
def test_bad_actual_rows_are_rejected_without_exposing_their_values(request_model, sample, column, invalid, message):
    edited = _transform(sample, lambda headers, rows: (headers, [{**rows[0], column: invalid}, *rows[1:]]))
    with pytest.raises(ReconciliationInputError, match=message) as caught:
        reconcile_aws_focus([edited], request_model)
    assert invalid not in str(caught.value)


def test_mapping_uses_resource_and_service_and_no_mapping_keeps_every_charge(request_model, sample):
    source = _transform(sample, lambda h, rows: (h, [{**row, "ServiceName": "Other service"} for row in rows]))
    for report in (
        reconcile_aws_focus([source], request_model),
        reconcile_aws_focus([sample], request_model.model_copy(update={"mappings": []})),
    ):
        assert report.matched.actual_rows == 0
        assert report.unmatched.actual_rows == 4
        assert report.unmatched.billed == Decimal("2.6343")
        assert report.unmatched.forecast == Decimal("4.85")
        assert report.variance.matched_actual_minus_forecast is None


def test_legacy_and_current_focus_forecasts_are_rejected(request_model):
    estimate = CostEstimate(monthly_total=9, breakdown=[ComponentCost(component_id="web", service="ec2", monthly=9)])
    assert estimate.model_dump()["basis"] == "forecast"
    text = to_focus_csv(estimate)
    assert next(csv.DictReader(io.StringIO(text)))["CostBasis"] == "forecast"
    legacy = _transform(text, lambda headers, rows: ([field for field in headers if field != "CostBasis"], rows))
    for projected in (text, legacy):
        with pytest.raises(ReconciliationInputError, match="forecast"):
            reconcile_aws_focus([projected], request_model)


def test_variance_drivers_close_to_signed_difference(request_model, sample):
    values = request_model.model_dump()
    values["scope"]["coverage"] = "complete_period"
    values["forecasts"] = {
        "web": {"monthly": 100, "quantity": 10, "unit": "Hours", "unit_price": 10},
        "db": {"monthly": 30},
    }
    values["mappings"] = [{**values["mappings"][0], "component_id": "web"}]
    fixture = ReconciliationRequest.model_validate(values)

    def edit(headers, rows):
        base = {**rows[0], "ResourceId": fixture.mappings[0].resource_id}
        return headers, [
            {
                **base,
                "Id": "synthetic-usage",
                "ChargeCategory": "Usage",
                "BilledCost": "125",
                "EffectiveCost": "125",
                "PricingQuantity": "12",
                "ListUnitPrice": "11",
                "ListCost": "132",
                "ContractedCost": "125",
            },
            {**base, "Id": "synthetic-credit", "ChargeCategory": "Credit", "BilledCost": "-5", "EffectiveCost": "-5"},
            {
                **base,
                "Id": "synthetic-unmapped",
                "ResourceId": "NULL",
                "BilledCost": "20",
                "EffectiveCost": "20",
            },
        ]

    report = reconcile_aws_focus([_transform(sample, edit)], fixture)
    assert report.coverage == "partial"
    assert report.total.billed == 140
    assert report.unmatched.forecast == 30
    variance = report.variance
    assert variance.matched_actual_minus_forecast == 20
    assert variance.actual_minus_forecast == 10
    assert (variance.usage, variance.rate, variance.discount) == (20, 12, -7)
    assert variance.unexplained == -5
    assert variance.actual_minus_forecast == (
        variance.usage
        + variance.rate
        + variance.discount
        + variance.unexplained
        + variance.unmapped_spend
        - variance.unmatched_forecast
    )


def test_reject_duplicate_mappings_and_unscoped_forecast_inputs(request_model):
    model = request_model.model_dump()
    with pytest.raises(ValidationError, match="only once"):
        ReconciliationRequest.model_validate({**model, "mappings": model["mappings"] * 2})
    with pytest.raises(ValidationError, match="declared forecast"):
        ReconciliationRequest.model_validate({**model, "forecasts": {}})
