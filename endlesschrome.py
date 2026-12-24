"""z-chromium: run and manage many isolated Chromium profiles from one web dashboard.

python endlesschrome.py              dashboard on http://localhost:8790
python endlesschrome.py --selftest
python endlesschrome.py --stop-all   close every running profile cleanly

Env: ENDLESS_PORT (8790), ENDLESS_DATA (./data), ENDLESS_TZ (e.g. Europe/Berlin),
     ENDLESS_USER (endless) + ENDLESS_PASSWORD turn on a login; ENDLESS_BIND + ENDLESS_PASSWORD to reach it from other devices (password required then).
"""
import base64, hashlib, hmac, html, http.cookies, json, os, re, secrets, shutil, socket, subprocess, sys, threading, time, uuid
from cdp_gateway import Controls
from assistance import Assistance
from service_ops import Audit, Notifications, private_json
import retention
import sqlite3
import ssl
from urllib.parse import parse_qs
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
PROFILES = DATA / "profiles"
KINDS = {"browser": os.environ.get("ENDLESS_IMAGE", "lscr.io/linuxserver/chromium:latest")}
MAX_RUNNING = int(os.environ.get("Z_MAX_RUNNING", "2"))
IDLE_SLEEP = int(os.environ.get("Z_IDLE_SLEEP", "600"))
IDLE_CLOSE = int(os.environ.get("Z_IDLE_CLOSE", "2400"))
if MAX_RUNNING < 1 or min(IDLE_SLEEP, IDLE_CLOSE) < 0 or (IDLE_CLOSE and IDLE_SLEEP >= IDLE_CLOSE):
    raise ValueError("Invalid browser capacity or idle timeouts")
activity = {}
controls = Controls()
PORT = int(os.environ.get("ENDLESS_PORT", 8790))
BIND = os.environ.get("ENDLESS_BIND", "127.0.0.1")
LOCAL = BIND in ("127.0.0.1", "localhost")
USER = os.environ.get("ENDLESS_USER", "endless")
PASSWORD = os.environ.get("ENDLESS_PASSWORD", "")
FIRST_PORT = int(os.environ.get("Z_FIRST_PORT", "23100"))
if not 1024 <= FIRST_PORT <= 65534:
    raise ValueError("Z_FIRST_PORT must be 1024..65534")
FOLDERS = ("Downloads", "Documents")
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
PUBLIC = os.environ.get("Z_PUBLIC_ORIGIN", "")
EDGE = os.environ.get("Z_EDGE_TOKEN", "")
gateway_port = None
gateway_endpoint = ""
gateway_error = ""
grants = None
audit = notifications = assist = None
cleanup_policy = retention.DEFAULTS.copy()
confirmations = retention.Confirmations()


def event(pid, message, actor="manager"):
    if audit:
        try:
            audit.record(pid, message, actor)
        except (OSError, sqlite3.Error):
            print("Audit storage unavailable", file=sys.stderr, flush=True)
    with events_lock:
        events.appendleft(dict(time=int(time.time()), id=pid, message=message, actor=actor))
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
    return {pid for pid in out.split() if re.fullmatch(r"[a-f0-9]{8}", pid) and browser_profile(pid)}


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
    raise ValueError("仅支持 Chromium")


def in_image(image, script, *mounts):
    """Run a shell line in the profile's image, so Linux owners/symlinks inside profiles are handled on any host."""
    vols = [a for host, ctr in mounts for a in ("-v", f"{host}:{ctr}")]
    docker("run", "--rm", "--network", "none", *vols, "--entrypoint", "sh", image, "-c", script)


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
        if PUBLIC:
            if gateway_bind != "127.0.0.1" or len(EDGE) < 32 or not PUBLIC.startswith("https://"):
                raise ValueError("请核对公共入口与网关回环地址")
            endpoint, tls = PUBLIC, None
        gateway = Gateway(endpoint, grant_store(), wake_target, controls, event, EDGE if PUBLIC else "")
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


def browser_profile(pid):
    return (PROFILES / pid / "profile.json").is_file() and load(pid).get("kind", "browser") == "browser"


def idle_policy():
    return {"sleep": IDLE_SLEEP, "close": IDLE_CLOSE, "capacity": MAX_RUNNING}


def set_idle_policy(policy, persist=True):
    global IDLE_SLEEP, IDLE_CLOSE, MAX_RUNNING
    if not isinstance(policy, dict) or set(policy) != {"sleep", "close", "capacity"}:
        raise ValueError("需要休眠、关闭时间和并发上限")
    sleep, close, capacity = policy["sleep"], policy["close"], policy["capacity"]
    if (not all(type(v) is int for v in policy.values()) or min(sleep, close) < 0 or capacity < 1
            or (close and sleep >= close)):
        raise ValueError("并发上限须为正整数，时间须为非负整数，关闭时间启用时须晚于休眠时间")
    with lock:
        if persist:
            tmp = DATA / "idle-policy.tmp"
            tmp.write_text(json.dumps(policy), "utf-8")
            tmp.replace(DATA / "idle-policy.json")
            event("manager", "已修改空闲策略和并发上限")
        IDLE_SLEEP, IDLE_CLOSE, MAX_RUNNING = sleep, close, capacity
    return idle_policy()


def set_cleanup_policy(values):
    global cleanup_policy
    with lock:
        values = retention.policy(values)
        private_json(DATA / "cleanup-policy.json", values)
        cleanup_policy = values
        event("manager", "更新清理策略")
        return values


def site_origin(value):
    # Only an origin may go to a notification. Page paths can include reset or session tokens.
    try:
        url = urlsplit(value) if isinstance(value, str) else None
        if url and url.scheme in ("http", "https") and url.hostname and re.fullmatch(
                r"[a-z0-9.-]{1,253}", url.hostname):
            return f"{url.scheme}://{url.hostname}" + (f":{url.port}" if url.port else "")
    except ValueError:
        pass
    return "页面地址不可用"


def last_used(p):
    stamp = PROFILES / p["id"] / ".last-use"
    return max(p["created"], stamp.stat().st_mtime if stamp.exists() else 0)


def certificate_warning(path):
    # CPython ships an OpenSSL decoder for PEM files. Monitoring never controls TLS validation.
    try:
        expiry = ssl.cert_time_to_seconds(ssl._ssl._test_decode_cert(str(path))["notAfter"])
    except (AttributeError, KeyError, ValueError, OSError):
        return "无法读取证书到期时间"
    remaining = expiry - time.time()
    if remaining <= 0:
        return "TLS 证书已到期"
    if remaining < 14 * 86400:
        return "TLS 证书将在 14 天内到期，请更换并重启入口"
    return ""


