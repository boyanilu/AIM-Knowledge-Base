export function tokenCookieName(host: string): string {
  const edition = process.env.NEXT_PUBLIC_AIM_EDITION;
  const base = edition ? `sag_token_${edition}` : "sag_token";
  const candidate = host.split(",", 1)[0]?.trim();
  if (!candidate) return base;
  try {
    const port = new URL(`http://${candidate}`).port;
    return port ? `${base}_${port}` : base;
  } catch {
    return base;
  }
}
