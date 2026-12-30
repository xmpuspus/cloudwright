import base64
import json
from pathlib import Path

from fastapi.testclient import TestClient

FIXTURES = Path(__file__).parents[2] / "core/tests/fixtures/calm-import"


def test_web_calm_import_recovers_original_and_offers_a_mapped_projection(monkeypatch):
    from cloudwright_web.app import app

    monkeypatch.setenv("CLOUDWRIGHT_CALM_IMPORT_SCHEMA_MAP", str(FIXTURES / "mapping.json"))
    original = (FIXTURES / "signup.filled.json").read_bytes()
    client = TestClient(app)
    response = client.post(
        "/api/spec/import-calm",
        json={
            "filename": "signup.filled.json",
            "original_base64": base64.b64encode(original).decode(),
            "mapping": json.loads((FIXTURES / "sku-map.json").read_bytes()),
        },
    )
    assert response.status_code == 200, response.text
    artifacts = response.json()
    assert base64.b64decode(artifacts["original_base64"]) == original
    assert len(artifacts["spec"]["components"]) == 5
    assert len(artifacts["report"]["relationships"]) == 4
    assert len(artifacts["supported_projection"]["components"]) == 3
    pricing = client.post("/api/cost", json={"spec": artifacts["spec"], "require_known": True}).json()["estimate"]
    assert pricing["monthly_total"] == 533.09
    assert pricing["unpriced_components"] == ["conference-website", "k8s-cluster"]
    blocked = client.post("/api/export", json={"spec": artifacts["spec"], "format": "terraform"})
    assert blocked.status_code >= 400
    assert (
        client.post("/api/export", json={"spec": artifacts["supported_projection"], "format": "terraform"}).status_code
        == 200
    )


def test_web_rejects_invalid_original_encoding_without_opening_a_path():
    from cloudwright_web.app import app

    response = TestClient(app).post("/api/spec/import-calm", json={"original_base64": "invalid!"})
    assert response.status_code == 422
    assert "base64" in response.json()["detail"]


def test_web_calm_import_does_not_echo_invalid_request_values():
    from cloudwright_web.app import app

    response = TestClient(app).post(
        "/api/spec/import-calm", json={"original_base64": "invalid!", "mapping": "private mapping text"}
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "Invalid request fields: mapping"
    assert "private mapping text" not in response.text
