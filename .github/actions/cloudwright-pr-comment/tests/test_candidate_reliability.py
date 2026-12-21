from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest
import yaml
from action_harness import ACTIONS, ActionHarness

pytestmark = pytest.mark.skipif(
    os.environ.get("CLOUDWRIGHT_CHECK_CANDIDATE") != "1",
    reason="run against the installed candidate using CLOUDWRIGHT_CHECK_CANDIDATE=1",
)
FIXTURES = Path(os.environ.get("CLOUDWRIGHT_CHECK_FIXTURES", ACTIONS.parents[1] / "examples/change-review"))
ADAPTERS = ("cloudwright", "cloudwright-pr-comment")


def _candidate_pair(flow, *, json_spec=False, directory=""):
    path = directory + ("spec.json" if json_spec else "spec.yaml")
    for fixture, count in (("base", 2), ("head-saved", 4)):
        spec = (FIXTURES / f"{fixture}.yaml").read_text()
        if json_spec:
            literal = f'"count": {count}'
            spec = json.dumps(yaml.safe_load(spec))
            assert literal in spec
            spec = spec.replace(literal, f"{literal}e0")
        flow.put(path, spec)
        flow.env[f"CW_{'BASE' if fixture == 'base' else 'HEAD'}_SHA"] = flow.commit(fixture)
    flow.env["CW_SPEC"] = path


def _candidate_fault(tmp_path, flow, source):
    fault = tmp_path / "fault"
    fault.mkdir()
    (fault / "sitecustomize.py").write_text(source)
    flow.env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(fault), flow.env.get("PYTHONPATH"))))


@pytest.mark.parametrize("action", ADAPTERS)
def test_candidate_keeps_json_numbers_numeric(tmp_path, action):
    flow = ActionHarness(tmp_path, live=True)
    _candidate_pair(flow, json_spec=True)
    outputs, report, _ = flow.collect(action)
    assert report["head_spec"] == "spec.json"
    assert report["review"]["change_count"] == 1
    [change] = report["review"]["changes"]
    assert change["field"] == "config.count"
    assert type(change["before"]) is int and change["before"] == 2
    assert type(change["after"]) is int and change["after"] == 4
    assert report["review"]["cost"]["delta_monthly"] == pytest.approx(140.16)
    assert flow.gate(action, outputs).returncode == 0


def test_dispatch_assesses_an_uncommitted_generated_spec(tmp_path):
    flow = ActionHarness(tmp_path, live=True)
    commit = flow.commit("Checkout before generated architecture")
    spec = yaml.safe_load((FIXTURES / "with-controls.yaml").read_text())
    flow.put("generated.json", json.dumps(spec))
    action = "cloudwright"
    outputs, report, body = flow.collect(
        action,
        CW_EVENT="workflow_dispatch",
        CW_SPEC="generated.json",
        CW_CHECKS="validate,cost,lint",
        CW_FAIL_ON="none",
        CW_CAN_COMMENT="false",
    )
    assert report["scope"] == "single head architecture" and report["head_from_workspace"] is True
    assert f"Workspace commit `{commit}`" in body
    assert "Head-only validation:" in body and "Head lint:" in body
    assert "Head-only monthly estimate unavailable" in body and "Head-only priced subtotal:" in body
    assert not flow.git("ls-files", "generated.json")
    assert flow.gate(action, outputs).returncode == 0


@pytest.mark.parametrize("action", ADAPTERS)
@pytest.mark.parametrize("valid", [True, False])
def test_head_only_advisory_checks_the_new_architecture(tmp_path, action, valid):
    flow = ActionHarness(tmp_path, live=True)
    base = flow.commit("Before the architecture was added")
    spec = (FIXTURES / "base.yaml").read_text() if valid else "PRIVATE_INVALID_SPEC: [unterminated\n"
    flow.put("spec.yaml", spec)
    head = flow.commit("Add architecture")
    outputs, report, body = flow.collect(action, CW_BASE_SHA=base, CW_HEAD_SHA=head)
    assert report["scope"] == "single head architecture" and report["review"] is None
    assert "Paired results are unavailable" in body and "PRIVATE_INVALID_SPEC" not in body
    assert ("Head-only validation:" in body) == valid
    assert ("Head-only priced subtotal: USD 575.59." in body) == valid
    assert outputs["cost_delta_monthly"] == "" and report["cost_delta_monthly"] is None
    assert flow.gate(action, outputs).returncode == (0 if valid else 2)


