"""Backend API tests for Cloudwright FastAPI app."""

import json
import os
import sys
from pathlib import Path

import pytest

# Add the web package to path so we can import cloudwright_web.app
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

HAS_LLM = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("OPENAI_API_KEY"))
skip_no_llm = pytest.mark.skipif(not HAS_LLM, reason="No LLM API key available")


@pytest.fixture
def client():
    from cloudwright_web.app import app
    from fastapi.testclient import TestClient

    return TestClient(app)


@pytest.fixture
def sample_spec():
    """A minimal valid spec as dict for API payloads."""
    return {
        "name": "Test App",
        "version": 1,
        "provider": "aws",
        "region": "us-east-1",
        "components": [
            {
                "id": "web",
                "service": "ec2",
                "provider": "aws",
                "label": "Web Server",
                "description": "Application server",
                "tier": 2,
                "config": {"instance_type": "m5.large"},
            },
            {
                "id": "db",
                "service": "rds",
                "provider": "aws",
                "label": "Database",
                "description": "PostgreSQL",
                "tier": 3,
                "config": {"engine": "postgres", "instance_class": "db.r5.large", "multi_az": True},
            },
        ],
        "connections": [
            {"source": "web", "target": "db", "label": "SQL", "protocol": "TCP", "port": 5432},
        ],
    }


@pytest.fixture
def serverless_spec():
    return {
        "name": "Serverless API",
        "version": 1,
        "provider": "aws",
        "region": "us-east-1",
        "components": [
            {"id": "api", "service": "api_gateway", "provider": "aws", "label": "API GW", "tier": 0, "config": {}},
            {
                "id": "fn",
                "service": "lambda",
                "provider": "aws",
                "label": "Handler",
                "tier": 2,
                "config": {"memory_mb": 512},
            },
            {"id": "table", "service": "dynamodb", "provider": "aws", "label": "DynamoDB", "tier": 3, "config": {}},
        ],
        "connections": [
            {"source": "api", "target": "fn"},
            {"source": "fn", "target": "table"},
        ],
    }


# Health


