"""``/api/design/stream`` and ``/api/modify/stream`` v1.4 async path.

The design SSE endpoint doesn't stream tokens (the ``architect.design`` call
is still a single sync request), but the v1.4 refactor:
1. Wraps the sync call in ``asyncio.wait_for`` so the route-level timeout
   actually unwinds (the old code awaited a bare ``to_thread`` with no
   deadline on ``/design/stream``).
2. Adds ``X-Accel-Buffering: no`` headers so the SSE event sequence reaches
   the browser without proxy buffering.
3. Emits the same event sequence as before: ``generating`` → ``generated``
   → ``costing`` → ``costed`` → ``validating`` → ``validated`` → ``done``.
"""

from __future__ import annotations

import inspect
import json
from unittest.mock import MagicMock, patch

import pytest
from cloudwright.spec import ArchSpec, Component, CostEstimate
from cloudwright_web.routers import design as design_router
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    from cloudwright_web.app import app

    return TestClient(app)


def _sample_spec() -> ArchSpec:
    return ArchSpec(
        name="X",
        version=1,
        provider="aws",
        region="us-east-1",
        components=[Component(id="c", service="lambda", provider="aws", label="L", tier=2, config={})],
        connections=[],
    )


def _sample_cost() -> CostEstimate:
    return CostEstimate(monthly_total=10.0, breakdown=[], currency="USD")


def _events(response):
    return {
        event["stage"]: event
        for event in (json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:"))
    }


@pytest.mark.parametrize("path", ["/api/design", "/api/design/stream"])
def test_design_uses_a_shipped_template_before_resolving_a_provider(client, monkeypatch, path):
    from cloudwright_web import singletons

    monkeypatch.setattr(singletons, "_architect", None)
    with patch("cloudwright.designer.get_llm", side_effect=RuntimeError("No LLM provider configured")) as provider:
        response = client.post(path, json={"description": "AWS three-tier 3-tier web app with RDS and ALB"})
    assert response.status_code == 200, response.text
    data = _events(response)["done"] if path.endswith("/stream") else response.json()
    assert data["spec"]["metadata"]["template_name"] == "3-Tier Web Application (AWS)"
    assert data["spec"]["cost_estimate"]["monthly_total"] > 0
    assert data["usage"] == {}
    provider.assert_not_called()


def test_design_stream_reports_an_architect_setup_error_in_the_event_stream(client):
    with patch("cloudwright_web.singletons.get_architect", side_effect=RuntimeError("No LLM provider configured")):
        response = client.post("/api/design/stream", json={"description": "Design a standalone batch application"})

    assert response.status_code == 200
    events = _events(response)
    assert list(events) == ["generating", "error"]
    assert events["error"]["code"] == "missing_api_key"


def test_design_stream_reports_a_missing_provider_for_nontemplate_requests(client, monkeypatch):
    from cloudwright_web import singletons

    monkeypatch.setattr(singletons, "_architect", None)
    with patch("cloudwright.designer.get_llm", side_effect=RuntimeError("No LLM provider configured")) as provider:
        response = client.post("/api/design/stream", json={"description": "Migrate our current workload to GCP"})
    stages = _events(response)
    assert response.status_code == 200
    assert stages["error"]["code"] == "missing_api_key"
    assert "done" not in stages
    provider.assert_called_once()


@pytest.mark.parametrize("path", ["/api/design", "/api/design/stream"])
def test_named_provider_excludes_templates_from_other_clouds(client, monkeypatch, path):
    from cloudwright_web import singletons

    monkeypatch.setattr(singletons, "_architect", None)
    with patch("cloudwright.designer.get_llm", side_effect=RuntimeError("No LLM provider configured")) as provider:
        response = client.post(path, json={"description": "Google Cloud three-tier 3-tier web app with RDS and ALB"})
    if path.endswith("/stream"):
        assert response.status_code == 200
        stages = _events(response)
        assert "generated" not in stages
        assert stages["error"]["code"] == "missing_api_key"
    else:
        assert response.status_code == 503, response.text
        assert response.json()["code"] == "missing_api_key"
    provider.assert_called_once()


@pytest.mark.parametrize("path", ["/api/design", "/api/design/stream"])
def test_invalid_provider_fails_request_validation(client, path):
    with patch("cloudwright_web.singletons.get_architect") as architect:
        response = client.post(path, json={"description": "Design a web app", "provider": "unsupported-cloud"})
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "provider"]
    architect.assert_not_called()


