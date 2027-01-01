# Cloudwright

*Design a cloud architecture or plan a migration. Get costs, controls, code, and checked evidence.*

[![PyPI](https://img.shields.io/pypi/v/cloudwright-ai.svg)](https://pypi.org/project/cloudwright-ai/) [![CI](https://github.com/xmpuspus/cloudwright/actions/workflows/ci.yml/badge.svg)](https://github.com/xmpuspus/cloudwright/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE) [![Python 3.12+](https://img.shields.io/pypi/pyversions/cloudwright-ai)](https://pypi.org/project/cloudwright-ai/) [![xmpuspus/cloudwright MCP server](https://glama.ai/mcp/servers/xmpuspus/cloudwright/badges/score.svg)](https://glama.ai/mcp/servers/xmpuspus/cloudwright)
[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-xmpuspus-cloudwright-2dac966c/badge.svg)](https://www.tensorblock.co/mcp/servers/github-xmpuspus-cloudwright-2dac966c)


<p align="center"><img src="examples/cloudwright-hero.gif" alt="An earlier Cloudwright demo shows architecture setup, cost estimates, HIPAA and SOC 2 control IDs, and Terraform validation." width="820"></p>

```bash
pip install 'cloudwright-ai[cli]'
cloudwright init --template three_tier_web --output design.yaml
cloudwright migrate demo
cloudwright cost design.yaml
```

Cloudwright turns one line of English into a typed spec, a cost breakdown, a control-mapped compliance report,
and infrastructure code. A source estate and target become ordered migration waves, explicit costs,
and evidence gates. It covers AWS, GCP, Azure and Databricks across 114 service keys. Only `design`, `modify`,
`chat` and `adr` call a model. The plan command can use the network without a model API key.

[Quickstart](#quickstart) &middot; [Migrations](#migration-verification-checks-each-wave) &middot; [Compliance](#every-finding-carries-the-control-id-it-violates) &middot; [Agents](#one-mcp-server-reaches-11-coding-agents) &middot; [Docs](docs/) &middot; [Changelog](CHANGELOG.md)

## A prompt produces a spec, a cost, a control-mapped report, and Terraform

- **Spec.** Typed YAML you commit, diff and review. Everything below reads from it.
- **Cost.** Per component and region-aware, with a confidence flag on every line.
- **Compliance.** HIPAA, SOC 2, PCI-DSS, FedRAMP, GDPR, ISO 27001 and NIST 800-53 control IDs.
- **Infrastructure code.** Terraform, OpenTofu, Pulumi (TypeScript or Python) and CloudFormation.
- **Diagrams.** ASCII, Mermaid, D2, and a web canvas you can edit by hand.
- **An MCP server**, so any coding agent runs the same checks inside its own loop.

Exports carry safe defaults. S3 gets a public-access block, SSE and versioning. RDS gets encryption, multi-AZ
and deletion protection. EC2 gets IMDSv2. A compliance framework overrides the workload profile, and always
forces encryption and high availability.

## Quickstart

The example and migration demo run without a model key. To edit the example in a browser, install
`pip install 'cloudwright-ai[web]'`, run `cloudwright chat --web` and open `design.yaml`.
Choose the original file as a baseline in Review to see what changed. Download your edits before closing the tab.

For a new design from a description, set `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` first.

```bash
cloudwright design "HIPAA healthcare API on AWS with Postgres and Redis"
cloudwright cost spec.yaml --workload-profile medium
cloudwright compliance spec.yaml --frameworks hipaa,soc2
cloudwright export spec.yaml --format terraform -o ./infra
cloudwright plan spec.yaml --target terraform          # validates the export and attempts a plan
cloudwright migrate demo                               # packaged migration proof, fully offline
```

Add `--json` before any subcommand for machine-readable output, or `--stream` to watch tokens arrive. Set `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` for the four commands that need a model.

## Compare two designs in the terminal

Run these commands from the repository root.

```bash
python3 -m pip install 'cloudwright-ai-cli[tui]'
cloudwright tui examples/change-review/head-saved.yaml --base examples/change-review/base.yaml
```

Inspect a finding, return to the same row and save your draft separately. Compare the
[cost of possible corrections](docs/cost-corrections.md) against your budget and minimum capacity.
See the [keyboard controls](docs/terminal-review.md), [CALM checks](docs/calm.md)
and [saved Terraform plan format](docs/terraform-plan-review.md).

## Compare an approved design with inventory or Terraform state

Compare a saved design with dated inventory or local Terraform state. The drift result shows
confirmed changes and collection gaps separately. [Inventory drift](docs/inventory-drift.md)

```bash
cloudwright --json drift approved.yaml inventory.json --format inventory --remediate
```

Project history keeps approvals, inputs and review digests after the design changes. Use
`cloudwright history --project payments timeline` with the CLI's `tui` extra to browse the records,
or open History in a configured canvas. [Project history](docs/project-history.md)

Pin a CALM pattern to an exact version and digest. The local copy stays available during a FINOS Hub outage.
[Pattern approvals](docs/project-patterns.md)

## Migration verification checks each wave

<p align="center"><img src="examples/cloudwright-migration-web-demo.gif" alt="The Migration tab runs the PH telecommunications proof project. It reports five ordered waves, migration economics, 22 passing evidence gates, and a Ready to close result. The view then scrolls through the dependency route and evidence groups." width="820"></p>

The migration model covers infrastructure, applications, data, platforms, networks, facilities, and business
services in one dependency graph. It works for on-premises, cloud, cross-cloud, hybrid, data-center, and
application moves. It plans and checks work. It never copies data, applies infrastructure, switches traffic,
or runs a cutover.

```bash
cloudwright migrate plan examples/migrations/ph-telco-project.yaml -o assessment.yaml
cloudwright migrate verify examples/migrations/ph-telco-project.yaml examples/migrations/ph-telco-evidence.yaml
```

<p align="center"><img src="examples/cloudwright-migration-cli-demo.gif" alt="The offline CLI builds five PH telco migration waves and costs. It checks 22 gates and returns Ready to close." width="760"></p>

The core keeps telco fields in an external `ph_telco` pack. The first example uses it for subscriber,
billing, usage-record, number-porting, privacy, recovery, and source-shutdown gates. A manufacturing ERP
fixture proves the same planner works without that pack. Missing blocking evidence changes the result to
`closed: false` and makes `migrate verify` exit with code 2. Each evidence file carries the deterministic
assessment ID, so observations from an older target or cutover plan cannot close a revised assessment.

MCP clients use `plan_migration`, `verify_migration` and `import_migration_inventory` in the `migration` tool group.

Use the Migration tab to open or edit local YAML or JSON, inspect an inventory draft, and download the
current project, evidence and assessment. See [Inventory migration](docs/inventory-migration.md) to draft a project from dated observations.

See [Migration planning and evidence](docs/migrations.md) for the file contract, Python API, HTTP routes,
domain-pack format, limits, and recording commands.

## Inspect an existing FINOS CALM architecture

Open **Spec → Import CALM architecture** to see mapped and unresolved nodes, inspect authored relationships,
and download the original document and mapping report. Use a deployment mapping to produce a portable ArchSpec
for pricing and supported exports. [CALM import guide](docs/calm-import.md)

## Every finding carries the control ID it violates

<p align="center"><img src="examples/cloudwright-controls-web-demo.gif" alt="The web canvas Compliance tab shows per-framework check and control IDs for HIPAA, SOC 2 and FedRAMP." width="820"></p>

Other tools scan infrastructure after you deploy it. Cloudwright maps each finding to its control before any
resource exists. The fix then costs a spec edit instead of a change ticket. HIPAA `164.312(a)(2)(iv)`, SOC 2 `CC6.1`
and FedRAMP `SC-28` come from the built-in scanner. If Checkov is on your PATH, the report includes its results.

- `--oscal` writes an OSCAL 1.1.2 component-definition with deterministic UUIDs.
- `--traceability` prints the chain from component to resource to control to status.
- `cloudwright plan` reports validation and preview separately. A preview can need cloud credentials. The command never applies changes.

## Review a design offline without an API key

<p align="center"><img src="examples/cloudwright-review-demo.gif" alt="cloudwright review prints a severity-ranked table for the patient-portal spec. It scores the spec 39 out of 100, with 15 findings and 8 blocking. A second command traces each component and Terraform resource to a violated HIPAA control." width="760"></p>

`cloudwright review` runs the scorer, the linter and the validator over a spec, and returns one severity-ranked
report. The same three critics run inside `cloudwright design`. When blocking findings survive generation, the
architect repairs the spec once and records the change in `spec.metadata.critique`. Pass
`Architect(repair=False)` to turn that off.

## Canvas edits never call the model, so they are instant and free

<p align="center"><img src="examples/cloudwright-smart-canvas-demo.gif" alt="The web canvas with a boundary-aware diagram. A catalog drawer adds an ElastiCache node, a side panel edits its label and config, and the cost total updates." width="820"></p>

Add, drag, connect, edit and delete are deterministic frontend mutations. The Catalog drawer serves the resource
list per provider and five approved multi-resource modules. Its standards check flags orphan connections,
partial modules and missing tags. An intact module exports as a single Terraform `module` block, with the
catalog's pinned source and version.

## One MCP server reaches 11 coding agents

To install the 22 Cloudwright skills and the MCP server together, install [uv](https://docs.astral.sh/uv/) and run this command in Claude Code.

```text
/plugin install cloudwright --marketplace xmpuspus/cloudwright
```

The plugin uses `uvx` to run `cloudwright-ai-mcp==2.0.0` over stdio. Skip the separate Claude Code integration below if you use the plugin.

To install all 22 skills separately, run `npx skills add xmpuspus/cloudwright`. For Gemini CLI, install [uv](https://docs.astral.sh/uv/) and run `gemini extensions install https://github.com/xmpuspus/cloudwright`.

For Cline CLI, install [uv](https://docs.astral.sh/uv/) and run this command.

```bash
cline mcp add cloudwright --yes --json -- uvx cloudwright-ai-mcp==2.0.0
```

Call `list_services` with `{"provider":"aws"}` and look for `s3` in the catalog. This check works without a model key. Designing an architecture from a prompt needs a model provider and can incur charges.

For a server-only setup, run the command for your client.

```bash
cloudwright integrate --harness claude-code       # exact wiring, in that client's format
cloudwright integrate --harness cursor --write    # merge it into the right file
cloudwright integrate --rules --agent-file claude # a gate block for CLAUDE.md
```

Do not hand-write the config. `cloudwright integrate` emits it for Claude Code, Cursor, Cline, Windsurf, GitHub
Copilot, Zed, Codex CLI, Junie, Kiro and Antigravity. Aider uses a CLI pipe because it does not support
MCP. Zed expects `context_servers`, Copilot expects `servers`, and Codex
wants a TOML table.

The server exposes 31 tools in 12 groups: design, cost, validate, analyze, export, session, review, compliance,
plan, migration, history, and patterns. Full matrix in [docs/integrations.md](docs/integrations.md).


## Compare forecasts with bills and inference rates

Use local AWS FOCUS extracts to reconcile billed and effective charges against a scoped forecast.
Run an inference comparison with dated hosted and GPU rates, then check the price crossing against
the supplied capacity and latency limits.

```bash
cloudwright --json reconcile-cost examples/finops-reconciliation/aws-mapping.json \
  --actual examples/finops-reconciliation/aws-four.csv
cloudwright --json inference-cost examples/inference/synthetic.json
```

The same reports are available in the terminal, browser Cost tab, and MCP cost group.
[Billing reconciliation](docs/finops-reconciliation.md) · [Forecast accuracy](docs/forecast-accuracy.md) · [Inference costs](docs/inference-costs.md)

## Commands to grade, scan, compare, and plan

`lint` runs 10 anti-pattern checks. `score` grades 5 dimensions. `analyze` reports blast radius and single
points of failure. `policy` enforces policy-as-code with 9 built-in rules. `security` scans the spec and the
exported HCL. `drift` compares a design against a `tfstate`, and `--remediate` turns the gap into a cost,
compliance and plan preview.

`check` compares a proposed design with its baseline. It shows what the change adds, removes and costs, and
whether it meets the policy:

```bash
cloudwright check base.yaml proposed.yaml --compliance soc2 --require no-introduced-blockers
```

`review`, `compliance` and `plan` are above. See [docs/cli-reference.md](docs/cli-reference.md).

The GitHub Action runs the same comparison on a pull request and keeps one comment with the result. See
[docs/github-action.md](docs/github-action.md).

## Python API

```python
from cloudwright import ArchSpec
from cloudwright.cost import CostEngine
from cloudwright.validator import Validator
from cloudwright.exporter import export_spec

spec = ArchSpec.from_file("spec.yaml")
priced = CostEngine().estimate(spec, workload_profile="medium")
findings = Validator().validate(spec, compliance=["hipaa", "pci-dss"])
hcl = export_spec(spec, "terraform", output_dir="./infra")
```

## v1.10.0 adds migration planning with evidence-based closure

- **One model covers the full estate.** Infrastructure, data, applications, platforms, networks,
  facilities, and business services share one dependency graph.
- **Dependencies determine the waves.** The planner schedules prerequisites first, rejects cycles,
  checks rollback paths, and reports unresolved mappings.
- **Closure needs evidence.** Missing or failed blocking observations prevent closure and make
  `migrate verify` return exit code 2.
- **Industry rules stay outside the engine.** Optional YAML packs add acceptance gates without adding
  industry fields to the core.
- **PH telco is the first proof.** The product remains industry-neutral. A manufacturing ERP fixture
  uses the same planner without a domain pack.

v1.10.1 is a security release for exports and previews. Upgrade before you open a spec from a source that
you do not trust. The [changelog](CHANGELOG.md) lists what changed.

Earlier releases added control-ID mapping and `plan` (v1.5.0), the self-correcting architect and OSCAL
(v1.6.0), `cloudwright integrate` (v1.7.0), the responsive dark-theme canvas (v1.8.0), and measured
canvas interaction fixes (v1.9.0). Full history in [CHANGELOG.md](CHANGELOG.md).

## Compatibility

- Python 3.12+
- Models: Anthropic (Claude Sonnet, Haiku) and OpenAI (GPT-5+ family), auto-detected from env.
- Clouds: AWS, GCP, Azure, Databricks. 114 service keys total.
- Install variants: `cloudwright-ai[cli]`, `cloudwright-ai[web]`, `cloudwright-ai-mcp`.

For 2.0 dependency requirements, portable history backups and restoring an existing 1.x project, see the [upgrade and rollback guide](docs/major-version-upgrade.md).

## Contributing, license, changelog

- Contributing guide: [CONTRIBUTING.md](CONTRIBUTING.md)
- License: MIT, see [LICENSE](LICENSE)
- Full release history: [CHANGELOG.md](CHANGELOG.md)
