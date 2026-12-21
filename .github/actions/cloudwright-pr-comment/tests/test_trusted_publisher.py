from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import stat
import zipfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location("publisher", Path(__file__).resolve().parents[1] / "publish_trusted.py")
publisher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publisher)

REPO = "owner/repository"
PAIR = ("a" * 40, "b" * 40)
RUN = 987
REPO_ID = 123
OMITTED_SCOPE = "d" * 64
PLAN = {
    "status": "complete",
    "preview_status": "passed",
    "source_revision": PAIR[1],
    "digest": "3" * 64,
    "producer": "terraform",
    "producer_version": "1.9.8",
    "revision_status": "matched",
    "examined_resources": 6,
    "unsupported_actions": 0,
    "counts": {"create": 1, "update": 1, "delete": 1, "replace": 2, "move": 1, "read": 0},
}
PASSING_CALM = {
    "schema": "passed",
    "pattern": "passed",
    "schema_digest": "75b94dadad753299bc4d81e8ba3f0051812ef7860d7ff06ab1381394517bc25a",
    "pattern_digest": "2" * 64,
    "validator_version": "1.75.0",
    "diagnostics": [],
}
STALE_PLAN = {
    "status": "stale",
    "preview_status": "unavailable",
    "source_revision": "e" * 64,
    "revision_status": "mismatch",
    "digest": "4" * 64,
}
REPORT = {
    "base_sha": PAIR[0],
    "head_sha": PAIR[1],
    "head_spec": "spec.json",
    "exit": 0,
    "terraform_changes": 0,
    "diagnostics": ["PRIVATE_EVIDENCE <img src=x>"],
    "review": {
        "cost": {
            "base": {"monthly_total": 575.59},
            "head": {"monthly_total": 715.75},
            "delta_monthly": 140.16,
            "currency": "USD",
        },
        "change_count": 1,
        "changes": [{"subject": "web", "field": "config.count", "before": 2, "after": 4, "operation": "updated"}],
        "introduced_blockers": 0,
        "findings": [{"code": "SOC 2:access_controls", "severity": "high", "disposition": "existing"}],
        "decision": "advisory",
        "checks": [{"name": "compliance", "status": "passed", "reason": "PRIVATE_CHECK_DETAIL"}],
    },
}


def test_comment_body_identifies_the_exact_run_attempt():
    original = publisher.render(REPORT, REPO, RUN, PAIR)
    first = publisher.render({**REPORT, "source_run_attempt": 1}, REPO, RUN, PAIR)
    next_run = publisher.render({**REPORT, "source_run_attempt": 2}, REPO, RUN, PAIR)
    assert f"/actions/runs/{RUN})" in original
    assert f"/actions/runs/{RUN}/attempts/1) · attempt 1" in first
    assert f"/actions/runs/{RUN}/attempts/2) · attempt 2" in next_run


def archive(text, *, name="review.json", mode=stat.S_IFREG):
    output = io.BytesIO()
    entry = zipfile.ZipInfo(name)
    entry.external_attr = mode << 16
    entry.compress_type = zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(output, "w") as zipped:
        zipped.writestr(entry, text)
    blob = output.getvalue()
    return blob, f"sha256:{hashlib.sha256(blob).hexdigest()}"


def pull(*, repo=REPO_ID, sha=PAIR[1], base=PAIR[0], association="COLLABORATOR", author="contributor"):
    return {
        "number": 42,
        "state": "open",
        "author_association": association,
        "user": {"login": author},
        "base": {"sha": base, "repo": {"id": REPO_ID}},
        "head": {"sha": sha, "ref": "candidate", "repo": {"id": repo}},
    }


def test_trusted_workflow_uses_default_branch_checkout_and_a_minimal_token():
    workflow = yaml.load(
        (ROOT / ".github/workflows/cloudwright-pr-comment-publish.yml").read_text(), Loader=yaml.BaseLoader
    )
    assert workflow["on"] == {"workflow_run": {"workflows": ["Cloudwright PR Preview"], "types": ["completed"]}}
    job = workflow["jobs"]["comment"]
    assert job["permissions"] == {"actions": "read", "contents": "read", "pull-requests": "write"}
    assert job["concurrency"]["cancel-in-progress"] == "false"
    checkout, publish = job["steps"]
    assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": "false"}
    assert publish["run"] == "python3 -I .github/actions/cloudwright-pr-comment/publish_trusted.py"


def test_validated_archive_is_rendered_locally_and_never_repeats_candidate_free_text():
    checked = publisher.unpack_review(*archive(json.dumps(REPORT)))
    comment = publisher.render(checked, REPO, RUN, PAIR)
    assert comment.startswith(publisher.MARKER + "\n")
    assert f"- Base commit `{PAIR[0]}`\n" in comment
    assert f"- Head commit `{PAIR[1]}`\n" in comment
    assert "USD 575.59 → USD 715.75 (change USD +140.16)" in comment
    assert "`web.config.count` updated (2 → 4)" in comment
    assert "`SOC 2:access_controls`, high, existing" in comment and "Introduced blockers: 0" in comment
    assert "PRIVATE" not in comment and "<img" not in comment
    assert "priced subtotal" not in comment and "omitted transfer estimates" not in comment
    with pytest.raises(publisher.PublishError, match="identities"):
        publisher.render(checked, REPO, RUN, tuple(reversed(PAIR)))


@pytest.mark.parametrize("extra_evidence", [False, True])
@pytest.mark.parametrize(
    ("code", "length"),
    [(f"PCI-DSS:encryption_in_transit:parallel:{'a' * 64}", 103), ("F" * 106, 106)],
)
def test_trusted_comment_keeps_the_complete_finding_code(code, length, extra_evidence):
    review = {
        **REPORT["review"],
        "introduced_blockers": 1,
        "findings": [{"code": code, "severity": "critical", "disposition": "introduced"}],
        "decision": "violated",
    }
    report = {**REPORT, "review": review}
    if extra_evidence:
        report.update(terraform_changes=1, terraform_plan=PLAN, calm=PASSING_CALM)
    checked = publisher.unpack_review(*archive(json.dumps(report)))

    assert len(code) == length
    body = publisher.render(checked, REPO, RUN, PAIR)
    assert f"`{code}`, critical, introduced" in body
    if extra_evidence:
        assert "Terraform plan coverage: `complete`" in body
        assert "CALM" in body


@pytest.mark.parametrize("code", ["A" * 107, "PCI-DSS: encr\tyption"])
def test_trusted_comment_rejects_invalid_finding_codes(code):
    review = {**REPORT["review"], "findings": [{"code": code, "severity": "high", "disposition": "existing"}]}

    with pytest.raises(publisher.PublishError, match="Unexpected published finding code"):
        publisher.render({**REPORT, "review": review}, REPO, RUN, PAIR)


