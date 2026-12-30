# ArchSpec Format Specification

ArchSpec is Cloudwright's core data format — a structured, machine-readable architecture specification.

## Overview

An ArchSpec describes a cloud architecture as a graph of components (nodes) connected by edges,
with cost estimates, compliance constraints, and metadata.

## YAML Format

```yaml
name: "3-Tier Web Application"
version: 1
provider: aws
region: us-east-1
constraints:
  compliance:
    - hipaa
  budget_monthly: 500.0
  availability: 99.9
components:
  - id: cdn
    service: cloudfront
    provider: aws
    label: CloudFront CDN
    description: Content delivery network for static assets
    tier: 0
    config:
      estimated_gb: 500
  - id: alb
    service: alb
    provider: aws
    label: Application Load Balancer
    description: Layer 7 load balancer
    tier: 1
  - id: web
    service: ec2
    provider: aws
    label: Web Servers
    description: Auto-scaled EC2 instances
    tier: 2
    config:
      instance_type: m5.large
      count: 2
      auto_scaling: true
  - id: db
    service: rds
    provider: aws
    label: PostgreSQL Database
    description: Multi-AZ RDS PostgreSQL
    tier: 3
    config:
      engine: postgres
      instance_class: db.r5.large
      multi_az: true
      storage_gb: 100
      encryption: true
connections:
  - source: cdn
    target: alb
    label: HTTPS
    protocol: HTTPS
    port: 443
  - source: alb
    target: web
    label: HTTP
    protocol: HTTP
    port: 80
  - source: web
    target: db
    label: PostgreSQL
    protocol: TCP
    port: 5432
cost_estimate:
  monthly_total: 487.30
  currency: USD
  as_of: "2026-02-27"
  breakdown:
    - component_id: cdn
      service: cloudfront
      monthly: 42.50
      notes: "500 GB egress"
    - component_id: alb
      service: alb
      monthly: 22.50
      notes: "Base cost"
    - component_id: web
      service: ec2
      monthly: 244.30
      notes: "2x m5.large"
    - component_id: db
      service: rds
      monthly: 178.00
      notes: "db.r5.large Multi-AZ"
```

## Fields

### ArchSpec (root)

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| name | string | yes | Human-readable architecture name |
| version | int | no | Spec version, incremented on changes (default: 1) |
| provider | string | yes | Primary cloud provider (aws, gcp, azure) |
| region | string | yes | Primary deployment region |
| constraints | Constraints | no | Budget, compliance, availability constraints |
| components | Component[] | yes | List of architecture components |
| connections | Connection[] | yes | Edges between components |
| cost_estimate | CostEstimate | no | Auto-populated by cost engine |
| alternatives | Alternative[] | no | Multi-cloud alternatives |
| metadata | dict | no | Arbitrary key-value metadata |

### Component

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| id | string | yes | Unique identifier (snake_case) |
| service | string | yes | Catalog service key (ec2, rds, s3, etc.) |
| provider | string | yes | Cloud provider (aws, gcp, azure) |
| label | string | yes | Human-readable label |
| description | string | no | Brief description |
| tier | int | no | 0=edge, 1=ingress, 2=compute, 3=data, 4=storage |
| config | dict | no | Service-specific configuration |

### Connection

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| source | string | yes | Source component ID |
| target | string | yes | Target component ID |
| label | string | no | Edge label |
| protocol | string | no | Protocol (HTTPS, TCP, gRPC, etc.) |
| port | int | no | Port number |

### Tier Assignments

- **Tier 0 — Edge**: CDN, DNS, API Gateway, WAF
- **Tier 1 — Ingress**: Load balancers, ingress controllers
- **Tier 2 — Compute**: VMs, containers, serverless functions
- **Tier 3 — Data**: Databases, caches, message queues
- **Tier 4 — Storage**: Object storage, data warehouses, ML/analytics

## Validation Rules

- **Connection integrity**: All connection `source` and `target` values must reference existing component IDs. ArchSpec construction raises `ValueError` on invalid references.
- **Component IDs**: Must match `[a-zA-Z_][a-zA-Z0-9_-]*` (IaC-safe).
- **Config sanitization**: Before export to Terraform/CloudFormation, config values are validated by `validate_export_config()`. String values containing shell metacharacters (`;|&` `` ` `` `$()` `${}`) are rejected.

## Template Confidence

When an architecture is generated from a pre-computed template (instead of a full LLM call), the confidence score is stored in metadata:

- `metadata.template_confidence` — float 0.0-1.0, keyword overlap ratio
- `metadata.template_name` — name of the matched template

Threshold behavior: >= 0.7 uses template directly, 0.5-0.7 uses template as seed with LLM refinement, < 0.5 full LLM design.

## Saved workload profiles

Cloudwright records the values a workload profile adds in `metadata.workload_defaults`.
Keep this metadata with a saved architecture so an explicit profile change can replace earlier
defaults. Repricing preserves authored quantities, including zero, and edits to the recorded values.

## Cloud SQL storage

A positive whole-number `config.storage_gb` sets the disk size for new instances in the Terraform and
Pulumi exports and the storage quantity in the estimate. The default is 20 GB, and the smallest disk
is 10 GB. Zero requests a compute-only estimate and leaves storage allocation to the provider. The
exports keep automatic growth and ignore later disk-size differences on existing instances. Resize an
existing disk using your database change process.

## RDS storage and ECS tasks

For `rds`, `config.storage_gb` sets the disk size in the exports and the estimate. The default is 20 GB, and the
exports use 20 GB for a smaller value. `config.allocated_storage` sets the exact size and comes first. AWS can make a
disk larger, but not smaller.

For `ecs`, `config.desired_count` sets the number of tasks. Without it, `config.count` sets the number. The default is
one task. A CloudFormation export creates only the cluster.

## Google Cloud places and GKE nodes

Google Cloud exports keep their earlier location defaults unless you opt in to use the design region.
To opt in, add this setting to the ArchSpec:

```yaml
metadata:
  gcp_use_design_region: true
```

With this setting, resources without a location use `metadata.gcp_region` or the design's Google Cloud region.
An AWS or Azure region name falls back to `us-central1` for those resources. Terraform leaves the provider region
to `GOOGLE_REGION` when the design does not specify a Google Cloud region. To put one component in another region, set
`config.region`. These service-specific keys take precedence:

| Service | Setting |
|---|---|
| `compute_engine` | `zone` |
| `gke`, `cloud_run`, `cloud_functions`, `cloud_storage`, `bigquery` | `location` |

For a region in the United States, `cloud_storage` and `bigquery` use `US`. Set `location` to choose one
region there.

Without the setting, Terraform keeps Cloud Storage buckets in `US`. Pulumi still reads the bucket's
`config.location`. Terraform Cloud SQL uses the provider region. Pulumi Cloud SQL uses the stack's provider
configuration. Cost and location checks use Terraform placement. Review the plan or preview before
applying exports over existing resources. Changing a location can cause a replacement.

For `gke`, `node_count` is the total that you want. A cluster in a region has the same number of nodes
in each of three zones, so the export and the estimate round the total up to a multiple of three.
`initial_node_count` is the number of nodes in each zone.

## Export Formats

- **Terraform** — Valid HCL with provider blocks, resources, variables, outputs
- **CloudFormation** — AWS-only YAML template
- **Mermaid** — Flowchart diagram with subgraphs by tier
- **CycloneDX SBOM** — Software Bill of Materials (JSON)
- **OWASP AIBOM** — AI Bill of Materials for AI/ML components (JSON)
