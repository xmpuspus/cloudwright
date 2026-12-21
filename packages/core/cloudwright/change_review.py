"""Compare architecture revisions under a shared pricing and review policy."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
from collections import Counter, defaultdict
from datetime import UTC, datetime
from itertools import zip_longest
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from cloudwright import __version__
from cloudwright.calm import CalmValidation
from cloudwright.calm_review import CalmReviewInputs
from cloudwright.calm_review import assess as assess_calm
from cloudwright.cost import CostEngine, has_invalid_pricing_quantities
from cloudwright.critique import CritiqueFinding, CritiqueReport
from cloudwright.design_constraints import design_options
from cloudwright.spec import ArchSpec, ComponentCost, CostEstimate
from cloudwright.terraform_plan import TerraformPlanReview
from cloudwright.validator import connection_review_scope

log = logging.getLogger(__name__)
_SEVERITY = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}
_FRAMEWORKS = {"soc2": "SOC 2", "hipaa": "HIPAA", "pci-dss": "PCI-DSS", "fedramp": "FedRAMP Moderate", "gdpr": "GDPR"}
_MISSING = object()
_PRICING_ERRORS = (OSError, TypeError, ValueError, ArithmeticError, sqlite3.Error, RuntimeError)
Scope = Literal["spec", "component", "boundary", "connection"]
Decision = Literal["advisory", "satisfied", "violated", "missing-evidence"]
DeltaBasis = Literal["monthly-total", "priced-subtotal"]
_SKU_KEYS = frozenset({"instance_type", "machine_type", "vm_size", "instance_class", "node_type"})
_TIER_SKU_SERVICES = frozenset({"rds", "aurora", "cloud_sql", "azure_sql", "elasticache", "memorystore", "azure_cache"})


class InvalidReviewPricing(ValueError):
    """A current quote needs valid configuration values."""


class ChangeReviewOptions(BaseModel):
    compliance: list[str] | None = None
    well_architected: bool = False
    pricing_tier: Literal["on_demand", "reserved_1yr", "reserved_3yr", "spot"] = "on_demand"
    workload_profile: Literal["small", "medium", "large", "enterprise"] | None = None
    saved: bool = False
    requirements: list[Literal["no-introduced-blockers", "preview", "calm-pattern"]] = Field(default_factory=list)
    calm: bool = False

    @field_validator("compliance")
    @classmethod
    def normalize_frameworks(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        aliases = {"soc 2": "soc2", "pci_dss": "pci-dss", "pci dss": "pci-dss"}
        names = [item.strip().lower() for item in value]
        frameworks = {aliases.get(name, name) for name in names}
        if frameworks - _FRAMEWORKS.keys():
            raise ValueError("Unsupported compliance framework.")
        return sorted(frameworks)

    @field_validator("requirements")
    @classmethod
    def normalize_requirements(cls, value: list[str]) -> list[str]:
        return sorted(set(value))

    @model_validator(mode="after")
    def check_saved_options(self) -> ChangeReviewOptions:
        if self.saved and (self.pricing_tier != "on_demand" or self.workload_profile is not None):
            raise ValueError("Saved quotes cannot be combined with a different pricing tier or workload profile.")
        return self


def validate_review_pricing(base: ArchSpec | None, head: ArchSpec, *, saved: bool) -> None:
    """Validate caller input for a current quote before accessing the catalog."""
    if saved:
        return
    for spec in (base, head):
        if spec is None:
            continue
        if has_invalid_pricing_quantities(spec):
            raise InvalidReviewPricing("Pricing quantities must be finite and non-negative.")
        for component in spec.components:
            keys = _SKU_KEYS | {"tier"} if component.service in _TIER_SKU_SERVICES else _SKU_KEYS
            if (component.provider or spec.provider) == "azure" and component.service == "virtual_machines":
                keys = keys | {"size"}
            if any(
                value is not None and not isinstance(value, str)
                for key, value in component.config.items()
                if key in keys
            ):
                raise InvalidReviewPricing("Pricing SKU values must be text.")


class Revision(BaseModel):
    spec_hash: str
    git_sha: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    region: str


class ChangedField(BaseModel):
    scope: Scope
    subject: str
    path: list[str]
    operation: Literal["added", "removed", "updated"]
    before: Any = None
    after: Any = None


class FindingChange(BaseModel):
    id: str
    disposition: Literal["existing", "introduced", "resolved", "worsened", "improved", "unknown"]
    before: CritiqueFinding | None = None
    after: CritiqueFinding | None = None
    introduced_blocker: bool = False


class ReviewPrice(BaseModel):
    status: Literal["estimated", "saved", "partial", "missing", "failed"]
    reason: str | None = None
    region: str
    monthly_total: float | None = None
    priced_subtotal: float | None = None
    currency: str | None = None
    breakdown: list[ComponentCost] = Field(default_factory=list)
    data_transfer_monthly: float | None = None
    pricing_confidence: str | None = None
    prices_as_of: str | None = None
    unpriced_components: list[str] = Field(default_factory=list)
    omitted_transfer_connections: list[int] = Field(default_factory=list)
    omitted_transfer_scope_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    defaulted_transfer_connections: list[int] = Field(default_factory=list)


class ReviewCosts(BaseModel):
    base: ReviewPrice | None = None
    head: ReviewPrice
    delta_monthly: float | None = None
    delta_basis: DeltaBasis | None = None

    @property
    def pricing_failed(self) -> bool:
        return self.head.status == "failed" or (self.base is not None and self.base.status == "failed")


class ReviewCheck(BaseModel):
    name: str
    status: Literal["passed", "failed", "partial", "unavailable", "skipped"]
    reason: str
    version: str = __version__


class ChangeReview(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    tool_version: str = __version__
    generated_at: datetime
    fingerprint: str
    base: Revision | None = None
    head: Revision
    catalog_digest: str | None = None
    catalog_date: str | None = None
    policy_digest: str
    pricing_inputs: ChangeReviewOptions
    checks: list[ReviewCheck]
    cost: ReviewCosts
    changes: list[ChangedField]
    findings: list[FindingChange]
    introduced_blockers: int | None
    decision: Decision
    calm: CalmValidation | None = None
    terraform_plan: TerraformPlanReview | None = None

    def summary_line(self, *, include_calm_diagnostics: bool = True) -> str:
        if self.base is None:
            summary = "Baseline unavailable. Current analysis only."
        else:
            delta = self.cost.delta_monthly
            price = f"{delta:+,.2f} {self.cost.head.currency}/month" if delta is not None else "monthly change unknown"
            if self.cost.delta_basis == "priced-subtotal":
                price += " in priced subtotals"
            summary = f"{len(self.changes)} changes. {price}. {self.introduced_blockers} introduced blocking findings."
        if self.calm:
            summary += f" CALM schema {self.calm.schema.state}. Approved pattern {self.calm.pattern.state}."
            if self.decision != "advisory":
                summary += f" Policy {self.decision}."
            if include_calm_diagnostics:
                for diagnostic in self.calm.pattern.diagnostics:
                    summary += (
                        f" {diagnostic.subject}: expected {' → '.join(diagnostic.expected)}, "
                        f"observed {' → '.join(diagnostic.actual)}."
                    )
        return summary


class TerraformOnlyReview(BaseModel):
    """Preview evidence for a change outside the architecture spec."""

    schema_version: Literal["1.0"] = "1.0"
    tool_version: str = __version__
    fingerprint: str
    head_sha: str | None
    terraform_plan: TerraformPlanReview
    checks: list[ReviewCheck]
    decision: Decision

    def summary_line(self) -> str:
        preview = self.checks[0]
        return f"Terraform preview: {preview.status}. {preview.reason}"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _normalized_spec(spec: ArchSpec) -> dict:
    payload = spec.model_dump(mode="json", exclude={"cost_estimate", "alternatives"})
    if spec.cost_estimate is not None:
        payload["cost_estimate"] = spec.cost_estimate.model_dump(mode="json", exclude={"as_of", "estimated_on"})
    alternatives = []
    for alternative in spec.alternatives:
        item = alternative.model_dump(mode="json", exclude={"spec"})
        item["spec"] = _normalized_spec(alternative.spec) if alternative.spec else None
        alternatives.append(item)
    payload["alternatives"] = alternatives
    return payload


def _revision(spec: ArchSpec, git_sha: str | None) -> Revision:
    return Revision(spec_hash=_digest(_normalized_spec(spec)), git_sha=git_sha, region=spec.region or "us-east-1")


def _field_changes(scope: Scope, subject: str, path: list[str], before: Any, after: Any) -> list[ChangedField]:
    if isinstance(before, dict) and isinstance(after, dict):
        return [
            change
            for key in sorted(before.keys() | after.keys())
            for change in _field_changes(
                scope, subject, [*path, key], before.get(key, _MISSING), after.get(key, _MISSING)
            )
        ]
    if isinstance(before, list) and isinstance(after, list):
        return [
            change
            for index, (old, new) in enumerate(zip_longest(before, after, fillvalue=_MISSING))
            for change in _field_changes(scope, subject, [*path, str(index)], old, new)
        ]
    if before is not _MISSING and after is not _MISSING and _canonical(before) == _canonical(after):
        return []
    operation = "added" if before is _MISSING else "removed" if after is _MISSING else "updated"
    return [
        ChangedField(
            scope=scope,
            subject=subject,
            path=path or ["architecture"],
            operation=operation,
            before=None if before is _MISSING else before,
            after=None if after is _MISSING else after,
        )
    ]


def _connection_groups(spec: ArchSpec) -> dict[tuple[str, str], Counter]:
    groups = defaultdict(Counter)
    for edge in spec.connections:
        groups[edge.source, edge.target][_canonical(edge.model_dump(mode="json"))] += 1
    return groups


def _structure(base: ArchSpec, head: ArchSpec) -> list[ChangedField]:
    fields = {"name", "provider", "region", "constraints"}
    changes = _field_changes(
        "spec",
        "architecture",
        [],
        base.model_dump(include=fields, mode="json"),
        head.model_dump(include=fields, mode="json"),
    )
    exported_metadata = {"gcp_project", "gcp_region", "modules"}
    base_metadata = base.model_dump(include={"metadata"}, mode="json")["metadata"]
    head_metadata = head.model_dump(include={"metadata"}, mode="json")["metadata"]
    changes.extend(
        _field_changes(
            "spec",
            "architecture",
            ["metadata"],
            {key: base_metadata[key] for key in exported_metadata & base_metadata.keys()},
            {key: head_metadata[key] for key in exported_metadata & head_metadata.keys()},
        )
    )
    for scope, before, after in (
        ("component", base.components, head.components),
        ("boundary", base.boundaries, head.boundaries),
    ):
        old = {item.id: item.model_dump(mode="json") for item in before}
        new = {item.id: item.model_dump(mode="json") for item in after}
        if len(old) != len(before) or len(new) != len(after):
            raise ValueError(f"Duplicate {scope} IDs prevent comparison.")
        for subject in sorted(old.keys() | new.keys()):
            changes.extend(
                _field_changes(scope, subject, [subject], old.get(subject, _MISSING), new.get(subject, _MISSING))
            )

    old_edges, new_edges = _connection_groups(base), _connection_groups(head)
    for source, target in sorted(old_edges.keys() | new_edges.keys()):
        key = (source, target)
        old, new = old_edges.get(key, Counter()), new_edges.get(key, Counter())
        before, after = sorted((old - new).elements()), sorted((new - old).elements())
        subject = f"{source}→{target}"
        if len(before) == len(after) == 1:
            changes.extend(
                _field_changes("connection", subject, [subject], json.loads(before[0]), json.loads(after[0]))
            )
        else:
            for index, edge in enumerate(before, start=1):
                changes.extend(_field_changes("connection", subject, [subject, str(index)], json.loads(edge), _MISSING))
            for index, edge in enumerate(after, start=len(before) + 1):
                changes.extend(_field_changes("connection", subject, [subject, str(index)], _MISSING, json.loads(edge)))
    return changes


def _finding_groups(findings: list[CritiqueFinding]) -> dict[tuple[str, str, str, str], list[CritiqueFinding]]:
    groups = defaultdict(list)
    for finding in findings:
        if finding.connection is not None:
            scope, subject = "connection", _canonical(finding.connection)
        elif finding.component:
            scope, subject = "component", finding.component
        elif finding.region_provider:
            scope, subject = "region", finding.region_provider
        else:
            scope, subject = "architecture", ""
        groups[finding.source, finding.rule_id or finding.code, scope, subject].append(finding)
    return groups


def _rank(finding: CritiqueFinding | None) -> int:
    return _SEVERITY.get(finding.severity, 0) if finding else -1


def _disposition(base_known: bool, before: CritiqueFinding | None, after: CritiqueFinding | None):
    if not base_known:
        return "unknown"
    if before is None:
        return "introduced"
    if after is None:
        return "resolved"
    if _rank(before) < _rank(after):
        return "worsened"
    if _rank(before) > _rank(after):
        return "improved"
    return "existing"


def compare_findings(
    base: list[CritiqueFinding] | None,
    head: list[CritiqueFinding],
    *,
    missing_validators: frozenset[str] = frozenset(),
) -> list[FindingChange]:
    """Match occurrences by rule and subject, pairing equal severities first."""
    old, new = _finding_groups(base or []), _finding_groups(head)
    changes = []
    for key in sorted(old.keys() | new.keys()):
        before, after = list(old[key]), list(new[key])
        same = []
        for item in list(before):
            matching = next((other for other in after if other.severity == item.severity), None)
            if matching is not None:
                same.append((item, matching))
                before.remove(item)
                after.remove(matching)
        pairs = [
            *same,
            *zip_longest(sorted(before, key=_rank, reverse=True), sorted(after, key=_rank, reverse=True)),
        ]
        pairs.sort(key=lambda pair: (-_rank(pair[1]), -_rank(pair[0])))
        for occurrence, (prior, current) in enumerate(pairs):
            finding = current or prior
            comparable = base is not None and (
                finding.source != "validator" or finding.code.split(":", 1)[0] not in missing_validators
            )
            changes.append(
                FindingChange(
                    id=_digest([*key, occurrence])[:20],
                    disposition=_disposition(comparable, prior, current),
                    before=prior,
                    after=current,
                    introduced_blocker=comparable and _rank(prior) < _SEVERITY["high"] <= _rank(current),
                )
            )
    return sorted(
        changes, key=lambda item: (not item.introduced_blocker, -max(_rank(item.before), _rank(item.after)), item.id)
    )


def _failed_price(spec: ArchSpec, reason: str) -> tuple[ArchSpec, ReviewPrice]:
    return spec.model_copy(update={"cost_estimate": None}), ReviewPrice(
        status="failed", region=spec.region or "us-east-1", reason=reason
    )


def _price(spec: ArchSpec, options: ChangeReviewOptions, engine: CostEngine | None) -> tuple[ArchSpec, ReviewPrice]:
    region = spec.region or "us-east-1"
    if not options.saved and engine is None:
        return _failed_price(spec, "The pricing catalog was unavailable.")
    try:
        estimate = (
            spec.cost_estimate
            if options.saved
            else engine.estimate(
                spec, pricing_tier=options.pricing_tier, workload_profile=options.workload_profile, require_known=True
            )
        )
    except _PRICING_ERRORS as exc:
        log.warning("Review pricing failed (%s)", type(exc).__name__)
        return _failed_price(spec, "Pricing inputs could not be evaluated.")
    if estimate is None:
        return spec, ReviewPrice(status="missing", region=region, reason="No saved quote in this revision.")
    if not math.isfinite(estimate.monthly_total) or not math.isfinite(estimate.data_transfer_monthly):
        return _failed_price(spec, "The priced total is outside the supported range.")
    return spec.model_copy(update={"cost_estimate": estimate}), _price_details(spec, estimate, options.saved)


def _price_details(spec: ArchSpec, estimate: CostEstimate, saved: bool) -> ReviewPrice:
    partial = bool(estimate.unpriced_components or estimate.omitted_transfer_connections)
    return ReviewPrice(
        status="partial" if partial else "saved" if saved else "estimated",
        region=estimate.region,
        monthly_total=None if partial else estimate.monthly_total,
        priced_subtotal=estimate.monthly_total,
        currency=estimate.currency,
        breakdown=estimate.breakdown,
        data_transfer_monthly=estimate.data_transfer_monthly,
        pricing_confidence=estimate.pricing_confidence,
        prices_as_of=estimate.prices_as_of,
        unpriced_components=estimate.unpriced_components,
        omitted_transfer_connections=estimate.omitted_transfer_connections,
        omitted_transfer_scope_sha256=_omitted_transfer_scope_digest(spec, estimate.omitted_transfer_connections),
        defaulted_transfer_connections=estimate.defaulted_transfer_connections,
    )


def _omitted_transfer_scope_digest(spec: ArchSpec, omitted: list[int]) -> str | None:
    if any(index < 0 or index >= len(spec.connections) for index in omitted):
        return None
    components = {component.id: component for component in spec.components}
    exposure: Counter = Counter()
    for index in omitted:
        connection = spec.connections[index]
        source = components.get(connection.source)
        target = components.get(connection.target)
        if source is None or target is None:
            return None
        terms = (
            (source.provider or spec.provider).lower(),
            source.service,
            (target.provider or spec.provider).lower(),
            _canonical(connection.model_dump(mode="json", exclude={"estimated_monthly_gb", "label"})),
        )
        exposure[terms] += 1
    return _digest(sorted(exposure.items()))


def _saved_pricing_inputs(spec: ArchSpec) -> tuple[object, object]:
    estimate = spec.cost_estimate
    if estimate is not None and estimate.pricing_tier is not None:
        return estimate.pricing_tier, estimate.workload_profile
    previous = spec.metadata.get("design_pricing")
    hints = previous if isinstance(previous, dict) else {}
    profile = estimate.workload_profile if estimate is not None else None
    return hints.get("pricing_tier"), profile if profile is not None else hints.get("workload_profile")


def _paired_cost(
    base_spec: ArchSpec | None, head_spec: ArchSpec, base: ReviewPrice | None, head: ReviewPrice, *, saved: bool
) -> ReviewCosts:
    delta = None
    basis: DeltaBasis | None = None
    if (
        base_spec
        and base
        and base.priced_subtotal is not None
        and head.priced_subtotal is not None
        and not (base.unpriced_components or head.unpriced_components)
    ):
        same_assumptions = not saved or _saved_pricing_inputs(base_spec) == _saved_pricing_inputs(head_spec)
        if (
            same_assumptions
            and base.currency == head.currency
            and base.omitted_transfer_scope_sha256 is not None
            and base.omitted_transfer_scope_sha256 == head.omitted_transfer_scope_sha256
        ):
            delta = round(head.priced_subtotal - base.priced_subtotal, 2)
            basis = "priced-subtotal" if base.omitted_transfer_connections else "monthly-total"
    return ReviewCosts(base=base, head=head, delta_monthly=delta, delta_basis=basis)


def _decision(
    options: ChangeReviewOptions,
    introduced: int | None,
    preview: ReviewCheck,
    *,
    costs: ReviewCosts | None = None,
    controls: ReviewCheck | None = None,
    calm: CalmValidation | None = None,
) -> Decision:
    if not options.requirements:
        return "advisory"
    blockers_required = "no-introduced-blockers" in options.requirements
    pattern_required = "calm-pattern" in options.requirements
    if (blockers_required and introduced) or (pattern_required and calm and calm.pattern.state == "failed"):
        return "violated"
    if (
        ("preview" in options.requirements and preview.status != "passed")
        or (blockers_required and introduced is None)
        or (costs is not None and costs.pricing_failed)
        or (controls is not None and controls.status == "unavailable")
        or (pattern_required and (calm is None or calm.pattern.state != "passed"))
    ):
        return "missing-evidence"
    return "satisfied"


def _compliance_check(
    options: ChangeReviewOptions, base: CritiqueReport | None, head: CritiqueReport
) -> tuple[ReviewCheck, frozenset[str]]:
    expected = {_FRAMEWORKS[name] for name in options.compliance or []}
    if options.well_architected:
        expected.add("Well-Architected")
    if not expected:
        return ReviewCheck(
            name="compliance", status="skipped", reason="No compliance validators were selected."
        ), frozenset()

    missing = expected - head.assessed_validators
    if base is not None:
        missing |= expected - base.assessed_validators
    if missing:
        reason = f"Validator evidence missing from a reviewed revision: {', '.join(sorted(missing))}."
        return ReviewCheck(name="compliance", status="unavailable", reason=reason), frozenset(missing)
    check = ReviewCheck(
        name="compliance", status="passed", reason="Selected validators evaluated the supplied revisions."
    )
    return check, frozenset()


def _preview_check(plan: TerraformPlanReview | None, head_sha: str | None) -> ReviewCheck:
    if plan is None or plan.status == "missing":
        reason = plan.reason if plan else None
        return ReviewCheck(name="preview", status="skipped", reason=reason or "No preview evidence was supplied.")
    if plan.status == "invalid":
        return ReviewCheck(name="preview", status="failed", reason=plan.reason or "Invalid Terraform plan evidence.")
    if plan.status == "partial":
        return ReviewCheck(
            name="preview", status="partial", reason=plan.reason or "Incomplete Terraform plan evidence."
        )
    if plan.status != "complete":
        return ReviewCheck(name="preview", status="unavailable", reason=plan.reason or "Preview evidence unavailable.")
    if (
        not head_sha
        or not plan.digest
        or not plan.producer_version
        or plan.revision_status != "matched"
        or plan.source_revision != head_sha
    ):
        return ReviewCheck(
            name="preview", status="unavailable", reason="The Terraform plan has no verified head revision."
        )
    return ReviewCheck(name="preview", status="passed", reason="The saved Terraform plan covers the reviewed revision.")


def review_plan_only(
    plan: TerraformPlanReview, options: ChangeReviewOptions, *, head_git_sha: str | None
) -> TerraformOnlyReview:
    preview = _preview_check(plan, head_git_sha)
    return TerraformOnlyReview(
        fingerprint=_digest([head_git_sha, plan.model_dump(), options.requirements, __version__]),
        head_sha=head_git_sha,
        terraform_plan=plan,
        checks=[preview],
        decision=_decision(options, None, preview),
    )


def _checks(
    base_known: bool, costs: ReviewCosts, controls: ReviewCheck, preview: ReviewCheck, calm: CalmValidation | None
) -> list[ReviewCheck]:
    if costs.pricing_failed:
        pricing = ReviewCheck(name="pricing", status="failed", reason="At least one pricing calculation failed.")
    elif costs.delta_monthly is None:
        pricing = ReviewCheck(name="pricing", status="partial", reason="Comparable priced totals are unavailable.")
    elif costs.delta_basis == "priced-subtotal":
        pricing = ReviewCheck(
            name="pricing", status="partial", reason="Comparable priced subtotals exclude transfer charges."
        )
    else:
        pricing = ReviewCheck(name="pricing", status="passed", reason="Both revisions have comparable priced totals.")
    checks = [
        ReviewCheck(
            name="comparison",
            status="passed" if base_known else "unavailable",
            reason="Both architecture revisions loaded." if base_known else "Baseline was not supplied.",
        ),
        pricing,
        ReviewCheck(
            name="findings",
            status="passed" if base_known and controls.status != "unavailable" else "partial",
            reason=(
                "Rule occurrences compared."
                if base_known and controls.status != "unavailable"
                else "Finding comparison has incomplete evidence."
            ),
        ),
        controls,
        preview,
    ]
    if calm is None:
        checks.append(ReviewCheck(name="pattern", status="skipped", reason="No pattern evidence was supplied."))
    else:
        for name, result in (("calm-schema", calm.schema), ("pattern", calm.pattern)):
            checks.append(
                ReviewCheck(
                    name=name,
                    status="unavailable" if result.state == "error" else result.state,
                    reason=result.reason,
                    version=calm.validator_version or __version__,
                )
            )
    return checks


def review_change(
    base: ArchSpec | None,
    head: ArchSpec,
    options: ChangeReviewOptions | None = None,
    *,
    base_git_sha: str | None = None,
    head_git_sha: str | None = None,
    terraform_plan: TerraformPlanReview | None = None,
    engine: CostEngine | None = None,
    calm_inputs: CalmReviewInputs | None = None,
) -> ChangeReview:
    """Create paired evidence and leave the two source documents unchanged."""
    from cloudwright.critique import critique

    options = options or ChangeReviewOptions()
    if not options.saved and options.workload_profile is None:
        workload = design_options(head).workload_profile
        if workload is not None:
            options = options.model_copy(update={"workload_profile": workload})
    if not options.compliance or "no-introduced-blockers" in options.requirements:
        options = ChangeReviewOptions.model_validate(
            {
                **options.model_dump(),
                "compliance": [
                    *(options.compliance or []),
                    *(
                        framework
                        for revision in (base, head)
                        if revision and revision.constraints
                        for framework in revision.constraints.compliance
                    ),
                ],
            }
        )
    base_revision, head_revision = _revision(base, base_git_sha) if base else None, _revision(head, head_git_sha)
    catalog_digest, catalog_date = None, None
    try:
        if options.saved:
            base_priced, base_cost = _price(base, options, None) if base else (None, None)
            head_priced, head_cost = _price(head, options, None)
        else:
            engine = engine or CostEngine()
            with engine.catalog.read_snapshot() as catalog_digest:
                catalog_date = engine.catalog.get_catalog_refresh_date()
                base_priced, base_cost = _price(base, options, engine) if base else (None, None)
                head_priced, head_cost = _price(head, options, engine)
    except _PRICING_ERRORS as exc:
        log.warning("Review catalog unavailable (%s)", type(exc).__name__)
        catalog_digest, catalog_date = None, None
        base_priced, base_cost = _price(base, options, None) if base else (None, None)
        head_priced, head_cost = _price(head, options, None)
    critique_options = {
        "compliance": options.compliance,
        "well_architected": options.well_architected,
        "connection_scope": connection_review_scope(head, base),
    }
    base_critique = critique(base_priced, **critique_options) if base_priced else None
    head_critique = critique(head_priced, **critique_options)
    controls, missing_validators = _compliance_check(options, base_critique, head_critique)
    findings = compare_findings(
        base_critique.findings if base_critique else None, head_critique.findings, missing_validators=missing_validators
    )
    introduced = sum(row.introduced_blocker for row in findings) if base else None
    calm = None
    calm_identity: dict = {}
    if options.calm or "calm-pattern" in options.requirements or calm_inputs is not None:
        calm, calm_identity = assess_calm(head, calm_inputs)
    policy_inputs = options.model_dump(include={"compliance", "well_architected", "requirements"})
    if calm:
        policy_inputs["calm"] = {"schema_digest": calm.schema_digest, **calm_identity}
    policy_digest = _digest(policy_inputs)
    costs = _paired_cost(base, head, base_cost, head_cost, saved=options.saved)
    preview = _preview_check(terraform_plan, head_git_sha)
    return ChangeReview(
        generated_at=datetime.now(UTC),
        fingerprint=_digest(
            [
                base_revision.model_dump() if base_revision else None,
                head_revision.model_dump(),
                options.model_dump(),
                catalog_digest,
                catalog_date,
                policy_digest,
                __version__,
                "1.0",
                calm.as_dict() if calm else None,
                *([terraform_plan.model_dump()] if terraform_plan is not None else []),
            ]
        ),
        base=base_revision,
        head=head_revision,
        catalog_digest=catalog_digest,
        catalog_date=catalog_date,
        policy_digest=policy_digest,
        pricing_inputs=options,
        checks=_checks(base is not None, costs, controls, preview, calm),
        cost=costs,
        changes=_structure(base, head) if base else [],
        findings=findings,
        introduced_blockers=introduced,
        decision=_decision(options, introduced, preview, costs=costs, controls=controls, calm=calm),
        calm=calm,
        terraform_plan=terraform_plan,
    )
