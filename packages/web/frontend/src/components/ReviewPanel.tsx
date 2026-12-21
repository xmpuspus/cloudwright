import React, { useEffect, useRef, useState } from "react";
import { parseApiError } from "../lib/apiError";
import { fetchWithApiKey } from "../lib/sessionApiKey";
import { pricingOptions, type PricingOptions } from "../lib/pricingOptions";
import EmptyState from "./EmptyState";
import FindingCard from "./FindingCard";

interface Finding {
  severity: string;
  source: string;
  code: string;
  rule_id?: string;
  message: string;
  recommendation: string;
  component: string | null;
}

interface CritiqueReport {
  score: number;
  grade: string;
  findings: Finding[];
  blocking_count: number;
}

interface FindingChange {
  id: string;
  disposition: string;
  before: Finding | null;
  after: Finding | null;
  introduced_blocker: boolean;
}

interface Price {
  status: string;
  reason?: string | null;
  monthly_total: number | null;
  priced_subtotal?: number | null;
  breakdown: { component_id: string; monthly: number }[];
  unpriced_components: string[];
  omitted_transfer_connections: number[];
}

interface FieldChange {
  scope: string;
  subject: string;
  path: string[];
  operation: string;
  before: unknown;
  after: unknown;
}

interface ReviewCheck {
  name: string;
  status: string;
  reason: string;
}

interface CalmDiagnostic {
  subject: string;
  expected: [string, string];
  actual: [string, string];
  connection_index: number | null;
}

interface ChangeReview {
  changes: FieldChange[];
  findings: FindingChange[];
  cost: {
    base: Price | null;
    head: Price | null;
    delta_monthly: number | null;
    delta_basis?: "monthly-total" | "priced-subtotal" | null;
  };
  pricing_inputs: PricingOptions;
  decision: string;
  checks: ReviewCheck[];
  introduced_blockers: number | null;
  fingerprint: string;
  calm?: { pattern: { diagnostics: CalmDiagnostic[] } } | null;
}

interface FindingRow {
  id: string;
  finding: Finding;
  disposition?: string;
  introducedBlocker?: boolean;
}

export interface ReviewSelection {
  id: string;
  alternatives: string[];
  component: string | null;
  edgeId?: string;
  finding: Finding;
  scrollTop: number;
}

interface ReviewPanelProps {
  spec: Record<string, unknown>;
  pairedHead: Record<string, unknown>;
  baseline: Record<string, unknown> | null;
  apiBase: string;
  revision: number;
  disabled?: boolean;
  inspection: ReviewSelection | null;
  onInspect: (selection: ReviewSelection) => void;
  onCloseInspection: () => void;
  onClearInspection: () => void;
  returnToFinding: ReviewSelection | null;
  onRestoredFocus: () => void;
}

type ReviewResult = { kind: "single"; value: CritiqueReport } | { kind: "change"; value: ChangeReview };

function reportRows(report: ReviewResult | null): FindingRow[] {
  if (!report) return [];
  if (report.kind === "change") {
    return report.value.findings.flatMap((row) => {
      const finding = row.after ?? row.before;
      return finding ? [{
        id: row.id,
        finding,
        disposition: row.disposition,
        introducedBlocker: row.introduced_blocker,
      }] : [];
    });
  }
  const seen = new Map<string, number>();
  return report.value.findings.map((finding) => {
    const subject = [finding.source, finding.rule_id ?? finding.code, finding.component].join(":");
    const occurrence = (seen.get(subject) ?? 0) + 1;
    seen.set(subject, occurrence);
    return { id: subject + ":" + occurrence, finding };
  });
}

const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
function money(value?: number | null) {
  return typeof value === "number" ? usd.format(value) : "Unknown";
}

function fieldValue(value: unknown) {
  return value === undefined ? "Absent" : JSON.stringify(value, null, 2);
}