def alerts():
    items = []
    try:
        if shutil.disk_usage(DATA).free < 1024**3:
            items.append("数据盘可用空间不足 1 GiB")
    except OSError:
        items.append("数据盘不可用")
    with events_lock:
        failures = sum(row["time"] >= time.time() - 60 and row["message"] in ("CDP 认证失败", "Agent 认证失败")
                       for row in events)
    if failures >= 10:
        items.append("最近一分钟机器认证失败至少 10 次")
    if gateway_error:
        items.append("网关异常，请检查地址与证书")
    if gateway_endpoint.startswith("https://"):
        warning = certificate_warning(DATA / ("public-tls/fullchain.pem" if PUBLIC else "tls/cdp.crt"))
        if warning:
            items.append(warning)
    for pid, state in list(health.items()):
        if state.get("status") in ("CDP 无响应", "恢复失败", "重试已暂停", "端口冲突", "进程状态未知", "已自动拉起"):
            if not sleeping(pid) and (PROFILES / pid / ".restore").exists():
                items.append(pid + " · " + state["status"])
    return items


def usage_status(p, running):
    pid = p["id"]
    stamp = last_used(p)
    busy = controls.busy(pid)
    if running:
        since = max(activity.get(pid, 0), controls.last_release(pid))
        if busy or since:
            stamp = max(stamp, time.time() - (0 if busy else time.monotonic() - since))
    days = cleanup_policy["extra"]
    due = None
    if (cleanup_policy["automatic"] and days and p.get("managed") and not p.get("main")
            and not busy and not running and not (PROFILES / pid / ".restore").exists()):
        due = int(stamp + days * 86400)
    return dict(last_used=int(stamp), delete_after=due)


def maintenance(pid, actor, action, token=None, valid=lambda: True, automatic=False):
    with lock:
        if not valid():
            raise ValueError("授权已失效")
        if not browser_profile(pid) or not controls.enter(pid, object()):
            raise PortConflict("实例使用中")
        try:
            p = load(pid)
            home = PROFILES / pid / "home"
            cfg = cleanup_policy
            if automatic and (not cfg["automatic"] or not p.get("managed")):
                return
            stamp = last_used(p)
            if action != "revoke" and (pid in running_ids() or (home.parent / ".restore").exists()):
                raise PortConflict("请先手动停止实例")
            if action == "delete":
                if p.get("main") or not p.get("managed"):
                    raise ValueError("仅限受管的额外实例")
                if automatic and (not cfg["extra"] or time.time()-stamp < cfg["extra"]*86400):
                    return
                scope = {"remove": "profile, files and all grants", "used": stamp,
                         "grants": [g["id"] for g in grants.list(pid)] if grants else []}
            elif action == "cleanup":
                scope = retention.scan(docker, image_of(p), home, cfg)
                scope.update(policy=cfg, used=stamp)
            elif action == "revoke":
                scope = {"revoke": actor}
            else:
                raise ValueError("无效操作")
            if not automatic:
                if action in ("delete", "cleanup"):
                    scope["generation"] = controls.generation(pid)
                preview = confirmations.check(actor, pid, action, scope, token)
                if preview:
                    return preview
            if not valid():
                raise ValueError("授权已失效")
            if action == "cleanup":
                if scope["count"]:
                    retention.scan(docker, image_of(p), home, cfg, scope["fingerprint"])
            elif action == "revoke":
                grants.revoke(pid, actor)
            else:
                _delete(pid)
            event(pid, "维护完成 " + action, actor)
        finally:
            controls.leave(pid, used=False)
    if assist and action in ("delete", "revoke"):
        assist.cancel(pid, owner=actor if action == "revoke" else None)
    return {"ok": True}


def cleanup_once():
    if not cleanup_policy["automatic"]:
        return
    for p in all_profiles():
        pid = p["id"]
        with lock:
            cfg = cleanup_policy
            if (not cfg["automatic"] or not p.get("managed") or p.get("kind") != "browser"
                    or not browser_profile(pid) or controls.busy(pid) or (PROFILES / pid / ".restore").exists()):
                continue
            delete_due = not p.get("main") and cfg["extra"] and time.time()-last_used(p) >= cfg["extra"]*86400
        try:
            maintenance(pid, "scheduler", "delete" if delete_due else "cleanup", automatic=True)
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
            event(pid, "自动清理已跳过或失败")


def cleanup_monitor():
    while True:
        time.sleep(3600)
        try:
            cleanup_once()
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
            event("manager", "自动清理失败")


def initialize():
    global cleanup_policy
    path = DATA / "cleanup-policy.json"
    if path.is_file():
        cleanup_policy = retention.policy(json.loads(path.read_text("utf-8")))
    # Never silently promote a pre-existing profile, even if it's the only one.
    with lock:
        policy = DATA / "idle-policy.json"
        if policy.is_file():
            set_idle_policy(json.loads(policy.read_text("utf-8")), persist=False)
        if not any(d.name != ".gateway-disabled" for d in PROFILES.iterdir()):
            p = create("主浏览器", main=True)
            (PROFILES / p["id"] / ".restore").touch()
            return p


def designate(pid):
    with lock:
        if not browser_profile(pid) or any(p.get("main") for p in all_profiles()):
            raise PortConflict("主实例已经存在或目标不可用")
        p = load(pid)
        p["main"] = True
        save(p)
        event(pid, "已指定主实例")


def switch_mode(pid, mode):
    with lock:
        if not controls.enter(pid, object()):
            raise PortConflict("请先释放当前连接")
        try:
            p = load(pid)
            if p.get("mode", "headed") != mode:
                stop(pid)
                p["mode"] = mode
                save(p)
            start(pid)
        finally:
            controls.leave(pid)


def sleeping(pid):
    return (PROFILES / pid / ".sleep").exists()


def resume(pid, running):
    marker = PROFILES / pid / ".sleep"
    if marker.exists():
        if running and docker("inspect", "-f", "{{.State.Paused}}", "endless-" + pid, timeout=10).strip() == "true":
            docker("unpause", "endless-" + pid, timeout=15)
        marker.unlink(missing_ok=True)


def start(pid):
    with lock:
        if not browser_profile(pid):
            raise ValueError("仅支持 Chromium")
        run = running_ids()
        resume(pid, pid in run)
        if pid not in run:
            if len(run) >= MAX_RUNNING:
                raise PortConflict("已达到并发浏览器上限")
            _launch(pid)
            event(pid, "已启动")
        (PROFILES / pid / ".idle").unlink(missing_ok=True)
        (PROFILES / pid / ".restore").touch()
        (PROFILES / pid / ".last-use").touch()
        health.pop(pid, None)
        activity[pid] = time.monotonic()


