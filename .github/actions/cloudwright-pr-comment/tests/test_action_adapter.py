from __future__ import annotations

import json

import pytest
import yaml
from action_harness import ACTIONS, CANARY, MARKER, ActionHarness

ADAPTERS = ("cloudwright", "cloudwright-pr-comment")
WORKFLOW_FALLBACK = "packages/core/cloudwright/data/templates/three_tier_web.yaml"


def _put_architecture(flow, path, fixture):
    flow.put(path, f"fixture: {fixture}\nname: Service architecture\ncomponents: []\n")


@pytest.mark.parametrize("action", ADAPTERS)
def test_actual_composite_steps_create_and_update_once(tmp_path, action):
    flow = ActionHarness(tmp_path)
    base, head = flow.pair()
    flow.seed_service()
    outputs, report, first = flow.collect(action)
    assert report["base_sha"] == base and report["head_sha"] == head
    assert report["review"]["cost"]["delta_monthly"] == 140.16
    assert "web.config.count" in first and "2 → 4" in first
    assert "USD 575.59 → USD 715.75 (change USD +140.16)" in first
    assert "Introduced blockers: 0" in first
    assert outputs["cost_delta_monthly"] == "140.16"
    assert flow.gate(action, outputs).returncode == 0
    result = flow.post(action, outputs)
    assert result.returncode == 0 and f"Created Cloudwright comment 12 for {head}" in result.stdout

    flow.put("spec.yaml", "fixture: head-fresh\n")
    second_head = flow.commit("Fresh embedded quote removed")
    state = flow.service()
    state["sha"] = second_head
    flow.service_path.write_text(json.dumps(state))
    flow.env["CW_HEAD_SHA"] = second_head
    outputs, report, second = flow.collect(action)
    result = flow.post(action, outputs)
    assert result.returncode == 0 and f"Updated Cloudwright comment 12 for {second_head}" in result.stdout
    assert second_head in second and head not in second
    assert second.count(MARKER) == 1 and CANARY not in second
    assert report["review"]["cost"]["delta_monthly"] == 140.16
    calls = flow.calls()
    assert len(calls) == 2
    for call, sha in zip(calls, (head, second_head), strict=True):
        assert call[:2] == ["--json", "check"]
        assert call[call.index("--base-sha") + 1] == base
        assert call[call.index("--head-sha") + 1] == sha
    state = flow.service()
    assert state["writes"] == ["POST", "PATCH"]
    assert len(state["comments"]) == 2 and state["comments"][0]["body"].endswith("Foreign comment")
    assert state["comments"][1]["body"] == second


@pytest.mark.parametrize("action", ADAPTERS)
@pytest.mark.parametrize(
    ("base", "head", "delta", "introduced", "disposition", "exit_code"),
    [
        ("base", "head-saved", 140.16, 0, {"existing": 2}, 0),
        ("base", "head-fresh", 140.16, 0, {"existing": 2}, 0),
        ("with-controls", "with-controls", 0.0, 0, {}, 0),
        ("with-controls", "with-logging", 0.0, 1, {"introduced": 1}, 1),
        ("with-logging", "with-controls", 0.0, 0, {"resolved": 1}, 0),
        ("with-logging", "base", 0.0, 1, {"existing": 1, "introduced": 1}, 1),
    ],
)
def test_enforcement_matrix(tmp_path, action, base, head, delta, introduced, disposition, exit_code):
    flow = ActionHarness(tmp_path)
    flow.pair(base, head)
    outputs, payload, _ = flow.collect(action, CW_REQUIRE="no-introduced-blockers")
    review = payload["review"]
    assert review["cost"]["delta_monthly"] == delta
    assert review["introduced_blockers"] == introduced
    assert review["finding_dispositions"] == disposition
    assert flow.gate(action, outputs).returncode == exit_code


