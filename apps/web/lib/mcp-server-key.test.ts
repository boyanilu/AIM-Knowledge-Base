import { describe, expect, it } from "vitest";

import {
  SAG_KNOWLEDGE_MCP_SERVER_KEY,
  mcpServerKey,
} from "./mcp-server-key";

describe("MCP server configuration keys", () => {
  it("uses a stable protocol-safe key for the knowledge service", () => {
    expect(SAG_KNOWLEDGE_MCP_SERVER_KEY).toBe("knowledge");
    expect(SAG_KNOWLEDGE_MCP_SERVER_KEY).toMatch(/^[a-zA-Z0-9_-]+$/);
  });

  it("repairs display names and falls back for non-ASCII source names", () => {
    expect(mcpServerKey("My Research Notes")).toBe("My-Research-Notes");
    expect(mcpServerKey("Café")).toBe("Cafe");
    expect(mcpServerKey("中文资料", "source-abc_123")).toBe("source-abc_123");
  });
});
