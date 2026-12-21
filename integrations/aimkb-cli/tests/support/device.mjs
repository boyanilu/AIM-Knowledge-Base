import { mockSag } from "./mock-sag.mjs";

export const client = "/demo/client/v1";
export const api = client + "/api";
export const expires = "2099-01-01T00:00:00Z";
export const session = {
  session_id: "synthetic-session", generation: 1, scope: "test", user: { id: "test-user", name: "Test" },
  access_expires_at: expires, refresh_expires_at: expires, absolute_expires_at: expires,
};
export const info = {
  protocol: "client-v1", deployment: "standard", server_id: "test-server", api_base_path: api,
  auth_methods: ["device_code"], verification_uri: null,
};
export const identity = [["GET", client + "/session", true], ["GET", client + "/info", false]];

// Operation tests use a static token. The headless login test exercises file session refresh.
export async function mockDevice(t, respond, { files = [], onDiscovery } = {}) {
  const calls = [];
  const mock = await mockSag(t, async (request, authenticated) => {
    const { method, path } = request;
    calls.push([method, path, authenticated]);
    if (method === "GET" && path === client + "/info") {
      await onDiscovery?.();
      return { body: info };
    }
    if (!authenticated) return { status: 401 };
    if (method === "GET" && path === client + "/session") return { body: session };
    return respond(request);
  }, { profile: { apiBasePath: api, authMode: "device" }, journal: true, files });
  return { ...mock, calls };
}
