"""Write the review report of a pull request and post it, for both Cloudwright actions.

The files and text of a pull request are untrusted. Designs are read as Git objects, only fields that the comment
writer knows go into the report, and exception text goes only to the job log.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

import publish_trusted as publisher

try:
    import yaml
    from cloudwright import ArchSpec
    from cloudwright.change_review import ChangeReviewOptions, review_change, validate_review_pricing
    from cloudwright.exporter.text import plain_text
    from cloudwright.spec import CostEstimate
except ImportError as error:
    print(f"::error::This action needs Cloudwright 1.11.0 or later. {error}")
    sys.exit(2)

LIMIT = 2_000_000
CHECKS = {"validate", "cost", "score", "analyze", "lint", "diff", "policy"}
TERRAFORM = (".tf", ".tf.json", ".tfvars", ".tfvars.json", ".tfstate", ".tfstate.backup")
DESIGN_NAME = re.compile(r"(?:^|[-_.])(?:cloudwright|arch|architecture|spec|archspec)(?:$|[-_.])")
# A change shows first what it adds or resolves, because the report holds only 20 findings.
DISPOSITIONS = ("introduced", "worsened", "resolved", "improved", "existing", "unknown")


class ReviewError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise ReviewError(message)


def log(message, level=""):
    """Print one line. Text from a design cannot add a command: GitHub reads ``::`` at the start and ``##[`` anywhere."""
    text = plain_text(message).replace("##[", "## [")
    print(f"::{level}::{text}" if level else text)


def append(variable, text):
    if path := os.environ.get(variable):
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(text)


def words(name):
    return list(dict.fromkeys(word.strip() for word in os.environ.get(name, "").split(",") if word.strip()))


def git(*args):
    return subprocess.run(["git", "--no-replace-objects", *args], capture_output=True, timeout=60)


def commit(ref):
    result = git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    require(result.returncode == 0, f"The revision {ref} is not in the checkout. Check out with fetch-depth: 0.")
    return result.stdout.decode().strip()


def parent(head):
    if git("rev-parse", "--verify", f"{head}^1").returncode == 0:
        return commit(f"{head}^1")
    headers = git("cat-file", "commit", head).stdout.split(b"\n\n", 1)[0].splitlines()
    shallow = any(line.startswith(b"parent ") for line in headers)
    require(not shallow, "The base commit is not in the checkout. Check out with fetch-depth: 0.")
    return None


def blob(revision, path):
    """Return the file of a commit, or None if the commit does not have it."""
    if revision is None:
        return None
    size = git("cat-file", "-s", f"{revision}:{path}")
    if size.returncode:
        absent = b"does not exist" in size.stderr or b"exists on disk, but not in" in size.stderr
        require(absent, f"Git could not read {path} at {revision}.")
        return None
    require(int(size.stdout) <= LIMIT, f"{path} is larger than 2 MB.")
    content = git("cat-file", "blob", f"{revision}:{path}")
    require(content.returncode == 0, f"{path} is not a file at {revision}.")
    return content.stdout


def relative(value):
    path = PurePosixPath(value)
    require(value and not path.is_absolute() and ".." not in path.parts, "Use a path inside the repository.")
    return path.as_posix()


def workspace_file(path):
    workspace = Path(os.environ.get("GITHUB_WORKSPACE") or ".").resolve()
    target = workspace / relative(path)
    require(target.resolve().is_relative_to(workspace) and not target.is_symlink(), f"{path} leaves the workspace.")
    if not target.exists():
        return None
    require(target.is_file() and target.stat().st_size <= LIMIT, f"{path} is not a file of 2 MB or less.")
    return target.read_bytes()


def branch_start(base, head):
    """The commit where the branch left its base. A later change of the base is not a change of the pull request."""
    result = git("merge-base", base, head)
    require(result.returncode == 0, "Git could not find the start of this branch. Check out with fetch-depth: 0.")
    return result.stdout.decode().strip()


