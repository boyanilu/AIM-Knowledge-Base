/** Validate the only public input shared by the Web, desktop and plugin builders. */
const { readFileSync } = require("node:fs");
const path = require("node:path");

// Match EditionProfile's Unicode White_Space rule, including U+0085 and
// excluding U+FEFF. String.trim() treats those two characters differently.
function label(value) {
  if (typeof value !== "string") return "";
  return value.replace(/^\p{White_Space}+|\p{White_Space}+$/gu, "");
}

function readEditionProfile(file, expectedId) {
  if (!file || !path.isAbsolute(file) || path.basename(file) !== "profile.json") {
    throw new Error("Expected an absolute edition profile.json path");
  }
  const id = path.basename(path.dirname(file));
  const profile = JSON.parse(readFileSync(file, "utf8"));
  const web = label(profile?.web);
  const agent = label(profile?.agent);
  const slogan = label(profile?.slogan);
  if (!/^[a-z][a-z0-9-]{0,31}$/.test(id) || (expectedId !== undefined && expectedId !== id) ||
      profile?.id !== id || Object.keys(profile).length !== 5 ||
      ![web, agent, slogan].every(s => s && [...s].length <= 100) ||
      !Array.isArray(profile.features) || new Set(profile.features).size !== profile.features.length ||
      profile.features.some(feature => !["pcd", "jev"].includes(feature))) {
    throw new Error("Invalid profile or unsupported features: " + id);
  }
  return { id, web, agent, slogan, features: profile.features };
}

// The public desktop uses the default artwork and copy without selecting an
// edition. In particular, never pass an edition ID or features to its runtime.
function readDesktopBrand() {
  const directory = path.resolve(__dirname, "../editions/default");
  const { web, slogan } = readEditionProfile(path.join(directory, "profile.json"), "default");
  return { web, slogan, icon: path.join(directory, "icon.png") };
}

module.exports = { readEditionProfile, readDesktopBrand };
