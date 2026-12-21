"""Publish bounded candidate evidence from a trusted default-branch checkout."""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import selectors
import stat
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from typing import NamedTuple

MARKER = "<!-- cloudwright-pr-comment -->"
AUTHOR = "github-actions[bot]"
ARTIFACT = "cloudwright-pr-review-v1"
WORKFLOW = ".github/workflows/cloudwright-pr-preview.yml"
MAX_ZIP = 128 * 1024
MAX_JSON = 256 * 1024
SHA = re.compile(r"[0-9a-f]{40}")
SCOPE_SHA256 = re.compile(r"[0-9a-f]{64}")
REPO = re.compile(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+")
IDENTIFIER = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.:/ -]{0,100}")
# Use the producer's length bound and retain the legacy leading underscore.
FINDING_CODE = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9 :_./-]{0,105}")
SPEC_PATH = re.compile(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*")
ASSOCIATIONS = {"MEMBER", "OWNER", "COLLABORATOR"}
FIELDS = {"config.count", "config.multi_az", "config.backup", "config.encryption", "tier", "port"}
DECISIONS = {"advisory", "satisfied", "violated", "missing-evidence"}
DISPOSITIONS = {"existing", "introduced", "resolved", "worsened", "improved", "unknown"}
PLAN_PREVIEW = {
    "complete": "passed",
    "partial": "partial",
    "missing": "skipped",
    "stale": "unavailable",
    "invalid": "failed",
    "unsupported": "unavailable",
}
CHECK_STATES = {"passed", "failed", "partial", "unavailable", "skipped"}
CALM_STATES = {"passed", "failed", "unavailable", "skipped", "error"}
CALM_SCHEMA_DIGEST = "75b94dadad753299bc4d81e8ba3f0051812ef7860d7ff06ab1381394517bc25a"
CALM_VALIDATOR_VERSION = "1.75.0"
PLAN_COUNT_FIELDS = ("create", "update", "delete", "replace", "read", "move")
PRODUCER_VERSION = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}(?:[-+][a-zA-Z0-9.+-]{1,40})?")
SHA256 = re.compile(r"[a-f0-9]{64}")
GIT_OBJECT = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")


class PublishError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise PublishError(message)


def dictionary(value):
    require(isinstance(value, dict), "Expected a structured evidence object.")
    return value


def list_of(value, limit):
    require(isinstance(value, list) and len(value) <= limit, "Unexpected evidence list size.")
    return value


def positive_id(value):
    require(type(value) is int and 0 < value < 10**18, "Unexpected GitHub identifier.")
    return value


def revision(value):
    require(isinstance(value, str) and SHA.fullmatch(value), "Missing full Git revision identity.")
    return value


def decode(raw):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "JSON contains a repeated field.")
        return obj

    def invalid_constant(_):
        raise PublishError("JSON contains a non-finite number.")

    try:
        return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_constant)
    except (ValueError, RecursionError):
        raise PublishError("Invalid JSON evidence.") from None


