import React, { useState, useCallback, useRef } from "react";
import { parseApiError } from "../lib/apiError";
import { fetchWithApiKey } from "../lib/sessionApiKey";
import EmptyState from "./EmptyState";
import Icon from "./Icon";

interface ExportPanelProps {
  spec: Record<string, unknown>;
  apiBase: string;
}

interface Format {
  key: string;
  label: string;
  ext: string;
  tag: string;
  desc: string;
  group: string;
}

/** Mirrors cloudwright.exporter.FORMATS. svg and png are binary, so the diagram
 *  toolbar downloads those instead of showing them as text here. */
const FORMATS: Format[] = [
  { key: "terraform", label: "Terraform", ext: "tf", tag: "HCL", desc: "HashiCorp Configuration Language", group: "Infrastructure as code" },
  { key: "opentofu", label: "OpenTofu", ext: "tf", tag: "TOFU", desc: "Fork-safe Terraform dialect", group: "Infrastructure as code" },
  { key: "pulumi-ts", label: "Pulumi TypeScript", ext: "ts", tag: "TS", desc: "Pulumi program in TypeScript", group: "Infrastructure as code" },
  { key: "pulumi-python", label: "Pulumi Python", ext: "py", tag: "PY", desc: "Pulumi program in Python", group: "Infrastructure as code" },
  { key: "cloudformation", label: "CloudFormation", ext: "yaml", tag: "CFN", desc: "AWS CloudFormation template", group: "Infrastructure as code" },
  { key: "mermaid", label: "Mermaid", ext: "mmd", tag: "MMD", desc: "Renders in GitHub and Notion", group: "Diagram source" },
  { key: "d2", label: "D2", ext: "d2", tag: "D2", desc: "D2 diagram language", group: "Diagram source" },
  { key: "c4", label: "C4 container diagram", ext: "d2", tag: "C4", desc: "C4 container level, in D2", group: "Diagram source" },
  { key: "ascii", label: "ASCII", ext: "txt", tag: "TXT", desc: "Plain text for a terminal or a commit message", group: "Diagram source" },
  { key: "calm", label: "CALM 1.3", ext: "calm.json", tag: "CALM", desc: "Architecture and relationship map", group: "Inventory and report" },
  { key: "sbom", label: "SBOM", ext: "json", tag: "BOM", desc: "CycloneDX software bill of materials", group: "Inventory and report" },
  { key: "aibom", label: "AIBOM", ext: "json", tag: "AI", desc: "OWASP AI bill of materials", group: "Inventory and report" },
  { key: "compliance", label: "Compliance report", ext: "md", tag: "MD", desc: "Findings and controls in Markdown", group: "Inventory and report" },
  { key: "html", label: "HTML report", ext: "html", tag: "WEB", desc: "Self-contained shareable page", group: "Inventory and report" },
];

const GROUPS = ["Infrastructure as code", "Diagram source", "Inventory and report"];

const TAG_COLORS: Record<string, string> = {
  terraform: "#7c3aed",
  opentofu: "#facc15",
  "pulumi-ts": "#4f46e5",
  "pulumi-python": "#4f46e5",
  cloudformation: "#ea580c",
  mermaid: "#0891b2",
  d2: "#4f46e5",
  c4: "#0f766e",
  ascii: "#64748b",
  calm: "#0f766e",
  sbom: "#059669",
  aibom: "#2563eb",
  compliance: "#be123c",
  html: "#0284c7",
};

function FormatTag({ format }: { format: Format | undefined }) {
  if (!format) return null;
  const color = TAG_COLORS[format.key] || "var(--text-subtle)";
  return (
    <span
      style={{
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        minWidth: 36,
        height: 20,
        padding: "0 5px",
        borderRadius: "var(--radius-sm)",
        fontSize: "var(--text-2xs)",
        fontWeight: 700,
        letterSpacing: "0.04em",
        background: `${color}1f`,
        color,
        flexShrink: 0,
      }}
    >
      {format.tag}
    </span>
  );
}

