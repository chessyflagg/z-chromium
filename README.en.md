# z-chromium

[简体中文](README.md) · **English** · [Quick start](#quick-start) · [Connect a client](#connect-a-client) · [Remote CDP gateway](#remote-cdp-gateway) · [Operations](#operations)

z-chromium is a self-hosted platform for managing persistent Chromium browsers on a Linux host. Sign in or complete a task through a web desktop, then connect Playwright or another Chrome DevTools Protocol (CDP) client to the same browser.

## Features

| Feature | Description |
| --- | --- |
| Independent profiles | Each browser has its own Docker container, data directory and ports. Restarts preserve addresses, settings and downloads |
| Manual control | Inspect and operate a browser through its web desktop. Browsers can keep running between automation sessions |
| Remote access | Share one HTTPS/WSS gateway across profiles. Issue credentials per service and profile, restrict source IPs, inspect active connections and revoke access |
| Central management | Search by name, group or port and configure proxies, CPU and memory limits per profile |
| Maintenance | Recover from outages, sample resources, pin images and reclaim idle browsers |

## Quick start

### 1. Prepare the Linux host

Install Git, Docker Engine and Docker Compose v2 or later. Verify that your account can run `docker ps`. The manager uses the local `/var/run/docker.sock` to create and manage browser containers.

Choose a writable installation path containing only ASCII letters, digits, dots, slashes, underscores and hyphens. Allow disk space for browser data, downloads and backups.

### 2. Start the manager

```sh
git clone https://github.com/chessyflagg/z-chromium.git
cd z-chromium
sudo chown root:root cdp-forward proxy_bridge.py tor/install tor/run
sudo chmod 755 cdp-forward proxy_bridge.py tor/install tor/run
sh scripts/configure.sh
docker compose config --quiet
docker compose up -d --build
docker compose ps
```

The setup script creates a mode-`600` `.env` file and preserves any existing configuration. The default username is `admin`. Read the generated `ENDLESS_PASSWORD` in a private terminal and store it securely.

Keep `Z_ROOT` set to the absolute project path on the host. The manager needs read and write access to `data/`. When setup runs as root, the manager defaults to UID/GID `1000:1000`.

### 3. Create a browser

The dashboard listens on `127.0.0.1:8790` on the server. For remote administration, run the following command on your computer. Replace `user@server` with your SSH destination and keep the connection open.

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:8790:127.0.0.1:8790 user@server
```

1. Open the [dashboard](http://127.0.0.1:8790/) and sign in with the credentials from `.env`.
2. An empty profiles directory creates one persistent headless main browser. The first launch downloads the image. For an existing installation, use **设为主实例** on the intended profile. Existing profiles are never promoted automatically.
3. Select **切换有头模式** to restart with a desktop, then **打开桌面** to sign in. Close the desktop before connecting an agent. Switching modes restarts Chromium and can lose in-page state. Create additional browsers with **新建实例**, then start one explicitly or let the gateway wake it.

> [!WARNING]
> CDP grants control of a browser, including signed-in pages. Neither dashboard nor profile passwords protect raw CDP. Restrict access to the dashboard, Docker socket and raw CDP ports. Isolate untrusted workloads from browser containers on port `9223`.

## Connect a client

Use the [remote CDP gateway](#remote-cdp-gateway) for all automation. Give each client a separate grant for its target profile. Keep raw debugging ports private to the host.

### Playwright example

Install `playwright-core` on the client and save the following code as `connect.cjs`. It connects to a running Chromium instance and prints the browser version.

```js
const { chromium } = require('playwright-core');

async function main() {
  const endpoint = process.env.CDP_ENDPOINT;
  if (!endpoint) throw new Error('Missing CDP_ENDPOINT');
  const authorization = process.env.CDP_AUTHORIZATION;
  const browser = await chromium.connectOverCDP(endpoint, {
    headers: authorization ? { Authorization: authorization } : {},
    timeout: 65000,
  });
  try {
    console.log(browser.version());
  } finally {
    await browser.close();
  }
}

main().catch(() => {
  console.error('CDP connection failed');
  process.exitCode = 1;
});
```

```sh
npm install playwright-core
node connect.cjs
```

Supply the variables below through the client’s secret manager.

## Remote CDP gateway

The gateway is off by default. Once enabled, services can reach authorized browsers through a shared port without per-profile SSH tunnels. The gateway serves browser-level CDP discovery and WebSocket connections only. The dashboard stays on loopback.

### Configure the listener

1. Choose a specific IPv4 or IPv6 address assigned to the host, preferably on a private network or VPN. Restrict inbound connections to trusted clients at the firewall.
2. Place a client-trusted PEM certificate chain at `data/tls/cdp.crt` and the corresponding private key at `data/tls/cdp.key`. The certificate must cover the hostname or IP used by clients. Limit key access to administrators and the manager process.
3. Keep `ENDLESS_PASSWORD` set. Add the settings below to `.env`, substituting your actual addresses. Clients must be able to resolve the hostname to the gateway.

```dotenv
Z_CDP_BIND=10.0.0.8
Z_CDP_HOST=cdp.example.com
Z_CDP_PORT=9443
```

Run `docker compose up -d` to apply the settings. After replacing certificates, run `docker compose restart manager` to reload them. Non-loopback listeners require TLS. If startup fails, check **远程 CDP** (Remote CDP) or the manager logs.

### Authorize a service

On the profile card, open **远程 CDP**. Enter a service name and the source IPv4/IPv6 address or CIDR visible to the gateway, such as `10.0.0.21` or `10.0.0.0/24`. Click **生成授权** (Create grant). Use a separate grant per service. The gateway checks the TCP peer address and ignores forwarding headers.

| Method | `CDP_ENDPOINT` | `CDP_AUTHORIZATION` |
| --- | --- | --- |
| HTTPS discovery | HTTPS endpoint from **复制地址** | Full `Bearer …` value from **复制请求头值** |
| Stable WSS link | Full `wss://…/connect/…` URL from **复制固定链接** | Leave unset |

- Custom HTTPS clients must send `Authorization` on both `GET /json/version` and the WebSocket handshake. Rediscover the browser address on reconnect. URL-only clients can use the stable WSS link.
- Credentials appear only once. The stable link contains the token. Keep it out of shell history, request logs and error reports.
- Click **刷新状态** (Refresh) for connection counts. **轮换** (Rotate) preserves scope and expiry while invalidating the old token, connections and related assistance links. **撤销** (Revoke) ends the grant. Changing a dashboard or profile password leaves service grants active.
- **暂停网关** (Pause) disconnects machine clients and cancels agent-initiated assistance. The listener and admin access stay available. Valid grants work again after resuming. With the base Compose file alone, clear `Z_CDP_BIND` and run `docker compose up -d` to disable the gateway. With the single-port configuration, stop `edge` to close public access.

### Optional single HTTPS and WSS port

Place the certificate chain and private key in `data/public-tls/fullchain.pem` and `data/public-tls/key.pem`. Restrict access to the deployment user. In the private `.env`, set `Z_PUBLIC_ORIGIN=https://browser.example.org:15342` using your own hostname without a trailing slash. Set an independent random `Z_EDGE_TOKEN` of at least 32 characters and an admin password of at least 16 characters.

```sh
docker compose -f compose.yaml -f compose.public.yaml config --quiet
docker compose -f compose.yaml -f compose.public.yaml up -d --build
```

Use both files for shutdown and for restarting edge after replacing certificates. Restrict the public port to trusted clients. Keep the manager, internal gateway and individual browser ports on loopback. The edge has no Docker socket. Connect directly to preserve the source IP used by grants. Sign in at the HTTPS root. Admin sessions last 30 minutes. Five failed logins per source in a minute trigger a temporary limit.

Watch and takeover links expire in ten minutes and are exchanged once. Keep the URL fragment private. Watch mode returns JPEG frames and rejects input. Administrator-confirmed takeover invalidates the watch ticket. Each frame and input targets the first page returned by CDP, which may differ from the agent’s selected tab. Keep one tab open for sensitive tasks and check the page before entering text. Takeover disconnects gateway clients and allows input. An idle headless profile temporarily restarts headed until all viewers and controllers leave. Watching an active agent preserves the current mode. Use a fixed headed profile for one-time login challenges that may be lost on restart.

Use the same HTTPS origin for MCP assistance and maintenance. Call `browser_request_human` with reason `login`, `verification`, `review` or `other`, then poll `browser_human_status` with the returned ID. The administrator can replace the link or receive it via OneBot or SMTP. Review the page before resuming. Treat `browser_watch_url` results as secrets.

Maintenance is an explicit per-grant option. Release control before stopping a profile, then change mode or network. Use `browser_preview` with `cleanup`, `delete` or `revoke`. Check the scope, then use `browser_confirm` with the same action and single-use confirmation within 60 seconds. Deletion applies only to stopped managed extra profiles. Revocation targets the current grant.

Automatic hourly cleanup is off by default. Once enabled it covers stopped managed profiles. Cache and download cutoffs default to 7 and 30 days. Deleting an entire extra profile after 7 inactive days takes priority. Set individual periods to zero to disable them. Automatic profile deletion excludes the main profile. File cleanup skips history, login data and extensions. Protect the private notification settings and audit database under `data/`. Use implicit TLS or STARTTLS for SMTP and HTTPS for remote OneBot. Reenter the relevant secret when changing the notification service or SMTP account. Notifications omit page paths and query strings. Limit recipients because takeover links grant browser control.

New profiles launch with `about:blank` to avoid stalled new tabs. Clear the startup URL to use Chromium defaults. Existing profiles retain their settings.

Save a proxy address without credentials. Stop the profile and choose **代理认证** to configure credentials. Clear credentials before changing the address. The browser container receives a read-only mount of the private `proxy-private.json` file. Protect it like the profile. The loopback bridge supports username/password SOCKS5 and HTTP(S) Basic with CONNECT. Use plain HTTP or SOCKS5 only on trusted networks. If the upstream refuses a connection, the bridge closes it. Cloning a profile with proxy credentials is disabled. Choose either Tor or a proxy. Starting a Tor-enabled profile may require access to the package repository.

### Agent access over MCP

Install Node.js 24 and run `npm install --no-save playwright-core@1.66.1` in a separate agent directory containing a copy of [server.cjs](mcp/server.cjs). Configure your MCP client to launch `node /absolute/path/server.cjs` over stdio. Supply the HTTPS `CDP_ENDPOINT` and full Bearer `CDP_AUTHORIZATION` via the client's private environment. Issue a dedicated grant for the main profile to each agent. This adapter is bound to one profile per process.

The first action connects automatically. Use `browser_acquire`, `browser_renew` and `browser_release` for explicit control. The adapter releases after 120 seconds without a tool action. It supports navigation, tab selection, visible text, clicks, typing, waits, JavaScript and screenshots. Status reads the adapter's local connection state. Screenshots are returned directly.

A profile accepts one service identity at a time, with up to two gateway connections for that grant. Other services and the desktop relay receive 409 while busy. New grants default to 30 days (1–365). Old grants remain valid until revoked. Ten failed authentication attempts from one address in a minute trigger 429 for the rest of that window. Raw loopback CDP bypasses control tracking and idle protection. Use the gateway for automation.

## Operations

| Task | Instructions |
| --- | --- |
| Change ports | Stop the profile and open **编辑配置**. Choose distinct desktop and CDP ports in the range 1024–65535. Conflicts leave the original ports unchanged |
| Set a proxy or resource limits | Configure HTTP, HTTPS or SOCKS5 addresses separately from credentials. Blank or zero CPU and memory limits mean unlimited. Restart the profile to apply changes |
| Monitor activity | Click **资源采样** for a snapshot or enable foreground refresh. **审计日志** filters the latest 200 matching events by profile, actor and start time. Use `docker compose logs manager` for manager logs |
| Idle policy | `Z_IDLE_SLEEP=600` pauses after 10 minutes. `Z_IDLE_CLOSE=2400` closes 40 minutes after last use. Values are in seconds, zero disables that threshold. Checks run every 10 seconds. `Z_MAX_RUNNING=2` includes paused containers |
| Update Chromium | Open **内核版本** to check for updates. Optional daily checks read the registry manifest only and are off by default. Back up profiles, pull the image, then restart profiles one at a time. Pin a local version or switch back to the previous image as needed |

New profiles default to 1 CPU and 1536 MiB. Idle policies apply to new and designated main profiles. Active gateway or desktop connections prevent idle shutdown. Pausing keeps memory allocated. Authenticated gateway requests can wake idle profiles. After manual stop, start explicitly. Stop all profiles with the previous release before upgrading. Allow an available Docker subnet for each profile’s dedicated bridge after restart. Existing backups and Shared files stay on disk. Shared is no longer mounted. Take private offline snapshots of the data directory after clean shutdown. Rolling back an image cannot reverse browser data migrations.

Use **空闲策略** on the local dashboard to adjust capacity and idle thresholds. Saved settings apply immediately and persist in `data/idle-policy.json`, overriding the environment. Lowering the limit leaves existing tasks running.

The dashboard reports CDP and recovery errors, less than 1 GiB of free data storage, at least 10 machine authentication failures in the past minute, and expired certificates or those expiring within 14 days. Resource samples show current usage. Paused profiles can still hold memory.

### Delete API change

Both `DELETE /api/profiles/<id>` requests require administrator access and `X-EndlessChrome: 1`. First send `{}`. HTTP 200 returns a preview only. Check the profile, files and grants in `scope`, then send the returned `confirmation` field as JSON to the same endpoint within 60 seconds. Only `{"ok":true}` indicates deletion. The confirmation is single-use. Preview again after any intervening use or scope change. Main and busy profiles return 409.

### Recovery and shutdown

The manager attempts to recover previously running profiles unless you stopped them manually. Health checks run every 60 seconds by default. Set `Z_WATCH_INTERVAL=0` for startup recovery only or `Z_RESTORE=0` to disable both mechanisms. Run `docker compose up -d` after editing `.env`.

For planned downtime, select **停止** (Stop) on the dashboard. Stopping a browser container directly can trigger recovery. The manager creates browser containers independently, so `docker compose down` alone leaves browser containers running. To stop all profiles, clear recovery markers and shut down the manager, run these commands in order.

```sh
docker compose exec manager python3 /app/endlesschrome.py --stop-all
docker compose down
```

### Troubleshooting

| Symptom | What to check |
| --- | --- |
| Gateway returns 401 or 403 | Check authorization headers, grant status and the source IP visible to the gateway |
| Gateway returns 503 | Check the running profile, Docker port mapping and CDP readiness |
| Discovery succeeds but attachment fails | Allow a few retries while the first page initializes. The gateway supports browser-level connections only and rejects requests with an `Origin` header |
| Port conflict during startup | Free the saved port or stop the profile and change its ports manually |

## License and acknowledgments

z-chromium is based on [EndlessChrome](https://github.com/qxZap/EndlessChrome) and distributed under the [MIT license](LICENSE). The separation of management and CDP was inspired by [Verge Browser](https://github.com/zzzgydi/verge-browser).
