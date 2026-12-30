"""POST /api/review — deterministic architecture critique (offline, no LLM)."""

from __future__ import annotations

import asyncio
import logging

from cloudwright import ArchSpec
from cloudwright.change_review import (
    ChangeReviewOptions,
    DesignTooLarge,
    GitShas,
    InvalidReviewPricing,
    review_plan_only,
    validate_review_pricing,
)
from cloudwright.correction_review import CorrectionReviewRequest, review_with_corrections
from cloudwright.critique import critique
from cloudwright.errors import SpecValueError
from cloudwright.terraform_plan import review_saved_plan
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from cloudwright_web.middleware import check_api_key, check_component_limit, check_rate_limit

log = logging.getLogger(__name__)
router = APIRouter()


class ReviewRequest(BaseModel):
    spec: dict
    compliance: list[str] = Field(default_factory=list)
    well_architected: bool = False


@router.post("/review")
async def review(req: ReviewRequest, request: Request):
    check_api_key(request)
    if err := check_rate_limit(request):
        return err
    try:
        spec = ArchSpec.model_validate(req.spec)
        if err := check_component_limit(spec):
            return err
        report = await asyncio.to_thread(
            critique,
            spec,
            compliance=req.compliance or None,
            well_architected=req.well_architected,
        )
        return report.as_dict()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        log.exception("Review endpoint failed")
        raise HTTPException(status_code=500, detail="Internal server error") from e


class ChangeReviewRequest(ChangeReviewOptions, GitShas):
    # A misspelled policy field must not give an advisory answer.
    model_config = ConfigDict(extra="forbid")

    base: dict | None = None
    head: dict | None = None
    terraform_plan: str | None = None
    terraform_plan_metadata: dict | None = None
    terraform_only: bool = False
    correction_options: CorrectionReviewRequest | None = None


@router.post("/review/change")
async def compare_revisions(req: ChangeReviewRequest, request: Request):
    check_api_key(request)
    if error := check_rate_limit(request):
        return error
    try:
        base = ArchSpec.model_validate(req.base) if req.base is not None else None
        head = ArchSpec.model_validate(req.head) if req.head is not None else None
        edited = req.correction_options.candidates.values() if req.correction_options else ()
        for spec in (base, head, *edited):
            if spec is not None and (error := check_component_limit(spec)):
                return error
        options = ChangeReviewOptions.model_validate(req.model_dump(include=set(ChangeReviewOptions.model_fields)))
        plan_only = (
            base is None
            and head is None
            and (req.terraform_only or req.terraform_plan is not None or req.terraform_plan_metadata is not None)
        )
        if (head is None and not plan_only) or (req.terraform_only and not plan_only):
            raise ValueError("A proposed architecture is required for an architecture review.")
        plan = None
        if plan_only or req.terraform_plan is not None or req.terraform_plan_metadata is not None:
            plan = await asyncio.to_thread(
                review_saved_plan, req.terraform_plan, req.terraform_plan_metadata, expected_revision=req.head_sha
            )
        if plan_only:
            if req.correction_options is not None:
                raise ValueError("Cost corrections require an architecture proposal.")
            preview = review_plan_only(plan, options, head_git_sha=req.head_sha)
            return {"review": preview.model_dump(mode="json"), "summary": preview.summary_line()}
        validate_review_pricing(base, head, saved=options.saved and req.correction_options is None)
        for candidate in edited:
            validate_review_pricing(None, candidate, saved=False)
        report, payload = await asyncio.to_thread(
            review_with_corrections,
            base,
            head,
            options,
            base_git_sha=req.base_sha,
            head_git_sha=req.head_sha,
            correction_options=req.correction_options,
            terraform_plan=plan,
        )
        if report.cost.pricing_failed:
            return JSONResponse(status_code=503, content=payload)
        return payload
    except HTTPException:
        raise
    except InvalidReviewPricing as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (SpecValueError, DesignTooLarge) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (ValueError, TypeError, ArithmeticError) as exc:
        raise HTTPException(status_code=400, detail="Invalid architecture revision or review options.") from exc
    except Exception:
        log.exception("Paired review failed")
        raise HTTPException(status_code=500, detail="Unable to compare architecture revisions.") from None