class TestHealth:
    @pytest.mark.parametrize("env_key", ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"])
    def test_health_returns_ok_with_llm_key(self, client, env_key, monkeypatch):
        monkeypatch.setenv(env_key, "test-key")
        resp = client.get("/api/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"

    def test_health_returns_503_without_llm_key(self, client, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        resp = client.get("/api/health")
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "degraded"

    def test_health_has_catalog(self, client, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
        resp = client.get("/api/health")
        data = resp.json()
        assert "catalog_loaded" in data


# Cost


class TestCostAPI:
    def test_cost_basic(self, client, sample_spec):
        resp = client.post("/api/cost", json={"spec": sample_spec})
        assert resp.status_code == 200
        data = resp.json()
        assert "estimate" in data
        assert data["estimate"]["monthly_total"] > 0
        assert len(data["estimate"]["breakdown"]) == 2

    def test_cost_with_comparison(self, client, sample_spec):
        resp = client.post("/api/cost", json={"spec": sample_spec, "compare_providers": ["GCP"]})
        assert resp.status_code == 200
        data = resp.json()
        assert "estimate" in data
        assert "alternatives" in data
        assert data["alternatives"][0]["provider"] == "gcp"

    def test_cost_rejects_an_unsupported_comparison_provider(self, client, sample_spec):
        response = client.post("/api/cost", json={"spec": sample_spec, "compare_providers": ["other"]})
        assert response.status_code == 422

    def test_cost_returns_a_structured_error_for_an_overflowing_quote(self, client, sample_spec):
        sample_spec["components"][0]["config"]["count"] = 1e308
        for _ in range(2):
            response = client.post("/api/cost", json={"spec": sample_spec})
            assert response.status_code == 422
            assert "supported estimate range" in response.json()["detail"]
        sample_spec["components"][0].update(
            service="lambda", config={"monthly_requests": 10**160, "avg_duration_ms": 10**160}
        )
        response = client.post("/api/cost", json={"spec": sample_spec})
        assert response.status_code == 422
        assert "supported estimate range" in response.json()["detail"]

    @pytest.mark.parametrize(
        ("service", "config", "reason"),
        [
            ("gke", {"node_count": 1.5}, "GKE node count must be a whole number, zero or more."),
            ("cloud_sql", {"storage_gb": 10.5}, "Cloud SQL storage in GB must be a whole number, zero or more."),
            ("cloud_sql", {"availability_type": "GLOBAL"}, "Cloud SQL availability_type must be ZONAL or REGIONAL."),
            ("compute_engine", {"count": 1.5}, "VM count must be a whole number, zero or more."),
        ],
    )
    def test_cost_says_which_value_the_exporters_refuse(self, client, sample_spec, service, config, reason):
        sample_spec.update(provider="gcp", region="us-central1", connections=[])
        sample_spec["components"] = [
            {"id": "part", "provider": "gcp", "service": service, "label": "Part", "config": config}
        ]
        response = client.post("/api/cost", json={"spec": sample_spec})
        assert response.status_code == 422
        assert response.json()["detail"] == f"{reason} Check part."

    def test_cost_comparison_says_which_value_pricing_refuses(self, client, sample_spec):
        # Only the Google alternative reads this value.
        sample_spec["components"][1]["config"] = {"engine": "postgres", "availability_type": "GLOBAL"}
        response = client.post("/api/cost", json={"spec": sample_spec, "compare_providers": ["gcp"]})
        assert response.status_code == 422
        part = sample_spec["components"][1]["id"]
        assert response.json()["detail"] == f"Cloud SQL availability_type must be ZONAL or REGIONAL. Check {part}."

    @pytest.mark.parametrize(
        ("service", "config"),
        [
            ("cloud_sql", {"tier": ["a"]}),
            ("compute_engine", {"machine_type": {"a": 1}}),
            ("memorystore", {"node_type": 10**30}),
        ],
    )
    def test_cost_leaves_a_part_without_a_readable_name_unpriced(self, client, sample_spec, service, config):
        sample_spec.update(provider="gcp", region="us-central1", connections=[])
        sample_spec["components"] = [
            {"id": "part", "provider": "gcp", "service": service, "label": "Part", "config": config}
        ]
        response = client.post("/api/cost", json={"spec": sample_spec, "compare_providers": ["aws"]})
        assert response.status_code == 200
        assert response.json()["estimate"]["unpriced_components"] == ["part"]

    @pytest.mark.parametrize("engine", [True, 5, ["postgres"], None])
    def test_cost_prices_a_component_whose_engine_is_not_text(self, client, sample_spec, engine):
        sample_spec["components"][1]["config"]["engine"] = engine
        assert client.post("/api/cost", json={"spec": sample_spec}).status_code == 200

    def test_cost_keeps_the_text_of_an_unexpected_error(self, client, sample_spec, monkeypatch):
        from cloudwright.cost import CostEngine

        def fail(*args, **kwargs):
            raise ValueError("internal detail")

        monkeypatch.setattr(CostEngine, "estimate", fail)
        sample_spec["name"] = "Unexpected pricing error"
        response = client.post("/api/cost", json={"spec": sample_spec})
        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"

    @pytest.mark.parametrize("route", ["/api/export", "/api/download"])
    @pytest.mark.parametrize(
        ("service", "config", "reason"),
        [
            ("gke", {"node_count": 1.5}, "GKE node count must be a whole number, zero or more. Check part."),
            (
                "cloud_sql",
                {"storage_gb": 10.5},
                "Cloud SQL storage in GB must be a whole number, zero or more. Check part.",
            ),
            (
                "cloud_sql",
                {"availability_type": "GLOBAL"},
                "Cloud SQL availability_type must be ZONAL or REGIONAL. Check part.",
            ),
            ("compute_engine", {"count": 1.5}, "VM count must be a whole number, zero or more. Check part."),
            ("compute_engine", {"count": 10**60}, "The VM count leaves no room for unique replica names. Check part."),
            (
                "gke",
                {"notes": "Build & test"},
                "Config field 'component[part].config.notes' contains dangerous characters: 'Build & test'. "
                "Values must not contain shell metacharacters (;|&`$()${}).",
            ),
            (
                "gke",
                {"notes": ["a;b"]},
                "Config field component[part].config.notes[0] contains dangerous characters: 'a;b'.",
            ),
        ],
    )
    def test_export_says_which_value_it_refuses(self, client, sample_spec, route, service, config, reason):
        sample_spec.update(provider="gcp", region="us-central1", connections=[])
        sample_spec["components"] = [
            {"id": "part", "provider": "gcp", "service": service, "label": "Part", "config": config}
        ]
        response = client.post(route, json={"spec": sample_spec, "format": "terraform"})
        assert response.status_code == 422
        assert response.json()["detail"] == reason

    @pytest.mark.parametrize("route", ["/api/export", "/api/download"])
    def test_export_can_repeat_a_key_with_half_of_a_surrogate_pair(self, client, sample_spec, route):
        sample_spec["components"][0]["config"] = {"\ud800": ["a;b"]}
        body = json.dumps({"spec": sample_spec, "format": "terraform"})
        response = client.post(route, content=body, headers={"Content-Type": "application/json"})
        assert response.status_code == 422
        assert "\\ud800[0] contains dangerous characters" in response.json()["detail"]

    @pytest.mark.parametrize("route", ["/api/export", "/api/download"])
    def test_export_refuses_a_design_that_does_not_fit_the_schema(self, client, sample_spec, route):
        sample_spec["connections"][0]["estimated_monthly_gb"] = -1
        response = client.post(route, json={"spec": sample_spec, "format": "terraform"})
        assert response.status_code == 422
        assert response.json()["detail"] == "Invalid ArchSpec for export."

    def test_cost_names_the_quantity_that_it_refuses(self, client, sample_spec):
        sample_spec["components"][1]["config"]["storage_gb"] = -1
        response = client.post("/api/cost", json={"spec": sample_spec})
        assert response.status_code == 422
        part = sample_spec["components"][1]["id"]
        assert response.json()["detail"].endswith(f"Check storage_gb of {part}.")

    @pytest.mark.parametrize("route", ["/api/export", "/api/download"])
    def test_export_keeps_the_text_of_an_unexpected_error(self, client, sample_spec, monkeypatch, route):
        import cloudwright_web.routers.export as routes

        def fail(*args, **kwargs):
            raise ValueError("internal detail")

        monkeypatch.setattr(routes, "export_spec", fail)
        response = client.post(route, json={"spec": sample_spec, "format": "terraform"})
        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"

    def test_cost_cache_uses_the_pricing_location_from_metadata(self, client, sample_spec):
        sample_spec.update(provider="gcp", region="us-central1", components=[], connections=[])
        sample_spec["metadata"] = {"gcp_region": "europe-west1"}
        first = client.post("/api/cost", json={"spec": sample_spec})
        sample_spec["metadata"] = {"gcp_region": "europe-west2"}
        second = client.post("/api/cost", json={"spec": sample_spec})
        assert first.status_code == second.status_code == 200
        assert first.json()["estimate"]["region"] == "europe-west1"
        assert second.json()["estimate"]["region"] == "europe-west2"

    def test_gcp_cost_cache_distinguishes_profile_defaults_from_authored_quantities(self, client, sample_spec):
        from cloudwright.cost import CostEngine
        from cloudwright.spec import ArchSpec

        sample_spec.update(
            provider="gcp", region="us-central1", connections=[], metadata={"gcp_region": "europe-west1"}
        )
        sample_spec["components"] = [
            {
                "id": "vm",
                "provider": "gcp",
                "service": "compute_engine",
                "label": "VM",
                "tier": 2,
                "config": {"machine_type": "e2-medium"},
            }
        ]
        saved = (
            CostEngine().price(ArchSpec.model_validate(sample_spec), workload_profile="medium").model_dump(mode="json")
        )
        from_profile = client.post("/api/cost", json={"spec": saved, "workload_profile": "large"})
        saved["metadata"] = sample_spec["metadata"]
        authored = client.post("/api/cost", json={"spec": saved, "workload_profile": "large"})

        assert from_profile.status_code == authored.status_code == 200
        large_total = from_profile.json()["estimate"]["monthly_total"]
        medium_total = authored.json()["estimate"]["monthly_total"]
        assert medium_total > 0
        assert large_total == pytest.approx(2 * medium_total, abs=0.02)

    def test_cost_serverless(self, client, serverless_spec):
        resp = client.post("/api/cost", json={"spec": serverless_spec})
        assert resp.status_code == 200
        data = resp.json()
        assert data["estimate"]["monthly_total"] > 0

    def test_cost_minimal_spec(self, client):
        # Pydantic fills defaults for missing fields, so a minimal dict is valid
        resp = client.post(
            "/api/cost",
            json={
                "spec": {
                    "name": "Minimal",
                    "provider": "aws",
                    "region": "us-east-1",
                    "components": [],
                    "connections": [],
                }
            },
        )
        assert resp.status_code == 200
        assert resp.json()["estimate"]["monthly_total"] == 0

    def test_cost_empty_components(self, client):
        spec = {
            "name": "Empty",
            "provider": "aws",
            "region": "us-east-1",
            "components": [],
            "connections": [],
        }
        resp = client.post("/api/cost", json={"spec": spec})
        assert resp.status_code == 200
        data = resp.json()
        assert data["estimate"]["monthly_total"] == 0

    def test_cost_multi_cloud_comparison(self, client, sample_spec):
        resp = client.post("/api/cost", json={"spec": sample_spec, "compare_providers": ["gcp", "azure"]})
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["alternatives"]) == 2
        for alt, region in zip(data["alternatives"], ("us-central1", "eastus"), strict=True):
            assert alt["monthly_total"] > 0
            assert not alt["total_complete"]
            assert alt["priced_subtotal"] == alt["monthly_total"]
            assert alt["spec"]["region"] == alt["spec"]["cost_estimate"]["region"] == region

        strict = client.post(
            "/api/cost", json={"spec": sample_spec, "compare_providers": ["gcp", "azure"], "require_known": True}
        )
        assert strict.status_code == 200
        for alt in strict.json()["alternatives"]:
            assert alt["monthly_total"] is None
            assert not alt["total_complete"]
            assert alt["priced_subtotal"] > 0


# Validate


class TestValidateAPI:
    def test_validate_hipaa(self, client, sample_spec):
        resp = client.post("/api/validate", json={"spec": sample_spec, "compliance": ["hipaa"]})
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["results"]) == 1
        assert data["results"][0]["framework"] == "HIPAA"

    def test_validate_multiple_frameworks(self, client, sample_spec):
        resp = client.post(
            "/api/validate",
            json={
                "spec": sample_spec,
                "compliance": ["hipaa", "pci-dss", "soc2"],
                "well_architected": True,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        frameworks = {r["framework"] for r in data["results"]}
        assert "HIPAA" in frameworks
        assert "Well-Architected" in frameworks

    def test_validate_well_architected_only(self, client, sample_spec):
        resp = client.post("/api/validate", json={"spec": sample_spec, "well_architected": True})
        assert resp.status_code == 200
        data = resp.json()
        assert any(r["framework"] == "Well-Architected" for r in data["results"])

    def test_validate_lists_a_framework_without_checks(self, client, sample_spec):
        sample_spec["name"] = "Uncovered framework"
        body = {"spec": sample_spec, "compliance": ["SOC-2", "iso27001"]}
        for _ in range(2):  # The second answer comes from the cache.
            data = client.post("/api/validate", json=body).json()
            assert [row["framework"] for row in data["results"]] == ["SOC 2"]
            assert data["not_covered"] == ["ISO27001"]

    def test_validate_does_not_mix_two_lists_in_the_cache(self, client, sample_spec):
        sample_spec["name"] = "Two lists"
        first = client.post("/api/validate", json={"spec": sample_spec, "compliance": ["PCI", "SOC-2"]}).json()
        second = client.post("/api/validate", json={"spec": sample_spec, "compliance": ["PCI,SOC-2"]}).json()
        assert len(first["results"]) == 2
        assert second["results"] == [] and second["not_covered"] == ["PCI,SOC-2"]

    def test_validate_no_frameworks(self, client, sample_spec):
        resp = client.post("/api/validate", json={"spec": sample_spec})
        assert resp.status_code == 200


# Export


class TestExportAPI:
    def test_export_terraform(self, client, sample_spec):
        resp = client.post("/api/export", json={"spec": sample_spec, "format": "terraform"})
        assert resp.status_code == 200
        data = resp.json()
        assert "resource" in data["content"].lower() or "terraform" in data["content"].lower()

    def test_export_cloudformation(self, client, sample_spec):
        resp = client.post("/api/export", json={"spec": sample_spec, "format": "cloudformation"})
        assert resp.status_code == 200
        assert "AWSTemplateFormatVersion" in resp.json()["content"]

    def test_export_mermaid(self, client, sample_spec):
        resp = client.post("/api/export", json={"spec": sample_spec, "format": "mermaid"})
        assert resp.status_code == 200
        assert "flowchart" in resp.json()["content"].lower()

    def test_export_sbom(self, client, sample_spec):
        resp = client.post("/api/export", json={"spec": sample_spec, "format": "sbom"})
        assert resp.status_code == 200
        data = json.loads(resp.json()["content"])
        assert data["bomFormat"] == "CycloneDX"

    def test_export_aibom(self, client, sample_spec):
        resp = client.post("/api/export", json={"spec": sample_spec, "format": "aibom"})
        assert resp.status_code == 200
        data = json.loads(resp.json()["content"])
        assert "aiComponents" in data

    def test_export_invalid_format(self, client, sample_spec):
        resp = client.post("/api/export", json={"spec": sample_spec, "format": "banana"})
        assert resp.status_code == 400

    def test_export_all_formats(self, client, sample_spec):
        for fmt in ["terraform", "cloudformation", "mermaid", "sbom", "aibom"]:
            resp = client.post("/api/export", json={"spec": sample_spec, "format": fmt})
            assert resp.status_code == 200, f"Export {fmt} failed: {resp.text}"
            assert resp.json()["content"], f"Empty content for {fmt}"


# Diff


class TestDiffAPI:
    def test_diff_identical(self, client, sample_spec):
        resp = client.post("/api/diff", json={"old_spec": sample_spec, "new_spec": sample_spec})
        assert resp.status_code == 200
        data = resp.json()["diff"]
        assert len(data["added"]) == 0
        assert len(data["removed"]) == 0

    def test_diff_added_component(self, client, sample_spec):
        new_spec = dict(sample_spec)
        new_spec["components"] = list(sample_spec["components"]) + [
            {"id": "cache", "service": "elasticache", "provider": "aws", "label": "Cache", "tier": 3, "config": {}},
        ]
        resp = client.post("/api/diff", json={"old_spec": sample_spec, "new_spec": new_spec})
        assert resp.status_code == 200
        data = resp.json()["diff"]
        assert len(data["added"]) == 1

    def test_diff_removed_component(self, client, sample_spec):
        new_spec = dict(sample_spec)
        new_spec["components"] = [sample_spec["components"][0]]  # only keep web
        # Remove connections referencing the removed component
        remaining_ids = {c["id"] for c in new_spec["components"]}
        new_spec["connections"] = [
            c for c in new_spec.get("connections", []) if c["source"] in remaining_ids and c["target"] in remaining_ids
        ]
        resp = client.post("/api/diff", json={"old_spec": sample_spec, "new_spec": new_spec})
        assert resp.status_code == 200
        data = resp.json()["diff"]
        assert len(data["removed"]) == 1

    def test_diff_between_architectures(self, client, sample_spec, serverless_spec):
        resp = client.post("/api/diff", json={"old_spec": sample_spec, "new_spec": serverless_spec})
        assert resp.status_code == 200
        data = resp.json()["diff"]
        total = len(data["added"]) + len(data["removed"]) + len(data["changed"])
        assert total > 0


# Catalog


class TestCatalogAPI:
    def test_catalog_search_query(self, client):
        resp = client.post("/api/catalog/search", json={"query": "m5"})
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["instances"]) > 0

    def test_catalog_search_by_provider(self, client):
        resp = client.post("/api/catalog/search", json={"provider": "gcp"})
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["instances"]) > 0

    def test_catalog_search_by_vcpus(self, client):
        resp = client.post("/api/catalog/search", json={"vcpus": 4})
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["instances"]) > 0
        for inst in data["instances"]:
            assert inst["vcpus"] == 4

    def test_catalog_search_by_memory(self, client):
        resp = client.post("/api/catalog/search", json={"memory_gb": 16})
        assert resp.status_code == 200
        assert len(resp.json()["instances"]) > 0

    def test_catalog_search_with_limit(self, client):
        resp = client.post("/api/catalog/search", json={"query": "m5", "limit": 3})
        assert resp.status_code == 200
        assert len(resp.json()["instances"]) <= 3

    def test_catalog_search_no_results(self, client):
        resp = client.post("/api/catalog/search", json={"query": "nonexistent_instance_xyz123"})
        assert resp.status_code == 200
        assert len(resp.json()["instances"]) == 0

    def test_catalog_compare(self, client):
        resp = client.post("/api/catalog/compare", json={"instance_names": ["m5.xlarge", "n2-standard-4"]})
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["comparison"]) == 2


