// Opt-in Linux integration test. Only attach to Chromium created by this run.
'use strict';

const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const { randomBytes, randomInt, publicEncrypt } = require('node:crypto');
const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');
const { setTimeout: sleep } = require('node:timers/promises');
const { chromium } = require('playwright-core');
const { adapter } = require('../mcp/server.cjs');

const repo = path.resolve(__dirname, '..');
const host = '127.0.0.1';
const profiles = '/api/profiles';
const external = process.argv[2] === '--public';
const reuse = process.argv[2] === '--reuse-manager';

async function waitFor(label, probe, seconds = 120) {
  const deadline = Date.now() + seconds * 1000;
  do {
    if (await probe()) return;
    await sleep(1000);
  } while (Date.now() < deadline);
  throw new Error('Timed out waiting for ' + label);
}

function listen(port) {
  return new Promise((resolve, reject) => {
    const server = net.createServer(socket => socket.destroy());
    server.once('error', reject);
    server.listen(port, host, () => resolve(server));
  });
}

async function checkBrowser(endpoint, marker, write, download) {
  // HTTP discovery can succeed while Chromium is still initializing its first tab.
  async function connect() {
    for (let attempt = 1; ; attempt++) {
      try {
        return await chromium.connectOverCDP(endpoint, { timeout: 30000, noDefaults: true });
      } catch (err) {
        if (attempt === 3) throw err;
        console.log('CDP attachment not ready, retrying');
        await sleep(2000);
      }
    }
  }
  const first = await connect();
  try {
    const page = await first.contexts()[0].newPage();
    const url = 'http://z-smoke.test/';
    await page.route(url + '**', route => route.fulfill({
      contentType: 'text/html',
      body: '<a download="probe.txt" href="data:text/plain,download-ok">Download</a>',
    }));
    await page.goto(url, { timeout: 30000, waitUntil: 'domcontentloaded' });
    if (write) {
      await page.evaluate(value => {
        localStorage.setItem('probe', value);
        document.cookie = 'probe=' + value + '; Max-Age=3600; Path=/';
      }, marker);
    }
    const read = p => p.evaluate(() => [localStorage.getItem('probe'), document.cookie]);
    const expected = [marker, 'probe=' + marker];
    assert.deepEqual(await read(page), expected);
    if (download) {
      await page.click('a');
      await waitFor('download in profile home', () =>
        fs.existsSync(download) && fs.readFileSync(download, 'utf8') === 'download-ok', 30);

      // The second client must still control the same tab after the first leaves.
      const second = await connect();
      try {
        const tab = second.contexts()[0].pages().find(p => p.url() === url);
        assert.ok(tab);
        await first.close();
        assert.deepEqual(await read(tab), expected);
        const third = await connect();
        try {
          assert.deepEqual(await read(third.contexts()[0].pages().find(p => p.url() === url)), expected);
        } finally {
          await third.close();
        }
        await tab.close();
      } finally {
        await second.close();
      }
    } else {
      await page.close();
    }
  } finally {
    if (first.isConnected()) await first.close();
  }
}