def suspend(pid, close=False):
    with lock:
        if not browser_profile(pid):
            raise PortConflict("实例不可用")
        if not controls.enter(pid, object()):
            raise PortConflict("仍有控制连接")
        try:
            root = PROFILES / pid
            if not close and pid not in running_ids():
                raise PortConflict("实例未运行")
            if close:
                _stop(pid)
                (root / ".last-use").touch()
                (root / ".idle").touch()
                (root / ".restore").unlink(missing_ok=True)
                health.pop(pid, None)
                activity.pop(pid, None)
                event(pid, "空闲关闭，可自动唤醒")
            elif not sleeping(pid):
                # Remember intent before pausing so restart never health-probes a frozen browser.
                (root / ".sleep").touch()
                try:
                    docker("pause", "endless-" + pid, timeout=15)
                except Exception:
                    resume(pid, True)
                    raise
                health.pop(pid, None)
                event(pid, "已休眠")
        finally:
            controls.leave(pid, used=False)


def idle_once():
    now = time.monotonic()
    for p in all_profiles():
        pid = p["id"]
        root = PROFILES / pid
        if p.get("kind", "browser") != "browser" or not (p.get("managed") or p.get("main")):
            continue
        with lock:
            if not (root / ".restore").exists() or controls.busy(pid):
                continue
            elapsed = now - max(activity.setdefault(pid, now), controls.last_release(pid))
            close = IDLE_CLOSE and elapsed >= IDLE_CLOSE
            if close or (IDLE_SLEEP and elapsed >= IDLE_SLEEP and not sleeping(pid)):
                try:
                    suspend(pid, close)
                except (RuntimeError, OSError, subprocess.SubprocessError):
                    event(pid, "空闲回收失败，稍后重试")


def prepare_view(pid):
    # Caller owns the maintenance slot or the exclusive human reservation.
    with lock:
        marker = PROFILES / pid / ".headed"
        if marker.exists() or load(pid).get("mode") != "headless":
            return
        _stop(pid)
        marker.touch()
        event(pid, "协作临时切换有头，保留原端口")


def restore_views():
    for marker in PROFILES.glob("*/.headed"):
        pid = marker.parent.name
        with lock:
            if not browser_profile(pid) or not controls.enter(pid, object()):
                continue
            try:
                if sleeping(pid):
                    continue
                if load(pid).get("mode") == "headless" and pid in running_ids():
                    _stop(pid)
                    marker.unlink(missing_ok=True)
                    if (marker.parent / ".restore").exists():
                        start(pid)
                    event(pid, "协作结束，恢复无头")
                else:
                    marker.unlink(missing_ok=True)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                event(pid, "协作模式恢复失败")
            finally:
                controls.leave(pid, used=False)


def idle_monitor():
    while True:
        time.sleep(10)
        try:
            if assist:
                assist.expire()
                restore_views()
            if IDLE_CLOSE or IDLE_SLEEP:
                idle_once()
        except (ValueError, OSError):
            event("manager", "无法检查空闲状态")


def wake_target(pid, valid):
    with lock:
        if not valid() or not browser_profile(pid):
            return None, {}
        root = PROFILES / pid
        if not (root / ".idle").exists() and not sleeping(pid):
            if not (root / ".restore").exists():
                return None, {}
            return remote_target(pid)
        try:
            start(pid)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            event(pid, "唤醒失败")
            return None, {}
    for _ in range(80):
        if not valid() or not (root / ".restore").exists():
            return None, {}
        port, data = remote_target(pid)
        if port and data.get("webSocketDebuggerUrl"):
            return port, data
        time.sleep(.5)
    event(pid, "唤醒后等待 CDP 超时")
    return None, {}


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
                    if not sleeping(pid) and (PROFILES / pid / ".restore").exists():
                        start(pid)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                event(pid, "恢复失败，端口冲突" if isinstance(exc, PortConflict) else "启动恢复失败")
                print(f"Restore attempt failed for {pid}: {exc}", file=sys.stderr, flush=True)
                retry.append(pid)
        pending = retry
    if pending:
        print(f"Restore exhausted for {', '.join(pending)}. Check Docker logs and ports.",
              file=sys.stderr, flush=True)


def proxy_secret(pid, form):
    with lock:
        if not browser_profile(pid) or controls.busy(pid) or pid in running_ids():
            raise PortConflict("请先停止目标实例")
        path = PROFILES / pid / "proxy-private.json"
        if form == {"clear": True}:
            path.unlink(missing_ok=True)
        else:
            proxy = load(pid).get("proxy", "")
            user, password = form.get("user"), form.get("password")
            if not proxy or form.get("proxy") != proxy:
                raise ValueError("请先保存代理地址并刷新")
            if (not all(isinstance(v, str) and v.isprintable() and 0 < len(v.encode()) <= 255
                        for v in (user, password)) or ":" in user):
                raise ValueError("请填写有效代理账号及密码")
            private_json(path, dict(proxy=proxy, user=user, password=password))
        event(pid, "代理认证已更新")
        return {"configured": path.exists()}


def configure(p, b):
    """Called under lock. Manual port edits are atomic and never move other profiles."""
    if p.get("kind", "browser") != "browser":
        raise ValueError("仅支持 Chromium")
    if "mode" in b:
        if b["mode"] not in ("headed", "headless"):
            raise ValueError("无效的浏览器模式")
        if p.get("id") and b["mode"] != p.get("mode", "headed") and p["id"] in running_ids():
            raise PortConflict("请先停止实例再切换模式")
        p["mode"] = b["mode"]
    if "user_agent" in b:
        ua = b["user_agent"]
        if not isinstance(ua, str) or not re.fullmatch(r"[ -~]{0,512}", ua):
            raise ValueError("User-Agent 须为不超过 512 个可打印 ASCII 字符")
        p["user_agent"] = ua.strip()
    for field, size in (("notes", 240), ("tags", 100)):
        if field in b:
            p[field] = str(b[field]).strip()[:size]
    for key, pattern in (("language", r"[A-Za-z]{2,3}(?:-[a-zA-Z0-9]{2,8}){0,2}"),
                         ("timezone", r"(?:UTC|[A-Za-z_]+(?:/[A-Za-z0-9_+-]+){1,2})"),
                         ("startup", r"(?:about:blank|https?://[a-zA-Z0-9._-]+(?::[0-9]{1,5})?(?:/[a-zA-Z0-9_./%~-]*)?)")):
        if key in b:
            value = b[key]
            if not isinstance(value, str) or len(value) > 512 or (value and not re.fullmatch(pattern, value)):
                raise ValueError("请检查语言、时区和启动页。启动页仅允许 about:blank 或不带查询和凭据的 HTTP(S) 地址")
            if key == "startup" and value and urlsplit(value).port == 0:
                raise ValueError("启动页端口无效")
            p[key] = value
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
        if (p.get("id") and p.get("proxy") != proxy
                and (PROFILES / p["id"] / "proxy-private.json").exists()):
            raise ValueError("切换地址前须移除代理认证")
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
                  and not sleeping(p["id"]) and (PROFILES / p["id"] / ".restore").exists()]
    if not wanted:
        return
    running = running_ids()
    for p in wanted:
        pid = p["id"]
        marker = PROFILES / pid / ".restore"
        with lock:
            if not marker.exists() or sleeping(pid):
                continue
            state = health.setdefault(pid, dict(failures=0, attempts=0, status="检查中"))
        # Keep network probes outside the lifecycle lock. A stop/start invalidates state.
        ok = pid in running and cdp_ready(p["ports"]["cdp"])
        with lock:
            if health.get(pid) is not state or not marker.exists() or sleeping(pid):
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
                if len(running_ids()) >= MAX_RUNNING:
                    raise PortConflict("已达到并发浏览器上限")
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
        for p in all_profiles():
            pid = p["id"]
            if p.get("kind", "browser") != "browser":
                continue
            home = PROFILES / pid / "home"
            if home.is_symlink() or not home.is_dir():
                continue
            # No shell, no symlink traversal. Keep the slow disk scan off the polling path.
            try:
                usage_kib = subprocess.run(["du", "-sk", str(home)], capture_output=True, timeout=5, check=True)
                rows.setdefault(pid, {})["disk_bytes"] = int(usage_kib.stdout.split()[0])*1024
            except (subprocess.SubprocessError, OSError, IndexError, ValueError):
                pass
        usage = shutil.disk_usage(DATA)
        data = dict(samples=rows, time=int(time.time()), free=usage.free, total=usage.total)
        stats_cache = time.monotonic(), data
        return data


