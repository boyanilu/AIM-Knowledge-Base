import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const webRoot = fileURLToPath(new URL("../../web/", import.meta.url));

function brandImage(desktop: boolean): { src: string; srcSet?: string; env: Record<string, string> } {
  const env = { ...process.env };
  delete env.SAG_DESKTOP_BUILD;
  delete env.SAG_EDITION_FILE;
  delete env.NEXT_PUBLIC_AIM_EDITION;
  if (desktop) env.SAG_DESKTOP_BUILD = "true";
  return JSON.parse(execFileSync(process.execPath, ["--input-type=module", "-e", `
    import config from './next.config.mjs';
    import imageProps from 'next/dist/shared/lib/get-img-props.js';
    import imageDefaults from 'next/dist/shared/lib/image-config.js';
    import imageLoader from 'next/dist/shared/lib/image-loader.js';
    const result = imageProps.getImgProps({ src: '/icon.png', alt: '', width: 32, height: 32 }, {
      defaultLoader: imageLoader.default,
      imgConf: { ...imageDefaults.imageConfigDefault, ...config.images },
    });
    console.log(JSON.stringify({ ...result.props, env: config.env }));
  `], { cwd: path.resolve(webRoot), env, encoding: "utf8" }));
}

test("desktop brand image bypasses the optimizer that writes into the signed bundle", () => {
  const image = brandImage(true);
  assert.equal(image.src, "/icon.png");
  assert.equal(image.srcSet, undefined);
  assert.equal(image.env.NEXT_PUBLIC_AIM_PRODUCT, "AIM 知识库");
  assert.equal(image.env.NEXT_PUBLIC_AIM_CUSTOM_ICON, "1");
  assert.equal(image.env.NEXT_PUBLIC_AIM_EDITION, "");
  assert.equal(image.env.NEXT_PUBLIC_AIM_PCD, "0");
});

test("ordinary Web deployments retain responsive image optimization", () => {
  const image = brandImage(false);
  assert.match(image.src, /^\/_next\/image\?/);
  assert.match(image.srcSet ?? "", /\/_next\/image\?/);
  assert.equal(image.env.NEXT_PUBLIC_AIM_PRODUCT, "火箭结构设计知识库");
});
