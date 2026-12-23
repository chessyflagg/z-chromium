"""Optional CDP listener. Only authenticated browser discovery and WebSocket upgrades."""
import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import re
import secrets
import ssl
import threading
import time
from urllib.parse import urlsplit


class Grants:
    """Keep secrets out of profile metadata, snapshots, logs and discovery responses."""

    def __init__(self, profiles):
        self.profiles = profiles
        self.lock = threading.Lock()
        self.records = {}
        self.sessions = {}
        for path in profiles.glob("*/cdp-grants.json"):
            pid = path.parent.name
            if re.fullmatch("[0-9a-f]{8}", pid) and (path.parent / "profile.json").is_file():
                try:
                    for record in json.loads(path.read_text("utf8")):
                        digest = record["digest"]
                        if (not re.fullmatch("[a-f0-9]{64}", digest) or digest in self.records or
                                record["pid"] != pid or not ipaddress.IPv4Network(record["source"]).prefixlen or
                                not re.fullmatch("[a-f0-9]{16}", record["id"]) or
                                not isinstance(record["name"], str) or type(record["created"]) is not int):
                            raise ValueError
                        self.records[digest] = record
                except (KeyError, TypeError, ValueError):
                    raise ValueError(f"实例 {pid} 的授权文件无效") from None

    def _save(self, pid, records):
        dest = self.profiles / pid / "cdp-grants.json"
        if not records:
            dest.unlink(missing_ok=True)
            return
        tmp = dest.with_suffix(".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(records, f)
        tmp.replace(dest)

    def list(self, pid):
        with self.lock:
            return [dict(id=r["id"], name=r["name"], source=r["source"], created=r["created"],
                         connections=len(self.sessions.get(d, ())))
                    for d, r in self.records.items() if r["pid"] == pid]

    def counts(self):
        totals = {}
        with self.lock:
            for digest, record in self.records.items():
                row = totals.setdefault(record["pid"], {"grants": 0, "connections": 0})
                row["grants"] += 1
                row["connections"] += len(self.sessions.get(digest, ()))
        return totals

    def issue(self, pid, name, source):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40 or not name.isprintable():
            raise ValueError("请填写 1–40 字的服务名称")
        try:
            network = ipaddress.IPv4Network(source.strip()) if isinstance(source, str) else None
            if not network or not network.prefixlen:
                raise ValueError
        except ValueError:
            raise ValueError("请指定来源 IPv4 或网段，不允许全部地址")
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        record = dict(id=secrets.token_hex(8), pid=pid, name=name.strip(), source=str(network),
                      digest=digest, created=int(time.time()))
        with self.lock:
            existing = [r for r in self.records.values() if r["pid"] == pid]
            if len(existing) >= 32 or any(r["name"] == record["name"] for r in existing):
                raise ValueError("服务名称须唯一，每个实例最多 32 项授权")
            self._save(pid, existing + [record])
            self.records[digest] = record
        return dict(id=record["id"], token=token)

    def revoke(self, pid, key=None):
        with self.lock:
            records = [r for r in self.records.values() if r["pid"] == pid]
            removed = [r for r in records if key is None or r["id"] == key]
            if not removed:
                if key is not None:
                    raise ValueError("授权不存在")
                return
            self._save(pid, [r for r in records if r not in removed])
            for record in removed:
                digest = record["digest"]
                del self.records[digest]
                for task in self.sessions.pop(digest, ()):
                    task.get_loop().call_soon_threadsafe(task.cancel)

    def authorize(self, digest, peer):
        with self.lock:
            record = self.records.get(digest)
            if record and ipaddress.IPv4Address(peer) in ipaddress.IPv4Network(record["source"]):
                return record["pid"]

    def attach(self, digest, task):
        with self.lock:
            if digest not in self.records:  # revoked during discovery or handshake
                return False
            self.sessions.setdefault(digest, set()).add(task)
            return True

    def detach(self, digest, task):
        with self.lock:
            if digest in self.sessions:
                self.sessions[digest].discard(task)


def configuration(bind, port, host, data):
    address = ipaddress.IPv4Address(bind)
    if address.is_unspecified or address.is_multicast or not 1024 <= port <= 65535:
        raise ValueError("请指定具体的 IPv4 监听地址和 1024–65535 端口")
    host = host or bind
    if len(host) > 253 or not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
                                  for part in host.split(".")):
        raise ValueError("Z_CDP_HOST 只能填域名或 IPv4 地址")
    tls = None
    if not address.is_loopback or (data / "tls/cdp.crt").exists():
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(data / "tls/cdp.crt", data / "tls/cdp.key", password="")
    elif host != bind:
        raise ValueError("无 TLS 的回环测试仅限本机地址")
    return f"{'https' if tls else 'http'}://{host}:{port}", tls


