"""POST /api/cost."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time

from cloudwright import ArchSpec
from cloudwright.cost import MAX_COMPARISON_PROVIDERS, VALID_WORKLOAD_PROFILES, has_invalid_pricing_quantities
from cloudwright.design_constraints import PRICING_TIERS, assess_design, design_options
from cloudwright.providers import PROVIDERS
from cloudwright.reconciliation import ReconciliationInputError, read_reconciliation_submission, reconcile_aws_focus
from cloudwright.spec import CostEstimate
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError, field_validator

import cloudwright_web.singletons as _singletons
from cloudwright_web.middleware import check_api_key, check_component_limit, check_rate_limit

log = logging.getLogger(__name__)
router = APIRouter()


class _SpecCache:
    """Simple TTL cache keyed by spec content hash."""

    def __init__(self, ttl_seconds: int = 3600):
        self._ttl = ttl_seconds
        self._cost_cache: dict[tuple[str, bool, str, str | None], tuple[float, object]] = {}
        self._validate_cache: dict[str, tuple[float, object]] = {}

    def _hash(self, spec_dict: dict) -> str:
        key_data = {k: v for k, v in spec_dict.items() if k != "cost_estimate"}
        return hashlib.sha256(json.dumps(key_data, sort_keys=True).encode()).hexdigest()[:16]

    def get_cost(
        self,
        spec_dict: dict,
        *,
        require_known: bool = False,
        pricing_tier: str = "on_demand",
        workload_profile: str | None = None,
    ):
        h = (self._hash(spec_dict), require_known, pricing_tier, workload_profile)
        if h in self._cost_cache:
            ts, result = self._cost_cache[h]
            if time.time() - ts < self._ttl:
                return result
            del self._cost_cache[h]
        return None

    def set_cost(
        self,
        spec_dict: dict,
        result,
        *,
        require_known: bool = False,
        pricing_tier: str = "on_demand",
        workload_profile: str | None = None,
    ):
        h = (self._hash(spec_dict), require_known, pricing_tier, workload_profile)
        self._cost_cache[h] = (time.time(), result)
        if len(self._cost_cache) > 100:
            oldest = min(self._cost_cache, key=lambda k: self._cost_cache[k][0])
            del self._cost_cache[oldest]

    def get_validation(self, spec_dict: dict, key_suffix: str = ""):
        h = self._hash(spec_dict) + key_suffix
        if h in self._validate_cache:
            ts, result = self._validate_cache[h]
            if time.time() - ts < self._ttl:
                return result
            del self._validate_cache[h]
        return None

    def set_validation(self, spec_dict: dict, result, key_suffix: str = ""):
        h = self._hash(spec_dict) + key_suffix
        self._validate_cache[h] = (time.time(), result)
        if len(self._validate_cache) > 100:
            oldest = min(self._validate_cache, key=lambda k: self._validate_cache[k][0])
            del self._validate_cache[oldest]


cache = _SpecCache()


class CostRequest(BaseModel):
    spec: dict
    compare_providers: list[str] = Field(default_factory=list, max_length=MAX_COMPARISON_PROVIDERS)
    require_known: bool = False
    pricing_tier: str = "on_demand"
    workload_profile: str | None = None
    assess_requirements: bool = False

    @field_validator("compare_providers")
    @classmethod
    def validate_compare_providers(cls, values: list[str]) -> list[str]:
        providers = [value.strip().lower() for value in values]
        if any(provider not in PROVIDERS for provider in providers):
            raise ValueError("Unsupported comparison provider")
        return providers

    @field_validator("pricing_tier")
    @classmethod
    def validate_pricing_tier(cls, value: str) -> str:
        if value not in PRICING_TIERS:
            raise ValueError("Unsupported pricing tier")
        return value

    @field_validator("workload_profile")
    @classmethod
    def validate_workload_profile(cls, value: str | None) -> str | None:
        if value is not None and value not in VALID_WORKLOAD_PROFILES:
            raise ValueError("Unsupported workload profile")
        return value


def _check_estimate(estimate: CostEstimate | None) -> None:
    if estimate is not None and not math.isfinite(estimate.monthly_total):
        raise HTTPException(status_code=422, detail="Pricing quantities exceed the supported estimate range.")


@router.post("/cost")
async def cost(req: CostRequest, request: Request):
    check_api_key(request)
    if err := check_rate_limit(request):
        return err
    try:
        spec_dict = req.spec
        spec = ArchSpec.model_validate(spec_dict)
        if err := check_component_limit(spec):
            return err
        if not req.assess_requirements and has_invalid_pricing_quantities(spec):
            raise HTTPException(status_code=422, detail="Pricing quantities must be finite and non-negative.")
        pricing_assumptions = spec.metadata.get("design_pricing")
        provider = pricing_assumptions.get("provider") if isinstance(pricing_assumptions, dict) else None
        options = design_options(
            spec,
            provider=provider if isinstance(provider, str) else None,
            pricing_tier=req.pricing_tier,
            workload_profile=req.workload_profile,
        )
        pricing = {
            "require_known": req.require_known or req.assess_requirements,
            "pricing_tier": req.pricing_tier,
            "workload_profile": options.workload_profile,
        }
        if req.assess_requirements:
            assessed = await asyncio.to_thread(assess_design, spec, options)
            _check_estimate(assessed.cost_estimate)
            result = {
                "estimate": assessed.cost_estimate,
                "requirements": assessed.metadata["requirements"],
            }
        else:
            cached = cache.get_cost(spec_dict, **pricing)
            if cached is None:
                estimate = await asyncio.to_thread(_singletons.get_cost_engine().estimate, spec, **pricing)
                _check_estimate(estimate)
                cached = estimate.model_dump()
                cache.set_cost(spec_dict, cached, **pricing)
            result = {"estimate": cached}
        if req.compare_providers and result["estimate"] is not None:
            alternatives = await asyncio.to_thread(
                _singletons.get_cost_engine().compare_providers, spec, req.compare_providers, **pricing
            )
            for alternative in alternatives:
                _check_estimate(alternative.spec.cost_estimate if alternative.spec else None)
            result["alternatives"] = [
                {**alt.model_dump(exclude_none=True), "monthly_total": alt.monthly_total} for alt in alternatives
            ]

        return result
    except HTTPException:
        raise
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="Invalid ArchSpec for pricing.") from exc
    except Exception as e:
        log.exception("Cost endpoint failed")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/cost/reconcile")
async def reconcile_cost(request: Request):
    check_api_key(request)
    if err := check_rate_limit(request):
        return err
    raw = await request.body()
    try:
        submission = read_reconciliation_submission(raw)
        report = await asyncio.to_thread(reconcile_aws_focus, submission.csv_sources, submission.mapping)
    except ReconciliationInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return report.model_dump(mode="json")
