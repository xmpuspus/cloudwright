import React, { useEffect, useRef, useState } from "react";
import { parseApiError } from "../lib/apiError";
import { fetchWithApiKey } from "../lib/sessionApiKey";
import { pricingOptions, type PricingOptions } from "../lib/pricingOptions";

interface CorrectionChoice {
  id: string;
  spec: Record<string, unknown>;
  status: "eligible" | "rejected";
  monthly_total: number | null;
  delta_monthly: number | null;
  edit_count: number;
  rejected_because: { code: string; reason: string; component?: string | null }[];
}

interface CorrectionReport {
  preferred_id: string | null;
  candidates: CorrectionChoice[];
  current: CorrectionChoice;
  inputs: PricingOptions;
}

interface CorrectionPanelProps {
  spec: Record<string, unknown>;
  baseline: Record<string, unknown> | null;
  apiBase: string;
  revision: number;
}

const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });

function demandFloors(input: string) {
  return input.split(",").map((entry) => entry.trim()).filter(Boolean).map((entry) => {
    const match = /^([A-Za-z_][A-Za-z0-9_-]*)(?:\.(count|node_count|num_nodes))?\s*=\s*(\d+)$/.exec(entry);
    if (!match || !Number.isSafeInteger(Number(match[3]))) {
      throw new Error("Enter demand as component=count, such as web=2.");
    }
    return { component_id: match[1], field: match[2] || "count", minimum: Number(match[3]) };
  });
}

function downloadCorrection(choice: CorrectionChoice) {
  const blob = new Blob([JSON.stringify(choice.spec, null, 2) + "\n"], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = "cost-correction.json";
  link.click();
  URL.revokeObjectURL(url);
}

export default function CorrectionPanel({ spec, baseline, apiBase, revision }: CorrectionPanelProps) {
  const [budget, setBudget] = useState("");
  const [minimums, setMinimums] = useState("");
  const [assumeZero, setAssumeZero] = useState(false);
  const [evidence, setEvidence] = useState<{ revision: number; baseline: CorrectionPanelProps["baseline"]; report: CorrectionReport } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const active = useRef<AbortController | null>(null);
  const report = evidence?.revision === revision && evidence.baseline === baseline ? evidence.report : null;

  const clearEvidence = () => {
    active.current?.abort();
    setEvidence(null);
    setError(null);
    setLoading(false);
  };

  useEffect(() => {
    clearEvidence();
    return () => active.current?.abort();
  }, [revision, baseline]);

  async function check(event: React.FormEvent) {
    event.preventDefault();
    clearEvidence();
    const controller = new AbortController();
    active.current = controller;
    setLoading(true);
    try {
      const response = await fetchWithApiKey(apiBase + "/review/change", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          base: baseline,
          head: spec,
          ...pricingOptions(spec.metadata),
          correction_options: {
            budget_monthly: Number(budget),
            demand_floors: demandFloors(minimums),
            assume_zero_transfer: assumeZero,
          },
        }),
        signal: controller.signal,
      });
      if (!response.ok) throw new Error(await parseApiError(response));
      const payload = await response.json();
      if (!controller.signal.aborted) setEvidence({ revision, baseline, report: payload.corrections });
    } catch (failure) {
      if (!controller.signal.aborted) {
        setError(failure instanceof Error ? failure.message : "Unable to compare corrections.");
      }
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  return (
    <details className="review-details review-corrections">
      <summary>Costed corrections</summary>
      <form onSubmit={check}>
        <label className="review-options">
          Monthly budget (USD)
          <input className="field" type="number" min="0" step="0.01" required value={budget}
            onChange={(event) => { setBudget(event.target.value); clearEvidence(); }} />
        </label>
        <label className="review-options">
          Demand floors
          <input className="field" placeholder="web=2" value={minimums}
            onChange={(event) => { setMinimums(event.target.value); clearEvidence(); }} />
        </label>
        <label className="checkbox review-options">
          <input type="checkbox" checked={assumeZero}
            onChange={(event) => { setAssumeZero(event.target.checked); clearEvidence(); }} />
          Treat unmeasured transfer as zero
        </label>
        <button type="submit" className="btn btn--sm" disabled={loading}>
          {loading ? "Comparing corrections..." : "Compare corrections"}
        </button>
      </form>
      {error && <p role="alert" className="callout callout--danger">{error}</p>}
      {report && (
        <section aria-label="Correction results">
          <p>Current estimate {report.current.monthly_total === null ? "unknown" : usd.format(report.current.monthly_total) + "/month"}.</p>
          <p>{report.inputs.pricing_tier.replaceAll("_", " ")} pricing · {report.inputs.workload_profile ?? "No workload profile"}</p>
          {!report.preferred_id && <p>No eligible corrections.</p>}
          {report.candidates.map((row) => (
            <article className="callout" key={row.id}>
              <p>
                <strong>{row.id === report.preferred_id ? "Preferred correction" : row.status === "eligible" ? "Eligible correction" : "Rejected correction"}</strong>
                {" "}<code>{row.id}</code>
              </p>
              <p>
                {row.monthly_total === null ? "Monthly estimate unknown." : usd.format(row.monthly_total) + " per month."}
                {row.delta_monthly !== null && " Monthly change " + usd.format(row.delta_monthly) + "."}
                {" "}{row.edit_count} {row.edit_count === 1 ? "edit" : "edits"}.
              </p>
              {row.rejected_because.length > 0 && (
                <ul>{row.rejected_because.map((item, index) => (
                  <li key={`${item.code}:${item.component || ""}:${index}`}>{item.reason}</li>
                ))}</ul>
              )}
              {row.status === "eligible" && (
                <button type="button" className="btn btn--sm" onClick={() => downloadCorrection(row)}>Download correction</button>
              )}
            </article>
          ))}
        </section>
      )}
    </details>
  );
}
