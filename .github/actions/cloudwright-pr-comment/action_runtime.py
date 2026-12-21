"""Run the same paired review and comment delivery for both composite actions."""

from __future__ import annotations

import json
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath

import yaml
from public_report import (
    DEFAULT_MARKER,
    MARKER_RE,
    object_or_empty,
    project_calm,
    project_expense,
    project_plan,
    project_review,
    public_path,
    render,
    safe_id,
)

SHA = re.compile(r"[0-9a-f]{40}")
REPOSITORY = re.compile(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+")
KNOWN_CHECKS = {"validate", "cost", "score", "analyze", "lint", "diff", "policy"}
POLICY_REQUIREMENTS = {"no-introduced-blockers", "preview", "calm-pattern"}
LIMIT = 2_000_000
DEFAULT_ARCHITECTURES = ("cloudwright.yaml", "cloudwright.yml", "cloudwright.json")


class ReviewError(ValueError):
    """A diagnostic safe to put in the job summary."""


def _run(args, *, stdin=None, timeout=90):
    deadline = time.monotonic() + timeout
    # A file supplies the small request body without blocking either output pipe.
    with tempfile.TemporaryFile() as request:
        if stdin is not None:
            request.write(stdin)
            request.seek(0)
        try:
            child = subprocess.Popen(
                args,
                stdin=request if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError:
            raise ReviewError(f"{args[0]} could not start.") from None
        with child, selectors.DefaultSelector() as streams:
            try:
                for pipe in (child.stdout, child.stderr):
                    streams.register(pipe, selectors.EVENT_READ, bytearray())
                stdout, stderr = (streams.get_key(pipe).data for pipe in (child.stdout, child.stderr))
                remaining = LIMIT
                while streams.get_map():
                    ready = streams.select(max(0, deadline - time.monotonic()))
                    if not ready or time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(args, timeout)
                    for key, _ in ready:
                        chunk = os.read(key.fd, min(65536, remaining + 1))
                        if not chunk:
                            streams.unregister(key.fd)
                            continue
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise ReviewError(f"{args[0]} exceeded the 2 MB output limit.")
                        key.data.extend(chunk)
                code = child.wait(timeout=max(0, deadline - time.monotonic()))
                return subprocess.CompletedProcess(args, code, bytes(stdout), bytes(stderr))
            except subprocess.TimeoutExpired:
                raise ReviewError(f"{args[0]} timed out.") from None
            except OSError:
                raise ReviewError(f"{args[0]} output could not be read.") from None
            finally:
                if child.returncode is None:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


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


def _changed_paths(base, head, *, pr):
    options = ("--merge-base",) if pr else ()
    result = _git("diff", "--name-status", "-z", "--find-renames", *options, base, head, "--")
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


def _read_local_input(path, *, missing_ok=False, limit=LIMIT):
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        if missing_ok:
            return None
        raise ReviewError("The local review input is missing.") from None
    except OSError:
        raise ReviewError("The local review input could not be opened safely.") from None
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ReviewError("The local review input must be a regular file.")
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ReviewError("A local review input exceeded its size limit.")
    return content


def _materialize_spec(scratch, label, source_path, content):
    if content is None:
        return None
    suffix = ".json" if Path(source_path).suffix.lower() == ".json" else ".yaml"
    output = scratch / (label + suffix)
    output.write_bytes(content)
    return output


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


def _evaluate_policy(report, head, policy, workload, fail_on):
    try:
        from cloudwright.cost import CostEngine
        from cloudwright.design_constraints import design_options
        from cloudwright.policy import PolicyEngine
        from cloudwright.spec import ArchSpec

        engine = PolicyEngine()
        rules = engine.load_rules(policy)
        spec = ArchSpec.from_file(head)
        pricing = design_options(spec, workload_profile=workload or None)
        if workload and pricing.workload_profile is None:
            raise ValueError("Unsupported workload profile.")
        current = CostEngine().price(
            spec, pricing_tier=pricing.pricing_tier, workload_profile=pricing.workload_profile, require_known=True
        )
        estimate = current.cost_estimate
        if estimate is None:
            raise ValueError("No current estimate is available.")
        evaluation = engine.evaluate(current, rules, cost_estimate=estimate)
    except Exception:
        raise ReviewError("Custom policy could not evaluate the head specification and its current pricing.") from None
    report["policy"]["evaluated"] = True
    report["diagnostics"].append(
        f"Baseline custom policy on current head pricing returned {evaluation.deny_count} denied and "
        f"{evaluation.warn_count} warning rules."
    )
    if (estimate.unpriced_components or estimate.omitted_transfer_connections) and any(
        rule.check == "budget_monthly" for rule in rules
    ):
        report["diagnostics"].append("Custom budget checks have incomplete pricing evidence.")
    return int(
        (evaluation.deny_count > 0 and fail_on != "none") or (evaluation.warn_count > 0 and fail_on == "warning")
    )


def _compliance_key(name):
    normalized = re.sub(r"[^a-z0-9]", "", name.lower()) if isinstance(name, str) else ""
    return "fedramp" if normalized == "fedrampmoderate" else normalized


def _validate_head(report, head, frameworks, fail_on):
    if not frameworks:
        report["diagnostics"].append("Single-spec validation was skipped because no compliance framework was selected.")
        return 0
    data, _ = _invoke("validate", head, "--compliance", ",".join(frameworks))
    results = data.get("results")
    if not isinstance(results, list) or any(type(object_or_empty(item).get("passed")) is not bool for item in results):
        raise ReviewError("validate did not provide usable results in data.results.")
    assessed = {_compliance_key(item.get("framework")) for item in results}
    missing = {_compliance_key(name) for name in frameworks} - assessed
    failed = sum(not item["passed"] for item in results)
    failed_controls = []
    for result in results:
        controls = result.get("checks", [])
        if not isinstance(controls, list) or any(
            type(object_or_empty(control).get("passed")) is not bool for control in controls
        ):
            raise ReviewError("validate did not provide usable control results.")
        failed_controls.extend(control for control in controls if not control["passed"])
    blocking = sum(control.get("severity") in ("critical", "high") for control in failed_controls)
    if results:
        report["diagnostics"].append(f"Head-only validation: {failed} of {len(results)} frameworks failed.")
    if failed_controls:
        report["diagnostics"].append(
            f"Head-only validation controls: {len(failed_controls)} failed, including {blocking} high or critical."
        )
    if missing:
        report["diagnostics"].append(
            f"Head-only validation evidence unavailable for {len(missing)} selected frameworks."
        )
    if fail_on == "none":
        return 0
    return int(bool(missing or failed or blocking or (fail_on == "warning" and failed_controls)))


def _supplemental(report, checks, files, frameworks, workload, fail_on):
    """Run legacy single-spec checks that supplement or replace a paired review."""
    head, policy = files
    if not head:
        if checks and fail_on != "none":
            report["diagnostics"].append("Selected architecture checks require the head specification.")
            return 1
        return 0
    diagnostics, worst = report["diagnostics"], 0
    if "validate" in checks:
        worst = _validate_head(report, head, frameworks, fail_on)
    if "cost" in checks and not report["review"]:
        args = ["--workload-profile", workload] if workload else []
        data, _ = _invoke("cost", head, *args)
        estimate = object_or_empty(data.get("estimate"))
        coverage = project_expense(estimate)
        currency = estimate.get("currency")
        unit = f"{currency} " if isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency) else ""
        total = coverage["monthly_total"]
        subtotal = coverage["priced_subtotal"]
        incomplete = (
            estimate.get("total_complete") is False or coverage["unpriced_count"] or coverage["omitted_transfers"]
        )
        if incomplete or total is None:
            diagnostics.append("Head-only monthly estimate unavailable.")
            if incomplete:
                if subtotal is not None:
                    diagnostics.append(f"Head-only priced subtotal: {unit}{subtotal:,.2f}.")
                diagnostics.append(
                    f"Unpriced components: {coverage['unpriced_count']}. "
                    f"Omitted transfer estimates: {coverage['omitted_transfers']}."
                )
        else:
            diagnostics.append(f"Head-only monthly estimate: {unit}{total:,.2f}.")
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
            worst = max(worst, _evaluate_policy(report, head, policy, workload, fail_on))
    return worst


def _terraform_path(path):
    return path.lower().endswith((".tf", ".tf.json", ".tfvars", ".tfvars.json", ".tfstate", ".tfstate.backup"))


def _candidate_architecture(path, *, include_project_folder=True):
    location = PurePosixPath(path)
    if (
        location.suffix.lower() not in (".yaml", ".yml", ".json")
        or path.startswith(".github/")
        or _terraform_path(path)
    ):
        return False
    return (
        location.name.lower() in DEFAULT_ARCHITECTURES
        or (include_project_folder and path.startswith(".cloudwright/"))
        or path.startswith("examples/change-review/")
        or bool(re.search(r"(?:^|[-_.])(?:arch|architecture|spec|archspec)(?:$|[-_.])", location.stem.lower()))
    )


def _discovery_shape(content, path):
    if content is None:
        return "absent"
    try:
        data = json.loads(content) if PurePosixPath(path).suffix.lower() == ".json" else yaml.safe_load(content)
    except (ValueError, yaml.YAMLError, RecursionError):
        return "invalid"
    if isinstance(data, dict) and (
        isinstance(data.get("components"), list)
        or (
            "name" in data
            and (
                len(data) == 1
                or any(name in data for name in ("components", "connections", "constraints", "provider", "region"))
            )
        )
    ):
        return "architecture"
    return "other"


def _base_spec_blob(base, head_path, original_path):
    """Use the current base path when both branches renamed the same file."""
    content = _blob(base, head_path)
    if content is not None or head_path == original_path:
        return head_path, content
    return original_path, _blob(base, original_path)


def _discover_path(report, base, head, path, renames, paths):
    candidates = sorted(
        {
            renames.get(item, item)
            for item in paths
            if _candidate_architecture(item) and not _terraform_path(renames.get(item, item))
        }
    )
    if len(candidates) > 100:
        raise ReviewError("Architecture discovery found more than 100 possible paths. Configure the architecture path.")
    originals = {new: old for old, new in renames.items()}
    current, historical, invalid = [], [], []
    for candidate in candidates:
        original = originals.get(candidate, candidate)
        head_shape = _discovery_shape(_blob(head, candidate), candidate)
        if head_shape == "architecture":
            current.append(candidate)
            continue
        base_path, base_blob = _base_spec_blob(base, candidate, original)
        if _discovery_shape(base_blob, base_path) == "architecture":
            historical.append(candidate)
        elif head_shape == "invalid" and _candidate_architecture(candidate, include_project_folder=False):
            invalid.append(candidate)
    if current or historical:
        report["diagnostics"].append(f"Selected one of {len(current) + len(historical)} changed architecture paths.")
        return (current or historical)[0]
    if len(invalid) == 1:
        # Let the CLI give its normal input error for a lone malformed candidate.
        return invalid[0]
    report["diagnostics"].append("Used the configured architecture path because no changed path matched discovery.")
    return path


def _inputs(report, scratch, opts, *, needs_baseline):
    pr = opts.get("CW_EVENT") == "pull_request"
    base_input, head_input = opts.get("CW_BASE_SHA", ""), opts.get("CW_HEAD_SHA", "")
    if pr and (not SHA.fullmatch(base_input) or not SHA.fullmatch(head_input)):
        raise ReviewError("The PR event did not supply full base and head commit identities.")
    head = _commit(head_input or "HEAD")
    manual_baseline = opts.get("CW_OLD_SPEC") if not pr else None
    base_ref = base_input or opts.get("CW_BASE_REF")
    if base_ref:
        base = _commit(base_ref)
    elif manual_baseline and not opts.get("CW_POLICY_FILE"):
        base = None
    else:
        parent = _git("rev-parse", "--verify", f"{head}^1")
        if parent.returncode == 0:
            base = _commit(f"{head}^1")
        else:
            current = _git("cat-file", "commit", head)
            headers = current.stdout.split(b"\n\n", 1)[0].splitlines()
            if current.returncode or (needs_baseline and any(header.startswith(b"parent ") for header in headers)):
                raise ReviewError(
                    "The baseline revision is unavailable. Check out the repository with its base history."
                )
            base = None
    report.update(base_sha=None if manual_baseline else base, head_sha=head)
    renames, paths = _changed_paths(base, head, pr=pr) if base and not manual_baseline else ({}, set())
    report["terraform_changes"] = sum(map(_terraform_path, paths))

    path = _path(opts.get("CW_SPEC", ""))
    if pr and opts.get("CW_DISCOVER_SPEC") == "true":
        path = _discover_path(report, base, head, path, renames, paths)
    new_path = renames.get(path, path)
    original_path = next((old for old, new in renames.items() if new == new_path), new_path)
    report["head_spec"] = public_path(new_path)
    report["head_from_workspace"] = not pr
    if pr:
        head_blob = _blob(head, new_path)
    else:
        workspace = Path(opts.get("GITHUB_WORKSPACE") or Path.cwd()).resolve()
        current = workspace / new_path
        if not current.resolve().is_relative_to(workspace):
            raise ReviewError("The generated architecture input must stay inside the workspace.")
        head_blob = _read_local_input(current, missing_ok=True)
    if manual_baseline:
        old_path = manual_baseline
        base_blob = _read_local_input(Path(old_path))
        report["manual_baseline"] = True
    elif base:
        old_path, base_blob = _base_spec_blob(base, new_path, original_path)
    else:
        old_path, base_blob = original_path, None
    report["architecture_changed"] = old_path != new_path or base_blob != head_blob
    before = _materialize_spec(scratch, "before", old_path, base_blob)
    after = _materialize_spec(scratch, "after", new_path, head_blob)
    if old_path != new_path and not report.get("manual_baseline"):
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
    return before, after, scratch / "policy.yaml"


def _plan_flags(scratch, opts):
    if not (opts.get("CW_TERRAFORM_PLAN") or opts.get("CW_TERRAFORM_PLAN_METADATA")):
        return []
    from cloudwright.terraform_plan import MAX_METADATA_BYTES, MAX_PLAN_BYTES

    workspace = Path(opts.get("GITHUB_WORKSPACE") or Path.cwd()).resolve()
    roots = [workspace]
    if opts.get("RUNNER_TEMP"):
        roots.append(Path(opts["RUNNER_TEMP"]).resolve())
    flags = []
    for flag, key, limit in (
        ("--terraform-plan", "CW_TERRAFORM_PLAN", MAX_PLAN_BYTES),
        ("--terraform-plan-metadata", "CW_TERRAFORM_PLAN_METADATA", MAX_METADATA_BYTES),
    ):
        if opts.get(key):
            supplied = workspace / opts[key]
            if not any(supplied.resolve().is_relative_to(root) for root in roots):
                raise ReviewError("Saved plan inputs must stay inside the workspace or runner temporary directory.")
            private_path = scratch / (key.lower() + ".json")
            private_path.write_bytes(_read_local_input(supplied, limit=limit))
            flags.extend((flag, str(private_path)))
    return flags


def _calm_flags(report, scratch, opts):
    pattern = opts.get("CW_CALM_PATTERN_PATH", "")
    digest = opts.get("CW_CALM_SHA256", "")
    mapping = opts.get("CW_CALM_MAP_PATH", "")
    enabled = bool(pattern or digest or mapping or opts.get("CW_CALM") == "true")
    if bool(pattern) != bool(digest) or (digest and not re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise ReviewError("Supply the approved CALM pattern path and independently pinned SHA-256 together.")
    if not enabled:
        return []
    flags = ["--calm"]
    for flag, supplied in (("--calm-pattern", pattern), ("--calm-map", mapping)):
        if supplied:
            path = _path(supplied)
            source = report.get("base_sha")
            content = _blob(source, path) if source else None
            if content is None:
                report["diagnostics"].append("Approved CALM inputs were unavailable at the baseline.")
                # An explicitly selected missing pattern must never use fallback host inputs.
                return None
            private_path = scratch / (flag[2:] + ".json")
            private_path.write_bytes(content)
            flags.extend((flag, str(private_path)))
    if digest:
        flags.extend(("--calm-sha256", digest))
    return flags


def _plan_assessment(report, flags):
    data, decision = _invoke("check", "--terraform-only", "--head-sha", report["head_sha"], *flags, allowed=(0, 1, 2))
    review = object_or_empty(data.get("review"))
    if review.get("head_sha") != report["head_sha"]:
        raise ReviewError("The Terraform review did not attest to the requested head revision.")
    try:
        report["terraform_plan"] = project_plan(review)
    except ValueError as exc:
        raise ReviewError(str(exc)) from None
    if report["terraform_plan"] is None:
        raise ReviewError("The Terraform plan review did not return coverage.")
    return decision


def _assess_pair(report, base, head, frameworks, requirements, workload, plan_flags, calm_flags):
    flags = [arg for framework in frameworks for arg in ("--compliance", framework)]
    separate_plan = report["head_from_workspace"] and bool(plan_flags)
    if separate_plan:
        # The workspace ArchSpec may have been generated after checkout.
        plan_policy = ["--require", "preview"] if "preview" in requirements else []
        plan_decision = _plan_assessment(report, [*plan_flags, *plan_policy])
        flags.extend(arg for name in requirements if name != "preview" for arg in ("--require", name))
    else:
        plan_decision = 0
        flags.extend(arg for name in requirements for arg in ("--require", name))
        flags.extend(plan_flags)
    flags.extend(calm_flags)
    if not report["head_from_workspace"]:
        flags.extend(("--head-sha", report["head_sha"]))
    if report["base_sha"] and not report.get("manual_baseline"):
        flags.extend(("--base-sha", report["base_sha"]))
    if workload:
        flags.extend(("--workload-profile", workload))
    data, decision = _invoke("check", base, head, *flags, allowed=(0, 1, 2))
    review = object_or_empty(data.get("review"))
    for revision in ("head", "base"):
        sha = report[f"{revision}_sha"]
        if revision == "base" and report.get("manual_baseline"):
            sha = None
        if revision == "head" and report["head_from_workspace"]:
            sha = None
        if object_or_empty(review.get(revision)).get("git_sha") != sha:
            raise ReviewError(f"The candidate review did not attest to the requested {revision} revision.")
    try:
        paired = project_review(review)
        plan = report.get("terraform_plan") if separate_plan else project_plan(review)
        calm = project_calm(review)
    except ValueError as exc:
        raise ReviewError(str(exc)) from None
    report.update(review=paired, terraform_plan=plan, calm=calm, scope="paired architecture spec review")
    return max(decision, plan_decision)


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
        needs_baseline = bool(requirements or "diff" in checks or opts.get("CW_POLICY_FILE"))
        base, head, policy_file = _inputs(report, scratch, opts, needs_baseline=needs_baseline)
        plan_flags = _plan_flags(scratch, opts)
        calm_flags = _calm_flags(report, scratch, opts)
        missing_policy = calm_flags is None
        selected_requirements = [name for name in requirements if not (missing_policy and name == "calm-pattern")]
        required_flags = [arg for name in selected_requirements for arg in ("--require", name)]
        terraform_only = bool(report["terraform_changes"]) and not report["architecture_changed"]
        decision = 0
        if (terraform_only and not (base and head and (calm_flags or "calm-pattern" in requirements))) or (
            (not base or not head) and plan_flags
        ):
            report["scope"] = "Terraform plan review"
            report["head_spec"] = None
            decision = _plan_assessment(report, [*plan_flags, *required_flags])
        elif not base or not head:
            report["scope"] = "single head architecture" if head else "architecture spec unavailable at head"
            if base is None and head is None:
                report["diagnostics"].append("The architecture spec is absent from both comparison revisions.")
            else:
                absent = "baseline" if not base else "head"
                report["diagnostics"].append(
                    f"The {absent} architecture spec is absent. Paired results are unavailable."
                )
            if head and (opts.get("CW_EVENT") == "pull_request" or "CW_CHECKS" not in opts):
                checks = [*checks, *(check for check in ("cost", "validate") if check not in checks)]
            checks_read_head = any(name in checks for name in ("cost", "score", "analyze", "lint")) or (
                "validate" in checks and bool(frameworks)
            )
            if head and not checks_read_head:
                _invoke("lint", head, allowed=(0, 1))
                report["diagnostics"].append("The head architecture spec is readable.")
            if requirements:
                report["diagnostics"].append("Required paired evidence is missing.")
                decision = 1
        else:
            try:
                decision = _assess_pair(
                    report, base, head, frameworks, selected_requirements, workload, plan_flags, calm_flags or []
                )
            except ReviewError as exc:
                report["diagnostics"].append(str(exc))
                decision = 2
                if any(check != "diff" for check in checks):
                    report["scope"] = "single head architecture"
        if missing_policy:
            report["calm"] = {"schema": "skipped", "pattern": "unavailable", "diagnostics": []}
            if "calm-pattern" in requirements:
                decision = max(decision, 1)
                if report["review"] is not None and report["review"]["decision"] != "violated":
                    report["review"]["decision"] = "missing-evidence"
        if report["terraform_changes"] and not report.get("terraform_plan"):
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
    except (OSError, ValueError) as exc:
        report["diagnostics"].append(
            str(exc) if isinstance(exc, ReviewError) else "Local review evidence could not be processed."
        )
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
    for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
        value = os.environ.get(key, "")
        if re.fullmatch(r"[1-9][0-9]{0,17}", value):
            report[key.replace("GITHUB_", "source_").lower()] = int(value)
    comment, evidence = results / "comment.md", results / "review.json"
    body = render(report, marker)
    comment.write_text(body, encoding="utf-8")
    evidence.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    can_comment = os.environ.get("CW_CAN_COMMENT") == "true"
    comment_mode = "enabled" if can_comment else "disabled for this run"
    _append(os.environ.get("GITHUB_STEP_SUMMARY"), body + f"PR comment delivery: {comment_mode}.\n")
    delta = report["cost_delta_monthly"]
    cost = (report["review"] or {}).get("cost", {})
    outputs = {
        "artifact_id": results.name,
        "can_comment": str(can_comment).lower(),
        "comment_body_path": comment,
        "report_path": evidence,
        "cost_delta_monthly": "" if delta is None else delta,
        "cost_delta_basis": cost.get("delta_basis") or "",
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


def _contains_pair(body, base, head):
    return isinstance(body, str) and f"- Base commit `{base}`\n" in body and f"- Head commit `{head}`\n" in body


def _find_comment(endpoint, marker, author, *, pair=None):
    # Filter each bounded page before returning its bodies to the local process.
    prefix = json.dumps(marker + "\n")
    match = f'(.user.login == {json.dumps(author)}) and ((.body // "") | startswith({prefix}))'
    if pair is not None:
        for label, revision in zip(("Base", "Head"), pair, strict=True):
            header = json.dumps(f"- {label} commit `{revision}`\n")
            match += f' and ((.body // "") | contains({header}))'
    query = "{count: length, ids: [.[] | select(" + match + ") | .id]}"
    for page in range(1, 101):
        response = _gh_result(_gh(f"{endpoint}?per_page=50&page={page}&sort=created&direction=asc", "--jq", query))
        result = object_or_empty(response)
        ids, count = result.get("ids"), result.get("count")
        if not isinstance(ids, list) or type(count) is not int or not 0 <= count <= 50:
            raise ReviewError("GitHub returned an invalid comments page.")
        if ids:
            if any(type(value) is not int or value <= 0 for value in ids):
                raise ReviewError("GitHub returned an invalid comment ID.")
            return min(ids)
        if count < 50:
            return None
    raise ReviewError("The bounded comment search did not finish. No new comment was created.")


def _live_pair(repo, number):
    latest = object_or_empty(
        _gh_result(_gh(f"repos/{repo}/pulls/{number}", "--jq", "{base: .base.sha, head: .head.sha}"))
    )
    base, head = latest.get("base"), latest.get("head")
    if any(not isinstance(sha, str) or not SHA.fullmatch(sha) for sha in (base, head)):
        raise ReviewError("GitHub did not provide the current PR revisions.")
    return base, head


def _comment_matches(repo, comment_id, author, body):
    endpoint = f"repos/{repo}/issues/comments/{comment_id}"
    response = _gh(endpoint, "--jq", "{id, user: {login: .user.login}, body}")
    if response.returncode and b"HTTP 404" in response.stderr:
        return False
    current = object_or_empty(_gh_result(response))
    if current.get("id") != comment_id or object_or_empty(current.get("user")).get("login") != author:
        raise ReviewError("GitHub did not confirm ownership of the comment.")
    return current.get("body") == body


def _discard_owned_create(repo, comment_id, author, body):
    """Remove our own create only while it still contains the response we wrote."""
    if _comment_matches(repo, comment_id, author, body):
        removed = _gh(f"repos/{repo}/issues/comments/{comment_id}", "--method", "DELETE")
        if removed.returncode and b"HTTP 404" not in removed.stderr:
            _gh_result(removed)


def post():
    repo, number = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("CW_PR", "")
    head = os.environ.get("CW_HEAD_SHA", "")
    base = os.environ.get("CW_BASE_SHA", "")
    marker = os.environ.get("CW_MARKER", DEFAULT_MARKER)
    author = os.environ.get("CW_COMMENT_AUTHOR", "github-actions[bot]")
    if (
        not REPOSITORY.fullmatch(repo)
        or not re.fullmatch(r"[1-9][0-9]{0,9}", number)
        or not SHA.fullmatch(head)
        or not SHA.fullmatch(base)
    ):
        raise ReviewError("Comment delivery requires a repository, PR number, and base and head identities.")
    body = Path(os.environ["CW_COMMENT_PATH"]).read_text(encoding="utf-8")
    if not MARKER_RE.fullmatch(marker) or not body.startswith(marker + "\n") or len(body) > 60000:
        raise ReviewError("The redacted comment was missing its marker or exceeded its size limit.")
    if not _contains_pair(body, base, head):
        raise ReviewError("The redacted comment describes a different pair of revisions.")
    comments = f"repos/{repo}/issues/{number}/comments"
    # A stale duplicate can have an older ID than the current report.
    existing = _find_comment(comments, marker, author, pair=(base, head))
    if existing is None:
        existing = _find_comment(comments, marker, author)
    live = _live_pair(repo, number)
    if live != (base, head):
        label = "base" if live[0] != base else "head"
        message = f"The PR {label} advanced. The summary and redacted artifact record the earlier comparison."
        print(message)
        _append(os.environ.get("GITHUB_STEP_SUMMARY"), f"\n{message}\n")
        return
    endpoint, method = (f"repos/{repo}/issues/comments/{existing}", "PATCH") if existing else (comments, "POST")
    response = _gh(endpoint, "--method", method, "--input", "-", stdin=json.dumps({"body": body}).encode())
    if response.returncode and b"Resource not accessible by integration" in response.stderr:
        message = "The token is read-only. See the job summary and redacted review artifact."
        print(f"::warning::{message}")
        _append(os.environ.get("GITHUB_STEP_SUMMARY"), f"\n{message}\n")
        return
    comment = object_or_empty(_gh_result(response))
    comment_id = comment.get("id")
    if (
        type(comment_id) is not int
        or comment_id <= 0
        or (existing is not None and existing != comment_id)
        or comment.get("body") != body
        or object_or_empty(comment.get("user")).get("login") != author
    ):
        raise ReviewError("GitHub did not acknowledge the expected comment, author and body.")
    try:
        still_current = _live_pair(repo, number) == (base, head)
        message = "The PR base or head advanced during delivery. A current comment could not be verified."
    except ReviewError:
        still_current = False
        message = "GitHub did not confirm the current PR revisions after delivery."
    if not still_current:
        _append(os.environ.get("GITHUB_STEP_SUMMARY"), f"\n{message}\n")
        if _comment_matches(repo, comment_id, author, body):
            pending = f"{marker}\n## Cloudwright architecture review\n\nA new review is pending.\n"
            _gh_result(
                _gh(
                    f"repos/{repo}/issues/comments/{comment_id}",
                    "--method",
                    "PATCH",
                    "--input",
                    "-",
                    stdin=json.dumps({"body": pending}).encode(),
                )
            )
        raise ReviewError(message)
    action = "Updated" if existing else "Created"
    if not existing:
        canonical = _find_comment(comments, marker, author, pair=(base, head))
        if canonical is not None and canonical < comment_id:
            _discard_owned_create(repo, comment_id, author, body)
            action, comment_id = "Kept", canonical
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
