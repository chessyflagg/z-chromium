import asyncio
import base64
import secrets
import unittest
import ssl
import tempfile
from pathlib import Path
from unittest.mock import patch
from test_gateway import temporary_certificate
import proxy_bridge as bridge


class Bridge(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, scheme, allow, tls=None):
        password = secrets.token_hex()
        seen = asyncio.get_running_loop().create_future()

        async def upstream(r, w):
            try:
                if scheme in ("http", "https"):
                    msg = await r.readuntil(b"\r\n\r\n")
                    self.assertTrue(msg.startswith(b"CONNECT example.test:443 HTTP/1.1"))
                    self.assertIn(b"Basic " + base64.b64encode(("name:"+password).encode()), msg)
                    w.write(b"HTTP/1.1 200 OK\r\n\r\n" if allow else b"HTTP/1.1 407 Denied\r\n\r\n")
                else:
                    self.assertEqual(await r.readexactly(3), bytes([5,1,2]))
                    w.write(bytes([5,2]))
                    msg = await r.readexactly(7 + len(password))
                    self.assertEqual(msg[2:6], b"name")
                    self.assertEqual(msg[7:], password.encode())
                    w.write(bytes([1, 0 if allow else 1]))
                    if allow:
                        self.assertEqual(await r.readexactly(3), bytes([5,1,0]))
                        self.assertEqual(await bridge.destination(r), "example.test")
                        self.assertEqual(int.from_bytes(await r.readexactly(2), "big"), 443)
                        w.write(bytes([5,0,0,1]) + bytes(6))
                if allow:
                    w.write(await r.readexactly(4))
                seen.set_result(True)
            except Exception as exc:
                seen.set_exception(exc)
            finally:
                w.close()

        async with await asyncio.start_server(upstream, "127.0.0.1", 0, ssl=tls) as remote:
            cfg = dict(proxy=f"{scheme}://127.0.0.1:{remote.sockets[0].getsockname()[1]}",
                       user="name", password=password)
            async with await asyncio.start_server(lambda r,w: bridge.client(r,w,cfg), "127.0.0.1", 0) as server:
                r, w = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
                try:
                    async with asyncio.timeout(5):
                        w.write(bytes([5,1,0]))
                        self.assertEqual(await r.readexactly(2), bytes([5,0]))
                        w.write(bytes([5,1,0,3,12]) + b"example.test" + bytes([1,187]))
                        result = await r.readexactly(10)
                        self.assertEqual(result[1], 0 if allow else 1)
                        if allow:
                            w.write(b"test")
                            self.assertEqual(await r.readexactly(4), b"test")
                        self.assertTrue(await seen)
                finally:
                    w.close()
                    await w.wait_closed()

    async def test_http(self):
        for ok in (True, False):
            await self.exercise("http", ok)

    async def test_https(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            await asyncio.to_thread(temporary_certificate, root)
            server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.load_cert_chain(root/"tls/cdp.crt", root/"tls/cdp.key")
            client = ssl.create_default_context(cafile=str(root/"tls/cdp.crt"))
            with patch.object(bridge.ssl, "create_default_context", return_value=client):
                for ok in (True, False):
                    await self.exercise("https", ok, server)

    async def test_socks(self):
        for ok in (True, False):
            await self.exercise("socks5", ok)
