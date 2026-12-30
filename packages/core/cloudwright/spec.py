"""ArchSpec — the core data format for Cloudwright.

Everything flows through ArchSpec: chat generates it, diagrams render it,
cost engine prices it, exporters turn it into Terraform/CloudFormation/Mermaid.
"""

from __future__ import annotations

import re
from datetime import date
from io import StringIO
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cloudwright.quantities import read_settings

# Connection kinds — describes the shape of the interaction, not just protocol/port.
# Used by exporters to choose between sync HTTP, queue-based async, streaming, etc.
ConnectionKind = Literal["sync_request", "async_event", "stream", "replication", "batch"]

# Boundary kinds — concrete network/grouping primitives the LLM should reason about.
BoundaryKind = Literal["vpc", "subnet", "security_group", "availability_zone", "region", "account"]


class Constraints(BaseModel):
    compliance: list[str] = Field(default_factory=list)
    budget_monthly: float | None = None
    availability: float | None = None
    regions: list[str] = Field(default_factory=list)
    latency_ms: float = 0
    data_residency: list[str] = Field(default_factory=list)
    throughput_rps: int = 0


_ID_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]*$")
CALM_UNMAPPED_SERVICE = "calm_unmapped"


class Component(BaseModel):
    id: str
    service: str
    provider: str
    label: str
    description: str = ""
    tier: int = 2
    config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def validate_id(cls, v: str) -> str:
        if not _ID_PATTERN.fullmatch(v):
            raise ValueError(f"Component id {v!r} is not IaC-safe (must match [a-zA-Z_][a-zA-Z0-9_-]*)")
        return v

    @field_validator("config")
    @classmethod
    def read_config(cls, v: dict[str, Any]) -> dict[str, Any]:
        return read_settings(v)


class Connection(BaseModel):
    source: str
    target: str
    label: str = ""
    protocol: str | None = None
    port: int | None = None
    estimated_monthly_gb: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    # Interaction shape (audit finding #18). Optional for back-compat with
    # specs created before v1.4 — None means "unspecified, treat as sync".
    kind: ConnectionKind | None = None


class Boundary(BaseModel):
    """Grouping boundary (VPC, subnet, AZ, security group, region, account).

    Boundaries are first-class in v1.4 — the LLM is asked to reason about
    networking topology (VPCs, subnets, SGs) explicitly during Stage 1 and
    project them into the spec during Stage 2.
    """

    id: str
    kind: BoundaryKind | str  # str fallback for forward-compat with future kinds
    label: str = ""
    parent: str | None = None
    component_ids: list[str] = Field(default_factory=list)
    config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def validate_id(cls, v: str) -> str:
        if not _ID_PATTERN.fullmatch(v):
            raise ValueError(f"Boundary id {v!r} is not IaC-safe (must match [a-zA-Z_][a-zA-Z0-9_-]*)")
        return v


class ComponentCost(BaseModel):
    component_id: str
    service: str
    monthly: float
    hourly: float | None = None
    notes: str = ""
    # "high" = real catalog row (or a per-region row) backs this price;
    # "medium" = catalog data exists but was rescaled by a static regional
    # multiplier because the catalog has no real pricing row for this exact
    # region; "low" = formula/fallback, not catalog data at all.
    confidence: str = "high"
    estimated: bool = False  # True when price comes from a fallback, not catalog data
    region: str | None = None  # The region of the export, which a component can choose for itself


class CostEstimate(BaseModel):
    monthly_total: float
    basis: Literal["forecast"] = "forecast"
    breakdown: list[ComponentCost] = Field(default_factory=list)
    data_transfer_monthly: float = 0.0
    currency: str = "USD"
    pricing_tier: str | None = None
    workload_profile: str | None = None
    # Historically stamped with date.today(), which claimed same-day freshness
    # for pricing data that may be months stale. Now set from the catalog's own
    # refresh timestamp when available (see CostEngine.estimate), falling back
    # to today only when the catalog carries no refresh history at all.
    as_of: str = Field(default_factory=lambda: date.today().isoformat())
    prices_as_of: str | None = None  # catalog pricing-data vintage; None if unknown
    estimated_on: str = Field(default_factory=lambda: date.today().isoformat())  # when this estimate ran
    pricing_confidence: str = "high"  # "high" only when every forecast line item is catalog-backed
    pricing_confidence_detail: str = ""  # e.g. "17/20 line items catalog-backed"
    region: str = "us-east-1"
    region_multiplier: float = 1.0  # multiplier applied relative to us-east-1 baseline
    unpriced_components: list[str] = Field(default_factory=list)
    omitted_transfer_connections: list[int] = Field(default_factory=list)
    defaulted_transfer_connections: list[int] = Field(default_factory=list)


