"""Region evidence shared by design checks and compliance validators."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec

GCP_COMPUTE_DEFAULT_ZONE = "us-central1-a"
_GCP_ZONE = re.compile(r"([a-z]+-[a-z]+\d+)-[a-z]")


def deployment_locations(spec: ArchSpec) -> list[tuple[str, str | None]]:
    """Return locations declared by the design and effective Terraform options."""
    locations = [(spec.provider, spec.region)]
    providers = {spec.provider, *(component.provider for component in spec.components)}
    if "gcp" in providers and "gcp_region" in spec.metadata:
        gcp_region = spec.metadata["gcp_region"]
        locations.append(("gcp", gcp_region if isinstance(gcp_region, str) else None))
    for component in spec.components:
        provider = component.provider or spec.provider
        region = component.config.get("region", spec.region)
        locations.append((provider, region if isinstance(region, str) else None))
        if provider == "gcp" and component.service == "compute_engine":
            zone = component.config.get("zone", GCP_COMPUTE_DEFAULT_ZONE)
            match = _GCP_ZONE.fullmatch(zone) if isinstance(zone, str) else None
            locations.append((provider, match[1] if match else None))
    return locations
