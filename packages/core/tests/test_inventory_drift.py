from datetime import UTC, datetime, timedelta
from pathlib import Path

from cloudwright.importer.inventory import DatedInventory
from cloudwright.importer.terraform_state import TerraformStateImporter
from cloudwright.inventory_drift import compare_inventory
from cloudwright.spec import ArchSpec, Component

FIXTURE = Path(__file__).parent / "fixtures" / "dated-inventory.json"


def test_observed_drift_identity_coverage_and_restore():
    source = DatedInventory.model_validate_json(FIXTURE.read_bytes())
    at = [row.at for row in source.snapshots]
    initial, changed, reordered, restored = [compare_inventory(source, observed_at=instant) for instant in at]
    assert initial.complete
    assert [row.status for row in initial.resources] == ["matched", "matched", "matched"]
    assert changed.coverage == "partial"
    assert not changed.complete
    assert changed.unobserved == ["queue"]
    current = {row.identity: row for row in changed.resources}
    assert current["frontend-01"].attributes[0].observed == 0
    assert current["frontend-01"].attributes[0].approved == 2
    assert current["db-01"].attributes[0].observed is False
    assert current["db-01"].attributes[0].approved is True
    assert current["extra-01"].status == "extra"
    assert current["unmapped-01"].status == "unsupported"
    assert reordered.resources == changed.resources
    assert restored.complete
    assert restored.restored_from == at[2]
    assert all(row.status == "matched" for row in restored.resources)


def test_missing_attributes_and_stale_absence_are_distinct():
    data = DatedInventory.model_validate_json(FIXTURE.read_bytes()).model_dump(mode="json")
    snapshot = data["snapshots"][0]
    snapshot["resources"] = snapshot["resources"][:2]
    snapshot["resources"][0].pop("count")
    data["snapshots"] = [snapshot]
    source = DatedInventory.model_validate(data)
    current = compare_inventory(source, now=datetime(2026, 11, 1, 2, tzinfo=UTC))
    assert not current.complete
    rows = {row.identity: row for row in current.resources}
    assert rows["frontend-01"].status == "unknown" and not rows["frontend-01"].attributes[0].known
    assert rows["db-01"].status == "missing"
    stale = compare_inventory(source, now=datetime(2026, 11, 1, 2, tzinfo=UTC), max_age=timedelta(hours=1))
    assert stale.stale
    assert {r.identity: r for r in stale.resources}["db-01"].status == "unknown"


def test_terraform_observation_preserves_explicit_values_without_raw_fields(tmp_path):
    state = tmp_path / "test.tfstate"
    state.write_text(
        """{
          "version": 4,
          "resources": [
            {"type":"aws_db_instance","mode":"managed","name":"db","instances":[{"attributes":{
              "id":"db-01","storage_encrypted":false,"password":"keep-this-private","allocated_storage":0
            }}]},
            {"type":"aws_autoscaling_group","mode":"managed","name":"workers","instances":[{"attributes":{
              "id":"frontend-01","desired_count":0
            }}]}
          ]
        }"""
    )
    approved = ArchSpec(
        name="Previous design",
        provider="aws",
        region="us-east-1",
        components=[
            Component(
                id="db",
                label="Database",
                provider="aws",
                service="rds",
                config={"provider_resource_id": "db-01", "encryption": True, "storage_gb": 20},
            ),
            Component(
                id="web",
                label="Workers",
                provider="aws",
                service="ec2",
                config={"provider_resource_id": "frontend-01", "count": 2},
            ),
        ],
    )
    source = TerraformStateImporter().read_observation(
        str(state), observed_at=datetime(2026, 11, 2, tzinfo=UTC), provider="aws", region="us-east-1"
    )
    report = compare_inventory(source, approved=approved)
    assert report.coverage == "partial"
    rows = {row.identity: row for row in report.resources}
    assert rows["frontend-01"].attributes[0].observed == 0
    assert {field.attribute: field.observed for field in rows["db-01"].attributes} == {
        "encryption": False,
        "storage_gb": 0,
    }
    assert "password" not in source.model_dump_json()
    assert "keep-this-private" not in report.model_dump_json()
