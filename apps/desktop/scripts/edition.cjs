// Read the build selection once. Only this profile and its optional image are staged.
const { createHash } = require("node:crypto");
const { existsSync, readFileSync } = require("node:fs");
const path = require("node:path");
const { readEditionProfile } = require("../../../scripts/edition-profile.cjs");

const { AIM_EDITION_ID: id, SAG_EDITION_FILE: file } = process.env;
const profile = file !== undefined || id !== undefined ? readEditionProfile(file, id) : null;
const image = profile && path.join(path.dirname(file), "icon.png");
const icon = image && existsSync(image) ? image : null;
const fingerprint = profile && createHash("sha256")
  .update(JSON.stringify(profile)).update(icon ? readFileSync(icon) : "").digest("hex");
const resources = profile ? "build/editions/" + profile.id + "/resources" : "build/resources";
const product = process.platform === "win32" ? "AIM Knowledge Base" : "SAG";
module.exports = {
  profile, icon, fingerprint, resources,
  productName: profile ? product + "-" + profile.id : product,
  release: profile ? "release/" + profile.id : "release",
};
