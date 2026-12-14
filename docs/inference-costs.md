# Compare inference costs

`cloudwright inference-cost workload.json` compares dated prices for a common workload. Add `--json` before the command for exact decimal values and the input assumptions used. The comparison reads local files and performs arithmetic offline.

## CLI example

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

## Inspect inference costs in the terminal

Open an architecture with `--inference-workload`, then press `3` for Cost. Inspect the Inference rows for the two quotes, price crossing, and GPU operating point.

```sh
cloudwright tui examples/change-review/base.yaml \
  --inference-workload examples/inference/h200-reference.json \
  --inference-mlperf packages/core/tests/fixtures/inference/h200-server.json \
  --inference-source 'MLPerf v6.1 H200 Llama 3.1-8B Server' --inference-max-in-flight 500
```

Use only `--inference-workload examples/inference/synthetic.json` for the synthetic comparison. The supplied inference workload is independent of the selected architecture's cloud estimate.

## Capacity inputs

Set `peak_multiplier` and `peak_in_flight` under `workload` when evaluating a burst. Supply the per-replica concurrency limit on the operating point or with `--max-in-flight` for the local MLPerf result. Billed hours determine the GPU charge. Busy fraction, retries, peak multiplier and replica count affect modeled capacity. Multi-replica capacity assumes linear scaling across identical replicas. The report keeps raw p99 and early-stopping p99 distinct. Hosted latency stays unknown when you supply only a GPU measurement. A price crossing is feasible only when the supplied data covers the requested limits and the quoted GPU capacity supports the load.

## Run the prepared scenarios

```sh
cloudwright --json inference-cost examples/inference/synthetic.json
cloudwright --json inference-cost examples/inference/h200-reference.json \
  --mlperf-result packages/core/tests/fixtures/inference/h200-server.json \
  --measurement-source 'MLPerf v6.1 H200 Llama 3.1-8B Server' --max-in-flight 500
```

The [synthetic comparison](../examples/inference/synthetic.json) uses a 700-hour period at $0.60 per GPU hour. The [H200 reference](../examples/inference/h200-reference.json) models 25 successes per second with the December 14, 2026 rate snapshots. It costs USD 1,009.152 hosted and USD 3,861.70 for the quoted GPU. The independent GPU measurement supports about 57.63 attempts per second at its observed operating point. The price crossing at about 95.67 successes per second exceeds modeled capacity. Hosted latency is unknown in this case.

The quote sources are [DeepInfra](https://deepinfra.com/meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo) and [Runpod](https://www.runpod.io/pricing). The [MLPerf v6.1 H200 Server result](https://github.com/mlcommons/inference_results_v6.1/blob/6623c6c8bac460c46a8768ac261bc0889c9c7f13/closed/Naeem%20Khoshnevis/results/H200/llama3.1-8b/Server/performance/result_summary.json) is included with the [upstream license](../packages/core/tests/fixtures/inference/mlcommons-LICENSE.txt).

The HTTP API accepts `POST /api/cost/inference` with a `comparison` object matching the workload file and an optional `measurement` object with `summary`, `source`, and `max_in_flight_per_replica`. Send this same object as the `request` argument to the `compare_inference_costs` MCP tool in the `cost` group.

In the canvas, open Cost and use Inference costs to select the workload file and, when applicable, the MLPerf result. Open Workload assumptions and GPU operating point to see the load and measured percentiles separately. The downloadable JSON keeps the exact arithmetic and input dates.
