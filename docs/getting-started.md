# Getting Started

This guide gets you from zero to an architecture spec in about five minutes.

Related: [CLI Reference](cli-reference.md) | [Migration Guide](migrations.md) | [Troubleshooting](troubleshooting.md) | [MCP Reference](mcp-reference.md) | [README](../README.md)

---

## Install

Cloudwright is published as four packages. The `[cli]` extra is the starting point for most users.

```bash
pip install 'cloudwright-ai[cli]'
```

Other extras:

| Extra | What it adds |
|---|---|
| `[cli]` | The `cloudwright` command |
| `[web]` | FastAPI backend + React canvas (`cloudwright chat --web`) |
| `[mcp]` | MCP server for Claude Desktop / Cursor / Cline |
| `[all]` | All of the above |
| `[pdf]` | PDF compliance report export |
| `[live-import]` | `import-live` for AWS, GCP, and Azure |
| `[live-import-aws]` | AWS-only live import (boto3) |
| `[live-import-gcp]` | GCP-only live import |
| `[live-import-azure]` | Azure-only live import |
| `[compliance]` | Checkov deep scan in `cloudwright compliance` |
| `[databricks]` | `databricks-validate` adapter |

All extras together:

```bash
pip install 'cloudwright-ai[all]'
```

Needs Python 3.12 or later.

---

## Try the example without a model key

Run these commands in an empty directory. The first command writes a three-tier design. The migration demo uses a separate sample project.

```bash
cloudwright init --template three_tier_web --output design.yaml
cloudwright migrate demo
cloudwright cost design.yaml
pip install 'cloudwright-ai[web]'
cloudwright chat --web
```

Open the example or choose `design.yaml` in the browser. Edit a component, then open the original file as the baseline in Review. Download the edited YAML before closing the page.

## Set a model key for generation

`cloudwright design`, `cloudwright modify`, `cloudwright compare`, `cloudwright chat`, and `cloudwright adr` call an LLM. The plan command can use the network even without an LLM.

```bash
export ANTHROPIC_API_KEY=sk-ant-...
```

OpenAI also works:

```bash
export OPENAI_API_KEY=sk-...
```

Cloudwright picks up whichever key is present. Anthropic (Claude Sonnet for design, Haiku for projection) is preferred when both are set.

---

## Design your first architecture

```bash
cloudwright design "3-tier web app on AWS with PostgreSQL and Redis"
```

This calls the model, prints an ASCII diagram and cost table, and saves `spec.yaml` in the current directory.
Since v1.6, `design` runs a generate->critique->repair loop. The model gets blocking findings such as
missing encryption or single points of failure before it returns the spec.

Common options:

```bash
# Target a different provider or region
cloudwright design "serverless API" --provider gcp --region us-central1

# Add compliance constraints
cloudwright design "healthcare API with Postgres" --compliance hipaa --compliance soc2

# Set a monthly budget cap
cloudwright design "data pipeline" --budget 2000

# Save spec to a specific file
cloudwright design "..." -o my-arch.yaml

# Print YAML panel instead of ASCII diagram
cloudwright design "..." --yaml
```

The global `--dry-run` flag shows what the LLM call would look like without making it:

```bash
cloudwright --dry-run design "3-tier web app on AWS"
```

---

## Estimate cost

`cost` reads the bundled SQLite pricing catalog offline without an API key.

```bash
cloudwright cost spec.yaml
cloudwright cost spec.yaml --workload-profile medium
```

Workload profiles (`small`, `medium`, `large`, `enterprise`) set realistic defaults for request volumes, storage, node counts, and data transfer.

---


## Review actual billing and inference rates

Use the checkout's public billing fixture to try reconciliation with your installed CLI. Use
the synthetic inference case to see a feasible crossing under the supplied assumptions.

```bash
cloudwright reconcile-cost examples/finops-reconciliation/aws-mapping.json \
  --actual examples/finops-reconciliation/aws-four.csv
cloudwright inference-cost examples/inference/synthetic.json
```

Both commands use local inputs. In the canvas, open Cost to load the same files and download the
reports. [Billing reconciliation](finops-reconciliation.md) · [Inference costs](inference-costs.md)

## Validate against a compliance framework

```bash
cloudwright validate spec.yaml --compliance hipaa
cloudwright validate spec.yaml --compliance hipaa,soc2
cloudwright validate spec.yaml --well-architected
cloudwright validate spec.yaml --compliance pci-dss --report report.md
```

Available frameworks: `hipaa`, `pci-dss`, `soc2`, `fedramp`, `gdpr`, plus `well-architected`. Exit code is non-zero when any check fails.

For a deeper scan, run `compliance`. It maps findings to HIPAA `164.312`, SOC 2 `CC6.1`,
FedRAMP `SC-28`, PCI-DSS, GDPR, ISO 27001, and NIST 800-53 controls. With Checkov, it also scans
the generated Terraform.

