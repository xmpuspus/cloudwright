from __future__ import annotations

import subprocess

import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize("run_plan", [True, False])
def test_plan_route_refuses_module_declarations_before_export(monkeypatch, run_plan):
    from cloudwright_web.app import app

    def unexpected_runner(*args, **kwargs):
        pytest.fail("The planner must stop before resolving a Terraform executable")

    monkeypatch.setattr("cloudwright.planner._terraform_binary", unexpected_runner)
    spec = {
        "name": "Plan",
        "provider": "aws",
        "region": "us-east-1",
        "components": [{"id": "store", "service": "s3", "provider": "aws", "label": "Store", "tier": 4}],
        "metadata": {
            "modules": {
                "instances": {
                    "fixture": {
                        "approved": True,
                        "component_ids": ["store"],
                        "expected_component_count": 1,
                        "terraform": {"source": "./local-module"},
                    }
                }
            }
        },
    }
    response = TestClient(app).post("/api/plan", json={"spec": spec, "target": "tf", "run_plan": run_plan})
    assert response.status_code == 400
    assert response.json()["detail"] == "Terraform module declarations require planning from a trusted local file."


@pytest.mark.parametrize("run_plan", [True, False])
def test_plan_route_keeps_failed_preview_separate(monkeypatch, run_plan):
    from cloudwright_web.app import app

    calls = []

    def runner(cmd, cwd, timeout, env):
        action = cmd[1]
        calls.append(action)
        if action == "plan":
            return subprocess.CompletedProcess(cmd, 1, "", "Error: No valid credential sources found")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("cloudwright.planner._terraform_binary", lambda: ("/fake/terraform", "terraform"))
    monkeypatch.setattr("cloudwright.planner._run", runner)
    spec = {
        "name": "Plan",
        "provider": "aws",
        "region": "us-east-1",
        "components": [{"id": "store", "service": "s3", "provider": "aws", "label": "Store", "tier": 4}],
        "metadata": {"modules": {"instances": {"unused": {"partial": True}}}},
    }
    response = TestClient(app).post("/api/plan", json={"spec": spec, "run_plan": run_plan})
    assert response.status_code == 200
    result = response.json()
    assert result["ok"] == (not run_plan)
    assert result["validated"] and not result["plan_ran"]
    assert result["validation"]["status"] == "passed"
    assert result["preview"]["reason"] == ("credentials" if run_plan else "validate_only")
    assert calls == ["init", "validate"] + (["plan"] if run_plan else [])