def test_trusted_comment_still_accepts_legacy_finding_codes_with_leading_underscore():
    code = "_legacy:review"
    review = {**REPORT["review"], "findings": [{"code": code, "severity": "high", "disposition": "existing"}]}

    body = publisher.render({**REPORT, "review": review}, REPO, RUN, PAIR)

    assert f"`{code}`, high, existing" in body


@pytest.mark.parametrize("extra_evidence", [False, True])
def test_trusted_comment_reports_pricing_coverage_from_the_redacted_archive(extra_evidence):
    review = REPORT["review"]
    result = {
        **REPORT,
        "review": {
            **review,
            "cost": {
                **review["cost"],
                "base": {
                    "monthly_total": 575.59,
                    "priced_subtotal": 575.59,
                    "priced_rows": 4,
                    "reported_rows": 4,
                    "unpriced_count": 0,
                    "omitted_transfers": 3,
                    "confidence": "high",
                    "pricing_confidence_detail": "PRIVATE_CATALOG_DESCRIPTION",
                },
                "head": {
                    "monthly_total": 715.75,
                    "priced_subtotal": 715.75,
                    "priced_rows": 3,
                    "reported_rows": 4,
                    "unpriced_count": 1,
                    "omitted_transfers": 3,
                    "confidence": "low",
                },
            },
        },
    }
    if extra_evidence:
        result.update(terraform_plan=PLAN, calm=PASSING_CALM)
    checked = publisher.unpack_review(*archive(json.dumps(result)))
    body = publisher.render(checked, REPO, RUN, PAIR)
    assert "### Priced monthly subtotals" in body
    assert "USD 575.59 → USD 715.75 (change unknown)" in body
    assert "- Base priced subtotal: USD 575.59." in body
    assert "- Head priced subtotal: USD 715.75." in body
    assert "- Base priced rows: 4/4." in body
    assert "- Head priced rows: 3/4." in body
    assert "- Base unpriced components: 0." in body
    assert "- Head unpriced components: 1." in body
    assert "- Base omitted transfer estimates for 3 connections." in body
    assert "- Head omitted transfer estimates for 3 connections." in body
    assert "- Base pricing confidence: `high`." in body
    assert "- Head pricing confidence: `low`." in body
    assert "PRIVATE_CATALOG_DESCRIPTION" not in body
    if extra_evidence:
        assert "- Candidate-reported Terraform plan coverage: `complete`. Preview check: `passed`." in body
        assert "- Candidate-reported CALM schema: `passed`. Pattern result: `passed`." in body


@pytest.mark.parametrize(
    ("base_omitted", "head_omitted", "heading", "change"),
    [
        (0, 0, "Monthly estimates", "USD +140.16"),
        (3, 3, "Priced monthly subtotals", "unknown"),
        (3, 2, "Priced monthly subtotals", "unknown"),
        (0, 3, "Priced monthly subtotals", "unknown"),
        (0, None, "Priced monthly subtotals", "unknown"),
        (None, 0, "Priced monthly subtotals", "unknown"),
    ],
)
def test_legacy_estimates_use_recorded_transfer_coverage(base_omitted, head_omitted, heading, change):
    review = REPORT["review"]
    cost = {
        **review["cost"],
        "base": {"monthly_total": 575.59, "unpriced_count": 0, "omitted_transfers": base_omitted},
        "head": {"monthly_total": 715.75, "unpriced_count": 0, "omitted_transfers": head_omitted},
    }
    body = publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)
    assert f"### {heading}" in body
    assert f"USD 575.59 → USD 715.75 (change {change})" in body


def test_legacy_quote_row_counts_can_mark_component_coverage_incomplete():
    review = REPORT["review"]
    cost = {
        **review["cost"],
        "base": {
            "monthly_total": 575.59,
            "unpriced_count": 0,
            "omitted_transfers": 3,
            "priced_rows": 4,
            "reported_rows": 4,
        },
        "head": {
            "monthly_total": 715.75,
            "unpriced_count": 0,
            "omitted_transfers": 3,
            "priced_rows": 3,
            "reported_rows": 4,
        },
    }
    body = publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)
    assert "### Priced monthly subtotals" in body
    assert "USD 575.59 → USD 715.75 (change unknown)" in body


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("subtotal", [0, 120])
def test_subtotal_without_a_total_stays_in_the_pricing_headline(legacy, subtotal):
    review = REPORT["review"]
    cost = {
        **review["cost"],
        "head": {"monthly_total": None, "priced_subtotal": subtotal, "omitted_transfers": 0},
        "delta_monthly": None,
    }
    if not legacy:
        cost["delta_basis"] = None
    body = publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)
    base = "USD 575.59" if legacy else "unknown"
    assert f"### Priced monthly subtotals\n\n{base} → USD {subtotal:.2f} (change unknown)" in body
    assert f"- Head priced subtotal: USD {subtotal:.2f}." in body
    assert "- Head omitted transfer estimates for 0 connections." in body


@pytest.mark.parametrize("legacy", [False, True])
def test_incomplete_pricing_displays_the_subtotal_when_it_differs_from_the_monthly_amount(legacy):
    review = REPORT["review"]
    cost = {
        **review["cost"],
        "head": {"monthly_total": 715.75, "priced_subtotal": 650, "unpriced_count": 1, "omitted_transfers": 3},
        "delta_monthly": None,
    }
    if not legacy:
        cost["delta_basis"] = None

    body = publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)

    assert "### Priced monthly subtotals" in body
    base = "USD 575.59" if legacy else "unknown"
    assert f"{base} → USD 650.00 (change unknown)" in body
    assert "USD 715.75" not in body


def test_explicit_null_basis_does_not_relabel_an_incomplete_monthly_amount_as_a_subtotal():
    review = REPORT["review"]
    cost = {
        **review["cost"],
        "head": {"monthly_total": 715.75, "omitted_transfers": 3},
        "delta_monthly": None,
        "delta_basis": None,
    }

    body = publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)

    assert "### Priced monthly subtotals" in body
    assert "unknown → unknown (change unknown)" in body
    assert "USD 575.59" not in body
    assert "USD 715.75" not in body


@pytest.mark.parametrize(
    ("delta_monthly", "base_scope", "head_scope", "shown"),
    [
        (140.16, None, None, "unknown"),
        (100, None, None, "unknown"),
        (100, OMITTED_SCOPE, OMITTED_SCOPE, "USD +100.00"),
        (100, None, OMITTED_SCOPE, "unknown"),
        (100, OMITTED_SCOPE, "e" * 64, "unknown"),
    ],
)
def test_legacy_delta_uses_comparable_subtotals_before_showing_a_change(delta_monthly, base_scope, head_scope, shown):
    review = REPORT["review"]
    coverage = {"unpriced_count": 0, "omitted_transfers": 3}
    cost = {
        **review["cost"],
        "base": {"monthly_total": 575.59, "priced_subtotal": 500, **coverage},
        "head": {"monthly_total": 715.75, "priced_subtotal": 600, **coverage},
        "delta_monthly": delta_monthly,
    }
    cost["base"]["omitted_transfer_scope_sha256"] = base_scope
    cost["head"]["omitted_transfer_scope_sha256"] = head_scope

    body = publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)

    assert f"USD 500.00 → USD 600.00 (change {shown})" in body
    assert "SOC 2:access_controls" in body


