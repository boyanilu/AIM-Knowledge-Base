import * as React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it } from "vitest";

import webPackage from "@/package.json";
import en from "@/messages/en-US.json";
import zh from "@/messages/zh-CN.json";
import { AppVersionBadge } from "@/components/features/app-version-badge";

describe("AppVersionBadge", () => {
  it.each([
    ["zh-CN", zh, `火箭结构设计知识库，版本 ${webPackage.version}`],
    ["en-US", en, `火箭结构设计知识库 version ${webPackage.version}`],
  ] as const)("shows the package version in the badge and its %s label", (locale, messages, label) => {
    const html = renderToStaticMarkup(
      <NextIntlClientProvider locale={locale} messages={messages} timeZone="Asia/Shanghai">
        <AppVersionBadge />
      </NextIntlClientProvider>,
    );
    expect(html).toContain(`>v${webPackage.version}</span>`);
    expect(html).toContain(`aria-label="${label}"`);
  });
});
