"""Rank cost corrections under one set of design requirements and pricing inputs."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from cloudwright.cost import CostEngine
from cloudwright.critique import CritiqueFinding, critique
from cloudwright.design_constraints import (
    DesignOptions,
    RequirementResult,
    assess_design,
    design_options,
    validate_design_pricing,
)
from cloudwright.spec import ArchSpec, Constraints, CostEstimate

CountField = Literal["count", "node_count", "num_nodes"]
_COUNT_FIELDS = ("count", "node_count", "num_nodes")


class DemandFloor(BaseModel):
    component_id: str
    field: CountField = "count"
    minimum: int = Field(strict=True, ge=0)


class CorrectionRequirements(BaseModel):
    budget_monthly: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    demand_floors: list[DemandFloor] = Field(default_factory=list)
    regions: list[str] = Field(default_factory=list)
    assume_zero_transfer: bool = False

    @model_validator(mode="after")
    def unique_demand_floors(self) -> CorrectionRequirements:
        if len({(floor.component_id, floor.field) for floor in self.demand_floors}) != len(self.demand_floors):
            raise ValueError("Specify each component's demand floor only once.")
        return self


class CorrectionOptions(CorrectionRequirements):
    compliance: list[str] = Field(default_factory=list)
    pricing_tier: Literal["on_demand", "reserved_1yr", "reserved_3yr", "spot"] = "on_demand"
    workload_profile: Literal["small", "medium", "large", "enterprise"] | None = None


class CorrectionFinding(BaseModel):
    code: str
    reason: str
    component: str | None = None


class CostedCorrection(BaseModel):
    id: str
    spec: ArchSpec
    status: Literal["eligible", "rejected"]
    monthly_total: float | None
    delta_monthly: float | None
    estimate: CostEstimate | None
    edit_count: int
    changes: list[dict]
    requirements: list[RequirementResult]
    rejected_because: list[CorrectionFinding]
    assumed_zero_connections: list[int]


class CorrectionReport(BaseModel):
    mode: Literal["corrections"] = "corrections"
    schema_version: Literal["1.0"] = "1.0"
    status: Literal["eligible", "no_eligible_candidates"]
    preferred_id: str | None
    inputs: CorrectionOptions
    constraints: Constraints
    catalog_digest: str
    catalog_date: str | None
    current: CostedCorrection
    candidates: list[CostedCorrection]


def _policy_scope(original: ArchSpec, options: CorrectionOptions) -> Constraints:
    declared = original.constraints or Constraints()
    budgets = [limit for limit in (declared.budget_monthly, options.budget_monthly) if limit is not None]
    regions = set(declared.regions) or set(options.regions)
    if declared.regions and options.regions:
        regions &= set(options.regions)
        if not regions:
            raise ValueError("Requested regions do not overlap the architecture's required regions.")
    aliases = {"soc 2": "soc2", "pci_dss": "pci-dss", "pci dss": "pci-dss"}
    frameworks = (name.strip().lower() for name in [*declared.compliance, *options.compliance])
    return declared.model_copy(
        update={
            "budget_monthly": min(budgets) if budgets else None,
            "regions": sorted(regions),
            "compliance": sorted({aliases.get(name, name) for name in frameworks}),
        }
    )


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _resize(spec: ArchSpec, changes: Mapping[tuple[str, str], int]) -> ArchSpec:
    components = []
    for component in spec.components:
        edits = {key: value for (subject, key), value in changes.items() if subject == component.id}
        components.append(
            component.model_copy(update={"config": {**component.config, **edits}}) if edits else component
        )
    return spec.model_copy(update={"components": components})


def _generate(original: ArchSpec, baseline: ArchSpec | None, floors: dict[tuple[str, str], int]) -> dict[str, ArchSpec]:
    previous = {component.id: component for component in baseline.components} if baseline else {}
    generated = {}
    smallest: dict[tuple[str, str], int] = {}
    for component in original.components:
        prior = previous.get(component.id)
        same_service = prior is not None and (prior.provider, prior.service) == (component.provider, component.service)
        for field in _COUNT_FIELDS:
            current = _count(component.config.get(field))
            if current is None:
                continue
            key = (component.id, field)
            historical = _count(prior.config.get(field)) if same_service and prior is not None else None
            values = sorted({count for count in (historical, floors.get(key)) if count is not None and count < current})
            for value in values:
                generated[f"resize:{component.id}:{field}:{value}"] = _resize(original, {key: value})
            if values:
                feasible = [value for value in values if key in floors and value >= floors[key]]
                smallest[key] = min(feasible or values)
    if len(smallest) > 1:
        generated["resize:combined"] = _resize(original, smallest)
    return generated


def _requirements_blockers(
    checks: list[RequirementResult], constraints: Constraints, total: float | None
) -> list[CorrectionFinding]:
    blockers = []
    if total is None:
        blockers.append(CorrectionFinding(code="price_unknown", reason="Current pricing omits resources or transfers."))
    for check in checks:
        if check.name == "budget" and check.status == "unknown" and total is None:
            continue
        required = (check.name == "budget" and constraints.budget_monthly is not None) or (
            check.name == "region" and bool(constraints.regions)
        )
        if (required and check.status != "met") or (check.name == "availability" and check.status == "violated"):
            blockers.append(CorrectionFinding(code=f"{check.name}_{check.status}", reason=check.reason))
        elif check.name == "policy" and check.status == "unknown" and constraints.compliance:
            blockers.append(CorrectionFinding(code="policy_unknown", reason=check.reason))
    return blockers


def _demand_blockers(
    original: ArchSpec, proposed: ArchSpec, floors: dict[tuple[str, str], int]
) -> list[CorrectionFinding]:
    blockers = []
    original_components = {component.id: component for component in original.components}
    proposed_components = {component.id: component for component in proposed.components}
    for (identifier, field), minimum in sorted(floors.items()):
        component = proposed_components.get(identifier)
        demand = _count(component.config.get(field)) if component else None
        original_component = original_components.get(identifier)
        if demand is None:
            blockers.append(
                CorrectionFinding(
                    code="demand_unknown", component=identifier, reason=f"Declare an integer {field} to prove demand."
                )
            )
        elif demand < minimum:
            blockers.append(
                CorrectionFinding(
                    code="demand_below_floor",
                    component=identifier,
                    reason=f"{field} {demand} is below the demand floor of {minimum}.",
                )
            )
        elif original_component and (component.provider, component.service) != (
            original_component.provider,
            original_component.service,
        ):
            blockers.append(
                CorrectionFinding(
                    code="demand_scope_changed",
                    component=identifier,
                    reason="The demand floor applies to the original provider and service.",
                )
            )
    for identifier, component in original_components.items():
        candidate = proposed_components.get(identifier)
        for field in _COUNT_FIELDS:
            old = _count(component.config.get(field))
            new = _count(candidate.config.get(field)) if candidate else None
            if old is not None and (new is None or new < old) and (identifier, field) not in floors:
                blockers.append(
                    CorrectionFinding(
                        code="demand_floor_missing",
                        component=identifier,
                        reason=f"Supply a demand floor before reducing or removing {field}.",
                    )
                )
    return blockers


def _control_blockers(before: list[CritiqueFinding], after: list[CritiqueFinding]) -> list[CorrectionFinding]:
    from cloudwright.change_review import compare_findings

    blockers = []
    for change in compare_findings(before, after):
        result = change.after
        if result and (
            change.introduced_blocker or (change.disposition == "worsened" and result.severity in ("high", "critical"))
        ):
            blockers.append(
                CorrectionFinding(
                    code="blocking_finding_regression",
                    component=result.component,
                    reason=f"{result.rule_id or result.code} is {change.disposition} at {result.severity} severity.",
                )
            )
    return blockers


def _price(
    spec: ArchSpec, options: CorrectionOptions, pricing: DesignOptions, engine: CostEngine
) -> tuple[ArchSpec, list[int], float | None, list[RequirementResult]]:
    assumed = [
        index
        for index, edge in enumerate(spec.connections)
        if options.assume_zero_transfer and edge.estimated_monthly_gb is None
    ]
    if assumed:
        edges = [
            edge.model_copy(update={"estimated_monthly_gb": 0}) if edge.estimated_monthly_gb is None else edge
            for edge in spec.connections
        ]
        spec = spec.model_copy(update={"connections": edges})
    assessed = assess_design(spec, pricing, engine=engine)
    quote = assessed.cost_estimate
    total = (
        quote.monthly_total
        if quote
        and math.isfinite(quote.monthly_total)
        and not quote.unpriced_components
        and not quote.omitted_transfer_connections
        else None
    )
    checks = [RequirementResult.model_validate(row) for row in assessed.metadata["requirements"]]
    return assessed, assumed, total, checks


def _findings(spec: ArchSpec, constraints: Constraints) -> list[CritiqueFinding] | None:
    try:
        return critique(spec, compliance=constraints.compliance).findings
    except (ArithmeticError, TypeError, ValueError):
        return None


def compare_corrections(
    spec: ArchSpec,
    options: CorrectionOptions | None = None,
    *,
    baseline: ArchSpec | None = None,
    candidates: Mapping[str, ArchSpec] | None = None,
    engine: CostEngine | None = None,
    candidate_limit: int | None = None,
    pricing: DesignOptions | None = None,
) -> CorrectionReport:
    """Price current and edited designs using explicit pricing when supplied.

    Paired reviews use the requested tier and profile for both designs.
    A standalone comparison can inherit the design's workload profile.
    """
    from cloudwright.change_review import _structure

    options = options or CorrectionOptions()
    constraints = _policy_scope(spec, options)
    if pricing is None:
        if baseline is not None or "workload_profile" in options.model_fields_set:
            pricing = DesignOptions(pricing_tier=options.pricing_tier, workload_profile=options.workload_profile)
        else:
            pricing = design_options(spec, pricing_tier=options.pricing_tier)
    validate_design_pricing(pricing.pricing_tier, pricing.workload_profile)
    options = options.model_copy(
        update={"pricing_tier": pricing.pricing_tier, "workload_profile": pricing.workload_profile}
    )
    engine = engine or CostEngine()
    floors = {(floor.component_id, floor.field): floor.minimum for floor in options.demand_floors}
    original = spec.model_copy(
        deep=True, update={"constraints": constraints, "cost_estimate": None, "alternatives": []}
    )

    def evaluate(identifier: str, candidate: ArchSpec) -> CostedCorrection:
        raw = candidate.model_copy(
            deep=True, update={"constraints": constraints, "cost_estimate": None, "alternatives": []}
        )
        priced, assumed, total, checks = (
            original_price if identifier == "current" else _price(raw, options, pricing, engine)
        )
        findings = original_findings if identifier == "current" else _findings(priced, constraints)
        edits = _structure(original, raw)
        blockers = _requirements_blockers(checks, constraints, total) + _demand_blockers(original, raw, floors)
        if original_findings is None or findings is None:
            blockers.append(
                CorrectionFinding(
                    code="control_evidence_unknown", reason="The control comparison could not be evaluated."
                )
            )
        else:
            blockers.extend(_control_blockers(original_findings, findings))
        return CostedCorrection(
            id=identifier,
            spec=raw,
            status="rejected" if blockers else "eligible",
            monthly_total=total,
            delta_monthly=round(total - original_total, 2)
            if total is not None and original_total is not None
            else None,
            estimate=priced.cost_estimate,
            edit_count=len(edits),
            changes=[item.model_dump(mode="json") for item in edits],
            requirements=checks,
            rejected_because=blockers,
            assumed_zero_connections=assumed,
        )

    choices = _generate(original, baseline, floors)
    for identifier, candidate in (candidates or {}).items():
        choices[f"edited:{identifier}"] = candidate
    if candidate_limit is not None and len(choices) > candidate_limit:
        raise ValueError(f"Limit this review to {candidate_limit} generated and edited corrections.")
    with engine.catalog.read_snapshot() as catalog_digest:
        catalog_date = engine.catalog.get_catalog_refresh_date()
        original_price = _price(original, options, pricing, engine)
        original_findings = _findings(original_price[0], constraints)
        original_total = original_price[2]
        current = evaluate("current", original)
        results = sorted(
            (evaluate(identifier, candidate) for identifier, candidate in choices.items()),
            key=lambda row: (
                row.status != "eligible",
                row.edit_count,
                row.monthly_total if row.monthly_total is not None else math.inf,
                row.id,
            ),
        )
    preferred = next((row.id for row in results if row.status == "eligible"), None)
    return CorrectionReport(
        status="eligible" if preferred else "no_eligible_candidates",
        preferred_id=preferred,
        inputs=options,
        constraints=constraints,
        catalog_digest=catalog_digest,
        catalog_date=catalog_date,
        current=current,
        candidates=results,
    )
