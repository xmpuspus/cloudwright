"""Costed corrections preserve constraints and report why proposals were rejected."""

import sqlite3
from pathlib import Path

import pytest
from cloudwright.alternatives import CorrectionOptions, DemandFloor, compare_corrections
from cloudwright.catalog import Catalog
from cloudwright.cost import CostEngine
from cloudwright.critique import CritiqueFinding, CritiqueReport
from cloudwright.design_constraints import DesignOptions
from cloudwright.spec import ArchSpec

FIXTURES = Path(__file__).resolve().parents[3] / "examples/change-review"


@pytest.fixture
def pair():
    return (ArchSpec.from_file(FIXTURES / "base.yaml"), ArchSpec.from_file(FIXTURES / "head-saved.yaml"))


def _web(spec, **updates):
    for component in spec.components:
        if component.id == "web":
            component.config.update(updates)
            return component
    raise AssertionError("fixture has no web component")


def _options(minimum=2, **kwargs):
    return CorrectionOptions(
        demand_floors=[DemandFloor(component_id="web", minimum=minimum)],
        **{"budget_monthly": 600, "assume_zero_transfer": True, "compliance": ["soc2"], **kwargs},
    )


@pytest.mark.parametrize(("floor", "status"), [(2, "eligible"), (4, "rejected")])
def test_paired_fixture_reprices_and_checks_demand_under_600(pair, floor, status):
    base, supplied = pair
    raw = supplied.model_dump()
    report = compare_corrections(supplied, _options(floor), baseline=base)
    (candidate,) = report.candidates
    assert report.current.monthly_total == pytest.approx(715.75)
    assert report.current.assumed_zero_connections == [0, 1, 2]
    assert candidate.monthly_total == pytest.approx(575.59)
    assert candidate.delta_monthly == pytest.approx(-140.16)
    assert candidate.id == "resize:web:count:2"
    assert candidate.status == status
    assert candidate.edit_count == 1
    assert candidate.changes[0]["path"] == ["web", "config", "count"]
    assert supplied.model_dump() == raw
    assert candidate.spec.connections[0].estimated_monthly_gb is None
    assert report.catalog_date == "2026-02-27"
    if floor == 2:
        assert report.preferred_id == candidate.id
        assert candidate.rejected_because == []
        assert next(item for item in candidate.requirements if item.name == "policy").status == "violated"
    else:
        assert report.status == "no_eligible_candidates"
        assert report.preferred_id is None
        assert {item.code for item in candidate.rejected_because} == {"demand_below_floor"}


def test_paired_corrections_require_an_explicit_profile_for_unmeasured_transfer(pair):
    base, head = pair
    head.metadata["workload_profile"] = "large"
    options = _options(budget_monthly=1000, assume_zero_transfer=False)
    paired = compare_corrections(head, options, baseline=base)
    assert paired.inputs.workload_profile is None
    assert paired.current.monthly_total is None
    assert paired.preferred_id is None
    assert "price_unknown" in {reason.code for reason in paired.candidates[0].rejected_because}

    requested = compare_corrections(head, options.model_copy(update={"workload_profile": "large"}), baseline=base)
    standalone = compare_corrections(head, options)
    assert standalone.inputs.workload_profile == requested.inputs.workload_profile == "large"
    assert requested.current.monthly_total is not None
    assert standalone.current.monthly_total == requested.current.monthly_total
    assert requested.preferred_id == "resize:web:count:2"


def test_explicit_pricing_applies_to_the_current_design_and_corrections(pair):
    base, supplied = pair
    options = _options(pricing_tier="on_demand", workload_profile="small", assume_zero_transfer=False)
    pricing = DesignOptions(pricing_tier="reserved_1yr", workload_profile="large")

    report = compare_corrections(supplied, options, baseline=base, pricing=pricing)

    assert report.inputs.pricing_tier == "reserved_1yr"
    assert report.inputs.workload_profile == "large"
    assert report.current.monthly_total == pytest.approx(614.45)
    (candidate,) = report.candidates
    assert candidate.monthly_total == pytest.approx(530.36)
    assert candidate.delta_monthly == pytest.approx(-84.09)
    assert candidate.estimate.defaulted_transfer_connections == [0, 1, 2]
    assert options.pricing_tier == "on_demand"
    assert options.workload_profile == "small"


def test_unknown_transfers_are_unrankable_without_an_assumption(pair):
    base, supplied = pair
    report = compare_corrections(supplied, _options(assume_zero_transfer=False), baseline=base)
    (candidate,) = report.candidates
    assert candidate.monthly_total is None
    assert candidate.delta_monthly is None
    assert candidate.estimate.omitted_transfer_connections == [0, 1, 2]
    assert {item.code for item in candidate.rejected_because} >= {"price_unknown"}
    assert report.preferred_id is None


