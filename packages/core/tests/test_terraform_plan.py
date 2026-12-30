from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from cloudwright.terraform_plan import review_saved_plan, review_terraform_plan

FIXTURE = Path(__file__).parent / "fixtures" / "terraform_plan" / "mixed.json"
SOURCE = "a" * 40


def test_saved_plan_changes_comparison_fingerprint_and_requires_verified_source():
    from cloudwright.change_review import ChangeReviewOptions, review_plan_only

    raw = FIXTURE.read_bytes()
    metadata = {
        "producer": "terraform",
        "producer_version": "1.9.8",
        "source_revision": SOURCE,
        "digest": hashlib.sha256(raw).hexdigest(),
    }
    options = ChangeReviewOptions(requirements=["preview"])
    matched = review_saved_plan(raw, metadata, expected_revision=SOURCE)
    first = review_plan_only(matched, options, head_git_sha=SOURCE)
    assert first.decision == "satisfied"

    unverified = review_saved_plan(raw, metadata)
    assert review_plan_only(unverified, options, head_git_sha=None).decision == "missing-evidence"
    assert review_plan_only(matched, options, head_git_sha="b" * 40).decision == "missing-evidence"

    changed = raw + b"\n"
    evidence = review_saved_plan(
        changed, {**metadata, "digest": hashlib.sha256(changed).hexdigest()}, expected_revision=SOURCE
    )
    assert evidence.counts == matched.counts
    later = review_plan_only(evidence, options, head_git_sha=SOURCE)
    assert later.decision == "satisfied"
    assert later.fingerprint != first.fingerprint


def run_with(rows, **metadata):
    return review_terraform_plan(
        json.dumps(
            {
                "format_version": "1.2",
                "terraform_version": "1.9.8",
                "resource_changes": rows,
                **metadata,
            }
        )
    )


def test_plan_reports_both_replacement_orders_and_redacts_raw_values():
    raw = FIXTURE.read_bytes()
    plan = review_terraform_plan(raw, source_revision=SOURCE, expected_revision=SOURCE)
    assert plan.status == "complete"
    assert plan.revision_status == "matched"
    assert plan.source_revision == SOURCE
    assert plan.digest == hashlib.sha256(raw).hexdigest()
    assert plan.producer == "terraform"
    assert plan.producer_version == "1.9.8"
    assert plan.format_version == "1.2"
    assert plan.examined_resources == 6
    assert plan.counts.model_dump() == dict(create=1, update=1, delete=1, replace=2, read=0, move=0)
    assert [item.address for item in plan.changes] == [
        "example.create",
        "example.modify",
        "example.retire",
        "example.change_a",
        "example.change_b",
    ]
    assert plan.changes[0].unknown_paths == ["/region"]
    assert plan.changes[2].unknown_paths == []
    serialized = plan.model_dump_json()
    assert "CANARY_DO_NOT_RENDER" not in serialized
    assert "internal_note" not in serialized
    assert '"capacity"' not in serialized


def test_moved_resource_retains_previous_address_and_masks_for_each_keys():
    item = {
        "address": 'module.example.terraform_data.current["CANARY_DO_NOT_RENDER"]',
        "previous_address": 'terraform_data.prior["CANARY_DO_NOT_RENDER"]',
        "change": {
            "actions": ["no-op"],
            "after_unknown": {"items": [True, False, {"public": True, "private": True}]},
            "after_sensitive": {"items": [False, False, {"private": True}]},
        },
    }
    plan = run_with([item])
    assert plan.status == "complete"
    assert plan.counts.move == 1
    observed = plan.changes[0]
    assert observed.address == "module.example.terraform_data.current[*]"
    assert observed.previous_address == "terraform_data.prior[*]"
    assert observed.unknown_paths == ["/items/0", "/items/2/public"]
    assert "CANARY_DO_NOT_RENDER" not in plan.model_dump_json()


def test_plan_missing_stale_or_unsupported_has_no_fabricated_zero():
    assert review_terraform_plan(None).status == "missing"
    stale = review_terraform_plan(FIXTURE.read_bytes(), source_revision=SOURCE, expected_revision="b" * 40)
    assert stale.status == "stale"
    assert stale.revision_status == "mismatch"
    assert stale.counts is None
    assert stale.changes == []
    assert run_with([], format_version="2.0").status == "unsupported"
    assert run_with([], format_version="1.99").status == "complete"


@pytest.mark.parametrize(
    "data",
    [
        b"{not JSON",
        b'{"format_version":"1.2","format_version":"2.1"}',
        b'{"bogus": NaN}',
        b"\xff",
        "null",
    ],
)
def test_invalid_json_does_not_escape_or_emit_input(data):
    review = review_terraform_plan(data)
    assert review.status == "invalid"
    assert review.reason
    assert review.counts is None


def test_faulty_or_deferred_plans_have_partial_coverage():
    create = {"address": "terraform_data.one", "change": {"actions": ["create"]}}
    unsupported = {"address": "terraform_data.two", "change": {"actions": ["unknown_action"]}}
    review = run_with([create, unsupported])
    assert review.status == "partial"
    assert review.examined_resources == 2
    assert review.unsupported_actions == 1
    assert review.counts.create == 1
    assert run_with([], complete=False).status == "partial"
    assert run_with([], errored=True).status == "partial"
    assert run_with([create, create]).status == "invalid"


def test_state_summary_cannot_pass_as_empty_plan():
    state = '{"format_version":"1.0","terraform_version":"1.9.8","values":{"root_module":{}}}'
    assert review_terraform_plan(state).status == "invalid"
    empty = '{"format_version":"1.2","terraform_version":"1.9.8","configuration":{},"planned_values":{}}'
    assert review_terraform_plan(empty).counts.create == 0


def test_large_plan_rejected_before_decoding(monkeypatch):
    monkeypatch.setattr("cloudwright.terraform_plan.MAX_PLAN_BYTES", 24)
    report = review_terraform_plan(b"?" * 25)
    assert report.status == "invalid"
    assert report.digest is None
    assert "size limit" in report.reason