@pytest.mark.parametrize("description", ["Migrate our workload to GCP", "Compare a web app on AWS and GCP"])
def test_design_does_not_default_the_provider_for_other_intents(client, description):
    updated = _sample_spec().model_copy(update={"metadata": {"requirements": []}})
    architect = MagicMock(last_usage={})
    architect.design.return_value = updated
    with patch("cloudwright_web.singletons.get_architect", return_value=architect):
        response = client.post("/api/design", json={"description": description})
    assert response.status_code == 200, response.text
    assert "provider" not in architect.design.call_args.kwargs
    assert architect.design.call_args.args[1] is None


def test_design_stream_uses_wait_for_for_cancel_safe_timeout():
    src = inspect.getsource(design_router)
    assert "asyncio.wait_for" in src, (
        "design_stream must use asyncio.wait_for so route-level cancellation "
        "actually unwinds the SDK call (audit-2 cancel-safety)."
    )


def test_design_stream_emits_sse_headers(client):
    spec = _sample_spec()
    cost = _sample_cost()

    fake_arch = MagicMock()
    fake_arch.design.return_value = spec
    fake_arch.last_usage = {"input_tokens": 1, "output_tokens": 1}
    fake_engine = MagicMock()
    fake_engine.estimate.return_value = cost

    with patch("cloudwright_web.singletons.get_architect", return_value=fake_arch):
        with patch("cloudwright_web.singletons.get_cost_engine", return_value=fake_engine):
            resp = client.post(
                "/api/design/stream",
                json={"description": "simple lambda app"},
            )

    assert resp.status_code == 200
    assert resp.headers.get("x-accel-buffering") == "no"


def test_design_stream_full_event_sequence(client):
    spec = _sample_spec()
    cost = _sample_cost()

    fake_arch = MagicMock()
    fake_arch.design.return_value = spec
    fake_arch.last_usage = {"input_tokens": 1, "output_tokens": 1}
    fake_engine = MagicMock()
    fake_engine.estimate.return_value = cost

    with patch("cloudwright_web.singletons.get_architect", return_value=fake_arch):
        with patch("cloudwright_web.singletons.get_cost_engine", return_value=fake_engine):
            resp = client.post(
                "/api/design/stream",
                json={"description": "simple lambda app"},
            )

    lines = [ln for ln in resp.text.splitlines() if ln.startswith("data:")]
    events = [json.loads(ln[5:].strip()) for ln in lines]
    stages = [e.get("stage") for e in events]
    # The sequence may include validation events; required ones:
    assert "generating" in stages
    assert "generated" in stages
    assert "costing" in stages
    assert "costed" in stages
    assert "done" in stages


def test_modify_stream_emits_sse_headers(client):
    spec = _sample_spec()
    updated = spec
    cost = _sample_cost()

    fake_arch = MagicMock()
    fake_arch.modify.return_value = updated
    fake_arch.last_usage = {"input_tokens": 1, "output_tokens": 1}
    fake_engine = MagicMock()
    fake_engine.estimate.return_value = cost

    with patch("cloudwright_web.singletons.get_architect", return_value=fake_arch):
        with patch("cloudwright_web.singletons.get_cost_engine", return_value=fake_engine):
            resp = client.post(
                "/api/modify/stream",
                json={"spec": spec.model_dump(exclude_none=True), "instruction": "add a queue"},
            )

    assert resp.status_code == 200
    assert resp.headers.get("x-accel-buffering") == "no"


