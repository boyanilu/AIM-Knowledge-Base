// Read the build selection once. Only this profile and its optional image are staged.
const { createHash } = require("node:crypto");
const { existsSync, readFileSync } = require("node:fs");
const path = require("node:path");
const { readDesktopBrand, readEditionProfile } = require("../../../scripts/edition-profile.cjs");

const { AIM_EDITION_ID: id, SAG_EDITION_FILE: file } = process.env;
const profile = file !== undefined || id !== undefined ? readEditionProfile(file, id) : null;
const brand = profile ?? readDesktopBrand();
const image = profile && path.join(path.dirname(file), "icon.png");
const icon = profile ? (existsSync(image) ? image : null) : brand.icon;
const fingerprint = createHash("sha256")
  .update(JSON.stringify(profile ?? { web: brand.web, slogan: brand.slogan }))
  .update(icon ? readFileSync(icon) : "").digest("hex");
const resources = profile ? "build/editions/" + profile.id + "/resources" : "build/resources";
const product = process.platform === "win32" ? "AIM Knowledge Base" : "SAG";
module.exports = {
  profile, icon, fingerprint, resources, portalName: brand.web,
  productName: profile ? product + "-" + profile.id : product,
  release: profile ? "release/" + profile.id : "release",
};
