"""Cost engine — prices each component in an ArchSpec from catalog data."""

from __future__ import annotations

import logging
import math
import re
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator

from cloudwright.catalog import _PRICING_MULTIPLIERS, REGION_MAP, Catalog
from cloudwright.catalog.formula import PRICING_FORMULAS, default_managed_price, has_managed_fallback
from cloudwright.catalog.store import is_azure_region, is_gcp_region
from cloudwright.deployment_regions import (
    azure_resource_group_region,
    gcp_deployment_region,
    gcp_provider_region,
    gke_nodes,
)
from cloudwright.errors import SpecValueError
from cloudwright.providers import (
    VM_SERVICES,
    check_exported_sizes,
    get_equivalent,
    supports_service,
    vm_count,
)
from cloudwright.providers.aws import ec2_instance_type, ecs_task_count, rds_instance_class, rds_storage_gb
from cloudwright.providers.azure import virtual_machine_size
from cloudwright.providers.gcp import (
    GKE_NODE_COUNT_KEYS,
    cloud_sql_storage_gb,
    cloud_sql_tier,
    compute_machine_type,
    gke_node_count,
)
from cloudwright.quantities import PRICING_QUANTITIES
from cloudwright.registry import ServiceRegistry, get_registry
from cloudwright.spec import (
    CALM_UNMAPPED_SERVICE,
    Alternative,
    ArchSpec,
    Component,
    ComponentCost,
    Connection,
    CostEstimate,
)

log = logging.getLogger(__name__)

ProviderComparisonTarget = Annotated[
    Literal["aws", "gcp", "azure", "databricks"],
    BeforeValidator(lambda name: name.strip().lower() if isinstance(name, str) else name),
]
MAX_COMPARISON_PROVIDERS = 16

# These zones cover the four GCP regions in the bundled comparison catalog.
# https://docs.cloud.google.com/compute/docs/regions-zones
_GCP_COMPARISON_ZONES = {
    "us-central1": "us-central1-a",
    "us-west1": "us-west1-a",
    "europe-west1": "europe-west1-b",
    "asia-southeast1": "asia-southeast1-a",
}
_GCP_COMPARISON_LOCATION_FIELDS = {
    "compute_engine": "zone",
    "gke": "location",
    "cloud_storage": "location",
    "cloud_functions": "location",
    "cloud_run": "location",
    "memorystore": "region",
    "bigquery": "location",
}
_COMPONENT_LOCATION_KEYS = {"region", "zone", "location", "availability_zone"}
# The catalog has four regions for each provider. These forms find the closest one for another AWS, GCP or Azure name.
# A name that matches none of them, such as "canadacentral" or "sa-east-1", gets the first region of the target.
_AREAS = {
    "us_west": re.compile(r"us-(gov-)?west|westus"),
    "eu_west": re.compile(
        r"(eu|europe|me|af|africa|il)-|(north|west)europe|uk|france|germany|italy|norway|poland|spain|sweden|switzerland"
        r"|austria|belgium|denmark|finland|greece|israel|qatar|uae|southafrica"
    ),
    "ap_southeast": re.compile(
        r"(ap|asia|australia)-|(south)?eastasia|(central|south|west|jio)india|japan|korea|australia|indonesia|malaysia"
        r"|newzealand|taiwan"
    ),
}
_VM_TARGET_KEYS = {"aws": "instance_type", "gcp": "machine_type", "azure": "vm_size"}
_VM_SKU_KEYS = {"instance_type", "machine_type", "vm_size", "size"}
_RELATIONAL_DATABASES = {"rds", "aurora", "cloud_sql", "azure_sql"}
_CACHES = {"elasticache", "memorystore", "azure_cache"}
_CLASS_NAMES = ("instance_class", "node_type", "tier")

_CONTAINER_ORCHESTRATION = {"eks", "aks", "databricks_cluster"}
# The ECS exports read only "desired_count" and "count".
_ECS_UNUSED = set("desired_count instance_count min_instances min_tasks multi_az node_count num_nodes".split())
_TOO_LARGE = "Pricing quantities exceed the supported estimate range."

# Per-provider internet egress rates ($/GB) by transfer type
_EGRESS_RATES = {
    "aws": {"same_region": 0.01, "cross_region": 0.02, "internet": 0.09},
    "gcp": {"same_region": 0.01, "cross_region": 0.08, "internet": 0.12},
    "azure": {"same_region": 0.01, "cross_region": 0.02, "internet": 0.087},
    "databricks": {"same_region": 0.01, "cross_region": 0.02, "internet": 0.09},
    "cross_provider": 0.09,
}

# Service-level egress overrides for intra-cloud transfer (lower than internet egress)
# These apply when source and target are on the same provider
_SERVICE_EGRESS_OVERRIDES = {
    "cloudfront": 0.085,
    "cloud_cdn": 0.08,
    "azure_cdn": 0.087,
    "alb": 0.01,
    "nlb": 0.01,
    "app_gateway": 0.01,
    # Object storage intra-cloud transfer is cheaper than internet egress
    "s3": 0.01,
    "cloud_storage": 0.01,
    "blob_storage": 0.01,
}
_DEFAULT_EGRESS_RATE = 0.09

