"""Run the same paired review and comment delivery for both composite actions."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

from public_report import (
    DEFAULT_MARKER,
    MARKER_RE,
    list_or_empty,
    money,
    object_or_empty,
    project_review,
    render,
    safe_id,
)

SHA = re.compile(r"[0-9a-f]{40}")
REPOSITORY = re.compile(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+")
KNOWN_CHECKS = {"validate", "cost", "score", "analyze", "lint", "diff", "policy"}
POLICY_REQUIREMENTS = {"no-introduced-blockers", "preview"}
LIMIT = 2_000_000


class ReviewError(ValueError):
    """A diagnostic safe to put in the job summary."""


def _run(args, *, stdin=None, timeout=90):
    try:
        return subprocess.run(args, input=stdin, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise ReviewError(f"{args[0]} timed out.") from None
    except OSError:
        raise ReviewError(f"{args[0]} could not start.") from None


def _csv(value, options=None):
    items = list(dict.fromkeys(word.strip() for word in value.split(",") if word.strip()))
    if any(not safe_id(item) or (options is not None and item not in options) for item in items):
        raise ReviewError("A check, policy requirement or compliance framework was invalid.")
    return items


def _path(value):
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or "\x00" in value or len(value) > 1024:
        raise ReviewError("The spec and policy inputs must be repository-relative paths.")
    return path.as_posix()


def _git(*args):
    return _run(["git", "--no-replace-objects", *args])


def _commit(ref):
    result = _git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    revision = result.stdout.decode("ascii", errors="replace").strip()
    if result.returncode or not SHA.fullmatch(revision):
        raise ReviewError("A comparison revision is unavailable. Check out the PR with its base history.")
    return revision


def _blob(revision, name):
    object_name = f"{revision}:{name}"
    size = _git("cat-file", "-s", object_name)
    if size.returncode:
        if b"does not exist" in size.stderr or b"exists on disk, but not in" in size.stderr:
            return None
        raise ReviewError("Git could not locate a spec or policy object at the requested revision.")
    if not size.stdout.strip().isdigit() or int(size.stdout) > LIMIT:
        raise ReviewError("A tracked spec or policy exceeds the 2 MB input limit.")
    result = _git("cat-file", "blob", object_name)
    if result.returncode:
        raise ReviewError("Git could not read a spec or policy as a file.")
    return result.stdout


def _changed_paths(base, head):
    result = _git("diff", "--name-status", "-z", "--find-renames", base, head, "--")
    if result.returncode or len(result.stdout) > LIMIT:
        raise ReviewError("Git could not provide a bounded base-to-head change list.")
    fields = iter(result.stdout.decode("utf-8", errors="surrogateescape").split("\0")[:-1])
    paths, renames = [], {}
    for status in fields:
        old = next(fields, None)
        new = next(fields, None) if status.startswith(("R", "C")) else old
        if old is None or new is None:
            raise ReviewError("Git returned a malformed change list.")
        paths.extend((old, new))
        if status.startswith("R"):
            renames[old] = new
    return renames, set(paths)


def _decode_json(raw):
    if len(raw) > LIMIT:
        raise ReviewError("The CLI returned more than 2 MB of JSON output.")
    try:
        return json.loads(raw)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ReviewError("The command did not return valid JSON.") from None


def _diagnostic_from_stderr(stderr):
    text = stderr[:8192].decode("utf-8", errors="replace").lower()
    for term, label in (
        ("no such option", "CLI does not support a requested option"),
        ("no such command", "CLI does not support a requested command"),
        ("no such file", "CLI could not open an input"),
        ("not available", "CLI reported an unavailable dependency or result"),
        ("not installed", "CLI reported a missing dependency"),
        ("invalid", "CLI reported invalid input"),
    ):
        if term in text:
            return label
    return "CLI wrote diagnostics to stderr" if stderr else ""


def _invoke(command, *args, allowed=(0,)):
    result = _run(["cloudwright", "--json", command, *map(str, args)])
    stderr = _diagnostic_from_stderr(result.stderr)
    if stderr:
        stderr = f" {stderr}."
    try:
        envelope = object_or_empty(_decode_json(result.stdout))
    except ReviewError as exc:
        raise ReviewError(f"{command} exited with {result.returncode}. {exc}{stderr}") from None
    data = object_or_empty(envelope.get("data"))
    if result.returncode not in allowed or not data:
        error = safe_id(object_or_empty(envelope.get("error")).get("code"))
        code = f" Error code `{error}`." if error else ""
        raise ReviewError(f"{command} exited with {result.returncode} without usable results.{code}{stderr}")
    return data, result.returncode


def _supplemental(report, checks, files, frameworks, workload, fail_on):
    """Run legacy single-spec checks that supplement or replace a paired review."""
    head, policy = files
    if not head:
        return 0
    diagnostics, worst = report["diagnostics"], 0
    if "validate" in checks and not report["review"]:
        if not frameworks:
            diagnostics.append("Single-spec validation was skipped because no compliance framework was selected.")
        else:
            data, _ = _invoke("validate", head, "--compliance", ",".join(frameworks))
            results = data.get("results")
            if (
                not isinstance(results, list)
                or not results
                or any(type(object_or_empty(item).get("passed")) is not bool for item in results)
            ):
                raise ReviewError("validate did not provide usable results in data.results.")
            failed = sum(not item["passed"] for item in results)
            diagnostics.append(f"Head-only validation: {failed} of {len(results)} frameworks failed.")
            if failed and fail_on != "none":
                worst = 1
    if "cost" in checks and not report["review"]:
        args = ["--workload-profile", workload] if workload else []
        data, _ = _invoke("cost", head, *args)
        amount = money(object_or_empty(data.get("estimate")).get("monthly_total"))
        diagnostics.append(
            f"Head-only monthly estimate: {amount:,.2f}."
            if amount is not None
            else "Head-only monthly estimate unavailable."
        )
    if "score" in checks:
        data, _ = _invoke("score", head)
        grade = object_or_empty(data.get("score")).get("grade")
        diagnostics.append(
            f"Head architecture grade: `{grade}`."
            if grade in ("A", "B", "C", "D", "F")
            else "Head architecture score calculated."
        )
    if "analyze" in checks:
        data, _ = _invoke("analyze", head)
        if not isinstance(data.get("analysis"), dict):
            raise ReviewError("analyze did not provide a usable head analysis.")
        diagnostics.append("Head blast-radius analysis completed. Details stay in the local review.")
    if "lint" in checks:
        data, _ = _invoke("lint", head, allowed=(0, 1))
        warnings = data.get("warnings")
        if not isinstance(warnings, list):
            raise ReviewError("lint did not provide a findings list.")
        errors = sum(object_or_empty(entry).get("severity") == "error" for entry in warnings)
        diagnostics.append(f"Head lint: {errors} errors and {len(warnings) - errors} other findings.")
        if (errors and fail_on == "error") or (warnings and fail_on == "warning"):
            worst = 1
    if "policy" in checks:
        if not policy:
            diagnostics.append("Custom policy check was skipped because the baseline policy is unavailable.")
            if fail_on != "none":
                worst = 1
        else:
            data, decision = _invoke("policy", head, "--rules", policy, allowed=(0, 1))
            evaluation = data.get("evaluation")
            if not isinstance(evaluation, dict):
                raise ReviewError("policy did not provide a usable decision.")
            warnings = evaluation.get("warn_count", 0)
            diagnostics.append("Baseline custom policy completed on the head spec.")
            if (decision and fail_on != "none") or (warnings and fail_on == "warning"):
                worst = 1
    return worst


def _inputs(report, scratch, opts):
    pr = opts.get("CW_EVENT") == "pull_request"
    base_input, head_input = opts.get("CW_BASE_SHA", ""), opts.get("CW_HEAD_SHA", "")
    if pr and (not SHA.fullmatch(base_input) or not SHA.fullmatch(head_input)):
        raise ReviewError("The PR event did not supply full base and head commit identities.")
    head = _commit(head_input or "HEAD")
    base_ref = base_input or opts.get("CW_BASE_REF")
    if base_ref:
        base = _commit(base_ref)
    else:
        parent = _git("rev-parse", "--verify", "HEAD~1")
        base = _commit("HEAD~1") if parent.returncode == 0 else None
    report.update(base_sha=base, head_sha=head)
    renames, paths = _changed_paths(base, head) if base else ({}, set())
    report["terraform_changes"] = sum(
        path.endswith((".tf", ".tf.json", ".tfstate", ".tfstate.backup")) for path in paths
    )

    path = _path(opts.get("CW_SPEC", ""))
    old_path = next((old for old, new in renames.items() if new == path), path)
    new_path = renames.get(path, path)
    report["head_spec"] = safe_id(new_path)
    head_blob, base_blob = _blob(head, new_path), _blob(base, old_path) if base else None
    if not pr and opts.get("CW_OLD_SPEC"):
        previous = Path(opts["CW_OLD_SPEC"])
        if not previous.is_file() or previous.stat().st_size > LIMIT:
            raise ReviewError("The manual baseline spec is absent or exceeds 2 MB.")
        base_blob = previous.read_bytes()
        report["manual_baseline"] = True
    before = scratch / "before.yaml"
    after = scratch / "after.yaml"
    if base_blob is not None:
        before.write_bytes(base_blob)
    if head_blob is not None:
        after.write_bytes(head_blob)
    if old_path != new_path:
        report["diagnostics"].append("The architecture spec was renamed between the comparison revisions.")
    if opts.get("CW_POLICY_FILE"):
        policy_path = _path(opts["CW_POLICY_FILE"])
        base_policy = _blob(base, policy_path) if base else None
        head_policy = _blob(head, policy_path)
        report["policy"] = (
            {"source": "base", "changed": base_policy != head_policy} if base_policy is not None else None
        )
        selected = scratch / "policy.yaml"
        if base_policy is not None:
            selected.write_bytes(base_policy)
    return before if before.is_file() else None, after if after.is_file() else None, (scratch / "policy.yaml")


def assess(scratch: Path, opts: dict[str, str]) -> tuple[dict, int]:
    report = {
        "base_sha": None,
        "head_sha": None,
        "head_spec": None,
        "terraform_changes": 0,
        "scope": "no completed review",
        "review": None,
        "diagnostics": [],
    }
    try:
        checks = _csv(opts.get("CW_CHECKS", ""), KNOWN_CHECKS)
        requirements = _csv(opts.get("CW_REQUIRE", ""), POLICY_REQUIREMENTS)
        frameworks = _csv(opts.get("CW_COMPLIANCE", ""))
        fail_on = opts.get("CW_FAIL_ON", "none")
        workload = opts.get("CW_WORKLOAD", "")
        if fail_on not in ("error", "warning", "none") or (workload and not safe_id(workload)):
            raise ReviewError("The single-spec severity or workload option was invalid.")
        base, head, policy_file = _inputs(report, scratch, opts)
        decision = 0
        if not base or not head:
            report["scope"] = "single head architecture" if head else "architecture spec unavailable at head"
            if base is None and head is None:
                report["diagnostics"].append("The architecture spec is absent from both comparison revisions.")
            else:
                absent = "baseline" if not base else "head"
                report["diagnostics"].append(
                    f"The {absent} architecture spec is absent. Paired results are unavailable."
                )
            if requirements:
                report["diagnostics"].append("Required paired evidence is missing.")
                decision = 1
        else:
            flags = [arg for framework in frameworks for arg in ("--compliance", framework)]
            flags.extend(arg for requirement in requirements for arg in ("--require", requirement))
            flags.extend(("--head-sha", report["head_sha"]))
            if report["base_sha"] and not report.get("manual_baseline"):
                flags.extend(("--base-sha", report["base_sha"]))
            if workload:
                flags.extend(("--workload-profile", workload))
            data, decision = _invoke("check", base, head, *flags, allowed=(0, 1))
            review = object_or_empty(data.get("review"))
            for revision in ("head", "base"):
                sha = report[f"{revision}_sha"]
                if revision == "base" and report.get("manual_baseline"):
                    sha = None
                if object_or_empty(review.get(revision)).get("git_sha") != sha:
                    raise ReviewError(f"The candidate review did not attest to the requested {revision} revision.")
            try:
                report["review"] = project_review(review)
            except ValueError as exc:
                raise ReviewError(str(exc)) from None
            report["scope"] = "paired architecture spec review"
        if report["terraform_changes"]:
            report["diagnostics"].append("Terraform coverage is unavailable. This workflow did not inspect a plan.")
        decision = max(
            decision,
            _supplemental(
                report,
                checks,
                (head, policy_file if policy_file.is_file() else None),
                frameworks,
                workload,
                fail_on,
            ),
        )
    except ReviewError as exc:
        report["diagnostics"].append(str(exc))
        decision = 2
    report["cost_delta_monthly"] = report["review"]["cost"]["delta_monthly"] if report["review"] else None
    report["outcome"] = ("completed", "required check failed", "execution failed")[decision]
    report["exit"] = decision
    return report, decision


def _append(path, content):
    if path:
        with Path(path).open("a", encoding="utf-8") as stream:
            stream.write(content)


def collect():
    marker = os.environ.get("CW_MARKER", DEFAULT_MARKER)
    if not MARKER_RE.fullmatch(marker):
        raise ReviewError("The comment marker must be one HTML comment with an alphanumeric identifier.")
    results = Path(tempfile.mkdtemp(prefix="cloudwright-review-", dir=os.environ.get("RUNNER_TEMP")))
    with tempfile.TemporaryDirectory(prefix="inputs-", dir=results) as scratch:
        report, decision = assess(Path(scratch), dict(os.environ))
    comment, evidence = results / "comment.md", results / "review.json"
    body = render(report, marker)
    comment.write_text(body, encoding="utf-8")
    evidence.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    comment_mode = "enabled" if os.environ.get("CW_CAN_COMMENT") == "true" else "disabled for this run"
    _append(os.environ.get("GITHUB_STEP_SUMMARY"), body + f"PR comment delivery: {comment_mode}.\n")
    delta = report["cost_delta_monthly"]
    outputs = {
        "artifact_id": results.name,
        "comment_body_path": comment,
        "report_path": evidence,
        "cost_delta_monthly": "" if delta is None else delta,
        "exit_code": decision,
    }
    _append(os.environ.get("GITHUB_OUTPUT"), "".join(f"{key}={value}\n" for key, value in outputs.items()))
    print(f"Cloudwright assessment: {report['outcome']}. See the job summary.")


def _gh(*arguments, stdin=None):
    return _run(["gh", "api", *arguments], stdin=stdin)


def _gh_result(response):
    if response.returncode:
        stderr = response.stderr[:8192].decode("utf-8", errors="replace")
        status = re.search(r"HTTP ([1-5][0-9]{2})", stderr)
        code = f" (HTTP {status[1]})" if status else ""
        raise ReviewError(f"The GitHub comments API request failed{code}.")
    return _decode_json(response.stdout)


def post():
    repo, number = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("CW_PR", "")
    head = os.environ.get("CW_HEAD_SHA", "")
    marker = os.environ.get("CW_MARKER", DEFAULT_MARKER)
    author = os.environ.get("CW_COMMENT_AUTHOR", "github-actions[bot]")
    if not REPOSITORY.fullmatch(repo) or not re.fullmatch(r"[1-9][0-9]{0,9}", number) or not SHA.fullmatch(head):
        raise ReviewError("Comment delivery requires a repository, PR number and current head identity.")
    body = Path(os.environ["CW_COMMENT_PATH"]).read_text(encoding="utf-8")
    if not MARKER_RE.fullmatch(marker) or not body.startswith(marker + "\n") or len(body) > 60000:
        raise ReviewError("The redacted comment was missing its marker or exceeded its size limit.")
    comments = f"repos/{repo}/issues/{number}/comments"
    pages = _gh_result(_gh(comments + "?per_page=100", "--paginate", "--slurp"))
    existing = next(
        (
            item["id"]
            for page in list_or_empty(pages)
            for item in map(object_or_empty, list_or_empty(page))
            if object_or_empty(item.get("user")).get("login") == author
            and type(item.get("id")) is int
            and isinstance(item.get("body"), str)
            and item["body"].startswith(marker + "\n")
        ),
        None,
    )
    latest = _gh_result(_gh(f"repos/{repo}/pulls/{number}"))
    if head != object_or_empty(object_or_empty(latest).get("head")).get("sha"):
        print("The PR head advanced. The summary and redacted artifact record the earlier comparison.")
        return
    endpoint, method = (f"repos/{repo}/issues/comments/{existing}", "PATCH") if existing else (comments, "POST")
    response = _gh(endpoint, "--method", method, "--input", "-", stdin=json.dumps({"body": body}).encode())
    if response.returncode and b"Resource not accessible by integration" in response.stderr:
        message = "The token is read-only. See the job summary and redacted review artifact."
        print(f"::warning::{message}")
        _append(os.environ.get("GITHUB_STEP_SUMMARY"), f"\n{message}\n")
        return
    comment_id = object_or_empty(_gh_result(response)).get("id")
    if type(comment_id) is not int:
        raise ReviewError("The GitHub write did not return a comment ID.")
    action = "Updated" if existing else "Created"
    print(f"{action} Cloudwright comment {comment_id} for {head}.")
    _append(os.environ.get("GITHUB_STEP_SUMMARY"), f"\n{action} PR comment {comment_id}.\n")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["collect"]:
            collect()
        elif sys.argv[1:] == ["post"]:
            post()
        else:
            raise ReviewError("Expected an action phase of collect or post.")
    except ReviewError as error:
        print(f"::error::{error}", file=sys.stderr)
        sys.exit(2)
