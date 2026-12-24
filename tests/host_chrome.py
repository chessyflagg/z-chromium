"""Opt-in isolated Linux test with an installed Chrome, localhost fixture and Xvfb."""
import contextlib
import http.server
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from screen import Page
from endlesschrome import discovery


class Site(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b'<input autofocus><button onclick="this.textContent=1">Go</button>')


@contextlib.contextmanager
def chrome(root, port, url, headed):
    env = dict(os.environ, HOME=str(root), XDG_CONFIG_HOME=str(root / "config"),
               XDG_CACHE_HOME=str(root / "cache"))
    display = None
    if headed:
        display = subprocess.Popen(["Xvfb", "-displayfd", "1", "-nolisten", "tcp", "-screen", "0", "1024x768x24"],
                                   stdout=subprocess.PIPE, env=env)
        env["DISPLAY"] = ":" + display.stdout.readline().strip().decode()
    with (root / "chrome.log").open("ab") as log:
        proc = subprocess.Popen(["google-chrome", "--user-data-dir=" + str(root / "profile"),
                                 "--remote-debugging-port=" + str(port), "--no-first-run",
                                 "--no-default-browser-check", "--disable-background-networking",
                                 "--no-proxy-server", "--disable-sync", "--disable-extensions",
                                 "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                                 *(["--ozone-platform=x11"] if headed else ["--headless=new"]), url],
                                env=env, stdout=log, stderr=log)
        try:
            detail = "no discovery"
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError("Chrome failed to start")
                if discovery(port):
                    try:
                        with Page(port) as tab:
                            detail = (evaluate(tab, "location.protocol"), evaluate(tab, "document.readyState"))
                            if evaluate(tab, "location.href") == url and detail[1] == "complete":
                                break
                    except OSError as err:
                        detail = str(err)
                time.sleep(.2)
            else:
                raise RuntimeError(f"Page did not load ({headed}, {detail})")
            yield
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(15)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    proc.wait(10)
            if display:
                display.terminate()
                display.wait(5)


def evaluate(tab, expr):
    return tab.call("Runtime.evaluate", expression=expr, returnByValue=True)["result"]["value"]


def run(root, site):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{site.server_port}/"
    for i, headed in enumerate((False, True, False)):
        with chrome(root, port, url, headed):
            with Page(port) as tab:
                assert tab.frame().startswith(b"\xff\xd8")
                assert evaluate(tab, "document.querySelector('input').value") == ""
                tab.input({"op": "text", "text": "test"})
                assert evaluate(tab, "document.querySelector('input').value") == "test"
                if not i:
                    evaluate(tab, "localStorage.setItem('flag','ok');document.cookie='flag=ok;Max-Age=3600';true")
                assert evaluate(tab, "localStorage.flag") == "ok"
                assert evaluate(tab, "document.cookie") == "flag=ok"
                print("PASS", "headed" if headed else "headless", "screen, input, cookie, storage", flush=True)


if __name__ == "__main__":
    assert os.geteuid() != 0
    with tempfile.TemporaryDirectory() as tmp, http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site) as site:
        threading.Thread(target=site.serve_forever, daemon=True).start()
        run(Path(tmp), site)
        site.shutdown()