def gh(*args, limit=MAX_JSON, payload=None):
    """Read at most the configured response size, including when downloading ZIP bytes."""
    command = ["gh", "api", *args]
    with tempfile.TemporaryFile() as request:
        if payload is not None:
            request.write(json.dumps(payload).encode())
            request.seek(0)
            command.extend(("--input", "-"))
        with subprocess.Popen(command, stdin=request, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            deadline = time.monotonic() + 20
            chunks, size = [], 0
            try:
                with selectors.DefaultSelector() as streams:
                    streams.register(process.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        require(remaining > 0 and streams.select(remaining), "GitHub request timed out.")
                        chunk = os.read(process.stdout.fileno(), min(65536, limit + 1 - size))
                        if not chunk:
                            break
                        size += len(chunk)
                        require(size <= limit, "GitHub response exceeded its size limit.")
                        chunks.append(chunk)
                require(process.wait(timeout=max(0.1, deadline - time.monotonic())) == 0, "GitHub API request failed.")
            finally:
                if process.poll() is None:
                    process.kill()
            return b"".join(chunks)


def api(endpoint, *options, payload=None):
    return decode(gh(endpoint, *options, payload=payload))


def live_pull(repository, number):
    return dictionary(api(f"repos/{repository}/pulls/{number}"))


def pull_identity(pull):
    return tuple(revision(dictionary(pull.get(side)).get("sha")) for side in ("base", "head"))


def pull_is_trusted(pull, repo_id, head, branch):
    base_ref, head_ref = (dictionary(pull.get(side)) for side in ("base", "head"))
    author = dictionary(pull.get("user")).get("login")
    return (
        pull.get("state") == "open"
        and isinstance(author, str)
        and author != "dependabot[bot]"
        and pull.get("author_association") in ASSOCIATIONS
        and base_ref.get("repo", {}).get("id") == repo_id
        and head_ref.get("repo", {}).get("id") == repo_id
        and head_ref.get("sha") == head
        and head_ref.get("ref") == branch
    )


def resolve_pull(repository, repo_id, run):
    head = revision(run.get("head_sha"))
    branch = run.get("head_branch")
    require(isinstance(branch, str) and 0 < len(branch) <= 255, "Missing candidate branch identity.")
    links = list_of(run.get("pull_requests"), 30)
    if not links:
        # An empty association list occurs for some PR runs. The REST lookup
        # still needs to identify exactly one live same-repository PR.
        links = list_of(api(f"repos/{repository}/commits/{head}/pulls?per_page=30"), 30)
        require(len(links) < 30, "Candidate PR lookup exceeded its bound.")
    if len(links) != 1:
        return None
    linked_pull = dictionary(links[0])
    number = positive_id(linked_pull.get("number"))
    if pull_identity(linked_pull)[1] != head:
        return None
    pull = live_pull(repository, number)
    if not pull_is_trusted(pull, repo_id, head, branch) or pull_identity(linked_pull) != pull_identity(pull):
        return None
    return number, pull_identity(pull)


def unpack_review(blob, digest):
    require(len(blob) <= MAX_ZIP, "Candidate archive exceeded its size limit.")
    require(f"sha256:{hashlib.sha256(blob).hexdigest()}" == digest, "Candidate archive checksum mismatch.")
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            (entry,) = list_of(archive.infolist(), 1)
            require(
                entry.filename == "review.json" and 0 < entry.file_size <= MAX_JSON,
                "Unexpected candidate archive entry.",
            )
            require(
                stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG), "Unexpected candidate archive file type."
            )
            with archive.open(entry) as handle:
                raw = handle.read(MAX_JSON + 1)
                require(len(raw) <= MAX_JSON, "Candidate review exceeded its size limit.")
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, ValueError):
        raise PublishError("Invalid candidate archive.") from None
    return dictionary(decode(raw))


def get_review(repository, run_id, repo_id, head, attempt):
    artifact_name = f"{ARTIFACT}-{positive_id(attempt)}"
    listing = dictionary(api(f"repos/{repository}/actions/runs/{run_id}/artifacts?name={artifact_name}&per_page=2"))
    if listing.get("total_count") == 0:
        return None
    require(listing.get("total_count") == 1, "Expected one candidate artifact.")
    (artifact,) = list_of(listing.get("artifacts"), 1)
    artifact = dictionary(artifact)
    owner = dictionary(artifact.get("workflow_run"))
    require(
        artifact.get("name") == artifact_name
        and artifact.get("expired") is False
        and type(artifact.get("size_in_bytes")) is int
        and 0 < artifact["size_in_bytes"] <= MAX_ZIP
        and owner.get("id") == run_id
        and owner.get("repository_id") == repo_id
        and owner.get("head_repository_id") == repo_id
        and owner.get("head_sha") == head,
        "Candidate artifact does not match the verified source run.",
    )
    artifact_id = positive_id(artifact.get("id"))
    return unpack_review(
        gh(f"repos/{repository}/actions/artifacts/{artifact_id}/zip", limit=MAX_ZIP), artifact.get("digest")
    )


