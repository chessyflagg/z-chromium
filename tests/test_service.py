import http.client
import json
import secrets
import ssl
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import endlesschrome as app
from assistance import Assistance
from cdp_gateway import Controls
from edge import Edge
from service_ops import Audit, Notifications
from test_gateway import temporary_certificate


class Service(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_notifications_and_audit(self):
        config = Notifications(self.root)
        secret = secrets.token_urlsafe()
        config.save(dict(SMTP_ENABLED="true", SMTP_PASSWORD=secret, ONEBOT_ACCESS_TOKEN=secret,
                         ONEBOT_ENABLED="true", ONEBOT_TARGET_ID="1234", ONEBOT_TARGET_TYPE="group"))
        self.assertNotIn(secret, json.dumps(config.public()))
        config.save(dict(SMTP_PASSWORD=""))
        self.assertEqual(Notifications(self.root).values["SMTP_PASSWORD"], secret)
        with patch("service_ops.smtp", side_effect=ValueError(secret)), patch("service_ops.onebot") as send:
            result = config.send("test")
            self.assertEqual(result, dict(SMTP="发送失败", ONEBOT="已发送"))
            send.assert_called_once()
        log = Audit(self.root)
        log.record("a", "ok", "one")
        log.record("b", "ok", "two")
        self.assertEqual(Audit(self.root).search(actor="two")[0]["id"], "b")
        self.assertEqual(log.search("a", "two"), [])
        self.assertEqual(log.search(since=10**10), [])

    def test_notification_secrets_stay_with_their_server(self):
        with patch.dict("os.environ", {}, clear=True):
            cfg = Notifications(self.root)
            secret = secrets.token_urlsafe()
            cfg.save(dict(SMTP_PASSWORD=secret, SMTP_HOST="mail.test", ONEBOT_ACCESS_TOKEN=secret))
            original = cfg.values.copy()
            for change in (dict(ONEBOT_API_URL="https://bot.test"), dict(SMTP_HOST="other.test"),
                           dict(SMTP_PORT="587", SMTP_PASSWORD=""), dict(SMTP_TLS="starttls"),
                           dict(SMTP_USERNAME="other")):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    cfg.save(change)
                self.assertEqual(Notifications(self.root).values, original)
            cfg.save(dict(SMTP_HOST="other.test", SMTP_PASSWORD=secrets.token_urlsafe(),
                          ONEBOT_API_URL="https://bot.test", ONEBOT_ACCESS_TOKEN=secrets.token_urlsafe()))
            self.assertNotIn(secret, json.dumps(Notifications(self.root).values))

    def test_tickets(self):
        controls = Controls()
        grants = Mock()
        def interrupt(pid):
            controls.leave(pid)
        grants.interrupt.side_effect = interrupt
        service = Assistance(controls, lambda: grants, lambda pid: (1234, True), Mock(), Mock())
        self.assertTrue(controls.enter("a", "agent"))
        token = service.issue("a", "watch")["token"]
        session = service.handle(token, {"op": "open"})["token"]
        with self.assertRaises(PermissionError):
            service.handle(token, {"op": "open"})
        token = session
        self.assertTrue(controls.occupied("a"))
        with self.assertRaises(PermissionError):
            service.handle(token, dict(op="click", x=0, y=0))
        human = service.issue("a", "human")["token"]
        human = service.handle(human, {"op": "open"})["token"]
        self.assertFalse(controls.enter("a", "agent"))
        with patch("assistance.Page") as page:
            service.handle(human, dict(op="text", text="hello"))
            page.return_value.__enter__.return_value.input.assert_called_once()
        service.handle(human, {"op": "finish"})
        self.assertTrue(controls.enter("a", "agent"))
        controls.leave("a")
        self.assertTrue(controls.busy("a"))
        service.cancel("a")
        self.assertFalse(controls.busy("a"))
        with self.assertRaises(PermissionError):
            service.handle(token, {"op": "frame"})

    def test_takeover_and_grant_expiry(self):
        controls = Controls()
        service = Assistance(controls, Mock(), Mock(), Mock(), Mock())
        with patch("assistance.time.time", return_value=100):
            token = service.issue("a", "watch", owner="test", deadline=120)["token"]
            with self.assertRaises(PermissionError):
                service.takeover(token)
            view = service.handle(token, {"op":"open"})["token"]
            self.assertEqual(controls.status("a", None)["viewers"], 1)
            human = service.takeover(view)
            self.assertEqual(human["expires"], 120)
            self.assertEqual(controls.status("a", None)["viewers"], 0)
            self.assertFalse(controls.enter("a", "agent"))
            with self.assertRaises(PermissionError):
                service.handle(view, {"op":"frame"})
        with patch("assistance.time.time", return_value=120):
            with self.assertRaises(PermissionError):
                service.handle(human["token"], {"op":"frame"})
            self.assertTrue(controls.enter("a", "agent"))

    def test_edge(self):
        temporary_certificate(self.root)
        self.assertIn("14 天", app.certificate_warning(self.root / "tls/cdp.crt"))
        with patch("endlesschrome.time.time", return_value=2**32):
            self.assertIn("已到期", app.certificate_warning(self.root / "tls/cdp.crt"))
        user, password, secret = "test", secrets.token_urlsafe(), secrets.token_urlsafe()
        host = "127.0.0.1"
        manager = app.ThreadingHTTPServer((host, 0), app.Handler)
        origin = "https://127.0.0.1:0"
        server = Edge(host, origin, self.root/"tls/cdp.crt", self.root/"tls/cdp.key",
                      user, password, secret, manager.server_port, 1)
        server.origin = origin = f"https://127.0.0.1:{server.server_port}"
        server.authority = origin[8:]
        config = patch.multiple(app, USER=user, PASSWORD=password, PORT=manager.server_port, PUBLIC=origin,
                                EDGE=secret, DATA=self.root, PROFILES=self.root, running_ids=Mock(return_value=set()))
        config.start()
        self.addCleanup(config.stop)
        for s in (server, manager):
            self.addCleanup(s.server_close)
            threading.Thread(target=s.serve_forever, daemon=True).start()
            self.addCleanup(s.shutdown)
        tls = ssl.create_default_context(cafile=str(self.root/"tls/cdp.crt"))

        def request(path, data=None, cookie="", csrf=True):
            conn = http.client.HTTPSConnection(host, server.server_port, context=tls, timeout=5)
            headers = {"Cookie": cookie}
            if csrf:
                headers["X-EndlessChrome"] = "1"
            try:
                conn.request("POST" if data is not None else "GET", path, json.dumps(data) if data is not None else None, headers)
                res = conn.getresponse()
                return res.status, res.read(), res.getheader("Set-Cookie", "")
            finally:
                conn.close()

        self.assertEqual(request("/api/profiles")[0], 401)
        self.assertEqual(request("/login", {}, csrf=False)[0], 403)
        status, _, cookie = request("/login", dict(user=user, password=password))
        self.assertEqual(status, 200)
        self.assertIn("HttpOnly", cookie)
        self.assertTrue(json.loads(request("/api/profiles", cookie=cookie)[1])["local_client"])
        self.assertEqual(request("/api/profiles/1234abcd/password", {}, cookie)[0], 403)
        self.assertEqual(request("/v/1234abcd/", cookie=cookie)[0], 404)
        self.assertEqual(request("/api/idle-policy", {}, cookie, False)[0], 403)
        self.assertEqual(request("/logout", {}, cookie)[0], 200)
        self.assertEqual(request("/api/profiles", cookie=cookie)[0], 401)
        for _ in range(5):
            self.assertEqual(request("/login", {})[0], 401)
        self.assertEqual(request("/login", {})[0], 429)
