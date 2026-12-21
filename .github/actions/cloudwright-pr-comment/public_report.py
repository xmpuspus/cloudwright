"""Project a paired review onto the small set of fields shared in GitHub."""

from __future__ import annotations

import math
import re
from collections import Counter

DEFAULT_MARKER = "<!-- cloudwright-pr-comment -->"
MARKER_RE = re.compile(r"<!-- [a-zA-Z0-9_][a-zA-Z0-9_.-]{0,80} -->")
SAFE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,100}")
SAFE_PATH = re.compile(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*")
SAFE_RULE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9 :_./-]{0,105}")
SAFE_HASH = re.compile(r"[a-f0-9]{64}")
SAFE_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
VISIBLE_FIELDS = {
    ("config", "count"),
    ("config", "multi_az"),
    ("config", "backup"),
    ("config", "encryption"),
    ("tier",),
    ("port",),
}
FINDING_STATES = {"introduced", "existing", "resolved", "worsened", "improved", "unknown"}
OPERATION_STATES = {"added", "removed", "updated"}
SEVERITIES = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
CHECK_REASONS = {
    "No preview evidence was supplied.": "missing_evidence",
    "No pattern evidence was supplied.": "missing_evidence",
    "Comparable priced totals are unavailable.": "pricing_unavailable",
}
PLAN_STATES = {"complete", "partial", "missing", "stale", "invalid", "unsupported"}
CHECK_STATES = {"passed", "failed", "partial", "unavailable", "skipped"}
CALM_STATES = CHECK_STATES | {"error"}
PLAN_COUNT_FIELDS = ("create", "update", "delete", "replace", "read", "move")
PRODUCER_VERSION = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}(?:[-+][a-zA-Z0-9.+-]{1,40})?")
GIT_REVISION = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")


def object_or_empty(value):
    return value if isinstance(value, dict) else {}


def list_or_empty(value):
    return value if isinstance(value, list) else []


def safe_id(value):
    return value if isinstance(value, str) and SAFE_ID.fullmatch(value) else None


def public_path(value: str) -> str | None:
    if len(value) <= 160 and SAFE_PATH.fullmatch(value) and not {".", ".."}.intersection(value.split("/")):
        return value
    return None


def money(value):
    if type(value) is int and abs(value) <= 10**20:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return None


def _hash(value):
    return value if isinstance(value, str) and SAFE_HASH.fullmatch(value) else None


def project_expense(cost):
    estimate = object_or_empty(cost)
    rows = list_or_empty(estimate.get("breakdown"))
    priced = sum(
        money(row.get("monthly")) is not None and row.get("price_source") not in ("unpriced", "unknown")
        for row in map(object_or_empty, rows)
    )
    unpriced = list_or_empty(estimate.get("unpriced_components"))
    omitted_transfers = list_or_empty(estimate.get("omitted_transfer_connections"))
    return {
        "status": safe_id(estimate.get("status")),
        "monthly_total": money(estimate.get("monthly_total")),
        "priced_subtotal": money(estimate.get("priced_subtotal")),
        "priced_rows": priced if isinstance(estimate.get("breakdown"), list) else None,
        "reported_rows": len(rows) + len(unpriced) if isinstance(estimate.get("breakdown"), list) else None,
        "unpriced_count": len(unpriced),
        "omitted_transfers": len(omitted_transfers),
        "omitted_transfer_scope_sha256": _hash(estimate.get("omitted_transfer_scope_sha256")),
        "confidence": safe_id(estimate.get("confidence", estimate.get("pricing_confidence"))),
    }


def _visible_scalar(value):
    if type(value) in (int, bool) and abs(value) <= 10**9:
        return value
    if type(value) is float and abs(value) <= 10**9 and value.is_integer():
        return int(value)
    return None


def _change(row):
    path = tuple(list_or_empty(row.get("path")))
    if path and path[0] == row.get("subject"):
        path = path[1:]
    scalar_field = all(isinstance(part, str) for part in path) and path in VISIBLE_FIELDS
    before, after = row.get("before"), row.get("after")
    scope = row.get("scope")
    operation = row.get("operation")
    return {
        "scope": scope if scope in ("component", "connection", "boundary", "spec") else "other",
        "subject": safe_id(row.get("subject")),
        "operation": operation if isinstance(operation, str) and operation in OPERATION_STATES else "change",
        "field": ".".join(path) if scalar_field else None,
        "before": _visible_scalar(before) if scalar_field else None,
        "after": _visible_scalar(after) if scalar_field else None,
    }


