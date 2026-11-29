# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""`bits login` across devices: a terminal asks for a group's store token, an admin
approves with a passkey, and only the terminal holding the poll secret gets the
token, once."""

import base64
import hashlib
import json
import time
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from soft_webauthn import SoftWebauthnDevice

from console_backend import audit, config, credentials, main, session, webauthn_rp
from test_cli_sign import ORIGIN, RP_ID, _assertion, _attestation

SEED = hashlib.sha256(b"bits-store test key 1").digest()


class StoreTokenCliTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        path = os.path.join(self.dir, "creds.json")
        main.settings = config.Settings(env={
            "BITS_WEBAUTHN_RP_ID": RP_ID, "BITS_WEBAUTHN_ORIGIN": ORIGIN,
            "BITS_WEBAUTHN_CREDENTIALS": path, "BITS_WEBAUTHN_REQUIRE_UV": "0",
            "BITS_ADMINS_POLICY": "lcg @alice\nlhcb @bob",
            "BITS_STORE_TOKEN_KEY": base64.urlsafe_b64encode(SEED).rstrip(b"=").decode(),
            "BITS_STORE_TOKEN_KID": "console-1", "BITS_STORE_TOKEN_ISSUER": "https://bits.example.org",
            "BITS_STORE_TOKEN_AUDIENCE": "example-site/store"})
        main.credstore = credentials.CredentialStore(path)
        main.cli_store_tokens = session.CliSignStore()
        self.client = TestClient(main.app, follow_redirects=False)
        self.device = SoftWebauthnDevice()
        opts_json, chal = webauthn_rp.registration_options(main.settings, "alice", [])
        main.credstore.add("alice", webauthn_rp.verify_registration(
            main.settings, _attestation(self.device, opts_json), chal))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _request(self, group="lcg"):
        body = {"host": "lxplus9", "user": "alice", **({"group": group} if group else {})}
        r = self.client.post("/store/cli/request", content=json.dumps(body))
        self.assertEqual(r.status_code, 200, r.text)
        self.__dict__.setdefault("codes", {})[r.json()["request_id"]] = r.json()["code"]
        return r.json()

    def _approve(self, rid, assertion=None, code=None):
        if assertion is None:
            assertion = _assertion(self.device, self.client.get("/store/cli/" + rid).json()["publicKey"])
        self.last = assertion
        return self.client.post("/store/cli/%s/approve" % rid, json={
            "assertion": assertion, "code": code or self.codes.get(rid)})

    def _result(self, rid, poll):
        return self.client.post("/store/cli/%s/result" % rid, json={"poll": poll})

    def test_the_approver_types_the_terminals_code(self):
        # NEGATIVE CONTROL: skip the code check and a wrong code gets the token.
        req = self._request()
        rid = req["request_id"]
        for _ in range(2):
            r = self._approve(rid, code="WRONG1")
            self.assertEqual(r.status_code, 403)
            self.assertEqual(self.client.get("/store/cli/" + rid).json()["status"], "pending")
        self.assertEqual(self._approve(rid, code=req["code"].lower()).status_code, 200)
        req, seen = self._request(), []
        with patch.object(audit, "record", lambda kind, **kw: seen.append((kind, kw))):
            for _ in range(3):
                self._approve(req["request_id"], code="WRONG1")
        self.assertEqual(self.client.get("/store/cli/" + req["request_id"]).json()["status"],
                         "refused")                        # a third wrong code ends it
        self.assertEqual([(k, kw["flow"], kw["tries"], kw["refused"]) for k, kw in seen],
                         [("approval_code_wrong", "login", n, n == 3) for n in (1, 2, 3)])
        self.assertNotIn(req["request_id"], json.dumps(seen))   # a fingerprint, not the id

    def test_flow_delivers_the_token_once(self):
        req = self._request()
        rid, poll = req["request_id"], req["poll"]
        self.assertNotEqual(rid, poll)
        self.assertEqual(self._result(rid, poll).json(), {"status": "pending"})
        pend = self.client.get("/store/cli/" + rid).json()
        self.assertEqual((pend["group"], pend["requested_by"]["host"], pend["hours"]),
                         ("lcg", "lxplus9", 24))
        self.assertEqual(pend["seen"]["address"], "testclient")    # V7: not the terminal's word
        self.assertNotIn(req["code"], json.dumps(pend))    # typed by the approver, never shown
        self.assertNotIn("poll", json.dumps(pend))
        self.assertEqual(self._approve(rid).status_code, 200)
        r = self._result(rid, poll)
        self.assertEqual(r.headers.get("cache-control"), "no-store")
        pub = Ed25519PrivateKey.from_private_bytes(SEED).public_key()
        c = jwt.decode(r.json()["token"], pub, algorithms=["EdDSA"],
                       audience="example-site/store", issuer="https://bits.example.org")
        self.assertEqual((c["sub"], c["grp"], c["exp"] - c["iat"]), ("alice", "lcg", 86400))
        self.assertEqual(r.json()["user"], "alice")
        # once: then only the status
        self.assertEqual(self._result(rid, poll).json(), {"status": "delivered"})
        self.assertEqual(self._approve(rid, assertion=self.last).status_code, 400)

    def test_the_link_is_not_the_poll_secret(self):
        req = self._request()
        rid = req["request_id"]
        self.assertEqual(self._approve(rid).status_code, 200)
        for poll in (rid, "", "x" * 43):
            self.assertEqual(self._result(rid, poll).status_code, 404, poll)
        self.assertEqual(self._result(rid, req["poll"]).json()["status"], "approved")

    def test_non_admin_refused_and_final(self):
        req = self._request("lhcb")      # alice does not admin lhcb
        self.assertEqual(self._approve(req["request_id"]).status_code, 403)
        self.assertEqual(self._result(req["request_id"], req["poll"]).json(), {"status": "refused"})
        self.assertEqual(self.client.get("/store/cli/" + req["request_id"]).json()["status"], "refused")

    def test_a_console_session_for_the_terminal(self):
        # With a group: the store token and a session; without: a session only, of any
        # user with a passkey. The session is the CLI's credential to the console.
        # NEGATIVE CONTROL: issue no session and /me refuses the terminal.
        for group in ("lcg", None):
            req, seen = self._request(group), []
            with patch.object(audit, "record", lambda kind, **kw: seen.append((kind, kw))):
                self.assertEqual(self._approve(req["request_id"]).status_code, 200)
            got = self._result(req["request_id"], req["poll"]).json()
            self.assertEqual("token" in got, group is not None)
            login = [kw for k, kw in seen if k == "login"]
            self.assertEqual(login[0]["session"],
                             hashlib.sha256(got["session"].encode()).hexdigest()[:12])
            self.assertGreater(got["session_expires"], time.time() + 8 * 3600 - 60)
            me = self.client.get("/me", headers={"Authorization": "Bearer " + got["session"]})
            self.assertEqual((me.status_code, me.json().get("user")), (200, "alice"))
            # it is the CLI's: no store token minted with it (sessions put with via="cli")
            more = self.client.post("/store/token", json={"group": "lcg"},
                                    headers={"Authorization": "Bearer " + got["session"]})
            self.assertEqual(more.status_code, 403)

    def test_one_address_holds_a_few_requests(self):
        # S7: an address cannot push out everyone else's pending logins.
        # NEGATIVE CONTROL: BITS_CLI_PENDING_PER_ADDRESS=0 and the fifth is taken too.
        post = lambda c, u="alice": c.post("/store/cli/request", content=json.dumps(
            {"group": "lcg", "user": u})).status_code
        for _ in range(4):
            self._request()
        self.assertEqual(post(self.client), 429)
        other = TestClient(main.app, client=("192.0.2.7", 40000))
        self.assertEqual(post(other), 200)
        main.settings.cli_pending_per_address = 0
        self.assertEqual(post(self.client), 200)
        # Only requests still waiting count: one approved, another may be asked.
        main.settings.cli_pending_per_address = 4
        for e in list(main.cli_store_tokens._store.values())[:2]:
            e["status"] = "delivered"
        self.assertEqual(post(self.client), 200)

    def test_a_shared_address_holds_a_few_requests_of_each_user(self):
        # R1: other users of a login node still get theirs, up to the node's ceiling.
        # NEGATIVE CONTROL: count all of the address's requests and bob's is 429.
        post = lambda u: self.client.post("/store/cli/request", content=json.dumps(
            {"group": "lcg", "user": u})).status_code
        self.assertEqual([post("alice") for _ in range(5)], [200] * 4 + [429])
        self.assertEqual(post("bob"), 200)
        stores = (main.cli_store_tokens, main.cli_preapprovals, main.cli_signs)
        self.assertTrue(all(s._max > 8 * 8 for s in stores))            # 8 addresses fill none
        with self.assertRaises(ValueError):
            config.Settings(env={"BITS_CLI_PENDING_PER_HOST": "9"})
        main.settings.cli_pending_per_host = 6
        self.assertEqual([post("carol"), post("dave")], [200, 429])
        main.settings.cli_pending_per_host = 0
        self.assertEqual(post("dave"), 200)

    def test_requests_arriving_together_are_counted_at_the_put(self):
        # The cap is checked again after the body is read: requests that came in
        # meanwhile count. NEGATIVE CONTROL: drop the second check and this is 200.
        self.addCleanup(setattr, main, "cli_signs", main.cli_signs)
        main.cli_signs = session.CliSignStore()
        real = main._read_capped

        async def meanwhile(request, maxb):
            for i in range(4):           # four other requests from this address, while it is read
                main.cli_signs.put("other-%d" % i, {"addr": "testclient", "status": "pending"})
            return await real(request, maxb)
        with patch.object(main, "_read_capped", meanwhile):
            r = self.client.post("/sign/cli/request", content=json.dumps(
                {"architecture": "a", "packages": [{"package": "A", "hash": "h", "group": "lcg"}]}))
        self.assertEqual(r.status_code, 429, r.text)

    def test_bad_requests(self):
        for body in ({"group": "LCG"}, {"group": "a/b"}, [], "x"):
            self.assertEqual(self.client.post("/store/cli/request", content=json.dumps(body)).status_code,
                             400, body)
        req = self._request()
        self.assertEqual(self.client.post("/store/cli/%s/result" % req["request_id"],
                                          content=b"{}").status_code, 400)
        self.assertEqual(self.client.get("/store/cli/nope").status_code, 404)

    def test_not_configured(self):
        main.settings = config.Settings(env={"BITS_ADMINS_POLICY": "lcg @alice"})
        self.assertEqual(self.client.post("/store/cli/request",
                                          content=json.dumps({"group": "lcg"})).status_code, 503)


if __name__ == "__main__":
    unittest.main()
