"""HTTP contract tests for read-only migration planning and evidence checks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from cloudwright.migration import EvidenceInput, MigrationAssessment
from cloudwright.migration.demo import load_demo
from cloudwright_web.app import app
from fastapi.testclient import TestClient

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "migrations"


def _json_document(value: dict) -> dict:
    return {"format": "json", "content": json.dumps(value)}


def _yaml_document(name: str) -> dict:
    return {"format": "yaml", "content": (EXAMPLES / f"{name}.yaml").read_text(encoding="utf-8")}


@pytest.fixture
def client():
    return TestClient(app)


def test_migration_packs_lists_installed_pack(client: TestClient):
    response = client.get("/api/migration/packs")

    assert response.status_code == 200
    pack = response.json()["packs"][0]
    assert pack["name"] == "ph_telco"
    assert pack["jurisdiction"] == "PH"


def test_migration_plan_uses_portable_project_body(client: TestClient):
    project, _ = load_demo()

    response = client.post("/api/migration/plan", json={"project": project.as_dict()})

    assert response.status_code == 200
    assessment = response.json()["assessment"]
    assert assessment["transition"]["complete"] is True
    assert [wave["order"] for wave in assessment["transition"]["waves"]] == [1, 2, 3, 4, 5]
    assert len(assessment["assurance"]["criteria"]) == 22


def test_document_plan_preserves_omitted_costs(client):
    project, _ = load_demo()
    data = project.as_dict()
    row = data["target"]["mappings"][0]
    del row["dual_run_months"]
    result = client.post("/api/migration/plan/document", json={"project": _json_document(data)}).json()
    assert "dual_run_months" not in result["project"]["target"]["mappings"][0]
    omitted = result["assessment"]
    assert "dual_run_months" in omitted["transition"]["warnings"][0]
    row["dual_run_months"] = 0
    explicit = client.post("/api/migration/plan", json={"project": data}).json()["assessment"]
    assert explicit["transition"]["warnings"] == []
    assert explicit["assessment_id"] == omitted["assessment_id"]


def test_migration_verify_closes_with_complete_evidence(client: TestClient):
    project, evidence = load_demo()

    response = client.post(
        "/api/migration/verify",
        json={"project": project.as_dict(), "evidence": evidence.as_dict()},
    )

    assert response.status_code == 200
    evidence_pack = response.json()["evidence_pack"]
    assert evidence_pack["closed"] is True
    assert evidence_pack["passed"] == 22


def test_migration_verify_returns_visible_blocked_result(client: TestClient):
    project, evidence = load_demo()
    evidence.observations = [item for item in evidence.observations if item.criterion_id != "subscriber-record-parity"]

    response = client.post(
        "/api/migration/verify",
        json={"project": project.as_dict(), "evidence": evidence.as_dict()},
    )

    assert response.status_code == 200
    evidence_pack = response.json()["evidence_pack"]
    assert evidence_pack["closed"] is False
    assert evidence_pack["missing"] == 1
    assert evidence_pack["blocking_failures"] == 1


def test_migration_verify_rejects_client_supplied_assessment(client: TestClient):
    project, evidence = load_demo()
    assessment = client.post("/api/migration/plan", json={"project": project.as_dict()}).json()["assessment"]
    assessment["transition"]["complete"] = True
    assessment["transition"]["waves"] = []
    assessment["assurance"]["criteria"] = []

    response = client.post(
        "/api/migration/verify",
        json={"assessment": assessment, "evidence": {"project_name": project.name, "observations": []}},
    )

    assert response.status_code == 422


def test_migration_demo_returns_checked_core_outputs(client: TestClient):
    response = client.get("/api/migration/demo")

    assert response.status_code == 200
    payload = response.json()
    assert payload["project"]["domain_pack"] == "ph_telco"
    assert payload["assessment"]["transition"]["complete"] is True
    assert payload["evidence_pack"]["closed"] is True


def test_migration_plan_rejects_invalid_project_shape(client: TestClient):
    response = client.post(
        "/api/migration/plan",
        json={"project": {"name": "Broken", "estate": {"assets": []}}},
    )

    assert response.status_code == 422


def test_migration_plan_rejects_more_than_200_assets(client: TestClient):
    project = {
        "name": "Oversized move",
        "evidence_not_before": "2026-08-24T00:00:00Z",
        "estate": {
            "name": "Current",
            "assets": [
                {"id": f"asset-{index}", "name": f"Asset {index}", "kind": "application"} for index in range(201)
            ],
        },
        "target": {
            "name": "Target",
            "mappings": [{"source_asset_id": f"asset-{index}", "disposition": "retain"} for index in range(201)],
        },
    }

    response = client.post("/api/migration/plan", json={"project": project})

    assert response.status_code == 422
    assert response.json()["code"] == "migration_too_large"


def test_migration_plan_rejects_unbounded_pack_override(client: TestClient):
    project, _ = load_demo()

    response = client.post(
        "/api/migration/plan",
        json={"project": project.as_dict(), "pack": "x" * 1_000_001},
    )

    assert response.status_code == 413
    assert response.json()["code"] == "payload_too_large"


def test_migration_verify_rejects_more_than_200_observations(client: TestClient):
    project, evidence = load_demo()
    evidence.observations = [evidence.observations[0]] * 201

    response = client.post(
        "/api/migration/verify",
        json={"project": project.as_dict(), "evidence": evidence.as_dict()},
    )

    assert response.status_code == 422
    assert response.json()["code"] == "migration_too_large"


def test_migration_routes_reject_oversized_pack_name_without_reflecting_it(client: TestClient):
    project, evidence = load_demo()
    pack = "x" * 129

    plan_response = client.post(
        "/api/migration/plan",
        json={"project": project.as_dict(), "pack": pack},
    )
    verify_response = client.post(
        "/api/migration/verify",
        json={"project": project.as_dict(), "evidence": evidence.as_dict(), "pack": pack},
    )

    for response in (plan_response, verify_response):
        assert response.status_code == 422
        assert response.json()["code"] == "migration_too_large"
        assert pack not in response.text


def test_migration_auth_runs_before_body_validation(client: TestClient, monkeypatch):
    import cloudwright_web.middleware as middleware

    monkeypatch.setattr(middleware, "_API_KEY", "server-secret")

    response = client.post("/api/migration/verify", json={})

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid or missing API key"


def test_migration_rate_limit_runs_before_body_validation(client: TestClient, monkeypatch):
    import cloudwright_web.middleware as middleware

    monkeypatch.setattr(middleware, "_rate_limiter", middleware._RateLimiter(max_requests=0, window_seconds=60))

    response = client.post("/api/migration/verify", json={})

    assert response.status_code == 429
    assert response.json()["code"] == "rate_limited"


@pytest.mark.parametrize(("example", "waves", "passed"), [("manufacturing-erp", 3, 3), ("ph-telco", 5, 22)])
def test_uploaded_migration_documents_round_trip(client, example, waves, passed):
    payload = {"project": _yaml_document(f"{example}-project"), "evidence": _yaml_document(f"{example}-evidence")}
    response = client.post("/api/migration/verify/document", json=payload)
    assert response.status_code == 200
    result = response.json()
    assessment = MigrationAssessment.model_validate_json(json.dumps(result["assessment"]))
    evidence = EvidenceInput.model_validate_json(json.dumps(result["evidence"]))
    assert assessment.assessment_id == evidence.assessment_id
    assert len(assessment.transition.waves) == waves
    assert result["evidence_pack"]["closed"]
    assert result["evidence_pack"]["passed"] == passed
    reopened = client.post(
        "/api/migration/verify/document",
        json={"project": _json_document(result["project"]), "evidence": _json_document(evidence.as_dict())},
    )
    assert reopened.status_code == 200
    assert reopened.json() == result


def test_uploaded_project_can_use_or_remove_its_domain_pack(client):
    project = _yaml_document("ph-telco-project")
    with_pack = client.post("/api/migration/plan/document", json={"project": project, "pack": "ph_telco"})
    assert with_pack.status_code == 200
    assert len(with_pack.json()["assessment"]["assurance"]["criteria"]) == 22
    without_pack = client.post("/api/migration/plan/document", json={"project": project, "pack": None})
    assert without_pack.status_code == 200
    assert without_pack.json()["assessment"]["domain_pack"] is None
    assert len(without_pack.json()["assessment"]["assurance"]["criteria"]) == 5


def test_uploaded_evidence_distinguishes_one_missing_blocker_from_an_invalid_document(client):
    project, evidence = load_demo()
    evidence.observations = [row for row in evidence.observations if row.criterion_id != "subscriber-record-parity"]
    result = client.post(
        "/api/migration/verify/document",
        json={"project": _json_document(project.as_dict()), "evidence": _json_document(evidence.as_dict())},
    )
    assert result.status_code == 200
    pack = result.json()["evidence_pack"]
    assert (pack["closed"], pack["passed"], pack["missing"], pack["blocking_failures"]) == (False, 21, 1, 1)
    assert any(row["criterion_id"] == "subscriber-record-parity" and row["actual"] is None for row in pack["results"])


@pytest.mark.parametrize(
    ("mutation", "location", "message"),
    [
        ("assessment", ["evidence", "assessment_id"], "does not match"),
        ("duplicate", ["evidence", "observations"], "duplicate"),
        ("future", ["evidence", "observations"], "future"),
    ],
)
def test_uploaded_invalid_evidence_is_rejected_at_its_field(client, mutation, location, message):
    project, evidence_model = load_demo()
    evidence = evidence_model.as_dict()
    if mutation == "assessment":
        evidence["assessment_id"] = "a" * 64
    elif mutation == "duplicate":
        evidence["observations"].append(evidence["observations"][0])
    else:
        evidence["observations"][0]["observed_at"] = "9999-01-01T00:00:00Z"
    response = client.post(
        "/api/migration/verify/document",
        json={"project": _json_document(project.as_dict()), "evidence": _json_document(evidence)},
    )
    assert response.status_code == 422
    err = response.json()["detail"][0]
    assert err["loc"] == location
    assert message in err["msg"]


def test_uploaded_project_requires_fresh_association_and_present_rollback(client):
    project, evidence = load_demo()
    project.target.mappings[0].rollback = ""
    body = {"project": _json_document(project.as_dict()), "evidence": _json_document(evidence.as_dict())}
    stale = client.post("/api/migration/verify/document", json=body)
    assert stale.status_code == 422
    assert stale.json()["detail"][0]["loc"] == ["evidence", "assessment_id"]
    assessment = client.post("/api/migration/plan/document", json={"project": body["project"]}).json()["assessment"]
    assert assessment["transition"]["complete"] is False
    assert any("no rollback procedure" in warning for warning in assessment["transition"]["warnings"])
    evidence.assessment_id = assessment["assessment_id"]
    verified = client.post(
        "/api/migration/verify/document", json={**body, "evidence": _json_document(evidence.as_dict())}
    )
    assert verified.status_code == 200
    assert verified.json()["evidence_pack"]["closed"] is False


def test_uploaded_document_bounds_field_errors_and_auth(client, monkeypatch):
    import cloudwright_web.middleware as middleware

    route = "/api/migration/plan/document"
    large = {"project": {"format": "yaml", "content": " " * 500_001}}
    assert client.post(route, json=large).status_code == 413
    recursive = {"project": {"format": "yaml", "content": "metadata: &metadata {reference: *metadata}"}}
    assert client.post(route, json=recursive).json()["detail"][0]["loc"] == ["project"]
    wrong = {"project": _json_document({"name": "Incomplete"})}
    result = client.post(route, json=wrong)
    assert result.status_code == 422
    assert ["project", "target"] in [error["loc"] for error in result.json()["detail"]]
    monkeypatch.setattr(middleware, "_API_KEY", "test-migration-key")
    assert client.post(route, json=large).status_code == 401
    auth = client.post(route, json=wrong, headers={"X-API-Key": "test-migration-key"})
    assert auth.status_code == 422


def test_missing_demo_uses_same_plan_and_evaluator(client: TestClient):
    complete = client.get("/api/migration/demo").json()
    response = client.get("/api/migration/demo?scenario=missing-evidence")
    assert response.status_code == 200
    demo = response.json()
    assert demo["assessment"] == complete["assessment"]
    assert demo["evidence"]["observations"] == [
        item for item in complete["evidence"]["observations"] if item["criterion_id"] != "subscriber-record-parity"
    ]
    verified = client.post("/api/migration/verify", json={"project": demo["project"], "evidence": demo["evidence"]})
    pack = demo["evidence_pack"]
    assert verified.json()["evidence_pack"] == pack
    assert (pack["closed"], pack["passed"], pack["missing"], pack["blocking_failures"]) == (False, 21, 1, 1)
    assert client.get("/api/migration/demo?scenario=complete").json() == complete


def test_migration_demo_rejects_unknown_scenario(client: TestClient):
    assert client.get("/api/migration/demo?scenario=unknown").status_code == 422


@pytest.mark.parametrize(("field", "value"), [("source", "different-job"), ("observed_at", "2019-01-01T00:00:00Z")])
def test_subscriber_observation_must_be_current_and_match_source(client: TestClient, field, value):
    project, evidence = load_demo()
    body = evidence.as_dict()
    observation = next(item for item in body["observations"] if item["criterion_id"] == "subscriber-record-parity")
    observation[field] = value
    response = client.post("/api/migration/verify", json={"project": project.as_dict(), "evidence": body})
    assert response.status_code == 200
    pack = response.json()["evidence_pack"]
    assert (pack["closed"], pack["missing"], pack["blocking_failures"]) == (False, 0, 1)
    assert [item["criterion_id"] for item in pack["results"] if not item["passed"]] == ["subscriber-record-parity"]
