# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The backend signs no CI or console build (the orchestrator does); bits sign's
route goes too once the orchestrator owns the set (M8b)."""

import unittest

from fastapi.testclient import TestClient

from console_backend import config, main


class SignRetiredTest(unittest.TestCase):
    def setUp(self):
        self.old = main.settings
        self.addCleanup(setattr, main, "settings", self.old)
        self.client = TestClient(main.app, follow_redirects=False)

    def test_the_backends_own_signing_is_gone(self):
        # NEGATIVE CONTROL: leave /sign out of RETIRED_SIGN_ROUTES and it is a 404.
        main.settings = config.Settings(env={})
        for path in ("/sign", "/sign/request", "/sign/approve", "/sign/preapproved?build_id=1"):
            self.assertEqual(self.client.post(path).status_code, 410, path)
        # S7: it told anyone whether a user administers an approved build's groups.
        self.assertEqual(self.client.get("/preapproval/rel-0123456789ab?certifier=x").status_code, 410)
        self.assertNotEqual(self.client.post("/sign/cli/request").status_code, 410)

    def test_bits_sign_is_gone_once_the_orchestrator_owns_the_set(self):
        main.settings = config.Settings(env={"BITS_ORCH_OWNS_SET": "1"})
        for method, path in (("post", "/sign/cli/request"), ("get", "/sign/cli/x/result")):
            self.assertEqual(getattr(self.client, method)(path).status_code, 410, path)
        self.assertNotEqual(self.client.get("/healthz").status_code, 410)
