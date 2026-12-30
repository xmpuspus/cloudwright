from __future__ import annotations

from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from cloudwright_mcp import review_app


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    def review_architecture(
        spec_json: Annotated[
            dict,
            Field(
                description=(
                    "ArchSpec to review. The critic runs the scorer, linter, and validator "
                    "against the declared components, connections, and constraints. No "
                    "cloud API access required."
                ),
            ),
        ],
        compliance: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Optional compliance frameworks to fold validator findings from. When "
                    "omitted, uses `spec.constraints.compliance` if set, otherwise runs no "
                    "framework checks. Values: 'hipaa', 'pci-dss', 'soc2', 'fedramp', 'gdpr'."
                ),
                examples=[["hipaa"], ["soc2", "gdpr"], None],
            ),
        ] = None,
        well_architected: Annotated[
            bool,
            Field(
                description=(
                    "When True, additionally runs the AWS Well-Architected Framework pillar "
                    "checks (multi-AZ, auto-scaling, backup, monitoring, SPOF, cost)."
                ),
            ),
        ] = False,
    ) -> dict:
        """Run the deterministic offline critic (scorer + linter + validator) on an architecture.

        This is the same generate -> critique -> repair engine `Architect.design()` uses
        internally to self-correct a spec before returning it, exposed standalone so an
        agent can review any spec (hand-authored, imported, or previously designed) for
        free, with no LLM call.

        Returns `{'score': float, 'grade': str, 'findings': [...], 'blocking_count': int,
        'not_covered': [str], 'summary': str}`. `not_covered` lists each framework that
        Cloudwright does not check. Findings are severity-ranked (critical/high first) and each
        carries `source` ('scorer' | 'linter' | 'validator'), `code`, `message`,
        `recommendation`, and an optional `component` id. `blocking_count` counts
        critical + high findings; a non-zero count means the architecture should not
        ship as-is.

        When to use: A quick, free, structured review of any spec, before deploying,
        after a `modify_architecture` edit, or auditing an imported/hand-written spec.
        For a numeric-only quality score use `score_architecture`; for anti-pattern
        detail alone use `lint_architecture` or `security_scan`. This tool merges all
        three plus compliance checks into one severity-ranked report.

        Behavior: Pure computation, no LLM, no network, no API key required. Read-only.
        Invalid or empty `spec_json` returns `{'error': str}` instead of raising.
        """
        from cloudwright.critique import critique
        from cloudwright.spec import ArchSpec

        try:
            spec = ArchSpec.model_validate(spec_json)
        except Exception as exc:
            return {"error": f"Invalid spec: {exc}"}

        report = critique(spec, compliance=compliance, well_architected=well_architected)
        return report.as_dict()

    @mcp.tool(
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
        meta=review_app.register_resource(mcp),
    )
    def review_change(
        head: Annotated[dict, Field(description="Proposed ArchSpec to review.")],
        base: Annotated[dict | None, Field(description="Baseline ArchSpec for the comparison.")] = None,
        compliance: Annotated[
            list[str] | None,
            Field(description="Frameworks to assess: 'hipaa', 'pci-dss', 'soc2', 'fedramp', 'gdpr'."),
        ] = None,
        well_architected: bool = False,
        pricing_tier: Annotated[
            str,
            Field(description="Tier for both quotes: 'on_demand', 'reserved_1yr', 'reserved_3yr' or 'spot'."),
        ] = "on_demand",
        workload_profile: Annotated[
            str | None,
            Field(description="Defaults for both quotes: 'small', 'medium', 'large' or 'enterprise'."),
        ] = None,
        saved: bool = False,
        requirements: Annotated[
            list[str] | None,
            Field(description="Policies to decide on: 'no-introduced-blockers', 'preview', 'calm-pattern'."),
        ] = None,
        base_sha: Annotated[
            str | None,
            Field(description="Full Git object ID of the baseline: 40 or 64 lowercase hex characters."),
        ] = None,
        head_sha: Annotated[
            str | None,
            Field(description="Full Git object ID of the proposal: 40 or 64 lowercase hex characters."),
        ] = None,
        calm: Annotated[
            bool, Field(description="Check CALM against the host's approved pattern and local validator.")
        ] = False,
        correction_options: Annotated[
            dict | None, Field(description="Optional budget, demand floors, and edited candidates to price offline.")
        ] = None,
    ) -> CallToolResult:
        """Compare two architecture revisions offline.

        Returns a short text summary and structured review with current costs,
        changed fields, findings, policy decisions, and evidence identity.
        An omitted baseline preserves the current review and leaves the comparison unknown.
        """
        from cloudwright.change_review import (
            ChangeReviewOptions,
            DesignTooLarge,
            GitShas,
            InvalidReviewPricing,
            option_problem,
            validate_review_pricing,
        )
        from cloudwright.correction_review import CorrectionReviewRequest, review_with_corrections
        from cloudwright.errors import SpecValueError
        from cloudwright.exporter.text import plain_text
        from cloudwright.spec import ArchSpec
        from pydantic import ValidationError

        try:
            options = ChangeReviewOptions(
                compliance=compliance,
                well_architected=well_architected,
                pricing_tier=pricing_tier,
                workload_profile=workload_profile,
                saved=saved,
                requirements=requirements or [],
                calm=calm,
            )
            corrections = (
                CorrectionReviewRequest.model_validate(correction_options) if correction_options is not None else None
            )
            GitShas(base_sha=base_sha, head_sha=head_sha)
        except ValidationError as exc:
            field, reason = option_problem(exc)
            message = f"Invalid {field}: {reason}"
            return CallToolResult(content=[TextContent(type="text", text=message)], isError=True)
        designs = []
        for name, value in (("base", base), ("head", head)):
            try:
                designs.append(None if value is None else ArchSpec.model_validate(value))
            except ValidationError as exc:
                # The place only. The message can repeat a value of the design.
                place = ".".join(str(part) for part in exc.errors()[0]["loc"][:3])
                message = f"Invalid {name} design: check {plain_text(place) or 'its structure'}."
                return CallToolResult(content=[TextContent(type="text", text=message)], isError=True)
        baseline, proposal = designs
        try:
            validate_review_pricing(baseline, proposal, saved=options.saved)
            result, payload = review_with_corrections(
                baseline,
                proposal,
                options,
                base_git_sha=base_sha,
                head_git_sha=head_sha,
                correction_options=corrections,
            )
        except (SpecValueError, InvalidReviewPricing, DesignTooLarge) as exc:
            return CallToolResult(content=[TextContent(type="text", text=str(exc))], isError=True)
        except (ValueError, TypeError, ArithmeticError):
            message = "Invalid architecture revision or review options."
            return CallToolResult(content=[TextContent(type="text", text=message)], isError=True)
        summary = review_app.text_summary(result, payload["summary"])
        return CallToolResult(
            content=[TextContent(type="text", text=summary)],
            structuredContent={**payload, "summary": summary, "diagram": review_app.diagram(proposal, result)},
            isError=result.cost.pricing_failed,
        )
