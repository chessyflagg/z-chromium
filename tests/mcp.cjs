'use strict';
// No browser launch. Run adapter logic with an injected CDP client and stdio against an offline endpoint.
const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const { randomBytes } = require('node:crypto');
const { adapter } = require('../mcp/server.cjs');

async function run() {
  const endpoint = 'http://127.0.0.1:1';
  const auth = 'Bearer ' + randomBytes(32).toString('base64url');
  const lines = [
    ['initialize', { protocolVersion: '2025-06-18' }],
    ['tools/list'], ['tools/call', { name: 'browser_status' }],
    ['tools/call', { name: 'browser_release' }], ['tools/call', { name: 'does_not_exist' }],
  ].map(([method, params], id) => JSON.stringify({ jsonrpc: '2.0', id, method, params }));
  lines.splice(1, 0, JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }));
  const proc = spawnSync(process.execPath, [require.resolve('../mcp/server.cjs')], {
    input: lines.join('\n') + '\n', timeout: 15000, encoding: 'utf8',
    env: { ...process.env, CDP_ENDPOINT: endpoint, CDP_AUTHORIZATION: auth },
  });
  assert.equal(proc.status, 0);
  assert.ok(!(proc.stdout + proc.stderr).includes(auth));
  const results = proc.stdout.trim().split('\n').map(x => JSON.parse(x).result);
  assert.equal(results.length, 5);
  assert.equal(results[0].protocolVersion, '2025-06-18');
  assert.ok(results[1].tools.some(t => t.name === 'browser_screenshot'));
  assert.equal(JSON.parse(results[2].content[0].text).connected, false);
  assert.equal(results[4].isError, true);

  const actions = [];
  const tab = {
    isClosed: () => false, title: () => 'test', goto: url => actions.push(url),
    locator: selector => ({
      fill: text => actions.push([selector, text]), click: () => actions.push(selector),
      waitFor: () => actions.push('wait'), innerText: () => 'virtual page',
    }),
    screenshot: () => Buffer.from('fake'), evaluate: () => 3,
  };
  let connected = false;
  const client = { connectOverCDP: async (url, opts) => {
    assert.ok(url === endpoint && opts.headers.Authorization === auth);
    connected = true;
    actions.push('attach');
    return { contexts: () => [{ pages: () => [tab] }], isConnected: () => connected,
      close: async () => { connected = false; actions.push('release'); } };
  } };
  assert.throws(() => adapter('http://untrusted.test', auth, client));
  const session = adapter(endpoint, auth, client);
  const call = session.call;
  await assert.rejects(call('browser_renew'));
  await assert.rejects(call('browser_open', { url: 'file:///test' }));
  await assert.rejects(call('browser_acquire', { profile: 'other' }));
  assert.equal(actions.length, 0);
  await call('browser_open', { url: 'https://example.test' });
  await call('browser_renew');
  await call('browser_type', { selector: 'input', text: 'test' });
  await call('browser_click', { selector: 'button' });
  await call('browser_wait', { selector: 'main' });
  assert.equal((await call('browser_screenshot')).content[0].type, 'image');
  assert.equal((await call('browser_evaluate', { expression: '1+2' })).content[0].text, '3');
  assert.match((await call('browser_snapshot')).content[0].text, /virtual page/);
  await call('browser_release');
  assert.deepEqual(actions, ['attach', 'https://example.test', ['input','test'], 'button', 'wait', 'release']);
  console.log('PASS MCP stdio, lazy acquire, tab actions, release, validation');
}
run().catch(() => { console.error('MCP test failed'); process.exitCode = 1; });
