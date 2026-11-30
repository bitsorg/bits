# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Auth tests: the backend identifies a caller from the backend session it sends as
the bearer, never from a GitLab token, and CORS allows the configured Pages frontend
origin.
"""

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from bearer_sessions import BearerSessions
from console_backend import config, main, session

FRONT = "https://bits-console.web.cern.ch"


def _configure(identity_ok=True):
    main.settings = config.Settings(env={
        "GITLAB_API_URL": "https://gitlab.example/api/v4",
        "BITS_ADMINS_POLICY": "* @root\nlcg @alice",
        "BITS_FRONTEND_ORIGIN": FRONT,
    })
    # Test double: the bearer IS a session of the user it names. When identity_ok
    # is False, no bearer is a session (an unknown or expired one).
    main.sessions = BearerSessions() if identity_ok else session.SessionStore()


class TestBearerAuth(unittest.TestCase):
    def setUp(self):
        _configure()
        self.client = TestClient(main.app, follow_redirects=False)

    def _bearer(self, user):
        return {"Authorization": "Bearer %s" % user}

    def test_me_requires_a_bearer(self):
        self.assertEqual(self.client.get("/me").status_code, 401)

    def test_me_with_valid_bearer(self):
        r = self.client.get("/me", headers=self._bearer("alice"))
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["user"], "alice")
        self.assertEqual(body["admin_groups"], ["lcg"])
        self.assertFalse(body["overall_admin"])

    def test_me_names_the_communities_one_develops(self):
        main.settings.developer_policy_source = "lcg @dave\ncms @dave"
        body = self.client.get("/me", headers=self._bearer("dave")).json()
        self.assertEqual((body["admin_groups"], body["developer_groups"]), ([], ["cms", "lcg"]))

    def test_me_overall_admin(self):
        r = self.client.get("/me", headers=self._bearer("root"))
        self.assertTrue(r.json()["overall_admin"])

    def test_invalid_token_is_401(self):
        _configure(identity_ok=False)
        self.assertEqual(
            self.client.get("/me", headers=self._bearer("whoever")).status_code, 401)

    def test_a_gitlab_token_is_not_taken(self):
        # NEGATIVE CONTROL: put back the GitLab fallback in _current and this is 200.
        main.sessions = session.SessionStore()
        with patch.object(main.identity, "verify_gitlab_token", lambda *a, **k: "alice"):
            self.assertEqual(self.client.get("/me", headers=self._bearer("glpat-x")).status_code,
                             401)

    def test_malformed_authorization_header_401(self):
        self.assertEqual(
            self.client.get("/me", headers={"Authorization": "Basic x"}).status_code, 401)

    def test_no_access_token_stored_or_returned(self):
        # /me must not echo the bearer back to the caller anywhere.
        r = self.client.get("/me", headers=self._bearer("alice"))
        self.assertNotIn("Authorization", r.text)


class TestCORS(unittest.TestCase):
    def setUp(self):
        _configure()
        self.client = TestClient(main.app, follow_redirects=False)

    def test_preflight_from_frontend_is_allowed(self):
        r = self.client.options("/preapprove/request", headers={
            "Origin": FRONT,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization"})
        self.assertEqual(r.status_code, 204)
        self.assertEqual(r.headers.get("access-control-allow-origin"), FRONT)
        self.assertIn("Authorization", r.headers.get("access-control-allow-headers", ""))

    def test_response_carries_allow_origin_for_frontend(self):
        r = self.client.get("/me", headers={
            "Origin": FRONT, "Authorization": "Bearer alice"})
        self.assertEqual(r.headers.get("access-control-allow-origin"), FRONT)

    def test_other_origin_gets_no_allow_header(self):
        r = self.client.get("/me", headers={
            "Origin": "https://evil.example", "Authorization": "Bearer alice"})
        self.assertIsNone(r.headers.get("access-control-allow-origin"))


class TestLifetimes(unittest.TestCase):
    def test_session_and_store_token_last_12_hours_by_default(self):
        s = config.Settings(env={})
        self.assertEqual((s.cli_session_ttl, s.store_token_ttl), (12 * 3600, 12 * 3600))
        self.assertEqual(s.store_cli_token_ttl, 24 * 3600)


if __name__ == "__main__":
    unittest.main()
