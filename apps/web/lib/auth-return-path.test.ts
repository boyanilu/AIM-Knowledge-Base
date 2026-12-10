import { describe, expect, it } from "vitest";

import * as auth from "./auth";

describe("safe login return paths", () => {
  it("keeps internal paths with query strings", () => {
    expect(typeof auth.safeReturnPath).toBe("function");
    expect(auth.safeReturnPath("/settings?tab=integrations"))
      .toBe("/settings?tab=integrations");
  });

  it("preserves the query and fragment after normalizing an internal path", () => {
    expect(auth.safeReturnPath("/knowledge/../settings?tab=integrations#devices"))
      .toBe("/settings?tab=integrations#devices");
  });

  it.each([
    "/settings/..//",
    "/login?next=/login",
    "/login/",
    "//evil.example",
    "https://evil.example/steal",
    "\\\\evil.example\\steal",
    null,
  ])("falls back to chat for unsafe or missing path %s", (value) => {
    expect(auth.safeReturnPath(value)).toBe("/chat");
  });
});
