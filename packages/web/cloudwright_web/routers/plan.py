"""Report validation and preview outcomes for exported infrastructure."""

from __future__ import annotations

import asyncio
import logging

from cloudwright import ArchSpec, planner
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from cloudwright_web.middleware import check_api_key, check_component_limit, check_rate_limit

log = logging.getLogger(__name__)
router = APIRouter()


class PlanRequest(BaseModel):
    spec: dict
    target: str = "terraform"
    run_plan: bool = True


@router.post("/plan")
async def plan(req: PlanRequest, request: Request):
    check_api_key(request)
    if err := check_rate_limit(request):
        return err
    run_plan = getattr(planner, "plan_untrusted", None)
    if run_plan is None:
        raise HTTPException(status_code=503, detail="Upgrade Cloudwright core to use infrastructure preview.")
    try:
        spec = ArchSpec.model_validate(req.spec)
        if err := check_component_limit(spec):
            return err
        result = await asyncio.to_thread(run_plan, spec, req.target, run_plan=req.run_plan, timeout=180)
        return result.as_dict()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        log.exception("Plan endpoint failed")
        raise HTTPException(status_code=500, detail="Internal server error") from e
