from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cloudwright-pr-comment" / "tests"))

from action_harness import CANARY, ActionHarness  # noqa: E402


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
    flow.put("policy.yaml", "approved policy\n")
    base, _ = flow.pair("with-controls", "with-controls")
    flow.put("policy.yaml", f"proposed {CANARY}\n")
    head = flow.commit("Change policy in the proposal")
    outputs, report, markdown = flow.collect(
        "cloudwright", CW_HEAD_SHA=head, CW_BASE_SHA=base, CW_CHECKS="policy", CW_POLICY_FILE="policy.yaml"
    )
    assert report["policy"] == {"source": "base", "changed": True}
    assert "This PR changes the custom policy file" in markdown
    assert flow.gate("cloudwright", outputs).returncode == 0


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
