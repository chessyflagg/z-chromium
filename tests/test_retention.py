import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import endlesschrome as app
import retention
from cdp_gateway import Controls


class Retention(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_preview_binding_and_replay(self):
        auth = retention.Confirmations()
        args = ["agent", "1234abcd", "delete", {"used": 3}]
        for i in range(4):
            key = auth.check(*args)["confirmation"]
            changed = args.copy()
            changed[i] = "other"
            with self.assertRaises(ValueError):
                auth.check(*changed, key)
        key = auth.check(*args)["confirmation"]
        self.assertIsNone(auth.check(*args, key))
        with self.assertRaises(ValueError):
            auth.check(*args, key)
        key = auth.check(*args)["confirmation"]
        with patch("retention.time.monotonic", return_value=time.monotonic()+61):
            with self.assertRaises(ValueError):
                auth.check(*args, key)

    def test_new_use_invalidates_maintenance_preview(self):
        pid = "1234abcd"
        (self.root / pid).mkdir()
        with patch.multiple(app, PROFILES=self.root, controls=Controls(), running_ids=set, grants=None), \
                patch.object(app, "_delete") as delete, patch("retention.scan", return_value={"count": 0}):
            app.save(dict(id=pid, main=False, managed=True, kind="browser", created=1))
            for action in ("cleanup", "delete"):
                token = app.maintenance(pid, "agent", action)["confirmation"]
                self.assertTrue(app.controls.enter(pid, "agent"))
                app.controls.leave(pid)
                with self.assertRaises(ValueError):
                    app.maintenance(pid, "agent", action, token)
            delete.assert_not_called()

    def test_scan(self):
        out = self.root / "Downloads"
        out.mkdir()
        old = out / "expired"
        old.touch()
        os.utime(old, (1, 1))
        new = out / "keep"
        new.touch()
        sentinel = self.root / "Cookies"
        sentinel.touch()
        os.utime(sentinel, (1, 1))
        if os.name == "posix":
            (out / "link").symlink_to(sentinel)
            (out / "loop").symlink_to(self.root, target_is_directory=True)
        def scan(expected=""):
            return json.loads(subprocess.check_output([sys.executable, "-B", "-c", retention.WORKER,
                                                       str(self.root), json.dumps(retention.DEFAULTS), expected],
                                                      stderr=subprocess.PIPE))
        first = scan()
        self.assertEqual(first["count"], 1)
        self.assertTrue(old.exists())
        with self.assertRaises(subprocess.CalledProcessError):
            scan("wrong")
        self.assertEqual(first, scan(first["fingerprint"]))
        self.assertFalse(old.exists())
        self.assertTrue(new.exists() and sentinel.exists())

    def test_automatic_protection(self):
        with patch.multiple(app, PROFILES=self.root, controls=Controls(), running_ids=lambda: {"33333333"},
                            cleanup_policy=dict(retention.DEFAULTS, automatic=True)), \
                patch.object(app, "_delete") as delete, patch("retention.scan", return_value={"count": 0}):
            for i in range(1, 8):
                pid = str(i)*8
                (self.root / pid).mkdir()
                app.save(dict(id=pid, main=i == 1, managed=i != 2, kind="browser",
                              created=time.time() if i == 6 else 1))
            app.controls.watching("44444444", 1)
            (self.root / "55555555" / ".last-use").touch()
            app.cleanup_once()
            delete.assert_called_once_with("77777777")

    def test_temporary_mode(self):
        pid = "1234abcd"
        (self.root / pid).mkdir()
        (self.root / pid / ".restore").touch()
        with patch.multiple(app, PROFILES=self.root, controls=Controls(), running_ids=lambda: {pid}), \
                patch.object(app, "_stop") as stop, patch.object(app, "start") as start:
            app.save(dict(id=pid, mode="headless"))
            app.prepare_view(pid)
            app.prepare_view(pid)
            stop.assert_called_once_with(pid)
            app.controls.watching(pid, 1)
            app.restore_views()
            start.assert_not_called()
            app.controls.watching(pid, -1)
            app.restore_views()
            start.assert_called_once_with(pid)
            self.assertFalse((self.root / pid / ".headed").exists())
