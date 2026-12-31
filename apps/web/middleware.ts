import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";

import { tokenCookieName } from "@/lib/auth-cookie";
import { isLoginPath, loginHref, safeReturnPath } from "@/lib/auth";
import { PCD_ENABLED } from "@/lib/edition";
import { pcdDemoPageFromPathname } from "@/lib/pcd-demo";

export function middleware(req: NextRequest) {
  const token = req.cookies.get(tokenCookieName(req.headers.get("host") ?? ""))?.value;
  const { pathname } = req.nextUrl;

  if (!PCD_ENABLED && (pcdDemoPageFromPathname(pathname) || pathname.startsWith("/pcd/"))) {
    return new NextResponse(null, { status: 404 });
  }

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
  // Include the demo PDF in the same edition and login checks as its page.
  matcher: ["/((?!_next/static|_next/image|favicon.ico|.*\\.).*)", "/pcd/:path*"],
};
