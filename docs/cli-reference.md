# CLI Reference

Full reference for the `cloudwright` command. See [Getting Started](getting-started.md) for the quick path.

Related: [Troubleshooting](troubleshooting.md) | [MCP Reference](mcp-reference.md) | [README](../README.md)

---

## Global flags

These go **before** the subcommand:

```bash
cloudwright [--json] [--stream] [--verbose] [--dry-run] <subcommand> ...
```

| Flag | Description |
|---|---|
| `--json` | Output as JSON instead of rich terminal output |
| `--stream` | NDJSON streaming, one JSON object per line (combine with `--json`) |
| `--dry-run` | Preview LLM calls without making them (shows model, tokens, prompt preview) |
| `--verbose` / `-v` | Verbose logging |
| `--version` / `-V` | Print version and exit |

---

## Design and change

### `design`

Generate a cloud architecture from a natural-language description.

**Needs:** `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`, unless a bundled template matches the description

```bash
cloudwright design <description> [options]
```

| Option | Default | Description |
|---|---|---|
| `--provider` | see description | Cloud provider: `aws`, `gcp`, `azure`, `databricks`. Without this flag, a new design uses the one provider in the description, or the cloud that its services and region show. The default is `aws`. |
| `--availability` | none | Availability target, as a fraction or a percent |
| `--pricing-tier` | `on_demand` | `on_demand`, `reserved_1yr`, `reserved_3yr` or `spot` |
| `--workload-profile` | the design's own | `small`, `medium`, `large` or `enterprise` |
| `--region` | none | Require a deployment region. Without this flag, the template or model selects the region. |
| `--budget` | none | Monthly budget cap in USD |
| `--compliance` | none | Compliance framework(s): `hipaa`, `pci-dss`, `soc2`, `fedramp`, `gdpr`. Repeatable. |
| `--output` / `-o` | auto-save | Write YAML to this file |
| `--yaml` | off | Show YAML panel instead of ASCII diagram |

Examples:

```bash
cloudwright design "HIPAA-compliant healthcare API on AWS with Postgres and Redis"
cloudwright design "serverless event pipeline" --provider gcp --region us-central1
cloudwright design "e-commerce platform" --compliance pci-dss --budget 3000 -o shop.yaml
```

v1.6 note: `design` now runs a generate->critique->repair loop. Blocking findings (missing encryption, SPOFs, missing load balancer) are fed back to the model so it self-corrects before the spec is returned.

---

### `modify`

Apply a natural-language modification to an existing spec. Shows a structured diff and cost delta before writing.

**Needs:** `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`

```bash
cloudwright modify <spec.yaml> <instruction> [options]
```

| Option | Default | Description |
|---|---|---|
| `--output` / `-o` | overwrite input | Write modified spec here |
| `--dry-run` | off | Show changes without writing |

Examples:

```bash
cloudwright modify spec.yaml "add a Redis cache between the API and the database"
cloudwright modify spec.yaml "move compute from ECS to Lambda" -o serverless.yaml
cloudwright modify spec.yaml "upgrade the database to Aurora Serverless v2" --dry-run
```

---

### `compare`

Translate a spec to one or more other cloud providers and show a side-by-side service and cost comparison.

**Needs:** `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`

```bash
cloudwright compare <spec.yaml> --providers <provider1,provider2,...>
```

Example:

```bash
cloudwright compare spec.yaml --providers gcp,azure
```

---

### `chat`

Multi-turn interactive architecture design. In terminal mode, type a description to get started.
Use `/help` to see in-session commands (`/yaml`, `/diagram`, `/cost`, `/validate`, `/terraform`,
`/export <fmt>`, `/save`, `/new`).

**Needs:** `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`

```bash
cloudwright chat [options]
```

| Option | Default | Description |
|---|---|---|
| `--web` | off | Launch web canvas at `http://localhost:8765` instead of terminal |
| `--port` | `8765` | Port for `--web` |
| `--resume` | none | Resume a saved session by ID |
| `--debug` | off | Log LLM requests and token counts to stderr |

```bash
cloudwright chat                 # terminal session
cloudwright chat --web           # browser canvas
cloudwright chat --resume abc123 # resume prior session
```