@pytest.mark.parametrize("action", ADAPTERS)
def test_read_only_or_stale_delivery_keeps_summary(tmp_path, action):
    flow = ActionHarness(tmp_path)
    flow.pair()
    flow.seed_service(denied=True)
    outputs, payload, _ = flow.collect(action, CW_CAN_COMMENT="false")
    assert payload["exit"] == 0 and "delivery: disabled" in flow.summary.read_text()
    assert flow.guarded_post(action, outputs) is None and not flow.service().get("pages")
    assert flow.service()["writes"] == []
    result = flow.post(action, outputs)
    assert result.returncode == 0 and "token is read-only" in result.stdout
    assert flow.service()["writes"] == []

    state = flow.service()
    state.update(sha="0" * 40, denied=False)
    flow.service_path.write_text(json.dumps(state))
    result = flow.post(action, outputs)
    assert result.returncode == 0 and "head advanced" in result.stdout
    assert flow.service()["writes"] == []


@pytest.mark.parametrize("action", ADAPTERS)
def test_base_change_prevents_comment_even_with_same_head(tmp_path, action):
    flow = ActionHarness(tmp_path)
    flow.pair()
    flow.seed_service()
    outputs, _, _ = flow.collect(action)
    state = flow.service()
    state["base_sha"] = "0" * 40
    flow.service_path.write_text(json.dumps(state))
    result = flow.guarded_post(action, outputs)
    assert result.returncode == 0 and "base advanced" in result.stdout
    assert flow.service()["writes"] == []


@pytest.mark.parametrize("action", ADAPTERS)
def test_racing_create_removes_only_this_invocations_duplicate(tmp_path, action):
    flow = ActionHarness(tmp_path)
    flow.pair()
    flow.seed_service()
    state = flow.service()
    state["racing_create"] = True
    flow.service_path.write_text(json.dumps(state))
    outputs, _, markdown = flow.collect(action)
    result = flow.guarded_post(action, outputs)
    assert result.returncode == 0 and "Kept Cloudwright comment 11" in result.stdout
    observed = flow.service()
    assert observed["writes"] == ["POST", "DELETE"]
    assert [item["id"] for item in observed["comments"]] == [8, 11]
    assert observed["comments"][1]["body"] == markdown


@pytest.mark.parametrize("action", ADAPTERS)
def test_stale_concurrent_create_cannot_remove_current_comment(tmp_path, action):
    flow = ActionHarness(tmp_path)
    flow.pair()
    flow.seed_service()
    flow.service_path.write_text(json.dumps({**flow.service(), "racing_stale_create": True}))
    outputs, _, markdown = flow.collect(action)
    result = flow.guarded_post(action, outputs)
    assert result.returncode == 0 and "Created Cloudwright comment 12" in result.stdout
    assert flow.service()["writes"] == ["POST"]
    assert flow.service()["comments"][-1]["body"] == markdown
    result = flow.guarded_post(action, outputs)
    assert result.returncode == 0 and "Updated Cloudwright comment 12" in result.stdout
    state = flow.service()
    assert state["writes"] == ["POST", "PATCH"]
    assert [comment["id"] for comment in state["comments"] if comment["body"] == markdown] == [12]
    assert "Head commit `" + "0" * 40 + "`" in next(row["body"] for row in state["comments"] if row["id"] == 11)


@pytest.mark.parametrize(("revision", "existing"), [("sha", False), ("base_sha", True)])
def test_comment_delivery_marks_its_comment_pending_after_pr_revision_changes(tmp_path, revision, existing):
    flow = ActionHarness(tmp_path)
    flow.pair()
    flow.seed_service()
    action = "cloudwright-pr-comment"
    outputs, _, _ = flow.collect(action)
    if existing:
        assert flow.guarded_post(action, outputs).returncode == 0
    flow.service_path.write_text(json.dumps({**flow.service(), "advance_during_write": revision}))
    result = flow.guarded_post(action, outputs)
    assert result.returncode == 2 and "advanced during delivery" in result.stderr
    assert "current comment could not be verified" in flow.summary.read_text()
    state = flow.service()
    assert state["writes"] == (["POST", "PATCH", "PATCH"] if existing else ["POST", "PATCH"])
    assert [comment["id"] for comment in state["comments"]] == [8, 12]
    assert state["comments"][0]["body"] == f"{MARKER}\nForeign comment"
    pending = state["comments"][1]["body"]
    assert pending.startswith(f"{MARKER}\n") and pending.count(MARKER) == 1
    assert "A new review is pending." in pending
    assert "Base commit" not in pending and "Head commit" not in pending


