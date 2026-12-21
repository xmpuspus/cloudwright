from __future__ import annotations

import json
from importlib.resources import files

import pytest
from cloudwright import ArchSpec
from fastapi.testclient import TestClient


@pytest.fixture
def client(monkeypatch):
    from cloudwright_web import middleware
    from cloudwright_web.app import create_app

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(middleware, "_API_KEY", None)
    return TestClient(create_app())


def test_packaged_example_opens_without_generation(client):
    template = files("cloudwright").joinpath("data", "templates", "three_tier_web.yaml")
    sample = client.get("/api/spec/example")
    assert sample.status_code == 200
    assert sample.json()["spec"] == ArchSpec.from_yaml(template.read_text(encoding="utf-8")).model_dump(mode="json")


def test_invalid_architecture_returns_a_pricing_input_error(client):
    response = client.post("/api/cost", json={"spec": {"provider": "bogus"}})
    assert response.status_code == 422, response.text
    assert response.json() == {"detail": "Invalid ArchSpec for pricing."}


@pytest.mark.parametrize("format", ["json", "yaml"])
def test_open_spec_preserves_zero_and_unknown_fields_supported_by_archspec(client, format):
    spec = ArchSpec.model_validate(client.get("/api/spec/example").json()["spec"])
    spec.connections[0].estimated_monthly_gb = 0
    spec.components[0].config["custom"] = {"enabled": False}
    content = spec.to_yaml() if format == "yaml" else spec.to_json()
    opened = client.post("/api/spec/open", json={"document": content, "format": format})
    assert opened.status_code == 200
    assert opened.json()["spec"] == spec.model_dump(mode="json")


def test_open_spec_rejects_bad_fields_duplicates_and_oversized_file(client):
    invalid = client.post("/api/spec/open", json={"document": '{"name": 42}', "format": "json"})
    assert invalid.status_code == 422
    assert "name" in invalid.json()["detail"]
    assert "42" not in invalid.text
    malformed = client.post("/api/spec/open", json={"document": "[hanging", "format": "yaml"})
    assert malformed.status_code == 422
    spec = client.get("/api/spec/example").json()["spec"]
    spec["components"].append(spec["components"][0])
    duplicates = client.post("/api/spec/open", json={"document": json.dumps(spec), "format": "json"})
    assert duplicates.status_code == 422
    assert "unique" in duplicates.json()["detail"]
    oversized = client.post("/api/spec/open", json={"document": " " * (256 * 1024 + 1), "format": "yaml"})
    assert oversized.status_code == 413


def test_open_yaml_preserves_bounded_aliases_and_rejects_recursive_metadata(client):
    receiver = "/api/spec/open"
    bounded = {"format": "yaml", "document": "name: Fixture\nmetadata: {first: &data [0, 1], second: *data}"}
    accepted = client.post(receiver, json=bounded)
    assert accepted.status_code == 200
    assert accepted.json()["spec"]["metadata"] == {"first": [0, 1], "second": [0, 1]}
    recursive = {"format": "yaml", "document": "name: Fixture\nmetadata: &metadata\n  linked: *metadata"}
    rejected = client.post(receiver, json=recursive)
    assert rejected.status_code == 422
    assert "complex" in rejected.json()["detail"]


@pytest.mark.parametrize(
    ("format", "content", "field"),
    [
        ("yaml", "name: Draft\nconstraints: {budget_monthly: .nan}", "constraints.budget_monthly"),
        ("yaml", 'name: Draft\nconstraints: {budget_monthly: "NaN"}', "constraints.budget_monthly"),
        ("json", '{"name":"Draft","constraints":{"budget_monthly":"Infinity"}}', "constraints.budget_monthly"),
        ("yaml", "name: Draft\nmetadata: {rates: [.inf]}", "metadata.rates.0"),
        ("json", '{"name":"Draft","metadata":{"rates":[-Infinity]}}', "metadata.rates.0"),
    ],
)
def test_open_spec_rejects_nonfinite_values_with_field_errors(client, format, content, field):
    rejected = client.post("/api/spec/open", json={"format": format, "document": content})
    assert rejected.status_code == 422
    assert field in rejected.json()["detail"]


@pytest.mark.parametrize(
    ("metadata", "field"),
    [
        ("{logo: !!binary /w==}", "metadata.logo"),
        ("{labels: {!!binary /w==: value}}", "metadata.labels"),
        ("{labels: !!set {!!binary /w==: null}}", "metadata.labels.0"),
    ],
)
def test_open_yaml_rejects_binary_architecture_fields(client, metadata, field):
    opened = client.post("/api/spec/open", json={"document": f"name: Demo\nmetadata: {metadata}", "format": "yaml"})
    assert opened.status_code == 422
    assert field in opened.json()["detail"]
    assert "/w==" not in opened.text


