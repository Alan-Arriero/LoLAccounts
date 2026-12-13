const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync(require.resolve('../riot_renderer.js'), 'utf8');
const context = { document: { querySelector: () => null }, window: {}, navigator: { webdriver: false }, URL };
vm.runInNewContext(source, context);
const bindingTarget = context.__leagueAccountsLogin.bindingTarget;

test('resolves getBinding from legacy renderer bundle', () => {
  const script = { src: 'http://127.0.0.1:1234/renderer.js' };
  const target = bindingTarget(script, 'export { getBinding as a };');

  assert.equal(target.url, script.src);
  assert.equal(target.exportName, 'a');
});

test('resolves minified getBinding import from Riot renderer chunk', () => {
  const script = { src: 'http://127.0.0.1:1234/renderer.js' };
  const target = bindingTarget(script, 'import{b as getBinding}from"./assets/jsx-runtime-abc123.js";');

  assert.equal(target.url, 'http://127.0.0.1:1234/assets/jsx-runtime-abc123.js');
  assert.equal(target.exportName, 'b');
});

test('does not select unrelated renderer imports', () => {
  const script = { src: 'http://127.0.0.1:1234/renderer.js' };

  assert.equal(bindingTarget(script, 'import{b as useState}from"./assets/jsx-runtime-abc123.js";'), null);
});
