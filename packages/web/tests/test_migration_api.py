"""HTTP contract tests for read-only migration planning and evidence checks."""

from __future__ import annotations

import pytest
from cloudwright.migration.demo import load_demo
from cloudwright_web.app import app
from fastapi.testclient import TestClient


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