# ---------------------------------------------------------------------------
# Regional price multipliers relative to us-east-1 = 1.00 baseline.
# Source: public AWS/GCP/Azure pricing pages as of 2025.
# Matched by prefix so "eu-west-2" hits "eu-west" if not listed explicitly.
# ---------------------------------------------------------------------------
_REGION_MULTIPLIERS: dict[str, float] = {
    # AWS
    "us-east-1": 1.00,
    "us-east-2": 1.00,
    "us-west-1": 1.10,
    "us-west-2": 1.02,
    "ca-central-1": 1.05,
    "eu-west-1": 1.08,
    "eu-west-2": 1.10,
    "eu-west-3": 1.12,
    "eu-central-1": 1.10,
    "eu-north-1": 1.05,
    "ap-southeast-1": 1.15,
    "ap-southeast-2": 1.16,
    "ap-northeast-1": 1.18,
    "ap-northeast-2": 1.13,
    "ap-south-1": 1.10,
    "sa-east-1": 1.25,
    "me-south-1": 1.20,
    "af-south-1": 1.20,
    # GCP (region codes)
    "us-central1": 1.00,
    "us-east1": 1.00,
    "us-west1": 1.02,
    "europe-west1": 1.08,
    "europe-west2": 1.10,
    "europe-west3": 1.12,
    "europe-west4": 1.08,
    "asia-southeast1": 1.15,
    "asia-northeast1": 1.18,
    "asia-south1": 1.10,
    "southamerica-east1": 1.25,
    # Azure (region codes)
    "eastus": 1.00,
    "eastus2": 1.00,
    "westus": 1.02,
    "westus2": 1.02,
    "westus3": 1.05,
    "centralus": 1.00,
    "northcentralus": 1.00,
    "southcentralus": 1.00,
    "canadacentral": 1.05,
    "westeurope": 1.08,
    "northeurope": 1.08,
    "uksouth": 1.10,
    "ukwest": 1.10,
    "germanywestcentral": 1.12,
    "francecentral": 1.12,
    "southeastasia": 1.15,
    "eastasia": 1.15,
    "japaneast": 1.18,
    "koreacentral": 1.13,
    "centralindia": 1.10,
    "brazilsouth": 1.25,
    "southafricanorth": 1.20,
    "uaenorth": 1.20,
}

# Prefix-based fallbacks when an exact region code isn't in the table above
_REGION_PREFIX_MULTIPLIERS: list[tuple[str, float]] = [
    ("us-east", 1.00),
    ("us-west", 1.05),
    ("us-", 1.02),
    ("eu-", 1.10),
    ("europe-", 1.10),
    ("ap-", 1.15),
    ("asia-", 1.15),
    ("sa-", 1.25),
    ("southamerica-", 1.25),
    ("me-", 1.20),
    ("af-", 1.20),
    ("ca-", 1.05),
    ("eastus", 1.00),
    ("westus", 1.02),
    ("westeurope", 1.08),
    ("northeurope", 1.08),
    ("southeastasia", 1.15),
    ("japaneast", 1.18),
    ("brazilsouth", 1.25),
]


def _region_multiplier(region: str) -> float:
    """Return a price multiplier for the given region, relative to us-east-1 = 1.00."""
    if not region:
        return 1.00
    r = region.lower().strip()
    if r in _REGION_MULTIPLIERS:
        return _REGION_MULTIPLIERS[r]
    for prefix, mult in _REGION_PREFIX_MULTIPLIERS:
        if r.startswith(prefix):
            return mult
    return 1.00  # unknown region — assume baseline


def _has_no_region_prices(provider: str, region: str) -> bool:
    is_region = {"azure": is_azure_region, "gcp": is_gcp_region}.get(provider)
    return is_region is not None and is_region(region) and region not in REGION_MAP[provider]


# ---------------------------------------------------------------------------
# Workload profiles — realistic sizing defaults per environment tier
# ---------------------------------------------------------------------------

# Config overrides applied to components when a workload profile is active.
# Only fills in missing config keys; never overwrites explicit values.
_PROFILE_DEFAULTS: dict[str, dict[str, dict[str, Any]]] = {
    "small": {
        # Serverless
        "lambda": {"monthly_requests": 5_000_000, "avg_duration_ms": 300, "memory_mb": 512},
        "cloud_functions": {"monthly_requests": 5_000_000, "avg_duration_ms": 300, "memory_mb": 512},
        "azure_functions": {"monthly_requests": 5_000_000, "avg_duration_ms": 300, "memory_mb": 512},
        # Databases
        "rds": {"storage_gb": 50},
        "aurora": {"storage_gb": 50},
        "cloud_sql": {"storage_gb": 50},
        "azure_sql": {"storage_gb": 50},
        "dynamodb": {"monthly_requests": 5_000_000},
        # Storage
        "s3": {"storage_gb": 100},
        "cloud_storage": {"storage_gb": 100},
        "blob_storage": {"storage_gb": 100},
        # CDN
        "cloudfront": {"estimated_gb": 200},
        "cloud_cdn": {"estimated_gb": 200},
        "azure_cdn": {"estimated_gb": 200},
        # Analytics
        "bigquery": {"monthly_query_tb": 2, "storage_gb": 200},
        "redshift": {"num_nodes": 2, "storage_gb": 500},
        "synapse": {"num_nodes": 2, "storage_gb": 500},
    },
    "medium": {
        # Serverless
        "lambda": {"monthly_requests": 50_000_000, "avg_duration_ms": 400, "memory_mb": 1024},
        "cloud_functions": {"monthly_requests": 50_000_000, "avg_duration_ms": 400, "memory_mb": 1024},
        "azure_functions": {"monthly_requests": 50_000_000, "avg_duration_ms": 400, "memory_mb": 1024},
        # Databases
        "rds": {"storage_gb": 200, "multi_az": True},
        "aurora": {"storage_gb": 200, "multi_az": True},
        "cloud_sql": {"storage_gb": 200},
        "azure_sql": {"storage_gb": 200},
        "dynamodb": {"monthly_requests": 50_000_000},
        # Storage
        "s3": {"storage_gb": 500},
        "cloud_storage": {"storage_gb": 500},
        "blob_storage": {"storage_gb": 500},
        # Compute
        "ec2": {"count": 3},
        "compute_engine": {"count": 3},
        "virtual_machines": {"count": 3},
        # Container orchestration
        "eks": {"node_count": 6},
        "gke": {"node_count": 6},
        "aks": {"node_count": 6},
        "ecs": {"count": 4},
        # CDN
        "cloudfront": {"estimated_gb": 1000},
        "cloud_cdn": {"estimated_gb": 1000},
        "azure_cdn": {"estimated_gb": 1000},
        # Analytics
        "bigquery": {"monthly_query_tb": 10, "storage_gb": 1000},
        "redshift": {"num_nodes": 4, "storage_gb": 2000},
        "synapse": {"num_nodes": 4, "storage_gb": 2000},
        # Cache
        "elasticache": {"memory_gb": 13},
        "memorystore": {"memory_gb": 13},
        "azure_cache": {"memory_gb": 13},
    },
    "large": {
        # Serverless
        "lambda": {"monthly_requests": 500_000_000, "avg_duration_ms": 500, "memory_mb": 2048},
        "cloud_functions": {"monthly_requests": 500_000_000, "avg_duration_ms": 500, "memory_mb": 2048},
        "azure_functions": {"monthly_requests": 500_000_000, "avg_duration_ms": 500, "memory_mb": 2048},
        # Databases
        "rds": {"storage_gb": 1000, "multi_az": True},
        "aurora": {"storage_gb": 1000, "multi_az": True},
        "cloud_sql": {"storage_gb": 1000},
        "azure_sql": {"storage_gb": 1000},
        "dynamodb": {"monthly_requests": 200_000_000},
        # Storage
        "s3": {"storage_gb": 5000},
        "cloud_storage": {"storage_gb": 5000},
        "blob_storage": {"storage_gb": 5000},
        # Compute
        "ec2": {"count": 6},
        "compute_engine": {"count": 6},
        "virtual_machines": {"count": 6},
        # Container orchestration
        "eks": {"node_count": 15},
        "gke": {"node_count": 15},
        "aks": {"node_count": 15},
        "ecs": {"count": 10},
        # CDN
        "cloudfront": {"estimated_gb": 5000},
        "cloud_cdn": {"estimated_gb": 5000},
        "azure_cdn": {"estimated_gb": 5000},
        # Analytics
        "bigquery": {"monthly_query_tb": 50, "storage_gb": 5000},
        "redshift": {"num_nodes": 8, "storage_gb": 10000},
        "synapse": {"num_nodes": 8, "storage_gb": 10000},
        # Cache
        "elasticache": {"memory_gb": 52},
        "memorystore": {"memory_gb": 52},
        "azure_cache": {"memory_gb": 52},
    },
    "enterprise": {
        # Serverless
        "lambda": {"monthly_requests": 2_000_000_000, "avg_duration_ms": 600, "memory_mb": 3072},
        "cloud_functions": {"monthly_requests": 2_000_000_000, "avg_duration_ms": 600, "memory_mb": 3072},
        "azure_functions": {"monthly_requests": 2_000_000_000, "avg_duration_ms": 600, "memory_mb": 3072},
        # Databases
        "rds": {"storage_gb": 5000, "multi_az": True},
        "aurora": {"storage_gb": 5000, "multi_az": True},
        "cloud_sql": {"storage_gb": 5000},
        "azure_sql": {"storage_gb": 5000},
        "dynamodb": {"monthly_requests": 1_000_000_000},
        # Storage
        "s3": {"storage_gb": 50000},
        "cloud_storage": {"storage_gb": 50000},
        "blob_storage": {"storage_gb": 50000},
        # Compute
        "ec2": {"count": 20},
        "compute_engine": {"count": 20},
        "virtual_machines": {"count": 20},
        # Container orchestration
        "eks": {"node_count": 50},
        "gke": {"node_count": 50},
        "aks": {"node_count": 50},
        "ecs": {"count": 30},
        # CDN
        "cloudfront": {"estimated_gb": 50000},
        "cloud_cdn": {"estimated_gb": 50000},
        "azure_cdn": {"estimated_gb": 50000},
        # Analytics
        "bigquery": {"monthly_query_tb": 200, "storage_gb": 50000},
        "redshift": {"num_nodes": 16, "storage_gb": 50000},
        "synapse": {"num_nodes": 16, "storage_gb": 50000},
        # Cache
        "elasticache": {"memory_gb": 200},
        "memorystore": {"memory_gb": 200},
        "azure_cache": {"memory_gb": 200},
    },
}

