# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Step-up: a passkey touch for one request that empties or stops a build host, or
removes from the store (H1, SA1): /stepup/request, /stepup/approve, X-Bits-Stepup."""

import hashlib
import os
import shutil
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient
from soft_webauthn import SoftWebauthnDevice

from console_backend import config, credentials, main, webauthn_rp
from console_backend.orch import db
from bearer_sessions import BearerSessions
import test_preapprove as tp


class StepUpTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        for name in ("settings", "credstore", "sessions"):
            self.addCleanup(setattr, main, name, getattr(main, name))
        path = os.path.join(self.dir, "orch.db")
        conn = db.connect(path)
        db.migrate(conn)
        conn.close()
        main.settings = config.Settings(env={
            "GITLAB_API_URL": "https://gl/api/v4", "BITS_ADMINS_POLICY": "lcg @alice\n* @carol\n* @dave",
            "BITS_ORCH_DB": path, "BITS_WEBAUTHN_RP_ID": tp.RP_ID, "BITS_WEBAUTHN_ORIGIN": tp.ORIGIN,
            "BITS_WEBAUTHN_REQUIRE_UV": "0", "BITS_WEBAUTHN_CREDENTIALS": os.path.join(self.dir, "creds.json")})
        main.credstore = credentials.CredentialStore(main.settings.credentials_path)
        main.sessions = BearerSessions()
        self.client = TestClient(main.app)
        self.devices = {}
        for user in ("carol", "dave"):
            self.devices[user] = SoftWebauthnDevice()
            opts, chal = webauthn_rp.registration_options(main.settings, user, [])
            main.credstore.add(user, webauthn_rp.verify_registration(
                main.settings, tp._attestation(self.devices[user], opts), chal))

    def _h(self, user, grant=None):
        h = {"Authorization": "Bearer " + user}
        return dict(h, **{main.STEPUP_HEADER: grant}) if grant else h

    def grant(self, user, what, device=None):
        r = self.client.post("/stepup/request", headers=self._h(user), json={"what": what})
        self.assertEqual(r.status_code, 200, r.text)
        asr = tp._assertion(device or self.devices[user], r.json()["publicKey"])
        return self.client.post("/stepup/approve", headers=self._h(user),
                                json={"request_id": r.json()["request_id"], "assertion": asr})

    def test_a_host_prune_needs_a_touch_for_exactly_it(self):
        body = {"kind": "host.prune", "params": {"host": "a", "min_free_gb": 100}}
        act = lambda grant=None, b=body: self.client.post("/ops/actions", headers=self._h("carol", grant), json=b)
        self.assertEqual(act().status_code, 428)                                # a session alone: no
        other = self.grant("carol", {"action": "host.prune", "params": {"host": "b", "min_free_gb": 100}})
        self.assertEqual(act(other.json()["grant"]).status_code, 428)          # another host's
        daves = self.grant("dave", {"action": "host.prune", "params": body["params"]})
        self.assertEqual(act(daves.json()["grant"]).status_code, 428)          # another admin's
        g = self.grant("carol", {"action": "host.prune", "params": body["params"]}).json()["grant"]
        self.assertEqual(act(g).status_code, 201)
        self.assertEqual(act(g).status_code, 428)                              # used once
        self.assertEqual(self.client.post("/ops/actions", headers=self._h("carol"), json={
            "kind": "host.resume", "params": {"host": "a"}}).status_code, 201)  # not removing: no touch

    def test_a_wrong_answer_gives_no_grant(self):
        what = {"action": "host.pause", "params": {"host": "a"}}
        self.assertEqual(self.grant("carol", what, device=self.devices["dave"]).status_code, 400)
        ask = lambda: self.client.post("/stepup/request", headers=self._h("carol"), json={"what": what}).json()
        one, two = ask(), ask()
        answer = tp._assertion(self.devices["carol"], two["publicKey"])        # her key, the other challenge
        approve = lambda user, req: self.client.post("/stepup/approve", headers=self._h(user), json={
            "request_id": req["request_id"], "assertion": answer})
        self.assertEqual(approve("carol", one).status_code, 403)               # the signature is checked
        self.assertEqual(approve("carol", one).status_code, 400)               # and the request used up
        self.assertEqual(approve("dave", two).status_code, 400)                # not his request
        for _ in range(main.STEPUP_PENDING):                                   # 4 waiting at most
            ask()
        self.assertEqual(self.client.post("/stepup/request", headers=self._h("carol"),
                                          json={"what": what}).status_code, 429)
        r = self.client.post("/stepup/request", headers=self._h("alice"), json={"what": what})
        self.assertEqual(r.status_code, 403)                                    # not an overall admin
        self.assertEqual(self.client.post("/stepup/request", json={"what": what}).status_code, 401)
        self.assertEqual(self.client.post("/stepup/request", headers=self._h("carol"),
                                          json={"what": "x"}).status_code, 400)

    def test_a_store_delete_needs_a_touch_for_its_body(self):
        main.settings.store_admin_url = "http://bits-store:8099"
        body = b'{"binding": "/store", "sha256": "sha256:ab"}'
        with mock.patch.object(main.settings, "store_admin_configured", lambda: True), \
                mock.patch.object(main, "_sign_store_token", lambda *a, **k: {"token": "t"}), \
                mock.patch.object(main.store_admin, "put", lambda *a: (200, {"deleted": 1})):
            put = lambda grant=None, b=body: self.client.put("/store-admin/delete", content=b,
                                                             headers=self._h("carol", grant))
            self.assertEqual(put().status_code, 428)
            g = self.grant("carol", {"store": "delete", "body_sha256": hashlib.sha256(body).hexdigest()})
            self.assertEqual(put(g.json()["grant"], b'{"binding": "/store", "sha256": "sha256:cd"}').status_code,
                             428)                                               # another body
            g = self.grant("carol", {"store": "delete", "body_sha256": hashlib.sha256(body).hexdigest()})
            self.assertEqual(put(g.json()["grant"]).status_code, 200)
            self.assertEqual(self.client.put("/store-admin/withdraw", content=b'{"why": "x"}',
                                             headers=self._h("carol")).status_code, 200)   # no touch
            # a bulk delete: one touch for its bodies, each once
            bodies = [b'{"binding": "/store", "key": "k%d"}' % i for i in range(3)]
            g = self.grant("carol", {"store": "delete", "bodies": [hashlib.sha256(x).hexdigest() for x in bodies[:2]]})
            g = g.json()["grant"]
            self.assertEqual([put(g, x).status_code for x in (bodies[0], bodies[2], bodies[1], bodies[0])],
                             [200, 428, 200, 428])


if __name__ == "__main__":
    unittest.main()