def test_corrections_stay_on_the_same_catalog_snapshot_after_a_concurrent_write(pair, tmp_path, monkeypatch):
    db = tmp_path / "catalog.db"
    with sqlite3.connect(Catalog().db_path) as source, sqlite3.connect(db) as destination:
        source.backup(destination)
    engine = CostEngine(catalog=Catalog(db))
    base, current = pair
    with sqlite3.connect(db) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        before = compare_corrections(current, _options(), baseline=base, engine=engine)
        before_bytes = db.read_bytes()
        estimate = engine.estimate
        calls = 0

        def write_after_pricing_current(*args, **kwargs):
            nonlocal calls
            price = estimate(*args, **kwargs)
            calls += 1
            if calls == 1:
                writer.execute("UPDATE pricing SET price_per_hour = price_per_hour * 2")
                writer.commit()
                assert db.read_bytes() == before_bytes
            return price

        monkeypatch.setattr(engine, "estimate", write_after_pricing_current)
        concurrent = compare_corrections(current, _options(), baseline=base, engine=engine)
        assert calls == 2
        assert concurrent.catalog_digest == before.catalog_digest
        assert concurrent.current.monthly_total == before.current.monthly_total
        assert concurrent.candidates[0].monthly_total == before.candidates[0].monthly_total
        assert concurrent.preferred_id == before.preferred_id
        updated = compare_corrections(current, _options(), baseline=base, engine=engine)
        assert updated.catalog_digest != before.catalog_digest
        assert updated.candidates[0].monthly_total > before.candidates[0].monthly_total


def test_reject_unpriced_and_out_of_scope_candidates_without_hiding_their_reasons(pair):
    base, supplied = pair
    unpriced = base.model_copy(deep=True)
    _web(unpriced, instance_type="m5.unlisted")
    outside = base.model_copy(deep=True, update={"region": "us-west-2"})
    report = compare_corrections(
        supplied,
        _options(regions=["us-east-1"]),
        baseline=base,
        candidates={"unknown-sku": unpriced, "wrong-region": outside},
    )
    results = {row.id: row for row in report.candidates}
    assert results["edited:unknown-sku"].monthly_total is None
    assert results["edited:unknown-sku"].estimate.unpriced_components == ["web"]
    assert "price_unknown" in {item.code for item in results["edited:unknown-sku"].rejected_because}
    assert "region_violated" in {item.code for item in results["edited:wrong-region"].rejected_because}
    assert report.preferred_id == "resize:web:count:2"


def test_ranking_prefers_fewer_edits_then_lower_price_then_stable_name(pair):
    base, supplied = pair
    costly = supplied.model_copy(deep=True)
    _web(costly, count=3)
    cheaper = base.model_copy(deep=True)
    cheapest_with_extra_edit = cheaper.model_copy(deep=True, update={"name": "Extra edit"})
    candidates = {"z-tie": cheaper, "a-tie": cheaper, "costly": costly, "extra-edit": cheapest_with_extra_edit}
    options = _options(budget_monthly=700)
    first = compare_corrections(supplied, options, candidates=candidates)
    second = compare_corrections(supplied, options, candidates=dict(reversed(list(candidates.items()))))
    order = [row.id for row in first.candidates if row.id.startswith("edited:")]
    assert order == ["edited:a-tie", "edited:z-tie", "edited:costly", "edited:extra-edit"]
    assert first == second


def test_newly_worse_blocker_rejects_edited_candidate_even_at_equal_count(pair, monkeypatch):
    base, supplied = pair
    changed = base.model_copy(deep=True, update={"name": "Worse controls"})

    def controlled_critique(spec, **_):
        severity = "critical" if spec.name == changed.name else "high"
        return CritiqueReport(45, "F", [CritiqueFinding(severity, "validator", "access-control", "Fixture blocker")])

    monkeypatch.setattr("cloudwright.alternatives.critique", controlled_critique)
    report = compare_corrections(supplied, _options(), baseline=base, candidates={"worse": changed})
    worse = next(row for row in report.candidates if row.id == "edited:worse")
    assert worse.status == "rejected"
    (reason,) = worse.rejected_because
    assert reason.code == "blocking_finding_regression"
    assert reason.reason == "access-control is worsened at critical severity."


def test_rechecking_an_edited_copy_uses_fresh_prices_and_fixed_workload(pair):
    base, supplied = pair
    edited = base.model_copy(deep=True)
    _web(edited, count=3)
    options = _options(
        budget_monthly=3000, pricing_tier="reserved_1yr", workload_profile="large", assume_zero_transfer=False
    )
    first = compare_corrections(supplied, options, baseline=base)
    picked = next(row for row in first.candidates if row.id == first.preferred_id)
    assert picked.estimate.defaulted_transfer_connections == [0, 1, 2]
    rechecked = compare_corrections(supplied, options, candidates={"edited": edited})
    checked = next(row for row in rechecked.candidates if row.id == "edited:edited")
    expected = CostEngine().estimate(edited, pricing_tier="reserved_1yr", workload_profile="large", require_known=True)
    assert checked.monthly_total == expected.monthly_total
    assert checked.monthly_total != picked.monthly_total
    assert edited.cost_estimate == base.cost_estimate


def test_missing_demand_floor_cannot_certify_a_reduction(pair):
    base, supplied = pair
    report = compare_corrections(
        supplied, CorrectionOptions(budget_monthly=600, assume_zero_transfer=True), baseline=base
    )
    (candidate,) = report.candidates
    assert candidate.rejected_because[0].code == "demand_floor_missing"
    assert report.preferred_id is None
