import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempDisposableSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";
import { checkKnowledgeArchive, editionHome } from "./edition.mjs";
import { readSkill, skillPath } from "./edition-skill.mjs";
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
  assert.equal(JSON.parse(readFileSync(join(stage, "locale", "zh.json"), "utf8")).meta.title, agent + "界面");
  assert.equal(JSON.parse(readFileSync(join(stage, "locale", "en.json"), "utf8")).meta.title, agent + " interface");
  assert.deepEqual(readSkill(join(stage, skillPath)), readSkill(join(import.meta.dirname, "../../..", skillPath)));
});

test("each brand includes only its own instructions and skips a different pinned edition", async () => {
  using temp = mkdtempDisposableSync(join(tmpdir(), "dsh-skills-"));
  const repo = join(import.meta.dirname, "../../..");
  const shared = readSkill(join(repo, skillPath));
  const previous = process.env.AIM_EDITION_ID;
  try {
    for (const [id, other] of [["a", "b"], ["b", "a"]]) {
      const stage = join(temp.path, id);
      mkdirSync(stage);
      stageBrand(stage, join(repo, "editions", id, "profile.json"), id);
      const custom = readSkill(join(repo, "editions", id, skillPath));
      const skill = readSkill(join(stage, skillPath));
      assert.equal(skill.description, custom.description);
      assert.equal(skill.content, custom.content + "\n\n" + shared.content);
      assert.doesNotMatch(skill.description + skill.content, /jev|typesafe/i);
      assert.doesNotMatch(skill.description + skill.content, id === "a" ? /kg_search_pcd|\bCPS\b|钻铆/ : /火箭|rocket/i);
      const brand = await import(pathToFileURL(join(stage, "index.js")));
      process.env.AIM_EDITION_ID = other;
      brand.apply({ inject: () => assert.fail("mismatched brand attempted to register a skill") });
    }
  } finally {
    if (previous === undefined) delete process.env.AIM_EDITION_ID;
    else process.env.AIM_EDITION_ID = previous;
  }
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
