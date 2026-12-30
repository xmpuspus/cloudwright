"""Write the review report of a pull request and post it, for both Cloudwright actions.

The files and text of a pull request are untrusted. Designs are read as Git objects, only fields that the comment
writer knows go into the report, and exception text goes only to the job log.
"""

from __future__ import annotations

import json
import os
import re
import stat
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
    """Keep design text out of workflow commands. GitHub reads ``::`` at the start and ``##[`` anywhere."""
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


def plan_input(variable, limit):
    value = os.environ.get(variable)
    if not value:
        return None
    workspace = Path(os.environ.get("GITHUB_WORKSPACE") or ".").resolve()
    roots = [workspace]
    if runner := os.environ.get("RUNNER_TEMP"):
        roots.append(Path(runner).resolve())
    path = workspace / value
    require(
        any(path.resolve().is_relative_to(root) for root in roots),
        "Saved plan inputs must stay inside the workspace or runner temporary directory.",
    )
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "A saved plan input must be a regular file.")
            content = stream.read(limit + 1)
    except OSError:
        raise ReviewError("A saved plan input could not be opened safely.") from None
    require(len(content) <= limit, "A saved plan input exceeds its size limit.")
    return content


def assess_plan(report, requirements):
    if not (
        report["terraform_changes"]
        or "preview" in requirements
        or os.environ.get("CW_TERRAFORM_PLAN")
        or os.environ.get("CW_TERRAFORM_PLAN_METADATA")
    ):
        return 0
    from cloudwright.change_review import review_plan_only
    from cloudwright.terraform_plan import MAX_METADATA_BYTES, MAX_PLAN_BYTES, review_saved_plan

    head = report["head_sha"]
    plan = review_saved_plan(
        plan_input("CW_TERRAFORM_PLAN", MAX_PLAN_BYTES),
        plan_input("CW_TERRAFORM_PLAN_METADATA", MAX_METADATA_BYTES),
        expected_revision=head,
    )
    options = ChangeReviewOptions(requirements=[name for name in requirements if name == "preview"])
    review = review_plan_only(plan, options, head_git_sha=head)
    report["terraform_plan"] = plan.model_dump(
        include={
            "status",
            "producer",
            "producer_version",
            "source_revision",
            "digest",
            "revision_status",
            "examined_resources",
            "unsupported_actions",
            "counts",
        }
    )
    report["terraform_plan"]["preview_status"] = review.checks[0].status
    if plan.status in ("invalid", "unsupported"):
        return 2
    return int(review.decision == "missing-evidence")


def calm_settings(folder, base, requirements):
    pattern, digest, mapping = (
        os.environ.get(key) or None for key in ("CW_CALM_PATTERN_PATH", "CW_CALM_SHA256", "CW_CALM_MAP_PATH")
    )
    require(
        bool(pattern) == bool(digest) and (not digest or re.fullmatch(r"[a-f0-9]{64}", digest)),
        "Supply the approved CALM pattern path and independently pinned SHA-256 together.",
    )
    store = any(os.environ.get(f"CLOUDWRIGHT_PATTERN_{key}") for key in ("DB", "PROJECT", "ACTOR", "NAME"))
    if store:
        require(not pattern, "Use either a project approval or a base-commit CALM pattern.")
        database = Path(os.environ.get("CLOUDWRIGHT_PATTERN_DB", ""))
        workspace = Path(os.environ.get("GITHUB_WORKSPACE") or ".").resolve()
        require(
            database.is_absolute() and not database.resolve().is_relative_to(workspace),
            "Keep the project approval database outside the pull request workspace.",
        )
    if not (store or pattern or mapping or os.environ.get("CW_CALM") == "true" or "calm-pattern" in requirements):
        return None, False
    from cloudwright.calm_review import CalmReviewInputs

    files = []
    for name, path in (("pattern", pattern), ("map", mapping)):
        target = None
        if path:
            content = blob(base, relative(path))
            if content is None:
                return None, True
            target = folder / f"calm-{name}.json"
            target.write_bytes(content)
        files.append(target)
    if store:
        require(hasattr(CalmReviewInputs, "from_local_options"), "Project approvals require Cloudwright 2.0 or later.")
        return CalmReviewInputs.from_local_options(None, None, files[1]), False
    return CalmReviewInputs.from_files(files[0], digest, files[1]), False