def changed_paths(base, head):
    result = git("diff", "--name-status", "-z", "--find-renames", base, head, "--")
    require(result.returncode == 0, "Git could not list the changed files. Check out with fetch-depth: 0.")
    fields = iter(result.stdout.decode(errors="surrogateescape").split("\0")[:-1])
    renames, paths = {}, set()
    for status in fields:
        old = next(fields)
        new = next(fields) if status[0] in "RC" else old
        paths.update((old, new))
        if status[0] == "R":
            renames[old] = new
    return renames, paths


def base_design(base, path, renames):
    return blob(base, next((old for old, new in renames.items() if new == path), path))


def is_design(content):
    """True or False, and None for content that does not parse."""
    if content is None:
        return False
    try:
        data = yaml.safe_load(content)
    except (yaml.YAMLError, ValueError, RecursionError):
        return None
    return isinstance(data, dict) and (isinstance(data.get("components"), list) or {"name", "provider"} <= data.keys())


def named_like_a_design(path):
    return bool(DESIGN_NAME.search(PurePosixPath(path).stem.lower()))


def can_be_a_design(path):
    return (
        path.lower().endswith((".yaml", ".yml", ".json"))
        and not path.lower().endswith(TERRAFORM)
        and not path.startswith(".github/")
        and (named_like_a_design(path) or path.startswith((".cloudwright/", "examples/change-review/")))
    )


def discover(base, head, configured, renames, paths):
    """Prefer a design that this change touches over a configured path that it does not touch."""
    if configured in paths:
        return configured
    names = sorted({renames.get(path, path) for path in paths if can_be_a_design(path)})
    require(len(names) <= 100, "More than 100 changed files can be a design. Set discover-spec to false.")
    current, removed, broken = [], [], []
    for name in names:
        shape = is_design(blob(head, name))
        if shape:
            current.append(name)
        elif is_design(base_design(base, name, renames)):
            removed.append(name)
        elif shape is None and named_like_a_design(name):
            broken.append(name)
    if current or removed:
        found = current or removed
        log(f"Selected {found[0]} from {len(found)} changed designs.")
        return found[0]
    # One broken design gets the normal input error. More than one gives no reason to prefer any of them.
    return broken[0] if len(broken) == 1 else configured


def load(folder, label, path, content):
    target = folder / (label + (".json" if path.lower().endswith(".json") else ".yaml"))
    target.write_bytes(content)
    return ArchSpec.from_file(target)


def compare(base, head, base_sha, head_sha):
    options = ChangeReviewOptions(
        compliance=words("CW_COMPLIANCE") or None,
        requirements=words("CW_REQUIRE"),
        workload_profile=os.environ.get("CW_WORKLOAD") or None,
    )
    validate_review_pricing(base, head, saved=False)
    return review_change(base, head, options, base_git_sha=base_sha if base else None, head_git_sha=head_sha)


def price_fields(price):
    if price is None:
        return None
    return {
        "status": price.status,
        "monthly_total": price.monthly_total,
        "priced_subtotal": price.priced_subtotal,
        "priced_rows": len(price.breakdown),
        "reported_rows": len(price.breakdown) + len(price.unpriced_components),
        "unpriced_count": len(price.unpriced_components),
        "omitted_transfers": len(price.omitted_transfer_connections),
        "omitted_transfer_scope_sha256": price.omitted_transfer_scope_sha256,
        "confidence": price.pricing_confidence,
    }


def change_row(change):
    path = change.path[1:] if change.path[:1] == [change.subject] else change.path
    field = ".".join(path) if ".".join(path) in publisher.FIELDS else None
    subject = change.subject.replace("→", " to ")
    row = {
        "scope": change.scope,
        "subject": subject if publisher.IDENTIFIER.fullmatch(subject) else None,
        "field": field,
        "operation": change.operation,
    }
    values = (change.before, change.after)
    if field and all(type(value) in (int, bool) and abs(value) <= 10**9 for value in values):
        row["before"], row["after"] = values
    return row