def network_name(pid):
    installation = hashlib.sha256(str(PROFILES).encode()).hexdigest()[:12]
    return f"z-chromium-{installation}-{pid}"


def release_network(pid):
    # An unclean shutdown may have left an empty network. Never remove by name alone.
    name = network_name(pid)
    owned = docker("network", "ls", "--no-trunc", "--filter", "label=z-chromium.profile=" + name,
                   "--format", "{{.Name}} {{.ID}}", timeout=15)
    for line in owned.splitlines():
        network, _, identifier = line.partition(" ")
        if network == name and re.fullmatch(r"[a-f0-9]{64}", identifier):
            docker("network", "rm", identifier, timeout=15)


def _launch(pid):
    p, home = load(pid), PROFILES / pid / "home"
    if p.get("kind", "browser") != "browser":
        raise ValueError("仅支持 Chromium")
    # Docker owns the actual bind. A probe must not mistake TIME_WAIT for a listener.
    for role, port in p["ports"].items():
        if port in (PORT, gateway_port):
            raise PortConflict(f"{role} port {port} conflicts with the dashboard")
        with socket.socket() as sock:
            sock.settimeout(0.3)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                raise PortConflict(f"{role} port {port} is busy. Free it and retry. Ports unchanged.")
    pr = p["ports"]
    args = ["run", "-d", "--rm", "--name", f"endless-{pid}", "--label", f"endlesschrome={pid}",
            "--hostname", re.sub(r"[^a-z0-9-]", "", p["name"].lower().replace(" ", "-"))[:40] or pid]
    args += ["--shm-size=1g", "-p", f"127.0.0.1:{pr['view']}:3000",
             "-v", f"{home}:/config", "-e", f"TITLE={p['name']}", "-e", f"SUBFOLDER=/v/{pid}/",
             "-e", "SELKIES_MICROPHONE_ENABLED=false"]
    if p.get("cpus"):
        args += ["--cpus", str(p["cpus"])]
    if p.get("memory"):
        args += ["--memory", f"{p['memory']}m"]
    proxy = p.get("proxy", "")
    private = PROFILES / pid / "proxy-private.json"
    if private.is_file():
        if not proxy or p.get("tor") or json.loads(private.read_text("utf-8")).get("proxy") != proxy:
            raise ValueError("代理地址与认证配置不匹配")
        args += ["-v", f"{HOST_ROOT / 'proxy_bridge.py'}:/custom-services.d/z-proxy:ro",
                 "-v", f"{private}:/root/z-proxy.json:ro"]
        proxy = "socks5://127.0.0.1:1081"
    args += ["-p", f"127.0.0.1:{pr['cdp']}:9223",
             "-v", f"{HOST_ROOT / 'cdp-forward'}:/custom-services.d/cdp-forward:ro",
             "-e", "CHROME_CLI=--remote-debugging-port=9222 --hide-crash-restore-bubble --restore-last-session"  # tabs come back on every start
             + (" --headless=new" if p.get("mode") == "headless" and not (PROFILES / pid / ".headed").exists() else "")
             + (TOR_FLAGS if p.get("tor") else f" --proxy-server={proxy} --force-webrtc-ip-handling-policy=disable_non_proxied_udp" if proxy else "")
             + (" --lang=" + p["language"] if p.get("language") else "")
             + (" " + p["startup"] if p.get("startup") else "")]
    if p.get("user_agent"):
        args += ["-e", "Z_USER_AGENT=" + p["user_agent"],
                 "-v", f"{HOST_ROOT / 'chromium-options.sh'}:/etc/chromium.d/z-options:ro"]
    if p.get("tor"):  # the box installs and runs its own Tor, so each box gets its own circuits
        args += ["-v", f"{HOST_ROOT / 'tor' / 'install'}:/custom-cont-init.d/tor:ro", "-v", f"{HOST_ROOT / 'tor' / 'run'}:/custom-services.d/tor:ro"]
    if (DIR / "policies").is_dir():
        args += ["-v", f"{HOST_ROOT / 'policies'}:/etc/chromium/policies/managed:ro"]
    tz = p.get("timezone") or os.environ.get("ENDLESS_TZ")
    if tz:
        args += ["-e", f"TZ={tz}"]
    if hasattr(os, "getuid"):
        args += ["-e", f"PUID={os.getuid()}", "-e", f"PGID={os.getgid()}"]
    # Published loopback ports alone do not isolate peers on the Docker default bridge.
    name = network_name(pid)
    release_network(pid)
    docker("network", "create", "--driver", "bridge", "--label", "z-chromium.profile=" + name, name, timeout=30)
    try:
        docker(*args, "--network", name, image_of(p))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        try:
            release_network(pid)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            event(pid, "独立网络回收失败，下一次启动时重试")
        if any(t in str(exc).lower() for t in ("port is already allocated", "address already in use")):
            raise PortConflict("Docker could not bind the saved ports. Free them and retry.") from exc
        raise


def stop(pid):
    with lock:
        if not browser_profile(pid):
            raise ValueError("仅支持 Chromium")
        (PROFILES / pid / ".idle").unlink(missing_ok=True)
        activity.pop(pid, None)
        (PROFILES / pid / ".restore").unlink(missing_ok=True)
        health.pop(pid, None)
        _stop(pid)
        (PROFILES / pid / ".last-use").touch()
        (PROFILES / pid / ".headed").unlink(missing_ok=True)
        event(pid, "已停止")


