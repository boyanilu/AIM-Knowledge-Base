export const PCD_ENABLED = process.env.NEXT_PUBLIC_AIM_PCD === "1";
export const EDITION_FEATURES = [
  ...(PCD_ENABLED ? ["pcd"] : []),
  ...(process.env.NEXT_PUBLIC_AIM_JEV === "1" ? ["jev"] : []),
];
export const JEV_ENABLED = process.env.NEXT_PUBLIC_AIM_JEV !== "0";
export const EDITION_HEADER = "X-AIM-Edition";

/** A previous tab can outlive the local process that owned its API port. */
export function editionFetch(url: string, init: RequestInit): Promise<Response> {
  const edition = process.env.NEXT_PUBLIC_AIM_EDITION;
  if (!edition) return fetch(url, init);
  const headers = new Headers(init.headers);
  headers.set(EDITION_HEADER, edition);
  return fetch(url, { ...init, headers, redirect: "error", credentials: "omit" });
}

/** Browser storage survives a restart on the same port, even if the edition changes. */
export function editionStorageKey(key: string): string {
  const edition = process.env.NEXT_PUBLIC_AIM_EDITION;
  return edition ? `edition:${edition}:${key}` : key;
}
