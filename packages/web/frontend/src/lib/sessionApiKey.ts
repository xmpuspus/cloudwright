const STORAGE_KEY = "cloudwright-api-key";
let unsavedKey: string | null = null;

export function savedApiKey(): string {
  if (unsavedKey !== null) return unsavedKey;
  try {
    return sessionStorage.getItem(STORAGE_KEY) ?? "";
  } catch {
    return "";
  }
}

export const UNSENDABLE_KEY_MESSAGE =
  "The browser cannot send this key. Remove any emoji, line break or other unusual character.";

/** Saves nothing and returns false when the browser cannot put the key in a header. */
export function saveApiKey(key: string): boolean {
  try {
    new Headers({ "X-API-Key": key });
  } catch {
    return false;
  }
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
