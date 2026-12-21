from __future__ import annotations

import json
import os

import pytest
import yaml
from action_harness import ACTIONS, ActionHarness

pytestmark = pytest.mark.skipif(
    os.environ.get("CLOUDWRIGHT_CHECK_CANDIDATE") != "1",
    reason="run against the installed candidate using CLOUDWRIGHT_CHECK_CANDIDATE=1",
)
FIXTURES = ACTIONS.parents[1] / "examples/change-review"
ADAPTERS = ("cloudwright", "cloudwright-pr-comment")


@pytest.mark.parametrize("require", ["", "no-introduced-blockers"])
def test_malformed_baseline_keeps_requested_head_checks(tmp_path, require):
    flow = ActionHarness(tmp_path, live=True)
    flow.put("spec.yaml", "PRIVATE_BAD_BASELINE: [unterminated\n")
    base = flow.commit("Track malformed architecture")
    flow.put("spec.yaml", (FIXTURES / "base.yaml").read_text())
    head = flow.commit("Correct the architecture")
    outputs, report, body = flow.collect(
        "cloudwright",
        CW_BASE_SHA=base,
        CW_HEAD_SHA=head,
        CW_CHECKS="validate,cost,lint",
        CW_REQUIRE=require,
        CW_FAIL_ON="error",
        CW_CAN_COMMENT="false",
    )
    assert report["review"] is None and report["exit"] == 2
    assert report["scope"] == "single head architecture"
    assert "check exited with" in body and "PRIVATE_BAD_BASELINE" not in body
    assert "Head-only validation:" in body
    assert "Head-only priced subtotal: USD 575.59." in body
    assert "Head lint:" in body
    assert flow.gate("cloudwright", outputs).returncode == 2


@pytest.mark.parametrize("action", ADAPTERS)
@pytest.mark.parametrize("extension", ["yaml", "json"])
def test_discovery_accepts_generic_architectures_in_the_cloudwright_folder(tmp_path, action, extension):
    flow = ActionHarness(tmp_path, live=True)
    path = f".cloudwright/reviews/payments.{extension}"
    fallback = "default.yaml"
    flow.put(fallback, (FIXTURES / "with-controls.yaml").read_text())
    for fixture, stage in (("base", "BASE"), ("head-saved", "HEAD")):
        architecture = (FIXTURES / f"{fixture}.yaml").read_text()
        flow.put(path, json.dumps(yaml.safe_load(architecture)) if extension == "json" else architecture)
        flow.put(".cloudwright/reviews/settings.yml", f"environment: {stage}\n")
        flow.env[f"CW_{stage}_SHA"] = flow.commit(f"Set {stage.lower()} architecture")
    outputs, report, body = flow.collect(action, CW_SPEC=fallback, CW_DISCOVER_SPEC="true", CW_CAN_COMMENT="false")

    assert report["head_spec"] == path
    assert report["cost_delta_monthly"] == pytest.approx(140.16)
    assert "Selected one of 1 changed architecture paths." in body
    assert flow.gate(action, outputs).returncode == 0


@pytest.mark.parametrize("event", ["workflow_dispatch", "push"])
def test_comment_adapter_prices_and_validates_generated_head_without_a_baseline(tmp_path, event):
    flow = ActionHarness(tmp_path, live=True)
    head = flow.commit("Before generating the architecture")
    flow.put("generated.yaml", (FIXTURES / "base.yaml").read_text())
    outputs, report, body = flow.collect(
        "cloudwright-pr-comment",
        CW_EVENT=event,
        CW_SPEC="generated.yaml",
        CW_COMPLIANCE="soc2",
        CW_CAN_COMMENT="false",
    )
    assert report["scope"] == "single head architecture" and report["head_from_workspace"] is True
    assert report["head_sha"] == head and report["review"] is None
    assert "Head-only validation:" in body
    assert "Head-only priced subtotal: USD 575.59." in body
    assert outputs["cost_delta_monthly"] == "" and outputs["can_comment"] == "false"
    assert flow.gate("cloudwright-pr-comment", outputs).returncode == 0


def test_discovery_ignores_malformed_generic_settings_when_using_a_fallback(tmp_path):
    flow = ActionHarness(tmp_path, live=True)
    flow.put("default.yaml", (FIXTURES / "base.yaml").read_text())
    flow.put(".cloudwright/settings.yaml", "environment: production\n")
    base = flow.commit("Configure architecture and project settings")
    flow.put(".cloudwright/settings.yaml", "environment: [unfinished\n")
    head = flow.commit("Change project settings")
    outputs, report, body = flow.collect(
        "cloudwright-pr-comment",
        CW_BASE_SHA=base,
        CW_HEAD_SHA=head,
        CW_SPEC="default.yaml",
        CW_DISCOVER_SPEC="true",
        CW_CAN_COMMENT="false",
    )
    assert report["head_spec"] == "default.yaml" and report["cost_delta_monthly"] == 0
    assert "Used the configured architecture path" in body and "unfinished" not in body
    assert flow.gate("cloudwright-pr-comment", outputs).returncode == 0


def test_architecture_adapter_dispatch_preserves_explicit_head_check_selection(tmp_path):
    flow = ActionHarness(tmp_path, live=True)
    flow.commit("Before generating the architecture")
    flow.put("generated.yaml", (FIXTURES / "base.yaml").read_text())
    outputs, _, body = flow.collect(
        "cloudwright",
        CW_EVENT="workflow_dispatch",
        CW_SPEC="generated.yaml",
        CW_CHECKS="lint",
        CW_COMPLIANCE="soc2",
        CW_CAN_COMMENT="false",
    )

    assert "Head lint:" in body
    assert "Head-only priced subtotal:" not in body and "Head-only validation:" not in body
    assert flow.gate("cloudwright", outputs).returncode == 0


@pytest.mark.parametrize("action", ADAPTERS)
def test_shared_rename_compares_against_the_current_base_destination(tmp_path, action):
    flow = ActionHarness(tmp_path, live=True)
    source, destination = "original-spec.yaml", "service-spec.yaml"
    spec = yaml.safe_load((FIXTURES / "base.yaml").read_text())
    web = next(component for component in spec["components"] if component["id"] == "web")
    flow.put(source, yaml.safe_dump(spec))
    shared = flow.commit("Add original architecture")
    flow.git("mv", source, destination)
    web["config"]["count"] = 3
    flow.put(destination, yaml.safe_dump(spec))
    base = flow.commit("Rename and resize on base")
    flow.git("checkout", "-qb", "proposal", shared)
    flow.git("mv", source, destination)
    web["config"]["count"] = 4
    flow.put(destination, yaml.safe_dump(spec))
    head = flow.commit("Rename and resize on proposal")
    assert flow.git("diff", "--merge-base", "--name-status", "--find-renames", base, head).startswith("R")

    outputs, report, body = flow.collect(
        action,
        CW_BASE_SHA=base,
        CW_HEAD_SHA=head,
        CW_SPEC="default.yaml",
        CW_DISCOVER_SPEC="true",
        CW_CAN_COMMENT="false",
    )

    assert report["head_spec"] == destination and report["base_sha"] == base and report["head_sha"] == head
    assert report["scope"] == "paired architecture spec review"
    assert report["cost_delta_monthly"] == pytest.approx(70.08)
    assert "3 → 4" in body and "was renamed between the comparison revisions" not in body
    assert flow.gate(action, outputs).returncode == 0