@pytest.mark.parametrize(("fail_on", "expected"), [("error", 1), ("warning", 1), ("none", 0)])
def test_head_only_hipaa_checks_failed_high_controls(tmp_path, fail_on, expected):
    flow = ActionHarness(tmp_path, live=True)
    base = flow.commit("Before the architecture was added")
    flow.put(
        "spec.yaml",
        "name: Storage\nprovider: aws\nregion: us-east-1\n"
        "components: [{id: store, label: Store, service: s3, provider: aws, config: {encryption: true}}]\n",
    )
    head = flow.commit("Add encrypted storage")
    outputs, report, body = flow.collect(
        "cloudwright",
        CW_BASE_SHA=base,
        CW_HEAD_SHA=head,
        CW_CHECKS="validate",
        CW_COMPLIANCE="hipaa",
        CW_FAIL_ON=fail_on,
    )
    assert report["scope"] == "single head architecture" and report["review"] is None
    assert "Head-only validation: 0 of 1 frameworks failed." in body
    assert "Head-only validation controls: 2 failed, including 2 high or critical." in body
    assert flow.gate("cloudwright", outputs).returncode == expected


def test_dispatch_distinguishes_shallow_history_from_a_root_commit(tmp_path):
    flow = ActionHarness(tmp_path, live=True)
    _candidate_pair(flow)
    shallow = tmp_path / "shallow"
    flow.git("clone", "-q", "--depth=1", flow.workspace.as_uri(), str(shallow))
    flow.workspace = shallow
    outputs, report, body = flow.collect(
        "cloudwright",
        CW_EVENT="workflow_dispatch",
        CW_CHECKS="diff",
        CW_BASE_SHA="",
        CW_HEAD_SHA="",
        GITHUB_WORKSPACE=str(shallow),
    )
    assert report["review"] is None and "Check out the repository with its base history" in body
    assert flow.gate("cloudwright", outputs).returncode == 2

    outputs, report, body = flow.collect(
        "cloudwright",
        CW_EVENT="workflow_dispatch",
        CW_CHECKS="lint",
        CW_BASE_SHA="",
        CW_HEAD_SHA="",
        GITHUB_WORKSPACE=str(shallow),
    )
    assert report["scope"] == "single head architecture" and report["base_sha"] is None
    assert "Head lint:" in body
    assert flow.gate("cloudwright", outputs).returncode == 0

    outputs, report, body = flow.collect(
        "cloudwright",
        CW_EVENT="workflow_dispatch",
        CW_CHECKS="policy",
        CW_POLICY_FILE="policy.yaml",
        CW_BASE_SHA="",
        CW_HEAD_SHA="",
        CW_OLD_SPEC=str(FIXTURES / "base.yaml"),
        GITHUB_WORKSPACE=str(shallow),
    )
    assert report["review"] is None and "Check out the repository with its base history" in body
    assert flow.gate("cloudwright", outputs).returncode == 2

    outputs, report, body = flow.collect(
        "cloudwright",
        CW_EVENT="workflow_dispatch",
        CW_BASE_SHA="",
        CW_HEAD_SHA="",
        CW_OLD_SPEC=str(FIXTURES / "base.yaml"),
        GITHUB_WORKSPACE=str(shallow),
    )
    assert report["base_sha"] is None and report["manual_baseline"] is True
    assert report["review"]["cost"]["delta_monthly"] == pytest.approx(140.16)
    assert "web.config.count" in body
    assert flow.gate("cloudwright", outputs).returncode == 0


@pytest.mark.parametrize("action", ADAPTERS)
@pytest.mark.parametrize("condition", ["deleted", "invalid", "configured"])
def test_discovery_preserves_head_input_diagnostics(tmp_path, action, condition):
    flow = ActionHarness(tmp_path, live=True)
    flow.put("service-spec.yaml", (FIXTURES / "base.yaml").read_text())
    base = flow.commit("Track the service architecture")
    configured = "cloudwright.yaml"
    discover = "true"
    if condition == "deleted":
        (flow.workspace / "service-spec.yaml").unlink()
    elif condition == "invalid":
        flow.put("service-spec.yaml", "invalid: [unterminated\n")
    else:
        configured, discover = "chosen.yaml", "false"
        flow.put("chosen.yaml", "invalid: [unterminated\n")
        flow.put("service-spec.yaml", (FIXTURES / "head-saved.yaml").read_text())
    head = flow.commit("Change the architecture input")
    outputs, report, body = flow.collect(
        action, CW_BASE_SHA=base, CW_HEAD_SHA=head, CW_SPEC=configured, CW_DISCOVER_SPEC=discover
    )
    assert report["head_spec"] == ("chosen.yaml" if condition == "configured" else "service-spec.yaml")
    if condition == "deleted":
        assert "head architecture spec is absent" in body
        assert flow.gate(action, outputs).returncode == 0
    else:
        assert "unterminated" not in body
        assert flow.gate(action, outputs).returncode == 2


