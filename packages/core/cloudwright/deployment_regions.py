"""Region evidence shared by design, pricing, and Terraform."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from cloudwright.catalog.store import is_azure_region, is_gcp_region
from cloudwright.providers.gcp import GKE_NODE_COUNT_KEYS, gke_node_count

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec, Component

_GCP_ZONE = re.compile(r"([a-z]+-[a-z]+\d+)-[a-z]")
# The setting of each service, and its location in a design without a GCP region or in us-central1.
_GCP_RESOURCE_LOCATIONS = {
    "compute_engine": ("zone", "us-central1-a"),
    "gke": ("location", "us-central1"),
    "cloud_storage": ("location", "US"),
    "cloud_functions": ("location", "us-central1"),
    "cloud_run": ("location", "us-central1"),
    "memorystore": ("region", "us-central1"),
    "bigquery": ("location", "US"),
}


def gcp_region_name(value: object) -> str | None:
    """Read a GCP region from its own name or from the name of one of its zones."""
    if is_gcp_region(value):
        return value
    zone = _GCP_ZONE.fullmatch(value) if isinstance(value, str) else None
    return zone[1] if zone else None


def gcp_provider_region(spec: ArchSpec) -> object:
    """Return the value Terraform passes to the Google provider."""
    # A design keeps the AWS default region until someone sets one, and Google refuses that name.
    return spec.metadata.get("gcp_region") or gcp_region_name(spec.region) or "us-central1"


def gcp_resource_location(component: Component, spec: ArchSpec, *, pulumi: bool = False) -> object:
    """Return the exported location, before assigning a zone to its region."""
    use_design_region = spec.metadata.get("gcp_use_design_region") is True
    name, fallback = _GCP_RESOURCE_LOCATIONS.get(component.service, ("region", None))
    place = component.config.get(name)
    if not use_design_region:
        if component.service == "cloud_sql":
            # Pulumi used the stack's default provider. Terraform used its provider block.
            return None if pulumi else gcp_provider_region(spec)
        if component.service == "cloud_storage" and not pulumi:
            # A provider comparison can choose a location for a newly mapped bucket.
            mapped_buckets = spec.metadata.get("gcp_mapped_buckets")
            if not isinstance(mapped_buckets, list) or component.id not in mapped_buckets:
                # Terraform used US even when the design set a bucket location.
                return fallback
        if fallback:
            return place or fallback
    if fallback and place:
        return place
    region = gcp_region_name(component.config.get("region")) or gcp_provider_region(spec)
    if not fallback:
        return region
    if not is_gcp_region(region) or (fallback == "US" and region.startswith("us-")):
        return fallback
    if component.service != "compute_engine":
        return region
    # Each GCP region has a zone "b". Some, such as europe-west1, do not have a zone "a".
    return fallback if region == "us-central1" else f"{region}-b"


def gke_nodes(component: Component, spec: ArchSpec) -> tuple[int, int]:
    """Return the number of nodes in each zone, and the total.

    A cluster in a region starts ``initial_node_count`` nodes in each of three zones.
    ``node_count`` and ``num_nodes`` hold the total that the design wants.
    """
    location = gcp_resource_location(component, spec)
    zones = 1 if isinstance(location, str) and _GCP_ZONE.fullmatch(location) else 3
    config = component.config
    in_each_zone = gke_node_count(config)
    if "initial_node_count" not in config and any(key in config for key in GKE_NODE_COUNT_KEYS):
        in_each_zone = -(-in_each_zone // zones)
    return in_each_zone, in_each_zone * zones


def gcp_deployment_region(component: Component, spec: ArchSpec) -> str | None:
    location = gcp_resource_location(component, spec)
    if not isinstance(location, str) or not location:
        return None
    if component.service in {"compute_engine", "gke"}:
        match = _GCP_ZONE.fullmatch(location)
        if match:
            return match[1]
        if component.service == "compute_engine":
            return None
    return location


def azure_resource_group_region(spec: ArchSpec) -> str:
    """Choose the Azure region for the shared resource group."""
    if spec.provider.lower() == "azure" and is_azure_region(spec.region):
        return spec.region
    return "eastus"


def deployment_locations(spec: ArchSpec) -> list[tuple[str, str | None]]:
    """Return locations declared by the design and effective Terraform locations."""
    locations = [(spec.provider, spec.region)]
    providers = {spec.provider.lower(), *(component.provider.lower() for component in spec.components)}
    if "gcp" in providers and "gcp_region" in spec.metadata:
        region_override = gcp_provider_region(spec)
        locations.append(("gcp", region_override if isinstance(region_override, str) else None))
    for component in spec.components:
        provider = component.provider or spec.provider
        if "region" in component.config:
            declared = component.config["region"]
            locations.append((provider, declared if isinstance(declared, str) else None))
        if provider.lower() == "gcp":
            locations.append((provider, gcp_deployment_region(component, spec)))
        elif provider.lower() == "azure":
            locations.append((provider, azure_resource_group_region(spec)))
        elif provider.lower() == "aws" or "region" not in component.config:
            locations.append((provider, spec.region))
    return locations
