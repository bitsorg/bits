# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""GET /preapproval/{build_id}: is a build pre-approved, and would a certifier be
accepted (yes/no only, no approver identity, no credential)."""

import unittest

from fastapi.testclient import TestClient

from console_backend import config, main, session

CLI_BID = "rel-0123456789ab"


class PreapprovalStatusTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, main, "settings", main.settings)
        self.addCleanup(setattr, main, "preapprovals", main.preapprovals)
        main.settings = config.Settings(env={"GITLAB_API_URL": "https://gitlab.example/api/v4",
                                             "BITS_ADMINS_POLICY": "lcg @alice"})
        main.preapprovals = session.PreapprovalStore()
        self.client = TestClient(main.app, follow_redirects=False)

    def _put(self, build_id, status="approved", via=None):
        main.preapprovals.put(build_id, dict({"groups": ["lcg"], "user": "alice", "status": status,
                                              "challenge": b"x"}, **({"via": via} if via else {})))

    def test_lookup(self):
        self._put(CLI_BID, via="cli")
        get = lambda q: self.client.get("/preapproval/" + q).json()
        self.assertEqual(get(CLI_BID + "?certifier=alice"),
                         {"build_id": CLI_BID, "status": "approved", "via": "cli",
                          "groups": ["lcg"], "certifier_ok": True})
        self.assertFalse(get(CLI_BID + "?certifier=mallory")["certifier_ok"])
        self.assertFalse(get(CLI_BID)["certifier_ok"])          # no certifier given
        self.assertNotIn("user", get(CLI_BID + "?certifier=alice"))
        self.assertEqual(get("rel-ffffffffffff")["status"], "none")
        self._put("p1", status="pending")                       # pending is not approved
        self.assertEqual(get("p1")["status"], "none")
        self.assertEqual(self.client.get("/preapproval/bad%20id").status_code, 400)


if __name__ == "__main__":
    unittest.main()