def identifier(value):
    require(isinstance(value, str) and IDENTIFIER.fullmatch(value), "Unexpected published identifier.")
    return value


def count(value):
    require(type(value) is int and 0 <= value <= 1000000, "Unexpected published count.")
    return value


def _bounded_price(value):
    return type(value) in (int, float) and abs(value) <= 10**12 and math.isfinite(value)


def price(value, currency, delta=False):
    if value is None:
        return "unknown"
    require(_bounded_price(value), "Unexpected published price.")
    require(isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency), "Unexpected currency.")
    return f"{currency} {value:+,.2f}" if delta else f"{currency} {value:,.2f}"


def _digest(value):
    require(isinstance(value, str) and SHA256.fullmatch(value), "Unexpected evidence digest.")
    return value


def _plan_lines(plan, changed_count, head):
    if plan is None:
        return (
            [f"- Terraform-related paths changed: {count(changed_count)}. Preview evidence unavailable."]
            if changed_count
            else []
        )
    lines = []
    if changed_count:
        lines.append(f"- Terraform-related paths changed: {count(changed_count)}.")
    plan = dictionary(plan)
    status, preview = plan.get("status"), plan.get("preview_status")
    require(
        isinstance(status, str) and status in PLAN_PREVIEW and PLAN_PREVIEW[status] == preview,
        "Inconsistent Terraform coverage and preview state.",
    )
    lines.append(f"- Candidate-reported Terraform plan coverage: `{status}`. Preview check: `{preview}`.")
    lines.append("- Independent saved-plan verification unavailable.")
    if status == "missing":
        lines.append("- Terraform plan evidence unavailable.")
    version, source, digest = (plan.get(key) for key in ("producer_version", "source_revision", "digest"))
    revision_status = plan.get("revision_status", "unverified")
    counts = plan.get("counts")
    if version is not None:
        require(
            isinstance(version, str) and PRODUCER_VERSION.fullmatch(version), "Unexpected Terraform producer version."
        )
        lines.append(f"- Terraform producer version: `{version}`.")
    if source is not None:
        require(isinstance(source, str) and GIT_OBJECT.fullmatch(source), "Unexpected Terraform source revision.")
        if revision_status in ("matched", "mismatch"):
            lines.append(f"- Terraform plan source: `{source}`.")
    if digest is not None:
        lines.append(f"- Terraform plan digest: `{_digest(digest)}`.")
    matched_head = source == head and digest is not None and revision_status == "matched"
    sizes = plan.get("examined_resources"), plan.get("unsupported_actions")
    if status in ("complete", "partial"):
        examined, unsupported = map(count, sizes)
        require(
            matched_head and version is not None and counts is not None and plan.get("producer") == "terraform",
            "Terraform summary evidence does not match the reviewed head.",
        )
        require(status != "complete" or unsupported == 0, "Complete Terraform coverage has unsupported actions.")
        counts = dictionary(counts)
        require(counts.keys() == set(PLAN_COUNT_FIELDS), "Unexpected Terraform action counts.")
        actions = {action: count(counts[action]) for action in PLAN_COUNT_FIELDS}
        require(sum(actions.values()) + unsupported <= examined, "Terraform action counts exceed examined resources.")
        counts_text = ", ".join(f"{value} {action}" for action, value in actions.items())
        lines.append(f"- Examined resources: {examined}. Unsupported actions: {unsupported}.")
        lines.append(f"- Planned actions: {counts_text}.")
    else:
        require(
            counts is None and all(size is None or count(size) == 0 for size in sizes),
            "Terraform plan state cannot include action counts.",
        )
        if status == "stale":
            require(
                source is not None
                and source != head
                and digest is not None
                and version is None
                and revision_status == "mismatch",
                "Inconsistent stale Terraform source or digest.",
            )
        elif status == "missing":
            require(
                source is None and digest is None and version is None and revision_status == "unverified",
                "Missing Terraform evidence cannot include plan metadata.",
            )
        elif status == "unsupported":
            require(matched_head and version is None, "Unsupported Terraform evidence must match the reviewed head.")
        elif status == "invalid":
            require(
                matched_head or (revision_status == "unverified" and digest is None and version is None),
                "Inconsistent invalid Terraform source or digest.",
            )
    return lines


