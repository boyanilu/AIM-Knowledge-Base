// Load the packaged browser module without a browser or a DSH installation.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import vm from "node:vm";
import editionProfile from "../../../scripts/edition-profile.cjs";

const root = process.argv[2] ?? dirname(import.meta.dirname);
const expected = process.argv[3] ? editionProfile.readEditionProfile(process.argv[3]) : {
  agent: "火箭结构设计智能体",
  slogan: "开始本次结构设计任务",
};

let captured;
vm.runInNewContext(readFileSync(join(root, "client.js"), "utf8"), {
  window: { __ModuleLoader__: { load(spec) { captured = spec; } } },
}, { filename: "client.js" });
const manifest = JSON.parse(readFileSync(join(root, "package.json"), "utf8"));
assert.equal(captured.id, manifest.name);
const client = captured.factory(name => {
  assert.equal(name, "react");
  return { createElement: (type, props, ...children) => ({ type, props, children }) };
});
assert.ok(client.inject.includes("slots"));

const registrations = new Map();
const slots = {
  inject(_name, register) { register(); },
  // A CLI installation may already have an enabled brand in the same profile.
  entries() { return [{ options: { priority: -1 } }]; },
  register(definition, component) {
    assert.ok(definition.priority < -1);
    assert.ok(!registrations.has(definition.name));
    registrations.set(definition.name, { definition, component });
  },
};
client.apply({ slots });
assert.deepEqual([...registrations.keys()].sort(), [
  "conversation.hero.brand.mark", "conversation.hero.headline", "sidebar.brand.mark", "sidebar.brand.name",
]);

const image = registrations.get("sidebar.brand.mark").component({ size: 24 });
assert.match(image.props.src, /^data:image\/png;base64,/);
assert.deepEqual(Buffer.from(image.props.src.split(",")[1], "base64"), readFileSync(join(root, "icon.png")));
assert.equal(image.props.width, 24);
assert.equal(image.props.alt, expected.agent + "标识");
const brandName = registrations.get("sidebar.brand.name").component();
assert.equal(brandName.children[0], expected.agent);
assert.equal(brandName.props.style.fontSize, "16px");
assert.equal(registrations.get("conversation.hero.brand.mark").component(), null);
const headline = registrations.get("conversation.hero.headline");
assert.ok(headline.definition.id);
assert.equal(headline.component().children[0], expected.slogan);
console.log(`dsh-brand client test passed: ${captured.id}, sidebar and home slots verified`);
