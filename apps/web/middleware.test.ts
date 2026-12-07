import { NextRequest } from "next/server";
import { describe, expect, it } from "vitest";

import { middleware } from "./middleware";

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
