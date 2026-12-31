import { EDITION_FEATURES } from "./edition";

/** 浏览器通过局域网 IP 打开前端时，自动将 API 指向同主机 8000 端口。 */
export function resolveApiBase(configured?: string): string {
  if (process.env.NEXT_PUBLIC_AIM_EDITION) {
    // An installed desktop application can select a free local port on launch.
    if (process.env.NEXT_PUBLIC_AIM_DESKTOP_BUILD === "1" &&
        typeof window !== "undefined" && window.sagDesktop?.isDesktop) {
      const base = window.sagDesktop.apiBase;
      if (!base || !/^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}$/.test(base) || Number(base.split(":")[2]) > 65535) {
        throw new Error("Invalid desktop API address");
      }
      return base;
    }
    if (!configured) throw new Error("An edition requires an explicit API address");
    return configured;
  }
  if (typeof window !== "undefined") {
    if (window.sagDesktop?.isDesktop && window.sagDesktop.apiBase) {
      return window.sagDesktop.apiBase;
    }
    const { protocol, hostname } = window.location;
    const isLocalHost = hostname === "localhost" || hostname === "127.0.0.1";
    if (!isLocalHost) {
      const pointsToLocal =
        !configured ||
        configured.includes("localhost") ||
        configured.includes("127.0.0.1");
      if (pointsToLocal) {
        return `${protocol}//${hostname}:8000`;
      }
    }
  }
  return configured || "http://localhost:8000";
}

// Global error listeners can run before the storage gate has finished.
let verifiedBase: string | undefined;
let latestCheck = 0;

export function canReportErrors(base: string) {
  return !process.env.NEXT_PUBLIC_AIM_EDITION || verifiedBase === base;
}

/** Check the target without a cookie or a bearer token before loading the library. */
export async function matchesEdition(base: string, expected: string): Promise<boolean> {
  return await checkEdition(base, expected) === "match";
}

export async function checkEdition(base: string, expected: string): Promise<"match" | "mismatch" | "unavailable"> {
  const check = ++latestCheck;
  verifiedBase = undefined;
  try {
    const response = await fetch(`${base}/api/v1/system/health`, {
      credentials: "omit", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) return "unavailable";
    const health = await response.json();
    const matches = health.status === "ok" && health.edition === expected && Array.isArray(health.features)
      && health.features.length === EDITION_FEATURES.length
      && EDITION_FEATURES.every(feature => health.features.includes(feature));
    if (matches && check === latestCheck && expected === process.env.NEXT_PUBLIC_AIM_EDITION) verifiedBase = base;
    return matches ? "match" : "mismatch";
  } catch {
    return "unavailable";
  }
}
