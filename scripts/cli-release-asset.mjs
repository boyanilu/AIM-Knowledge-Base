import { execFileSync } from 'node:child_process';
import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

// The CLI follows its own release version, independently of AIM and the DSH packages.
const { name, version, author } = JSON.parse(readFileSync(new URL('../integrations/aimkb-cli/package.json', import.meta.url)));
if (name !== '@aimlab/aimkb-cli' || author !== 'aimlab' || !/^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/.test(version)) {
  throw new Error('Expected a stable @aimlab/aimkb-cli manifest');
}
const filename = `${name.slice(1).replace('/', '-')}-${version}.tgz`;
export const cliPackage = { name, version, filename };

export function verifyCliPackage(directory) {
  const files = readdirSync(directory, { withFileTypes: true });
  if (files.length !== 1 || !files[0].isFile() || files[0].name !== filename) {
    throw new Error(`Expected only the CLI archive ${filename}`);
  }
  const options = { cwd: directory, encoding: 'utf8' };
  const entries = execFileSync('tar', ['-tzf', filename], options).split(/\r?\n/);
  for (const entry of ['package.json', 'dist/cli.js', 'dist/skills/aimkb-cli/SKILL.md']) {
    if (entries.filter(file => file === `package/${entry}`).length !== 1) {
      throw new Error(`Missing or duplicate CLI archive entry: ${entry}`);
    }
  }
  const packed = JSON.parse(execFileSync('tar', ['-xOzf', filename, 'package/package.json'], options));
  if (packed.name !== name || packed.author !== author || packed.version !== version || packed.bin?.aimkb !== 'dist/cli.js') {
    throw new Error(`Unexpected CLI package in ${filename}`);
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [, , directory, downloadUrl] = process.argv;
  verifyCliPackage(directory);
  if (downloadUrl) {
    console.log('## Personal AIM-KB CLI\n');
    console.log('If you installed `@aim-lab/aimkb-cli` globally, run `npm uninstall -g @aim-lab/aimkb-cli` first to free the `aimkb` command. Your profiles and keychain entries are retained.\n');
    console.log(`Download [${filename}](${downloadUrl}/${filename}) and run with Node.js 24 and npm.\n`);
    console.log('```sh');
    console.log(`npm install -g --ignore-scripts ./${filename}`);
    console.log('aimkb --json version');
    console.log('```\n');
  }
}
