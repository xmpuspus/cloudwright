import React, { useEffect, useMemo, useRef, useState } from "react";
import { parseApiError } from "../lib/apiError";
import { openSpec } from "../lib/openSpec";
import { pricingOptions } from "../lib/pricingOptions";
import { fetchWithApiKey } from "../lib/sessionApiKey";
import CorrectionPanel from "./CorrectionPanel";
import EmptyState from "./EmptyState";
import FileButton from "./FileButton";
import FindingCard from "./FindingCard";

interface CritiqueFinding {
  severity: string;
  source: string;
  code: string;
  rule_id?: string | null;
  message: string;
  recommendation: string;
  component: string | null;
}

interface CritiqueReport {
  score: number;
  grade: string;
  findings: CritiqueFinding[];
  blocking_count: number;
  summary: string;
  not_covered?: string[];
}

interface Price {
  monthly_total: number | null;
  priced_subtotal: number | null;
  unpriced_components: string[];
}

interface CalmDiagnostic {
  subject: string;
  expected: [string, string];
  actual: [string, string];
  connection_index: number | null;
}

type CalmPolicy = "off" | "advisory" | "required";

interface ChangeReview {
  changes: { path: string[]; subject: string; operation: string; before: unknown; after: unknown }[];
  findings: { id: string; disposition: string; before: CritiqueFinding | null; after: CritiqueFinding | null }[];
  cost: { base: Price | null; head: Price; delta_monthly: number | null; delta_basis?: string | null };
  checks: { name: string; status: string; reason: string }[];
  decision: string;
  calm?: { pattern: { diagnostics: CalmDiagnostic[] } } | null;
}

interface Row {
  id: string;
  finding: CritiqueFinding;
  state?: string;
}

interface Baseline {
  name: string;
  spec: Record<string, unknown>;
}

interface Result {
  /** Counts the clicks on Run review. */
  asked: number;
  designKey: string;
  baseline: Baseline | null;
  wellArchitected: boolean;
  calmPolicy: CalmPolicy;
  single?: CritiqueReport;
  change?: ChangeReview;
}

interface Selection {
  row: Row;
  /** The rows to try if this one is gone, nearest first. */
  others: string[];
  component: string | null;
  scrollTop: number;
  closed: boolean;
}

interface ReviewPanelProps {
  apiBase: string;
  /** The design as JSON, without its price and node positions. */
  designKey: string;
  focus: string | null;
  focusEdge: string | null;
  /** The tab is open. A hidden tab does not ask the server again. */
  active: boolean;
  onFocus: (component: string | null) => void;
  onFocusEdge: (edge: string) => void;
}

const STATES: Record<string, string> = {
  introduced: "new",
  worsened: "worse",
  existing: "same",
  resolved: "resolved",
  improved: "better",
  unknown: "not compared",
};

function rowsOf({ single, change }: Result): Row[] {
  if (change) {
    return change.findings.flatMap(({ id, disposition, before, after }) => {
      const finding = after ?? before;
      return finding ? [{ id, finding, state: STATES[disposition] ?? disposition }] : [];
    });
  }
  // The single review has no ids. These fields stay the same when another finding goes away.
  const seen = new Map<string, number>();
  return (single?.findings ?? []).map((finding) => {
    const subject = [finding.source, finding.rule_id ?? finding.code, finding.component].join(":");
    const count = (seen.get(subject) ?? 0) + 1;
    seen.set(subject, count);
    return { id: `${subject}:${count}`, finding };
  });
}

/** What the review could not check, in one sentence, or null if every listed framework has checks. */
function gapOf({ single, change }: Result): string | null {
  if (single?.not_covered?.length) {
    return `Not checked: ${single.not_covered.join(", ")}. Cloudwright has no checks for these names.`;
  }
  const compliance = change?.checks.find(({ name }) => name === "compliance");
  return compliance?.status === "unavailable" ? compliance.reason : null;
}

const money = (value: number) => `${value < 0 ? "-" : ""}$${Math.abs(value).toFixed(2)}`;

function priceText(price: Price | null) {
  if (typeof price?.monthly_total === "number") return money(price.monthly_total);
  if (typeof price?.priced_subtotal === "number") return `${money(price.priced_subtotal)} subtotal`;
  return "price unknown";
}

