from __future__ import annotations

import json
from pathlib import Path

import pytest
from cloudwright.reconciliation import ReconciliationRequest, reconcile_aws_focus
from cloudwright_web.app import app
from fastapi.testclient import TestClient

FIXTURES = Path(__file__).resolve().parents[3] / "examples/finops-reconciliation"


@pytest.mark.parametrize("name", ["aws-four.csv", "aws-sample.csv"])
def test_local_aws_focus_returns_the_core_redacted_report(name):
    mapping = json.loads((FIXTURES / "aws-mapping.json").read_text())
    csv_sources = [(FIXTURES / name).read_text()]
    client = TestClient(app)
    result = client.post("/api/cost/reconcile", json={"mapping": mapping, "csv_sources": csv_sources})
    assert result.status_code == 200
    expected = reconcile_aws_focus(csv_sources, ReconciliationRequest.model_validate(mapping))
    assert result.json() == expected.model_dump(mode="json")
    for rule in mapping["mappings"]:
        assert rule["resource_id"] not in result.text
    assert mapping["scope"]["billing_account_id"] not in result.text


def test_invalid_mapping_and_duplicate_import_only_expose_safe_errors():
    mapping = json.loads((FIXTURES / "aws-mapping.json").read_text())
    source = (FIXTURES / "aws-four.csv").read_text()
    client = TestClient(app)
    duplicate = client.post("/api/cost/reconcile", json={"mapping": mapping, "csv_sources": [source, source]})
    assert duplicate.status_code == 422
    assert "Duplicate" in duplicate.json()["detail"]

    mapping["scope"]["currency"] = "confidential-raw-input"
    malformed = client.post("/api/cost/reconcile", json={"mapping": mapping, "csv_sources": [source]})
    assert malformed.status_code == 422
    assert "confidential-raw-input" not in malformed.text
    assert mapping["scope"]["billing_account_id"] not in malformed.text
