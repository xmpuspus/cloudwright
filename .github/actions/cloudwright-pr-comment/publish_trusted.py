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
SCOPE = re.compile(r"[0-9a-f]{64}")
REPO = re.compile(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+")
IDENTIFIER = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.:/ -]{0,100}")
# The code of a PCI DSS finding for one connection has 103 characters.
FINDING_CODE = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.:/ -]{0,105}")
SPEC_PATH = re.compile(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*")
ASSOCIATIONS = {"MEMBER", "OWNER", "COLLABORATOR"}
FIELDS = {"config.count", "config.multi_az", "config.backup", "config.encryption", "tier", "port"}
# The comment shows what the "require" input of the action gave.
DECISIONS = {
    "advisory": "none set",
    "satisfied": "passed",
    "violated": "failed",
    "missing-evidence": "failed, because evidence is missing",
}
# These checks have no pass level. Their status says only that they ran.
WITHOUT_LEVEL = {"comparison", "findings", "compliance", "score", "analyze"}
DISPOSITIONS = {"existing", "introduced", "resolved", "worsened", "improved", "unknown"}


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


WHOLE_DESIGN = (0, None)


class Price(NamedTuple):
    """The amount that one side of the comparison can show. A side without a usable price has none."""

    amount: float | None = None
    # The transfers that the amount leaves out. None means that a component can be missing too.
    left_out: tuple[int, str | None] | None = None
    notes: tuple[str, ...] = ()


def amount(value):
    if value is None:
        return None
    require(
        type(value) in (int, float) and 0 <= value <= 10**12 and math.isfinite(value), "Unexpected published price."
    )
    # Adding zero turns -0.0 into 0.0.
    return round(value, 2) + 0.0


def read_price(label, side):
    side = {} if side is None else dictionary(side)
    status = side.get("status")
    require(status in (None, "estimated", "saved", "partial", "missing", "failed"), "Unexpected price status.")
    if status is None:
        return Price()
    if status in ("missing", "failed"):
        return Price(notes=(f"- {label} price: not available.",))
    priced, reported, unpriced, omitted = (
        None if side.get(key) is None else count(side[key])
        for key in ("priced_rows", "reported_rows", "unpriced_count", "omitted_transfers")
    )
    scope, confidence = side.get("omitted_transfer_scope_sha256"), side.get("confidence")
    require(scope is None or (isinstance(scope, str) and SCOPE.fullmatch(scope)), "Unexpected transfer scope.")
    require(confidence in (None, "high", "low"), "Unexpected price confidence.")
    require(None in (priced, reported) or priced <= reported, "Unexpected priced component count.")
    every_component = priced is not None and priced == reported and unpriced == 0
    notes = [f"- {label} components with a price: {shown(priced)} of {shown(reported)}."]
    if omitted != 0:
        notes.append(f"- {label} connections without a transfer price: {shown(omitted)}.")
    if confidence is not None:
        notes.append(f"- {label} price confidence: `{confidence}`.")
    total, subtotal = amount(side.get("monthly_total")), amount(side.get("priced_subtotal"))
    if priced == 0 and reported != 0 and not subtotal:
        return Price(notes=tuple(notes))  # No part has a known price, so a zero would be wrong.
    if every_component and omitted == 0 and status != "partial" and total is not None:
        return Price(total, WHOLE_DESIGN, tuple(notes))
    return Price(subtotal, (omitted, scope) if every_component and omitted and scope else None, tuple(notes))


def shown(value):
    return "unknown" if value is None else value


def compare_prices(cost):
    """Return the lines for the price of both designs.

    The report comes from the pull request, so its own price change is never shown. A change is the difference of the
    two amounts in the comment, and only if both amounts cover the same parts. A report without a price change turns
    it off, for example because two saved prices use different settings.
    """
    base, head = read_price("Base", cost.get("base")), read_price("Head", cost.get("head"))
    partial = any(side.amount is not None and side.left_out != WHOLE_DESIGN for side in (base, head))
    claimed, change = cost.get("delta_monthly"), None
    require(claimed is None or (type(claimed) in (int, float) and abs(claimed) <= 10**12), "Unexpected price change.")
    if None not in (base.amount, head.amount, base.left_out, claimed):
        if base.left_out == head.left_out:
            change = round(head.amount - base.amount, 2) + 0.0
            # The report rounds the difference and the comment rounds each amount, so they can differ by one cent.
            require(abs(claimed - change) < 0.011, "Unexpected price change. It does not match the two prices.")
    currency = cost.get("currency")
    return (
        "",
        "### Monthly price of the parts with a known price" if partial else "### Monthly price",
        "",
        f"{price(base.amount, currency)} → {price(head.amount, currency)} (change {price(change, currency, '+')})",
        *(("", *base.notes, *head.notes) if base.notes or head.notes else ()),
    )


def price(value, currency, sign=""):
    if value is None:
        return "unknown"
    require(isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency), "Unexpected currency.")
    return f"{currency} {value:{sign},.2f}"


