import React, { useCallback, useEffect, useRef, useState } from "react";
import ArchitectureDiagram from "./components/ArchitectureDiagram";
import CalmImportPanel from "./components/CalmImportPanel";
import CorrectionPanel from "./components/CorrectionPanel";
import CostTable from "./components/CostTable";
import { BillingReconciliation } from "./components/BillingReconciliation";
import { InferencePanel } from "./components/InferencePanel";
import SummaryBar from "./components/SummaryBar";
import ValidationPanel from "./components/ValidationPanel";
import CompliancePanel from "./components/CompliancePanel";
import PlanPanel from "./components/PlanPanel";
import ReviewPanel, { type ReviewSelection } from "./components/ReviewPanel";
import MigrationPanel from "./components/MigrationPanel";
import HistoryPanel, { historyLink } from "./components/HistoryPanel";
import ExportPanel from "./components/ExportPanel";
import SpecPanel from "./components/SpecPanel";
import ConfirmDialog from "./components/ConfirmDialog";
import EmptyState from "./components/EmptyState";
import Icon, { type IconName } from "./components/Icon";
import { parseApiError } from "./lib/apiError";
import { pricingOptions } from "./lib/pricingOptions";
import { fetchWithApiKey, saveApiKey } from "./lib/sessionApiKey";
import { useTheme } from "./lib/theme";
import { useToast } from "./lib/toast";

interface ArchSpec {
  name: string;
  provider: string;
  region: string;
  components: Component[];
  connections: Connection[];
  cost_estimate?: CostEstimate;
  metadata?: {
    suggestions?: string[];
    canvas?: { nodes?: Record<string, { x: number; y: number }> };
    modules?: {
      instances?: Record<string, {
        module_id: string;
        component_ids: string[];
        expected_component_count?: number;
        partial?: boolean;
        approved?: boolean;
      }>;
    };
    [key: string]: unknown;
  };
}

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

interface CostEstimate {
  monthly_total: number;
  breakdown: { component_id: string; service: string; monthly: number; notes: string }[];
  currency: string;
  unpriced_components?: string[];
  omitted_transfer_connections?: number[];
}

interface UsageInfo {
  model?: string;
  input_tokens?: number;
  output_tokens?: number;
  cost_usd?: number;
  latency_ms?: number;
}

interface Message {
  role: "user" | "assistant";
  content: string;
  isError?: boolean;
  spec?: ArchSpec;
  suggestions?: string[];
}

type ValidationSummary = { passed: number; total: number };
type Analysis = { estimate?: CostEstimate | null; requirements?: unknown[]; validation?: ValidationSummary };

type LoadingStage = "idle" | "generating" | "modifying" | "costing" | "done";
type TabKey =
  | "diagram" | "cost" | "validate" | "compliance"
  | "plan" | "migration" | "review" | "history" | "export" | "spec" | "modify";

const API_BASE = "/api";
const MAX_FILE_BYTES = 256 * 1024;
const UNSAFE_ARCHITECTURE_NUMBER = "This architecture contains a number the editor cannot represent safely.";

class UnsafeModelArchitecture extends Error {
  constructor() {
    super(UNSAFE_ARCHITECTURE_NUMBER);
  }
}

const TABS: { key: TabKey; icon: IconName }[] = [
  { key: "diagram", icon: "grid" },
  { key: "cost", icon: "layers" },
  { key: "validate", icon: "check" },
  { key: "compliance", icon: "check" },
  { key: "plan", icon: "refresh" },
  { key: "migration", icon: "route" },
  { key: "review", icon: "alert" },
  { key: "history", icon: "layers" },
  { key: "export", icon: "download" },
  { key: "spec", icon: "panel" },
  { key: "modify", icon: "chat" },
];

const STAGE_TEXT: Record<Exclude<LoadingStage, "idle">, string> = {
  generating: "Generating architecture...",
  modifying: "Modifying architecture...",
  costing: "Estimating cost and validating...",
  done: "Finalizing...",
};

const EXAMPLE_PROMPT = "3-tier web app on AWS with CloudFront, ALB, EC2, and RDS";

const ALL_SUGGESTIONS = [
  "Add caching layer",
  "Reduce cost",
  "Increase redundancy",
  "Add monitoring",
  "Add security",
];

function pickSuggestions(spec: ArchSpec): string[] {
  // Prefer LLM-generated suggestions from spec metadata when available
  if (spec.metadata?.suggestions && spec.metadata.suggestions.length > 0) {
    return spec.metadata.suggestions.slice(0, 3);
  }

  const labels = spec.components.map((c) => c.label.toLowerCase());
  const services = spec.components.map((c) => c.service.toLowerCase());
  const hasCache = labels.some((l) => l.includes("cache") || l.includes("redis") || l.includes("elasticache")) ||
    services.some((s) => s.includes("cache") || s.includes("redis"));
  const hasMonitor = labels.some((l) => l.includes("monitor") || l.includes("cloudwatch") || l.includes("grafana")) ||
    services.some((s) => s.includes("cloudwatch") || s.includes("monitor"));
  const hasSecurity = labels.some((l) => l.includes("waf") || l.includes("firewall") || l.includes("security")) ||
    services.some((s) => s.includes("waf") || s.includes("shield"));

  return ALL_SUGGESTIONS
    .filter((s) => {
      if (s === "Add caching layer" && hasCache) return false;
      if (s === "Add monitoring" && hasMonitor) return false;
      if (s === "Add security" && hasSecurity) return false;
      return true;
    })
    .slice(0, 3);
}

