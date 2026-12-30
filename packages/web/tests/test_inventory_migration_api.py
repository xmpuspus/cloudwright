from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from cloudwright.importer.inventory import InventoryMigrationInput
from cloudwright.migration import MigrationPlanner
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "packages/core/tests/fixtures/inventory"
PROJECT = ROOT / "examples/migrations/manufacturing-erp-project.yaml"


@pytest.fixture
def inputs():
    return {
        "inventory": json.loads((DATA / "timed-estate.json").read_text()),
        "project": yaml.safe_load(PROJECT.read_text()),
        "observed_at": "2026-11-01T00:00:00Z",
    }


def test_inventory_route_and_plan_use_same_typed_draft(inputs):
    from cloudwright_web.app import app

    client = TestClient(app)
    initial = client.post("/api/migration/inventory", json=inputs)
    assert initial.status_code == 200, initial.text
    (dependency,) = initial.json()["intake"]["dependencies"]
    assert dependency["origin"] == "inferred" and dependency["decision"] is None
    inputs["review"] = yaml.safe_load((DATA / "reviewed.yaml").read_text())
    reviewed = client.post("/api/migration/inventory", json=inputs)
    assert reviewed.status_code == 200, reviewed.text
    expected = InventoryMigrationInput.model_validate(inputs).build()
    assert reviewed.json() == expected.as_dict()
    plan = client.post("/api/migration/plan", json={"project": reviewed.json()["project"]})
    assert plan.status_code == 200, plan.text
    assessment = plan.json()["assessment"]
    assert assessment == MigrationPlanner().plan(expected.project).as_dict()
    legacy = yaml.safe_load((PROJECT.parent / "manufacturing-erp-evidence.yaml").read_text())
    response = client.post("/api/migration/verify", json={"project": reviewed.json()["project"], "evidence": legacy})
    assert response.status_code == 400 and "current assessment id" in response.json()["detail"]
    criterion = assessment["assurance"]["criteria"][0]
    evidence = {
        "assessment_id": assessment["assessment_id"],
        "project_name": assessment["project_name"],
        "observations": [
            {
                "criterion_id": criterion["id"],
                "value": criterion["target_value"],
                "source": criterion["required_evidence"],
                "observed_at": "2026-10-31T23:59:59Z",
            }
        ],
    }
    response = client.post("/api/migration/verify", json={"project": reviewed.json()["project"], "evidence": evidence})
    assert response.status_code == 200, response.text
    proof = response.json()["evidence_pack"]
    assert not proof["closed"] and "before the assessment boundary" in proof["results"][0]["detail"]


def test_inventory_document_accepts_portable_files_and_preserves_the_snapshot():
    from cloudwright_web.app import app

    client = TestClient(app)
    request = {
        "project": {"format": "yaml", "content": PROJECT.read_text()},
        "inventory": {"format": "json", "content": (DATA / "timed-estate.json").read_text()},
        "review": {"format": "yaml", "content": (DATA / "reviewed.yaml").read_text()},
        "observed_at": "2026-11-01T00:00:00Z",
    }
    actual = client.post("/api/migration/inventory/document", json=request)
    assert actual.status_code == 200, actual.text
    expected = InventoryMigrationInput(
        project=yaml.safe_load(request["project"]["content"]),
        inventory=json.loads(request["inventory"]["content"]),
        review=yaml.safe_load(request["review"]["content"]),
        observed_at=request["observed_at"],
    ).build()
    assert actual.json() == expected.as_dict()

    request["review"]["content"] = "[broken"
    rejected = client.post("/api/migration/inventory/document", json=request)
    assert rejected.status_code == 422
    assert rejected.json()["detail"][0]["loc"] == ["review"]
    assert "[broken" not in rejected.text


def test_inventory_route_reports_partial_denied_and_stale_inputs(inputs):
    from cloudwright_web.app import app

    client = TestClient(app)
    inputs["observed_at"] = inputs["inventory"]["snapshots"][1]["at"]
    partial = client.post("/api/migration/inventory", json=inputs)
    assert partial.status_code == 200 and partial.json()["intake"]["coverage"] == "partial"
    plan = client.post("/api/migration/plan", json={"project": partial.json()["project"]})
    transition = plan.json()["assessment"]["transition"]
    assert not transition["complete"]
    assert any("Unobserved: queue" in warning for warning in transition["warnings"])

    stale = client.post(
        "/api/migration/inventory", json={**inputs, "review": yaml.safe_load((DATA / "reviewed.yaml").read_text())}
    )
    assert stale.status_code == 400 and stale.json()["detail"] == "Inventory review refers to a different snapshot."
    snapshot = inputs["inventory"]["snapshots"][1]
    snapshot.update(resources=[], coverage="denied", unobserved=["rds", "ec2"])
    denied = client.post("/api/migration/inventory", json=inputs)
    assert denied.status_code == 200 and denied.json()["project"] is None
    assert denied.json()["intake"]["unobserved"] == ["ec2", "rds"]


def test_inventory_route_bounds_and_disambiguates_source_ids(inputs):
    from cloudwright_web.app import app

    client = TestClient(app)
    resources = inputs["inventory"]["snapshots"][0]["resources"]
    resources.append(resources[0].copy())
    duplicate = client.post("/api/migration/inventory", json=inputs)
    assert duplicate.status_code == 400 and "Duplicate source identity" in duplicate.json()["detail"]
    inputs["inventory"]["snapshots"][0]["resources"] = [
        {"id": f"resource-{index}", "service": "ec2"} for index in range(201)
    ]
    too_many = client.post("/api/migration/inventory", json=inputs)
    assert too_many.status_code == 400 and "200-resource limit" in too_many.json()["detail"]