def test_stale_update_leaves_the_current_comment_intact(tmp_path):
    flow = ActionHarness(tmp_path)
    base, _ = flow.pair()
    flow.seed_service()
    action = "cloudwright-pr-comment"
    outputs, _, old_body = flow.collect(action)
    assert flow.guarded_post(action, outputs).returncode == 0
    current_body = old_body.replace(f"Base commit `{base}`", f"Base commit `{'0' * 40}`")
    state = {**flow.service(), "advance_during_write": "base_sha", "current_comment_after_advance": current_body}
    flow.service_path.write_text(json.dumps(state))
    assert flow.guarded_post(action, outputs).returncode == 2
    assert flow.service()["writes"] == ["POST", "PATCH"]
    assert flow.service()["comments"][-1]["body"] == current_body


def test_comment_write_requires_matching_acknowledgment(tmp_path):
    flow = ActionHarness(tmp_path)
    flow.pair()
    flow.seed_service()
    flow.service_path.write_text(json.dumps({**flow.service(), "wrong_write_body": True}))
    outputs, _, _ = flow.collect("cloudwright-pr-comment")
    result = flow.guarded_post("cloudwright-pr-comment", outputs)
    assert result.returncode == 2 and "did not acknowledge" in result.stderr
    assert "Created PR comment" not in flow.summary.read_text()


@pytest.mark.parametrize("action", ADAPTERS)
def test_comment_search_checks_bounded_pages_for_the_current_pair(tmp_path, action):
    flow = ActionHarness(tmp_path)
    flow.pair()
    flow.seed_service()
    state = flow.service()
    state["comments"].append({"id": 12, "user": {"login": "github-actions[bot]"}, "body": f"{MARKER}\nPrevious"})
    state["comments"].extend(
        {"id": number, "user": {"login": "ordinary-user"}, "body": "other discussion" * 2600}
        for number in range(13, 85)
    )
    flow.service_path.write_text(json.dumps(state))
    assert flow.service_path.stat().st_size > 2_000_000
    outputs, _, _ = flow.collect(action)
    result = flow.guarded_post(action, outputs)
    assert result.returncode == 0, result.stderr
    assert flow.service()["writes"] == ["PATCH"] and flow.service()["pages"] == [1, 2, 1]


@pytest.mark.parametrize("action", ADAPTERS)
def test_composite_wires_guard_and_upload_to_the_redacted_report(tmp_path, action):
    flow = ActionHarness(tmp_path)
    flow.pair()
    definition = yaml.safe_load((ACTIONS / action / "action.yml").read_text())
    steps = definition["runs"]["steps"]
    collection = next(step for step in steps if step.get("id") == "review")
    guard = collection["env"]["CW_CAN_COMMENT"]
    assert "inputs.comment == 'true'" in guard and "github.event_name == 'pull_request'" in guard
    assert "github.event.pull_request.head.repo.full_name == github.repository" in guard
    assert "dependabot[bot]" in guard and "github.event.pull_request.author_association" in guard
    upload = next(step for step in steps if step["name"] == "Upload redacted assessment")
    assert upload["uses"] == "actions/upload-artifact@v4"
    assert upload["with"]["path"] == "${{ steps.review.outputs.report_path }}"
    assert upload["with"]["if-no-files-found"] == "error"
    outputs, _, _ = flow.collect(action, CW_CAN_COMMENT="false")
    assert flow.guarded_post(action, outputs) is None


