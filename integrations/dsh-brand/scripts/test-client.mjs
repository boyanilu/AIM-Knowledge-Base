// Load client.js outside DSH with a minimal module-loader and slot stub, then assert
// the bundle registers exactly the three brand slots and renders the expected copy.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const root = dirname(dirname(fileURLToPath(import.meta.url)));
const failures = [];
const check = (condition, message) => {
  if (!condition) failures.push(message);
};

let captured = null;
const selector = "[data-conversation-content] .WOwLGG_root .WOwLGG_headline > .WOwLGG_titleGroup > span:first-child";
const headline = { childElementCount: 0, textContent: "  探索未至之境  " };
const elsewhere = { childElementCount: 0, textContent: "探索未至之境" };
let currentHeadline = null;
const frames = new Map();
const observers = [];
let nextFrameId = 0;

function flushFrames() {
  const pending = [...frames.values()];
  frames.clear();
  for (const callback of pending) callback();
}

const context = {
  console,
  window: {
    __ModuleLoader__: {
      load(spec) {
        captured = spec;
      },
    },
  },
  document: {
    body: {},
    querySelector(value) {
      assert.equal(value, selector, "the lookup must be scoped to the 0.2.2-rc.5 homepage");
      return currentHeadline;
    },
    querySelectorAll: () => [headline, elsewhere],
  },
  MutationObserver: class {
    constructor(callback) {
      this.callback = callback;
      this.disconnects = 0;
      observers.push(this);
    }
    observe(target, options) {
      assert.equal(target, context.document.body);
      assert.ok(options.childList && options.characterData && options.subtree);
    }
    disconnect() { this.disconnects += 1; }
  },
  requestAnimationFrame(callback) {
    const id = nextFrameId++;
    frames.set(id, callback);
    return id;
  },
  cancelAnimationFrame(id) {
    assert.ok(frames.delete(id), "disposal must cancel the queued RAF");
  },
  require: (name) => {
    if (name !== "react") throw new Error(`unexpected require: ${name}`);
    return {
      createElement: (type, props, ...children) => {
        const element = { type, props: props ?? {}, children };
        return element;
      },
    };
  },
};

vm.createContext(context);
vm.runInContext(readFileSync(join(root, "client.js"), "utf8"), context, { filename: "client.js" });

check(captured !== null, "client.js did not call window.__ModuleLoader__.load");
check(captured?.id === "@aim-lab/dsh-brand", `unexpected module id: ${captured?.id}`);

const registrations = [];
const slots = {
  inject(_name, register) {
    register();
  },
  register(definition, component) {
    registrations.push({ definition, component });
  },
};
const effects = [];

const module = captured.factory(context.require);
check(Array.isArray(module.inject) && module.inject.includes("slots"), "factory must inject 'slots'");
module.apply({ slots, effect: (callback, label) => effects.push({ callback, label }) });

const names = registrations.map((entry) => entry.definition.name).sort();
check(
  JSON.stringify(names) ===
    JSON.stringify(["conversation.hero.brand.mark", "sidebar.brand.mark", "sidebar.brand.name"]),
  `unexpected slot registrations: ${names.join(", ")}`,
);

const brandName = registrations.find((entry) => entry.definition.name === "sidebar.brand.name");
const brandElement = brandName.component();
check(
  brandElement.children[0] === "火箭总体结构辅助设计智能体",
  `unexpected brand name: ${brandElement.children[0]}`,
);

const emblem = registrations.find((entry) => entry.definition.name === "sidebar.brand.mark");
check(Boolean(emblem), "sidebar.brand.mark must be registered");
const image = emblem.component({ size: 24 });
check(String(image.props.src).startsWith("data:image/png;base64,"), "emblem must be an inline PNG data URI");
check(
  Buffer.from(image.props.src.split(",")[1], "base64").equals(readFileSync(join(root, "icon.png"))),
  "sidebar mark must match the packaged icon",
);
check(image.props.width === 24, `sidebar emblem should render at slot size, got ${image.props.width}`);

const hero = registrations.find((entry) => entry.definition.name === "conversation.hero.brand.mark");
check(hero.component() === null, "home mark must render nothing");

check(effects.length === 1, "the headline swap must be registered as one effect");
const install = effects[0].callback;
const dispose = install();
const [observer] = observers;
observer.callback();
assert.equal(frames.size, 1, "several mutations should share the initial frame");
flushFrames();
assert.equal(elsewhere.textContent, "探索未至之境", "outside text must survive when the homepage is absent");

currentHeadline = headline;
observer.callback();
flushFrames();
assert.equal(headline.textContent, "开始本次结构设计任务");
assert.equal(elsewhere.textContent, "探索未至之境", "outside text must survive when the homepage is present");

const replacement = { childElementCount: 0, textContent: "Into the Unknown" };
currentHeadline = replacement;
observer.callback();
flushFrames();
assert.equal(headline.textContent, "  探索未至之境  ", "the previous node must recover its exact text");
assert.equal(replacement.textContent, "开始本次结构设计任务", "a rerendered headline must be updated");

observer.callback();
const [lateFrame] = frames.values();
dispose();
dispose();
assert.equal(observer.disconnects, 1);
assert.equal(frames.size, 0);
assert.equal(replacement.textContent, "Into the Unknown", "hot unload must restore the latest original text");
observer.callback();
assert.equal(frames.size, 0, "a late observer callback must not schedule work");
lateFrame();
assert.equal(replacement.textContent, "Into the Unknown", "a late frame must not write after hot unload");

const disposeAgain = install();
flushFrames();
assert.equal(replacement.textContent, "开始本次结构设计任务", "re-enabling must start a fresh effect");
replacement.textContent = "宿主更新后的标语";
disposeAgain();
assert.equal(observers[1].disconnects, 1);
assert.equal(replacement.textContent, "宿主更新后的标语", "cleanup must preserve newer host text");
assert.equal(elsewhere.textContent, "探索未至之境");

const disposeBeforeFirstFrame = install();
assert.equal(frames.size, 1);
disposeBeforeFirstFrame();
assert.equal(frames.size, 0, "disposal before the initial frame must cancel that frame too");

if (failures.length > 0) {
  console.error("dsh-brand client test failed:");
  for (const failure of failures) console.error(`  - ${failure}`);
  process.exit(1);
}

console.log(`dsh-brand client test passed: ${registrations.length} slots, brand name and slogan lifecycle verified`);
