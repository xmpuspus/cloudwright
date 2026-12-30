import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { parseApiError } from "../lib/apiError";
import {
  apiKeyRequest, isSameOriginApi, savedApiKey, saveApiKey, UNSENDABLE_KEY_MESSAGE,
} from "../lib/sessionApiKey";
import Icon from "./Icon";
import "./MigrationPanel.css";

type Scalar = boolean | number | string | null;

interface MigrationAction {
  source_asset_id: string;
  source_name: string;
  disposition: string;
  target_asset_ids: string[];
  owner: string;
}

interface MigrationWave {
  id: string;
  order: number;
  name: string;
  actions: MigrationAction[];
  prerequisites: string[];
  rollback_procedures: string[];
  gate_ids: string[];
}

interface Economics {
  current_monthly_cost: number;
  target_monthly_cost: number;
  monthly_delta: number;
  net_migration_cost: number;
  payback_months: number | null;
  currency: string;
}

interface CriterionResult {
  criterion_id: string;
  name: string;
  category: string;
  passed: boolean;
  blocking: boolean;
  expected: Scalar;
  actual: Scalar;
  source: string;
  detail: string;
}

type DemoScenario = "complete" | "missing-evidence";

interface AcceptanceCriterion {
  id: string;
  name: string;
  blocking: boolean;
  comparator: "eq" | "gte" | "lte" | "zero" | "true";
  target_value: Scalar;
  unit: string;
  required_evidence: string;
  wave: number | null;
}

const criterionOperators = { eq: "=", gte: "≥", lte: "≤", zero: "=", true: "=" };

interface MigrationResult {
  project: {
    name: string;
    industry: string;
    estate: { assets: unknown[] };
    target: { assets: unknown[] };
  };
  evidence?: Record<string, unknown>;
  assessment: {
    assessment_id: string;
    domain_pack: string | null;
    transition: {
      complete: boolean;
      waves: MigrationWave[];
      warnings: string[];
      economics: Economics;
    };
    assurance: { criteria: AcceptanceCriterion[] };
  };
  evidence_pack?: {
    closed: boolean;
    passed: number;
    failed: number;
    missing: number;
    blocking_failures: number;
    results: CriterionResult[];
  };
}

interface MigrationPanelProps {
  apiBase: string;
}

interface InventoryResult {
  project: Record<string, unknown> | null;
  intake: {
    snapshot_digest: string;
    observed_at: string;
    coverage: string;
    unobserved: string[];
    unresolved_services: string[];
    unmapped_assets: string[];
    dependencies: {
      id: string;
      source: string;
      target: string;
      origin: string;
      decision: string | null;
      source_observed: boolean;
      target_observed: boolean;
    }[];
  };
}

const MAX_DOCUMENT_BYTES = 500_000;
const documentNames = { project: "Project", evidence: "Evidence", inventory: "Inventory", review: "Inventory review" };
type DocumentKind = keyof typeof documentNames;
type Run = "demo" | "plan" | "verify" | "inventory";
type DocumentFormat = "yaml" | "json";
type Draft = { content: string; format: DocumentFormat; name?: string };
type FieldError = { loc: (string | number)[]; msg: string };
const EMPTY_DRAFT: Draft = { content: "", format: "yaml" };

function money(value: number, currency: string) {
  try {
    return new Intl.NumberFormat("en-US", { style: "currency", currency, maximumFractionDigits: 0 }).format(value);
  } catch {
    return `${value.toLocaleString("en-US")} ${currency}`;
  }
}

function displayValue(value: Scalar) {
  if (value === null) return "No observation";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  return String(value);
}

