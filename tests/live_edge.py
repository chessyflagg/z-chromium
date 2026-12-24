"""Linux, installed Chrome and Node. Only fixture CDP resolution replaces Docker."""
import http.client
import http.server
import json
import os
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from host_chrome import chrome, Site
from test_gateway import temporary_certificate
import endlesschrome as app
from edge import Edge


HOST = "127.0.0.1"
PID = "1234abcd"


def free():
    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


def check(root, port):
    temporary_certificate(root)
    cert = root / "tls/cdp.crt"
    tls = ssl.create_default_context(cafile=str(cert))
    app.USER, app.PASSWORD, app.EDGE = "fixture", secrets.token_urlsafe(), secrets.token_urlsafe()
    app.DATA = root / "data"
    app.PROFILES = app.DATA / "profiles"
    folder = app.PROFILES / PID
    folder.mkdir(parents=True)
    (folder / ".restore").touch()
    app.save(dict(id=PID, main=True, name="test", created=1, ports=dict(cdp=port, view=free())))
    app.running_ids = lambda: {PID}
    app.remote_target = lambda pid: (port, app.discovery(port)) if pid == PID else (None, {})
    app.audit = app.Audit(app.DATA)
    app.assist = app.Assistance(app.controls, app.grant_store, app.remote_target, lambda pid: None, app.event)
    app.gateway_bind = HOST
    app.PUBLIC = "https://127.0.0.1:" + str(int(os.environ.get("TEST_PORT", free())))
    os.environ["Z_CDP_PORT"] = str(free())
    app.launch_gateway()
    assert app.gateway_endpoint == app.PUBLIC
    manager = app.ThreadingHTTPServer((HOST, 0), app.Handler)
    app.PORT = manager.server_port
    edge = Edge(os.environ.get("TEST_BIND", HOST), app.PUBLIC, cert, root/"tls/cdp.key", app.USER,
                app.PASSWORD, app.EDGE, app.PORT, app.gateway_port)
    for server in (manager, edge):
        threading.Thread(target=server.serve_forever, daemon=True).start()

    def request(path, body=None, cookie="", auth="", status=200):
        conn = http.client.HTTPSConnection(HOST, edge.server_port, context=tls, timeout=10)
        headers = {"X-EndlessChrome": "1", "Cookie": cookie, "Authorization": auth}
        try:
            conn.request("POST" if body is not None else "GET", path, json.dumps(body) if body else None, headers)
            res = conn.getresponse()
            data = res.read()
            assert res.status == status, (path, res.status)
            if path == "/login":
                return res.getheader("Set-Cookie").split(";")[0]
            if res.getheader("Content-Type") == "image/jpeg":
                return data
            return json.loads(data or b"{}")
        finally:
            conn.close()

    request("/api/profiles", status=401)
    cookie = request("/login", dict(user=app.USER, password=app.PASSWORD))
    prefix = "/api/profiles/" + PID
    def grant(name, **kwargs):
        obj = request(prefix+"/remote/issue", dict(name=name, source=HOST, **kwargs), cookie, status=201)
        return "Bearer " + obj["token"]

    auth = grant("agent")
    other = grant("maintainer", maintenance=True)
    request("/api/agent", dict(op="profile_status"), auth=auth, status=403)
    assert request("/api/agent", dict(op="profile_status"), auth=other)["id"] == PID
    print("PASS HTTPS login, grant scopes", flush=True)
    env = dict(os.environ, CDP_ENDPOINT=app.PUBLIC, CDP_AUTHORIZATION=auth, NODE_EXTRA_CA_CERTS=str(cert))
    with subprocess.Popen(["node", "mcp/server.cjs"], env=env, text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as node:
        try:
            def tool(name, **args):
                params = dict(name="browser_"+name, arguments=args)
                node.stdin.write(json.dumps(dict(jsonrpc="2.0", id=1, method="tools/call", params=params)) + "\n")
                node.stdin.flush()
                result = json.loads(node.stdout.readline())["result"]
                assert not result.get("isError"), name
                entry = result["content"][0]
                return json.loads(entry["text"]) if entry["type"] == "text" else entry["type"]

            def action(token, op, **kwargs):
                return request("/api/assist", dict(op=op, token=token, **kwargs))

            assert tool("acquire")["connected"]
            assert tool("screenshot") == "image"
            request("/json/version", auth=other, status=409)
            link = tool("watch_url")["url"].split("#")[1]
            watch = action(link, "open")["token"]
            request("/api/assist", dict(token=link, op="open"), status=403)
            assert action(watch, "frame").startswith(b"\xff\xd8")
            request("/api/assist", dict(token=watch, op="text", text="bad"), status=403)
            assert tool("status")["connected"]
            action(watch, "finish")
            print("PASS MCP, WSS, contention, read-only frame and one-use link", flush=True)
            ticket = tool("request_human", reason="verification")
            assert "url" not in ticket and ticket["status"] == "waiting"
            path = prefix+"/assist/"+ticket["id"]+"/renew"
            human = action(request(path, dict(renew=True), cookie, status=201)["token"], "open")["token"]
            request("/json/version", auth=auth, status=409)
            assert tool("human_status", id=ticket["id"])["status"] == "active"
            for _ in range(30):
                if not tool("status")["connected"]:
                    break
                time.sleep(.1)
            assert not tool("status")["connected"]
            action(human, "text", text="done")
            action(human, "finish")
            request("/api/assist", dict(token=human, op="frame"), status=403)
            assert tool("human_status", id=ticket["id"])["status"] == "completed"
            assert tool("evaluate", expression="document.querySelector('input').value") == "done"
            tool("release")
            print("PASS takeover, agent disconnect, input, handback and reconnect", flush=True)
        finally:
            node.stdin.close()
            node.wait(timeout=10)
    time.sleep(min(90, int(os.environ.get("TEST_HOLD", 0))))
    for server in (manager, edge):
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    assert os.geteuid() != 0
    with tempfile.TemporaryDirectory() as tmp, http.server.ThreadingHTTPServer((HOST, 0), Site) as site:
        threading.Thread(target=site.serve_forever, daemon=True).start()
        port = free()
        with chrome(Path(tmp), port, f"http://127.0.0.1:{site.server_port}/", False):
            check(Path(tmp), port)
        site.shutdown()
