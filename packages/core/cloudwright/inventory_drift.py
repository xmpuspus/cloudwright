"""Compare an approved design with dated, bounded infrastructure observations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

from cloudwright.importer.inventory import DatedInventory, ObservedResource
from cloudwright.registry import get_registry
from cloudwright.spec import ArchSpec

ObservationValue = bool | int | float | str
DriftStatus = Literal["matched", "changed", "extra", "missing", "unknown", "unsupported"]
OBSERVED_ATTRIBUTES = frozenset(
    {
        "count",
        "encryption",
        "engine",
        "instance_class",
        "instance_type",
        "memory_mb",
        "multi_az",
        "storage_gb",
    }
)


class AttributeDrift(BaseModel):
    attribute: str
    approved: ObservationValue | None = None
    observed: ObservationValue | None = None
    known: bool


class ResourceDrift(BaseModel):
    identity: str
    service: str
    status: DriftStatus
    attributes: list[AttributeDrift] = Field(default_factory=list)


class InventoryDrift(BaseModel):
    provider: str
    region: str
    observed_at: AwareDatetime
    source: str
    coverage: Literal["complete", "partial", "denied"]
    unobserved: list[str]
    stale: bool
    restored_from: AwareDatetime | None = None
    resources: list[ResourceDrift]

    @property
    def complete(self) -> bool:
        return (
            self.coverage == "complete"
            and not self.stale
            and not any(
                item.status in {"unknown", "unsupported"} or any(not field.known for field in item.attributes)
                for item in self.resources
            )
        )


def _attributes(resource: ObservedResource) -> dict[str, ObservationValue]:
    return {
        key: value
        for key, value in (resource.model_extra or {}).items()
        if key in OBSERVED_ATTRIBUTES and isinstance(value, (str, int, float, bool))
    }


def _approved_design(design: ArchSpec, inventory: DatedInventory) -> list[ObservedResource]:
    if design.provider != inventory.provider or design.region != inventory.region:
        raise ValueError("The approved design and observed inventory must share a provider and region")
    return [
        ObservedResource(
            id=component.config.get("provider_resource_id") or component.id,
            service=component.service,
            **{key: component.config[key] for key in OBSERVED_ATTRIBUTES & component.config.keys()},
        )
        for component in design.components
    ]


def _resources(
    approved: dict[str, ObservedResource],
    observed: dict[str, ObservedResource],
    inventory: DatedInventory,
    complete: bool,
) -> list[ResourceDrift]:
    registry = get_registry()
    rows = []
    for identity in sorted(approved.keys() | observed.keys()):
        old, current = approved.get(identity), observed.get(identity)
        service = current.service if current is not None else old.service
        attributes = []
        if current is None:
            status = "missing" if complete else "unknown"
        elif registry.get(inventory.provider, service) is None:
            status = "unsupported"
        elif old is None:
            status = "extra"
        else:
            before, after = _attributes(old), _attributes(current)
            if old.service != current.service:
                attributes.append(
                    AttributeDrift(attribute="service", approved=old.service, observed=current.service, known=True)
                )
            for field, expected in sorted(before.items()):
                found = after.get(field)
                if found is None or type(found) is not type(expected) or found != expected:
                    attributes.append(
                        AttributeDrift(attribute=field, approved=expected, observed=found, known=found is not None)
                    )
            if any(field.known for field in attributes):
                status = "changed"
            else:
                status = "unknown" if attributes else "matched"
        rows.append(ResourceDrift(identity=identity, service=service, status=status, attributes=attributes))
    return rows


def compare_inventory(
    inventory: DatedInventory,
    *,
    approved: ArchSpec | None = None,
    observed_at: datetime | None = None,
    now: datetime | None = None,
    max_age: timedelta | None = None,
) -> InventoryDrift:
    """Match provider resource identities and keep missing scope distinct from drift."""
    if observed_at is not None and observed_at.utcoffset() is None:
        raise ValueError("Observation time requires a timezone")
    if max_age is not None and max_age < timedelta(0):
        raise ValueError("Observation age cannot be negative")
    now = now or datetime.now(UTC)
    if now.utcoffset() is None:
        raise ValueError("Comparison time requires a timezone")
    ordered = sorted(inventory.snapshots, key=lambda row: row.at)
    snapshot = ordered[-1] if observed_at is None else next((row for row in ordered if row.at == observed_at), None)
    if snapshot is None or snapshot.at > now:
        raise ValueError("Choose an available observation at or before the comparison time")
    expected = _approved_design(approved, inventory) if approved is not None else inventory.approved
    if not expected:
        raise ValueError("Provide an approved design or inventory baseline")
    baseline = {item.id: item for item in expected}
    if len(baseline) != len(expected):
        raise ValueError("Approved identities must be unique within the provider and region")

    stale = max_age is not None and now - snapshot.at > max_age
    observed = {item.id: item for item in snapshot.resources}
    rows = _resources(baseline, observed, inventory, snapshot.coverage == "complete" and not stale)
    if snapshot.coverage == "denied":
        rows = _resources(baseline, {}, inventory, False)
    restored_from = None
    if not stale and snapshot.coverage == "complete" and all(row.status == "matched" for row in rows):
        for earlier in reversed(ordered[: ordered.index(snapshot)]):
            previous = _resources(
                baseline, {item.id: item for item in earlier.resources}, inventory, earlier.coverage == "complete"
            )
            if earlier.coverage != "denied" and any(row.status in {"changed", "missing", "extra"} for row in previous):
                restored_from = earlier.at
                break
            if earlier.coverage == "complete" and all(row.status == "matched" for row in previous):
                break
    return InventoryDrift(
        provider=inventory.provider,
        region=inventory.region,
        observed_at=snapshot.at.astimezone(UTC),
        source=inventory.origin,
        coverage=snapshot.coverage,
        unobserved=sorted(set(snapshot.unobserved)),
        stale=stale,
        restored_from=restored_from,
        resources=rows,
    )
