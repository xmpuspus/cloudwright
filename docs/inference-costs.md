# Compare inference costs

`cloudwright inference-cost workload.json` compares dated prices for a common workload. Add `--json` before the command for exact decimal values and the input assumptions used. The comparison reads local files and performs arithmetic offline.

This example models 100,000 successful requests, including 20,000 retries, with half of input tokens served from a free cache. The GPU rate and capacity are synthetic. Save the following as `workload.json`.

```json
{
  "workload": {
    "successes": 100000,
    "period_hours": 700,
    "input_tokens_per_attempt": 1000,
    "output_tokens_per_attempt": 1000,
    "cached_input_fraction": "0.5",
    "attempts_per_success": "1.2",
    "latency_limits": {"p99_ms": 1000}
  },
  "hosted": {
    "source": "Synthetic hosted rates",
    "as_of": "2026-12-14",
    "currency": "USD",
    "input_per_million": "1",
    "output_per_million": "3",
    "cached_input_per_million": "0",
    "latency": {"p99_ms": 500}
  },
  "gpu": {
    "source": "Synthetic GPU rates",
    "as_of": "2026-12-14",
    "currency": "USD",
    "hourly_rate_per_replica": "0.6",
    "billed_hours": 700,
    "replicas": 1,
    "operating_point": {
      "source": "Synthetic capacity assumption",
      "attempts_per_replica_in_period": 300000,
      "latency": {"p99_ms": 500},
      "percentile_method": "assumed"
    }
  }
}
```

```sh
cloudwright --json inference-cost workload.json
```

Both options cost USD 420 for this period. The comparison gives a modeled crossing at 100,000 successes under the supplied capacity and latency assumptions. For a measured GPU operating point, omit `gpu.operating_point` and supply a local MLPerf Server result and its source.

```sh
cloudwright --json inference-cost workload.json \
  --mlperf-result h200-server.json \
  --measurement-source 'MLPerf v6.1 H200 Llama 3.1 8B Server'
```

Set `peak_multiplier` and `peak_in_flight` under `workload` when evaluating a burst. Supply the per-replica concurrency limit on the operating point or with `--max-in-flight` for the local MLPerf result. Billed hours determine the GPU charge. Busy fraction, retries, peak multiplier and replica count affect modeled capacity. Multi-replica capacity assumes linear scaling across identical replicas. The report keeps raw p99 and early-stopping p99 distinct. Hosted latency stays unknown when you supply only a GPU measurement. A price crossing is feasible only when the supplied data covers the requested limits and the quoted GPU capacity supports the load.
