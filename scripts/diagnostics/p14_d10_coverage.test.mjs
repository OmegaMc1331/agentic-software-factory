import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import test from 'node:test';

const root = new URL('../../', import.meta.url);
const require = createRequire(new URL('apps/dashboard/package.json', root));
const yaml = require('js-yaml');
const read = path => readFileSync(new URL(path, root), 'utf8');
assert.equal(require('js-yaml/package.json').version, JSON.parse(read('apps/dashboard/package-lock.json')).packages['node_modules/js-yaml'].version);

const branch = 'codex/v2-p14-d10-diagnostics';
const origin = () => yaml.load(read('.github/workflows/p14-d10.yml'));
const firstCreation = "github.repository_id == '1331414491' && github.event.created && github.run_attempt == 1";
const steps = [
  { uses: 'actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803',
    with: { ref: '${{ github.sha }}', 'fetch-depth': 2, 'persist-credentials': false } },
  { uses: 'actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1', with: { 'python-version': '3.14.5' } },
];

function coverage(workflow) {
  assert.deepEqual(Object.keys(workflow).sort(), ['concurrency', 'env', 'jobs', 'name', 'on', 'permissions']);
  assert.deepEqual(workflow.on, { push: { branches: [branch] } });
  assert.deepEqual(workflow.permissions, { contents: 'read' });
  assert.deepEqual(workflow.concurrency, { group: 'p14-d10-diagnostics', 'cancel-in-progress': false });
  assert.deepEqual(workflow.env, { CARGO_INCREMENTAL: '0', CARGO_BUILD_JOBS: '1', CARGO_PROFILE_DEV_DEBUG: '0',
    CARGO_PROFILE_TEST_DEBUG: '0', PYTHONDONTWRITEBYTECODE: '1' });
  assert.deepEqual(Object.keys(workflow.jobs), ['windows']);
  const job = workflow.jobs.windows;
  assert.deepEqual(Object.keys(job).sort(), ['if', 'name', 'runs-on', 'steps', 'timeout-minutes']);
  assert.equal(job.if, firstCreation);
  assert.equal(job['runs-on'], 'windows-2025');
  assert.equal(job['timeout-minutes'], 60);
  assert.equal(job.steps.length, 3);
  assert.deepEqual(job.steps.slice(0, 2), steps);
  assert.deepEqual(Object.keys(job.steps[2]).sort(), ['name', 'run']);
  assert.equal(job.steps[2].run, 'python -B scripts/diagnostics/p14_d10.py');
}

test('Windows-only creation workflow with only frozen scope and prerequisites', () => {
  coverage(origin());
  assert.deepEqual(yaml.load(read('.github/workflows/ci.yml')).on.push.branches, ['main', 'codex/v2-p14-release-qualification']);
  assert.deepEqual(Object.keys(yaml.load(read('.github/workflows/release.yml')).on), ['workflow_dispatch']);
});

const mutations = {
  missingDriver: data => { data.jobs.windows.steps.pop(); },
  wrongTrigger: data => { data.on.push.branches.push('main'); },
  dispatch: data => { data.on.workflow_dispatch = {}; },
  rerunOrUpdate: data => { data.jobs.windows.if = "github.repository_id == '1331414491'"; },
  savedCredentials: data => { data.jobs.windows.steps[0].with['persist-credentials'] = true; },
  wrongCheckout: data => { data.jobs.windows.steps[0].with.ref = 'main'; },
  failedSetupBypass: data => { data.jobs.windows.steps[2].if = 'always()'; },
  ignoredFailure: data => { data.jobs.windows.steps[2]['continue-on-error'] = true; },
  extraJob: data => { data.jobs.linux = { 'runs-on': 'ubuntu-24.04' }; },
  extraCache: data => { data.jobs.windows.steps.push({ uses: 'actions/cache@v5' }); },
  extraArtifact: data => { data.jobs.windows.steps.push({ uses: 'actions/upload-artifact@v7' }); },
  moreTime: data => { data.jobs.windows['timeout-minutes'] = 61; },
  permissionExpansion: data => { data.permissions.contents = 'write'; },
};
for (const [name, change] of Object.entries(mutations)) {
  test(`rejects ${name}`, () => {
    const fixture = origin();
    change(fixture);
    assert.throws(() => coverage(fixture));
  });
}
