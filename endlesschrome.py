"""z-chromium: run and manage many isolated Chromium profiles from one web dashboard.

python endlesschrome.py              dashboard on http://localhost:8790
python endlesschrome.py --selftest
python endlesschrome.py --stop-all   close every running profile cleanly

Env: ENDLESS_PORT (8790), ENDLESS_DATA (./data), ENDLESS_TZ (e.g. Europe/Berlin),
     ENDLESS_USER (endless) + ENDLESS_PASSWORD turn on a login; ENDLESS_BIND + ENDLESS_PASSWORD to reach it from other devices (password required then).
"""
import base64, hashlib, hmac, html, http.cookies, json, os, random, re, secrets, shutil, socket, subprocess, sys, threading, time, uuid
import urllib.request
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DIR = Path(__file__).resolve().parent
if (DIR / ".env").exists():  # KEY=VALUE lines; real environment variables win
    for line in (DIR / ".env").read_text("utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and not key.strip().startswith("#"):
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))
HOST_ROOT = Path(os.environ.get("Z_HOST_ROOT", DIR))
DATA = Path(os.environ.get("ENDLESS_DATA", DIR / "data")).resolve()
PROFILES, SHARED = DATA / "profiles", DATA / "shared"
KINDS = {  # what a profile runs: browser/os share Selkies + /config; android and windows are KVM machines with noVNC
    "browser": os.environ.get("ENDLESS_IMAGE", "lscr.io/linuxserver/chromium:latest"),
    "os": os.environ.get("ENDLESS_OS_IMAGE", "lscr.io/linuxserver/webtop:ubuntu-xfce"),
    "android": os.environ.get("ENDLESS_ANDROID_IMAGE", "budtmo/docker-android:emulator_14.0"),
    "windows": os.environ.get("ENDLESS_WINDOWS_IMAGE", "dockurr/windows:latest"),
}
NOVNC_KINDS = ("android", "windows")  # viewer served from / (no subfolder mode), so the relay strips /v/<id>
PORT = int(os.environ.get("ENDLESS_PORT", 8790))
BIND = os.environ.get("ENDLESS_BIND", "127.0.0.1")
LOCAL = BIND in ("127.0.0.1", "localhost")
USER = os.environ.get("ENDLESS_USER", "endless")
PASSWORD = os.environ.get("ENDLESS_PASSWORD", "")
FIRST_PORT = int(os.environ.get("Z_FIRST_PORT", "23100"))
if not 1024 <= FIRST_PORT <= 65534:
    raise ValueError("Z_FIRST_PORT must be 1024..65534")
FOLDERS = ("Downloads", "Documents", "Shared")
ICON_SIZES = ("48", "192", "512")  # favicon, app icon, splash/store icon
PALETTE = ["#4f7cff", "#ff6b4f", "#22b07d", "#b55cff", "#ffb020", "#ff4f9a", "#14a8c4", "#7a8b99"]
lock = threading.RLock()  # create() restarts a clone source while holding it


# ---------- profiles (profile.json is the source of truth, docker only says what runs) ----------

def load(pid):
    return json.loads((PROFILES / pid / "profile.json").read_text("utf-8"))


def save(p):
    with lock:
        dest = PROFILES / p["id"] / "profile.json"
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(json.dumps(p, indent=2), "utf-8")
        tmp.replace(dest)


def all_profiles():
    if not PROFILES.exists():
        return []
    ps = [load(d.name) for d in PROFILES.iterdir() if (d / "profile.json").exists()]
    return sorted(ps, key=lambda p: p["created"])


def docker(*args, timeout=900):
    r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError(r.stderr.strip() or f"docker {args[0]} failed")
    return r.stdout


def running_ids():
    out = docker("ps", "--filter", "label=endlesschrome", "--format", '{{.Label "endlesschrome"}}', timeout=30)
    return {pid for pid in out.split() if re.fullmatch(r"[a-f0-9]{8}", pid) and (PROFILES / pid / "profile.json").is_file()}


def port_free(port):
    for host in ("127.0.0.1", "0.0.0.0"):
        with socket.socket() as s:
            try:
                s.bind((host, port))
            except OSError:
                return False  # in use, or reserved (Windows/Hyper-V reserves whole ranges)
    return True