@pytest.fixture
def no_provider(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CLOUDWRIGHT_LLM_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("cloudwright_web.singletons._architect", None)


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/design/stream", {"description": "simple lambda app"}),
        ("/api/modify/stream", {"spec": _sample_spec().model_dump(exclude_none=True), "instruction": "add a queue"}),
    ],
)
def test_stream_without_provider_sends_the_setup_error(client, no_provider, path, body):
    resp = client.post(path, json=body)

    events = [json.loads(ln[5:].strip()) for ln in resp.text.splitlines() if ln.startswith("data:")]
    errors = [e["message"] for e in events if e.get("stage") == "error"]
    assert len(errors) == 1
    assert "No LLM provider configured" in errors[0]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/design/stream", {"description": "simple lambda app"}),
        ("/api/modify/stream", {"spec": _sample_spec().model_dump(exclude_none=True), "instruction": "add a queue"}),
    ],
)
@pytest.mark.parametrize("error", [ValueError("secret"), RuntimeError("secret")], ids=repr)
def test_stream_setup_error_does_not_show_its_text(client, caplog, path, body, error):
    with patch("cloudwright_web.singletons.get_architect", side_effect=error):
        resp = client.post(path, json=body)

    events = [json.loads(ln[5:].strip()) for ln in resp.text.splitlines() if ln.startswith("data:")]
    assert "secret" not in resp.text
    assert [e["message"] for e in events if e.get("stage") == "error"] == ["Internal server error"]
    assert "Architect setup failed" in caplog.text


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/design", {"description": "simple lambda app"}),
        ("/api/modify", {"spec": _sample_spec().model_dump(exclude_none=True), "instruction": "add a queue"}),
    ],
)
def test_plain_route_without_provider_answers_503(client, no_provider, path, body):
    resp = client.post(path, json=body)

    assert resp.status_code == 503
    assert resp.json()["code"] == "missing_api_key"


def test_modify_stream_drops_the_old_estimate_when_pricing_fails(client):
    # Architect.modify copies the old estimate onto the changed design.
    spec = _sample_spec().model_copy(update={"cost_estimate": _sample_cost()})
    fake_arch = MagicMock()
    fake_arch.modify.return_value = spec
    fake_arch.last_usage = {}
    fake_engine = MagicMock()
    fake_engine.estimate.side_effect = ValueError("no price")

    with patch("cloudwright_web.singletons.get_architect", return_value=fake_arch):
        with patch("cloudwright_web.singletons.get_cost_engine", return_value=fake_engine):
            resp = client.post(
                "/api/modify/stream",
                json={"spec": spec.model_dump(exclude_none=True), "instruction": "add a queue"},
            )

    events = [json.loads(ln[5:].strip()) for ln in resp.text.splitlines() if ln.startswith("data:")]
    assert events[-1]["stage"] == "done"
    assert [e["stage"] for e in events if "cost_estimate" in e.get("spec", {})] == []


def test_modify_stream_emits_modified_and_done(client):
    spec = _sample_spec()
    updated = spec
    cost = _sample_cost()

    fake_arch = MagicMock()
    fake_arch.modify.return_value = updated
    fake_arch.last_usage = {"input_tokens": 1, "output_tokens": 1}
    fake_engine = MagicMock()
    fake_engine.estimate.return_value = cost

    with patch("cloudwright_web.singletons.get_architect", return_value=fake_arch):
        with patch("cloudwright_web.singletons.get_cost_engine", return_value=fake_engine):
            resp = client.post(
                "/api/modify/stream",
                json={"spec": spec.model_dump(exclude_none=True), "instruction": "add a queue"},
            )

    lines = [ln for ln in resp.text.splitlines() if ln.startswith("data:")]
    events = [json.loads(ln[5:].strip()) for ln in lines]
    stages = [e.get("stage") for e in events]
    assert "modifying" in stages
    assert "modified" in stages
    assert "done" in stages


