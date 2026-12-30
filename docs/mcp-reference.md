# MCP Reference

Cloudwright exposes 31 tools across 12 groups through a Model Context Protocol (MCP) server. Supported clients include Claude Code, Cursor, Cline, Windsurf, GitHub Copilot, Zed, Codex CLI, Junie, Kiro, and Antigravity. Run `cloudwright integrate --harness <name>` to generate the wiring for your client. See [integrations.md](integrations.md).

Related: [Getting Started](getting-started.md) | [CLI Reference](cli-reference.md) | [Troubleshooting](troubleshooting.md) | [README](../README.md)

---

## Install

The MCP server is a separate package:

```bash
pip install cloudwright-ai-mcp
```

Or install it alongside the CLI and web extras:

```bash
pip install 'cloudwright-ai[all]'
```

---

## Configure Claude Desktop

Add this to `claude_desktop_config.json` (same shape works for Cursor and Cline):

```json
{
  "mcpServers": {
    "cloudwright": {
      "command": "cloudwright",
      "args": ["mcp"]
    }
  }
}
```

On macOS, the config file is at:
`~/Library/Application Support/Claude/claude_desktop_config.json`

Restart Claude Desktop after editing the file.

---

## Start the server manually

```bash
# All 31 tools, stdio transport (default)
cloudwright mcp

# Subset of tool groups
cloudwright mcp --tools design,cost

# SSE transport for HTTP clients
cloudwright mcp --transport sse

# Without an install first. The package command takes the same options.
uvx cloudwright-ai-mcp
```

Valid tool group names for `--tools`: `design`, `cost`, `validate`, `analyze`, `export`, `session`, `review`, `compliance`, `plan`, `migration`.

---

## Tool groups and tools

### design (3 tools)

Tools for creating, changing and translating architectures. `design_architecture` and `modify_architecture` call an LLM and
need `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`. `compare_providers` is offline.

| Tool | Description |
|---|---|
| `design_architecture` | Generate a cloud architecture from a natural-language description. Returns a complete ArchSpec with components, connections, and cost estimate. |
| `modify_architecture` | Apply a natural-language modification instruction to an existing ArchSpec. Returns an updated spec. |
| `compare_providers` | Translate an ArchSpec to one or more target providers, returning one alternative ArchSpec per provider. It uses the local service mappings and needs no API key. |

---

### cost (4 tools)

Architecture and inference forecasting and billing reconciliation. The tools run offline without a model call.

| Tool | Description |
|---|---|
| `estimate_cost` | Forecast the monthly charges for an ArchSpec. Returns a per-component breakdown and total. Supports pricing tiers: `on_demand`, `reserved_1yr`, `reserved_3yr`, `spot`. |
| `compare_provider_costs` | Compare the monthly cost totals of an ArchSpec across cloud providers. Returns one numeric cost summary per provider. |
| `reconcile_aws_focus` | Compare explicitly supplied AWS FOCUS CSV data with scoped forecasts. Returns a redacted breakdown of billed and effective charges, coverage and variance. |
| `compare_inference_costs` | Compare dated hosted and GPU quotes for the same workload. Returns forecast economics, capacity and latency checks, and a feasible crossing when supported. |

---

### validate (4 tools)

Static analysis and compliance checks. All tools are offline, read-only, and use no LLM or network.

| Tool | Description |
|---|---|
| `validate_compliance` | Validate an ArchSpec against compliance frameworks (`hipaa`, `pci-dss`, `soc2`, `fedramp`, `gdpr`). Returns pass/fail per check with remediation hints. |
| `security_scan` | Scan an ArchSpec for security anti-patterns (unencrypted stores, public databases, missing WAF, weak auth). Returns severity-graded findings per component. |
| `scan_terraform` | Scan Terraform HCL source directly for security misconfigurations. No Terraform binary invoked. |
| `lint_architecture` | Lint an ArchSpec for architectural anti-patterns. Returns warnings with rule name, severity, component IDs, and recommendation. |

---

