from __future__ import annotations

import hashlib
import json
import os
import shutil

import pytest
import yaml
from action_harness import ActionHarness
from test_candidate_plan_adapter import ADAPTERS, ROOT, _publisher

pytestmark = pytest.mark.skipif(
    os.environ.get("CLOUDWRIGHT_CHECK_CANDIDATE") != "1", reason="run against candidate CLI"
)
DIGEST = "3cc53ea59b01efa48d93471c3e6d19dcc416259fb0b390bd911daffe3c2c5113"


def _pair(flow, *, redirect=True, baseline_pattern=True):
    baseline = (ROOT / "examples/change-review/base.yaml").read_text()
    policy = (ROOT / "examples/calm/by-id.pattern.json").read_text()
    raw_map = (ROOT / "examples/calm/by-id.relationships.json").read_text()
    assert hashlib.sha256(policy.encode()).hexdigest() == DIGEST
    flow.put("spec.yaml", baseline)
    if baseline_pattern:
        flow.put(".cloudwright/pattern.json", policy)
    flow.put(".cloudwright/relationships.json", raw_map)
    base = flow.commit("Approved CALM policy")
    proposal = yaml.safe_load(baseline)
    if redirect:
        next(connection for connection in proposal["connections"] if connection["target"] == "db")["source"] = "alb"
    flow.put("spec.yaml", yaml.safe_dump(proposal))
    flow.put(".cloudwright/pattern.json", '{"description":"CANARY_DO_NOT_RENDER replaced the approved policy"}')
    flow.put(".cloudwright/relationships.json", '{"description":"CANARY_DO_NOT_RENDER replaced the approved map"}')
    head = flow.commit("Proposed graph and policy changes")
    flow.env.update(CW_BASE_SHA=base, CW_HEAD_SHA=head)
    return base, head


def _options():
    return {
        "CW_REQUIRE": "calm-pattern",
        "CW_CALM_PATTERN_PATH": ".cloudwright/pattern.json",
        "CW_CALM_SHA256": DIGEST,
        "CW_CALM_MAP_PATH": ".cloudwright/relationships.json",
    }


@pytest.mark.parametrize("action", ADAPTERS)
@pytest.mark.parametrize(("redirect", "status", "exit_code"), [(False, "passed", 0), (True, "failed", 1)])
def test_candidate_pins_baseline_calm_pattern_and_map(tmp_path, action, redirect, status, exit_code):
    if not shutil.which(os.environ.get("CLOUDWRIGHT_CALM_BIN", "calm")):
        pytest.skip("the pinned FINOS CALM validator is required")
    flow = ActionHarness(tmp_path, live=True)
    base, head = _pair(flow, redirect=redirect)
    outputs, report, candidate = flow.collect(action, **_options())
    trusted = _publisher().render(report, "test-owner/test-repo", 88, (base, head))
    assert report["calm"]["schema"] == "passed" and report["calm"]["pattern"] == status
    assert report["calm"]["pattern_digest"] == DIGEST and report["calm"]["validator_version"] == "1.75.0"
    assert flow.gate(action, outputs).returncode == exit_code
    assert all("CANARY_DO_NOT_RENDER" not in value for value in (json.dumps(report), candidate, trusted))
    if redirect:
        assert report["calm"]["diagnostics"] == [
            {"relationship": "database-access", "expected": ["web", "db"], "actual": ["alb", "db"]}
        ]
        for body in (candidate, trusted):
            assert body.count("`database-access` expects `web → db`. Actual `alb → db`.") == 1
    else:
        assert report["calm"]["diagnostics"] == []


@pytest.mark.parametrize("baseline_pattern", [True, False])
def test_required_calm_refuses_an_absent_validator_or_baseline_pattern(tmp_path, baseline_pattern):
    flow = ActionHarness(tmp_path, live=True)
    _pair(flow, baseline_pattern=baseline_pattern)
    action = "cloudwright-pr-comment"
    outputs, report, _ = flow.collect(action, CLOUDWRIGHT_CALM_BIN=str(flow.runner / "unavailable"), **_options())
    assert report["calm"]["pattern"] == "unavailable"
    assert report["review"]["decision"] == "missing-evidence"
    assert flow.gate(action, outputs).returncode == 1