# Design (LLM-dependent)


@skip_no_llm
class TestDesignAPI:
    @pytest.mark.timeout(60)
    def test_design_basic(self, client):
        resp = client.post(
            "/api/design",
            json={
                "description": "Simple web app with EC2 and RDS on AWS",
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "spec" in data
        assert "yaml" in data
        assert len(data["spec"]["components"]) >= 2

    @pytest.mark.timeout(60)
    def test_design_with_constraints(self, client):
        resp = client.post(
            "/api/design",
            json={
                "description": "Healthcare app on AWS",
                "compliance": ["hipaa"],
                "budget_monthly": 500.0,
            },
        )
        assert resp.status_code == 200
        assert len(resp.json()["spec"]["components"]) >= 2

    @pytest.mark.timeout(60)
    def test_design_gcp(self, client):
        resp = client.post(
            "/api/design",
            json={
                "description": "API backend on GCP with Cloud Run and Firestore",
                "provider": "gcp",
                "region": "us-central1",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["spec"]["provider"] == "gcp"

    def test_design_too_short(self, client):
        resp = client.post("/api/design", json={"description": "ab"})
        assert resp.status_code == 422  # validation error

    @pytest.mark.timeout(120)
    def test_modify(self, client, sample_spec):
        resp = client.post(
            "/api/modify",
            json={
                "spec": sample_spec,
                "instruction": "Add an ElastiCache Redis cluster",
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["spec"]["components"]) >= 2

    @pytest.mark.timeout(60)
    def test_chat(self, client):
        resp = client.post(
            "/api/chat",
            json={
                "message": "Design a simple blog on AWS with EC2 and RDS",
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "reply" in data
        assert "spec" in data


# Integration: Design -> Cost -> Validate -> Export


@skip_no_llm
class TestFullPipelineAPI:
    @pytest.mark.timeout(120)
    def test_design_cost_validate_export(self, client):
        # Design
        resp = client.post(
            "/api/design",
            json={
                "description": "3-tier web app on AWS with ALB, EC2, and RDS PostgreSQL",
            },
        )
        assert resp.status_code == 200
        spec = resp.json()["spec"]

        # Cost
        resp = client.post("/api/cost", json={"spec": spec})
        assert resp.status_code == 200
        assert resp.json()["estimate"]["monthly_total"] > 0

        # Validate
        resp = client.post(
            "/api/validate",
            json={
                "spec": spec,
                "compliance": ["hipaa"],
                "well_architected": True,
            },
        )
        assert resp.status_code == 200
        assert len(resp.json()["results"]) >= 2

        # Export all formats
        for fmt in ["terraform", "cloudformation", "mermaid", "sbom", "aibom"]:
            resp = client.post("/api/export", json={"spec": spec, "format": fmt})
            assert resp.status_code == 200, f"Export {fmt} failed"
