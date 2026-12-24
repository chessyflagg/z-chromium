import asyncio
import base64
import hashlib
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import unittest
from pathlib import Path

from cdp_gateway import Gateway, Grants, configuration


HOST = "127.0.0.1"
PID = "1234abcd"
KEY = "dGhlIHNhbXBsZSBub25jZQ=="
UPGRADE = ("Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
           f"Sec-WebSocket-Key: {KEY}\r\n")


def temporary_certificate(root):
    # Ephemeral loopback-only certificate. Never use a production trust store or key.
    tls = root / "tls"
    tls.mkdir()
    if os.name == "nt" and shutil.which("pwsh"):
        subprocess.run(["pwsh", "-NoProfile", "-Command", """
            $ErrorActionPreference = 'Stop'
            $rsa = [System.Security.Cryptography.RSA]::Create(2048)
            $req = [System.Security.Cryptography.X509Certificates.CertificateRequest]::new(
                'CN=localhost', $rsa, 'SHA256', [System.Security.Cryptography.RSASignaturePadding]::Pkcs1)
            $san = [System.Security.Cryptography.X509Certificates.SubjectAlternativeNameBuilder]::new()
            $san.AddIpAddress([ipaddress]::Loopback)
            $req.CertificateExtensions.Add($san.Build())
            $now = [DateTimeOffset]::UtcNow
            $cert = $req.CreateSelfSigned($now.AddMinutes(-5), $now.AddHours(1))
            [IO.File]::WriteAllText('cdp.crt', $cert.ExportCertificatePem())
            [IO.File]::WriteAllText('cdp.key', $rsa.ExportPkcs8PrivateKeyPem())
        """], cwd=tls, check=True)
    elif shutil.which("openssl"):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", "cdp.key", "-out", "cdp.crt"], cwd=tls, check=True, stderr=subprocess.PIPE)
    else:
        raise unittest.SkipTest("TLS test needs openssl or PowerShell 7")


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / PID).mkdir()
        (self.root / PID / "profile.json").write_text("{}")
        self.grants = Grants(self.root)
        self.issued = self.grants.issue(PID, "client", HOST)
        self.token = self.issued["token"]
        self.bearer = "Authorization: Bearer " + self.token + "\r\n"
        self.path = "/devtools/browser/first"
        self.backend = await self.listen(self.fake_browser)
        self.received = []
        self.gateway = Gateway("", self.grants, self.resolve)
        self.port = await self.listen(self.gateway.handle)
        self.gateway.endpoint = f"http://{HOST}:{self.port}"
        self.tls = None

    async def listen(self, handler, tls=None):
        server = await asyncio.start_server(handler, HOST, 0, ssl=tls, limit=16384)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        return server.sockets[0].getsockname()[1]

    def resolve(self, pid):
        if pid != PID or not self.path:
            return None, {}
        return self.backend, {"webSocketDebuggerUrl": f"ws://127.0.0.1:{self.backend}{self.path}"}

    async def fake_browser(self, reader, writer):
        try:
            self.received.append(await reader.readuntil(b"\r\n\r\n"))
            accept = base64.b64encode(hashlib.sha1((KEY + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
            writer.write(b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                         b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()

    async def send(self, path, headers="", status=200):
        reader, writer = await asyncio.open_connection(HOST, self.port, ssl=self.tls)
        self.addCleanup(writer.close)
        writer.write(f"GET {path} HTTP/1.1\r\nHost: {HOST}:{self.port}\r\n{headers}\r\n".encode())
        response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        self.assertEqual(int(response.split()[1]), status)
        if status == 101:
            return reader, writer
        return await asyncio.wait_for(reader.read(), 3)

    async def test_permissions_and_strict_routing(self):
        await self.send("/json/version", status=401)
        await self.send("/json/version", self.bearer.replace(self.token, "A" * 43), 403)
        await self.send("/api/profiles", self.bearer, 404)
        await self.send("/json/list", self.bearer, 404)
        await self.send("/json/version", self.bearer * 2, 400)
        await self.send("/json/version", self.bearer + "Origin: https://example.test\r\n", 400)
        await self.send("/connect/" + self.token, status=400)
        await self.send(self.path, UPGRADE, 401)
        await self.send(self.path, self.bearer + UPGRADE.replace(KEY, "xxx"), 400)
        blocked = self.grants.issue(PID, "blocked", "192.0.2.0/24")
        await self.send("/connect/" + blocked["token"], UPGRADE + "X-Forwarded-For: 192.0.2.1\r\n", 403)
        self.assertFalse(self.received)
        self.path = None
        await self.send("/json/version", self.bearer, 503)

    async def test_authorization_persistence_and_separation(self):
        for invalid in ("", None, "::/0", "0.0.0.0/0", "192.0.2.10/24"):
            with self.assertRaises(ValueError):
                self.grants.issue(PID, "invalid", invalid)
        with self.assertRaises(ValueError):
            self.grants.issue(PID, "client", HOST)
        saved = (self.root / PID / "cdp-grants.json").read_text()
        self.assertNotIn(self.token, saved)
        restored = Grants(self.root)
        self.assertEqual(restored.list(PID), self.grants.list(PID))
        self.assertNotIn("digest", restored.list(PID)[0])
        with self.assertRaises(ValueError):
            restored.revoke("00000000", self.issued["id"])
        self.gateway.grants = restored
        await self.send("/json/version/", self.bearer)
        restored.revoke(PID, self.issued["id"])
        await self.send("/json/version", self.bearer, 403)
        self.assertEqual(Grants(self.root).list(PID), [])

    async def test_gateway_pause_persists_and_disconnects(self):
        reader, _ = await self.send(self.path, self.bearer + UPGRADE, 101)
        self.grants.set_enabled(False)
        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
        self.assertTrue(Grants(self.root).disabled)
        await self.send("/json/version", self.bearer, 503)
        self.grants.set_enabled(True)
        self.assertFalse(Grants(self.root).disabled)
        await self.send("/json/version", self.bearer)

    async def test_rotation_preserves_scope_and_disconnects(self):
        reader, _ = await self.send(self.path, self.bearer + UPGRADE, 101)
        before = self.grants.list(PID)[0]
        rotated = self.grants.rotate(PID, self.issued["id"])
        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
        await self.send("/json/version", self.bearer, 403)
        new_auth = "Authorization: Bearer " + rotated["token"] + "\r\n"
        await self.send("/json/version", new_auth)
        self.assertEqual(Grants(self.root).list(PID)[0], dict(before, connections=0))
        with self.assertRaises(ValueError):
            self.grants.rotate("00000000", self.issued["id"])
        next(iter(self.grants.records.values()))["expires"] = 0
        with self.assertRaises(ValueError):
            self.grants.rotate(PID, self.issued["id"])

    async def test_discovery_restart_relay_and_selective_revoke(self):
        version = json.loads(await self.send("/json/version/", self.bearer))
        self.assertEqual(version["webSocketDebuggerUrl"], f"ws://{HOST}:{self.port}{self.path}")
        old = self.path
        self.path = "/devtools/browser/second"
        await self.send(old, self.bearer + UPGRADE, 404)
        first, writer = await self.send("/connect/" + self.token, UPGRADE + "Cookie: private\r\n", 101)
        second, _ = await self.send(self.path, self.bearer + UPGRADE, 101)
        other = self.grants.issue(PID, "other", HOST)
        await self.send("/connect/" + other["token"], UPGRADE, 409)
        self.assertEqual(self.grants.list(PID)[0]["connections"], 2)
        self.assertEqual(self.grants.counts()[PID], {"grants": 2, "connections": 2})
        for raw in self.received:
            self.assertIn(self.path.encode(), raw)
            self.assertNotIn(b"private", raw)
            self.assertNotIn(self.token.encode(), raw)
            self.assertNotIn(b"Authorization", raw)
        data = b"\x00\xff" * 100000
        writer.write(data)
        self.assertEqual(await asyncio.wait_for(first.readexactly(len(data)), 3), data)
        await asyncio.to_thread(self.grants.revoke, PID, self.issued["id"])
        for reader in (first, second):
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
        third, third_writer = await self.send("/connect/" + other["token"], UPGRADE, 101)
        third_writer.write(b"ok")
        self.assertEqual(await asyncio.wait_for(third.readexactly(2), 2), b"ok")
        await self.send("/connect/" + self.token, UPGRADE, 403)

    async def test_ipv6_and_expiration(self):
        self.assertEqual(configuration("::1", 9443, "", self.root), ("http://[::1]:9443", None))
        grant = self.grants.issue(PID, "six", "2001:db8::/64", 1)
        digest = hashlib.sha256(grant["token"].encode()).hexdigest()
        self.assertEqual(self.grants.authorize(digest, "2001:db8::1"), PID)
        self.assertIsNone(self.grants.authorize(digest, HOST))
        self.grants.records[digest]["expires"] = 1
        self.assertIsNone(self.grants.authorize(digest, "2001:db8::1"))
        with self.assertRaises(ValueError):
            self.grants.issue(PID, "invalid", HOST, 0)

    async def test_expiry_disconnects_active_socket(self):
        import time
        record = next(iter(self.grants.records.values()))
        record["expires"] = time.time() + .5
        reader, _ = await self.send(self.path, self.bearer + UPGRADE, 101)
        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
        await self.send("/json/version", self.bearer, 403)
        self.assertFalse(self.gateway.controls.busy(PID))

    async def test_rate_limit(self):
        for _ in range(10):
            await self.send("/json/version", status=401)
        await self.send("/json/version", status=429)
        self.assertFalse(self.received)

    async def test_gateway_configuration(self):
        for bind, host in [("0.0.0.0", ""), (HOST, "bad/path"), (HOST, "external.test")]:
            with self.assertRaises(ValueError):
                configuration(bind, 9443, host, self.root)
        with self.assertRaises(OSError):
            configuration("192.0.2.10", 9443, "example.test", self.root)
        self.assertEqual(configuration(HOST, 9443, "", self.root), ("http://127.0.0.1:9443", None))

    async def test_tls_and_wss(self):
        await asyncio.to_thread(temporary_certificate, self.root)
        _, context = configuration(HOST, 9443, "", self.root)
        self.port = await self.listen(self.gateway.handle, context)
        self.gateway.endpoint = f"https://{HOST}:{self.port}"
        self.tls = ssl.create_default_context(cafile=str(self.root / "tls/cdp.crt"))
        version = json.loads(await self.send("/json/version", self.bearer))
        self.assertEqual(version["webSocketDebuggerUrl"], f"wss://{HOST}:{self.port}{self.path}")
        reader, writer = await self.send("/connect/" + self.token, UPGRADE, 101)
        writer.write(b"tls")
        self.assertEqual(await asyncio.wait_for(reader.readexactly(3), 3), b"tls")
        self.grants.revoke(PID)
        self.assertEqual(await asyncio.wait_for(reader.read(), 3), b"")
