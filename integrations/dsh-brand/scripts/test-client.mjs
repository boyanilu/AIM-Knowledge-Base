// Load client.js outside DSH with a minimal module-loader and slot stub, then assert
// the bundle registers exactly the three brand slots and renders the expected copy.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import editionProfile from "../../../scripts/edition-profile.cjs";

const root = process.argv[2] ?? dirname(dirname(fileURLToPath(import.meta.url)));
const expected = process.argv[3] ? editionProfile.readEditionProfile(process.argv[3]) : {
  agent: "火箭总体结构辅助设计智能体",
  slogan: "开始本次结构设计任务",
};
const failures = [];
const check = (condition, message) => {
  if (!condition) failures.push(message);
};

let captured = null;
const observers = [];
const title = { childElementCount: 0, textContent: "  探索未至之境  " };
const badge = { childElementCount: 0, textContent: "预览版" };
const group = { firstElementChild: title, lastElementChild: badge };

function heroAnchor(main) {
  return {
    closest(selector) {
      assert.equal(selector, '[data-slot="conversation.hero.brand.mark"]');
      return {
        closest(variant) {
          assert.equal(variant, '[data-conversation-variant="main"]');
          return main ? {} : null;
        },
        parentElement: { nextElementSibling: group },
      };
    },
  };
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
  MutationObserver: class {
    constructor(callback) {
      this.callback = callback;
      this.disconnects = 0;
      observers.push(this);
    }
    observe(target, options) {
      assert.equal(target, group, "only observe the mounted hero title group");
      assert.ok(options.childList && options.characterData && options.subtree);
    }
    disconnect() { this.disconnects += 1; }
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
check(captured?.id === "@aimlab/dsh-brand", `unexpected module id: ${captured?.id}`);

const registrations = [];
const slots = {
  inject(_name, register) {
    register();
  },
  register(definition, component) {
    registrations.push({ definition, component });
  },
};

const module = captured.factory(context.require);
check(Array.isArray(module.inject) && module.inject.includes("slots"), "factory must inject 'slots'");
module.apply({ slots });

const names = registrations.map((entry) => entry.definition.name).sort();
check(
  JSON.stringify(names) ===
    JSON.stringify(["conversation.hero.brand.mark", "sidebar.brand.mark", "sidebar.brand.name"]),
  `unexpected slot registrations: ${names.join(", ")}`,
);

const brandName = registrations.find((entry) => entry.definition.name === "sidebar.brand.name");
const brandElement = brandName.component();
check(
  brandElement.children[0] === expected.agent,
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
assert.equal(image.props.alt, expected.id ? expected.agent + "标识" : "结构设计助手标识");

const hero = registrations.find((entry) => entry.definition.name === "conversation.hero.brand.mark");
const marker = hero.component();
assert.equal(marker.props.hidden, true, "home mark must be hidden");
const mount = marker.props.ref;
assert.equal(mount(heroAnchor(false)), undefined, "embedded conversations keep their own title");
assert.equal(mount(null), undefined, "React may clear a ref that returned no cleanup");
assert.equal(observers.length, 0);

const dispose = mount(heroAnchor(true));
assert.equal(title.textContent, expected.slogan);
const [observer] = observers;
const replacement = { childElementCount: 0, textContent: "Into the Unknown" };
group.firstElementChild = replacement;
observer.callback();
assert.equal(title.textContent, "  探索未至之境  ", "the previous node must recover its exact text");
assert.equal(replacement.textContent, expected.slogan, "a rerendered headline must be updated");
observer.callback();
dispose();
assert.equal(observer.disconnects, 1);
assert.equal(replacement.textContent, "Into the Unknown", "unmount must restore the latest original text");

const disposeAgain = mount(heroAnchor(true));
assert.equal(replacement.textContent, expected.slogan);
replacement.textContent = "宿主更新后的标语";
observers[1].callback();
disposeAgain();
assert.equal(observers[1].disconnects, 1);
assert.equal(replacement.textContent, "宿主更新后的标语", "cleanup must preserve newer host text");
assert.equal(badge.textContent, "预览版");

if (failures.length > 0) {
  console.error("dsh-brand client test failed:");
  for (const failure of failures) console.error(`  - ${failure}`);
  process.exit(1);
}

console.log(`dsh-brand client test passed: ${registrations.length} slots, brand name and slogan lifecycle verified`);
