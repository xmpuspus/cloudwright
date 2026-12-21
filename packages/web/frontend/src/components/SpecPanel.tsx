import React, { useState, useCallback, useRef, useMemo, useEffect } from "react";
import { parseApiError } from "../lib/apiError";
import Icon from "./Icon";
import { fetchWithApiKey } from "../lib/sessionApiKey";

interface Component {
  id: string;
  service: string;
  provider: string;
  label: string;
  description: string;
  tier: number;
  config?: Record<string, unknown>;
}

interface Connection {
  source: string;
  target: string;
  label: string;
  protocol?: string;
  port?: number;
}

interface Boundary {
  id: string;
  kind: string;
  label?: string;
  component_ids: string[];
}

interface CostEstimate {
  monthly_total: number;
  currency: string;
  unpriced_components?: string[];
  omitted_transfer_connections?: number[];
}

interface ArchSpec {
  name: string;
  provider?: string;
  region?: string;
  components: Component[];
  connections: Connection[];
  boundaries?: Boundary[];
  cost_estimate?: CostEstimate;
}

type TabKey = "overview" | "yaml";

interface SpecPanelProps {
  spec: ArchSpec;
  apiBase: string;
}

const TIER_LABELS: Record<number, string> = {
  0: "Edge / CDN",
  1: "Load Balancing",
  2: "Compute",
  3: "Data",
  4: "Supporting",
};

function StatCard({ label, value, sub }: { label: string; value: string | number; sub?: string }) {
  return (
    <div className="stat">
      <div className="stat__value">{value}</div>
      <div className="stat__label">{label}</div>
      {sub && <div className="stat__sub">{sub}</div>}
    </div>
  );
}

