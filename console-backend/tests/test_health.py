# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""B1 skeleton tests: health endpoint + bits wiring."""

import unittest

from fastapi.testclient import TestClient

from console_backend.main import app


class TestHealth(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_healthz_ok(self):
        r = self.client.get("/healthz")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "ok")
        # bits must import in the test env (backend reuses it in B2/B3).
        self.assertTrue(body["bits"])
        self.assertNotIn("bits_helpers", body)
        self.assertIn("sign_proxy_configured", body)

    def test_index_serves_pwa(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("manifest signing", r.text)
        self.assertIn("navigator.credentials", self.client.get("/index.js").text)

    def test_the_pages_run_no_inline_script(self):
        for path, script in (("/", "/index.js"), ("/approve", "/approve.js")):
            page, js = self.client.get(path), self.client.get(script)
            self.assertEqual((page.status_code, js.status_code), (200, 200))
            for r in (page, js):
                self.assertIn("script-src 'self';", r.headers["content-security-policy"])
                self.assertIn("frame-ancestors 'none'", r.headers["content-security-policy"])
                self.assertEqual(r.headers["x-content-type-options"], "nosniff")
            self.assertTrue(js.headers["content-type"].startswith("application/javascript"))
            self.assertIn('<script src="%s">' % script[1:], page.text)
            self.assertNotRegex(page.text, r"<script>|\son[a-z]+=")       # nothing the policy blocks

    def test_no_secret_in_health(self):
        # The health response must never leak the gate token or key material.
        text = self.client.get("/healthz").text.lower()
        self.assertNotIn("token", text)
        self.assertNotIn("secret", text)


if __name__ == "__main__":
    unittest.main()
