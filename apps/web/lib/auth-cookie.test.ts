import { afterEach, describe, expect, it, vi } from "vitest";

import { tokenCookieName } from "@/lib/auth-cookie";

describe("SAG authentication cookie isolation", () => {
  afterEach(() => vi.unstubAllEnvs());

  it("keeps logins separate when editions reuse the same local port", () => {
    vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", "a");
    expect(tokenCookieName("127.0.0.1:3100")).toBe("sag_token_a_3100");
    vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", "b");
    expect(tokenCookieName("127.0.0.1:3100")).toBe("sag_token_b_3100");
  });

  it("keeps the production cookie name when the host has no port", () => {
    expect(tokenCookieName("sag.example.com")).toBe("sag_token");
  });

  it("isolates local SAG instances by Web port", () => {
    expect(tokenCookieName("localhost:3000")).toBe("sag_token_3000");
    expect(tokenCookieName("localhost:3100")).toBe("sag_token_3100");
    expect(tokenCookieName("127.0.0.1:3100")).toBe("sag_token_3100");
  });
});
