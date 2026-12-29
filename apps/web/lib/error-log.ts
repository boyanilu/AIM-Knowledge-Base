import { canReportErrors, resolveApiBase } from "./api-base";
import { editionFetch, editionStorageKey } from "./edition";
import { getToken } from "./auth";

export interface ErrorEntry {
  ts: string;
  source: "api" | "web";
  operation: string;
  code: string;
  count?: number;
  level?: string;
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
  operation: "window" | "promise" | "react" | "api" | "sse" | "search" | "upload";
  code: "javascript_error" | "unhandled_rejection" | "render_error" | "network" | "timeout"
    | "http_error" | "stream_interrupted" | "invalid_response";
  status?: number;
  exception?: string;
  location?: string;
  run_id?: string;
};

function endpoint() {
  const base = resolveApiBase(process.env.NEXT_PUBLIC_API_BASE);
  return canReportErrors(base) ? `${base}/api/v1/system/errors` : undefined;
}
const reported = new WeakSet<Error>();
let anonymousErrors: ErrorEntry[] = [];

// Partition offline history by the account. Only the server authenticates requests.
function storageKey(token: string | null) {
  const prefix = editionStorageKey("sag.error-log.v1");
  try {
    const payload = token?.split(".")[1];
    if (payload) {
      const { sub } = JSON.parse(atob(payload.replace(/-/g, "+").replace(/_/g, "/")));
      if (typeof sub === "string" && /^[a-f0-9]{32}$/i.test(sub)) return `${prefix}.${sub}`;
    }
  } catch { /* No usable session. */ }
  return null;
}

function isEntry(value: unknown): value is ErrorEntry {
  if (!value || typeof value !== "object") return false;
  const entry = value as Partial<ErrorEntry>;
  return (entry.source === "api" || entry.source === "web")
    && typeof entry.ts === "string" && Number.isFinite(Date.parse(entry.ts))
    && typeof entry.operation === "string" && typeof entry.code === "string"
    && (entry.status === undefined || (Number.isInteger(entry.status) && entry.status >= 100 && entry.status <= 599))
    && (entry.count === undefined || (Number.isSafeInteger(entry.count) && entry.count > 0))
    && (entry.trace === undefined || (Array.isArray(entry.trace) && entry.trace.every((line) => typeof line === "string")))
    && [entry.request_id, entry.run_id, entry.job_id, entry.version, entry.level,
      entry.cause, entry.exception, entry.layer, entry.stage].every((v) => v === undefined || typeof v === "string");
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
export async function reportError(issue: BrowserError, requestId?: string | null, reason?: unknown) {
  if (typeof window === "undefined") return;
  if (reason instanceof Error) {
    if (reason.name === "AbortError" || reported.has(reason)) return;
    reported.add(reason);
  }
  const timestamp = Date.now();
  let token: string | null = null;
  try {
    token = getToken();
    if (token) anonymousErrors = [];
    const url = endpoint();
    if (token && url && navigator.onLine && issue.code !== "network") {
      const response = await editionFetch(url, {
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
    const key = storageKey(token);
    if (token && !key) return;
    const entries = key ? localErrors(key) : [...anonymousErrors];
    const { location, ...data } = issue;
    const entry: ErrorEntry = {
      ts: new Date(timestamp).toISOString(), source: "web", ...data, trace: location ? [location] : undefined,
      request_id: requestId ?? undefined,
    };
    if (!requestId && (issue.code === "network" || issue.code === "timeout")) {
      const index = entries.findIndex((previous) =>
        !previous.request_id && previous.operation === issue.operation
        && previous.code === issue.code && previous.status === issue.status
        && Math.abs(timestamp - Date.parse(previous.ts)) < 30_000,
      );
      if (index >= 0) {
        const [previous] = entries.splice(index, 1);
        entry.count = (previous.count ?? 1) + 1;
        if (previous.ts > entry.ts) entry.ts = previous.ts;
      }
    }
    const recent = [entry, ...entries].slice(0, 50);
    if (key) localStorage.setItem(key, JSON.stringify(recent));
    else anonymousErrors = recent;
  } catch {
    // Storage may be denied or full. Reporting must not cause another error.
  }
}

export async function loadErrors() {
  let entries: ErrorEntry[] = [];
  try {
    const token = getToken();
    if (!token) return { entries: anonymousErrors, offline: true };
    anonymousErrors = [];
    const key = storageKey(token);
    if (key) entries = localErrors(key);
    const url = endpoint();
    if (!url) return { entries, offline: true };
    const response = await editionFetch(url, {
      headers: { Authorization: `Bearer ${token}` },
      cache: "no-store",
      signal: AbortSignal.timeout(5000),
    });
    if (response.ok) {
      const server: unknown = await response.json();
      if (!Array.isArray(server)) return { entries, offline: true };
      entries.push(...server.filter(isEntry));
      entries.sort((a, b) => Date.parse(b.ts) - Date.parse(a.ts));
      return { entries, offline: false };
    }
  } catch {
    // Keep the browser history accessible during an outage.
  }
  return { entries, offline: true };
}

export function captureException(operation: "window" | "promise" | "react", reason: unknown) {
  const error = reason instanceof Error ? reason : undefined;
  // Match V8 "at" and Firefox/WebKit "name@URL" frames, never the message or full URL.
  const stack = typeof error?.stack === "string" ? error.stack : "";
  const location = stack.match(
    /^(?:[ \t]*at |[^@:\r\n]*@(?:https?|file):\/\/).*\/([\w.-]{1,80}\.js:\d{1,8}:\d{1,8})(?:[)\s]|$)/m,
  )?.[1];
  const exception = typeof error?.name === "string"
    ? error.name.match(/^(TypeError|RangeError|SyntaxError|ReferenceError|DOMException)$/)?.[0]
    : undefined;
  void reportError({
    operation, location, exception: exception ?? "Error",
    code: operation === "promise" ? "unhandled_rejection" : operation === "react" ? "render_error" : "javascript_error",
  }, undefined, error);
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
