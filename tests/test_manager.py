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
        config = patch.multiple(app, DATA=self.root, PROFILES=self.root, controls=app.Controls(), activity={},
                                health={}, stats_cache=None, image_timer=None, image_check={"utc": ""},
                                grants=None, gateway_bind="", gateway_port=None, gateway_endpoint="", gateway_error="",
                                IDLE_SLEEP=600, IDLE_CLOSE=2400, MAX_RUNNING=2,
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

    def test_only_remove_owned_network(self):
        name = app.network_name(self.pid)
        identifier = "a" * 64
        self.docker.return_value = f"unrelated {identifier}\n{name} bad\n{name} {identifier}\n"
        app.release_network(self.pid)
        self.assertEqual(self.docker.call_count, 2)
        self.assertIn("label=z-chromium.profile="+name, self.docker.call_args_list[0].args)
        self.assertEqual(self.docker.call_args.args, ("network", "rm", identifier))

    def test_admin_delete_requires_fresh_confirmation(self):
        self.mock("running_ids", return_value=set())
        remove = self.mock("_delete")
        first = app.delete(self.pid)
        remove.assert_not_called()
        app.grant_store().issue(self.pid, "new", "192.0.2.1")
        with self.assertRaises(ValueError):
            app.delete(self.pid, first["confirmation"])
        token = app.delete(self.pid)["confirmation"]
        app.controls.watching(self.pid, 1)
        with self.assertRaises(app.PortConflict):
            app.delete(self.pid, token)
        app.controls.watching(self.pid, -1)
        with self.assertRaises(ValueError):
            app.delete(self.pid, token)
        token = app.delete(self.pid)["confirmation"]
        self.assertTrue(app.controls.enter(self.pid, "agent"))
        app.controls.leave(self.pid)
        with self.assertRaises(ValueError):
            app.delete(self.pid, token)
        remove.assert_not_called()
        token = app.delete(self.pid)["confirmation"]
        app.delete(self.pid, token)
        with self.assertRaises(ValueError):
            app.delete(self.pid, token)
        remove.assert_called_once_with(self.pid)

    def test_limits_proxy_and_validation(self):
        p = self.profile
        app.configure(p, dict(cpus=0.75, memory=768, proxy="socks5://proxy.test:9999", group="g"))
        app.save(p)
        with patch.object(app.socket.socket, "connect_ex", return_value=1):
            app._launch(self.pid)
        args = self.docker.call_args.args
        self.assertIn("0.75", args)
        self.assertIn("768m", args)
        self.assertIn("--proxy-server=socks5://proxy.test:9999", " ".join(args))
        for b in [dict(cpus=True), dict(cpus=-1), dict(memory=3), dict(memory="512"),
                  dict(proxy="http://user:pass@proxy.test:80"), dict(tor=True),
                  dict(proxy="http://host:90 --flag"), dict(proxy="https://example.test:70000")]:
            with self.assertRaises(ValueError):
                app.configure(p.copy(), b)

    def test_port_edits_are_explicit_and_stopped_only(self):
        ports = dict(view=30020, cdp=30021)
        running = self.mock("running_ids", return_value={self.pid})
        free = self.mock("port_free", return_value=True)
        with self.assertRaises(app.PortConflict):
            app.configure(self.profile, dict(ports=ports))
        running.return_value = set()
        for other in [dict(view=8790, cdp=30022), dict(view=30020, cdp=30020)]:
            with self.assertRaises((ValueError, app.PortConflict)):
                app.configure(self.profile, dict(ports=other))
        free.return_value = False
        with self.assertRaises(app.PortConflict):
            app.configure(self.profile, dict(ports=ports))
        free.return_value = True
        app.configure(self.profile, dict(ports=ports))
        self.assertEqual(self.profile["ports"], ports)

    def test_watch_idle_cancel_and_bounded_retry(self):
        run = self.mock("running_ids", return_value=set())
        app.watch_once()
        run.assert_not_called()
        (self.root / self.pid / ".restore").touch()
        launch = self.mock("_launch", side_effect=app.PortConflict("busy"))
        for _ in range(5):
            app.watch_once()
        self.assertEqual(launch.call_count, 3)
        self.assertEqual(app.health[self.pid]["status"], "端口冲突")
        app.stop(self.pid)
        app.watch_once()
        self.assertNotIn(self.pid, app.health)

    def test_watch_no_restart_for_slow_cdp(self):
        self.mock("running_ids", return_value={self.pid})
        self.mock("cdp_ready", return_value=False)
        launch = self.mock("_launch")
        stop = self.mock("_stop")
        (self.root / self.pid / ".restore").touch()
        self.docker.return_value = "0"
        for _ in range(4):
            app.watch_once()
        stop.assert_not_called()
        launch.assert_not_called()
        self.docker.return_value = "1"
        app.watch_once()
        stop.assert_called_once_with(self.pid)
        launch.assert_called_once_with(self.pid)

    def test_watch_manual_stop_during_probe(self):
        self.mock("running_ids", return_value={self.pid})
        self.mock("_stop")
        self.mock("cdp_ready", side_effect=lambda port: app.stop(self.pid))
        launch = self.mock("_launch")
        (self.root / self.pid / ".restore").touch()
        app.watch_once()
        launch.assert_not_called()
        self.assertNotIn(self.pid, app.health)

    def test_stats_filtered_and_shared(self):
        run = self.mock("running_ids", return_value=set())
        self.assertFalse(app.resources()["samples"])
        self.docker.assert_not_called()
        app.stats_cache = None
        run.return_value = {self.pid}
        self.docker.return_value = json.dumps(dict(Name="endless-" + self.pid, CPUPerc="1%", MemUsage="2MiB"))
        self.assertEqual(app.resources()["samples"][self.pid]["cpu"], "1%")
        app.resources()
        self.docker.assert_called_once()
        self.assertIn("endless-" + self.pid, self.docker.call_args.args)

    def test_image_selection_and_unlock(self):
        old, new = "sha256:" + "1" * 64, "sha256:" + "2" * 64
        self.mock("image_id", side_effect=lambda ref: old if ref.endswith(":previous") else new)
        self.docker.return_value = json.dumps([{"SchemaV2Manifest": None, "OCIManifest": {"config": {"digest": new}}}])
        self.assertFalse(app.image_action("check")["available"])
        app.image_action("pin")
        self.assertEqual(app.image_of(self.profile), new)
        app.image_action("previous")
        self.assertEqual(app.image_of(self.profile), old)
        app.image_action("unlock")
        self.assertEqual(app.image_of(self.profile), app.KINDS["browser"])

    def test_daily_delay_validation_and_disable(self):
        self.assertEqual(app.next_check_delay("00:00", 86399.5), 0.5)
        self.assertEqual(app.next_check_delay("01:15", 4500), 86400)
        self.assertEqual(app.next_check_delay("19:00", 0), 19 * 3600)
        with patch.object(app.threading, "Timer") as timer:
            app.load_image_check()
            for invalid in [None, 0, "9:15", "24:00", "01:60", "12:30:00"]:
                with self.assertRaises(ValueError):
                    app.set_image_schedule(invalid)
            timer.assert_not_called()
            app.set_image_schedule("19:00")
            timer.return_value.start.assert_called_once()
            app.image_check = {}
            app.load_image_check()
            self.assertEqual(app.image_check["utc"], "19:00")
            app.set_image_schedule("")
            self.assertIsNone(app.image_timer)
            app.load_image_check()
            self.assertIsNone(app.image_timer)
            app.scheduled_image_check()
        self.docker.assert_not_called()

    def test_timer_only_checks_and_rearms_after_failure(self):
        self.mock("image_id", return_value="local")
        self.docker.side_effect = [RuntimeError("offline"), '{"config":{"digest":"new"}}']
        with patch.object(app.threading, "Timer") as timer:
            app.set_image_schedule("19:00")
            with patch.object(app.threading, "current_thread", return_value=app.image_timer):
                app.scheduled_image_check()
                self.assertTrue(app.image_check["failed"])
                app.scheduled_image_check()
            self.assertEqual(timer.return_value.start.call_count, 3)
            app.load_image_check()
            self.assertTrue(app.image_check["available"])
            self.assertNotIn("failed", app.image_check)
            self.assertEqual(app.image_check["utc"], "19:00")
        self.assertEqual(self.docker.call_count, 2)
        for call in self.docker.call_args_list:
            self.assertEqual(call.args[:2], ("manifest", "inspect"))

    def test_schedule_requires_local_and_csrf(self):
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        def post(headers, body):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                conn.request("POST", "/api/images/schedule", json.dumps(body), headers)
                response = conn.getresponse()
                response.read()
                return response.status
            finally:
                conn.close()
        csrf = {"X-EndlessChrome": "1"}
        with patch.object(app.threading, "Timer"):
            self.assertEqual(post({}, {"utc": ""}), 403)
            self.assertEqual(post({**csrf, "Forwarded": "for=example"}, {"utc": ""}), 403)
            self.assertEqual(post(csrf, {}), 400)
            self.assertEqual(post(csrf, {"utc": "19:00"}), 200)
            self.assertEqual(app.image_check["utc"], "19:00")
        self.docker.assert_not_called()

    def test_migration_and_main_protection(self):
        self.assertIsNone(app.initialize())
        self.assertEqual(app.load(self.pid), self.profile)
        app.designate(self.pid)
        self.assertTrue(app.load(self.pid)["main"])
        with self.assertRaises(app.PortConflict):
            app.delete(self.pid)
        with self.assertRaises(app.PortConflict):
            app.designate(self.pid)
        self.docker.assert_not_called()

    def test_fresh_install_and_extra(self):
        with patch.object(app, "PROFILES", self.root / "profiles"):
            app.PROFILES.mkdir()
            main = app.initialize()
            self.assertTrue(main["main"])
            self.assertEqual(main["mode"], "headless")
            self.assertIsNone(app.initialize())
            extra = app.create("extra")
            self.assertFalse(extra["main"])
            self.assertEqual((extra["cpus"], extra["memory"]), (1, 1536))
            self.assertTrue((app.PROFILES / extra["id"] / ".idle").exists())
            self.assertEqual(len(app.all_profiles()), 2)
            self.docker.assert_not_called()

    def test_legacy_system_read_only(self):
        app.save(dict(self.profile, kind="android"))
        with self.assertRaises(ValueError):
            app.start(self.pid)
        with self.assertRaises(app.PortConflict):
            app.delete(self.pid)
        self.docker.assert_not_called()

    def test_sleep_resume_close_and_manual_stop(self):
        pid = self.pid
        app.designate(pid)
        run = self.mock("running_ids", return_value={pid})
        with patch.object(app.time, "monotonic", return_value=0) as clock:
            app.start(pid)
            clock.return_value = 599
            app.idle_once()
            self.docker.assert_not_called()
            clock.return_value = 600
            app.idle_once()
            self.assertTrue(app.sleeping(pid))
            app.restore()
            app.watch_once()
            self.docker.assert_called_once_with("pause", "endless-" + pid, timeout=15)
            self.docker.return_value = "true\n"  # docker inspect appends a newline
            app.start(pid)
            self.assertFalse(app.sleeping(pid))
            self.assertEqual(self.docker.call_args.args[0], "unpause")
            self.docker.return_value = ""
            app.controls.enter(pid, "a")
            clock.return_value = 3100
            app.idle_once()
            self.assertFalse(app.sleeping(pid))
            app.controls.leave(pid)
            clock.return_value = 5499
            app.idle_once()
            self.assertTrue(app.sleeping(pid))
            clock.return_value = 5500
            app.idle_once()
            self.assertTrue((self.root / pid / ".idle").exists())
            run.return_value = set()
            target = self.mock("remote_target", return_value=(25301, {"webSocketDebuggerUrl": "ws://test"}))
            launch = self.mock("_launch")
            self.assertEqual(app.wake_target(pid, lambda: True)[0], 25301)
            launch.assert_called_once()
            app.stop(pid)
            target.return_value = (None, {})
            self.assertEqual(app.wake_target(pid, lambda: True), (None, {}))
            launch.assert_called_once()

    def test_policy_persistence_and_validation(self):
        policy = dict(sleep=10, close=30, capacity=4)
        app.set_idle_policy(policy)
        for invalid in [dict(close=9), dict(sleep=-1), dict(capacity=False), dict(close=10)]:
            with self.assertRaises(ValueError):
                app.set_idle_policy({**policy, **invalid})
        app.IDLE_SLEEP = 0
        app.initialize()
        self.assertEqual(app.idle_policy(), policy)
        self.docker.assert_not_called()

    def test_capacity(self):
        self.mock("running_ids", return_value={"a", "b"})
        with self.assertRaises(app.PortConflict):
            app.start(self.pid)
        self.docker.assert_not_called()

    def test_switch_mode_and_guard_concurrent_access(self):
        pid = self.pid
        self.mock("running_ids", return_value=set())
        self.mock("port_free", return_value=False)
        app.controls.enter(pid, "desktop")
        with self.assertRaises(app.PortConflict):
            app.switch_mode(pid, "headless")
        app.controls.leave(pid)
        with patch.object(app.socket.socket, "connect_ex", return_value=1):
            app.switch_mode(pid, "headless")
            self.assertIn("--headless=new", " ".join(self.docker.call_args.args))
            app.switch_mode(pid, "headed")
            self.assertNotIn("--headless", " ".join(self.docker.call_args.args))
        self.assertEqual(app.load(pid)["ports"], self.profile["ports"])
        self.assertFalse(app.controls.busy(pid))

    def test_failed_pause_retry_and_stop(self):
        self.mock("running_ids", return_value={self.pid})
        self.docker.side_effect = [RuntimeError("unsupported"), "false"]
        with self.assertRaises(RuntimeError):
            app.suspend(self.pid)
        self.assertFalse(app.sleeping(self.pid))
        self.assertFalse(app.controls.busy(self.pid))

    def test_legacy_routes_disabled(self):
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def request(method, path, data=None):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                conn.request(method, path, json.dumps(data) if data else None, {"X-EndlessChrome": "1"})
                response = conn.getresponse()
                response.read()
                return response.status
            finally:
                conn.close()

        route = "/api/profiles/" + self.pid
        for suffix in ["/apk", "/backup", "/icon", "/folder/Shared"]:
            self.assertEqual(request("POST", route + suffix, {"test": True}), 404)
        self.assertEqual(request("DELETE", route + "/icon"), 404)
        self.assertEqual(request("GET", "/api/backups"), 404)
        for kind in ["os", "windows", "android"]:
            self.assertEqual(request("POST", "/api/profiles", {"name": "legacy", "kind": kind}), 400)
        self.assertEqual(request("PATCH", route, {"color": "#123456"}), 400)
        self.assertEqual(request("POST", route + "/main"), 200)
        self.assertEqual(request("DELETE", route), 409)
        self.docker.assert_not_called()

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
        self.assertNotIn("/config/Shared", " ".join(args))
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
        close, stop, check, network = self.docker.call_args_list
        self.assertEqual(network.args[:2], ("network", "ls"))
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

    def test_disabled_gateway_and_port_conflict(self):
        with patch.object(app.threading, "Thread") as thread:
            app.launch_gateway()
            thread.assert_not_called()
            self.assertIsNone(app.grants)
            app.gateway_bind = "127.0.0.1"
            app.launch_gateway()
            self.assertIn("管理密码", app.gateway_error)
            with patch.dict(app.os.environ, Z_CDP_PORT="25301"):
                app.PASSWORD = "dummy"
                app.launch_gateway()
                self.assertIn("冲突", app.gateway_error)
            thread.assert_not_called()
        self.mock("port_free", return_value=True)
        app.gateway_port = 25302
        self.assertEqual(app.alloc_ports(2), [25303, 25304])
        with self.assertRaises(app.PortConflict):
            app.configure({}, {"ports": {"view": 25302, "cdp": 25303}})

    def test_remote_requires_matching_container_and_port(self):
        discover = self.mock("discovery", return_value={"Browser": "test"})
        mapping = '[{"HostIp":"127.0.0.1","HostPort":"25301"}]'
        for result in ["00000000 " + mapping, self.pid + " null", self.pid + " " + mapping.replace("25301", "25302")]:
            self.docker.return_value = result
            self.assertEqual(app.remote_target(self.pid), (None, {}))
        discover.assert_not_called()
        self.docker.return_value = self.pid + " " + mapping
        self.assertEqual(app.remote_target(self.pid), (25301, {"Browser": "test"}))
        discover.assert_called_once_with(25301)

    def test_alerts_and_sleep(self):
        from unittest.mock import Mock
        (self.root / self.pid / ".restore").touch()
        app.health[self.pid] = {"status": "CDP 无响应"}
        with patch.object(app, "events", [dict(time=app.time.time(),message="Agent 认证失败")]*10), \
                patch.object(app.shutil, "disk_usage", return_value=Mock(free=1)):
            self.assertEqual(len(app.alerts()), 3)
            (self.root / self.pid / ".sleep").touch()
            self.assertEqual(len(app.alerts()), 2)
        with patch.object(app, "events", []), patch.object(app.shutil, "disk_usage", return_value=Mock(free=2**34)):
            self.assertEqual(app.alerts(), [])

    def test_reject_truncated_or_oversized_json(self):
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        for length in ("512", "65537", "2\r\nContent-Length: 3"):
            with app.socket.create_connection(server.server_address, timeout=3) as sock:
                sock.sendall(("POST /api/profiles HTTP/1.1\r\nHost: localhost\r\nX-EndlessChrome: 1\r\n"
                              f"Content-Length: {length}\r\n\r\n{{}}").encode())
                sock.shutdown(app.socket.SHUT_WR)
                self.assertEqual(sock.recv(512).split()[1], b"400")
        self.assertEqual(app.all_profiles(), [self.profile])
        self.docker.assert_not_called()

    def test_remote_api(self):
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        csrf = {"X-EndlessChrome": "1"}
        body = {"name": "test provider", "source": "192.0.2.1"}

        def request(action="", headers=csrf, data=body):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                conn.request("POST" if action else "GET", f"/api/profiles/{self.pid}/remote" + action,
                             json.dumps(data) if action else None, headers)
                response = conn.getresponse()
                return response.status, json.loads(response.read() or b"{}")
            finally:
                conn.close()

        for _ in range(20):
            with patch.object(app, "PASSWORD", "test"):
                self.assertEqual(request("/issue")[0], 401)
            self.assertEqual(request("/issue", {})[0], 403)
            self.assertEqual(request("/issue", {**csrf, "X-Forwarded-For":"127.0.0.1"})[0], 403)
        self.assertEqual(request("/issue")[0], 409)
        app.gateway_endpoint = "https://gateway.test:9443"
        self.assertEqual(request("/issue", {})[0], 403)
        for suffix in ["", "/issue"]:
            self.assertEqual(request(suffix, {**csrf, "Forwarded": "for=test"})[0], 403)
        with patch.object(app, "PASSWORD", "test"):
            self.assertEqual(request("/issue")[0], 401)
        self.assertEqual(request("/issue", data={})[0], 400)
        code, issued = request("/issue")
        self.assertEqual(code, 201)
        self.assertEqual(issued["url"], "wss://gateway.test:9443/connect/" + issued["token"])
        listing = request()[1]
        self.assertEqual(listing["grants"][0]["id"], issued["id"])
        self.assertNotIn(issued["token"], str([listing, app.events, app.load(self.pid)]))
        self.assertEqual(request("/" + issued["id"] + "/revoke", {})[0], 403)
        with app.lock:
            self.assertEqual(request("/" + issued["id"] + "/revoke")[1]["grants"], [])
        self.docker.assert_not_called()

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
