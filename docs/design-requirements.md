# Design requirements and pricing

A matched template and a generated design use the same requirement checks. Cloudwright prices the proposed architecture using its declared region and the current catalog. Results include the monthly estimate, pricing confidence and any unpriced components or transfer omissions.

```sh
cloudwright --json design 'AWS three-tier 3-tier web app with RDS and ALB' \
  --budget 500 --availability 99.99 --compliance soc2
cloudwright design 'AWS three-tier 3-tier web app with RDS and ALB' \
  --budget 500 --availability 99.99 --compliance soc2 --output architecture.yaml
```

This prompt matches the bundled AWS design and can run without model credentials. The bundled catalog estimates it at $541.59 per month, $41.59 above the $500 budget. The baseline in `examples/change-review/base.yaml` has a larger CDN workload and costs $575.59 per month with the same catalog. The JSON response includes `data.requirements`. Saved YAML carries the same assessment under `metadata.requirements`.

Explicit comparison, migration, and infrastructure import descriptions use their corresponding model prompts. The `--provider` option accepts `aws`, `gcp`, `azure`, and `databricks` and takes precedence over the description. A new design that mentions one provider uses that provider. When the request names multiple providers, supply `--provider` to constrain the result.

If the description does not mention a provider, a bundled template that matches comes first. Cloudwright skips a template if the region in the request, or a well-known service such as GKE or AKS, belongs to another cloud. In other cases, the model chooses the cloud from the services and the region. If they do not show a cloud, it uses AWS. The region result then does not check the provider.

A bundled template has its own region, instance counts and sizes. Set the region with `--region`. If your request names another number, change it with `cloudwright modify` or in the file.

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

If the checks find a high or critical problem in a generated design, Cloudwright asks the model once to fix it. This is a repair. It keeps the region, the provider and the instance counts of the design. A template is not repaired.

Cloudwright keeps the design from before in these cases:

- The repair adds a high or critical problem, or raises one to critical.
- The repair removes a component or replaces its service.
- The repair cuts the connection between two components, or lowers the known transfer volume between them.
- The repair gives a component a size that the catalog cannot price.
- A requirement result gets worse. `met` is best, then `unknown`, then `violated`.

A check that already fails counts once. A repair can add another part that fails the same check, without a message. The check for encryption in transit counts each connection. So a repair cannot add a second plain HTTP connection.

The `design` command, the web design routes and the MCP design tool give these results. A later `modify` checks them again. If your edit mentions another cloud and brings in a part on it, the first provider does not apply any more. A design that the chat model writes does not have the results, and the web canvas does not show them.