def test_candidate_keeps_known_priced_subtotal_when_a_component_cannot_be_priced(tmp_path):
    flow = ActionHarness(tmp_path, live=True)
    _candidate_pair(flow)
    proposal = yaml.safe_load((flow.workspace / "spec.yaml").read_text())
    proposal["components"][0]["service"] = "unknown-cloud-service"
    flow.put("spec.yaml", yaml.safe_dump(proposal))
    head = flow.commit("Use a service without a catalog price")
    outputs, report, body = flow.collect("cloudwright-pr-comment", CW_HEAD_SHA=head)
    quote = report["review"]["cost"]["head"]
    assert quote["monthly_total"] is None and quote["priced_subtotal"] > 0
    assert quote["unpriced_count"] == 1 and "Head priced subtotal" in body
    assert flow.gate("cloudwright-pr-comment", outputs).returncode == 0


@pytest.mark.parametrize("action", ADAPTERS)
def test_candidate_preserves_redacted_review_when_pricing_fails(tmp_path, action):
    flow = ActionHarness(tmp_path, live=True)
    _candidate_pair(flow)
    _candidate_fault(
        tmp_path,
        flow,
        """
from cloudwright.cost import CostEngine
def fail(*args, **kwargs):
    raise RuntimeError('PRIVATE_PRICING_DIAGNOSTIC')
CostEngine.estimate = fail
""",
    )
    outputs, report, body = flow.collect(action)
    assert report["review"]["cost"]["base"]["status"] == "failed"
    assert report["review"]["cost"]["head"]["status"] == "failed"
    assert "web.config.count" in body and "Head pricing failed" in body
    assert "PRIVATE_PRICING_DIAGNOSTIC" not in json.dumps(report)
    assert flow.gate(action, outputs).returncode == 2


def test_candidate_missing_selected_validator_fails_required_policy(tmp_path):
    flow = ActionHarness(tmp_path, live=True)
    _candidate_pair(flow)
    _candidate_fault(
        tmp_path,
        flow,
        """
from cloudwright.validator import Validator
Validator.validate = lambda *args, **kwargs: []
""",
    )
    action = "cloudwright-pr-comment"
    outputs, report, _ = flow.collect(action, CW_REQUIRE="no-introduced-blockers")
    assert report["review"]["decision"] == "missing-evidence"
    assert any(
        check["name"] == "compliance" and check["status"] == "unavailable" for check in report["review"]["checks"]
    )
    assert flow.gate(action, outputs).returncode == 1


def test_candidate_compares_and_enforces_selected_head_validation(tmp_path):
    flow = ActionHarness(tmp_path, live=True)
    _candidate_pair(flow)
    action = "cloudwright"
    outputs, report, body = flow.collect(action, CW_CHECKS="validate", CW_FAIL_ON="error")
    assert report["review"]["decision"] == "advisory" and report["review"]["introduced_blockers"] == 0
    assert "Head-only validation: 1 of 1 frameworks failed" in body
    assert flow.gate(action, outputs).returncode == 1


def test_trusted_publisher_accepts_a_real_candidate_artifact(tmp_path):
    flow = ActionHarness(tmp_path, live=True)
    _candidate_pair(flow, json_spec=True, directory=".cloudwright/")
    _, report, _ = flow.collect("cloudwright-pr-comment", GITHUB_RUN_ID="987", GITHUB_RUN_ATTEMPT="2")
    module_spec = importlib.util.spec_from_file_location(
        "publisher", ACTIONS / "cloudwright-pr-comment" / "publish_trusted.py"
    )
    publisher = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(publisher)
    body = publisher.render(report, "test-owner/test-repo", 987, (report["base_sha"], report["head_sha"]))
    assert "USD 575.59 → USD 715.75 (change USD +140.16)" in body
    assert "`.cloudwright/spec.json`" in body
    assert "`web.config.count` updated (2 → 4)" in body and "Introduced blockers: 0" in body
    assert report["source_run_id"] == 987 and report["source_run_attempt"] == 2