def test_canvas_prices_known_items_and_keeps_partial_cache_separate(client):
    spec = client.get("/api/spec/example").json()["spec"]
    web = next(component for component in spec["components"] if component["id"] == "web")
    web["config"]["instance_type"] = "m5.unlisted"
    permissive = client.post("/api/cost", json={"spec": spec})
    assert permissive.status_code == 200
    assert permissive.json()["estimate"]["unpriced_components"] == []
    strict = client.post("/api/cost", json={"spec": spec, "require_known": True})
    assert strict.status_code == 200
    estimate = strict.json()["estimate"]
    assert estimate["unpriced_components"] == ["web"]
    assert estimate["monthly_total"] == 435.43
    assert "web" not in {line["component_id"] for line in estimate["breakdown"]}
    reviewed = client.post("/api/review/change", json={"head": spec}).json()["review"]["cost"]["head"]
    assert reviewed["monthly_total"] is None
    assert reviewed["priced_subtotal"] == estimate["monthly_total"]
    assert reviewed["unpriced_components"] == estimate["unpriced_components"]
    assert client.post("/api/cost", json={"spec": spec}).json() == permissive.json()
    assert client.post("/api/cost", json={"spec": spec, "require_known": True}).json() == strict.json()


def test_canvas_cost_refresh_preserves_workload_assumptions_and_reassesses_budget(client):
    spec = client.get("/api/spec/example").json()["spec"]
    for connection in spec["connections"]:
        connection["estimated_monthly_gb"] = 0
    spec["connections"][0]["estimated_monthly_gb"] = None
    spec["constraints"] = {"budget_monthly": 600}
    request = {"spec": spec, "require_known": True}
    default = client.post("/api/cost", json=request)
    assert default.status_code == 200
    assert default.json()["estimate"]["monthly_total"] == 575.59
    profiled = client.post("/api/cost", json={**request, "workload_profile": "large"})
    assert profiled.status_code == 200
    assert profiled.json()["estimate"]["defaulted_transfer_connections"] == [0]
    assert profiled.json()["estimate"]["monthly_total"] > 600
    assessed = client.post("/api/cost", json={**request, "workload_profile": "large", "assess_requirements": True})
    assert assessed.status_code == 200
    assert assessed.json()["estimate"] == profiled.json()["estimate"]
    budget = next(result for result in assessed.json()["requirements"] if result["name"] == "budget")
    assert budget["status"] == "violated"
    assert budget["observed"] == profiled.json()["estimate"]["monthly_total"]
    assert client.post("/api/cost", json=request).json() == default.json()


def test_cost_reuses_the_saved_profile_and_compares_on_one_tier(client):
    from cloudwright.cost import CostEngine
    from cloudwright.spec import ArchSpec

    spec = client.get("/api/spec/example").json()["spec"]
    spec["metadata"]["workload_profile"] = "large"
    price = {
        "spec": spec,
        "pricing_tier": "reserved_1yr",
        "compare_providers": ["gcp"],
        "require_known": True,
    }
    uncached = client.post("/api/cost", json=price)
    cached = client.post("/api/cost", json=price)
    assert uncached.status_code == cached.status_code == 200
    assert uncached.json() == cached.json()
    estimate = uncached.json()["estimate"]
    engine = CostEngine()
    arch = ArchSpec.model_validate(spec)
    options = {"pricing_tier": "reserved_1yr", "workload_profile": "large", "require_known": True}
    assert estimate["monthly_total"] == engine.estimate(arch, **options).monthly_total
    expected = engine.compare_providers(arch, ["gcp"], **options)[0]
    assert uncached.json()["alternatives"][0]["monthly_total"] == expected.monthly_total
    assessed = client.post("/api/cost", json={**price, "assess_requirements": True})
    assert assessed.status_code == 200
    assert assessed.json()["estimate"]["monthly_total"] == estimate["monthly_total"]
    assert assessed.json()["estimate"]["defaulted_transfer_connections"]
    assert assessed.json()["alternatives"] == cached.json()["alternatives"]


def test_strict_alternative_exposes_its_own_partial_quote(client):
    spec = client.get("/api/spec/example").json()["spec"]
    spec["cost_estimate"] = {"monthly_total": 0.01}
    spec["components"][0]["service"] = "unknown-cloud-service"
    response = client.post("/api/cost", json={"spec": spec, "compare_providers": ["gcp"], "require_known": True})
    assert response.status_code == 200, response.text
    alternative = response.json()["alternatives"][0]
    quote = alternative["spec"]["cost_estimate"]
    assert not alternative["total_complete"]
    assert alternative["monthly_total"] is None
    assert alternative["priced_subtotal"] == quote["monthly_total"]
    assert quote["monthly_total"] != spec["cost_estimate"]["monthly_total"]
    assert spec["components"][0]["id"] in quote["unpriced_components"]


@pytest.mark.parametrize("quantity", [-1, "unpriced", None, True])
def test_invalid_quantity_is_a_client_error_for_both_pricing_routes(client, quantity):
    spec = client.get("/api/spec/example").json()["spec"]
    spec["components"][0]["config"]["count"] = quantity
    assert client.post("/api/cost", json={"spec": spec, "require_known": True}).status_code == 422
    assert client.post("/api/cost", json={"spec": spec}).status_code == 422
    assert client.post("/api/review/change", json={"head": spec}).status_code == 422