@pytest.mark.parametrize(
    "base",
    [
        None,
        {"priced_rows": None, "reported_rows": None, "unpriced_count": 0, "omitted_transfers": 0},
        {"priced_rows": None, "reported_rows": None, "unpriced_count": None, "omitted_transfers": None},
    ],
)
def test_a_first_architecture_can_show_a_head_estimate_without_a_base(base):
    review = REPORT["review"]
    head = {"monthly_total": 120, "priced_rows": 4, "reported_rows": 4, "unpriced_count": 0, "omitted_transfers": 0}
    cost = {**review["cost"], "base": base, "head": head, "delta_monthly": None, "delta_basis": None}
    body = publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)
    assert "### Monthly estimates\n\nunknown → USD 120.00 (change unknown)" in body
    assert "Base unpriced components" not in body
    assert "Base omitted transfer estimates" not in body


@pytest.mark.parametrize("status", ["missing", "failed"])
@pytest.mark.parametrize("amount_field", ["monthly_total", "priced_subtotal"])
def test_no_change_from_an_unavailable_price(status, amount_field):
    review = REPORT["review"]
    base = {"status": status, "priced_rows": 0, "reported_rows": 0, "unpriced_count": 0, "omitted_transfers": 0}
    cost = {**review["cost"], "base": base, "delta_monthly": None, "delta_basis": None}
    report = {**REPORT, "review": {**review, "cost": cost}}
    body = publisher.render(report, REPO, RUN, PAIR)
    assert "unknown → USD 715.75 (change unknown)" in body
    assert "Base pricing coverage is unavailable." in body
    assert "Base priced rows" not in body
    assert "Base omitted transfer estimates" not in body

    base[amount_field] = 575.59
    with pytest.raises(publisher.PublishError, match="Unavailable pricing cannot include amounts"):
        publisher.render(report, REPO, RUN, PAIR)


def test_mixed_coverage_headline_uses_each_sides_explicit_subtotal():
    review = REPORT["review"]
    cost = {
        **review["cost"],
        "base": {"monthly_total": 150, "priced_subtotal": 100, "omitted_transfers": 0},
        "head": {"monthly_total": None, "priced_subtotal": 120, "omitted_transfers": 1},
        "delta_basis": None,
        "delta_monthly": None,
    }
    body = publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)

    assert "### Priced monthly subtotals\n\nUSD 100.00 → USD 120.00 (change unknown)" in body
    assert "USD 150.00" not in body


def test_legacy_delta_with_unequal_coverage_still_checks_arithmetic():
    review = REPORT["review"]
    cost = {
        **review["cost"],
        "base": {"monthly_total": 100, "omitted_transfers": 0},
        "head": {"monthly_total": 120, "omitted_transfers": 1},
        "delta_monthly": -20,
    }
    with pytest.raises(publisher.PublishError, match="change does not match"):
        publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)


@pytest.mark.parametrize("status", [None, "estimated", "saved"])
@pytest.mark.parametrize("transfer_in_total", [(0, 0), (40, 60)])
def test_explicit_monthly_total_change_uses_complete_estimates(status, transfer_in_total):
    review = REPORT["review"]
    coverage = {"priced_rows": 4, "reported_rows": 4, "unpriced_count": 0, "omitted_transfers": 0}
    cost = {
        **review["cost"],
        "delta_basis": "monthly-total",
    }
    for side, transfer in zip(("base", "head"), transfer_in_total, strict=True):
        amount = review["cost"][side]["monthly_total"]
        cost[side] = dict(coverage, monthly_total=amount, priced_subtotal=amount - transfer)
        if status is not None:
            cost[side]["status"] = status
    body = publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)

    assert "### Monthly estimates" in body
    assert "USD 575.59 → USD 715.75 (change USD +140.16)" in body
    cost["delta_monthly"] = 140.15
    with pytest.raises(publisher.PublishError, match="change does not match"):
        publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)


def test_explicit_monthly_total_cannot_be_smaller_than_the_priced_subtotal():
    review = REPORT["review"]
    coverage = {"priced_rows": 4, "reported_rows": 4, "unpriced_count": 0, "omitted_transfers": 0}
    cost = {
        **review["cost"],
        "base": {**review["cost"]["base"], **coverage},
        "head": {**review["cost"]["head"], **coverage, "priced_subtotal": 900},
        "delta_basis": "monthly-total",
    }
    with pytest.raises(publisher.PublishError, match="Priced subtotal exceeds the complete monthly total"):
        publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)


@pytest.mark.parametrize("basis", ["monthly-total", "priced-subtotal"])
def test_explicit_price_basis_with_missing_delta_is_rejected(basis):
    review = REPORT["review"]
    coverage = {"priced_rows": 4, "reported_rows": 4, "unpriced_count": 0, "omitted_transfers": 0}
    base = {**review["cost"]["base"], **coverage}
    head = {**review["cost"]["head"], **coverage}
    if basis == "priced-subtotal":
        for estimate in (base, head):
            estimate.update(monthly_total=None, priced_subtotal=estimate["monthly_total"], omitted_transfers=3)
    cost = {**review["cost"], "base": base, "head": head, "delta_basis": basis, "delta_monthly": None}

    with pytest.raises(publisher.PublishError, match="Price change and basis must appear together"):
        publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)


@pytest.mark.parametrize("side", ["base", "head"])
@pytest.mark.parametrize(
    ("missing_fields", "extra_fields"),
    [
        (("priced_rows", "reported_rows"), {}),
        (("priced_rows",), {}),
        (("unpriced_count",), {}),
        (("omitted_transfers",), {}),
        ((), {"priced_rows": 3}),
        ((), {"unpriced_count": 1}),
        ((), {"omitted_transfers": 3}),
        ((), {"status": "partial"}),
        ((), {"status": "failed"}),
        ((), {"status": "missing"}),
    ],
)
def test_explicit_monthly_total_rejects_incomplete_or_unknown_coverage(side, missing_fields, extra_fields):
    review = REPORT["review"]
    coverage = {"priced_rows": 4, "reported_rows": 4, "unpriced_count": 0, "omitted_transfers": 0}
    cost = {
        **review["cost"],
        "base": {**review["cost"]["base"], **coverage},
        "head": {**review["cost"]["head"], **coverage},
        "delta_basis": "monthly-total",
    }
    for field in missing_fields:
        del cost[side][field]
    cost[side].update(extra_fields)

    error = (
        "Unavailable pricing cannot include amounts"
        if extra_fields.get("status") in ("missing", "failed")
        else "Monthly total change requires complete pricing coverage"
    )
    with pytest.raises(publisher.PublishError, match=error):
        publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)


