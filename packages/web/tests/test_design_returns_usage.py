"""/api/design and /api/modify must surface LLM usage in the response.

Pre-fix: only /api/chat returned usage; design and modify dropped it. UI
clients had no way to surface tokens or cost for those endpoints.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import MagicMock, patch

import pytest
from cloudwright.spec import CostEstimate
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    from cloudwright_web.app import app

    return TestClient(app)


def _make_spec():
    from cloudwright.spec import ArchSpec, Component, Connection

    return ArchSpec(
        name="Test App",
        provider="aws",
        region="us-east-1",
        components=[
            Component(id="web", service="ec2", provider="aws", label="Web", tier=2, config={}),
            Component(id="db", service="rds", provider="aws", label="DB", tier=3, config={}),
        ],
        connections=[Connection(source="web", target="db", label="SQL")],
    )


@pytest.mark.parametrize(
    ("first_path", "second_path"),
    [
        ("/api/design", "/api/design"),
        ("/api/design/stream", "/api/design/stream"),
        ("/api/design", "/api/design/stream"),
        ("/api/modify", "/api/modify"),
        ("/api/modify/stream", "/api/modify/stream"),
    ],
)
def test_concurrent_requests_keep_their_own_usage(first_path, second_path):
    from cloudwright_web.app import app

    concurrent = Barrier(2)

    class Architect:
        def design(self, description, constraints, **options):
            return self.respond(description)

        def modify(self, spec, instruction):
            return self.respond(instruction)

        def respond(self, description):
            tokens = 100 if "first" in description else 200
            self.last_usage = {"input_tokens": tokens}
            concurrent.wait(timeout=10)
            return _make_spec().model_copy(update={"metadata": {"requirements": []}})

    def run(path, description):
        if "/modify" in path:
            payload = {"spec": _make_spec().model_dump(), "instruction": description}
        else:
            payload = {"description": description}
        with TestClient(app) as client:
            response = client.post(path, json=payload)
        assert response.status_code == 200, response.text
        if path.endswith("/stream"):
            events = (json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:"))
            return next(event for event in events if event["stage"] == "done")["usage"]
        return response.json()["usage"]

    with patch("cloudwright_web.singletons.get_architect", return_value=Architect()), ThreadPoolExecutor(2) as pool:
        first = pool.submit(run, first_path, "Change the first web app")
        second = pool.submit(run, second_path, "Change the second web app")
        assert first.result(timeout=20) == {"input_tokens": 100}
        assert second.result(timeout=20) == {"input_tokens": 200}


@pytest.mark.parametrize("available", [True, False])
def test_modify_refreshes_a_legacy_quote_or_reports_unknown(client, available):
    old = CostEstimate(monthly_total=100, breakdown=[], currency="USD")
    new = old.model_copy(update={"monthly_total": 150})
    original = _make_spec().model_copy(update={"cost_estimate": old})
    updated_component = original.components[0].model_copy(update={"tier": 3})
    changed = original.model_copy(update={"components": [updated_component, original.components[1]]})
    architect = MagicMock(last_usage={})
    architect.modify.return_value = changed
    cost_engine = MagicMock()
    if available:
        cost_engine.estimate.return_value = new
    else:
        cost_engine.estimate.side_effect = RuntimeError("Fixture pricing unavailable")
    with (
        patch("cloudwright_web.singletons.get_architect", return_value=architect),
        patch("cloudwright_web.singletons.get_cost_engine", return_value=cost_engine),
    ):
        response = client.post("/api/modify", json={"spec": original.model_dump(), "instruction": "Raise the web tier"})
    assert response.status_code == 200, response.text
    cost_engine.estimate.assert_called_once()
    checked = cost_engine.estimate.call_args.args[0]
    assert checked.components[0].tier == 3
    assert checked.cost_estimate is None
    if available:
        assert response.json()["spec"]["cost_estimate"]["monthly_total"] == 150
    else:
        assert "cost_estimate" not in response.json()["spec"]


@pytest.mark.parametrize("available", [True, False])
def test_modify_preserves_an_assessed_quote_or_explicitly_unknown_total(client, available):
    old = CostEstimate(monthly_total=100, breakdown=[], currency="USD")
    original = _make_spec().model_copy(update={"cost_estimate": old})
    assessed = original.model_copy(
        update={
            "metadata": {"requirements": [{"name": "budget", "status": "unknown"}]},
            "cost_estimate": old.model_copy(update={"monthly_total": 150}) if available else None,
        }
    )
    architect = MagicMock(last_usage={})
    architect.modify.return_value = assessed
    with (
        patch("cloudwright_web.singletons.get_architect", return_value=architect),
        patch("cloudwright_web.singletons.get_cost_engine") as cost_engine,
    ):
        response = client.post("/api/modify", json={"spec": original.model_dump(), "instruction": "Raise the web tier"})
    assert response.status_code == 200, response.text
    cost_engine.assert_not_called()
    assert response.json()["spec"]["metadata"] == assessed.metadata
    assert response.json()["spec"].get("cost_estimate") == (
        assessed.cost_estimate.model_dump(exclude_none=True) if available else None
    )


class TestDesignReturnsUsage:
    def test_design_response_includes_usage_field(self, client):
        spec = _make_spec()
        architect = MagicMock()
        architect.design.return_value = spec
        architect.last_usage = {
            "model": "claude-sonnet-4-6",
            "input_tokens": 500,
            "output_tokens": 200,
            "cached_tokens": 0,
            "cost_usd": 0.0045,
            "latency_ms": 1234,
        }

        with patch("cloudwright_web.singletons.get_architect", return_value=architect):
            resp = client.post(
                "/api/design",
                json={"description": "3-tier web app on AWS", "provider": "aws", "region": "us-east-1"},
            )

        call = architect.design.call_args
        assert call.kwargs["provider"] == "aws"
        assert call.args[1].regions == ["us-east-1"]
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "usage" in data
        usage = data["usage"]
        assert usage["model"] == "claude-sonnet-4-6"
        assert usage["input_tokens"] == 500
        assert usage["output_tokens"] == 200
        assert usage["cost_usd"] == 0.0045

    def test_modify_response_includes_usage_field(self, client):
        original = _make_spec()
        modified = original
        architect = MagicMock()
        architect.modify.return_value = modified
        architect.last_usage = {
            "model": "claude-haiku-4-5-20251001",
            "input_tokens": 100,
            "output_tokens": 50,
            "cached_tokens": 80,
            "cost_usd": 0.00028,
            "latency_ms": 400,
        }

        with patch("cloudwright_web.singletons.get_architect", return_value=architect):
            resp = client.post(
                "/api/modify",
                json={"spec": original.model_dump(exclude_none=True), "instruction": "add a cache layer"},
            )

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "usage" in data
        # Haiku model surfaces — and the cost is the cheap rate, not Sonnet's.
        assert data["usage"]["model"].startswith("claude-haiku")
        assert data["usage"]["cost_usd"] == 0.00028

    def test_design_usage_empty_when_unavailable(self, client):
        """Backwards-compat: if architect.last_usage is empty (e.g. template
        match path), the response still includes the field but as {}."""
        spec = _make_spec()
        architect = MagicMock()
        architect.design.return_value = spec
        architect.last_usage = {}

        with patch("cloudwright_web.singletons.get_architect", return_value=architect):
            resp = client.post(
                "/api/design",
                json={"description": "3-tier web app on AWS", "provider": "aws", "region": "us-east-1"},
            )

        assert resp.status_code == 200
        assert resp.json()["usage"] == {}
