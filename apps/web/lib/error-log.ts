import { resolveApiBase } from "./api-base";
import { getToken } from "./auth";

export interface ErrorEntry {
  ts: string;
  source: "api" | "web";
  operation: string;
  code: string;
  cause?: string;
  status?: number;
  exception?: string;
  trace?: string[];
  request_id?: string;
  run_id?: string;
  job_id?: string;
  layer?: string;
  stage?: string;
  version?: string;
}

type BrowserError = {
  operation: "window" | "promise" | "react" | "api" | "chat" | "sse" | "search" | "upload";
  code: "javascript_error" | "unhandled_rejection" | "render_error" | "network" | "timeout"
    | "http_error" | "stream_interrupted" | "invalid_response" | "model_not_configured";
  status?: number;
  exception?: string;
  location?: string;
};

const endpoint = () => `${resolveApiBase(process.env.NEXT_PUBLIC_API_BASE)}/api/v1/system/errors`;

// Partition offline history by the account. Only the server authenticates requests.
function storageKey(token: string | null) {
  const prefix = "sag.error-log.v1";
  try {
    const payload = token?.split(".")[1];
    if (payload) {
      const { sub } = JSON.parse(atob(payload.replace(/-/g, "+").replace(/_/g, "/")));
      if (typeof sub === "string" && /^[a-f0-9]{32}$/i.test(sub)) return `${prefix}.${sub}`;
    }
  } catch { /* No usable session. */ }
  return prefix;
}

function isEntry(entry: ErrorEntry) {
  return entry && (entry.source === "api" || entry.source === "web")
    && typeof entry.ts === "string" && Number.isFinite(Date.parse(entry.ts))
    && typeof entry.operation === "string" && typeof entry.code === "string"
    && (!entry.trace || (Array.isArray(entry.trace) && entry.trace.every((line) => typeof line === "string")))
    && [entry.request_id, entry.run_id, entry.job_id, entry.version].every((id) => id == null || typeof id === "string");
}

function localErrors(key: string): ErrorEntry[] {
  try {
    const entries = JSON.parse(localStorage.getItem(key) ?? "[]");
    return Array.isArray(entries) ? entries.filter(isEntry) : [];
  } catch {
    return [];
  }
}

// Never use the instrumented API client to report its own failures.
export async function reportError(issue: BrowserError, requestId?: string | null) {
  if (typeof window === "undefined") return;
  const ts = new Date().toISOString();
  let token: string | null = null;
  try {
    token = getToken();
    if (token && navigator.onLine && issue.code !== "network") {
      const response = await fetch(endpoint(), {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`, "Content-Type": "application/json",
          ...(requestId && { "X-Request-Id": requestId }),
        },
        body: JSON.stringify(issue),
        keepalive: true,
        signal: AbortSignal.timeout(3000),
      });
      if (response.ok) return;
    }
  } catch {
    // The API itself may be unavailable.
  }
  try {
    const { location, ...data } = issue;
    const entry: ErrorEntry = {
      ts, source: "web", ...data, trace: location ? [location] : undefined,
      request_id: requestId ?? undefined,
    };
    const key = storageKey(token);
    localStorage.setItem(key, JSON.stringify([entry, ...localErrors(key)].slice(0, 50)));
  } catch {
    // Storage may be denied or full. Reporting must not cause another error.
  }
}

export async function loadErrors() {
  let entries: ErrorEntry[] = [];
  try {
    const token = getToken();
    entries = localErrors(storageKey(token));
    if (!token) return { entries, offline: true };
    const response = await fetch(endpoint(), {
      headers: { Authorization: `Bearer ${token}` },
      cache: "no-store",
      signal: AbortSignal.timeout(5000),
    });
    if (response.ok) {
      const server: ErrorEntry[] = await response.json();
      entries.push(...server.filter(isEntry));
      entries.sort((a, b) => Date.parse(b.ts) - Date.parse(a.ts));
      return { entries, offline: false };
    }
  } catch {
    // Keep the browser history accessible during an outage.
  }
  return { entries, offline: true };
}

const reported = new WeakSet<Error>();

export function captureException(operation: "window" | "promise" | "react", reason: unknown) {
  const error = reason instanceof Error ? reason : undefined;
  if (error) {
    if (error.name === "AbortError" || reported.has(error)) return;
    reported.add(error);
  }
  // Keep only a script basename and coordinates, never the exception message or URL.
  const stack = typeof error?.stack === "string" ? error.stack : "";
  const location = stack.split("\n").slice(1).join("\n")
    .match(/\/([a-zA-Z0-9_.-]{1,80}\.js:\d{1,8}:\d{1,8})(?:[)\s]|$)/)?.[1];
  const exception = typeof error?.name === "string"
    ? error.name.match(/^(TypeError|RangeError|SyntaxError|ReferenceError|DOMException)$/)?.[0]
    : undefined;
  void reportError({
    operation, location, exception: exception ?? "Error",
    code: operation === "promise" ? "unhandled_rejection" : operation === "react" ? "render_error" : "javascript_error",
  });
}

export function listenForErrors() {
  const onError = (event: ErrorEvent) => captureException("window", event.error);
  const onRejection = (event: PromiseRejectionEvent) => captureException("promise", event.reason);
  window.addEventListener("error", onError);
  window.addEventListener("unhandledrejection", onRejection);
  return () => {
    window.removeEventListener("error", onError);
    window.removeEventListener("unhandledrejection", onRejection);
  };
}