@pytest.mark.parametrize(
    ("omitted", "scope", "error"),
    [
        (0, OMITTED_SCOPE, "requires comparable transfer coverage"),
        (3, None, "requires matching transfer scope"),
        (1, OMITTED_SCOPE, None),
        (3, OMITTED_SCOPE, None),
    ],
)
def test_priced_subtotal_change_uses_the_subtotal_amounts(omitted, scope, error):
    review = REPORT["review"]
    coverage = {
        "status": "partial",
        "priced_rows": 4,
        "reported_rows": 4,
        "unpriced_count": 0,
        "omitted_transfers": omitted,
    }
    if scope is not None:
        coverage["omitted_transfer_scope_sha256"] = scope
    cost = {
        **review["cost"],
        "base": {"monthly_total": None, "priced_subtotal": 575.59, **coverage},
        "head": {"monthly_total": None, "priced_subtotal": 715.75, **coverage},
        "delta_basis": "priced-subtotal",
    }
    if error:
        with pytest.raises(publisher.PublishError, match=error):
            publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)
        return
    body = publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)
    assert "### Priced monthly subtotals" in body
    assert "USD 575.59 → USD 715.75 (change USD +140.16)" in body
    connections = "1 connection" if omitted == 1 else "3 connections"
    assert f"- Head omitted transfer estimates for {connections}." in body
    assert OMITTED_SCOPE not in body


@pytest.mark.parametrize("side", ["base", "head"])
@pytest.mark.parametrize(
    ("basis", "changes", "message"),
    [
        (None, {}, "basis must appear together"),
        ("other", {}, "Unexpected price change basis"),
        ("monthly-total", {}, "requires complete pricing coverage"),
        ("priced-subtotal", {"omitted_transfers": 2}, "requires comparable transfer coverage"),
        ("priced-subtotal", {"unpriced_count": 1}, "requires comparable transfer coverage"),
        ("priced-subtotal", {"status": "failed"}, "Unavailable pricing cannot include amounts"),
        ("priced-subtotal", {"status": "missing"}, "Unavailable pricing cannot include amounts"),
        ("priced-subtotal", {"priced_rows": None}, "requires comparable transfer coverage"),
        ("priced-subtotal", {"reported_rows": None}, "requires comparable transfer coverage"),
        ("priced-subtotal", {"monthly_total": 700}, "requires comparable transfer coverage"),
        ("priced-subtotal", {"priced_subtotal": 700}, "change does not match"),
        ("priced-subtotal", {"priced_subtotal": None}, "change does not match"),
        ("priced-subtotal", {"omitted_transfer_scope_sha256": None}, "requires matching transfer scope"),
        ("priced-subtotal", {"omitted_transfer_scope_sha256": "e" * 64}, "requires matching transfer scope"),
        ("priced-subtotal", {"omitted_transfer_scope_sha256": "D" * 64}, "Unexpected omitted transfer scope"),
        ("priced-subtotal", {"omitted_transfer_scope_sha256": "d" * 63}, "Unexpected omitted transfer scope"),
    ],
)
def test_priced_subtotal_change_checks_coverage_and_amounts(side, basis, changes, message):
    review = REPORT["review"]
    coverage = {
        "priced_rows": 4,
        "reported_rows": 4,
        "unpriced_count": 0,
        "omitted_transfers": 3,
        "omitted_transfer_scope_sha256": OMITTED_SCOPE,
    }
    cost = {
        **review["cost"],
        "base": {"monthly_total": None, "priced_subtotal": 575.59, **coverage},
        "head": {"monthly_total": None, "priced_subtotal": 715.75, **coverage},
        "delta_basis": basis,
    }
    cost[side].update(changes)
    with pytest.raises(publisher.PublishError, match=message):
        publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)


def test_legacy_priced_subtotal_change_is_unknown_with_partial_row_counts():
    review = REPORT["review"]
    cost = {
        **review["cost"],
        "base": {"monthly_total": 575.59, "unpriced_count": 0, "omitted_transfers": 3, "reported_rows": 4},
        "head": {"monthly_total": 715.75, "unpriced_count": 0, "omitted_transfers": 3, "reported_rows": 4},
    }

    body = publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)

    assert "USD 575.59 → USD 715.75 (change unknown)" in body
    assert "- Head priced rows: unknown/4." in body


@pytest.mark.parametrize(
    ("coverage", "message"),
    [
        ({"priced_subtotal": 10**13}, "Unexpected published price"),
        ({"status": "unknown"}, "Unexpected price status"),
        ({"unpriced_count": True}, "Unexpected published count"),
        ({"omitted_transfers": -1}, "Unexpected published count"),
        ({"priced_rows": 5, "reported_rows": 4}, "Priced rows exceed"),
        ({"confidence": "PRIVATE_FAKE_DETAIL"}, "Unexpected pricing confidence"),
    ],
)
def test_rejects_unsafe_pricing_coverage(coverage, message):
    review = REPORT["review"]
    cost = {**review["cost"], "head": {**review["cost"]["head"], **coverage}}
    with pytest.raises(publisher.PublishError, match=message):
        publisher.render({**REPORT, "review": {**review, "cost": cost}}, REPO, RUN, PAIR)


def test_hidden_spec_path_and_price_delta_are_checked_for_publication():
    report = {**REPORT, "head_spec": ".cloudwright/spec.json"}
    assert "`.cloudwright/spec.json`" in publisher.render(report, REPO, RUN, PAIR)
    with pytest.raises(publisher.PublishError, match="spec path"):
        publisher.render({**report, "head_spec": "../spec.json"}, REPO, RUN, PAIR)
    for wrong in (-140.16, 140.15):
        review = {**REPORT["review"], "cost": {**REPORT["review"]["cost"], "delta_monthly": wrong}}
        with pytest.raises(publisher.PublishError, match="change does not match"):
            publisher.render({**report, "review": review}, REPO, RUN, PAIR)


def test_publishes_only_bound_plan_counts_and_calm_routes():
    plan = {**PLAN, "changes": [{"resource": "PRIVATE_ADDRESS", "value": "PRIVATE_DATA"}]}
    calm = {
        **PASSING_CALM,
        "pattern": "failed",
        "diagnostics": [
            {
                "relationship": "database-access",
                "expected": ["web", "db"],
                "actual": ["alb", "db"],
                "value": "PRIVATE_DATA",
            },
        ],
    }
    report = {**REPORT, "terraform_changes": 1, "terraform_plan": plan, "calm": calm}
    comment = publisher.render(report, REPO, RUN, PAIR)
    assert "Candidate-reported Terraform plan coverage: `complete`. Preview check: `passed`." in comment
    assert "Independent saved-plan verification unavailable." in comment
    assert "Planned actions: 1 create, 1 update, 1 delete, 2 replace, 0 read, 1 move." in comment
    assert "- Terraform producer version: `1.9.8`." in comment
    assert f"- Terraform plan digest: `{PLAN['digest']}`." in comment
    assert comment.count("`database-access` expects `web → db`. Actual `alb → db`.") == 1
    assert "PRIVATE" not in comment
    with pytest.raises(publisher.PublishError, match="reviewed head"):
        publisher.render({**report, "terraform_plan": {**plan, "source_revision": "a" * 64}}, REPO, RUN, PAIR)
    with pytest.raises(publisher.PublishError, match="provenance"):
        publisher.render({**report, "calm": {**calm, "pattern_digest": None}}, REPO, RUN, PAIR)