export default function SpecPanel({ spec, apiBase }: SpecPanelProps) {
  const [tab, setTab] = useState<TabKey>("overview");
  const [copied, setCopied] = useState(false);
  const [yamlResult, setYamlResult] = useState<{
    spec: ArchSpec;
    apiBase: string;
    text: string | null;
    error: string | null;
  } | null>(null);
  const [yamlAttempt, setYamlAttempt] = useState(0);
  const preRef = useRef<HTMLPreElement>(null);

  const currentYaml = yamlResult?.spec === spec && yamlResult.apiBase === apiBase ? yamlResult : null;
  const source = currentYaml?.text;
  const fileName = `${spec.name?.replace(/\s+/g, "-").toLowerCase() || "architecture"}.yaml`;

  useEffect(() => {
    if (tab !== "yaml") return;
    const controller = new AbortController();
    setCopied(false);
    fetchWithApiKey(`${apiBase}/download`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ spec, format: "yaml" }),
      signal: controller.signal,
    })
      .then(async (res) => {
        const result = res.ok
          ? { text: (await res.text()) || null, error: null }
          : { text: null, error: await parseApiError(res) };
        if (!controller.signal.aborted) setYamlResult({ spec, apiBase, ...result });
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setYamlResult({
            spec, apiBase, text: null, error: "YAML download failed. Check that the server is still running.",
          });
        }
      });
    return () => controller.abort();
  }, [tab, spec, apiBase, yamlAttempt]);

  const providers = useMemo(
    () => Array.from(new Set(spec.components.map((c) => c.provider))),
    [spec.components],
  );
  const services = useMemo(
    () => Array.from(new Set(spec.components.map((c) => c.service))),
    [spec.components],
  );

  const tierGroups = useMemo(() => {
    const groups: Record<number, Component[]> = {};
    for (const c of spec.components) {
      const t = c.tier ?? 2;
      if (!groups[t]) groups[t] = [];
      groups[t].push(c);
    }
    return groups;
  }, [spec.components]);

  const handleCopy = useCallback(async () => {
    if (!source) return;
    try {
      await navigator.clipboard.writeText(source);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      const el = preRef.current;
      if (el) {
        const range = document.createRange();
        range.selectNodeContents(el);
        window.getSelection()?.removeAllRanges();
        window.getSelection()?.addRange(range);
      }
    }
  }, [source]);

  const handleDownload = useCallback(() => {
    if (!source) return;
    const blob = new Blob([source], { type: "text/yaml" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = fileName;
    a.click();
    URL.revokeObjectURL(url);
  }, [source, fileName]);

  return (
    <div className="panel__body panel__body--wide">
      <div style={{ display: "flex", alignItems: "baseline", gap: "var(--space-3)", flexWrap: "wrap", marginBottom: "var(--space-4)" }}>
        <h2 className="panel__title">{spec.name || "Architecture Spec"}</h2>
        {spec.provider && <span className="badge badge--neutral">{spec.provider}</span>}
        {spec.region && <code className="inline">{spec.region}</code>}
      </div>

      <div className="tabs" role="tablist" aria-label="Spec views" style={{ borderBottom: "1px solid var(--border)", marginBottom: "var(--space-5)", padding: 0 }}>
        {(["overview", "yaml"] as const).map((t) => (
          <button
            key={t}
            className="tab"
            role="tab"
            aria-selected={tab === t}
            tabIndex={tab === t ? 0 : -1}
            onClick={() => setTab(t)}
            style={{ minHeight: 38, textTransform: "none" }}
          >
            {t === "overview" ? "Overview" : "YAML Source"}
          </button>
        ))}
      </div>

      {tab === "overview" && (
        <div style={{ display: "flex", flexDirection: "column", gap: "var(--space-5)" }}>
          <div className="stat-grid">
            <StatCard label="Components" value={spec.components.length} />
            <StatCard label="Connections" value={spec.connections.length} />
            <StatCard label="Distinct services" value={services.length} sub={providers.join(", ")} />
            {spec.cost_estimate && (
              <StatCard
                label={spec.cost_estimate.unpriced_components?.length || spec.cost_estimate.omitted_transfer_connections?.length
                  ? "Monthly priced subtotal" : "Monthly cost"}
                value={`$${spec.cost_estimate.monthly_total.toLocaleString()}`}
                sub={spec.cost_estimate.currency}
              />
            )}
          </div>

          <div className="table-wrap">
            <table className="data">
              <thead>
                <tr>
                  <th scope="col">Component</th>
                  <th scope="col">Service</th>
                  <th scope="col">Provider</th>
                  <th scope="col">Tier</th>
                  <th scope="col">Description</th>
                </tr>
              </thead>
              <tbody>
                {Object.keys(tierGroups)
                  .map(Number)
                  .sort()
                  .flatMap((tier) =>
                    tierGroups[tier].map((comp) => (
                      <tr key={comp.id}>
                        <td>
                          <span style={{ fontWeight: 600 }}>{comp.label}</span>
                          <div style={{ fontSize: "var(--text-xs)", color: "var(--text-subtle)" }}>{comp.id}</div>
                        </td>
                        <td><code className="inline">{comp.service}</code></td>
                        <td style={{ color: "var(--text-muted)" }}>{comp.provider}</td>
                        <td><span className="badge badge--neutral">{TIER_LABELS[tier] || `Tier ${tier}`}</span></td>
                        <td style={{ color: "var(--text-muted)", maxWidth: 280 }}>{comp.description}</td>
                      </tr>
                    )),
                  )}
              </tbody>
            </table>
          </div>

          {spec.connections.length > 0 && (
            <div className="card">
              <div className="card__header">Connections ({spec.connections.length})</div>
              <table className="data">
                <thead>
                  <tr>
                    <th scope="col">Source</th>
                    <th scope="col">Target</th>
                    <th scope="col">Protocol</th>
                    <th scope="col">Label</th>
                  </tr>
                </thead>
                <tbody>
                  {spec.connections.map((conn, i) => {
                    const srcComp = spec.components.find((c) => c.id === conn.source);
                    const tgtComp = spec.components.find((c) => c.id === conn.target);
                    return (
                      <tr key={i}>
                        <td style={{ fontWeight: 550 }}>{srcComp?.label || conn.source}</td>
                        <td style={{ fontWeight: 550 }}>{tgtComp?.label || conn.target}</td>
                        <td>
                          {conn.protocol && (
                            <code className="inline">
                              {conn.protocol}
                              {conn.port ? `:${conn.port}` : ""}
                            </code>
                          )}
                        </td>
                        <td style={{ color: "var(--text-muted)" }}>{conn.label}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}

          {spec.boundaries && spec.boundaries.length > 0 && (
            <div className="card">
              <div className="card__header">Boundaries ({spec.boundaries.length})</div>
              <div className="card__body" style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)" }}>
                {spec.boundaries.map((b) => (
                  <div
                    key={b.id}
                    style={{
                      padding: "8px 14px",
                      border: "1px dashed var(--border-strong)",
                      borderRadius: "var(--radius)",
                      background: "var(--bg-subtle)",
                    }}
                  >
                    <div style={{ fontWeight: 600, fontSize: "var(--text-base)" }}>{b.label || b.id}</div>
                    <div style={{ fontSize: "var(--text-xs)", color: "var(--text-subtle)" }}>
                      {b.kind}, {b.component_ids.length} components
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      )}

      {tab === "yaml" && (
        <div className="card">
          <div className="card__header">
            <span style={{ display: "flex", alignItems: "center", gap: "var(--space-2)", minWidth: 0 }}>
              <code className="inline">{fileName}</code>
              <span style={{ fontSize: "var(--text-xs)", color: "var(--text-subtle)" }}>
                {source ? `${source.split("\n").length} lines` : currentYaml ? "YAML unavailable" : "Loading YAML…"}
              </span>
            </span>
            <span style={{ display: "flex", gap: "var(--space-2)" }}>
              {currentYaml && !source && <button className="btn btn--sm" onClick={() => {
                setYamlResult(null);
                setYamlAttempt((attempt) => attempt + 1);
              }}>Retry YAML</button>}
              <button className="btn btn--sm" onClick={handleCopy} disabled={!source}>
                <Icon name={copied ? "check" : "copy"} size={13} />
                {copied ? "Copied" : "Copy"}
              </button>
              <button className="btn btn--sm" onClick={handleDownload} disabled={!source}>
                <Icon name="download" size={13} />
                Download
              </button>
            </span>
          </div>
          {currentYaml?.error && <p className="callout callout--danger" role="alert">{currentYaml.error}</p>}
          <div style={{ maxHeight: "62vh", overflow: "auto" }}>
            <pre ref={preRef} className="code-block">
              {source}
            </pre>
          </div>
        </div>
      )}
    </div>
  );
}
