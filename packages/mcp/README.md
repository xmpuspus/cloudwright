# cloudwright-ai-mcp

mcp-name: io.github.xmpuspus/cloudwright

[![xmpuspus/cloudwright MCP server](https://glama.ai/mcp/servers/xmpuspus/cloudwright/badges/score.svg)](https://glama.ai/mcp/servers/xmpuspus/cloudwright)

MCP (Model Context Protocol) server for [Cloudwright](https://github.com/xmpuspus/cloudwright) architecture intelligence.

Exposes Cloudwright's architecture and migration capabilities as MCP tools for use with MCP-compatible clients.

## Installation

```bash
pip install cloudwright-ai-mcp
```

## Usage

```bash
cloudwright mcp
```

To start the server without an install first, run `uvx cloudwright-ai-mcp`. It takes the same options.

Or add to your MCP client configuration:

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

## Available Tools

- `design_architecture` generates a cloud architecture from a natural-language request.
- `estimate_cost` forecasts monthly infrastructure charges.
- **reconcile_aws_focus**: Match explicitly supplied AWS FOCUS charges to a scoped forecast and return a redacted report
- **compare_inference_costs**: Compare hosted and GPU rates and assess the supplied capacity and latency limits
- `validate_compliance` checks an architecture against HIPAA, PCI DSS, SOC 2, FedRAMP, or GDPR.
- `export_architecture` exports Terraform, CloudFormation, Mermaid, D2, C4, or an SBOM.
- `import_calm_architecture` imports a FINOS CALM architecture with a mapping report and recoverable input.
- `compare_provider_costs` compares estimated costs across cloud providers.
- **review_architecture**: free, offline scorer + linter + validator critique (no LLM)
- `review_change` compares baseline and proposed ArchSpecs using current prices and lists field changes and findings. Hosts that support MCP Apps can open the read-only diagram, focus a component or connection, and recheck the same inputs. The tool also returns text and structured results over stdio.
- **scan_compliance_controls**: Map findings to framework control IDs with optional OSCAL 1.1.2 output
- `plan_infrastructure` validates the Terraform export by default. Set `run_plan=True` to request a Terraform plan or a Pulumi preview. Both can need cloud credentials. Pulumi targets run only when you set `run_plan=True`. Check `plan_ran` for completion. The tool never applies changes.
- **plan_migration**: builds dependency-ordered waves, supplied-cost economics, and acceptance gates
- **import_migration_inventory**: builds a draft project and exposes dependencies, mapping gaps, and collection coverage
- **verify_migration**: rebuilds migration gates and checks evidence for a visible closure decision
- **get_history_record**: read a record by digest in the host-configured history project
- **get_approved_pattern**: read the active CALM version and digest in the host-configured approval store
- **chat_create_session**: Create a persistent multi-turn design session
- **chat_send**: Send a message to an existing session
- **chat_list_sessions**: List all saved sessions
- **chat_delete_session**: Delete a session

Sessions persist to `~/.cloudwright/sessions/` and survive process restarts.
Sessions older than `CLOUDWRIGHT_MCP_SESSION_TTL_DAYS` (default 7) are swept on
server start and on every `chat_list_sessions` call.

## License

MIT