def _stop(pid):
    running = pid in running_ids()
    resume(pid, running)
    if running:
        # On Linux, SIGINT requests a normal browser exit. SIGTERM takes the
        # session-ending path and can lose recently written persistent cookies.
        docker("exec", f"endless-{pid}", "sh", "-c",
               "pkill -INT -o -x chromium; for i in $(seq 20); do pgrep -x chromium >/dev/null || break; sleep .5; done",
               timeout=30)
        docker("stop", "-t", "10", f"endless-{pid}", timeout=70)
        for _ in range(40):  # ...in the background: a start right now would clash with the old container's name
            if not docker("ps", "-aq", "--filter", f"name=^endless-{pid}$", timeout=30).strip():
                break
            time.sleep(.5)
    release_network(pid)


def create(name, clone_of=None, settings=None, main=False):
    with lock:
        pid = uuid.uuid4().hex[:8]
        options = {"cpus": 1, "memory": 1536, "startup": "about:blank", "mode": "headless" if main else "headed"}
        if clone_of:
            if not browser_profile(clone_of) or controls.busy(clone_of):
                raise PortConflict("源实例不可用或正在使用")
            if (PROFILES / clone_of / "proxy-private.json").exists():
                raise ValueError("带代理认证的实例不能克隆")
            src = load(clone_of)
        else:
            configure(options, settings or {})
        ports = options.pop("ports", None)
        if not ports:
            ports = dict(zip(("view", "cdp"), alloc_ports(2)))
        root = PROFILES / pid
        (root / "home").mkdir(parents=True)
        p = {"id": pid, "name": name, "color": "#4f7cff", "created": time.time(), "ports": ports,
             "kind": "browser", "managed": True, "main": main, **options}
        if clone_of:
            for key in ("cpus", "memory", "proxy", "group", "mode", "tor", "language", "timezone", "startup", "user_agent", "notes", "tags"):
                if key in src:
                    p[key] = src[key]
            if box_locked(clone_of):  # a clone of a locked box stays locked
                shutil.copy(PROFILES / clone_of / "password.json", root / "password.json")
            was_running = clone_of in running_ids()
            if was_running:
                stop(clone_of)
            try:
                in_image(image_of(src), "cp -a /src/. /dst/ && rm -f /dst/.config/chromium/Singleton*",
                         (PROFILES / clone_of / "home", "/src"), (root / "home", "/dst"))
            finally:
                if was_running:
                    start(clone_of)
        else:
            for f in FOLDERS:
                (root / "home" / f).mkdir()
        if not main:
            (root / ".idle").touch()
        save(p)
    if (settings or {}).get("start") is True:
        start(pid)
    return p


def delete(pid, token=None):
    with lock:
        if not browser_profile(pid) or load(pid).get("main") or not controls.enter(pid, object()):
            raise PortConflict("主实例、旧系统实例或使用中的实例不可删除")
        try:
            p = load(pid)
            scope = dict(used=last_used(p), generation=controls.generation(pid),
                         name=p["name"], running=pid in running_ids(),
                         grants=[g["id"] for g in grant_store().list(pid)], remove="profile, files and all grants")
            preview = confirmations.check("admin", pid, "delete", scope, token)
            if preview:
                return preview
            _delete(pid)
            event(pid, "已删除", "admin")
        finally:
            controls.leave(pid, used=False)
    if assist:
        assist.cancel(pid)
    return {"ok": True}


def _delete(pid):
    if pid in running_ids() or (PROFILES / pid / ".restore").exists():
        stop(pid)
    else:
        release_network(pid)
    grant_store().revoke(pid)
    in_image(image_of(load(pid)), "rm -rf /p/home", (PROFILES / pid, "/p"))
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


def ready(p):
    try:
        path = f"/v/{p['id']}/"
        return urllib.request.urlopen(f"http://127.0.0.1:{p['ports']['view']}{path}", timeout=2).status == 200
    except OSError:
        return False


def initials(name):
    words = re.findall(r"\w+", name) or ["?"]
    return (words[0][0] + (words[1][0] if len(words) > 1 else words[0][1:2])).upper()