def finding_rows(findings):
    rows = {}
    for item in findings:
        finding = item.after or item.before
        if finding.severity in ("critical", "high"):
            code = finding.rule_id or finding.code
            if not publisher.FINDING_CODE.fullmatch(code):
                code = re.sub(r"[^a-zA-Z0-9_.:/ -]", "_", code)[:106]
            rows[code, finding.severity, item.disposition] = None
    ordered = sorted(rows, key=lambda row: DISPOSITIONS.index(row[2]))
    return [dict(zip(("code", "severity", "disposition"), row, strict=True)) for row in ordered]


def report_review(review):
    base, head = review.cost.base, review.cost.head
    changes = []
    for row in map(change_row, review.changes):
        if row not in changes:
            changes.append(row)
    findings = finding_rows(review.findings)
    return {
        "cost": {
            "base": price_fields(base),
            "head": price_fields(head),
            "delta_monthly": review.cost.delta_monthly,
            "currency": head.currency or (base.currency if base else None),
        },
        # Without a base there is nothing to count, and a zero would claim that nothing changed.
        "change_count": None if base is None else len(review.changes),
        "changes": changes[:30],
        "hidden_changes": len(changes[30:]),
        "introduced_blockers": review.introduced_blockers,
        "findings": findings[:20],
        "hidden_findings": len(findings[20:]),
        "decision": review.decision,
        "checks": [{"name": check.name, "status": check.status} for check in review.checks],
    }


def cloudwright(folder, command, *args):
    """Run one check of the head design. The folder holds no file of the pull request that the CLI could load."""
    result = subprocess.run(
        ["cloudwright", "--json", command, *args], cwd=folder, capture_output=True, text=True, timeout=120
    )
    for line in (result.stdout + result.stderr).splitlines():
        log(f"| {line}")
    try:
        data = json.loads(result.stdout)["data"]
    except (ValueError, KeyError, TypeError):
        data = None
    require(
        result.returncode in (0, 1) and isinstance(data, dict),
        f"cloudwright {command} exited with {result.returncode} without a result.",
    )
    return data


def policy_rules(folder, base, head):
    path = relative(os.environ["CW_POLICY_FILE"])
    rules, proposed = blob(base, path), blob(head, path)
    if rules is None:
        log(f"The base does not have {path}. The policy of the head commit applies.")
        rules = proposed
    elif rules != proposed:
        log(f"This change edits {path}. The policy of the base applies.")
    require(rules is not None, f"The policy file {path} is not in the repository.")
    target = folder / "policy.yaml"
    target.write_bytes(rules)
    return target


def head_check(folder, name, spec, frameworks, base, head, fail_on):
    """Return the status of one check and whether it fails the job."""
    if name == "validate":
        if not frameworks:
            return "skipped", False
        data = cloudwright(folder, "validate", spec, f"--compliance={','.join(frameworks)}")
        results = data["results"]
        controls = [control for result in results for control in result.get("checks", []) if not control["passed"]]
        failed = any(not result["passed"] for result in results) or any(
            control.get("severity") in ("critical", "high") for control in controls
        )
        if data["not_covered"]:
            return "unavailable", fail_on != "none"
        fails = fail_on != "none" and (failed or (fail_on == "warning" and bool(controls)))
        return "failed" if failed else "passed", fails
    if name == "lint":
        severities = {item["severity"] for item in cloudwright(folder, "lint", spec)["warnings"]}
        fails = (fail_on != "none" and "error" in severities) or (fail_on == "warning" and "warning" in severities)
        return "failed" if "error" in severities else "passed", fails
    if name == "policy":
        if not os.environ.get("CW_POLICY_FILE"):
            log("The policy check needs the policy-file input. It did not run.")
            return "skipped", False
        rules = str(policy_rules(folder, base, head))
        result = cloudwright(folder, "policy", spec, "--rules", rules)["evaluation"]
        fails = (fail_on != "none" and result["deny_count"] > 0) or (fail_on == "warning" and result["warn_count"] > 0)
        return "failed" if result["deny_count"] else "passed", fails
    cloudwright(folder, name, spec)
    return "passed", False


