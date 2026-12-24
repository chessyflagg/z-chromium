#!/lsiopy/bin/python3
"""Browser-local SOCKS5 endpoint for a single authenticated upstream proxy."""
import asyncio
import base64
from contextlib import suppress
import ipaddress
import json
from pathlib import Path
import re
import ssl
from urllib.parse import urlsplit


async def destination(reader):
    kind = (await reader.readexactly(1))[0]
    if kind == 3:
        name = await reader.readexactly((await reader.readexactly(1))[0])
        if not re.fullmatch(rb"[A-Za-z0-9._-]{1,253}", name):
            raise ValueError
        return name.decode("ascii")
    if kind not in (1, 4):
        raise ValueError
    return str(ipaddress.ip_address(await reader.readexactly(4 if kind == 1 else 16)))


async def authenticate(reader, writer, scheme, user, password, host, port):
    if scheme == "socks5":
        writer.write(b"\x05\x01\x02")
        if await reader.readexactly(2) != b"\x05\x02":
            raise ValueError
        writer.write(b"\x01" + bytes([len(user)]) + user + bytes([len(password)]) + password)
        if await reader.readexactly(2) != b"\x01\x00":
            raise ValueError
        try:
            ip = ipaddress.ip_address(host)
            address = bytes([1 if ip.version == 4 else 4]) + ip.packed
        except ValueError:
            address = bytes([3, len(host)]) + host.encode("ascii")
        writer.write(b"\x05\x01\x00" + address + port.to_bytes(2, "big"))
        if await reader.readexactly(3) != b"\x05\x00\x00":
            raise ValueError
        await destination(reader)
        await reader.readexactly(2)
    else:
        target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        auth = base64.b64encode(user + b":" + password)
        writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n".encode("ascii")
                     + b"Proxy-Authorization: Basic " + auth + b"\r\n\r\n")
        response = await reader.readuntil(b"\r\n\r\n")
        if not re.match(rb"HTTP/1\.[01] 200[ \r]", response):
            raise ValueError


async def pipe(reader, writer):
    while block := await reader.read(65536):
        writer.write(block)
        await writer.drain()


async def client(reader, writer, config):
    upstream = None
    tasks = []
    try:
        async with asyncio.timeout(15):
            version, count = await reader.readexactly(2)
            if version != 5 or 0 not in await reader.readexactly(count):
                return
            writer.write(b"\x05\x00")
            if await reader.readexactly(3) != b"\x05\x01\x00":
                raise ValueError
            host = await destination(reader)
            port = int.from_bytes(await reader.readexactly(2), "big")
            proxy = urlsplit(config["proxy"])
            tls = ssl.create_default_context() if proxy.scheme == "https" else None
            source, upstream = await asyncio.open_connection(proxy.hostname, proxy.port, ssl=tls)
            await authenticate(source, upstream, proxy.scheme, config["user"].encode(),
                               config["password"].encode(), host, port)
            writer.write(b"\x05\x00\x00\x01" + bytes(6))
            await writer.drain()
        tasks = [asyncio.create_task(pipe(reader, upstream)), asyncio.create_task(pipe(source, writer))]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except (OSError, EOFError, ValueError, asyncio.LimitOverrunError):
        with suppress(OSError):
            writer.write(b"\x05\x01\x00\x01" + bytes(6))
    finally:
        for task in tasks:
            task.cancel()
        if upstream:
            upstream.close()
        writer.close()
        await asyncio.gather(*tasks, return_exceptions=True)


async def main():
    cfg = json.loads(Path("/root/z-proxy.json").read_text("utf-8"))
    async with await asyncio.start_server(lambda r, w: client(r, w, cfg), "127.0.0.1", 1081) as server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
