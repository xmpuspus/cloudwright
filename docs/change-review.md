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

In the Python API, `cloudwright.change_review.review_change(base, head)` returns a
versioned report with input hashes, policy and catalog digests, the priced
breakdown, and field-level changes. Keep the fingerprint with its evidence.
A new input, pricing option, catalog, policy, or tool version creates a fresh
fingerprint. The generation time lives outside the fingerprint.

The report matches findings by rule and subject. The two-instance baseline and
four-instance proposal both have SOC 2 logging and access-control blockers. The
resize introduces zero blockers. The SOC 2 review assesses the submitted design.