function downloadJson(name: string, document: object) {
  const blob = new Blob([JSON.stringify(document, null, 2) + "\n"], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const link = window.document.createElement("a");
  link.download = name;
  link.href = url;
  link.click();
  URL.revokeObjectURL(url);
}

function DocumentEditor({
  kind, draft, errors, onChange, onOpen,
}: {
  kind: DocumentKind;
  draft: Draft;
  errors: FieldError[];
  onChange: (draft: Draft) => void;
  onOpen: (file: File) => void;
}) {
  const name = documentNames[kind];
  const messages = errors.filter((error) => error.loc[0] === kind);
  return (
    <section className="migration-editor">
      <div className="migration-editor__inputs">
        <label>
          {name} file
          <input
            className="field"
            type="file"
            accept=".yaml,.yml,.json"
            aria-label={`${name} file`}
            onChange={(event) => {
              const file = event.currentTarget.files?.[0];
              event.currentTarget.value = "";
              if (file) onOpen(file);
            }}
          />
        </label>
        <label>
          {name} format
          <select
            className="field"
            aria-label={`${name} format`}
            value={draft.format}
            onChange={(event) => onChange({ ...draft, format: event.target.value as DocumentFormat })}
          >
            <option value="yaml">YAML</option>
            <option value="json">JSON</option>
          </select>
        </label>
      </div>
      <label htmlFor={`migration-${kind}-source`}>{name} document {draft.name && `· ${draft.name}`}</label>
      <textarea
        className="field field--mono"
        id={`migration-${kind}-source`}
        rows={8}
        spellCheck={false}
        value={draft.content}
        aria-invalid={messages.length > 0}
        aria-describedby={messages.length ? `migration-${kind}-errors` : undefined}
        onChange={(event) => onChange({ ...draft, content: event.target.value })}
      />
      {messages.length > 0 && (
        <ul role="alert" id={`migration-${kind}-errors`} className="migration-editor__errors">
          {messages.map(({ loc, msg }, index) => <li key={loc.join(".") + index}><code>{loc.join(".")}</code> {msg}</li>)}
        </ul>
      )}
    </section>
  );
}

export default function MigrationPanel({ apiBase }: MigrationPanelProps) {
  const [result, setResult] = useState<MigrationResult | null>(null);
  const [inventoryResult, setInventoryResult] = useState<InventoryResult | null>(null);
  const [project, setProject] = useState<Draft>(EMPTY_DRAFT);
  const [evidence, setEvidence] = useState<Draft>(EMPTY_DRAFT);
  const [inventory, setInventory] = useState<Draft>(EMPTY_DRAFT);
  const [inventoryReview, setInventoryReview] = useState<Draft>(EMPTY_DRAFT);
  const [observedAt, setObservedAt] = useState("");
  const [packs, setPacks] = useState<{ name: string; title: string }[]>([]);
  const [pack, setPack] = useState("$project");
  const [running, setRunning] = useState<Run | null>(null);
  const [reading, setReading] = useState<Record<DocumentKind, boolean>>({
    project: false, evidence: false, inventory: false, review: false,
  });
  const [error, setError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<FieldError[]>([]);
  const [apiKeyDraft, setApiKeyDraft] = useState("");
  const [packKeyRevision, setPackKeyRevision] = useState(0);
  const [needsApiKey, setNeedsApiKey] = useState(false);
  const [isDemo, setIsDemo] = useState(false);
  const [demoScenario, setDemoScenario] = useState<DemoScenario>("complete");
  const request = useRef<AbortController | null>(null);
  const inputRevision = useRef(0);
  const fileRevision = useRef({ project: 0, evidence: 0, inventory: 0, review: 0 });
  const retry = useRef<Run>("demo");

  useEffect(() => {
    const controller = new AbortController();
    const endpoint = `${apiBase}/migration/packs`;
    fetch(endpoint, {
      ...apiKeyRequest(endpoint, savedApiKey()),
      signal: controller.signal,
    }).then((response) => response.ok ? response.json() : null).then((data) => {
      if (!controller.signal.aborted && data) setPacks(data.packs);
    }).catch(() => {});
    return () => controller.abort();
  }, [apiBase, packKeyRevision]);

  useEffect(() => () => {
    request.current?.abort();
    for (const kind of Object.keys(documentNames) as DocumentKind[]) fileRevision.current[kind] += 1;
  }, []);

  const invalidate = useCallback(() => {
    inputRevision.current += 1;
    request.current?.abort();
    request.current = null;
    setResult(null);
    setInventoryResult(null);
    setRunning(null);
    setError(null);
    setFieldErrors([]);
  }, []);

  const writeDraft = useCallback((kind: DocumentKind, draft: Draft) => {
    const setters = { project: setProject, evidence: setEvidence, inventory: setInventory, review: setInventoryReview };
    setters[kind](draft);
  }, []);

  const edit = (kind: DocumentKind, draft: Draft) => {
    fileRevision.current[kind] += 1;
    setReading((state) => ({ ...state, [kind]: false }));
    invalidate();
    writeDraft(kind, draft);
  };

  const openFile = async (kind: DocumentKind, file: File) => {
    const revision = ++fileRevision.current[kind];
    invalidate();
    setReading((state) => ({ ...state, [kind]: true }));
    try {
      const extension = file.name.split(".").pop()?.toLowerCase();
      if (extension !== "yaml" && extension !== "yml" && extension !== "json") {
        throw new Error("Choose a .yaml, .yml or .json file.");
      }
      if (file.size > MAX_DOCUMENT_BYTES) throw new Error("The document exceeds 500,000 bytes.");
      const content = await file.text();
      if (revision === fileRevision.current[kind]) {
        writeDraft(kind, { content, format: extension === "json" ? "json" : "yaml", name: file.name });
      }
    } catch (caught) {
      if (revision === fileRevision.current[kind]) {
        setFieldErrors([{ loc: [kind], msg: caught instanceof Error ? caught.message : "Could not read the file." }]);
      }
    } finally {
      if (revision === fileRevision.current[kind]) setReading((state) => ({ ...state, [kind]: false }));
    }
  };

  const run = useCallback(async (action: Run, key = savedApiKey()) => {
    request.current?.abort();
    const controller = new AbortController();
    const revision = inputRevision.current;
    const current = () => !controller.signal.aborted && revision === inputRevision.current;
    request.current = controller;
    retry.current = action;
    setRunning(action);
    setError(null);
    setFieldErrors([]);
    setResult(null);
    setInventoryResult(null);
    try {
      const required: Partial<Record<DocumentKind, Draft>> = { project };
      if (action === "verify") required.evidence = evidence;
      if (action === "inventory") {
        required.inventory = inventory;
        if (inventoryReview.content.trim()) required.review = inventoryReview;
      }
      if (action !== "demo") {
        const issues = Object.entries(required).flatMap(([field, draft]) => new TextEncoder().encode(draft.content).length > MAX_DOCUMENT_BYTES
          ? [{ loc: [field], msg: "The document exceeds 500,000 bytes." }] : []);
        if (issues.length > 0) {
          setFieldErrors(issues);
          return;
        }
      }
      const selectedPack = pack === "$project" ? {} : { pack: pack === "$none" ? null : pack };
      const documents = Object.fromEntries(Object.entries(required).map(([name, draft]) => [
        name, { format: draft.format, content: draft.content },
      ]));
      const settings = action === "inventory" ? { observed_at: observedAt.trim() || null } : selectedPack;
      const path = action === "demo" ? `demo?scenario=${demoScenario}` : `${action}/document`;
      const endpoint = `${apiBase}/migration/${path}`;
      const authentication = apiKeyRequest(endpoint, key);
      const headers = new Headers(authentication.headers);
      if (action !== "demo") headers.set("Content-Type", "application/json");
      const response = await fetch(endpoint, {
        ...authentication,
        method: action === "demo" ? "GET" : "POST",
        headers,
        body: action === "demo" ? undefined : JSON.stringify({ ...documents, ...settings }),
        signal: controller.signal,
      });
      if (!current()) return;
      if (response.status === 401) {
        setNeedsApiKey(isSameOriginApi(endpoint));
        throw new Error("This server requires its API key.");
      }
      if (!response.ok) {
        const payload = await response.clone().json().catch(() => null);
        if (!current()) return;
        if (Array.isArray(payload?.detail)) {
          setFieldErrors(payload.detail);
          return;
        }
        throw new Error(await parseApiError(response));
      }
      const payload = await response.json();
      if (!current()) return;
      setNeedsApiKey(false);
      if (action === "inventory") {
        setInventoryResult(payload as InventoryResult);
        return;
      }
      if (action === "demo") {
        setProject({ content: JSON.stringify(payload.project, null, 2), format: "json", name: "PH telco proof project" });
        setEvidence(payload.evidence ? { content: JSON.stringify(payload.evidence, null, 2), format: "json" } : EMPTY_DRAFT);
        setPack("$project");
      }
      setIsDemo(action === "demo");
      setResult(payload as MigrationResult);
    } catch (caught) {
      if (current()) setError(caught instanceof Error ? caught.message : "Could not run the migration request.");
    } finally {
      if (request.current === controller) {
        request.current = null;
        setRunning(null);
      }
    }
  }, [apiBase, demoScenario, evidence, inventory, inventoryReview, observedAt, pack, project]);

  const submitApiKey = useCallback((event: React.FormEvent) => {
    event.preventDefault();
    const key = apiKeyDraft.trim();
    if (!key) return;
    if (!saveApiKey(key)) {
      setError(UNSENDABLE_KEY_MESSAGE);
      return;
    }
    setPackKeyRevision((revision) => revision + 1);
    setApiKeyDraft("");
    setNeedsApiKey(false);
    void run(retry.current, key);
  }, [apiKeyDraft, run]);

  const evidenceByCategory = useMemo(() => {
    const grouped: Record<string, CriterionResult[]> = {};
    for (const item of result?.evidence_pack?.results ?? []) {
      (grouped[item.category] ??= []).push(item);
    }
    return grouped;
  }, [result]);

  const economics = result?.assessment.transition.economics;
  const monthlySavings = economics ? Math.max(0, -economics.monthly_delta) : 0;
  const evidencePack = result?.evidence_pack;
  const busy = running !== null || Object.values(reading).some(Boolean);
  const requestErrors = fieldErrors.filter(({ loc }) => !Object.prototype.hasOwnProperty.call(documentNames, loc[0]));

  return (
    <div className="panel__body panel__body--wide migration">
      <div className="migration__intro">
        <div>
          <h2 className="migration__title">Plan and verify a migration</h2>
          <p className="panel__lede migration__lede">
            Open a project to calculate migration waves and costs. Add evidence to check its acceptance gates.
          </p>
        </div>
        <div>
          <label className="field-label" htmlFor="migration-scenario">Example evidence</label>
          <select id="migration-scenario" className="field" value={demoScenario} disabled={busy}
            onChange={(event) => {
              setDemoScenario(event.target.value as DemoScenario);
              if (isDemo) invalidate();
            }}>
            <option value="complete">Complete evidence</option>
            <option value="missing-evidence">Missing subscriber reconciliation</option>
          </select>
          <button className="btn migration__run" onClick={() => void run("demo")} disabled={busy}>
            {running === "demo" ? <span className="spinner" /> : <Icon name="route" size={15} />}
            {running === "demo" ? "Running proof project..." : "Run PH telco proof project"}
          </button>
        </div>
      </div>

      <div className="migration__boundary">
        <Icon name="shield" size={16} />
        <span>This view plans and checks evidence. It does not move data or change systems.</span>
      </div>

      <div className="migration-editors">
        <DocumentEditor kind="project" draft={project} errors={fieldErrors}
          onChange={(draft) => edit("project", draft)} onOpen={(file) => void openFile("project", file)} />
        <DocumentEditor kind="evidence" draft={evidence} errors={fieldErrors}
          onChange={(draft) => edit("evidence", draft)} onOpen={(file) => void openFile("evidence", file)} />
      </div>
      <div className="migration-editor__actions">
        <label>
          Domain pack
          <select
            className="field"
            aria-label="Domain pack"
            value={pack}
            onChange={(event) => {
              invalidate();
              setPack(event.target.value);
            }}
          >
            <option value="$project">Use project setting</option>
            <option value="$none">No domain pack</option>
            {packs.map((item) => <option key={item.name} value={item.name}>{item.title}</option>)}
          </select>
        </label>
        <button className="btn" onClick={() => void run("plan")} disabled={busy || !project.content.trim()}>
          {running === "plan" ? "Planning migration..." : "Plan migration"}
        </button>
        <button
          className="btn btn--primary"
          onClick={() => void run("verify")}
          disabled={busy || !project.content.trim() || !evidence.content.trim()}
        >
          {running === "verify" ? "Verifying evidence..." : "Verify evidence"}
        </button>
      </div>

      <details className="review-details">
        <summary>Import dated inventory</summary>
        <p>Open a target project template above. Add a dated inventory and, when available, its reviewed mapping.</p>
        <div className="migration-editors">
          <DocumentEditor kind="inventory" draft={inventory} errors={fieldErrors}
            onChange={(draft) => edit("inventory", draft)} onOpen={(file) => void openFile("inventory", file)} />
          <DocumentEditor kind="review" draft={inventoryReview} errors={fieldErrors}
            onChange={(draft) => edit("review", draft)} onOpen={(file) => void openFile("review", file)} />
        </div>
        <div className="migration-editor__actions">
          <label>
            Snapshot timestamp
            <input className="field" aria-label="Snapshot timestamp" value={observedAt} placeholder="Latest available"
              onChange={(event) => { invalidate(); setObservedAt(event.target.value); }} />
          </label>
          <button className="btn" onClick={() => void run("inventory")}
            disabled={busy || !inventory.content.trim() || !project.content.trim()}>
            {running === "inventory" ? "Building draft..." : "Build inventory draft"}
          </button>
        </div>
        {inventoryResult && (
          <section aria-label="Inventory findings">
            <h3>Collection coverage {inventoryResult.intake.coverage}</h3>
            <p>Observed at {inventoryResult.intake.observed_at}</p>
            {inventoryResult.intake.unobserved.length > 0 &&
              <p>Unobserved scope {inventoryResult.intake.unobserved.join(", ")}</p>}
            {inventoryResult.intake.unmapped_assets.length > 0 &&
              <p>Unmapped assets {inventoryResult.intake.unmapped_assets.join(", ")}</p>}
            {inventoryResult.intake.unresolved_services.length > 0 &&
              <p>Unknown services {inventoryResult.intake.unresolved_services.join(", ")}</p>}
            {inventoryResult.intake.dependencies.length > 0 && (
              <div className="table-wrap">
                <table className="data" aria-label="Inventory dependencies">
                  <thead><tr><th scope="col">Dependency</th><th scope="col">Evidence</th><th scope="col">Decision</th></tr></thead>
                  <tbody>
                    {inventoryResult.intake.dependencies.map((edge) => (
                      <tr key={edge.id}>
                        <td>
                          <details><summary>{edge.source} → {edge.target}</summary><code>{edge.id}</code></details>
                        </td>
                        <td>{edge.origin}{(!edge.source_observed || !edge.target_observed) && " · endpoints unobserved"}</td>
                        <td>{edge.decision ?? "Needs review"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <details className="migration-editor__id">
              <summary>Snapshot digest</summary>
              <code>{inventoryResult.intake.snapshot_digest}</code>
            </details>
            {inventoryResult.project ? (
              <button className="btn btn--sm" onClick={() => edit("project", {
                content: JSON.stringify(inventoryResult.project, null, 2), format: "json", name: "Inventory draft",
              })}>Use draft as project</button>
            ) : <p>No project draft was produced.</p>}
          </section>
        )}
      </details>

      {needsApiKey && (
        <form className="migration__auth" onSubmit={submitApiKey}>
          <label className="field-label" htmlFor="migration-api-key">Server API key</label>
          <input
            id="migration-api-key"
            className="field"
            type="password"
            autoComplete="current-password"
            value={apiKeyDraft}
            onChange={(event) => setApiKeyDraft(event.target.value)}
          />
          <button className="btn btn--primary" type="submit">Save and retry</button>
        </form>
      )}

      {error && (
        <div className="callout callout--danger migration__error" role="alert">
          <span>{error}</span>
          <button className="btn btn--sm" onClick={() => void run(retry.current)}>Retry</button>
        </div>
      )}

      {requestErrors.length > 0 && (
        <ul className="migration-editor__errors" role="alert">
          {requestErrors.map(({ loc, msg }, index) => <li key={loc.join(".") + index}><code>{loc.join(".")}</code> {msg}</li>)}
        </ul>
      )}

      {result && economics && (
        <>
          <section
            className={`migration__outcome ${evidencePack?.closed ? "migration__outcome--closed" :
              evidencePack || !result.assessment.transition.complete ? "migration__outcome--blocked" : ""}`}
            role="status"
            aria-live="polite"
          >
            <div>
              {isDemo && <span className="migration__proof">PH telecommunications proof project</span>}
              <h3>{evidencePack ? (evidencePack.closed ? "Ready to close" : isDemo ? "Blocked from closing" : "Blocked") :
                (result.assessment.transition.complete ? "Plan ready for evidence" : "Plan blocked")}</h3>
              <p>{result.project.name}</p>
            </div>
            {evidencePack && <div className="migration__outcome-counts" aria-label="Migration result counts">
              <span><strong>{evidencePack.passed}</strong> passed</span>
              <span><strong>{evidencePack.missing}</strong> missing</span>
              <span><strong>{evidencePack.blocking_failures}</strong> blocking</span>
            </div>}
          </section>

          <div className="migration-editor__actions">
            <button className="btn btn--sm" onClick={() => downloadJson("migration-assessment.json", result.assessment)}>
              Download assessment
            </button>
            {result.evidence && <button className="btn btn--sm" onClick={() => downloadJson("migration-evidence.json", result.evidence!)}>
              Download evidence
            </button>}
            <details>
              <summary>Assessment ID</summary>
              <code className="migration-editor__id">{result.assessment.assessment_id}</code>
            </details>
          </div>

          {result.assessment.transition.warnings.length > 0 && (
            <ul className="callout migration-editor__errors" aria-label="Planning warnings">
              {result.assessment.transition.warnings.map((warning) => <li key={warning}>{warning}</li>)}
            </ul>
          )}

          <section className="migration__metrics" aria-label="Migration summary">
            <div><strong>{result.project.estate.assets.length}</strong><span>Source assets</span></div>
            <div><strong>{result.project.target.assets.length}</strong><span>Target assets</span></div>
            <div><strong>{result.assessment.transition.waves.length}</strong><span>Ordered waves</span></div>
            <div><strong>{result.assessment.assurance.criteria.length}</strong><span>Evidence gates</span></div>
          </section>

          <section className="migration__economics" aria-label="Migration economics">
            <div><span>Current run cost</span><strong>{money(economics.current_monthly_cost, economics.currency)}</strong><small>per month</small></div>
            <div><span>Target run cost</span><strong>{money(economics.target_monthly_cost, economics.currency)}</strong><small>per month</small></div>
            <div className="migration__economics-highlight"><span>Monthly savings</span><strong>{money(monthlySavings, economics.currency)}</strong><small>from supplied costs</small></div>
            <div><span>Net migration cost</span><strong>{money(economics.net_migration_cost, economics.currency)}</strong><small>{economics.payback_months === null ? "No payback calculated" : `${economics.payback_months} month payback`}</small></div>
          </section>

          <div className="migration__workbench">
            <section className="migration__route" aria-labelledby="migration-route-title">
              <div className="migration__section-head">
                <div>
                  <p className="migration__context">Dependency route</p>
                  <h3 id="migration-route-title">What moves first</h3>
                </div>
                <span>{result.assessment.transition.waves.length} waves</span>
              </div>
              <div className="migration__route-list">
                {result.assessment.transition.waves.map((wave, index) => (
                  <article className="migration-wave" key={wave.id}>
                    <div className="migration-wave__rail" aria-hidden="true">
                      <span>{wave.order}</span>
                      {index < result.assessment.transition.waves.length - 1 && <i />}
                    </div>
                    <div className="migration-wave__card">
                      <div className="migration-wave__head">
                        <h4>{wave.name}</h4>
                        <span>{wave.gate_ids.length} {wave.gate_ids.length === 1 ? "gate" : "gates"}</span>
                      </div>
                      <div className="migration-wave__actions">
                        {wave.actions.map((action) => (
                          <div key={action.source_asset_id}>
                            <span className="migration-wave__disposition">{action.disposition}</span>
                            <strong>{action.source_name}</strong>
                            <small>{action.target_asset_ids.length ? action.target_asset_ids.join(", ") : "No target"}</small>
                          </div>
                        ))}
                      </div>
                      <p className="migration-wave__meta">
                        {wave.prerequisites.length ? `Needs ${wave.prerequisites.join(", ")}` : "No earlier migration prerequisite"}
                        <span>{wave.rollback_procedures.length} rollback {wave.rollback_procedures.length === 1 ? "path" : "paths"}</span>
                      </p>
                      {wave.rollback_procedures.length > 0 && <details className="migration-editor__rollback">
                        <summary>Rollback procedures</summary>
                        <ul>{wave.rollback_procedures.map((procedure, index) => <li key={index}>{procedure}</li>)}</ul>
                      </details>}
                    </div>
                  </article>
                ))}
              </div>
            </section>

            <section className="migration__evidence" aria-labelledby="migration-evidence-title">
              <div className="migration__section-head">
                <div>
                  <p className="migration__context">Acceptance contract</p>
                  <h3 id="migration-evidence-title">Closure evidence</h3>
                </div>
                {evidencePack && <span>{evidencePack.passed}/{evidencePack.results.length} passed</span>}
              </div>
              {!evidencePack && (
                <ul className="migration-editor__criteria">
                  {result.assessment.assurance.criteria.map((criterion) => (
                    <li key={criterion.id}>{criterion.name}{criterion.blocking ? " · Required" : ""}</li>
                  ))}
                </ul>
              )}
              {evidencePack && evidencePack.blocking_failures > 0 && (
                <section className="callout callout--danger" aria-label="Closure blockers">
                  <h4>What blocks closure</h4>
                  {evidencePack.results.filter((item) => item.blocking && !item.passed).map((item) => {
                    const gate = result.assessment.assurance.criteria.find((criterion) => criterion.id === item.criterion_id);
                    return (
                      <div key={item.criterion_id}>
                        <strong>{item.name}{gate?.wave != null && ` · Wave ${gate.wave}`}</strong>
                        <p>{item.detail}</p>
                        {gate && (
                          <p>Required from {gate.required_evidence}: {criterionOperators[gate.comparator]} {displayValue(gate.target_value)}{gate.unit === "percent" ? "%" : ` ${gate.unit}`}</p>
                        )}
                      </div>
                    );
                  })}
                </section>
              )}
              <div className="migration__evidence-groups">
                {Object.entries(evidenceByCategory).map(([category, items]) => (
                  <section className="migration-evidence-group" key={category}>
                    <div className="migration-evidence-group__head">
                      <h4>{category}</h4>
                      <span>{items.filter((item) => item.passed).length}/{items.length}</span>
                    </div>
                    {items.map((item) => {
                      const status = item.passed ? "Passed" : item.actual === null ? "Missing" : "Failed";
                      return (
                        <div className="migration-evidence-row" key={item.criterion_id}>
                          <span className={`migration-evidence-row__mark migration-evidence-row__mark--${status.toLowerCase()}`} aria-label={status}>
                            {item.passed ? <Icon name="check" size={12} /> : <Icon name="cross" size={12} />}
                          </span>
                          <div>
                            <strong>{item.name}</strong>
                            <small>Observed {displayValue(item.actual)} · Required {displayValue(item.expected)}</small>
                            {item.detail && <small>{item.detail}</small>}
                          </div>
                        </div>
                      );
                    })}
                  </section>
                ))}
              </div>
            </section>
          </div>
        </>
      )}
    </div>
  );
}