function ChangeSummary({ change, inspectEdge, edgeRef }: {
  change: ChangeReview;
  inspectEdge: (diagnostic: CalmDiagnostic) => void;
  edgeRef: (subject: string, button: HTMLButtonElement | null) => void;
}) {
  const { base, head, delta_monthly, delta_basis } = change.cost;
  const basis = delta_basis === "priced-subtotal" ? " in priced subtotals" : "";
  const preview = change.checks.find(({ name }) => name === "preview");
  return (
    <>
      <dl className="review-facts">
        <div><dt>Baseline price / month</dt><dd>{priceText(base)}</dd></div>
        <div><dt>Current price / month</dt><dd>{priceText(head)}</dd></div>
        <div><dt>Price change / month</dt><dd>{delta_monthly === null ? "unknown" : `${money(delta_monthly)}${basis}`}</dd></div>
        <div><dt>Policy result</dt><dd>{change.decision === "advisory" ? "advisory, no policy set" : change.decision}</dd></div>
        <div><dt>Preview</dt><dd>{!preview || preview.status === "skipped" ? "not run" : preview.status}</dd></div>
      </dl>
      {change.calm?.pattern.diagnostics.map((diagnostic) => (
        <div className="callout" key={diagnostic.subject}>
          <p><code>{diagnostic.subject}</code> expects {diagnostic.expected.join(" → ")}. Observed {diagnostic.actual.join(" → ")}.</p>
          {diagnostic.connection_index !== null && (
            <button
              className="btn btn--sm"
              ref={(button) => edgeRef(diagnostic.subject, button)}
              onClick={() => inspectEdge(diagnostic)}
              aria-label={`Inspect edge ${diagnostic.subject}`}
            >
              Inspect edge
            </button>
          )}
        </div>
      ))}
      {([["Baseline", base], ["Current", head]] as const).map(([label, price]) => (
        price && price.unpriced_components.length > 0 && (
          <p key={label}>{label}, price unknown: {price.unpriced_components.join(", ")}</p>
        )
      ))}
      <h3>Changed fields ({change.changes.length})</h3>
      <ul className="review-changes">
        {change.changes.map(({ path, subject, operation, before, after }) => (
          <li key={JSON.stringify([subject, path, operation])}>
            <code className="inline">{path.join(".") || subject}</code> {operation}
            {operation !== "added" && <>. Before: <code className="inline">{JSON.stringify(before)}</code></>}
            {operation !== "removed" && <>. After: <code className="inline">{JSON.stringify(after)}</code></>}
          </li>
        ))}
      </ul>
    </>
  );
}

