from datetime import UTC, datetime

from cloudwright.history import HistoryEvent, HistoryInputs, architecture_digest
from cloudwright.spec import ArchSpec
from cloudwright_web import middleware
from cloudwright_web.app import app
from fastapi.testclient import TestClient


def test_history_routes_use_the_configured_project_and_omit_design_bytes(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUDWRIGHT_HISTORY_DATABASE", str(tmp_path / "history.db"))
    monkeypatch.setenv("CLOUDWRIGHT_HISTORY_PROJECT", "approved")
    monkeypatch.setattr(middleware, "_API_KEY", "local-test-key")
    client = TestClient(app, headers={"X-API-Key": "local-test-key"})
    source = ArchSpec(name="Local design name")
    payload = HistoryEvent(
        project="approved",
        scope="web",
        actor="author",
        source="test",
        kind="approval",
        observed_at=datetime.now(UTC),
        inputs=HistoryInputs(architecture=architecture_digest(source)),
        design=source,
    ).model_dump(mode="json")

    assert TestClient(app).get("/api/history/approved").status_code in {401, 403}
    assert client.get("/api/history/other").status_code == 404
    created = client.post("/api/history/approved", json=payload)
    assert created.status_code == 200
    digest = created.json()["digest"]
    listing = client.get("/api/history/approved", params={"scope": "web"}).json()
    assert [row["digest"] for row in listing["records"]] == [digest]
    assert "design" not in listing["records"][0]
    record = client.get(f"/api/history/approved/{digest}").json()
    assert record["event"]["inputs"]["architecture"] == payload["inputs"]["architecture"]
    assert "design" not in record["event"]
    assert client.get(f"/api/history/other/{digest}").status_code == 404
    payload["project"] = "other"
    assert client.post("/api/history/approved", json=payload).status_code == 422