@pytest.mark.parametrize("action", ADAPTERS)
@pytest.mark.parametrize(("mode", "expected"), [("invalid_spec", "invalid_input"), ("malformed", "valid JSON")])
def test_invalid_data_keeps_diagnosis_without_publishing_stderr(tmp_path, action, mode, expected):
    flow = ActionHarness(tmp_path)
    flow.pair()
    outputs, report, markdown = flow.collect(action, TEST_MODE=mode)
    assert expected in markdown and CANARY not in markdown
    if mode == "malformed":
        assert "CLI reported invalid input" in markdown
    assert report["review"] is None
    assert outputs["cost_delta_monthly"] == ""
    assert flow.gate(action, outputs).returncode == 2


@pytest.mark.parametrize("action", ADAPTERS)
def test_rename_and_missing_head_have_distinct_results(tmp_path, action):
    flow = ActionHarness(tmp_path)
    base, _ = flow.pair("base", "base")
    flow.git("mv", "spec.yaml", "renamed.yaml")
    renamed = flow.commit("Rename spec")
    flow.env.update(CW_BASE_SHA=base, CW_HEAD_SHA=renamed)
    outputs, report, markdown = flow.collect(action)
    assert report["head_spec"] == "renamed.yaml" and "was renamed" in markdown
    assert report["review"]["cost"]["delta_monthly"] == 0
    assert flow.gate(action, outputs).returncode == 0

    (flow.workspace / "renamed.yaml").unlink()
    removed = flow.commit("Remove spec")
    outputs, report, markdown = flow.collect(action, CW_HEAD_SHA=removed, CW_REQUIRE="no-introduced-blockers")
    assert report["review"] is None and "head architecture spec is absent" in markdown
    assert outputs["cost_delta_monthly"] == ""
    assert flow.gate(action, outputs).returncode == 1


@pytest.mark.parametrize("checks", ["validate,cost,score,lint", "policy"])
@pytest.mark.parametrize(("fail_on", "exit_status"), [("error", 1), ("none", 0)])
def test_missing_head_cannot_pass_selected_enforcement(tmp_path, checks, fail_on, exit_status):
    flow = ActionHarness(tmp_path)
    flow.pair()
    (flow.workspace / "spec.yaml").unlink()
    head = flow.commit("Remove required architecture input")
    flow.put("spec.yaml", "fixture: with-controls\n")
    outputs, report, markdown = flow.collect("cloudwright", CW_HEAD_SHA=head, CW_CHECKS=checks, CW_FAIL_ON=fail_on)
    assert report["review"] is None and "head architecture spec is absent" in markdown
    assert flow.gate("cloudwright", outputs).returncode == exit_status


@pytest.mark.parametrize("action", ADAPTERS)
@pytest.mark.parametrize(
    "filename", ["main.tf", "main.tf.json", "terraform.tfvars", "terraform.tfvars.json", "terraform.tfstate.backup"]
)
def test_terraform_change_is_visible_without_preview_evidence(tmp_path, action, filename):
    flow = ActionHarness(tmp_path)
    base, _ = flow.pair("with-controls", "with-controls")
    flow.put(f"module/{filename}", f"# {CANARY}\n")
    head = flow.commit("Terraform-only change")
    outputs, report, markdown = flow.collect(action, CW_BASE_SHA=base, CW_HEAD_SHA=head)
    assert report["terraform_changes"] == 1 and "Terraform plan evidence unavailable" in markdown
    assert report["review"] is None and report["scope"] == "Terraform plan review"
    assert flow.gate(action, outputs).returncode == 0
    outputs, report, _ = flow.collect(action, CW_BASE_SHA=base, CW_HEAD_SHA=head, CW_REQUIRE="preview")
    assert report["terraform_plan"]["preview_status"] == "skipped"
    assert flow.gate(action, outputs).returncode == 1


@pytest.mark.parametrize("action", ADAPTERS)
def test_unavailable_validator_cannot_pass_a_required_check(tmp_path, action):
    flow = ActionHarness(tmp_path)
    flow.pair("with-controls", "with-controls")
    outputs, report, _ = flow.collect(action, TEST_MODE="no_validator", CW_REQUIRE="no-introduced-blockers")
    assert report["review"]["checks"][1]["status"] == "unavailable"
    assert flow.gate(action, outputs).returncode == 1


