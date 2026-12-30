# Compare costed corrections

`cloudwright compare --corrections` reprices the proposed architecture and its alternatives with one catalog and one tier and workload profile. For a budget violation, offer a previous architecture with `--baseline` as a sizing reference. Specify an explicit minimum count for each resource you can resize. The report retains rejected choices and identifies the preferred eligible correction by edit count, then by current monthly price.

```sh
cloudwright --json compare examples/change-review/head-saved.yaml --corrections \
  --baseline examples/change-review/base.yaml --budget 600 --minimum-count web=2 \
  --compliance soc2 --assume-zero-transfer
```

For this fixture, the current estimate is $715.75 per month. Two web instances estimate $575.59 per month, a $140.16 reduction. With `--minimum-count web=4`, the resize fails the demand requirement. Use `--minimum-count cluster.node_count=4` for a different supported count field.

The fixture compares resources with an explicit zero-transfer assumption for its three unmeasured connections. Measured transfer values take precedence over the assumption. Use measured values or a workload profile for an estimate that includes traffic. If any billed resource or transfer remains unpriced, the candidate price stays unknown and the option cannot rank as eligible.

Use `--region` to add a location restriction and `--compliance` to include a design-control framework. Each edited version keeps the original architecture's constraints. A new or worse blocking finding disqualifies a correction. Inspect the individual requirement results for existing findings and availability limits.

To recheck an edited version, save a candidate's `spec` from the JSON response and pass it back with `--candidate path/to/edited.yaml` under the same options. The command prices the edited version again and displays reasons for any refused options. You can pass `--candidate` more than once. For provider comparisons, continue using `cloudwright compare SPEC --providers gcp,azure`.

## Choose a workload for both designs

When you supply `--baseline`, pass `--workload-profile large` to apply the large traffic defaults to both designs. Without that option, the comparison uses the values recorded in the files. A profile name in the proposed design alone cannot supply missing transfer estimates for the pair. The API and MCP accept the same choice through `workload_profile` on the review request.

Without a baseline, `compare --corrections` can still use the design's saved workload profile.

## Use corrections in a paired review

Open a current file and baseline in the browser review. Expand **Costed corrections**, enter the monthly budget and demand floors, then run the comparison. The result includes the current monthly estimate, the preferred and rejected options, and a download of each eligible spec. Downloading a correction leaves the current file available.

The paired review API (`POST /api/review/change`) and MCP `review_change` accept a `correction_options` object alongside the current `head` and optional `base`. For the three-tier example, send the following options and set `compliance` to `["soc2"]` on the review.

```json
{
  "budget_monthly": 600,
  "demand_floors": [{"component_id": "web", "field": "count", "minimum": 2}],
  "assume_zero_transfer": true
}
```

The response adds `corrections` alongside `review` and `summary`. The same review tier, workload, and selected controls apply to the fresh correction estimates. Send edited ArchSpec objects under `correction_options.candidates` using a name for each copy. The review accepts up to 32 generated and edited options per request.
