"""ArchSpec compliance and best-practice validator."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from cloudwright.catalog.store import is_azure_region
from cloudwright.compliance import normalize_framework
from cloudwright.providers.gcp import has_standby
from cloudwright.spec import ArchSpec, Connection, ValidationCheck, ValidationResult

# Services that qualify for BAA / regulated workloads per provider.
# Checked on 2026-12-23 for AWS and Google. These two lists show each covered service:
# https://aws.amazon.com/compliance/hipaa-eligible-services-reference/
# https://docs.cloud.google.com/docs/security/compliance/hipaa
_BAA_ELIGIBLE = {
    "aws": {
        "athena",
        "codebuild",
        "codecommit",
        "codepipeline",
        "config",
        "direct_connect",
        "dms",
        "ebs",
        "ecr",
        "efs",
        "eventbridge",
        "fsx",
        "glue",
        "guardduty",
        "inspector",
        "kinesis",
        "security_hub",
        "shield",
        "step_functions",
        "ec2",
        "ecs",
        "eks",
        "lambda",
        "fargate",
        "rds",
        "aurora",
        "dynamodb",
        "elasticache",
        "s3",
        "sqs",
        "sns",
        "cloudfront",
        "alb",
        "nlb",
        "waf",
        "cloudwatch",
        "cloudtrail",
        "cognito",
        "iam",
        "kms",
        "route53",
        "api_gateway",
        "redshift",
        "emr",
        "sagemaker",
    },
    "gcp": {
        "alloydb",
        "app_engine",
        "artifact_registry",
        "cloud_build",
        "cloud_interconnect",
        "dataflow",
        "compute_engine",
        "gke",
        "cloud_run",
        "cloud_functions",
        "cloud_sql",
        "firestore",
        "spanner",
        "cloud_storage",
        "pub_sub",
        "bigquery",
        "cloud_load_balancing",
        "cloud_armor",
        "cloud_dns",
        "cloud_cdn",
        "firebase_auth",
        "vertex_ai",
        "memorystore",
        "cloud_logging",
    },
    "azure": {
        "virtual_machines",
        "aks",
        "container_apps",
        "azure_functions",
        "app_service",
        "azure_sql",
        "cosmos_db",
        "azure_cache",
        "blob_storage",
        "service_bus",
        "event_hubs",
        "app_gateway",
        "azure_waf",
        "azure_lb",
        "azure_ad",
        "azure_monitor",
        "synapse",
        "azure_ml",
        "azure_cdn",
        "azure_dns",
    },
    "databricks": {
        "databricks_sql_warehouse",
        "databricks_cluster",
        "databricks_job",
        "databricks_pipeline",
        "databricks_model_serving",
        "databricks_unity_catalog",
        "databricks_vector_search",
        "databricks_genie",
        "databricks_notebook",
        "databricks_secret_scope",
        "databricks_dashboard",
        "databricks_volume",
    },
}

_DATA_STORE_SERVICES = {
    "rds",
    "aurora",
    "dynamodb",
    "elasticache",
    "redshift",
    "cloud_sql",
    "firestore",
    "spanner",
    "memorystore",
    "bigquery",
    "azure_sql",
    "cosmos_db",
    "azure_cache",
    "synapse",
}

_STORAGE_SERVICES = {"s3", "cloud_storage", "blob_storage"}

_LOGGING_SERVICES = {
    "cloudwatch",
    "cloudtrail",
    "cloud_logging",
    "azure_monitor",
}

_AUTH_SERVICES = {
    "cognito",
    "iam",
    "firebase_auth",
    "azure_ad",
}

_WAF_SERVICES = {"waf", "cloud_armor", "azure_waf"}

_LB_SERVICES = {"alb", "nlb", "cloud_load_balancing", "app_gateway", "azure_lb"}

_COMPUTE_SERVICES = {
    "ec2",
    "ecs",
    "eks",
    "lambda",
    "fargate",
    "compute_engine",
    "gke",
    "cloud_run",
    "cloud_functions",
    "app_engine",
    "virtual_machines",
    "aks",
    "container_apps",
    "azure_functions",
    "app_service",
}

_CICD_SERVICES = {
    "codepipeline",
    "codebuild",
    "cloud_build",
    "azure_devops",
}

_ALERTING_SERVICES = {"sns", "eventbridge", "pub_sub", "event_hubs", "event_grid"}

_MONITORING_SERVICES = {"cloudwatch", "cloud_logging", "azure_monitor", "cloud_monitoring"}

# FedRAMP authorized regions per provider.
# Source: AWS FedRAMP Marketplace (https://aws.amazon.com/compliance/services-in-scope/FedRAMP/),
# Azure FedRAMP scope (https://learn.microsoft.com/en-us/azure/compliance/offerings/offering-fedramp),
# and GCP Assured Workloads / FedRAMP authorization
# (https://cloud.google.com/assured-workloads/docs/regions-and-services).
# A naive ``startswith("us-")`` heuristic is wrong: e.g. ``us-east-1`` is FedRAMP
# Moderate but ``us-iso-east-1`` is not, and us-west-1 is NOT in scope.
_FEDRAMP_REGIONS: dict[str, set[str]] = {
    # AWS commercial Moderate: us-east-1, us-east-2, us-west-2
    # AWS GovCloud High: us-gov-east-1, us-gov-west-1
    "aws": {
        "us-east-1",
        "us-east-2",
        "us-west-2",
        "us-gov-east-1",
        "us-gov-west-1",
    },
    # GCP FedRAMP regions (Assured Workloads US locations).
    "gcp": {
        "us-central1",
        "us-east1",
        "us-east4",
        "us-east5",
        "us-west1",
        "us-west2",
        "us-west3",
        "us-west4",
    },
    # Azure Government + commercial regions FedRAMP-authorized.
    "azure": {
        "usgovvirginia",
        "usgovarizona",
        "usgovtexas",
        "usgoviowa",
        "eastus",
        "eastus2",
        "centralus",
        "northcentralus",
        "southcentralus",
        "westcentralus",
        "westus",
        "westus2",
        "westus3",
    },
    # Databricks runs on the underlying cloud — we conservatively accept the
    # union so a Databricks-on-AWS spec deployed in us-east-1 isn't flagged.
    "databricks": {
        "us-east-1",
        "us-east-2",
        "us-west-2",
        "us-gov-east-1",
        "us-gov-west-1",
    },
}


COVERED_FRAMEWORKS = ("HIPAA", "PCI-DSS", "SOC2", "FedRAMP", "GDPR")

_EU_PREFIXES = (
    "eu-",
    "europe-",
    "northeurope",
    "westeurope",
    *"austria belgium denmark finland france germany greece italy norway poland spain sweden switzerland".split(),
    "uksouth",
    "ukwest",
)
_SIDE = "(?:north|south|east|west|central){1,2}"
# The names of an AWS region or zone, of a GCP region or zone, and of a part of the world such as US or EUR4.
_REGION_OR_ZONE = re.compile(
    rf"[a-z]{{2,4}}(?:-[a-z]{{2,4}}){{0,2}}-{_SIDE}-[0-9]+(?:[a-z]|-[a-z]+-[0-9]+[a-z])?"
    rf"|[a-z]+-{_SIDE}[0-9]+(?:-[a-z])?|[A-Z]{{2,4}}[0-9]?"
)


def canonical_frameworks(names: list[str]) -> list[str]:
    """Each listed framework once, under the name that Cloudwright uses if it knows one."""
    return list(dict.fromkeys(normalize_framework(name) or name.strip() for name in names if name.strip()))


def uncovered_frameworks(names: list[str]) -> list[str]:
    """The listed frameworks that ``Validator`` has no checks for. A caller must not show them as passed."""
    return [name for name in canonical_frameworks(names) if name not in COVERED_FRAMEWORKS]


def result_label(result: ValidationResult) -> str:
    """The result as text. ``result.passed`` reads only the most severe checks, so "PASS" needs all of them."""
    failed = sum(not check.passed for check in result.checks)
    if not result.passed:
        return "FAIL"
    return f"PARTIAL, {failed} of {len(result.checks)} checks failed" if failed else "PASS"


class Validator:
    def validate(
        self,
        spec: ArchSpec,
        compliance: list[str] | None = None,
        well_architected: bool = False,
    ) -> list[ValidationResult]:
        """One result for each covered framework. ``uncovered_frameworks`` lists what this leaves out."""
        results = []
        frameworks = canonical_frameworks(compliance or [])

        if "HIPAA" in frameworks:
            results.append(_check_hipaa(spec))
        if "PCI-DSS" in frameworks:
            results.append(_check_pci_dss(spec))
        if "SOC2" in frameworks:
            results.append(_check_soc2(spec))
        if "FedRAMP" in frameworks:
            results.append(_check_fedramp(spec))
        if "GDPR" in frameworks:
            results.append(_check_gdpr(spec))
        if well_architected:
            results.append(_check_well_architected(spec))

        return results


# Helpers


def _services(spec: ArchSpec) -> set[str]:
    return {c.service for c in spec.components}


ConnectionSubject = tuple[str, str, int | None]
LabelledConnectionSubject = tuple[ConnectionSubject, str, str]


@dataclass(frozen=True)
class ConnectionReviewScope:
    parallel: frozenset[ConnectionSubject]
    stable_labels: frozenset[LabelledConnectionSubject] | None = None


def _connection_subject(connection: Connection) -> ConnectionSubject:
    return connection.source, connection.target, connection.port


def _parallel_connection_subjects(spec: ArchSpec) -> frozenset[ConnectionSubject]:
    counts = Counter(_connection_subject(connection) for connection in spec.connections)
    return frozenset(subject for subject, count in counts.items() if count > 1)


def _labelled_subject(connection: Connection) -> LabelledConnectionSubject:
    return _connection_subject(connection), connection.kind or "sync_request", connection.label


def _unique_connection_labels(spec: ArchSpec, parallel: frozenset[ConnectionSubject]) -> set[LabelledConnectionSubject]:
    counts = Counter(
        _labelled_subject(connection)
        for connection in spec.connections
        if _connection_subject(connection) in parallel and connection.label
    )
    return {identity for identity, count in counts.items() if count == 1}


def connection_review_scope(head: ArchSpec, base: ArchSpec | None = None) -> ConnectionReviewScope:
    """Qualify parallel links using only labels that uniquely match across both revisions."""
    parallel = _parallel_connection_subjects(head)
    if base is None:
        return ConnectionReviewScope(parallel)
    parallel |= _parallel_connection_subjects(base)
    if not parallel:
        return ConnectionReviewScope(parallel)
    stable = _unique_connection_labels(base, parallel) & _unique_connection_labels(head, parallel)
    cleartext = {_labelled_subject(connection) for connection in _unencrypted_connections(head)}
    # A cleartext link with a label that the base lacks has a new name. A secure link can then take its old label.
    renamed = {item[0] for item in cleartext - {_labelled_subject(connection) for connection in base.connections}}
    return ConnectionReviewScope(
        parallel, frozenset(item for item in stable if item[0] not in renamed or item in cleartext)
    )


def _unencrypted_connections(spec: ArchSpec) -> list[Connection]:
    """Identify each connection using a known cleartext protocol."""
    insecure = {"HTTP", "PLAIN", "FTP"}
    return [conn for conn in spec.connections if (conn.protocol or "").strip().upper().split("/1")[0] in insecure]


def _count(value: object) -> int:
    """``value`` as a whole number. Text such as "many" and an empty value count as 0."""
    try:
        return int(value)
    except (OverflowError, TypeError, ValueError):
        return 0


def _is_encrypted(config: dict) -> bool:
    return bool(config.get("encryption") or config.get("encryption_at_rest"))


def _stores_encrypted(spec: ArchSpec) -> list[str]:
    """Return component IDs of data stores that lack encryption=true."""
    unencrypted = []
    for c in spec.components:
        if c.service in (_DATA_STORE_SERVICES | _STORAGE_SERVICES):
            if not _is_encrypted(c.config):
                unencrypted.append(c.id)
    return unencrypted


def _score(checks: list[ValidationCheck]) -> float:
    if not checks:
        return 1.0
    return sum(1 for ch in checks if ch.passed) / len(checks)


# Frameworks


def _check_hipaa(spec: ArchSpec) -> ValidationResult:
    svcs = _services(spec)
    checks = []

    # encryption at rest
    unencrypted = _stores_encrypted(spec)
    checks.append(
        ValidationCheck(
            name="encryption_at_rest",
            category="data_protection",
            passed=len(unencrypted) == 0,
            subjects=sorted(unencrypted),
            severity="critical",
            detail=(
                "All data stores have encryption enabled"
                if not unencrypted
                else f"Missing encryption on: {', '.join(unencrypted)}"
            ),
            recommendation="Set encryption=true in config for all RDS, S3, DynamoDB, and cache components.",
        )
    )

    # encryption in transit
    unencrypted_edges = _unencrypted_connections(spec)
    checks.append(
        ValidationCheck(
            name="encryption_in_transit",
            category="data_protection",
            passed=not unencrypted_edges,
            connection_subjects=[_connection_subject(edge) for edge in unencrypted_edges],
            connection_qualifiers=[(edge.kind or "sync_request", edge.label) for edge in unencrypted_edges],
            severity="critical",
            detail=(
                "All connections use encrypted protocols"
                if not unencrypted_edges
                else "One or more connections use unencrypted protocols"
            ),
            recommendation="Use HTTPS or TLS for all connections. Avoid plain HTTP or FTP.",
        )
    )

    # audit logging
    has_logging = bool(svcs & _LOGGING_SERVICES)
    checks.append(
        ValidationCheck(
            name="audit_logging",
            category="monitoring",
            passed=has_logging,
            severity="high",
            detail=("Audit logging component present" if has_logging else "No logging/monitoring service found"),
            recommendation="Add CloudWatch + CloudTrail (AWS), Cloud Logging (GCP), or Azure Monitor.",
        )
    )

    # access control
    has_auth = bool(svcs & _AUTH_SERVICES)
    checks.append(
        ValidationCheck(
            name="access_control",
            category="identity",
            passed=has_auth,
            severity="high",
            detail=("IAM/auth component present" if has_auth else "No identity or access management service found"),
            recommendation="Add Cognito/IAM (AWS), Firebase Auth (GCP), or Azure AD.",
        )
    )

    # BAA eligibility
    non_baa = [
        c.id
        for c in spec.components
        if c.service not in _BAA_ELIGIBLE.get((c.provider or spec.provider).lower(), set())
    ]
    checks.append(
        ValidationCheck(
            name="baa_eligible",
            category="compliance",
            passed=len(non_baa) == 0,
            subjects=sorted(non_baa),
            severity="high",
            detail=(
                "All services are BAA-eligible"
                if not non_baa
                else f"Services not confirmed BAA-eligible: {', '.join(non_baa)}"
            ),
            recommendation="Replace non-BAA services or confirm BAA coverage with your provider.",
        )
    )

    passed = all(c.passed for c in checks if c.severity == "critical")
    return ValidationResult(
        framework="HIPAA",
        passed=passed,
        score=_score(checks),
        checks=checks,
    )


def _check_pci_dss(spec: ArchSpec) -> ValidationResult:
    svcs = _services(spec)
    checks = []

    # WAF
    has_waf = bool(svcs & _WAF_SERVICES)
    checks.append(
        ValidationCheck(
            name="waf_present",
            category="network_security",
            passed=has_waf,
            severity="high",
            detail="WAF component present" if has_waf else "No WAF service found",
            recommendation="Add WAF (AWS), Cloud Armor (GCP), or Azure WAF in front of public endpoints.",
        )
    )

    # Network segmentation (WAF or security group config on compute)
    segmented = has_waf or any(
        c.config.get("security_groups") or c.config.get("private_subnet")
        for c in spec.components
        if c.service in _COMPUTE_SERVICES
    )
    checks.append(
        ValidationCheck(
            name="network_segmentation",
            category="network_security",
            passed=segmented,
            severity="high",
            detail=(
                "Network segmentation controls present"
                if segmented
                else "No network segmentation (WAF or subnet isolation) detected"
            ),
            recommendation="Use private subnets, security groups, and WAF for cardholder data environment isolation.",
        )
    )

    # Encryption
    unencrypted = _stores_encrypted(spec)
    checks.append(
        ValidationCheck(
            name="encryption",
            category="data_protection",
            passed=len(unencrypted) == 0,
            subjects=sorted(unencrypted),
            severity="critical",
            detail=("Data stores encrypted" if not unencrypted else f"Unencrypted stores: {', '.join(unencrypted)}"),
            recommendation="Enable encryption at rest on all storage and database components.",
        )
    )

    unencrypted_edges = _unencrypted_connections(spec)
    checks.append(
        ValidationCheck(
            name="encryption_in_transit",
            category="data_protection",
            passed=not unencrypted_edges,
            connection_subjects=[_connection_subject(edge) for edge in unencrypted_edges],
            connection_qualifiers=[(edge.kind or "sync_request", edge.label) for edge in unencrypted_edges],
            severity="critical",
            detail=("Connections use TLS/HTTPS" if not unencrypted_edges else "Unencrypted connections present"),
            recommendation="Enforce TLS 1.2+ on all service connections.",
        )
    )

    # Logging
    has_logging = bool(svcs & _LOGGING_SERVICES)
    checks.append(
        ValidationCheck(
            name="logging",
            category="monitoring",
            passed=has_logging,
            severity="high",
            detail=("Audit trail component present" if has_logging else "No logging service found"),
            recommendation="Add CloudTrail (AWS), Cloud Logging (GCP), or Azure Monitor for PCI audit trail.",
        )
    )

    passed = all(c.passed for c in checks if c.severity == "critical")
    return ValidationResult(
        framework="PCI-DSS",
        passed=passed,
        score=_score(checks),
        checks=checks,
    )


def _check_soc2(spec: ArchSpec) -> ValidationResult:
    svcs = _services(spec)
    checks = []

    # Logging
    has_logging = bool(svcs & _LOGGING_SERVICES)
    checks.append(
        ValidationCheck(
            name="logging",
            category="monitoring",
            passed=has_logging,
            severity="high",
            detail="Logging component present" if has_logging else "No logging service found",
            recommendation="Add CloudWatch, Cloud Logging, or Azure Monitor.",
        )
    )

    # Access controls
    has_auth = bool(svcs & _AUTH_SERVICES)
    checks.append(
        ValidationCheck(
            name="access_controls",
            category="identity",
            passed=has_auth,
            severity="high",
            detail="Auth/IAM component present" if has_auth else "No auth service found",
            recommendation="Add IAM, Cognito, Firebase Auth, or Azure AD.",
        )
    )

    # Encryption at rest on data stores
    unencrypted = _stores_encrypted(spec)
    checks.append(
        ValidationCheck(
            name="encryption_at_rest",
            category="data_protection",
            passed=len(unencrypted) == 0,
            subjects=sorted(unencrypted),
            severity="high",
            detail=(
                "All data stores have encryption enabled"
                if not unencrypted
                else f"Missing encryption on: {', '.join(unencrypted)}"
            ),
            recommendation="Set encryption=true in config for all database and storage components.",
        )
    )

    # Availability — multi-AZ or multi-region
    multi_az = any(has_standby(c.service, c.config) or c.config.get("multi_region") for c in spec.components)
    has_lb = bool(svcs & _LB_SERVICES)
    availability_ok = multi_az or has_lb
    checks.append(
        ValidationCheck(
            name="availability",
            category="reliability",
            passed=availability_ok,
            severity="medium",
            detail=(
                "High-availability configuration detected"
                if availability_ok
                else "No multi-AZ or load balancer found — single point of failure risk"
            ),
            recommendation="Enable multi_az on databases (on Cloud SQL, availability_type: REGIONAL), use a load balancer, "
            "and configure auto-scaling.",
        )
    )

    # Change management
    has_cicd = bool(svcs & _CICD_SERVICES)
    checks.append(
        ValidationCheck(
            name="change_management",
            category="operations",
            passed=has_cicd,
            severity="low",
            detail="CI/CD component present" if has_cicd else "No CI/CD service detected",
            recommendation="Add CodePipeline (AWS), Cloud Build (GCP), or Azure DevOps for change management.",
        )
    )

    passed = all(c.passed for c in checks if c.severity == "high")
    return ValidationResult(
        framework="SOC 2",
        passed=passed,
        score=_score(checks),
        checks=checks,
    )


def _check_well_architected(spec: ArchSpec) -> ValidationResult:
    svcs = _services(spec)
    checks = []

    # Multi-AZ
    has_multi_az = any(has_standby(c.service, c.config) for c in spec.components)
    checks.append(
        ValidationCheck(
            name="multi_az",
            category="reliability",
            passed=has_multi_az,
            severity="high",
            detail=(
                "Multi-AZ enabled on one or more components" if has_multi_az else "No multi-AZ configuration found"
            ),
            recommendation="Enable multi_az=true on RDS, caches, and other stateful components. "
            "On Cloud SQL, set availability_type: REGIONAL.",
        )
    )

    # Auto-scaling
    has_auto_scale = any(c.config.get("auto_scaling") for c in spec.components if c.service in _COMPUTE_SERVICES)
    checks.append(
        ValidationCheck(
            name="auto_scaling",
            category="reliability",
            passed=has_auto_scale,
            severity="medium",
            detail=(
                "Auto-scaling configured on compute" if has_auto_scale else "No auto-scaling on compute components"
            ),
            recommendation="Set auto_scaling=true on EC2/ECS/GKE/AKS components.",
        )
    )

    # Backup
    has_backup = any(c.config.get("backup") for c in spec.components if c.service in _DATA_STORE_SERVICES)
    checks.append(
        ValidationCheck(
            name="backup",
            category="reliability",
            passed=has_backup,
            severity="medium",
            detail=("Backup configured on data stores" if has_backup else "No backup configuration on data stores"),
            recommendation="Enable automated backups on RDS, DynamoDB, Cloud SQL, and Cosmos DB.",
        )
    )

    # Monitoring
    has_monitoring = bool(svcs & _LOGGING_SERVICES)
    checks.append(
        ValidationCheck(
            name="monitoring",
            category="operations",
            passed=has_monitoring,
            severity="high",
            detail=("Monitoring/logging component present" if has_monitoring else "No monitoring service detected"),
            recommendation="Add CloudWatch, Cloud Logging, or Azure Monitor.",
        )
    )

    # No single point of failure: LB in front of compute + replicated DB
    has_lb = bool(svcs & _LB_SERVICES)
    has_replicated_db = any(
        has_standby(c.service, c.config) or _count(c.config.get("replicas")) > 1
        for c in spec.components
        if c.service in _DATA_STORE_SERVICES
    )
    no_spof = has_lb and (has_replicated_db or not bool(svcs & _DATA_STORE_SERVICES))
    checks.append(
        ValidationCheck(
            name="no_single_point_of_failure",
            category="reliability",
            passed=no_spof,
            severity="high",
            detail=(
                "Load balancer and replicated DB present"
                if no_spof
                else "Single point of failure detected (no LB or unreplicated DB)"
            ),
            recommendation="Place a load balancer in front of compute and enable multi-AZ or read replicas on databases.",
        )
    )

    # Cost optimization — flag oversized instances
    oversized = [
        c.id
        for c in spec.components
        if any(tier in str(c.config.get("instance_type")) for tier in ["32xlarge", "24xlarge", "16xlarge"])
    ]
    checks.append(
        ValidationCheck(
            name="cost_optimization",
            category="cost",
            passed=len(oversized) == 0,
            severity="low",
            detail=(
                "No obviously oversized instances detected"
                if not oversized
                else f"Potentially oversized instances: {', '.join(oversized)}"
            ),
            recommendation="Right-size instances based on actual workload metrics. Use Savings Plans or Reserved Instances.",
        )
    )

    # Security
    has_waf = bool(svcs & _WAF_SERVICES)
    has_auth = bool(svcs & _AUTH_SERVICES)
    unencrypted = _stores_encrypted(spec)
    security_ok = has_waf and has_auth and len(unencrypted) == 0
    # A paired review needs one finding for each control, so that a second missing control shows as new.
    parts = [
        ValidationCheck(
            name=name,
            category="security",
            passed=passed,
            severity="high",
            subjects=subjects,
            detail=detail,
            recommendation=recommendation,
        )
        for name, passed, subjects, detail, recommendation in (
            ("waf", has_waf, [], "No WAF service found", "Add a web application firewall."),
            ("authentication", has_auth, [], "No authentication service found", "Add an authentication service."),
            (
                "encryption_at_rest",
                not unencrypted,
                sorted(unencrypted),
                f"Missing encryption on: {', '.join(unencrypted)}",
                "Enable encryption at rest on all data stores.",
            ),
        )
    ]
    checks.append(
        ValidationCheck(
            name="security",
            category="security",
            passed=security_ok,
            severity="high",
            parts=parts,
            detail=(
                "WAF, auth, and encryption all present"
                if security_ok
                else "Missing: "
                + ", ".join(
                    filter(
                        None,
                        [
                            "WAF" if not has_waf else None,
                            "auth/IAM" if not has_auth else None,
                            f"encryption on {', '.join(unencrypted)}" if unencrypted else None,
                        ],
                    )
                )
            ),
            recommendation="Add WAF, IAM/auth service, and enable encryption on all data stores.",
        )
    )

    passed = all(c.passed for c in checks if c.severity == "high")
    return ValidationResult(
        framework="Well-Architected",
        passed=passed,
        score=_score(checks),
        checks=checks,
    )


def _readable_region(value: str | None) -> str | None:
    """``value``, or None if it does not have the form of a region. ``europe-unknown`` is an example.

    A finding shows this value, and a model reads the finding. So another text from the design cannot go into it.
    """
    return value if value and (is_azure_region(value) or _REGION_OR_ZONE.fullmatch(value)) else None


def _get_locations(spec: ArchSpec) -> set[tuple[str, str | None]]:
    """Keep the cloud provider and any unresolved location in deployment evidence."""
    from cloudwright.deployment_regions import deployment_locations

    locations = {(provider.lower(), _readable_region(region)) for provider, region in deployment_locations(spec)}
    actual_regions = {region for _, region in locations}
    providers = sorted({provider for provider, _ in locations})
    declared = spec.constraints.regions if spec.constraints else []
    # A region listed only as a design constraint has no resource provider.
    # Attribute it to a provider in scope that recognizes it, when one exists.
    for region in declared:
        if region not in actual_regions:
            owner = next(
                (provider for provider in providers if region in _FEDRAMP_REGIONS.get(provider, ())),
                spec.provider.lower(),
            )
            locations.add((owner, _readable_region(region)))
    return locations


def provider_name(provider: str) -> str:
    """The provider for a finding. A design can hold any text there, and a model reads the finding."""
    return provider if provider.isalpha() and len(provider) < 20 else "an unknown provider"


def _is_not_authorized(provider: str, region: str) -> bool:
    return region not in _FEDRAMP_REGIONS.get(provider, set())


def _is_outside_europe(provider: str, region: str) -> bool:
    return not (region.startswith(_EU_PREFIXES) or (provider == "gcp" and region == "EU"))


def _location_issues(unauthorized: set[str], unresolved: set[str], failure: str, success: str) -> str:
    issues = []
    if unauthorized:
        issues.append(f"{failure}: {', '.join(sorted(unauthorized))}")
    if unresolved:
        issues.append(f"Deployment location is unknown for: {', '.join(sorted(map(provider_name, unresolved)))}")
    return ". ".join(issues) or success


def _location_parts(
    spec: ArchSpec, check: ValidationCheck, is_bad: Callable[[str, str], bool]
) -> list[ValidationCheck]:
    """One finding for each component with a bad location, so that a second one shows as new."""
    from cloudwright.deployment_regions import deployment_locations, gcp_provider_region

    unknown, parts = [], []
    listed = {(provider, region) for provider, region in check.region_subjects}
    for component in spec.components:
        once = deployment_locations(spec.model_copy(update={"components": [component]}))
        twice = deployment_locations(spec.model_copy(update={"components": [component, component]}))
        # The second copy adds only the locations of the component itself.
        own = {(provider.lower(), _readable_region(region)) for provider, region in twice[len(once) :]}
        if bad := sorted((provider, region) for provider, region in own if (provider, region) in listed):
            parts.append(check.model_copy(update={"region_subjects": bad, "region_component": component.id}))
        if any(region is None for _, region in own):
            unknown.append(component.id)
    # The design itself can be in a location or list it. That finding stays when the last component leaves.
    outside = _get_locations(spec.model_copy(update={"components": []}))
    if "gcp_region" in spec.metadata and "gcp" in {
        spec.provider.lower(),
        *(c.provider.lower() for c in spec.components),
    }:
        override = gcp_provider_region(spec)
        outside.add(("gcp", _readable_region(override) if isinstance(override, str) else None))
    # The components in a region decide its provider in the check, so compare only the name of the region.
    names = {region for _, region in listed}
    regions = sorted(
        (provider, region or f"{provider} (location unknown)")
        for provider, region in outside
        if region is None or (region in names and is_bad(provider, region))
    )
    if unknown:
        update = {"subjects": sorted(unknown), "subject_kind": "component", "region_subjects": []}
        parts.append(check.model_copy(update=update))
    if regions:
        parts.append(check.model_copy(update={"region_subjects": regions}))
    return parts


def _check_fedramp(spec: ArchSpec) -> ValidationResult:
    svcs = _services(spec)
    checks = []

    # FIPS encryption — data stores must have encryption enabled
    unencrypted = _stores_encrypted(spec)
    checks.append(
        ValidationCheck(
            name="fips_encryption",
            category="data_protection",
            passed=len(unencrypted) == 0,
            subjects=sorted(unencrypted),
            severity="critical",
            detail=(
                "All data stores have FIPS-compliant encryption"
                if not unencrypted
                else f"Missing encryption on: {', '.join(unencrypted)}"
            ),
            recommendation="Enable FIPS 140-2 validated encryption on all data stores.",
        )
    )

    # Authorized regions — must be in the FedRAMP allowlist for this provider.
    # NOTE: a startswith("us-") heuristic is incorrect (e.g. us-iso-* and
    # us-west-1 are NOT FedRAMP-authorized). We use explicit allowlists.
    locations = _get_locations(spec)
    unresolved = {provider for provider, region in locations if region is None}
    unauthorized_locations = {
        (provider, region)
        for provider, region in locations
        if region is not None and _is_not_authorized(provider, region)
    }
    unauthorized = {region for _, region in unauthorized_locations}
    unknown_locations = {(provider, f"{provider} (location unknown)") for provider in unresolved}
    checks.append(
        ValidationCheck(
            name="authorized_regions",
            category="compliance",
            passed=not (unauthorized or unresolved),
            subjects=sorted(unauthorized | {region for _, region in unknown_locations}),
            subject_kind="region",
            region_subjects=sorted(unauthorized_locations | unknown_locations),
            severity="critical",
            detail=_location_issues(
                unauthorized, unresolved, "Unauthorized regions", "All regions are FedRAMP-authorized for this provider"
            ),
            recommendation=(
                "Deploy only in FedRAMP-authorized regions for the chosen provider "
                "(AWS: us-east-1, us-east-2, us-west-2, us-gov-east-1, us-gov-west-1)."
            ),
        )
    )

    checks[-1].parts = _location_parts(spec, checks[-1], _is_not_authorized)

    # Multi-factor auth — auth service present
    has_auth = bool(svcs & _AUTH_SERVICES)
    checks.append(
        ValidationCheck(
            name="multi_factor_auth",
            category="identity",
            passed=has_auth,
            severity="critical",
            detail="MFA-capable auth service present" if has_auth else "No authentication service found",
            recommendation="Add Cognito, Azure AD, or Firebase Auth with MFA enforcement.",
        )
    )

    # Audit logging — cloudtrail or equivalent
    has_logging = bool(svcs & _LOGGING_SERVICES)
    checks.append(
        ValidationCheck(
            name="audit_logging",
            category="monitoring",
            passed=has_logging,
            severity="critical",
            detail="Audit logging service present" if has_logging else "No audit logging service found",
            recommendation="Add CloudTrail (AWS), Cloud Logging (GCP), or Azure Monitor for FedRAMP audit trail.",
        )
    )

    # Access control — IAM/auth
    checks.append(
        ValidationCheck(
            name="access_control",
            category="identity",
            passed=has_auth,
            severity="high",
            detail="Access control service present" if has_auth else "No IAM or access control service found",
            recommendation="Add IAM or identity management service for role-based access control.",
        )
    )

    # Continuous monitoring
    has_monitoring = bool(svcs & (_MONITORING_SERVICES | _LOGGING_SERVICES))
    checks.append(
        ValidationCheck(
            name="continuous_monitoring",
            category="monitoring",
            passed=has_monitoring,
            severity="high",
            detail="Monitoring service present" if has_monitoring else "No continuous monitoring service found",
            recommendation="Add CloudWatch (AWS), Cloud Monitoring (GCP), or Azure Monitor.",
        )
    )

    # Incident response — alerting service
    has_alerting = bool(svcs & _ALERTING_SERVICES)
    checks.append(
        ValidationCheck(
            name="incident_response",
            category="operations",
            passed=has_alerting,
            severity="medium",
            detail="Incident alerting service present" if has_alerting else "No alerting or notification service found",
            recommendation="Add SNS (AWS), Pub/Sub (GCP), or Event Hubs for incident response notifications.",
        )
    )

    passed = all(c.passed for c in checks if c.severity == "critical")
    return ValidationResult(
        framework="FedRAMP Moderate",
        passed=passed,
        score=_score(checks),
        checks=checks,
    )


def _check_gdpr(spec: ArchSpec) -> ValidationResult:
    svcs = _services(spec)
    checks = []

    # Data residency — regions must be EU (across all providers)
    locations = _get_locations(spec)
    unresolved = {provider for provider, region in locations if region is None}
    non_eu_locations = {
        (provider, region)
        for provider, region in locations
        if region is not None and _is_outside_europe(provider, region)
    }
    non_eu = {region for _, region in non_eu_locations}
    unknown_locations = {(provider, f"{provider} (location unknown)") for provider in unresolved}
    checks.append(
        ValidationCheck(
            name="data_residency",
            category="data_protection",
            passed=not (non_eu or unresolved),
            subjects=sorted(non_eu | {region for _, region in unknown_locations}),
            subject_kind="region",
            region_subjects=sorted(non_eu_locations | unknown_locations),
            severity="critical",
            detail=_location_issues(
                non_eu,
                unresolved,
                "Regions outside Europe",
                # The EU accepts transfers to the UK and Switzerland, so London and Zurich also pass.
                "All regions are in the EU, Norway, the UK or Switzerland",
            ),
            recommendation="Deploy all components in EU regions (eu-west-1, eu-central-1, etc.).",
        )
    )

    checks[-1].parts = _location_parts(spec, checks[-1], _is_outside_europe)

    # Encryption at rest
    unencrypted = _stores_encrypted(spec)
    checks.append(
        ValidationCheck(
            name="encryption_at_rest",
            category="data_protection",
            passed=len(unencrypted) == 0,
            subjects=sorted(unencrypted),
            severity="critical",
            detail=(
                "All data stores encrypted at rest"
                if not unencrypted
                else f"Unencrypted data stores: {', '.join(unencrypted)}"
            ),
            recommendation="Enable encryption at rest on all database and storage components.",
        )
    )

    # Encryption in transit
    unencrypted_edges = _unencrypted_connections(spec)
    checks.append(
        ValidationCheck(
            name="encryption_in_transit",
            category="data_protection",
            passed=not unencrypted_edges,
            connection_subjects=[_connection_subject(edge) for edge in unencrypted_edges],
            connection_qualifiers=[(edge.kind or "sync_request", edge.label) for edge in unencrypted_edges],
            severity="critical",
            detail=(
                "All connections use encrypted protocols"
                if not unencrypted_edges
                else "Unencrypted connections detected"
            ),
            recommendation="Use HTTPS or TLS for all connections. Remove any plain HTTP or FTP connections.",
        )
    )

    # Access controls
    has_auth = bool(svcs & _AUTH_SERVICES)
    checks.append(
        ValidationCheck(
            name="access_controls",
            category="identity",
            passed=has_auth,
            severity="high",
            detail="Access control service present" if has_auth else "No authentication service found",
            recommendation="Add Cognito, Azure AD, or Firebase Auth for access management.",
        )
    )

    # Audit trail
    has_logging = bool(svcs & _LOGGING_SERVICES)
    checks.append(
        ValidationCheck(
            name="audit_trail",
            category="monitoring",
            passed=has_logging,
            severity="high",
            detail="Audit trail service present" if has_logging else "No logging or monitoring service found",
            recommendation="Add CloudWatch (AWS), Cloud Logging (GCP), or Azure Monitor for audit trails.",
        )
    )

    # Data deletion capability — ttl, lifecycle, or retention_days in config
    has_deletion = any(
        c.config.get("ttl") or c.config.get("lifecycle") or c.config.get("retention_days")
        for c in spec.components
        if c.service in (_DATA_STORE_SERVICES | _STORAGE_SERVICES)
    )
    checks.append(
        ValidationCheck(
            name="data_deletion_capability",
            category="data_protection",
            passed=has_deletion,
            severity="medium",
            detail=(
                "Data deletion/retention policy configured"
                if has_deletion
                else "No TTL, lifecycle, or retention policy found on data stores"
            ),
            recommendation="Configure ttl, lifecycle, or retention_days on data stores for GDPR right-to-erasure.",
        )
    )

    passed = all(c.passed for c in checks if c.severity == "critical")
    return ValidationResult(
        framework="GDPR",
        passed=passed,
        score=_score(checks),
        checks=checks,
    )
