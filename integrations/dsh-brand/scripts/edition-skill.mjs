import { readFileSync } from "node:fs";

// Each edition ships one self-contained skill. Keep the two plain, single-line
// frontmatter fields readable without adding a YAML dependency to the host.
export const skillPath = "skills/kg-knowledge-qa/SKILL.md";

export function readSkill(file) {
  const text = readFileSync(file, "utf8").replaceAll("\r\n", "\n").trim();
  const match = /^---\nname: (kg-knowledge-qa)\ndescription: ([^\n]+)\n---\n([\s\S]+)$/.exec(text);
  if (!match || !match[2].trim() || !match[3].trim()) throw new Error("Invalid KG skill: " + file);
  return { name: match[1], description: match[2].trim(), content: match[3].trim() };
}

// Copied as the host entry of a named brand. The registry owns the registration
// and removes it together with the plugin, without writing into the user's home.
export function apply(ctx) {
  const { name } = JSON.parse(readFileSync(new URL("./package.json", import.meta.url), "utf8"));
  const edition = process.env.AIM_EDITION_ID;
  if (edition !== undefined && name !== "@aimlab/dsh-brand-" + edition) return;
  const skill = readSkill(new URL(skillPath, import.meta.url));
  ctx.inject(["skills"], scope => {
    scope.skills.register({ ...skill, source: "runtime" });
  });
}
