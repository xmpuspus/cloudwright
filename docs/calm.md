# CALM 1.3 mapping profile

Cloudwright exports a CALM 1.3 view of an ArchSpec. Keep the ArchSpec for pricing, infrastructure exports and edits. The mapping profile version is `1.0`.

| ArchSpec field | CALM representation |
| --- | --- |
| Component ID, label and description | Node `unique-id`, `name` and `description`. IDs carry through unchanged. |
| Component service category | A database or cache becomes `database`, networking and CDN become `network`, storage becomes `data-asset`, and the default is `service`. |
| Provider, service, region and tier | `node.metadata.cloudwright`. A supported component region takes precedence over the ArchSpec region. |
| Sizing and deployment flags | `node.metadata.cloudwright.config`. The profile includes scalar sizes such as count, storage, machine type, engine and SKU, with selected flags such as Multi-AZ, encryption and backup. Other config keys are omitted. |
| Connections and protocols | `connects` relationships. Recognized CALM protocols use the native field. Metadata preserves the authored protocol, port, traffic estimate, and interaction kind when supplied. |
| Destination port | A node interface ID derived from the destination, protocol and port. The relationship metadata refers to the interface. The approved route rule compares the bare endpoint nodes. |
| ArchSpec name, provider and region | Document `metadata.cloudwright`, alongside the profile version. |

The profile exports the described design. It leaves pricing, budget checks, controls, boundaries and preview results in their existing Cloudwright views. Use CALM schema checks for document structure and a separately approved pattern for project policy.

## Save relationship IDs in a sidecar

Store the versioned JSON map alongside the ArchSpec. `project(spec, mapping)` returns the architecture and updated map. Exact selectors match regardless of array order. A uniquely labeled relationship retains its ID when an endpoint changes. Distinct labels, protocols, ports or interaction kinds distinguish parallel relationships. If the selected fields cannot distinguish two relationships, add distinct labels or explicitly edit the map before retrying. An initial export without a sidecar assigns deterministic IDs to each distinguishable relationship.

The [three-tier sidecar](../examples/calm/by-id.relationships.json) defines the IDs already named by the independent [three-tier policy](../examples/calm/by-id.pattern.json). The pattern digest is `3cc53ea59b01efa48d93471c3e6d19dcc416259fb0b390bd911daffe3c2c5113`. Use the digest from the project approval record when checking a proposed design.

## Run the pinned local validator

Install the validator from the supplied npm lock. The install fetches the tooling, and validation resolves schemas from the packaged CALM 1.3 copy. Cloudwright blocks network access in the validator process and reports missing local schema references.

```sh
npm ci --prefix examples/calm/validator --ignore-scripts --no-audit --no-fund
export CLOUDWRIGHT_CALM_BIN="$(realpath examples/calm/validator/node_modules/.bin/calm)"
"$CLOUDWRIGHT_CALM_BIN" --version
```

The profile pins FINOS CLI `1.75.0` and the [Apache-2.0 CALM schema revision](https://github.com/finos/calm-schema/tree/47e2a41a0e1e5e9fe639b30ce2adae8c4abc5b6d/schema). The packaged [schema license](../packages/core/cloudwright/data/calm/1.3/LICENSE.txt) accompanies the original schema bytes. The validator's expected schema bundle digest is `75b94dadad753299bc4d81e8ba3f0051812ef7860d7ff06ab1381394517bc25a`.

```python
from pathlib import Path

from cloudwright.calm import ApprovedPattern, validate
from cloudwright.exporter.calm import CalmRelationshipMap, project
from cloudwright.spec import ArchSpec

example = Path("examples/calm")
spec = ArchSpec.from_file("packages/core/cloudwright/data/templates/three_tier_web.yaml")
mapping = CalmRelationshipMap.from_file(example / "by-id.relationships.json")
projection = project(spec, mapping)
policy = ApprovedPattern.from_file(
    example / "by-id.pattern.json",
    "3cc53ea59b01efa48d93471c3e6d19dcc416259fb0b390bd911daffe3c2c5113",
)
result = validate(projection.architecture, policy)
print(result.schema.state, result.pattern.state)
```

The example returns `passed passed`. Redirecting the `database-access` source to `alb` retains its ID and returns `passed failed`. The pattern diagnostic gives the expected `web → db` route and the observed `alb → db` route. An unavailable validator leaves export usable and a required pattern unverified.

## Review and export from the CLI

```sh
cloudwright export examples/change-review/base.yaml --format calm \
  --calm-map examples/calm/by-id.relationships.json --output calm-output

cloudwright --json check examples/change-review/base.yaml examples/change-review/head-saved.yaml \
  --calm-pattern examples/calm/by-id.pattern.json \
  --calm-sha256 3cc53ea59b01efa48d93471c3e6d19dcc416259fb0b390bd911daffe3c2c5113 \
  --calm-map examples/calm/by-id.relationships.json --require calm-pattern
```

The export directory contains `architecture.calm.json` and `relationships.calm-map.json`. Use `--calm-map-output` to choose a separate sidecar path. For an advisory check, omit `--require`. `--calm` uses the locally configured policy when one exists and otherwise runs schema validation. Exit 1 means a required check failed or its evidence is unavailable. Exit 2 remains the input or execution failure status.

## Select a trusted policy for API, browser, and MCP reviews

Configure these variables in the process that serves the review. Set them from approved project artifacts. The exact paths belong to the host configuration.

```sh
export CLOUDWRIGHT_CALM_PATTERN_FILE="$(realpath examples/calm/by-id.pattern.json)"
export CLOUDWRIGHT_CALM_PATTERN_SHA256=3cc53ea59b01efa48d93471c3e6d19dcc416259fb0b390bd911daffe3c2c5113
export CLOUDWRIGHT_CALM_RELATIONSHIPS_FILE="$(realpath examples/calm/by-id.relationships.json)"
```

- Call `POST /api/review/change` or the MCP `review_change` tool with `calm: true` for advisory checks. Use `requirements: ["calm-pattern"]` for enforcement. The paired report includes independent schema and pattern states, provenance digests, and any redacted route mismatch.
- In the browser review, select **Advisory** or **Required** under **CALM pattern**. **Inspect edge** highlights a mismatched connection. **Back to finding** or Esc restores the review row.
- Call `POST /api/export` or MCP `export_architecture` with `format: "calm"` and an optional `calm_mapping` document. Read the architecture from `content` and persist the returned `calm_mapping`. The browser export view can load and download the map. `POST /api/download` supports `calm` and `calm-map` as separate JSON downloads.

The CI fixture job reads the approved example from the PR base where available and independently verifies the pinned SHA-256 of the pattern, relationship map and validator lock before using them. The redirected graph exercises the mandatory policy's refusal.
