import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";

import { tokenCookieName } from "@/lib/auth-cookie";
import { isLoginPath, loginHref, safeReturnPath } from "@/lib/auth";

export function middleware(req: NextRequest) {
  const token = req.cookies.get(tokenCookieName(req.headers.get("host") ?? ""))?.value;
  const { pathname } = req.nextUrl;

  if (pathname === "/") {
    const url = req.nextUrl.clone();
    url.pathname = token ? "/chat" : "/login";
    return NextResponse.redirect(url);
  }

  const isPublic = isLoginPath(pathname);
  if (!token && !isPublic) {
    return NextResponse.redirect(new URL(loginHref(req.nextUrl), req.nextUrl));
  }
  if (token && isPublic) {
    const next = safeReturnPath(req.nextUrl.searchParams.get("next"));
    return NextResponse.redirect(new URL(next, req.nextUrl));
  }
  return NextResponse.next();
}

export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico|.*\\.).*)"],
};
