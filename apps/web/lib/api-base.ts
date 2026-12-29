/** 浏览器通过局域网 IP 打开前端时，自动将 API 指向同主机 8000 端口。 */
export function resolveApiBase(configured?: string): string {
  if (process.env.NEXT_PUBLIC_AIM_EDITION) {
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

/** Check the target without a cookie or a bearer token before loading the library. */
export async function matchesEdition(base: string, expected: string): Promise<boolean> {
  try {
    const response = await fetch(`${base}/api/v1/system/health`, {
      credentials: "omit", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) return false;
    const health = await response.json();
    return health.status === "ok" && health.edition === expected;
  } catch {
    return false;
  }
}
