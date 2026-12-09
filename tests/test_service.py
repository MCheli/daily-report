"""HTTP tests for the service's version stamp. Run: python -m unittest discover -s tests"""
from __future__ import annotations

import json
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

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


if __name__ == "__main__":
    unittest.main()
