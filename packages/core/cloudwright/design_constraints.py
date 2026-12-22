"""Current pricing and hard requirement results for a proposed design."""

from __future__ import annotations

import logging
import math
import sqlite3
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from cloudwright.catalog.store import _PRICING_MULTIPLIERS, REGION_MAP
from cloudwright.cost import (
    _WORKLOAD_DEFAULTS_METADATA,
    VALID_WORKLOAD_PROFILES,
    CostEngine,
    _workload_provenance,
    has_invalid_pricing_quantities,
)
from cloudwright.deployment_regions import deployment_locations
from cloudwright.errors import SpecValueError
from cloudwright.prompts import DATABASE_SERVICES
from cloudwright.providers.gcp import cloud_sql_availability
from cloudwright.spec import ArchSpec, Component, Constraints
from cloudwright.validator import Validator

log = logging.getLogger(__name__)

Status = Literal["met", "violated", "unknown"]
HIGH_AVAILABILITY_TARGET = 0.995
PRICING_TIERS = tuple(_PRICING_MULTIPLIERS)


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


def validate_design_pricing(pricing_tier: str, workload_profile: str | None) -> None:
    if pricing_tier not in PRICING_TIERS:
        raise SpecValueError(f"Unsupported pricing tier: {pricing_tier}.")
    if workload_profile is not None and workload_profile not in VALID_WORKLOAD_PROFILES:
        raise SpecValueError(f"Unsupported workload profile: {workload_profile}.")


def design_options(
    spec: ArchSpec,
    *,
    provider: str | None = None,
    pricing_tier: str = "on_demand",
    workload_profile: str | None = None,
) -> DesignOptions:
    """Use the requested workload profile, or the one in the design. The priced design then holds its counts."""
    profile = spec.metadata.get("workload_profile") if workload_profile is None else workload_profile
    if not isinstance(profile, str) or profile not in VALID_WORKLOAD_PROFILES:
        profile = None
    return DesignOptions(provider=provider, pricing_tier=pricing_tier, workload_profile=profile)


def carry_workload_defaults(original: ArchSpec, updated: ArchSpec) -> ArchSpec:
    """Keep application-recorded defaults across edits of the same resources."""
    metadata = {key: value for key, value in updated.metadata.items() if key != _WORKLOAD_DEFAULTS_METADATA}
    defaults = _workload_provenance(original)
    if defaults:
        updated_identities = {(component.id, component.provider, component.service) for component in updated.components}
        same_components = {
            component.id
            for component in original.components
            if (component.id, component.provider, component.service) in updated_identities
        }
        by_component = defaults.get("components")
        retained = (
            {key: by_component[key] for key in same_components if key in by_component}
            if isinstance(by_component, dict)
            else {}
        )
        metadata[_WORKLOAD_DEFAULTS_METADATA] = {**defaults, "components": retained}
    return updated.model_copy(update={"metadata": metadata})


def assess_design(spec: ArchSpec, options: DesignOptions) -> ArchSpec:
    """Replace saved pricing and assess the proposed architecture."""
    invalid_quantities = has_invalid_pricing_quantities(spec)
    priced = spec.model_copy(update={"cost_estimate": None}) if invalid_quantities else _price_design(spec, options)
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
        "design_pricing": {
            "pricing_tier": options.pricing_tier,
            "workload_profile": options.workload_profile,
            "provider": options.provider,
        },
    }
    if options.workload_profile is not None:
        metadata["workload_profile"] = options.workload_profile
    return priced.model_copy(update={"metadata": metadata})


def _price_design(spec: ArchSpec, options: DesignOptions) -> ArchSpec:
    try:
        priced = CostEngine().price(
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
    if not (constraints.regions or constraints.data_residency or provider):
        return RequirementResult(name=name, status="unknown", reason="No region or provider requirement was supplied.")
    locations = deployment_locations(spec)
    if constraints.regions and any(region and region not in constraints.regions for _, region in locations):
        return RequirementResult(
            name=name, status="violated", reason="A declared region is outside the requested scope."
        )
    if provider and any(cloud.lower() != provider.lower() for cloud, _ in locations):
        return RequirementResult(
            name=name, status="violated", reason="A declared provider is outside the requested scope."
        )
    residency = _data_residency(locations, constraints.data_residency) if constraints.data_residency else None
    if residency is not None and residency.status != "met":
        return residency
    for cloud, region in locations:
        cloud = cloud.lower()
        if not isinstance(region, str) or not region.strip():
            return RequirementResult(name=name, status="unknown", reason="A required region was not declared.")
        if residency is not None and cloud == "gcp" and region in {"EU", "US"}:
            continue
        if cloud in REGION_MAP and region not in REGION_MAP[cloud]:
            if any(region in known for known in REGION_MAP.values()):
                return RequirementResult(
                    name=name, status="violated", reason="A declared region belongs to a different provider."
                )
            return RequirementResult(
                name=name, status="unknown", reason="The catalog has no region record for the declared provider."
            )
    return residency or RequirementResult(
        name=name, status="met", reason="The design's declared locations match the requested scope."
    )


def _data_residency(locations: list[tuple[str, str | None]], scopes: list[str]) -> RequirementResult:
    allowed = {scope.strip().lower() for scope in scopes}
    region_codes = {region for regions in REGION_MAP.values() for region in regions}
    unknown_scope = bool(allowed - region_codes - {"eu", "us"})
    unresolved = False
    for cloud, region in locations:
        cloud = cloud.lower()
        code = (region or "").lower()
        record = REGION_MAP.get(cloud, {}).get(code)
        if record is None and not (cloud == "gcp" and code in {"eu", "us"}):
            unresolved = True
            continue
        area = record[0].split("_", 1)[0] if record else code
        if code in allowed or area in allowed & {"eu", "us"}:
            continue
        if unknown_scope:
            unresolved = True
        else:
            return RequirementResult(
                name="region",
                status="violated",
                reason="A deployment location is outside the requested data residency.",
            )
    if unresolved:
        return RequirementResult(
            name="region", status="unknown", reason="The catalog cannot establish the requested data residency."
        )
    return RequirementResult(
        name="region", status="met", reason="The design's deployment locations match the requested data residency."
    )


def _has_explicit_single_zone(component: Component) -> bool:
    config = component.config
    if component.provider.lower() == "gcp" and component.service == "cloud_sql":
        try:
            availability = cloud_sql_availability(config)
        except ValueError:
            return False
        if availability is not None:
            return availability == "ZONAL"
    return config.get("multi_az") is False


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
        c.service in DATABASE_SERVICES and _has_explicit_single_zone(c) for c in spec.components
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
    if any(not result.passed or any(not check.passed for check in result.checks) for result in results):
        return RequirementResult(
            name=name, status="violated", reason="One or more selected design-control checks failed."
        )
    if len(results) != len(requested) or any(not result.checks for result in results):
        return RequirementResult(
            name=name, status="unknown", reason="One or more selected framework checks are unavailable."
        )
    return RequirementResult(name=name, status="met", reason="All selected design-control checks passed.")


def requirements_regressed(previous: ArchSpec, proposed: ArchSpec) -> bool:
    if previous.cost_estimate is not None and proposed.cost_estimate is None:
        return True
    before = {item["name"]: item for item in previous.metadata["requirements"]}
    for after in proposed.metadata["requirements"]:
        original = before[after["name"]]
        if after["status"] != original["status"] and after["status"] != "met":
            return True
        if after.get("overrun", 0) > original.get("overrun", 0):
            return True
    return False