def _finding(row):
    finding = object_or_empty(row.get("after") or row.get("before"))
    code = finding.get("rule_id") or finding.get("code")
    severity = finding.get("severity")
    disposition = row.get("disposition")
    return {
        "disposition": disposition if isinstance(disposition, str) and disposition in FINDING_STATES else "other",
        "code": code if isinstance(code, str) and SAFE_RULE.fullmatch(code) else None,
        "severity": severity if isinstance(severity, str) and severity in SEVERITIES else None,
        "subject": safe_id(finding.get("component")),
    }


def _check(entry):
    reason = entry.get("reason")
    reason = CHECK_REASONS.get(reason, reason) if isinstance(reason, str) else None
    return {
        "name": safe_id(entry.get("name")),
        "status": safe_id(entry.get("status")),
        "reason": reason
        if reason
        in (
            "missing_evidence",
            "invalid_output",
            "not_requested",
            "unavailable",
            "unsupported",
            "not_run",
            "no_preview",
            "missing_preview",
            "pricing_unavailable",
        )
        else None,
    }


def project_plan(review):
    plan = object_or_empty(review.get("terraform_plan"))
    if not plan:
        return None
    status = plan.get("status")
    preview = next(
        (
            row.get("status")
            for row in map(object_or_empty, list_or_empty(review.get("checks")))
            if row.get("name") == "preview"
        ),
        None,
    )
    if status not in PLAN_STATES or preview not in CHECK_STATES:
        raise ValueError("Invalid Terraform plan coverage result.")
    counts = plan.get("counts")
    sizing = {field: plan.get(field) for field in ("examined_resources", "unsupported_actions")}
    if any(type(number) is not int or not 0 <= number <= 10**6 for number in sizing.values()):
        raise ValueError("Invalid Terraform coverage counts.")
    if counts is not None and (
        not isinstance(counts, dict)
        or any(type(counts.get(key)) is not int or not 0 <= counts[key] <= 10**6 for key in PLAN_COUNT_FIELDS)
    ):
        raise ValueError("Invalid Terraform plan action counts.")
    source = plan.get("source_revision")
    version = plan.get("producer_version")
    revision_status = plan.get("revision_status")
    return {
        "status": status,
        "preview_status": preview,
        "source_revision": source if isinstance(source, str) and GIT_REVISION.fullmatch(source) else None,
        "digest": _hash(plan.get("digest")),
        "producer": "terraform" if plan.get("producer") == "terraform" else None,
        "producer_version": version if isinstance(version, str) and PRODUCER_VERSION.fullmatch(version) else None,
        "revision_status": revision_status if revision_status in ("matched", "mismatch", "unverified") else None,
        "counts": {key: counts[key] for key in PLAN_COUNT_FIELDS} if counts is not None else None,
        **sizing,
    }


def project_calm(review):
    calm = object_or_empty(review.get("calm"))
    if not calm:
        return None
    schema, pattern = (object_or_empty(calm.get(key)) for key in ("schema", "pattern"))
    if schema.get("state") not in CALM_STATES or pattern.get("state") not in CALM_STATES:
        raise ValueError("Invalid CALM review evidence.")
    diagnostics = []
    for row in map(object_or_empty, list_or_empty(pattern.get("diagnostics"))[:8]):
        if row.get("code") != "relationship_endpoints_changed":
            continue
        subject = safe_id(row.get("subject"))
        expected, actual = (list_or_empty(row.get(key)) for key in ("expected", "actual"))
        if subject and len(expected) == len(actual) == 2 and all(safe_id(item) for item in (*expected, *actual)):
            diagnostics.append({"relationship": subject, "expected": expected, "actual": actual})
    return {
        "schema": schema["state"],
        "pattern": pattern["state"],
        "schema_digest": _hash(calm.get("schema_digest")),
        "pattern_digest": _hash(calm.get("pattern_digest")),
        "validator_version": safe_id(calm.get("validator_version")),
        "diagnostics": diagnostics,
    }


