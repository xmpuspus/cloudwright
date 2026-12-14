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
