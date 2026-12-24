"""Optional TLS entry point. No Docker socket, profile directories or web desktop relay."""
import base64
import http.client
import http.cookies
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

LOGIN = b"""<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>z-chromium</title><style>body{background:#121721;color:white;display:grid;place-content:center;min-height:90vh;font:16px system-ui}form{display:grid;gap:14px;width:min(320px,90vw)}input,button{padding:12px;border:0;border-radius:9px;font:inherit}button{background:#3861ce;color:white}</style>
<form method=post><h2>z-chromium</h2><input name=user required placeholder=Administrator autocomplete=username>
<input name=password required type=password placeholder=Password autocomplete=current-password>
<button>Sign in</button><output></output></form><script>document.querySelector('form').onsubmit=async e=>{
e.preventDefault();const r=await fetch('/login',{method:'POST',headers:{'X-EndlessChrome':'1'},body:JSON.stringify(Object.fromEntries(new FormData(e.target)))});
if(r.ok)location.replace('/');else document.querySelector('output').textContent=r.status===429?'Try again later':'Access denied'}</script></html>"""


class Edge(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, host, origin, cert, key, user, password, secret, manager, gateway):
        url = urlsplit(origin)
        if (url.scheme != "https" or not url.hostname or url.username or url.path or url.query or url.fragment
                or len(password) < 16 or len(secret) < 32 or secret == password):
            raise ValueError("Check HTTPS origin and private credentials")
        self.origin = origin
        self.authority = url.netloc
        self.user, self.password, self.secret = user, password, secret
        self.manager, self.gateway = manager, gateway
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self.tls.load_cert_chain(cert, key)
        self.lock = threading.Lock()
        self.logins, self.sessions = {}, {}
        self.slots = threading.BoundedSemaphore(96)
        super().__init__((host, 443 if url.port is None else url.port), Handler)

    def process_request(self, request, address):
        if self.slots.acquire(False):
            super().process_request(request, address)
        else:
            request.close()

    def process_request_thread(self, request, address):
        try:
            request.settimeout(10)
            with self.tls.wrap_socket(request, server_side=True) as sock:
                self.finish_request(sock, address)
                sock.settimeout(.5)
                sock.unwrap().close()
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            request.close()
            self.slots.release()

    def login(self, peer, data):
        now = time.monotonic()
        with self.lock:
            end, n = self.logins.get(peer, (0, 0))
            if now >= end:
                end, n = now + 60, 0
            if n >= 5:
                return 429, ""
            if not (isinstance(data, dict) and data.get("user") == self.user and
                    secrets.compare_digest(str(data.get("password", "")).encode(), self.password.encode())):
                if len(self.logins) >= 4096:
                    self.logins.pop(next(iter(self.logins)))
                self.logins[peer] = end, n + 1
                return 401, ""
            self.logins.pop(peer, None)
            sid = secrets.token_urlsafe(32)
            if len(self.sessions) >= 64:
                self.sessions.pop(next(iter(self.sessions)))
            self.sessions[sid] = now + 1800
            return 200, sid


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, status, data=b"{}", mime="application/json", cookie=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(data)))
        if cookie is not None:
            self.send_header("Set-Cookie", f"__Host-zadmin={cookie}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age={1800 if cookie else 0}")
        self.end_headers()
        self.wfile.write(data)

    def route(self):
        self.close_connection = True
        s = self.server
        peer = self.client_address[0]
        h = self.headers
        if (h.get("Host", "").lower() != s.authority.lower() or h.get("Transfer-Encoding")
                or any(len(h.get_all(k)) != 1 for k in h.keys())):
            return self.respond(400)
        if h.get("Origin", s.origin) != s.origin:
            return self.respond(403)
        path = self.path.partition("?")[0]
        if not re.fullmatch(r"/[A-Za-z0-9/_.-]*", path) or ".." in path or "//" in path:
            return self.respond(404)
        n = int(h.get("Content-Length", 0))
        if not 0 <= n <= 65536:
            return self.respond(413)
        if self.command == "GET":
            if n:
                return self.respond(400)
            if path.startswith(("/json/", "/devtools/", "/connect/")):
                if "Origin" in h or self.path != path:
                    return self.respond(403)
                return self.cdp()
        body = self.rfile.read(n)
        if self.command != "GET" and h.get("X-EndlessChrome") != "1":
            return self.respond(403)
        if len(body) != n:
            return self.respond(400)
        if path == "/login" and self.command == "POST":
            status, sid = s.login(peer, json.loads(body))
            return self.respond(status, cookie=sid)
        jar = http.cookies.SimpleCookie(h.get("Cookie", ""))
        sid = jar["__Host-zadmin"].value if "__Host-zadmin" in jar else ""
        if path == "/logout" and self.command == "POST":
            with s.lock:
                s.sessions.pop(sid, None)
            return self.respond(200, cookie="")
        public = (path, self.command) in (("/assist", "GET"), ("/api/assist", "POST"))
        machine = path == "/api/agent" and self.command == "POST"
        if not (public or machine):
            with s.lock:
                valid = s.sessions.get(sid, 0) > time.monotonic()
            if not valid:
                if path == "/" and self.command == "GET":
                    return self.respond(200, LOGIN, "text/html;charset=utf-8")
                return self.respond(401)
            if not (path in ("/", "/healthz") or path.startswith("/api/") or re.fullmatch("/p/[a-f0-9]{8}/icon.svg", path)):
                return self.respond(404)
            if path.endswith(("/password", "/cdp")):
                return self.respond(403)
        headers = {"X-Z-Edge": s.secret, "X-Z-Peer": peer, "X-Forwarded-For": peer,
                   "X-EndlessChrome": "1", "Content-Type": "application/json"}
        if machine:
            headers["Authorization"] = h.get("Authorization", "")
        elif not public:
            auth = base64.b64encode(f"{s.user}:{s.password}".encode()).decode()
            headers["Authorization"] = "Basic " + auth
        conn = http.client.HTTPConnection("127.0.0.1", s.manager, timeout=120)
        try:
            conn.request(self.command, self.path, body, headers)
            res = conn.getresponse()
            self.respond(res.status, res.read(), res.getheader("Content-Type", "application/json"))
        finally:
            conn.close()

    do_GET = do_POST = do_PATCH = do_DELETE = route

    def cdp(self):
        s = self.server
        lines = [f"GET {self.path} HTTP/1.1", "Host: " + s.authority, "X-Z-Edge: " + s.secret,
                 "X-Z-Peer: " + self.client_address[0]]
        for key in ("Authorization", "Connection", "Upgrade", "Sec-WebSocket-Key", "Sec-WebSocket-Version"):
            if key in self.headers:
                value = self.headers[key]
                if not value.isascii() or not value.isprintable():
                    return self.respond(400)
                lines.append(key + ": " + value)
        with socket.create_connection(("127.0.0.1", s.gateway), 5) as up:
            up.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            up.settimeout(75)
            data = b""
            while b"\r\n\r\n" not in data:
                buf = up.recv(65536)
                if not buf or len(data) > 65536:
                    return self.respond(502)
                data += buf
            self.connection.sendall(data)
            if data.startswith(b"HTTP/1.1 101 "):
                self.connection.settimeout(None)
                up.settimeout(None)

                def forward():
                    try:
                        while buf := self.rfile.read1(65536):
                            up.sendall(buf)
                    except OSError:
                        pass
                    finally:
                        try:
                            up.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                threading.Thread(target=forward, daemon=True).start()
            try:
                while buf := up.recv(65536):
                    self.connection.sendall(buf)
            finally:
                self.connection.shutdown(socket.SHUT_RDWR)


if __name__ == "__main__":
    env = os.environ
    Edge(env.get("Z_EDGE_BIND", "0.0.0.0"), env["Z_PUBLIC_ORIGIN"], "/tls/fullchain.pem", "/tls/key.pem",
         env["ENDLESS_USER"], env["ENDLESS_PASSWORD"], env["Z_EDGE_TOKEN"], int(env["ENDLESS_PORT"]),
         int(env["Z_CDP_PORT"])).serve_forever()