```bash
cloudwright compliance spec.yaml --frameworks hipaa,soc2
```

---

## Export to Terraform (or Pulumi / CloudFormation)

```bash
# Print HCL to stdout
cloudwright export spec.yaml --format terraform

# Write a Terraform project directory
cloudwright export spec.yaml --format terraform -o ./infra

# Pulumi TypeScript or Python project
cloudwright export spec.yaml --format pulumi-ts -o ./infra
cloudwright export spec.yaml --format pulumi-python -o ./infra

# CloudFormation YAML
cloudwright export spec.yaml --format cloudformation -o template.yaml
```

All IaC exporters apply safe defaults: S3 public-access blocks, RDS encryption and deletion protection, EC2 IMDSv2, CloudFront TLSv1.2_2021.

---

## Check the export (needs Terraform, OpenTofu or Pulumi on PATH)

```bash
# Validate the Terraform configuration without cloud credentials
cloudwright plan spec.yaml --no-plan

# Attempt a Terraform plan to see proposed changes
cloudwright plan spec.yaml
```

Terraform initialization can download providers and modules, even with `--no-plan`. The CLI reports initialization, validation, and preview separately. With `--no-plan`, it reports that preview was skipped. A plan or Pulumi preview can need cloud credentials and shows proposed changes when it succeeds. Applying those changes is a separate step.

---

## Commands that work fully offline

These commands work without model or cloud credentials.

| Command | Result |
|---|---|
| `cost` | Estimate monthly bill from bundled catalog |
| `validate` | Compliance and Well-Architected checks |
| `review` | Unified scorer + linter + validator (v1.6) |
| `export` | Generate Terraform / Pulumi / CloudFormation / diagrams |
| `diff` | Compare two ArchSpec files |
| `drift` | Compare spec against .tfstate or CloudFormation template |
| `lint` | Architecture anti-pattern detection |
| `score` | 5-dimension quality score (0-100) |
| `analyze` | Blast radius and SPOF analysis |
| `security` | Security anti-pattern scan |
| `compliance` | Control-mapped compliance scan (Checkov is optional) |
| `import` | Import .tfstate or CloudFormation into an ArchSpec |
| `schema` | Browse service configs and compliance checks |
| `catalog search` | Search cloud instance catalog |
| `catalog compare` | Compare instance types side by side |
| `init` | Create a spec from a pre-built template |
| `migrate packs\|plan\|verify\|demo` | Plan migration waves and check recorded evidence |

Commands that call an LLM (need `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`):

- `design`: generate a new architecture
- `modify`: update an existing spec with a natural-language instruction
- `compare`: translate a spec to other providers
- `chat`: multi-turn terminal or web session
- `adr`: generate an Architecture Decision Record

---

## Web canvas

```bash
pip install 'cloudwright-ai[web]'
cloudwright chat --web
```

Opens `http://localhost:8765`. Chat to design, then drag components, edit fields, and add
resources from the catalog drawer. Compliance, Migration, Plan, Review and Export all run in the UI.

If the server sets `CLOUDWRIGHT_API_KEY`, the canvas asks for the key and keeps it in the browser tab.
The Plan tab shows the status of initialization, validation and preview.

Use a different port:

```bash
cloudwright chat --web --port 9000
```

### Ten workspace tabs

`diagram`, `cost`, `validate`, `compliance`, `plan`, `migration`, `review`, `export`, `spec`, `modify`.
Each tab keeps its own results. A tab switch never throws away a finished scan.

### Keyboard

| Keys | Action |
|---|---|
| `Cmd/Ctrl` + `K` | Focus the chat composer |
| `Cmd/Ctrl` + `1` to `9` | Open the tab at that position |
| `Enter` | Send the message |
| `Shift` + `Enter` | Add a line to the message |
| `Left` / `Right` / `Home` / `End` | Move across the tab bar, once a tab has focus |
| `Escape` | Close the catalog drawer, the node panel, or a dialog |

### Theme

The canvas follows your operating system light or dark setting. The moon or sun button in the
top left pins it, and the choice survives a reload. Every colour clears the WCAG AA 4.5:1
contrast floor in both themes.

### Small screens

Below 900px wide the canvas splits into two panes, Chat and Workspace. Use the switch at the
bottom of each pane to change views. The tab bar scrolls sideways.

---

## Machine-readable output

Every command accepts `--json` before the subcommand:

```bash
cloudwright --json cost spec.yaml
cloudwright --json validate spec.yaml --compliance hipaa

# NDJSON streaming: one JSON line per finding
cloudwright --json --stream security spec.yaml
```

---

## Next steps

- [CLI Reference](cli-reference.md): every command with all options
- [Migration Guide](migrations.md): project files, packs, evidence, and limits
- [Troubleshooting](troubleshooting.md): common errors and fixes
- [MCP Reference](mcp-reference.md): use Cloudwright from Claude Desktop or Cursor
