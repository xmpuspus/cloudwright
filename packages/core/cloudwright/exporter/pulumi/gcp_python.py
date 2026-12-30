"""GCP Pulumi Python renderers (uses ``pulumi_gcp``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cloudwright.deployment_regions import gcp_provider_region, gcp_resource_location, gke_nodes
from cloudwright.exporter.pulumi.common import _dns_name, _py_string, _var_name, python_replica_name, python_replicas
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
    var = _var_name(c, spec, typescript=False)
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
            f"{var} = gcp.compute.Instance(",
            f"    {python_replica_name(c.id, count, index, replicas)},",
            f"    name={python_replica_name(name, count, index, replicas)},",
            f"    machine_type={_py_string(machine_type)},",
            f"    zone={_py_string(zone)},",
            "    boot_disk=gcp.compute.InstanceBootDiskArgs(",
            "        initialize_params=gcp.compute.InstanceBootDiskInitializeParamsArgs(",
            '            image="debian-cloud/debian-11",',
            "        ),",
            "    ),",
            "    network_interfaces=[gcp.compute.InstanceNetworkInterfaceArgs(",
            '        network="default",',
            "    )],",
            f'    labels={{"name": {_py_string(_dns_name(label))}}},',
            ")",
        ]
        lines = python_replicas(lines, count, index)

    elif svc == "cloud_sql":
        db_version = cfg.get("database_version", "POSTGRES_15")
        region = gcp_resource_location(c, spec, pulumi=True)
        settings = [f"        tier={_py_string(cloud_sql_tier(cfg))},"]
        storage_gb = cloud_sql_storage_gb(cfg)
        if storage_gb:
            settings.append(f"        disk_size={storage_gb},")
        options = ['    opts=pulumi.ResourceOptions(ignore_changes=["settings.diskSize"]),'] if storage_gb else []
        availability = cloud_sql_availability(cfg)
        if availability is not None:
            settings.append(f"        availability_type={_py_string(availability)},")
        if availability == "REGIONAL":
            recovery = cloud_sql_recovery_setting(db_version)
            settings += [
                "        backup_configuration=gcp.sql.DatabaseInstanceSettingsBackupConfigurationArgs(",
                "            enabled=True,",
                f"            {recovery}=True,",
                "        ),",
            ]
        lines += [
            f"{var} = gcp.sql.DatabaseInstance(",
            f"    {_py_string(c.id)},",
            f"    name={_py_string(name)},",
            f"    database_version={_py_string(db_version)},",
            *([f"    region={_py_string(region)},"] if region else []),
            "    settings=gcp.sql.DatabaseInstanceSettingsArgs(",
            *settings,
            "    ),",
            "    deletion_protection=True,",
            *options,
            ")",
        ]

    elif svc == "cloud_storage":
        location = gcp_resource_location(c, spec, pulumi=True)
        lines += [
            f"{var} = gcp.storage.Bucket(",
            f"    {_py_string(c.id)},",
            f"    name={_py_string(name)},",
            f"    location={_py_string(location)},",
            "    uniform_bucket_level_access=True,",
            '    public_access_prevention="enforced",',
            "    versioning=gcp.storage.BucketVersioningArgs(enabled=True),",
            f'    labels={{"name": {_py_string(_dns_name(label))}}},',
            ")",
        ]

    elif svc == "gke":
        location = gcp_resource_location(c, spec)
        machine_type = cfg.get("machine_type", "e2-medium")
        in_each_zone, total = gke_nodes(c, spec)
        lines += [
            f"{var} = gcp.container.Cluster(",
            f"    {_py_string(c.id)},",
            f"    name={_py_string(name)},",
            f"    location={_py_string(location)},",
            *([f"    # {GKE_ZONES_NOTE}"] if total != in_each_zone else []),
            f"    initial_node_count={in_each_zone},",
            "    node_config=gcp.container.ClusterNodeConfigArgs(",
            f"        machine_type={_py_string(machine_type)},",
            "    ),",
            ")",
        ]

    elif svc == "cloud_run":
        location = gcp_resource_location(c, spec)
        image = cfg.get("image", "gcr.io/cloudrun/hello")
        lines += [
            f"{var} = gcp.cloudrunv2.Service(",
            f"    {_py_string(c.id)},",
            f"    name={_py_string(name)},",
            f"    location={_py_string(location)},",
            "    template=gcp.cloudrunv2.ServiceTemplateArgs(",
            "        containers=[gcp.cloudrunv2.ServiceTemplateContainerArgs(",
            f"            image={_py_string(image)},",
            "        )],",
            "    ),",
            ")",
        ]

    elif svc == "pub_sub":
        lines += [
            f"{var} = gcp.pubsub.Topic(",
            f"    {_py_string(c.id)},",
            f"    name={_py_string(name)},",
            f'    labels={{"name": {_py_string(_dns_name(label))}}},',
            ")",
        ]

    elif svc == "bigquery":
        location = gcp_resource_location(c, spec)
        lines += [
            f"{var} = gcp.bigquery.Dataset(",
            f"    {_py_string(c.id)},",
            f"    dataset_id={_py_string(c.id)},",
            f"    location={_py_string(location)},",
            f'    labels={{"name": {_py_string(_dns_name(label))}}},',
            ")",
        ]

    else:
        lines.append("# Unsupported GCP service")

    return "\n".join(lines)


def render_gcp_preamble(spec: "ArchSpec") -> list[str]:
    project = (spec.metadata or {}).get("gcp_project", "my-gcp-project")
    region = gcp_provider_region(spec)
    return [
        "import pulumi_gcp as gcp",
        "",
        f"gcp_project = {_py_string(project)}",
        f"gcp_region = {_py_string(region)}",
        "",
    ]
