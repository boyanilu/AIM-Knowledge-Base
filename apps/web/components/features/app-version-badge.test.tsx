import * as React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it } from "vitest";

import { PRODUCT_VERSION } from "@/lib/branding";
import en from "@/messages/en-US.json";
import zh from "@/messages/zh-CN.json";
import { AppVersionBadge } from "@/components/features/app-version-badge";

describe("AppVersionBadge", () => {
  it.each([
    ["zh-CN", zh, `火箭设计智能体，版本 ${PRODUCT_VERSION}`],
    ["en-US", en, `火箭设计智能体 version ${PRODUCT_VERSION}`],
  ] as const)("keeps the product name and labels the version in %s", (locale, messages, label) => {
    const html = renderToStaticMarkup(
      <NextIntlClientProvider locale={locale} messages={messages} timeZone="Asia/Shanghai">
        <AppVersionBadge />
      </NextIntlClientProvider>,
    );
    expect(html).toContain(`>v${PRODUCT_VERSION}</span>`);
    expect(html).toContain(`aria-label="${label}"`);
  });
});
