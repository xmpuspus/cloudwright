"""Tests for cloudwright.remediation — no real LLM, cloud, or terraform calls.

The plan step shells out to terraform/tofu (slow + network), so these tests use
skip_plan=True or monkeypatch the planner; one fast path exercises the
binary-absent branch directly.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from cloudwright.importer.inventory import DatedInventory
from cloudwright.inventory_drift import compare_inventory
from cloudwright.remediation import preview_inventory_remediation, remediate
from cloudwright.spec import ArchSpec, Component, Connection


def test_inventory_remediation_preview_retains_incomplete_coverage(monkeypatch):
    def unexpected_plan(*args, **kwargs):
        raise AssertionError("Inventory preview must not invoke Terraform")

    monkeypatch.setattr("cloudwright.planner.plan_terraform", unexpected_plan)
    fixture = Path(__file__).parent / "fixtures" / "dated-inventory.json"
    inventory = DatedInventory.model_validate_json(fixture.read_bytes())
    changed = compare_inventory(inventory, observed_at=inventory.snapshots[1].at)
    preview = preview_inventory_remediation(changed)
    assert preview["mode"] == "preview" and preview["status"] == "incomplete-evidence"
    assert set(preview["resources_with_verified_drift"]) == {"db-01", "frontend-01", "extra-01"}
    restored = compare_inventory(inventory, observed_at=inventory.snapshots[-1].at)
    assert preview_inventory_remediation(restored) == {
        "mode": "preview",
        "status": "ready",
        "resources_with_verified_drift": [],
    }


def _small_spec() -> ArchSpec:
    return ArchSpec(
        name="Small",
        provider="aws",
        region="us-east-1",
        components=[
            Component(
                id="web", service="ec2", provider="aws", label="Web", tier=2, config={"instance_type": "t3.micro"}
            ),
        ],
    )


def _large_spec() -> ArchSpec:
    return ArchSpec(
        name="Large",
        provider="aws",
        region="us-east-1",
        components=[
            Component(
                id="web",
                service="ec2",
                provider="aws",
                label="Web",
                tier=2,
                config={"instance_type": "m5.large", "count": 3},
            ),
            Component(
                id="db",
                service="rds",
                provider="aws",
                label="DB",
                tier=3,
                config={
                    "engine": "postgres",
                    "instance_class": "db.r5.large",
                    "multi_az": True,
                    "allocated_storage": 500,
                },
            ),
            Component(
                id="cache",
                service="elasticache",
                provider="aws",
                label="Cache",
                tier=3,
                config={"node_type": "cache.r5.large", "engine": "redis"},
            ),
        ],
        connections=[
            Connection(source="web", target="db", label="SQL", protocol="TCP", port=5432),
            Connection(source="web", target="cache", label="Redis", protocol="TCP", port=6379),
        ],
    )


def test_remediate_returns_required_keys():
    result = remediate(_small_spec(), _large_spec(), skip_plan=True)
    assert {"drift", "cost_delta", "quality_delta", "plan", "summary"} <= set(result)


def test_remediate_drift_reflects_differences():
    result = remediate(_small_spec(), _large_spec(), skip_plan=True)
    assert "add" in {item["change"] for item in result["drift"]}


def test_remediate_cost_delta_positive_for_larger_desired():
    cd = remediate(_small_spec(), _large_spec(), skip_plan=True)["cost_delta"]
    assert cd["desired"] > cd["current"]
    assert cd["delta"] > 0
    assert cd["currency"] == "USD"


def test_remediate_quality_delta_keys():
    qd = remediate(_small_spec(), _large_spec(), skip_plan=True)["quality_delta"]
    assert {"current", "desired", "delta", "current_grade", "desired_grade"} <= set(qd)


def test_remediate_plan_keys_with_mocked_planner(monkeypatch):
    from cloudwright import planner
    from cloudwright.planner import PlanResult

    stub = PlanResult(tool="terraform", available=True, validated=True, plan_ran=False, ok=True, messages=["stub"])
    monkeypatch.setattr(planner, "plan_terraform", lambda spec, **k: stub)
    result = remediate(_small_spec(), _large_spec())
    plan = result["plan"]
    assert {"tool", "available", "validated", "ok", "messages"} <= set(plan)
    assert plan["validated"] is True
    assert result["summary"].endswith("Plan: valid.")


@pytest.mark.parametrize("preview_status", ["blocked", "failed", "unavailable", "passed"])
def test_remediate_summary_reports_the_requested_preview(monkeypatch, preview_status):
    from cloudwright import planner
    from cloudwright.planner import PlanResult, PlanStep

    def plan_terraform(spec, *, run_plan):
        assert run_plan is True
        passed = preview_status == "passed"
        return PlanResult(
            tool="terraform",
            available=True,
            validated=True,
            plan_ran=passed,
            ok=passed,
            validation=PlanStep("passed", "Validation passed."),
            preview=PlanStep(preview_status, "Preview result."),
        )

    monkeypatch.setattr(planner, "plan_terraform", plan_terraform)
    result = remediate(_small_spec(), _large_spec(), run_plan=True)
    assert result["plan"]["validated"] is True
    assert result["plan"]["preview"]["status"] == preview_status
    assert result["summary"].endswith(f"Plan: preview {preview_status}.")


def test_remediate_no_raise_when_terraform_absent(monkeypatch):
    # binary-absent branch is fast (no subprocess); plan reflects unavailability.
    import shutil

    from cloudwright import planner

    monkeypatch.delenv("CLOUDWRIGHT_TF_BINARY", raising=False)
    monkeypatch.setattr(planner, "_run", lambda *_args, **_kwargs: pytest.fail("No Terraform subprocess expected"))

    original = shutil.which

    def patched_which(name, *a, **k):
        if name in ("terraform", "tofu"):
            return None
        return original(name, *a, **k)

    monkeypatch.setattr(shutil, "which", patched_which)
    result = remediate(_small_spec(), _large_spec())
    assert result["plan"]["available"] is False
    assert result["summary"]


def test_remediate_identical_specs_no_drift():
    spec = _small_spec()
    result = remediate(spec, spec, skip_plan=True)
    assert result["drift"] == []
    assert result["cost_delta"]["delta"] == 0.0


def test_remediate_skip_plan_preserves_the_summary_and_plan_shape():
    result = remediate(_small_spec(), _large_spec(), run_plan=True, skip_plan=True)
    assert result["plan"] == {"skipped": True, "validated": False}
    assert result["summary"].endswith("Plan: skipped.")