def _calm_lines(report):
    evidence = report.get("calm")
    if evidence is None:
        return []
    calm = dictionary(evidence)
    schema, pattern = calm.get("schema"), calm.get("pattern")
    require(
        all(isinstance(state, str) and state in CALM_STATES for state in (schema, pattern)),
        "Unexpected CALM check state.",
    )
    if pattern in ("passed", "failed"):
        require(
            schema == "passed"
            and all(calm.get(key) is not None for key in ("schema_digest", "pattern_digest", "validator_version")),
            "CALM pattern verdict lacks its schema result or provenance.",
        )
    validator_version = calm.get("validator_version")
    if schema == "passed" or validator_version is not None:
        require(
            validator_version == CALM_VALIDATOR_VERSION
            and (schema != "passed" or calm.get("schema_digest") == CALM_SCHEMA_DIGEST),
            "CALM schema digest or validator version does not match the release pin.",
        )
    lines = [f"- Candidate-reported CALM schema: `{schema}`. Pattern result: `{pattern}`."]
    if pattern in ("passed", "failed"):
        lines.append("- Independent approval of the CALM pattern unavailable.")
    for key, label in (("schema_digest", "CALM schema digest"), ("pattern_digest", "CALM pattern digest")):
        if calm.get(key) is not None:
            lines.append(f"- {label}: `{_digest(calm[key])}`.")
    if validator_version is not None:
        lines.append(f"- CALM validator version: `{validator_version}`.")
    relationships = set()
    for diagnostic in list_of(calm.get("diagnostics"), 8):
        row = dictionary(diagnostic)
        relationship = identifier(row.get("relationship"))
        require(relationship not in relationships, "Duplicate CALM relationship diagnostic.")
        relationships.add(relationship)
        expected, actual = (list_of(row.get(side), 2) for side in ("expected", "actual"))
        require(len(expected) == len(actual) == 2, "Unexpected CALM relationship endpoints.")
        require(pattern == "failed" and expected != actual, "CALM endpoint mismatch contradicts the pattern result.")
        expected_route, actual_route = (" → ".join(map(identifier, endpoints)) for endpoints in (expected, actual))
        lines.append(f"- `{relationship}` expects `{expected_route}`. Actual `{actual_route}`.")
    return lines


def pricing_coverage(label, estimate, currency):
    if estimate.get("status") in ("missing", "failed"):
        return [f"- {label} pricing coverage is unavailable."]
    measured = any(
        estimate.get(key) is not None for key in ("monthly_total", "priced_subtotal", "priced_rows", "reported_rows")
    )
    if not measured and not any(estimate.get(key) for key in ("unpriced_count", "omitted_transfers", "confidence")):
        return []
    lines = []
    subtotal = estimate.get("priced_subtotal")
    if subtotal is not None:
        lines.append(f"- {label} priced subtotal: {price(subtotal, currency)}.")
    priced, reported = estimate.get("priced_rows"), estimate.get("reported_rows")
    if priced is not None or reported is not None:
        priced = count(priced) if priced is not None else None
        reported = count(reported) if reported is not None else None
        require(priced is None or reported is None or priced <= reported, "Priced rows exceed reported rows.")
        priced_label = "unknown" if priced is None else priced
        reported_label = "unknown" if reported is None else reported
        lines.append(f"- {label} priced rows: {priced_label}/{reported_label}.")
    unpriced = estimate.get("unpriced_count")
    if unpriced is not None:
        lines.append(f"- {label} unpriced components: {count(unpriced)}.")
    omitted = estimate.get("omitted_transfers")
    if omitted is not None:
        connections = count(omitted)
        unit = "connection" if connections == 1 else "connections"
        lines.append(f"- {label} omitted transfer estimates for {connections} {unit}.")
    confidence = estimate.get("confidence")
    if confidence is not None:
        require(confidence in ("high", "low"), "Unexpected pricing confidence.")
        lines.append(f"- {label} pricing confidence: `{confidence}`.")
    return lines