def head_checks(folder, design, price, base, head):
    """Run the selected checks that the comparison does not cover."""
    selected = [name for name in words("CW_CHECKS") if name not in ("cost", "diff")]
    fail_on = os.environ.get("CW_FAIL_ON") or "error"
    if not selected:
        return [], 0
    frameworks = words("CW_COMPLIANCE") or (design.constraints.compliance if design.constraints else [])
    # A budget rule reads the price settings in the file. Use the price of this review, not a price that the file claims.
    quote = None
    if price.priced_subtotal is not None:
        quote = CostEstimate(
            monthly_total=price.priced_subtotal,
            breakdown=price.breakdown,
            data_transfer_monthly=price.data_transfer_monthly,
            currency=price.currency,
            unpriced_components=price.unpriced_components,
            omitted_transfer_connections=price.omitted_transfer_connections,
            pricing_tier="on_demand",
            workload_profile=os.environ.get("CW_WORKLOAD") or None,
        )
    metadata = {name: value for name, value in design.metadata.items() if name != "workload_profile"}
    spec = folder / "checked.yaml"
    checked = design.model_copy(update={"cost_estimate": quote, "metadata": metadata})
    spec.write_text(checked.to_yaml(), encoding="utf-8")
    rows, outcome = [], 0
    for name in selected:
        try:
            status, fails = head_check(folder, name, str(spec), frameworks, base, head, fail_on)
        except (ReviewError, subprocess.SubprocessError, OSError, KeyError, TypeError) as exc:
            log(f"The {name} check did not complete. {exc}", "error")
            status, fails, outcome = "unavailable", False, 2
        rows.append({"name": name, "status": status})
        outcome = max(outcome, int(fails))
    return rows, outcome


def assess(folder):
    require(set(words("CW_CHECKS")) <= CHECKS, f"Use these checks: {', '.join(sorted(CHECKS))}.")
    require(os.environ.get("CW_FAIL_ON", "") in ("", "error", "warning", "none"), "Use error, warning or none.")
    pull_request = os.environ.get("CW_EVENT") in ("pull_request", "pull_request_target")
    old_spec = "" if pull_request else os.environ.get("CW_OLD_SPEC", "")
    if pull_request:
        base, head = commit(os.environ["CW_BASE_SHA"]), commit(os.environ["CW_HEAD_SHA"])
        start = branch_start(base, head)
        if os.environ.get("CW_BASE_REF"):
            log("A pull request run uses the base of the pull request. It does not read base-ref.", "warning")
    else:
        head = commit("HEAD")
        base_ref = os.environ.get("CW_BASE_REF")
        start = base = None if old_spec else commit(base_ref) if base_ref else parent(head)
    renames, paths = changed_paths(start, head) if start else ({}, set())

    path = relative(os.environ.get("CW_SPEC", ""))
    if pull_request and os.environ.get("CW_DISCOVER_SPEC") == "true":
        path = discover(start, head, path, renames, paths)
    path = renames.get(path, path)
    # A run without a pull request can review a design that an earlier step generated.
    proposed = blob(head, path) if pull_request else workspace_file(path)
    previous = workspace_file(old_spec) if old_spec else base_design(start, path, renames)
    require(not old_spec or previous is not None, f"The file {old_spec} is not in the workspace.")

    public = len(path) <= 160 and publisher.SPEC_PATH.fullmatch(path) and not {".", ".."} & set(path.split("/"))
    report = {
        "base_sha": base or "unavailable",
        "head_sha": head,
        "head_spec": path if public else None,
        "terraform_changes": sum(name.lower().endswith(TERRAFORM) for name in paths),
        "review": None,
    }
    if start != base:
        report["start_sha"] = start
    outcome = 0
    if proposed is None:
        if previous is not None:
            report["design_removed"] = True
            log(f"The head commit does not contain {path}.")
        else:
            source = "A pull request run reads the committed file." if pull_request else "Set the path to your design."
            require(report["terraform_changes"], f"{path} is not in the head or the base. {source}")
        if words("CW_REQUIRE"):
            log("The required checks have no design to read.", "error")
            outcome = 1
    else:
        design = load(folder, "head", path, proposed)
        head_sha = head if pull_request else None
        review = None
        if previous is not None:
            try:
                review = compare(load(folder, "base", path, previous), design, None if old_spec else start, head_sha)
            except Exception as exc:
                log(f"The two designs could not be compared. {type(exc).__name__}: {exc}", "error")
                report["base_unreadable"] = True
                outcome = 2
        if review is None:
            review = compare(None, design, None, head_sha)
        if review.cost.pricing_failed:
            for price in (review.cost.base, review.cost.head):
                if price and price.status == "failed":
                    log(f"Pricing failed. {price.reason}", "error")
            outcome = 2
        if review.decision in ("violated", "missing-evidence"):
            log(f"Policy result: {review.decision}.", "error")
            outcome = max(outcome, 1)
        rows, checked = head_checks(folder, design, review.cost.head, base, head)
        report["review"] = report_review(review)
        report["review"]["checks"] += rows
        outcome = max(outcome, checked)
    report["exit"] = outcome
    for name, key in (("GITHUB_RUN_ID", "source_run_id"), ("GITHUB_RUN_ATTEMPT", "source_run_attempt")):
        report[key] = int(os.environ.get(name) or 1)
    return report


