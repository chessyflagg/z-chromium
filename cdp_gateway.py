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
        self.disabled = (profiles / ".gateway-disabled").exists()
        for path in profiles.glob("*/cdp-grants.json"):
            pid = path.parent.name
            if re.fullmatch("[0-9a-f]{8}", pid) and (path.parent / "profile.json").is_file():
                try:
                    for record in json.loads(path.read_text("utf8")):
                        digest = record["digest"]
                        if (not re.fullmatch("[a-f0-9]{64}", digest) or digest in self.records or
                                record["pid"] != pid or not ipaddress.ip_network(record["source"]).prefixlen or
                                not re.fullmatch("[a-f0-9]{16}", record["id"]) or
                                type(record.get("expires", 0)) is not int or
                                not isinstance(record["name"], str) or type(record["created"]) is not int):
                            raise ValueError
                        self.records[digest] = record
                except (KeyError, TypeError, ValueError):
                    raise ValueError(f"实例 {pid} 的授权文件无效") from None

    def set_enabled(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("请选择网关状态")
        with self.lock:
            marker = self.profiles / ".gateway-disabled"
            if enabled:
                marker.unlink(missing_ok=True)
            else:
                marker.touch()
            self.disabled = not enabled
            if self.disabled:
                for tasks in self.sessions.values():
                    for task in tasks:
                        task.get_loop().call_soon_threadsafe(task.cancel)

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
                         maintenance=r.get("maintenance") is True, expires=r.get("expires"), connections=len(self.sessions.get(d, ())))
                    for d, r in self.records.items() if r["pid"] == pid]

    def counts(self):
        totals = {}
        with self.lock:
            for digest, record in self.records.items():
                row = totals.setdefault(record["pid"], {"grants": 0, "connections": 0})
                row["grants"] += 1
                row["connections"] += len(self.sessions.get(digest, ()))
        return totals

    def issue(self, pid, name, source, days=30, maintenance=False):
        if type(maintenance) is not bool:
            raise ValueError("请确认维护权限")
        if type(days) is not int or not 1 <= days <= 365:
            raise ValueError("有效期须为 1 至 365 天")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40 or not name.isprintable():
            raise ValueError("请填写 1–40 字的服务名称")
        try:
            network = ipaddress.ip_network(source.strip()) if isinstance(source, str) else None
            if not network or not network.prefixlen:
                raise ValueError
        except ValueError:
            raise ValueError("请指定来源 IPv4、IPv6 或网段，不允许全部地址")
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        record = dict(id=secrets.token_hex(8), pid=pid, name=name.strip(), source=str(network),
                      digest=digest, maintenance=maintenance, created=int(time.time()), expires=int(time.time()) + 86400 * days)
        with self.lock:
            existing = [r for r in self.records.values() if r["pid"] == pid]
            if len(existing) >= 32 or any(r["name"] == record["name"] for r in existing):
                raise ValueError("服务名称须唯一，每个实例最多 32 项授权")
            self._save(pid, existing + [record])
            self.records[digest] = record
        return dict(id=record["id"], token=token)

    def rotate(self, pid, key):
        """Replace only the secret. Preserve the grant identity, scope and original expiry."""
        with self.lock:
            records = [r for r in self.records.values() if r["pid"] == pid]
            old = next((r for r in records if r["id"] == key), None)
            if not old or old.get("expires", float("inf")) <= time.time():
                raise ValueError("授权不存在或已到期")
            token = secrets.token_urlsafe(32)
            digest = hashlib.sha256(token.encode()).hexdigest()
            new = dict(old, digest=digest)
            self._save(pid, [new if r is old else r for r in records])
            self.records.pop(old["digest"])
            self.records[digest] = new
            for task in self.sessions.pop(old["digest"], ()):
                task.get_loop().call_soon_threadsafe(task.cancel)
            return dict(id=key, token=token)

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

    def interrupt(self, pid):
        with self.lock:
            for digest, record in self.records.items():
                if record["pid"] == pid:
                    for task in self.sessions.get(digest, ()):
                        task.get_loop().call_soon_threadsafe(task.cancel)

    def identity(self, digest):
        with self.lock:
            return self.records.get(digest, {}).get("id", "unknown")

    def can_maintain(self, digest):
        with self.lock:
            return self.records.get(digest, {}).get("maintenance") is True

    def authorize(self, digest, peer):
        with self.lock:
            record = self.records.get(digest)
            if (not self.disabled and record and record.get("expires", float("inf")) > time.time()
                    and ipaddress.ip_address(peer) in ipaddress.ip_network(record["source"])):
                return record["pid"]

    def attach(self, digest, task):
        with self.lock:
            if self.disabled or digest not in self.records:  # revoked during discovery or handshake
                return False
            expires = self.records[digest].get("expires")
            if expires is not None and expires <= time.time():
                return False
            self.sessions.setdefault(digest, set()).add(task)
            return True

    def expiry(self, digest):
        with self.lock:
            return self.records.get(digest, {}).get("expires")

    def detach(self, digest, task):
        with self.lock:
            if digest in self.sessions:
                self.sessions[digest].discard(task)


