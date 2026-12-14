# Forecast and AWS billed-cost reconciliation

A Cloudwright price estimate has `basis: forecast`, including estimates read from older files. The forecast CSV retains legacy FOCUS-style columns for existing consumers and marks every row `CostBasis=forecast`. The actuals reader rejects both the marked export and its older unmarked format.

Reconciliation takes one or more local AWS FOCUS CSV extracts and a manifest. Every row must match the specified payer, sub-account, AWS region, currency and billing period. A null sub-account or region in the manifest selects rows with that attribute absent. The manifest maps each provider service and resource ID to a forecast component. Several resources can map to one component. Unmapped actual rows and forecasts with no matching actuals remain visible. Compare extracts independently when they overlap. A repeated source row is an error.

The report keeps billed and effective totals separate and serializes money as decimal strings. It lists matched and unmatched forecast charges, matched and unmatched actual charges, anonymous references to forecast lines, and row counts. Raw account IDs, resource IDs, component labels and billing rows stay out of the report. A partial extract is partial even if all its rows match.

The signed variance uses billed actuals minus forecast. Usage and rate attribution require a complete-period source and compatible quantities, pricing units and list prices on the related usage rows. A discount uses the supported difference between contracted and list cost when the contracted amount equals billed cost. A credit with no supported explanation stays in the unexplained matched variance or the unmatched charges. The report keeps unexplained variance and unmatched forecasts separate from both budget and published rates.

[Prepared public excerpts and their mapping](../examples/finops-reconciliation/)

## Review a bill in the terminal

To inspect the same figures under Cost in an interactive terminal, supply both billing options with the architecture.

```sh
cloudwright tui examples/change-review/base.yaml \
  --billing-map examples/finops-reconciliation/aws-mapping.json \
  --billing-actual examples/finops-reconciliation/aws-four.csv
```

Press `3` for Cost. Select a FOCUS row to inspect billed and effective charges, forecast coverage, or variance. The supplied billing reconciliation is separate from the current architecture quote and does not change when the architecture is edited.

## Run the local samples

```sh
cloudwright --json reconcile-cost examples/finops-reconciliation/aws-mapping.json \
  --actual examples/finops-reconciliation/aws-four.csv
```

Omit `--json` for a terminal table. Repeat `--actual` only for disjoint extracts. The web endpoint is `POST /api/cost/reconcile` and the MCP tool is `reconcile_aws_focus` in the `cost` group. Both accept `mapping` with the parsed JSON manifest and `csv_sources` with the file contents. The web endpoint follows the app's API key and request-size settings.

In the canvas, open the Cost tab and select the manifest and extracts under Billing reconciliation. Replacing an input clears the old result. Download reconciliation exports only the redacted report.

The Billing reconciliation GitHub workflow runs the two public fixture cases separately, writes aggregate totals to the job summary and retains their redacted JSON reports as an artifact. Its fixture configuration never reads private customer exports.