@pytest.mark.parametrize("mode", ["normal", "no_validator"])
@pytest.mark.parametrize(("fail_on", "expected"), [("error", 1), ("none", 0)])
def test_paired_evidence_keeps_selected_head_validation(tmp_path, mode, fail_on, expected):
    flow = ActionHarness(tmp_path)
    flow.pair()
    outputs, report, body = flow.collect("cloudwright", CW_CHECKS="validate", CW_FAIL_ON=fail_on, TEST_MODE=mode)
    assert report["review"]["decision"] == "satisfied"
    if mode == "no_validator":
        assert "Head-only validation evidence unavailable" in body
    else:
        assert "Head-only validation: 1 of 1 frameworks failed" in body
    assert [call[1] for call in flow.calls()] == ["check", "validate"]
    assert flow.gate("cloudwright", outputs).returncode == expected


def test_candidate_workflows_assess_json_with_read_only_tokens():
    workflows = ACTIONS.parent / "workflows"
    preview = yaml.load((workflows / "cloudwright-pr-preview.yml").read_text(), Loader=yaml.BaseLoader)
    architecture = yaml.load((workflows / "architecture-review.yml").read_text(), Loader=yaml.BaseLoader)
    for definition in (preview, architecture):
        assert "**/*.json" in definition["on"]["pull_request"]["paths"]
        assert "**/*.tfstate.backup" in definition["on"]["pull_request"]["paths"]
        assert "**/*.tfvars" in definition["on"]["pull_request"]["paths"]
    assert set(preview["permissions"].values()) == {"read"}
    assert set(architecture["jobs"]["review"]["permissions"].values()) == {"read"}
    inputs = preview["jobs"]["preview"]["steps"][-1]["with"]
    assert inputs["install-source"] == "candidate" and inputs["comment"] == "false"
    assert inputs["artifact-name"] == "cloudwright-pr-review-v1-${{ github.run_attempt }}"
    assert inputs["discover-spec"] == "${{ vars.CLOUDWRIGHT_SPEC_PATH == '' }}"
    assert inputs["spec-path"] == f"${{{{ vars.CLOUDWRIGHT_SPEC_PATH || '{WORKFLOW_FALLBACK}' }}}}"


@pytest.mark.parametrize("action", ADAPTERS)
@pytest.mark.parametrize(
    ("fallback", "changed"),
    [("default.yaml", "service-spec.yaml"), (WORKFLOW_FALLBACK, "examples/change-review/architecture-pr-preview.yaml")],
)
def test_discovery_prefers_a_changed_architecture_over_the_fallback(tmp_path, action, fallback, changed):
    flow = ActionHarness(tmp_path)
    _put_architecture(flow, fallback, "with-controls")
    _put_architecture(flow, changed, "base")
    flow.put("api-spec.yaml", "openapi: 3.0.0\ninfo: {title: API, version: 1}\npaths: {}\n")
    base = flow.commit("Create default and service architecture")
    _put_architecture(flow, changed, "head-saved")
    flow.put("api-spec.yaml", "openapi: 3.0.0\ninfo: {title: Updated API, version: 2}\npaths: {}\n")
    flow.put("other-spec.json", '{"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}')
    flow.put(".github/config-spec.yaml", "unrelated: true\n")
    head = flow.commit("Resize the service architecture")
    outputs, report, body = flow.collect(
        action, CW_BASE_SHA=base, CW_HEAD_SHA=head, CW_SPEC=fallback, CW_DISCOVER_SPEC="true"
    )
    assert report["head_spec"] == changed
    assert report["cost_delta_monthly"] == pytest.approx(140.16)
    assert "Selected one of 1 changed architecture paths" in body
    assert flow.gate(action, outputs).returncode == 0


def test_candidate_artifact_identifies_its_run_attempt(tmp_path):
    flow = ActionHarness(tmp_path)
    flow.pair()
    _, report, body = flow.collect("cloudwright-pr-comment", GITHUB_RUN_ID="987", GITHUB_RUN_ATTEMPT="2")
    assert report["source_run_id"] == 987 and report["source_run_attempt"] == 2
    assert "source_run_id" not in body