def project_review(review: dict) -> dict:
    """Include only allowlisted values. Free-text diagnostics stay on the runner."""
    cost = object_or_empty(review.get("cost"))
    findings = [_finding(object_or_empty(row)) for row in list_or_empty(review.get("findings"))]
    dispositions = Counter(finding["disposition"] for finding in findings)
    findings.sort(key=lambda finding: SEVERITIES.get(finding["severity"], len(SEVERITIES)))
    date = review.get("catalog_date")
    checks = [_check(object_or_empty(entry)) for entry in list_or_empty(review.get("checks"))]
    if not isinstance(review.get("changes"), list) or not isinstance(review.get("checks"), list):
        raise ValueError("Paired review has missing structured changes or checks.")
    if type(review.get("introduced_blockers")) is not int or review["introduced_blockers"] < 0:
        raise ValueError("Paired review has no valid introduced-blocker count.")
    decision = review.get("decision")
    if isinstance(decision, dict):
        decision = decision.get("verdict", decision.get("status"))
    base = project_expense(cost.get("base"))
    head = project_expense(cost.get("head"))
    currency = object_or_empty(cost.get("head")).get("currency") or object_or_empty(cost.get("base")).get("currency")
    basis = cost.get("delta_basis")
    delta = money(cost.get("delta_monthly"))
    base_scope = base["omitted_transfer_scope_sha256"]
    if basis == "priced-subtotal" and (base_scope is None or base_scope != head["omitted_transfer_scope_sha256"]):
        basis = delta = None
    basis_field = {"delta_basis": basis if basis in ("monthly-total", "priced-subtotal") else None}
    return {
        "fingerprint": _hash(review.get("fingerprint")),
        "catalog_digest": _hash(review.get("catalog_digest")),
        "catalog_date": date if isinstance(date, str) and SAFE_DATE.fullmatch(date) else None,
        "policy_digest": _hash(review.get("policy_digest")),
        "base_spec_hash": _hash(object_or_empty(review.get("base")).get("spec_hash")),
        "head_spec_hash": _hash(object_or_empty(review.get("head")).get("spec_hash")),
        "cost": {
            "base": base,
            "head": head,
            "delta_monthly": delta,
            **(basis_field if "delta_basis" in cost else {}),
            "currency": currency if isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency) else None,
        },
        "changes": [_change(object_or_empty(change)) for change in review["changes"][:30]],
        "change_count": len(review["changes"]),
        "finding_dispositions": dict(sorted(dispositions.items())),
        "findings": findings[:20],
        "introduced_blockers": review["introduced_blockers"],
        "decision": safe_id(decision),
        "checks": checks[:25],
    }


def _price(value, currency, *, delta=False):
    if value is None:
        return "unknown"
    amount = f"{value:+,.2f}" if delta else f"{value:,.2f}"
    return f"{currency} {amount}" if currency else amount


