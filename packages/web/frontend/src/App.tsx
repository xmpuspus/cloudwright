import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import ArchitectureDiagram from "./components/ArchitectureDiagram";
import CalmImportPanel from "./components/CalmImportPanel";
import { BillingReconciliation } from "./components/BillingReconciliation";
import CostTable from "./components/CostTable";
import { InferencePanel } from "./components/InferencePanel";
import SummaryBar from "./components/SummaryBar";
import ValidationPanel from "./components/ValidationPanel";
import CompliancePanel from "./components/CompliancePanel";
import PlanPanel from "./components/PlanPanel";
import ReviewPanel from "./components/ReviewPanel";
import MigrationPanel from "./components/MigrationPanel";
import HistoryPanel, { historyLink } from "./components/HistoryPanel";
import ExportPanel from "./components/ExportPanel";
import SpecPanel from "./components/SpecPanel";
import ConfirmDialog from "./components/ConfirmDialog";
import FileButton from "./components/FileButton";
import EmptyState from "./components/EmptyState";
import Icon, { type IconName } from "./components/Icon";
import { parseApiError } from "./lib/apiError";
import { openSpec, OpenNeedsKey } from "./lib/openSpec";
import { isSubtotal } from "./lib/price";
import { pricingOptions } from "./lib/pricingOptions";
import { fetchWithApiKey, savedApiKey, saveApiKey, UNSENDABLE_KEY_MESSAGE } from "./lib/sessionApiKey";
import { useTheme } from "./lib/theme";
import { useToast } from "./lib/toast";
import { withoutLayout } from "./lib/withoutLayout";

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
  yaml?: string;
  suggestions?: string[];
}

type LoadingStage = "idle" | "generating" | "modifying" | "costing" | "done";
type TabKey =
  | "diagram" | "cost" | "validate" | "compliance"
  | "plan" | "migration" | "review" | "history" | "export" | "spec" | "modify";

const API_BASE = "/api";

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
const needsModelKey = (name: string) =>
  `Design from a description needs a model key. Set ${name} on the server, then restart it.`;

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

function postArchitecture(path: string, payload: object, signal?: AbortSignal): Promise<Response> {
  return fetchWithApiKey(`${API_BASE}/${path}`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload), signal,
  });
}

/** What the user asked for. It holds no spec, so a retry cannot send an old canvas. */
interface ArchitectureTurn {
  instruction: string;
  path: "design" | "modify";
  streaming: boolean;
}

class ArchitectureKeyRequired extends Error {}

async function checkArchitectureResponse(response: Response) {
  if (response.status === 401) throw new ArchitectureKeyRequired();
  if (!response.ok) throw new Error(await parseApiError(response));
}

async function enrichSpec(
  rawSpec: ArchSpec,
  setValidationSummary: (v: { passed: number; total: number } | null) => void,
  signal?: AbortSignal,
  setPriceError?: (message: string) => void,
): Promise<ArchSpec> {
  let spec = rawSpec;
  const [costResult, valResult] = await Promise.all([
    postArchitecture("cost", { spec, require_known: true, ...pricingOptions(spec.metadata) }, signal).then(async (r) => {
      if (r.ok) return r.json();
      setPriceError?.(await parseApiError(r));
      return null;
    }).catch(() => null),
    postArchitecture("validate", { spec, compliance: [], well_architected: true }, signal)
      .then(r => r.ok ? r.json() : null).catch(() => null),
  ]);

  if (costResult?.estimate) {
    spec = { ...spec, cost_estimate: costResult.estimate };
  }
  if (valResult?.results?.length > 0) {
    const checks = valResult.results[0].checks || [];
    const passed = checks.filter((c: { passed: boolean }) => c.passed).length;
    setValidationSummary({ passed, total: checks.length });
  }
  return spec;
}

/** A node drag does not move the canvas revision, so a later result keeps the layout on screen. */
function keepLayout(next: ArchSpec) {
  return (shown: ArchSpec | null): ArchSpec => ({ ...next, metadata: shown?.metadata });
}

