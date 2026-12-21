import React, { useEffect, useRef, useState } from "react";
import { parseApiError } from "../lib/apiError";
import { fetchWithApiKey } from "../lib/sessionApiKey";

interface ChargeSummary {
  actual_rows: number;
  forecast_components: number;
  billed: string;
  effective: string;
  forecast: string;
}

interface Report {
  currency: string;
  coverage: "partial" | "complete";
  period_start: string;
  period_end: string;
  matched: ChargeSummary;
  unmatched: ChargeSummary;
  total: ChargeSummary;
  variance: {
    actual_minus_forecast: string;
    usage: string | null;
    rate: string | null;
    discount: string | null;
    unmapped_spend: string;
    unmatched_forecast: string;
    unexplained: string;
  };
}

function amount(value: string | null): string {
  if (value === null) return "Unavailable";
  if (/^-?0E-\d+$/.test(value)) return "0";
  return value.includes(".") ? value.replace(/0+$/, "").replace(/\.$/, "") : value;
}

export function BillingReconciliation({ apiBase }: { apiBase: string }) {
  const pending = useRef<AbortController | null>(null);
  const [mapping, setMapping] = useState<File | null>(null);
  const [actuals, setActuals] = useState<File[]>([]);
  const [report, setReport] = useState<Report | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  useEffect(() => () => pending.current?.abort(), []);

  function clearResult() {
    pending.current?.abort();
    pending.current = null;
    setReport(null);
    setError("");
    setLoading(false);
  }

  async function reconcile(event: React.FormEvent) {
    event.preventDefault();
    if (!mapping || !actuals.length || loading) return;
    if ([mapping, ...actuals].reduce((size, file) => size + file.size, 0) >= 1_000_000) {
      setError("The selected files exceed the web request limit.");
      return;
    }
    const controller = new AbortController();
    pending.current = controller;
    setLoading(true);
    setError("");
    setReport(null);
    try {
      const [manifest, ...sources] = await Promise.all([mapping, ...actuals].map((file) => file.text()));
      const response = await fetchWithApiKey(`${apiBase}/cost/reconcile`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: controller.signal,
        body: `{"mapping":${manifest.trim()},"csv_sources":${JSON.stringify(sources)}}`,
      });
      if (!response.ok) throw new Error(await parseApiError(response));
      const result: Report = await response.json();
      if (!controller.signal.aborted) setReport(result);
    } catch (failure) {
      if (!controller.signal.aborted) {
        setError(failure instanceof Error ? failure.message : "Reconciliation failed.");
      }
    } finally {
      if (pending.current === controller) {
        pending.current = null;
        setLoading(false);
      }
    }
  }

  function downloadReport() {
    if (!report) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(report, null, 2)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "cloudwright-billing-reconciliation.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 0);
  }

  return (
    <section className="panel__body reconciliation" aria-labelledby="billing-reconciliation-heading">
      <h2 className="panel__title" id="billing-reconciliation-heading">Billing reconciliation</h2>
      <form className="reconciliation__form" onSubmit={(event) => void reconcile(event)}>
        <label className="field-label">
          Forecast and mapping JSON
          <input
            type="file"
            accept=".json,application/json"
            onChange={(event) => {
              clearResult();
              setMapping(event.currentTarget.files?.item(0) ?? null);
            }}
          />
        </label>
        <label className="field-label">
          AWS FOCUS CSV
          <input
            type="file"
            accept=".csv,text/csv"
            multiple
            onChange={(event) => {
              clearResult();
              setActuals(Array.from(event.currentTarget.files ?? []));
            }}
          />
        </label>
        <button className="btn btn--primary" type="submit" disabled={!mapping || !actuals.length || loading}>
          {loading ? "Reconciling…" : "Reconcile bills"}
        </button>
      </form>
      {error && <p role="alert" className="callout">{error}</p>}
      {report && (
        <div className="reconciliation__result">
          <p role="status">
            {report.coverage === "partial" ? "Partial coverage" : "Complete coverage"} · {report.currency} ·{" "}
            {report.period_start} to {report.period_end} (exclusive)
          </p>
          <div className="reconciliation__totals">
            {(["matched", "unmatched", "total"] as const).map((key) => (
              <section key={key} aria-label={key}>
                <h3>{key}</h3>
                <dl>
                  <dt>Actual rows</dt><dd>{report[key].actual_rows}</dd>
                  <dt>Billed actual</dt><dd>{amount(report[key].billed)}</dd>
                  <dt>Effective actual</dt><dd>{amount(report[key].effective)}</dd>
                  <dt>Forecast</dt><dd>{amount(report[key].forecast)}</dd>
                </dl>
              </section>
            ))}
          </div>
          <h3>Variance</h3>
          <dl>
            <dt>Billed actual minus forecast</dt><dd>{amount(report.variance.actual_minus_forecast)}</dd>
            <dt>Usage</dt><dd>{amount(report.variance.usage)}</dd>
            <dt>Rate</dt><dd>{amount(report.variance.rate)}</dd>
            <dt>Discount</dt><dd>{amount(report.variance.discount)}</dd>
            <dt>Unmapped billed spend</dt><dd>{amount(report.variance.unmapped_spend)}</dd>
            <dt>Unmatched forecast</dt><dd>{amount(report.variance.unmatched_forecast)}</dd>
            <dt>Unexplained matched balance</dt><dd>{amount(report.variance.unexplained)}</dd>
          </dl>
          <button className="btn" type="button" onClick={downloadReport}>Download reconciliation</button>
        </div>
      )}
    </section>
  );
}
