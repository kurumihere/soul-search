import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs

import requests

from soul_search.bot import Bot
from soul_search.http_client import Client
from soul_search.soulseek import Soulseek, SoulseekOffline


class HttpTests(unittest.TestCase):
    def setUp(self):
        requests_seen = self.requests_seen = []
        responses = self.responses = {}
        pause = self.pause = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def handle_request(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                requests_seen.append((self.command, self.path, body))
                code, payload = responses.get((self.command, self.path), (404, {}))
                if self.path == "/slow":
                    pause.wait(2)
                self.send_response(code)
                self.end_headers()
                if payload is not None and self.path != "/slow":
                    self.wfile.write(json.dumps(payload).encode())

            do_GET = do_POST = do_DELETE = do_PUT = handle_request

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(pause.set)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def test_search_reads_responses_and_deletes_search(self):
        for result in ([], [{"username": "peer", "files": []}]):
            self.responses.update(
                {
                    ("GET", "/server"): (200, {"isLoggedIn": True}),
                    ("POST", "/searches"): (200, {"id": "abc", "endedAt": "now"}),
                    ("GET", "/searches/abc/responses"): (200, result),
                    ("DELETE", "/searches/abc"): (204, None),
                }
            )
            self.assertEqual(Soulseek(self.url).search_responses("Тест"), result)
            self.assertEqual(json.loads(self.requests_seen[-4][2])["searchText"], "Тест")
            self.assertEqual(self.requests_seen[-1][:2], ("DELETE", "/searches/abc"))

    def test_offline_skips_search(self):
        self.responses["GET", "/server"] = 200, {"isLoggedIn": False}
        with self.assertRaises(SoulseekOffline):
            Soulseek(self.url).search_responses("Track")
        self.assertEqual(len(self.requests_seen), 1)

    def test_reconnect_put_then_status_poll(self):
        self.responses["GET", "/server"] = 200, {"isLoggedIn": False}
        self.responses["PUT", "/server"] = 204, None

        def connected(_):
            self.responses["GET", "/server"] = 200, {"isLoggedIn": True}

        with patch("soul_search.soulseek.time.sleep", side_effect=connected):
            self.assertTrue(Soulseek(self.url).reconnect())
        self.assertEqual([method for method, _, _ in self.requests_seen], ["GET", "PUT", "GET"])

    def test_failed_response_fetch_still_removes_remote_search(self):
        self.responses.update(
            {
                ("GET", "/server"): (200, {"isLoggedIn": True}),
                ("POST", "/searches"): (200, {"id": "test", "endedAt": "now"}),
                ("GET", "/searches/test/responses"): (503, {}),
                ("DELETE", "/searches/test"): (204, None),
            }
        )
        with self.assertRaises(requests.HTTPError):
            Soulseek(self.url).search_responses("test")
        self.assertEqual(self.requests_seen[-1][:2], ("DELETE", "/searches/test"))

    def test_telegram_rate_limit_and_invalid_request_preserve_status(self):
        app = Bot.__new__(Bot)
        app.telegram = Client(self.url)
        for status in (400, 429):
            self.responses["POST", "/sendMessage"] = status, {"ok": False}
            with self.assertRaises(requests.HTTPError) as error:
                app.send(11, "ё & +")
            self.assertEqual(error.exception.response.status_code, status)
            self.assertEqual(parse_qs(self.requests_seen[-1][2].decode())["text"], ["ё & +"])

    def test_a_stalled_chat_does_not_block_another(self):
        client = Client(self.url)
        self.responses["GET", "/server"] = 200, {"isLoggedIn": True}
        with ThreadPoolExecutor(max_workers=2) as pool:
            slow = pool.submit(client.json, "GET", "/slow", timeout=0.25)
            fast = pool.submit(client.json, "GET", "/server", timeout=1)
            self.assertTrue(fast.result()["isLoggedIn"])
            with self.assertRaises(requests.Timeout):
                slow.result()