def test_can_publish_stale_plan_provenance_without_claiming_coverage():
    report = {
        **REPORT,
        "terraform_changes": 1,
        "terraform_plan": STALE_PLAN,
    }
    result = publisher.render(report, REPO, RUN, PAIR)
    assert "Terraform plan coverage: `stale`. Preview check: `unavailable`" in result
    assert f"- Terraform plan source: `{'e' * 64}`." in result


@pytest.mark.parametrize(
    "overrides",
    [{"source_revision": None}, {"source_revision": PAIR[1]}, {"digest": None}, {"revision_status": "unverified"}],
)
def test_stale_plan_needs_a_different_source_and_plan_digest(overrides):
    report = {**REPORT, "terraform_plan": {**STALE_PLAN, **overrides}}
    with pytest.raises(publisher.PublishError, match="Inconsistent stale Terraform source"):
        publisher.render(report, REPO, RUN, PAIR)


def test_legacy_terraform_report_keeps_the_unavailable_bullet():
    comment = publisher.render({**REPORT, "terraform_changes": 1}, REPO, RUN, PAIR)
    assert "- Terraform-related paths changed: 1. Preview evidence unavailable.\n" in comment


@pytest.mark.parametrize("name", ["preview", "pattern", "Terraform preview", "terraform-plan-preview"])
@pytest.mark.parametrize("plan", [None, STALE_PLAN])
def test_generic_checks_cannot_publish_a_passing_preview_or_pattern(name, plan):
    review = {**REPORT["review"], "checks": [{"name": name, "status": "passed"}]}
    report = {**REPORT, "review": review, "terraform_changes": 1, "terraform_plan": plan}
    body = publisher.render(report, REPO, RUN, PAIR)
    assert f"- `{name}`: `passed`" not in body
    assert "Preview evidence unavailable." in body if plan is None else "Preview check: `unavailable`" in body


@pytest.mark.parametrize("status", ["failed", "skipped", "partial", "unavailable"])
def test_preserves_legacy_preview_and_pattern_rows(status):
    review = {**REPORT["review"], "checks": [{"name": name, "status": status} for name in ("preview", "pattern")]}
    report = {**REPORT, "exit": 1, "review": review}
    body = publisher.render(report, REPO, RUN, PAIR)
    assert f"- `preview`: `{status}`" in body
    assert f"- `pattern`: `{status}`" in body
    assert "- Policy verdict: `advisory`" in body
    assert "Review outcome: **required check failed**." in body


@pytest.mark.parametrize("name", ["preview", "pattern"])
def test_unsubstantiated_legacy_pass_keeps_candidate_attribution(name):
    review = {**REPORT["review"], "decision": "satisfied", "checks": [{"name": name, "status": "passed"}]}
    body = publisher.render({**REPORT, "review": review, "terraform_changes": 1}, REPO, RUN, PAIR)
    assert f"- `{name}`: `passed`" not in body
    assert "- Candidate policy verdict: `satisfied`" in body


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"producer_version": None}, "reviewed head"),
        ({"digest": None}, "reviewed head"),
        ({"digest": "x" * 64}, "Unexpected evidence digest"),
        ({"source_revision": PAIR[0]}, "reviewed head"),
        ({"counts": None}, "reviewed head"),
        ({"producer": None}, "reviewed head"),
        ({"revision_status": "unverified"}, "reviewed head"),
        ({"unsupported_actions": 1}, "unsupported actions"),
        ({"preview_status": "skipped"}, "coverage and preview state"),
        ({"status": "partial"}, "coverage and preview state"),
        ({"examined_resources": 0}, "exceed examined resources"),
        ({"status": "partial", "preview_status": "partial", "unsupported_actions": 1}, "exceed examined resources"),
    ],
)
def test_rejects_complete_plan_without_head_bound_supported_evidence(overrides, message):
    report = {**REPORT, "terraform_plan": {**PLAN, **overrides}}
    with pytest.raises(publisher.PublishError, match=message):
        publisher.render(report, REPO, RUN, PAIR)


def test_plan_rejects_extra_action_names():
    plan = {**PLAN, "counts": {**PLAN["counts"], "destroy": 1}}
    with pytest.raises(publisher.PublishError, match="Unexpected Terraform action counts"):
        publisher.render({**REPORT, "terraform_plan": plan}, REPO, RUN, PAIR)


@pytest.mark.parametrize(
    ("status", "preview"),
    [("missing", "skipped"), ("stale", "unavailable"), ("invalid", "failed"), ("unsupported", "unavailable")],
)
def test_unexamined_plan_states_reject_action_counts(status, preview):
    plan = {"status": status, "preview_status": preview, "counts": PLAN["counts"]}
    with pytest.raises(publisher.PublishError, match="cannot include action counts"):
        publisher.render({**REPORT, "terraform_plan": plan}, REPO, RUN, PAIR)


@pytest.mark.parametrize(
    ("status", "preview", "metadata"),
    [
        ("missing", "skipped", {}),
        ("invalid", "failed", {}),
        ("invalid", "failed", {"source_revision": PAIR[1], "digest": PLAN["digest"], "revision_status": "matched"}),
        (
            "unsupported",
            "unavailable",
            {"source_revision": PAIR[1], "digest": PLAN["digest"], "revision_status": "matched"},
        ),
    ],
)
def test_renders_valid_unexamined_plan_states(status, preview, metadata):
    plan = {"status": status, "preview_status": preview, **metadata}
    body = publisher.render({**REPORT, "terraform_plan": plan}, REPO, RUN, PAIR)
    assert f"Candidate-reported Terraform plan coverage: `{status}`. Preview check: `{preview}`." in body
    assert "Planned actions:" not in body


@pytest.mark.parametrize(
    "metadata",
    [
        {"source_revision": PAIR[0]},
        {"digest": PLAN["digest"]},
        {"producer_version": "1.9.8"},
        {"revision_status": "matched"},
    ],
)
def test_missing_plan_cannot_publish_provenance(metadata):
    plan = {"status": "missing", "preview_status": "skipped", **metadata}
    with pytest.raises(publisher.PublishError, match="Missing Terraform evidence"):
        publisher.render({**REPORT, "terraform_plan": plan}, REPO, RUN, PAIR)


