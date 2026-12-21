from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cloudwright-pr-comment" / "tests"))

from action_harness import ACTIONS, CANARY, ActionHarness  # noqa: E402

FIXTURES = ACTIONS.parents[1] / "examples/change-review"


def test_head_only_results_use_json_envelope(tmp_path):
    flow = ActionHarness(tmp_path)
    base = flow.commit("No architecture yet")
    flow.put("spec.yaml", "fixture: base\n")
    head = flow.commit("Add spec")
    flow.env.update(CW_BASE_SHA=base, CW_HEAD_SHA=head)
    outputs, report, markdown = flow.collect("cloudwright", CW_CHECKS="validate", CW_FAIL_ON="error")
    assert report["scope"] == "single head architecture"
    assert report["review"] is None and outputs["cost_delta_monthly"] == ""
    assert "1 of 1 frameworks failed" in markdown
    assert flow.calls()[0] == ["--json", "validate", flow.calls()[0][2], "--compliance", "soc2"]
    assert flow.gate("cloudwright", outputs).returncode == 1


def test_policy_change_is_reported_and_base_rules_are_used(tmp_path):
    flow = ActionHarness(tmp_path)
    flow.put("policy.yaml", "rules: [{name: size, severity: deny, check: max_components, value: 100}]\n")
    spec = "fixture: with-controls\n" + (FIXTURES / "with-controls.yaml").read_text()
    flow.put("spec.yaml", spec)
    base = flow.commit("Approved architecture and rules")
    flow.put("policy.yaml", f"rules: [{{name: {CANARY}, severity: deny, check: max_components, value: 0}}]\n")
    head = flow.commit("Change policy in the proposal")
    outputs, report, markdown = flow.collect(
        "cloudwright",
        CW_HEAD_SHA=head,
        CW_BASE_SHA=base,
        CW_CHECKS="policy",
        CW_POLICY_FILE="policy.yaml",
        CW_FAIL_ON="error",
    )
    assert report["policy"] == {"source": "base", "changed": True, "evaluated": True}
    assert "This PR changes the custom policy file" in markdown
    assert "0 denied" in markdown and CANARY not in markdown
    assert flow.gate("cloudwright", outputs).returncode == 0


def test_unreadable_review_does_not_claim_a_policy_evaluation(tmp_path):
    flow = ActionHarness(tmp_path)
    flow.pair()
    flow.put("policy.yaml", "rules: []\n")
    base = flow.commit("Approve baseline policy")
    head = flow.commit("Review proposal")
    outputs, report, markdown = flow.collect(
        "cloudwright",
        CW_HEAD_SHA=head,
        CW_BASE_SHA=base,
        CW_CHECKS="policy",
        CW_POLICY_FILE="policy.yaml",
        TEST_MODE="invalid_spec",
    )
    assert report["policy"] == {"source": "base", "changed": False}
    assert "remains unevaluated" in markdown
    assert flow.gate("cloudwright", outputs).returncode == 2


def test_budget_check_prices_the_proposal_instead_of_using_its_saved_quote(tmp_path):
    flow = ActionHarness(tmp_path)
    flow.put("policy.yaml", "rules: [{name: cap, severity: deny, check: budget_monthly, value: 650}]\n")
    flow.put("spec.yaml", "fixture: base\n" + (FIXTURES / "base.yaml").read_text())
    base = flow.commit("Approved baseline and budget")
    flow.put("spec.yaml", "fixture: head-saved\n" + (FIXTURES / "head-saved.yaml").read_text())
    head = flow.commit("Scale up while keeping the saved quote")
    flow.env.update(CW_BASE_SHA=base, CW_HEAD_SHA=head)
    outputs, report, comment = flow.collect(
        "cloudwright",
        CW_CHECKS="policy",
        CW_POLICY_FILE="policy.yaml",
        CW_FAIL_ON="error",
    )
    assert report["base_sha"] == base and report["head_sha"] == head
    assert report["review"]["cost"]["head"]["monthly_total"] == 715.75
    assert "current head pricing" in comment and "1 denied" in comment
    assert flow.gate("cloudwright", outputs).returncode == 1


def test_untrusted_paths_and_marker_are_never_shell(tmp_path):
    flow = ActionHarness(tmp_path)
    flow.pair()
    result = flow.step("cloudwright", "Assess architecture revisions", CW_MARKER="<!-- ok -->\n::group::injected")
    assert result.returncode == 2 and "comment marker" in result.stderr
    assert "::group::injected" not in result.stderr
    outputs, report, _ = flow.collect("cloudwright", CW_SPEC="../outside.yaml")
    assert report["outcome"] == "execution failed" and outputs["exit_code"] == "2"
    outputs, report, _ = flow.collect("cloudwright", CW_SPEC="$(touch INJECTED).yaml")
    assert not (flow.workspace / "INJECTED").exists()
    assert report["review"] is None
    assert flow.gate("cloudwright", outputs).returncode == 0
