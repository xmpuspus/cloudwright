from __future__ import annotations

import subprocess

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def plan_client(monkeypatch):
    from cloudwright_web import middleware

    key = "preview-fixture-api-key"
    monkeypatch.setenv("CLOUDWRIGHT_API_KEY", key)
    monkeypatch.setattr(middleware, "_API_KEY", key)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    for setting in ("CLOUDWRIGHT_TF_BINARY", "CLOUDWRIGHT_TF_MIRROR", "CLOUDWRIGHT_TF_LOCK_FILE"):
        monkeypatch.delenv(setting, raising=False)

    from cloudwright_web.app import create_app

    with TestClient(create_app(), headers={"X-API-Key": key}) as client:
        yield client


@pytest.mark.parametrize("run_plan", [True, False])
def test_plan_route_refuses_module_declarations_before_export(monkeypatch, plan_client, run_plan):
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
    response = plan_client.post("/api/plan", json={"spec": spec, "target": "tf", "run_plan": run_plan})
    assert response.status_code == 400
    assert response.json()["detail"] == "Terraform module declarations require planning from a trusted local file."


@pytest.mark.parametrize("run_plan", [True, False])
def test_plan_route_keeps_failed_preview_separate(monkeypatch, plan_client, run_plan):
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
    response = plan_client.post("/api/plan", json={"spec": spec, "run_plan": run_plan})
    assert response.status_code == 200
    result = response.json()
    assert result["ok"] == (not run_plan)
    assert result["validated"] and not result["plan_ran"]
    assert result["validation"]["status"] == "passed"
    assert result["preview"]["reason"] == ("credentials" if run_plan else "validate_only")
    assert calls == ["init", "validate"] + (["plan"] if run_plan else [])


@pytest.mark.parametrize("target", ["pulumi-python", "pulumi-ts"])
@pytest.mark.parametrize(("fields", "runs"), [({}, True), ({"run_plan": True}, True), ({"run_plan": False}, False)])
def test_plan_route_runs_a_pulumi_program_unless_run_plan_is_false(monkeypatch, plan_client, target, fields, runs):
    calls = []

    def runner(cmd, cwd, timeout, env):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("cloudwright.planner.shutil.which", lambda tool: f"/fake/{tool}")
    monkeypatch.setattr("cloudwright.planner._run", runner)
    spec = {"name": "Plan", "components": [{"id": "store", "service": "s3", "provider": "aws", "label": "Store"}]}
    response = plan_client.post("/api/plan", json={"spec": spec, "target": target, **fields})
    assert response.status_code == 200
    result = response.json()
    assert result["available"]
    assert (bool(calls), result["ok"], result["plan_ran"]) == (runs, runs, runs)


def test_plan_route_requires_the_configured_key(monkeypatch, plan_client):
    monkeypatch.setattr(
        "cloudwright.planner._terraform_binary",
        lambda: pytest.fail("Unauthenticated requests must stop before planning"),
    )
    response = plan_client.post("/api/plan", json={"spec": {}}, headers={"X-API-Key": ""})
    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid or missing API key"


def test_plan_route_explains_an_incompatible_core(monkeypatch, plan_client):
    monkeypatch.delattr("cloudwright.planner.plan_untrusted")
    response = plan_client.post("/api/plan", json={"spec": {}})
    assert response.status_code == 503
    assert response.json()["detail"] == "Upgrade Cloudwright core to use infrastructure preview."
