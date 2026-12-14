from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from cloudwright import ArchSpec
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
RAW = ROOT / "packages/core/tests/fixtures/terraform_plan/mixed.json"
HEAD = "a" * 40


@pytest.mark.parametrize("terraform_only", [True, False])
@pytest.mark.parametrize("stale", [True, False])
def test_saved_plan_api_returns_the_same_bounded_review(terraform_only, stale):
    from cloudwright_web.app import app

    raw = RAW.read_bytes()
    request = {
        "head_sha": HEAD,
        "requirements": ["preview"],
        "terraform_plan": raw.decode("utf-8"),
        "terraform_plan_metadata": {
            "producer": "terraform",
            "producer_version": json.loads(raw)["terraform_version"],
            "source_revision": "b" * 40 if stale else HEAD,
            "digest": hashlib.sha256(raw).hexdigest(),
        },
    }
    if not terraform_only:
        for key, name in (("base", "base"), ("head", "head-saved")):
            request[key] = ArchSpec.from_file(ROOT / f"examples/change-review/{name}.yaml").model_dump(mode="json")
    response = TestClient(app).post("/api/review/change", json=request)
    assert response.status_code == 200, response.text
    assert "CANARY_DO_NOT_RENDER" not in response.text
    review = response.json()["review"]
    plan = review["terraform_plan"]
    assert plan["digest"] == hashlib.sha256(raw).hexdigest()
    assert review["decision"] == ("missing-evidence" if stale else "satisfied")
    assert plan["status"] == ("stale" if stale else "complete")
    if not stale:
        assert plan["counts"]["replace"] == 2
    assert ("cost" not in review) == terraform_only
