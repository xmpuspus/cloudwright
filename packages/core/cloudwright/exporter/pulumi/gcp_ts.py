"""GCP Pulumi TypeScript renderers (uses ``@pulumi/gcp``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cloudwright.deployment_regions import gcp_provider_region, gcp_resource_location, gke_nodes
from cloudwright.exporter.pulumi.common import _dns_name, _ts_string, _var_name, ts_replica_name, ts_replicas
from cloudwright.exporter.replicas import ReplicaNames
from cloudwright.providers import vm_count
from cloudwright.providers.gcp import (
    GKE_ZONES_NOTE,
    cloud_sql_availability,
    cloud_sql_recovery_setting,
    cloud_sql_storage_gb,
    cloud_sql_tier,
    compute_machine_type,
)

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec, Component


SUPPORTED: set[str] = {
    "compute_engine",
    "gke",
    "cloud_sql",
    "cloud_storage",
    "cloud_run",
    "pub_sub",
    "bigquery",
}


def render_resource(c: "Component", spec: "ArchSpec", replicas: ReplicaNames | None = None) -> str:
    svc = c.service
    cfg = c.config
    var = _var_name(c, spec, typescript=True)
    name = _dns_name(c.id)
    label = c.label or c.id
    lines: list[str] = []

    if svc == "compute_engine":
        machine_type = compute_machine_type(cfg)
        zone = gcp_resource_location(c, spec)
        count = vm_count(cfg)
        replicas = replicas or ReplicaNames(spec)
        index = f"{var}_replica"
        lines += [
            f"const {var} = new gcp.compute.Instance({ts_replica_name(c.id, count, index, replicas)}, {{",
            f"  name: {ts_replica_name(name, count, index, replicas)},",
            f"  machineType: {_ts_string(machine_type)},",
            f"  zone: {_ts_string(zone)},",
            "  bootDisk: {",
            "    initializeParams: {",
            '      image: "debian-cloud/debian-11",',
            "    },",
            "  },",
            "  networkInterfaces: [{",
            '    network: "default",',
            "  }],",
            "  labels: {",
            f"    name: {_ts_string(_dns_name(label))},",
            "  },",
            "});",
        ]
        lines = ts_replicas(lines, count, index)

    elif svc == "cloud_sql":
        db_version = cfg.get("database_version", "POSTGRES_15")
        region = gcp_resource_location(c, spec, pulumi=True)
        settings = [f"    tier: {_ts_string(cloud_sql_tier(cfg))},"]
        storage_gb = cloud_sql_storage_gb(cfg)
        if storage_gb:
            settings.append(f"    diskSize: {storage_gb},")
        closing = '}, { ignoreChanges: ["settings.diskSize"] });' if storage_gb else "});"
        availability = cloud_sql_availability(cfg)
        if availability is not None:
            settings.append(f"    availabilityType: {_ts_string(availability)},")
        if availability == "REGIONAL":
            recovery = {
                "binary_log_enabled": "binaryLogEnabled",
                "point_in_time_recovery_enabled": "pointInTimeRecoveryEnabled",
            }[cloud_sql_recovery_setting(db_version)]
            settings += [
                "    backupConfiguration: {",
                "      enabled: true,",
                f"      {recovery}: true,",
                "    },",
            ]
        lines += [
            f"const {var} = new gcp.sql.DatabaseInstance({_ts_string(c.id)}, {{",
            f"  name: {_ts_string(name)},",
            f"  databaseVersion: {_ts_string(db_version)},",
            *([f"  region: {_ts_string(region)},"] if region else []),
            "  settings: {",
            *settings,
            "  },",
            "  deletionProtection: true,",
            closing,
        ]

    elif svc == "cloud_storage":
        location = gcp_resource_location(c, spec, pulumi=True)
        lines += [
            f"const {var} = new gcp.storage.Bucket({_ts_string(c.id)}, {{",
            f"  name: {_ts_string(name)},",
            f"  location: {_ts_string(location)},",
            "  uniformBucketLevelAccess: true,",
            '  publicAccessPrevention: "enforced",',
            "  versioning: { enabled: true },",
            "  labels: {",
            f"    name: {_ts_string(_dns_name(label))},",
            "  },",
            "});",
        ]

    elif svc == "gke":
        location = gcp_resource_location(c, spec)
        machine_type = cfg.get("machine_type", "e2-medium")
        in_each_zone, total = gke_nodes(c, spec)
        lines += [
            f"const {var} = new gcp.container.Cluster({_ts_string(c.id)}, {{",
            f"  name: {_ts_string(name)},",
            f"  location: {_ts_string(location)},",
            *([f"  // {GKE_ZONES_NOTE}"] if total != in_each_zone else []),
            f"  initialNodeCount: {in_each_zone},",
            "  nodeConfig: {",
            f"    machineType: {_ts_string(machine_type)},",
            "  },",
            "});",
        ]

    elif svc == "cloud_run":
        location = gcp_resource_location(c, spec)
        image = cfg.get("image", "gcr.io/cloudrun/hello")
        lines += [
            f"const {var} = new gcp.cloudrunv2.Service({_ts_string(c.id)}, {{",
            f"  name: {_ts_string(name)},",
            f"  location: {_ts_string(location)},",
            "  template: {",
            "    containers: [{",
            f"      image: {_ts_string(image)},",
            "    }],",
            "  },",
            "});",
        ]

    elif svc == "pub_sub":
        lines += [
            f"const {var} = new gcp.pubsub.Topic({_ts_string(c.id)}, {{",
            f"  name: {_ts_string(name)},",
            "  labels: {",
            f"    name: {_ts_string(_dns_name(label))},",
            "  },",
            "});",
        ]

    elif svc == "bigquery":
        location = gcp_resource_location(c, spec)
        lines += [
            f"const {var} = new gcp.bigquery.Dataset({_ts_string(c.id)}, {{",
            f"  datasetId: {_ts_string(c.id)},",
            f"  location: {_ts_string(location)},",
            "  labels: {",
            f"    name: {_ts_string(_dns_name(label))},",
            "  },",
            "});",
        ]

    else:
        lines.append("// Unsupported GCP service")

    return "\n".join(lines)


def render_gcp_preamble(spec: "ArchSpec") -> list[str]:
    project = (spec.metadata or {}).get("gcp_project", "my-gcp-project")
    region = gcp_provider_region(spec)
    return [
        'import * as gcp from "@pulumi/gcp";',
        "",
        f"const gcpProject = {_ts_string(project)};",
        f"const gcpRegion = {_ts_string(region)};",
        "",
    ]