def icon_svg(p):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512" viewBox="0 0 512 512">'
            f'<rect width="512" height="512" rx="112" fill="{html.escape(p["color"])}"/>'
            f'<text x="256" y="256" dy=".35em" text-anchor="middle" font-family="Segoe UI,Helvetica,Arial,sans-serif" '
            f'font-weight="700" font-size="220" fill="#fff">{html.escape(initials(p["name"]))}</text></svg>')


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
        # Rejected POSTs may still have a body in flight. Drain a bounded amount
        # after sending the response to avoid a TCP reset on Windows.
        if code >= 400 and not getattr(self, "body_read", False):
            self.drain_on_close = True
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
            if not secrets.compare_digest(self.headers.get("Authorization", "").encode(), want.encode()):
                self.send(401, headers=[("WWW-Authenticate", 'Basic realm="EndlessChrome"')])
                return False
        # custom header forces a CORS preflight we never answer, so other sites can't POST here
        if csrf and self.command != "GET" and self.headers.get("X-EndlessChrome") != "1":
            self.send(403, {"error": "missing X-EndlessChrome header"})
            return False
        return True

    def is_local(self):
        return local_request(self.client_address[0], self.headers, self.headers.get("Host", ""))

    def trusted_edge(self):
        return bool(PUBLIC and len(EDGE) >= 32 and self.client_address[0] == "127.0.0.1" and
                    secrets.compare_digest(EDGE.encode(), self.headers.get("X-Z-Edge", "").encode()))

    def administrator(self):
        return self.is_local() or self.trusted_edge()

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
        if not m or not browser_profile(m[1]):
            return self.send(404, {"error": "not found"})
        if not self.box_ok(m[1]):
            return self.send(403, {"error": "this box is locked"})
        pid = m[1]
        if sleeping(pid) or not controls.enter(pid, "desktop"):
            return self.send(409, {"error": "实例休眠或正在使用"})
        try:
            return self.relay_desktop(load(pid))
        finally:
            controls.leave(pid)

    def relay_desktop(self, p):
        try:
            up = socket.create_connection(("127.0.0.1", p["ports"]["view"]), timeout=10)
        except OSError:
            return self.send(502, {"error": "profile is not running"})
        upgrade = self.headers.get("Upgrade", "").lower() == "websocket"
        path = self.path
        head = [f"{self.command} {path} HTTP/{'1.1' if upgrade else '1.0'}"] + [
            f"{k}: {v}" for k, v in self.headers.items() if k.lower() not in ("connection", "keep-alive", "authorization", "cookie", "x-z-edge", "x-z-peer")]
        # one request per upstream connection, so a reused browser connection can't skip this handler
        head.append("Connection: Upgrade" if upgrade else "Connection: close")
        up.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))
        up.settimeout(None)
        self.close_connection = True

        def client_to_container():
            try:
                while data := self.rfile.read1(65536):
                    up.sendall(data)
                up.shutdown(socket.SHUT_WR)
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

    def finish(self):
        if getattr(self, "drain_on_close", False):
            try:
                self.connection.shutdown(socket.SHUT_WR)
                n = int(self.headers.get("Content-Length", 0))
                if 0 < n <= 65536:
                    self.connection.settimeout(.25)
                    self.rfile.read1(n)
            except (AttributeError, OSError, ValueError):
                pass
        super().finish()

    def body(self):
        if len(self.headers.get_all("Content-Length", [])) > 1:
            raise ValueError("请求长度重复")
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 <= n <= 65536 or self.headers.get("Transfer-Encoding"):
            raise ValueError("无效的请求长度")
        self.body_read = True
        self.connection.settimeout(5)
        try:
            raw = self.rfile.read(n)
        except TimeoutError:
            raise ValueError("请求内容超时") from None
        if len(raw) != n:
            raise ValueError("请求内容不完整")
        result = json.loads(raw or b"{}")
        if not isinstance(result, dict):
            raise ValueError("需要 JSON 对象")
        return result

    def remote_access(self, pid, action=None, rotate=False):
        if not self.administrator():
            return self.send(403, {"error": "仅限本机管理"})
        if not (PROFILES / pid / "profile.json").is_file() or load(pid).get("kind", "browser") != "browser":
            return self.send(404, {"error": "找不到 Chromium 实例"})
        if action == "issue":
            if not gateway_endpoint or (grants and grants.disabled):
                return self.send(409, {"error": "网关未启用"})
            if not 0 < int(self.headers.get("Content-Length", "0")) <= 2048:
                raise ValueError("请填写服务名称和来源地址")
            b = self.body()
            if not isinstance(b, dict):
                raise ValueError("请填写服务名称和来源地址")
            with lock:
                if not (PROFILES / pid / "profile.json").is_file():
                    raise ValueError("找不到 Chromium 实例")
                result = grant_store().issue(pid, b.get("name"), b.get("source"), b.get("days", 30),
                                             b.get("maintenance", False))
            event(pid, "已创建远程 CDP 授权 " + result["id"], "admin")
            return self.send(201, dict(result, endpoint=gateway_endpoint, grants=grants.list(pid),
                                       url="ws" + gateway_endpoint[4:] + "/connect/" + result["token"]))
        # Revocation has its own lock and must not wait for a slow Docker lifecycle operation.
        store = grants
        if store is None and (action or (PROFILES / pid / "cdp-grants.json").exists()):
            store = grant_store()
        if action:
            if rotate:
                if not gateway_endpoint or store.disabled:
                    return self.send(409, {"error": "网关未启用"})
                result = store.rotate(pid, action)
            else:
                store.revoke(pid, action)
            if assist:
                assist.cancel(pid, owner=action)
            if rotate:
                event(pid, "已轮换远程 CDP 授权 " + action, "admin")
                return self.send(201, dict(result, endpoint=gateway_endpoint, grants=store.list(pid),
                                           url="ws" + gateway_endpoint[4:] + "/connect/" + result["token"]))
            event(pid, "已撤销远程 CDP 授权 " + action, "admin")
        return self.send(200, dict(endpoint=gateway_endpoint, error=gateway_error, paused=bool(store and store.disabled),
                                   grants=store.list(pid) if store else []))

    def agent(self):
        if not self.trusted_edge() or self.headers.get("X-EndlessChrome") != "1" or not grants or not assist:
            return self.send(403)
        if grants.disabled:
            return self.send(503)
        try:
            auth = re.fullmatch(r"Bearer ([A-Za-z0-9_-]{43})", self.headers.get("Authorization", ""))
            digest = hashlib.sha256(auth[1].encode()).hexdigest() if auth else ""
            peer = self.headers.get("X-Z-Peer", "")
            pid = grants.authorize(digest, peer)
            if not pid or not browser_profile(pid):
                event("gateway", "Agent 认证失败", peer)
                return self.send(403)
            actor = grants.identity(digest)
            b = self.body()
            op = b.get("op")
            if op == "human_status":
                for item in assist.listing(pid):
                    if item["id"] == b.get("id") and item.get("owner") == actor:
                        return self.send(200, item)
                return self.send(404)
            if op in ("watch_url", "request_human"):
                kind = "watch" if op == "watch_url" else "human"
                reason = b.get("reason", "review")
                if reason not in ("login", "verification", "review", "other"):
                    raise ValueError
                ticket = assist.issue(pid, kind, owner=actor, reason=reason, deadline=grants.expiry(digest))
                if not grants.authorize(digest, peer):
                    assist.cancel(pid, owner=actor)
                    return self.send(403)
                link = PUBLIC + "/assist#" + ticket.pop("token")
                if kind == "watch":
                    ticket["url"] = link
                elif notifications:
                    site = site_origin(b.get("site"))
                    def notify():
                        if not grants.authorize(digest, peer):
                            return
                        expires = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ticket["expires"]))
                        result = notifications.send(f"z-chromium · {pid} · {reason}\n{site}\n{link}\n{expires}")
                        event(pid, "接管通知 " + (str(result) if result else "未开启，请从面板接管"), actor)
                    threading.Thread(target=notify, daemon=True).start()
                event(pid, "申请协作 " + ticket["id"], actor)
                return self.send(201, ticket)
            if not grants.can_maintain(digest):
                event(pid, "拒绝未授权维护请求", actor)
                return self.send(403)
            if op in ("cleanup", "delete", "revoke"):
                return self.send(200, maintenance(pid, actor, op, b.get("confirmation"),
                                                   lambda: grants.authorize(digest, peer)))
            if op == "logs":
                return self.send(200, audit.search(pid) if audit else [])
            if op == "profile_status":
                return self.send(200, dict(id=pid, running=pid in running_ids(), busy=controls.busy(pid),
                                           mode=load(pid).get("mode", "headed"), gateway=bool(gateway_endpoint)))
            if op not in ("profile_start", "profile_stop", "profile_restart", "set_mode", "set_network"):
                return self.send(400)
            with lock:
                if not grants.authorize(digest, peer) or not controls.enter(pid, object()):
                    return self.send(409)
                try:
                    if op in ("set_mode", "set_network"):
                        if pid in running_ids():
                            return self.send(409)
                        p = load(pid)
                        if op == "set_mode":
                            configure(p, {"mode": b["mode"]})
                        else:
                            configure(p, {"tor": b["network"] == "tor",
                                          "proxy": "" if b["network"] in ("tor", "direct") else b["network"]})
                        save(p)
                    else:
                        if op != "profile_start":
                            stop(pid)
                        if op != "profile_stop":
                            start(pid)
                    event(pid, "维护 " + op, actor)
                finally:
                    controls.leave(pid)
            self.send(200, {"ok": True})
        except (KeyError, ValueError, TypeError):
            self.send(400)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            self.send(409)

    def assistance(self):
        if self.headers.get("X-EndlessChrome") != "1" or not assist:
            return self.send(403, {"error": "无效请求"})
        try:
            body = self.body()
            token = body.get("token", "")
            if not isinstance(token, str):
                raise PermissionError
            data = assist.handle(token, body)
            if isinstance(data, bytes):
                return self.send(200, data, "image/jpeg")
            self.send(200, data)
        except PermissionError:
            self.send(403, {"error": "链接已失效或不允许此操作"})
        except (ValueError, TypeError, KeyError):
            self.send(409, {"error": "操作不可用，请检查当前控制者"})
        except (OSError, RuntimeError, subprocess.SubprocessError, http.client.HTTPException):
            self.send(503, {"error": "正在等待浏览器就绪"})

    def do_GET(self):
        if self.path == "/assist":
            return self.send(200, (DIR / "static" / "assist.html").read_bytes(), "text/html; charset=utf-8",
                             headers=[("Referrer-Policy", "no-referrer"), ("X-Frame-Options", "DENY")])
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
        if path == "/api/notifications" and notifications and self.administrator():
            return self.send(200, notifications.public())
        if path == "/api/events":
            if audit:
                query = parse_qs(urlsplit(self.path).query)
                try:
                    return self.send(200, audit.search(query.get("profile", [""])[0], query.get("actor", [""])[0],
                                                       int(query.get("since", ["0"])[0])))
                except (ValueError, OverflowError):
                    return self.send(400, {"error": "时间参数无效"})
            with events_lock:
                rows = list(events)
            return self.send(200, rows)
        if path in ("/api/resources", "/api/images"):
            try:
                if path == "/api/images":
                    return self.send(200, image_action("status"))
                return self.send(200, resources())
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
                return self.send(503, {"error": str(e)})
        match = re.fullmatch(r"/api/profiles/([a-f0-9]{8})/version", path)
        if match and (PROFILES / match[1] / "profile.json").exists():
            if not self.box_ok(match[1]):
                return self.send(403, {"error": "请先解锁"})
            p = load(match[1])
            if p.get("kind", "browser") != "browser" or sleeping(match[1]) or match[1] not in running_ids():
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
                                   "ready": running and not sleeping(pid) and cdp_ready(port)})
        if path == "/":
            return self.send(200, (DIR / "static" / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/profiles":
            run = running_ids()
            local = self.administrator()
            status = "on" if gateway_endpoint else "error" if gateway_error else "off"
            if gateway_endpoint and grants and grants.disabled:
                status = "paused"
            return self.send(200, {"local": LOCAL, "local_client": local, "watch": WATCH,
                                   "edge": self.trusted_edge(),
                                   "alerts": alerts() if local else [],
                                   "peer": self.headers.get("X-Z-Peer") if self.trusted_edge() else None,
                                   "cleanup": cleanup_policy if local else None,
                                   "policy": idle_policy() if local else None,
                                   "gateway": status if local else None,
                                   "remote": grants.counts() if local and gateway_endpoint and grants else {},
                                   "image_update": image_check.get("available", False),
                                   "profiles": [{**p, "running": p["id"] in run, "locked": box_locked(p["id"]),
                                                 "proxy_auth": (PROFILES / p["id"] / "proxy-private.json").is_file(),
                                                 "temporary_headed": (PROFILES / p["id"] / ".headed").exists(),
                                                 **usage_status(p, p["id"] in run),
                                                 "control": controls.status(p["id"], grants) if local else None,
                                                 "sessions": assist.listing(p["id"]) if assist and local else [],
                                                 "sleeping": sleeping(p["id"]), "busy": controls.busy(p["id"]),
                                                 "health": health.get(p["id"], {}).copy()}
                                                for p in all_profiles() if p.get("kind", "browser") == "browser"]})
        m = re.fullmatch(r"/api/profiles/(\w+)", path)
        if m and browser_profile(m[1]):
            p = load(m[1])
            return self.send(200, {**p, "local": LOCAL, "running": m[1] in running_ids(),
                                   "sleeping": sleeping(m[1]), "ready": not sleeping(m[1]) and ready(p)})
        m = re.fullmatch(r"/p/([a-f0-9]{8})/(|icon\.svg)", path)
        if m and browser_profile(m[1]):
            p = load(m[1])
            if m[2]:
                return self.send(200, icon_svg(p), "image/svg+xml")
            page = (DIR / "static" / ("app.html" if self.box_ok(m[1]) else "unlock.html")).read_text("utf-8")
            icon = f"/p/{m[1]}/icon.svg"
            for k, v in {"ID": p["id"], "NAME": p["name"], "COLOR": "#4f7cff",
                         "ICON": icon, "FAVICON": icon}.items():
                page = page.replace("{{%s}}" % k, html.escape(v))
            return self.send(200, page, "text/html; charset=utf-8")
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/api/agent":
            return self.agent()
        if self.path == "/api/assist":
            return self.assistance()
        if self.path.startswith("/v/"):
            return self.proxy()
        if not self.guard():
            return
        try:
            remote = re.fullmatch(r"/api/profiles/([a-f0-9]{8})/remote/(issue|[a-f0-9]{16}/(?:revoke|rotate))", self.path)
            if remote:
                return self.remote_access(remote[1], remote[2].split("/")[0], remote[2].endswith("/rotate"))
            if self.path == "/api/gateway":
                if not self.administrator():
                    return self.send(403)
                if not gateway_endpoint or not grants:
                    return self.send(409, {"error":"请先配置网关监听地址和证书"})
                enabled = self.body().get("enabled")
                grants.set_enabled(enabled)
                if not enabled and assist:
                    assist.cancel_agents()
                event("gateway", "已恢复机器访问" if enabled else "已暂停机器访问", "admin")
                return self.send(200, {"enabled":enabled})
            if self.path == "/api/takeover" and assist:
                if not self.administrator():
                    return self.send(403)
                b = self.body()
                if b.get("confirm") is not True or not isinstance(b.get("token"), str):
                    return self.send(400)
                try:
                    return self.send(200, assist.takeover(b["token"]))
                except PermissionError:
                    return self.send(403)
            ticket = re.fullmatch(r"/api/profiles/([a-f0-9]{8})/assist(?:/([a-f0-9]{16})/(cancel|renew))?", self.path)
            if ticket and assist:
                pid = ticket[1]
                if not self.administrator() or not browser_profile(pid):
                    return self.send(403, {"error": "无权签发"})
                if ticket[3] == "renew":
                    return self.send(201, assist.renew_link(pid, ticket[2]))
                if ticket[2]:
                    assist.cancel(pid, ticket[2])
                    return self.send(200, {"ok": True})
                body = self.body()
                result = assist.issue(pid, body.get("kind"), body.get("seconds", 600))
                return self.send(201, result)
            if self.path in ("/api/notifications", "/api/notifications/test") and notifications:
                if not self.administrator():
                    return self.send(403, {"error": "仅限管理员"})
                if self.path.endswith("/test"):
                    return self.send(200, notifications.send("z-chromium 测试通知"))
                return self.send(200, notifications.save(self.body()))
            secret = re.fullmatch(r"/api/profiles/([a-f0-9]{8})/proxy-secret", self.path)
            if secret:
                if not self.administrator():
                    return self.send(403)
                return self.send(200, proxy_secret(secret[1], self.body()))
            if self.path == "/api/cleanup-policy":
                if not self.administrator():
                    return self.send(403)
                return self.send(200, set_cleanup_policy(self.body()))
            cleanup = re.fullmatch(r"/api/profiles/([a-f0-9]{8})/cleanup", self.path)
            if cleanup:
                if not self.administrator():
                    return self.send(403)
                return self.send(200, maintenance(cleanup[1], "admin", "cleanup", self.body().get("confirmation")))
            if self.path == "/api/idle-policy":
                if not self.administrator():
                    return self.send(403, {"error": "仅限本机管理"})
                return self.send(200, set_idle_policy(self.body()))
            op = re.fullmatch(r"/api/images/(check|pull|pin|previous|unlock|schedule)", self.path)
            if op:
                if not self.administrator():
                    return self.send(403, {"error": "仅限本机管理"})
                if op[1] == "schedule":
                    return self.send(200, set_image_schedule(self.body().get("utc")))
                return self.send(200, image_action(op[1]))
            if self.path == "/api/profiles":
                b = self.body()
                name = str(b.get("name", "")).strip()[:60]
                if not name:
                    return self.send(400, {"error": "name required"})
                clone_of = b.get("clone_of")
                if clone_of and (not re.fullmatch("[a-f0-9]{8}", str(clone_of)) or
                                 not (PROFILES / str(clone_of) / "profile.json").exists()):
                    return self.send(404, {"error": "no such profile"})
                if b.get("kind", "browser") != "browser" or "color" in b or "icon" in b:
                    return self.send(400, {"error": "仅支持 Chromium，外观设置已移除"})
                return self.send(201, create(name, clone_of, b))
            m = re.fullmatch(r"/p/(\w+)/unlock", self.path)
            if m and browser_profile(m[1]) and box_locked(m[1]):
                if not check_box_password(m[1], str(self.body().get("password", ""))):
                    time.sleep(1)  # slows down guessing
                    return self.send(403, {"error": "wrong password"})
                secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
                return self.send(200, {"ok": True}, headers=[("Set-Cookie", f"ec_box_{m[1]}={box_token(m[1])}; Path=/; "
                                                               f"HttpOnly; SameSite=Strict; Max-Age=2592000{secure}")])
            m = re.fullmatch(r"/api/profiles/(\w+)/password", self.path)
            if m and browser_profile(m[1]):
                if not self.is_local():
                    return self.send(403, {"error": "box passwords can only be set on the computer running EndlessChrome"})
                set_box_password(m[1], str(self.body().get("password", "")))
                return self.send(200, {"locked": box_locked(m[1])})
            m = re.fullmatch(r"/api/profiles/([a-f0-9]{8})/(start|stop|restart|sleep|main|headed|headless)", self.path)
            if not m or not browser_profile(m[1]):
                return self.send(404, {"error": "not found"})
            if m[2] == "main" and not self.administrator():
                return self.send(403, {"error": "仅限本机管理"})
            if m[2] in ("stop", "restart"):
                pid = m[1]
                with lock:
                    if not controls.enter(pid, object()):
                        raise PortConflict("请先结束观看、接管或控制连接")
                    try:
                        stop(pid)
                        if m[2] == "restart":
                            start(pid)
                    finally:
                        controls.leave(pid)
            elif m[2] in ("headed", "headless"):
                switch_mode(m[1], m[2])
            else:
                {"start": start, "sleep": suspend, "main": designate}[m[2]](m[1])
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
        if not m or not browser_profile(m[1]):
            return self.send(404, {"error": "not found"})
        try:
            b = self.body()
            with lock:
                p = load(m[1])
                if str(b.get("name", "")).strip():
                    p["name"] = str(b["name"]).strip()[:60]
                if {"icon", "color", "kind"} & b.keys():
                    raise ValueError("不支持修改外观或实例类型")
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
        m = re.fullmatch(r"/api/profiles/([a-f0-9]{8})", self.path)
        if not m or not browser_profile(m[1]):
            return self.send(404, {"error": "not found"})
        try:
            if not self.administrator():
                return self.send(403)
            self.send(200, delete(m[1], self.body().get("confirmation")))
        except ValueError as e:
            self.send(400, {"error": str(e)})
        except PortConflict as e:
            return self.send(409, {"error": str(e)})
        except Exception as e:
            self.send(500, {"error": str(e)})


def selftest():
    global LOCAL, PASSWORD
    assert initials("Work Account") == "WA" and initials("ig") == "IG" and initials("!!") == "?"
    p = {"id": "abc", "name": "<x> & y", "color": '"/><script>'}
    assert "<script>" not in icon_svg(p)  # color/name can't inject markup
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
        marked = {p["id"] for p in all_profiles()
                  if any((PROFILES / p["id"] / flag).exists() for flag in (".restore", ".sleep", ".idle"))}
        for pid in marked | running_ids():
            if not browser_profile(pid):
                continue
            print("stopping", load(pid)["name"])
            stop(pid)
    else:
        if not LOCAL and not PASSWORD:
            sys.exit("ENDLESS_BIND exposes the dashboard to other devices: set ENDLESS_PASSWORD too.")
        PROFILES.mkdir(parents=True, exist_ok=True)
        audit = Audit(DATA)
        notifications = Notifications(DATA)
        assist = Assistance(controls, grant_store, remote_target, start, event, prepare_view)
        server = ThreadingHTTPServer((BIND, PORT), Handler)
        launch_gateway()
        initial = initialize()
        load_image_check()
        print(f"z-chromium on http://{BIND}:{PORT}", flush=True)
        if os.environ.get("Z_RESTORE", "1") == "1":
            threading.Thread(target=supervise, daemon=True).start()
        elif initial:
            threading.Thread(target=start, args=(initial["id"],), daemon=True).start()
        threading.Thread(target=idle_monitor, daemon=True).start()
        threading.Thread(target=cleanup_monitor, daemon=True).start()
        server.serve_forever()
