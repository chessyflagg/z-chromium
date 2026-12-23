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
from collections import deque
from urllib.parse import urlsplit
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
WATCH = int(os.environ.get("Z_WATCH_INTERVAL", "60"))
if os.environ.get("Z_RESTORE", "1") != "1":
    WATCH = 0
if WATCH and WATCH < 15:
    raise ValueError("Z_WATCH_INTERVAL must be 0 or at least 15 seconds")
health = {}
events = deque(maxlen=200)
events_lock = threading.Lock()
gateway_bind = os.environ.get("Z_CDP_BIND", "").strip()
gateway_port = None
gateway_endpoint = ""
gateway_error = ""
grants = None


def event(pid, message):
    with events_lock:
        events.appendleft(dict(time=int(time.time()), id=pid, message=message))
    print(f"[{pid}] {message}", file=sys.stderr, flush=True)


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
    used.add(gateway_port)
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
    if p.get("kind", "browser") == "browser":
        try:
            pinned = (DATA / "image.pin").read_text("ascii").strip()
        except FileNotFoundError:
            return KINDS["browser"]
        if not re.fullmatch("sha256:[0-9a-f]{64}", pinned):
            raise RuntimeError("锁定的镜像 ID 无效，请重新选择版本")
        return pinned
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


def discovery(port):
    """Check HTTP discovery without following redirects or using system proxies."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", "/json/version")
        r = conn.getresponse()
        if r.status != 200:
            return {}
        data = json.loads(r.read(65536))
        return data if isinstance(data, dict) and str(data.get("webSocketDebuggerUrl", "")).startswith(("ws://", "wss://")) else {}
    except (OSError, ValueError, http.client.HTTPException):
        return {}
    finally:
        conn.close()


def cdp_ready(port):
    return bool(discovery(port))


def remote_target(pid):
    """Fail closed on stale metadata, a stopped container or an unrelated port owner."""
    try:
        p = load(pid)
        if p.get("kind", "browser") != "browser":
            return None, {}
        port = p["ports"]["cdp"]
        mapped = docker("inspect", "--type", "container", "--format",
                        '{{index .Config.Labels "endlesschrome"}} {{json (index .NetworkSettings.Ports "9223/tcp")}}',
                        "endless-" + pid, timeout=4)
        owner, _, info = mapped.partition(" ")
        if owner == pid and json.loads(info) == [{"HostIp": "127.0.0.1", "HostPort": str(port)}]:
            return port, discovery(port)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    return None, {}


def grant_store():
    global grants
    with lock:
        if grants is None:
            from cdp_gateway import Grants
            grants = Grants(PROFILES)
        return grants


def launch_gateway():
    global gateway_endpoint, gateway_error, gateway_port
    if not gateway_bind:
        return
    import asyncio
    from cdp_gateway import Gateway, configuration
    from concurrent.futures import Future

    async def listen(started):
        endpoint, tls = configuration(gateway_bind, gateway_port, os.environ.get("Z_CDP_HOST", ""), DATA)
        gateway = Gateway(endpoint, grant_store(), remote_target)
        options = dict(ssl=tls, ssl_handshake_timeout=5, ssl_shutdown_timeout=2) if tls else {}
        async with await asyncio.start_server(gateway.handle, gateway_bind, gateway_port,
                                              limit=16384, **options) as listener:
            started.set_result(endpoint)
            await listener.serve_forever()

    def run(started):
        try:
            asyncio.run(listen(started))
        except Exception as e:
            if not started.done():
                started.set_exception(e)
            else:
                global gateway_endpoint, gateway_error
                gateway_endpoint, gateway_error = "", "网关已停止，请检查管理端日志"
                event("manager", gateway_error)
    try:
        if not PASSWORD or not LOCAL:
            raise ValueError("启用网关需要设置管理密码，面板须绑定回环地址")
        gateway_port = int(os.environ.get("Z_CDP_PORT", "9443"))
        if gateway_port == PORT or any(gateway_port in p["ports"].values() for p in all_profiles()):
            raise ValueError("网关端口与管理端或已有实例冲突")
        started = Future()
        threading.Thread(target=run, args=(started,), daemon=True).start()
        gateway_endpoint = started.result()
        event("manager", "CDP 网关已启动")
    except (OSError, ValueError, RuntimeError) as e:
        gateway_port = None
        gateway_error = "网关启动失败，请检查地址、端口、证书和配置。" + str(e)
        event("manager", gateway_error)


def start(pid):
    with lock:
        if pid not in running_ids():
            _launch(pid)
            event(pid, "已启动")
        if load(pid).get("kind", "browser") == "browser":
            (PROFILES / pid / ".restore").touch()
            health.pop(pid, None)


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
                event(pid, "恢复失败，端口冲突" if isinstance(exc, PortConflict) else "启动恢复失败")
                print(f"Restore attempt failed for {pid}: {exc}", file=sys.stderr, flush=True)
                retry.append(pid)
        pending = retry
    if pending:
        print(f"Restore exhausted for {', '.join(pending)}. Check Docker logs and ports.",
              file=sys.stderr, flush=True)


def configure(p, b):
    """Called under lock. Manual port edits are atomic and never move other profiles."""
    if p.get("kind", "browser") != "browser":
        return
    if "group" in b:
        p["group"] = str(b["group"]).strip()[:40]
    if "cpus" in b:
        n = b["cpus"]
        if type(n) not in (int, float) or not (n == 0 or 0.1 <= n <= 1024):
            raise ValueError("CPU 上限须为 0 或 0.1 至 1024 核")
        p["cpus"] = round(n, 3)
    if "memory" in b:
        n = b["memory"]
        if type(n) != int or not (n == 0 or 256 <= n <= 1048576):
            raise ValueError("内存上限须为 0 或至少 256 MiB 的整数")
        p["memory"] = n
    if "proxy" in b:
        proxy = str(b["proxy"]).strip()
        if proxy and (not re.fullmatch(r"(?:http|https|socks5)://[a-zA-Z0-9._-]{1,253}:[0-9]{1,5}", proxy)
                      or not urlsplit(proxy).port):
            raise ValueError("请填写不含密码的 HTTP、HTTPS 或 SOCKS5 代理地址和端口")
        p["proxy"] = proxy
    if "tor" in b and isinstance(b["tor"], bool):
        p["tor"] = b["tor"]
    if p.get("proxy") and p.get("tor"):
        raise ValueError("请先关闭 Tor 或移除代理")
    if "ports" not in b:
        return
    ports = b["ports"]
    if (not isinstance(ports, dict) or set(ports) != {"view", "cdp"}
            or any(type(v) != int or not 1024 <= v <= 65535 for v in ports.values())
            or ports["view"] == ports["cdp"]):
        raise ValueError("桌面和 CDP 端口须为两个不同的整数，范围 1024 至 65535")
    if ports == p.get("ports"):
        return
    pid = p.get("id")
    if pid and (pid in running_ids() or (PROFILES / pid / ".restore").exists()):
        raise PortConflict("请先手动停止实例，再编辑端口")
    reserved = {v for other in all_profiles() if other["id"] != pid for v in other["ports"].values()}
    for port in ports.values():
        if port in (PORT, gateway_port) or port in reserved or not port_free(port):
            raise PortConflict(f"端口 {port} 已占用或被保留")
    p["ports"] = ports


def watch_once():
    with lock:
        wanted = [p for p in all_profiles() if p.get("kind", "browser") == "browser"
                  and (PROFILES / p["id"] / ".restore").exists()]
    if not wanted:
        return
    running = running_ids()
    for p in wanted:
        pid = p["id"]
        marker = PROFILES / pid / ".restore"
        with lock:
            if not marker.exists():
                continue
            state = health.setdefault(pid, dict(failures=0, attempts=0, status="检查中"))
        # Keep network probes outside the lifecycle lock. A stop/start invalidates state.
        ok = pid in running and cdp_ready(p["ports"]["cdp"])
        with lock:
            if health.get(pid) is not state or not marker.exists():
                continue
            if ok:
                state.update(failures=0, attempts=0, status="CDP 正常")
                continue
            state["failures"] += 1
            if pid in running and state["failures"] < 3:
                state["status"] = f"等待 CDP · {state['failures']}/3"
                continue
            if state["attempts"] >= 3:
                if state["status"] not in ("端口冲突", "恢复失败"):
                    state["status"] = "重试已暂停"
                continue
            recovering = False
            try:
                if pid in running:
                    # An unresponsive page, DNS timeout or broken forwarder isn't a crash.
                    result = docker("exec", f"endless-{pid}", "sh", "-c",
                                    "pgrep -x chromium >/dev/null; echo $?", timeout=10)
                    if result.strip() != "1":
                        if state["status"] != "CDP 无响应":
                            event(pid, "CDP 无响应，保留现有进程")
                        state["status"] = "CDP 无响应"
                        continue
                if pid not in running and pid in running_ids():
                    continue
                state["attempts"] += 1
                recovering = True
                if pid in running:
                    _stop(pid)  # keep .restore until explicit stop
                if not marker.exists():
                    continue
                _launch(pid)
                state.update(failures=0, status="已自动拉起")
                event(pid, "已自动拉起，等待 CDP")
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                if not recovering:
                    if state["status"] != "进程状态未知":
                        event(pid, "无法确认进程状态，保留实例")
                    state["status"] = "进程状态未知"
                    continue
                state["status"] = "端口冲突" if isinstance(exc, PortConflict) else "恢复失败"
                event(pid, state["status"] + f" · {state['attempts']}/3")


def supervise():
    restore()
    while WATCH:
        time.sleep(WATCH)
        try:
            watch_once()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            event("manager", "检查失败，下一轮重试")


stats_lock = threading.Lock()
stats_cache = None


def resources():
    global stats_cache
    with stats_lock:
        if stats_cache and time.monotonic() - stats_cache[0] < 10:
            return stats_cache[1]
        ids = running_ids()
        rows = {}
        if ids:  # never query all containers on a shared host
            raw = docker("stats", "--no-stream", "--format", "{{json .}}",
                         *(f"endless-{pid}" for pid in sorted(ids)), timeout=20)
            for line in raw.splitlines():
                item = json.loads(line)
                pid = item["Name"].removeprefix("endless-")
                if pid in ids:
                    rows[pid] = dict(cpu=item["CPUPerc"], memory=item["MemUsage"])
        usage = shutil.disk_usage(DATA)
        data = dict(samples=rows, time=int(time.time()), free=usage.free, total=usage.total)
        stats_cache = time.monotonic(), data
        return data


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
        if p.get("cpus"):
            args += ["--cpus", str(p["cpus"])]
        if p.get("memory"):
            args += ["--memory", f"{p['memory']}m"]
        proxy = p.get("proxy", "")
        args += ["-p", f"127.0.0.1:{pr['cdp']}:9223",
                 "-v", f"{HOST_ROOT / 'cdp-forward'}:/custom-services.d/cdp-forward:ro",
                 "-e", "CHROME_CLI=--remote-debugging-port=9222 --hide-crash-restore-bubble --restore-last-session"  # tabs come back on every start
                 + (TOR_FLAGS if p.get("tor") else f" --proxy-server={proxy}" if proxy else "")]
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
        # --stop-all may be running in a separate process from the supervisor.
        (PROFILES / pid / ".restore").unlink(missing_ok=True)
        health.pop(pid, None)
        _stop(pid)
        event(pid, "已停止")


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


def create(name, color=None, clone_of=None, kind="browser", settings=None):
    with lock:
        pid = uuid.uuid4().hex[:8]
        options = {}
        if kind == "browser" and not clone_of:
            configure(options, settings or {})
        ports = options.pop("ports", None)
        view, cdp = (ports["view"], ports["cdp"]) if ports else alloc_ports(2)
        root = PROFILES / pid
        (root / "home").mkdir(parents=True)
        SHARED.mkdir(parents=True, exist_ok=True)
        p = {"id": pid, "name": name, "color": color or random.choice(PALETTE), "created": time.time(),
             "ports": {"view": view, "cdp": cdp}, "kind": kind, **options}
        if clone_of:
            src = load(clone_of)
            p["kind"] = src.get("kind", "browser")
            for key in ("cpus", "memory", "proxy", "group"):
                if key in src:
                    p[key] = src[key]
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
        event(pid, "已删除")


def _delete(pid):
    stop(pid)
    if grants is not None:
        grants.revoke(pid)
    in_image(image_of(load(pid)), "rm -rf /p/home", (PROFILES / pid, "/p"))
    if vols := box_volumes(pid, load(pid).get("kind")):
        docker("volume", "rm", "-f", *[v for v, _ in vols])
    shutil.rmtree(PROFILES / pid)


image_lock = threading.RLock()
image_timer = None
image_check = {"utc": ""}


def valid_check_time(value):
    if not isinstance(value, str) or (value and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value)):
        raise ValueError("请用 HH:MM 指定 UTC 时间，留空关闭")
    return value


def next_check_delay(utc, now):
    hour, minute = map(int, utc.split(":"))
    return ((hour * 60 + minute) * 60 - now) % 86400 or 86400


def arm_image_timer():
    """Called under image_lock. No polling or sleeping worker when disabled."""
    global image_timer
    if image_timer:
        image_timer.cancel()
        image_timer = None
    utc = image_check["utc"]
    if utc:
        image_timer = threading.Timer(next_check_delay(utc, time.time()), scheduled_image_check)
        image_timer.daemon = True
        image_timer.start()


def scheduled_image_check():
    with image_lock:
        # A timer can reach this lock after an administrator has replaced it.
        if threading.current_thread() is not image_timer:
            return
        try:
            image_action("check")
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            event("manager", "定时检查镜像失败，下一次按计划检查")
        finally:
            arm_image_timer()


def save_image_check(state):
    global image_check
    path = DATA / "image-check.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), "utf8")
    tmp.replace(path)
    image_check = state


def load_image_check():
    global image_check
    path = DATA / "image-check.json"
    with image_lock:
        try:
            state = json.loads(path.read_text("utf8"))
            if not isinstance(state, dict):
                raise ValueError()
            utc = valid_check_time(state.get("utc"))
            image_check = state if state.get("ref") == KINDS["browser"] else {"utc": utc}
        except FileNotFoundError:
            image_check = {"utc": ""}
        except (ValueError, OSError):
            image_check = {"utc": ""}
            event("manager", "无法读取镜像检查设置，定时检查已关闭")
        arm_image_timer()


def set_image_schedule(utc):
    with image_lock:
        save_image_check({**image_check, "utc": valid_check_time(utc)})
        arm_image_timer()
        event("manager", f"每天 {utc} UTC 检查镜像" if utc else "定时检查镜像已关闭")
        return image_check.copy()


def image_id(ref):
    try:
        return docker("image", "inspect", "--format", "{{.Id}}", ref, timeout=15).strip()
    except RuntimeError as e:
        if "no such" in str(e).lower():
            return ""
        raise


def registry_has_update(ref, current):
    manifest = json.loads(docker("manifest", "inspect", "--verbose", ref, timeout=45))
    entries = manifest if isinstance(manifest, list) else [manifest]
    ids = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        item = entry.get("SchemaV2Manifest") or entry.get("OCIManifest") or entry
        config = item.get("config") if isinstance(item, dict) else None
        if isinstance(config, dict) and isinstance(config.get("digest"), str) and config["digest"]:
            ids.add(config["digest"])
    if not ids:
        raise ValueError("仓库未提供可比较的镜像摘要")
    return current not in ids


def image_action(action):
    """Only the configured repository and its own local revisions are selectable."""
    with image_lock:
        ref = KINDS["browser"]
        prefix = "z-chromium-" + hashlib.sha256(str(DATA).encode()).hexdigest()[:12]
        pin = DATA / "image.pin"
        result = {}
        if action == "check":
            state = dict(utc=image_check["utc"], ref=ref, checked=int(time.time()))
            try:
                current = image_id(ref)
                result["available"] = registry_has_update(ref, current)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                save_image_check({**state, "failed": True})
                raise
            save_image_check({**state, **result})
            event("manager", "发现可用镜像" if result["available"] else "本地镜像与仓库一致")
        else:
            current = image_id(ref)
        previous = image_id(prefix + ":previous")
        if action == "pull":
            docker("pull", "--quiet", ref)
            latest = image_id(ref)
            if current and latest != current:
                docker("tag", current, prefix + ":previous")
                previous = current
            current = latest
            save_image_check({"utc": image_check["utc"]})
        elif action in ("pin", "previous"):
            chosen = previous if action == "previous" else current
            if not chosen:
                raise ValueError("没有可用的本地镜像")
            docker("tag", chosen, prefix + ":locked")
            tmp = pin.with_suffix(".tmp")
            tmp.write_text(chosen, "ascii")
            tmp.replace(pin)
        elif action == "unlock":
            pin.unlink(missing_ok=True)
        if action not in ("status", "check"):
            event("manager", {"pull": "已拉取镜像", "pin": "已锁定本地版本",
                              "previous": "已选择上一版本", "unlock": "已解除版本锁定"}[action])
        return dict(ref=ref, current=current, previous=previous, schedule=image_check.copy(),
                    pinned=pin.read_text("ascii") if pin.exists() else "", **result)


def backups():
    root = DATA / "backups"
    return sorted([dict(id=d.name, name=json.loads((d / "profile.json").read_text("utf8"))["name"],
                        time=int((d / "profile.json").stat().st_mtime))
                   for d in root.glob("*") if re.fullmatch("[0-9a-f]{16}", d.name)
                   and (d / "profile.json").is_file()], key=lambda b: -b["time"])


def copy_snapshot(src, dst, profile):
    dst.mkdir(mode=0o700, parents=True)
    try:
        (dst / "home").mkdir()
        in_image(image_of(profile), "cp -a /src/. /dst/ && rm -f /dst/.config/chromium/Singleton*",
                 (src / "home", "/src:ro"), (dst / "home", "/dst"))
        for name in ["password.json", *(f"icon-{s}.png" for s in ICON_SIZES)]:
            if (src / name).is_file():
                shutil.copy(src / name, dst / name)
        # Publish metadata last. Readers never see a half-copied profile.
        tmp = dst / "profile.tmp"
        tmp.write_text(json.dumps(profile, indent=2), "utf8")
        tmp.replace(dst / "profile.json")
    except Exception:
        remove_snapshot(dst)
        raise


def remove_snapshot(root):
    in_image(image_of({}), "rm -rf /p/home", (root, "/p"))
    shutil.rmtree(root)


def backup_profile(pid):
    with lock:
        p = load(pid)
        if p.get("kind", "browser") != "browser":
            raise ValueError("仅支持 Chromium")
        if pid in running_ids() or (PROFILES / pid / ".restore").exists():
            raise PortConflict("请先停止实例再备份")
        key = secrets.token_hex(8)
        copy_snapshot(PROFILES / pid, DATA / "backups" / key, p)
        event(pid, "已创建本机备份")
        return dict(id=key)


def backup_action(key, action):
    with lock:
        root = DATA / "backups" / key
        if not (root / "profile.json").is_file():
            raise ValueError("备份不存在")
        if action == "delete":
            remove_snapshot(root)
            event("manager", "已删除备份")
            return {"ok": True}
        p = json.loads((root / "profile.json").read_text("utf8"))
        p.update(id=uuid.uuid4().hex[:8], created=time.time(), name=p["name"][:54] + " · 恢复",
                 ports=dict(zip(("view", "cdp"), alloc_ports(2))))
        copy_snapshot(root, PROFILES / p["id"], p)
        event(p["id"], "已从备份创建新实例")
        return p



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

    def remote_access(self, pid, action=None):
        if not self.is_local():
            return self.send(403, {"error": "仅限本机管理"})
        if not (PROFILES / pid / "profile.json").is_file() or load(pid).get("kind", "browser") != "browser":
            return self.send(404, {"error": "找不到 Chromium 实例"})
        if action == "issue":
            if not gateway_endpoint:
                return self.send(409, {"error": "网关未启用"})
            if not 0 < int(self.headers.get("Content-Length", "0")) <= 2048:
                raise ValueError("请填写服务名称和来源地址")
            b = self.body()
            if not isinstance(b, dict):
                raise ValueError("请填写服务名称和来源地址")
            with lock:
                if not (PROFILES / pid / "profile.json").is_file():
                    raise ValueError("找不到 Chromium 实例")
                result = grant_store().issue(pid, b.get("name"), b.get("source"))
            event(pid, "已创建远程 CDP 授权 " + result["id"])
            return self.send(201, dict(result, endpoint=gateway_endpoint, grants=grants.list(pid),
                                       url="ws" + gateway_endpoint[4:] + "/connect/" + result["token"]))
        # Revocation has its own lock and must not wait for a slow Docker lifecycle operation.
        store = grants
        if store is None and (action or (PROFILES / pid / "cdp-grants.json").exists()):
            store = grant_store()
        if action:
            store.revoke(pid, action)
            event(pid, "已撤销远程 CDP 授权 " + action)
        return self.send(200, dict(endpoint=gateway_endpoint, error=gateway_error,
                                   grants=store.list(pid) if store else []))

    def do_GET(self):
        if self.path.startswith("/v/"):
            return self.proxy()
        if not self.guard():
            return
        path = self.path.split("?")[0]
        if path == "/healthz":
            return self.send(200, {"status": "ok"})
        remote = re.fullmatch(r"/api/profiles/([a-f0-9]{8})/remote", path)
        if remote:
            try:
                return self.remote_access(remote[1])
            except (OSError, ValueError):
                return self.send(503, {"error": "读取授权文件失败"})
        if path == "/api/events":
            with events_lock:
                rows = list(events)
            return self.send(200, rows)
        if path in ("/api/resources", "/api/images", "/api/backups"):
            if path == "/api/backups" and not self.is_local():
                return self.send(403, {"error": "仅限本机管理"})
            try:
                if path == "/api/images":
                    return self.send(200, image_action("status"))
                return self.send(200, resources() if path == "/api/resources" else backups())
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
                return self.send(503, {"error": str(e)})
        match = re.fullmatch(r"/api/profiles/([a-f0-9]{8})/version", path)
        if match and (PROFILES / match[1] / "profile.json").exists():
            if not self.box_ok(match[1]):
                return self.send(403, {"error": "请先解锁"})
            p = load(match[1])
            if p.get("kind", "browser") != "browser" or match[1] not in running_ids():
                return self.send(409, {"error": "请先启动 Chromium"})
            return self.send(200, {"version": discovery(p["ports"]["cdp"]).get("Browser", "CDP 尚未就绪")})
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
            local = self.is_local()
            status = "on" if gateway_endpoint else "error" if gateway_error else "off"
            return self.send(200, {"local": LOCAL, "local_client": local, "watch": WATCH,
                                   "gateway": status if local else None,
                                   "remote": grants.counts() if local and gateway_endpoint and grants else {},
                                   "image_update": image_check.get("available", False),
                                   "profiles": [{**p, "running": p["id"] in run, "locked": box_locked(p["id"]),
                                                 "health": health.get(p["id"], {}).copy()}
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
            remote = re.fullmatch(r"/api/profiles/([a-f0-9]{8})/remote/(issue|[a-f0-9]{16}/revoke)", self.path)
            if remote:
                return self.remote_access(remote[1], remote[2].split("/")[0])
            op = re.fullmatch(r"/api/images/(check|pull|pin|previous|unlock|schedule)", self.path)
            backup = re.fullmatch(r"/api/backups/([a-f0-9]{16})/(restore|delete)", self.path)
            snapshot = re.fullmatch(r"/api/profiles/([a-f0-9]{8})/backup", self.path)
            if op or backup or snapshot:
                if not self.is_local():
                    return self.send(403, {"error": "仅限本机管理"})
                if op:
                    if op[1] == "schedule":
                        b = self.body()
                        return self.send(200, set_image_schedule(b.get("utc") if isinstance(b, dict) else None))
                    return self.send(200, image_action(op[1]))
                if backup:
                    return self.send(200, backup_action(backup[1], backup[2]))
                return self.send(201, backup_profile(snapshot[1]))
            if self.path == "/api/profiles":
                b = self.body()
                name = str(b.get("name", "")).strip()[:60]
                if not name:
                    return self.send(400, {"error": "name required"})
                clone_of = b.get("clone_of")
                if clone_of and (not re.fullmatch("[a-f0-9]{8}", str(clone_of)) or
                                 not (PROFILES / str(clone_of) / "profile.json").exists()):
                    return self.send(404, {"error": "no such profile"})
                kind = b.get("kind", "browser")
                if kind not in KINDS:
                    return self.send(400, {"error": "kind must be browser, os, android or windows"})
                color = b.get("color") if re.fullmatch(r"#[0-9a-fA-F]{6}", str(b.get("color", ""))) else None
                return self.send(201, create(name, color, clone_of, kind, b))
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
        except ValueError as e:
            self.send(400, {"error": str(e)})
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
        try:
            b = self.body()
            with lock:
                p = load(m[1])
                if str(b.get("name", "")).strip():
                    p["name"] = str(b["name"]).strip()[:60]
                if re.fullmatch(r"#[0-9a-fA-F]{6}", str(b.get("color", ""))):
                    p["color"] = b["color"]
                configure(p, b)
                save(p)
                event(m[1], "已修改配置")
        except PortConflict as e:
            return self.send(409, {"error": str(e)})
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            return self.send(500, {"error": str(e)})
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
        marked = {p["id"] for p in all_profiles() if (PROFILES / p["id"] / ".restore").exists()}
        for pid in marked | running_ids():
            print("stopping", load(pid)["name"])
            stop(pid)
    else:
        if not LOCAL and not PASSWORD:
            sys.exit("ENDLESS_BIND exposes the dashboard to other devices: set ENDLESS_PASSWORD too.")
        PROFILES.mkdir(parents=True, exist_ok=True)
        SHARED.mkdir(parents=True, exist_ok=True)
        server = ThreadingHTTPServer((BIND, PORT), Handler)
        launch_gateway()
        load_image_check()
        print(f"z-chromium on http://{BIND}:{PORT}", flush=True)
        if os.environ.get("Z_RESTORE", "1") == "1":
            threading.Thread(target=supervise, daemon=True).start()
        server.serve_forever()
