import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { readFileSync, readdirSync } from 'node:fs';
import test from 'node:test';

const root = new URL('../../', import.meta.url);
const require = createRequire(new URL('apps/dashboard/package.json', root));
const yaml = require('js-yaml');
const read = path => readFileSync(new URL(path, root), 'utf8');
const workflow = file => yaml.load(read(`.github/workflows/${file}`));
const branch = 'codex/v2-p14-d15-diagnostics';

function verify(value) {
  assert.deepEqual(value, {
    name: 'P14-D15 Windows PowerShell discovery and cmdlet comparison',
    on: { push: { branches: [branch] } },
    permissions: { contents: 'read' },
    concurrency: { group: 'p14-d15-diagnostics', 'cancel-in-progress': false },
    env: { CARGO_INCREMENTAL: '0', CARGO_BUILD_JOBS: '1', CARGO_PROFILE_DEV_DEBUG: '0',
      CARGO_PROFILE_TEST_DEBUG: '0', PYTHONDONTWRITEBYTECODE: '1' },
    jobs: { windows: {
      if: "github.repository_id == '1331414491' && github.event.created && github.run_attempt == 1",
      'runs-on': 'windows-2025',
      'timeout-minutes': 30,
      steps: [
        { uses: 'actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803',
          with: { ref: '${{ github.sha }}', 'fetch-depth': 2, 'persist-credentials': false } },
        { uses: 'actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1', with: { 'python-version': '3.14.5' } },
        { run: 'python -B scripts/diagnostics/p14_d15.py' },
      ],
    } },
  });
}

test('only the bounded native D15 workflow triggers for the new diagnostic branch', () => {
  const locked = JSON.parse(read('apps/dashboard/package-lock.json')).packages['node_modules/js-yaml'].version;
  assert.equal(require('js-yaml/package.json').version, locked);
  verify(workflow('p14-d15.yml'));
  assert.deepEqual(workflow('ci.yml').on.push.branches, ['main', 'codex/v2-p14-release-qualification']);
  assert.deepEqual(Object.keys(workflow('release.yml').on), ['workflow_dispatch']);
  for (const file of readdirSync(new URL('.github/workflows/', root))) {
    if (file === 'p14-d15.yml' || !/\.ya?ml$/.test(file)) continue;
    const push = workflow(file).on.push;
    if (push !== undefined) assert.ok(Array.isArray(push?.branches)
      && push.branches.every(value => !/[!*?\[\]+]/.test(value) && value !== branch));
  }
});

const mutations = {
  wrongBranch: value => value.on.push.branches.push('main'),
  manualDispatch: value => { value.on.workflow_dispatch = {}; },
  missingDriver: value => value.jobs.windows.steps.pop(),
  ignoredFailure: value => { value.jobs.windows.steps[2]['continue-on-error'] = true; },
  allAttempts: value => { delete value.jobs.windows.if; },
  extraJob: value => { value.jobs.other = value.jobs.windows; },
  otherRunner: value => { value.jobs.windows['runs-on'] = 'macos-15-intel'; },
  wrongBudget: value => { value.jobs.windows['timeout-minutes'] = 31; },
  droppedBaselineParent: value => { value.jobs.windows.steps[0].with['fetch-depth'] = 1; },
  persistedCredentials: value => { value.jobs.windows.steps[0].with['persist-credentials'] = true; },
  cache: value => value.jobs.windows.steps.push({ uses: 'actions/cache@v5' }),
  artifact: value => value.jobs.windows.steps.push({ uses: 'actions/upload-artifact@v7' }),
  morePermissions: value => { value.permissions.contents = 'write'; },
};

for (const [name, change] of Object.entries(mutations)) {
  test(`rejects ${name}`, () => {
    const value = workflow('p14-d15.yml');
    change(value);
    assert.throws(() => verify(value));
  });
}
