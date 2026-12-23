# z-chromium

[简体中文](README.md) · **English** · [Quick start](#quick-start) · [Health checks](#health-checks) · [Image updates](#image-updates) · [Handoff notes](docs/HANDOFF.md)

Run multiple persistent Chromium browsers on one Linux host. Sign in through a web desktop, then connect Playwright, Magpie mclaw or another trusted client to the same browser over the Chrome DevTools Protocol (CDP).

Each profile has its own Docker container, browser data directory, Selkies web desktop and stable ports. The Chinese dashboard supports batch operations, resource limits, crash recovery, image checks and local backups. This guide includes the Chinese labels for key actions.

> [!IMPORTANT]
> The dashboard listens on the server's `127.0.0.1:8790` by default. CDP uses a separate port and accepts connections independently of both the dashboard and profile passwords. Use SSH forwarding for remote access. Keep the dashboard, Docker socket and raw CDP ports off the public internet.

## Requirements

| Use case | Suggested starting point for one browser |
| --- | --- |
| Platform | Linux, Docker Engine and the local Docker socket. Compose v2 or later is recommended |
| Light trial | 1 vCPU, 2 GiB RAM and 10 GiB free disk space for a few lightweight pages |
| Daily use | 2 vCPUs, 4 GiB RAM and 20 GiB free disk space, plus room for downloads and backups |

The minimum host size has not been benchmarked. In a short nested Docker test, the manager used about 19 MiB and one browser used 715–740 MiB with limits of 1 CPU and 1536 MiB. Complex pages, video and concurrent tasks can use substantially more. Allow extra disk space on `vfs`, which copies image layers even for short-lived helper containers.

**Can I run without Docker?** Browser lifecycle operations, web desktops, cloning and backups require Docker. To skip Compose, run the manager directly with Python 3.12 on a Linux host with the Docker CLI and access to the local daemon. Prepare `cdp-forward` and `.env` as shown below, then run `python3 endlesschrome.py` in place of the Compose commands. Run only one manager. The self-test and unit tests work without Docker.

## Quick start

On the server, choose a writable path containing only ASCII letters, digits, dots, slashes, underscores and hyphens. Verify that your account can run `docker ps`.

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

The setup script creates a mode-`600` `.env` file and preserves existing files. The default username is `admin`. Read the generated `ENDLESS_PASSWORD` in a private terminal. Keep `Z_ROOT` set to the project's absolute path on the host. If you run setup as root, the manager defaults to UID/GID 1000. Ensure it can read and write `data/`.

Run the following command on your computer, replacing `user@server` with your SSH destination. Leave the terminal open.

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:8790:127.0.0.1:8790 user@server
```

1. Open the [local dashboard](http://127.0.0.1:8790/) and sign in.
2. Choose **新建实例 → 浏览器 → 创建并启动** to create and start a browser. The first launch downloads the LinuxServer Chromium image.
3. Select **打开桌面** to control the browser. The **CDP** button copies the loopback address on the server.

## Connect an automation client

The dashboard API and CDP use separate ports. If the profile shows port `23101`, open an additional SSH tunnel on the remote client.

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:23101:127.0.0.1:23101 user@server
```

Check the endpoints below. `curl -u admin` prompts for the dashboard password. Replace `PROFILE_ID` with an ID from the first response.

```sh
curl -u admin http://127.0.0.1:8790/api/profiles
curl -u admin http://127.0.0.1:8790/api/profiles/PROFILE_ID/cdp
curl http://127.0.0.1:23101/json/version
```

The second endpoint returns `endpoint`, `running` and `ready`. A true `ready` means that HTTP discovery returned a WebSocket URL. The first tab may still be initializing, so allow a few connection retries. After each restart, rediscover the WebSocket URL through the stable HTTP endpoint.

This Python example uses Playwright on the client to read the version of an existing browser.

```python
from playwright.sync_api import sync_playwright

with sync_playwright() as pw:
    browser = pw.chromium.connect_over_cdp("http://127.0.0.1:23101", timeout=30000)
    print(browser.version)
    browser.close()
```

Include `X-EndlessChrome: 1` with every write to the management API. For example, run this command to start a stopped browser.

```sh
curl -u admin -X POST -H 'X-EndlessChrome: 1' http://127.0.0.1:8790/api/profiles/PROFILE_ID/start
```

## Manage profiles

| Action | Behavior |
| --- | --- |
| Search and batch operations | Filter by name, group or port. A rolling restart handles running profiles one at a time and waits for CDP discovery. An error or a wait longer than 180 seconds pauses the batch. Keep the dashboard tab open |
| Stable ports | Accept automatic allocation at creation or specify both desktop and CDP ports. Stop the browser before editing. Use two different ports in 1024–65535. Conflicts with the dashboard, another profile or a listener return HTTP 409 |
| Resource limits | Leave blank or enter 0 for unlimited. The smallest accepted nonzero limits are 0.1 CPU and 256 MiB. Low limits can terminate a tab or the browser. Changes apply on the next start |
| Per-profile proxy | Use `http://host:port`, `https://host:port` or `socks5://host:port`. The proxy must be reachable from the container. Credentials, paths and extra arguments are rejected. Choose either Tor or a custom proxy. Changes apply on the next start |
| Resource sampling | Select **资源采样** for a snapshot. Optional 20-second refresh pauses when the tab is hidden. Clients share a 10-second cache |
| Profile menu | Edit the name, color, icon or group. Clone or delete a profile, copy a watch-only link, set a password or inspect the running browser version |

## Health checks

The manager uses a `.restore` marker to track browsers that should stay online. Startup recovery and ongoing checks have separate retry limits.

| Condition | Manager action |
| --- | --- |
| Manual stop or deletion | Clears the marker and cancels automatic recovery |
| Manager restart | Tries marked profiles immediately, then retries after 1, 3, 7 and 15 seconds for up to five rounds |
| Container missing | Confirms it is still absent and attempts to start it on its saved ports with its original data |
| Container running but CDP unresponsive | Waits for three consecutive failures before checking the Chromium process. Recreates the container only when the process is confirmed absent. If the process exists or its state is unknown, records a warning and leaves the container alone |
| Port conflict or repeated recovery failure | Keeps the saved ports. Pauses automatic launches after three attempts during ongoing monitoring. A healthy CDP response resets the counter. Resolve the problem, then start manually or cancel recovery |

Checks target local CDP discovery. A slow website, failed navigation or expired login alone does not trigger a restart. **运行日志** shows the last 200 management events in memory. Restarting the manager clears them. For additional logs, run `docker compose logs manager`.

| `.env` setting | Default | Purpose |
| --- | --- | --- |
| `ENDLESS_PORT` | `8790` | Dashboard port |
| `Z_FIRST_PORT` | `23100` | First candidate when allocating ports for new profiles |
| `Z_RESTORE` | `1` | Set to 0 to disable both startup recovery and ongoing checks |
| `Z_WATCH_INTERVAL` | `60` | Seconds between rounds. The smallest nonzero interval is 15. Set to 0 to keep only startup recovery |
| `ENDLESS_IMAGE` | `lscr.io/linuxserver/chromium:latest` | Chromium image reference |

Run `docker compose up -d` after editing `.env`. Use the dashboard for planned stops. A direct `docker stop` can trigger automatic recovery.

## Image updates

Select **内核版本 → 检查更新** to compare the local image with the registry manifest. Daily checks are off by default. In **内核版本**, choose a time such as `03:00` and select **保存并启用** to enable them. Select **关闭定时检查** to turn them off.

- The dashboard converts the selected browser-local time to a fixed UTC time when you save it. For example, 03:00 in Beijing maps to 19:00 UTC. After a daylight saving change, save the time again to keep the same local hour.
- The manager stores the schedule and last result in `data/image-check.json`. Checks run independently of browser health monitoring. Missed checks are skipped while the manager is offline. A failed check is retried at the next daily slot.
- **内核版本 · 有更新** signals an available image. Checks only read the registry manifest. They never download image layers or restart browsers. The `latest` tag alone does not refresh the local cache.
- Back up your profiles, then select **拉取镜像** to pull the image. This updates the host's local tag and can affect other deployments. Restart one profile first, verify it, then roll out to the others.
- **锁定本地版本** pins the image ID for subsequent starts. **解除锁定** follows the local tag again. When a dashboard pull changes the image, the previous image is retained for rollback. Rolling back an image cannot reverse migrations to browser data.

## Backups and shutdown

Stop a profile and select **备份到本机**. Backups in `data/backups/` include browser files, configuration, icons and password protection files. **备份恢复** creates a stopped profile with a new ID and fresh ports, leaving the original intact. Back up the common `Shared` directory separately. Restrict access to sensitive backups, keep an off-host copy and remove old snapshots when appropriate.

Compose manages only the manager service. Running `docker compose down` alone leaves browser containers running. To stop every profile and clear the recovery markers before shutting down the manager, run both commands in order.

```sh
docker compose exec manager python3 /app/endlesschrome.py --stop-all
docker compose down
```

The manager requests a normal Chromium exit before stopping the container. Login persistence also depends on site policies and cookie lifetimes. Keep the host project and `data/` directories in place. If the host file manager shortcuts are unavailable, access files through the remote desktop.

## Testing and project notes

```sh
python3 endlesschrome.py --selftest
python3 -m unittest discover -s tests -v
```

Run the optional container smoke test on a dedicated Linux Docker test host as a non-root user with local Docker access. Prepare `cdp-forward` as in the quick start and install Node.js 24 and npm. No project `.env` or desktop browser is required.

```sh
client=$(mktemp -d)
npm install --prefix "$client" --ignore-scripts --no-audit --no-fund playwright-core@1.66.1
NODE_PATH="$client/node_modules" node tests/smoke.cjs
```

The test builds a separate manager image by default. Append `--reuse-manager` only after verifying that `z-chromium-manager:local` matches the checkout. On `vfs`, the test requires at least 6 GiB free on the Docker filesystem, plus space for first-time pulls and builds. The test uses a temporary project, random password and synthetic data. It cleans up its containers and profiles, leaving the Chromium image and client directory. Inspect the logged temporary directory if cleanup fails. You can also run the [manual smoke workflow](.github/workflows/smoke.yaml).

**Access boundary.** Limit access to trusted administrators. [Docker group membership grants host-level privileges](https://docs.docker.com/engine/install/linux-postinstall/). Isolate untrusted container networks. Changing profile passwords, managing images, checking updates and managing backups require local management requests. SSH forwarding works for these operations.

Based on [EndlessChrome](https://github.com/qxZap/EndlessChrome) under the [MIT license](LICENSE). The separation between management and CDP was inspired by [Verge Browser](https://github.com/zzzgydi/verge-browser). Chromium is the tested target. Other inherited profile types are experimental. See the [upstream guide](README.upstream.md) and [handoff notes](docs/HANDOFF.md).