class ReportedPrice(NamedTuple):
    monthly_total: int | float | None
    subtotal: int | float | None
    partial: bool
    complete: bool
    comparable_omissions: int | None
    omitted_transfer_scope_sha256: str | None


def _reported_price(estimate, *, legacy):
    """Read the priced amount and coverage, including on pre-basis reports."""
    unpriced, omitted, priced, reported = (
        count(estimate[key]) if estimate.get(key) is not None else None
        for key in ("unpriced_count", "omitted_transfers", "priced_rows", "reported_rows")
    )
    has_row_counts = "priced_rows" in estimate or "reported_rows" in estimate
    complete_rows = priced is not None and priced == reported
    status = estimate.get("status")
    require(status in (None, "estimated", "saved", "partial", "missing", "failed"), "Unexpected price status.")
    price_available = status not in ("missing", "failed")
    total, subtotal = estimate.get("monthly_total"), estimate.get("priced_subtotal")
    require(price_available or (total is None and subtotal is None), "Unavailable pricing cannot include amounts.")
    has_estimate = any(value is not None for value in (priced, reported, total, subtotal))
    unknown_coverage = has_estimate and any(
        field in estimate and estimate[field] is None for field in ("unpriced_count", "omitted_transfers")
    )
    partial = bool(
        unpriced
        or omitted
        or unknown_coverage
        or (total is None and subtotal is not None)
        or (has_estimate and has_row_counts and not complete_rows)
        or status == "partial"
    )
    complete = price_available and complete_rows and unpriced == omitted == 0 and not partial
    comparable_rows = complete_rows or (legacy and not has_row_counts)
    comparable_omissions = omitted if price_available and omitted and unpriced == 0 and comparable_rows else None
    scope = estimate.get("omitted_transfer_scope_sha256")
    require(
        scope is None or (isinstance(scope, str) and SCOPE_SHA256.fullmatch(scope)),
        "Unexpected omitted transfer scope.",
    )
    require(all(value is None or _bounded_price(value) for value in (total, subtotal)), "Unexpected published price.")
    if complete and total is not None and subtotal is not None:
        require(subtotal <= total, "Priced subtotal exceeds the complete monthly total.")
    if subtotal is None and legacy:
        subtotal = total
    return ReportedPrice(total, subtotal, partial, complete, comparable_omissions, scope)


def _matches_delta(delta, base, head):
    bounded = all(_bounded_price(value) for value in (delta, base, head))
    return bounded and delta == round(head - base, 2)


