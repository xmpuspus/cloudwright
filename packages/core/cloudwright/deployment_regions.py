"""Region evidence shared by design, pricing, and Terraform."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from cloudwright.catalog.store import is_azure_region, is_gcp_region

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


def gcp_provider_region(spec: ArchSpec) -> object:
    """Return the value Terraform passes to the Google provider."""
    # A design keeps the AWS default region until someone sets one, and Google refuses that name.
    return spec.metadata.get("gcp_region", spec.region if is_gcp_region(spec.region) else "us-central1")


def gcp_resource_location(component: Component, spec: ArchSpec) -> object:
    """Return the exported location, before assigning a zone to its region."""
    region = gcp_provider_region(spec)
    if component.service not in _GCP_RESOURCE_LOCATIONS:
        return region
    name, fallback = _GCP_RESOURCE_LOCATIONS[component.service]
    if name in component.config:
        return component.config[name]
    if not is_gcp_region(region) or region == "us-central1" or (fallback == "US" and region.startswith("us-")):
        return fallback
    # Each GCP region has a zone "b". Some, such as europe-west1, do not have a zone "a".
    return f"{region}-b" if component.service == "compute_engine" else region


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
