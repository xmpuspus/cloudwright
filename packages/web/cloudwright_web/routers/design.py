"""POST /api/design, /api/design/stream, /api/modify, /api/modify/stream."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from copy import copy

from cloudwright import ArchSpec, Constraints
from cloudwright.cost import check_pricing_quantities
from cloudwright.designer import Architect, _normalize_provider, design_provider_default
from cloudwright.errors import SpecValueError
from cloudwright.prompts import DESIGN_SYSTEM
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

import cloudwright_web.singletons as _singletons
from cloudwright_web.middleware import check_api_key, check_component_limit, check_rate_limit, error_response
from cloudwright_web.streaming import sse_event, stream_error_event

log = logging.getLogger(__name__)
router = APIRouter()

# Mirrors the chat router. Push timeouts into ``asyncio.wait_for`` so a
# cancelled request actually unwinds the SDK call instead of leaving a worker
# thread to keep billing tokens.
_LLM_DESIGN_TIMEOUT_S = 120.0
_SSE_HEADERS = {"X-Accel-Buffering": "no", "Cache-Control": "no-cache"}


class DesignRequest(BaseModel):
    description: str = Field(..., min_length=5, max_length=2000)
    provider: str | None = None
    region: str | None = None
    budget_monthly: float | None = None
    compliance: list[str] = Field(default_factory=list)

    @field_validator("provider")
    @classmethod
    def normalize_provider(cls, provider: str | None) -> str | None:
        return _normalize_provider(provider)

    def provider_options(self) -> dict[str, str]:
        provider = self.provider
        if provider is None and Architect._select_system_prompt(self.description) == DESIGN_SYSTEM:
            provider = design_provider_default(self.description)
        return {"provider": provider} if provider is not None else {}

    def constraints(self) -> Constraints | None:
        if self.region is None and self.budget_monthly is None and not self.compliance:
            return None
        return Constraints(
            regions=[self.region] if self.region else [],
            budget_monthly=self.budget_monthly,
            compliance=self.compliance,
        )


class ModifyRequest(BaseModel):
    spec: dict
    instruction: str = Field(..., min_length=3, max_length=2000)


def _request_architect() -> Architect:
    # A configured provider client can be reused. Each Architect records its
    # own last_usage, so separate requests need separate wrappers.
    return copy(_singletons.get_architect())


def check_model_design(spec: ArchSpec) -> None:
    """Refuse a design that holds NaN or Infinity, because the browser cannot read them."""
    try:
        json.dumps(spec.model_dump(), allow_nan=False, default=str)
    except ValueError as exc:
        check_pricing_quantities(spec)
        raise SpecValueError("The design has a number that is not finite.") from exc


async def _price_spec(spec: ArchSpec) -> ArchSpec:
    """Price a design that has no assessment, unless a quantity would give a wrong total."""
    check_pricing_quantities(spec)
    estimate = await asyncio.to_thread(_singletons.get_cost_engine().estimate, spec)
    if not math.isfinite(estimate.monthly_total):
        raise SpecValueError("Pricing quantities exceed the supported estimate range.")
    return spec.model_copy(update={"cost_estimate": estimate})


def _model_error(error: Exception, failure: str) -> JSONResponse:
    """The answer of a plain route after a setup or model call that failed."""
    if isinstance(error, RuntimeError) and "No LLM provider" in str(error):
        return error_response("missing_api_key", str(error), "Set an LLM provider API key in your environment", 503)
    log.error(failure, exc_info=error)
    return error_response("internal_error", "Internal server error", "Check server logs for details", 500)


def _check_request_design(spec: ArchSpec) -> None:
    try:
        check_pricing_quantities(spec)
    except SpecValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/design")
async def design(req: DesignRequest, request: Request):
    check_api_key(request)
    if err := check_rate_limit(request):
        return err
    try:
        architect = _request_architect()
        try:
            spec = await asyncio.wait_for(
                asyncio.to_thread(architect.design, req.description, req.constraints(), **req.provider_options()),
                timeout=120,
            )
        except asyncio.TimeoutError:
            return error_response("llm_timeout", "Request timed out", "Try a simpler architecture description", 504)
        check_model_design(spec)
        try:
            if spec.cost_estimate is None and "requirements" not in spec.metadata:
                spec = await _price_spec(spec)
        except Exception:
            log.warning("Cost estimation failed in design endpoint", exc_info=True)
        usage = getattr(architect, "last_usage", None) or {}
        return {"spec": spec.model_dump(exclude_none=True), "yaml": spec.to_yaml(), "usage": usage}
    except SpecValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except Exception as e:
        return _model_error(e, "Design endpoint failed")


@router.post("/design/stream")
async def design_stream(req: DesignRequest, request: Request):
    check_api_key(request)
    if err := check_rate_limit(request):
        return err

    async def event_generator():
        yield sse_event("generating", message="Generating architecture...")

        try:
            architect = _request_architect()
        except Exception as e:
            yield stream_error_event(e, "Architect setup failed")
            return

        try:
            # ``asyncio.wait_for`` cancels the awaitable on timeout, which
            # propagates ``CancelledError`` into the ``to_thread`` shim. The
            # underlying ``architect.design`` is still a sync SDK call, so it
            # may finish anyway, but the route no longer blocks forever
            # waiting on it. Once ``Architect`` exposes an async path this
            # becomes truly cancel-safe.
            spec = await asyncio.wait_for(
                asyncio.to_thread(architect.design, req.description, req.constraints(), **req.provider_options()),
                timeout=_LLM_DESIGN_TIMEOUT_S,
            )
            check_model_design(spec)
        except asyncio.TimeoutError:
            yield sse_event(
                "error",
                code="llm_timeout",
                message="Request timed out",
                suggestion="Try a simpler architecture description",
            )
            return
        except Exception as e:
            yield stream_error_event(e)
            return

        usage = getattr(architect, "last_usage", None) or {}
        yield sse_event("generated", spec=spec.model_dump(exclude_none=True), yaml=spec.to_yaml(), usage=usage)

        yield sse_event("costing", message="Estimating cost...")
        try:
            if spec.cost_estimate is None and "requirements" not in spec.metadata:
                spec = await _price_spec(spec)
            cost_estimate = spec.cost_estimate
            yield sse_event("costed", cost_estimate=cost_estimate.model_dump() if cost_estimate else None)
        except Exception:
            log.warning("Cost estimation failed in design stream", exc_info=True)
            yield sse_event("costed", cost_estimate=None)

        yield sse_event("validating", message="Running validation...")
        try:
            from cloudwright.validator import Validator

            validator = Validator()
            results = await asyncio.to_thread(validator.validate, spec, well_architected=True)
            checks = results[0].checks if results else []
            passed = sum(1 for c in checks if c.passed)
            yield sse_event("validated", passed=passed, total=len(checks))
        except Exception:
            log.warning("Validation failed in design stream", exc_info=True)
            yield sse_event("validated", passed=None, total=None)

        yield sse_event("done", spec=spec.model_dump(exclude_none=True), yaml=spec.to_yaml(), usage=usage)

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=_SSE_HEADERS)


@router.post("/modify")
async def modify(req: ModifyRequest, request: Request):
    check_api_key(request)
    if err := check_rate_limit(request):
        return err
    try:
        architect = _request_architect()
        spec = ArchSpec.model_validate(req.spec)
        if err := check_component_limit(spec):
            return err
        _check_request_design(spec)
        try:
            updated = await asyncio.wait_for(asyncio.to_thread(architect.modify, spec, req.instruction), timeout=120)
        except asyncio.TimeoutError:
            return error_response("llm_timeout", "Request timed out", "Try a simpler architecture description", 504)
        check_model_design(updated)
        usage = getattr(architect, "last_usage", None) or {}
        if "requirements" not in updated.metadata:
            updated = updated.model_copy(update={"cost_estimate": None})
            try:
                updated = await _price_spec(updated)
            except Exception:
                log.warning("Cost estimation failed in modify endpoint", exc_info=True)
        return {"spec": updated.model_dump(exclude_none=True), "yaml": updated.to_yaml(), "usage": usage}
    except HTTPException:
        raise
    except SpecValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except Exception as e:
        return _model_error(e, "Modify endpoint failed")


@router.post("/modify/stream")
async def modify_stream(req: ModifyRequest, request: Request):
    check_api_key(request)
    if err := check_rate_limit(request):
        return err

    # Validate and cap the spec before opening the SSE stream: once
    # StreamingResponse starts, headers/status are already sent and we can no
    # longer turn a bad or oversized spec into a plain 400/422 response.
    try:
        spec = ArchSpec.model_validate(req.spec)
    except Exception as e:
        return error_response("invalid_spec", str(e), "Check the spec matches the ArchSpec schema", 400)
    if err := check_component_limit(spec):
        return err
    _check_request_design(spec)

    async def event_generator():
        yield sse_event("modifying", message="Applying modifications...")

        try:
            architect = _request_architect()
        except Exception as e:
            yield stream_error_event(e, "Architect setup failed")
            return

        try:
            updated = await asyncio.wait_for(
                asyncio.to_thread(architect.modify, spec, req.instruction),
                timeout=_LLM_DESIGN_TIMEOUT_S,
            )
            check_model_design(updated)
        except asyncio.TimeoutError:
            yield sse_event(
                "error",
                code="llm_timeout",
                message="Request timed out",
                suggestion="Try a simpler modification",
            )
            return
        except Exception as e:
            yield stream_error_event(e)
            return

        usage = getattr(architect, "last_usage", None) or {}
        needs_price = "requirements" not in updated.metadata
        if needs_price:
            # The legacy modifier can carry a saved quote from the old spec.
            updated = updated.model_copy(update={"cost_estimate": None})
        yield sse_event("modified", spec=updated.model_dump(exclude_none=True), yaml=updated.to_yaml(), usage=usage)

        yield sse_event("costing", message="Estimating cost...")
        try:
            if needs_price:
                updated = await _price_spec(updated)
            cost_estimate = updated.cost_estimate
            yield sse_event("costed", cost_estimate=cost_estimate.model_dump() if cost_estimate else None)
        except Exception:
            log.warning("Cost estimation failed in modify stream", exc_info=True)
            yield sse_event("costed", cost_estimate=None)

        yield sse_event("done", spec=updated.model_dump(exclude_none=True), yaml=updated.to_yaml(), usage=usage)

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=_SSE_HEADERS)
