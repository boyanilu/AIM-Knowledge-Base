import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempDisposableSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { checkKnowledgeArchive, editionHome } from "./edition.mjs";
import { stageBrand, verifyBrand } from "./pack.mjs";

test("the bundle renders only its selected copy and icon, including literal JS replacement text", () => {
  using temp = mkdtempDisposableSync(join(tmpdir(), "dsh-edition-"));
  const dir = join(temp.path, "sample");
  const stage = join(temp.path, "stage");
  mkdirSync(dir);
  mkdirSync(stage);
  const file = join(dir, "profile.json");
  const agent = "示例 '$&' 智能体";
  writeFileSync(file, JSON.stringify({ id: "sample", web: "示例库", agent, slogan: '查询 "厚度"', features: [] }));
  const icon = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=", "base64");
  writeFileSync(join(dir, "icon.png"), icon);
  assert.throws(() => stageBrand(stage, file, "other"), /Invalid profile/);
  assert.equal(stageBrand(stage, file, "sample"), "sample");
  verifyBrand(stage, file);
  assert.deepEqual(readFileSync(join(stage, "icon.png")), icon);
  assert.doesNotMatch(readFileSync(join(stage, "client.js"), "utf8"), /火箭|结构设计/);
  assert.equal(JSON.parse(readFileSync(join(stage, "package.json"), "utf8")).name, "@aimlab/dsh-brand-sample");
  assert.equal(JSON.parse(readFileSync(join(stage, "locale", "zh.json"), "utf8")).meta.title, agent + "界面 · sample");
});

test("a mismatched marker, connection file or DSH home fails before installing plugins", () => {
  using temp = mkdtempDisposableSync(join(tmpdir(), "dsh-edition-"));
  const root = join(temp.path, "a");
  const file = join(root, "connection.json");
  const home = join(root, "dsh");
  mkdirSync(root);
  writeFileSync(file, "{}");
  writeFileSync(join(root, ".edition"), "a\n");
  const env = { AIM_EDITION_ID: "a", DSH_HOME: home, KG_DSH_CONNECTION_FILE: file, SAG_DSH_CONNECTION_FILE: file };
  assert.equal(editionHome(env), home);
  for (const changes of [{ AIM_EDITION_ID: "b" }, { DSH_HOME: join(temp.path, "b", "dsh") }, { KG_DSH_CONNECTION_FILE: "" }]) {
    assert.throws(() => editionHome({ ...env, ...changes }), /matching edition/);
  }
  writeFileSync(join(root, ".edition"), "b");
  assert.throws(() => editionHome(env), /matching edition/);
});

test("the same archive name cannot silently select a pre-edition KG plugin", () => {
  using temp = mkdtempDisposableSync(join(tmpdir(), "dsh-edition-"));
  const file = join(temp.path, "kg.tgz");
  const pack = () => execFileSync("tar", ["-czf", "kg.tgz", "package"], { cwd: temp.path });
  assert.throws(() => checkKnowledgeArchive(file), /run pack/);
  const discovery = join(temp.path, "package/lib/connection");
  const tools = join(temp.path, "package/lib/tools");
  mkdirSync(discovery, { recursive: true });
  mkdirSync(tools);
  writeFileSync(join(discovery, "discovery.js"), "process.env.SAG_EDITION_FILE");
  writeFileSync(join(tools, "pcd.js"), "'kg_search_pcd'");
  pack();
  assert.throws(() => checkKnowledgeArchive(file), /run pack/);
  writeFileSync(join(discovery, "discovery.js"), "process.env.SAG_EDITION_FILE && health.instanceId");
  pack();
  checkKnowledgeArchive(file);
});
