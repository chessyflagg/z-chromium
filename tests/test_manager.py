import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import endlesschrome as app


class ManagerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pid = "1234abcd"
        self.profile = dict(id=self.pid, name="test", kind="browser", created=1,
                            ports={"view": 25300, "cdp": 25301})
        (self.root / self.pid).mkdir()
        config = patch.multiple(app, PROFILES=self.root, SHARED=self.root / "shared",
                                PORT=8790, PASSWORD="", LOCAL=True, FIRST_PORT=25300)
        config.start()
        self.addCleanup(config.stop)
        app.save(self.profile)
        self.docker = self.mock("docker", return_value="")

    def mock(self, name, **kwargs):
        p = patch.object(app, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def test_allocate_skips_reserved(self):
        self.mock("port_free", side_effect=lambda port: port != 25302)
        self.assertEqual(app.alloc_ports(2), [25303, 25304])

    def test_no_silent_port_change(self):
        self.mock("running_ids", return_value=set())
        with app.socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            self.profile["ports"]["cdp"] = listener.getsockname()[1]
            app.save(self.profile)
            with self.assertRaises(app.PortConflict):
                app.start(self.pid)
        self.assertEqual(app.load(self.pid), self.profile)
        self.docker.assert_not_called()
        self.assertFalse((self.root / self.pid / ".restore").exists())

    def test_reuse_ports_after_stop(self):
        self.mock("running_ids", return_value=set())
        self.mock("port_free", return_value=False)
        with patch.object(app.socket.socket, "connect_ex", return_value=1):
            app.start(self.pid)
        args = self.docker.call_args.args
        self.assertIn("127.0.0.1:25301:9223", args)
        self.assertIn("127.0.0.1:25300:3000", args)
        self.assertEqual(app.load(self.pid), self.profile)

    def test_restore_and_manual_stop(self):
        self.mock("running_ids", return_value=set())
        launch = self.mock("_launch")
        app.restore()
        launch.assert_not_called()
        app.start(self.pid)
        app.restore()
        self.assertEqual(launch.call_count, 2)
        app.stop(self.pid)
        app.restore()
        self.assertEqual(launch.call_count, 2)

    def test_stop_requests_browser_exit_before_container_shutdown(self):
        self.mock("running_ids", return_value={self.pid})
        marker = self.root / self.pid / ".restore"
        marker.touch()
        app.stop(self.pid)
        close, stop, check = self.docker.call_args_list
        self.assertEqual(close.args[:4], ("exec", "endless-" + self.pid, "sh", "-c"))
        self.assertIn("pkill -INT -o -x chromium", close.args[4])
        self.assertIn("pgrep -x chromium", close.args[4])
        self.assertEqual(stop.args, ("stop", "-t", "10", "endless-" + self.pid))
        self.assertEqual(check.args[0], "ps")
        self.assertFalse(marker.exists())

    def test_restore_retries_docker_cleanup(self):
        (self.root / self.pid / ".restore").touch()
        self.mock("running_ids", return_value=set())
        launch = self.mock("_launch", side_effect=[RuntimeError("name in use"), None])
        with patch("sys.stderr"):
            app.restore(delays=(0, 0, 0))
        self.assertEqual(launch.call_count, 2)

    def test_cancel_during_backoff(self):
        (self.root / self.pid / ".restore").touch()
        self.mock("running_ids", return_value=set())
        launch = self.mock("_launch", side_effect=RuntimeError("name in use"))
        with patch("sys.stderr"), patch.object(app.time, "sleep", side_effect=lambda _: app.stop(self.pid)):
            app.restore(delays=(0, 1))
        launch.assert_called_once()

    def test_bounded_retries(self):
        (self.root / self.pid / ".restore").touch()
        self.mock("running_ids", return_value=set())
        launch = self.mock("_launch", side_effect=app.PortConflict("port in use"))
        with patch("sys.stderr"):
            app.restore(delays=(0, 0, 0))
        self.assertEqual(launch.call_count, 3)

    def test_existing_container(self):
        self.docker.return_value = self.pid + "\n00000000\n"
        self.assertEqual(app.running_ids(), {self.pid})
        launch = self.mock("_launch")
        app.start(self.pid)
        app.restore()
        launch.assert_not_called()

    def test_discovery(self):
        with patch.object(app.http.client, "HTTPConnection") as conn:
            r = conn.return_value.getresponse.return_value
            r.status = 200
            for payload, expected in [(b"{}", False), (b"html", False),
                                      (b'{"webSocketDebuggerUrl":"ws://localhost:123/test"}', True)]:
                r.read.return_value = payload
                self.assertEqual(app.cdp_ready(25301), expected)
            r.status = 302
            self.assertFalse(app.cdp_ready(25301))

    def test_http(self):
        self.mock("running_ids", return_value=set())
        self.mock("start", side_effect=app.PortConflict("busy"))
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        with patch.object(app, "PORT", server.server_port):
            def request(method, suffix, headers=None):
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                try:
                    conn.request(method, "/api/profiles/" + self.pid + suffix, headers=headers or {})
                    r = conn.getresponse()
                    return r.status, r.read()
                finally:
                    conn.close()
            status, body = request("GET", "/cdp")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), dict(endpoint="http://127.0.0.1:25301",
                                                   ready=False, running=False))
            self.assertEqual(request("POST", "/start")[0], 403)
            self.assertEqual(request("POST", "/start", {"X-EndlessChrome": "1"})[0], 409)
            with patch.object(app, "PASSWORD", "test"):
                self.assertEqual(request("GET", "/cdp")[0], 401)


if __name__ == "__main__":
    unittest.main()