async function run(root) {
  const listener = await listen(0);
  const port = listener.address().port;
  const gateway = await listen(0);
  const gatewayPort = gateway.address().port;
  await new Promise(resolve => gateway.close(resolve));
  await new Promise(resolve => listener.close(resolve));
  const project = path.basename(root).toLowerCase();
  const data = path.join(root, 'data');
  const password = randomBytes(24).toString('hex');
  const auth = 'Basic ' + Buffer.from('admin:' + password).toString('base64');
  const base = 'http://' + host + ':' + port;
  fs.mkdirSync(data);
  for (const name of ['cdp-forward', 'proxy_bridge.py', 'chromium-options.sh', 'policies']) {
    fs.symlinkSync(path.join(repo, name), path.join(root, name));
  }

  // Ignore the checkout's .env, Docker context and existing deployment settings.
  const env = {
    PATH: process.env.PATH, HOME: root, DOCKER_HOST: 'unix:///var/run/docker.sock',
    Z_ROOT: root, Z_UID: String(process.getuid()), Z_GID: String(process.getgid()),
    Z_DOCKER_GID: String(fs.statSync('/var/run/docker.sock').gid),
    ENDLESS_PASSWORD: password, ENDLESS_PORT: String(port),
    ENDLESS_IMAGE: process.env.SMOKE_BROWSER_IMAGE || 'lscr.io/linuxserver/chromium:latest',
    Z_CDP_BIND: host, Z_CDP_PORT: String(gatewayPort),
    Z_FIRST_PORT: String(randomInt(20000, 32000)), Z_RESTORE: '1', Z_WATCH_INTERVAL: '15',
  };
  const docker = (...args) => execFileSync('docker', args, {
    cwd: root, env, encoding: 'utf8', timeout: 900000, stdio: ['ignore', 'pipe', 'inherit'],
  }).trim();
  const files = ['-f', path.join(repo, 'compose.yaml')];
  if (external) {
    const ip = process.env.SMOKE_PUBLIC_IP, n = Number(process.env.SMOKE_PUBLIC_PORT);
    assert.ok(net.isIPv4(ip) && Number.isInteger(n) && n >= 1024 && n <= 65535);
    assert.ok(process.env.SMOKE_CLIENT_KEY, 'Set an ephemeral RSA public key for password delivery');
    const dir = path.join(data, 'public-tls');
    fs.mkdirSync(dir, {mode: 0o700});
    fs.symlinkSync(path.join(repo, 'edge.py'), path.join(root, 'edge.py'));
    execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN='+ip,
      '-addext', 'subjectAltName=IP:'+ip, '-keyout', 'key.pem', '-out', 'fullchain.pem'], {cwd:dir,stdio:'ignore'});
    env.Z_PUBLIC_ORIGIN = `https://${ip}:${n}`;
    env.Z_EDGE_TOKEN = randomBytes(32).toString('hex');
    files.push('-f', path.join(repo, 'compose.public.yaml'));
  }
  if (!reuse) {
    const image = process.env.SMOKE_PYTHON_IMAGE || 'python:3.12-alpine';
    const edge = external ? `  edge:\n    restart: "no"\n    image: ${image}\n` : '';
    fs.writeFileSync(path.join(root, 'build.yaml'), 'services:\n  manager:\n    restart: "no"\n    image: ' + project + ':test\n' + edge);
    files.push('-f', path.join(root, 'build.yaml'));
  }
  fs.writeFileSync(path.join(root, 'empty.env'), '');
  const compose = (...args) => docker('compose', '--env-file', 'empty.env', '-p', project, ...files, ...args);

  async function api(method, route, body, status = 200, headers = { Authorization: auth, 'X-EndlessChrome': '1' }) {
    const res = await fetch(base + route, {
      method, headers, body: JSON.stringify(body), redirect: 'error',
      signal: AbortSignal.timeout(method === 'GET' ? 10000 : 960000),
    });
    const text = await res.text();
    assert.equal(res.status, status, method + ' ' + route + ' returned ' + res.status +
      (route.endsWith('/issue') ? '' : ' ' + text.slice(0, 300)));
    return text && JSON.parse(text);
  }

  async function managerReady() {
    await waitFor('manager', async () => {
      try {
        return (await api('GET', '/healthz')).status === 'ok';
      } catch (err) {
        if (err.cause?.code === 'ECONNREFUSED' || err.cause?.code === 'ECONNRESET') return false;
        throw err;
      }
    });
  }

  const profileDir = id => path.join(data, 'profiles', id);
  function ownedContainer(id) {
    assert.match(id, /^[a-f0-9]{8}$/);
    const cid = docker('ps', '-aq', '--no-trunc', '--filter', 'name=^/endless-' + id + '$');
    if (!cid) return;
    const [info] = JSON.parse(docker('inspect', cid));
    assert.equal(info.Config.Labels.endlesschrome, id);
    assert.ok(info.Mounts.some(m => m.Destination === '/config' && m.Source === path.join(profileDir(id), 'home')),
      'Refusing to touch a container outside the temporary profile directory');
    return cid;
  }

  async function ready(p) {
    const route = profiles + '/' + p.id;
    const endpoint = 'http://' + host + ':' + p.ports.cdp;
    await waitFor('Chromium discovery', async () => {
      const state = await api('GET', route + '/cdp');
      assert.equal(state.endpoint, endpoint);
      return state.running && state.ready;
    });
    assert.ok(ownedContainer(p.id));
    assert.deepEqual((await api('GET', route)).ports, p.ports);
    return endpoint;
  }

  async function remove(id) {
    ownedContainer(id);
    const meta = JSON.parse(fs.readFileSync(path.join(profileDir(id), 'profile.json')));
    if (meta.main) {
      await api('POST', profiles + '/' + id + '/stop');
      assert.ok(!ownedContainer(id));
      // Only the disposable fixture has this main, which cannot be deleted through the API.
      assert.match(id, /^[a-f0-9]{8}$/);
      assert.equal(meta.id, id);
      assert.equal(fs.realpathSync(profileDir(id)), profileDir(id));
      docker('run', '--rm', '-v', profileDir(id) + ':/test', '--entrypoint', 'sh',
        env.ENDLESS_IMAGE, '-c', 'rm -rf /test/home');
      fs.rmSync(profileDir(id), { recursive: true });
      return;
    }
    const preview = await api('DELETE', profiles + '/' + id, {});
    assert.ok(preview.confirmation && fs.existsSync(profileDir(id)));
    await api('DELETE', profiles + '/' + id, {confirmation:preview.confirmation});
    assert.ok(!fs.existsSync(profileDir(id)));
    assert.ok(!ownedContainer(id));
  }

  // vfs copies entire image layers for containers, including short-lived clone helpers.
  const [driver, storage] = docker('info', '--format', '{{.Driver}}|{{.DockerRootDir}}').split('|');
  if (driver === 'vfs') {
    const { bavail, bsize } = fs.statfsSync(storage);
    assert.ok(bavail * bsize >= 6 * 1024 ** 3, 'Allow at least 6 GiB free on the Docker vfs filesystem');
  }
  compose('config', '--quiet');
  try {
    if (!reuse) {
      const args = ['CLI_IMAGE', 'PYTHON_IMAGE'].flatMap(k => process.env['SMOKE_'+k] ?
        ['--build-arg', k+'='+process.env['SMOKE_'+k]] : []);
      compose('build', ...args, 'manager');
    }
    compose('up', '-d', '--no-build', '--pull', 'never');
    await managerReady();
    await api('GET', profiles, undefined, 401, {});
    await api('POST', profiles, {}, 403, { Authorization: auth });
    const initial = (await api('GET', profiles)).profiles;
    assert.equal(initial.length, 1);
    const p = initial[0];
    assert.ok(p.main);
    assert.equal(p.mode, 'headless');
    console.log('PASS manager authentication, CSRF and main profile');
    const route = profiles + '/' + p.id;
    const marker = randomBytes(8).toString('hex');
    await checkBrowser(await ready(p), marker, true, path.join(profileDir(p.id), 'home/Downloads/probe.txt'));
    if (external) {
      await api('POST', route+'/headed');
      await ready(p);
      const key = Buffer.from(process.env.SMOKE_CLIENT_KEY, 'base64');
      const wrapped = publicEncrypt({ key, type:'spki', format:'der', oaepHash:'sha256' }, Buffer.from(password));
      console.log(fs.readFileSync(path.join(data,'public-tls/fullchain.pem'),'utf8'));
      console.log('WRAPPED_BEGIN\n'+wrapped.toString('base64').match(/.{1,64}/g).join('\n')+'\nWRAPPED_END');
      console.log('READY for authenticated remote fixture, limited to 180 seconds');
      for (let i=0; i<90; i++) {
        await sleep(2000);
        if ((await api('GET', route)).name === 'fixture-complete') break;
      }
      compose('stop', 'edge');
      const summary = (await api('GET', profiles)).profiles[0];
      for (const session of summary.sessions) {
        if (['active','waiting'].includes(session.status)) await api('POST', route+'/assist/'+session.id+'/cancel');
      }
      for (const grant of (await api('GET',route+'/remote')).grants) await api('POST',route+'/remote/'+grant.id+'/revoke');
      assert.equal(summary.name,'fixture-complete','Remote client timed out');
      console.log('PASS single-port test fixture stopped');
      return;
    }
    const access = await api('POST', route + '/remote/issue', { name: 'smoke', source: host }, 201);
    assert.equal(access.endpoint, 'http://' + host + ':' + gatewayPort);
    const discovery = access.endpoint + '/json/version';
    assert.equal((await fetch(discovery)).status, 401);
    const headers = { Authorization: 'Bearer ' + access.token };
    const other = await api('POST', route + '/remote/issue', { name: 'other', source: host }, 201);
    const secondHeaders = { Authorization: 'Bearer ' + other.token };
    const client = await chromium.connectOverCDP(access.endpoint, { headers, noDefaults: true, timeout: 30000 });
    try {
      assert.ok(client.version());
      assert.equal((await api('GET', route + '/remote')).grants[0].connections, 1);
      assert.equal((await fetch(discovery, { headers: { Authorization: 'Bearer ' + other.token } })).status, 409);
      await api('POST', route + '/sleep', {}, 409);
      const page = await client.contexts()[0].newPage();
      await page.route('http://z-smoke.test/**', route => route.fulfill({
        contentType: 'text/html', body: '<title>MCP fixture</title><input><button onclick="this.textContent=1">Go</button>',
      }));
      await page.goto('http://z-smoke.test/', { waitUntil: 'domcontentloaded' });
    } finally {
      await client.close();
    }
    await waitFor('release after CDP', async () => !(await api('GET', route + '/remote')).grants[0].connections);
    const agent = adapter(access.endpoint, headers.Authorization);
    try {
      const pages = JSON.parse((await agent.call('browser_tabs')).content[0].text);
      const fixture = pages.find(p => p.title === 'MCP fixture');
      assert.ok(fixture);
      await agent.call('browser_select', { index: String(fixture.index) });
      await agent.call('browser_type', { selector: 'input', text: 'ok' });
      await agent.call('browser_click', { selector: 'button' });
      assert.match((await agent.call('browser_snapshot')).content[0].text, /1/);
      assert.equal((await agent.call('browser_screenshot')).content[0].type, 'image');
      await agent.call('browser_evaluate', { expression: 'localStorage.setItem("mcp","yes")' });
      assert.equal((await fetch(discovery, { headers:secondHeaders })).status,409);
      await api('POST', route + '/restart', {}, 409);
      await api('POST', route + '/sleep', {}, 409);
    } finally {
      await agent.release();
    }
    await waitFor('release after MCP', async () => !(await api('GET', route + '/remote')).grants[0].connections);
    console.log('PASS authenticated CDP and MCP control');
    const firstBox = JSON.parse(docker('inspect', ownedContainer(p.id)))[0];
    const config = firstBox.HostConfig;
    const network = config.NetworkMode;
    assert.match(network, /^z-chromium-[a-f0-9]{12}-[a-f0-9]{8}$/);
    const privateIP = firstBox.NetworkSettings.Networks[network].IPAddress;
    assert.ok(net.isIPv4(privateIP));
    for (const binding of Object.values(config.PortBindings)) assert.equal(binding[0].HostIp, host);
    const isolated = docker('run','--rm','--network','bridge','--entrypoint','python3',
      env.ENDLESS_IMAGE,'-c',[
        'import socket,sys',
        'for port in (9223,3000):',
        ' with socket.socket() as s:',
        '  s.settimeout(1)',
        '  assert s.connect_ex((sys.argv[1],port)) != 0',
        'print("isolated")',
      ].join('\n'),privateIP);
    assert.equal(isolated,'isolated');
    console.log('PASS loopback bindings and isolated Docker bridge');
    assert.equal(config.NanoCpus, 1000000000);
    assert.equal(config.Memory, 1536 * 1024 ** 2);
    assert.match((await api('GET', route + '/version')).version, /Chrom/);
    const stats = (await api('GET', '/api/resources')).samples[p.id];
    assert.ok(stats.cpu && stats.memory);
    console.log('PASS CPU and memory limits, live sample', stats);
    await api('POST', route + '/backup', {}, 404);
    await api('DELETE', route, undefined, 409);
    await api('POST', profiles, { name: 'legacy', kind: 'android' }, 400);
    await api('POST', route + '/sleep');
    assert.equal((await api('GET', route)).sleeping, true);
    assert.equal((await fetch(discovery, { headers })).status, 200);
    await ready(p);
    const resumed = await chromium.connectOverCDP(access.endpoint, { headers:secondHeaders, noDefaults: true, timeout: 30000 });
    try {
      const tab = resumed.contexts()[0].pages().find(p => p.url() === 'http://z-smoke.test/');
      assert.ok(tab);
      assert.equal(await tab.evaluate(() => localStorage.getItem('mcp')), 'yes');
      await tab.close();
    } finally {
      await resumed.close();
    }
    console.log('PASS pause and authenticated resume');
    await api('POST', '/api/idle-policy', { sleep: 2, close: 17, capacity: 2 });
    await waitFor('automatic idle pause', async () => (await api('GET',route)).sleeping, 35);
    await waitFor('idle close', async () => !(await api('GET', route + '/cdp')).running, 75);
    await api('POST', '/api/idle-policy', { sleep: 600, close: 2400, capacity: 2 });
    assert.equal((await fetch(discovery)).status, 401);
    assert.equal(docker('network','ls','-q','--filter','label=z-chromium.profile='+network),'');
    assert.equal((await api('GET', route + '/cdp')).running, false);
    const beforeWake = Date.now();
    const cold = await chromium.connectOverCDP(access.endpoint, { headers:secondHeaders, noDefaults:true, timeout:65000 });
    try {
      const tab = await cold.contexts()[0].newPage();
      await tab.route('http://z-smoke.test/**',r=>r.fulfill({contentType:'text/html',body:'<input>'}));
      await tab.goto('http://z-smoke.test/',{waitUntil:'domcontentloaded'});
      assert.equal(await tab.evaluate(()=>localStorage.getItem('mcp')), 'yes');
      await tab.fill('input','awake');
      await tab.close();
      console.log('PASS MCP write, idle pause and close, second grant cold wake and read in ms', Date.now()-beforeWake);
    } finally { await cold.close(); }
    await checkBrowser(await ready(p), marker, false);
    console.log('PASS automatic idle shutdown and gateway cold wake');
    const ticket = await api('POST', route + '/assist', { kind: 'watch' }, 201);
    const view = await api('POST', '/api/assist', { op: 'open', token: ticket.token });
    await ready(p);
    assert.ok((await api('GET', profiles)).profiles[0].temporary_headed);
    await api('POST', '/api/assist', { op: 'click', token: view.token, x: 0, y: 0 }, 403);
    await api('POST', '/api/assist', { op: 'finish', token: view.token });
    await waitFor('mode restoration', async () => !(await api('GET', profiles)).profiles[0].temporary_headed);
    await ready(p);
    console.log('PASS read-only session, automatic headed mode and restoration');
    await api('POST', route + '/headed');
    await checkBrowser(await ready(p), marker, false);
    assert.equal((await api('GET', route)).mode, 'headed');
    console.log('PASS headed switch and persistent data');
    assert.equal((await api('PATCH', route, { name: 'renamed' })).name, 'renamed');
    console.log('PASS download, two CDP clients, reconnect and rename');

    await api('POST', route + '/stop');
    assert.ok(!fs.existsSync(path.join(profileDir(p.id), '.restore')));
    compose('restart', 'manager');
    await managerReady();
    assert.equal((await api('GET', route + '/cdp')).running, false);
    const busy = await listen(p.ports.cdp);
    try {
      await api('POST', route + '/start', {}, 409);
      assert.deepEqual((await api('GET', route)).ports, p.ports);
    } finally {
      await new Promise(resolve => busy.close(resolve));
    }
    await api('POST', route + '/start');
    await checkBrowser(await ready(p), marker, false);
    console.log('PASS manual stop, port conflict, fixed ports and persistence');
    try {
      const reconnected = await chromium.connectOverCDP(access.url, { noDefaults: true, timeout: 30000 });
      try {
        await api('POST', route + '/remote/' + access.id + '/revoke');
        await waitFor('disconnect after revocation', () => !reconnected.isConnected(), 10);
        assert.equal((await fetch(discovery, { headers })).status, 403);
      } finally {
        if (reconnected.isConnected()) await reconnected.close();
      }
    } catch {
      // Client errors may contain the complete credential-bearing WebSocket URL.
      throw Error('Direct CDP reconnect or revocation failed');
    }
    console.log('PASS fixed gateway link after restart and active revocation');

    // Simulate external container loss without clearing the manager's restore marker.
    const old = ownedContainer(p.id);
    docker('exec', old, 'sh', '-c', 'pkill -TERM -o chromium; sleep 2');
    docker('stop', old);
    assert.equal((await api('GET', route + '/cdp')).running, false);
    compose('restart', 'manager');
    await managerReady();
    await checkBrowser(await ready(p), marker, false);
    assert.notEqual(ownedContainer(p.id), old);
    console.log('PASS startup recovery on original ports');

    const recovered = ownedContainer(p.id);
    docker('exec', recovered, 'sh', '-c', 'pkill -INT -o -x chromium; sleep 2');
    docker('stop', recovered);
    await checkBrowser(await ready(p), marker, false);
    assert.notEqual(ownedContainer(p.id), recovered);
    assert.ok((await api('GET', '/api/events')).some(e => e.id === p.id && e.message.includes('自动拉起')));
    console.log('PASS unattended recovery without restarting manager');
    if (process.env.SMOKE_DUAL === '1') {
      const second = await api('POST', profiles, { name:'second', start:true }, 201);
      const secondMarker = randomBytes(8).toString('hex');
      const sameName = path.join(profileDir(second.id),'home/Downloads/probe.txt');
      await checkBrowser(await ready(second),secondMarker,true,sameName);
      const mainDownload = path.join(profileDir(p.id),'home/Downloads/probe.txt');
      assert.notEqual(fs.statSync(sameName).ino,fs.statSync(mainDownload).ino);
      assert.notEqual(JSON.parse(docker('inspect',ownedContainer(second.id)))[0].HostConfig.NetworkMode,network);
      const extra = await api('POST',profiles,{name:'third'},201);
      await api('POST',profiles+'/'+extra.id+'/start',{},409);
      await remove(extra.id);
      await api('POST',profiles+'/'+second.id+'/restart');
      await checkBrowser(await ready(second),secondMarker,false);
      await checkBrowser(await ready(p),marker,false);
      const dual = await api('GET','/api/resources');
      assert.ok(dual.samples[p.id].disk_bytes && dual.samples[second.id].disk_bytes);
      console.log('PASS dual profiles, isolated same-site data and capacity',Object.values(dual.samples));
      await remove(second.id);
    }

    // Clone a stopped profile so only one Chromium container needs to fit at once.
    await api('POST', route + '/stop');
    const copy = await api('POST', profiles, { name: 'copy', clone_of: p.id, start: true }, 201);
    assert.equal(new Set([...Object.values(p.ports), ...Object.values(copy.ports)]).size, 4);
    await checkBrowser(await ready(copy), marker, false);
    await remove(copy.id);
    const ua = 'Z-Chromium Test (Linux) 1.0';
    const extra = await api('POST', profiles, { name: 'extra', user_agent:ua, timezone:'Asia/Shanghai' }, 201);
    assert.equal((await api('GET', profiles + '/' + extra.id)).running, false);
    const expiredFile = path.join(profileDir(extra.id), 'home/Downloads/expired.txt');
    fs.writeFileSync(expiredFile, 'expired');
    fs.utimesSync(expiredFile, 1, 1);
    const cleanup = profiles + '/' + extra.id + '/cleanup';
    const preview = await api('POST', cleanup, {});
    assert.equal(preview.scope.count, 1);
    assert.ok(fs.existsSync(expiredFile));
    await api('POST', cleanup, { confirmation: preview.confirmation });
    assert.ok(!fs.existsSync(expiredFile));
    await api('POST', cleanup, { confirmation: preview.confirmation }, 400);
    console.log('PASS isolated download cleanup, preview and replay prevention');
    const extraRoute = profiles + '/' + extra.id;
    const proxy = 'http://127.0.0.1:1';
    const proxyPassword = randomBytes(16).toString('hex');
    await api('PATCH', extraRoute, { proxy });
    await api('POST', extraRoute + '/proxy-secret', { proxy, user: 'test', password: proxyPassword });
    assert.ok(!JSON.stringify(await api('GET', profiles)).includes(proxyPassword));
    await api('POST', extraRoute + '/start');
    await ready(extra);
    const extraBox = ownedContainer(extra.id);
    assert.ok(!docker('inspect', extraBox).includes(proxyPassword));
    const configured = await chromium.connectOverCDP(await ready(extra), {noDefaults:true,timeout:30000});
    try {
      const tab = await configured.contexts()[0].newPage();
      assert.equal(await tab.evaluate(()=>navigator.userAgent),ua);
      assert.equal(await tab.evaluate(()=>Intl.DateTimeFormat().resolvedOptions().timeZone),'Asia/Shanghai');
      await tab.close();
    } finally { await configured.close(); }
    console.log('PASS multi-word User-Agent and profile timezone');
    const result = docker('exec', extraBox, '/lsiopy/bin/python3', '-c', [
      'import socket',
      's=socket.create_connection(("127.0.0.1",1081),5)',
      's.sendall(bytes.fromhex("050100"))',
      'assert s.recv(2)==bytes.fromhex("0500")',
      's.sendall(bytes.fromhex("050100017f0000012406"))',
      'assert s.recv(2)==bytes.fromhex("0501")',
      'print("blocked")',
    ].join('\n'));
    assert.equal(result, 'blocked');
    await api('POST', extraRoute + '/stop');
    await api('POST', extraRoute + '/proxy-secret', { clear: true });
    console.log('PASS private proxy configuration and no fallback when upstream fails');
    await remove(extra.id);
    assert.equal((await api('GET', profiles)).profiles.length, 1);
    console.log('PASS clone storage, independent ports and deletion');
  } finally {
    try {
      // Include profiles saved before a failed POST returned its ID.
      const dir = path.join(data, 'profiles');
      for (const id of fs.existsSync(dir) ? fs.readdirSync(dir) : []) {
        if (!fs.existsSync(path.join(dir, id, 'profile.json'))) continue;
        try {
          await remove(id);
        } catch (err) {
          console.error('Profile cleanup failed:', err.message);
          process.exitCode = 1;
        }
      }
    } finally {
      compose('down', ...(reuse || external ? [] : ['--rmi', 'all']));
      if (external && docker('images', '-q', project+':test')) docker('image','rm',project+':test');
    }
  }
}

