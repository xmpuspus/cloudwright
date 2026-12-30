from __future__ import annotations

import functools
import hashlib
import importlib.util
import io
import json
import operator
import random
import re
import stat
import zipfile
from decimal import Decimal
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
SCOPE = "d" * 64
COMPLETE = {
    "status": "estimated",
    "priced_rows": 4,
    "reported_rows": 4,
    "unpriced_count": 0,
    "omitted_transfers": 0,
    "confidence": "high",
}
PARTIAL = {**COMPLETE, "status": "partial", "omitted_transfers": 3, "omitted_transfer_scope_sha256": SCOPE}
REPORT = {
    "base_sha": PAIR[0],
    "head_sha": PAIR[1],
    "head_spec": "spec.json",
    "source_run_id": RUN,
    "source_run_attempt": 1,
    "exit": 0,
    "terraform_changes": 0,
    "diagnostics": ["PRIVATE_EVIDENCE <img src=x>"],
    "review": {
        "cost": {
            "base": {**COMPLETE, "monthly_total": 575.59, "priced_subtotal": 575.59},
            "head": {**COMPLETE, "monthly_total": 715.75, "priced_subtotal": 715.75},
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
    assert "USD 575.59 → USD 715.75 (change USD +140.16)" in comment
    assert "`web.config.count` updated (2 → 4)" in comment
    assert "`SOC 2:access_controls`, high, existing" in comment and "Introduced blockers: 0" in comment
    assert "PRIVATE" not in comment and "<img" not in comment
    assert f"/actions/runs/{RUN}/attempts/1)" in comment
    assert f"/actions/runs/{RUN}/attempts/2)" in publisher.render({**checked, "source_run_attempt": 2}, REPO, RUN, PAIR)
    with pytest.raises(publisher.PublishError, match="identities"):
        publisher.render(checked, REPO, RUN, tuple(reversed(PAIR)))


def test_saved_plan_summary_requires_matching_head_revision():
    plan = {
        "status": "complete",
        "preview_status": "passed",
        "producer": "terraform",
        "producer_version": "1.10.0",
        "source_revision": PAIR[1],
        "revision_status": "matched",
        "digest": "c" * 64,
        "examined_resources": 1,
        "unsupported_actions": 0,
        "counts": dict.fromkeys(publisher.PLAN_COUNT_FIELDS, 0) | {"replace": 1},
        "details": "PRIVATE_PLAN_DETAILS",
    }
    report = {**REPORT, "terraform_plan": plan}
    body = publisher.render(report, REPO, RUN, PAIR)
    assert "Candidate-reported Terraform plan coverage: `complete`" in body
    assert "Independent saved-plan verification unavailable." in body
    assert "1 replace" in body and plan["digest"] in body and "PRIVATE_PLAN_DETAILS" not in body
    with pytest.raises(publisher.PublishError, match="does not match the reviewed head"):
        publisher.render({**report, "terraform_plan": {**plan, "source_revision": PAIR[0]}}, REPO, RUN, PAIR)


def test_calm_summary_requires_pinned_schema_and_validator():
    calm = {
        "schema": "passed",
        "pattern": "failed",
        "schema_digest": publisher.CALM_SCHEMA_DIGEST,
        "pattern_digest": "c" * 64,
        "validator_version": publisher.CALM_VALIDATOR_VERSION,
        "diagnostics": [{"relationship": "backend", "expected": ["web", "db"], "actual": ["load-balancer", "db"]}],
    }
    report = {**REPORT, "calm": calm}
    body = publisher.render(report, REPO, RUN, PAIR)
    assert "`backend` expects `web → db`. Actual `load-balancer → db`." in body
    assert "Independent approval of the CALM pattern unavailable." in body
    with pytest.raises(publisher.PublishError, match="does not match the release pin"):
        publisher.render({**report, "calm": {**calm, "schema_digest": "b" * 64}}, REPO, RUN, PAIR)


def test_a_spec_path_stays_inside_the_repository():
    report = {**REPORT, "head_spec": ".cloudwright/spec.json"}
    assert "`.cloudwright/spec.json`" in publisher.render(report, REPO, RUN, PAIR)
    with pytest.raises(publisher.PublishError, match="spec path"):
        publisher.render({**report, "head_spec": "../spec.json"}, REPO, RUN, PAIR)


def render_cost(**changes):
    review = REPORT["review"]
    report = {**REPORT, "review": {**review, "cost": {**review["cost"], **changes}}}
    return publisher.render(report, REPO, RUN, PAIR)


def test_a_report_without_a_price_change_shows_none():
    assert "USD 575.59 → USD 715.75 (change unknown)" in render_cost(delta_monthly=None)


@pytest.mark.parametrize("claimed", [-9000, 140.2, "140.16", True, [140.16], float("nan"), 10**400])
def test_a_price_change_that_is_no_number_or_does_not_match_the_prices_is_refused(claimed):
    with pytest.raises(publisher.PublishError, match="Unexpected price change"):
        render_cost(delta_monthly=claimed)


def test_more_priced_parts_than_parts_are_refused():
    with pytest.raises(publisher.PublishError, match="Unexpected priced component count"):
        render_cost(head={**REPORT["review"]["cost"]["head"], "priced_rows": 5})


def test_a_design_without_a_known_price_does_not_show_zero():
    unpriced = {**PARTIAL, "priced_rows": 0, "reported_rows": 1, "unpriced_count": 1, "priced_subtotal": 0}
    body = render_cost(head=unpriced, delta_monthly=None)
    assert "USD 575.59 → unknown (change unknown)" in body and "- Head components with a price: 0 of 1.\n" in body
    assert "→ USD 12.00 " in render_cost(head={**unpriced, "priced_subtotal": 12}, delta_monthly=None)


def test_two_saved_prices_show_a_change_unless_the_report_turns_it_off():
    base, head = ({**REPORT["review"]["cost"][side], "status": "saved"} for side in ("base", "head"))
    assert "USD 575.59 → USD 715.75 (change USD +140.16)" in render_cost(base=base, head=head)
    assert "USD 575.59 → USD 715.75 (change unknown)" in render_cost(base=base, head=head, delta_monthly=None)


@pytest.mark.parametrize("code", ["_private_rule", "SOC 2:access_controls"])
def test_a_finding_code_can_hold_an_underscore(code):
    findings = [{"code": code, "severity": "high", "disposition": "introduced"}]
    report = {**REPORT, "review": {**REPORT["review"], "findings": findings}}
    assert f"`{code}`, high, introduced" in publisher.render(report, REPO, RUN, PAIR)


def test_a_partial_price_shows_what_it_leaves_out():
    body = render_cost(
        base={**PARTIAL, "priced_subtotal": 500, "monthly_total": 575.59},
        head={**PARTIAL, "priced_subtotal": 600, "priced_rows": 3, "unpriced_count": 1, "confidence": "low"},
    )
    assert "### Monthly price of the parts with a known price\n\nUSD 500.00 → USD 600.00 (change unknown)\n" in body
    assert "- Base components with a price: 4 of 4.\n- Base connections without a transfer price: 3.\n" in body
    assert "- Head components with a price: 3 of 4.\n" in body and "- Head price confidence: `low`." in body
    assert "575.59" not in body and SCOPE not in body


def test_two_partial_prices_that_leave_out_the_same_transfers_show_a_change():
    base, head = {**PARTIAL, "priced_subtotal": 500}, {**PARTIAL, "priced_subtotal": 600}
    body = render_cost(base=base, head=head, delta_monthly=100)
    assert "USD 500.00 → USD 600.00 (change USD +100.00)" in body


PARTS = "### Monthly price of the parts with a known price"


@pytest.mark.parametrize(
    ("base", "head", "heading", "line"),
    [
        ({**COMPLETE, "monthly_total": 250}, 310, PARTS, "USD 250.00 → USD 310.00 (change unknown)"),
        (None, 310, PARTS, "unknown → USD 310.00 (change unknown)"),
        ({**COMPLETE, "status": "failed"}, 310, PARTS, "unknown → USD 310.00 (change unknown)"),
        ({**COMPLETE, "monthly_total": 250}, None, "### Monthly price", "USD 250.00 → unknown (change unknown)"),
    ],
)
def test_each_side_shows_the_price_that_it_has(base, head, heading, line):
    assert f"{heading}\n\n{line}\n" in render_cost(base=base, head={**PARTIAL, "priced_subtotal": head})


def test_a_price_change_uses_the_rounded_amounts():
    base, head = ({**COMPLETE, "monthly_total": value} for value in (0.004, 0.016))
    assert "USD 0.00 → USD 0.02 (change USD +0.02)" in render_cost(base=base, head=head, delta_monthly=0.01)


def test_a_count_that_is_not_in_the_report_shows_as_unknown():
    body = render_cost(head={"status": "partial", "priced_subtotal": 600})
    assert "- Head components with a price: unknown of unknown.\n" in body
    assert "- Head connections without a transfer price: unknown." in body


@pytest.mark.parametrize(
    "base", [None, {}, {"status": None, "monthly_total": None, "unpriced_count": 0, "omitted_transfers": 0}]
)
def test_a_first_design_shows_its_price_without_a_base(base):
    body = render_cost(base=base, delta_monthly=None)
    assert "### Monthly price\n\nunknown → USD 715.75 (change unknown)\n\n- Head components" in body
    assert "Base components" not in body


@pytest.mark.parametrize("status", ["missing", "failed"])
def test_a_side_without_a_price_never_shows_an_amount(status):
    body = render_cost(base={**COMPLETE, "status": status, "monthly_total": 575.59, "priced_subtotal": 575.59})
    assert "unknown → USD 715.75 (change unknown)" in body
    assert "- Base price: not available." in body and "575.59" not in body


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "guessed"},
        {"status": ["estimated"]},
        {"monthly_total": "715.75"},
        {"monthly_total": True},
        {"monthly_total": -1},
        {"monthly_total": 10**13},
        {"monthly_total": 10**400},
        {"priced_subtotal": float("inf")},
        {"priced_rows": -1},
        {"unpriced_count": True},
        {"omitted_transfers": 1.5},
        {"omitted_transfer_scope_sha256": "D" * 64},
        {"confidence": "PRIVATE_DETAIL"},
    ],
)
def test_a_price_with_an_unexpected_value_is_refused(changes):
    with pytest.raises(publisher.PublishError, match="Unexpected"):
        render_cost(head={**REPORT["review"]["cost"]["head"], **changes})


