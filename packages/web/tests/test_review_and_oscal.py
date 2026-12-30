"""Web surface for the v1.6.0 differentiating features: offline review and OSCAL.

Prior to this, ``cloudwright review`` (deterministic critique) and
``cloudwright compliance --oscal`` (OSCAL 1.1.2 component-definition export)
were CLI-only. These tests cover the new ``POST /api/review`` route and the
``oscal`` flag on ``POST /api/compliance``.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    from cloudwright_web.app import app

    return TestClient(app)


def _sample_spec() -> dict:
    return {
        "name": "Sample",
        "provider": "aws",
        "region": "us-east-1",
        "components": [
            {
                "id": "web",
                "service": "ec2",
                "provider": "aws",
                "label": "Web Server",
                "tier": 2,
                "description": "",
                "config": {},
            },
            {
                "id": "db",
                "service": "rds",
                "provider": "aws",
                "label": "Database",
                "tier": 3,
                "description": "",
                "config": {},
            },
        ],
    }


class TestReviewEndpoint:
    def test_review_returns_expected_keys_for_valid_spec(self, client):
        resp = client.post("/api/review", json={"spec": _sample_spec()})

        assert resp.status_code == 200
        data = resp.json()
        assert "score" in data
        assert "grade" in data
        assert "findings" in data
        assert "blocking_count" in data
        assert "summary" in data
        assert isinstance(data["findings"], list)

    def test_review_accepts_compliance_and_well_architected(self, client):
        resp = client.post(
            "/api/review",
            json={"spec": _sample_spec(), "compliance": ["hipaa"], "well_architected": True},
        )

        assert resp.status_code == 200
        data = resp.json()
        assert "findings" in data

    def test_review_bad_body_returns_structured_4xx(self, client):
        resp = client.post("/api/review", json={"spec": {"provider": "aws"}})

        assert 400 <= resp.status_code < 500
        assert resp.json()

    def test_review_missing_spec_field_returns_422(self, client):
        resp = client.post("/api/review", json={})

        assert resp.status_code == 422

    def test_review_rejects_over_component_limit(self, client):
        spec = _sample_spec()
        spec["components"] = [
            {
                "id": f"c{i}",
                "service": "lambda",
                "provider": "aws",
                "label": f"L{i}",
                "tier": 2,
                "description": "",
                "config": {},
            }
            for i in range(201)
        ]
        resp = client.post("/api/review", json={"spec": spec})

        assert resp.status_code == 422

    def test_review_works_with_no_api_key(self, client):
        """CLOUDWRIGHT_API_KEY is unset in the test env; auth must no-op."""
        resp = client.post("/api/review", json={"spec": _sample_spec()})

        assert resp.status_code != 401


class TestComplianceOscalExport:
    def test_compliance_without_oscal_flag_has_no_oscal_key(self, client):
        resp = client.post("/api/compliance", json={"spec": _sample_spec()})

        assert resp.status_code == 200
        assert "oscal" not in resp.json()

    def test_compliance_oscal_flag_returns_component_definition_shape(self, client):
        resp = client.post(
            "/api/compliance",
            json={"spec": _sample_spec(), "frameworks": ["hipaa"], "oscal": True},
        )

        assert resp.status_code == 200
        data = resp.json()
        assert "oscal" in data
        oscal_doc = data["oscal"]
        assert "component-definition" in oscal_doc
        component_def = oscal_doc["component-definition"]
        assert "uuid" in component_def
        assert "metadata" in component_def
        assert "components" in component_def

    def test_compliance_oscal_bad_body_returns_structured_4xx(self, client):
        resp = client.post(
            "/api/compliance",
            json={"spec": {"provider": "aws"}, "oscal": True},
        )

        assert 400 <= resp.status_code < 500

    def test_compliance_oscal_works_with_no_api_key(self, client):
        resp = client.post(
            "/api/compliance",
            json={"spec": _sample_spec(), "oscal": True},
        )

        assert resp.status_code != 401


class TestPairedReview:
    def test_matches_core_report(self, client):
        from cloudwright import ArchSpec
        from cloudwright.change_review import ChangeReviewOptions, review_change

        base = _sample_spec()
        head = _sample_spec()
        head["components"][0]["config"]["count"] = 4
        core = review_change(
            ArchSpec.model_validate(base), ArchSpec.model_validate(head), ChangeReviewOptions(compliance=["soc2"])
        )
        response = client.post("/api/review/change", json={"base": base, "head": head, "compliance": ["soc2"]})
        assert response.status_code == 200, response.text
        report = response.json()["review"]
        assert report["fingerprint"] == core.fingerprint
        assert report["introduced_blockers"] == core.introduced_blockers
        assert report["changes"][0]["path"] == ["web", "config", "count"]

    def test_distinguishes_missing_baseline_and_malformed_spec(self, client):
        current = client.post("/api/review/change", json={"head": _sample_spec()})
        assert current.status_code == 200, current.text
        assert current.json()["review"]["cost"]["delta_monthly"] is None
        bad = client.post("/api/review/change", json={"base": {}, "head": _sample_spec()})
        assert bad.status_code == 400


def test_paired_pricing_failure_keeps_review_evidence_and_refuses_policy(client, monkeypatch):
    from cloudwright.cost import CostEngine

    def unavailable(*args, **kwargs):
        raise RuntimeError("price unavailable")

    monkeypatch.setattr(CostEngine, "estimate", unavailable)
    proposed = _sample_spec()
    proposed["components"][0]["config"]["count"] = 4
    response = client.post(
        "/api/review/change",
        json={
            "base": _sample_spec(),
            "head": proposed,
            "requirements": ["no-introduced-blockers"],
        },
    )
    assert response.status_code == 503
    report = response.json()["review"]
    assert report["decision"] == "missing-evidence"
    assert report["cost"]["delta_monthly"] is None
    assert report["changes"][0]["path"] == ["web", "config", "count"]
    assert report["changes"][0]["after"] == 4


def test_calm_export_and_sidecar_download(client):
    response = client.post("/api/export", json={"spec": _sample_spec(), "format": "calm"})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert json.loads(payload["content"])["$schema"].endswith("/release/1.3/meta/calm.json")
    assert payload["calm_mapping"] == {"version": "1.0", "relationships": []}
    downloaded = client.post("/api/download", json={"spec": _sample_spec(), "format": "calm-map"})
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.headers["content-type"] == "application/json"
    assert downloaded.headers["content-disposition"].endswith("sample.calm-map.json")
    assert downloaded.json() == payload["calm_mapping"]


def test_calm_review_keeps_unavailable_validator_visible(client, monkeypatch, tmp_path):
    monkeypatch.setenv("CLOUDWRIGHT_CALM_BIN", str(tmp_path / "missing-calm"))
    response = client.post("/api/review/change", json={"head": _sample_spec(), "requirements": ["calm-pattern"]})
    assert response.status_code == 200, response.text
    report = response.json()["review"]
    assert report["decision"] == "missing-evidence"
    assert report["calm"]["schema"]["state"] == "unavailable"
    assert report["base"] is None


def test_calm_review_uses_host_policy_and_links_the_redirected_edge(client, monkeypatch):
    if not shutil.which(os.environ.get("CLOUDWRIGHT_CALM_BIN", "calm")):
        pytest.skip("The pinned validator is required for this integration case")
    from cloudwright import ArchSpec

    root = Path(__file__).resolve().parents[3]
    base = ArchSpec.from_file(root / "examples/change-review/base.yaml")
    proposal = base.model_copy(deep=True)
    proposal.connections[-1].source = "alb"
    approved = root / "examples" / "calm"
    monkeypatch.setenv("CLOUDWRIGHT_CALM_PATTERN_FILE", str(approved / "by-id.pattern.json"))
    monkeypatch.setenv("CLOUDWRIGHT_CALM_RELATIONSHIPS_FILE", str(approved / "by-id.relationships.json"))
    digest = "3cc53ea59b01efa48d93471c3e6d19dcc416259fb0b390bd911daffe3c2c5113"
    monkeypatch.setenv("CLOUDWRIGHT_CALM_PATTERN_SHA256", digest)
    response = client.post(
        "/api/review/change",
        json={"base": base.model_dump(), "head": proposal.model_dump(), "requirements": ["calm-pattern"]},
    )
    assert response.status_code == 200, response.text
    report = response.json()["review"]
    assert report["decision"] == "violated"
    assert report["calm"]["pattern_digest"] == digest
    assert report["calm"]["schema"]["state"] == "passed"
    assert report["calm"]["pattern"]["diagnostics"] == [
        {
            "actual": ["alb", "db"],
            "code": "relationship_endpoints_changed",
            "connection_index": 2,
            "expected": ["web", "db"],
            "subject": "database-access",
        }
    ]


@pytest.mark.parametrize(("minimum", "preferred"), [(2, "resize:web:count:2"), (4, None)])
def test_paired_review_can_rank_cost_corrections(client, minimum, preferred):
    from cloudwright import ArchSpec
    from cloudwright.alternatives import CorrectionOptions, DemandFloor, compare_corrections

    fixtures = Path(__file__).resolve().parents[3] / "examples/change-review"
    base = ArchSpec.from_file(fixtures / "base.yaml")
    head = ArchSpec.from_file(fixtures / "head-saved.yaml")
    request = {
        "budget_monthly": 600,
        "demand_floors": [{"component_id": "web", "minimum": minimum}],
        "assume_zero_transfer": True,
    }
    response = client.post(
        "/api/review/change",
        json={
            "base": base.model_dump(),
            "head": head.model_dump(),
            "compliance": ["soc2"],
            "correction_options": request,
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    expected = compare_corrections(
        head,
        CorrectionOptions(
            budget_monthly=600,
            demand_floors=[DemandFloor(component_id="web", minimum=minimum)],
            workload_profile=None,
            compliance=["soc2"],
            assume_zero_transfer=True,
        ),
        baseline=base,
    )
    assert payload["corrections"] == expected.model_dump(mode="json")
    assert payload["corrections"]["preferred_id"] == preferred
    assert payload["review"]["cost"]["delta_monthly"] == 140.16


def test_paired_review_rechecks_an_edited_copy_with_the_selected_workload(client):
    from cloudwright import ArchSpec
    from cloudwright.cost import CostEngine

    fixtures = Path(__file__).resolve().parents[3] / "examples/change-review"
    base = ArchSpec.from_file(fixtures / "base.yaml")
    head = ArchSpec.from_file(fixtures / "head-saved.yaml")
    edited = base.model_copy(deep=True)
    next(component for component in edited.components if component.id == "web").config["count"] = 3
    response = client.post(
        "/api/review/change",
        json={
            "base": base.model_dump(),
            "head": head.model_dump(),
            "pricing_tier": "reserved_1yr",
            "workload_profile": "large",
            "correction_options": {
                "budget_monthly": 3000,
                "demand_floors": [{"component_id": "web", "minimum": 2}],
                "candidates": {"edited": edited.model_dump()},
            },
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    choice = next(row for row in payload["corrections"]["candidates"] if row["id"] == "edited:edited")
    expected = CostEngine().estimate(edited, pricing_tier="reserved_1yr", workload_profile="large", require_known=True)
    assert choice["monthly_total"] == expected.monthly_total
    assert payload["corrections"]["current"]["monthly_total"] == payload["review"]["cost"]["head"]["monthly_total"]


@pytest.mark.parametrize(("index", "field", "value"), [(0, "instance_type", ["m5.large"]), (1, "storage_gb", -1)])
def test_paired_review_returns_a_client_error_for_malformed_current_price_inputs(client, index, field, value):
    head = _sample_spec()
    head["components"][index]["config"][field] = value
    response = client.post("/api/review/change", json={"base": _sample_spec(), "head": head})
    assert response.status_code == 422
    assert "review" not in response.json()


def test_paired_review_validates_azure_vm_size_before_pricing(client):
    spec = {
        "name": "Azure web",
        "provider": "azure",
        "region": "eastus",
        "components": [
            {
                "id": "web",
                "service": "virtual_machines",
                "provider": "azure",
                "label": "Web",
                "config": {"size": "Standard_B2s"},
            },
        ],
    }
    valid = client.post("/api/review/change", json={"base": spec, "head": spec})
    assert valid.status_code == 200
    assert valid.json()["review"]["cost"]["head"]["monthly_total"] > 0

    spec["components"][0]["config"]["size"] = ["Standard_B2s"]
    invalid = client.post("/api/review/change", json={"head": spec})
    assert invalid.status_code == 422
    assert invalid.json() == {"detail": "Pricing SKU values must be text."}


def test_paired_review_reads_saved_quotes_without_current_pricing_validation(client):
    spec = _sample_spec()
    spec["components"] = [
        {"id": "bucket", "service": "s3", "provider": "aws", "label": "Storage", "config": {"count": "many"}}
    ]
    spec["cost_estimate"] = {"monthly_total": 25, "region": "us-east-1", "breakdown": []}
    response = client.post("/api/review/change", json={"base": spec, "head": spec, "saved": True})
    assert response.status_code == 200, response.text
    cost = response.json()["review"]["cost"]
    assert cost["head"]["status"] == "saved"
    assert cost["delta_monthly"] == 0


@pytest.mark.parametrize(("field", "value"), [("base_sha", "short"), ("head_sha", "A" * 40), ("require", ["preview"])])
def test_paired_review_refuses_a_bad_git_id_or_an_unknown_field(client, field, value):
    response = client.post("/api/review/change", json={"head": _sample_spec(), field: value})
    assert response.status_code == 422
    assert "review" not in response.json()


def test_paired_review_says_that_a_design_is_too_large(client):
    head = _sample_spec()
    head["metadata"] = {"modules": ["x"] * 200_000}
    response = client.post("/api/review/change", json={"head": head})
    assert response.status_code == 400
    assert response.json() == {"detail": "The design is too large to compare."}


def test_paired_review_passes_each_option_to_the_report(client):
    ids = {"base_sha": "a" * 40, "head_sha": "b" * 64}
    designs = {"base": _sample_spec(), "head": _sample_spec()}
    response = client.post("/api/review/change", json={**designs, **ids, "well_architected": True})
    report = response.json()["review"]
    assert [report[side]["git_sha"] for side in ("base", "head")] == list(ids.values())
    assert any((row["after"] or row["before"])["code"].startswith("Well-Architected:") for row in report["findings"])


@pytest.mark.parametrize("side", ["base", "head"])
def test_paired_review_refuses_a_design_with_too_many_parts(client, side):
    part = {"service": "s3", "provider": "aws", "label": "Store"}
    large = {"name": "Large", "components": [{"id": f"store{number}", **part} for number in range(201)]}
    response = client.post("/api/review/change", json={"base": _sample_spec(), "head": _sample_spec(), side: large})
    assert response.status_code == 422


def test_paired_review_refuses_a_negative_saved_total(client):
    spec = _sample_spec()
    spec["cost_estimate"] = {"monthly_total": -1, "region": "us-east-1", "breakdown": []}
    response = client.post("/api/review/change", json={"head": spec, "saved": True})
    assert response.status_code == 422


def test_paired_review_needs_the_key_and_keeps_the_rate_limit(client, monkeypatch):
    from cloudwright_web import middleware

    designs = {"base": _sample_spec(), "head": _sample_spec()}
    monkeypatch.setattr(middleware, "_rate_limiter", middleware._RateLimiter(max_requests=1, window_seconds=60))
    monkeypatch.setattr(middleware, "_API_KEY", "fake-key")
    assert client.post("/api/review/change", json=designs).status_code == 401
    codes = [
        client.post("/api/review/change", json=designs, headers={"x-api-key": "fake-key"}).status_code for _ in "ab"
    ]
    assert codes == [200, 429]


def test_paired_review_names_two_parts_with_one_id(client):
    head = _sample_spec()
    head["components"].append(head["components"][0])
    response = client.post("/api/review/change", json={"head": head})
    assert response.status_code == 400
    assert response.json() == {"detail": "Duplicate component IDs prevent comparison."}


def test_paired_review_returns_the_report_of_a_violated_policy(client):
    from pathlib import Path

    from cloudwright import ArchSpec

    folder = Path(__file__).parents[3] / "examples/change-review"
    base, head = (
        ArchSpec.from_file(folder / f"{name}.yaml").model_dump(mode="json")
        for name in ("with-controls", "with-logging")
    )
    policy = {"compliance": ["soc2"], "requirements": ["no-introduced-blockers"]}
    response = client.post("/api/review/change", json={"base": base, "head": head, **policy})
    assert response.status_code == 200, response.text
    assert response.json()["review"]["decision"] == "violated"