interface StreamCallbacks {
  onStart: () => void;
  onStage: (stage: string, message?: string) => void;
  onSpec: (spec: ArchSpec, yaml: string) => void;
  onCost: (estimate: CostEstimate | null) => void;
  onValidation: (passed: number | null, total: number | null) => void;
  onDone: (spec: ArchSpec, yaml: string) => void;
  onUsage?: (usage: UsageInfo) => void;
}

/** Reads the SSE stream. The server runs the model once a stream starts, so `onStart` tells
 *  the caller that a second request would pay for the model again. A dropped connection ends
 *  the read like a short stream. A server `error` event throws its message. */
async function streamDesignOrModify(
  path: ArchitectureTurn["path"],
  payload: object,
  callbacks: StreamCallbacks,
  signal?: AbortSignal,
) {
  const response = await postArchitecture(`${path}/stream`, payload, signal);
  // A gateway can give up while the server still runs the model.
  if (response.status === 502 || response.status === 504) callbacks.onStart();
  await checkArchitectureResponse(response);

  const reader = response.body?.getReader();
  if (!reader) throw new Error("Streaming is not available in this browser.");
  callbacks.onStart();

  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read().catch((err) => {
      if (signal?.aborted) throw err;
      return { done: true, value: undefined };
    });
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
        case "costing":
        case "validating":
          callbacks.onStage(event.stage as string, event.message as string | undefined);
          break;
        case "generated":
        case "modified":
          callbacks.onSpec(event.spec as ArchSpec, event.yaml as string);
          if (event.usage && callbacks.onUsage) callbacks.onUsage(event.usage as UsageInfo);
          break;
        case "costed":
          callbacks.onCost(event.cost_estimate as CostEstimate | null);
          break;
        case "validated":
          callbacks.onValidation(event.passed as number | null, event.total as number | null);
          break;
        case "done":
          callbacks.onDone(event.spec as ArchSpec, event.yaml as string);
          if (event.usage && callbacks.onUsage) callbacks.onUsage(event.usage as UsageInfo);
          break;
        case "error":
          throw new Error((event.message as string) || "The server reported an error.");
      }
    }
  }
}