def configuration(bind, port, host, data):
    address = ipaddress.ip_address(bind)
    if address.is_unspecified or address.is_multicast or not 1024 <= port <= 65535:
        raise ValueError("请指定具体的 IP 监听地址和 1024–65535 端口")
    host = host or bind
    if ":" in host:
        if "%" in host:
            raise ValueError("不支持带区域标识的地址")
        authority = f"[{ipaddress.IPv6Address(host)}]"
    else:
        authority = host
    if ":" not in host and (len(host) > 253 or not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
                                  for part in host.split("."))):
        raise ValueError("Z_CDP_HOST 只能填域名或 IP 地址")
    tls = None
    if not address.is_loopback or (data / "tls/cdp.crt").exists():
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(data / "tls/cdp.crt", data / "tls/cdp.key", password="")
    elif host != bind:
        raise ValueError("无 TLS 的回环测试仅限本机地址")
    return f"{'https' if tls else 'http'}://{authority}:{port}", tls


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


class Controls:
    """Serialize browser control across gateway and desktop without holding the Docker lock."""
    def __init__(self):
        self.lock = threading.Lock()
        self.active = {}
        self.released = {}
        self.generations = {}
        self.humans = set()
        self.viewers = {}

    def reserve(self, pid):
        with self.lock:
            owner = self.active.get(pid, (None,))[0]
            if pid in self.humans or (owner is not None and (not isinstance(owner, str) or owner == "desktop")):
                return False
            self.humans.add(pid)
            return True

    def release(self, pid):
        with self.lock:
            self.humans.discard(pid)
            self._mark_used(pid)

    def watching(self, pid, delta):
        with self.lock:
            if delta > 0 and pid in self.active and not isinstance(self.active[pid][0], str):
                raise ValueError("实例维护中")
            self.viewers[pid] = max(0, self.viewers.get(pid, 0) + delta)
            if not self.viewers[pid]:
                self._mark_used(pid)

    def blocked(self, pid):
        with self.lock:
            return pid in self.humans

    def occupied(self, pid):
        with self.lock:
            return pid in self.active

    def enter(self, pid, owner):
        with self.lock:
            if pid in self.humans or (not isinstance(owner, str) and self.viewers.get(pid)):
                return False
            current, n = self.active.get(pid, (owner, 0))
            if current != owner or (owner != "desktop" and n >= 2):
                return False
            self.active[pid] = owner, n + 1
            return True

    def leave(self, pid, used=True):
        with self.lock:
            owner, n = self.active[pid]
            if n == 1:
                del self.active[pid]
                if used:
                    self._mark_used(pid)
            else:
                self.active[pid] = owner, n - 1

    def status(self, pid, grants):
        with self.lock:
            owner, count = self.active.get(pid, (None, 0))
            human = pid in self.humans
            viewers = self.viewers.get(pid, 0)
        if human:
            label = "人工接管"
        elif owner == "desktop":
            label = "本机桌面"
        elif isinstance(owner, str):
            label = grants.identity(owner) if grants else "CDP"
        else:
            label = "维护中" if owner is not None else ""
        return dict(controller=label, viewers=viewers, connections=count)

    def busy(self, pid):
        with self.lock:
            return pid in self.active or pid in self.humans or bool(self.viewers.get(pid))

    def _mark_used(self, pid):
        # Multiple releases can share a clock tick. Bind previews to each completed use.
        self.released[pid] = time.monotonic()
        self.generations[pid] = self.generations.get(pid, 0) + 1

    def generation(self, pid):
        with self.lock:
            return self.generations.get(pid, 0)

    def last_release(self, pid):
        with self.lock:
            return self.released.get(pid, 0)


