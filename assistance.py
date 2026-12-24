"""Short lived, single-profile human sessions. Raw ticket values never enter logs or files."""
import hashlib
import secrets
import threading
import time

from screen import Page


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Assistance:
    def __init__(self, controls, grants, target, wake, event, prepare=None):
        self.prepare = prepare
        self.lock = threading.RLock()
        self.controls, self.grants = controls, grants
        self.target, self.wake, self.event = target, wake, event
        self.tickets = {}

    def issue(self, pid, kind, seconds=600, owner=None, reason=None, deadline=None):
        if kind not in ("watch", "human") or type(seconds) is not int or not 30 <= seconds <= 3600:
            raise ValueError("请选择观看或接管，有效期为 30 至 3600 秒")
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.expire()
            if owner and sum(t.get("owner") == owner and t["status"] in ("active", "waiting")
                             for t in self.tickets.values()) >= 3:
                raise ValueError("请先结束现有协作")
            if len(self.tickets) >= 256:
                raise ValueError("临时链接已达上限")
            item = dict(id=secrets.token_hex(8), pid=pid, kind=kind, status="waiting",
                        expires=int(time.time()) + seconds)
            if owner:
                if deadline is not None:
                    item["expires"] = min(item["expires"], deadline)
                item.update(owner=owner, reason=reason)
            self.tickets[digest(token)] = item
            self.event(pid, "签发观看链接" if kind == "watch" else "签发接管链接")
            return dict(item, token=token)

    def listing(self, pid):
        with self.lock:
            self.expire()
            return [item.copy() for item in self.tickets.values() if item["pid"] == pid]

    def renew_link(self, pid, key):
        with self.lock:
            self.expire()
            for old, item in self.tickets.items():
                if item["id"] == key and item["pid"] == pid and item["status"] == "waiting":
                    token = secrets.token_urlsafe(32)
                    del self.tickets[old]
                    self.tickets[digest(token)] = item
                    self.event(pid, "更新临时链接 " + key)
                    return dict(item, token=token)
            raise ValueError("请求已结束或已开始")

    def finish(self, item, state):
        pid = item["pid"]
        if item["status"] not in ("waiting", "active"):
            return
        if item["status"] == "active":
            if item["kind"] == "human":
                self.controls.release(pid)
            else:
                self.controls.watching(pid, -1)
        item["status"] = state
        self.event(pid, "临时会话 " + item["id"] + " " + state)

    def expire(self):
        now = time.time()
        with self.lock:
            for key, item in list(self.tickets.items()):
                if item["expires"] <= now:
                    self.finish(item, "expired")
                if item["expires"] + 300 <= now:
                    del self.tickets[key]

    def cancel_agents(self):
        with self.lock:
            for item in self.tickets.values():
                if item.get("owner"):
                    self.finish(item, "cancelled")

    def cancel(self, pid, key=None, owner=None):
        with self.lock:
            for item in self.tickets.values():
                if item["pid"] == pid and (not owner or owner == item.get("owner")) and (not key or key == item["id"]):
                    self.finish(item, "cancelled")

    def open(self, item):
        pid = item["pid"]
        if item["kind"] == "human":
            if not self.controls.reserve(pid):
                raise ValueError("正在接管或桌面仍在使用")
            try:
                self.grants().interrupt(pid)
                for _ in range(60):
                    if not self.controls.occupied(pid):
                        break
                    time.sleep(.05)
                else:
                    raise ValueError("旧连接尚未释放")
            except Exception:
                self.controls.release(pid)
                raise
        else:
            # An existing agent must keep control throughout read-only viewing.
            if self.prepare and self.controls.enter(pid, object()):
                try:
                    self.prepare(pid)
                finally:
                    self.controls.leave(pid)
            self.controls.watching(pid, 1)
        item["status"] = "active"
        try:
            if self.prepare and item["kind"] == "human":
                self.prepare(pid)
            self.wake(pid)
            if item["expires"] <= time.time():
                raise PermissionError
        except Exception:
            self.finish(item, "cancelled")
            raise
        self.event(pid, "人工已接管" if item["kind"] == "human" else "开始只读观看")

    def takeover(self, token):
        # Called only after the administrator has authenticated and confirmed.
        with self.lock:
            self.expire()
            key = digest(token)
            view = self.tickets.get(key)
            if not view or view["status"] != "active" or view["kind"] != "watch":
                raise PermissionError
            item = dict(view, kind="human", id=secrets.token_hex(8), status="waiting")
            if len(self.tickets) >= 256:
                raise ValueError("临时链接已达上限")
            self.open(item)
            self.finish(view, "completed")
            session = secrets.token_urlsafe(32)
            self.tickets[digest(session)] = item
            return dict(item, token=session)

    def handle(self, token, body):
        op = body.get("op")
        with self.lock:
            self.expire()
            item = self.tickets.get(digest(token))
            if not item or item["status"] not in ("waiting", "active"):
                raise PermissionError
            if op == "status":
                return item.copy()
            if op == "open":
                if item["status"] != "waiting":
                    raise PermissionError
                self.open(item)
                session = secrets.token_urlsafe(32)
                del self.tickets[digest(token)]
                self.tickets[digest(session)] = item
                return dict(item, token=session)
            if item["status"] != "active":
                raise PermissionError
            if op == "finish":
                self.finish(item, "completed")
                return item.copy()
            if op != "frame" and item["kind"] != "human":
                raise PermissionError
            pid = item["pid"]
        port, info = self.target(pid)
        if not port or not info:
            raise OSError("CDP not ready")
        with Page(port) as page:
            if op == "frame":
                frame = page.frame()
            with self.lock:
                self.expire()
                if item["status"] != "active":
                    raise PermissionError
                if op == "frame":
                    return frame
                page.input(body)
                return {"ok": True}
