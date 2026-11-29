import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import test from 'node:test';

const root = new URL('../../', import.meta.url);
const require = createRequire(new URL('apps/dashboard/package.json', root));
const yaml = require('js-yaml');
const lock = JSON.parse(readFileSync(new URL('apps/dashboard/package-lock.json', root), 'utf8'));
assert.equal(require('js-yaml/package.json').version, lock.packages['node_modules/js-yaml'].version);
const readWorkflow = file => yaml.load(readFileSync(new URL(`.github/workflows/${file}`, root), 'utf8'));
const workflow = readWorkflow('p14-d9.yml');
const branch = 'codex/v2-p14-d9-diagnostics';
const firstCreation = "github.repository_id == '1331414491' && github.event.created && github.run_attempt == 1";
const command = stage => `python -B scripts/diagnostics/p14_d9_1.py ${stage}`;
const checkout = {
  uses: 'actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803',
  with: { ref: '${{ github.sha }}', 'fetch-depth': 2, 'persist-credentials': false },
};
const python = {
  uses: 'actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1',
  with: { 'python-version': '3.14.5' },
};
const node = {
  uses: 'actions/setup-node@249970729cb0ef3589644e2896645e5dc5ba9c38',
  with: { 'node-version-file': '.node-version', 'package-manager-cache': false },
};
const plans = {
  windows: { runner: 'windows-2025', minutes: 60, setup: [checkout, python],
    phases: ['preflight', 'host', 'windows-suites', 'windows-lifecycle'] },
  firefox: { runner: 'ubuntu-24.04', minutes: 45, setup: [checkout, python, node],
    phases: ['preflight', 'host', 'linux-contracts', 'linux-launcher', 'frontend', 'build', 'stage',
      'firefox-install', 'firefox-full', 'firefox-keyboard'] },
};

function coverage(data) {
  assert.deepEqual(Object.keys(data).sort(), ['concurrency', 'env', 'jobs', 'name', 'on', 'permissions']);
  assert.equal(data.name, 'P14-D9.1 targeted diagnostics');
  assert.deepEqual(data.on, { push: { branches: [branch] } });
  assert.deepEqual(data.permissions, { contents: 'read' });
  assert.deepEqual(data.concurrency, { group: 'p14-d9-diagnostics', 'cancel-in-progress': false });
  assert.deepEqual(data.env, { CARGO_INCREMENTAL: '0', CARGO_BUILD_JOBS: '1', CARGO_PROFILE_DEV_DEBUG: '0',
    CARGO_PROFILE_TEST_DEBUG: '0', PYTHONDONTWRITEBYTECODE: '1' });
  assert.deepEqual(Object.keys(data.jobs).sort(), ['firefox', 'windows']);
  for (const [name, plan] of Object.entries(plans)) {
    const job = data.jobs[name];
    assert.deepEqual(Object.keys(job).sort(), ['if', 'name', 'runs-on', 'steps', 'timeout-minutes']);
    assert.equal(job.if, firstCreation);
    assert.equal(job['runs-on'], plan.runner);
    assert.equal(job['timeout-minutes'], plan.minutes);
    assert.deepEqual(job.steps.slice(0, plan.setup.length), plan.setup);
    const stages = job.steps.slice(plan.setup.length);
    assert.equal(stages.length, plan.phases.length);
    for (const [index, phase] of plan.phases.entries()) {
      const step = stages[index];
      // By restricting each step to these keys, GitHub's default success()
      // applies. An earlier failure or cancellation cannot authorize a launch.
      assert.deepEqual(Object.keys(step).sort(), ['name', 'run']);
      assert.equal(step.run, command(phase));
    }
  }
}

test('exact branch, two runner budgets, credential boundaries and ordered successful dependencies', () => {
  coverage(workflow);
  const integrated = readWorkflow('ci.yml');
  const release = readWorkflow('release.yml');
  assert.deepEqual(integrated.on.push.branches, ['main', 'codex/v2-p14-release-qualification']);
  assert.deepEqual(Object.keys(release.on), ['workflow_dispatch']);
});

for (const [job, plan] of Object.entries(plans)) {
  for (const [index, phase] of plan.phases.entries()) {
    test(`coverage rejects missing or unreachable ${job} ${phase}`, () => {
      const position = plan.setup.length + index;
      const missing = structuredClone(workflow);
      missing.jobs[job].steps.splice(position, 1);
      assert.throws(() => coverage(missing));
      const unreachable = structuredClone(workflow);
      unreachable.jobs[job].steps[position].if = false;
      assert.throws(() => coverage(unreachable));
    });
  }
}

for (const [name, change] of Object.entries({
  'failed step bypass': data => { data.jobs.firefox.steps.at(-1).if = '${{ always() }}'; },
  'ignored regression failure': data => { data.jobs.firefox.steps[6]['continue-on-error'] = true; },
  'job skipped by dependency': data => { data.jobs.firefox.needs = 'windows'; },
  'stage before validation': data => { const steps = data.jobs.firefox.steps; [steps[6], steps[9]] = [steps[9], steps[6]]; },
  'focused before full': data => { const steps = data.jobs.firefox.steps; [steps[11], steps[12]] = [steps[12], steps[11]]; },
  'command disguised as a comment': data => { data.jobs.windows.steps.at(-1).run = `# ${command('windows-lifecycle')}`; },
  'manual trigger': data => { data.on.workflow_dispatch = {}; },
  'branch update or rerun': data => { data.jobs.firefox.if = "github.repository_id == '1331414491'"; },
  'broader branch trigger': data => { data.on.push.branches.push('main'); },
  'cache publication': data => { data.jobs.firefox.steps[2].with['package-manager-cache'] = true; },
  'artifact publication': data => { data.jobs.firefox.steps.push({ uses: 'actions/upload-artifact@v4' }); },
  'persisted checkout credentials': data => { data.jobs.windows.steps[0].with['persist-credentials'] = true; },
  'paid runner': data => { data.jobs.firefox['runs-on'] = 'ubuntu-24.04-16core'; },
  'larger budget': data => { data.jobs.windows['timeout-minutes'] = 61; },
})) {
  test(`coverage rejects ${name}`, () => {
    const changed = structuredClone(workflow);
    change(changed);
    assert.throws(() => coverage(changed));
  });
}