PRICE_LINE = re.compile(r"\n(unknown|USD [\d,.]+) → (unknown|USD [\d,.]+) \(change (unknown|USD [+-][\d,.]+)\)\n")


def expected_amount(side):
    counts = ("priced_rows", "reported_rows", "unpriced_count", "omitted_transfers")
    amount = side["priced_subtotal"]
    if side["status"] in ("estimated", "saved") and all(side[key] == COMPLETE[key] for key in counts):
        amount = side["monthly_total"] if side["monthly_total"] is not None else amount
    if side["status"] in (None, "missing", "failed") or amount is None:
        return "unknown"
    return f"USD {abs(amount):,.2f}"


def test_each_price_change_equals_the_two_amounts_that_cover_the_same_parts():
    chosen = random.Random(20261222)
    shown_changes = {True: 0, False: 0}

    values = {
        "status": [None, "estimated", "saved", "partial", "missing", "failed"],
        "monthly_total": [None, 0, -0.0, 10, 0.1 + 0.2, 100.005, 575.59],
        "priced_subtotal": [None, 0, 7, 0.7, 99.995, 500],
        "priced_rows": [None, 3],
        "reported_rows": [None, 4],
        "unpriced_count": [None, 1],
        "omitted_transfers": [None, 0, 2],
        "omitted_transfer_scope_sha256": [None, "e" * 64],
    }

    def side(start):
        """A valid price with up to three changed fields."""
        fields = chosen.sample(list(values), chosen.randrange(4))
        amounts = {key: chosen.choice(values[key][1:]) for key in ("monthly_total", "priced_subtotal")}
        return {**start, **amounts, **{key: chosen.choice(values[key]) for key in fields}}

    for _ in range(20000):
        start = chosen.choice([COMPLETE, PARTIAL])
        base, head = side(start), side(start)
        # The report states the change that its two amounts give.
        amounts = [expected_amount(report) for report in (base, head)]
        claimed = 0
        if "unknown" not in amounts:
            old, new = (Decimal(text[4:].replace(",", "")) for text in amounts)
            claimed = float(new - old)
        body = render_cost(base=base, head=head, delta_monthly=claimed)
        ((before, after, change),) = PRICE_LINE.findall(body)
        for report, text in ((base, before), (head, after)):
            assert text == expected_amount(report), report
        if change != "unknown":
            old, new, difference = (Decimal(text[4:].replace(",", "")) for text in (before, after, change))
            assert new - old == difference, (base, head)
            for report in (base, head):
                assert report["priced_rows"] == report["reported_rows"] == 4 and report["unpriced_count"] == 0
            assert base["omitted_transfers"] == head["omitted_transfers"] is not None, (base, head)
            if base["omitted_transfers"]:
                assert base["omitted_transfer_scope_sha256"] == head["omitted_transfer_scope_sha256"] is not None
            else:
                assert "partial" not in (base["status"], head["status"])
        shown_changes[change != "unknown"] += 1
    assert min(shown_changes.values()) > 500