function renderMarkdown(text: string): React.ReactNode[] {
  return text.split(/(\*\*.*?\*\*|`[^`]+`)/g).map((part, i) => {
    if (part.startsWith("**") && part.endsWith("**")) return <strong key={i}>{part.slice(2, -2)}</strong>;
    if (part.startsWith("`") && part.endsWith("`") && part.length > 2) {
      return <code className="inline" key={i}>{part.slice(1, -1)}</code>;
    }
    return <span key={i}>{part}</span>;
  });
}

function postArchitecture(path: string, payload: object | string, signal?: AbortSignal): Promise<Response> {
  const body = typeof payload === "string" ? payload : JSON.stringify(payload);
  return fetchWithApiKey(`${API_BASE}/${path}`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body, signal,
  });
}

interface ArchitectureTurn {
  instruction: string;
  path: "design" | "modify";
  body: string;
  streaming: boolean;
}

class ArchitectureKeyRequired extends Error {}

async function checkArchitectureResponse(response: Response) {
  if (response.status === 401) throw new ArchitectureKeyRequired();
  if (!response.ok) throw new Error(await parseApiError(response));
}

async function analyzeSpec(spec: ArchSpec, signal: AbortSignal, refreshPrice = true): Promise<Analysis> {
  const [costResult, valResult] = await Promise.all([
    refreshPrice ? postArchitecture("cost", {
      spec,
      require_known: true,
      ...pricingOptions(spec.metadata),
      assess_requirements: Boolean(spec.metadata?.design_pricing) || Array.isArray(spec.metadata?.requirements),
    }, signal).then(r => r.ok ? r.json() : null).catch(() => null) : null,
    postArchitecture("validate", { spec, compliance: [], well_architected: true }, signal)
      .then(r => r.ok ? r.json() : null).catch(() => null),
  ]);

  let validation: ValidationSummary | undefined;
  if (valResult?.results?.length > 0) {
    const checks = valResult.results[0].checks || [];
    const passed = checks.filter((c: { passed: boolean }) => c.passed).length;
    validation = { passed, total: checks.length };
  }
  return { estimate: costResult?.estimate, requirements: costResult?.requirements, validation };
}

function applyFreshAnalysis(spec: ArchSpec, analysis: Analysis): ArchSpec {
  const metadata = spec.metadata;
  if (!metadata?.design_pricing && !Array.isArray(metadata?.requirements)) {
    return { ...spec, cost_estimate: analysis.estimate ?? undefined };
  }
  return {
    ...spec,
    cost_estimate: analysis.estimate ?? undefined,
    metadata: { ...metadata, requirements: analysis.requirements },
  };
}

function restoreUnchangedConfig(spec: ArchSpec, previous: ArchSpec | null): ArchSpec {
  if (!previous) return spec;
  const original = new Map(previous.components.map((component) => [component.id, component]));
  let restored = false;
  const components = spec.components.map((component) => {
    const prior = original.get(component.id);
    if (prior?.provider !== component.provider || prior.service !== component.service) return component;
    const config = component.config ?? {};
    const missing = Object.entries(prior.config ?? {}).filter(([key]) => !Object.hasOwn(config, key));
    if (!missing.length) return component;
    restored = true;
    return { ...component, config: { ...Object.fromEntries(missing), ...config } };
  });
  return restored ? { ...spec, components, cost_estimate: undefined } : spec;
}

function preserveModifyPricing(spec: ArchSpec, previous: ArchSpec | null): ArchSpec {
  const previousMetadata = previous?.metadata;
  if (!previousMetadata) return spec;
  const { design_pricing, workload_profile, requirements } = previousMetadata;
  if (!design_pricing && !workload_profile && !Array.isArray(requirements)) return spec;
  const metadata = {
    ...spec.metadata,
    ...(design_pricing ? { design_pricing } : {}),
    ...(workload_profile ? { workload_profile } : {}),
    ...(Array.isArray(requirements) ? { requirements } : {}),
  };
  return { ...spec, metadata };
}

function hasUnsafeNumber(spec: ArchSpec): boolean {
  const remaining: unknown[] = [spec];
  while (remaining.length) {
    const value = remaining.pop();
    if (typeof value === "number" &&
        (!Number.isFinite(value) || (Number.isInteger(value) && !Number.isSafeInteger(value)))) return true;
    if (value && typeof value === "object") {
      for (const child of Object.values(value)) remaining.push(child);
    }
  }
  return false;
}

function downloadFilename(disposition: string, format: string): string {
  const unicode = disposition.match(/\bfilename\*=UTF-8''([^;]+)/i)?.[1];
  if (unicode) {
    try {
      return decodeURIComponent(unicode);
    } catch {
      // An invalid UTF-8 value falls back to the ASCII filename.
    }
  }
  return disposition.match(/\bfilename=([^\s;]+)/)?.[1] ||
    `architecture.${format === "terraform" ? "tf" : "yaml"}`;
}

interface StreamCallbacks {
  onStage: (stage: string, message?: string) => void;
  onSpec: (spec: ArchSpec, yaml: string) => void;
  onValidation: (passed: number | null, total: number | null) => void;
  onDone: (spec: ArchSpec, yaml: string) => void;
  onUsage?: (usage: UsageInfo) => void;
}

/** Reads the SSE stream. Throws on a transport failure or a server `error` event,
 *  so the caller can decide whether a retry is safe. */
async function streamDesignOrModify(
  turn: ArchitectureTurn,
  callbacks: StreamCallbacks,
  signal?: AbortSignal,
) {
  const response = await postArchitecture(`${turn.path}/stream`, turn.body, signal);
  await checkArchitectureResponse(response);

  const reader = response.body?.getReader();
  if (!reader) throw new Error("Streaming is not available in this browser.");

  const decoder = new TextDecoder();
  let buffer = "";
  let completed = false;

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    const lines = buffer.split("\n");
    buffer = lines.pop() || "";

    for (const line of lines) {
      if (!line.startsWith("data: ")) continue;
      let event: Record<string, unknown>;
      try {
        event = JSON.parse(line.slice(6));
      } catch {
        continue; // skip malformed events
      }
      switch (event.stage) {
        case "generating":
        case "modifying":
        case "costing":
        case "validating":
          callbacks.onStage(event.stage as string, event.message as string | undefined);
          break;
        case "generated":
        case "modified":
          callbacks.onSpec(event.spec as ArchSpec, event.yaml as string);
          if (event.usage && callbacks.onUsage) callbacks.onUsage(event.usage as UsageInfo);
          break;
        case "validated":
          callbacks.onValidation(event.passed as number | null, event.total as number | null);
          break;
        case "done":
          callbacks.onDone(event.spec as ArchSpec, event.yaml as string);
          if (event.usage && callbacks.onUsage) callbacks.onUsage(event.usage as UsageInfo);
          completed = true;
          break;
        case "error":
          throw new Error((event.message as string) || "The server reported an error.");
      }
    }
  }
  if (!completed) throw new Error("The server ended the stream before completing the architecture.");
}

function App() {
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [loadingStage, setLoadingStage] = useState<LoadingStage>("idle");
  const [currentSpec, setCurrentSpec] = useState<ArchSpec | null>(null);
  const [currentFileName, setCurrentFileName] = useState("");
  const [baselineSpec, setBaselineSpec] = useState<ArchSpec | null>(null);
  const [baselineName, setBaselineName] = useState("");
  const [generationConfigured, setGenerationConfigured] = useState<boolean | null>(null);
  const [generationProbeFailed, setGenerationProbeFailed] = useState(false);
  const [generationProbeAttempt, setGenerationProbeAttempt] = useState(0);
  const [catalogReady, setCatalogReady] = useState<boolean | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [opening, setOpening] = useState(false);
  const [analysisPending, setAnalysisPending] = useState(false);
  const [pricingRefreshFailed, setPricingRefreshFailed] = useState(false);
  const [revision, setRevision] = useState(0);
  const [analysisTarget, setAnalysisTarget] = useState<{
    spec: ArchSpec;
    reviewSpec: ArchSpec;
    revision: number;
    fallback?: ArchSpec;
  } | null>(null);
  const [inspection, setInspection] = useState<ReviewSelection | null>(null);
  const [returnToFinding, setReturnToFinding] = useState<ReviewSelection | null>(null);
  const [activeTab, setActiveTab] = useState<TabKey>(() => historyLink().digest ? "history" : "diagram");
  const [visited, setVisited] = useState<Set<TabKey>>(() => new Set<TabKey>(["diagram", activeTab]));
  const [mobilePane, setMobilePane] = useState<"chat" | "workspace">(() => activeTab === "history" ? "workspace" : "chat");
  const [confirmReset, setConfirmReset] = useState(false);
  const [pendingTurn, setPendingTurn] = useState<(ArchitectureTurn & { revision: number }) | null>(null);
  const [keyDraft, setKeyDraft] = useState("");

  const [modifyInput, setModifyInput] = useState("");
  const [validationSummary, setValidationSummary] = useState<ValidationSummary | null>(null);
  const [lastUsage, setLastUsage] = useState<UsageInfo | null>(null);

  const inputRef = useRef<HTMLTextAreaElement>(null);
  const keyInputRef = useRef<HTMLInputElement>(null);
  const currentFileRef = useRef<HTMLInputElement>(null);
  const baselineFileRef = useRef<HTMLInputElement>(null);
  const chatEndRef = useRef<HTMLDivElement>(null);
  const tabRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const abortRef = useRef<AbortController | null>(null);
  const openRequestRef = useRef<{ controller: AbortController; target: "current" | "baseline" } | null>(null);
  const analysisAbortRef = useRef<AbortController | null>(null);
  const currentSpecRef = useRef<ArchSpec | null>(null);
  const authoredSpecRef = useRef<ArchSpec | null>(null);
  const fileNameRef = useRef("");
  const revisionRef = useRef(0);
  const undoHistory = useRef<{ spec: ArchSpec; fileName: string }[]>([]);

  const { theme, toggleTheme } = useTheme();
  const { notify } = useToast();

  const busy = loadingStage !== "idle";

  useEffect(() => {
    if (pendingTurn) keyInputRef.current?.focus();
  }, [pendingTurn]);

  useEffect(() => {
    const controller = new AbortController();
    fetch(`${API_BASE}/health/catalog`, { signal: controller.signal })
      .then((response) => {
        if (!response.ok && response.status !== 503) throw new Error("Health check failed");
        return response.json();
      })
      .then((body) => {
        if (controller.signal.aborted) return;
        const ready = body?.capabilities?.catalog_ready;
        const configured = body?.capabilities?.generation_configured;
        if (typeof ready === "boolean") setCatalogReady(ready);
        if (typeof configured !== "boolean") throw new Error("Missing generation status");
        setGenerationConfigured(configured);
      })
      .catch(() => {
        if (!controller.signal.aborted) setGenerationProbeFailed(true);
      });
    return () => controller.abort();
  }, [generationProbeAttempt]);

  const retryGenerationProbe = () => {
    setGenerationProbeFailed(false);
    setGenerationProbeAttempt((attempt) => attempt + 1);
  };

  const syncSpec = useCallback((spec: ArchSpec | null) => {
    currentSpecRef.current = spec;
    setCurrentSpec(spec);
  }, []);

  const syncFileName = useCallback((name: string) => {
    fileNameRef.current = name;
    setCurrentFileName(name);
  }, []);

  const rememberDraft = useCallback(() => {
    const previous = authoredSpecRef.current ?? currentSpecRef.current;
    if (previous) {
      undoHistory.current = [...undoHistory.current.slice(-49), { spec: previous, fileName: fileNameRef.current }];
    }
  }, []);

  const advanceRevision = useCallback(() => {
    const next = ++revisionRef.current;
    setRevision(next);
    setPendingTurn(null);
    setKeyDraft("");
    return next;
  }, []);

  const isRevisionCurrent = useCallback((candidate: number) => candidate === revisionRef.current, []);

  const beginRevision = useCallback(() => {
    abortRef.current?.abort();
    abortRef.current = null;
    openRequestRef.current?.controller.abort();
    openRequestRef.current = null;
    analysisAbortRef.current?.abort();
    analysisAbortRef.current = null;
    setOpening(false);
    setLoadingStage("idle");
    setValidationSummary(null);
    setAnalysisTarget(null);
    setAnalysisPending(false);
    setPricingRefreshFailed(false);
    return advanceRevision();
  }, [advanceRevision]);

  useEffect(() => {
    if (!analysisTarget) return;
    const { spec, revision: requestedRevision, fallback } = analysisTarget;
    const controller = new AbortController();
    analysisAbortRef.current = controller;
    const timeout = window.setTimeout(async () => {
      const analysis = await analyzeSpec(spec, controller.signal);
      if (controller.signal.aborted || requestedRevision !== revisionRef.current) return;
      const analyzed = !analysis.estimate && fallback ? fallback : applyFreshAnalysis(spec, analysis);
      const canvas = currentSpecRef.current?.metadata?.canvas;
      syncSpec(canvas ? { ...analyzed, metadata: { ...analyzed.metadata, canvas } } : analyzed);
      if (fallback) setPricingRefreshFailed(!analysis.estimate);
      setValidationSummary(analysis.validation ?? null);
      setAnalysisPending(false);
    }, 180);
    return () => {
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [analysisTarget, syncSpec]);

  useEffect(() => () => {
    openRequestRef.current?.controller.abort();
    abortRef.current?.abort();
  }, []);

  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages, loadingStage]);

  const selectTab = useCallback((key: TabKey) => {
    setActiveTab(key);
    setVisited((seen) => (seen.has(key) ? seen : new Set(seen).add(key)));
    setMobilePane("workspace");
  }, []);

  const clearReviewInspection = useCallback(() => {
    setInspection(null);
    setReturnToFinding(null);
  }, []);

  // Grow the composer with its content, up to the CSS max-height.
  useEffect(() => {
    const node = inputRef.current;
    if (!node) return;
    node.style.height = "auto";
    node.style.height = `${Math.min(node.scrollHeight, 168)}px`;
  }, [input]);

  const runArchitecture = useCallback(
    async (turn: ArchitectureTurn) => {
      if (!generationConfigured || abortRef.current) return;
      const previousSpec = currentSpecRef.current;
      const previousAuthored = authoredSpecRef.current;
      const isModify = turn.path === "modify";
      let turnRevision = beginRevision();
      const controller = new AbortController();
      abortRef.current = controller;
      const isCurrent = () => turnRevision === revisionRef.current && !controller.signal.aborted;
      setLoadingStage(isModify ? "modifying" : "generating");

      let finalSpec: ArchSpec | null = null;
      let renderedDraft: string | undefined;
      let streamValidation: ValidationSummary | undefined;
      let streaming = turn.streaming;

      const callbacks: StreamCallbacks = {
        onStage: (stage) => {
          if (!isCurrent()) return;
          if (stage === "generating" || stage === "modifying") setLoadingStage(isModify ? "modifying" : "generating");
          else if (stage === "costing" || stage === "validating") setLoadingStage("costing");
        },
        onSpec: (proposed) => {
          if (!isCurrent()) return;
          const spec = restoreUnchangedConfig(proposed, previousSpec);
          if (hasUnsafeNumber(spec)) throw new UnsafeModelArchitecture();
          if (renderedDraft === undefined) rememberDraft();
          turnRevision = advanceRevision();
          clearReviewInspection();
          // Early render, so the diagram appears before pricing finishes.
          const draft = { ...spec, cost_estimate: undefined };
          renderedDraft = JSON.stringify(draft);
          streamValidation = undefined;
          setValidationSummary(null);
          authoredSpecRef.current = spec;
          syncSpec(draft);
          setLoadingStage("costing");
        },
        onValidation: (passed, total) => {
          if (isCurrent() && passed !== null) {
            streamValidation = { passed, total: total ?? 0 };
            setValidationSummary(streamValidation);
          }
        },
        onDone: (spec) => {
          if (!isCurrent()) return;
          finalSpec = spec;
        },
        onUsage: (usage) => { if (isCurrent()) setLastUsage(usage); },
      };

      try {
        if (streaming) {
          try {
            await streamDesignOrModify(turn, callbacks, controller.signal);
          } catch (err) {
            if (controller.signal.aborted || err instanceof UnsafeModelArchitecture ||
                err instanceof ArchitectureKeyRequired || renderedDraft !== undefined) throw err;
            streaming = false;
          }
        }
        if (!isCurrent()) return;

        if (!streaming) {
          setLoadingStage(isModify ? "modifying" : "generating");
          const res = await postArchitecture(turn.path, turn.body, controller.signal);
          await checkArchitectureResponse(res);
          const data = await res.json();
          if (!isCurrent()) return;
          if (data.usage) setLastUsage(data.usage as UsageInfo);
          finalSpec = data.spec as ArchSpec;
        }

        const completed = finalSpec as ArchSpec | null;
        if (!completed) throw new Error("The server returned no architecture.");
        if (hasUnsafeNumber(completed)) throw new UnsafeModelArchitecture();
        const restored = restoreUnchangedConfig(completed, previousSpec);
        const preserveAssessment = restored === completed && Array.isArray(completed.metadata?.requirements);
        const authored = isModify && !preserveAssessment ? preserveModifyPricing(restored, previousSpec) : restored;
        setLoadingStage("costing");
        const analysis = await analyzeSpec({ ...authored, cost_estimate: undefined }, controller.signal, !preserveAssessment);
        if (!isCurrent()) return;
        const requestedPricing = pricingOptions(authored.metadata);
        const completedPricing = pricingOptions(completed.metadata);
        const samePricing = requestedPricing.pricing_tier === completedPricing.pricing_tier &&
          requestedPricing.workload_profile === completedPricing.workload_profile;
        // An explicit unknown total supersedes the stream quote. On an
        // unavailable refresh, keep a compatible quote without old requirements.
        const estimate = analysis.estimate === undefined && samePricing ? restored.cost_estimate : analysis.estimate;
        const spec = preserveAssessment ? authored : applyFreshAnalysis(authored, { ...analysis, estimate });
        const draftMatches = renderedDraft === JSON.stringify({ ...authored, cost_estimate: undefined });
        if (renderedDraft === undefined) rememberDraft();
        // A check can start while the earlier draft is visible. Only a quote
        // change can share the draft's check revision.
        if (!draftMatches) {
          turnRevision = advanceRevision();
          clearReviewInspection();
        }
        authoredSpecRef.current = spec;
        syncSpec(spec);
        setValidationSummary(analysis.validation ?? (draftMatches ? streamValidation : undefined) ?? null);
        setLoadingStage("done");

        const verb = isModify ? "Modified" : "Designed";
        const subtotal = spec.cost_estimate?.omitted_transfer_connections?.length;
        const cost = !spec.cost_estimate || spec.cost_estimate.unpriced_components?.length
          ? " Total cost unknown."
          : ` ${subtotal ? "Priced subtotal" : "Estimated cost"}: $${spec.cost_estimate.monthly_total.toFixed(2)}/mo.`;
        setMessages((prev) => [
          ...prev,
          {
            role: "assistant",
            content: `${verb} **${spec.name}** with ${spec.components.length} components on ${spec.provider.toUpperCase()}.${cost}`,
            spec,
            suggestions: pickSuggestions(spec),
          },
        ]);
        selectTab("diagram");
      } catch (err) {
        if (turnRevision !== revisionRef.current) return;
        if (renderedDraft !== undefined) {
          turnRevision = advanceRevision();
          clearReviewInspection();
          authoredSpecRef.current = previousAuthored;
          syncSpec(previousSpec);
          setValidationSummary(validationSummary);
        }
        if (controller.signal.aborted) {
          setMessages((prev) => [...prev, { role: "assistant", content: "Stopped.", isError: true }]);
        } else if (err instanceof ArchitectureKeyRequired) {
          setMobilePane("chat");
          setPendingTurn({ ...turn, streaming, revision: turnRevision });
        } else {
          const text = err instanceof Error ? err.message : "Unknown error";
          setMessages((prev) => [...prev, { role: "assistant", content: `Error: ${text}`, isError: true }]);
          notify(text);
        }
      } finally {
        if (turnRevision === revisionRef.current) {
          abortRef.current = null;
          setLoadingStage("idle");
          inputRef.current?.focus();
        }
      }
    },
    [advanceRevision, beginRevision, clearReviewInspection, generationConfigured, notify, rememberDraft, selectTab, syncSpec, validationSummary],
  );

  const runTurn = useCallback((instruction: string) => {
    if (abortRef.current || pendingTurn || !generationConfigured) return;
    const spec = currentSpecRef.current;
    const path = spec ? "modify" : "design";
    const payload = spec ? { spec, instruction } : { description: instruction };
    setMessages((prev) => [...prev, { role: "user", content: instruction }]);
    void runArchitecture({ path, instruction, body: JSON.stringify(payload), streaming: true });
  }, [generationConfigured, pendingTurn, runArchitecture]);

  function submitArchitectureKey(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const key = keyDraft.trim();
    if (!key || !pendingTurn || !generationConfigured || abortRef.current ||
        !isRevisionCurrent(pendingTurn.revision)) return;
    saveApiKey(key);
    void runArchitecture(pendingTurn);
  }

  const sendMessage = useCallback(() => {
    const text = input.trim();
    if (!text || busy || !generationConfigured || pendingTurn) return;
    setInput("");
    runTurn(text);
  }, [busy, generationConfigured, input, pendingTurn, runTurn]);

  const stopGeneration = useCallback(() => {
    abortRef.current?.abort();
  }, []);

  const resetSession = useCallback(() => {
    beginRevision();
    setConfirmReset(false);
    syncSpec(null);
    authoredSpecRef.current = null;
    syncFileName("");
    setBaselineSpec(null);
    setBaselineName("");
    setInspection(null);
    setReturnToFinding(null);
    setLoadError(null);
    undoHistory.current = [];
    setMessages([]);
    setLastUsage(null);
    setVisited(new Set<TabKey>(["diagram"]));
    setActiveTab("diagram");
    setMobilePane("chat");
    inputRef.current?.focus();
  }, [beginRevision, syncFileName, syncSpec]);

  const handleDownload = useCallback(
    async (format: string) => {
      const spec = currentSpecRef.current;
      const requestedRevision = revisionRef.current;
      if (!spec) return;
      try {
        const res = await postArchitecture("download", { spec, format });
        if (!res.ok) {
          const error = await parseApiError(res);
          if (isRevisionCurrent(requestedRevision)) notify(error);
          return;
        }
        const blob = await res.blob();
        if (!isRevisionCurrent(requestedRevision)) return;
        const disposition = res.headers.get("Content-Disposition") || "";
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = downloadFilename(disposition, format);
        a.click();
        URL.revokeObjectURL(url);
      } catch {
        if (isRevisionCurrent(requestedRevision)) notify("Download failed. Check that the server is still running.");
      }
    },
    [isRevisionCurrent, notify],
  );

  const commitSpec = useCallback((spec: ArchSpec, preserveSavedQuote = false) => {
    const nextRevision = beginRevision();
    const current = { ...spec, cost_estimate: undefined };
    const reviewSpec = preserveSavedQuote ? spec : current;
    authoredSpecRef.current = reviewSpec;
    syncSpec(applyFreshAnalysis(current, {}));
    setLastUsage(null);
    setAnalysisPending(true);
    setAnalysisTarget({ spec: current, reviewSpec, revision: nextRevision });
  }, [beginRevision, syncSpec]);

  const handleSpecChange = useCallback((spec: ArchSpec, preserveSavedQuote = false, fileName?: string) => {
    rememberDraft();
    if (fileName !== undefined) syncFileName(fileName);
    commitSpec(spec, preserveSavedQuote);
  }, [commitSpec, rememberDraft, syncFileName]);

  const handleDiagramChange = useCallback((spec: ArchSpec) => {
    if (hasUnsafeNumber(spec)) {
      notify(UNSAFE_ARCHITECTURE_NUMBER);
      return;
    }
    handleSpecChange(spec);
  }, [handleSpecChange, notify]);

  const handleDiagramLayout = useCallback((spec: ArchSpec) => {
    const current = currentSpecRef.current;
    if (!current || hasUnsafeNumber(spec)) return;
    const canvas = spec.metadata?.canvas;
    const authored = authoredSpecRef.current ?? current;
    rememberDraft();
    authoredSpecRef.current = { ...authored, metadata: { ...authored.metadata, canvas } };
    syncSpec({ ...current, metadata: { ...current.metadata, canvas } });
  }, [rememberDraft, syncSpec]);

  const undo = useCallback(() => {
    const previous = undoHistory.current.pop();
    if (previous) {
      clearReviewInspection();
      syncFileName(previous.fileName);
      commitSpec(previous.spec, true);
    }
  }, [clearReviewInspection, commitSpec, syncFileName]);

  const recheck = useCallback(() => {
    const displayed = currentSpecRef.current;
    if (!displayed || busy) return;
    const reviewSpec = analysisTarget?.reviewSpec ?? displayed;
    analysisAbortRef.current?.abort();
    setAnalysisPending(true);
    setAnalysisTarget({
      spec: { ...reviewSpec, cost_estimate: undefined },
      reviewSpec,
      revision: revisionRef.current,
      fallback: displayed,
    });
  }, [analysisTarget, busy]);

  const closeReviewInspection = useCallback(() => {
    if (!inspection) return;
    setReturnToFinding(inspection);
    setInspection(null);
  }, [inspection]);

  const removeBaseline = useCallback(() => {
    if (openRequestRef.current?.target === "baseline") {
      openRequestRef.current.controller.abort();
      openRequestRef.current = null;
      setOpening(false);
    }
    clearReviewInspection();
    setBaselineSpec(null);
    setBaselineName("");
  }, [clearReviewInspection]);

  const openSpec = useCallback(async (file?: File, target: "current" | "baseline" = "current") => {
    openRequestRef.current?.controller.abort();
    const controller = new AbortController();
    openRequestRef.current = { controller, target };
    setOpening(true);
    setLoadError(null);
    try {
      let result: Response;
      if (file) {
        const extension = file.name.split(".").pop()?.toLowerCase();
        if (extension !== "json" && extension !== "yaml" && extension !== "yml") {
          throw new Error("Choose a .yaml, .yml or .json architecture file.");
        }
        if (file.size > MAX_FILE_BYTES) throw new Error("Architecture files must be at most 256 KiB.");
        const document = await file.text();
        result = await postArchitecture(
          "spec/open", { document, format: extension === "json" ? "json" : "yaml" }, controller.signal,
        );
      } else {
        result = await fetch(`${API_BASE}/spec/example`, { signal: controller.signal });
      }
      if (!result.ok) throw new Error(await parseApiError(result));
      const { spec } = await result.json() as { spec: ArchSpec };
      if (controller.signal.aborted) return;
      if (hasUnsafeNumber(spec)) throw new Error(UNSAFE_ARCHITECTURE_NUMBER);
      if (target === "baseline") {
        clearReviewInspection();
        setBaselineSpec(spec);
        setBaselineName(file?.name ?? spec.name);
      } else {
        clearReviewInspection();
        handleSpecChange(spec, true, file?.name ?? "");
        selectTab("diagram");
        tabRefs.current.diagram?.focus();
      }
    } catch (error) {
      if (!controller.signal.aborted) setLoadError(error instanceof Error ? error.message : "Could not open architecture.");
    } finally {
      if (openRequestRef.current?.controller === controller) {
        openRequestRef.current = null;
        setOpening(false);
      }
    }
  }, [clearReviewInspection, handleSpecChange, selectTab]);

  // Arrow-key roving focus across the tab list, per the WAI-ARIA tabs pattern.
  const onTabKeyDown = useCallback(
    (event: React.KeyboardEvent, index: number) => {
      const keys: Record<string, number> = {
        ArrowRight: index + 1,
        ArrowLeft: index - 1,
        Home: 0,
        End: TABS.length - 1,
      };
      const target = keys[event.key];
      if (target === undefined) return;
      event.preventDefault();
      const next = TABS[(target + TABS.length) % TABS.length];
      selectTab(next.key);
      tabRefs.current[next.key]?.focus();
    },
    [selectTab],
  );

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const meta = event.metaKey || event.ctrlKey;
      if (
        meta && !event.shiftKey && event.key.toLowerCase() === "z" &&
        !(event.target instanceof HTMLElement && event.target.closest("input, textarea, [contenteditable]")) &&
        undoHistory.current.length > 0
      ) {
        event.preventDefault();
        undo();
        return;
      }
      if (meta && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setMobilePane("chat");
        inputRef.current?.focus();
        return;
      }
      if (meta && /^[1-9]$/.test(event.key)) {
        event.preventDefault();
        selectTab(TABS[Number(event.key) - 1].key);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [selectTab, undo]);

  const specRecord = currentSpec as unknown as Record<string, unknown>;
  const reviewSpecRecord = (analysisTarget?.reviewSpec ?? currentSpec) as unknown as Record<string, unknown>;
  const reviewActive = activeTab === "review" && currentSpec !== null;
  const inspectingDiagram = Boolean(inspection?.component || inspection?.edgeId);
  const showReviewDiagram = reviewActive && (!inspection || inspectingDiagram);

  const panelPlaceholder = (label: string) => (
    <EmptyState
      icon="layers"
      title={`No architecture yet, so ${label} has nothing to work on.`}
      hint="Open an architecture file, start with the example, or describe a new system."
      action={{
        label: "Open an architecture",
        onClick: () => currentFileRef.current?.click(),
      }}
    />
  );

  return (
    <div className="app">
      <a className="skip-link" href="#workspace">
        Skip to workspace
      </a>

      <aside className={`sidebar app__pane${mobilePane === "chat" ? " app__pane--active" : ""}`}>
        <div className="sidebar__header">
          <div className="brand">
            <Icon className="brand__mark" name="cloud" size={22} strokeWidth={1.7} />
            <div>
              <h1 className="brand__name">Cloudwright</h1>
              <p className="brand__tagline">Architecture Intelligence</p>
            </div>
          </div>
          <button
            className="btn btn--ghost btn--icon"
            onClick={toggleTheme}
            aria-label={theme === "dark" ? "Switch to light theme" : "Switch to dark theme"}
            title={theme === "dark" ? "Switch to light theme" : "Switch to dark theme"}
          >
            <Icon name={theme === "dark" ? "sun" : "moon"} size={16} />
          </button>
          {currentSpec && (
            <button className="btn btn--sm" onClick={() => setConfirmReset(true)}>
              New
            </button>
          )}
        </div>

        <div className="editor-file-actions">
          <button className="btn btn--sm" onClick={() => currentFileRef.current?.click()} disabled={opening}>
            Open file
          </button>
          <button className="btn btn--sm" onClick={() => void openSpec()} disabled={opening}>
            Open example
          </button>
          <input
            ref={currentFileRef}
            aria-label="Current architecture file"
            type="file"
            accept=".json,.yaml,.yml"
            hidden
            onChange={(event) => {
              const file = event.currentTarget.files?.[0];
              event.currentTarget.value = "";
              if (file) void openSpec(file);
            }}
          />
        </div>
        {loadError && <p className="editor-file-message" role="alert">{loadError}</p>}

        <div className="chat">
          {messages.length === 0 && (
            <div className="empty">
              {generationConfigured ? (
                <>
                  <p className="empty__title">Describe your cloud architecture</p>
                  <button
                    className="chip"
                    onClick={() => {
                      setInput(EXAMPLE_PROMPT);
                      inputRef.current?.focus();
                    }}
                  >
                    {EXAMPLE_PROMPT}
                  </button>
                </>
              ) : generationConfigured === false && (
                <p className="empty__hint">Prompt-based design requires a configured model key.</p>
              )}
            </div>
          )}

          {messages.map((msg, i) => (
            <div className="msg-group" key={i}>
              <div
                data-testid={msg.role === "user" ? "msg-user" : "msg-assistant"}
                className={`msg msg--${msg.isError ? "error" : msg.role}`}
              >
                {renderMarkdown(msg.content)}
              </div>
              {msg.role === "assistant" && msg.spec && msg.suggestions && msg.suggestions.length > 0 && (
                <div className="suggestions">
                  {msg.suggestions.map((s) => (
                    <button
                      key={s}
                      className="chip"
                      disabled={busy}
                      onClick={() => {
                        setInput(s);
                        inputRef.current?.focus();
                      }}
                    >
                      {s}
                    </button>
                  ))}
                </div>
              )}
            </div>
          ))}

          <div className="status-row" role="status" aria-live="polite">
            {busy && (
              <>
                <span className="spinner" />
                {STAGE_TEXT[loadingStage as Exclude<LoadingStage, "idle">]}
              </>
            )}
          </div>
          <div ref={chatEndRef} />
        </div>

        <div className="composer">
          {generationProbeFailed && (
            <div className="composer__hint" role="status">
              <span>Model availability is unknown.</span>
              <button className="btn btn--sm" onClick={retryGenerationProbe}>Retry model check</button>
            </div>
          )}
          {pendingTurn && (
            <form onSubmit={submitArchitectureKey}>
              <p id="design-key-error" className="callout callout--danger" role="alert">
                This server requires its API key.
              </p>
              <label className="field-label" htmlFor="design-api-key">Server API key</label>
              <input
                ref={keyInputRef}
                id="design-api-key"
                className="field"
                type="password"
                autoComplete="off"
                aria-describedby="design-key-error"
                value={keyDraft}
                onChange={(event) => setKeyDraft(event.target.value)}
                required
              />
              <div className="composer__hint">
                <button className="btn btn--primary btn--sm" type="submit" disabled={!keyDraft.trim()}>
                  {pendingTurn.path === "design" ? "Retry design" : "Retry modification"}
                </button>
                <button className="btn btn--sm" type="button" onClick={() => {
                  setInput(pendingTurn.instruction);
                  setPendingTurn(null);
                  setKeyDraft("");
                  requestAnimationFrame(() => inputRef.current?.focus());
                }}>
                  Edit request
                </button>
              </div>
            </form>
          )}
          <div className="composer__box">
            <textarea
              ref={inputRef}
              className="composer__input"
              rows={1}
              value={input}
              disabled={!generationConfigured || pendingTurn !== null}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                // isComposing guard: an input method confirming a candidate also fires Enter.
                if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  sendMessage();
                }
              }}
              placeholder="Describe your architecture..."
              aria-label="Describe your architecture"
            />
            {busy ? (
              <button className="btn btn--sm" onClick={stopGeneration}>
                <Icon name="stop" size={13} />
                Stop
              </button>
            ) : (
              <button className="btn btn--primary btn--sm" onClick={sendMessage} disabled={!generationConfigured || !input.trim() || pendingTurn !== null}>
                <Icon name="send" size={13} />
                Send
              </button>
            )}
          </div>
          {generationConfigured && <div className="composer__hint">
            <span>
              <kbd>Enter</kbd> sends, <kbd>Shift</kbd>+<kbd>Enter</kbd> adds a line
            </span>
            <span>
              <kbd>{navigator.platform.includes("Mac") ? "Cmd" : "Ctrl"}</kbd>+<kbd>K</kbd> focuses
            </span>
          </div>}
        </div>

        <div className="pane-switch">
          <button className="btn btn--sm" aria-pressed="true" onClick={() => setMobilePane("chat")}>
            Chat
          </button>
          <button className="btn btn--sm" aria-pressed="false" onClick={() => setMobilePane("workspace")}>
            Workspace
          </button>
        </div>
      </aside>

      <main
        id="workspace"
        className={`workspace app__pane${mobilePane === "workspace" ? " app__pane--active" : ""}`}
      >
        <div className="workspace__header">
          <div className="tabs" role="tablist" aria-label="Workspace views">
            {TABS.map((tab, index) => (
              <button
                key={tab.key}
                ref={(node) => { tabRefs.current[tab.key] = node; }}
                className="tab"
                role="tab"
                id={`tab-${tab.key}`}
                aria-selected={activeTab === tab.key}
                aria-controls={`panel-${tab.key}`}
                tabIndex={activeTab === tab.key ? 0 : -1}
                onClick={() => selectTab(tab.key)}
                onKeyDown={(event) => onTabKeyDown(event, index)}
              >
                {tab.key}
              </button>
            ))}
          </div>
        </div>

        <SummaryBar
          spec={currentSpec}
          onDownloadTerraform={currentSpec ? () => handleDownload("terraform") : undefined}
          onDownloadYaml={currentSpec ? () => handleDownload("yaml") : undefined}
          onUndo={undoHistory.current.length > 0 ? undo : undefined}
          onRecheck={recheck}
          validationSummary={validationSummary}
          usage={lastUsage}
        />
        {pricingRefreshFailed && (
          <p className="editor-file-message" role="status">
            {currentSpec?.cost_estimate ? "Pricing refresh failed. Showing the last estimate." : "Pricing refresh failed."}
          </p>
        )}

        <div className={[
          "panel-host",
          reviewActive ? "panel-host--review" : "",
          showReviewDiagram ? "panel-host--review-diagram" : "",
          reviewActive && inspectingDiagram ? "panel-host--inspecting" : "",
          reviewActive && inspection?.component ? "panel-host--inspecting-component" : "",
        ].join(" ")}>
          {visited.has("diagram") && (
            <section
              className="panel panel--diagram"
              id="panel-diagram"
              role={showReviewDiagram ? "region" : "tabpanel"}
              aria-labelledby={showReviewDiagram ? undefined : "tab-diagram"}
              aria-label={showReviewDiagram ? "Architecture under review" : undefined}
              hidden={activeTab !== "diagram" && !showReviewDiagram}
              style={{ overflow: "hidden" }}
            >
              {currentSpec ? (
                <div className="diagram">
                  <ArchitectureDiagram
                    spec={currentSpec}
                    revision={revision}
                    isRevisionCurrent={isRevisionCurrent}
                    onSpecChange={handleDiagramChange}
                    onLayoutChange={handleDiagramLayout}
                    reviewMode={showReviewDiagram}
                    reviewComponent={reviewActive ? inspection?.component ?? undefined : undefined}
                    reviewEdge={reviewActive ? inspection?.edgeId : undefined}
                    onCloseReview={reviewActive ? closeReviewInspection : undefined}
                  />
                  {busy && (
                    <div className="canvas-status">
                      <span className="dot-pulse" />
                      {STAGE_TEXT[loadingStage as Exclude<LoadingStage, "idle">]}
                    </div>
                  )}
                </div>
              ) : (
                <EmptyState
                  icon="grid"
                  title="Open an architecture to edit its diagram."
                  hint="Start with the editable three-tier web application."
                  action={{
                    label: "Open editable example",
                    onClick: () => void openSpec(),
                  }}
                />
              )}
            </section>
          )}

          {visited.has("cost") && (
            <section className="panel" id="panel-cost" role="tabpanel" aria-labelledby="tab-cost" hidden={activeTab !== "cost"}>
              {currentSpec ? (
                currentSpec.cost_estimate ? <CostTable estimate={currentSpec.cost_estimate} /> : (
                  <EmptyState
                    icon="layers"
                    title={analysisPending || busy ? "Estimating cost..." : "Cost estimate unavailable"}
                    hint={catalogReady === false ? "The pricing catalog is unavailable." : undefined}
                  />
                )
              ) : panelPlaceholder("the cost breakdown")}
              <BillingReconciliation apiBase={API_BASE} />
              <InferencePanel apiBase={API_BASE} />
            </section>
          )}

          {visited.has("validate") && (
            <section className="panel" id="panel-validate" role="tabpanel" aria-labelledby="tab-validate" hidden={activeTab !== "validate"}>
              {currentSpec ? <ValidationPanel key={revision} spec={specRecord} apiBase={API_BASE} /> : panelPlaceholder("validation")}
            </section>
          )}

          {visited.has("compliance") && (
            <section className="panel" id="panel-compliance" role="tabpanel" aria-labelledby="tab-compliance" hidden={activeTab !== "compliance"}>
              {currentSpec ? <CompliancePanel spec={specRecord} apiBase={API_BASE} revision={revision} /> : panelPlaceholder("the control mapping")}
            </section>
          )}

          {visited.has("plan") && (
            <section className="panel" id="panel-plan" role="tabpanel" aria-labelledby="tab-plan" hidden={activeTab !== "plan"}>
              {currentSpec ? <PlanPanel spec={specRecord} apiBase={API_BASE} revision={revision} /> : panelPlaceholder("the deploy check")}
            </section>
          )}

          {visited.has("migration") && (
            <section className="panel" id="panel-migration" role="tabpanel" aria-labelledby="tab-migration" hidden={activeTab !== "migration"}>
              <MigrationPanel apiBase={API_BASE} />
            </section>
          )}

          {visited.has("history") && (
            <section className="panel" id="panel-history" role="tabpanel" aria-labelledby="tab-history" hidden={activeTab !== "history"}>
              <HistoryPanel apiBase={API_BASE} />
            </section>
          )}

          {visited.has("review") && (
            <section className="panel" id="panel-review" role="tabpanel" aria-labelledby="tab-review" hidden={activeTab !== "review"}>
              {currentSpec ? (
                <>
                  <div className="editor-file-actions">
                    <button className="btn btn--sm" onClick={() => currentFileRef.current?.click()} disabled={opening}>
                      Open current file
                    </button>
                    <button className="btn btn--sm" onClick={() => baselineFileRef.current?.click()} disabled={opening}>
                      Open baseline file
                    </button>
                    {baselineSpec && (
                      <button className="btn btn--sm" onClick={removeBaseline}>
                        Remove baseline
                      </button>
                    )}
                    <span aria-live="polite">{baselineSpec ? `Baseline: ${baselineName}` : "No baseline selected"}</span>
                    <input
                      ref={baselineFileRef}
                      aria-label="Baseline architecture file"
                      type="file"
                      accept=".json,.yaml,.yml"
                      hidden
                      onChange={(event) => {
                        const file = event.currentTarget.files?.[0];
                        event.currentTarget.value = "";
                        if (file) void openSpec(file, "baseline");
                      }}
                    />
                  </div>
                  <div className="review-current-file" aria-live="polite">
                    Current: {currentFileName || currentSpec.name}
                  </div>
                  {loadError && mobilePane === "workspace" && (
                    <p className="editor-file-message" role="alert">{loadError}</p>
                  )}
                  <CorrectionPanel
                    spec={reviewSpecRecord}
                    baseline={baselineSpec as unknown as Record<string, unknown> | null}
                    apiBase={API_BASE}
                    revision={revision}
                  />
                  <ReviewPanel
                    spec={specRecord}
                    pairedHead={reviewSpecRecord}
                    baseline={baselineSpec as unknown as Record<string, unknown> | null}
                    apiBase={API_BASE}
                    revision={revision}
                    disabled={activeTab !== "review" || busy || (!baselineSpec && analysisPending)}
                    inspection={inspection}
                    onInspect={setInspection}
                    onCloseInspection={closeReviewInspection}
                    onClearInspection={clearReviewInspection}
                    returnToFinding={returnToFinding}
                    onRestoredFocus={() => setReturnToFinding(null)}
                  />
                </>
              ) : panelPlaceholder("the review")}
            </section>
          )}

          {visited.has("export") && (
            <section className="panel" id="panel-export" role="tabpanel" aria-labelledby="tab-export" hidden={activeTab !== "export"}>
              {currentSpec ? <ExportPanel key={revision} spec={specRecord} apiBase={API_BASE} /> : panelPlaceholder("export")}
            </section>
          )}

          {visited.has("spec") && (
            <section className="panel" id="panel-spec" role="tabpanel" aria-labelledby="tab-spec" hidden={activeTab !== "spec"}>
              <CalmImportPanel apiBase={API_BASE} onOpen={(spec, filename) => {
                setInspection(null);
                setReturnToFinding(null);
                handleSpecChange(spec as unknown as ArchSpec, false, filename);
                selectTab("diagram");
              }} />
              {currentSpec
                ? <SpecPanel spec={currentSpec as ArchSpec & { boundaries?: { id: string; kind: string; label?: string; component_ids: string[] }[] }} apiBase={API_BASE} />
                : panelPlaceholder("the spec view")}
            </section>
          )}

          {visited.has("modify") && (
            <section className="panel" id="panel-modify" role="tabpanel" aria-labelledby="tab-modify" hidden={activeTab !== "modify"}>
              {currentSpec ? (
                <div className="panel__body">
                  <h2 className="panel__title">Change this architecture in one sentence</h2>
                  <p className="panel__lede">
                    {generationConfigured === true ? "Cost and validation refresh after each change." :
                      generationConfigured === false ? "Prompt-based changes require a configured model key. You can edit directly in the diagram." :
                        generationProbeFailed ? "Model availability is unknown." : "Checking model availability…"}
                  </p>
                  {generationProbeFailed && <button className="btn btn--sm" onClick={retryGenerationProbe}>Retry model check</button>}
                  <div style={{ display: "flex", gap: "var(--space-2)", maxWidth: 640 }}>
                    <input
                      className="field"
                      value={modifyInput}
                      aria-label="Modification instruction"
                      disabled={busy || !generationConfigured || pendingTurn !== null}
                      onChange={(e) => setModifyInput(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key !== "Enter" || e.nativeEvent.isComposing) return;
                        const instruction = modifyInput.trim();
                        if (!instruction || busy) return;
                        setModifyInput("");
                        runTurn(instruction);
                      }}
                      placeholder="e.g. Add a Redis cache between web and database"
                    />
                    <button
                      className="btn btn--primary"
                      disabled={busy || !generationConfigured || !modifyInput.trim() || pendingTurn !== null}
                      onClick={() => {
                        const instruction = modifyInput.trim();
                        if (!instruction) return;
                        setModifyInput("");
                        runTurn(instruction);
                      }}
                    >
                      Apply
                    </button>
                  </div>
                  <div className="status-row" role="status" aria-live="polite">
                    {busy && (
                      <>
                        <span className="spinner" />
                        {STAGE_TEXT[loadingStage as Exclude<LoadingStage, "idle">]}
                      </>
                    )}
                  </div>
                </div>
              ) : (
                panelPlaceholder("modification")
              )}
            </section>
          )}
        </div>

        <div className="pane-switch">
          <button className="btn btn--sm" aria-pressed="false" onClick={() => setMobilePane("chat")}>
            Chat
          </button>
          <button className="btn btn--sm" aria-pressed="true" onClick={() => setMobilePane("workspace")}>
            Workspace
          </button>
        </div>
      </main>

      <ConfirmDialog
        open={confirmReset}
        title="Discard this session?"
        body="The current architecture, the chat history and every panel result are cleared."
        confirmLabel="Discard and start fresh"
        destructive
        onConfirm={resetSession}
        onCancel={() => setConfirmReset(false)}
      />
    </div>
  );
}

export default App;