function App() {
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [loadingStage, setLoadingStage] = useState<LoadingStage>("idle");
  const [currentSpec, setCurrentSpec] = useState<ArchSpec | null>(null);
  const [activeTab, setActiveTab] = useState<TabKey>(() => historyLink().digest ? "history" : "diagram");
  const [visited, setVisited] = useState<Set<TabKey>>(() => new Set<TabKey>(["diagram", activeTab]));
  const [mobilePane, setMobilePane] = useState<"chat" | "workspace">(() => activeTab === "history" ? "workspace" : "chat");
  const [confirmReset, setConfirmReset] = useState(false);
  const [pendingTurn, setPendingTurn] = useState<ArchitectureTurn | null>(null);
  const [keyDraft, setKeyDraft] = useState("");
  const [keyError, setKeyError] = useState<string | null>(null);

  const [modifyInput, setModifyInput] = useState("");
  const [validationSummary, setValidationSummary] = useState<{ passed: number; total: number } | null>(null);
  const [lastUsage, setLastUsage] = useState<UsageInfo | null>(null);
  const [generationReady, setGenerationReady] = useState(true);
  const [missingKey, setMissingKey] = useState("ANTHROPIC_API_KEY or OPENAI_API_KEY");
  const [priceError, setPriceError] = useState("");
  const [announcement, setAnnouncement] = useState("");
  const [analyzing, setAnalyzing] = useState(false);
  const [openError, setOpenError] = useState<string | null>(null);
  const [lockedOpen, setLockedOpen] = useState<{ file?: File } | null>(null);
  const [openKey, setOpenKey] = useState("");
  const [focusNode, setFocusNode] = useState<string | null>(null);
  const [focusCount, setFocusCount] = useState(0);
  const [edgeFocus, setEdgeFocus] = useState<{ id: string; designKey: string } | null>(null);

  const inputRef = useRef<HTMLTextAreaElement>(null);
  const keyInputRef = useRef<HTMLInputElement>(null);
  const chatEndRef = useRef<HTMLDivElement>(null);
  const tabRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const abortRef = useRef<AbortController | null>(null);
  // Moves on every canvas write that is not a cost refresh, so an older refresh can tell it is late.
  const canvasRevision = useRef(0);
  // True once the design of the running turn is on the canvas.
  const newDesignShown = useRef(false);
  const analysisRef = useRef<AbortController | null>(null);
  const openRef = useRef<AbortController | null>(null);
  const undoStack = useRef<ArchSpec[]>([]);

  const { theme, toggleTheme } = useTheme();
  const { notify } = useToast();

  const busy = loadingStage !== "idle";

  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages, loadingStage]);

  useEffect(() => {
    if (pendingTurn) keyInputRef.current?.focus();
  }, [pendingTurn]);

  useEffect(() => {
    // A server without a model key answers 503, and its body still says what it can do.
    fetch(`${API_BASE}/health`)
      .then((response) => response.json())
      .then((body) => {
        if (body?.capabilities?.generation_configured === false) setGenerationReady(false);
        if (body?.missing_key) setMissingKey(body.missing_key);
      })
      .catch(() => undefined);
  }, []);

  const selectTab = useCallback((key: TabKey) => {
    setActiveTab(key);
    setVisited((seen) => (seen.has(key) ? seen : new Set(seen).add(key)));
    setMobilePane("workspace");
  }, []);

  // Grow the composer with its content, up to the CSS max-height.
  useEffect(() => {
    const node = inputRef.current;
    if (!node) return;
    node.style.height = "auto";
    node.style.height = `${Math.min(node.scrollHeight, 168)}px`;
  }, [input]);

  // Releases the turn in flight. It may write nothing afterwards.
  const dropTurn = useCallback(() => {
    const dropped = abortRef.current;
    abortRef.current = null;
    dropped?.abort();
    setLoadingStage("idle");
    return dropped !== null;
  }, []);

  const runArchitecture = useCallback(
    async (turn: ArchitectureTurn, spec: ArchSpec | null) => {
      if (abortRef.current) return;
      const isModify = turn.path === "modify";
      const payload = isModify ? { spec, instruction: turn.instruction } : { description: turn.instruction };
      const controller = new AbortController();
      abortRef.current = controller;
      const owns = () => abortRef.current === controller;
      const sentKey = savedApiKey();
      newDesignShown.current = false;
      openRef.current?.abort();
      const showSpec = (next: React.SetStateAction<ArchSpec | null>) => {
        canvasRevision.current += 1;
        if (spec && !newDesignShown.current) undoStack.current = [...undoStack.current.slice(-49), spec];
        newDesignShown.current = true;
        setCurrentSpec(next);
      };
      setPendingTurn(null);
      setLoadingStage(isModify ? "modifying" : "generating");

      let finalSpec: ArchSpec | null = null;
      let finalYaml = "";
      let streaming = turn.streaming;
      let started = false;
      let checked = false;
      // The server copies the old estimate onto a changed design.
      const unpriced = (next: ArchSpec) => (isModify ? { ...next, cost_estimate: undefined } : next);
      const showScore = (summary: { passed: number; total: number } | null) => {
        if (owns()) setValidationSummary(summary);
      };

      const callbacks: StreamCallbacks = {
        onStart: () => {
          started = true;
        },
        onStage: (stage) => {
          if (stage === "generating") setLoadingStage(isModify ? "modifying" : "generating");
          else if (stage === "costing" || stage === "validating") setLoadingStage("costing");
        },
        onSpec: (spec, yaml) => {
          // Early render, so the diagram appears before pricing finishes.
          finalSpec = unpriced(spec);
          showSpec(finalSpec);
          setValidationSummary(null);
          finalYaml = yaml;
          setLoadingStage("costing");
        },
        onCost: (estimate) => {
          if (estimate && finalSpec) {
            finalSpec = { ...finalSpec, cost_estimate: estimate };
            showSpec(keepLayout(finalSpec));
          }
        },
        onValidation: (passed, total) => {
          if (passed === null) return;
          checked = true;
          setValidationSummary({ passed, total: total ?? 0 });
        },
        onDone: (spec, yaml) => {
          showSpec(finalSpec ? keepLayout(spec) : spec);
          finalSpec = spec;
          finalYaml = yaml;
          setLoadingStage("done");
        },
        onUsage: (usage) => setLastUsage(usage),
      };

      try {
        if (streaming) {
          try {
            await streamDesignOrModify(turn.path, payload, callbacks, controller.signal);
          } catch (err) {
            if (controller.signal.aborted || err instanceof ArchitectureKeyRequired || started) throw err;
            streaming = false;
          }
        }

        if (!streaming) {
          setLoadingStage(isModify ? "modifying" : "generating");
          const res = await postArchitecture(turn.path, payload, controller.signal);
          await checkArchitectureResponse(res);
          const data = await res.json();
          finalYaml = data.yaml;
          if (data.usage) setLastUsage(data.usage as UsageInfo);

          setLoadingStage("costing");
          setValidationSummary(null);
          finalSpec = await enrichSpec(unpriced(data.spec as ArchSpec), showScore, controller.signal);
          // enrichSpec swallows the abort, so a dropped turn gets this far.
          if (!owns()) return;
          showSpec(finalSpec);
          setLoadingStage("done");
        }

        // A change stream sends no check result, and a stream can stop before the price.
        const arrived = finalSpec as ArchSpec | null;
        if (streaming && arrived && !(arrived.cost_estimate && checked)) {
          setLoadingStage("costing");
          const enriched = await enrichSpec(arrived, showScore, controller.signal);
          if (!owns()) return;
          controller.signal.throwIfAborted();
          finalSpec = enriched;
          showSpec(keepLayout(enriched));
        }

        const spec = finalSpec as ArchSpec | null;
        if (!spec) {
          throw new Error(streaming
            ? "The connection closed before the design was ready. Send the request again if you still need it."
            : "The server returned no architecture.");
        }

        const verb = isModify ? "Modified" : "Designed";
        const label = isSubtotal(spec.cost_estimate) ? "Priced subtotal" : "Estimated cost";
        const cost = spec.cost_estimate
          ? ` ${label}: $${spec.cost_estimate.monthly_total.toFixed(2)}/mo.`
          : "";
        setMessages((prev) => [
          ...prev,
          {
            role: "assistant",
            content: `${verb} **${spec.name}** with ${spec.components.length} components on ${spec.provider.toUpperCase()}.${cost}`,
            spec,
            yaml: finalYaml,
            suggestions: pickSuggestions(spec),
          },
        ]);
        selectTab("diagram");
      } catch (err) {
        if (!owns()) return;
        if (controller.signal.aborted) {
          const content = finalSpec ? "Stopped. The new design is on the canvas." : "Stopped.";
          setMessages((prev) => [...prev, { role: "assistant", content, isError: true }]);
        } else if (err instanceof ArchitectureKeyRequired) {
          setMobilePane("chat");
          setKeyDraft("");
          setKeyError(sentKey ? "The server rejected this key." : null);
          setPendingTurn({ ...turn, streaming });
        } else {
          const text = err instanceof Error ? err.message : "Unknown error";
          setMessages((prev) => [...prev, { role: "assistant", content: `Error: ${text}`, isError: true }]);
          notify(text);
        }
      } finally {
        if (owns()) {
          abortRef.current = null;
          setLoadingStage("idle");
          inputRef.current?.focus();
        }
      }
    },
    [notify, selectTab],
  );

  const runTurn = useCallback((instruction: string) => {
    if (abortRef.current || pendingTurn || !generationReady) return;
    const path = currentSpec ? "modify" : "design";
    setMessages((prev) => [...prev, { role: "user", content: instruction }]);
    void runArchitecture({ path, instruction, streaming: true }, currentSpec);
  }, [currentSpec, generationReady, pendingTurn, runArchitecture]);

  function submitArchitectureKey(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const key = keyDraft.trim();
    if (!key || !pendingTurn || abortRef.current) return;
    if (!saveApiKey(key)) {
      setKeyError(UNSENDABLE_KEY_MESSAGE);
      return;
    }
    setKeyDraft("");
    void runArchitecture(pendingTurn, currentSpec);
  }

  const sendMessage = useCallback(() => {
    const text = input.trim();
    if (!text || busy || pendingTurn || !generationReady) return;
    setInput("");
    runTurn(text);
  }, [busy, generationReady, input, pendingTurn, runTurn]);

  const stopGeneration = useCallback(() => {
    abortRef.current?.abort();
  }, []);

  const resetSession = useCallback(() => {
    dropTurn();
    canvasRevision.current += 1;
    analysisRef.current?.abort();
    openRef.current?.abort();
    undoStack.current = [];
    setOpenError(null);
    setLockedOpen(null);
    setFocusNode(null);
    setEdgeFocus(null);
    setConfirmReset(false);
    setPendingTurn(null);
    setKeyDraft("");
    setCurrentSpec(null);
    setMessages([]);
    setValidationSummary(null);
    setLastUsage(null);
    setVisited(new Set<TabKey>(["diagram"]));
    setActiveTab("diagram");
    inputRef.current?.focus();
  }, [dropTurn]);

  const handleDownload = useCallback(
    async (format: string) => {
      if (!currentSpec) return;
      try {
        const res = await postArchitecture("download", { spec: currentSpec, format });
        if (!res.ok) {
          notify(await parseApiError(res));
          return;
        }
        const blob = await res.blob();
        const disposition = res.headers.get("Content-Disposition") || "";
        const match = disposition.match(/filename=([^\s;]+)/);
        const filename = match ? match[1] : `architecture.${format === "terraform" ? "tf" : "yaml"}`;
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = filename;
        a.click();
        URL.revokeObjectURL(url);
      } catch {
        notify("Download failed. Check that the server is still running.");
      }
    },
    [currentSpec, notify],
  );

  // The design shows at once. Its price and checks follow after a short wait.
  const commitSpec = useCallback(
    (next: ArchSpec) => {
      if (dropTurn()) {
        const content = newDesignShown.current
          ? "The canvas changed, so this request stopped. The new design is already on the canvas."
          : "The canvas changed, so this request stopped. Send it again if you still need it.";
        setMessages((prev) => [...prev, { role: "assistant", content, isError: true }]);
      }
      analysisRef.current?.abort();
      const controller = new AbortController();
      analysisRef.current = controller;
      const revision = ++canvasRevision.current;
      const isCurrent = () => canvasRevision.current === revision && !controller.signal.aborted;
      // The old price belongs to the old design, also when the new price request fails.
      const unpriced = { ...next, cost_estimate: undefined };
      setCurrentSpec(unpriced);
      setValidationSummary(null);
      setPriceError("");
      setAnalyzing(true);
      window.setTimeout(async () => {
        if (!isCurrent()) return;
        try {
          const enriched = await enrichSpec(unpriced, (summary) => {
            if (isCurrent()) setValidationSummary(summary);
          }, controller.signal, (message) => {
            if (isCurrent()) setPriceError(message);
          });
          if (isCurrent()) setCurrentSpec(keepLayout(enriched));
        } catch {
          // Keep the canvas edit even if the price or check refresh fails.
        } finally {
          if (analysisRef.current === controller) setAnalyzing(false);
        }
      }, 180);
    },
    [dropTurn],
  );

  const handleSpecChange = useCallback(
    (updatedSpec: ArchSpec) => {
      if (currentSpec && withoutLayout(currentSpec) === withoutLayout(updatedSpec)) {
        // A dragged node changes no price or check, so it cancels nothing.
        setCurrentSpec(updatedSpec);
        return;
      }
      if (currentSpec) undoStack.current = [...undoStack.current.slice(-49), currentSpec];
      commitSpec(updatedSpec);
    },
    [commitSpec, currentSpec],
  );

  const undo = useCallback(() => {
    const previous = undoStack.current.pop();
    if (previous) commitSpec(previous);
  }, [commitSpec]);

  const openDesign = useCallback(
    async (file?: File) => {
      openRef.current?.abort();
      const controller = new AbortController();
      openRef.current = controller;
      setOpenError(null);
      setLockedOpen(null);
      try {
        const spec = await openSpec<ArchSpec>(API_BASE, file, controller.signal);
        // A newer open, a design turn or New cancels this one.
        if (controller.signal.aborted) return;
        commitSpec(spec);
        selectTab("diagram");
        // The start screen and its button are gone, so the focus needs a new place.
        setAnnouncement(`Opened ${spec.name}.`);
        requestAnimationFrame(() => tabRefs.current.diagram?.focus());
      } catch (err) {
        if (controller.signal.aborted) return;
        setMobilePane("chat");  // A phone shows one pane, and the message is in this one.
        if (err instanceof OpenNeedsKey) {
          setOpenKey("");
          setLockedOpen({ file });
        }
        setOpenError(err instanceof Error ? err.message : "Could not open the architecture.");
      }
    },
    [commitSpec, selectTab],
  );

  function submitOpenKey(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!lockedOpen) return;
    if (!saveApiKey(openKey.trim())) {
      setOpenError(UNSENDABLE_KEY_MESSAGE);
      return;
    }
    void openDesign(lockedOpen.file);
  }

  const inspectedNode =
    focusNode && currentSpec?.components.some((component) => component.id === focusNode) ? focusNode : null;
  // What the panels check: a drag or a new price changes nothing for them.
  const designKey = useMemo(
    () => (currentSpec ? withoutLayout<ArchSpec>({ ...currentSpec, cost_estimate: undefined }) : ""),
    [currentSpec],
  );
  const inspectedEdge = edgeFocus?.designKey === designKey ? edgeFocus.id : null;
  const reviewBeside = activeTab === "review" && Boolean(inspectedNode || inspectedEdge);

  const inspectFinding = useCallback((component: string | null) => {
    setEdgeFocus(null);
    setFocusNode(component);
    setFocusCount((count) => count + 1);
  }, []);

  const inspectEdge = useCallback((id: string) => {
    setFocusNode(null);
    setEdgeFocus({ id, designKey });
    setFocusCount((count) => count + 1);
  }, [designKey]);

  const backToFinding = useCallback(() => {
    setFocusNode(null);
    setEdgeFocus(null);
    selectTab("review");
  }, [selectTab]);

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
  }, [selectTab]);

  const lastYaml = useMemo(
    () => messages.filter((m) => m.yaml).pop()?.yaml ?? "",
    [messages],
  );

  const specRecord = currentSpec as unknown as Record<string, unknown>;

  const panelPlaceholder = (label: string) => (
    <EmptyState
      icon="layers"
      title={`No architecture yet, so ${label} has nothing to work on.`}
      hint="Open the example or a file, or describe a design. Then come back to this tab."
      action={{ label: "Go to the start screen", onClick: () => setMobilePane("chat") }}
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

        <div className="chat">
          {!currentSpec && !busy && (
            <div className="empty">
              <Icon className="empty__icon" name="chat" size={34} strokeWidth={1.4} />
              <p className="empty__title">Describe your cloud architecture</p>
              <p className="empty__hint">Or start from a design that you have. That needs no model key.</p>
              <div className="start-actions">
                <button className="btn btn--primary" onClick={() => void openDesign()}>Open the example</button>
                <FileButton label="Open a file" inputLabel="Architecture file" onFile={openDesign} />
              </div>
              {openError && <p className="callout callout--danger" role="alert">{openError}</p>}
              {lockedOpen && (
                <form onSubmit={submitOpenKey}>
                  <label className="field-label" htmlFor="open-api-key">Server API key</label>
                  <input
                    id="open-api-key"
                    className="field"
                    type="password"
                    autoComplete="off"
                    autoFocus
                    value={openKey}
                    onChange={(event) => setOpenKey(event.target.value)}
                    required
                  />
                  <button className="btn btn--primary btn--sm" type="submit" disabled={!openKey.trim()}>
                    Retry open
                  </button>
                </form>
              )}
              {generationReady ? (
                <button
                  className="chip"
                  onClick={() => {
                    setInput(EXAMPLE_PROMPT);
                    inputRef.current?.focus();
                  }}
                >
                  {EXAMPLE_PROMPT}
                </button>
              ) : (
                <p className="empty__hint">{needsModelKey(missingKey)}</p>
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
          {pendingTurn && (
            <form className="composer__key" onSubmit={submitArchitectureKey}>
              <p id="design-key-error" className="callout callout--danger" role="alert">
                {keyError ?? "This server requires its API key."}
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
          {!generationReady && currentSpec && <p className="composer__hint">{needsModelKey(missingKey)}</p>}
          <div className="composer__box">
            <textarea
              ref={inputRef}
              className="composer__input"
              rows={1}
              value={input}
              disabled={pendingTurn !== null || !generationReady}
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
              <button className="btn btn--primary btn--sm" onClick={sendMessage} disabled={!input.trim() || pendingTurn !== null || !generationReady}>
                <Icon name="send" size={13} />
                Send
              </button>
            )}
          </div>
          <div className="composer__hint">
            <span>
              <kbd>Enter</kbd> sends, <kbd>Shift</kbd>+<kbd>Enter</kbd> adds a line
            </span>
            <span>
              <kbd>{navigator.platform.includes("Mac") ? "Cmd" : "Ctrl"}</kbd>+<kbd>K</kbd> focuses
            </span>
          </div>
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

        <p className="sr-only" role="status">{announcement}</p>
        <SummaryBar
          spec={currentSpec}
          onDownloadTerraform={currentSpec ? () => handleDownload("terraform") : undefined}
          onDownloadYaml={currentSpec ? () => handleDownload("yaml") : undefined}
          onUndo={undo}
          canUndo={undoStack.current.length > 0}
          onRecheck={() => currentSpec && commitSpec(currentSpec)}
          busy={busy}
          priceMissing={!currentSpec?.cost_estimate && !analyzing && !busy}
          validationSummary={validationSummary}
          usage={lastUsage}
        />

        <div className={`panel-host${reviewBeside ? " panel-host--beside" : ""}${reviewBeside && inspectedEdge ? " panel-host--edge" : ""}`}>
          {visited.has("diagram") && (
            <section
              className="panel"
              id="panel-diagram"
              role={reviewBeside ? "region" : "tabpanel"}
              aria-labelledby={reviewBeside ? undefined : "tab-diagram"}
              aria-label={reviewBeside ? (inspectedEdge ? "Architecture under review" : "Diagram of the finding") : undefined}
              hidden={activeTab !== "diagram" && !reviewBeside}
              style={{ overflow: "hidden" }}
            >
              {currentSpec ? (
                <div className="diagram">
                  <ArchitectureDiagram
                    spec={currentSpec}
                    designKey={designKey}
                    onSpecChange={handleSpecChange}
                    focus={inspectedNode}
                    focusEdge={reviewBeside ? inspectedEdge : null}
                    focusCount={focusCount}
                    onBack={backToFinding}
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
                  title="Open an architecture to see the diagram."
                  hint="Every component, connection and trust boundary is drawn from the spec, and stays editable."
                  action={{ label: "Open the example", onClick: () => void openDesign() }}
                />
              )}
            </section>
          )}

          {visited.has("cost") && (
            <section className="panel" id="panel-cost" role="tabpanel" aria-labelledby="tab-cost" hidden={activeTab !== "cost"}>
              {!currentSpec ? panelPlaceholder("the cost breakdown") : currentSpec.cost_estimate
                ? <CostTable estimate={currentSpec.cost_estimate} />
                : <EmptyState icon="layers" title={analyzing || busy ? "Estimating the price..." : "No price for this design."} hint={priceError} />}
              <BillingReconciliation apiBase={API_BASE} />
              <InferencePanel apiBase={API_BASE} />
            </section>
          )}

          {visited.has("validate") && (
            <section className="panel" id="panel-validate" role="tabpanel" aria-labelledby="tab-validate" hidden={activeTab !== "validate"}>
              {currentSpec ? <ValidationPanel key={designKey} spec={specRecord} apiBase={API_BASE} /> : panelPlaceholder("validation")}
            </section>
          )}

          {visited.has("compliance") && (
            <section className="panel" id="panel-compliance" role="tabpanel" aria-labelledby="tab-compliance" hidden={activeTab !== "compliance"}>
              {currentSpec ? <CompliancePanel key={designKey} spec={specRecord} apiBase={API_BASE} /> : panelPlaceholder("the control mapping")}
            </section>
          )}

          {visited.has("plan") && (
            <section className="panel" id="panel-plan" role="tabpanel" aria-labelledby="tab-plan" hidden={activeTab !== "plan"}>
              {currentSpec ? <PlanPanel spec={specRecord} apiBase={API_BASE} /> : panelPlaceholder("the deploy check")}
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
                <ReviewPanel
                  apiBase={API_BASE}
                  designKey={designKey}
                  focus={inspectedNode}
                  focusEdge={inspectedEdge}
                  active={activeTab === "review"}
                  onFocus={inspectFinding}
                  onFocusEdge={inspectEdge}
                />
              ) : panelPlaceholder("the review")}
            </section>
          )}

          {visited.has("export") && (
            <section className="panel" id="panel-export" role="tabpanel" aria-labelledby="tab-export" hidden={activeTab !== "export"}>
              {currentSpec ? <ExportPanel key={designKey} spec={specRecord} apiBase={API_BASE} /> : panelPlaceholder("export")}
            </section>
          )}

          {visited.has("spec") && (
            <section className="panel" id="panel-spec" role="tabpanel" aria-labelledby="tab-spec" hidden={activeTab !== "spec"}>
              <CalmImportPanel apiBase={API_BASE} onOpen={(spec, filename) => {
                openRef.current?.abort();
                setFocusNode(null);
                setEdgeFocus(null);
                handleSpecChange(spec as unknown as ArchSpec);
                selectTab("diagram");
                setAnnouncement(`Opened ${filename}.`);
                requestAnimationFrame(() => tabRefs.current.diagram?.focus());
              }} />
              {currentSpec
                ? <SpecPanel spec={currentSpec as ArchSpec & { boundaries?: { id: string; kind: string; label?: string; component_ids: string[] }[] }} yaml={lastYaml} apiBase={API_BASE} />
                : panelPlaceholder("the spec view")}
            </section>
          )}

          {visited.has("modify") && (
            <section className="panel" id="panel-modify" role="tabpanel" aria-labelledby="tab-modify" hidden={activeTab !== "modify"}>
              {currentSpec ? (
                <div className="panel__body">
                  <h2 className="panel__title">Change this architecture in one sentence</h2>
                  <p className="panel__lede">
                    {generationReady
                      ? "The same engine the chat panel uses. Cost and validation refresh after every change."
                      : needsModelKey(missingKey)}
                  </p>
                  <div style={{ display: "flex", gap: "var(--space-2)", maxWidth: 640 }}>
                    <input
                      className="field"
                      value={modifyInput}
                      aria-label="Modification instruction"
                      disabled={busy || pendingTurn !== null || !generationReady}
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
                      disabled={busy || pendingTurn !== null || !generationReady || !modifyInput.trim()}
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