def _paired_prices(cost, base_expense, head_expense):
    basis = cost.get("delta_basis")
    delta = cost.get("delta_monthly")
    legacy = "delta_basis" not in cost
    require(basis in (None, "monthly-total", "priced-subtotal"), "Unexpected price change basis.")
    if not legacy:
        require((basis is None) == (delta is None), "Price change and basis must appear together.")
    base = _reported_price(base_expense, legacy=legacy)
    head = _reported_price(head_expense, legacy=legacy)
    comparable = base.comparable_omissions is not None and base.comparable_omissions == head.comparable_omissions
    same_scope = (
        base.omitted_transfer_scope_sha256 is not None
        and base.omitted_transfer_scope_sha256 == head.omitted_transfer_scope_sha256
    )
    if basis == "priced-subtotal":
        require(
            base.monthly_total is None and head.monthly_total is None and comparable,
            "Priced subtotal change requires comparable transfer coverage.",
        )
        require(same_scope, "Priced subtotal change requires matching transfer scope.")
    elif basis == "monthly-total":
        require(base.complete and head.complete, "Monthly total change requires complete pricing coverage.")

    use_subtotals = basis == "priced-subtotal" or (basis is None and (base.partial or head.partial))
    heading = "Priced monthly subtotals" if use_subtotals else "Monthly estimates"
    base_amount = base.subtotal if use_subtotals else base.monthly_total
    head_amount = head.subtotal if use_subtotals else head.monthly_total
    if delta is not None:
        matches = _matches_delta(delta, base_amount, head_amount)
        if legacy and use_subtotals:
            require(
                matches or _matches_delta(delta, base.monthly_total, head.monthly_total),
                "Published price change does not match the paired estimates.",
            )
            if not (matches and comparable and same_scope):
                delta = None
        else:
            require(matches, "Published price change does not match the paired estimates.")
    return heading, base_amount, head_amount, delta


def render(report, repository, run_id, pair):
    require(
        (report.get("base_sha"), report.get("head_sha")) == pair, "Candidate review identities do not match the PR."
    )
    outcome = report.get("exit")
    require(type(outcome) is int and 0 <= outcome <= 2, "Unexpected review outcome.")
    base, head = pair
    lines = [MARKER, "## Cloudwright architecture review", "", f"- Base commit `{base}`", f"- Head commit `{head}`"]
    spec_path = report.get("head_spec")
    if spec_path is not None:
        require(
            isinstance(spec_path, str)
            and len(spec_path) <= 160
            and SPEC_PATH.fullmatch(spec_path)
            and not {".", ".."}.intersection(spec_path.split("/")),
            "Unexpected architecture spec path.",
        )
        lines.append(f"- Architecture spec: `{spec_path}`")
    plan, calm = report.get("terraform_plan"), report.get("calm")
    lines.extend(_plan_lines(plan, report.get("terraform_changes"), head))
    lines.extend(_calm_lines(report))
    result = report.get("review")
    if result is None:
        lines.extend(("", "Paired monthly cost change: unknown."))
    else:
        result = dictionary(result)
        cost = dictionary(result.get("cost"))
        currency = cost.get("currency")
        base_expense = {} if cost.get("base") is None else dictionary(cost["base"])
        head_expense = {} if cost.get("head") is None else dictionary(cost["head"])
        heading, base_total, head_total, delta_total = _paired_prices(cost, base_expense, head_expense)
        baseline = price(base_total, currency)
        proposal = price(head_total, currency)
        delta = price(delta_total, currency, delta=True)
        lines.extend(("", f"### {heading}", "", f"{baseline} → {proposal} (change {delta})"))
        coverage = pricing_coverage("Base", base_expense, currency) + pricing_coverage("Head", head_expense, currency)
        if coverage:
            lines.extend(("", *coverage))
        lines.extend(("", f"### Architecture changes ({count(result.get('change_count'))})", ""))
        for row in list_of(result.get("changes"), 30):
            row = dictionary(row)
            subject, field, operation = row.get("subject") or row.get("scope"), row.get("field"), row.get("operation")
            require(operation in ("added", "removed", "updated", "change"), "Unexpected change operation.")
            label = identifier(subject)
            values = ""
            if field is not None:
                require(field in FIELDS, "Unexpected change field.")
                label += f".{field}"
                before, after = row.get("before"), row.get("after")
                if before is not None and after is not None:
                    require(
                        all(type(value) in (int, bool) and abs(value) <= 10**9 for value in (before, after)),
                        "Unexpected change value.",
                    )
                    values = f" ({before} → {after})"
            lines.append(f"- `{label}` {operation}{values}")
        lines.extend(("", "### Findings", "", f"- Introduced blockers: {count(result.get('introduced_blockers'))}"))
        for finding in list_of(result.get("findings"), 20):
            finding = dictionary(finding)
            severity, position = finding.get("severity"), finding.get("disposition")
            code = finding.get("code")
            if severity in ("critical", "high") and code is not None:
                require(position in DISPOSITIONS, "Unexpected finding disposition.")
                require(isinstance(code, str) and FINDING_CODE.fullmatch(code), "Unexpected published finding code.")
                lines.append(f"- `{code}`, {severity}, {position}")
        decision = result.get("decision")
        require(decision in DECISIONS, "Unexpected architecture policy verdict.")
        checks = []
        candidate_verdict = plan is not None or calm is not None
        for check in list_of(result.get("checks"), 25):
            check = dictionary(check)
            name, check_status = identifier(check.get("name")), check.get("status")
            legacy = (name == "preview" and plan is None) or (name == "pattern" and calm is None)
            if name not in ("comparison", "pricing", "findings", "compliance") and not legacy:
                continue
            require(isinstance(check_status, str) and check_status in CHECK_STATES, "Unexpected review check status.")
            if legacy and check_status == "passed":
                candidate_verdict = True
                continue
            checks.append(f"- `{name}`: `{check_status}`")
        verdict_label = "Candidate policy verdict" if candidate_verdict else "Policy verdict"
        lines.extend((f"- {verdict_label}: `{decision}`", *checks))
    label = ("completed", "required check failed", "execution failed")[outcome]
    attempt = report.get("source_run_attempt")
    run_url = f"https://github.com/{repository}/actions/runs/{run_id}"
    attempt_label = ""
    if attempt is not None:
        attempt = positive_id(attempt)
        run_url += f"/attempts/{attempt}"
        attempt_label = f" · attempt {attempt}"
    lines.extend(
        (
            "",
            f"Review outcome: **{label}**.",
            f"[Candidate assessment]({run_url}){attempt_label}",
            "",
        )
    )
    return "\n".join(lines)


