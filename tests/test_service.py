"""HTTP tests for the service: version stamp and API auth.
Run: python -m unittest discover -s tests"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from daily_report import service


class VersionStampTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), service._Handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _get(self, path: str):
        with urllib.request.urlopen(self.base + path) as r:
            return r.status, r.headers, r.read()

    def test_version_endpoint_is_no_store(self) -> None:
        code, headers, body = self._get("/version.json")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(json.loads(body), {"build": service.BUILD_ID})
        self.assertEqual(len(service.BUILD_ID), 12)

    def test_preview_shell_carries_build_id(self) -> None:
        for path in ("/", "/preview"):
            code, headers, body = self._get(path)
            self.assertEqual(code, 200)
            self.assertEqual(headers["Cache-Control"], "no-cache")
            page = body.decode()
            self.assertIn(f'<meta name="build-id" content="{service.BUILD_ID}">', page)
            self.assertIn('fetch("/version.json"', page)
            self.assertEqual(page.count("</head>"), 1)


TOKEN = "test-token-not-a-secret"


class _Server:
    """A service handler on a random port with a given API token."""

    def __init__(self, token: str | None) -> None:
        handler = type("H", (service._Handler,), {"api_token": token})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def request(self, method: str, path: str, headers: dict | None = None,
                body: bytes | None = None):
        if method == "POST" and body is None:
            body = b"{}"
        req = urllib.request.Request(self.base + path, data=body, method=method,
                                     headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()


class TriggerAuthTest(unittest.TestCase):
    """Security follow-up #239: /trigger used to accept a cookie that GET /
    handed to every visitor, so anyone who could load the page could print."""

    def setUp(self) -> None:
        self.server = _Server(TOKEN)
        self.addCleanup(self.server.close)
        patcher = mock.patch.object(service, "_run_print",
                                    return_value={"status": "ok"})
        self.run_print = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(service, "_run_preview_only",
                                    return_value="<html></html>")
        self.run_preview = patcher.start()
        self.addCleanup(patcher.stop)

    def test_preview_page_sets_no_cookie(self) -> None:
        for path in ("/", "/preview"):
            code, headers, _ = self.server.request("GET", path)
            self.assertEqual(code, 200)
            self.assertIsNone(headers.get("Set-Cookie"), path)

    def test_trigger_without_token_is_refused(self) -> None:
        code, _, body = self.server.request("POST", "/trigger")
        self.assertEqual(code, 401)
        self.assertEqual(json.loads(body)["error"], "missing or invalid bearer token")
        self.run_print.assert_not_called()

    def test_trigger_with_old_session_cookie_is_refused(self) -> None:
        # The exact value the old GET / handed out.
        old = hmac.new(TOKEN.encode(), b"dr_session", hashlib.sha256).hexdigest()
        code, _, _ = self.server.request("POST", "/trigger",
                                         {"Cookie": f"dr_session={old}"})
        self.assertEqual(code, 401)
        self.run_print.assert_not_called()

    def test_trigger_with_wrong_token_is_refused(self) -> None:
        for auth in ("Bearer nope", TOKEN, f"Basic {TOKEN}", f"Bearer {TOKEN}x"):
            code, _, _ = self.server.request("POST", "/trigger",
                                             {"Authorization": auth})
            self.assertEqual(code, 401, auth)
        self.run_print.assert_not_called()

    def test_trigger_with_token_prints(self) -> None:
        code, _, body = self.server.request(
            "POST", "/trigger", {"Authorization": f"Bearer {TOKEN}"},
            json.dumps({"sections": ["weather"]}).encode())
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {"status": "ok"})
        self.run_print.assert_called_once_with(["weather"])

    def test_get_trigger_does_nothing(self) -> None:
        code, _, _ = self.server.request("GET", "/trigger")
        self.assertEqual(code, 404)
        self.run_print.assert_not_called()

    def test_every_post_route_needs_the_token(self) -> None:
        for path in ("/trigger", "/preview", "/render", "/nope"):
            code, _, _ = self.server.request("POST", path)
            self.assertEqual(code, 401, path)
        self.run_print.assert_not_called()
        self.run_preview.assert_not_called()

    def test_post_preview_with_token_works(self) -> None:
        code, _, _ = self.server.request("POST", "/preview",
                                         {"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(code, 200)
        self.run_preview.assert_called_once()

    def test_render_error_keeps_details_in_the_log(self) -> None:
        with mock.patch.object(service.preview, "generate_preview_data",
                               side_effect=RuntimeError("detail-for-the-log")), \
             mock.patch.object(service.traceback, "print_exc") as logged:
            code, _, body = self.server.request("GET", "/render")
        self.assertEqual(code, 500)
        text = body.decode()
        self.assertIn("RuntimeError", text)
        self.assertNotIn("detail-for-the-log", text)
        self.assertNotIn("Traceback", text)
        logged.assert_called_once()

    def test_print_button_sends_bearer_token(self) -> None:
        _, _, body = self.server.request("GET", "/")
        page = body.decode()
        self.assertIn("headers['Authorization'] = 'Bearer ' + token", page)
        self.assertIn("credentials: 'omit'", page)
        self.assertIn('id="token" type="password"', page)


class NoTokenConfiguredTest(unittest.TestCase):
    def test_post_fails_closed_without_configured_token(self) -> None:
        server = _Server(None)
        self.addCleanup(server.close)
        with mock.patch.object(service, "_run_print") as run_print:
            for path in ("/trigger", "/preview"):
                code, _, _ = server.request("POST", path,
                                            {"Authorization": "Bearer "})
                self.assertEqual(code, 503, path)
            run_print.assert_not_called()


if __name__ == "__main__":
    unittest.main()
