import React, { useEffect, useRef, useState } from "react";
import { parseApiError } from "../lib/apiError";
import { fetchWithApiKey } from "../lib/sessionApiKey";

interface ImportReport {
  source_sha256: string;
  nodes: { id: string; status: string; service: string | null }[];
  relationships: { id: string; type: string; status: string }[];
  control_evidence: string;
}

interface CalmArtifacts {
  spec: Record<string, unknown>;
  supported_projection: Record<string, unknown>;
  report: ImportReport;
  original_base64: string;
}

interface Props {
  apiBase: string;
  onOpen: (spec: Record<string, unknown>, filename: string) => void;
}

async function encodeFile(file: File) {
  if (file.size > 256 * 1024) throw new Error("CALM files must be at most 256 KiB.");
  const bytes = new Uint8Array(await file.arrayBuffer());
  const chunks = [];
  for (let offset = 0; offset < bytes.length; offset += 8192) {
    chunks.push(String.fromCharCode(...bytes.subarray(offset, offset + 8192)));
  }
  return btoa(chunks.join(""));
}

function download(name: string, body: BlobPart) {
  const link = document.createElement("a");
  const url = URL.createObjectURL(new Blob([body], { type: "application/json" }));
  link.href = url;
  link.download = name;
  link.click();
  URL.revokeObjectURL(url);
}

function selection(text: string) {
  const ids = text.split(",").map((id) => id.trim()).filter(Boolean);
  return ids.length ? ids : undefined;
}

export default function CalmImportPanel({ apiBase, onOpen }: Props) {
  const [source, setSource] = useState<File | null>(null);
  const [mapping, setMapping] = useState<File | null>(null);
  const [nodes, setNodes] = useState("");
  const [edges, setEdges] = useState("");
  const [artifacts, setArtifacts] = useState<CalmArtifacts | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const active = useRef<AbortController | null>(null);

  useEffect(() => () => active.current?.abort(), []);

  const clear = () => {
    active.current?.abort();
    setArtifacts(null);
    setLoading(false);
    setError("");
  };

  async function importDocument(event: React.FormEvent) {
    event.preventDefault();
    if (!source) return;
    clear();
    const controller = new AbortController();
    active.current = controller;
    setLoading(true);
    try {
      if (mapping && mapping.size > 256 * 1024) throw new Error("CALM mappings must be at most 256 KiB.");
      const result = await fetchWithApiKey(apiBase + "/spec/import-calm", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          original_base64: await encodeFile(source),
          filename: source.name,
          mapping: mapping ? JSON.parse(await mapping.text()) : undefined,
          node_ids: selection(nodes),
          relationship_ids: selection(edges),
        }),
        signal: controller.signal,
      });
      if (!result.ok) throw new Error(await parseApiError(result));
      const payload = await result.json() as CalmArtifacts;
      if (!controller.signal.aborted) setArtifacts(payload);
    } catch (caught) {
      if (!controller.signal.aborted) setError(caught instanceof Error ? caught.message : "Unable to import CALM.");
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  return (
    <section className="panel__body" aria-label="CALM import">
      <details className="review-details">
        <summary>Import CALM architecture</summary>
        <form onSubmit={importDocument}>
          <label className="review-options">
            CALM file
            <input aria-label="CALM file" className="field" type="file" accept=".json"
              onChange={(event) => { clear(); setSource(event.target.files?.[0] ?? null); }} />
          </label>
          <label className="review-options">
            Deployment mapping
            <input aria-label="CALM deployment mapping" className="field" type="file" accept=".json"
              onChange={(event) => { clear(); setMapping(event.target.files?.[0] ?? null); }} />
          </label>
          <label className="review-options">
            Node IDs
            <input className="field" placeholder="All nodes" value={nodes}
              onChange={(event) => { clear(); setNodes(event.target.value); }} />
          </label>
          <label className="review-options">
            Relationship IDs
            <input className="field" placeholder="All relationships" value={edges}
              onChange={(event) => { clear(); setEdges(event.target.value); }} />
          </label>
          <button type="submit" className="btn" disabled={!source || loading}>
            {loading ? "Importing…" : "Import CALM"}
          </button>
        </form>
        {error && <p role="alert" className="callout callout--danger">{error}</p>}
        {artifacts && (
          <section aria-label="CALM import result">
            <p>{artifacts.report.nodes.length} source nodes · {artifacts.report.relationships.length} source relationships</p>
            <p>Control evidence consists of {artifacts.report.control_evidence}.</p>
            <ul>
              {artifacts.report.nodes.map((node) => <li key={node.id}>{node.id} · {node.status}{node.service && " · " + node.service}</li>)}
            </ul>
            <ul>
              {artifacts.report.relationships.map((edge) => <li key={edge.id}>{edge.id} · {edge.type} · {edge.status}</li>)}
            </ul>
            <button className="btn btn--sm" onClick={() => onOpen(artifacts.spec, "calm-selected.json")}>Open selected view</button>
            <button className="btn btn--sm" onClick={() => onOpen(artifacts.supported_projection, "calm-supported.json")}>Open mapped projection</button>
            <button className="btn btn--sm" onClick={() => download(
              source?.name || "original.calm.json",
              Uint8Array.from(atob(artifacts.original_base64), (character) => character.charCodeAt(0)),
            )}>Download original</button>
            <button className="btn btn--sm" onClick={() => download(
              "calm-mapping-report.json", JSON.stringify(artifacts.report, null, 2),
            )}>Download mapping report</button>
            <button className="btn btn--sm" onClick={() => download(
              "calm-supported.json", JSON.stringify(artifacts.supported_projection, null, 2),
            )}>Download mapped projection</button>
          </section>
        )}
      </details>
    </section>
  );
}
