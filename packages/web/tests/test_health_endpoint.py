"""Tests for /api/health and /api/version (audit-fix v1.3)."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("CLOUDWRIGHT_API_KEY", "test-key")
    from cloudwright_web.app import create_app
    from fastapi.testclient import TestClient

    return TestClient(create_app())


def test_health_returns_version_and_uptime(client):
    r = client.get("/api/health", headers={"X-API-Key": "test-key"})
    # status code may be 200 or 503 depending on catalog load in test env
    body = r.json()
    assert "version" in body
    assert isinstance(body["version"], str)
    assert "uptime_s" in body
    assert isinstance(body["uptime_s"], (int, float))
    assert "catalog_loaded" in body
    assert "catalog_size" in body
    assert "llm_provider" in body
    assert "llm_model" in body


def test_health_503_when_catalog_fails(client):
    """When catalog loading fails, health returns 503 (Kubernetes readiness)."""
    with patch("cloudwright_web.singletons.get_catalog", side_effect=RuntimeError("catalog dead")):
        r = client.get("/api/health", headers={"X-API-Key": "test-key"})
        catalog = client.get("/api/health/catalog")
    assert r.status_code == 503
    body = r.json()
    assert body["catalog_loaded"] is False
    assert body["status"] == "degraded"
    assert catalog.status_code == 503
    assert catalog.json()["capabilities"] == {"generation_configured": True, "catalog_ready": False}


def test_health_503_when_no_llm_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("CLOUDWRIGHT_API_KEY", "test-key")
    from cloudwright_web.app import create_app
    from fastapi.testclient import TestClient

    c = TestClient(create_app())
    r = c.get("/api/health")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "degraded"
    assert "version" in body
    assert body["reason"] == "No LLM API key configured (ANTHROPIC_API_KEY or OPENAI_API_KEY)"
    assert body["capabilities"] == {"generation_configured": False, "catalog_ready": True}
    catalog = c.get("/api/health/catalog")
    assert catalog.status_code == 200
    assert catalog.json()["status"] == "ok"
    assert "reason" not in catalog.json()


def test_catalog_without_prices_is_not_ready(client):
    stats = {"instance_count": 5, "managed_count": 5, "pricing_count": 0}
    with patch("cloudwright_web.singletons.get_catalog") as catalog:
        catalog.return_value.get_stats.return_value = stats
        response = client.get("/api/health/catalog")
    assert response.status_code == 503
    assert response.json()["capabilities"]["catalog_ready"] is False


def test_liveness_does_not_read_the_catalog(client):
    with patch("cloudwright_web.singletons.get_catalog", side_effect=RuntimeError("catalog dead")) as catalog:
        response = client.get("/api/health/live")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    catalog.assert_not_called()


@pytest.mark.parametrize(("preferred", "other"), [("openai", "ANTHROPIC_API_KEY"), ("anthropic", "OPENAI_API_KEY")])
def test_health_follows_the_preferred_provider(client, monkeypatch, preferred, other):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("CLOUDWRIGHT_LLM_PROVIDER", preferred)
    monkeypatch.setenv(other, "placeholder")
    needed = preferred.upper() + "_API_KEY"
    monkeypatch.setenv(needed, "  ")  # A blank key is not a key.
    missing = client.get("/api/health")
    assert missing.status_code == 503
    assert missing.json()["missing_key"] == needed
    assert missing.json()["reason"] == f"No LLM API key configured ({needed})"

    monkeypatch.setenv(needed, "placeholder")
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["llm_provider"] == preferred
    assert response.json()["capabilities"]["generation_configured"] is True


def test_health_accepts_a_token_of_anthropic(client, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("CLOUDWRIGHT_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "placeholder")
    assert client.get("/api/health").json()["llm_provider"] == "anthropic"


def test_version_endpoint(client):
    r = client.get("/api/version")
    assert r.status_code == 200
    body = r.json()
    assert set(body.keys()) == {"version", "build_sha", "llm_provider", "llm_model"}
    assert isinstance(body["version"], str)


def test_version_includes_build_sha_from_env(monkeypatch):
    monkeypatch.setenv("CLOUDWRIGHT_API_KEY", "test-key")
    monkeypatch.setenv("CLOUDWRIGHT_BUILD_SHA", "abc1234")
    from cloudwright_web.app import create_app
    from fastapi.testclient import TestClient

    c = TestClient(create_app())
    r = c.get("/api/version")
    assert r.json()["build_sha"] == "abc1234"


def _is_openapi_json(response) -> bool:
    """A real OpenAPI doc is JSON whose body starts with `{"openapi"`.

    The SPA fallback (frontend index.html) returns 200 with text/html, which
    we treat as "openapi disabled" — Swagger UI cannot render against it.
    """
    if response.status_code != 200:
        return False
    if "application/json" not in response.headers.get("content-type", ""):
        return False
    return response.text.lstrip().startswith('{"openapi"')


def test_docs_disabled_in_production(monkeypatch):
    monkeypatch.setenv("CLOUDWRIGHT_ENV", "production")
    monkeypatch.delenv("CLOUDWRIGHT_DOCS_ENABLED", raising=False)
    monkeypatch.setenv("CLOUDWRIGHT_API_KEY", "test-key")
    from cloudwright_web.app import create_app
    from fastapi.testclient import TestClient

    c = TestClient(create_app())
    assert not _is_openapi_json(c.get("/openapi.json"))


def test_docs_enabled_outside_production(monkeypatch):
    monkeypatch.delenv("CLOUDWRIGHT_ENV", raising=False)
    monkeypatch.delenv("CLOUDWRIGHT_DOCS_ENABLED", raising=False)
    monkeypatch.setenv("CLOUDWRIGHT_API_KEY", "test-key")
    from cloudwright_web.app import create_app
    from fastapi.testclient import TestClient

    c = TestClient(create_app())
    assert _is_openapi_json(c.get("/openapi.json"))


def test_docs_enabled_override(monkeypatch):
    monkeypatch.setenv("CLOUDWRIGHT_ENV", "production")
    monkeypatch.setenv("CLOUDWRIGHT_DOCS_ENABLED", "true")
    monkeypatch.setenv("CLOUDWRIGHT_API_KEY", "test-key")
    from cloudwright_web.app import create_app
    from fastapi.testclient import TestClient

    c = TestClient(create_app())
    assert _is_openapi_json(c.get("/openapi.json"))
