const STORAGE_KEY = "cloudwright-api-key";
let unsavedKey: string | null = null;

function canSend(key: string): boolean {
  try {
    new Headers({ "X-API-Key": key });
    return true;
  } catch {
    return false;
  }
}

export function savedApiKey(): string {
  if (unsavedKey !== null) return unsavedKey;
  try {
    // An older canvas saved keys without this check, and one bad character breaks every request.
    const stored = sessionStorage.getItem(STORAGE_KEY) ?? "";
    return canSend(stored) ? stored : "";
  } catch {
    return "";
  }
}

export const UNSENDABLE_KEY_MESSAGE =
  "The browser cannot send this key. Remove any emoji or other unusual character.";

/** Saves nothing and returns false when the browser cannot put the key in a header. */
export function saveApiKey(key: string): boolean {
  if (!canSend(key)) return false;
  try {
    sessionStorage.setItem(STORAGE_KEY, key);
    unsavedKey = null;
  } catch {
    // Keep the key available for this page when browser storage is unavailable.
    unsavedKey = key;
  }
  return true;
}

export function isSameOriginApi(endpoint: string): boolean {
  try {
    return new URL(endpoint, window.location.href).origin === window.location.origin;
  } catch {
    return false;
  }
}

export function apiKeyRequest(endpoint: string, key: string): RequestInit {
  if (!key || !isSameOriginApi(endpoint)) return {};
  return { headers: { "X-API-Key": key }, redirect: "error" };
}

export function fetchWithApiKey(endpoint: string, request: RequestInit = {}): Promise<Response> {
  const authentication = apiKeyRequest(endpoint, savedApiKey());
  const headers = new Headers(request.headers);
  headers.delete("X-API-Key");
  new Headers(authentication.headers).forEach((value, name) => headers.set(name, value));
  return fetch(endpoint, { ...request, ...authentication, headers });
}
