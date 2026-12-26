import { execFileSync } from 'node:child_process';
import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

// AIM tags and the three DSH package versions advance independently.
export const dshPackages = [
  ['@aimlab/dsh-kg', 'dsh-kg/packages/dsh-kg'],
  ['@aimlab/dsh-brand', 'dsh-brand'],
  ['@aimlab/dsh-no-web-search-preset', 'dsh-no-web-search-preset'],
].map(([name, directory]) => {
  const source = new URL(`../integrations/${directory}/package.json`, import.meta.url);
  const manifest = JSON.parse(readFileSync(source, 'utf8'));
  if (manifest.name !== name || manifest.author !== 'aimlab' || !/^\d+\.\d+\.\d+$/.test(manifest.version)) {
    throw new Error(`Invalid DSH release manifest for ${name}`);
  }
  const filename = `${name.slice(1).replace('/', '-')}-${manifest.version}.tgz`;
  return { name, version: manifest.version, filename };
});

export function verifyDshPackages(directory) {
  const files = readdirSync(directory, { withFileTypes: true });
  if (files.length !== dshPackages.length) throw new Error('Expected exactly three DSH archives');
  for (const { name, version, filename } of dshPackages) {
    if (!files.some((file) => file.isFile() && file.name === filename)) {
      throw new Error(`Missing DSH archive: ${filename}`);
    }
    const packed = JSON.parse(execFileSync('tar', ['-xOzf', filename, 'package/package.json'], {
      cwd: directory, encoding: 'utf8',
    }));
    if (packed.name !== name || packed.author !== 'aimlab' || packed.version !== version || packed.dsh?.bundle?.patch !== './cordis.patch.yml') {
      throw new Error(`Unexpected DSH package in ${filename}`);
    }
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [, , directory, downloadUrl] = process.argv;
  verifyDshPackages(directory);
  if (downloadUrl) {
    console.log('## DSH packages\n');
    console.log('Upgrading from `@aim-lab/dsh-kg`, `@aim-lab/dsh-brand` or `@local/dsh-no-web-search-preset`? Remove the corresponding old package in each profile before adding its `@aimlab` replacement. Keep the same `DSH_HOME` and update package names in custom patches.\n');
    console.log('| Download | Install from the download directory |\n| --- | --- |');
    for (const { filename } of dshPackages) {
      console.log(`| [${filename}](${downloadUrl}/${filename}) | \`dsh plugin --profile web add ./${filename}\` |`);
    }
    console.log();
  }
}
