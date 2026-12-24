// Agent-side stdio adapter. One process per agent and one gateway grant per profile.
'use strict';
const { createInterface } = require('node:readline');
const { chromium } = require('playwright-core');

const schema = (description, fields = []) => ({
  description,
  inputSchema: {
    type: 'object', additionalProperties: false,
    properties: Object.fromEntries(fields.map(key => [key, { type: 'string', minLength: 1 }])),
    required: fields,
  },
});
const tools = {
  browser_watch_url: schema('Issue a short-lived one-use watch link. Treat it as confidential.'),
  browser_request_human: schema('Request help via the administrator. Reason is login, verification, review or other.', ['reason']),
  browser_human_status: schema('Check a previously requested assistance session.', ['id']),
  browser_profile_status: schema('Maintenance permission required. Read profile and gateway state.'),
  browser_profile_start: schema('Maintenance permission required. Start the configured profile.'),
  browser_profile_stop: schema('Maintenance permission required. Release all clients before stopping.'),
  browser_profile_restart: schema('Maintenance permission required. Restart an unused profile.'),
  browser_set_mode: schema('Maintenance permission required. For a stopped profile choose headed or headless.', ['mode']),
  browser_set_network: schema('Maintenance permission required. Set direct, tor or proxy URL without credentials while stopped.', ['network']),
  browser_preview: schema('Preview cleanup, delete of this extra profile, or revoke of this grant. Ask the operator before confirming.', ['action']),
  browser_confirm: schema('After explicit approval, apply a previewed action within 60 seconds.', ['action','confirmation']),
  browser_logs: schema('Maintenance permission required. Read recent profile audit events.'),
  browser_status: schema('Report the local connection state without waking Chromium.'),
  browser_acquire: schema('Acquire control of the configured Chromium profile.'),
  browser_renew: schema('Renew this adapter’s active connection lease.'),
  browser_release: schema('Release control without stopping Chromium.'),
  browser_open: schema('Navigate the selected tab to an HTTP or HTTPS URL.', ['url']),
  browser_tabs: schema('List tab indices and titles.'),
  browser_select: schema('Select an existing tab by its zero-based index.', ['index']),
  browser_snapshot: schema('Read visible page text.'),
  browser_screenshot: schema('Return a viewport PNG without saving it.'),
  browser_click: schema('Click a unique matching element.', ['selector']),
  browser_type: schema('Fill a matching input.', ['selector', 'text']),
  browser_wait: schema('Wait for a matching element to become visible.', ['selector']),
  browser_evaluate: schema('Evaluate JavaScript in the selected page.', ['expression']),
};
const ttl = 120000;
const content = value => ({ content: [{ type: 'text', text: JSON.stringify(value ?? null) }] });