def collect():
    with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as folder:
        report = assess(Path(folder))
    # The writer's renderer also refuses a field that the writer would refuse later.
    body = publisher.render(
        report,
        os.environ.get("GITHUB_REPOSITORY") or "local/local",
        report["source_run_id"],
        (report["base_sha"], report["head_sha"]),
    )
    results = Path(tempfile.mkdtemp(prefix="cloudwright-review-", dir=os.environ.get("RUNNER_TEMP")))
    comment, evidence = results / "comment.md", results / "review.json"
    comment.write_text(body, encoding="utf-8")
    evidence.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    append("GITHUB_STEP_SUMMARY", body)
    delta = report["review"]["cost"]["delta_monthly"] if report["review"] else None
    outputs = {
        "comment_body_path": comment,
        "report_path": evidence,
        "cost_delta_monthly": "" if delta is None else delta,
        "exit_code": report["exit"],
    }
    append("GITHUB_OUTPUT", "".join(f"{key}={value}\n" for key, value in outputs.items()))
    log("Cloudwright wrote the review report. See the job summary.")


def post():
    body = Path(os.environ["CW_COMMENT_PATH"]).read_text(encoding="utf-8")
    pair = (os.environ["CW_BASE_SHA"], os.environ["CW_HEAD_SHA"])
    try:
        delivered = publisher.deliver(os.environ["GITHUB_REPOSITORY"], int(os.environ["CW_PR"]), pair, body)
    except (publisher.PublishError, OSError, ValueError, subprocess.SubprocessError) as exc:
        message = "Cloudwright could not post the comment. The job summary and the artifact have the report."
        log(f"{message} {exc} A comment needs the permission pull-requests: write.", "warning")
        append("GITHUB_STEP_SUMMARY", f"\n{message}\n")
        return
    log("Posted the Cloudwright comment." if delivered else "The pull request changed. No comment was posted.")


if __name__ == "__main__":
    try:
        {"collect": collect, "post": post}[sys.argv[1]]()
    except Exception as error:
        log(f"{type(error).__name__}: {error}", "error")
        append("GITHUB_OUTPUT", "exit_code=2\n")
        append(
            "GITHUB_STEP_SUMMARY",
            "## Cloudwright architecture review\n\nThe action did not write a report. The job log gives the reason.\n",
        )
        sys.exit(2)
