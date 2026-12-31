import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { EventEmitter } from "node:events";
import { createRequire } from "node:module";
import * as fs from "node:fs";
import { execFileSync } from "node:child_process";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { runInNewContext } from "node:vm";
import test from "node:test";

const defaultTitle = JSON.parse(fs.readFileSync(new URL("../../../editions/default/profile.json", import.meta.url), "utf8")).web;

test("local startup pages use one knowledge-base title before a profile is selected", () => {
  const splash = fs.readFileSync(new URL("../assets/splash.html", import.meta.url), "utf8");
  const manager = fs.readFileSync(new URL("../assets/workspaces.html", import.meta.url), "utf8");
  for (const page of [splash, manager]) {
    assert.ok(page.includes(`<title>${defaultTitle}`));
    assert.ok(page.includes(`id="product">${defaultTitle}<`));
    assert.doesNotMatch(page, /商火|火箭|飞机制造|北航|shanghuo|beihang/i);
  }
  assert.doesNotMatch(splash, /knowledge base|智能体/i);
});

// Execute the compiled real main/updater startup; replace Electron and network boundaries only.
for (const scenario of ["fresh", "unset", "nas", "edition"] as const) test(`${scenario} startup restores its workspace without opening connection settings`, async t => {
  const directory = fs.realpathSync(fs.mkdtempSync(path.join(tmpdir(), "sag-main-startup-")));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const output = path.join(directory, "compiled");
  const resourcesPath = path.join(directory, "win-unpacked", "resources");
  const profile = JSON.stringify({ id: "b", web: "飞机制造工艺知识库", features: ["pcd"] });
  const image = fs.readFileSync(new URL("../../../editions/b/icon.png", import.meta.url));
  const brandIcon = path.join(resourcesPath, "editions", "b", "icon.png");
  const aimEdition = scenario === "edition"
    ? { id: "b", fingerprint: createHash("sha256").update(profile).update(image).digest("hex") }
    : undefined;
  if (aimEdition) {
    const brand = path.join(resourcesPath, "editions", "b");
    fs.mkdirSync(brand, { recursive: true });
    fs.writeFileSync(path.join(brand, "profile.json"), profile);
    fs.writeFileSync(brandIcon, image);
  }
  execFileSync(process.execPath, [fileURLToPath(new URL("../node_modules/typescript/bin/tsc", import.meta.url)),
    "--project", fileURLToPath(new URL("../tsconfig.json", import.meta.url)), "--outDir", output]);
  const loadCompiled = createRequire(path.join(output, "main.js"));
  const { WorkspaceProfiles } = await import("../src/workspace-profiles.ts");
  const profiles = new WorkspaceProfiles(directory);
  if (scenario !== "fresh") {
    const nas = profiles.save({ name: "Saved NAS", webUrl: "https://nas.example/app/sag", deployment: "fnos" });
    profiles.activate(nas.id);
    if (scenario === "unset") {
      const file = path.join(directory, "workspace-profiles.json");
      const state = JSON.parse(fs.readFileSync(file, "utf8")); state.activeId = null;
      fs.writeFileSync(file, JSON.stringify(state));
    }
  }
  const handlers = new Map<string, unknown>(); const scheduled: Array<() => void> = [];
  const windows: Window[] = []; let checks = 0; let localStarts = 0;
  const stopping = Promise.withResolvers<void>(), resume = Promise.withResolvers<void>();
  const starting = Promise.withResolvers<void>(), ready = Promise.withResolvers<void>();
  const cleared: string[] = [];
  let menu: Array<{ label?: string; submenu?: Array<{ label?: string; click?: () => void }> }> = [];
  class Window extends EventEmitter {
    file = "";
    pageBrand?: { product: string; icon: string; localOnly: string };
    url = "";
    destroyed = false;
    title = "";
    webContents = { on() {}, setWindowOpenHandler() {}, send() {}, mainFrame: { url: "" }, getURL: () => this.file };
    readonly options: { title?: string; icon?: string; webPreferences?: { additionalArguments?: string[]; preload?: string } };
    constructor(options: typeof this.options = {}) { super(); this.options = options; windows.push(this); }
    async loadFile(file: string, options?: { query: Window["pageBrand"] }) {
      this.file = file;
      this.webContents.mainFrame.url = file;
      this.pageBrand = options?.query;
    }
    async loadURL(url: string) { this.url = url; }
    isDestroyed() { return this.destroyed; }
    destroy() { this.destroyed = true; this.emit("closed"); }
    close() {}
    show() {}
    focus() {}
    reload() {}
    setTitle(title: string) { this.title = title; }
  }
  const paths = new Map<string, string>();
  const productName = process.platform === "win32" ? "AIM Knowledge Base-b" : "SAG-b";
  if (aimEdition) paths.set("userData", path.join(directory, productName));
  const app = Object.assign(new EventEmitter(), {
    isPackaged: true, requestSingleInstanceLock: () => true, whenReady: async () => {},
    getPath: (name: string) => paths.get(name) ?? directory, getAppPath: () => directory, getVersion: () => "1.9.1", quit() {},
    setPath(name: string, value: string) { paths.set(name, value); }, setName() {}, setAppUserModelId() {},
  });
  const nativeUpdater = new EventEmitter();
  const autoUpdater = Object.assign(new EventEmitter(), { checkForUpdates: async () => { checks++; } });
  const logger = { initialize() {}, info() {}, error() {}, transports: { file: { maxSize: 0 } } };
  const electron = { app, BrowserWindow: Window, autoUpdater: nativeUpdater,
    ipcMain: { handle: (name: string, handler: unknown) => handlers.set(name, handler), removeHandler: (name: string) => handlers.delete(name) },
    Menu: { setApplicationMenu() {}, buildFromTemplate: (items: typeof menu) => { menu = items; return []; } }, dialog: {}, shell: {},
    session: { fromPartition: (id: string) => ({ clearStorageData: async () => { cleared.push(id); } }) } };
  const timer = (callback: () => void) => { scheduled.push(callback); return { unref() {} }; };
  const updaterExports: Record<string, unknown> = {};
  runInNewContext(fs.readFileSync(path.join(output, "updater.js"), "utf8"), {
    exports: updaterExports, process: { resourcesPath: "/controlled-resources", platform: process.platform },
    setTimeout: timer, setInterval: timer, clearTimeout() {}, clearInterval() {},
    require: (id: string) => id === "electron" ? electron : id === "electron-updater" ? { autoUpdater }
      : id === "electron-log/main" ? logger : id === "node:fs" ? { existsSync: () => true } : loadCompiled(id),
  });
  runInNewContext(fs.readFileSync(path.join(output, "main.js"), "utf8"), {
    exports: {}, process: { resourcesPath, platform: process.platform }, __dirname: output, URL,
    require: (id: string) => id === "electron" ? electron : id === "electron-log/main" ? logger
      : id === "../package.json" ? { aimEdition, productName, description: defaultTitle } : id === "./updater" ? updaterExports : id === "./runtime" ? {
        async startPackagedRuntime() {
          localStarts++;
          if (scenario === "nas") { starting.resolve(); await ready.promise; }
          return { webUrl: "http://127.0.0.1:3000",
            apiUrl: "http://127.0.0.1:49152", failure: new Promise(() => {}),
            stop: async () => { stopping.resolve(); await resume.promise; }, inspectActivity: async () => false };
        },
      } : id === "./fnos-host-context" ? { FnOsHostContext: class {
        ready = async () => true; close() {} closeProfile() {} hide() {}
      } } : loadCompiled(id),
  });
  for (let attempt = 0; attempt < 30 && !windows.some(window => window.url); attempt++) {
    await new Promise(resolve => setImmediate(resolve));
  }
  assert.equal(windows.some(window => window.file.endsWith("workspaces.html")), false);
  assert.equal(windows.find(window => window.url)?.url, scenario === "nas"
    ? "https://nas.example/app/sag/chat" : "http://127.0.0.1:3000");
  assert.equal(localStarts, scenario === "nas" ? 0 : 1);
  const main = windows.find(window => window.url);
  if (scenario === "fresh") {
    const splash = windows.find(window => window.file.endsWith("splash.html"));
    assert.equal(splash?.options.title, defaultTitle);
    assert.equal(main?.options.title, splash.options.title);
  }
  const preferences = main?.options.webPreferences;
  assert.deepEqual(Array.from(preferences?.additionalArguments ?? []), scenario === "nas" ? [] : ["--sag-api-port=49152"]);
  if (scenario === "nas") assert.equal(preferences?.preload, undefined);
  assert.equal(scheduled.length, aimEdition ? 0 : 1, "only ordinary builds use the shared updater");
  assert.ok(handlers.has("desktop:get-update-state"));
  scheduled[0]?.(); await Promise.resolve();
  assert.equal(checks, aimEdition ? 0 : 1);
  if (aimEdition) {
    assert.equal(main?.options.title, "飞机制造工艺知识库");
    assert.equal(paths.get("sessionData"), paths.get("userData"));
    assert.equal(paths.get("userData"), path.join(directory, productName));
  }
  menu.find(item => item.label === "工作区")?.submenu?.[0].click?.();
  assert.ok(windows.some(window => window.file.endsWith("workspaces.html")), "connection settings remain an optional menu action");
  for (const window of windows) {
    assert.equal(window.options.icon, path.join(directory, "assets", "aim.png"));
    if (window.file) {
      assert.equal(window.pageBrand?.product, aimEdition ? "飞机制造工艺知识库" : defaultTitle);
      assert.equal(window.pageBrand?.localOnly, aimEdition ? "1" : "0");
      assert.equal(window.pageBrand?.icon, aimEdition ? pathToFileURL(brandIcon).href : "");
    }
  }
  const sender = windows.find(window => window.file.endsWith("workspaces.html"))!.webContents;
  const invoke = (channel: string, value: unknown) => {
    const handler = handlers.get(channel);
    assert.ok(typeof handler === "function", channel);
    return handler({ sender, senderFrame: sender.mainFrame }, value);
  };
  if (scenario === "fresh") await t.test("menu retry preserves a switch and a rejected edit leaves its window intact", async () => {
    const input = { name: "Demo", webUrl: "https://demo.example", deployment: "standard" };
    const remote = await invoke("workspace:save", input);
    const opening = invoke("workspace:open", remote.id);
    await stopping.promise;
    menu.find(item => item.label === "工作区")!.submenu![1].click!();
    resume.resolve();
    assert.equal((await opening).opened, true);
    assert.equal(main?.destroyed, true);
    const current = windows.find(window => !window.destroyed && window.url)!;
    assert.equal(current.url, input.webUrl + "/chat");
    const before = profiles.read();
    assert.equal(before.activeId, remote.id);

    await assert.rejects(invoke("workspace:save", { ...input, id: remote.id, webUrl: input.webUrl + "/?lang=zh" }), /查询参数/);
    assert.deepEqual(profiles.read(), before);
    assert.equal(current.destroyed, false);
    await invoke("workspace:save", { ...input, id: remote.id, name: "Renamed" });
    assert.equal(current.destroyed, false);
    assert.match(current.title, /Renamed/);
    assert.deepEqual(cleared, []);
    await invoke("workspace:save", { ...input, id: remote.id, webUrl: "https://new.example" });
    assert.equal(current.destroyed, true);
    assert.deepEqual(cleared, [remote.partition]);
  });
  if (scenario === "nas") await t.test("removing the old remote during startup leaves no orphan local service or window", async () => {
    const opening = invoke("workspace:open", "local");
    await starting.promise;
    await invoke("workspace:remove", profiles.read().activeId);
    ready.resolve();
    await stopping.promise;
    resume.resolve();
    assert.equal((await opening).opened, false);
    assert.equal(profiles.read().activeId, null);
    assert.equal(windows.some(window => !window.destroyed && window.url), false);
  });
});
