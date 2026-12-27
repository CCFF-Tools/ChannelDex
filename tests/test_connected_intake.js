const assert = require('assert');
const intake = require('../pubtv/static/connected_intake.js');
assert.deepStrictEqual(intake.splitPaths(' /a \n\n/b\n'), ['/a', '/b']);
assert.deepStrictEqual(intake.mergePaths('/a\n/b', ['/b', '/c']), ['/a', '/b', '/c']);
assert.deepStrictEqual(intake.stateFor({step: 'inspect', rows: [1]}), {step: 'inspect', rows: [1]});
assert.deepStrictEqual(intake.visibleEpisodeIds([
  {id: '', showId: ''}, {id: 1, showId: 10}, {id: 2, showId: 20}
], 10), ['', '1']);
assert.deepStrictEqual(intake.selectablePremiereDates({
  10: [{date: '2026-10-19', occupied: true}, {date: '2026-10-26', occupied: false}],
  20: [{date: '2026-10-20', occupied: false}]
}, 10), ['2026-10-26']);

// Simulate the native picker response without opening Finder or touching any file.
async function checkPicker() {
  const fs = require('node:fs');
  const vm = require('node:vm');
  let click, result, submissions = 0, inspectOnPick = true;
  const area = {value: ''}, status = {};
  const button = {addEventListener: (_, callback) => { click = callback; }};
  const form = {
    dataset: {picker: '/local-picker/'},
    querySelector: selector => ({
      '[data-choose-files]': button, 'textarea[name="paths"]': area,
      '[data-picker-status]': status, '[name=csrfmiddlewaretoken]': {value: 'test'}
    })[selector],
    hasAttribute: name => name === 'data-inspect-on-pick' && inspectOnPick,
    requestSubmit: () => { submissions++; }
  };
  const document = {
    getElementById: id => id === 'connected-intake-form' ? form : null,
    querySelectorAll: () => [], querySelector: () => null
  };
  vm.runInNewContext(fs.readFileSync(require.resolve('../pubtv/static/connected_intake.js'), 'utf8'), {
    document, URLSearchParams, fetch: async () => ({ok: true, json: async () => result})
  });
  result = {cancelled: true};
  await click();
  assert.strictEqual(submissions, 0);
  result = {paths: ['/test/one.mp4', '/test/two.mp4']};
  await click();
  assert.strictEqual(area.value, '/test/one.mp4\n/test/two.mp4');
  assert.strictEqual(submissions, 1);
  inspectOnPick = false;
  await click();
  assert.strictEqual(submissions, 1);
  assert.strictEqual(button.disabled, false);
}
checkPicker().catch(error => { console.error(error); process.exitCode = 1; });
