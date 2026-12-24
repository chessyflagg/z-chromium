"""Exercise notification wire formats only on loopback with disposable credentials."""
from contextlib import contextmanager
import email
from email.policy import default
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import secrets
import socketserver
import ssl
import tempfile
import threading
import unittest
from unittest.mock import patch

import endlesschrome as app
from service_ops import DEFAULTS, onebot, smtp
from test_gateway import temporary_certificate


@contextmanager
def serving(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
        thread.start()
        try:
            yield server.server_address[1]
        finally:
            server.shutdown()
            thread.join(2)


class NotificationTests(unittest.TestCase):
    def test_origin(self):
        self.assertEqual(app.site_origin('https://user:pass@page.test:443/secret?k=private#text'),
                         'https://page.test:443')
        for url in ['chrome://settings', 'file:///tmp/test', 'https://invalid:99999/', None]:
            self.assertEqual(app.site_origin(url), '页面地址不可用')

    def test_onebot_private_and_group(self):
        seen = []
        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                seen.append((self.path, self.headers['Authorization'],
                             json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"retcode":0}')

        token = secrets.token_urlsafe()
        with serving(HTTPServer(('127.0.0.1', 0), Receiver)) as port:
            cfg = dict(DEFAULTS, ONEBOT_API_URL=f'http://127.0.0.1:{port}/bot',
                       ONEBOT_TARGET_ID='32', ONEBOT_ADMIN_ID='12', ONEBOT_ACCESS_TOKEN=token,
                       ONEBOT_AT_ADMIN='true')
            onebot(cfg, 'test')
            onebot(dict(cfg, ONEBOT_TARGET_TYPE='group'), 'test')
        self.assertEqual([r[0] for r in seen], ['/bot/send_private_msg', '/bot/send_group_msg'])
        self.assertTrue(all(r[1] == 'Bearer '+token for r in seen))
        self.assertEqual(seen[0][2]['user_id'], 32)
        self.assertEqual(seen[0][2]['message'], [{'type':'text','data':{'text':'test'}}])
        self.assertEqual(seen[1][2]['group_id'], 32)
        self.assertEqual(seen[1][2]['message'][0], {'type':'at','data':{'qq':'12'}})
        self.assertNotIn(token, str([r[2] for r in seen]))

    def test_smtp_tls_and_starttls(self):
        received = []
        class Mail(socketserver.BaseRequestHandler):
            def handle(self):
                conn = self.request
                conn.settimeout(5)
                if self.server.implicit:
                    conn = context.wrap_socket(conn, server_side=True)
                conn.sendall(b'220 test ESMTP\r\n')
                try:
                    while True:
                        with conn.makefile('rb') as stream:
                            while line := stream.readline(4096):
                                verb = line.partition(b' ')[0].strip().upper()
                                if verb == b'EHLO':
                                    conn.sendall(b'250-test\r\n250 STARTTLS\r\n')
                                elif verb == b'STARTTLS':
                                    conn.sendall(b'220 ready\r\n')
                                    break
                                elif verb == b'DATA':
                                    conn.sendall(b'354 go\r\n')
                                    data = bytearray()
                                    while line := stream.readline(4096):
                                        if line == b'.\r\n':
                                            break
                                        data += line
                                    received.append((conn.version(),email.message_from_bytes(bytes(data),policy=default)))
                                    conn.sendall(b'250 ok\r\n')
                                elif verb == b'QUIT':
                                    conn.sendall(b'221 bye\r\n')
                                    return
                                else:
                                    conn.sendall(b'250 ok\r\n')
                            else:
                                return
                        conn = context.wrap_socket(conn, server_side=True)
                finally:
                    conn.close()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            temporary_certificate(root)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(root/'tls/cdp.crt',root/'tls/cdp.key')
            client = ssl.create_default_context(cafile=str(root/'tls/cdp.crt'))
            for mode in ('tls','starttls'):
                server = socketserver.TCPServer(('127.0.0.1',0), Mail)
                server.implicit = mode == 'tls'
                with serving(server) as port, patch('service_ops.ssl.create_default_context',return_value=client):
                    smtp(dict(DEFAULTS, SMTP_HOST='127.0.0.1', SMTP_PORT=str(port), SMTP_TLS=mode,
                              SMTP_FROM='from@example.test', SMTP_TO='to@example.test'), '接管测试')
        self.assertEqual(len(received), 2)
        for version, msg in received:
            self.assertIn(version, ('TLSv1.2', 'TLSv1.3'))
            self.assertEqual(str(msg['To']), 'to@example.test')
            self.assertEqual(msg.get_content().strip(), '接管测试')