def test_custom_budget_uses_the_paired_workload_profile(tmp_path):
    flow = ActionHarness(tmp_path, live=True)
    flow.put("policy.yaml", "rules:\n  - name: cap\n    check: budget_monthly\n    value: 650\n    severity: deny\n")
    _candidate_pair(flow)
    proposal = yaml.safe_load((flow.workspace / "spec.yaml").read_text())
    next(row for row in proposal["components"] if row["id"] == "web")["config"].pop("count")
    proposal.setdefault("metadata", {})["workload_profile"] = "large"
    for connection in proposal["connections"]:
        connection["estimated_monthly_gb"] = 0
    flow.put("spec.yaml", yaml.safe_dump(proposal))
    head = flow.commit("Apply the proposal's workload profile")
    action = "cloudwright"
    outputs, report, body = flow.collect(
        action, CW_HEAD_SHA=head, CW_CHECKS="policy", CW_POLICY_FILE="policy.yaml", CW_FAIL_ON="error"
    )
    assert report["review"]["cost"]["head"]["monthly_total"] == pytest.approx(855.91)
    assert "returned 1 denied" in body
    assert flow.gate(action, outputs).returncode == 1


def test_dispatch_uses_tracked_policy_with_a_local_comparison_spec(tmp_path):
    flow = ActionHarness(tmp_path, live=True)
    flow.put("policy.yaml", "rules:\n  - name: cap\n    check: budget_monthly\n    value: 1500\n    severity: deny\n")
    base = yaml.safe_load((FIXTURES / "base.yaml").read_text())
    proposal = yaml.safe_load((FIXTURES / "head-saved.yaml").read_text())
    for spec in (base, proposal):
        for connection in spec["connections"]:
            connection["estimated_monthly_gb"] = 0
    flow.put("spec.yaml", yaml.safe_dump(base))
    flow.commit("Approve the custom policy at the baseline commit")
    flow.put("spec.yaml", yaml.safe_dump(proposal))
    flow.commit("Check out the proposal")
    flow.put("old.yaml", yaml.safe_dump(base))
    action = "cloudwright"
    outputs, report, body = flow.collect(
        action,
        CW_EVENT="workflow_dispatch",
        CW_OLD_SPEC="old.yaml",
        CW_CHECKS="policy",
        CW_POLICY_FILE="policy.yaml",
        CW_FAIL_ON="error",
        CW_CAN_COMMENT="false",
    )
    assert report["manual_baseline"] and report["base_sha"] is None
    assert report["review"]["cost"]["delta_monthly"] == pytest.approx(140.16)
    assert report["policy"] == {"source": "base", "changed": False, "evaluated": True}
    assert "returned 0 denied" in body
    assert flow.gate(action, outputs).returncode == 0


@pytest.mark.parametrize("condition", ["complete", "unknown-transfer", "unknown-price"])
def test_head_only_cost_distinguishes_a_complete_total_and_a_partial_subtotal(tmp_path, condition):
    flow = ActionHarness(tmp_path, live=True)
    base = flow.commit("Before any architecture")
    proposal = yaml.safe_load((FIXTURES / "base.yaml").read_text())
    if condition == "unknown-price":
        proposal["components"][0]["service"] = "unknown-cloud-service"
    if condition == "complete":
        for connection in proposal["connections"]:
            connection["estimated_monthly_gb"] = 0
    flow.put("spec.yaml", yaml.safe_dump(proposal))
    head = flow.commit("Add an architecture with incomplete price evidence")
    outputs, report, body = flow.collect(
        "cloudwright", CW_BASE_SHA=base, CW_HEAD_SHA=head, CW_CHECKS="cost", CW_CAN_COMMENT="false"
    )
    assert report["scope"] == "single head architecture"
    if condition == "complete":
        assert "Head-only monthly estimate: USD 575.59." in body
        assert "priced subtotal" not in body
    else:
        assert "Head-only monthly estimate unavailable" in body
        assert "Head-only priced subtotal:" in body
        assert "Omitted transfer estimates: 3." in body
        if condition == "unknown-transfer":
            assert "Head-only priced subtotal: USD 575.59." in body
    assert flow.gate("cloudwright", outputs).returncode == 0
