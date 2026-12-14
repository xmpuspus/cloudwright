"""Terraform state importer — parses .tfstate and produces an ArchSpec."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from cloudwright.importer.inventory import Coverage, DatedInventory, InventorySnapshot, ObservedResource
from cloudwright.importer.utils import align_ids
from cloudwright.spec import ArchSpec, Component, Connection

# Mapping: resource type prefix → provider name
_PROVIDER_PREFIXES = {
    "aws_": "aws",
    "google_": "gcp",
    "azurerm_": "azure",
    "azuread_": "azure",
}

# Canonical tier per service (presentation → data, 0=edge, 1=gateway, 2=compute, 3=data, 4=storage)
_TIER = {
    "cloudfront": 0,
    "cloud_cdn": 0,
    "azure_cdn": 0,
    "alb": 1,
    "nlb": 1,
    "cloud_load_balancing": 1,
    "app_gateway": 1,
    "azure_lb": 1,
    "waf": 1,
    "cloud_armor": 1,
    "azure_waf": 1,
    "api_gateway": 1,
    "cloud_api_gateway": 1,
    "api_management": 1,
    "route53": 1,
    "cloud_dns": 1,
    "azure_dns": 1,
    "ec2": 2,
    "compute_engine": 2,
    "virtual_machines": 2,
    "app_engine": 2,
    "lambda": 2,
    "cloud_functions": 2,
    "azure_functions": 2,
    "ecs": 2,
    "eks": 2,
    "fargate": 2,
    "gke": 2,
    "aks": 2,
    "cloud_run": 2,
    "container_apps": 2,
    "cognito": 1,
    "firebase_auth": 1,
    "azure_ad": 1,
    "rds": 3,
    "aurora": 3,
    "cloud_sql": 3,
    "azure_sql": 3,
    "dynamodb": 3,
    "firestore": 3,
    "cosmos_db": 3,
    "elasticache": 3,
    "memorystore": 3,
    "azure_cache": 3,
    "sqs": 3,
    "sns": 3,
    "pub_sub": 3,
    "service_bus": 3,
    "kinesis": 3,
    "dataflow": 3,
    "event_hubs": 3,
    "s3": 4,
    "cloud_storage": 4,
    "blob_storage": 4,
    "ebs": 4,
    "persistent_disk": 4,
    "managed_disks": 4,
}

_HARDCODED_TF_MAP: dict[str, str] = {
    # AWS
    "aws_instance": "ec2",
    "aws_launch_template": "ec2",
    "aws_autoscaling_group": "ec2",
    "aws_ecs_cluster": "ecs",
    "aws_ecs_service": "ecs",
    "aws_ecs_task_definition": "ecs",
    "aws_eks_cluster": "eks",
    "aws_eks_node_group": "eks",
    "aws_lambda_function": "lambda",
    "aws_db_instance": "rds",
    "aws_rds_cluster": "aurora",
    "aws_dynamodb_table": "dynamodb",
    "aws_s3_bucket": "s3",
    "aws_lb": "alb",
    "aws_alb": "alb",
    "aws_lb_target_group": "alb",
    "aws_cloudfront_distribution": "cloudfront",
    "aws_route53_zone": "route53",
    "aws_api_gateway_rest_api": "api_gateway",
    "aws_apigatewayv2_api": "api_gateway",
    "aws_wafv2_web_acl": "waf",
    "aws_cognito_user_pool": "cognito",
    "aws_elasticache_cluster": "elasticache",
    "aws_elasticache_replication_group": "elasticache",
    "aws_sqs_queue": "sqs",
    "aws_sns_topic": "sns",
    "aws_kinesis_stream": "kinesis",
    "aws_redshift_cluster": "redshift",
    "aws_sagemaker_endpoint": "sagemaker",
    "aws_nat_gateway": "nat_gateway",
    "aws_iam_role": "iam",
    "aws_iam_policy": "iam",
    "aws_kms_key": "kms",
    "aws_secretsmanager_secret": "secrets_manager",
    "aws_ecr_repository": "ecr",
    "aws_msk_cluster": "msk",
    "aws_sfn_state_machine": "step_functions",
    "aws_cloudwatch_log_group": "cloudwatch",
    "aws_cloudtrail": "cloudtrail",
    "aws_ebs_volume": "ebs",
    # GCP
    "google_compute_instance": "compute_engine",
    "google_container_cluster": "gke",
    "google_container_node_pool": "gke",
    "google_cloud_run_service": "cloud_run",
    "google_cloudfunctions_function": "cloud_functions",
    "google_cloudfunctions2_function": "cloud_functions",
    "google_sql_database_instance": "cloud_sql",
    "google_storage_bucket": "cloud_storage",
    "google_compute_backend_service": "cloud_load_balancing",
    "google_pubsub_topic": "pub_sub",
    "google_bigquery_dataset": "bigquery",
    "google_redis_instance": "memorystore",
    "google_spanner_instance": "spanner",
    "google_compute_address": "compute_engine",
    # Azure
    "azurerm_virtual_machine": "virtual_machines",
    "azurerm_linux_virtual_machine": "virtual_machines",
    "azurerm_windows_virtual_machine": "virtual_machines",
    "azurerm_kubernetes_cluster": "aks",
    "azurerm_function_app": "azure_functions",
    "azurerm_mssql_server": "azure_sql",
    "azurerm_mssql_database": "azure_sql",
    "azurerm_cosmosdb_account": "cosmos_db",
    "azurerm_storage_account": "blob_storage",
    "azurerm_redis_cache": "azure_cache",
    "azurerm_application_gateway": "app_gateway",
    "azurerm_lb": "azure_lb",
    "azurerm_cdn_profile": "azure_cdn",
    "azurerm_servicebus_namespace": "service_bus",
    "azurerm_eventhub_namespace": "event_hubs",
}

_REGISTRY_DIR = Path(__file__).parent.parent / "data" / "registry"


def _build_terraform_map() -> dict[str, str]:
    """Build terraform resource type → service_key map from registry YAML files."""
    tf_map: dict[str, str] = {}
    for yaml_path in _REGISTRY_DIR.glob("*.yaml"):
        data = yaml.safe_load(yaml_path.read_text())
        for provider_svcs in data.get("services", {}).values():
            if not isinstance(provider_svcs, dict):
                continue
            for service_key, svc in provider_svcs.items():
                for tf_type in (svc or {}).get("terraform_types", []):
                    if tf_type:
                        tf_map[tf_type] = service_key
    return tf_map


# Attributes to extract per service; checked in order, first match wins
_CONFIG_EXTRACTORS: list[tuple[str, list[str]]] = [
    ("instance_type", ["instance_type", "machine_type", "size", "vm_size", "node_type"]),
    ("engine", ["engine", "database_version"]),
    ("storage_gb", ["allocated_storage", "disk_size_gb", "size_gb", "storage_size"]),
    ("memory_mb", ["memory_size"]),
    ("count", ["desired_count", "node_count", "min_size", "num_nodes"]),
    ("instance_class", ["instance_class"]),
]

_BOOL_ATTRS = {
    "multi_az": "multi_az",
    "storage_encrypted": "encryption",
    "encryption_enabled": "encryption",
}


class TerraformStateImporter:
    """Parses Terraform state files (v3 and v4) into ArchSpec."""

    def __init__(self) -> None:
        self._tf_map = dict(_HARDCODED_TF_MAP)  # start with hardcoded fallbacks
        self._tf_map.update(_build_terraform_map())  # registry overrides take precedence

    @property
    def format_name(self) -> str:
        return "terraform"

    def can_import(self, path: str) -> bool:
        p = Path(path)
        return p.suffix == ".tfstate" or (p.suffix == ".json" and "tfstate" in p.name)

    def do_import(self, path: str, design_spec: ArchSpec | None = None) -> ArchSpec:
        data = json.loads(Path(path).read_text())
        version = data.get("version", 4)
        resources = self._parse_v3(data) if version <= 3 else self._parse_v4(data)
        spec = self._build_spec(resources, path)
        if design_spec:
            spec = align_ids(spec, design_spec)
        return spec

    def read_observation(
        self,
        path: str,
        *,
        observed_at: datetime,
        provider: str,
        region: str,
        coverage: Coverage = "partial",
    ) -> DatedInventory:
        """Read only observed attributes, with an explicitly supplied time and scope."""
        data = json.loads(Path(path).read_text())
        if not isinstance(data, dict) or data.get("version") not in {3, 4}:
            raise ValueError("Terraform observation requires a version 3 or version 4 state file")
        resources = self._parse_v3(data) if data["version"] == 3 else self._parse_v4(data)
        observed = []
        unobserved = set()
        for resource in resources:
            kind = resource["type"]
            resource_provider = next(
                (val for prefix, val in _PROVIDER_PREFIXES.items() if kind.startswith(prefix)), None
            )
            if resource_provider is not None and resource_provider != provider:
                unobserved.add(resource_provider)
                continue
            identity = resource["id"]
            if not isinstance(identity, str) or not identity:
                index = resource.get("index_key")
                address = ".".join(filter(None, (resource["module"], kind, resource["name"])))
                identity = address if index is None else f"{address}[{json.dumps(index)}]"
            observed.append(
                ObservedResource(
                    id=identity, service=self._tf_map.get(kind, kind), **_observed_config(resource["attributes"])
                )
            )
        if coverage == "denied":
            observed = []
        elif unobserved:
            coverage = "partial"
        return DatedInventory(
            origin="terraform-state",
            provider=provider,
            region=region,
            snapshots=[
                InventorySnapshot(at=observed_at, resources=observed, coverage=coverage, unobserved=sorted(unobserved))
            ],
        )

    # Parsing

    def _parse_v3(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        resources = []
        for module in data.get("modules", []):
            module_path = ".".join(module.get("path", ["root"])[1:])
            for addr, res in module.get("resources", {}).items():
                if res.get("mode") == "data":
                    continue
                primary = res.get("primary", {})
                resources.append(
                    {
                        "type": res["type"],
                        "name": res.get("name", addr.split(".")[-1]),
                        "module": module_path,
                        "attributes": primary.get("attributes", {}),
                        "id": primary.get("id", ""),
                    }
                )
        return resources

    def _parse_v4(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        resources = []
        for res in data.get("resources", []):
            if res.get("mode") == "data":
                continue
            module = res.get("module", "")
            for instance in res.get("instances", []):
                attrs = instance.get("attributes", {})
                resources.append(
                    {
                        "type": res["type"],
                        "name": res["name"],
                        "module": module,
                        "attributes": attrs,
                        "id": attrs.get("id", ""),
                        "index_key": instance.get("index_key"),
                    }
                )
        return resources

    # ArchSpec construction

    def _detect_provider(self, resources: list[dict[str, Any]]) -> str:
        counts: dict[str, int] = {"aws": 0, "gcp": 0, "azure": 0}
        for res in resources:
            for prefix, provider in _PROVIDER_PREFIXES.items():
                if res["type"].startswith(prefix):
                    counts[provider] += 1
                    break
        return max(counts, key=lambda k: counts[k]) if any(counts.values()) else "aws"

    def _build_spec(self, resources: list[dict[str, Any]], path: str) -> ArchSpec:
        provider = self._detect_provider(resources)
        name = _derive_name(path)

        components: list[Component] = []
        # service_key → first component with that service (for connection inference)
        svc_to_comp: dict[str, Component] = {}

        for res in resources:
            service_key = self._tf_map.get(res["type"])
            if service_key is None:
                continue

            comp_id = _make_id(service_key, res["name"], svc_to_comp)
            config = _extract_config(res["attributes"])
            svc_label = service_key.replace("_", " ").title()

            comp = Component(
                id=comp_id,
                service=service_key,
                provider=provider,
                label=svc_label,
                tier=_TIER.get(service_key, 2),
                config=config,
            )
            components.append(comp)
            svc_to_comp.setdefault(service_key, comp)

        connections = _infer_connections(svc_to_comp)
        return ArchSpec(name=name, provider=provider, components=components, connections=connections)


# Helpers


def _observed_config(attrs: dict[str, Any]) -> dict[str, Any]:
    """Keep allowlisted scalar values, including explicit false and zero."""
    config = {}
    for key, names in _CONFIG_EXTRACTORS:
        if key not in {"instance_type", "engine", "storage_gb", "memory_mb", "count", "instance_class"}:
            continue
        for name in names:
            raw = attrs.get(name)
            if raw is None or raw == "" or not isinstance(raw, (int, float, str)) or isinstance(raw, bool):
                continue
            if key in {"storage_gb", "memory_mb", "count"} and isinstance(raw, str) and raw.isdecimal():
                raw = int(raw)
            if key == "instance_type" and isinstance(raw, str):
                raw = raw.rsplit("/", 1)[-1]
            config[key] = raw
            break
    for name, key in _BOOL_ATTRS.items():
        raw = attrs.get(name)
        if isinstance(raw, bool):
            config[key] = raw
        elif isinstance(raw, str) and raw.lower() in {"true", "false"}:
            config[key] = raw.lower() == "true"
    return config


def _extract_config(attrs: dict[str, Any]) -> dict[str, Any]:
    config: dict[str, Any] = {}

    for config_key, attr_names in _CONFIG_EXTRACTORS:
        for attr in attr_names:
            val = attrs.get(attr)
            if val is not None and val != "" and val != 0:
                try:
                    val = int(val) if config_key in ("storage_gb", "count") else val
                except (TypeError, ValueError):
                    pass
                # GCP machine_type comes as zones/ZONE/machineTypes/TYPE — strip path
                if config_key == "instance_type" and isinstance(val, str) and "/" in val:
                    val = val.rsplit("/", 1)[-1]
                config[config_key] = val
                break

    for attr, config_key in _BOOL_ATTRS.items():
        if attrs.get(attr):
            config[config_key] = True

    return config


def _make_id(service_key: str, resource_name: str, existing: dict[str, Component]) -> str:
    """Generate a unique IaC-safe component ID."""
    if service_key not in existing:
        return _safe_id(service_key)
    # Already have this service — suffix with resource name to disambiguate
    candidate = _safe_id(f"{service_key}_{resource_name}")
    # Avoid collisions with already-generated IDs
    used = {c.id for c in existing.values()}
    if candidate not in used:
        return candidate
    return _safe_id(f"{service_key}_{resource_name}_2")


def _safe_id(name: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", name).strip("_")
    if not safe or not (safe[0].isalpha() or safe[0] == "_"):
        safe = "svc_" + safe
    return safe[:64]


def _derive_name(path: str) -> str:
    stem = Path(path).stem
    return stem.replace("_", " ").replace("-", " ").title()


def _infer_connections(svc_to_comp: dict[str, Component]) -> list[Connection]:
    """Heuristic wiring between recognized service pairs."""
    conns: list[Connection] = []

    def get(*keys: str) -> Component | None:
        for k in keys:
            if k in svc_to_comp:
                return svc_to_comp[k]
        return None

    lb = get("alb", "nlb", "cloud_load_balancing", "app_gateway", "azure_lb")
    cdn = get("cloudfront", "cloud_cdn", "azure_cdn")
    compute = get("ec2", "ecs", "eks", "fargate", "compute_engine", "virtual_machines", "cloud_run", "gke", "aks")
    fn = get("lambda", "cloud_functions", "azure_functions")
    api = get("api_gateway", "cloud_api_gateway", "api_management")
    db = get("rds", "aurora", "cloud_sql", "azure_sql", "dynamodb", "firestore", "cosmos_db")
    cache = get("elasticache", "memorystore", "azure_cache")
    storage = get("s3", "cloud_storage", "blob_storage")
    queue = get("sqs", "pub_sub", "service_bus")
    app = compute or fn  # primary application layer

    if cdn and lb:
        conns.append(Connection(source=cdn.id, target=lb.id, label="HTTPS", protocol="HTTPS", port=443))
    elif cdn and compute:
        conns.append(Connection(source=cdn.id, target=compute.id, label="HTTPS", protocol="HTTPS", port=443))

    if lb and compute:
        conns.append(Connection(source=lb.id, target=compute.id, label="HTTP", protocol="HTTP", port=80))

    if api and fn:
        conns.append(Connection(source=api.id, target=fn.id, label="invoke"))
    elif api and compute:
        conns.append(Connection(source=api.id, target=compute.id, label="HTTP", protocol="HTTP", port=80))

    if app and db:
        conns.append(Connection(source=app.id, target=db.id, label="SQL", protocol="TCP"))
    if app and cache:
        conns.append(Connection(source=app.id, target=cache.id, label="cache", protocol="TCP"))
    if app and storage:
        conns.append(Connection(source=app.id, target=storage.id, label="read/write"))
    if app and queue:
        conns.append(Connection(source=app.id, target=queue.id, label="enqueue"))

    return conns