### analyze (3 tools)

Structural analysis and quality scoring. All tools are offline, read-only.

| Tool | Description |
|---|---|
| `analyze_blast_radius` | Analyze blast radius, SPOFs, and dependency structure. Returns direct and transitive dependents per component. Optionally scoped to one component ID. |
| `score_architecture` | Score an ArchSpec across 5 dimensions (reliability, security, cost efficiency, compliance, complexity). Returns per-dimension scores, weighted total (0-100), and letter grade. |
| `diff_architectures` | Diff two ArchSpec files. Returns added/removed/changed components, connections, cost delta, compliance impact, and a human-readable summary. |

---

### export (4 tools)

IaC generation and catalog lookup. All tools are offline.

| Tool | Description |
|---|---|
| `import_calm_architecture` | Import selected FINOS CALM nodes and relationships from base64 input. Returns the ArchSpec, mapped projection, mapping report and original input in structured data and JSON text. |
| `export_architecture` | Export an ArchSpec to Terraform HCL, CloudFormation YAML, Mermaid, D2, CALM 1.3, SBOM, AIBOM, or compliance markdown. CALM exports include a stable relationship map in `calm_mapping`. |
| `list_services` | List all cloud services in the registry for a given provider (aws, gcp, azure, databricks). Returns slug, name, category, and supported tiers per service. |
| `catalog_search` | Search the cloud instance catalog by provider, text query, vCPU count, memory size, or maximum hourly price. Returns matching instances with specs and pricing. |

---

### session (4 tools)

Stateful multi-turn conversation sessions. `chat_send` calls an LLM and needs an API key. The other tools are offline.

| Tool | Description |
|---|---|
| `chat_create_session` | Create a stateful design session. Returns a `session_id` handle. Accepts optional provider, monthly budget, and compliance constraints frozen for the session. |
| `chat_send` | Send a message to an existing session. Returns the LLM response text, updated ArchSpec (if produced), and token usage for this turn and cumulative. |
| `chat_list_sessions` | List all saved sessions with metadata: session_id, timestamps, token usage, and whether a spec is present. |
| `chat_delete_session` | Delete a session and its history. Destructive, no undo. Returns `{deleted: true}` on success. |

---

### review (2 tools)

Offline architecture critique. No LLM, no network, no API key.

| Tool | Description |
|---|---|
| `review_architecture` | Run the deterministic critics (scorer, linter, validator) against an ArchSpec and return a severity-ranked report: `{score, grade, findings, blocking_count, summary}`. Accepts optional `compliance` frameworks and a `well_architected` flag. This is the same engine as the `cloudwright review` CLI command. |
| `review_change` | Compare the proposed ArchSpec (`head`) to an optional `base` with one catalog and policy. The structured `review` includes prices, field changes, findings and a decision. The `diagram` uses component and connection identifiers. Supply a CALM policy to check a pattern or `correction_options` to compare alternatives in `corrections`. Bad input or failed pricing returns an error. |

The `review` group exposes `ui://cloudwright/review-change.html` when the installed MCP SDK supports app resources. The read-only diagram shows the reviewed head and details for each component or connection. Recheck runs the same review inputs again. To review an edit, call `review_change` with the new head. The tool also returns the assessment as text and structured data over stdio.

---

### compliance (1 tool)

Control-mapped compliance scanning with optional OSCAL output. Offline, no API key.

| Tool | Description |
|---|---|
| `scan_compliance_controls` | Scan an ArchSpec against compliance frameworks and map every finding to its control ID. With `oscal=true`, returns an OSCAL 1.1.2 `component-definition` document instead of the plain report. Optional `checkov` deep scan and `traceability` chain. |

---

### plan (1 tool)

Read-only validation and preview. This tool never applies changes.

| Tool | Description |
|---|---|
| `plan_infrastructure` | Export an ArchSpec and run `terraform`/`tofu` `init -backend=false` + `validate` (default), or a full `plan`/`preview` with `run_plan=true`. Pulumi targets run only with `run_plan=true`. The Terraform target returns an error for a spec with a module block. Returns a structured result. Degrades to `{available: false}` when the IaC toolchain is absent; there is no apply path. |