export default function ExportPanel({ spec, apiBase }: ExportPanelProps) {
  const [activeFormat, setActiveFormat] = useState<string | null>(null);
  const [content, setContent] = useState<string>("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [calmInput, setCalmInput] = useState<Record<string, unknown> | null>(null);
  const [calmMap, setCalmMap] = useState<Record<string, unknown> | null>(null);
  const preRef = useRef<HTMLPreElement>(null);

  const runExport = useCallback(
    async (fmt: string, mapping = calmInput) => {
      setActiveFormat(fmt);
      setLoading(true);
      setError(null);
      setCopied(false);
      setCalmMap(null);
      try {
        const res = await fetchWithApiKey(`${apiBase}/export`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ spec, format: fmt, calm_mapping: fmt === "calm" ? mapping : undefined }),
        });
        if (!res.ok) throw new Error(await parseApiError(res));
        const data = await res.json();
        setContent(data.content || JSON.stringify(data, null, 2));
        if (fmt === "calm") setCalmMap(data.calm_mapping ?? null);
        return true;
      } catch (err) {
        setError(err instanceof Error ? err.message : "Export failed");
        setContent("");
        return false;
      } finally {
        setLoading(false);
      }
    },
    [spec, apiBase, calmInput],
  );

  const handleCopy = useCallback(async () => {
    try {
      await navigator.clipboard.writeText(content);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard is blocked outside a secure context. Select the text instead.
      const el = preRef.current;
      if (el) {
        const range = document.createRange();
        range.selectNodeContents(el);
        window.getSelection()?.removeAllRanges();
        window.getSelection()?.addRange(range);
      }
    }
  }, [content]);

  const activeFmt = FORMATS.find((f) => f.key === activeFormat);

  const handleDownload = useCallback(() => {
    if (!content || !activeFormat) return;
    const blob = new Blob([content], { type: "text/plain" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `architecture.${activeFmt?.ext || "txt"}`;
    a.click();
    URL.revokeObjectURL(url);
  }, [content, activeFormat, activeFmt]);

  const loadCalmMap = async (file: File) => {
    try {
      if (file.size > 1024 * 1024) throw new Error("Choose a CALM relationship map under 1 MB.");
      const mapping = JSON.parse(await file.text());
      if (!mapping || typeof mapping !== "object" || Array.isArray(mapping)) {
        throw new Error("Choose a CALM relationship map JSON file.");
      }
      if (await runExport("calm", mapping)) setCalmInput(mapping);
    } catch {
      setContent("");
      setCalmMap(null);
      setError("Could not read the CALM relationship map.");
    }
  };

  const downloadCalmMap = () => {
    if (!calmMap) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(calmMap, null, 2) + "\n"], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "relationships.calm-map.json";
    link.click();
    URL.revokeObjectURL(url);
  };

  const lineCount = content ? content.split("\n").length : 0;

  return (
    <div className="panel__body panel__body--wide">
      <h2 className="panel__title">Export Architecture</h2>
      <p className="panel__lede">
        The infrastructure formats carry encryption, versioning and public-access defaults.
      </p>

      {GROUPS.map((group) => (
        <div key={group} style={{ marginBottom: "var(--space-5)" }}>
          <p className="section-label" style={{ marginBottom: "var(--space-2)" }}>{group}</p>
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fill, minmax(230px, 1fr))",
              gap: "var(--space-2)",
            }}
          >
            {FORMATS.filter((f) => f.group === group).map((fmt) => (
              <button
                key={fmt.key}
                className="list-btn"
                onClick={() => runExport(fmt.key)}
                disabled={loading}
                aria-pressed={activeFormat === fmt.key}
                style={{
                  marginBottom: 0,
                  display: "flex",
                  alignItems: "center",
                  gap: "var(--space-2)",
                  borderColor: activeFormat === fmt.key ? "var(--accent)" : undefined,
                  background: activeFormat === fmt.key ? "var(--accent-soft)" : undefined,
                }}
              >
                <FormatTag format={fmt} />
                <span style={{ minWidth: 0 }}>
                  <span style={{ display: "block", fontSize: "var(--text-base)", fontWeight: 600 }}>
                    {fmt.label}
                  </span>
                  <span style={{ display: "block", fontSize: "var(--text-xs)", color: "var(--text-subtle)" }}>
                    {fmt.desc}
                  </span>
                </span>
              </button>
            ))}
          </div>
        </div>
      ))}

      {loading && (
        <div className="status-row">
          <span className="spinner" />
          Generating {activeFmt?.label || activeFormat}...
        </div>
      )}

      {error && <div className="callout callout--danger">{error}</div>}
      {activeFormat === "calm" && (
        <label className="review-options">
          Load CALM relationship map
          <input
            type="file"
            accept=".json"
            disabled={loading}
            onChange={(event) => {
              const file = event.currentTarget.files?.[0];
              event.currentTarget.value = "";
              if (file) void loadCalmMap(file);
            }}
          />
        </label>
      )}

      {content && !loading && (
        <div className="card">
          <div className="card__header">
            <span style={{ display: "flex", alignItems: "center", gap: "var(--space-2)", minWidth: 0 }}>
              <FormatTag format={activeFmt} />
              <code className="inline">architecture.{activeFmt?.ext || "txt"}</code>
              <span style={{ fontSize: "var(--text-xs)", color: "var(--text-subtle)" }}>
                {lineCount} lines
              </span>
            </span>
            <span style={{ display: "flex", gap: "var(--space-2)" }}>
              <button className="btn btn--sm" onClick={handleCopy}>
                <Icon name={copied ? "check" : "copy"} size={13} />
                {copied ? "Copied" : "Copy"}
              </button>
              <button className="btn btn--sm" onClick={handleDownload}>
                <Icon name="download" size={13} />
                Download
              </button>
              {calmMap && <button className="btn btn--sm" onClick={downloadCalmMap}>Download relationship map</button>}
            </span>
          </div>
          <div style={{ maxHeight: "60vh", overflow: "auto" }}>
            <pre ref={preRef} className="code-block">
              {content}
            </pre>
          </div>
        </div>
      )}

      {!content && !loading && !error && (
        <EmptyState
          icon="download"
          title="No format generated yet."
          hint="Pick a format above. The output appears here, ready to copy or download."
        />
      )}
    </div>
  );
}