@pytest.mark.parametrize("action", ADAPTERS)
@pytest.mark.parametrize("path", ["cloudwright.yaml", "cloudwright.yml", "services/api/cloudwright.yml"])
def test_discovery_prefers_changed_cloudwright_files(tmp_path, action, path):
    flow = ActionHarness(tmp_path)
    _put_architecture(flow, "default.yaml", "with-controls")
    _put_architecture(flow, path, "base")
    base = flow.commit("Set the architecture")
    _put_architecture(flow, path, "head-saved")
    head = flow.commit("Resize the architecture")
    outputs, report, _ = flow.collect(
        action, CW_BASE_SHA=base, CW_HEAD_SHA=head, CW_SPEC="default.yaml", CW_DISCOVER_SPEC="true"
    )
    assert report["head_spec"] == path
    assert report["cost_delta_monthly"] == pytest.approx(140.16)
    assert flow.gate(action, outputs).returncode == 0


@pytest.mark.parametrize("action", ADAPTERS)
@pytest.mark.parametrize("fallback", ["deploy/custom.yaml", WORKFLOW_FALLBACK])
def test_calm_review_uses_the_supplied_fallback_on_terraform_changes(tmp_path, action, fallback):
    flow = ActionHarness(tmp_path)
    _put_architecture(flow, fallback, "head-saved")
    _put_architecture(flow, "cloudwright.yaml", "with-controls")
    flow.put("infra/architecture.tf.json", '{"resource": {}}\n')
    base = flow.commit("Add the default architecture and Terraform JSON")
    flow.put("infra/architecture.tf.json", '{"resource": {"aws_s3_bucket": {"store": {}}}}\n')
    head = flow.commit("Update Terraform without editing an architecture")
    outputs, report, body = flow.collect(
        action, CW_BASE_SHA=base, CW_HEAD_SHA=head, CW_SPEC=fallback, CW_DISCOVER_SPEC="true", CW_CALM="true"
    )
    assert report["head_spec"] == fallback
    assert report["review"]["cost"]["head"]["monthly_total"] == pytest.approx(715.75)
    assert report["terraform_changes"] == 1
    assert report["scope"] == "paired architecture spec review"
    assert "Terraform coverage is unavailable" in body
    (call,) = flow.calls()
    assert "--calm" in call and "--terraform-only" not in call
    assert flow.gate(action, outputs).returncode == 0


@pytest.mark.parametrize("action", ADAPTERS)
def test_discovery_uses_only_changes_made_on_the_pr_branch(tmp_path, action):
    flow = ActionHarness(tmp_path)
    for name in ("default.yaml", "a-spec.yaml", "z-spec.yaml"):
        _put_architecture(flow, name, "base")
    shared = flow.commit("Add shared architectures")
    _put_architecture(flow, "a-spec.yaml", "with-controls")
    flow.put("base-only.tf", "locals { added_on_base = true }\n")
    base = flow.commit("Change only the base branch")
    flow.git("checkout", "-qb", "proposal", shared)
    _put_architecture(flow, "z-spec.yaml", "head-saved")
    head = flow.commit("Resize only the proposed architecture")
    outputs, report, body = flow.collect(
        action, CW_BASE_SHA=base, CW_HEAD_SHA=head, CW_SPEC="default.yaml", CW_DISCOVER_SPEC="true"
    )
    assert report["head_spec"] == "z-spec.yaml" and report["terraform_changes"] == 0
    assert "Selected one of 1 changed architecture paths" in body
    assert report["base_sha"] == base and report["head_sha"] == head
    assert report["cost_delta_monthly"] == pytest.approx(140.16)
    (call,) = flow.calls()
    assert call[call.index("--base-sha") + 1] == base
    assert call[call.index("--head-sha") + 1] == head
    assert flow.gate(action, outputs).returncode == 0