def alloc_ports(n):
    used = {v for p in all_profiles() for v in p["ports"].values()}
    out, port = [], FIRST_PORT
    used.add(PORT)
    while len(out) < n:
        if port > 65535:
            raise RuntimeError("No free port pair. Check Z_FIRST_PORT and existing profiles.")
        if port not in used and port_free(port):
            out.append(port)
        port += 1
    return out


# socks5:// makes Chromium resolve DNS through Tor too; WebRTC may not send UDP around the proxy (real-IP leak)
TOR_FLAGS = " --proxy-server=socks5://127.0.0.1:9050 --force-webrtc-ip-handling-policy=disable_non_proxied_udp"


def image_of(p):
    return KINDS[p.get("kind", "browser")]


def in_image(image, script, *mounts):
    """Run a shell line in the profile's image, so Linux owners/symlinks inside profiles are handled on any host."""
    vols = [a for host, ctr in mounts for a in ("-v", f"{host}:{ctr}")]
    docker("run", "--rm", *vols, "--entrypoint", "sh", image, "-c", script)


def box_volumes(pid, kind):
    # emulator/VM disks live in docker volumes: fast, and no Windows bind-mount issues with qemu images
    return {"android": [(f"endless-{pid}-emulator", "/home/androidusr/emulator"), (f"endless-{pid}-android", "/home/androidusr/.android")],
            "windows": [(f"endless-{pid}-windows", "/storage")]}.get(kind, [])


def android_prepare(p):
    """New volumes are root-owned; the emulator runs as uid 1300."""
    vols = [a for i, (v, _) in enumerate(box_volumes(p["id"], "android")) for a in ("-v", f"{v}:/v{i}")]
    docker("run", "--rm", "-u", "0", *vols, "--entrypoint", "sh", image_of(p), "-c", "chown 1300:1301 /v0 /v1")


class PortConflict(RuntimeError):
    pass


