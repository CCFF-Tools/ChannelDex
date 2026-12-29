const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync("pubtv/static/activation_evidence.js", "utf8");

function setUp(fetch) {
  const path = {value: "/tmp/previous.json"};
  const status = {textContent: ""};
  const attributes = new Map();
  const fields = {
    evidence_file: path,
    csrfmiddlewaretoken: {value: "mock-token"},
    originating_station: {value: "12"},
  };
  let click;
  const button = {
    hidden: true,
    dataset: {evidencePicker: "/settings/browse/"},
    form: {
      elements: {namedItem: name => fields[name]},
      querySelector: () => status,
    },
    addEventListener: (event, callback) => {
      assert.equal(event, "click");
      click = callback;
    },
    getAttribute: name => attributes.get(name),
    setAttribute: (name, value) => attributes.set(name, value),
    removeAttribute: name => attributes.delete(name),
  };
  vm.runInNewContext(script, {
    document: {querySelectorAll: () => [button]},
    URLSearchParams, fetch,
  });
  return {button, click, path, status};
}

function response(payload) {
  return {ok: true, json: async () => payload};
}

test("chooser requests a single local file and sets only the evidence path", async () => {
  const picker = setUp(async (url, request) => {
    assert.equal(url, "/settings/browse/");
    assert.equal(request.method, "POST");
    assert.equal(request.headers["X-CSRFToken"], "mock-token");
    assert.equal(request.body.get("kind"), "file");
    assert.equal(request.body.get("originating_station"), "12");
    return response({resolved: true, path: "/tmp/new evidence.json"});
  });
  assert.equal(picker.button.hidden, false);
  await picker.click();
  assert.equal(picker.path.value, "/tmp/new evidence.json");
  assert.match(picker.status.textContent, /Review the file before confirming/);
  assert.equal(picker.button.getAttribute("aria-disabled"), undefined);
});

test("cancelling or failing to select a file keeps the manual path", async () => {
  for (const payload of [{cancelled: true}, {resolved: false, path: "/tmp/unusable.json"}]) {
    const picker = setUp(async () => response(payload));
    await picker.click();
    assert.equal(picker.path.value, "/tmp/previous.json");
    assert.match(picker.status.textContent, /paste the full path/);
  }
});

test("an unavailable chooser announces the manual fallback", async () => {
  const picker = setUp(async () => { throw Error("simulated failure"); });
  await picker.click();
  assert.equal(picker.path.value, "/tmp/previous.json");
  assert.match(picker.status.textContent, /Paste the full path/);
});

test("typing a manual path while waiting keeps the user's edit", async () => {
  let returnSelection;
  const selection = new Promise(resolve => { returnSelection = resolve; });
  const picker = setUp(() => selection);
  const choosing = picker.click();
  picker.path.value = "/tmp/typed.json";
  returnSelection(response({resolved: true, path: "/tmp/selected.json"}));
  await choosing;
  assert.equal(picker.path.value, "/tmp/typed.json");
  assert.match(picker.status.textContent, /path you entered was kept/);
});