@pytest.mark.parametrize("status, preview", [("invalid", "failed"), ("unsupported", "unavailable")])
def test_unexamined_plan_with_another_source_must_be_stale(status, preview):
    plan = {**STALE_PLAN, "status": status, "preview_status": preview}
    with pytest.raises(publisher.PublishError, match="Terraform"):
        publisher.render({**REPORT, "terraform_plan": plan}, REPO, RUN, PAIR)


def test_unchanged_resources_need_no_action_count():
    plan = {**PLAN, "examined_resources": 7}
    body = publisher.render({**REPORT, "terraform_plan": plan}, REPO, RUN, PAIR)
    assert "- Examined resources: 7. Unsupported actions: 0." in body


def test_reports_supported_action_counts_in_a_partial_plan():
    plan = {**PLAN, "status": "partial", "preview_status": "partial", "examined_resources": 7, "unsupported_actions": 1}
    body = publisher.render({**REPORT, "terraform_plan": plan}, REPO, RUN, PAIR)
    assert "- Candidate-reported Terraform plan coverage: `partial`. Preview check: `partial`." in body
    assert "- Examined resources: 7. Unsupported actions: 1." in body
    assert "- Planned actions: 1 create, 1 update, 1 delete, 2 replace, 0 read, 1 move." in body


def test_terraform_only_artifact_renders_coverage_without_a_paired_review():
    report = {**REPORT, "review": None, "terraform_changes": 1, "terraform_plan": PLAN}
    checked = publisher.unpack_review(*archive(json.dumps(report)))
    body = publisher.render(checked, REPO, RUN, PAIR)
    assert "Candidate-reported Terraform plan coverage: `complete`. Preview check: `passed`." in body
    assert "Independent saved-plan verification unavailable." in body
    assert "Planned actions: 1 create, 1 update, 1 delete, 2 replace, 0 read, 1 move." in body


def test_terraform_evidence_alone_marks_the_paired_verdict_as_candidate_reported():
    review = {**REPORT["review"], "decision": "satisfied"}
    report = {**REPORT, "review": review, "terraform_plan": PLAN}
    body = publisher.render(report, REPO, RUN, PAIR)
    assert "- Candidate policy verdict: `satisfied`" in body


def test_invalid_plan_preserves_the_producer_version_if_the_head_matches():
    plan = {
        "status": "invalid",
        "preview_status": "failed",
        "source_revision": PAIR[1],
        "digest": PLAN["digest"],
        "revision_status": "matched",
        "producer_version": PLAN["producer_version"],
    }
    body = publisher.render({**REPORT, "terraform_plan": plan}, REPO, RUN, PAIR)
    assert "Candidate-reported Terraform plan coverage: `invalid`. Preview check: `failed`." in body
    assert "- Terraform producer version: `1.9.8`." in body


def test_invalid_plan_without_a_digest_cannot_publish_its_unverified_source():
    plan = {
        "status": "invalid",
        "preview_status": "failed",
        "source_revision": PAIR[0],
        "revision_status": "unverified",
    }
    body = publisher.render({**REPORT, "terraform_plan": plan}, REPO, RUN, PAIR)
    assert "Candidate-reported Terraform plan coverage: `invalid`. Preview check: `failed`." in body
    assert "Terraform plan source:" not in body


def test_passing_calm_publishes_pinned_digests_and_version():
    body = publisher.render({**REPORT, "calm": PASSING_CALM}, REPO, RUN, PAIR)
    assert "Candidate-reported CALM schema: `passed`. Pattern result: `passed`" in body
    assert "Independent approval of the CALM pattern unavailable." in body
    assert "Candidate policy verdict:" in body
    assert f"CALM schema digest: `{PASSING_CALM['schema_digest']}`" in body
    assert f"CALM pattern digest: `{PASSING_CALM['pattern_digest']}`" in body
    assert "CALM validator version: `1.75.0`" in body


def test_generic_calm_checks_cannot_contradict_dedicated_evidence():
    review = {
        **REPORT["review"],
        "checks": [
            {"name": "calm-schema", "status": "error"},
            {"name": "pattern", "status": "failed"},
            {"name": "preview", "status": "failed"},
        ],
    }
    calm = {**PASSING_CALM, "schema": "error", "pattern": "skipped"}
    body = publisher.render({**REPORT, "calm": calm, "terraform_plan": PLAN, "review": review}, REPO, RUN, PAIR)
    assert "Candidate-reported CALM schema: `error`. Pattern result: `skipped`" in body
    assert "Preview check: `passed`." in body
    assert "- `calm-schema`:" not in body
    assert "- `pattern`:" not in body
    assert "- `preview`:" not in body


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"schema": "failed"}, "lacks its schema result"),
        ({"schema_digest": "0" * 64}, "release pin"),
        ({"validator_version": "0.0.0"}, "release pin"),
        ({"pattern": "skipped", "schema_digest": "0" * 64}, "release pin"),
        ({"pattern": "skipped", "validator_version": "0.0.0"}, "release pin"),
    ],
)
def test_rejects_calm_verdicts_without_the_pinned_schema_and_validator(overrides, message):
    with pytest.raises(publisher.PublishError, match=message):
        publisher.render({**REPORT, "calm": {**PASSING_CALM, **overrides}}, REPO, RUN, PAIR)


def test_passing_calm_cannot_include_a_mismatched_relationship():
    diagnostic = {"relationship": "database-access", "expected": ["web", "db"], "actual": ["alb", "db"]}
    report = {**REPORT, "calm": {**PASSING_CALM, "diagnostics": [diagnostic]}}
    with pytest.raises(publisher.PublishError, match="CALM endpoint mismatch"):
        publisher.render(report, REPO, RUN, PAIR)


@pytest.mark.parametrize(
    ("expected", "actual", "message"),
    [
        (["web"], ["alb"], "Unexpected CALM relationship endpoints"),
        (["web", "db"], ["web", "db"], "CALM endpoint mismatch"),
    ],
)
def test_calm_mismatch_requires_distinct_routes_with_both_endpoints(expected, actual, message):
    diagnostic = {"relationship": "database-access", "expected": expected, "actual": actual}
    calm = {**PASSING_CALM, "pattern": "failed", "diagnostics": [diagnostic]}
    with pytest.raises(publisher.PublishError, match=message):
        publisher.render({**REPORT, "calm": calm}, REPO, RUN, PAIR)


def test_rejects_conflicting_calm_diagnostics_for_one_relationship():
    diagnostic = {"relationship": "database-access", "expected": ["web", "db"], "actual": ["alb", "db"]}
    duplicate = {**diagnostic, "actual": ["worker", "db"]}
    calm = {**PASSING_CALM, "pattern": "failed", "diagnostics": [diagnostic, duplicate]}
    with pytest.raises(publisher.PublishError, match="Duplicate CALM relationship diagnostic"):
        publisher.render({**REPORT, "calm": calm}, REPO, RUN, PAIR)


