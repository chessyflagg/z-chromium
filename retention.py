"""Scope all file operations to stopped profiles and run them as a disposable container."""
import hashlib
import json
import secrets
import threading
import time

DEFAULTS = {"cache": 7, "downloads": 30, "extra": 7, "automatic": False}


def policy(values):
    if (not isinstance(values, dict) or values.keys() != DEFAULTS.keys() or
            type(values["automatic"]) is not bool or
            any(type(values[k]) is not int or not 0 <= values[k] <= 3650 for k in ("cache", "downloads", "extra"))):
        raise ValueError("保留天数须为 0 到 3650 的整数")
    return values.copy()


class Confirmations:
    def __init__(self):
        self.lock = threading.Lock()
        self.pending = {}

    def check(self, actor, pid, action, scope, token=None):
        now = time.monotonic()
        request = (actor, pid, action, json.dumps(scope, sort_keys=True))
        with self.lock:
            self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
            if token is None:
                if len(self.pending) >= 256:
                    raise ValueError("预览过多")
                token = secrets.token_urlsafe()
                self.pending[hashlib.sha256(token.encode()).digest()] = now + 60, request
                return dict(profile=pid, action=action, scope=scope, confirmation=token, seconds=60)
            if not isinstance(token, str):
                raise ValueError("确认无效")
            entry = self.pending.pop(hashlib.sha256(token.encode()).digest(), None)
            if not entry or entry[1] != request:
                raise ValueError("预览已变更或确认过期")
            return None


# The root is the only host bind. Check every component, ignore links and hash the
# eligible file set so a changed preview cannot authorize additional deletions.
WORKER = r"""
import hashlib, json, os, stat, sys, time
from pathlib import Path
root = Path(sys.argv[1])
cfg = json.loads(sys.argv[2])
now = time.time()
files = []
fingerprint = hashlib.sha256()
size = 0
for key, sub in [('cache', '.cache/chromium'), ('downloads', 'Downloads')]:
    days = cfg[key]
    if not days:
        continue
    base = root
    for component in sub.split('/'):
        base = base / component
        if base.is_symlink() or not base.is_dir():
            break
    else:
        for path, dirs, names in os.walk(base, followlinks=False):
            dirs.sort()
            for name in sorted(names):
                target = Path(path) / name
                info = target.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                        info.st_mtime > now - days*86400):
                    continue
                files.append(target)
                size += info.st_size
                fingerprint.update(repr((str(target), info.st_ino, info.st_size, info.st_mtime_ns)).encode())
summary = dict(count=len(files), bytes=size, fingerprint=fingerprint.hexdigest())
if sys.argv[3]:
    if sys.argv[3] != summary['fingerprint']:
        raise ValueError('selection changed')
    for path in files:
        path.unlink()
print(json.dumps(summary))
"""


def scan(docker, image, home, cfg, expected=""):
    if home.is_symlink() or not home.is_dir():
        raise ValueError("目录不可用")
    output = docker("run", "--rm", "--network", "none", "--read-only",
                    "-v", f"{home}:/profile:" + ("rw" if expected else "ro"),
                    "--entrypoint", "python3", image, "-B", "-c", WORKER,
                    "/profile", json.dumps(cfg), expected, timeout=180)
    return json.loads(output)
