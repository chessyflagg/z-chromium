"""Run real Playwright and stdio clients against the gateway and a toy CDP peer."""
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cdp_gateway import Gateway, Grants

HOST = "127.0.0.1"
PID = "1234abcd"


async def peer(reader, writer):
    # Only the few browser-level commands needed by Playwright at attachment.
    try:
        raw = await reader.readuntil(b"\r\n\r\n")
        key = raw.split(b"Sec-WebSocket-Key: ")[1].split(b"\r\n")[0]
        accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
        writer.write(b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                     b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
        while True:
            op, n = await reader.readexactly(2)
            if op == 0x88:
                return
            assert op == 0x81 and n & 128
            n &= 127
            if n == 126:
                n = int.from_bytes(await reader.readexactly(2), "big")
            assert n != 127
            mask = await reader.readexactly(4)
            data = await reader.readexactly(n)
            msg = json.loads(bytes(c ^ mask[i % 4] for i, c in enumerate(data)))
            version = dict(product="Chrome/145.0.0.0", userAgent="Test", protocolVersion="1.3",
                           revision="test", jsVersion="test")
            result = version if msg["method"] == "Browser.getVersion" else {}
            body = json.dumps(dict(id=msg["id"], result=result)).encode()
            size = bytes([len(body)]) if len(body) < 126 else b"\x7e" + len(body).to_bytes(2, "big")
            writer.write(b"\x81" + size + body)
            await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    finally:
        writer.close()


async def main(root):
    (root / PID).mkdir()
    grants = Grants(root)
    async with await asyncio.start_server(peer, HOST, 0) as browser:
        def target(pid):
            assert pid == PID
            return browser.sockets[0].getsockname()[1], {"webSocketDebuggerUrl": "ws://localhost/devtools/browser/test"}

        gateway = Gateway("", grants, target)
        async with await asyncio.start_server(gateway.handle, HOST, 0) as server:
            gateway.endpoint = f"http://{HOST}:{server.sockets[0].getsockname()[1]}"
            clients = []

            async def agent(name):
                grant = grants.issue(PID, name, HOST)
                env = dict(os.environ, CDP_ENDPOINT=gateway.endpoint, CDP_AUTHORIZATION="Bearer " + grant["token"])
                proc = await asyncio.create_subprocess_exec("node", str(ROOT / "mcp/server.cjs"), env=env,
                                                            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
                clients.append(proc)

                async def call(action):
                    msg = dict(jsonrpc="2.0", id=1, method="tools/call", params={"name": "browser_" + action})
                    proc.stdin.write(json.dumps(msg).encode() + b"\n")
                    line = await asyncio.wait_for(proc.stdout.readline(), 10)
                    assert grant["token"].encode() not in line
                    return json.loads(line)["result"]
                return call, grant["id"]

            try:
                a, aid = await agent("a")
                b, _ = await agent("b")
                assert not (await a("acquire")).get("isError")
                assert grants.counts()[PID]["connections"] == 1
                assert (await b("acquire")).get("isError")
                assert not (await a("renew")).get("isError")
                grants.revoke(PID, aid)
                for _ in range(100):
                    if not gateway.controls.busy(PID):
                        break
                    await asyncio.sleep(.02)
                assert not (await b("acquire")).get("isError")
                assert not (await b("release")).get("isError")
                print("PASS stdio -> Playwright -> gateway -> simulated CDP, contention and revocation")
            finally:
                for proc in clients:
                    proc.stdin.close()
                    try:
                        await asyncio.wait_for(proc.wait(), 5)
                    except TimeoutError:
                        proc.kill()
                        await proc.wait()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(main(Path(tmp)))