The web server has routes that work without a model key. `GET /api/spec/example` returns the packaged example.
`POST /api/spec/open` reads a `document` of at most 256 KiB, with `format` set to `json` or `yaml`.
`GET /api/health/live` checks the process. `GET /api/health/catalog` answers 503 when the catalog does not have prices.
`GET /api/health` answers 503 without a model key, and its `capabilities` field says which parts work.

---

## Cost

### `cost`

Show monthly cost breakdown for an existing spec. Runs offline.

```bash
cloudwright cost <spec.yaml> [options]
```

| Option | Default | Description |
|---|---|---|
| `--compare` | none | Comma-separated providers for multi-cloud cost comparison |
| `--pricing-tier` | `on_demand` | `on_demand`, `reserved_1yr`, `reserved_3yr`, `spot` |
| `--workload-profile` / `-w` | none | `small`, `medium`, `large`, `enterprise`. Sets realistic traffic and storage defaults |

Examples:

```bash
cloudwright cost spec.yaml
cloudwright cost spec.yaml --workload-profile medium
cloudwright cost spec.yaml --compare gcp,azure
cloudwright cost spec.yaml --pricing-tier reserved_1yr
```

### `reconcile-cost`

Read one or more local AWS FOCUS extracts and a JSON manifest containing the billing scope,
resource mappings and forecasts. The manifest declares one AWS billing account and sub-account,
region, period and currency. Repeat `--actual` for disjoint extracts. Unknown or unmatched inputs
stay visible in the report. Duplicate rows and invalid scope produce a nonzero exit.

```bash
cloudwright --json reconcile-cost examples/finops-reconciliation/aws-mapping.json \
  --actual examples/finops-reconciliation/aws-four.csv
```

The report identifies billed and effective amounts, reconciliation coverage and variance. Omit
`--json` for terminal tables. [Billing reconciliation](finops-reconciliation.md)

### `inference-cost`

Compare the forecast cost of a workload at dated hosted and GPU rates. Supply `--mlperf-result`
with `--measurement-source` to use an independent local GPU result. Use `--max-in-flight` for an
explicit per-GPU concurrency assumption when the workload comparison needs it.

```bash
cloudwright --json inference-cost examples/inference/synthetic.json
```

The report preserves its pricing inputs, assumption coverage, and separate theoretical and
feasible crossings. [Inference costs](inference-costs.md)

### Billing and inference in `tui`

In Cost, inspect the architecture forecast alongside a supplied billing or inference comparison.
Use `--billing-map` with `--billing-actual`, and use `--inference-workload` for an inference
comparison. Add `--inference-mlperf`, `--inference-source`, and optionally
`--inference-max-in-flight` for the GPU measurement. [Billing reconciliation](finops-reconciliation.md) · [Inference costs](inference-costs.md)

## Validate and compliance

### `validate`

Run compliance or Well-Architected checks against a spec. Exit code 1 on any failure.

Runs offline.

```bash
cloudwright validate <spec.yaml> --compliance <frameworks> [options]
cloudwright validate <spec.yaml> --well-architected [options]
```

| Option | Default | Description |
|---|---|---|
| `--compliance` | none | Comma-separated frameworks: `hipaa`, `pci-dss`, `soc2`, `fedramp`, `gdpr` |
| `--well-architected` | off | Run Well-Architected pillar checks |
| `--report` | none | Write a markdown compliance report to this path |
| `--pdf` | none | Write a PDF compliance report (needs `cloudwright-ai[pdf]`) |

Examples:

```bash
cloudwright validate spec.yaml --compliance hipaa,soc2
cloudwright validate spec.yaml --well-architected
cloudwright validate spec.yaml --compliance pci-dss --report report.md
```

---

### `compliance`

Deeper scan that maps every finding to its exact framework control ID. Optionally folds in a Checkov deep scan against the exported Terraform.

Runs offline. Checkov integration needs `pip install 'cloudwright-ai[compliance]'` and `checkov` on PATH.

```bash
cloudwright compliance <spec.yaml> [options]
```

