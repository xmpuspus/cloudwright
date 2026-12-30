"""Expose the same costed corrections from HTTP and MCP paired reviews."""

from __future__ import annotations

from contextlib import nullcontext
from typing import TYPE_CHECKING

from pydantic import Field

from cloudwright.alternatives import CorrectionOptions, CorrectionRequirements, compare_corrections
from cloudwright.change_review import ChangeReview, ChangeReviewOptions, review_change
from cloudwright.cost import CostEngine
from cloudwright.design_constraints import DesignOptions
from cloudwright.spec import ArchSpec

if TYPE_CHECKING:
    from cloudwright.terraform_plan import TerraformPlanReview

# Each correction reprices and checks a complete architecture in one request.
_REVIEW_CORRECTION_LIMIT = 32


class CorrectionReviewRequest(CorrectionRequirements):
    candidates: dict[str, ArchSpec] = Field(default_factory=dict, max_length=_REVIEW_CORRECTION_LIMIT)


def review_with_corrections(
    base: ArchSpec | None,
    head: ArchSpec,
    options: ChangeReviewOptions,
    *,
    base_git_sha: str | None = None,
    head_git_sha: str | None = None,
    correction_options: CorrectionReviewRequest | None = None,
    terraform_plan: TerraformPlanReview | None = None,
) -> tuple[ChangeReview, dict]:
    """Compare the revisions and optional corrections using one catalog snapshot."""
    engine = CostEngine() if correction_options is not None else None
    snapshot = engine.catalog.read_snapshot() if engine is not None else nullcontext()
    with snapshot:
        review = review_change(
            base,
            head,
            options,
            base_git_sha=base_git_sha,
            head_git_sha=head_git_sha,
            engine=engine,
            terraform_plan=terraform_plan,
        )
        return review, _review_payload(review, base, head, correction_options, engine)


def _review_payload(
    review: ChangeReview,
    base: ArchSpec | None,
    head: ArchSpec,
    correction_options: CorrectionReviewRequest | None = None,
    engine: CostEngine | None = None,
) -> dict:
    summary = review.summary_line()
    response = {"review": review.model_dump(mode="json"), "summary": summary}
    if correction_options is None or review.cost.pricing_failed:
        return response
    settings = review.pricing_inputs
    corrections = compare_corrections(
        head,
        CorrectionOptions(
            **correction_options.model_dump(exclude={"candidates"}),
            pricing_tier=settings.pricing_tier,
            workload_profile=settings.workload_profile,
            compliance=settings.compliance or [],
        ),
        baseline=base,
        candidates=correction_options.candidates,
        engine=engine,
        candidate_limit=_REVIEW_CORRECTION_LIMIT,
        pricing=DesignOptions(pricing_tier=settings.pricing_tier, workload_profile=settings.workload_profile),
    )
    if corrections.catalog_digest != review.catalog_digest:
        raise ValueError("Pricing catalog changed during paired review. Retry with a stable catalog.")
    response["corrections"] = corrections.model_dump(mode="json")
    if corrections.preferred_id:
        preferred = next(row for row in corrections.candidates if row.id == corrections.preferred_id)
        summary += f" Preferred correction {preferred.id} at USD {preferred.monthly_total:,.2f}/month."
        if preferred.delta_monthly is not None:
            summary += f" Modeled monthly change {preferred.delta_monthly:+,.2f} USD."
    else:
        summary += " No eligible cost corrections."
    response["summary"] = summary
    return response
