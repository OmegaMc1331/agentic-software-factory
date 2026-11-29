import { spawnSync } from 'node:child_process';
import { readFile, realpath, stat } from 'node:fs/promises';
import { createRequire } from 'node:module';
import path from 'node:path';
import { launchFactory } from '../v2_p13/browser-diagnostics.mjs';

async function probe() {
  const proof = process.env.ASF_P13_BINARY_VERIFICATION;
  if (!proof) throw new Error();
  const completed = await launchFactory(process.env.ASF_P13_BINARY, proof, (command, descriptors) => {
    if (command !== '/proc/self/fd/3' || descriptors.length !== 1) throw new Error();
    return spawnSync(command, ['--version'], { stdio: ['ignore', 'ignore', 'ignore', ...descriptors], timeout: 12000 });
  });
  if (completed.error || completed.status !== 0 || completed.signal !== null) throw new Error();
  return { launchDescriptorVerified: true, probeExit: completed.status, binarySha256: JSON.parse(proof).sha256 };
}

async function installed() {
  const require = createRequire(path.resolve('apps/dashboard/package.json'));
  const playwright = require('playwright/package.json');
  const core = require.resolve('playwright-core/package.json');
  const catalog = JSON.parse(await readFile(path.join(path.dirname(core), 'browsers.json'), 'utf8'));
  const entries = catalog.browsers.filter(browser => browser.name === 'firefox');
  const info = entries[0];
  if (playwright.version !== '1.64.1' || require(core).version !== '1.64.1' || entries.length !== 1 ||
      info.revision !== '1555' || info.browserVersion !== '157.0') throw new Error();
  const directory = await realpath(process.env.PLAYWRIGHT_BROWSERS_PATH);
  const expected = path.join(directory, 'firefox-1555', 'firefox', 'firefox');
  const executable = await realpath(require('playwright').firefox.executablePath());
  const current = await stat(executable);
  if (executable !== expected || !current.isFile() || !(current.mode & 0o100)) throw new Error();
  return { playwrightVersion: playwright.version, catalogBrowserVersion: info.browserVersion,
    firefoxRevision: info.revision, installedExecutableMatched: true };
}

try {
  const operation = { probe, installed }[process.argv[2]];
  if (process.argv.length !== 3 || !Object.hasOwn({ probe, installed }, process.argv[2])) throw new Error();
  console.log(JSON.stringify(await operation()));
} catch {
  process.exitCode = 1;
}