export default function ReviewPanel({ apiBase, designKey, focus, focusEdge, active, onFocus, onFocusEdge }: ReviewPanelProps) {
  const [wellArchitected, setWellArchitected] = useState(false);
  const [calmPolicy, setCalmPolicy] = useState<CalmPolicy>("off");
  const [asked, setAsked] = useState(0);
  const [baseline, setBaseline] = useState<Baseline | null>(null);
  const [result, setResult] = useState<Result | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState("all");
  const [selected, setSelected] = useState<Selection | null>(null);
  const [notice, setNotice] = useState("");
  const panel = useRef<HTMLDivElement>(null);
  const runButton = useRef<HTMLButtonElement>(null);
  const backButton = useRef<HTMLButtonElement>(null);
  const rowButtons = useRef(new Map<string, HTMLButtonElement>());
  const inspectedEdge = useRef<{ subject: string; scrollTop: number } | null>(null);
  const edgeButtons = useRef(new Map<string, HTMLButtonElement>());
  const opening = useRef<File | null>(null);
  const design = useMemo(() => JSON.parse(designKey) as Record<string, unknown>, [designKey]);
  const compare = baseline !== null || calmPolicy !== "off";

  // A result for an older design, baseline or option never shows.
  const current = result && result.designKey === designKey && result.baseline === baseline &&
    result.wellArchitected === wellArchitected && result.calmPolicy === calmPolicy ? result : null;
  const rows = current ? rowsOf(current) : [];
  const gap = current && gapOf(current);
  const shown = rows.filter(({ finding, state }) => {
    if (filter === "blocking") return finding.severity === "critical" || finding.severity === "high";
    if (filter === "new" || filter === "resolved") return !baseline || state === filter;
    return true;
  });
  const isListed = (selection: Selection) => rows.some(({ id }) => id === selection.row.id);
  // A new review can show that the finding is gone.
  const reportLevel = selected && !selected.component && !selected.closed && (!current || isListed(selected))
    ? selected : null;

  useEffect(() => {
    if (!asked || !active || current?.asked === asked) return;
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    const timer = window.setTimeout(async () => {
      try {
        const response = await fetchWithApiKey(`${apiBase}/review${compare ? "/change" : ""}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(compare
            ? {
              base: baseline?.spec ?? null,
              head: design,
              well_architected: wellArchitected,
              calm: calmPolicy !== "off",
              requirements: calmPolicy === "required" ? ["calm-pattern"] : [],
              ...pricingOptions(design.metadata),
            }
            : { spec: design, well_architected: wellArchitected }),
          signal: controller.signal,
        });
        // A pricing failure still returns the changes and findings.
        const partial = compare && response.status === 503 ? await response.clone().json().catch(() => null) : null;
        if (!response.ok && !partial?.review) throw new Error(await parseApiError(response));
        const data = partial ?? await response.json();
        if (controller.signal.aborted) return;
        setResult({
          asked, designKey, baseline, wellArchitected, calmPolicy,
          ...(compare ? { change: data.review as ChangeReview } : { single: data as CritiqueReport }),
        });
      } catch (e) {
        if (!controller.signal.aborted) setError(e instanceof Error ? e.message : "Review failed");
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }, 180);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [active, apiBase, asked, baseline, calmPolicy, compare, design, designKey, wellArchitected]);

  useEffect(() => {
    if (!active || focusEdge || !inspectedEdge.current || (!current && !error)) return;
    const { subject, scrollTop } = inspectedEdge.current;
    const button = edgeButtons.current.get(subject);
    (button ?? runButton.current)?.focus({ preventScroll: true });
    const scroller = panel.current?.parentElement;
    if (button && scroller) scroller.scrollTop = scrollTop;
    inspectedEdge.current = null;
  }, [active, current, error, focusEdge]);

  // Back on the list: return to the row, or to the next one if a fix removed it.
  useEffect(() => {
    if (!selected || (!current && !error)) return;
    if (selected.component ? focus !== null : reportLevel !== null) return;
    if (!current) {
      // The review failed, so nothing is known about this finding. The error on the page says why.
      runButton.current?.focus();
      setSelected(null);
      return;
    }
    const same = rowButtons.current.get(selected.row.id);
    if (same) {
      same.focus({ preventScroll: true });
      const scroller = panel.current?.parentElement;
      if (scroller) scroller.scrollTop = selected.scrollTop;
    } else {
      const next = selected.others.map((id) => rowButtons.current.get(id)).find(Boolean);
      const target = next ?? rowButtons.current.values().next().value;
      (target ?? runButton.current)?.focus();
      const what = isListed(selected) ? "The filter hides that finding." : "That finding is gone.";
      setNotice(`${what}${target ? " Focus moved to the next finding." : ""}`);
    }
    setSelected(null);
  }, [current, error, focus, reportLevel, selected]);

  useEffect(() => {
    if (!reportLevel) return;
    backButton.current?.focus();
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setSelected({ ...reportLevel, closed: true });
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [reportLevel]);

  const clearSelection = () => {
    inspectedEdge.current = null;
    setSelected(null);
    setNotice("");
    onFocus(null);
  };

  const inspect = (row: Row, index: number) => {
    const design = JSON.parse(designKey) as { components: { id: string }[] };
    const { component } = row.finding;
    const onDiagram = row.state !== "resolved" && design.components.some(({ id }) => id === component)
      ? component : null;
    setNotice("");
    setSelected({
      row,
      others: [...shown.slice(index + 1), ...shown.slice(0, index).reverse()].map(({ id }) => id),
      component: onDiagram,
      scrollTop: panel.current?.parentElement?.scrollTop ?? 0,
      closed: false,
    });
    onFocus(onDiagram);
  };

  const inspectEdge = (diagnostic: CalmDiagnostic) => {
    const index = diagnostic.connection_index;
    if (index === null) return;
    const connections = design.connections as { source: string; target: string }[] | undefined;
    const edge = connections?.[index];
    if (!edge || edge.source !== diagnostic.actual[0] || edge.target !== diagnostic.actual[1]) {
      setNotice("The reported relationship is unavailable in this revision.");
      return;
    }
    setSelected(null);
    setNotice("");
    inspectedEdge.current = { subject: diagnostic.subject, scrollTop: panel.current?.parentElement?.scrollTop ?? 0 };
    onFocusEdge(`edge:${edge.source}:${edge.target}:${index}`);
  };

  const openBaseline = async (file: File) => {
    opening.current = file;
    setError(null);
    try {
      const spec = await openSpec<Record<string, unknown>>(apiBase, file);
      // A second file or a removal is newer than this answer.
      if (opening.current !== file) return;
      clearSelection();
      setBaseline({ name: file.name, spec });
    } catch (e) {
      if (opening.current === file) setError(e instanceof Error ? e.message : "Could not open the baseline.");
    }
  };

  return (
    <div className="panel__body" ref={panel}>
      <h2 className="panel__title">{compare ? "Change Review" : "Architecture Review"}</h2>
      <p className="panel__lede">
        The scorer, the linter and the validator merged into one severity-ranked report. Runs
        offline, with no LLM call. Open a baseline file to compare the design with it.
      </p>

      <div className="review-options">
        <FileButton label="Open baseline" inputLabel="Baseline file" onFile={openBaseline} />
        {baseline && (
          <button className="btn" onClick={() => {
            opening.current = null;
            clearSelection();
            setBaseline(null);
          }}>
            Remove baseline
          </button>
        )}
        <span>{baseline ? `Baseline: ${baseline.name}` : "No baseline"}</span>
      </div>

      <label className="checkbox" style={{ marginBottom: "var(--space-4)" }}>
        <input
          type="checkbox"
          checked={wellArchitected}
          onChange={(e) => {
            clearSelection();
            setWellArchitected(e.target.checked);
          }}
        />
        Include Well-Architected checks
      </label>
      <label className="review-options">
        CALM pattern
        <select
          value={calmPolicy}
          className="field"
          onChange={(event) => {
            clearSelection();
            setCalmPolicy(event.target.value as CalmPolicy);
          }}
        >
          <option value="off">Off</option>
          <option value="advisory">Advisory</option>
          <option value="required">Required</option>
        </select>
      </label>
      {active && <CorrectionPanel spec={design} baseline={baseline?.spec ?? null} apiBase={apiBase} revision={designKey} />}

      <div>
        <button
          ref={runButton}
          className="btn btn--primary"
          onClick={() => {
            clearSelection();
            setAsked((count) => count + 1);
          }}
          disabled={loading}
        >
          {loading && <span className="spinner" />}
          {loading ? "Reviewing..." : "Run review"}
        </button>
      </div>

      {error && (
        <div className="callout callout--danger" role="alert" style={{ marginTop: "var(--space-4)" }}>
          {error}
        </div>
      )}
      <p role="status">{notice}</p>

      {reportLevel && (
        <section className="callout" aria-label="Report-level finding">
          <button ref={backButton} className="btn btn--sm" onClick={() => setSelected({ ...reportLevel, closed: true })}>
            Back to finding
          </button>
          <h3>{reportLevel.row.finding.message}</h3>
          <p>{reportLevel.row.finding.recommendation}</p>
        </section>
      )}

      {gap && <p className="callout" role="status">{gap}</p>}

      {current?.change && (
        <ChangeSummary
          change={current.change}
          inspectEdge={inspectEdge}
          edgeRef={(subject, button) => {
            if (button) edgeButtons.current.set(subject, button);
            else edgeButtons.current.delete(subject);
          }}
        />
      )}
      {current?.single && (
        <div className="stat-grid" style={{ margin: "var(--space-6) 0 var(--space-5)" }}>
          <div className="stat">
            <div className="stat__value">
              {current.single.score.toFixed(0)}
              <span style={{ fontSize: "var(--text-md)", color: "var(--text-subtle)" }}>/100</span>
            </div>
            <div className="stat__label">Score, grade {current.single.grade}</div>
          </div>
          <div className="stat">
            <div
              className="stat__value"
              style={{ color: current.single.blocking_count === 0 ? "var(--success)" : "var(--danger)" }}
            >
              {current.single.blocking_count}
            </div>
            <div className="stat__label">Blocking findings</div>
          </div>
        </div>
      )}

      {current && (
        <section aria-label="Findings">
          <h3 style={{ fontSize: "var(--text-lg)", marginBottom: "var(--space-3)" }}>Findings ({rows.length})</h3>
          <label className="review-options">
            Show
            <select className="field" style={{ width: "auto" }} value={filter} onChange={(e) => setFilter(e.target.value)}>
              <option value="all">All findings</option>
              <option value="blocking">Blocking</option>
              {baseline && <option value="new">New</option>}
              {baseline && <option value="resolved">Resolved</option>}
            </select>
          </label>
          {rows.length === 0 && (
            <div className="callout callout--success">
              {gap ? "No findings in the checks that ran." : "No findings. This architecture passes every critic."}
            </div>
          )}
          {rows.length > 0 && shown.length === 0 && <p>No findings in this view.</p>}
          {shown.map((row, index) => (
            <FindingCard
              key={row.id}
              severity={row.finding.severity}
              title={row.finding.message}
              source={row.finding.source}
              detail={row.finding.recommendation}
              component={row.finding.component}
            >
              <div className="review-options" style={{ margin: "var(--space-2) 0 0" }}>
                {row.state && <span>State: {row.state}</span>}
                <button
                  ref={(node) => {
                    if (node) rowButtons.current.set(row.id, node);
                    else rowButtons.current.delete(row.id);
                  }}
                  className="btn btn--sm"
                  aria-label={`Inspect ${row.finding.message}`}
                  aria-pressed={selected?.row.id === row.id}
                  onClick={() => inspect(row, index)}
                >
                  Inspect {row.finding.component ?? "finding"}
                </button>
              </div>
            </FindingCard>
          ))}
        </section>
      )}

      {!current && !loading && !error && (
        <EmptyState
          icon="alert"
          title="No review has run yet."
          hint="The review reads the current spec and ranks what it finds, from critical down to low."
        />
      )}
    </div>
  );
}