function adapter(endpoint, authorization, client = chromium) {
  const url = new URL(endpoint);
  if ((url.protocol !== 'https:' && !(url.protocol === 'http:' && url.hostname === '127.0.0.1')) ||
      url.username || url.password || url.pathname !== '/' || url.search || url.hash ||
      !/^Bearer [A-Za-z0-9_-]{43}$/.test(authorization)) throw Error('Invalid gateway configuration');
  let browser, tab, timer;
  const connected = () => !!browser?.isConnected();
  async function release() {
    clearTimeout(timer);
    const previous = browser;
    browser = tab = undefined;
    if (previous?.isConnected()) await previous.close();
  }
  async function call(name, args = {}) {
    if (!Object.hasOwn(tools, name) || !args || typeof args !== 'object' || Array.isArray(args))
      throw Error('Invalid tool');
    const fields = tools[name].inputSchema.required;
    if (Object.keys(args).length !== fields.length ||
        fields.some(k => typeof args[k] !== 'string' || !args[k])) throw Error('Invalid arguments');
    if (/^browser_(watch_url|request_human|human_status|profile_.*|set_network|set_mode|preview|confirm|logs)$/.test(name)) {
      const dangerous = name === 'browser_preview' || name === 'browser_confirm';
      if (dangerous && !['cleanup','delete','revoke'].includes(args.action)) throw Error('Invalid action');
      let site;
      if (name === 'browser_request_human' && connected()) {
        const page = tab && !tab.isClosed() ? tab : browser.contexts()[0]?.pages()[0];
        if (page) site = new URL(page.url()).origin;
      }
      const response = await fetch(url.origin + '/api/agent', {
        method: 'POST', redirect: 'error', signal: AbortSignal.timeout(120000),
        headers: { Authorization: authorization, 'X-EndlessChrome': '1', 'Content-Type': 'application/json' },
        body: JSON.stringify({ op: dangerous ? args.action : name.slice(8), site, ...args }),
      });
      if (!response.ok) throw Error(response.status + ' ' + response.statusText);
      return content(await response.json());
    }
    if (name === 'browser_status') return content({ connected: connected(), leaseSeconds: ttl / 1000 });
    if (name === 'browser_release') {
      await release();
      return content({ connected: false });
    }
    if (name === 'browser_renew' && !connected()) throw Error('Lease expired');
    if (name === 'browser_open' && !/^https?:$/.test(new URL(args.url).protocol)) throw Error('Invalid URL');
    clearTimeout(timer);
    try {
      if (!connected()) {
        browser = await client.connectOverCDP(url.origin, {
          headers: { Authorization: authorization }, noDefaults: true, timeout: 65000,
        });
        tab = undefined;
      }
      if (name === 'browser_acquire' || name === 'browser_renew')
        return content({ connected: true, leaseSeconds: ttl / 1000 });
      const context = browser.contexts()[0];
      const pages = context.pages();
      if (name === 'browser_tabs')
        return content(await Promise.all(pages.map(async (p, index) => ({ index, title: await p.title() }))));
      if (name === 'browser_select') {
        if (!/^\d+$/.test(args.index) || !pages[Number(args.index)]) throw Error('Invalid tab');
        tab = pages[Number(args.index)];
      }
      if (!tab || tab.isClosed()) tab = pages[0] || await context.newPage();
      const options = { timeout: 15000 };
      switch (name) {
        case 'browser_open': await tab.goto(args.url, { waitUntil: 'domcontentloaded', timeout: 30000 }); break;
        case 'browser_click': await tab.locator(args.selector).click(options); break;
        case 'browser_type': await tab.locator(args.selector).fill(args.text, options); break;
        case 'browser_wait': await tab.locator(args.selector).waitFor(options); break;
        case 'browser_snapshot': return content((await tab.locator('body').innerText(options)).slice(0, 50000));
        case 'browser_screenshot': return { content: [{ type: 'image', mimeType: 'image/png',
          data: (await tab.screenshot(options)).toString('base64') }] };
        case 'browser_evaluate': return content(await tab.evaluate(args.expression));
      }
      return content({ title: await tab.title() });
    } finally {
      if (connected()) timer = setTimeout(() => release().catch(() => {}), ttl);
    }
  }
  return { call, release };
}

async function serve() {
  const session = adapter(process.env.CDP_ENDPOINT, process.env.CDP_AUTHORIZATION);
  const lines = createInterface({ input: process.stdin, crlfDelay: Infinity });
  const send = (id, result, error) => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id, result, error }) + '\n');
  try {
    for await (const line of lines) {
      let request;
      try { request = JSON.parse(line); }
      catch { send(null, undefined, { code: -32700, message: 'Parse error' }); continue; }
      if (!request || request.jsonrpc !== '2.0' || typeof request.method !== 'string') {
        send(null, undefined, { code: -32600, message: 'Invalid request' }); continue;
      }
      const { id, method, params = {} } = request;
      if (id === undefined) continue;
      if (method === 'initialize') {
        const versions = ['2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05'];
        send(id, { protocolVersion: versions.includes(params?.protocolVersion) ? params.protocolVersion : versions[0],
          capabilities: { tools: {} }, serverInfo: { name: 'z-chromium', version: '0.4.0-dev' } });
      } else if (method === 'ping') send(id, {});
      else if (method === 'tools/list') send(id, { tools: Object.entries(tools).map(([name, spec]) => ({ name, ...spec })) });
      else if (method === 'tools/call') {
        try { send(id, await session.call(params.name, params.arguments)); }
        catch (err) {
          // Playwright errors may contain request headers, targets and page content.
          const reason = /409 Conflict/.test(err.message) ? 'Profile busy' :
            /40[13]/.test(err.message) ? 'Access denied' : 'Browser action failed. Check arguments, connection and profile state.';
          send(id, { ...content(reason), isError: true });
        }
      } else send(id, undefined, { code: -32601, message: 'Method not found' });
    }
  } finally { await session.release(); }
}

module.exports = { adapter };
if (require.main === module) serve().catch(() => {
  console.error('MCP server stopped. Check gateway configuration and connectivity.');
  process.exitCode = 1;
});
