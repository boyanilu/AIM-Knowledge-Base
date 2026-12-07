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
});