def places(value, path=()):
    """Every place in a report that can hold a value."""
    if isinstance(value, dict | list):
        for key, item in value.items() if isinstance(value, dict) else enumerate(value):
            yield (*path, key)
            yield from places(item, (*path, key))


@pytest.mark.parametrize(
    "text",
    [
        "HOSTILE",
        "x\nHOSTILE",
        "HOSTILE `code`",
        "[HOSTILE](https://example.com)",
        "<img src=HOSTILE>",
        "@HOSTILE",
        ["HOSTILE"],
        {"HOSTILE": "HOSTILE"},
    ],
    ids=repr,
)
def test_text_of_a_report_reaches_the_comment_only_as_a_plain_name(text):
    review = REPORT["review"]
    full = {**REPORT, "review": {**review, "cost": {**review["cost"], "head": {**PARTIAL, "priced_subtotal": 1}}}}
    names = 0
    for path in places(full):
        report = json.loads(json.dumps(full))
        *parents, last = path
        functools.reduce(operator.getitem, parents, report)[last] = text
        try:
            body = publisher.render(report, REPO, RUN, PAIR)
        except (publisher.PublishError, TypeError):
            continue
        # A name inside backticks cannot add markup, a link or a mention.
        assert "HOSTILE" not in re.sub(r"`HOSTILE(\.config\.count)?`", "", body), path
        names += "HOSTILE" in body
    assert names == (4 if text == "HOSTILE" else 0)


