import { NextRequest } from "next/server";
import { afterEach, describe, expect, it, vi } from "vitest";

import { PREVIOUS_PDF, SAMPLE_PDF } from "./components/features/pcd-demo/inspection-data";
import { middleware } from "./middleware";

describe("PCD demo access", () => {
  const paths = [
    "/generate",
    "/inspection",
    `/pcd/${SAMPLE_PDF}`,
    `/pcd/${PREVIOUS_PDF}`,
  ];

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.resetModules();
  });

  it("hides both pages and their sample PDF even after login when PCD is off", () => {
    for (const path of paths) {
      const request = new NextRequest(new URL(path, "https://app.example"), {
        headers: { cookie: "sag_token=test-session" },
      });
      expect(middleware(request).status).toBe(404);
    }
  });

  it("uses the edition login and preserves each destination when PCD is on", async () => {
    vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", "b");
    vi.stubEnv("NEXT_PUBLIC_AIM_PCD", "1");
    vi.resetModules();
    const { middleware: enabled } = await import("./middleware");
    for (const path of paths) {
      const url = new URL(path, "https://app.example");
      const redirect = enabled(new NextRequest(url));
      expect(new URL(redirect.headers.get("location")!).searchParams.get("next")).toBe(url.pathname);
      const signedIn = new NextRequest(url, { headers: { cookie: "sag_token_b=test-session" } });
      expect(enabled(signedIn).headers.get("x-middleware-next")).toBe("1");
    }
  });
});

describe("authentication middleware", () => {
  it("preserves the protected destination and query for post-login return", () => {
    const response = middleware(
      new NextRequest("https://app.example/settings?tab=integrations"),
    );
    const location = new URL(response.headers.get("location")!);

    expect(location.pathname).toBe("/login");
    expect(location.searchParams.get("next")).toBe("/settings?tab=integrations");
  });

  it.each([
    ["/settings?tab=integrations", "/settings?tab=integrations"],
    ["/login", "/chat"],
    ["https://other.example", "/chat"],
  ])("returns signed-in visitors to a safe page, without carrying over the login query", (next, expected) => {
    const url = new URL("/login", "https://app.example");
    url.searchParams.set("next", next);
    const response = middleware(new NextRequest(url, { headers: { host: url.host, cookie: "sag_token=test-session" } }));
    expect(response.headers.get("location")).toBe(new URL(expected, url.origin).href);
  });
});
