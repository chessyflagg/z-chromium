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

The default run builds a dedicated manager image. Use `--reuse-manager` only if `z-chromium-manager:local` matches the checkout. The script exercises browser lifecycle operations and the loopback CDP gateway. Its cleanup leaves the Chromium image and client directory available for reuse. On failure, check the logged temporary directory and container ownership before any manual cleanup.

With `vfs`, allow at least 6 GiB free on the Docker filesystem, plus space for builds and pulls. A [manual workflow](../.github/workflows/smoke.yaml) runs the same test on Linux.
