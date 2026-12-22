import React, { useEffect, useMemo, useRef, useState } from "react";
import { parseApiError } from "../lib/apiError";
import {
  apiKeyRequest, isSameOriginApi, savedApiKey, saveApiKey, UNSENDABLE_KEY_MESSAGE,
} from "../lib/sessionApiKey";
import { withoutLayout } from "../lib/withoutLayout";
import EmptyState from "./EmptyState";

interface PlanStep {
  status: "passed" | "failed" | "skipped" | "blocked" | "unavailable" | "unsupported";
  reason: string | null;
  message: string;
  seconds: number | null;
}

interface PlanResult {
  tool: string;
  summary: { add: number; change: number; destroy: number } | null;
  output_tail: string;
  messages?: string[];
  // A server from before the step fields sends none of the three.
  initialization?: PlanStep | null;
  validation?: PlanStep | null;
  preview?: PlanStep | null;
}

interface PlanPanelProps {
  spec: Record<string, unknown>;
  apiBase: string;
}

const TARGETS = [
  { key: "terraform", label: "Terraform" },
  { key: "pulumi-python", label: "Pulumi (Python)" },
  { key: "pulumi-ts", label: "Pulumi (TS)" },
];

export default function PlanPanel({ spec, apiBase }: PlanPanelProps) {
  const [target, setTarget] = useState("terraform");
  const [result, setResult] = useState<PlanResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [retryStage, setRetryStage] = useState<boolean | null>(null);
  const [keyDraft, setKeyDraft] = useState("");
  const keyInput = useRef<HTMLInputElement>(null);
  const pending = useRef<AbortController | null>(null);
  const requestScope = useMemo(() => withoutLayout<Record<string, unknown>>({ ...spec, cost_estimate: undefined }), [spec]);

  useEffect(() => {
    setResult(null);
    setError(null);
    setLoading(false);
    setRetryStage(null);
    setKeyDraft("");
    return () => pending.current?.abort();
  }, [apiBase, requestScope, target]);

  useEffect(() => {
    if (retryStage !== null) keyInput.current?.focus();
  }, [retryStage]);

  async function run(runPlan: boolean, key = savedApiKey()) {
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    setLoading(true);
    setError(null);
    setResult(null);
    setRetryStage(null);
    try {
      const endpoint = `${apiBase}/plan`;
      const authentication = apiKeyRequest(endpoint, key);
      const headers = new Headers(authentication.headers);
      headers.set("Content-Type", "application/json");
      const res = await fetch(endpoint, {
        ...authentication,
        method: "POST",
        headers,
        body: JSON.stringify({ spec, target, run_plan: runPlan }),
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      if (res.status === 401) {
        setError("This server requires its API key.");
        if (isSameOriginApi(endpoint)) {
          setKeyDraft("");
          setRetryStage(runPlan);
        }
        return;
      }
      if (!res.ok) throw new Error(await parseApiError(res));
      const next: PlanResult = await res.json();
      if (!controller.signal.aborted) setResult(next);
    } catch (e) {
      if (!controller.signal.aborted) setError(e instanceof Error ? e.message : "Check failed");
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  function submitApiKey(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const key = keyDraft.trim();
    if (!key || retryStage === null) return;
    if (!saveApiKey(key)) {
      setError(UNSENDABLE_KEY_MESSAGE);
      return;
    }
    setKeyDraft("");
    void run(retryStage, key);
  }

  const stages = result ? [
    { label: "Initialization", step: result.initialization },
    { label: "Validation", step: result.validation },
    { label: "Preview", step: result.preview },
  ] : [];

  return (
    <div className="panel__body">
      <h2 className="panel__title">Infrastructure Preview</h2>
      <p className="panel__lede">
        Terraform validation checks the configuration and provider schemas. Initialization can
        download dependencies. Previews are read-only and can require provider credentials.
      </p>

      <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", marginBottom: "var(--space-4)" }}>
        {TARGETS.map((t) => (
          <button
            key={t.key}
            className="chip"
            aria-pressed={target === t.key}
            onClick={() => setTarget(t.key)}
          >
            {t.label}
          </button>
        ))}
      </div>

      <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
        {target === "terraform" && (
          <button className="btn" onClick={() => void run(false)} disabled={loading}>
            Validate configuration
          </button>
        )}
        <button className="btn btn--primary" onClick={() => void run(true)} disabled={loading}>
          Run preview
        </button>
      </div>
      {loading && <p role="status">Checking infrastructure…</p>}

      {error && (
        <div role="alert" className="callout callout--danger" style={{ marginTop: "var(--space-4)" }}>
          {error}
        </div>
      )}

      {retryStage !== null && (
        <form className="migration__auth" onSubmit={submitApiKey}>
          <label className="field-label" htmlFor="plan-api-key">Server API key</label>
          <input
            ref={keyInput}
            id="plan-api-key"
            className="field"
            type="password"
            autoComplete="off"
            value={keyDraft}
            onChange={(event) => setKeyDraft(event.target.value)}
            required
          />
          <button className="btn btn--primary" type="submit" disabled={!keyDraft.trim()}>
            {retryStage ? "Retry preview" : "Retry validation"}
          </button>
        </form>
      )}

      {result && (
        <div style={{ marginTop: "var(--space-6)", display: "flex", flexDirection: "column", gap: "var(--space-4)" }}>
          {stages.some(({ step }) => step) ? (
            <dl aria-live="polite" style={{ display: "grid", gap: "var(--space-2)" }}>
              {stages.map(({ label, step }) => step && (
                <div key={label}>
                  <dt><strong>{label}</strong> {step.status}</dt>
                  <dd style={{ marginLeft: 0, color: "var(--text-muted)" }}>{step.message}</dd>
                </div>
              ))}
            </dl>
          ) : (
            <div role="status">
              <p>This server did not report check steps.</p>
              {result.messages?.map((message, index) => <p key={index}>{message}</p>)}
            </div>
          )}

          {result.summary && (
            <div className="stat-grid">
              <div className="stat">
                <div className="stat__value" style={{ color: "var(--success)" }}>+{result.summary.add}</div>
                <div className="stat__label">Resources to add</div>
              </div>
              <div className="stat">
                <div className="stat__value" style={{ color: "var(--warn)" }}>~{result.summary.change}</div>
                <div className="stat__label">Resources to change</div>
              </div>
              <div className="stat">
                <div className="stat__value" style={{ color: "var(--danger)" }}>-{result.summary.destroy}</div>
                <div className="stat__label">Resources to destroy</div>
              </div>
            </div>
          )}

          {result.output_tail && (
            <div className="card">
              <div className="card__header">
                <span>{result.tool} output</span>
              </div>
              <pre className="code-block code-block--inverted" style={{ borderRadius: 0 }}>
                {result.output_tail}
              </pre>
            </div>
          )}
        </div>
      )}

      {!result && !loading && !error && (
        <EmptyState
          icon="refresh"
          title="No infrastructure check has run."
          hint="Choose a target and run a validation or preview."
        />
      )}
    </div>
  );
}
