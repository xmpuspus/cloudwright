"""GCP resource HCL renderers.

User-controlled string fields (``c.id``, ``c.label``, region, metadata) are
emitted via :func:`_hcl_quote` so they cannot break out of their HCL string
literal.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cloudwright.deployment_regions import gcp_region_name, gcp_resource_location, gke_nodes
from cloudwright.exporter.replicas import ReplicaNames
from cloudwright.exporter.terraform.common import _hcl_num, _hcl_quote, replica_name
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

RESOURCES: dict[str, str] = {
    "compute_engine": "google_compute_instance",
    "cloud_sql": "google_sql_database_instance",
    "cloud_storage": "google_storage_bucket",
    "gke": "google_container_cluster",
    "cloud_functions": "google_cloudfunctions2_function",
    "cloud_run": "google_cloud_run_v2_service",
    "pub_sub": "google_pubsub_topic",
    "memorystore": "google_redis_instance",
    "cloud_cdn": "google_compute_backend_service",
    "cloud_load_balancing": "google_compute_backend_service",
    "bigquery": "google_bigquery_dataset",
}


def _label_value(label: str) -> str:
    """GCP labels must be lowercase letters, digits, dashes, underscores."""
    return label.lower().replace(" ", "-")


def render_resource(c: "Component", spec: "ArchSpec", replicas: ReplicaNames | None = None) -> str:
    svc = c.service
    cfg = c.config
    lines: list[str] = []
    safe_id = c.id.replace("_", "-")

    if svc == "compute_engine":
        machine_type = compute_machine_type(cfg)
        count = vm_count(cfg)
        replicas = replicas or ReplicaNames(spec)
        lines += [
            f'resource "google_compute_instance" "{c.id}" {{',
            *([f"  count        = {count}"] if count != 1 else []),
            f"  name         = {replica_name(safe_id, count, replicas)}",
            f"  machine_type = {_hcl_quote(machine_type)}",
            f"  zone         = {_hcl_quote(gcp_resource_location(c, spec))}",
            "  boot_disk {",
            "    initialize_params {",
            '      image = "debian-cloud/debian-11"',
            "    }",
            "  }",
            "  network_interface {",
            '    network = "default"',
            "  }",
            "  labels = {",
            f"    name = {_hcl_quote(_label_value(c.label))}",
            "  }",
            "}",
        ]

    elif svc == "cloud_sql":
        db_version = cfg.get("database_version", "POSTGRES_15")
        settings = [f"    tier = {_hcl_quote(cloud_sql_tier(cfg))}"]
        storage_gb = cloud_sql_storage_gb(cfg)
        if storage_gb:
            settings.append(f"    disk_size = {storage_gb}")
        lifecycle = ["  lifecycle {", "    ignore_changes = [settings[0].disk_size]", "  }"] if storage_gb else []
        availability = cloud_sql_availability(cfg)
        if availability is not None:
            settings.append(f"    availability_type = {_hcl_quote(availability)}")
        if availability == "REGIONAL":
            recovery = cloud_sql_recovery_setting(db_version)
            settings += ["    backup_configuration {", "      enabled = true", f"      {recovery} = true", "    }"]
        # Without its own region, an instance follows the provider, which can read GOOGLE_REGION.
        own_region = gcp_region_name(cfg.get("region")) if spec.metadata.get("gcp_use_design_region") is True else None
        lines += [
            f'resource "google_sql_database_instance" "{c.id}" {{',
            f"  name             = {_hcl_quote(safe_id)}",
            f"  database_version = {_hcl_quote(db_version)}",
            *([f"  region           = {_hcl_quote(own_region)}"] if own_region else []),
            "  settings {",
            *settings,
            "  }",
            "  deletion_protection = false",
            *lifecycle,
            "}",
        ]

    elif svc == "cloud_storage":
        lines += [
            f'resource "google_storage_bucket" "{c.id}" {{',
            f"  name     = {_hcl_quote(safe_id)}",
            f"  location = {_hcl_quote(gcp_resource_location(c, spec))}",
            "  labels = {",
            f"    name = {_hcl_quote(_label_value(c.label))}",
            "  }",
            "}",
        ]

    elif svc == "gke":
        in_each_zone, total = gke_nodes(c, spec)
        lines += [
            f'resource "google_container_cluster" "{c.id}" {{',
            f"  name     = {_hcl_quote(safe_id)}",
            f"  location = {_hcl_quote(gcp_resource_location(c, spec))}",
            *([f"  # {GKE_ZONES_NOTE}"] if total != in_each_zone else []),
            f"  initial_node_count = {in_each_zone}",
            "  node_config {",
            f"    machine_type = {_hcl_quote(cfg.get('machine_type', 'e2-medium'))}",
            "  }",
            "}",
        ]

    elif svc == "cloud_functions":
        lines += [
            f'resource "google_cloudfunctions2_function" "{c.id}" {{',
            f"  name     = {_hcl_quote(safe_id)}",
            f"  location = {_hcl_quote(gcp_resource_location(c, spec))}",
            "  build_config {",
            f"    runtime     = {_hcl_quote(cfg.get('runtime', 'python311'))}",
            f"    entry_point = {_hcl_quote(cfg.get('entry_point', 'main'))}",
            "    source {",
            "      storage_source {",
            '        bucket = "source-bucket"',
            '        object = "source.zip"',
            "      }",
            "    }",
            "  }",
            "  service_config {",
            f"    max_instance_count = {_hcl_num(cfg.get('max_instances', 10), 10)}",
            "  }",
            "}",
        ]

    elif svc == "cloud_run":
        lines += [
            f'resource "google_cloud_run_v2_service" "{c.id}" {{',
            f"  name     = {_hcl_quote(safe_id)}",
            f"  location = {_hcl_quote(gcp_resource_location(c, spec))}",
            "  template {",
            "    containers {",
            f"      image = {_hcl_quote(cfg.get('image', 'gcr.io/cloudrun/hello'))}",
            "    }",
            "  }",
            "}",
        ]

    elif svc == "pub_sub":
        lines += [
            f'resource "google_pubsub_topic" "{c.id}" {{',
            f"  name   = {_hcl_quote(safe_id)}",
            "  labels = {",
            f"    name = {_hcl_quote(_label_value(c.label))}",
            "  }",
            "}",
        ]

    elif svc == "memorystore":
        lines += [
            f'resource "google_redis_instance" "{c.id}" {{',
            f"  name           = {_hcl_quote(safe_id)}",
            '  tier           = "BASIC"',
            f"  memory_size_gb = {_hcl_num(cfg.get('memory_size_gb', 1), 1)}",
            f"  region         = {_hcl_quote(gcp_resource_location(c, spec))}",
            "}",
        ]

    elif svc in ("cloud_cdn", "cloud_load_balancing"):
        lines += [
            f'resource "google_compute_backend_service" "{c.id}" {{',
            f"  name = {_hcl_quote(safe_id)}",
            "}",
        ]

    elif svc == "bigquery":
        lines += [
            f'resource "google_bigquery_dataset" "{c.id}" {{',
            f"  dataset_id = {_hcl_quote(c.id)}",
            f"  location   = {_hcl_quote(gcp_resource_location(c, spec))}",
            "  labels = {",
            f"    name = {_hcl_quote(_label_value(c.label))}",
            "  }",
            "}",
        ]

    else:
        return "# Unsupported GCP service"

    return "\n".join(lines)
