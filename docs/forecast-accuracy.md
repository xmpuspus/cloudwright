# Measure forecast accuracy

Compare forecast and observed charges for the same billing period and currency. Map both sides
to the same component IDs. Put any cost that could not be mapped in `unallocated_cost` and record
its row count in `unmatched_rows`. Accuracy calculations use matched components. The report keeps
coverage and unmatched rows visible.

The signed variance is actual minus forecast. The absolute aggregate error is the size of that
difference. Component absolute errors are summed separately, so offsetting component errors stay
visible. Percentage error uses the sum of absolute matched actual charges as its denominator.
When that amount is zero, the percentage is unavailable and monetary errors remain available.

The benchmark evaluator reads the optional `forecast` and `actuals` objects from each case in a
results file. Each object carries `period_start`, `period_end`, `currency`, and a `components` mapping.
The following example forecasts USD 100 for `web` and records USD 120 in comparable actuals.

```json
[
  {
    "case_id": "matched-web",
    "case_name": "Comparable web charges",
    "tool": "cloudwright",
    "forecast": {
      "period_start": "2024-09-01",
      "period_end": "2024-10-01",
      "currency": "USD",
      "components": {"web": "100"}
    },
    "actuals": {
      "period_start": "2024-09-01",
      "period_end": "2024-10-01",
      "currency": "USD",
      "components": {"web": "120"}
    },
    "expected": {"max_monthly_cost": 500}
  }
]
```

```sh
python3 benchmark/evaluate.py results.json --output evaluated.json
python3 benchmark/report.py evaluated.json --output forecast-report.md
```

The example reports +USD 20 signed variance and USD 20 absolute error for one matched component.
Its USD 100 forecast meets the USD 500 budget. Change only the budget to USD 90 and the budget
verdict changes while the measured forecast error remains USD 20. A USD 1 forecast still meets
the original budget and misses those observed charges by USD 119.

Missing actuals and incompatible periods or currencies leave accuracy unavailable. Use the
[reconciliation guide](finops-reconciliation.md) to prepare comparable AWS billing evidence.
