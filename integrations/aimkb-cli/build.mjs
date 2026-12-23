import { copyFile, mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const root = new URL("./", import.meta.url);
await build({
  absWorkingDir: fileURLToPath(root),
  entryPoints: ["src/app/main.ts"],
  outfile: "dist/cli.js",
  bundle: true,
  format: "esm",
  platform: "node",
  target: "node20.19",
  packages: "external",
  banner: { js: "#!/usr/bin/env node" },
});

// Ship the same instructions that both agents use from a source checkout.
const skill = new URL("dist/skills/aimkb-cli/", root);
await mkdir(skill, { recursive: true });
await copyFile(new URL("../../skills/aimkb-cli/SKILL.md", root), new URL("SKILL.md", skill));
