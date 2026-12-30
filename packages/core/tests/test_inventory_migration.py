from datetime import UTC, datetime
from pathlib import Path

import pytest
from cloudwright.importer.inventory import DatedInventory, InventoryDependency, InventoryReview, make_migration_draft
from cloudwright.migration.models import MigrationProject, TargetMapping
from cloudwright.migration.planner import MigrationPlanner

FIXTURE = Path(__file__).parent / "fixtures" / "inventory" / "timed-estate.json"
TEMPLATE = Path(__file__).parents[3] / "examples" / "migrations" / "manufacturing-erp-project.yaml"
NOW = datetime(2026, 12, 14, tzinfo=UTC)


def inputs():
    return DatedInventory.model_validate_json(FIXTURE.read_bytes()), MigrationProject.from_file(TEMPLATE)


def mapping_set():
    return [
        TargetMapping(
            source_asset_id="frontend-01",
            target_asset_ids=["erp-app-target"],
            disposition="rehost",
            owner="business-systems",
            rollback="Restore the original frontend.",
        ),
        TargetMapping(source_asset_id="frontend-02", disposition="retain", owner="business-systems"),
        TargetMapping(
            source_asset_id="db-01",
            target_asset_ids=["erp-db-target"],
            disposition="replatform",
            owner="data-team",
            rollback="Resume writes to the prior database.",
        ),
    ]


def test_review_exports_preserve_omitted_costs_and_explicit_zeros():
    review = InventoryReview(inventory_digest="a" * 64, mappings=mapping_set())
    row = review.mappings[0]
    row.one_time_cost = 0
    row.dual_run_months = 0
    for exported in (review.as_dict(), InventoryReview.from_yaml(review.to_yaml()).as_dict()):
        first, retained, last = exported["mappings"]
        assert first["one_time_cost"] == first["dual_run_months"] == 0
        assert "target_monthly_cost" not in first
        assert retained == review.mappings[1].model_dump(mode="json")
        assert {"one_time_cost", "dual_run_months", "target_monthly_cost"}.isdisjoint(last)
    row.target_monthly_cost = 0
    assert review.as_dict()["mappings"][0] == row.model_dump(mode="json")


def test_unreviewed_inference_stays_visible_and_confirmed_order_is_stable():
    inventory, template = inputs()
    observed_at = inventory.snapshots[0].at
    draft = make_migration_draft(inventory, template, observed_at=observed_at, now=NOW)
    assert draft.project
    assert draft.project.estate.dependencies == []
    assert draft.intake.pending_dependencies == [inventory.dependencies[0].id]
    assert not MigrationPlanner().plan(draft.project).transition.complete

    review = InventoryReview(
        inventory_digest=draft.intake.snapshot_digest,
        dependencies={inventory.dependencies[0].id: "confirmed"},
        mappings=mapping_set(),
    )
    confirmed = make_migration_draft(inventory, template, observed_at=observed_at, review=review, now=NOW)
    assessment = MigrationPlanner().plan(confirmed.project)
    assert assessment.transition.complete
    exported = MigrationProject.model_validate(confirmed.as_dict()["project"])
    assert MigrationPlanner().plan(exported) == assessment
    assert exported.omitted_cost_inputs()["frontend-02"] == ["current_monthly_cost"]
    ordered = [action.source_asset_id for wave in assessment.transition.waves for action in wave.actions]
    assert ordered.index("db-01") < ordered.index("frontend-01")
    assert confirmed.project.estate.assets[0].provenance[0].observed_at == "2026-11-01T00:00:00+00:00"

    inventory.snapshots[0].resources.reverse()
    repeated = make_migration_draft(inventory, template, observed_at=observed_at, review=review, now=NOW)
    assert MigrationPlanner().plan(repeated.project).assessment_id == assessment.assessment_id


def test_partial_inventory_preserves_values_and_can_never_close():
    inventory, template = inputs()
    snapshot = inventory.snapshots[1]
    draft = make_migration_draft(inventory, template, observed_at=snapshot.at, now=NOW)
    estate = {item.id: item for item in draft.project.estate.assets}
    assert estate["frontend-01"].attributes["count"] == 0
    assert estate["db-01"].attributes["encryption"] is False
    assert draft.intake.unobserved == ["queue"]
    assert draft.intake.unresolved_services == ["unmapped-01"]
    assessment = MigrationPlanner().plan(draft.project)
    assert not assessment.transition.complete
    assert any("partial" in message for message in assessment.transition.warnings)


def test_denied_collection_preserves_unobserved_scope_without_empty_project():
    inventory, template = inputs()
    targeted = inventory.snapshots[-1]
    targeted.resources.clear()
    targeted.coverage = "denied"
    targeted.unobserved = ["ec2", "rds"]
    result = make_migration_draft(inventory, template, now=NOW)
    assert result.project is None
    assert result.intake.coverage == "denied"
    assert result.intake.unobserved == ["ec2", "rds"]


def test_wrong_snapshot_duplicate_identity_and_future_dates_are_rejected():
    inventory, template = inputs()
    first = make_migration_draft(inventory, template, observed_at=inventory.snapshots[0].at, now=NOW)
    review = InventoryReview(inventory_digest=first.intake.snapshot_digest)
    with pytest.raises(ValueError, match="different snapshot"):
        make_migration_draft(inventory, template, review=review, now=NOW)
    with pytest.raises(ValueError, match="future"):
        make_migration_draft(inventory, template, now=datetime(2026, 10, 1, tzinfo=UTC))
    payload = inventory.as_dict()
    payload["snapshots"][0]["resources"].append(payload["snapshots"][0]["resources"][0])
    with pytest.raises(ValueError, match="Duplicate source identity"):
        DatedInventory.model_validate(payload)


def test_measured_dependency_that_closes_a_cycle_is_reported():
    inventory, template = inputs()
    inventory.dependencies.append(InventoryDependency(source="db-01", target="frontend-01", origin="measured"))
    first = make_migration_draft(inventory, template, now=NOW)
    approval = InventoryReview(
        inventory_digest=first.intake.snapshot_digest,
        dependencies={inventory.dependencies[0].id: "confirmed"},
        mappings=mapping_set(),
    )
    draft = make_migration_draft(inventory, template, review=approval, now=NOW)
    with pytest.raises(ValueError, match="dependency cycle"):
        MigrationPlanner().plan(draft.project)
