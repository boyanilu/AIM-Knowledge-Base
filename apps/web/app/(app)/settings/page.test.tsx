import * as React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { expect, it, vi } from "vitest";

import messages from "@/messages/zh-CN.json";
import SettingsPage from "./page";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams("tab=integrations"),
}));

vi.mock("@/components/features/mcp-settings-card", () => ({
  McpSettingsCard: () => <div data-testid="mcp-settings" />,
}));
vi.mock("@/components/features/dsh-service-settings", () => ({
  DshServiceSettings: () => <div data-testid="dsh-settings" />,
}));
vi.mock("@/components/features/client-access-settings", () => ({
  ClientAccessSettings: () => <div data-testid="client-access-settings" />,
}));
vi.mock("@/components/features/mcp-service-settings", () => ({
  McpServiceSettings: () => <div data-testid="mcp-service-settings" />,
}));

it("restores CLI and external tool integration sections", () => {
  const html = renderToStaticMarkup(
    <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
      <SettingsPage />
    </NextIntlClientProvider>,
  );

  expect(html).toContain('data-testid="mcp-settings"');
  expect(html).toContain('data-testid="dsh-settings"');
  expect(html).toContain('data-testid="client-access-settings"');
  expect(html).toContain('data-testid="mcp-service-settings"');
});
