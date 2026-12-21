from __future__ import annotations

import pytest
from action_harness import ACTIONS

MATCHING_SCOPE = "a" * 64
OTHER_SCOPE = "b" * 64
SCOPE_FIELD = "omitted_transfer_scope_sha256"


@pytest.fixture
def project_review(monkeypatch):
    monkeypatch.syspath_prepend(str(ACTIONS / "cloudwright-pr-comment"))
    from public_report import project_review

    return project_review


def _review():
    expense = {
        "status": "partial",
        "monthly_total": None,
        "currency": "USD",
        "breakdown": [{"monthly": 80}],
        "omitted_transfer_connections": [0],
        "pricing_confidence": "low",
        SCOPE_FIELD: MATCHING_SCOPE,
    }
    return {
        "cost": {
            "base": {**expense, "priced_subtotal": 80},
            "head": {**expense, "priced_subtotal": 100, "breakdown": [{"monthly": 100}]},
            "delta_monthly": 20,
            "delta_basis": "priced-subtotal",
        },
        "checks": [{"name": "pricing", "status": "unavailable", "reason": "pricing_unavailable"}],
        "findings": [],
        "changes": [],
        "introduced_blockers": 0,
    }


def test_matching_omitted_transfer_scopes_keep_the_explicit_subtotal_delta(project_review):
    cost = project_review(_review())["cost"]
    assert cost["base"][SCOPE_FIELD] == cost["head"][SCOPE_FIELD] == MATCHING_SCOPE
    assert cost["delta_monthly"] == 20
    assert cost["delta_basis"] == "priced-subtotal"


@pytest.mark.parametrize(
    ("base_digest", "head_digest", "public_digests"),
    [
        (MATCHING_SCOPE, OTHER_SCOPE, (MATCHING_SCOPE, OTHER_SCOPE)),
        (None, MATCHING_SCOPE, (None, MATCHING_SCOPE)),
        (MATCHING_SCOPE, None, (MATCHING_SCOPE, None)),
        (None, None, (None, None)),
        ("A" * 64, "A" * 64, (None, None)),
        ("a" * 63, "a" * 63, (None, None)),
        ("g" * 64, "g" * 64, (None, None)),
        (123, 123, (None, None)),
    ],
)
def test_unmatched_scope_withholds_explicit_subtotal_delta_and_keeps_diagnostics(
    project_review, base_digest, head_digest, public_digests
):
    review = _review()
    for side, digest in (("base", base_digest), ("head", head_digest)):
        if digest is None:
            del review["cost"][side][SCOPE_FIELD]
        else:
            review["cost"][side][SCOPE_FIELD] = digest

    projected = project_review(review)
    cost = projected["cost"]
    assert (cost["base"][SCOPE_FIELD], cost["head"][SCOPE_FIELD]) == public_digests
    assert cost["delta_monthly"] is None and cost["delta_basis"] is None
    assert cost["base"]["priced_subtotal"] == 80 and cost["head"]["priced_subtotal"] == 100
    assert cost["base"]["omitted_transfers"] == cost["head"]["omitted_transfers"] == 1
    assert cost["base"]["priced_rows"] == cost["head"]["priced_rows"] == 1
    assert cost["head"]["confidence"] == "low"
    assert projected["checks"] == review["checks"]


@pytest.mark.parametrize("basis", ["monthly-total", None])
def test_non_subtotal_delta_keeps_modern_and_legacy_wire_contracts(project_review, basis):
    review = _review()
    for side in ("base", "head"):
        expense = review["cost"][side]
        expense.update(status="estimated", monthly_total=expense["priced_subtotal"], omitted_transfer_connections=[])
        del expense[SCOPE_FIELD]
    if basis:
        review["cost"]["delta_basis"] = basis
    else:
        del review["cost"]["delta_basis"]

    cost = project_review(review)["cost"]
    assert cost["delta_monthly"] == 20
    if basis:
        assert cost["delta_basis"] == basis
    else:
        assert "delta_basis" not in cost


def test_legacy_partial_delta_keeps_the_absent_basis(project_review):
    review = _review()
    del review["cost"]["delta_basis"]
    for side in ("base", "head"):
        del review["cost"][side][SCOPE_FIELD]

    cost = project_review(review)["cost"]
    assert cost["delta_monthly"] == 20
    assert "delta_basis" not in cost