# Default data transfer (GB/month) per connection when a workload profile is active
# but the connection has no explicit estimated_monthly_gb.
_PROFILE_TRANSFER_DEFAULTS: dict[str, float] = {
    "small": 50.0,
    "medium": 200.0,
    "large": 1000.0,
    "enterprise": 5000.0,
}

VALID_WORKLOAD_PROFILES = set(_PROFILE_DEFAULTS.keys())
_WORKLOAD_DEFAULTS_METADATA = "workload_defaults"
_WORKLOAD_DEFAULTS_VERSION = 1
_PROFILE_COMPONENT_VALUES = {
    (key, type(value), value)
    for profile in _PROFILE_DEFAULTS.values()
    for service in profile.values()
    for key, value in service.items()
}

_PRICING_NAMES = (
    "compute_type",
    "instance_class",
    "instance_type",
    "machine_type",
    "node_type",
    "size",
    "tier",
    "vm_size",
)


def check_pricing_quantities(spec: ArchSpec) -> None:
    """Refuse a quantity that gives a negative or nonfinite charge, or a size that an export cannot write."""
    for component in spec.components:
        for key, value in component.config.items():
            if key in ("policies", "rules") and type(value) not in (int, float):
                continue  # rule_count reads a list or a text.
            if key in PRICING_QUANTITIES and not _valid_pricing_quantity(value):
                raise SpecValueError(
                    f"Pricing quantities must be finite and non-negative. Check {key} of {component.id}."
                )
    check_exported_sizes(spec)


def _has_unreadable_name(component: Component) -> bool:
    """A list, a mapping or a huge integer is no name that the catalog can look up."""
    return any(
        isinstance(value, (dict, list)) or (isinstance(value, int) and not -(2**63) <= value < 2**63)
        for value in (component.config.get(key) for key in _PRICING_NAMES)
    )