async function main() {
  assert.equal(process.platform, 'linux', 'Run on a Linux Docker test host');
  assert.notEqual(process.getuid(), 0, 'Use a non-root user with local Docker socket access');
  assert.ok(process.argv.length === (reuse || external ? 3 : 2), 'Usage: node tests/smoke.cjs [--reuse-manager|--public]');
  const forward = fs.statSync(path.join(repo, 'cdp-forward'));
  assert.ok(forward.uid === 0 && (forward.mode & 0o111), 'Prepare cdp-forward as described in README.md');
  const bridge = fs.statSync(path.join(repo, 'proxy_bridge.py'));
  assert.ok(bridge.uid === 0 && (bridge.mode & 0o111), 'Prepare proxy_bridge.py as described in README.md');
  const root = fs.mkdtempSync('/tmp/z-chromium-smoke-');
  console.log('Temporary test directory:', root);
  try {
    await run(root);
  } finally {
    const dir = path.join(root, 'data/profiles');
    if (fs.existsSync(dir) && fs.readdirSync(dir).length) {
      console.error('Incomplete cleanup. Inspect test resources at', root);
    } else {
      fs.rmSync(root, { recursive: true });
    }
  }
}

main().catch(err => {
  console.error(err.message);
  process.exitCode = 1;
});
