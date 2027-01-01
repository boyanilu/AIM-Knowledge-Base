// Full-page demos only. The compact workspace still has three sections.
export const PCD_DEMO_PAGES = [
  { id: "generate", href: "/generate" },
  { id: "inspection", href: "/inspection" },
] as const;

export function pcdDemoPageFromPathname(pathname: string) {
  return PCD_DEMO_PAGES.find((page) => page.href === pathname);
}
