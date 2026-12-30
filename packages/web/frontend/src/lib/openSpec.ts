import { parseApiError } from "./apiError";
import { fetchWithApiKey } from "./sessionApiKey";

const MAX_FILE_BYTES = 256 * 1024;

export class OpenNeedsKey extends Error {
  constructor() {
    super("This server requires its API key.");
  }
}

/** Reads a design through the server. Without a file, it reads the packaged example. */
export async function openSpec<Spec>(apiBase: string, file?: File, signal?: AbortSignal): Promise<Spec> {
  if (file && file.size > MAX_FILE_BYTES) throw new Error("Architecture files must be at most 256 KiB.");
  const response = file
    ? await fetchWithApiKey(`${apiBase}/spec/open`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ document: await file.text(), format: /\.json$/i.test(file.name) ? "json" : "yaml" }),
      signal,
    })
    : await fetchWithApiKey(`${apiBase}/spec/example`, { signal });
  if (response.status === 401) throw new OpenNeedsKey();
  if (!response.ok) throw new Error(await parseApiError(response));
  return ((await response.json()) as { spec: Spec }).spec;
}
