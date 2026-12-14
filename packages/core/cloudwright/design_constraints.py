"""Current pricing and hard requirement results for a proposed design."""

from __future__ import annotations

import logging
import math
import sqlite3
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from cloudwright.cost import VALID_WORKLOAD_PROFILES, CostEngine
from cloudwright.prompts import DATABASE_SERVICES
from cloudwright.spec import ArchSpec, Constraints
from cloudwright.validator import Validator

log = logging.getLogger(__name__)

Status = Literal["met", "violated", "unknown"]
HIGH_AVAILABILITY_TARGET = 0.995
PRICING_TIERS = ("on_demand", "reserved_1yr", "reserved_3yr", "spot")
_PRICING_QUANTITIES = frozenset(
    {
        "avg_duration_ms",
        "count",
        "dbu_per_hour",
        "desired_count",
        "estimated_gb",
        "hosted_zones",
        "hours_per_month",
        "memory_gb",
        "memory_mb",
        "monthly_active_users",
        "monthly_queries",
        "monthly_query_tb",
        "monthly_requests",
        "node_count",
        "num_nodes",
        "policies",
        "price_per_hour",
        "read_capacity",
        "rules",
        "shards",
        "storage_gb",
        "throughput_units",
        "write_capacity",
    }
)


@dataclass(frozen=True)
class DesignOptions:
    provider: str | None = None
    pricing_tier: str = "on_demand"
    workload_profile: str | None = None


class RequirementResult(BaseModel):
    name: str
    status: Status
    reason: str
    limit: float | None = None
    observed: float | None = None
    overrun: float | None = None


def availability_fraction(value: float) -> float:
    return value / 100 if value > 1 else value


def design_options(
    spec: ArchSpec,
    *,
    provider: str | None = None,
    pricing_tier: str = "on_demand",
    workload_profile: str | None = None,
) -> DesignOptions:
    profile = spec.metadata.get("workload_profile") if workload_profile is None else workload_profile
    workload = profile if isinstance(profile, str) and profile in VALID_WORKLOAD_PROFILES else None
    return DesignOptions(provider=provider, pricing_tier=pricing_tier, workload_profile=workload)


def assess_design(spec: ArchSpec, options: DesignOptions, *, engine: CostEngine | None = None) -> ArchSpec:
    """Replace saved pricing and assess the proposed architecture."""
    invalid_quantities = any(
        isinstance(value, (int, float)) and (value < 0 or (isinstance(value, float) and not math.isfinite(value)))
        for component in spec.components
        for key, value in component.config.items()
        if key in _PRICING_QUANTITIES
    )
    priced = (
        spec.model_copy(update={"cost_estimate": None}) if invalid_quantities else _price_design(spec, options, engine)
    )
    constraints = priced.constraints or Constraints()
    results = (
        _budget(priced, constraints, invalid_quantities=invalid_quantities),
        _region(priced, constraints, options.provider),
        _availability(priced, constraints),
        _policy(priced, constraints),
    )
    metadata = {
        **priced.metadata,
        "requirements": [result.model_dump(exclude_none=True) for result in results],
        "design_pricing": {"pricing_tier": options.pricing_tier, "workload_profile": options.workload_profile},
    }
    if options.workload_profile is not None:
        metadata["workload_profile"] = options.workload_profile
    return priced.model_copy(update={"metadata": metadata})


def _price_design(spec: ArchSpec, options: DesignOptions, engine: CostEngine | None) -> ArchSpec:
    try:
        priced = (engine or CostEngine()).price(
            spec, pricing_tier=options.pricing_tier, workload_profile=options.workload_profile, require_known=True
        )
        if priced.cost_estimate is not None and math.isfinite(priced.cost_estimate.monthly_total):
            return priced
    except (OSError, ValueError, TypeError, ArithmeticError, sqlite3.Error) as exc:
        log.warning("Design pricing failed (%s)", type(exc).__name__)
    return spec.model_copy(update={"cost_estimate": None})


