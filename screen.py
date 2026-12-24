"""Browser tab screen for temporary links. Only the server chooses CDP methods and targets."""
import base64
import hashlib
import http.client
import json
import os
import re
import socket
import struct
from urllib.parse import urlsplit


def page_path(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", "/json/list")
        res = conn.getresponse()
        if res.status == 200:
            for page in json.loads(res.read(2097152)):
                path = urlsplit(page.get("webSocketDebuggerUrl", "")).path
                if page.get("type") == "page" and re.fullmatch("/devtools/page/[A-Za-z0-9-]+", path):
                    return path
    finally:
        conn.close()
    raise OSError("No page")


class Page:
    def __init__(self, port, path=None):
        self.port = port
        self.path = path or page_path(port)
        self.seq = 0

    def __enter__(self):
        self.sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.reader = self.sock.makefile("rb")
        try:
            key = base64.b64encode(os.urandom(16))
            self.sock.sendall((f"GET {self.path} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                               "Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
                               "Sec-WebSocket-Key: ").encode() + key + b"\r\n\r\n")
            if not self.reader.readline(1024).startswith(b"HTTP/1.1 101 "):
                raise OSError("WebSocket unavailable")
            headers = http.client.parse_headers(self.reader)
            expected = hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()
            if headers.get("Sec-WebSocket-Accept") != base64.b64encode(expected).decode():
                raise OSError("Invalid handshake")
            return self
        except Exception:
            self.__exit__()
            raise

    def __exit__(self, *args):
        self.reader.close()
        self.sock.close()

    def read(self, n):
        buf = self.reader.read(n)
        if len(buf) != n:
            raise OSError("CDP disconnected")
        return buf

    def send(self, opcode, payload):
        mask = os.urandom(4)
        n = len(payload)
        if n > 65535:
            raise ValueError("Command too large")
        length = bytes([128 + n]) if n < 126 else b"\xfe" + struct.pack(">H", n)
        self.sock.sendall(bytes([128 + opcode]) + length + mask +
                          bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def call(self, method, **params):
        self.seq += 1
        self.send(1, json.dumps(dict(id=self.seq, method=method, params=params)).encode())
        chunks = bytearray()
        for _ in range(256):
            code, n = self.read(2)
            if n >= 128 or (code & 15) not in (0, 1, 9, 10):
                raise OSError("Invalid frame")
            if n >= 126:
                n = int.from_bytes(self.read(2 if n == 126 else 8), "big")
            if len(chunks) + n > 16 * 1024 * 1024:
                raise OSError("Frame too large")
            data = self.read(n)
            if code == 137:
                self.send(10, data)
                continue
            if code == 138:
                continue
            chunks.extend(data)
            if code & 128:
                msg = json.loads(chunks)
                chunks.clear()
                if msg.get("id") == self.seq:
                    if "error" in msg:
                        raise OSError("Browser rejected command")
                    return msg["result"]
        raise OSError("No CDP response")

    def frame(self):
        result = self.call("Page.captureScreenshot", format="jpeg", quality=65, captureBeyondViewport=False)
        return base64.b64decode(result["data"], validate=True)

    def input(self, data):
        op = data.get("op")
        if op in ("click", "scroll"):
            v = self.call("Page.getLayoutMetrics")["cssVisualViewport"]
            x, y = data.get("x"), data.get("y")
            if not all(type(n) in (int, float) and 0 <= n <= 1 for n in (x, y)):
                raise ValueError("Invalid coordinates")
            pos = dict(x=x*v["clientWidth"], y=y*v["clientHeight"])
            if op == "click":
                for action in ("mousePressed", "mouseReleased"):
                    self.call("Input.dispatchMouseEvent", type=action, button="left", clickCount=1, **pos)
            else:
                self.call("Input.dispatchMouseEvent", type="mouseWheel", deltaX=0,
                          deltaY=max(-800, min(800, int(data["delta"]))), **pos)
        elif op == "text" and isinstance(data.get("text"), str) and 0 < len(data["text"]) <= 2048:
            self.call("Input.insertText", text=data["text"])
        elif op == "key" and data.get("key") in ("Enter", "Backspace", "Tab", "Escape", "ArrowUp", "ArrowDown"):
            key = data["key"]
            vk = dict(Enter=13, Backspace=8, Tab=9, Escape=27, ArrowUp=38, ArrowDown=40)[key]
            for action in ("keyDown", "keyUp"):
                self.call("Input.dispatchKeyEvent", type=action, key=key, code=key,
                          windowsVirtualKeyCode=vk, text="\r" if key == "Enter" and action == "keyDown" else "")
        else:
            raise ValueError("Unsupported input")