def calm_evidence(validation):
    rows = []
    for item in validation.pattern.diagnostics:
        names = (item.subject, *item.expected, *item.actual)
        if item.code == "relationship_endpoints_changed" and all(
            publisher.IDENTIFIER.fullmatch(name) for name in names
        ):
            rows.append({"relationship": item.subject, "expected": list(item.expected), "actual": list(item.actual)})
    return {
        "schema": validation.schema.state,
        "pattern": validation.pattern.state,
        "schema_digest": validation.schema_digest,
        "pattern_digest": validation.pattern_digest,
        "validator_version": validation.validator_version,
        "diagnostics": rows[:8],
    }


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


def compare(base, head, base_sha, head_sha, requirements, calm_inputs):
    options = ChangeReviewOptions(
        compliance=words("CW_COMPLIANCE") or None,
        requirements=requirements,
        workload_profile=os.environ.get("CW_WORKLOAD") or None,
    )
    validate_review_pricing(base, head, saved=False)
    evidence = {"calm_inputs": calm_inputs} if calm_inputs is not None else {}
    return review_change(
        base, head, options, base_git_sha=base_sha if base else None, head_git_sha=head_sha, **evidence
    )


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
        "checks": [
            {"name": check.name, "status": check.status}
            for check in review.checks
            if check.name not in ("preview", "pattern")
        ],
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
    # Give budget rules the calculated price and pricing settings for this review.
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
    requirements = words("CW_REQUIRE")
    supported = {"no-introduced-blockers", "preview", "calm-pattern"}
    require(set(requirements) <= supported, "Use a supported requirement.")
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
    outcome = assess_plan(report, requirements)
    architecture_requirements = [name for name in requirements if name != "preview"]
    calm_inputs, missing_calm = calm_settings(folder, base, architecture_requirements)
    if missing_calm or (proposed is None and (calm_inputs is not None or "calm-pattern" in requirements)):
        report["calm"] = {"schema": "skipped", "pattern": "unavailable", "diagnostics": []}
        if "calm-pattern" in architecture_requirements:
            outcome = max(outcome, 1)
            architecture_requirements.remove("calm-pattern")
    terraform_only = (
        report["terraform_changes"]
        and previous == proposed
        and path not in paths
        and not architecture_requirements
        and calm_inputs is None
    )
    if proposed is None:
        if previous is not None:
            report["design_removed"] = True
            log(f"The head commit does not contain {path}.")
        else:
            source = "A pull request run reads the committed file." if pull_request else "Set the path to your design."
            has_plan = "terraform_plan" in report and report["terraform_plan"]["status"] != "missing"
            require(report["terraform_changes"] or has_plan, f"{path} is not in the head or the base. {source}")
        if architecture_requirements:
            log("The required checks have no design to read.", "error")
            outcome = max(outcome, 1)
    elif not terraform_only:
        design = load(folder, "head", path, proposed)
        head_sha = head if pull_request else None
        review = None
        if previous is not None:
            try:
                review = compare(
                    load(folder, "base", path, previous),
                    design,
                    None if old_spec else start,
                    head_sha,
                    architecture_requirements,
                    calm_inputs,
                )
            except Exception as exc:
                log(f"The two designs could not be compared. {type(exc).__name__}: {exc}", "error")
                report["base_unreadable"] = True
                outcome = 2
        if review is None:
            review = compare(None, design, None, head_sha, architecture_requirements, calm_inputs)
        if validation := getattr(review, "calm", None):
            report["calm"] = calm_evidence(validation)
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
        if missing_calm and "calm-pattern" in requirements and review.decision != "violated":
            report["review"]["decision"] = "missing-evidence"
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
