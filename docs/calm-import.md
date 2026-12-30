# Import a FINOS CALM architecture

Cloudwright reads the architecture and a user-supplied CALM 1.3 pattern URI map
from local files. It records the document and local pattern SHA-256 digests. This
import checks the document structure required to build the projection. Use the
independent CALM schema and approved pattern checks for validation. Imported
controls are references authored in the source architecture.

The following command uses the pinned Conference Signup workshop architecture and
the supplied illustrative AWS mapping. Run it from the repository root with the
Cloudwright CLI installed and an empty output directory.

```sh
CALM=packages/core/tests/fixtures/calm-import
cloudwright import "$CALM/signup.filled.json" --format calm \
  --schema-map "$CALM/mapping.json" --mapping "$CALM/sku-map.json" \
  --output selected.yaml --supported-output supported.yaml \
  --original-output original.json --report-output mapping-report.json
cloudwright check selected.yaml supported.yaml --compliance soc2
cloudwright cost selected.yaml
cloudwright cost supported.yaml
```

| Artifact | Contents |
| --- | --- |
| `selected.yaml` | Five visible nodes and three representable connections. |
| `original.json` | Exact input bytes, including flows, controls, unknown properties and the deployment relationship. |
| `mapping-report.json` | All four authored relationships, node mapping decisions, source digests, and fields retained only in CALM. |
| `supported.yaml` | Load balancer, two-instance EC2 service, PostgreSQL RDS instance mapping, and connections between mapped nodes. |

The AWS mapping prices three components at a $533.09 monthly subtotal using the
bundled catalog and no modeled network charges. The external browser and logical
cluster have no deployment mapping, and the fixture supplies no traffic volume.
The selected architecture shows partial cost coverage and blocks IaC export. The
explicit mapped-only projection can be rechecked and exported.

Omit `--mapping` to inspect unresolved nodes. An authored Cloudwright 1.0 CALM
profile can also supply the explicit deployment mapping for its supported
round-trip fields. A generic CALM service, actor or group has no inferred cloud
SKU. Repeat `--node` and `--relationship` to choose a narrower view. An explicitly
chosen connection requires both endpoints, and a deployment group requires its
container and members. Unknown interface references and relationships that
ArchSpec cannot represent stay visible in the mapping report and original bytes.
The output paths are distinct and must be new files.

The raw workshop architecture is `signup.architecture.json`. Its filled copy
provides authored values for the URL, hostname, ports and image references. The
local URI map resolves the workshop pattern's canonical URI and the alternate Hub
lookup without contacting the Hub. The upstream workshop architecture is
[FINOS Conference Signup 1.0.0](https://hub.calm.finos.org/api/calm/namespaces/workshop/architectures/1/versions/1.0.0).

In the browser, open **Spec → Import CALM architecture**, select a local CALM
document and optional deployment mapping, and import it. The resulting report
offers the original, the mapping report, and the mapped projection as downloads.
Open either projection explicitly to review and export it.

For a terminal session, run `cloudwright tui --import-calm "$CALM/signup.filled.json"
--schema-map "$CALM/mapping.json" --mapping "$CALM/sku-map.json"` and press **9**
to inspect source node and relationship mappings.

The HTTP `POST /api/spec/import-calm` endpoint and MCP `import_calm_architecture`
tool accept `original_base64`, an optional display `filename`, an optional
deployment `mapping` object, and optional `node_ids` and `relationship_ids`.
Both return `spec`, `report`, `supported_projection`, and the original bytes
as `original_base64`. For HTTP and MCP, an operator supplies
`CLOUDWRIGHT_CALM_IMPORT_SCHEMA_MAP` as a local path to the approved URI map.