---

### migration (3 tools)

Read-only migration planning and evidence checks. These tools do not need an LLM or cloud credential, and they do not write infrastructure.

| Tool | Description |
|---|---|
| `plan_migration` | Build dependency-ordered migration waves, supplied-cost economics, and acceptance gates from a `MigrationProject`. Read-only. |
| `import_migration_inventory` | Build a draft `MigrationProject` from dated inventory, preserving discovery limits and review decisions. See [Inventory migration](inventory-migration.md). |
| `verify_migration` | Rebuild the assessment from a `MigrationProject`, check `EvidenceInput`, and return the closure decision with every failed or missing gate. |

---

### history (1 tool)

| Tool | Description |
|---|---|
| `get_history_record` | Look up a record by digest in the host-configured project. The receipt omits the stored design and reports whether review inputs still match. See [Project history](project-history.md). |

### patterns (1 tool)

| Tool | Description |
|---|---|
| `get_approved_pattern` | Read the host-configured project's active CALM version and digest. An explicit version must match the pin. An optional refresh verifies that same version and reports a remote match, local pin, or failed refresh. See [Pattern approvals](project-patterns.md). |

---

### Inspect a paired review in an MCP App host

Choose `review_change` in a client that supports the MCP Apps extension. Supply a head and optional baseline,
then inspect a node or connection in the read-only diagram. Use **Back to diagram** to return to that item.
**Recheck** runs the same review arguments again and shows the current review result and head revision.

![Architecture review in a narrow MCP Apps host](screenshots/cloudwright-mcp-review.png)

## Example: design and export from Claude

Once configured, you can ask Claude:

> "Design a HIPAA-compliant 3-tier API on AWS with PostgreSQL, then export it as Terraform."

Claude will call `design_architecture` with `compliance=["hipaa"]`, receive the ArchSpec, then call `export_architecture` with `format="terraform"` and return the HCL.

---

## Example: multi-turn session

```
User: Create a conversation session for an AWS architecture with a $5000/month budget.
      [calls chat_create_session -> {session_id: "abc123def456"}]

User: Design a web app with a CDN and a managed database.
      [calls chat_send(session_id="abc123def456", message="Design...")]

User: Add a Redis cache.
      [calls chat_send(session_id="abc123def456", message="Add a Redis cache")]
```

Sessions persist across Claude Desktop restarts (stored on disk in `~/.cloudwright/sessions/`).

---

## Which tools need an API key

Tools that call an LLM need `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`:

- `design_architecture`, unless a bundled template matches the request
- `modify_architecture`
- `chat_send`

All other tools are pure computation: no LLM, no network, no cost beyond the MCP call itself.

---

## Partial tool registration

To limit which tools the AI agent can call (useful for cost control or read-only contexts):

```bash
# Only offline analysis tools
cloudwright mcp --tools validate,analyze,export

# Only design tools (LLM-backed)
cloudwright mcp --tools design,session

# Cost tools only
cloudwright mcp --tools cost
```

---

## SSE transport

For clients that prefer HTTP/SSE over stdio:

```bash
cloudwright mcp --transport sse
```

The server listens on a local port. Configure the client with the SSE endpoint URL instead of a command/args pair.

---

## Troubleshooting MCP

**Tools not appearing in Claude Desktop:** Restart Claude Desktop after editing `claude_desktop_config.json`. Confirm `cloudwright` is on PATH by running `cloudwright --version` in a terminal.

**`cloudwright-ai-mcp` not installed:** Run `pip install cloudwright-ai-mcp` and confirm the `cloudwright` binary is the one from that environment.

**LLM tools return errors:** Set `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` in the shell environment where Claude Desktop runs. On macOS, you may need to set it in `~/.zshenv` instead of `~/.zshrc`.

See [Troubleshooting](troubleshooting.md) for more.
