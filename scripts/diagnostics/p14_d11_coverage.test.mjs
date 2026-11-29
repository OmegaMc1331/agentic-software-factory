import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { createRequire } from 'node:module';
import test from 'node:test';

const root = new URL('../../', import.meta.url);
const require = createRequire(new URL('apps/dashboard/package.json', root));
const yaml = require('js-yaml');
const read = path => readFileSync(new URL(path, root), 'utf8');
const getWorkflow = path => yaml.load(read(`.github/workflows/${path}`));
const branch = 'codex/v2-p14-d11-diagnostics';
const firstCreation = "github.repository_id == '1331414491' && github.event.created && github.run_attempt == 1";

function job(label, timeout, lane) {
  const steps = [
    { uses: 'actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803',
      with: { ref: '${{ github.sha }}', 'fetch-depth': 2, 'persist-credentials': false } },
    { uses: 'actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1', with: { 'python-version': '3.14.5' } },
  ];
  if (lane === 'intel') {
    steps.push({
      uses: 'actions/setup-node@249970729cb0ef3589644e2896645e5dc5ba9c38',
      with: { 'node-version-file': '.node-version', 'package-manager-cache': false },
    });
  }
  steps.push({ run: `python -B scripts/diagnostics/p14_d11.py ${lane}` });
  return { if: firstCreation, 'runs-on': label, 'timeout-minutes': timeout, steps };
}

function coverage(workflow) {
  assert.deepEqual(workflow, {
    name: 'P14-D11 native terminal and isolation diagnostics',
    on: { push: { branches: [branch] } },
    permissions: { contents: 'read' },
    concurrency: { group: 'p14-d11-diagnostics', 'cancel-in-progress': false },
    env: { CARGO_INCREMENTAL: '0', CARGO_BUILD_JOBS: '1', CARGO_PROFILE_DEV_DEBUG: '0',
      CARGO_PROFILE_TEST_DEBUG: '0', PYTHONDONTWRITEBYTECODE: '1' },
    jobs: { windows: job('windows-2025', 60, 'windows'), intel: job('macos-15-intel', 210, 'intel') },
  });
}

test('only the two pinned public jobs are reachable on the first authorized branch push', () => {
  const lockedYaml = JSON.parse(read('apps/dashboard/package-lock.json')).packages['node_modules/js-yaml'].version;
  assert.equal(require('js-yaml/package.json').version, lockedYaml);
  coverage(getWorkflow('p14-d11.yml'));
  assert.deepEqual(getWorkflow('ci.yml').on.push.branches, ['main', 'codex/v2-p14-release-qualification']);
  assert.deepEqual(Object.keys(getWorkflow('release.yml').on), ['workflow_dispatch']);
  for (const file of readdirSync(new URL('.github/workflows/', root))) {
    if (file !== 'p14-d11.yml' && /\.ya?ml$/.test(file)) {
      const push = getWorkflow(file).on.push;
      if (push !== undefined) {
        assert.ok(Array.isArray(push?.branches)
          && push.branches.every(value => !/[!*?\[\]+]/.test(value) && value !== branch));
      }
    }
  }
});

const negative = {
  absentWindows: fixture => { delete fixture.jobs.windows; },
  absentIntel: fixture => { delete fixture.jobs.intel; },
  absentIntelDriver: fixture => { fixture.jobs.intel.steps.pop(); },
  wrongRef: fixture => { fixture.on.push.branches.push('main'); },
  dispatch: fixture => { fixture.on.workflow_dispatch = {}; },
  rerun: fixture => { fixture.jobs.intel.if = "github.repository_id == '1331414491'"; },
  wrongCheckout: fixture => { fixture.jobs.intel.steps[0].with.ref = 'main'; },
  persistedCredentials: fixture => { fixture.jobs.windows.steps[0].with['persist-credentials'] = true; },
  cache: fixture => { fixture.jobs.intel.steps[2].with['package-manager-cache'] = true; },
  upload: fixture => { fixture.jobs.windows.steps.push({ uses: 'actions/upload-artifact@v7' }); },
  unexpectedPermission: fixture => { fixture.permissions.contents = 'write'; },
  unsafeDependency: fixture => { fixture.jobs.intel.steps[3].if = 'always()'; },
  ignoredFailure: fixture => { fixture.jobs.windows.steps[2]['continue-on-error'] = true; },
  unexpectedBudget: fixture => { fixture.jobs.intel['timeout-minutes'] = 240; },
};

for (const [name, mutate] of Object.entries(negative)) {
  test(`rejects ${name}`, () => {
    const fixture = getWorkflow('p14-d11.yml');
    mutate(fixture);
    assert.throws(() => coverage(fixture));
  });
}
