# z-chromium

[简体中文](README.md) · **English** · [Quick start](#quick-start) · [Connect a client](#connect-a-client) · [Remote CDP gateway](#remote-cdp-gateway) · [Operations](#operations)

z-chromium is a self-hosted platform for managing persistent Chromium browsers on a Linux host. Sign in or complete a task through a web desktop, then connect Playwright or another Chrome DevTools Protocol (CDP) client to the same browser.

## Features

| Feature | Description |
| --- | --- |
| Independent profiles | Each browser has its own Docker container, data directory and ports. Restarts preserve addresses, settings and downloads |
| Manual control | Inspect and operate a browser through its web desktop. Browsers can keep running between automation sessions |
| Remote access | Share one HTTPS/WSS gateway across profiles. Issue credentials per service and profile, restrict source IPs, inspect active connections and revoke access |
| Central management | Search by name, group or port. Start and stop profiles in batches, perform rolling restarts and configure proxies, CPU and memory limits per profile |
| Maintenance | Recover from outages, sample resource usage on demand, pin browser images, clone profiles and restore backups |

## Quick start

### 1. Prepare the Linux host

Install Git, Docker Engine and Docker Compose v2 or later. Verify that your account can run `docker ps`. The manager uses the local `/var/run/docker.sock` to create and manage browser containers.

Choose a writable installation path containing only ASCII letters, digits, dots, slashes, underscores and hyphens. Allow disk space for browser data, downloads and backups.

### 2. Start the manager

```sh
git clone https://github.com/chessyflagg/z-chromium.git
cd z-chromium
sudo chown root:root cdp-forward
sudo chmod 755 cdp-forward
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
2. Select **新建实例 → 浏览器** (New profile → Browser), enter a name and click **创建并启动** (Create and start). The first launch downloads the Chromium image.
3. Click **打开桌面** (Open desktop) to sign in or interact with the browser. Choose a connection method below for automation.

> [!WARNING]
> CDP grants control of a browser, including signed-in pages. Neither dashboard nor profile passwords protect raw CDP. Restrict access to the dashboard, Docker socket and raw CDP ports. Isolate untrusted workloads from browser containers on port `9223`.

## Connect a client

| Client location | Method | Example endpoint |
| --- | --- | --- |
| On the Docker host | Click **CDP** on the profile card to copy the address | `http://127.0.0.1:23101` |
| Computer with SSH access | Forward the profile's CDP port separately | `http://127.0.0.1:23101` |
| Service on a private network or VPN | [Enable the gateway](#remote-cdp-gateway) and use an authorization header or a stable link | `https://cdp.example.com:9443` or the generated `wss://` link |

Replace `23101` with the port on the profile card. In a bridged Docker container, `127.0.0.1` points to the container itself. Forwarding the dashboard port only gives you management access. To forward CDP over SSH, also run this command on the client.

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:23101:127.0.0.1:23101 user@server
```

### Playwright example

Install `playwright-core` on the client and save the following code as `connect.cjs`. It connects to a running Chromium instance and prints the browser version.

```js
const { chromium } = require('playwright-core');

async function main() {
  const endpoint = process.env.CDP_ENDPOINT || 'http://127.0.0.1:23101';
  const authorization = process.env.CDP_AUTHORIZATION;
  const browser = await chromium.connectOverCDP(endpoint, {
    headers: authorization ? { Authorization: authorization } : {},
    timeout: 30000,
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

For a local or SSH connection, set `CDP_ENDPOINT` as needed and leave `CDP_AUTHORIZATION` unset. For gateway access, supply the variables below through the client's secret manager.

## Remote CDP gateway

The gateway is off by default. Once enabled, services can reach authorized browsers through a shared port without per-profile SSH tunnels. The gateway serves browser-level CDP discovery and WebSocket connections only. The dashboard stays on loopback.

### Configure the listener

1. Choose a specific IPv4 address assigned to the host, preferably on a private network or VPN. Restrict inbound connections to trusted clients at the firewall.
2. Place a client-trusted PEM certificate chain at `data/tls/cdp.crt` and the corresponding private key at `data/tls/cdp.key`. The certificate must cover the hostname or IP used by clients. Limit key access to administrators and the manager process.
3. Keep `ENDLESS_PASSWORD` set. Add the settings below to `.env`, substituting your actual addresses. Clients must be able to resolve the hostname to the gateway.

```dotenv
Z_CDP_BIND=10.0.0.8
Z_CDP_HOST=cdp.example.com
Z_CDP_PORT=9443
```

Run `docker compose up -d` to apply the settings. After replacing certificates, run `docker compose restart manager` to reload them. Non-loopback listeners require TLS. If startup fails, check **远程 CDP** (Remote CDP) or the manager logs.

### Authorize a service

On the profile card, open **远程 CDP**. Enter a service name and the source IPv4 address or CIDR visible to the gateway, such as `10.0.0.21` or `10.0.0.0/24`. Click **生成授权** (Create grant). Use a separate grant per service. The gateway checks the TCP peer address and ignores forwarding headers.

| Method | `CDP_ENDPOINT` | `CDP_AUTHORIZATION` |
| --- | --- | --- |
| HTTPS discovery | HTTPS endpoint from **复制地址** | Full `Bearer …` value from **复制请求头值** |
| Stable WSS link | Full `wss://…/connect/…` URL from **复制固定链接** | Leave unset |

- Custom HTTPS clients must send `Authorization` on both `GET /json/version` and the WebSocket handshake. Rediscover the browser address on reconnect. URL-only clients can use the stable WSS link.
- Credentials appear only once. The stable link contains the token. Keep it out of shell history, request logs and error reports.
- Click **刷新状态** (Refresh) for connection counts. **撤销** (Revoke) disconnects that service's gateway sessions. Changing a dashboard or profile password leaves service grants active.
- To disable the gateway, clear `Z_CDP_BIND` and run `docker compose up -d`. Existing grants persist until revoked.

## Operations

| Task | Instructions |
| --- | --- |
| Change ports | Stop the profile and open **编辑配置**. Choose distinct desktop and CDP ports in the range 1024–65535. Conflicts leave the original ports unchanged |
| Set a proxy or resource limits | HTTP, HTTPS and SOCKS5 proxies without credentials are supported. Blank or zero CPU and memory limits mean unlimited. Restart the profile to apply changes |
| Monitor activity | Click **资源采样** for a snapshot or enable foreground refresh. **运行日志** shows recent events. Use `docker compose logs manager` for manager logs |
| Back up and restore | Stop a profile and select **备份到本机**. Backups reside in `data/backups/` on the server. **备份恢复** creates a stopped profile with a new ID and new ports, leaving the original intact |
| Update Chromium | Open **内核版本** to check for updates. Optional daily checks read the registry manifest only and are off by default. Back up profiles, pull the image, then restart profiles one at a time. Pin a local version or switch back to the previous image as needed |

Backups contain sensitive browser data. Restrict access and keep an off-host copy. Back up the common `Shared` directory separately. Clones and built-in backups exclude gateway grants. Rolling back an image cannot reverse browser data migrations.

### Recovery and shutdown

The manager attempts to recover previously running profiles unless you stopped them manually. Health checks run every 60 seconds by default. Set `Z_WATCH_INTERVAL=0` for startup recovery only or `Z_RESTORE=0` to disable both mechanisms. Run `docker compose up -d` after editing `.env`.

For planned downtime, select **停止** (Stop) on the dashboard. Stopping a browser container directly can trigger recovery. Compose manages only the manager service, so `docker compose down` alone leaves browser containers running. To stop all profiles, clear recovery markers and shut down the manager, run these commands in order.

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