class Alternative(BaseModel):
    provider: str
    monthly_total: float | None = None
    total_complete: bool = True
    priced_subtotal: float | None = None
    spec: ArchSpec | None = None
    key_differences: list[str] = Field(default_factory=list)
    # Propagated from the alternative's own CostEstimate so cross-provider
    # comparisons don't present formula-priced non-AWS estimates as if they
    # carried the same authority as catalog-backed AWS numbers.
    pricing_confidence: str = "high"
    pricing_confidence_detail: str = ""


class ComponentChange(BaseModel):
    component_id: str
    field: str
    old_value: str
    new_value: str
    cost_delta: float = 0.0


class ConnectionChange(BaseModel):
    """Tracks a single connection addition, removal, or modification."""

    change_type: str  # "added", "removed", "changed"
    source: str
    target: str
    field: str = ""
    old_value: str = ""
    new_value: str = ""


class DiffResult(BaseModel):
    added: list[Component] = Field(default_factory=list)
    removed: list[Component] = Field(default_factory=list)
    changed: list[ComponentChange] = Field(default_factory=list)
    connection_changes: list[ConnectionChange] = Field(default_factory=list)
    cost_delta: float = 0.0
    summary: str = ""
    compliance_impact: list[str] = Field(default_factory=list)


class ValidationCheck(BaseModel):
    name: str
    category: str
    passed: bool
    severity: str = "medium"
    detail: str = ""
    recommendation: str = ""
    subjects: list[str] = Field(default_factory=list, exclude=True)
    subject_kind: Literal["component", "region"] = Field(default="component", exclude=True)
    region_subjects: list[tuple[str, str]] = Field(default_factory=list, exclude=True)
    region_component: str | None = Field(default=None, exclude=True)
    connection_subjects: list[tuple[str, str, int | None]] = Field(default_factory=list, exclude=True)
    connection_qualifiers: list[tuple[ConnectionKind, str]] = Field(default_factory=list, exclude=True)
    parts: list[ValidationCheck] = Field(default_factory=list, exclude=True)


class ValidationResult(BaseModel):
    framework: str
    passed: bool
    score: float = 0.0
    checks: list[ValidationCheck] = Field(default_factory=list)


class ArchVersion(BaseModel):
    version_id: str = ""
    timestamp: str = ""
    author: str = ""
    description: str = ""
    parent_version: str = ""


class ArchSpec(BaseModel):
    """The core data format. Everything flows through this."""

    # An error with the input can print a password from a config, for example in a trace.
    model_config = ConfigDict(hide_input_in_errors=True)

    name: str
    version: int = 1
    # Format version of the ArchSpec schema itself (distinct from `version`,
    # which is the user's architecture revision number). Additive field:
    # specs persisted before this field existed have no such key and load
    # with the default below.
    schema_version: str = "1.0"
    provider: str = "aws"
    region: str = "us-east-1"
    constraints: Constraints | None = None
    components: list[Component] = Field(default_factory=list)
    connections: list[Connection] = Field(default_factory=list)
    boundaries: list[Boundary] = Field(default_factory=list)
    cost_estimate: CostEstimate | None = None
    alternatives: list[Alternative] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    history: list[ArchVersion] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_connections(self) -> ArchSpec:
        """Ensure all connection source/target reference existing component IDs."""
        component_ids = {c.id for c in self.components}
        for conn in self.connections:
            if conn.source not in component_ids:
                raise ValueError(
                    f"Connection source {conn.source!r} does not match any component. "
                    f"Valid IDs: {sorted(component_ids)}"
                )
            if conn.target not in component_ids:
                raise ValueError(
                    f"Connection target {conn.target!r} does not match any component. "
                    f"Valid IDs: {sorted(component_ids)}"
                )
        return self

    def to_yaml(self) -> str:
        data = self.model_dump(exclude_none=True, exclude_defaults=False)
        # Remove empty lists and dicts for cleaner output
        data = _clean_empty(data)
        return yaml.dump(data, default_flow_style=False, sort_keys=False, allow_unicode=True)

    def to_json(self, indent: int = 2) -> str:
        return self.model_dump_json(indent=indent, exclude_none=True)

    def export(self, fmt: str, output: str | None = None, output_dir: str | None = None) -> str:
        from cloudwright.exporter import export_spec

        return export_spec(self, fmt, output=output, output_dir=output_dir)

    @classmethod
    def from_yaml(cls, yaml_str: str) -> ArchSpec:
        # The error for a string prints the line, which can hold a password. The error for a stream does not.
        data = yaml.safe_load(StringIO(yaml_str))
        return cls.model_validate(data)

    @classmethod
    def from_file(cls, path: str | Path) -> ArchSpec:
        p = Path(path)
        text = p.read_text()
        if p.suffix in (".yaml", ".yml"):
            return cls.from_yaml(text)
        return cls.model_validate_json(text)

    @classmethod
    def json_schema(cls) -> dict:
        return cls.model_json_schema()


def _clean_empty(d: Any) -> Any:
    if isinstance(d, dict):
        return {k: _clean_empty(v) for k, v in d.items() if v not in ([], {}, None, "")}
    if isinstance(d, list):
        return [_clean_empty(i) for i in d]
    return d