def render(report, repository, run_id, pair):
    require(
        (report.get("base_sha"), report.get("head_sha")) == pair, "Candidate review identities do not match the PR."
    )
    outcome = report.get("exit")
    require(type(outcome) is int and 0 <= outcome <= 2, "Unexpected review outcome.")
    base, head = pair
    lines = [MARKER, "## Cloudwright architecture review", "", f"- Base commit `{base}`", f"- Head commit `{head}`"]
    if report.get("start_sha") is not None:
        lines.append(f"- The comparison starts at `{revision(report['start_sha'])}`, where this branch left the base.")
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
    if report.get("terraform_changes"):
        lines.append(
            f"- Terraform-related paths changed: {count(report['terraform_changes'])}. Preview evidence unavailable."
        )
    result = report.get("review")
    if result is None:
        if report.get("design_removed"):
            lines.append("- The head commit does not contain this design, so its checks did not run.")
        lines.extend(("", "Monthly price change: unknown."))
    else:
        result = dictionary(result)
        lines.extend(compare_prices(dictionary(result.get("cost"))))
        if result.get("change_count") is None:
            reason = (
                "The base design could not be read." if report.get("base_unreadable") else "The base has no design."
            )
            lines.extend(("", "### Architecture changes", "", reason))
        else:
            lines.extend(("", f"### Architecture changes ({count(result['change_count'])})", ""))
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
        if result.get("hidden_changes"):
            lines.append(f"- {count(result['hidden_changes'])} more changes are in the design files.")
        blockers = result.get("introduced_blockers")
        blockers = "unknown" if blockers is None else count(blockers)
        lines.extend(("", "### Findings", "", f"- Introduced blockers: {blockers}"))
        for finding in list_of(result.get("findings"), 20):
            finding = dictionary(finding)
            severity, position = finding.get("severity"), finding.get("disposition")
            code = finding.get("code")
            if severity in ("critical", "high") and code is not None:
                require(position in DISPOSITIONS, "Unexpected finding disposition.")
                require(isinstance(code, str) and FINDING_CODE.fullmatch(code), "Unexpected finding code.")
                lines.append(f"- `{code}`, {severity}, {position}")
        if result.get("hidden_findings"):
            lines.append(f"- {count(result['hidden_findings'])} more rules have a finding.")
        lines.append("- This list has only critical and high findings, and each rule once.")
        decision = result.get("decision")
        require(isinstance(decision, str) and decision in DECISIONS, "Unexpected architecture policy verdict.")
        lines.extend(("", "### Checks", "", f"- Required rules: {DECISIONS[decision]}"))
        failed = False
        for check in list_of(result.get("checks"), 25):
            check = dictionary(check)
            check_status = check.get("status")
            require(
                check_status in ("passed", "failed", "partial", "unavailable", "skipped"),
                "Unexpected review check status.",
            )
            name = identifier(check.get("name"))
            failed |= check_status == "failed"
            ran = check_status == "passed" and name in WITHOUT_LEVEL
            lines.append(f"- `{name}`: `{'ran' if ran else check_status}`")
        if failed and outcome == 0:
            lines.append("- A failed check is advice in this run. It does not fail the job.")
    label = ("completed", "required check failed", "execution failed")[outcome]
    attempt = positive_id(report.get("source_run_attempt"))
    lines.extend(
        (
            "",
            f"Review outcome: **{label}**.",
            f"[Job run](https://github.com/{repository}/actions/runs/{run_id}/attempts/{attempt})",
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
