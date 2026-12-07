// 轻量令牌存储：cookie（供中间件路由守卫）+ 本地读取（供 API 客户端加 Bearer 头）。
// MVP 方案；生产可升级为 httpOnly cookie + route handler 代理。
import { tokenCookieName } from "@/lib/auth-cookie";

function tokenKey(): string {
  return tokenCookieName(window.location.host);
}

export function setToken(token: string) {
  if (typeof document === "undefined") return;
  // 7 天，SameSite=Lax
  document.cookie = `${tokenKey()}=${token}; path=/; max-age=${60 * 60 * 24 * 7}; SameSite=Lax`;
}

export function getToken(): string | null {
  if (typeof document === "undefined") return null;
  const m = document.cookie.match(new RegExp(`(?:^|; )${tokenKey()}=([^;]*)`));
  return m ? decodeURIComponent(m[1]) : null;
}

export function clearToken() {
  if (typeof document === "undefined") return;
  document.cookie = `${tokenKey()}=; path=/; max-age=0`;
}

export function isLoginPath(pathname: string): boolean {
  return pathname === "/login" || pathname === "/login/";
}

export function safeReturnPath(value: string | null | undefined): string {
  if (!value?.startsWith("/") || value.startsWith("//")) return "/chat";
  try {
    const origin = "https://return.local";
    const url = new URL(value, origin);
    if (url.origin !== origin || url.pathname.startsWith("//") || isLoginPath(url.pathname)) return "/chat";
    return `${url.pathname}${url.search}${url.hash}`;
  } catch {
    return "/chat";
  }
}

export function loginHref({ pathname, search, hash }: Pick<URL, "pathname" | "search" | "hash">): string {
  const next = safeReturnPath(`${pathname}${search}${hash}`);
  return `/login?${new URLSearchParams({ next })}`;
}

export function redirectExpiredSession() {
  clearToken();
  if (!isLoginPath(window.location.pathname)) window.location.replace(loginHref(window.location));
}