@pytest.mark.parametrize("has_quote", [False, True])
def test_modify_stream_preserves_the_design_assessment(client, has_quote):
    updated = _sample_spec()
    updated.metadata = {"requirements": [{"name": "budget", "status": "unknown"}]}
    updated.cost_estimate = _sample_cost() if has_quote else None
    architect = MagicMock(last_usage={})
    architect.modify.return_value = updated
    original = _sample_spec().model_copy(update={"cost_estimate": _sample_cost()})
    with (
        patch("cloudwright_web.singletons.get_architect", return_value=architect),
        patch("cloudwright_web.singletons.get_cost_engine") as price_engine,
    ):
        response = client.post("/api/modify/stream", json={"spec": original.model_dump(), "instruction": "Rename it"})
    assert response.status_code == 200
    stages = _events(response)
    assert stages["costed"]["cost_estimate"] == (updated.cost_estimate.model_dump() if has_quote else None)
    assert stages["done"]["spec"]["metadata"]["requirements"] == updated.metadata["requirements"]
    assert ("cost_estimate" in stages["done"]["spec"]) == has_quote
    price_engine.assert_not_called()


@pytest.mark.parametrize("price_available", [True, False])
def test_legacy_modify_stream_drops_the_saved_quote_before_repricing(client, price_available):
    old = _sample_cost()
    new = old.model_copy(update={"monthly_total": 25.0})
    original = _sample_spec().model_copy(update={"cost_estimate": old})
    component = original.components[0].model_copy(update={"tier": 3})
    revised = original.model_copy(update={"components": [component]})
    architect = MagicMock(last_usage={})
    architect.modify.return_value = revised
    price_engine = MagicMock()
    if price_available:
        price_engine.estimate.return_value = new
    else:
        price_engine.estimate.side_effect = RuntimeError("Fixture pricing unavailable")
    with (
        patch("cloudwright_web.singletons.get_architect", return_value=architect),
        patch("cloudwright_web.singletons.get_cost_engine", return_value=price_engine),
    ):
        response = client.post(
            "/api/modify/stream",
            json={
                "spec": original.model_dump(),
                "instruction": "Increase the function tier",
            },
        )
    assert response.status_code == 200
    stages = _events(response)
    price_engine.estimate.assert_called_once()
    assessed = price_engine.estimate.call_args.args[0]
    assert assessed.components[0].tier == 3
    assert assessed.cost_estimate is None
    assert "cost_estimate" not in stages["modified"]["spec"]
    assert stages["costed"]["cost_estimate"] == (new.model_dump() if price_available else None)
    if price_available:
        assert stages["done"]["spec"]["cost_estimate"]["monthly_total"] == new.monthly_total
    else:
        assert "cost_estimate" not in stages["done"]["spec"]


@pytest.mark.parametrize("route", ["/api/design", "/api/design/stream"])
@pytest.mark.parametrize("has_quote", [False, True])
def test_design_keeps_automatic_provider_choice_and_the_assessed_quote(client, route, has_quote):
    assessed = _sample_spec()
    assessed.provider = "gcp"
    assessed.region = "us-central1"
    assessed.metadata = {"requirements": [{"name": "budget", "status": "unknown"}]}
    assessed.cost_estimate = _sample_cost() if has_quote else None
    architect = MagicMock(last_usage={})
    architect.design.return_value = assessed

    with (
        patch("cloudwright_web.singletons.get_architect", return_value=architect),
        patch("cloudwright_web.singletons.get_cost_engine") as price_engine,
    ):
        response = client.post(route, json={"description": "Generate a GCP web service"})

    assert response.status_code == 200
    price_engine.assert_not_called()
    request = architect.design.call_args
    assert request.kwargs == {}  # The designer reads the provider from the description.
    assert request.args[1] is None

    if route.endswith("/stream"):
        events = [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]
        cost = next(event["cost_estimate"] for event in events if event["stage"] == "costed")
        spec = next(event["spec"] for event in events if event["stage"] == "done")
        assert cost == (assessed.cost_estimate.model_dump() if has_quote else None)
    else:
        spec = response.json()["spec"]
    assert spec["provider"] == "gcp"
    assert spec.get("cost_estimate") == (assessed.cost_estimate.model_dump(exclude_none=True) if has_quote else None)
