"""Private settings, bounded audit history and optional human-assistance notifications."""
import http.client
import json
import os
import smtplib
import sqlite3
import ssl
import threading
import time
from contextlib import closing
from email.message import EmailMessage
from urllib.parse import urlsplit


def private_json(path, data):
    tmp = path.with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), "w") as f:
        json.dump(data, f)
    tmp.replace(path)


class Audit:
    def __init__(self, root):
        self.lock = threading.Lock()
        self.path = root / "audit.sqlite"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, stamp INTEGER, "
                       "profile TEXT, actor TEXT, action TEXT)")
        self.path.chmod(0o600)

    def record(self, profile, action, actor="manager"):
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute("INSERT INTO events(stamp,profile,actor,action) VALUES (?,?,?,?)",
                             (int(time.time()), profile, actor[:80], action[:240])).lastrowid
            if row % 100 == 0:
                db.execute("DELETE FROM events WHERE id<=?", (row-20000,))

    def search(self, profile="", actor="", since=0):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT stamp,profile,actor,action FROM events WHERE stamp>=? "
                              "AND (?='' OR profile=?) AND (?='' OR actor=?) ORDER BY id DESC LIMIT 200",
                              (since, profile, profile, actor, actor))
            return [dict(time=t, id=p, actor=a, message=m) for t, p, a, m in rows]


DEFAULTS = dict(ONEBOT_ENABLED="false", ONEBOT_API_URL="http://127.0.0.1:3000", ONEBOT_ACCESS_TOKEN="",
                ONEBOT_TARGET_TYPE="private", ONEBOT_TARGET_ID="", ONEBOT_AT_ADMIN="false", ONEBOT_ADMIN_ID="",
                SMTP_ENABLED="false", SMTP_HOST="", SMTP_PORT="465", SMTP_TLS="tls", SMTP_USERNAME="",
                SMTP_PASSWORD="", SMTP_FROM="", SMTP_TO="")
HIDDEN = {"SMTP_PASSWORD", "ONEBOT_ACCESS_TOKEN"}


class Notifications:
    def __init__(self, root):
        self.lock = threading.Lock()
        self.path = root / "notifications.json"
        self.values = {k: os.environ.get(k, v) for k, v in DEFAULTS.items()}
        if self.path.is_file():
            self.values.update(json.loads(self.path.read_text("utf-8")))

    def public(self):
        return {k: (bool(v) if k in HIDDEN else v) for k, v in self.values.items()}

    def save(self, form):
        with self.lock:
            if not set(form) <= set(DEFAULTS):
                raise ValueError("无效通知设置")
            values = self.values.copy()
            for k, v in form.items():
                if not isinstance(v, str) or len(v) > 1024 or "\n" in v or "\r" in v:
                    raise ValueError("无效通知设置")
                if k not in HIDDEN or v:
                    values[k] = v
            for secret, fields in (("SMTP_PASSWORD", ("SMTP_HOST", "SMTP_PORT", "SMTP_TLS", "SMTP_USERNAME")),
                                   ("ONEBOT_ACCESS_TOKEN", ("ONEBOT_API_URL",))):
                if self.values[secret] and not form.get(secret) and any(values[k] != self.values[k] for k in fields):
                    raise ValueError(f"更改通知服务或登录账号时请重新填写 {secret}")
            if values["SMTP_TLS"] not in ("tls", "starttls") or not 1 <= int(values["SMTP_PORT"]) <= 65535:
                raise ValueError("请检查 SMTP TLS 和端口")
            if values["ONEBOT_TARGET_TYPE"] not in ("private", "group"):
                raise ValueError("请指定私聊或群聊")
            if values["ONEBOT_ENABLED"] == "true":
                bot_url(values)
                if not values["ONEBOT_TARGET_ID"].isdigit():
                    raise ValueError("请指定 OneBot 目标 ID")
            private_json(self.path, values)
            self.values = values
        return self.public()

    def send(self, text):
        result = {}
        values = self.values  # save() atomically replaces this mapping.
        for name, fn in (("SMTP", smtp), ("ONEBOT", onebot)):
            if values[name + "_ENABLED"] != "true":
                continue
            try:
                fn(values, text)
                result[name] = "已发送"
            except Exception:
                # Exception messages may contain recipients, URLs and credentials.
                result[name] = "发送失败"
        return result


def smtp(cfg, text):
    msg = EmailMessage()
    msg["From"], msg["To"] = cfg["SMTP_FROM"], cfg["SMTP_TO"]
    msg["Subject"] = "z-chromium · 人工接管"
    msg.set_content(text)
    ctx = ssl.create_default_context()
    args = (cfg["SMTP_HOST"], int(cfg["SMTP_PORT"]))
    implicit = cfg["SMTP_TLS"] == "tls"
    client = smtplib.SMTP_SSL(*args, timeout=10, context=ctx) if implicit else smtplib.SMTP(*args, timeout=10)
    with client:
        if not implicit:
            client.starttls(context=ctx)
        if cfg["SMTP_USERNAME"]:
            client.login(cfg["SMTP_USERNAME"], cfg["SMTP_PASSWORD"])
        client.send_message(msg)


def bot_url(cfg):
    u = urlsplit(cfg["ONEBOT_API_URL"])
    if (not u.hostname or u.username or u.password or u.query or u.fragment or
            not (u.scheme == "https" or u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1"))):
        raise ValueError("远程 OneBot 需要 HTTPS")
    return u


def onebot(cfg, text):
    u = bot_url(cfg)
    group = cfg["ONEBOT_TARGET_TYPE"] == "group"
    msg = [{"type": "text", "data": {"text": text}}]
    if group and cfg["ONEBOT_AT_ADMIN"] == "true" and cfg["ONEBOT_ADMIN_ID"].isdigit():
        msg.insert(0, {"type": "at", "data": {"qq": cfg["ONEBOT_ADMIN_ID"]}})
    data = {"group_id" if group else "user_id": int(cfg["ONEBOT_TARGET_ID"]), "message": msg}
    headers = {"Content-Type": "application/json"}
    if cfg["ONEBOT_ACCESS_TOKEN"]:
        headers["Authorization"] = "Bearer " + cfg["ONEBOT_ACCESS_TOKEN"]
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    with closing(cls(u.hostname, u.port, timeout=10)) as conn:
        path = u.path.rstrip("/") + ("/send_group_msg" if group else "/send_private_msg")
        conn.request("POST", path, json.dumps(data).encode(), headers)
        res = conn.getresponse()
        if res.status != 200 or json.loads(res.read(65536)).get("retcode") != 0:
            raise OSError("OneBot error")