function ChangeSummary({ report, onInspectEdge, edgeRef }: {
  report: ChangeReview;
  onInspectEdge: (diagnostic: CalmDiagnostic) => void;
  edgeRef: (id: string, element: HTMLButtonElement | null) => void;
}) {
  const { base, head, delta_monthly, delta_basis } = report.cost;
  const controlsChecked = report.checks.some(({ name, status }) => name === "compliance" && status === "passed");
  const blockingControls = report.findings.filter(({ after }) => after?.source === "validator" &&
    (after.severity === "critical" || after.severity === "high")).length;
  const basePrices = new Map(base?.breakdown?.map((line) => [line.component_id, line.monthly]));
  const headPrices = new Map(head?.breakdown?.map((line) => [line.component_id, line.monthly]));
  const changedCosts = [...new Set([...basePrices.keys(), ...headPrices.keys()])].filter(
    (id) => basePrices.get(id) !== headPrices.get(id),
  ).sort();
  return (
    <>
      <dl className="review-totals">
        <div><dt>Base / month</dt><dd>{money(base?.monthly_total)}</dd></div>
        <div><dt>Current / month</dt><dd>{money(head?.monthly_total)}</dd></div>
        <div><dt>{delta_basis === "priced-subtotal" ? "Priced subtotal change / month" : "Change / month"}</dt><dd>{money(delta_monthly)}</dd></div>
        {report.decision === "advisory" ? <div><dt>Review mode</dt><dd>Advisory</dd></div>
          : <div><dt>Policy verdict</dt><dd>{report.decision}</dd></div>}
        <div><dt>Introduced blockers</dt><dd>{report.introduced_blockers ?? "Unknown"}</dd></div>
        <div><dt>Current blocking control findings</dt><dd>{controlsChecked ? blockingControls : "Unknown"}</dd></div>
      </dl>
      <dl className="review-checks">
        <div><dt>Pricing tier for both revisions</dt><dd>{report.pricing_inputs.pricing_tier.replaceAll("_", " ")}</dd></div>
        <div><dt>Workload profile for both revisions</dt><dd>{report.pricing_inputs.workload_profile ?? "No profile"}</dd></div>
        {([["Base", base], ["Current", head]] as const).map(([label, price]) => (
          price?.monthly_total === null && typeof price.priced_subtotal === "number" &&
          <div key={label}><dt>{label} priced subtotal / month</dt><dd>{money(price.priced_subtotal)}</dd></div>
        ))}
      </dl>
      <dl className="review-checks">
        {report.checks.map(({ name, status, reason }) => (
          <div key={name}>
            <dt>{name === "compliance" ? "Compliance validators" : name.replaceAll("_", " ")}</dt>
            <dd>{name === "compliance" && status === "passed" ? "Completed" : status}{reason && " · " + reason}</dd>
          </div>
        ))}
      </dl>
      {report.calm?.pattern.diagnostics.map((diagnostic) => (
        <div className="callout" key={diagnostic.subject}>
          <p><code>{diagnostic.subject}</code> expects {diagnostic.expected.join(" → ")}. Observed {diagnostic.actual.join(" → ")}.</p>
          {diagnostic.connection_index !== null && (
            <button
              className="btn btn--sm"
              ref={(element) => edgeRef("calm:" + diagnostic.subject, element)}
              onClick={() => onInspectEdge(diagnostic)}
              aria-label={`Inspect edge ${diagnostic.subject}`}
            >Inspect edge</button>
          )}
        </div>
      ))}
      {([["Base", base], ["Current", head]] as const).map(([label, price]) => price && (
        price.unpriced_components.length > 0 || price.omitted_transfer_connections.length > 0 || price.reason
      ) && (
        <p key={label} className="review-pricing-note">
          {label}: {price.reason ?? "Some costs are outside this estimate."}
          {price.unpriced_components.length > 0 && " Unpriced components: " + price.unpriced_components.join(", ") + "."}
          {price.omitted_transfer_connections.length > 0 &&
            " Transfer omitted for " + price.omitted_transfer_connections.length + " connections."}
        </p>
      ))}
      {changedCosts.length > 0 && (
        <details className="review-details" open>
          <summary>Cost by changed component</summary>
          <div className="table-wrap">
            <table className="data">
              <thead><tr><th>Component</th><th>Base / month</th><th>Current / month</th></tr></thead>
              <tbody>
                {changedCosts.map((id) => (
                  <tr key={id}><th scope="row">{id}</th><td>{money(basePrices.get(id))}</td><td>{money(headPrices.get(id))}</td></tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}
      <section className="review-changes" aria-label="Changed fields">
        <h3>Changed fields ({report.changes.length})</h3>
        {report.changes.length === 0 && <p>No field changes.</p>}
        {report.changes.map((change) => {
          const path = change.path.join(".");
          return (
            <details className="review-details" key={JSON.stringify([change.scope, change.subject, change.path, change.operation])}>
              <summary><code>{path || change.subject}</code> {change.operation}</summary>
              <dl className="review-before-after">
                <div><dt>Before</dt><dd><pre className="review-field-value">{fieldValue(change.operation === "added" ? undefined : change.before)}</pre></dd></div>
                <div><dt>After</dt><dd><pre className="review-field-value">{fieldValue(change.operation === "removed" ? undefined : change.after)}</pre></dd></div>
              </dl>
            </details>
          );
        })}
      </section>
    </>
  );
}

export default function ReviewPanel({
  spec, pairedHead, baseline, apiBase, revision, disabled, inspection, onInspect,
  onCloseInspection, onClearInspection, returnToFinding, onRestoredFocus,
}: ReviewPanelProps) {
  const [wellArchitected, setWellArchitected] = useState(false);
  const [framework, setFramework] = useState("soc2");
  const [calmPolicy, setCalmPolicy] = useState("off");
  const [requestCount, requestReview] = useState(0);
  const [filter, setFilter] = useState("all");
  const [result, setResult] = useState<{
    revision: number;
    baseline: ReviewPanelProps["baseline"];
    framework: string;
    wellArchitected: boolean;
    calmPolicy: string;
    report: ReviewResult;
  } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [announcement, setAnnouncement] = useState("");
  const rowButtons = useRef(new Map<string, HTMLButtonElement>());
  const runButton = useRef<HTMLButtonElement>(null);
  const globalBack = useRef<HTMLButtonElement>(null);
  const report = result?.revision === revision && result.baseline === baseline &&
    result.framework === framework && result.wellArchitected === wellArchitected &&
    result.calmPolicy === calmPolicy ? result.report : null;
  const rows = reportRows(report);
  const shownRows = rows.filter(({ finding, disposition, introducedBlocker }) => {
    if (filter === "introduced") return introducedBlocker;
    if (filter === "resolved") return disposition === "resolved";
    if (filter === "blocking") return finding.severity === "critical" || finding.severity === "high";
    if (filter === "resource") return Boolean(finding.component);
    return true;
  });
  const reportLevel = inspection && !inspection.component && !inspection.edgeId;
  const pair = baseline !== null || calmPolicy !== "off";
  const reviewTarget = pair ? pairedHead : spec;
  const latestReviewTarget = useRef(reviewTarget);
  latestReviewTarget.current = reviewTarget;

  useEffect(() => {
    if (!baseline) setFilter((value) => value === "introduced" || value === "resolved" ? "all" : value);
  }, [baseline]);

  useEffect(() => {
    if (!requestCount || disabled) return;
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    const timeout = window.setTimeout(async () => {
      const reviewTarget = latestReviewTarget.current;
      try {
        const response = await fetchWithApiKey(apiBase + "/review" + (pair ? "/change" : ""), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(pair
            ? {
              base: baseline, head: reviewTarget, compliance: [framework], well_architected: wellArchitected,
              calm: calmPolicy !== "off",
              requirements: calmPolicy === "required" ? ["calm-pattern"] : [],
              ...pricingOptions(reviewTarget.metadata),
            }
            : { spec: reviewTarget, well_architected: wellArchitected }),
          signal: controller.signal,
        });
        const partial = pair && response.status === 503
          ? await response.clone().json().catch(() => null)
          : null;
        if (!response.ok && !partial?.review?.cost) throw new Error(await parseApiError(response));
        const data = partial ?? await response.json();
        const report: ReviewResult = pair ? { kind: "change", value: data.review } : { kind: "single", value: data };
        if (!controller.signal.aborted) setResult({ revision, baseline, framework, wellArchitected, calmPolicy, report });
      } catch (error) {
        if (!controller.signal.aborted) {
          setResult(null);
          setError(error instanceof Error ? error.message : "Review failed");
        }
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }, 180);
    return () => {
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [apiBase, baseline, calmPolicy, disabled, framework, pair, requestCount, revision, wellArchitected]);

  useEffect(() => {
    if (!reportLevel) return;
    globalBack.current?.focus();
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) onCloseInspection();
    };
    window.addEventListener("keydown", escape);
    return () => window.removeEventListener("keydown", escape);
  }, [onCloseInspection, reportLevel]);

  useEffect(() => {
    if (!returnToFinding || loading || (!report && !error)) return;
    const same = rowButtons.current.get(returnToFinding.id);
    const next = returnToFinding.alternatives.map((id) => rowButtons.current.get(id)).find(Boolean);
    const first = rowButtons.current.values().next().value;
    if (!same) {
      setAnnouncement("The original finding is no longer in this view." + (next || first ? " Focus moved to another finding." : ""));
    }
    if (same) {
      same.focus({ preventScroll: true });
      const panel = same.closest("#panel-review");
      if (panel) panel.scrollTop = returnToFinding.scrollTop;
    } else {
      (next ?? first ?? runButton.current)?.focus();
    }
    onRestoredFocus();
  }, [error, loading, onRestoredFocus, report, returnToFinding]);

  const inspect = (row: FindingRow, index: number) => {
    const components = spec.components as { id: string }[] | undefined;
    const component = row.finding.component;
    const alternatives = [...shownRows.slice(index + 1), ...shownRows.slice(0, index).reverse()].map(({ id }) => id);
    setAnnouncement("");
    onInspect({
      id: row.id,
      alternatives,
      component: row.disposition !== "resolved" && component && components?.some(({ id }) => id === component)
        ? component : null,
      finding: row.finding,
      scrollTop: rowButtons.current.get(row.id)?.closest("#panel-review")?.scrollTop ?? 0,
    });
  };

  const inspectEdge = (diagnostic: CalmDiagnostic) => {
    const index = diagnostic.connection_index;
    if (index === null) return;
    const connections = spec.connections as { source: string; target: string }[] | undefined;
    const edge = connections?.[index];
    if (!edge || edge.source !== diagnostic.actual[0] || edge.target !== diagnostic.actual[1]) {
      setAnnouncement("The reported relationship is unavailable in this revision.");
      return;
    }
    const id = "calm:" + diagnostic.subject;
    setAnnouncement("");
    onInspect({
      id, component: null, edgeId: `edge:${edge.source}:${edge.target}:${index}`,
      alternatives: shownRows.map((row) => row.id),
      finding: {
        component: null, code: diagnostic.subject, severity: "high", source: "calm",
        message: "Approved CALM route changed",
        recommendation: "Recheck the edge against the approved pattern.",
      },
      scrollTop: rowButtons.current.get(id)?.closest("#panel-review")?.scrollTop ?? 0,
    });
  };

  return (
    <div className="panel__body">
      <h2 className="panel__title">{baseline ? "Change review" : "Architecture review"}</h2>
      {baseline ? (
        <label className="review-options">
          Compliance framework
          <select value={framework} className="field" onChange={(event) => {
            onClearInspection();
            setFramework(event.target.value);
          }}>
            <option value="soc2">SOC 2</option>
            <option value="hipaa">HIPAA</option>
            <option value="pci-dss">PCI DSS</option>
            <option value="fedramp">FedRAMP</option>
            <option value="gdpr">GDPR</option>
          </select>
        </label>
      ) : <p className="panel__lede">Review the current architecture. Open a baseline to compare revisions.</p>}
      <label className="checkbox review-options">
        <input type="checkbox" checked={wellArchitected} onChange={(event) => {
          onClearInspection();
          setWellArchitected(event.target.checked);
        }} />
        Include Well-Architected checks
      </label>
      <label className="review-options">
        CALM pattern
        <select value={calmPolicy} className="field" onChange={(event) => setCalmPolicy(event.target.value)}>
          <option value="off">Off</option>
          <option value="advisory">Advisory</option>
          <option value="required">Required</option>
        </select>
      </label>
      <button ref={runButton} className="btn btn--primary" onClick={() => {
        onClearInspection();
        requestReview((count) => count + 1);
      }} disabled={loading || disabled}>
        {loading ? "Reviewing..." : "Run review"}
      </button>

      {error && <p role="alert" className="callout callout--danger">{error}</p>}
      {report?.kind === "change" && [report.value.cost.base, report.value.cost.head].some((price) => price?.status === "failed") &&
        <p role="alert" className="callout callout--danger">Pricing failed for this comparison. Field changes and findings are available below.</p>}
      <p className="review-announcement" role="status">{announcement}</p>
      {reportLevel && (
        <section className="callout" aria-label="Report-level finding">
          <button ref={globalBack} className="btn btn--sm" onClick={onCloseInspection}>Back to finding</button>
          <h3>{inspection.finding.component ? "Finding from an earlier revision" : "Architecture-wide finding"}</h3>
          <p>{inspection.finding.message}</p>
          <p>{inspection.finding.recommendation}</p>
        </section>
      )}
      {report?.kind === "change" && (
        <ChangeSummary
          report={report.value}
          onInspectEdge={inspectEdge}
          edgeRef={(id, element) => {
            if (element) rowButtons.current.set(id, element);
            else rowButtons.current.delete(id);
          }}
        />
      )}
      {report?.kind === "single" && (
        <dl className="review-totals">
          <div><dt>Grade</dt><dd>{report.value.grade} ({report.value.score.toFixed(0)}/100)</dd></div>
          <div><dt>Blocking findings</dt><dd>{report.value.blocking_count}</dd></div>
        </dl>
      )}
      {report && (
        <section aria-label="Findings">
          <h3>Findings ({rows.length})</h3>
          <label className="review-options">
            Filter findings
            <select className="field" value={filter} onChange={(event) => setFilter(event.target.value)}>
              <option value="all">All findings</option>
              <option value="blocking">Blocking</option>
              <option value="resource">Resource findings</option>
              {baseline && <option value="introduced">Introduced blockers</option>}
              {baseline && <option value="resolved">Resolved</option>}
            </select>
          </label>
          {shownRows.length === 0 && <p>No findings in this view.</p>}
          {shownRows.map((row, index) => (
            <FindingCard
              key={row.id}
              severity={row.finding.severity}
              title={row.finding.message}
              source={row.finding.source}
              detail={row.finding.recommendation}
              component={row.finding.component}
            >
              {row.disposition && <p>Lifecycle: {row.disposition.replaceAll("_", " ")}</p>}
              <button
                ref={(node) => { if (node) rowButtons.current.set(row.id, node); else rowButtons.current.delete(row.id); }}
                className="btn btn--sm"
                onClick={() => inspect(row, index)}
                aria-label={"Inspect " + row.finding.message}
                aria-pressed={inspection?.id === row.id}
              >
                Inspect {row.finding.component ?? "finding"}
              </button>
            </FindingCard>
          ))}
        </section>
      )}
      {!report && !loading && !error && (
        <EmptyState icon="alert" title="No review has run yet." hint="Run a review to see findings for this architecture." />
      )}
    </div>
  );
}