def matching_comments(repository, number):
    endpoint = f"repos/{repository}/issues/{number}/comments"
    check = '{count:length,ids:[.[]|select(.user.login=="github-actions[bot]" and ((.body // "")|startswith("<!-- cloudwright-pr-comment -->\n")))|.id]}'
    comments = []
    for page in range(1, 41):
        result = dictionary(api(f"{endpoint}?per_page=50&page={page}&sort=created&direction=asc", "--jq", check))
        comments.extend(positive_id(value) for value in list_of(result.get("ids"), 50))
        if count(result.get("count")) < 50:
            return sorted(set(comments))
    raise PublishError("Comment lookup exceeded its page limit.")


def still_owned(repository, comment_id, body=None):
    comment = dictionary(api(f"repos/{repository}/issues/comments/{comment_id}"))
    text = comment.get("body")
    return (
        comment.get("id") == comment_id
        and dictionary(comment.get("user")).get("login") == AUTHOR
        and isinstance(text, str)
        and text.startswith(MARKER + "\n")
        and (body is None or text == body)
    )


def deliver(repository, number, pair, body):
    comments = matching_comments(repository, number)
    pull = live_pull(repository, number)
    if pull.get("state") != "open" or pull_identity(pull) != pair:
        return False
    endpoint = f"repos/{repository}/issues/{number}/comments"
    if comments:
        endpoint = f"repos/{repository}/issues/comments/{comments[0]}"
    try:
        response = dictionary(api(endpoint, "--method", "PATCH" if comments else "POST", payload={"body": body}))
        comment_id = positive_id(response.get("id"))
        require(
            (not comments or comment_id == comments[0])
            and response.get("body") == body
            and dictionary(response.get("user")).get("login") == AUTHOR,
            "GitHub did not confirm the expected comment write.",
        )
    except (PublishError, OSError, ValueError, subprocess.SubprocessError):
        possible = comments[:1] or matching_comments(repository, number)
        matching = [comment for comment in possible if still_owned(repository, comment, body)]
        require(len(matching) == 1, "The comment write could not be confirmed by readback.")
        comment_id = matching[0]
    pending = ""
    verification_error = None
    for _attempt in range(2):
        try:
            pull = live_pull(repository, number)
            verification_error = None
            if pull.get("state") != "open" or pull_identity(pull) != pair:
                pending = "The PR revisions changed during delivery. A new review is pending."
            break
        except (PublishError, OSError, ValueError, subprocess.SubprocessError) as exc:
            verification_error = exc
    if verification_error is not None:
        pending = "The publisher could not verify the current PR revisions. A new review is pending."
    if pending:
        if still_owned(repository, comment_id, body):
            api(
                f"repos/{repository}/issues/comments/{comment_id}",
                "--method",
                "PATCH",
                payload={
                    "body": f"{MARKER}\n## Cloudwright architecture review\n\n{pending}\n",
                },
            )
        if verification_error is not None:
            raise PublishError("The post-write PR revision check was unavailable.") from None
        return False
    for duplicate in comments[1:]:
        if still_owned(repository, duplicate):
            gh(f"repos/{repository}/issues/comments/{duplicate}", "--method", "DELETE")
    return True