class Gateway:
    def __init__(self, endpoint, grants, resolve, controls=None, audit=None, edge_secret=""):
        self.edge_secret = edge_secret
        self.audit = audit or (lambda *args: None)
        self.controls = controls or Controls()
        self.can_wake = controls is not None
        self.endpoint = endpoint
        self.grants = grants
        self.resolve = resolve
        self.clients = 0
        self.failures = {}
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
        peer = writer.get_extra_info("peername")[0]
        if self.edge_secret:
            if peer != "127.0.0.1" or not secrets.compare_digest(self.edge_secret, headers.get("x-z-edge", "")):
                return await reply(writer, "403 Forbidden")
            peer = str(ipaddress.ip_address(headers.get("x-z-peer", "")))
        if self.grants.disabled:
            return await reply(writer, "503 Service Unavailable")
        now = time.monotonic()
        until, count = self.failures.get(peer, (0, 0))
        if now >= until:
            until, count = now + 60, 0
        if count >= 10:
            return await reply(writer, "429 Too Many Requests")
        direct = re.fullmatch(r"/connect/([A-Za-z0-9_-]{43})", path)
        bearer = re.fullmatch(r"Bearer ([A-Za-z0-9_-]{43})", headers.get("authorization", ""))
        credential = None if direct and "authorization" in headers else direct or bearer
        digest = hashlib.sha256(credential[1].encode()).hexdigest() if credential else None
        pid = self.grants.authorize(digest, peer) if digest else None
        if not pid:
            if len(self.failures) >= 4096 and peer not in self.failures:
                self.failures.pop(next(iter(self.failures)))
            self.failures[peer] = until, count + 1
            self.audit("gateway", "CDP 认证失败", peer)
            return await reply(writer, "403 Forbidden" if digest else "401 Unauthorized")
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
        actor = self.grants.identity(digest)
        if not self.controls.enter(pid, digest):
            self.audit(pid, "CDP 控制冲突", actor)
            return await reply(writer, "409 Conflict")
        try:
            deadline.reschedule(asyncio.get_running_loop().time() + 60)
            await self.connect(reader, writer, deadline, pid, digest, peer, discover, direct, path,
                               headers.get("sec-websocket-key"))
        finally:
            self.controls.leave(pid)
            if not discover:
                self.audit(pid, "CDP 连接结束", actor)

    async def connect(self, reader, writer, deadline, pid, digest, peer, discover, direct, path, key):
        async with self.lookups:
            if not self.grants.authorize(digest, peer):
                return await reply(writer, "403 Forbidden")
            if self.can_wake:
                port, data = await asyncio.to_thread(self.resolve, pid, lambda: self.grants.authorize(digest, peer))
            else:
                port, data = await asyncio.to_thread(self.resolve, pid)
        target = urlsplit(data.get("webSocketDebuggerUrl", "")).path
        if not self.grants.authorize(digest, peer):
            return await reply(writer, "403 Forbidden")
        if not port or not re.fullmatch("/devtools/browser/[a-zA-Z0-9-]+", target):
            self.audit(pid, "CDP 目标不可用", self.grants.identity(digest))
            return await reply(writer, "503 Service Unavailable")
        if discover:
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
            if self.controls.blocked(pid):
                return await reply(writer, "409 Conflict")
            self.audit(pid, "CDP 已接入", self.grants.identity(digest))
            writer.write(response)
            await writer.drain()
            expires = self.grants.expiry(digest)
            deadline.reschedule(None if expires is None else asyncio.get_running_loop().time() + expires - time.time())
            pipes = [asyncio.create_task(relay(reader, out)), asyncio.create_task(relay(upstream, writer))]
            await asyncio.wait(pipes, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.grants.detach(digest, task)
            for pipe in pipes:
                pipe.cancel()
            out.close()
            await asyncio.gather(*pipes, return_exceptions=True)