def _budget(spec: ArchSpec, constraints: Constraints, *, invalid_quantities: bool) -> RequirementResult:
    name = "budget"
    limit = constraints.budget_monthly
    if limit is None:
        return RequirementResult(name=name, status="unknown", reason="No monthly budget was supplied.")
    if not math.isfinite(limit) or limit < 0:
        return RequirementResult(
            name=name, status="violated", reason="The monthly budget must be finite and non-negative."
        )
    estimate = spec.cost_estimate
    if estimate is None:
        reason = (
            "Pricing quantities must be finite and non-negative."
            if invalid_quantities
            else "Current pricing is unavailable."
        )
        return RequirementResult(name=name, status="unknown", reason=reason, limit=limit)
    total = estimate.monthly_total
    overrun = round(total - limit, 2)
    if total > limit:
        return RequirementResult(
            name=name,
            status="violated",
            reason=f"Modeled charges exceed the monthly budget by USD {overrun:.2f}.",
            limit=limit,
            observed=total,
            overrun=overrun,
        )
    if estimate.unpriced_components or estimate.omitted_transfer_connections:
        return RequirementResult(
            name=name,
            status="unknown",
            reason="Some components or transfers have no price in the estimate.",
            limit=limit,
            observed=total,
        )
    return RequirementResult(
        name=name,
        status="met",
        reason="Modeled monthly charges fit the budget.",
        limit=limit,
        observed=total,
        overrun=0,
    )


def _region(spec: ArchSpec, constraints: Constraints, provider: str | None) -> RequirementResult:
    name = "region"
    if not constraints.regions and not provider:
        return RequirementResult(name=name, status="unknown", reason="No region or provider requirement was supplied.")
    regions = [spec.region, *(component.config.get("region", spec.region) for component in spec.components)]
    if constraints.regions and any(region and region not in constraints.regions for region in regions):
        return RequirementResult(
            name=name, status="violated", reason="A declared region is outside the requested scope."
        )
    if provider and (spec.provider != provider or any(c.provider not in (provider, "") for c in spec.components)):
        return RequirementResult(
            name=name, status="violated", reason="A declared provider is outside the requested scope."
        )
    if constraints.regions and any(not region for region in regions):
        return RequirementResult(name=name, status="unknown", reason="A required region was not declared.")
    return RequirementResult(
        name=name, status="met", reason="The design's declared locations match the requested scope."
    )


def _availability(spec: ArchSpec, constraints: Constraints) -> RequirementResult:
    name = "availability"
    if constraints.availability is None:
        return RequirementResult(name=name, status="unknown", reason="No availability target was supplied.")
    target = availability_fraction(constraints.availability)
    if not 0 < target <= 1:
        return RequirementResult(
            name=name, status="violated", reason="The availability target is outside its valid range."
        )
    if target >= HIGH_AVAILABILITY_TARGET and any(
        c.service in DATABASE_SERVICES and c.config.get("multi_az") is False for c in spec.components
    ):
        return RequirementResult(
            name=name,
            status="violated",
            reason="An explicit single-zone database conflicts with the requested high-availability topology.",
            limit=target,
        )
    return RequirementResult(
        name=name, status="unknown", reason="The design alone cannot establish operational availability.", limit=target
    )


def _policy(spec: ArchSpec, constraints: Constraints) -> RequirementResult:
    name = "policy"
    if not constraints.compliance:
        return RequirementResult(name=name, status="unknown", reason="No compliance framework was selected.")
    aliases = {"soc 2": "soc2", "pci_dss": "pci-dss", "pci dss": "pci-dss"}
    frameworks = [item.strip().lower() for item in constraints.compliance]
    requested = {aliases.get(item, item) for item in frameworks}
    results = Validator().validate(spec, compliance=sorted(requested))
    if any(
        not result.passed or any(not check.passed and check.severity in {"critical", "high"} for check in result.checks)
        for result in results
    ):
        return RequirementResult(
            name=name, status="violated", reason="One or more selected design-control checks failed."
        )
    if len(results) != len(requested):
        return RequirementResult(
            name=name, status="unknown", reason="One or more selected framework checks are unavailable."
        )
    return RequirementResult(name=name, status="met", reason="All required design-control checks passed.")


def requirements_regressed(previous: ArchSpec, proposed: ArchSpec) -> bool:
    before = {item["name"]: item for item in previous.metadata["requirements"]}
    for after in proposed.metadata["requirements"]:
        original = before[after["name"]]
        if after["status"] != original["status"] and after["status"] != "met":
            return True
        if after.get("overrun", 0) > original.get("overrun", 0):
            return True
    return False
