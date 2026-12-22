"""Cloud provider service definitions and mappings."""

from typing import TYPE_CHECKING

from cloudwright.errors import SpecValueError
from cloudwright.prompts import PROVIDER_SERVICES
from cloudwright.providers.aws import AWS_SERVICES, ecs_task_count, rds_storage_gb
from cloudwright.providers.azure import AZURE_SERVICES
from cloudwright.providers.databricks import DATABRICKS_SERVICES
from cloudwright.providers.gcp import GCP_SERVICES, cloud_sql_availability, cloud_sql_storage_gb, gke_node_count
from cloudwright.quantities import whole_number

if TYPE_CHECKING:
    from cloudwright.registry import ServiceRegistry
    from cloudwright.spec import ArchSpec

PROVIDERS = {
    "aws": AWS_SERVICES,
    "gcp": GCP_SERVICES,
    "azure": AZURE_SERVICES,
    "databricks": DATABRICKS_SERVICES,
}

VM_SERVICES = {"aws": "ec2", "gcp": "compute_engine", "azure": "virtual_machines"}
OBJECT_STORAGE_PROVIDERS = {"s3": "aws", "cloud_storage": "gcp", "blob_storage": "azure"}
_EXTERNAL_ACTORS = {"users", "internet", "external", "client", "browser", "mobile"}


def supports_service(provider: str, service: str, registry: "ServiceRegistry") -> bool:
    """Accept native services, legacy architecture keys, and external actors."""
    provider = provider.lower()
    return (
        registry.get(provider, service) is not None
        or service in PROVIDERS.get(provider, {})
        or service in PROVIDER_SERVICES.get(provider, set())
        or service in _EXTERNAL_ACTORS
    )


# Cross-cloud service equivalence map: aws_key -> {gcp: key, azure: key}
EQUIVALENCES = {
    "ec2": {"gcp": "compute_engine", "azure": "virtual_machines"},
    "lambda": {"gcp": "cloud_functions", "azure": "azure_functions"},
    "ecs": {"gcp": "cloud_run", "azure": "container_apps"},
    "eks": {"gcp": "gke", "azure": "aks"},
    "rds": {"gcp": "cloud_sql", "azure": "azure_sql"},
    "aurora": {"gcp": "cloud_sql", "azure": "azure_sql"},
    "dynamodb": {"gcp": "firestore", "azure": "cosmos_db"},
    "elasticache": {"gcp": "memorystore", "azure": "azure_cache", "databricks": "databricks_vector_search"},
    "s3": {"gcp": "cloud_storage", "azure": "blob_storage", "databricks": "databricks_volume"},
    "sqs": {"gcp": "pub_sub", "azure": "service_bus"},
    "sns": {"gcp": "pub_sub", "azure": "event_hubs"},
    "cloudfront": {"gcp": "cloud_cdn", "azure": "azure_cdn"},
    "alb": {"gcp": "cloud_load_balancing", "azure": "app_gateway"},
    "nlb": {"gcp": "cloud_load_balancing", "azure": "azure_lb"},
    "route53": {"gcp": "cloud_dns", "azure": "azure_dns"},
    "waf": {"gcp": "cloud_armor", "azure": "azure_waf"},
    "kinesis": {"gcp": "dataflow", "azure": "event_hubs", "databricks": "databricks_pipeline"},
    "redshift": {"gcp": "bigquery", "azure": "synapse", "databricks": "databricks_sql_warehouse"},
    "sagemaker": {"gcp": "vertex_ai", "azure": "azure_ml", "databricks": "databricks_model_serving"},
    "cognito": {"gcp": "firebase_auth", "azure": "azure_ad"},
    "step_functions": {"gcp": "workflows", "azure": "logic_apps", "databricks": "databricks_job"},
    "api_gateway": {"gcp": "api_gateway", "azure": "api_management"},
}


def get_equivalent(service: str, from_provider: str, to_provider: str) -> str | None:
    """Get the equivalent service key in another cloud provider."""
    if from_provider == to_provider:
        return service

    if from_provider == "aws":
        mapping = EQUIVALENCES.get(service, {})
        return mapping.get(to_provider)

    # Reverse lookup: find the AWS key for this service, then map to target
    for aws_key, mappings in EQUIVALENCES.items():
        if mappings.get(from_provider) == service:
            if to_provider == "aws":
                return aws_key
            return mappings.get(to_provider)

    # Handle cases where neither provider is AWS (e.g., gcp -> databricks)
    for aws_key, mappings in EQUIVALENCES.items():
        all_services = {"aws": aws_key, **mappings}
        if all_services.get(from_provider) == service:
            return all_services.get(to_provider)

    return None


def vm_count(config: dict) -> int:
    """Read the number of VM instances, including an explicit zero."""
    return whole_number(config.get("count", 1), "VM count")


_EXPORTED_SIZES = {
    **{part: (vm_count,) for part in VM_SERVICES.items()},
    ("aws", "ecs"): (ecs_task_count,),
    ("aws", "rds"): (rds_storage_gb,),
    ("gcp", "cloud_sql"): (cloud_sql_storage_gb, cloud_sql_availability),
    ("gcp", "gke"): (gke_node_count,),
}


def check_exported_sizes(spec: "ArchSpec") -> None:
    """Refuse a count, a disk or a mode that an export cannot write, and show which component has it."""
    for component in spec.components:
        provider = (component.provider or spec.provider).lower()
        try:
            for read in _EXPORTED_SIZES.get((provider, component.service), ()):
                read(component.config)
        except SpecValueError as exc:
            raise SpecValueError(f"{exc} Check {component.id}.") from None


__all__ = [
    "AWS_SERVICES",
    "GCP_SERVICES",
    "AZURE_SERVICES",
    "DATABRICKS_SERVICES",
    "PROVIDERS",
    "EQUIVALENCES",
    "get_equivalent",
]
