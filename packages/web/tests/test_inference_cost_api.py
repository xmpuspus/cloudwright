from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest
from cloudwright.inference_cost import InferenceRequest
from cloudwright_web.app import app
from fastapi.testclient import TestClient

REPOSITORY = Path(__file__).resolve().parents[3]


def _input(name, measured):
    data = {"comparison": json.loads((REPOSITORY / "examples/inference" / name).read_text())}
    if measured:
        path = REPOSITORY / "packages/core/tests/fixtures/inference/h200-server.json"
        data["measurement"] = {
            "summary": json.loads(path.read_text()),
            "source": "MLPerf v6.1 H200 Llama 3.1-8B Server",
            "max_in_flight_per_replica": 500,
        }
    return data


@pytest.mark.parametrize(
    ("name", "measured", "monthly", "gpu"),
    [("synthetic.json", False, "420", "420"), ("h200-reference.json", True, "1009.152", "3861.70")],
)
def test_inference_endpoint_replays_core_structured_results(name, measured, monthly, gpu):
    data = _input(name, measured)
    response = TestClient(app).post("/api/cost/inference", json=data)
    assert response.status_code == 200
    result = response.json()["inference"]
    assert result == InferenceRequest.model_validate(data).evaluate().model_dump(mode="json")
    assert Decimal(result["hosted_total"]) == Decimal(monthly)
    assert Decimal(result["gpu_total"]) == Decimal(gpu)
    if measured:
        assert result["feasible_crossing_successes"] is None
        assert result["crossing_feasibility"]["status"] == "over_limit"
    else:
        assert Decimal(result["feasible_crossing_successes"]) == 100_000


def test_inference_rejects_ambiguous_measurements_and_incomplete_runs():
    data = _input("h200-reference.json", True)
    data["measurement"]["summary"]["complete"] = False
    client = TestClient(app)
    assert client.post("/api/cost/inference", json=data).status_code == 422
    data["comparison"] = _input("synthetic.json", False)["comparison"]
    assert client.post("/api/cost/inference", json=data).status_code == 422


def test_inference_http_respects_api_key(monkeypatch):
    monkeypatch.setattr("cloudwright_web.middleware._API_KEY", "inference-test-key")
    data = _input("synthetic.json", False)
    client = TestClient(app)
    assert client.post("/api/cost/inference", json=data).status_code == 401
    assert client.post("/api/cost/inference", json=data, headers={"X-API-Key": "inference-test-key"}).status_code == 200