def main():
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    require(
        os.environ.get("GITHUB_EVENT_NAME") == "workflow_run" and REPO.fullmatch(repository),
        "Expected a GitHub workflow run event.",
    )
    with Path(os.environ["GITHUB_EVENT_PATH"]).open("rb") as handle:
        raw_event = handle.read(MAX_JSON + 1)
    require(len(raw_event) <= MAX_JSON, "GitHub event exceeds its size limit.")
    event = dictionary(decode(raw_event))
    run_event, owner = dictionary(event.get("workflow_run")), dictionary(event.get("repository"))
    run_id, repo_id = positive_id(run_event.get("id")), positive_id(owner.get("id"))
    run = dictionary(api(f"repos/{repository}/actions/runs/{run_id}"))
    path = run.get("path")
    require(
        owner.get("full_name") == repository
        and event.get("action") == "completed"
        and run.get("id") == run_id
        and isinstance(path, str)
        and path.partition("@")[0] == WORKFLOW
        and run.get("event") == "pull_request"
        and run.get("status") == "completed"
        and run.get("conclusion") in ("success", "failure")
        and run.get("head_sha") == run_event.get("head_sha")
        and run.get("run_attempt") == run_event.get("run_attempt")
        and dictionary(run.get("repository")).get("id") == repo_id
        and dictionary(run.get("head_repository")).get("id") == repo_id,
        "Unexpected candidate workflow source.",
    )
    resolved = resolve_pull(repository, repo_id, run)
    if resolved is None:
        print("Candidate did not identify one current, trusted pull request.")
        return
    number, pair = resolved
    report = get_review(repository, run_id, repo_id, pair[1], run.get("run_attempt"))
    if report is None:
        print("This run did not produce the trusted comment artifact.")
        return
    require(
        positive_id(report.get("source_run_id")) == run_id
        and positive_id(report.get("source_run_attempt")) == positive_id(run.get("run_attempt")),
        "Candidate review names a different run or attempt.",
    )
    body = render(report, repository, run_id, pair)
    if deliver(repository, number, pair, body):
        print("Published the current Cloudwright review.")
    else:
        print("The PR advanced. The report is available in the originating job.")


if __name__ == "__main__":
    try:
        main()
    except PublishError as error:
        raise SystemExit(f"Cloudwright comment delivery failed. {error}") from None
    except (OSError, TypeError, KeyError, ValueError, AttributeError, subprocess.SubprocessError):
        raise SystemExit("Cloudwright comment delivery failed. GitHub or candidate evidence was invalid.") from None
