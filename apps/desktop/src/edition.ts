import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, realpathSync, statSync } from "node:fs";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";

export type EditionStamp = { id: string; fingerprint: string };
export type DesktopEdition = {
  id: string;
  file: string;
  web: string;
  features: string[];
  icon?: string;
};

/** Check an existing parent before creating data beneath an installation or profile. */
export function createEditionDirectory(directory: string): void {
  let parent = directory;
  while (!existsSync(parent)) {
    if (path.dirname(parent) === parent) throw new Error("桌面版本目录不可用");
    parent = path.dirname(parent);
  }
  if (path.relative(parent, realpathSync(parent))) throw new Error("桌面版本目录不能重定向");
  if (!statSync(parent).isDirectory()) throw new Error(`桌面版本目录被文件占用，请检查路径 ${parent}`);
  try {
    mkdirSync(directory, { recursive: true });
  } catch (error) {
    if (["EEXIST", "ENOTDIR"].includes((error as NodeJS.ErrnoException).code ?? "")) {
      throw new Error(`无法创建桌面版本目录，请检查路径是否被文件占用 ${directory}`);
    }
    throw error;
  }
}

/** Installed applications get the identity from the packaged code, never from the shell. */
export function desktopEdition(
  packaged: boolean,
  resources: string,
  stamp?: EditionStamp,
  env = process.env,
): DesktopEdition | undefined {
  if (packaged ? stamp === undefined : env.AIM_EDITION_ID === undefined && env.SAG_EDITION_FILE === undefined) {
    return;
  }
  const id = packaged ? stamp?.id : env.AIM_EDITION_ID;
  if (!id || !/^[a-z][a-z0-9-]{0,31}$/.test(id)) throw new Error("缺少有效的桌面版本标识");
  const file = packaged ? path.join(resources, "editions", id, "profile.json") : env.SAG_EDITION_FILE;
  if (!file || !path.isAbsolute(file) || path.basename(file) !== "profile.json" ||
      path.basename(path.dirname(file)) !== id) throw new Error("桌面版本配置路径不匹配");
  const bytes = readFileSync(file);
  const image = path.join(path.dirname(file), "icon.png");
  const icon = existsSync(image) ? image : undefined;
  if (packaged && createHash("sha256").update(bytes).update(icon ? readFileSync(icon) : "")
    .digest("hex") !== stamp?.fingerprint) throw new Error("桌面版本资源不匹配，请重新安装");
  const profile = JSON.parse(bytes.toString("utf8"));
  if (profile?.id !== id || typeof profile.web !== "string" || !/\P{White_Space}/u.test(profile.web) ||
      !Array.isArray(profile.features)) throw new Error("桌面版本配置无效");
  return { id, file, icon, web: profile.web, features: profile.features };
}

/** A development shell only attaches to the pair already started by the edition launcher. */
export function developmentRoot(edition: DesktopEdition, env = process.env): string {
  const engine = env.SAG_DATA_DIR;
  const web = env.SAG_DESKTOP_DEV_WEB_URL;
  if (!engine || !path.isAbsolute(engine) || path.basename(engine) !== "engine" ||
      !web || !/^http:\/\/(?:localhost|127\.0\.0\.1):[1-9]\d{0,4}$/.test(web) || web !== env.SAG_CLIENT_WEB_URL ||
      env.SAG_CLIENT_PUBLIC_URL !== "http://127.0.0.1:" + env.SAG_DESKTOP_API_PORT) {
    throw new Error("请使用版本启动器启动桌面端");
  }
  const root = path.dirname(engine);
  if (path.basename(root) !== edition.id || env.SAG_DSH_CONNECTION_FILE !== path.join(root, "connection.json") ||
      path.relative(root, realpathSync(root)) ||
      readFileSync(path.join(root, ".edition"), "utf8").trim() !== edition.id) {
    throw new Error("桌面版本与开发数据目录不匹配");
  }
  return root;
}

export function runtimeEnvironment(edition?: DesktopEdition, env = process.env): NodeJS.ProcessEnv {
  const ignored = edition
    ? /^(?:SAG_|AIM_|DSH_|KG_|NEXT_PUBLIC_|PYTHONPATH$|OPENAI_|ANTHROPIC_|DEEPSEEK_|DASHSCOPE_|GEMINI_|AZURE_OPENAI_|OLLAMA_)/i
    : /^(?:SAG_EDITION_FILE|AIM_EDITION_ID|NEXT_PUBLIC_AIM_EDITION)$/i;
  return Object.fromEntries(Object.entries(env).filter(([key]) => !ignored.test(key)));
}

export async function verifyEdition(
  apiUrl: string, edition: DesktopEdition, connectionFile: string | undefined, signal: AbortSignal,
): Promise<void> {
  // The launcher already checked readiness, but its connection can briefly
  // drop. Retry only transport failures within the same five-second budget.
  const probe = AbortSignal.any([signal, AbortSignal.timeout(5000)]);
  let response: Response;
  for (let attempt = 0; ; attempt++) {
    try {
      probe.throwIfAborted();
      response = await fetch(apiUrl + "/api/v1/system/health", {
        credentials: "omit", cache: "no-store", redirect: "error", signal: probe,
      });
      break;
    } catch {
      signal.throwIfAborted();
      if (probe.aborted || attempt >= 2) throw new Error("无法连接本机服务核验版本，请确认服务已启动后重试");
      await delay(150, undefined, { signal: probe }).catch(() => {});
    }
  }
  if (!response.ok) {
    await response.body?.cancel().catch(() => {});
    throw new Error(`本机服务健康检查失败（HTTP ${response.status}），请检查服务状态`);
  }
  let health: Record<string, unknown>;
  try { health = await response.json() as Record<string, unknown>; }
  catch {
    signal.throwIfAborted();
    if (probe.aborted) throw new Error("本机服务健康检查超时，请重试");
    throw new Error("本机服务健康检查响应格式异常，请检查服务是否正确启动");
  }
  signal.throwIfAborted();
  if (health?.status !== "ok" || health.edition !== edition.id ||
      JSON.stringify(health.features) !== JSON.stringify(edition.features)) {
    throw new Error("本机服务的版本或功能与桌面端不匹配，已停止连接");
  }
  // Two libraries of the same edition may be running under different data homes.
  // Never propagate JSON parse errors containing the connection's private fields.
  let connection;
  try { connection = connectionFile && JSON.parse(readFileSync(connectionFile, "utf8")); }
  catch { throw new Error("无法读取本机知识库连接信息"); }
  if (!health.instanceId || health.instanceId !== connection?.instanceId || connection.apiUrl !== apiUrl + "/api/v1") {
    throw new Error("本机服务与所选知识库实例不匹配，已停止连接");
  }
}
