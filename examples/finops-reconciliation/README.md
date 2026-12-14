# AWS FOCUS reconciliation examples

The FinOps Foundation published the [FOCUS 1.0 sample data](https://github.com/FinOps-Open-Cost-and-Usage-Spec/FOCUS-Sample-Data/blob/adbdd17a132984d6e8583c149c236d2199c3f5bc/FOCUS-1.0/focus_sample.csv) under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). These two CSVs are excerpts reserialized with all original columns. Their source file SHA-256 is `e91e5ac7edf01ed2c9d926f37ef7dc1ae2aae97956fea8da6c9ee488b1c2839e`. The [FOCUS sandbox](https://www.finops.org/insights/focus-sandbox/) describes the Foundation's AWS samples.

- `aws-four.csv` selects source records 201, 313, 457, and 525 after the header. With `aws-mapping.json`, it yields USD 3.624 matched billed, −0.9897 unmatched billed, and 2.6343 total billed. Effective costs are USD 4 matched, −1 unmatched, and 3 total.
- `aws-sample.csv` contains 225 records for one AWS sub-account, with USD 13.61648254970 billed and USD 13 effective. The two mapped resources are in that sub-account.
- The forecasts in `aws-mapping.json` are synthetic. The fixture intentionally leaves a third forecast unmatched. Both CSVs are excerpts, so their coverage is partial.

Read the two samples independently. Importing both together includes overlapping records and fails the duplicate check.