@pytest.mark.parametrize("code", [f"PCI-DSS:encryption_in_transit:parallel:{'a' * 64}", "F" * 106])
def test_a_long_finding_code_stays_complete(code):
    findings = [{"code": code, "severity": "critical", "disposition": "introduced"}]
    report = {**REPORT, "review": {**REPORT["review"], "findings": findings}}
    assert f"`{code}`, critical, introduced" in publisher.render(report, REPO, RUN, PAIR)
    findings[0]["code"] = "F" * 107
    with pytest.raises(publisher.PublishError, match="Unexpected finding code"):
        publisher.render(report, REPO, RUN, PAIR)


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


@pytest.mark.parametrize(("report_run", "report_attempt"), [(RUN, 1), (RUN + 1, 2)])
def test_writer_rejects_an_artifact_from_a_different_run_or_attempt(tmp_path, monkeypatch, report_run, report_attempt):
    repository = {"id": REPO_ID, "full_name": REPO}
    run = {
        "id": RUN,
        "run_attempt": 2,
        "head_sha": PAIR[1],
        "path": ".github/workflows/cloudwright-pr-preview.yml@refs/heads/main",
        "event": "pull_request",
        "status": "completed",
        "conclusion": "failure",
        "repository": repository,
        "head_repository": repository,
    }
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"action": "completed", "repository": repository, "workflow_run": run}))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setattr(publisher, "api", lambda endpoint: run)
    monkeypatch.setattr(publisher, "resolve_pull", lambda *args: (42, PAIR))
    monkeypatch.setattr(
        publisher,
        "get_review",
        lambda *args: {**REPORT, "source_run_id": report_run, "source_run_attempt": report_attempt},
    )
    with pytest.raises(publisher.PublishError, match="different run or attempt"):
        publisher.main()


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
        f"{publisher.MARKER}\n## Cloudwright architecture review\n\nThe PR revisions changed during delivery. A new review is pending.\n",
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