async def reply(writer, status, data=None):
    body = json.dumps(data).encode() if data else b""
    writer.write((f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                  "Cache-Control: no-store\r\nConnection: close\r\n\r\n").encode() + body)
    await writer.drain()


async def request(reader):
    raw = await reader.readuntil(b"\r\n\r\n")
    lines = raw[:-4].decode("ascii").split("\r\n")
    method, path, version = lines[0].split(" ")
    if method != "GET" or version != "HTTP/1.1" or not path.startswith("/"):
        raise ValueError
    headers = {}
    for line in lines[1:]:
        key, sep, value = line.partition(":")
        key = key.lower()
        if not sep or not re.fullmatch("[a-z0-9-]+", key) or key in headers or not value.isprintable():
            raise ValueError
        headers[key] = value.strip()
    if ("origin" in headers or "transfer-encoding" in headers or headers.get("content-length", "0") != "0"):
        raise ValueError
    return path, headers


async def relay(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()


class Gateway:
    def __init__(self, endpoint, grants, resolve):
        self.endpoint = endpoint
        self.grants = grants
        self.resolve = resolve
        self.clients = 0
        self.lookups = asyncio.Semaphore(2)  # Bound concurrent Docker CLI processes during reconnects.

    async def handle(self, reader, writer):
        if self.clients >= 64:
            writer.close()
            return
        self.clients += 1
        try:
            async with asyncio.timeout(12) as deadline:
                await self.route(reader, writer, deadline)
        except (ValueError, asyncio.LimitOverrunError):
            try:
                await reply(writer, "400 Bad Request")
            except OSError:
                pass
        except asyncio.CancelledError:
            writer.transport.abort()
            raise
        except (OSError, EOFError):
            pass
        finally:
            self.clients -= 1
            writer.close()

    async def route(self, reader, writer, deadline):
        path, headers = await request(reader)
        if headers.get("host", "").lower() != urlsplit(self.endpoint).netloc.lower():
            raise ValueError
        direct = re.fullmatch(r"/connect/([A-Za-z0-9_-]{43})", path)
        bearer = re.fullmatch(r"Bearer ([A-Za-z0-9_-]{43})", headers.get("authorization", ""))
        if not (direct or bearer) or (direct and "authorization" in headers):
            return await reply(writer, "401 Unauthorized")
        digest = hashlib.sha256((direct or bearer)[1].encode()).hexdigest()
        peer = writer.get_extra_info("peername")[0]
        pid = self.grants.authorize(digest, peer)
        if not pid:
            return await reply(writer, "403 Forbidden")
        discover = path in ("/json/version", "/json/version/")
        if not (discover or direct or re.fullmatch("/devtools/browser/[a-zA-Z0-9-]+", path)):
            return await reply(writer, "404 Not Found")
        if not discover:
            key = headers.get("sec-websocket-key", "")
            if (headers.get("upgrade", "").lower() != "websocket" or
                    "upgrade" not in [v.strip() for v in headers.get("connection", "").lower().split(",")] or
                    headers.get("sec-websocket-version") != "13" or
                    len(base64.b64decode(key, validate=True)) != 16):
                raise ValueError
        async with self.lookups:
            if not self.grants.authorize(digest, peer):
                return await reply(writer, "403 Forbidden")
            port, data = await asyncio.to_thread(self.resolve, pid)
        target = urlsplit(data.get("webSocketDebuggerUrl", "")).path
        if not port or not re.fullmatch("/devtools/browser/[a-zA-Z0-9-]+", target):
            return await reply(writer, "503 Service Unavailable")
        if discover:
            if not self.grants.authorize(digest, peer):
                return await reply(writer, "403 Forbidden")
            return await reply(writer, "200 OK", dict(data, webSocketDebuggerUrl="ws" + self.endpoint[4:] + target))
        if not direct and path != target:
            return await reply(writer, "404 Not Found")
        # Only send the freshly discovered path and required upgrade headers to Chromium.
        upstream, out = await asyncio.open_connection("127.0.0.1", port, limit=16384)
        task = asyncio.current_task()
        pipes = []
        try:
            out.write((f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                       f"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n").encode())
            await out.drain()
            response = await upstream.readuntil(b"\r\n\r\n")
            if not response.startswith(b"HTTP/1.1 101 "):
                return await reply(writer, "502 Bad Gateway")
            if not self.grants.attach(digest, task):
                return await reply(writer, "403 Forbidden")
            writer.write(response)
            await writer.drain()
            deadline.reschedule(None)
            pipes = [asyncio.create_task(relay(reader, out)), asyncio.create_task(relay(upstream, writer))]
            await asyncio.wait(pipes, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.grants.detach(digest, task)
            for pipe in pipes:
                pipe.cancel()
            out.close()
            await asyncio.gather(*pipes, return_exceptions=True)
