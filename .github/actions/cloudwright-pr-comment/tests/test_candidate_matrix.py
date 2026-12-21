from __future__ import annotations

import os
from pathlib import Path

import pytest
from action_harness import ACTIONS, ActionHarness

pytestmark = pytest.mark.skipif(
    os.environ.get("CLOUDWRIGHT_CHECK_CANDIDATE") != "1",
    reason="run against the installed candidate using CLOUDWRIGHT_CHECK_CANDIDATE=1",
)


@pytest.mark.parametrize(
    ("baseline", "proposal", "introduced", "expected_delta", "expected_status", "requirement"),
    [
        ("base", "head-saved", 0, 140.16, 0, "no-introduced-blockers"),
        ("base", "head-fresh", 0, 140.16, 0, "no-introduced-blockers"),
        ("with-controls", "with-controls", 0, 0.0, 0, "no-introduced-blockers"),
        ("with-controls", "with-logging", 1, None, 1, "no-introduced-blockers"),
        ("with-logging", "with-controls", 0, None, 0, "no-introduced-blockers"),
        ("with-logging", "base", 1, None, 1, "no-introduced-blockers"),
        ("with-controls", "with-controls", 0, 0.0, 1, "preview"),
    ],
)
def test_candidate_assesses_labeled_pairs(
    tmp_path, baseline, proposal, introduced, expected_delta, expected_status, requirement
):
    fixture_root = Path(os.environ.get("CLOUDWRIGHT_CHECK_FIXTURES", ACTIONS.parents[1] / "examples/change-review"))
    flow = ActionHarness(tmp_path, live=True)
    flow.put("spec.yaml", (fixture_root / f"{baseline}.yaml").read_text())
    base = flow.commit("Baseline fixture")
    flow.put("spec.yaml", (fixture_root / f"{proposal}.yaml").read_text())
    head = flow.commit("Proposal fixture")
    flow.env.update(CW_BASE_SHA=base, CW_HEAD_SHA=head)
    outputs, report, body = flow.collect("cloudwright-pr-comment", CW_REQUIRE=requirement)
    review = report["review"]
    assert review is not None, report
    assert report["base_sha"] == base and report["head_sha"] == head
    assert review["introduced_blockers"] == introduced
    if expected_delta is not None:
        assert review["cost"]["delta_monthly"] == pytest.approx(expected_delta), report
    if proposal in ("head-saved", "head-fresh"):
        assert "web.config.count" in body and "(2 → 4)" in body
        assert review["change_count"] == 1
        assert review["cost"]["delta_basis"] == "priced-subtotal"
        assert outputs["cost_delta_basis"] == "priced-subtotal"
        assert "### Priced monthly subtotals" in body
        assert review["cost"]["base"]["monthly_total"] is None
        assert review["cost"]["head"]["monthly_total"] is None
        assert review["cost"]["base"]["priced_subtotal"] == pytest.approx(575.59)
        assert review["cost"]["head"]["priced_subtotal"] == pytest.approx(715.75)
        assert review["cost"]["base"]["priced_rows"] == 4 and review["cost"]["head"]["priced_rows"] == 4
        assert "`SOC 2:access_controls`, high, existing" in body
        assert "`SOC 2:logging`, high, existing" in body
    high_findings = [finding for finding in review["findings"] if finding["severity"] in ("high", "critical")]
    if baseline == proposal == "with-controls":
        assert not high_findings
    elif baseline == "with-controls" and proposal == "with-logging":
        assert {(f["code"], f["disposition"]) for f in high_findings} == {("SOC 2:access_controls", "introduced")}
    elif baseline == "with-logging" and proposal == "with-controls":
        assert {(f["code"], f["disposition"]) for f in high_findings} == {("SOC 2:access_controls", "resolved")}
    elif baseline == "with-logging" and proposal == "base":
        assert {(f["code"], f["disposition"]) for f in high_findings} == {
            ("SOC 2:access_controls", "existing"),
            ("SOC 2:logging", "introduced"),
        }
    if requirement == "preview":
        assert any(check["name"] == "preview" and check["status"] == "skipped" for check in review["checks"])
    actual = flow.gate("cloudwright-pr-comment", outputs)
    assert actual.returncode == expected_status, report