def cdp_ready(port):
    """Check HTTP discovery without following redirects or using system proxies."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", "/json/version")
        r = conn.getresponse()
        if r.status != 200:
            return False
        data = json.loads(r.read(65536))
        return isinstance(data, dict) and str(data.get("webSocketDebuggerUrl", "")).startswith(("ws://", "wss://"))
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def start(pid):
    with lock:
        if pid not in running_ids():
            _launch(pid)
        if load(pid).get("kind", "browser") == "browser":
            (PROFILES / pid / ".restore").touch()


def restore(delays=(0, 1, 3, 7, 15)):
    """Retry transient Docker startup and --rm cleanup races in bounded rounds."""
    pending = [p["id"] for p in all_profiles() if p.get("kind", "browser") == "browser"]
    for delay in delays:
        if not pending:
            return
        if delay:
            time.sleep(delay)
        retry = []
        for pid in pending:
            try:
                with lock:
                    # A manual stop or deletion during backoff cancels this request.
                    if (PROFILES / pid / ".restore").exists():
                        start(pid)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                print(f"Restore attempt failed for {pid}: {exc}", file=sys.stderr, flush=True)
                retry.append(pid)
        pending = retry
    if pending:
        print(f"Restore exhausted for {', '.join(pending)}. Check Docker logs and ports.",
              file=sys.stderr, flush=True)


def _launch(pid):
    p, home = load(pid), PROFILES / pid / "home"
    if p.get("kind", "browser") == "browser":
        # Docker owns the actual bind. A probe must not mistake TIME_WAIT for a listener.
        for role, port in p["ports"].items():
            if port == PORT:
                raise PortConflict(f"{role} port {port} conflicts with the dashboard")
            with socket.socket() as sock:
                sock.settimeout(0.3)
                if sock.connect_ex(("127.0.0.1", port)) == 0:
                    raise PortConflict(f"{role} port {port} is busy. Free it and retry. Ports unchanged.")
    elif not all(map(port_free, p["ports"].values())):
        p["ports"] = dict(zip(p["ports"], alloc_ports(len(p["ports"]))))
        save(p)
    pr = p["ports"]
    args = ["run", "-d", "--rm", "--name", f"endless-{pid}", "--label", f"endlesschrome={pid}",
            "--hostname", re.sub(r"[^a-z0-9-]", "", p["name"].lower().replace(" ", "-"))[:40] or pid]
    if p.get("kind") == "android":
        android_prepare(p)
        # second port = ADB, so `adb connect 127.0.0.1:<port>` / Android Studio can deploy to the box
        args += ["--device", "/dev/kvm", "-p", f"127.0.0.1:{pr['view']}:6080", "-p", f"127.0.0.1:{pr['cdp']}:5555",
                 "-e", "EMULATOR_DEVICE=Samsung Galaxy S10", "-e", "WEB_VNC=true",
                 "-e", "EMULATOR_ADDITIONAL_ARGS=-memory 2048"]
        args += [a for v, path in box_volumes(pid, "android") for a in ("-v", f"{v}:{path}")]
        if os.environ.get("ENDLESS_TZ"):
            args += ["-e", f"TZ={os.environ['ENDLESS_TZ']}"]
        return docker(*args, image_of(p))
    if p.get("kind") == "windows":
        # dockur/windows: the first start downloads and installs Windows 11 into /storage (~20 min)
        args += ["--device", "/dev/kvm", "--device", "/dev/net/tun", "--cap-add", "NET_ADMIN",
                 "-p", f"127.0.0.1:{pr['view']}:8006"]
        args += [a for v, path in box_volumes(pid, "windows") for a in ("-v", f"{v}:{path}")]
        return docker(*args, image_of(p))
    args += ["--shm-size=1g", "-p", f"127.0.0.1:{pr['view']}:3000",
            "-v", f"{home}:/config", "-v", f"{SHARED}:/config/Shared",
            "-e", f"TITLE={p['name']}", "-e", f"SUBFOLDER=/v/{pid}/",  # the dashboard proxies the viewer at this path
            # viewer's mic -> the box's default source; "demand" asks the browser only while an app in the box records
            "-e", "SELKIES_MICROPHONE_ENABLED=true", "-e", "SELKIES_MICROPHONE_ON_START=demand"]
    if p.get("kind", "browser") == "browser":
        args += ["-p", f"127.0.0.1:{pr['cdp']}:9223",
                 "-v", f"{HOST_ROOT / 'cdp-forward'}:/custom-services.d/cdp-forward:ro",
                 "-e", "CHROME_CLI=--remote-debugging-port=9222 --hide-crash-restore-bubble --restore-last-session"  # tabs come back on every start
                 + TOR_FLAGS * bool(p.get("tor"))]
        if p.get("tor"):  # the box installs and runs its own Tor, so each box gets its own circuits
            args += ["-v", f"{HOST_ROOT / 'tor' / 'install'}:/custom-cont-init.d/tor:ro", "-v", f"{HOST_ROOT / 'tor' / 'run'}:/custom-services.d/tor:ro"]
        if (DIR / "policies").is_dir():
            args += ["-v", f"{HOST_ROOT / 'policies'}:/etc/chromium/policies/managed:ro"]
    if os.environ.get("ENDLESS_TZ"):
        args += ["-e", f"TZ={os.environ['ENDLESS_TZ']}"]
    if hasattr(os, "getuid"):
        args += ["-e", f"PUID={os.getuid()}", "-e", f"PGID={os.getgid()}"]
    try:
        docker(*args, image_of(p))
    except RuntimeError as exc:
        if any(t in str(exc).lower() for t in ("port is already allocated", "address already in use")):
            raise PortConflict("Docker could not bind the saved ports. Free them and retry.") from exc
        raise


def stop(pid):
    with lock:
        _stop(pid)
        (PROFILES / pid / ".restore").unlink(missing_ok=True)


def _stop(pid):
    if pid in running_ids():
        # On Linux, SIGINT requests a normal browser exit. SIGTERM takes the
        # session-ending path and can lose recently written persistent cookies.
        docker("exec", f"endless-{pid}", "sh", "-c",
               "pkill -INT -o -x chromium; for i in $(seq 20); do pgrep -x chromium >/dev/null || break; sleep .5; done",
               timeout=30)
        # the emulator needs longer to flush its disk images; windows gets an ACPI shutdown, which can take minutes
        t = {"android": 30, "windows": 120}.get(load(pid).get("kind"), 10)
        docker("stop", "-t", str(t), f"endless-{pid}", timeout=t + 60)  # --rm removes it
        for _ in range(40):  # ...in the background: a start right now would clash with the old container's name
            if not docker("ps", "-aq", "--filter", f"name=^endless-{pid}$", timeout=30).strip():
                break
            time.sleep(.5)


def create(name, color=None, clone_of=None, kind="browser"):
    with lock:
        pid = uuid.uuid4().hex[:8]
        view, cdp = alloc_ports(2)
        root = PROFILES / pid
        (root / "home").mkdir(parents=True)
        SHARED.mkdir(parents=True, exist_ok=True)
        p = {"id": pid, "name": name, "color": color or random.choice(PALETTE), "created": time.time(),
             "ports": {"view": view, "cdp": cdp}, "kind": kind}
        if clone_of:
            src = load(clone_of)
            p["kind"] = src.get("kind", "browser")
            if src.get("tor"):
                p["tor"] = True
            if src.get("icon"):
                for s in ICON_SIZES:
                    shutil.copy(PROFILES / clone_of / f"icon-{s}.png", root / f"icon-{s}.png")
                p["icon"] = src["icon"]
            if box_locked(clone_of):  # a clone of a locked box stays locked
                shutil.copy(PROFILES / clone_of / "password.json", root / "password.json")
            was_running = clone_of in running_ids()
            stop(clone_of)  # copy a closed profile, not one Chromium is writing to
            try:
                if box_volumes(pid, p["kind"]):
                    if p["kind"] == "android":
                        android_prepare(p)
                    pairs = list(zip(box_volumes(clone_of, p["kind"]), box_volumes(pid, p["kind"])))
                    mounts = [m for i, ((s, _), (d, _)) in enumerate(pairs) for m in ((s, f"/s{i}"), (d, f"/d{i}"))]
                    # --sparse=always: the windows disk is a 64 GB sparse file, mostly holes
                    in_image(image_of(src), " && ".join(f"cp -a --sparse=always /s{i}/. /d{i}/" for i in range(len(pairs))), *mounts)
                else:
                    in_image(image_of(src), "cp -a /src/. /dst/ && rm -f /dst/.config/chromium/Singleton*",
                             (PROFILES / clone_of / "home", "/src"), (root / "home", "/dst"))
            finally:
                if was_running:
                    start(clone_of)
        else:
            for f in FOLDERS[:2]:
                (root / "home" / f).mkdir()
        save(p)
    start(pid)
    return p


def delete(pid):
    with lock:
        _delete(pid)


def _delete(pid):
    stop(pid)
    in_image(image_of(load(pid)), "rm -rf /p/home", (PROFILES / pid, "/p"))
    if vols := box_volumes(pid, load(pid).get("kind")):
        docker("volume", "rm", "-f", *[v for v, _ in vols])
    shutil.rmtree(PROFILES / pid)


MAX_APK = 1_000_000_000


def install_apk(pid, data):
    """Copy an uploaded APK into the Android box and install it with adb (-r reinstall keeps data, -g grants permissions)."""
    if data[:2] != b"PK":
        raise ValueError("that file is not an APK")
    if pid not in running_ids() or docker("exec", f"endless-{pid}", "cat", "/home/androidusr/device_status").strip() != "READY":
        raise ValueError("start the phone and wait until it has booted")
    tmp = DATA / f"upload-{pid}.apk"
    try:
        tmp.write_bytes(data)
        docker("cp", str(tmp), f"endless-{pid}:/tmp/upload.apk", timeout=300)
        return docker("exec", f"endless-{pid}", "adb", "install", "-r", "-g", "/tmp/upload.apk", timeout=600).strip()
    finally:
        tmp.unlink(missing_ok=True)


def ready(p):
    try:
        path = "/" if p.get("kind") in NOVNC_KINDS else f"/v/{p['id']}/"  # noVNC has no subfolder mode
        return urllib.request.urlopen(f"http://127.0.0.1:{p['ports']['view']}{path}", timeout=2).status == 200
    except OSError:
        return False


def open_folder(pid, folder):
    path = SHARED if folder == "Shared" else PROFILES / pid / "home" / folder
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(path)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


# ---------- per-profile app (PWA) ----------

def initials(name):
    words = re.findall(r"\w+", name) or ["?"]
    return (words[0][0] + (words[1][0] if len(words) > 1 else words[0][1:2])).upper()


def icon_svg(p):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512" viewBox="0 0 512 512">'
            f'<rect width="512" height="512" rx="112" fill="{html.escape(p["color"])}"/>'
            f'<text x="256" y="256" dy=".35em" text-anchor="middle" font-family="Segoe UI,Helvetica,Arial,sans-serif" '
            f'font-weight="700" font-size="220" fill="#fff">{html.escape(initials(p["name"]))}</text></svg>')


def icon_url(p, size):
    return f"/p/{p['id']}/icon-{size}.png?v={p['icon']}" if p.get("icon") else f"/p/{p['id']}/icon.svg"


def valid_png(data):
    return data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) < 3_000_000


def set_icon(pid, pngs):
    """pngs: {"48"|"192"|"512": base64 PNG}, already resized by the dashboard."""
    files = {s: base64.b64decode(pngs.get(s, ""), validate=True) for s in ICON_SIZES}
    if not all(map(valid_png, files.values())):
        raise ValueError("icon must be PNGs at 48, 192 and 512 px")
    for s, data in files.items():
        (PROFILES / pid / f"icon-{s}.png").write_bytes(data)
    p = load(pid)
    p["icon"] = int(time.time())
    save(p)
    return p


def clear_icon(pid):
    for s in ICON_SIZES:
        (PROFILES / pid / f"icon-{s}.png").unlink(missing_ok=True)
    p = load(pid)
    p.pop("icon", None)
    save(p)
    return p


def manifest(p):
    base = f"/p/{p['id']}/"
    icons = ([{"src": icon_url(p, s), "sizes": f"{s}x{s}", "type": "image/png", "purpose": "any"} for s in ("192", "512")]
             if p.get("icon") else [{"src": "icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}])
    return {"id": base, "name": p["name"], "short_name": p["name"][:12], "start_url": base, "scope": base,
            "display": "standalone", "background_color": "#0e0f13", "theme_color": p["color"], "icons": icons}


# ---------- per-box passwords (kept out of profile.json so no API response can leak them) ----------

def box_locked(pid):
    return (PROFILES / pid / "password.json").exists()


def pw_hash(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000).hex()


def set_box_password(pid, pw):
    f = PROFILES / pid / "password.json"
    if not pw:
        return f.unlink(missing_ok=True)
    salt = secrets.token_hex(16)
    f.write_text(json.dumps({"salt": salt, "hash": pw_hash(pw, salt)}), "utf-8")


def check_box_password(pid, pw):
    d = json.loads((PROFILES / pid / "password.json").read_text("utf-8"))
    return hmac.compare_digest(pw_hash(pw, d["salt"]), d["hash"])


def install_secret():
    f = DATA / "secret"
    if not f.exists():
        DATA.mkdir(parents=True, exist_ok=True)
        f.write_text(secrets.token_hex(32), "utf-8")
    return f.read_text("utf-8").encode()


def box_token(pid):
    # tied to the stored hash, so changing or removing the password invalidates every unlock cookie
    return hmac.new(install_secret(), (pid + (PROFILES / pid / "password.json").read_text("utf-8")).encode(),
                    "sha256").hexdigest()


def local_request(client_ip, headers, host_header):
    """True only for someone sitting at this PC: loopback, no proxy/tunnel headers, local Host."""
    proxied = any(headers.get(h) for h in ("X-Forwarded-For", "Forwarded", "X-Real-IP", "Cf-Connecting-IP"))
    host = host_header.rsplit(":", 1)[0]
    return client_ip in ("127.0.0.1", "::1") and not proxied and host in ("localhost", "127.0.0.1", "[::1]")


# ---------- HTTP ----------

def host_ok(host_header):
    # with a password set, any host (e.g. an ngrok URL) is fine: the login is what protects it
    return bool(PASSWORD) or not LOCAL or host_header.rsplit(":", 1)[0] in ("localhost", "127.0.0.1", "[::1]")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body=b"", ctype="application/json", headers=()):
        if not isinstance(body, bytes):
            body = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def guard(self, csrf=True):
        if not host_ok(self.headers.get("Host", "")):  # blocks DNS-rebinding sites from driving docker
            self.send(403, {"error": "bad host"})
            return False
        if PASSWORD:
            want = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
            if not secrets.compare_digest(self.headers.get("Authorization", ""), want):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="EndlessChrome"')
                self.end_headers()
                return False
        # custom header forces a CORS preflight we never answer, so other sites can't POST here
        if csrf and self.command != "GET" and self.headers.get("X-EndlessChrome") != "1":
            self.send(403, {"error": "missing X-EndlessChrome header"})
            return False
        return True

    def is_local(self):
        return local_request(self.client_address[0], self.headers, self.headers.get("Host", ""))

    def box_ok(self, pid):
        if not box_locked(pid) or self.is_local():
            return True
        cookie = http.cookies.SimpleCookie(self.headers.get("Cookie", "")).get(f"ec_box_{pid}")
        return bool(cookie) and hmac.compare_digest(cookie.value, box_token(pid))

    def proxy(self):
        """Relay /v/<id>/... (plain HTTP and the viewer's websocket) to that profile's container."""
        if not self.guard(csrf=False):
            return
        m = re.match(r"/v/(\w+)/", self.path)
        if not m or not (PROFILES / m[1] / "profile.json").exists():
            return self.send(404, {"error": "not found"})
        if not self.box_ok(m[1]):
            return self.send(403, {"error": "this box is locked"})
        p = load(m[1])
        try:
            up = socket.create_connection(("127.0.0.1", p["ports"]["view"]), timeout=10)
        except OSError:
            return self.send(502, {"error": "profile is not running"})
        upgrade = self.headers.get("Upgrade", "").lower() == "websocket"
        # Selkies serves under SUBFOLDER=/v/<id>/; noVNC (android, windows) only serves from /, so strip the prefix
        path = self.path[len(m[0]) - 1:] if p.get("kind") in NOVNC_KINDS else self.path
        # HTTP/1.0 for plain requests: some servers (noVNC's websockify) ignore "Connection: close" on 1.1
        head = [f"{self.command} {path} HTTP/{'1.1' if upgrade else '1.0'}"] + [
            f"{k}: {v}" for k, v in self.headers.items() if k.lower() not in ("connection", "keep-alive", "authorization")]
        # one request per upstream connection, so a reused browser connection can't skip this handler
        head.append("Connection: Upgrade" if upgrade else "Connection: close")
        up.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))
        up.settimeout(None)
        self.close_connection = True

        def client_to_container():
            try:
                while data := self.rfile.read1(65536):
                    up.sendall(data)
            except OSError:
                pass

        threading.Thread(target=client_to_container, daemon=True).start()
        try:
            if not upgrade:
                # force "Connection: close" on the response: a reused browser connection would skip guard()
                buf = b""
                while b"\r\n\r\n" not in buf and (chunk := up.recv(65536)):
                    buf += chunk
                hdr, sep, rest = buf.partition(b"\r\n\r\n")
                lines = [l for l in hdr.split(b"\r\n") if not l.lower().startswith((b"connection:", b"keep-alive:"))]
                if buf:
                    self.connection.sendall(b"\r\n".join(lines + [b"Connection: close"]) + sep + rest)
            while data := up.recv(65536):
                self.connection.sendall(data)
        except OSError:
            pass
        finally:
            up.close()

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        if self.path.startswith("/v/"):
            return self.proxy()
        if not self.guard():
            return
        path = self.path.split("?")[0]
        if path == "/healthz":
            return self.send(200, {"status": "ok"})
        match = re.fullmatch(r"/api/profiles/(\w+)/cdp", path)
        if match:
            pid = match[1]
            if not (PROFILES / pid / "profile.json").exists():
                return self.send(404, {"error": "not found"})
            if not self.box_ok(pid):
                return self.send(403, {"error": "this box is locked"})
            p = load(pid)
            if p.get("kind", "browser") != "browser":
                return self.send(400, {"error": "Chromium profiles only"})
            port = p["ports"]["cdp"]
            running = pid in running_ids()
            return self.send(200, {"endpoint": f"http://127.0.0.1:{port}", "running": running,
                                   "ready": running and cdp_ready(port)})
        if path == "/":
            return self.send(200, (DIR / "static" / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/profiles":
            run = running_ids()
            return self.send(200, {"local": LOCAL, "local_client": self.is_local(),
                                   "profiles": [{**p, "running": p["id"] in run, "locked": box_locked(p["id"])}
                                                for p in all_profiles()]})
        m = re.fullmatch(r"/api/profiles/(\w+)", path)
        if m and (PROFILES / m[1] / "profile.json").exists():
            p = load(m[1])
            return self.send(200, {**p, "local": LOCAL, "running": m[1] in running_ids(), "ready": ready(p)})
        m = re.fullmatch(r"/p/(\w+)/(|manifest\.webmanifest|icon\.svg|icon-(48|192|512)\.png)", path)
        if m and (PROFILES / m[1] / "profile.json").exists():
            p = load(m[1])
            if m[3]:
                f = PROFILES / m[1] / f"icon-{m[3]}.png"
                return self.send(200, f.read_bytes(), "image/png") if f.exists() else self.send(404, {"error": "no icon"})
            if m[2] == "icon.svg":
                return self.send(200, icon_svg(p), "image/svg+xml")
            if m[2]:
                return self.send(200, manifest(p), "application/manifest+json")
            page = (DIR / "static" / ("app.html" if self.box_ok(m[1]) else "unlock.html")).read_text("utf-8")
            for k, v in {"ID": p["id"], "NAME": p["name"], "COLOR": p["color"],
                         "ICON": icon_url(p, "192"), "FAVICON": icon_url(p, "48")}.items():
                page = page.replace("{{%s}}" % k, html.escape(v))
            return self.send(200, page, "text/html; charset=utf-8")
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if self.path.startswith("/v/"):
            return self.proxy()
        if not self.guard():
            return
        try:
            if self.path == "/api/profiles":
                b = self.body()
                name = str(b.get("name", "")).strip()[:60]
                if not name:
                    return self.send(400, {"error": "name required"})
                clone_of = b.get("clone_of")
                if clone_of and not (PROFILES / str(clone_of) / "profile.json").exists():
                    return self.send(404, {"error": "no such profile"})
                kind = b.get("kind", "browser")
                if kind not in KINDS:
                    return self.send(400, {"error": "kind must be browser, os, android or windows"})
                color = b.get("color") if re.fullmatch(r"#[0-9a-fA-F]{6}", str(b.get("color", ""))) else None
                return self.send(201, create(name, color, clone_of, kind))
            m = re.fullmatch(r"/p/(\w+)/unlock", self.path)
            if m and box_locked(m[1]):
                if not check_box_password(m[1], str(self.body().get("password", ""))):
                    time.sleep(1)  # slows down guessing
                    return self.send(403, {"error": "wrong password"})
                secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
                return self.send(200, {"ok": True}, headers=[("Set-Cookie", f"ec_box_{m[1]}={box_token(m[1])}; Path=/; "
                                                               f"HttpOnly; SameSite=Strict; Max-Age=2592000{secure}")])
            m = re.fullmatch(r"/api/profiles/(\w+)/password", self.path)
            if m and (PROFILES / m[1] / "profile.json").exists():
                if not self.is_local():
                    return self.send(403, {"error": "box passwords can only be set on the computer running EndlessChrome"})
                set_box_password(m[1], str(self.body().get("password", "")))
                return self.send(200, {"locked": box_locked(m[1])})
            m = re.fullmatch(r"/api/profiles/(\w+)/apk", self.path)
            if m and (PROFILES / m[1] / "profile.json").exists():
                if load(m[1]).get("kind") != "android" or not self.box_ok(m[1]):
                    return self.send(403, {"error": "apps can only be installed on an unlocked Android box"})
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 < n <= MAX_APK:
                    return self.send(400, {"error": "send the APK as the request body (max 1 GB)"})
                try:
                    return self.send(200, {"output": install_apk(m[1], self.rfile.read(n))})
                except (ValueError, RuntimeError) as e:  # adb's own message, e.g. INSTALL_FAILED_...
                    return self.send(400, {"error": str(e)})
            m = re.fullmatch(r"/api/profiles/(\w+)/icon", self.path)
            if m and (PROFILES / m[1] / "profile.json").exists():
                try:
                    return self.send(200, set_icon(m[1], self.body()))
                except ValueError as e:  # binascii.Error is a ValueError too
                    return self.send(400, {"error": str(e)})
            m = re.fullmatch(r"/api/profiles/(\w+)/(start|stop|folder/(\w+))", self.path)
            if not m or not (PROFILES / m[1] / "profile.json").exists():
                return self.send(404, {"error": "not found"})
            if m[2] == "start":
                if m[1] not in running_ids():
                    start(m[1])
            elif m[2] == "stop":
                stop(m[1])
            elif m[3] in FOLDERS:
                open_folder(m[1], m[3])
            else:
                return self.send(404, {"error": "unknown folder"})
            self.send(200, {"ok": True})
        except PortConflict as e:
            self.send(409, {"error": str(e)})
        except Exception as e:
            self.send(500, {"error": str(e)})

    def do_PATCH(self):
        if self.path.startswith("/v/"):
            return self.proxy()
        if not self.guard():
            return
        m = re.fullmatch(r"/api/profiles/(\w+)", self.path)
        if not m or not (PROFILES / m[1] / "profile.json").exists():
            return self.send(404, {"error": "not found"})
        b, p = self.body(), load(m[1])
        if str(b.get("name", "")).strip():
            p["name"] = str(b["name"]).strip()[:60]
        if re.fullmatch(r"#[0-9a-fA-F]{6}", str(b.get("color", ""))):
            p["color"] = b["color"]
        if isinstance(b.get("tor"), bool) and p.get("kind", "browser") == "browser":  # applies from the next start
            p["tor"] = b["tor"]
        save(p)
        self.send(200, p)

    def do_DELETE(self):
        if self.path.startswith("/v/"):
            return self.proxy()
        if not self.guard():
            return
        m = re.fullmatch(r"/api/profiles/(\w+)(/icon)?", self.path)
        if not m or not (PROFILES / m[1] / "profile.json").exists():
            return self.send(404, {"error": "not found"})
        if m[2]:
            return self.send(200, clear_icon(m[1]))
        try:
            delete(m[1])
            self.send(200, {"ok": True})
        except Exception as e:
            self.send(500, {"error": str(e)})


def selftest():
    global LOCAL, PASSWORD
    assert initials("Work Account") == "WA" and initials("ig") == "IG" and initials("!!") == "?"
    p = {"id": "abc", "name": "<x> & y", "color": '"/><script>'}
    assert "<script>" not in icon_svg(p)  # color/name can't inject markup
    m = manifest(p)
    assert m["scope"] == m["start_url"] == m["id"] == "/p/abc/"
    assert manifest({**p, "icon": 7})["icons"][1]["src"] == "/p/abc/icon-512.png?v=7"
    assert valid_png(b"\x89PNG\r\n\x1a\n...") and not valid_png(b"<svg onload=x>")
    LOCAL, PASSWORD = True, ""  # independent of any .env
    assert host_ok("localhost:8790") and host_ok("127.0.0.1:8790") and not host_ok("evil.com:8790")
    PASSWORD = "x"
    assert host_ok("abc.ngrok-free.dev")  # with a login, tunnel hosts are allowed
    h = {"X-Forwarded-For": "1.2.3.4"}
    assert local_request("127.0.0.1", {}, "localhost:8790")
    assert not local_request("127.0.0.1", h, "localhost:8790")  # arrived through a tunnel
    assert not local_request("127.0.0.1", {}, "abc.ngrok-free.dev")
    assert not local_request("192.168.1.5", {}, "localhost:8790")
    salt = secrets.token_hex(16)
    assert pw_hash("hunter2", salt) == pw_hash("hunter2", salt) != pw_hash("hunter3", salt)
    assert box_volumes("abc", "windows") == [("endless-abc-windows", "/storage")] and len(box_volumes("abc", "android")) == 2
    assert box_volumes("abc", "browser") == [] and set(NOVNC_KINDS) <= set(KINDS)
    a = alloc_ports(3)
    assert len(set(a)) == 3 and all(port_free(x) for x in a)
    print("selftest ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["--healthcheck"]:
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=3)
        auth = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
        conn.request("GET", "/healthz", headers={"Authorization": "Basic " + auth})
        sys.exit(0 if conn.getresponse().status == 200 else 1)
    elif sys.argv[1:] == ["--selftest"]:
        selftest()
    elif sys.argv[1:] == ["--stop-all"]:  # used by windows/endless-off.ps1
        for pid in running_ids():
            print("stopping", load(pid)["name"])
            stop(pid)
    else:
        if not LOCAL and not PASSWORD:
            sys.exit("ENDLESS_BIND exposes the dashboard to other devices: set ENDLESS_PASSWORD too.")
        PROFILES.mkdir(parents=True, exist_ok=True)
        SHARED.mkdir(parents=True, exist_ok=True)
        server = ThreadingHTTPServer((BIND, PORT), Handler)
        print(f"z-chromium on http://{BIND}:{PORT}", flush=True)
        if os.environ.get("Z_RESTORE", "1") == "1":
            threading.Thread(target=restore, daemon=True).start()
        server.serve_forever()
