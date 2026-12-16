from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path

import pytest
from action_harness import ACTIONS, CANARY, ActionHarness

ROOT = ACTIONS.parents[1]
FIXTURE = Path(
    os.environ.get(
        "CLOUDWRIGHT_TERRAFORM_PLAN_FIXTURE", ROOT / "packages/core/tests/fixtures/terraform_plan/mixed.json"
    )
)
FIXTURE_DIGEST = "62e3ce1fbd24eba41db28822da02502e54aae412f29ad8ad3f9d5a9864423d95"
ADAPTERS = ("cloudwright", "cloudwright-pr-comment")
pytestmark = pytest.mark.skipif(
    os.environ.get("CLOUDWRIGHT_CHECK_CANDIDATE") != "1", reason="run against candidate CLI"
)


def _publisher():
    spec = importlib.util.spec_from_file_location(
        "publisher", ACTIONS / "cloudwright-pr-comment" / "publish_trusted.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pair(flow, *, yaml_change, terraform_change):
    examples = ROOT / "examples/change-review"
    flow.put("spec.yaml", (examples / "base.yaml").read_text())
    base = flow.commit("Baseline fixture")
    if yaml_change:
        flow.put("spec.yaml", (examples / "head-saved.yaml").read_text())
    if terraform_change:
        flow.put("terraform/main.tf", "# Terraform source change\n")
    head = flow.commit("Proposal fixture")
    flow.env.update(CW_BASE_SHA=base, CW_HEAD_SHA=head)
    return base, head


def _plan(flow, revision, *, transform=None, metadata=True):
    raw = FIXTURE.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == FIXTURE_DIGEST
    version = json.loads(raw)["terraform_version"]
    if transform:
        raw = transform(raw)
    plan_path = flow.runner / "plan.json"
    plan_path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    options = {"CW_TERRAFORM_PLAN": str(plan_path)}
    if metadata:
        metadata_path = flow.runner / "producer.json"
        metadata_path.write_text(
            json.dumps(
                {
                    "producer": "terraform",
                    "producer_version": version,
                    "source_revision": revision,
                    "digest": digest,
                }
            )
        )
        options["CW_TERRAFORM_PLAN_METADATA"] = str(metadata_path)
    return options


@pytest.mark.parametrize("action", ADAPTERS)
@pytest.mark.parametrize(("yaml_change", "terraform_change"), [(False, True), (True, False), (True, True)])
def test_candidate_and_trusted_writer_keep_architecture_and_terraform_coverage_distinct(
    tmp_path, action, yaml_change, terraform_change
):
    flow = ActionHarness(tmp_path, live=True)
    base, head = _pair(flow, yaml_change=yaml_change, terraform_change=terraform_change)
    options = _plan(flow, head) if terraform_change else {}
    outputs, report, candidate = flow.collect(action, CW_REQUIRE="preview", **options)
    published = _publisher().render(report, "test-owner/test-repo", 88, (base, head))
    assert (report["review"] is None) == (not yaml_change)
    assert flow.gate(action, outputs).returncode == (0 if terraform_change else 1)
    if yaml_change:
        assert report["review"]["cost"]["delta_monthly"] == pytest.approx(140.16)
    if terraform_change:
        evidence = report["terraform_plan"]
        assert evidence["status"] == "complete" and evidence["preview_status"] == "passed"
        assert evidence["digest"] == FIXTURE_DIGEST and evidence["source_revision"] == head
        assert evidence["revision_status"] == "matched" and evidence["producer"] == "terraform"
        assert evidence["counts"] == {"create": 1, "update": 1, "delete": 1, "replace": 2, "read": 0, "move": 0}
        assert all("2 replace" in body and FIXTURE_DIGEST in body for body in (candidate, published))
    else:
        assert not report["terraform_plan"]
        assert "Preview evidence unavailable" not in published
    assert all(
        CANARY not in value and "example.modify" not in value for value in (json.dumps(report), candidate, published)
    )


@pytest.mark.parametrize(
    ("case", "coverage", "exit_code"),
    [
        ("absent", "missing", 1),
        ("unattested", "missing", 1),
        ("stale", "stale", 1),
        ("malformed", "invalid", 2),
        ("unsupported", "unsupported", 2),
    ],
)
def test_required_plan_refuses_absent_stale_and_invalid_evidence(tmp_path, case, coverage, exit_code):
    flow = ActionHarness(tmp_path, live=True)
    _, head = _pair(flow, yaml_change=False, terraform_change=True)
    transforms = {
        "malformed": lambda _: b"{unreadable",
        "unsupported": lambda raw: json.dumps({**json.loads(raw), "format_version": "99.0"}).encode(),
    }
    options = (
        {}
        if case == "absent"
        else _plan(
            flow, "0" * 40 if case == "stale" else head, transform=transforms.get(case), metadata=case != "unattested"
        )
    )
    outputs, report, markdown = flow.collect("cloudwright-pr-comment", CW_REQUIRE="preview", **options)
    assert report["terraform_plan"]["status"] == coverage
    assert report["terraform_plan"]["preview_status"] != "passed"
    assert f"Terraform plan coverage: `{coverage}`" in markdown
    assert flow.gate("cloudwright-pr-comment", outputs).returncode == exit_code


def test_trusted_writer_refuses_passing_coverage_from_a_different_head(tmp_path):
    flow = ActionHarness(tmp_path, live=True)
    base, head = _pair(flow, yaml_change=False, terraform_change=True)
    _, report, _ = flow.collect("cloudwright-pr-comment", **_plan(flow, head))
    report["terraform_plan"]["source_revision"] = "0" * 40
    publisher = _publisher()
    with pytest.raises(publisher.PublishError, match="reviewed head"):
        publisher.render(report, "test-owner/test-repo", 88, (base, head))


def test_dispatch_keeps_generated_architecture_separate_from_commit_plan_evidence(tmp_path):
    flow = ActionHarness(tmp_path, live=True)
    _, head = _pair(flow, yaml_change=False, terraform_change=False)
    flow.put("spec.yaml", (ROOT / "examples/change-review/head-saved.yaml").read_text())
    outputs, report, markdown = flow.collect(
        "cloudwright-pr-comment", CW_EVENT="workflow_dispatch", CW_REQUIRE="preview", **_plan(flow, head)
    )
    assert report["head_from_workspace"] and report["review"]["cost"]["delta_monthly"] == pytest.approx(140.16)
    assert report["terraform_plan"]["source_revision"] == head
    assert report["terraform_plan"]["preview_status"] == "passed"
    assert f"Workspace commit `{head}`" in markdown
    assert flow.gate("cloudwright-pr-comment", outputs).returncode == 0


def test_plan_inputs_cannot_read_through_a_symlink_outside_the_runner_roots(tmp_path):
    flow = ActionHarness(tmp_path, live=True)
    _, head = _pair(flow, yaml_change=False, terraform_change=True)
    external = tmp_path / "outside-fixture.json"
    external.write_bytes(FIXTURE.read_bytes())
    linked = flow.runner / "outside-plan.json"
    linked.symlink_to(external)
    options = _plan(flow, head)
    options["CW_TERRAFORM_PLAN"] = str(linked)
    outputs, report, markdown = flow.collect("cloudwright-pr-comment", CW_REQUIRE="preview", **options)
    assert report.get("terraform_plan") is None and "inputs must stay inside" in markdown
    assert flow.gate("cloudwright-pr-comment", outputs).returncode == 2