| Option | Default | Description |
|---|---|---|
| `--frameworks` / `-f` | all | Comma-separated: `hipaa`, `soc2`, `pci-dss`, `fedramp`, `gdpr`, `iso27001`, `nist` |
| `--checkov` / `--no-checkov` | auto-detect | Force or skip the Checkov deep scan |
| `--fail-on` | `high` | Fail on: `critical`, `high`, `medium`, `none` |
| `--output` / `-o` | none | Write a markdown control report to this path |

Examples:

```bash
cloudwright compliance spec.yaml
cloudwright compliance spec.yaml --frameworks hipaa,soc2 -o controls.md
cloudwright compliance spec.yaml --checkov --fail-on critical
```

---

### `security`

Scan for security anti-patterns: unencrypted stores, public-facing databases, missing WAF, weak auth, overly permissive protocols.

Runs offline.

```bash
cloudwright security <spec.yaml> [options]
```

| Option | Default | Description |
|---|---|---|
| `--fail-on` | `high` | Fail on: `critical`, `high`, `medium`, `none` |
| `--output` / `-o` | none | Write findings to a file |

Example:

```bash
cloudwright security spec.yaml --fail-on medium
```

---

### `review` (v1.6)

Unified offline review: runs scorer, linter, and validator together and returns a single severity-ranked finding list. Free, no API key needed.

```bash
cloudwright review <spec.yaml> [options]
```

| Option | Default | Description |
|---|---|---|
| `--compliance` | none | Comma-separated frameworks to include in the validator pass |
| `--well-architected` | off | Include Well-Architected checks |

Examples:

```bash
cloudwright review spec.yaml
cloudwright review spec.yaml --compliance hipaa --well-architected
cloudwright --json review spec.yaml
```

---

### `check`

Compares a proposed design with its baseline. Cloudwright prices both files with the same catalog and runs the
same checks on both. It does not call a model and does not run an infrastructure preview.

```bash
cloudwright check <base.yaml> <proposed.yaml> [options]
```

| Option | Default | Description |
|---|---|---|
| `--compliance` | from the designs | Framework to assess: `hipaa`, `pci-dss`, `soc2`, `fedramp`, `gdpr`. Repeatable. |
| `--require` | none | `no-introduced-blockers` or `preview`. Repeatable. |
| `--pricing-tier` | `on_demand` | `on_demand`, `reserved_1yr`, `reserved_3yr` or `spot`, for both files |
| `--workload-profile` | none | `small`, `medium`, `large` or `enterprise`, for both files. Without it, each file keeps its own values. |
| `--saved` | off | Compare the two quotes in the files. Do not use it with a tier or a profile. |
| `--well-architected` | off | Include Well-Architected checks |
| `--base-sha`, `--head-sha` | none | Full Git object ID of each file |

Without `--compliance`, the review assesses the frameworks that the two designs declare. With
`--require no-introduced-blockers`, it also assesses those frameworks when you select others.

A blocker is a finding of high or critical severity. An introduced blocker is one that is new in the proposed
design, or that rose to that severity.

A missing or partial price does not change the decision of `no-introduced-blockers`, because a price does not
make a blocker. A price calculation that fails gives `missing-evidence`, or `violated` if the change also adds a
blocker.

| Exit code | Meaning |
|---|---|
| 0 | The advisory run completed, or the required policy is met. |
| 1 | The policy is violated, or required evidence is missing. |
| 2 | The input is bad, or the run or a price calculation failed. |

`check` does not run a preview, so `--require preview` never passes. It exits 1, or 2 if the input is bad.

`--json` returns the report in `data.review`:

- `decision`: `advisory`, `satisfied`, `violated` or `missing-evidence`.
- `fingerprint`: the same for the same designs, options, Git IDs, catalog and Cloudwright version.
- `findings`: each with an `id` and a `disposition`. The `id` stays the same when you run the same comparison again.
- `changes`: each added, removed or updated field. A text under a name such as `password` or `api_key` shows as
  `[removed]`. A number there still shows.
- `cost`: both prices and `delta_monthly`. A total is `null` when a component or a transfer does not have a price.
  If both designs leave out the volume of the same transfers, the difference covers the priced parts and
  `delta_basis` is `priced-subtotal`. If the change adds, removes or alters a transfer without a volume, or if a part does
  not have a price, the difference is unknown.