def test_rejects_unpinned_validator_text_in_failed_calm_evidence():
    calm = {**PASSING_CALM, "schema": "error", "pattern": "skipped", "validator_version": "Arbitrary published caption"}
    with pytest.raises(publisher.PublishError, match="does not match the release pin"):
        publisher.render({**REPORT, "calm": calm}, REPO, RUN, PAIR)


@pytest.mark.parametrize(
    ("payload", "name", "mode"),
    [
        ('{"exit": 1, "exit": 0}', "review.json", stat.S_IFREG),
        ('{"x":NaN}', "review.json", stat.S_IFREG),
        ("{}", "../review.json", stat.S_IFREG),
        ("{}", "review.json", stat.S_IFLNK),
    ],
)
def test_rejects_malformed_ambiguous_or_unbounded_archive(payload, name, mode):
    with pytest.raises(publisher.PublishError):
        publisher.unpack_review(*archive(payload, name=name, mode=mode))


def test_rejects_a_valid_json_report_that_exceeds_the_limit():
    large = json.dumps({"padding": "x" * publisher.MAX_JSON})
    with pytest.raises(publisher.PublishError, match="Unexpected candidate archive entry"):
        publisher.unpack_review(*archive(large))


def test_artifact_digest_and_run_association_are_verified_before_download(monkeypatch):
    blob, digest = archive(json.dumps(REPORT))
    owner = {"id": RUN, "repository_id": REPO_ID, "head_repository_id": REPO_ID, "head_sha": PAIR[1]}
    artifact = {
        "id": 19,
        "name": f"{publisher.ARTIFACT}-2",
        "expired": False,
        "size_in_bytes": len(blob),
        "digest": digest,
        "workflow_run": owner,
    }
    monkeypatch.setattr(publisher, "api", lambda endpoint: {"total_count": 1, "artifacts": [artifact]})
    downloads = []

    def download(endpoint, **kwargs):
        downloads.append(endpoint)
        return blob

    monkeypatch.setattr(publisher, "gh", download)
    assert publisher.get_review(REPO, RUN, REPO_ID, PAIR[1], 2) == REPORT
    assert downloads == [f"repos/{REPO}/actions/artifacts/19/zip"]
    owner["id"] = RUN + 1
    with pytest.raises(publisher.PublishError, match="source run"):
        publisher.get_review(REPO, RUN, REPO_ID, PAIR[1], 2)
    owner["id"] = RUN
    owner["head_sha"] = PAIR[0]
    with pytest.raises(publisher.PublishError, match="source run"):
        publisher.get_review(REPO, RUN, REPO_ID, PAIR[1], 2)
    assert len(downloads) == 1
    owner["head_sha"] = PAIR[1]
    artifact["digest"] = f"sha256:{'0' * 64}"
    with pytest.raises(publisher.PublishError, match="checksum"):
        publisher.get_review(REPO, RUN, REPO_ID, PAIR[1], 2)


@pytest.mark.parametrize(
    "current",
    [pull(repo=999), pull(sha="c" * 40), pull(base="c" * 40), pull(author="dependabot[bot]"), pull(association="NONE")],
)
def test_pull_resolution_skips_forks_advancement_and_untrusted_authors(monkeypatch, current):
    monkeypatch.setattr(publisher, "live_pull", lambda *args: current)
    run = {"head_sha": PAIR[1], "head_branch": "candidate", "pull_requests": [pull()]}
    assert publisher.resolve_pull(REPO, REPO_ID, run) is None


def test_uses_authoritative_pull_lookup_when_the_run_lacks_associations(monkeypatch):
    run = {"head_sha": PAIR[1], "head_branch": "candidate", "pull_requests": []}
    expected_path = f"repos/{REPO}/commits/{PAIR[1]}/pulls?per_page=30"

    def authoritative(endpoint):
        assert endpoint == expected_path
        return [pull()]

    monkeypatch.setattr(publisher, "api", authoritative)
    monkeypatch.setattr(publisher, "live_pull", lambda *args: pull())
    assert publisher.resolve_pull(REPO, REPO_ID, run) == (42, PAIR)


@pytest.fixture
def completed_run(tmp_path, monkeypatch, request):
    repository = {"id": REPO_ID, "full_name": REPO}
    run = {
        "id": RUN,
        "run_attempt": 2,
        "head_sha": PAIR[1],
        "head_branch": "candidate",
        "pull_requests": [pull()],
        "path": ".github/workflows/cloudwright-pr-preview.yml@refs/heads/main",
        "event": "pull_request",
        "status": "completed",
        "conclusion": "failure",
        "repository": repository,
        "head_repository": repository,
    }
    event = tmp_path / "event.json"
    event_run = {**run, "run_attempt": getattr(request, "param", 2)}
    event.write_text(json.dumps({"action": "completed", "repository": repository, "workflow_run": event_run}))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    return run


@pytest.mark.parametrize(("report_run", "report_attempt"), [(RUN, 1), (RUN + 1, 2)])
def test_writer_rejects_an_artifact_from_a_different_run_or_attempt(
    completed_run, monkeypatch, report_run, report_attempt
):
    monkeypatch.setattr(publisher, "api", lambda endpoint: completed_run)
    monkeypatch.setattr(publisher, "resolve_pull", lambda *args: (42, PAIR))
    monkeypatch.setattr(
        publisher,
        "get_review",
        lambda *args: {**REPORT, "source_run_id": report_run, "source_run_attempt": report_attempt},
    )
    with pytest.raises(publisher.PublishError, match="different run or attempt"):
        publisher.main()