def test_cached_prices_and_validations_are_invalidated_by_the_gcp_region_override():
    from cloudwright_web.routers.cost import _SpecCache

    cache = _SpecCache()
    previous = {"provider": "gcp", "metadata": {"gcp_region": "us-central1"}}
    changed = {**previous, "metadata": {"gcp_region": "europe-west2"}}
    cache.set_cost(previous, {"region": "us-central1"})
    cache.set_validation(previous, {"passed": True})
    assert cache.get_cost(previous) == {"region": "us-central1"}
    assert cache.get_validation(previous) == {"passed": True}
    assert cache.get_cost(changed) is None and cache.get_validation(changed) is None


def test_canvas_recheck_keeps_the_requested_provider_constraint(client):
    spec = client.get("/api/spec/example").json()["spec"]
    spec["constraints"] = {"regions": ["us-east-1"]}
    spec["metadata"]["design_pricing"] = {"provider": "gcp", "pricing_tier": "on_demand", "workload_profile": None}
    response = client.post("/api/cost", json={"spec": spec, "require_known": True, "assess_requirements": True})
    assert response.status_code == 200, response.text
    region = next(row for row in response.json()["requirements"] if row["name"] == "region")
    assert region["status"] == "violated"
    assert "provider" in region["reason"]


def test_open_spec_requires_existing_api_auth(client, monkeypatch):
    from cloudwright_web import middleware

    monkeypatch.setattr(middleware, "_API_KEY", "fixture-key")
    data = {"document": "name: Fixture", "format": "yaml"}
    assert client.post("/api/spec/open", json=data).status_code == 401
    result = client.post("/api/spec/open", json=data, headers={"X-API-Key": "fixture-key"})
    assert result.status_code == 200


def test_c4_export_and_download_use_d2(client):
    spec = client.get("/api/spec/example").json()["spec"]
    payload = {"spec": spec, "format": "c4"}
    preview = client.post("/api/export", json=payload)
    download = client.post("/api/download", json=payload)
    assert preview.status_code == download.status_code == 200
    assert download.headers["Content-Disposition"] == "attachment; filename=3-tier-web-application.d2"
    assert download.text == preview.json()["content"]
    assert "# C4 Level 2" in download.text


def test_architecture_download_uses_a_utf8_filename_parameter(client):
    spec = client.get("/api/spec/example").json()["spec"]
    spec["name"] = "東京"
    response = client.post("/api/download", json={"spec": spec, "format": "yaml"})
    assert response.status_code == 200
    assert response.headers["Content-Disposition"] == (
        "attachment; filename=architecture.yaml; filename*=UTF-8''%E6%9D%B1%E4%BA%AC.yaml"
    )
    assert ArchSpec.from_yaml(response.text).name == "東京"


def test_architecture_download_reopens_alternative_configuration(client):
    spec = client.get("/api/spec/example").json()["spec"]
    authored = {"placeholder": None, "empty_list": [], "empty_map": {}, "empty_text": ""}
    spec["alternatives"] = [
        {
            "provider": "gcp",
            "spec": {
                "name": "Alternative",
                "provider": "gcp",
                "components": [
                    {"id": "web", "service": "compute_engine", "provider": "gcp", "label": "Web", "config": authored}
                ],
            },
        }
    ]
    download = client.post("/api/download", json={"spec": spec, "format": "yaml"})
    assert download.status_code == 200
    opened = client.post("/api/spec/open", json={"document": download.text, "format": "yaml"})
    assert opened.status_code == 200
    assert opened.json()["spec"]["alternatives"][0]["spec"]["components"][0]["config"] == authored


def test_architecture_download_rejects_yaml_above_the_import_byte_limit(client):
    limit = 256 * 1024
    spec = {"name": "Large design", "metadata": {"items": ["é" * 129] * 1000}}
    compact = json.dumps(spec, ensure_ascii=False, separators=(",", ":"))
    assert len(compact.encode("utf-8")) <= limit
    opened = client.post("/api/spec/open", json={"document": compact, "format": "json"})
    assert opened.status_code == 200

    yaml = ArchSpec.model_validate(spec).to_yaml()
    assert len(yaml) < limit < len(yaml.encode("utf-8"))
    reopen = client.post("/api/spec/open", json={"document": yaml, "format": "yaml"})
    assert reopen.status_code == 413
    download = client.post("/api/download", json={"spec": opened.json()["spec"], "format": "yaml"})
    assert download.status_code == 413
    assert (
        download.json()["detail"]
        == "YAML downloads must be at most 256 KiB. Reduce the architecture size and try again."
    )
    assert "Content-Disposition" not in download.headers


@pytest.mark.parametrize(
    "document",
    [
        chr(0xD800),
        'name: Fixture\nprovider: aws\nmetadata:\n  value: "\\uD800"\n',
        'name: Fixture\nprovider: aws\nmetadata:\n  "\\uD800": value\n',
    ],
)
def test_open_spec_rejects_non_utf8_document_text(client, document):
    from json import dumps

    body = dumps({"document": document, "format": "yaml"})
    response = client.post("/api/spec/open", content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert response.json()["detail"] == "Architecture files must contain valid UTF-8 text"
