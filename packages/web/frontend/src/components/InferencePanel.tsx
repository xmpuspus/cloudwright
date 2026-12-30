import React, { useEffect, useRef, useState } from "react";
import { parseApiError } from "../lib/apiError";
import { fetchWithApiKey } from "../lib/sessionApiKey";
import "./InferencePanel.css";

type Feasibility = {
  status: "within_limits" | "over_limit" | "unknown";
  exceeded: string[];
  unmeasured: string[];
};

type Latency = { p99_ms: string | null; ttft_p99_ms: string | null; tpot_p99_ms: string | null };

interface Report {
  inputs: {
    workload: {
      successes: number;
      period_hours: string;
      input_tokens_per_attempt: number;
      output_tokens_per_attempt: number;
      cached_input_fraction: string;
      attempts_per_success: string;
      peak_multiplier: string;
      peak_in_flight: number | null;
      latency_limits: Latency;
    };
    hosted: {
      source: string;
      as_of: string;
      currency: string;
      input_per_million: string;
      output_per_million: string;
      cached_input_per_million: string | null;
    };
    gpu: {
      source: string;
      as_of: string;
      hourly_rate_per_replica: string;
      billed_hours: string;
      replicas: number;
      busy_fraction: string;
      operating_point: {
        source: string;
        completed_requests: number | null;
        qps_per_replica: string | null;
        attempts_per_replica_in_period: string | null;
        max_in_flight_per_replica: number | null;
        percentile_method: string;
        latency: Latency;
        raw_latency: Latency | null;
      } | null;
    };
  };
  hosted_total: string | null;
  gpu_total: string;
  hosted_cost_per_1000_successes: string | null;
  gpu_cost_per_1000_successes: string | null;
  hosted_feasibility: Feasibility;
  gpu_feasibility: Feasibility;
  gpu_capacity_successes: string | null;
  theoretical_crossing_successes: string | null;
  theoretical_crossing_successes_per_second: string | null;
  feasible_crossing_successes: string | null;
  crossing_feasibility: Feasibility;
}

const constraints: Record<string, string> = {
  successes: "Workload above GPU capacity",
  gpu_successes: "Crossing above GPU capacity",
  p99_ms: "Request p99 latency",
  ttft_p99_ms: "Time to first token p99",
  tpot_p99_ms: "Time per output token p99",
  peak_in_flight: "Concurrent attempts",
  positive_hosted_unit_price: "Positive hosted unit price",
};

function decimal(value: string | null, places = 4) {
  if (value === null) return "Unavailable";
  const numeric = Number(value);
  return Number.isFinite(numeric) ? numeric.toLocaleString("en-US", { maximumFractionDigits: places }) : value;
}

function price(value: string | null, currency: string) {
  return value === null ? "Unavailable" : `${decimal(value)} ${currency}`;
}

function feasibility(value: Feasibility) {
  const label = { within_limits: "Within limits", over_limit: "Over limit", unknown: "Unknown" }[value.status];
  const details = [
    ...value.exceeded.map((name) => constraints[name] ?? name),
    ...value.unmeasured.map((name) => `${constraints[name] ?? name} unmeasured`),
  ];
  return details.length ? `${label} · ${details.join(", ")}` : label;
}

function latencyRows(value: Latency | null) {
  if (!value) return "Unavailable";
  const entries = Object.entries(value).filter(([, ms]) => ms !== null);
  return entries.length ? entries.map(([key, ms]) => `${constraints[key]} ${decimal(ms, 2)} ms`).join(" · ") : "Unavailable";
}