def _valid_pricing_quantity(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def workload_component_defaults(service: str, profile: object) -> dict[str, Any]:
    """Return the sizing inputs supplied by a supported workload profile."""
    return _PROFILE_DEFAULTS.get(profile, {}).get(service, {}) if isinstance(profile, str) else {}


def _apply_profile(comp: Component, profile: str) -> Component:
    """Return a copy of the component with profile defaults merged into its config.

    Profile defaults only fill in missing keys — explicit config always wins.
    """
    svc_defaults = workload_component_defaults(comp.service, profile)
    if not svc_defaults:
        return comp
    merged = dict(svc_defaults)
    if comp.service == "gke" and any(key in comp.config for key in GKE_NODE_COUNT_KEYS):
        merged.pop("node_count", None)
    merged.update(comp.config or {})
    return comp.model_copy(update={"config": merged})


def _workload_provenance(spec: ArchSpec) -> dict:
    provenance = spec.metadata.get(_WORKLOAD_DEFAULTS_METADATA)
    if isinstance(provenance, dict) and provenance.get("version") == _WORKLOAD_DEFAULTS_VERSION:
        return provenance
    return {}


def _connection_identity(connection: Connection) -> str:
    return connection.model_dump_json(exclude={"estimated_monthly_gb"})


def _connection_positions(spec: ArchSpec) -> dict[str, list[int]]:
    positions: dict[str, list[int]] = {}
    for index, connection in enumerate(spec.connections):
        positions.setdefault(_connection_identity(connection), []).append(index)
    return positions


def _saved_transfer_defaults(spec: ArchSpec, provenance: dict) -> set[int]:
    entries = provenance.get("connections")
    if not isinstance(entries, list) or not entries:
        return set()
    positions = _connection_positions(spec)
    defaults = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("identity"), str):
            continue
        matches = positions.get(entry["identity"], [])
        if len(matches) != entry.get("multiplicity") or not matches:
            continue
        # A distinct connection can move. Identical parallel connections have only their positions.
        index = matches[0] if len(matches) == 1 else entry.get("index")
        if type(index) is not int or index not in matches:
            continue
        volume = entry.get("value")
        if type(volume) in (int, float) and volume > 0 and spec.connections[index].estimated_monthly_gb == volume:
            defaults.add(index)
    return defaults


def _authored_workload(spec: ArchSpec) -> ArchSpec:
    """Drop unchanged generated values before applying an explicit profile."""
    provenance = _workload_provenance(spec)
    if not provenance:
        return spec
    component_defaults = provenance.get("components")
    components = []
    for component in spec.components:
        values = component_defaults.get(component.id) if isinstance(component_defaults, dict) else None
        if not isinstance(values, dict):
            components.append(component)
            continue
        config = {
            key: value
            for key, value in component.config.items()
            if type(value) not in (int, float, bool)
            or (key, type(value), value) not in _PROFILE_COMPONENT_VALUES
            or type(value) is not type(values.get(key))
            or value != values[key]
        }
        components.append(component.model_copy(update={"config": config}))
    transfers = _saved_transfer_defaults(spec, provenance)
    connections = [
        connection.model_copy(update={"estimated_monthly_gb": None}) if index in transfers else connection
        for index, connection in enumerate(spec.connections)
    ]
    metadata = {key: value for key, value in spec.metadata.items() if key != _WORKLOAD_DEFAULTS_METADATA}
    return spec.model_copy(update={"components": components, "connections": connections, "metadata": metadata})


def _materialize_workload(spec: ArchSpec, profile: str, estimate: CostEstimate) -> ArchSpec:
    """Keep the effective sizing and record which values the profile filled in."""
    unpriced = set(estimate.unpriced_components)
    components = []
    component_defaults = {}
    for component in spec.components:
        effective = _apply_profile(component, profile) if component.id not in unpriced else component
        components.append(effective)
        inserted = {key: value for key, value in effective.config.items() if key not in component.config}
        if inserted:
            component_defaults[component.id] = inserted

    connections = list(spec.connections)
    connection_defaults = []
    if estimate.defaulted_transfer_connections:
        positions = _connection_positions(spec)
        for index in estimate.defaulted_transfer_connections:
            connection = connections[index]
            identity = _connection_identity(connection)
            value = _PROFILE_TRANSFER_DEFAULTS[profile]
            connections[index] = connection.model_copy(update={"estimated_monthly_gb": value})
            connection_defaults.append(
                {"index": index, "identity": identity, "multiplicity": len(positions[identity]), "value": value}
            )
    metadata = dict(spec.metadata)
    if component_defaults or connection_defaults:
        metadata[_WORKLOAD_DEFAULTS_METADATA] = {
            "version": _WORKLOAD_DEFAULTS_VERSION,
            "components": component_defaults,
            "connections": connection_defaults,
        }
    if "workload_profile" in metadata:
        metadata["workload_profile"] = profile
    return spec.model_copy(update={"components": components, "connections": connections, "metadata": metadata})


def _source_region(spec: ArchSpec) -> str:
    """The region that the design exports to its own provider."""
    read = {"gcp": gcp_provider_region, "azure": azure_resource_group_region}.get(spec.provider.lower())
    region = read(spec) if read else spec.region
    return region if isinstance(region, str) else spec.region


def _comparison_region(spec: ArchSpec, target_provider: str) -> str:
    target_regions = REGION_MAP.get(target_provider)
    if not target_regions:
        return spec.region
    google_region = spec.metadata.get("gcp_region")
    if target_provider == "gcp" and isinstance(google_region, str) and google_region in target_regions:
        return google_region
    source_region = _source_region(spec)
    if source_region in target_regions:
        return source_region
    listed = REGION_MAP.get(spec.provider.lower(), {}).get(source_region)
    area = listed[0] if listed else next((name for name, form in _AREAS.items() if form.match(source_region)), None)
    first = next(iter(target_regions))
    return next((region for region, placement in target_regions.items() if placement[0] == area), first)


def _exported_config(component: Component, spec: ArchSpec, *, defaults: bool = True) -> dict[str, Any]:
    """Return the config with the counts and the disk size that an export of the component creates.

    Without ``defaults``, a size that the design leaves out stays out, so a workload profile can still set it.
    """
    config = component.config
    part = ((component.provider or spec.provider).lower(), component.service)
    if part == ("gcp", "gke"):
        # Each zone gets the same number of nodes, so the total can be higher. The export ignores the other two.
        unused = {"count", "multi_az", *GKE_NODE_COUNT_KEYS}
        kept = {key: value for key, value in config.items() if key not in unused}
        if defaults or any(key in config for key in GKE_NODE_COUNT_KEYS):
            kept["node_count"] = gke_nodes(component, spec)[1]
        return kept
    if part == ("gcp", "cloud_sql") and (defaults or "storage_gb" in config):
        return {**config, "storage_gb": cloud_sql_storage_gb(config)}
    if part == ("aws", "rds") and (defaults or "storage_gb" in config or "allocated_storage" in config):
        kept = {key: value for key, value in config.items() if key != "allocated_storage"}
        return {**kept, "storage_gb": rds_storage_gb(config)}
    if part == ("aws", "ecs"):
        kept = {key: value for key, value in config.items() if key not in _ECS_UNUSED}
        if defaults or "desired_count" in config:
            kept["count"] = ecs_task_count(config)
        return kept
    return config


