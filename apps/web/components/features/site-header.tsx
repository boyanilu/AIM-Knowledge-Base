"use client";

import Link from "next/link";
import { useTranslations } from "next-intl";
import { usePathname } from "next/navigation";
import { TriangleAlert } from "lucide-react";

import { PCD_ENABLED } from "@/lib/edition";
import { pcdDemoPageFromPathname } from "@/lib/pcd-demo";
import {
  workspaceSectionFromPathname,
} from "@/lib/workspace";
import { useApp } from "@/components/features/app-shell";
import { LanguageToggle } from "@/components/features/language-toggle";
import { ThemeToggle } from "@/components/features/theme-toggle";
import { WindowModeToggle } from "@/components/features/window-mode-toggle";
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbPage,
  BreadcrumbSeparator,
} from "@/components/ui/breadcrumb";
import { Button } from "@/components/ui/button";
import { Separator } from "@/components/ui/separator";
import { SidebarTrigger, useSidebar } from "@/components/ui/sidebar";

function sectionLabel(
  pathname: string,
  labels: { search: string; answer: string; knowledge: string; settings: string; productName: string },
): string {
  const workspaceSection = workspaceSectionFromPathname(pathname);
  if (workspaceSection) return labels[workspaceSection];
  if (pathname === "/settings" || pathname.startsWith("/settings/")) return labels.settings;
  return labels.productName;
}

export function SiteHeader() {
  const t = useTranslations("SiteHeader");
  const nav = useTranslations("Navigation");
  const pcd = useTranslations("PcdDemo");
  const productName = useTranslations("Metadata")("productName");
  const { isMobile, open, openMobile } = useSidebar();
  const sidebarVisible = isMobile ? openMobile : open;
  const pathname = usePathname();
  const {
    capabilities,
    enterExploreMode,
    toggleWindowMode,
    windowMode,
    windowScalingEnabled,
  } = useApp();
  const demo = PCD_ENABLED && pcdDemoPageFromPathname(pathname);
  const label = demo ? pcd(demo.id) : sectionLabel(pathname, {
    search: nav("search"),
    answer: nav("answer"),
    knowledge: nav("knowledge"),
    settings: nav("settings"),
    productName,
  });
  return (
    <header className="sticky top-0 z-10 flex h-14 shrink-0 items-center gap-2 border-b bg-background/95 px-4 backdrop-blur supports-[backdrop-filter]:bg-background/60">
      <SidebarTrigger className="-ml-1" />
      <Separator orientation="vertical" className="mr-1 h-4" />
      <Breadcrumb className="min-w-0">
        <BreadcrumbList className="flex-col flex-nowrap items-start gap-0 sm:flex-row sm:items-center">
          {!sidebarVisible && label !== productName && (
            <>
              <BreadcrumbItem className="min-w-0 max-w-full">
                <BreadcrumbLink className="truncate text-xs sm:text-sm" asChild>
                  <Link href="/chat" title={productName}>{productName}</Link>
                </BreadcrumbLink>
              </BreadcrumbItem>
              <BreadcrumbSeparator className="hidden sm:block" />
            </>
          )}
          <BreadcrumbItem>
            <BreadcrumbPage>{label}</BreadcrumbPage>
          </BreadcrumbItem>
        </BreadcrumbList>
      </Breadcrumb>

      <div className="ml-auto flex items-center gap-1.5">
        {capabilities && !capabilities.llm_configured && (
          <Link
            href="/settings"
            className="hidden items-center gap-1.5 rounded-md border border-destructive/30 bg-destructive/5 px-2.5 py-1 text-xs font-medium text-destructive transition-colors hover:bg-destructive/10 sm:inline-flex"
          >
            <TriangleAlert className="size-3.5" />
            {t("modelNotConfigured")}
          </Link>
        )}

        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-8 px-2.5 text-xs"
          onClick={() => enterExploreMode()}
          aria-label={t("enterExploreAria")}
          title={t("enterExplore")}
        >
          {t("exploreMode")}
        </Button>
        <LanguageToggle />
        <ThemeToggle />
        <WindowModeToggle
          enabled={windowScalingEnabled}
          mode={windowMode}
          onToggle={toggleWindowMode}
        />
      </div>
    </header>
  );
}
