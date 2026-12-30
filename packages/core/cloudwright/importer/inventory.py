"""Import dated inventory into a migration draft while preserving discovery limits."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Literal

from pydantic import AwareDatetime, ConfigDict, Field, ValidationError, model_validator

from cloudwright.migration.limits import MAX_MIGRATION_ITEMS, _validate_nested_item_budget, validate_migration_size
from cloudwright.migration.models import (
    AssetDependency,
    DiscoveryProvenance,
    EstateAsset,
    EstateSpec,
    MigrationProject,
    TargetMapping,
    YamlModel,
)

_INTAKE_KEY = "inventory_intake"
_PORTABLE_ID = re.compile(r"[a-zA-Z_][a-zA-Z0-9_-]*")
_SERVICE_KIND = {
    "ec2": "infrastructure",
    "compute_engine": "infrastructure",
    "virtual_machines": "infrastructure",
    "rds": "data",
    "cloud_sql": "data",
    "azure_sql": "data",
    "s3": "data",
    "cloud_storage": "data",
}
Coverage = Literal["complete", "partial", "denied"]


class ObservedResource(YamlModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)

    id: str = Field(min_length=1, max_length=4096)
    service: str = Field(min_length=1, max_length=128)


class InventoryDependency(YamlModel):
    source: str = Field(min_length=1, max_length=4096)
    target: str = Field(min_length=1, max_length=4096)
    origin: Literal["measured", "inferred"]
    reviewed: bool = False

    @property
    def id(self) -> str:
        return _fingerprint([self.source, self.target])

    @model_validator(mode="after")
    def reject_self_reference(self) -> InventoryDependency:
        if self.source == self.target:
            raise ValueError("An inventory resource cannot depend on itself.")
        return self


class InventorySnapshot(YamlModel):
    at: AwareDatetime
    resources: list[ObservedResource] = Field(max_length=2000)
    coverage: Coverage
    unobserved: list[str] = Field(default_factory=list, max_length=2000)

    @model_validator(mode="after")
    def unique_resources(self) -> InventorySnapshot:
        identities = {resource.id for resource in self.resources}
        if len(identities) != len(self.resources):
            raise ValueError("Duplicate source identity in inventory snapshot.")
        if self.coverage == "complete" and self.unobserved:
            raise ValueError("Complete inventory cannot have unobserved scope.")
        return self


class DatedInventory(YamlModel):
    origin: str = Field(min_length=1, max_length=256)
    provider: str = Field(min_length=1, max_length=128)
    region: str = Field(min_length=1, max_length=128)
    approved: list[ObservedResource] = Field(default_factory=list, max_length=2000)
    dependencies: list[InventoryDependency] = Field(default_factory=list, max_length=2000)
    snapshots: list[InventorySnapshot] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_observations(self) -> DatedInventory:
        if len({item.at for item in self.snapshots}) != len(self.snapshots):
            raise ValueError("Duplicate inventory snapshot timestamp.")
        if len({edge.id for edge in self.dependencies}) != len(self.dependencies):
            raise ValueError("Duplicate inventory dependency.")
        return self


class InventoryReview(YamlModel):
    inventory_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    dependencies: dict[str, Literal["confirmed", "rejected"]] = Field(default_factory=dict, max_length=2000)
    mappings: list[TargetMapping] = Field(default_factory=list, max_length=2000)

    def as_dict(self) -> dict:
        """Keep defaulted mapping costs absent when a review is exported for import."""
        data = super().as_dict()
        for mapping, row in zip(self.mappings, data["mappings"], strict=True):
            for field in mapping.omitted_cost_inputs():
                del row[field]
        return data


class DependencyReviewRow(YamlModel):
    id: str
    source: str
    target: str
    origin: Literal["measured", "inferred"]
    decision: Literal["confirmed", "rejected", "measured"] | None
    source_observed: bool
    target_observed: bool


class InventoryIntake(YamlModel):
    snapshot_digest: str
    observed_at: AwareDatetime
    coverage: Coverage
    unobserved: list[str] = Field(default_factory=list)
    dependencies: list[DependencyReviewRow] = Field(default_factory=list)
    dependency_reviews: dict[str, Literal["confirmed", "rejected", "measured"]] = Field(default_factory=dict)
    pending_dependencies: list[str] = Field(default_factory=list)
    unresolved_services: list[str] = Field(default_factory=list)
    unmapped_assets: list[str] = Field(default_factory=list)

    def blockers(self) -> list[str]:
        warnings = []
        if self.coverage != "complete":
            scope = ", ".join(self.unobserved) if self.unobserved else "unspecified scope"
            warnings.append(f"Inventory collection is {self.coverage}. Unobserved: {scope}.")
        if self.pending_dependencies:
            warnings.append(f"{len(self.pending_dependencies)} inventory dependencies still need evidence or review.")
        if self.unresolved_services:
            warnings.append(f"Inventory service type is unknown for {', '.join(self.unresolved_services)}.")
        return warnings


class InventoryDraft(YamlModel):
    intake: InventoryIntake
    project: MigrationProject | None = None

    def as_dict(self) -> dict:
        return {"intake": self.intake.as_dict(), "project": self.project.as_dict() if self.project else None}


class InventoryMigrationInput(YamlModel):
    """Portable request shared by migration clients."""

    inventory: dict
    project: dict
    observed_at: AwareDatetime | None = None
    review: dict | None = None

    def build(self) -> InventoryDraft:
        validate_migration_size(self.project)
        _validate_nested_item_budget(self.inventory, self.project, self.review)
        try:
            inventory = DatedInventory.model_validate(self.inventory)
            review = InventoryReview.model_validate(self.review) if self.review is not None else None
            project = MigrationProject.model_validate(self.project)
        except ValidationError as exc:
            reason = exc.errors(include_input=False, include_context=False, include_url=False)[0]["msg"]
            raise ValueError(reason) from None
        if len(inventory.dependencies) > MAX_MIGRATION_ITEMS:
            raise ValueError(f"Migration inventory exceeds the {MAX_MIGRATION_ITEMS}-dependency limit.")
        if any(len(snapshot.resources) > MAX_MIGRATION_ITEMS for snapshot in inventory.snapshots):
            raise ValueError(f"Migration inventory snapshot exceeds the {MAX_MIGRATION_ITEMS}-resource limit.")
        if review and len(review.mappings) > MAX_MIGRATION_ITEMS:
            raise ValueError(f"Migration inventory review exceeds the {MAX_MIGRATION_ITEMS}-mapping limit.")
        draft = make_migration_draft(
            inventory,
            project,
            observed_at=self.observed_at,
            review=review,
        )
        if draft.project is not None:
            validate_migration_size(draft.project)
        return draft


def _fingerprint(payload: object) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _source_id(resource_id: str, inventory: DatedInventory) -> str:
    if _PORTABLE_ID.fullmatch(resource_id):
        return resource_id
    return "resource_" + _fingerprint([inventory.provider, inventory.region, resource_id])[:32]


def make_migration_draft(
    inventory: DatedInventory,
    template: MigrationProject,
    *,
    observed_at: datetime | None = None,
    review: InventoryReview | None = None,
    now: datetime | None = None,
) -> InventoryDraft:
    """Associate an explicit mapping and inference review with one observed snapshot."""
    snapshot_by_time = {item.at: item for item in inventory.snapshots}
    snapshot = (
        snapshot_by_time.get(observed_at)
        if observed_at is not None
        else max(inventory.snapshots, key=lambda item: item.at)
    )
    if snapshot is None:
        raise ValueError("Requested inventory snapshot was not found.")
    if snapshot.at > (now or datetime.now(UTC)):
        raise ValueError("Inventory snapshot is dated in the future.")
    if snapshot.at < template.evidence_not_before:
        raise ValueError("Inventory snapshot predates the project's evidence window.")

    observed_at_utc = snapshot.at.astimezone(UTC)
    normalized_time = observed_at_utc.isoformat()
    resources = sorted(snapshot.resources, key=lambda resource: resource.id)
    edges = sorted(inventory.dependencies, key=lambda edge: edge.id)
    fingerprint = _fingerprint(
        {
            "origin": inventory.origin,
            "provider": inventory.provider,
            "region": inventory.region,
            "at": normalized_time,
            "coverage": snapshot.coverage,
            "unobserved": sorted(set(snapshot.unobserved)),
            "resources": [resource.as_dict() for resource in resources],
            "dependencies": [{"source": edge.source, "target": edge.target, "origin": edge.origin} for edge in edges],
        }
    )
    if review and review.inventory_digest != fingerprint:
        raise ValueError("Inventory review refers to a different snapshot.")

    known = {resource.id: _source_id(resource.id, inventory) for resource in resources}
    if len(set(known.values())) != len(known):
        raise ValueError("Distinct provider IDs map to the same portable asset ID.")
    intake = InventoryIntake(
        snapshot_digest=fingerprint,
        observed_at=observed_at_utc,
        coverage=snapshot.coverage,
        unobserved=sorted(set(snapshot.unobserved)),
    )
    dependency_edges = _accepted_dependencies(edges, known, review, intake)

    source_assets = []
    for resource in resources:
        kind = _SERVICE_KIND.get(resource.service, "other")
        if kind == "other":
            intake.unresolved_services.append(known[resource.id])
        source_assets.append(
            EstateAsset(
                id=known[resource.id],
                name=resource.service,
                kind=kind,
                provider=inventory.provider,
                location=inventory.region,
                attributes={**(resource.model_extra or {}), "source_id": resource.id, "service": resource.service},
                provenance=[
                    DiscoveryProvenance(
                        source=inventory.origin, observed_at=normalized_time, confidence=1, reference=fingerprint
                    )
                ],
            )
        )
    if not source_assets:
        return InventoryDraft(intake=intake)

    mappings = sorted(review.mappings, key=lambda mapping: mapping.source_asset_id) if review else []
    intake.unmapped_assets = sorted(set(known.values()) - {mapping.source_asset_id for mapping in mappings})
    value = template.model_dump()
    value["estate"] = EstateSpec(
        name=template.estate.name, assets=source_assets, dependencies=dependency_edges
    ).model_dump(exclude_unset=True)
    value["target"] = {**value["target"], "mappings": [m.model_dump(exclude_unset=True) for m in mappings]}
    value["metadata"] = {**value["metadata"], _INTAKE_KEY: intake.as_dict()}
    value["evidence_not_before"] = observed_at_utc
    return InventoryDraft(intake=intake, project=MigrationProject.model_validate(value))


def _accepted_dependencies(
    edges: list[InventoryDependency], known: dict[str, str], review: InventoryReview | None, intake: InventoryIntake
) -> list[AssetDependency]:
    decisions = review.dependencies if review else {}
    inferred = {edge.id for edge in edges if edge.origin == "inferred"}
    if decisions.keys() - inferred:
        raise ValueError("Dependency review references an unknown inference.")
    accepted = []
    for edge in edges:
        decision = "measured" if edge.origin == "measured" else decisions.get(edge.id)
        intake.dependencies.append(
            DependencyReviewRow(
                id=edge.id,
                source=edge.source,
                target=edge.target,
                origin=edge.origin,
                decision=decision,
                source_observed=edge.source in known,
                target_observed=edge.target in known,
            )
        )
        if decision:
            intake.dependency_reviews[edge.id] = decision
        if decision == "rejected":
            continue
        if decision is None or edge.source not in known or edge.target not in known:
            intake.pending_dependencies.append(edge.id)
            continue
        accepted.append(
            AssetDependency(
                source=known[edge.source],
                target=known[edge.target],
                kind="runtime",
                description="Measured inventory dependency."
                if decision == "measured"
                else "Confirmed inferred dependency.",
            )
        )
    return accepted


def inventory_blockers(project: MigrationProject) -> list[str]:
    intake = project.metadata.get(_INTAKE_KEY)
    return InventoryIntake.model_validate(intake).blockers() if intake is not None else []