@pytest.mark.parametrize("completed_run", [1, 2], indirect=True)
def test_writer_publishes_the_attempt_two_archive(completed_run, monkeypatch, capsys, request):
    report = {**REPORT, "source_run_id": RUN, "source_run_attempt": 2}
    cost = {**REPORT["review"]["cost"], "delta_basis": "priced-subtotal"}
    coverage = {"priced_rows": 4, "reported_rows": 4, "unpriced_count": 0, "omitted_transfers": 3}
    coverage["omitted_transfer_scope_sha256"] = OMITTED_SCOPE
    for side in ("base", "head"):
        cost[side] = dict(coverage, monthly_total=None, priced_subtotal=cost[side]["monthly_total"])
    report["review"] = {**REPORT["review"], "cost": cost}
    blob, digest = archive(json.dumps(report))
    artifact = {
        "id": 19,
        "name": f"{publisher.ARTIFACT}-2",
        "expired": False,
        "size_in_bytes": len(blob),
        "digest": digest,
        "workflow_run": {"id": RUN, "repository_id": REPO_ID, "head_repository_id": REPO_ID, "head_sha": PAIR[1]},
    }
    repo = f"repos/{REPO}"
    run = f"{repo}/actions/runs/{RUN}"
    live_pull = f"{repo}/pulls/42"
    listing = f"{run}/artifacts?name={publisher.ARTIFACT}-2&per_page=2"
    download = f"{repo}/actions/artifacts/19/zip"
    comments = f"{repo}/issues/42/comments"
    existing = f"{comments}?per_page=50&page=1&sort=created&direction=asc"
    responses = {
        run: completed_run,
        live_pull: pull(),
        listing: {"total_count": 1, "artifacts": [artifact]},
        existing: {"count": 0, "ids": []},
    }
    requests = []
    posted = []

    def fake_github(endpoint, *options, payload=None, limit=None):
        requests.append(endpoint)
        if endpoint == download:
            assert limit == publisher.MAX_ZIP
            return blob
        if endpoint == comments:
            assert options == ("--method", "POST")
            posted.append(payload["body"])
            return json.dumps({"id": 11, "body": posted[-1], "user": {"login": publisher.AUTHOR}}).encode()
        return json.dumps(responses[endpoint]).encode()

    monkeypatch.setattr(publisher, "gh", fake_github)
    if request.node.callspec.params["completed_run"] == 1:
        with pytest.raises(publisher.PublishError, match="Unexpected candidate workflow source"):
            publisher.main()
        assert requests == [run] and not posted
        return
    publisher.main()

    assert requests == [run, live_pull, listing, download, existing, live_pull, comments, live_pull]
    assert len(posted) == 1
    assert f"/actions/runs/{RUN}/attempts/2) · attempt 2" in posted[0]
    assert "### Priced monthly subtotals" in posted[0]
    assert "USD 575.59 → USD 715.75 (change USD +140.16)" in posted[0]
    assert "PRIVATE_EVIDENCE" not in posted[0]
    assert "Published the current Cloudwright review." in capsys.readouterr().out


def test_matching_comments_paginates_with_the_expected_author_and_marker(monkeypatch):
    requests = []

    def page(endpoint, flag, program):
        requests.append(endpoint)
        assert flag == "--jq" and "github-actions[bot]" in program and publisher.MARKER in program
        return {"count": 50, "ids": []} if len(requests) == 1 else {"count": 12, "ids": [53]}

    monkeypatch.setattr(publisher, "api", page)
    assert publisher.matching_comments(REPO, 42) == [53]
    assert "page=1&" in requests[0]
    assert "page=2&" in requests[1]


def test_delivery_rechecks_revision_and_neutralizes_stale_patch(monkeypatch):
    current = iter((pull(), pull(sha="c" * 40)))
    monkeypatch.setattr(publisher, "live_pull", lambda *args: next(current))
    monkeypatch.setattr(publisher, "matching_comments", lambda *args: [11, 12])
    body = publisher.render(REPORT, REPO, RUN, PAIR)
    writes = []

    def write(endpoint, *options, payload=None):
        assert endpoint == f"repos/{REPO}/issues/comments/11"
        if not options:
            return {"id": 11, "body": body, "user": {"login": publisher.AUTHOR}}
        writes.append(payload["body"])
        return {"id": 11, "body": payload["body"], "user": {"login": publisher.AUTHOR}}

    monkeypatch.setattr(publisher, "api", write)
    assert not publisher.deliver(REPO, 42, PAIR, body)
    assert writes == [
        body,
        f"{publisher.MARKER}\n## Cloudwright architecture review\n\n"
        "The PR revisions changed during delivery. A new review is pending.\n",
    ]


def test_delivery_updates_one_marker_and_removes_owned_duplicate(monkeypatch):
    monkeypatch.setattr(publisher, "live_pull", lambda *args: pull())
    monkeypatch.setattr(publisher, "matching_comments", lambda *args: [11, 12, 13])
    body = publisher.render(REPORT, REPO, RUN, PAIR)
    commands = []

    def comment(endpoint, *options, payload=None):
        comment_id = int(endpoint.rsplit("/", 1)[-1])
        if options:
            commands.append((comment_id, *options))
        return {
            "id": comment_id,
            "body": body,
            "user": {"login": publisher.AUTHOR if comment_id != 13 else "another-user"},
        }

    monkeypatch.setattr(publisher, "api", comment)
    monkeypatch.setattr(publisher, "gh", comment)
    assert publisher.deliver(REPO, 42, PAIR, body)
    assert commands == [(11, "--method", "PATCH"), (12, "--method", "DELETE")]


def test_delivery_creates_a_first_comment_only_for_an_open_pr(monkeypatch):
    monkeypatch.setattr(publisher, "matching_comments", lambda *args: [])
    monkeypatch.setattr(publisher, "live_pull", lambda *args: pull())
    body = publisher.render(REPORT, REPO, RUN, PAIR)
    writes = []

    def create(endpoint, *options, payload=None):
        writes.append((endpoint, options))
        return {"id": 11, "body": payload["body"], "user": {"login": publisher.AUTHOR}}

    monkeypatch.setattr(publisher, "api", create)
    assert publisher.deliver(REPO, 42, PAIR, body)
    assert writes == [(f"repos/{REPO}/issues/42/comments", ("--method", "POST"))]
    monkeypatch.setattr(publisher, "live_pull", lambda *args: {**pull(), "state": "closed"})
    assert not publisher.deliver(REPO, 42, PAIR, body)
    assert len(writes) == 1


def test_delivery_confirms_a_timed_out_write_without_posting_again(monkeypatch):
    comments = iter(([], [11]))
    monkeypatch.setattr(publisher, "matching_comments", lambda *args: next(comments))
    monkeypatch.setattr(publisher, "live_pull", lambda *args: pull())
    body = publisher.render(REPORT, REPO, RUN, PAIR)
    writes = []

    def api(endpoint, *options, payload=None):
        if options == ("--method", "POST"):
            writes.append(endpoint)
            raise publisher.PublishError("Write timed out")
        return {"id": 11, "body": body, "user": {"login": publisher.AUTHOR}}

    monkeypatch.setattr(publisher, "api", api)
    assert publisher.deliver(REPO, 42, PAIR, body)
    assert writes == [f"repos/{REPO}/issues/42/comments"]


@pytest.mark.parametrize("recovers", [True, False])
def test_delivery_retries_when_the_second_read_fails(monkeypatch, recovers):
    attempts = iter((True, False, recovers))

    def read(*args):
        if not next(attempts):
            raise publisher.PublishError("temporary API failure")
        return pull()

    monkeypatch.setattr(publisher, "live_pull", read)
    monkeypatch.setattr(publisher, "matching_comments", lambda *args: [11])
    body = publisher.render(REPORT, REPO, RUN, PAIR)
    writes = []

    def api(endpoint, *options, payload=None):
        if options:
            writes.append(payload["body"])
        return {"id": 11, "body": body, "user": {"login": publisher.AUTHOR}}

    monkeypatch.setattr(publisher, "api", api)
    if recovers:
        assert publisher.deliver(REPO, 42, PAIR, body)
        assert writes == [body]
    else:
        with pytest.raises(publisher.PublishError, match="post-write PR revision check was unavailable"):
            publisher.deliver(REPO, 42, PAIR, body)
        assert writes[0] == body
        assert "A new review is pending." in writes[1]
