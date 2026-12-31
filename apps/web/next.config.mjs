import { existsSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";
import createNextIntlPlugin from "next-intl/plugin";

const withNextIntl = createNextIntlPlugin("./i18n/request.ts");
const desktop = process.env.SAG_DESKTOP_BUILD === "true";
const windowsDesktop = desktop && process.platform === "win32";

// Read only the selected edition at build time. Standalone servers do not need
// access to the checkout, its other profiles or a runtime profile selector.
function readEdition(file, id) {
  if (file === undefined && id === undefined) return;
  if (!id) throw new Error("Expected an edition ID");
  const { readEditionProfile } = createRequire(import.meta.url)("../../scripts/edition-profile.cjs");
  const profile = readEditionProfile(file, id);
  const icon = path.join(path.dirname(file), "icon.png");
  return { ...profile, icon: existsSync(icon) ? icon : undefined };
}

const edition = readEdition(process.env.SAG_EDITION_FILE, process.env.NEXT_PUBLIC_AIM_EDITION);
// Leave the ordinary Web deployment and explicit customer builds independent
// of the public desktop's appearance and installation identity.
const brand = edition ?? (desktop
  ? createRequire(import.meta.url)("../../scripts/edition-profile.cjs").readDesktopBrand()
  : undefined);

/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  output: "standalone",
  // Windows-specific shortcuts and local model setup are independent of branding.
  env: {
    NEXT_PUBLIC_AIM_DESKTOP: windowsDesktop ? "1" : "0",
    NEXT_PUBLIC_AIM_DESKTOP_BUILD: desktop ? "1" : "0",
    NEXT_PUBLIC_AIM_EDITION: edition?.id ?? "",
    NEXT_PUBLIC_AIM_PRODUCT: brand?.web ?? "火箭结构设计知识库",
    NEXT_PUBLIC_AIM_SLOGAN: brand?.slogan ?? "",
    NEXT_PUBLIC_AIM_CUSTOM_ICON: brand?.icon ? "1" : "0",
    NEXT_PUBLIC_AIM_PCD: edition?.features.includes("pcd") ? "1" : "0",
    // Unbound Web and public Desktop installations retain their original retrieval modes.
    NEXT_PUBLIC_AIM_JEV: !edition || edition.features.includes("jev") ? "1" : "0",
  },
  webpack(config) {
    config.resolve.alias["edition-icon.png$"] = brand?.icon
      ?? fileURLToPath(new URL("./public/shanghuo-emblem.png", import.meta.url));
    return config;
  },
  // Packaged Desktop resources are signed and must stay immutable at runtime.
  // The image optimizer writes to distDir/cache/images; serve bundled images directly.
  images: { unoptimized: process.env.SAG_DESKTOP_BUILD === "true" },
  // Keep simultaneous desktop and ordinary Web dev servers from overwriting HMR chunks.
  distDir: process.env.NODE_ENV === "development" ? (windowsDesktop ? ".next-dev-aim" : ".next-dev") : ".next",
  eslint: { ignoreDuringBuilds: true },
  async redirects() {
    // v0.3 客户端形态：旧路由 → 新 IA
    return [
      { source: "/overview", destination: "/chat", permanent: false },
      { source: "/assistants", destination: "/chat", permanent: false },
      { source: "/assistants/:id", destination: "/chat", permanent: false },
      { source: "/sources", destination: "/knowledge", permanent: false },
      { source: "/sources/:id", destination: "/knowledge/:id", permanent: false },
    ];
  },
};

export default withNextIntl(nextConfig);
