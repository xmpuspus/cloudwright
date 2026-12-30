"""Compare hosted and GPU inference economics using supplied rates and measurements."""

from __future__ import annotations

import asyncio

from cloudwright.inference_cost import InferenceRequest
from fastapi import APIRouter, HTTPException, Request

from cloudwright_web.middleware import check_api_key, check_rate_limit

router = APIRouter()


@router.post("/cost/inference")
async def compare_inference(req: InferenceRequest, request: Request):
    check_api_key(request)
    if err := check_rate_limit(request):
        return err
    try:
        report = await asyncio.to_thread(req.evaluate)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"inference": report.model_dump(mode="json")}
