# Design requirements and pricing

A matched template and a generated design use the same requirement checks. Cloudwright prices the proposed architecture using its declared region and the current catalog. Results include the monthly estimate, pricing confidence and any unpriced components or transfer omissions.

```sh
cloudwright --json design 'AWS three-tier 3-tier web app with RDS and ALB' \
  --budget 500 --availability 99.99 --compliance soc2
cloudwright design 'AWS three-tier 3-tier web app with RDS and ALB' \
  --budget 500 --availability 99.99 --compliance soc2 --output architecture.yaml
```

This prompt matches the bundled AWS design and can run without model credentials. The bundled catalog estimates it at $541.59 per month, $41.59 above the $500 budget. The JSON response includes `data.requirements`. Saved YAML carries the same assessment under `metadata.requirements`.

Explicit comparison, migration, and infrastructure import descriptions use their corresponding model prompts. The `--provider` option accepts `aws`, `gcp`, `azure`, and `databricks` and takes precedence over the description. A new design that mentions one provider uses that provider. A new design without a named provider defaults to AWS. When the request names multiple providers, supply `--provider` to constrain the result.

| Requirement | How to read it |
|---|---|
| Budget | A modeled amount above the cap is violated. Below the cap, unpriced components or omitted transfers leave the result unknown. A complete modeled amount within the cap is met. The reason then counts the component prices that are rough estimates. |
| Region | Evaluates the component and architecture locations declared in the design against the requested scope. |
| Availability | With a target of 99.5% or more, a database that the design declares as single-zone is a violation. In all other cases the result is unknown, because a design cannot show operational availability. |
| Policy | Evaluates the selected frameworks' design checks. A failed check produces a violation. Missing framework coverage can leave the result unknown. |

The pricing workload defaults to the design's declared profile when supported. Specify `--workload-profile` to set it directly and `--pricing-tier` to choose a rate model. An explicit `estimated_monthly_gb: 0` is zero transfer. Missing transfer can use a workload estimate or be excluded, with that distinction reflected in pricing confidence.

To reprice an existing design, run the cost command with the new assumptions.

```sh
cloudwright --json cost architecture.yaml --pricing-tier reserved_1yr --workload-profile large
```

Use `cloudwright --json cost architecture.yaml --saved` to read its saved quote.

A generated design gets a limited number of repair tries when the checks find a high or critical finding. A template is not repaired. Cloudwright keeps the design from before if a repair adds such a finding, raises one to critical or removes a component. It also keeps it if a requirement result gets worse. A check that already fails counts once. A repair can thus add another part that fails the same check, without a message.