export function InferencePanel({ apiBase }: { apiBase: string }) {
  const pending = useRef<AbortController | null>(null);
  const [quote, setQuote] = useState<File | null>(null);
  const [measurement, setMeasurement] = useState<File | null>(null);
  const [source, setSource] = useState("");
  const [concurrency, setConcurrency] = useState("");
  const [report, setReport] = useState<Report | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  useEffect(() => () => pending.current?.abort(), []);

  function invalidate() {
    pending.current?.abort();
    pending.current = null;
    setReport(null);
    setError("");
    setLoading(false);
  }

  async function compare(event: React.FormEvent) {
    event.preventDefault();
    if (!quote || loading) return;
    if (quote.size + (measurement?.size ?? 0) >= 1_000_000) {
      setError("The selected files exceed the web request limit.");
      return;
    }
    const controller = new AbortController();
    pending.current = controller;
    setLoading(true);
    setReport(null);
    setError("");
    try {
      const [comparison, observation] = await Promise.all([quote.text(), measurement?.text()]);
      const measurementBody = observation === undefined ? "" : `,"measurement":{` +
        `"source":${JSON.stringify(source.trim())},"summary":${observation.trim()},` +
        `"max_in_flight_per_replica":${JSON.stringify(concurrency ? Number(concurrency) : null)}}`;
      const response = await fetchWithApiKey(`${apiBase}/cost/inference`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: `{"comparison":${comparison.trim()}${measurementBody}}`,
        signal: controller.signal,
      });
      if (response.status === 422) {
        const failure = await response.json();
        const details = failure.detail;
        const first = Array.isArray(details) ? details[0] : null;
        throw new Error(first ? `${first.loc.slice(1).join(".")}: ${first.msg}` : details || "Invalid inference input.");
      }
      if (!response.ok) throw new Error(await parseApiError(response));
      const payload: { inference: Report } = await response.json();
      if (!controller.signal.aborted) setReport(payload.inference);
    } catch (cause) {
      if (!controller.signal.aborted) {
        setError(cause instanceof Error ? cause.message : "Inference comparison failed.");
      }
    } finally {
      if (pending.current === controller) {
        pending.current = null;
        setLoading(false);
      }
    }
  }

  function download() {
    if (!report) return;
    const file = new Blob([JSON.stringify(report, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(file);
    const link = document.createElement("a");
    link.href = url;
    link.download = "cloudwright-inference-comparison.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 0);
  }

  const assumptions = report?.inputs;
  const point = assumptions?.gpu.operating_point;
  return (
    <section className="panel__body inference" aria-labelledby="inference-cost-heading">
      <h2 className="panel__title" id="inference-cost-heading">Inference costs</h2>
      <form className="inference__form" onSubmit={(event) => void compare(event)}>
        <label className="field-label">
          Workload and rates JSON
          <input type="file" accept=".json,application/json" onChange={(event) => {
            invalidate();
            setQuote(event.currentTarget.files?.item(0) ?? null);
          }} />
        </label>
        <label className="field-label">
          MLPerf result JSON (optional)
          <input type="file" accept=".json,application/json" onChange={(event) => {
            invalidate();
            setMeasurement(event.currentTarget.files?.item(0) ?? null);
          }} />
        </label>
        {measurement && (
          <>
            <label className="field-label">
              Measurement source
              <input className="field" required maxLength={500} value={source} onChange={(event) => {
                invalidate();
                setSource(event.currentTarget.value);
              }} />
            </label>
            <label className="field-label">
              Maximum in-flight requests per GPU (optional)
              <input className="field" type="number" min={1} step={1} value={concurrency} onChange={(event) => {
                invalidate();
                setConcurrency(event.currentTarget.value);
              }} />
            </label>
          </>
        )}
        <button className="btn btn--primary" type="submit" disabled={!quote || loading || (!!measurement && !source.trim())}>
          {loading ? "Comparing…" : "Compare inference costs"}
        </button>
      </form>
      {error && <p role="alert" className="callout">{error}</p>}
      {report && assumptions && (
        <div className="inference__report">
          <p role="status">{assumptions.workload.successes.toLocaleString("en-US")} successful requests across {decimal(assumptions.workload.period_hours)} hours</p>
          <div className="inference__cards">
            <section aria-label="Hosted comparison">
              <h3>Hosted</h3>
              <p>{assumptions.hosted.source} · {assumptions.hosted.as_of}</p>
              <dl>
                <dt>Period total</dt><dd>{price(report.hosted_total, assumptions.hosted.currency)}</dd>
                <dt>Per 1,000 successes</dt><dd>{price(report.hosted_cost_per_1000_successes, assumptions.hosted.currency)}</dd>
                <dt>Per million input tokens</dt><dd>{price(assumptions.hosted.input_per_million, assumptions.hosted.currency)}</dd>
                <dt>Per million cached input tokens</dt><dd>{price(assumptions.hosted.cached_input_per_million, assumptions.hosted.currency)}</dd>
                <dt>Per million output tokens</dt><dd>{price(assumptions.hosted.output_per_million, assumptions.hosted.currency)}</dd>
              </dl>
              <p>{feasibility(report.hosted_feasibility)}</p>
            </section>
            <section aria-label="GPU comparison">
              <h3>GPU</h3>
              <p>{assumptions.gpu.source} · {assumptions.gpu.as_of}</p>
              <dl>
                <dt>Period total</dt><dd>{price(report.gpu_total, assumptions.hosted.currency)}</dd>
                <dt>Per 1,000 successes</dt><dd>{price(report.gpu_cost_per_1000_successes, assumptions.hosted.currency)}</dd>
                <dt>Hourly rate per GPU</dt><dd>{price(assumptions.gpu.hourly_rate_per_replica, assumptions.hosted.currency)}</dd>
                <dt>Billing</dt><dd>{assumptions.gpu.replicas} × {decimal(assumptions.gpu.billed_hours)} hours</dd>
                <dt>Busy fraction</dt><dd>{decimal(assumptions.gpu.busy_fraction)}</dd>
                <dt>Capacity in successful requests</dt><dd>{decimal(report.gpu_capacity_successes, 0)}</dd>
              </dl>
              <p>{feasibility(report.gpu_feasibility)}</p>
            </section>
          </div>
          <section aria-label="Price crossing">
            <h3>Price crossing</h3>
            <dl>
              <dt>Theoretical</dt>
              <dd>{report.theoretical_crossing_successes_per_second === null ? "Unavailable" :
                `${decimal(report.theoretical_crossing_successes_per_second, 2)} successes/s`}</dd>
              <dt>Feasible</dt>
              <dd>{report.feasible_crossing_successes === null ? "Unavailable" :
                `${decimal(report.feasible_crossing_successes, 0)} successes in the period`}</dd>
            </dl>
            <p>{feasibility(report.crossing_feasibility)}</p>
          </section>
          <details>
            <summary>Workload assumptions and GPU operating point</summary>
            <dl>
              <dt>Input and output tokens per attempt</dt>
              <dd>{assumptions.workload.input_tokens_per_attempt} / {assumptions.workload.output_tokens_per_attempt}</dd>
              <dt>Cached input fraction</dt><dd>{decimal(assumptions.workload.cached_input_fraction)}</dd>
              <dt>Attempts per success</dt><dd>{decimal(assumptions.workload.attempts_per_success)}</dd>
              <dt>Peak multiplier</dt><dd>{decimal(assumptions.workload.peak_multiplier)}</dd>
              <dt>Peak in-flight requests</dt><dd>{assumptions.workload.peak_in_flight ?? "Unspecified"}</dd>
              <dt>Latency limits</dt><dd>{latencyRows(assumptions.workload.latency_limits)}</dd>
            </dl>
            <h3>GPU operating point</h3>
            {point ? (
              <>
                <p>{point.source} · {point.percentile_method.replaceAll("_", " ")}</p>
                <dl>
                  <dt>Completed requests</dt><dd>{point.completed_requests?.toLocaleString("en-US") ?? "Unavailable"}</dd>
                  <dt>Measured attempts per second per GPU</dt><dd>{decimal(point.qps_per_replica, 2)}</dd>
                  <dt>Assumed attempts per period per GPU</dt><dd>{decimal(point.attempts_per_replica_in_period, 0)}</dd>
                  <dt>Maximum in-flight per GPU</dt><dd>{point.max_in_flight_per_replica ?? "Unspecified"}</dd>
                  <dt>Operating-point latency</dt><dd>{latencyRows(point.latency)}</dd>
                  {point.raw_latency && <><dt>Raw latency</dt><dd>{latencyRows(point.raw_latency)}</dd></>}
                </dl>
              </>
            ) : <p>GPU operating point unavailable.</p>}
          </details>
          <button className="btn" type="button" onClick={download}>Download inference comparison</button>
        </div>
      )}
    </section>
  );
}
