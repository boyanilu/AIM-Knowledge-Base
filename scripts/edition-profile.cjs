/** Validate the only public input shared by the Web, desktop and plugin builders. */
const { readFileSync } = require("node:fs");
const path = require("node:path");

function readEditionProfile(file, expectedId) {
  if (!file || !path.isAbsolute(file) || path.basename(file) !== "profile.json") {
    throw new Error("Expected an absolute edition profile.json path");
  }
  const id = path.basename(path.dirname(file));
  const profile = JSON.parse(readFileSync(file, "utf8"));
  if (!/^[a-z][a-z0-9-]{0,31}$/.test(id) || (expectedId !== undefined && expectedId !== id) ||
      profile?.id !== id || Object.keys(profile).length !== 5 ||
      ![profile.web, profile.agent, profile.slogan].every(s =>
        typeof s === "string" && s.trim() && [...s.trim()].length <= 100) ||
      !Array.isArray(profile.features) || profile.features.length > 1 ||
      profile.features.some(feature => feature !== "pcd")) {
    throw new Error("Invalid profile or unsupported features: " + id);
  }
  return { id, web: profile.web.trim(), agent: profile.agent.trim(),
    slogan: profile.slogan.trim(), features: profile.features };
}

// The public desktop uses the default artwork and copy without selecting an
// edition. In particular, never pass an edition ID or features to its runtime.
function readDesktopBrand() {
  const directory = path.resolve(__dirname, "../editions/default");
  const { web, slogan } = readEditionProfile(path.join(directory, "profile.json"), "default");
  return { web, slogan, icon: path.join(directory, "icon.png") };
}

module.exports = { readEditionProfile, readDesktopBrand };