- `checks`: what ran, and why a check did not pass.

Examples, with the files in `examples/change-review/`:

```bash
cloudwright check examples/change-review/base.yaml examples/change-review/head-saved.yaml --compliance soc2
cloudwright --json check examples/change-review/with-controls.yaml examples/change-review/with-logging.yaml \
  --compliance soc2 --require no-introduced-blockers
```

The first command exits 0. The second exits 1, because the change removes access controls.

The web API gives the same report at `POST /api/review/change`. Send `head`, and optionally `base`,
`compliance`, `well_architected`, `pricing_tier`, `workload_profile`, `saved`, `requirements`, `base_sha` and
`head_sha`. It returns `review` and a one-line `summary` with status 200, also when the policy is violated.
It returns 400 for a bad design or too much text, and 503 when a price calculation fails. It returns 422 for more
than 200 parts, bad options, unknown fields or price values.

---

## Export and plan

### `export`

Export an ArchSpec to IaC, diagram, or audit formats.

Runs offline (SVG/PNG need the D2 binary: `curl -fsSL https://d2lang.com/install.sh | sh`).

```bash
cloudwright export <spec.yaml> --format <fmt> [options]
```

| Option | Description |
|---|---|
| `--format` / `-f` | `terraform`, `pulumi-ts`, `pulumi-python`, `cloudformation`, `mermaid`, `d2`, `svg`, `png`, `sbom`, `aibom`, `compliance` |
| `--output` / `-o` | Output file or directory. For `terraform`, `pulumi-ts`, `pulumi-python`: pass a directory path for a full project layout. |

Examples:

```bash
cloudwright export spec.yaml --format terraform -o ./infra
cloudwright export spec.yaml --format pulumi-ts -o ./infra
cloudwright export spec.yaml --format cloudformation -o template.yaml
cloudwright export spec.yaml --format mermaid
cloudwright export spec.yaml --format sbom -o sbom.json
```

---

### `plan`

