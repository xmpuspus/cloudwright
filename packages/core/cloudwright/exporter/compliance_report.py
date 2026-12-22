"""Compliance report exporter — audit-ready control-to-component mapping."""

from __future__ import annotations

import datetime
from collections import defaultdict
from typing import TYPE_CHECKING

from cloudwright.exporter.text import markdown_text
from cloudwright.providers.gcp import has_standby
from cloudwright.validator import _is_encrypted, result_label

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec, ValidationResult


def render_all(spec: "ArchSpec", results: "list[ValidationResult]", uncovered: list[str]) -> str:
    """One report for each result. It starts with the listed frameworks that Cloudwright did not check."""
    content = "\n\n---\n\n".join(render(spec, result) for result in results)
    if uncovered:
        return f"Not covered by this report: {markdown_text(', '.join(uncovered))}.\n\n{content}"
    return content


def render(spec: "ArchSpec", validation: "ValidationResult") -> str:
    """Generate a markdown compliance report with control-to-component mapping."""
    lines = []
    lines.append(f"# Compliance Report: {markdown_text(spec.name)}")
    lines.append("")
    lines.append(f"**Date:** {datetime.date.today().isoformat()}")
    lines.append(f"**Provider:** {markdown_text(spec.provider)}")
    lines.append(f"**Region:** {markdown_text(spec.region)}")
    lines.append(f"**Components:** {len(spec.components)}")
    lines.append("")

    # Summary
    lines.append("## Summary")
    lines.append("")
    lines.append(f"- **Framework:** {markdown_text(validation.framework)}")
    lines.append(f"- **Overall Score:** {validation.score:.0%}")
    lines.append(f"- **Result:** {result_label(validation)}")
    passed_count = sum(1 for c in validation.checks if c.passed)
    lines.append(f"- **Passed:** {passed_count}/{len(validation.checks)}")
    lines.append("")

    # Group checks by category
    by_category = defaultdict(list)
    for check in validation.checks:
        by_category[check.category].append(check)

    for category, checks in sorted(by_category.items()):
        lines.append(f"## {markdown_text(category.replace('_', ' ').title())}")
        lines.append("")
        cat_passed = sum(1 for c in checks if c.passed)
        lines.append(f"**{cat_passed}/{len(checks)} controls satisfied**")
        lines.append("")

        for check in checks:
            status = "PASS" if check.passed else "FAIL"
            severity = check.severity.upper()
            lines.append(
                f"### [{status}] {markdown_text(check.name.replace('_', ' ').title())} ({markdown_text(severity)})"
            )
            lines.append("")
            lines.append(markdown_text(check.detail))
            lines.append("")

            if not check.passed and check.recommendation:
                lines.append(f"**Recommendation:** {markdown_text(check.recommendation)}")
                lines.append("")

            relevant = _find_relevant_components(spec, check)
            if relevant:
                lines.append("**Relevant Components:**")
                for comp_id, reason in relevant:
                    # The spec limits an id to letters, digits, "_" and "-", so it cannot end the code span.
                    lines.append(f"- `{comp_id}`: {markdown_text(reason)}")
                lines.append("")

    # Component inventory
    lines.append("## Component Inventory")
    lines.append("")
    lines.append("| ID | Service | Provider | Tier | Encrypted |")
    lines.append("|---|---|---|---|---|")
    for c in spec.components:
        encrypted = "Yes" if _is_encrypted(c.config) else "No"
        lines.append(
            f"| {markdown_text(c.id)} | {markdown_text(c.service)} | {markdown_text(c.provider)} | {c.tier} | {encrypted} |"
        )
    lines.append("")

    # Evidence checklist
    lines.append("## Evidence Checklist")
    lines.append("")
    lines.append("- [ ] Architecture spec reviewed and approved")
    lines.append("- [ ] Cost estimate within budget")
    lines.append("- [ ] All FAIL findings have remediation plan")
    lines.append("- [ ] Terraform/CloudFormation generated and validated")
    lines.append("- [ ] Security review completed")

    return "\n".join(lines)


def render_pdf(
    spec: "ArchSpec", validation: "ValidationResult", output_path: str, uncovered: "list[str] | None" = None
) -> None:
    """Generate a PDF compliance report. Requires weasyprint: pip install 'cloudwright-ai[pdf]'."""
    md_content = render_all(spec, [validation], uncovered or [])

    try:
        import markdown2
        from weasyprint import HTML

        # "code-friendly" keeps "_" in a name from starting emphasis.
        body = markdown2.markdown(md_content, extras=["tables", "fenced-code-blocks", "code-friendly"])
        styled = f"""<!DOCTYPE html>
<html><head><style>
body {{ font-family: Helvetica, Arial, sans-serif; margin: 40px; font-size: 12px; line-height: 1.5; }}
h1 {{ color: #1a1a2e; border-bottom: 2px solid #1a1a2e; padding-bottom: 8px; }}
h2 {{ color: #16213e; margin-top: 24px; }}
h3 {{ color: #0f3460; }}
table {{ border-collapse: collapse; width: 100%; margin: 12px 0; }}
th, td {{ border: 1px solid #ddd; padding: 6px 10px; text-align: left; }}
th {{ background-color: #f4f4f4; }}
</style></head><body>{body}</body></html>"""
        HTML(string=styled).write_pdf(output_path)
    except ImportError as exc:
        raise ImportError(
            "PDF export requires weasyprint and markdown2. Install with: pip install 'cloudwright-ai[pdf]'"
        ) from exc


def _find_relevant_components(spec: "ArchSpec", check) -> list[tuple[str, str]]:
    """Map a validation check to relevant components by check name heuristics."""
    relevant = []
    check_lower = check.name.lower()

    for c in spec.components:
        svc = c.service.lower()
        cfg = c.config

        if "encryption" in check_lower:
            if svc in (
                "rds",
                "aurora",
                "dynamodb",
                "elasticache",
                "redshift",
                "cloud_sql",
                "firestore",
                "spanner",
                "memorystore",
                "bigquery",
                "azure_sql",
                "cosmos_db",
                "azure_cache",
                "synapse",
                "s3",
                "cloud_storage",
                "blob_storage",
            ):
                reason = "encrypts data" if _is_encrypted(cfg) else "needs encryption"
                relevant.append((c.id, reason))
        elif "logging" in check_lower or "audit" in check_lower or "monitoring" in check_lower:
            if svc in ("cloudwatch", "cloudtrail", "cloud_logging", "azure_monitor", "cloud_monitoring"):
                relevant.append((c.id, "provides logging/monitoring"))
        elif "waf" in check_lower or "firewall" in check_lower:
            if svc in ("waf", "cloud_armor", "azure_waf"):
                relevant.append((c.id, "provides WAF protection"))
        elif "multi_az" in check_lower or "availability" in check_lower or "no_single" in check_lower:
            if has_standby(svc, cfg):
                relevant.append((c.id, "multi-AZ enabled"))
            elif svc in ("rds", "aurora", "cloud_sql", "azure_sql", "cosmos_db"):
                relevant.append((c.id, "single-AZ (risk)"))
        elif "access" in check_lower or "auth" in check_lower or "identity" in check_lower:
            if svc in ("cognito", "firebase_auth", "azure_ad", "iam"):
                relevant.append((c.id, "provides authentication/authorization"))
        elif "baa" in check_lower:
            relevant.append((c.id, f"service={svc}"))

    return relevant
