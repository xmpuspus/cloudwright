import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { parseApiError } from "../lib/apiError";
import { fetchWithApiKey } from "../lib/sessionApiKey";

type Event = {
  actor: string;
  source: string;
  scope: string;
  observed_at: string;
  kind: string;
  milestone: string | null;
  review: string | null;
  evidence: string[];
  inputs: Record<string, string | string[] | null>;
};

type Entry = Event & { digest: string };
type Selected = { digest: string; event: Event; status?: string };

export function historyLink() {
  const search = new URLSearchParams(window.location.search);
  const digest = search.get("history") || "";
  return {
    project: search.get("project") || "",
    digest: /^[a-f\d]{64}$/.test(digest) ? digest : "",
  };
}

export default function HistoryPanel({ apiBase }: { apiBase: string }) {
  const [project, setProject] = useState(() => historyLink().project);
  const [request, setRequest] = useState(() => ({ ...historyLink(), refresh: 0 }));
  const [entries, setEntries] = useState<Entry[]>([]);
  const [selected, setSelected] = useState<Selected | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setEntries([]);
    setSelected(null);
    setError("");
    if (!request.project) return;
    const controller = new AbortController();
    const base = `${apiBase}/history/${encodeURIComponent(request.project)}`;
    setBusy(true);
    async function load() {
      try {
        const response = await fetchWithApiKey(base, { signal: controller.signal });
        if (!response.ok) throw new Error(await parseApiError(response));
        const history = await response.json();
        if (controller.signal.aborted) return;
        setEntries(history.records);
        if (request.digest) {
          const detail = await fetchWithApiKey(`${base}/${request.digest}`, { signal: controller.signal });
          if (!detail.ok) throw new Error(await parseApiError(detail));
          const record = await detail.json();
          if (!controller.signal.aborted) setSelected(record);
        }
      } catch (problem) {
        if (!controller.signal.aborted) {
          setError(problem instanceof Error ? problem.message : "History request failed.");
        }
      } finally {
        if (!controller.signal.aborted) setBusy(false);
      }
    }
    void load();
    return () => controller.abort();
  }, [apiBase, request]);

  function submit(event: FormEvent) {
    event.preventDefault();
    setRequest({ project: project.trim(), digest: "", refresh: request.refresh + 1 });
  }

  return (
    <section aria-label="Project history" className="history-panel panel__body">
      <h2 className="panel__title">Project history</h2>
      <form onSubmit={submit} className="review-options">
        <label htmlFor="history-project">Project</label>
        <input
          id="history-project"
          className="field"
          value={project}
          maxLength={128}
          onChange={(event) => setProject(event.target.value)}
        />
        <button className="btn btn--sm" disabled={busy || !project.trim()} type="submit">Load history</button>
      </form>
      {error && <p role="alert" className="callout callout--danger">{error}</p>}
      {busy && <p role="status">Loading history</p>}
      {!busy && !error && request.project && entries.length === 0 && <p>No history records for this project.</p>}
      <ul>
        {entries.map((entry) => (
          <li key={entry.digest}>
            <a href={`?project=${encodeURIComponent(request.project)}&history=${entry.digest}`}>
              {entry.kind} · {entry.milestone ?? entry.scope} · <time dateTime={entry.observed_at}>{entry.observed_at}</time>
            </a>
            {" "}by {entry.actor}
          </li>
        ))}
      </ul>
      {selected && (
        <article aria-label="Selected history record">
          <h3>{selected.event.kind} · {selected.event.scope}</h3>
          {selected.status && <p>Review status: {selected.status.replaceAll("-", " ")}</p>}
          <dl>
            <dt>Record digest</dt><dd><code>{selected.digest}</code></dd>
            <dt>Source</dt><dd>{selected.event.source}</dd>
            {Object.entries(selected.event.inputs).map(([field, value]) => value &&
              (!Array.isArray(value) || value.length > 0) && (
                <div key={field}><dt>{field.replaceAll("_", " ")}</dt><dd><code>{value.toString()}</code></dd></div>
              )
            )}
            {selected.event.evidence.length > 0 && (
              <div><dt>Evidence digests</dt><dd><ul>{selected.event.evidence.map((digest) =>
                <li key={digest}><code>{digest}</code></li>,
              )}</ul></dd></div>
            )}
          </dl>
        </article>
      )}
    </section>
  );
}