def _source_vm_sku(config: dict, provider: str) -> object:
    if provider == "gcp":
        return compute_machine_type(config)
    if provider == "azure":
        return virtual_machine_size(config)
    return ec2_instance_type(config)


class CostEngine:
    def __init__(self, catalog: Catalog | None = None, registry: ServiceRegistry | None = None):
        self.catalog = catalog or Catalog()
        self.registry = registry or get_registry()

    def estimate(
        self,
        spec: ArchSpec,
        pricing_tier: str = "on_demand",
        workload_profile: str | None = None,
        *,
        require_known: bool = False,
        _unmapped: frozenset[str] = frozenset(),
    ) -> CostEstimate:
        """Price every component in an ArchSpec and return a full breakdown.

        Args:
            spec: The architecture specification to price.
            pricing_tier: Pricing model — on_demand, reserved_1yr, reserved_3yr, spot.
            workload_profile: Optional sizing profile — small, medium, large, enterprise.
                When set, applies realistic defaults for request volumes, storage sizes,
                node counts, and data transfer that match production workloads.
        """
        if workload_profile:
            spec = _authored_workload(spec)
        if require_known:
            check_pricing_quantities(spec)
        else:
            check_exported_sizes(spec)
        breakdown: list[ComponentCost] = []
        unpriced_components: list[str] = []
        spec_provider = spec.provider.lower()
        spec_region = spec.region or "us-east-1"
        default_region = spec_region
        if spec_provider == "gcp":
            default_region = gcp_provider_region(spec)
        elif spec_provider == "azure":
            default_region = azure_resource_group_region(spec)
        region = default_region if isinstance(default_region, str) and default_region else spec_region
        rmult = _region_multiplier(region)
        require_known = require_known or "calm_import" in spec.metadata
        unsupported_services = {
            comp.id
            for comp in spec.components
            if (require_known or comp.service in VM_SERVICES.values() or comp.service in _RELATIONAL_DATABASES)
            and not supports_service(comp.provider or spec_provider, comp.service, self.registry)
        }
        unmapped = _unmapped | unsupported_services | {c.id for c in spec.components if _has_unreadable_name(c)}
        regions_without_prices: set[str] = set()

        for comp in spec.components:
            if comp.service == CALM_UNMAPPED_SERVICE or comp.id in unmapped:
                unpriced_components.append(comp.id)
                continue
            effective = _apply_profile(comp, workload_profile) if workload_profile else comp
            component_region = spec_region
            provider = effective.provider.lower() or spec_provider
            if provider == "gcp":
                component_region = gcp_deployment_region(effective, spec) or region
            elif provider == "azure":
                component_region = azure_resource_group_region(spec)
            effective = effective.model_copy(update={"config": _exported_config(effective, spec)})
            try:
                monthly, confidence, is_estimated = self._price_component_with_meta(
                    effective,
                    spec_provider,
                    component_region,
                    pricing_tier,
                    _region_multiplier(component_region),
                    require_known=require_known,
                )
            except OverflowError:
                monthly = math.inf
            if monthly is None:
                unpriced_components.append(comp.id)
                continue
            if not math.isfinite(monthly):
                raise SpecValueError(f"{_TOO_LARGE} Check {comp.id}.")
            if monthly and is_estimated and _has_no_region_prices(provider, component_region):
                regions_without_prices.add(component_region)
            hourly = round(monthly / 730, 4) if monthly > 0 else None
            notes = self._cost_notes(effective)
            breakdown.append(
                ComponentCost(
                    component_id=comp.id,
                    service=comp.service,
                    monthly=monthly,
                    hourly=hourly,
                    notes=notes,
                    confidence=confidence,
                    estimated=is_estimated,
                    region=component_region,
                )
            )

        component_total = round(sum(c.monthly for c in breakdown), 2)
        data_transfer, omitted, defaulted = self._estimate_data_transfer(
            spec, workload_profile=workload_profile, _unmapped=frozenset(unmapped)
        )
        total = round(component_total + data_transfer, 2)
        if not math.isfinite(total):
            raise SpecValueError(_TOO_LARGE)

        # Aggregate confidence: "high" only when every billed line item is catalog-backed
        # (not formula/fallback). A "medium" per-line confidence — a real catalog price
        # rescaled by a static regional multiplier — is still catalog data, not a formula
        # guess, so it does not flip the aggregate to "low".
        billed = [c for c in breakdown if c.monthly > 0]
        pricing_confidence = "high" if billed and all(not c.estimated for c in billed) else "low"

        catalog_backed = sum(1 for c in breakdown if not c.estimated)
        pricing_confidence_detail = f"{catalog_backed}/{len(spec.components)} line items catalog-backed"
        if unpriced_components or omitted or defaulted:
            pricing_confidence = "low"
        if unpriced_components:
            pricing_confidence_detail += f", {len(unpriced_components)} unpriced components"
        unsupported_vms = {
            comp.id for comp in spec.components if comp.service in VM_SERVICES.values()
        } & unsupported_services
        if unsupported_vms:
            pricing_confidence_detail += ", VM services are unsupported for their assigned provider"
        if unsupported_services - unsupported_vms:
            pricing_confidence_detail += ", services are unsupported for their assigned provider"
        if regions_without_prices:
            names = ", ".join(sorted(regions_without_prices))
            pricing_confidence_detail += f", no catalog prices for {names}"
        if omitted:
            pricing_confidence_detail += f", {len(omitted)} connections with unknown transfer excluded"
        if defaulted:
            pricing_confidence_detail += f", {len(defaulted)} connections use workload transfer defaults"

        # The bundled catalog is refreshed on a schedule, not continuously — stamp
        # as_of with the catalog's real refresh date so the estimate doesn't claim
        # same-day freshness the price data doesn't have. estimated_on still records
        # when this particular estimate ran.
        today = date.today().isoformat()
        refresh_date = self.catalog.get_catalog_refresh_date()

        return CostEstimate(
            monthly_total=total,
            breakdown=breakdown,
            data_transfer_monthly=data_transfer,
            currency="USD",
            pricing_tier=pricing_tier,
            workload_profile=workload_profile,
            as_of=refresh_date or today,
            prices_as_of=refresh_date,
            estimated_on=today,
            pricing_confidence=pricing_confidence,
            pricing_confidence_detail=pricing_confidence_detail,
            region=region,
            region_multiplier=rmult,
            unpriced_components=unpriced_components,
            omitted_transfer_connections=omitted,
            defaulted_transfer_connections=defaulted,
        )

    def price(
        self,
        spec: ArchSpec,
        pricing_tier: str = "on_demand",
        workload_profile: str | None = None,
        *,
        require_known: bool = False,
    ) -> ArchSpec:
        """Estimate costs and return a new ArchSpec with cost_estimate attached."""
        if workload_profile:
            spec = _authored_workload(spec)
        estimate = self.estimate(
            spec, pricing_tier=pricing_tier, workload_profile=workload_profile, require_known=require_known
        )
        if workload_profile:
            spec = _materialize_workload(spec, workload_profile, estimate)
        return spec.model_copy(update={"cost_estimate": estimate})

    def compare_providers(
        self,
        spec: ArchSpec,
        providers: list[str],
        workload_profile: str | None = None,
        *,
        pricing_tier: str = "on_demand",
        require_known: bool = False,
    ) -> list[Alternative]:
        """Price alternatives in matching catalog regions or the target's default region.

        Permissive comparisons keep a numeric total for existing consumers.
        Check total_complete and priced_subtotal for coverage. Pass require_known
        to represent an incomplete total as unknown.
        """
        alternatives: list[Alternative] = []

        # An alternative does not read every value of the design, so check the design first.
        check_exported_sizes(spec)
        if workload_profile:
            spec = _authored_workload(spec)
        spec_provider = spec.provider.lower()
        for target_provider in dict.fromkeys(provider.lower() for provider in providers):
            if target_provider == spec_provider:
                continue

            region = _comparison_region(spec, target_provider)
            source_region = _source_region(spec)
            moved = []
            if region != source_region and source_region not in REGION_MAP.get(spec_provider, {}):
                moved = [f"Region {region} in place of {source_region}"]
            # These entries describe the design on its own cloud: its place, Terraform modules and check results.
            source_only = {"gcp_region", "modules", "requirements", "design_pricing", "critique"}
            metadata = {key: value for key, value in spec.metadata.items() if key not in source_only}
            mapped_components: list[Component] = []
            mapped_buckets: list[str] = []
            differences: list[str] = []
            missing_sizes: list[str] = []
            unmapped = set()

            for comp in spec.components:
                source_provider = comp.provider.lower() or spec_provider
                if source_provider == target_provider:
                    mapped_components.append(comp.model_copy(deep=True, update={"provider": target_provider}))
                    continue
                equivalent = get_equivalent(comp.service, source_provider, target_provider)
                service = equivalent or comp.service
                config = {
                    key: value
                    for key, value in _exported_config(comp, spec, defaults=not workload_profile).items()
                    if key not in _COMPONENT_LOCATION_KEYS
                }
                nodes = config.get("count", config.get("desired_count"))
                if service == "gke" and not any(key in config for key in GKE_NODE_COUNT_KEYS):
                    if type(nodes) in (int, float) and nodes >= 1 and not nodes % 1:
                        config = {key: value for key, value in config.items() if key not in ("count", "desired_count")}
                        config["node_count"] = nodes
                if equivalent:
                    vm = (
                        VM_SERVICES.get(source_provider) == comp.service and VM_SERVICES.get(target_provider) == service
                    )
                    # Catalog equivalences describe compute instances, not managed database tiers.
                    foreign_sql_tier = service == "cloud_sql" and ("instance_class" in config or "tier" in config)
                    mapped_config = (
                        None
                        if foreign_sql_tier
                        else self._map_instance_config(config, source_provider, target_provider, vm=vm)
                    )
                    if mapped_config is None:
                        if foreign_sql_tier:
                            sku = config.get("instance_class", config.get("tier"))
                            missing_sizes.append(
                                f"No {target_provider} Cloud SQL tier equivalent for {comp.id} ({sku})"
                            )
                        else:
                            sku = _source_vm_sku(config, source_provider)
                            missing_sizes.append(f"No {target_provider} VM SKU equivalent for {comp.id} ({sku})")
                        unmapped.add(comp.id)
                        # Keep the source service and sizing as an unsupported target component.
                        mapped_components.append(comp.model_copy(deep=True, update={"provider": target_provider}))
                        continue
                    config = mapped_config
                    if equivalent != comp.service:
                        differences.append(f"{equivalent} instead of {comp.service}")
                else:
                    differences.append(f"No direct equivalent for {comp.service}")
                    if require_known and not supports_service(target_provider, comp.service, self.registry):
                        unmapped.add(comp.id)
                if target_provider == "gcp":
                    field = _GCP_COMPARISON_LOCATION_FIELDS.get(service)
                    if field:
                        config[field] = _GCP_COMPARISON_ZONES[region] if field == "zone" else region
                    if service == "cloud_storage" and equivalent:
                        mapped_buckets.append(comp.id)
                mapped = comp.model_copy(update={"service": service, "provider": target_provider, "config": config})
                mapped_components.append(mapped)
                sized = _apply_profile(mapped, workload_profile) if workload_profile else mapped
                authored = next((sized.config[key] for key in GKE_NODE_COUNT_KEYS if key in sized.config), None)
                if target_provider == "gcp" and service == "gke" and authored is not None:
                    nodes = gke_nodes(sized, spec)[1]
                    if nodes != authored:
                        moved.append(f"{nodes} nodes in place of {authored} for {comp.id}")

            if mapped_buckets:
                # Keep any target buckets that were already mapped by an earlier comparison.
                earlier_buckets = metadata.get("gcp_mapped_buckets")
                if isinstance(earlier_buckets, list):
                    mapped_buckets.extend(bucket for bucket in earlier_buckets if isinstance(bucket, str))
                metadata["gcp_mapped_buckets"] = list(dict.fromkeys(mapped_buckets))
            elif target_provider != "gcp":
                metadata.pop("gcp_mapped_buckets", None)
            alt_spec = spec.model_copy(
                update={
                    "provider": target_provider,
                    "region": region,
                    "components": mapped_components,
                    "metadata": metadata,
                }
            )
            alt_estimate = self.estimate(
                alt_spec,
                pricing_tier=pricing_tier,
                workload_profile=workload_profile,
                require_known=require_known,
                _unmapped=frozenset(unmapped),
            )
            if workload_profile:
                alt_spec = _materialize_workload(alt_spec, workload_profile, alt_estimate)
            complete = not (alt_estimate.unpriced_components or alt_estimate.omitted_transfer_connections)

            alternatives.append(
                Alternative(
                    provider=target_provider,
                    monthly_total=None if require_known and not complete else alt_estimate.monthly_total,
                    total_complete=complete,
                    priced_subtotal=None if complete else alt_estimate.monthly_total,
                    spec=alt_spec.model_copy(update={"cost_estimate": alt_estimate}),
                    pricing_confidence=alt_estimate.pricing_confidence,
                    pricing_confidence_detail=alt_estimate.pricing_confidence_detail,
                    key_differences=moved + (missing_sizes + differences)[:5],
                )
            )

        return alternatives

    def _map_instance_config(
        self, config: dict, from_provider: str, to_provider: str, *, vm: bool = False
    ) -> dict | None:
        """Map instance type names across clouds using catalog equivalences."""
        instance_key = None
        instance_name = None
        unmapped_config: dict | None = config
        if vm:
            instance_name = _source_vm_sku(config, from_provider)
            # No VM consumes the source SKU when the workload has zero replicas.
            unmapped_config = (
                {key: value for key, value in config.items() if key not in _VM_SKU_KEYS}
                if vm_count(config) == 0
                else None
            )
        else:
            for key in ("instance_type", "machine_type", "vm_size", "instance_class", "node_type"):
                if key in config:
                    instance_key = key
                    instance_name = config[key]
                    break

        if not instance_name:
            return unmapped_config

        try:
            with self.catalog._connect() as conn:
                src_id = f"{from_provider}:{instance_name}"
                row = conn.execute(
                    """SELECT CASE WHEN e.instance_a_id = ? THEN e.instance_b_id ELSE e.instance_a_id END as equiv_id
                    FROM equivalences e
                    WHERE (e.instance_a_id = ? OR e.instance_b_id = ?)
                    AND (e.instance_a_id LIKE ? OR e.instance_b_id LIKE ?)""",
                    (src_id, src_id, src_id, f"{to_provider}:%", f"{to_provider}:%"),
                ).fetchone()
                if row:
                    equiv_name = row["equiv_id"].split(":", 1)[1] if ":" in row["equiv_id"] else row["equiv_id"]
                    if vm:
                        new_config = {key: value for key, value in config.items() if key not in _VM_SKU_KEYS}
                        return {**new_config, _VM_TARGET_KEYS[to_provider]: equiv_name}
                    target_key = instance_key
                    if to_provider == "gcp":
                        target_key = "machine_type" if instance_key == "instance_type" else instance_key
                    elif to_provider == "azure":
                        target_key = "vm_size" if instance_key == "instance_type" else instance_key
                    new_config = dict(config)
                    if target_key != instance_key:
                        del new_config[instance_key]
                    new_config[target_key] = equiv_name
                    return new_config
        except (KeyError, TypeError, AttributeError) as exc:
            log.debug("Instance config mapping failed for %s->%s: %s", from_provider, to_provider, exc)

        return unmapped_config

    def _price_component(
        self, comp: Component, default_provider: str, region: str, pricing_tier: str = "on_demand"
    ) -> float:
        """Get monthly cost for a single component. Kept for backward compatibility."""
        monthly, _conf, _est = self._price_component_with_meta(
            comp, default_provider, region, pricing_tier, _region_multiplier(region)
        )
        assert monthly is not None
        return monthly

    def _price_component_with_meta(
        self,
        comp: Component,
        default_provider: str,
        region: str,
        pricing_tier: str = "on_demand",
        region_mult: float = 1.0,
        *,
        require_known: bool = False,
    ) -> tuple[float | None, str, bool]:
        """Return (monthly_cost, confidence, is_estimated) for a single component.

        confidence: "high" for a real catalog row, "medium" for a catalog row
            rescaled by the static regional multiplier (no real row for that region),
            "low" for a formula/fallback price.
        is_estimated: True when the price is a formula/fallback, not catalog data.
        region_mult: pre-computed regional multiplier to apply to formula/fallback tiers.
        """
        provider = (comp.provider or default_provider).lower()
        config = comp.config or {}
        if VM_SERVICES.get(provider) == comp.service:
            if vm_count(config) == 0:
                return 0.0, "high", False
            sku = _source_vm_sku(config, provider)
            if require_known and (not isinstance(sku, str) or not sku.strip()):
                return None, "unknown", False
            if provider != "azure":
                config = {**config, "instance_type": sku}
        if (provider, comp.service) == ("aws", "ecs") and ecs_task_count(config) == 0:
            return 0.0, "high", False
        if (provider, comp.service) == ("aws", "rds"):
            config = {**config, "instance_class": rds_instance_class(config)}
        cloud_sql = provider == "gcp" and comp.service == "cloud_sql"
        by_class = comp.service in _RELATIONAL_DATABASES or comp.service in _CACHES
        base: float | None = None
        from_catalog = False
        confidence = "low"
        is_estimated = False

        # Tier 1: catalog DB (has instance-level pricing and pricing_tier support).
        # region_matched is True only when the catalog has a real pricing row for
        # this exact region (currently only possible for instance-priced compute
        # services) — otherwise we fall back to the us-east-1 baseline rescaled by
        # a static multiplier, which is an estimate, not verified catalog data.
        base, region_matched = self.catalog.get_service_pricing_with_match(
            comp.service,
            provider,
            config,
            pricing_tier=pricing_tier,
            region=region,
            require_known_sku=require_known or by_class,
        )
        # The catalog returns a typical price for a database or a cache without a class, or with an unknown one.
        typical = by_class and not cloud_sql and not any(config.get(key) for key in _CLASS_NAMES)
        if by_class and base is None and not require_known:
            typical = True
            base, region_matched = self.catalog.get_service_pricing_with_match(
                comp.service, provider, config, pricing_tier=pricing_tier, region=region
            )
        if base is not None:
            from_catalog = True
            if typical:
                base *= region_mult
                is_estimated = True
            elif region_matched:
                confidence = "high"
            elif _has_no_region_prices(provider, region):
                base *= region_mult
                is_estimated = True
            elif region_mult != 1.0 or (provider == "aws" and region not in REGION_MAP["aws"]):
                confidence = "medium"
                base *= region_mult
            else:
                # The catalog price applies as it is, without a factor.
                confidence = "high"

        if base is None and require_known:
            has_named_sku = (
                (provider == "azure" and comp.service == "virtual_machines" and virtual_machine_size(config))
                or (
                    comp.service in {"ec2", "compute_engine", "virtual_machines"}
                    and any(config.get(key) for key in ("instance_type", "machine_type", "vm_size"))
                )
            ) or (by_class and any(config.get(key) for key in _CLASS_NAMES))
            # Cloud SQL exports a concrete tier even when the design omits it.
            if has_named_sku or cloud_sql:
                return None, "unknown", False

        if base is None:
            # Tier 2: registry formula dispatch
            svc_def = self.registry.get(provider, comp.service)
            if svc_def:
                formula_fn = PRICING_FORMULAS.get(svc_def.pricing_formula)
                if formula_fn:
                    merged_config = dict(svc_def.default_config)
                    merged_config.update(config)
                    if comp.service == "gke":
                        merged_config["count"] = gke_node_count(config)
                    result = formula_fn(merged_config)
                    if result is not None and result >= 0:
                        tier_mult = _PRICING_MULTIPLIERS.get(pricing_tier, 1.0)
                        base = result * tier_mult * region_mult
                        is_estimated = True

        if base is None:
            if require_known and not has_managed_fallback(comp.service):
                return None, "unknown", False
            # Tier 3: static fallback — mark as low-confidence estimated
            base = default_managed_price(comp.service, config)
            tier_mult = _PRICING_MULTIPLIERS.get(pricing_tier, 1.0)
            base = base * tier_mult * region_mult
            is_estimated = True

        # Post-resolution multipliers (only for non-catalog tiers — catalog handles these internally)
        if not from_catalog and config.get("multi_az"):
            base *= 2.0

        if comp.service in _CONTAINER_ORCHESTRATION:
            has_explicit_count = (
                config.get("count", 1) > 1 or config.get("node_count", 0) > 1 or config.get("desired_count", 0) > 1
            )
            if not has_explicit_count:
                base *= 3

        return round(base, 2), confidence, is_estimated

    def _estimate_data_transfer(
        self, spec: ArchSpec, workload_profile: str | None = None, *, _unmapped: frozenset[str] = frozenset()
    ) -> tuple[float, list[int], list[int]]:
        """Estimate monthly data transfer (egress) costs from connections."""
        total = 0.0
        component_map = {c.id: c for c in spec.components}
        profile_default_gb = _PROFILE_TRANSFER_DEFAULTS.get(workload_profile or "", 0.0)
        saved_defaults = _saved_transfer_defaults(spec, _workload_provenance(spec)) if not workload_profile else set()

        omitted = []
        defaulted = []
        for index, conn in enumerate(spec.connections):
            source = component_map.get(conn.source)
            target = component_map.get(conn.target)
            if any(comp and comp.service == CALM_UNMAPPED_SERVICE for comp in (source, target)):
                omitted.append(index)
                continue
            gb = conn.estimated_monthly_gb
            if gb != 0 and (conn.source in _unmapped or conn.target in _unmapped):
                omitted.append(index)
                continue
            if gb is None:
                if not profile_default_gb:
                    omitted.append(index)
                    continue
                gb = profile_default_gb
                defaulted.append(index)
            if gb == 0:
                continue
            if not source:
                continue
            if index in saved_defaults:
                defaulted.append(index)

            src_provider = (source.provider or spec.provider).lower()
            tgt_provider = (target.provider or spec.provider).lower() if target else src_provider
            cross_provider = tgt_provider != src_provider

            if cross_provider:
                # Cross-cloud egress always uses the flat cross-provider rate
                rate = _EGRESS_RATES["cross_provider"]
            elif source.service in _SERVICE_EGRESS_OVERRIDES:
                # CDN/LB/object-storage intra-cloud have negotiated or cheaper rates
                rate = _SERVICE_EGRESS_OVERRIDES[source.service]
            else:
                provider_rates = _EGRESS_RATES.get(src_provider, {})
                rate = provider_rates.get("internet", _DEFAULT_EGRESS_RATE)

            total += gb * rate

        return round(total, 2), omitted, defaulted

    def _cost_notes(self, comp: Component) -> str:
        """Generate human-readable notes for a cost line item."""
        config = comp.config or {}
        provider = comp.provider.lower()
        parts: list[str] = []

        if provider == "aws" and comp.service == "ec2":
            instance_type = ec2_instance_type(config)
            if isinstance(instance_type, str):
                parts.append(instance_type)
        elif provider == "gcp" and comp.service == "compute_engine":
            machine_type = compute_machine_type(config)
            if isinstance(machine_type, str):
                parts.append(machine_type)
        elif provider == "azure" and comp.service == "virtual_machines":
            vm_size = virtual_machine_size(config)
            if isinstance(vm_size, str):
                parts.append(vm_size)
        elif comp.service == "gke" and "node_count" in config:
            parts.append(f"{config['node_count']} nodes")
        elif provider == "aws" and comp.service == "rds":
            parts.append(rds_instance_class(config))
        elif provider == "gcp" and comp.service == "cloud_sql":
            parts.append(cloud_sql_tier(config))
        elif "instance_type" in config:
            parts.append(config["instance_type"])
        elif "instance_class" in config:
            parts.append(config["instance_class"])
        elif "node_type" in config:
            parts.append(config["node_type"])
        elif "tier" in config:
            parts.append(config["tier"])
        elif "vm_size" in config:
            parts.append(config["vm_size"])

        if VM_SERVICES.get(provider) == comp.service and config.get("count") == 0:
            parts.append("0 replicas")
        elif config.get("count", 1) > 1:
            parts.append(f"{config['count']}x")

        if config.get("multi_az"):
            parts.append("Multi-AZ")

        if config.get("storage_gb"):
            parts.append(f"{config['storage_gb']}GB storage")

        if config.get("estimated_gb"):
            parts.append(f"{config['estimated_gb']}GB egress")

        if config.get("engine"):
            parts.append(config["engine"])

        return ", ".join(str(part) for part in parts if part is not None)
