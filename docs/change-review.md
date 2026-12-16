# Compare architecture revisions

Cloudwright prices both inputs from the same catalog when you review a change.
Each revision keeps its own declared region. Choose the same pricing tier and
workload profile for both, or request the historical quotes explicitly.

```sh
cloudwright --json cost examples/change-review/head-saved.yaml
cloudwright --json cost examples/change-review/head-saved.yaml --saved
```

The bundled February 27, 2026 catalog prices the four-instance proposal at
$715.75 per month. Its saved quote shows $575.59 per month. Current pricing
reports omitted connection volumes and unpriced components. The priced subtotal
stays visible when a component prevents Cloudwright from estimating the total.
The review shows a monthly difference when both revisions cover the same
transfer charges. If one revision omits a charge that the other includes, the
monthly difference stays unknown.

Provider comparisons in `POST /api/cost` use the same tier and workload
profile for the source and alternatives. An alternative with incomplete
pricing has an unknown monthly total and reports `priced_subtotal`. Its nested
estimate shows which components or transfer volumes were unavailable.

In the Python API, `cloudwright.change_review.review_change(base, head)` returns a
versioned report with input hashes, policy and catalog digests, the priced
breakdown, and field-level changes. Keep the fingerprint with its evidence.
A new input, pricing option, catalog, policy, or tool version creates a fresh
fingerprint. The generation time lives outside the fingerprint.

The report matches findings by rule and subject, including individual resources
and connections. The two-instance baseline and
four-instance proposal both have SOC 2 logging and access-control blockers. The
resize introduces zero blockers. The SOC 2 review assesses the submitted design.

## Review and enforce from the CLI

```sh
cloudwright --json check examples/change-review/base.yaml examples/change-review/head-saved.yaml --compliance soc2
cloudwright --json check examples/change-review/with-controls.yaml examples/change-review/with-logging.yaml --compliance soc2 --require no-introduced-blockers
```

The report is under `data.review` in JSON output. A completed advisory run and a
satisfied policy exit with 0. A violated policy or missing mandatory evidence
exits with 1. Invalid input and execution failures exit with 2. A skipped preview
leaves `--require preview` unsatisfied. Add `--base-sha` and `--head-sha` when
the files come from known Git revisions.
If a selected compliance validator produces no checks for a revision, the
required finding check reports missing evidence.

FastAPI accepts the pair at `POST /api/review/change`. Send `base` and `head`
as ArchSpec objects alongside options such as `compliance: ["soc2"]`. The MCP
tool `review_change` takes the same objects and returns a short text summary
with a structured `review`. Start the review-only group with
`cloudwright mcp --tools review --transport stdio`.