def render(report: dict, marker: str) -> str:
    changes = report["terraform_changes"]
    lines = [
        marker,
        "## Cloudwright architecture review",
        "",
        f"- Base commit `{report['base_sha'] or 'unavailable'}`",
        f"- {'Workspace commit' if report.get('head_from_workspace') else 'Head commit'} `{report['head_sha'] or 'unavailable'}`",
        f"- Assessment scope: {report['scope']}",
    ]
    if report["head_spec"]:
        lines.append(f"- Architecture spec: `{report['head_spec']}`")
    if changes:
        lines.append(f"- Terraform-related paths changed: {changes}.")
    plan = report.get("terraform_plan")
    if plan:
        lines.append(f"- Terraform plan coverage: `{plan['status']}`. Preview check: `{plan['preview_status']}`.")
        if plan["status"] == "missing":
            lines.append("- Terraform plan evidence unavailable.")
        elif plan["counts"] is not None:
            lines.append(
                f"- Examined resources: {plan['examined_resources']}. Unsupported actions: {plan['unsupported_actions']}."
            )
        for field, label in (
            ("producer_version", "Terraform producer version"),
            ("source_revision", "Terraform plan source"),
            ("digest", "Terraform plan digest"),
        ):
            if plan[field]:
                lines.append(f"- {label}: `{plan[field]}`.")
        if plan["counts"] is not None:
            lines.append(
                "- Planned actions: " + ", ".join(f"{count} {action}" for action, count in plan["counts"].items()) + "."
            )
    elif changes:
        lines.append("- Terraform plan evidence unavailable.")
    calm = report.get("calm")
    if calm:
        lines.append(f"- CALM schema: `{calm['schema']}`. Approved CALM pattern: `{calm['pattern']}`.")
        for field, label in (
            ("schema_digest", "CALM schema digest"),
            ("pattern_digest", "CALM pattern digest"),
            ("validator_version", "CALM validator version"),
        ):
            if calm.get(field):
                lines.append(f"- {label}: `{calm[field]}`.")
        for row in calm["diagnostics"]:
            expected, actual = (" → ".join(row[side]) for side in ("expected", "actual"))
            lines.append(f"- `{row['relationship']}` expects `{expected}`. Actual `{actual}`.")
    if report.get("policy"):
        policy = report["policy"]
        if policy.get("evaluated"):
            lines.append(f"- Custom policy evaluated from the {policy['source']} revision.")
        else:
            lines.append(f"- Custom policy from the {policy['source']} revision remains unevaluated.")
        if policy["changed"]:
            lines.append("- This PR changes the custom policy file. The approved baseline governs the check.")
    review = report.get("review")
    if review:
        cost = review["cost"]
        currency = cost["currency"]
        subtotal = cost.get("delta_basis") == "priced-subtotal"
        amount = "priced_subtotal" if subtotal else "monthly_total"
        heading = "Priced monthly subtotals" if subtotal else "Monthly estimates"
        base = _price(cost["base"][amount], currency)
        head = _price(cost["head"][amount], currency)
        delta = _price(cost["delta_monthly"], currency, delta=True)
        lines.extend(["", f"### {heading}", "", f"{base} → {head} (change {delta})"])
        if review["catalog_date"]:
            lines.append(f"Catalog date `{review['catalog_date']}`.")
        for label in ("base", "head"):
            coverage = cost[label]
            if coverage["status"] == "failed":
                lines.append(f"- {label.title()} pricing failed.")
            if coverage["reported_rows"] is not None:
                lines.append(f"- {label.title()} priced rows: {coverage['priced_rows']}/{coverage['reported_rows']}.")
            if coverage["monthly_total"] is None and coverage["priced_subtotal"] is not None:
                lines.append(f"- {label.title()} priced subtotal: {_price(coverage['priced_subtotal'], currency)}.")
            if coverage["confidence"]:
                lines.append(f"- {label.title()} pricing confidence: `{coverage['confidence']}`.")
            if coverage["unpriced_count"] or coverage["omitted_transfers"]:
                lines.append(
                    f"- {label.title()} unpriced components: {coverage['unpriced_count']}. "
                    f"Omitted traffic estimates: {coverage['omitted_transfers']}."
                )
        lines.extend(["", f"### Architecture changes ({review['change_count']})", ""])
        for change in review["changes"]:
            label = change["subject"] or change["scope"]
            if change["field"]:
                label = f"{label}.{change['field']}"
            values = ""
            if change["before"] is not None and change["after"] is not None:
                values = f" ({change['before']} → {change['after']})"
            lines.append(f"- `{label}` {change['operation']}{values}")
        lines.extend(["", "### Findings", "", f"- Introduced blockers: {review['introduced_blockers']}"])
        for disposition, count in review["finding_dispositions"].items():
            lines.append(f"- {disposition.title()}: {count}")
        for finding in review["findings"]:
            if finding["code"] and finding["severity"] in ("critical", "high"):
                subject = f" on `{finding['subject']}`" if finding["subject"] else ""
                lines.append(f"- `{finding['code']}`{subject}, {finding['severity']}, {finding['disposition']}")
        if review["decision"]:
            lines.append(f"- Policy verdict: `{review['decision']}`")
        for check in review["checks"]:
            reason = f" ({check['reason'].replace('_', ' ')})" if check["reason"] else ""
            lines.append(f"- `{check['name'] or 'other'}`: `{check['status'] or 'unknown'}`{reason}")
    else:
        lines.extend(["", "Paired monthly cost change: unknown."])
    if report["diagnostics"]:
        lines.extend(["", "### Check results", ""])
        for item in report["diagnostics"]:
            lines.append(f"- {item}")
    lines.extend(["", f"Review outcome: **{report['outcome']}**.", ""])
    return "\n".join(lines)
