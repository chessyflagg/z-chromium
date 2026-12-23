// Opt-in Linux integration test. Only attach to Chromium created by this run.
'use strict';

const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const { randomBytes, randomInt } = require('node:crypto');
const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');
const { setTimeout: sleep } = require('node:timers/promises');
const { chromium } = require('playwright-core');

const repo = path.resolve(__dirname, '..');
const host = '127.0.0.1';
const profiles = '/api/profiles';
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
  for (const name of ['cdp-forward', 'policies']) {
    fs.symlinkSync(path.join(repo, name), path.join(root, name));
  }

  // Ignore the checkout's .env, Docker context and existing deployment settings.
  const env = {
    PATH: process.env.PATH, HOME: root, DOCKER_HOST: 'unix:///var/run/docker.sock',
    Z_ROOT: root, Z_UID: String(process.getuid()), Z_GID: String(process.getgid()),
    Z_DOCKER_GID: String(fs.statSync('/var/run/docker.sock').gid),
    ENDLESS_PASSWORD: password, ENDLESS_PORT: String(port),
    Z_CDP_BIND: host, Z_CDP_PORT: String(gatewayPort),
    Z_FIRST_PORT: String(randomInt(20000, 32000)), Z_RESTORE: '1', Z_WATCH_INTERVAL: '15',
  };
  const docker = (...args) => execFileSync('docker', args, {
    cwd: root, env, encoding: 'utf8', timeout: 900000, stdio: ['ignore', 'pipe', 'inherit'],
  }).trim();
  const files = ['-f', path.join(repo, 'compose.yaml')];
  if (!reuse) {
    fs.writeFileSync(path.join(root, 'build.yaml'), 'services:\n  manager:\n    image: ' + project + ':test\n');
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
    await api('DELETE', profiles + '/' + id);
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
    compose('up', '-d', ...(reuse ? ['--no-build', '--pull', 'never'] : ['--build']));
    await managerReady();
    await api('GET', profiles, undefined, 401, {});
    await api('POST', profiles, {}, 403, { Authorization: auth });
    assert.deepEqual((await api('GET', profiles)).profiles, []);
    console.log('PASS manager authentication and CSRF');

    const p = await api('POST', profiles, { name: 'smoke', cpus: 1, memory: 1536, group: 'test' }, 201);
    const route = profiles + '/' + p.id;
    const marker = randomBytes(8).toString('hex');
    await checkBrowser(await ready(p), marker, true, path.join(profileDir(p.id), 'home/Downloads/probe.txt'));
    const access = await api('POST', route + '/remote/issue', { name: 'smoke', source: host }, 201);
    assert.equal(access.endpoint, 'http://' + host + ':' + gatewayPort);
    const discovery = access.endpoint + '/json/version';
    assert.equal((await fetch(discovery)).status, 401);
    const headers = { Authorization: 'Bearer ' + access.token };
    const client = await chromium.connectOverCDP(access.endpoint, { headers, noDefaults: true, timeout: 30000 });
    try {
      assert.ok(client.version());
      assert.equal((await api('GET', route + '/remote')).grants[0].connections, 1);
    } finally {
      await client.close();
    }
    console.log('PASS authenticated CDP discovery and WebSocket');
    const config = JSON.parse(docker('inspect', ownedContainer(p.id)))[0].HostConfig;
    assert.equal(config.NanoCpus, 1000000000);
    assert.equal(config.Memory, 1536 * 1024 ** 2);
    assert.match((await api('GET', route + '/version')).version, /Chrom/);
    const stats = (await api('GET', '/api/resources')).samples[p.id];
    assert.ok(stats.cpu && stats.memory);
    console.log('PASS CPU and memory limits, live sample', stats);
    await api('POST', route + '/backup', {}, 409);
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

    // Clone a stopped profile so only one Chromium container needs to fit at once.
    await api('POST', route + '/stop');
    const copy = await api('POST', profiles, { name: 'copy', clone_of: p.id }, 201);
    assert.equal(new Set([...Object.values(p.ports), ...Object.values(copy.ports)]).size, 4);
    await checkBrowser(await ready(copy), marker, false);
    await remove(copy.id);
    const backup = await api('POST', route + '/backup', {}, 201);
    const backupPath = '/api/backups/' + backup.id;
    const restored = await api('POST', backupPath + '/restore', {});
    assert.notEqual(restored.id, p.id);
    assert.equal(restored.group, 'test');
    assert.equal((await api('GET', profiles + '/' + restored.id)).running, false);
    assert.equal(fs.readFileSync(path.join(profileDir(restored.id), 'home/Downloads/probe.txt'), 'utf8'), 'download-ok');
    await remove(restored.id);
    await api('POST', backupPath + '/delete', {});
    assert.deepEqual(await api('GET', '/api/backups'), []);
    console.log('PASS isolated backup and restore');
    await remove(p.id);
    assert.deepEqual((await api('GET', profiles)).profiles, []);
    console.log('PASS clone storage, independent ports and deletion');
  } finally {
    try {
      const backups = path.join(data, 'backups');
      for (const key of fs.existsSync(backups) ? fs.readdirSync(backups) : []) {
        if (!/^[0-9a-f]{16}$/.test(key) || !fs.existsSync(path.join(backups, key, 'profile.json'))) continue;
        try {
          await api('POST', '/api/backups/' + key + '/delete', {});
        } catch (err) {
          console.error('Backup cleanup failed:', err.message);
          process.exitCode = 1;
        }
      }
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
      compose('down', ...(reuse ? [] : ['--rmi', 'all']));
    }
  }
}

async function main() {
  assert.equal(process.platform, 'linux', 'Run on a Linux Docker test host');
  assert.notEqual(process.getuid(), 0, 'Use a non-root user with local Docker socket access');
  assert.ok(process.argv.length === (reuse ? 3 : 2), 'Usage: node tests/smoke.cjs [--reuse-manager]');
  const forward = fs.statSync(path.join(repo, 'cdp-forward'));
  assert.ok(forward.uid === 0 && (forward.mode & 0o111), 'Prepare cdp-forward as described in README.md');
  const root = fs.mkdtempSync('/tmp/z-chromium-smoke-');
  console.log('Temporary test directory:', root);
  try {
    await run(root);
  } finally {
    const dir = path.join(root, 'data/profiles');
    const snapshots = path.join(root, 'data/backups');
    if ([dir, snapshots].some(d => fs.existsSync(d) && fs.readdirSync(d).length)) {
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
