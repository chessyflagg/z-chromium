# Developer checks

## Manager and gateway

Run from the repository root with Python 3.12. The TLS test generates a temporary certificate with OpenSSL or PowerShell 7. These checks use temporary profiles and require no Docker daemon.

```sh
python3 endlesschrome.py --selftest
python3 -m unittest discover -s tests -v
```

## Container smoke test

Use a dedicated Linux Docker host, a non-root account with local Docker access, Compose v2, Node.js 24 and npm. Follow the [deployment instructions](../README.en.md#quick-start) to prepare `cdp-forward`. The smoke test creates its own temporary project, credentials and browser data. It does not need a project `.env` or desktop browser.

```sh
client=$(mktemp -d)
npm install --prefix "$client" --ignore-scripts --no-audit --no-fund playwright-core@1.66.1
NODE_PATH="$client/node_modules" node tests/smoke.cjs
```

With the same test client installed, these two smaller checks run without Docker or a local browser.

```sh
NODE_PATH="$client/node_modules" node tests/mcp.cjs
NODE_PATH="$client/node_modules" python3 tests/mcp_loopback.py
```

The first test checks [MCP stdio](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports) framing, tool validation and actions against an injected client. The second runs two real stdio adapters and Playwright through the gateway to a simulated CDP peer. It verifies contention, revocation and release. Only the container smoke test checks actual Chromium behavior, including the headless main profile, MCP page actions, [container pause](https://docs.docker.com/reference/cli/docker/container/pause/), idle shutdown, authenticated wake and switching to a desktop.

The default run builds a dedicated manager image. Use `--reuse-manager` only if `z-chromium-manager:local` matches the checkout. The script exercises browser lifecycle operations and the loopback CDP gateway. Its cleanup leaves the Chromium image and client directory available for reuse. On failure, check the logged temporary directory and container ownership before any manual cleanup.

With `vfs`, allow at least 6 GiB free on the Docker filesystem, plus space for builds and pulls. A [manual workflow](../.github/workflows/smoke.yaml) runs the same test on Linux.


## v0.4 验证入口

- `tests/host_chrome.py` 和 `tests/live_edge.py` 是可选的已安装 Chrome 与本机 TLS/WSS 检查。
- `tests/smoke.cjs` 默认运行真实 Docker 冒烟，`SMOKE_DUAL=1` 增加双实例隔离和容量场景。`--public` 只在明确授权的测试主机上短时启动单端口 TLS 入口，客户端使用 `tests/remote.cjs`，临时证书由 OpenSSL 生成，密码通过 RSA OAEP SHA-256 在内存中交接。
- 跨机测试必须核对容器、专用网络和监听端口回到基线。测试不使用真实浏览器账号，不读取项目 `data/`，不把凭据写入仓库。