For a Terraform export, Cloudwright runs `init -backend=false`, then `validate` to check configuration and provider schemas. Validation needs no cloud credentials and does not check remote state or provider APIs. Initialization can need network access to fetch providers or modules. [Terraform validation reference](https://developer.hashicorp.com/terraform/cli/commands/validate)

The Terraform target uses OpenTofu or Terraform on PATH and runs a plan by default. Pulumi targets run `pulumi preview`. A plan or preview can need cloud credentials. The CLI reports initialization, validation, and preview separately. In JSON output, `validated` reports whether standalone validation passed, and `plan_ran` reports whether preview completed. Deployment uses a separate command.

```bash
cloudwright plan <spec.yaml> [options]
```

| Option | Default | Description |
|---|---|---|
| `--target` / `-t` | `terraform` | `terraform`, `pulumi-python`, `pulumi-ts` |
| `--no-plan` | off | Skip the Terraform plan after validation (Terraform target only) |
| `--timeout` | `180` | Seconds allowed for each tool subprocess |

Examples:

```bash
cloudwright plan spec.yaml
cloudwright plan spec.yaml --no-plan
cloudwright plan spec.yaml --target pulumi-ts
cloudwright --json plan spec.yaml
```

---

## Migration planning and evidence

### `migrate`

Plan a transition and check recorded cutover evidence. The commands run offline. They never copy
data, apply infrastructure, switch traffic, or run a cutover.

```bash
cloudwright migrate <command> [options]
```

| Command | Description |
|---|---|
| `packs` | List installed migration domain packs. |
| `plan PROJECT` | Build ordered waves, supplied-cost economics, and acceptance gates. |
| `verify PROJECT EVIDENCE` | Rebuild the gates, then check observations. Exit 2 when blocking gates fail or are missing. |
| `demo` | Run the packaged PH telco project and evidence from start to finish. |

`plan` options:

| Option | Default | Description |
|---|---|---|
| `--output` / `-o` | none | Write the migration assessment as YAML. |
| `--pack` | project value | Replace the project's optional domain-pack selection. |

`verify` options:

| Option | Default | Description |
|---|---|---|
| `--output` / `-o` | none | Write the checked evidence pack as YAML. |
| `--pack` | project value | Replace the project's optional domain-pack selection. |

Examples:

```bash
cloudwright migrate packs
cloudwright migrate plan examples/migrations/ph-telco-project.yaml -o assessment.yaml
cloudwright migrate verify examples/migrations/ph-telco-project.yaml examples/migrations/ph-telco-evidence.yaml -o evidence-pack.yaml
cloudwright migrate demo
cloudwright --json migrate demo
```

The global `--json` flag wraps the result under `data.assessment`, `data.evidence_pack`, or
`data.packs`. See [Migration planning and evidence](migrations.md) for the file schema, Python API,
domain-pack format, and limits.

---

## Import and drift

### `import`

Import an existing Terraform state file or CloudFormation template into an ArchSpec YAML.

Runs offline.

```bash
cloudwright import <source> [options]
```

| Option | Default | Description |
|---|---|---|
| `--format` / `-f` | auto-detect | `terraform` or `cloudformation` |
| `--output` / `-o` | stdout | Write ArchSpec YAML to this file |
| `--name` | from source | Override the architecture name |

Examples:

```bash
cloudwright import terraform.tfstate -o spec.yaml
cloudwright import stack.yaml --format cloudformation -o spec.yaml
```

---

### `import-live`

Walk live cloud APIs to produce an ArchSpec from running infrastructure. Needs `pip install 'cloudwright-ai[live-import]'` and cloud credentials.

```bash
cloudwright import-live [options]
```

| Option | Default | Description |
|---|---|---|
| `--provider` | `aws` | `aws`, `gcp`, `azure` |
| `--region` | `us-east-1` | Cloud region |
| `--profile` | none | AWS named profile (`~/.aws/credentials`) |
| `--project` | none | GCP project ID (or `GOOGLE_CLOUD_PROJECT` env) |
| `--subscription` | none | Azure subscription ID (or `AZURE_SUBSCRIPTION_ID` env) |
| `--services` | all | Comma-separated subset, for example `ec2,rds,s3` |
| `--output` / `-o` | stdout | Write ArchSpec YAML to this file |
| `--name` | auto | Override the architecture name |

Examples:

```bash
cloudwright import-live --provider aws --region us-east-1 -o spec.yaml
cloudwright import-live --provider aws --profile staging --services ec2,rds
cloudwright import-live --provider gcp --project my-project-123 -o gcp-spec.yaml
cloudwright import-live --provider azure --subscription xxxxxxxx-xxxx-... -o azure.yaml
```

---

### `drift`

Compare a design spec against deployed infrastructure to detect configuration drift.

Runs offline.

```bash
cloudwright drift <spec.yaml> <infra-file> [options]
```

| Option | Default | Description |
|---|---|---|
| `--format` / `-f` | `auto` | Infrastructure format: `auto`, `terraform`, `cloudformation` |

Example:

```bash
cloudwright drift spec.yaml terraform.tfstate
cloudwright --json drift spec.yaml stack.yaml --format cloudformation
```

---

### `diff`

Show the structural diff between two ArchSpec files: added, removed, and changed components, and total cost delta.

Runs offline.

```bash
cloudwright diff <spec-a.yaml> <spec-b.yaml>
```

Example:

```bash
cloudwright diff v1.yaml v2.yaml
cloudwright --json diff v1.yaml v2.yaml
```

---

## Analysis

### `lint`

Detect architecture anti-patterns: unencrypted data stores, single-AZ databases, missing load balancer on public compute, missing auth, oversized instances.

Runs offline.

```bash
cloudwright lint <spec.yaml> [options]
```

| Option | Default | Description |
|---|---|---|
| `--strict` | off | Fail on warnings in addition to errors |

Example:

```bash
cloudwright lint spec.yaml
cloudwright lint spec.yaml --strict
cloudwright --json --stream lint spec.yaml
```

---

### `score`

Score an architecture across 5 dimensions: reliability (30%), security (25%), cost efficiency (20%), compliance (15%), complexity (10%). Returns 0-100 with a letter grade.

Runs offline.

```bash
cloudwright score <spec.yaml> [options]
```

| Option | Default | Description |
|---|---|---|
| `--with-cost` | off | Run cost estimation before scoring (improves cost-dimension accuracy) |

Example:

```bash
cloudwright score spec.yaml
cloudwright score spec.yaml --with-cost
```

---

### `analyze`

Analyze blast radius, single points of failure, and dependency structure.

Runs offline.

```bash
cloudwright analyze <spec.yaml> [options]
```

| Option | Default | Description |
|---|---|---|
| `--component` / `-c` | all | Focus analysis on a specific component ID |

Examples:

```bash
cloudwright analyze spec.yaml
cloudwright analyze spec.yaml --component rds_primary
```

---

### `policy`

Evaluate a spec against custom policy rules defined in a YAML file. Built-in checks cover budget limits, provider constraints, needed components, and compliance flags.

Runs offline.

```bash
cloudwright policy <spec.yaml> --rules <rules.yaml>
```

Exit code 1 when any `deny` rule fires. A budget rule uses current catalog prices. It keeps the pricing tier and
the workload profile that the file holds.

---

### `adr`

Generate an Architecture Decision Record (MADR format) from a spec.

**Needs:** `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` (falls back to a deterministic template if the LLM is unavailable).

```bash
cloudwright adr <spec.yaml> [options]
```

| Option | Default | Description |
|---|---|---|
| `--output` / `-o` | stdout | Write the ADR markdown to this file |
| `--title` | auto | ADR title |
| `--decision` | auto | Specific decision to document |

Example:

```bash
cloudwright adr spec.yaml -o docs/adr-001.md
cloudwright adr spec.yaml --decision "use Aurora Serverless over standard RDS"
```

---

## Misc

### `init`

Create an ArchSpec from a pre-built template. Use `--list` to see available templates.

Runs offline.

```bash
cloudwright init --template <name> [options]
cloudwright init --list
```

| Option | Default | Description |
|---|---|---|
| `--template` / `-t` | none | Template name (see `--list`) |
| `--output` / `-o` | `spec.yaml` | Output file |
| `--list` / `-l` | off | List available templates |
| `--provider` | from template | Override provider |
| `--region` | from template | Override region |
| `--name` | from template | Override architecture name |
| `--compliance` | none | Comma-separated compliance frameworks |
| `--budget` | none | Monthly budget in USD |
| `--project` / `-p` | off | Create a `.cloudwright/` project directory with a config file |

Examples:

```bash
cloudwright init --list
cloudwright init --template aws-three-tier -o infra.yaml
cloudwright init --template aws-three-tier --compliance hipaa --budget 5000
```

---

### `schema`

Look up service config fields, pricing formula, and cross-cloud equivalents, or list the checks for a compliance framework.

Runs offline.

```bash
cloudwright schema <query>
```

`query` is either a `provider.service` key (for example `aws.ec2`, `gcp.cloud_sql`) or a compliance framework name (`hipaa`, `soc2`).

Examples:

```bash
cloudwright schema aws.ec2
cloudwright schema gcp.cloud_run
cloudwright schema hipaa
cloudwright --json schema aws.rds
```

---

### `catalog`

Search and compare cloud instances from the bundled pricing catalog.

Runs offline.

```bash
cloudwright catalog search <query> [options]
cloudwright catalog compare <instance1> <instance2> ...
```

| `search` option | Description |
|---|---|
| `--provider` | Filter by provider: `aws`, `gcp`, `azure` |
| `--vcpus` | Minimum vCPUs |
| `--memory` | Minimum memory in GB |

Examples:

```bash
cloudwright catalog search "memory-optimized aws"
cloudwright catalog search "4 vcpu 32gb" --provider aws
cloudwright catalog compare m5.xlarge m6i.xlarge
```

---

### `refresh`

Fetch live pricing from cloud provider APIs and write into the local catalog database.

Needs network access. Does not need an LLM key.

```bash
cloudwright refresh [options]
```

| Option | Default | Description |
|---|---|---|
| `--provider` / `-p` | all | `aws`, `gcp`, or `azure` |
| `--category` / `-c` | all | Filter to a category or service name |
| `--region` / `-r` | default | Override region for pricing lookups |
| `--dry-run` | off | Fetch but don't write to catalog |

---

### `databricks-validate`

Validate Databricks components in a spec against a live workspace. Needs `pip install 'cloudwright-ai[databricks]'` and `DATABRICKS_HOST` / `DATABRICKS_TOKEN`.

```bash
cloudwright databricks-validate <spec.yaml> [--host URL] [--token TOKEN]
```

---

### `mcp`

Start an MCP server exposing Cloudwright tools to AI agents (Claude Desktop, Cursor, Cline).

```bash
cloudwright mcp [options]
```

| Option | Default | Description |
|---|---|---|
| `--tools` / `-t` | all | Comma-separated tool groups: `design`, `cost`, `validate`, `analyze`, `export`, `session`, `review`, `compliance`, `plan`, `migration` |
| `--transport` | `stdio` | `stdio` or `sse` |

See [MCP Reference](mcp-reference.md) for setup instructions.

---

### `integrate`

Print, and optionally write, the wiring that connects an AI coding harness to cloudwright. Each client stores its MCP config in a different file, under a different key. This command emits the right shape for the one you name. Do not hand-write the config.

```bash
cloudwright integrate --list                            # every supported harness
cloudwright integrate --harness claude-code             # print the exact wiring
cloudwright integrate --harness cursor --write          # merge it into .cursor/mcp.json
cloudwright integrate --rules --agent-file claude       # gate block for CLAUDE.md
```

Pick exactly one of the three modes: `--list`, `--harness <name>`, or `--rules`.

| Option | Default | Description |
|---|---|---|
| `--list` / `-l` | off | List supported harnesses, their config file, key, and rules file |
| `--harness` / `-H` | none | Print the MCP wiring for one harness, in that client's own format |
| `--rules` | off | Emit a harness-agnostic block that gates infra changes through cloudwright |
| `--agent-file` | `agents` | Rules target for `--rules`: `agents`, `claude`, or `gemini` |
| `--write` | off | Write to the file instead of only printing. Creates parent directories |
| `--output` / `-o` | per harness | Override the default write path |
| `--force` | off | Overwrite an existing cloudwright entry without confirmation |

This command supports eleven harnesses. Ten speak MCP: Claude Code, Cursor, Cline, Windsurf, GitHub Copilot, Zed, OpenAI Codex CLI, JetBrains Junie, Kiro, and Antigravity. Aider speaks no MCP, so it gets a CLI-pipe recipe built on `cloudwright <cmd> --json`.

`--write` leaves an existing conflicting entry untouched unless you pass `--force`. Roo Code, Continue.dev, Amazon Q Developer, and Google Gemini CLI are discontinued or superseded, so this command skips them.

Full per-harness matrix in [integrations.md](integrations.md).

## New flags in v1.6.0

| Command | Flag | Purpose |
|---|---|---|
| `compliance` | `--oscal` / `-O` | Also emit an OSCAL 1.1.2 component-definition JSON (to `<output>.oscal.json` when `--output` is set, else stdout). |
| `compliance` | `--traceability` | Print the chain component -> Terraform resource -> framework control ID -> status. |
| `cost` | `--carbon` | Include a design-time carbon (kg CO2e/month) estimate. |
| `cost` | `--focus` | Export monthly estimates as CSV (`-o file.csv` or stdout). `BilledCost` and `EffectiveCost` contain estimates and `CostBasis` marks each row as a forecast. Stderr reports unpriced components and omitted transfers. |
| `export` | `--format opentofu` | Alias for the Terraform HCL target (OpenTofu-compatible). `tofu`/`terraform` for `plan` is auto-detected; override with `CLOUDWRIGHT_TF_BINARY`. |
| `drift` | `--remediate` | Turn detected drift into a read-only remediation preview: diff -> cost delta -> quality delta -> terraform/tofu plan. |

`cloudwright design` now runs a generate -> critique -> repair loop by default and records a `critique` block (score, grade, findings, repair iterations) in `spec.metadata`. The same critics are exposed offline as `cloudwright review <spec>`.
