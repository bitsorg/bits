# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""GET /store-admin/<view>: bits-store's admin API for overall admins, each request
with a minute's admin token; bits-store's own answers passed on, its refusals 502."""

import base64
import hashlib
import json
import unittest
from unittest import mock

import jwt
import requests
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from console_backend import audit, config, main, store_admin
from bearer_sessions import BearerSessions

USER_SEED = hashlib.sha256(b"bits-store test key 1").digest()
ADMIN_SEED = hashlib.sha256(b"bits-store test admin key").digest()   # bits-store's vectors' admin-1
b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
ENV = {"GITLAB_API_URL": "https://gl/api/v4", "BITS_ADMINS_POLICY": "lcg @alice\n* @carol",
       "BITS_STORE_TOKEN_KEY": b64(USER_SEED), "BITS_STORE_TOKEN_KID": "console-1",
       "BITS_STORE_TOKEN_ISSUER": "https://bits.example.org", "BITS_STORE_TOKEN_AUDIENCE": "example-site/store",
       "BITS_STORE_ADMIN_URL": "http://bits-store:8099", "BITS_STORE_ADMIN_TOKEN_KEY": b64(ADMIN_SEED),
       "BITS_STORE_ADMIN_TOKEN_KID": "admin-1"}


class Answer:
    def __init__(self, code, body, text=""):
        self.status_code, self.body, self.text = code, body, text

    def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


def _configure(**over):
    main.settings = config.Settings(env={k: v for k, v in dict(ENV, **over).items() if v is not None})
    main.sessions = BearerSessions()


class StoreAdminTest(unittest.TestCase):
    def setUp(self):
        _configure()
        self.client = TestClient(main.app)
        self.calls = []
        self.answer = Answer(200, {"volumes": []})

        def fake_get(session, url, params=None, headers=None, timeout=None, allow_redirects=True):
            self.calls.append((url, params, headers, allow_redirects, session.trust_env))
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer(url) if callable(self.answer) else self.answer
        p = mock.patch.object(requests.Session, "get", fake_get)
        p.start()
        self.addCleanup(p.stop)

        def fake_put(session, url, data=None, headers=None, timeout=None, allow_redirects=True):
            self.calls.append((url, data, headers, allow_redirects, session.trust_env))
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer
        q = mock.patch.object(requests.Session, "put", fake_put)
        q.start()
        self.addCleanup(q.stop)
        self.audited = []
        a = mock.patch.object(audit, "record", lambda kind, **kw: self.audited.append((kind, kw)))
        a.start()
        s = mock.patch.object(main, "stepped_up", lambda *a: None)   # the passkey's step: test_stepup.py
        s.start()
        self.addCleanup(s.stop)
        self.addCleanup(a.stop)

    def get(self, user, path):
        return self.client.get(path, headers={"Authorization": "Bearer %s" % user} if user else {})

    def test_an_overall_admin_sees_the_store(self):
        r = self.get("carol", "/store-admin/objects?binding=%2Fstore&q=ROOT")
        self.assertEqual((r.status_code, r.json(), r.headers.get("cache-control")), (200, {"volumes": []}, "no-store"))
        url, params, headers, redirects, trust_env = self.calls[0]
        self.assertEqual((url, params), ("http://bits-store:8099/_admin/objects", [("binding", "/store"), ("q", "ROOT")]))
        self.assertFalse(redirects or trust_env)                 # no redirects, no proxy from the environment
        self.assertEqual(self.audited[-1][1]["view"], "objects")
        tok = headers["Authorization"].removeprefix("Bearer ")
        pub = Ed25519PrivateKey.from_private_bytes(ADMIN_SEED).public_key()
        c = jwt.decode(tok, pub, algorithms=["EdDSA"], audience="example-site/store", issuer="https://bits.example.org")
        self.assertEqual((c["sub"], c["exp"] - c["iat"], c["cap"]), ("admin:carol", 60, [{"m": "GET", "p": "/_admin/**"}]))
        self.assertEqual(jwt.get_unverified_header(tok)["kid"], "admin-1")

    def test_the_git_and_fills_views(self):
        for path, view, params in (("/store-admin/git", "git", []),
                                   ("/store-admin/fills?since=2026-11-01", "fills", [("since", "2026-11-01")])):
            self.assertEqual(self.get("carol", path).status_code, 200)
            url, got, *_ = self.calls[-1]
            self.assertEqual((url, got), ("http://bits-store:8099/_admin/" + view, params))

    def test_refused(self):
        for user, path, code in ((None, "/store-admin/summary", 401), ("alice", "/store-admin/access", 403),
                                 ("bob", "/store-admin/summary", 403), ("carol", "/store-admin/upload", 404),
                                 ("carol", "/store-admin/objects?q=" + "x" * 3000, 400),
                                 ("carol", "/store-admin/objects?q=%zz", 400), ("carol", "/store-admin/objects?q=%ff", 400)):
            self.assertEqual(self.get(user, path).status_code, code, (user, path))
        self.assertEqual(self.calls, [])                         # bits-store never asked
        self.assertIn(("store_admin_denied", {"user": "alice", "view": "access", "principal": "human"}), self.audited)
        self.assertEqual(main.store_admin.params("q=%C3%A9"), [("q", "\u00e9")])
        for bad in ("q=\u00e9", "q=%ff", "q=%z"):
            with self.assertRaises(ValueError, msg=bad):
                main.store_admin.params(bad)
        self.get("carol", "/store-admin/objects?q=%41%2Fb&kept=")
        self.assertEqual(self.calls[-1][1], [("q", "A/b"), ("kept", "")])
        _configure(BITS_STORE_ADMIN_URL=None)
        self.assertEqual(self.get("carol", "/store-admin/summary").status_code, 503)

    # A community admin (alice, of lcg): summary, objects, object and withdrawn, cut to
    # lcg's folder of the gated bindings. bits-store answers here with others' too.
    ACCESS = {"bindings": [{"prefix": "/store", "key_prefix": "TARS", "format": "tarballs", "public": True},
                           {"prefix": "/restricted", "key_prefix": "RESTRICTED/", "format": "tarballs",
                            "public": False, "gate": "group"}]}

    def store(self, answers):
        self.answer = lambda url: answers[url.rsplit("/_admin/", 1)[1]]

    def token(self, call):
        pub = Ed25519PrivateKey.from_private_bytes(ADMIN_SEED).public_key()
        c = jwt.decode(call[2]["Authorization"].removeprefix("Bearer "), pub, algorithms=["EdDSA"],
                       audience="example-site/store", issuer="https://bits.example.org")
        return c["sub"], c["exp"] - c["iat"], c["cap"]

    def test_a_community_admin_sees_their_folders(self):
        lcg, atlas = "RESTRICTED/lcg/x86_64-el9/store/ab/abc/a.tar.gz", "RESTRICTED/atlas/x86_64-el9/store/cd/cde/b.tar.gz"
        tally = lambda name, n: {"name": name, "objects": n, "bytes": 10 * n}
        self.store({"summary": Answer(200, {"at": "t", "reads_since": None, "index_errors": 2, "volumes": [
            {"volume": "s3", "where": "https://s3/b", "indexed": True, "listed": "t", "drift": {"missing": 1},
             "objects": 99, "bytes": 990, "bindings": [
                 {"prefix": "/store", "key_prefix": "TARS", "format": "tarballs", "public": True, "objects": 9,
                  "bytes": 90, "read_lately": 1, "by": [tally("x86_64-el9", 9)], "certified": tally("", 1)},
                 {"prefix": "/restricted", "key_prefix": "RESTRICTED", "format": "tarballs", "gate": "group",
                  "objects": 9, "bytes": 90, "read_lately": 4, "by": [tally("atlas/x86_64-el9", 5),
                                                                      tally("lcg/x86_64-el9", 3), tally("lcg/aarch64", 1)]}]},
            {"volume": "src", "indexed": True, "bindings": [{"prefix": "/sources", "format": "sources", "objects": 7}]}]}),
            "access": Answer(200, self.ACCESS),
            "objects": Answer(200, {"objects": [{"key": lcg}, {"key": atlas}], "next": lcg}),
            "object": Answer(200, {"key": lcg, "group": "lcg"}),
            "withdrawn": Answer(200, {"withdrawn": [
                {"binding": "/restricted", "sha256": "sha256:1", "key": lcg}, {"binding": "/restricted", "sha256": "sha256:2", "key": atlas},
                {"binding": "/restricted", "sha256": "sha256:3"}, {"binding": "/store", "sha256": "sha256:4", "key": "TARS/lcg/x"},
                {"binding": ["/restricted"], "key": lcg}, "x"]})})
        r = self.get("alice", "/store-admin/summary")
        self.assertEqual((r.status_code, r.json()), (200, {"at": "t", "reads_since": None, "volumes": [
            {"volume": "s3", "indexed": True, "listed": "t", "objects": 4, "bytes": 40, "bindings": [
                {"prefix": "/restricted", "key_prefix": "RESTRICTED", "format": "tarballs", "public": None, "gate": "group",
                 "objects": 4, "bytes": 40, "by": [tally("lcg/x86_64-el9", 3), tally("lcg/aarch64", 1)]}]}]}))
        self.assertEqual([c[0].rsplit("/", 1)[1] for c in self.calls], ["summary"])      # no access view asked
        self.assertEqual(self.token(self.calls[0]), ("admin:alice", 60, [{"m": "GET", "p": "/_admin/summary"}]))
        self.assertEqual([self.audited[-1][0]] + [self.audited[-1][1][k] for k in ("view", "communities", "asks")],
                         ["store_token", "summary", "lcg", "/_admin/summary"])
        r = self.get("alice", "/store-admin/objects?binding=%2Frestricted&under=lcg%2Fx86_64-el9&q=a")
        self.assertEqual((r.status_code, r.json()), (200, {"objects": [{"key": lcg}], "next": lcg}))
        (access, *_), (objects, params, *_) = self.calls[-2:]
        self.assertEqual((access, objects, params), ("http://bits-store:8099/_admin/access", "http://bits-store:8099/_admin/objects",
                                                     [("binding", "/restricted"), ("under", "lcg/x86_64-el9"), ("q", "a")]))
        self.assertEqual([self.token(c)[2] for c in self.calls[-2:]],
                         [[{"m": "GET", "p": "/_admin/access"}], [{"m": "GET", "p": "/_admin/objects"}]])
        self.assertEqual(self.get("alice", "/store-admin/objects?binding=%2Frestricted&under=lcg").status_code, 200)
        r = self.get("alice", "/store-admin/object?binding=%2Frestricted&key=" + lcg)
        self.assertEqual((r.status_code, r.json()), (200, {"key": lcg, "group": "lcg"}))
        r = self.get("alice", "/store-admin/withdrawn")
        self.assertEqual((r.status_code, r.json()), (200, {"withdrawn": [{"binding": "/restricted", "sha256": "sha256:1", "key": lcg}]}))
        self.assertEqual(self.get("carol", "/store-admin/withdrawn").json()["withdrawn"][1]["key"], atlas)  # control: all of it
        self.assertEqual(self.get("carol", "/store-admin/summary").json()["volumes"][0]["where"], "https://s3/b")
        self.assertNotIn("communities", self.audited[-1][1])                          # an overall admin's, as before
        self.assertEqual(self.store_answer_error(), (400, {"error": "under"}))
        me = {u: self.get(u, "/me").json()["store_views"] for u in ("alice", "bob", "carol")}
        self.assertEqual(me, {"alice": ["summary", "objects", "object", "withdrawn"], "bob": [],
                              "carol": list(store_admin.VIEWS)})
        _configure(BITS_STORE_ADMIN_URL=None)                                          # no store: no page
        self.assertEqual(self.get("alice", "/me").json()["store_views"], [])
        _configure(BITS_ADMINS_POLICY="LCG @alice\nbad/name @alice\n* @carol")          # its folder: lower case
        self.store({"access": Answer(200, self.ACCESS), "objects": Answer(200, {"objects": [], "next": ""})})
        self.assertEqual(self.get("alice", "/store-admin/objects?binding=%2Frestricted&under=lcg").status_code, 200)
        self.assertEqual(self.get("alice", "/store-admin/objects?binding=%2Frestricted&under=bad%2Fname").status_code, 403)

    def test_which_bindings_are_gated(self):
        # a gated tarballs binding with its own key prefix: not empty, holding no other's
        b = lambda prefix, kp, **kw: dict(prefix=prefix, key_prefix=kp, format="tarballs", gate="group", **kw)
        access = {"bindings": [b("/r", "R/"), b("/empty", ""), b("/outer", "X"), b("/inner", "X/lcg"),
                               dict(b("/src", "S"), format="sources"), dict(b("/open", "O"), gate=""), "x", {"prefix": 1}]}
        self.assertEqual(store_admin.gated(access), {"/r": "R", "/inner": "X/lcg"})
        self.assertEqual(store_admin.folders({"/r": "R"}, "/r", ["lcg", "cms"]), ("R/lcg/", "R/cms/"))
        self.assertEqual(store_admin.folders({"/r": "R"}, "/store", ["lcg"]), ())

    def store_answer_error(self):
        self.store({"access": Answer(200, self.ACCESS), "objects": Answer(400, {"error": "under"})})
        r = self.get("alice", "/store-admin/objects?binding=%2Frestricted&under=lcg")   # bits-store's refusal passed on
        return r.status_code, r.json()

    def test_a_community_admin_is_refused_the_rest(self):
        self.store({"access": Answer(200, self.ACCESS)})
        for view in ("access", "gc", "gc/files", "gc/log", "problems", "git", "fills"):
            self.assertEqual(self.get("alice", "/store-admin/" + view).status_code, 403, view)
        self.assertEqual(self.get("bob", "/store-admin/summary").status_code, 403)       # no community
        self.assertEqual(self.calls, [])
        for path, code in (("objects?binding=%2Frestricted", 403), ("objects?binding=%2Frestricted&under=atlas", 403),
                           ("objects?binding=%2Frestricted&under=lcgx", 403), ("objects?binding=%2Fstore&under=lcg", 403),
                           ("objects?binding=%2Fnone&under=lcg", 403), ("objects?under=lcg", 403),
                           ("objects?binding=%2Frestricted&under=lcg&binding=%2Fstore", 400),
                           ("objects?binding=%2Frestricted&under=lcg&under=atlas", 400), ("objects?binding=%2Frestricted&under=LCG", 403),
                           ("object?binding=%2Frestricted&key=RESTRICTED/lcg/x&key=RESTRICTED/atlas/x", 400),
                           ("object?binding=%2Frestricted&key=RESTRICTED/atlas/x", 403),
                           ("object?binding=%2Frestricted&key=RESTRICTED/lcgx/x", 403),
                           ("object?binding=%2Frestricted&key=lcg/x", 403), ("object?binding=%2Fstore&key=TARS/lcg/x", 403)):
            self.assertEqual(self.get("alice", "/store-admin/" + path).status_code, code, path)
        self.assertEqual({c[0].rsplit("/", 1)[1] for c in self.calls}, {"access"})     # only which are gated asked
        self.assertIn(("store_admin_denied", {"user": "alice", "view": "object", "principal": "human",
                                              "why": "key: in your community's folder"}), self.audited)
        self.store({"access": Answer(404, {"error": "not found"})})                    # gates unknown: the store's fault
        for path in ("objects?binding=%2Frestricted&under=lcg", "withdrawn"):
            self.assertEqual(self.get("alice", "/store-admin/" + path).status_code, 502, path)
        self.answer = requests.ConnectionError("down")
        self.assertEqual(self.get("alice", "/store-admin/objects?binding=%2Frestricted&under=lcg").status_code, 502)
        self.assertEqual(self.put("alice", "/store-admin/withdraw", b'{"binding": "/restricted"}').status_code, 403)

    def test_the_stores_answers(self):
        self.answer = Answer(400, {"error": "limit"})
        r = self.get("carol", "/store-admin/objects?limit=0")
        self.assertEqual((r.status_code, r.json()), (400, {"error": "limit"}))
        for answer in (Answer(401, {"error": "x"}), Answer(403, {"error": "x"}), Answer(500, ValueError()),
                       Answer(200, ValueError()), Answer(200, [1]), requests.ConnectionError("down")):
            self.answer = answer
            self.assertEqual(self.get("carol", "/store-admin/summary").status_code, 502, answer)
        self.answer = Answer(404, ValueError())                  # bits-store's plain 404
        self.assertEqual(self.get("carol", "/store-admin/object?key=x").status_code, 404)

    def put(self, user, path, body):
        return self.client.put(path, content=body, headers={"Authorization": "Bearer %s" % user} if user else {})

    def test_an_overall_admin_acts_on_the_store(self):
        body = b'{"binding": "/restricted", "sha256": "sha256:ab", "why": "a licence"}'
        self.answer = Answer(200, {"added": True})
        r = self.put("carol", "/store-admin/withdraw", body)
        self.assertEqual((r.status_code, r.json(), r.headers.get("cache-control")), (200, {"added": True}, "no-store"))
        url, data, headers, redirects, trust_env = self.calls[-1]
        self.assertEqual((url, data, headers["Content-Type"]), ("http://bits-store:8099/_admin/withdraw", body, "application/json"))
        self.assertFalse(redirects or trust_env)
        tok = headers["Authorization"].removeprefix("Bearer ")
        pub = Ed25519PrivateKey.from_private_bytes(ADMIN_SEED).public_key()
        c = jwt.decode(tok, pub, algorithms=["EdDSA"], audience="example-site/store", issuer="https://bits.example.org")
        self.assertEqual((c["sub"], c["exp"] - c["iat"], c["cap"]), ("admin:carol", 60, [{"m": "PUT", "p": "/_admin/withdraw"}]))
        self.assertEqual(self.audited[-1], ("store_admin_action", {"user": "carol", "action": "withdraw", "code": 200,
                                            "principal": "human", "binding": "/restricted", "sha256": "sha256:ab",
                                            "why": "a licence"}))
        # a collection: its plan accepted, its apply refused by bits-store, both passed on and audited
        self.answer = Answer(202, {"id": "x"})
        self.assertEqual(self.put("carol", "/store-admin/gc/plan", b'{"grace":"168h"}').status_code, 202)
        self.assertEqual(self.calls[-1][:2], ("http://bits-store:8099/_admin/gc/plan", b'{"grace":"168h"}'))  # as sent
        self.assertEqual((self.audited[-1][1]["id"], self.audited[-1][1]["grace"]), ("x", "168h"))
        self.answer = Answer(400, {"error": "why"})
        r = self.put("carol", "/store-admin/withdraw", b'{"why": ""}')
        self.assertEqual((r.status_code, r.json()), (400, {"error": "why"}))
        self.answer = Answer(404, ValueError())                  # bits-store's plain 404
        self.assertEqual(self.put("carol", "/store-admin/lift", b"{}").json(), {"error": "not found"})
        self.answer = Answer(409, {"error": "applied already"})
        r = self.put("carol", "/store-admin/gc/apply", b'{"id": "x", "files": 3}')
        self.assertEqual((r.status_code, r.json()), (409, {"error": "applied already"}))
        self.assertEqual(self.audited[-1][1]["code"], 409)
        self.assertEqual((self.audited[-1][1]["id"], self.audited[-1][1]["files"]), ("x", "3"))
        for answer in (Answer(401, {"error": "x"}), Answer(500, ValueError()), requests.ConnectionError("down")):
            self.answer = answer
            self.assertEqual(self.put("carol", "/store-admin/delete", b"{}").status_code, 502, answer)
            self.assertEqual(self.audited[-1][1]["code"], 502)

    def test_an_action_is_an_event_of_the_audit_chain_first(self):
        # S8: its token, with what it is for, is chained before bits-store is asked;
        # a read of a view is not. NEGATIVE CONTROL: no chain, no event.
        import os
        import shutil
        import tempfile
        from console_backend.orch import db, events
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "orch.db")
        conn = db.connect(path)
        db.migrate(conn)
        self.addCleanup(conn.close)
        _configure(BITS_ORCH_DB=path)
        self.answer = Answer(200, {"added": True})
        self.assertEqual(self.put("carol", "/store-admin/withdraw", b'{"binding": "/r", "why": "x"}').status_code, 200)
        self.assertEqual(self.get("carol", "/store-admin/objects?binding=%2Fstore").status_code, 200)
        chained = [e for e in events.since(conn) if e["kind"] == "store.token"]
        self.assertEqual([(e["actor"]["id"], e["payload"]["action"], e["payload"]["binding"]) for e in chained],
                         [("carol", "withdraw", "/r")])
        _configure(BITS_ORCH_DB=os.path.join(d, "gone.db"))
        n = len(self.calls)
        self.assertEqual(self.put("carol", "/store-admin/withdraw", b'{"binding": "/r"}').status_code, 503)
        self.assertEqual(len(self.calls), n)                      # bits-store not asked

    def test_actions_refused(self):
        n = len(self.calls)
        for user, path, body, code in ((None, "/store-admin/withdraw", b"{}", 401), ("alice", "/store-admin/withdraw", b"{}", 403),
                                       ("carol", "/store-admin/summary", b"{}", 404), ("carol", "/store-admin/gc", b"{}", 404),
                                       ("carol", "/store-admin/withdraw", b"[1]", 400), ("carol", "/store-admin/withdraw", b"{", 400),
                                       ("carol", "/store-admin/withdraw", b"{}" + b" " * 5000, 413)):
            self.assertEqual(self.put(user, path, body).status_code, code, (user, path, body[:9]))
        self.assertEqual(len(self.calls), n)                     # bits-store never asked
        self.assertIn(("store_admin_denied", {"user": "alice", "action": "withdraw", "principal": "human"}), self.audited)
        # what bits-store's decoder would read otherwise than the audit: a key in other case, twice
        for body in (b'{"why": "benign", "WHY": "real"}', b'{"key": "a", "key": "b"}', b'{"\xc5\xbfha256": "x"}'):
            self.assertEqual(self.put("carol", "/store-admin/delete", body).status_code, 400, body)
        self.assertEqual(len(self.calls), n)
        self.assertEqual(self.get("carol", "/store-admin/withdraw").status_code, 404)   # actions are PUTs

    def test_a_collections_log(self):
        self.answer = Answer(200, ValueError(), text="applied by admin:carol\ndeleted: x\n")
        r = self.get("carol", "/store-admin/gc/log?id=x")
        self.assertEqual((r.status_code, r.text, r.headers["content-type"].split(";")[0]),
                         (200, "applied by admin:carol\ndeleted: x\n", "text/plain"))
        self.assertEqual(self.calls[-1][0], "http://bits-store:8099/_admin/gc/log")

    def test_signed_by_the_security_proxy(self):
        from bits_helpers.trust import signatures as trust
        key, seen = Ed25519PrivateKey.from_private_bytes(ADMIN_SEED), []

        def call(settings, fn, data, route=None, prefix=None, agent_socket=None, host=None):
            seen.append((route, prefix, agent_socket, host))
            return trust.sign_bytes(data, key)
        _configure(BITS_STORE_ADMIN_TOKEN_KEY="", BITS_STORE_ADMIN_TOKEN_SIGN_ROUTE="bits-store-admin-token-sign",
                   BITS_STORE_TOKEN_SIGN_SOCKET="/run/store-token-signer/agent.sock",
                   BITS_STORE_TOKEN_SIGN_HOST="store-token-signer")
        with mock.patch.object(main.signproxy, "call", call):
            r = self.get("carol", "/store-admin/summary")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(seen, [("bits-store-admin-token-sign", "/sign/store-admin",
                                 "/run/store-token-signer/agent.sock", "store-token-signer")])
        tok = self.calls[-1][2]["Authorization"].removeprefix("Bearer ")
        jwt.decode(tok, key.public_key(), algorithms=["EdDSA"], audience="example-site/store",
                   issuer="https://bits.example.org")

    def test_the_orchestrator_says_what_it_wrote(self):
        self.answer = Answer(200, {"keys": {"M/a.json": "changed"}})
        store_admin.written(main.settings, "b", ["M/a.json", "M/a.json.sig"])
        url, data, headers, redirects, trust_env = self.calls[-1]
        self.assertEqual((url, json.loads(data)), ("http://bits-store:8099/_admin/written",
                                                   {"bucket": "b", "keys": ["M/a.json", "M/a.json.sig"]}))
        self.assertFalse(redirects or trust_env)
        pub = Ed25519PrivateKey.from_private_bytes(ADMIN_SEED).public_key()
        c = jwt.decode(headers["Authorization"].removeprefix("Bearer "), pub, algorithms=["EdDSA"],
                       audience="example-site/store", issuer="https://bits.example.org")
        self.assertEqual((c["sub"], c["cap"]), ("admin:bits-orchestrator", [{"m": "PUT", "p": "/_admin/written"}]))
        for answer in (Answer(404, ValueError()), Answer(500, ValueError()), requests.ConnectionError("down")):
            self.answer = answer                                 # an older store, or none answering
            with self.assertLogs("bits_orchestrator.store_admin", "WARNING"):
                store_admin.written(main.settings, "b", ["M/a.json"])
        n = len(self.calls)
        store_admin.written(config.Settings(env=dict(ENV, BITS_STORE_ADMIN_URL="")), "b", ["M/a.json"])
        self.assertEqual(len(self.calls), n)                     # no store: nothing asked
        self.assertEqual(self.put("carol", "/store-admin/written", b'{"bucket": "b", "keys": ["x"]}').status_code, 404)

    def test_settings(self):
        for over in ({"BITS_STORE_ADMIN_URL": "ftp://bits-store"}, {"BITS_STORE_ADMIN_URL": "http://bits-store:8099/x"},
                     {"BITS_STORE_ADMIN_URL": "http://u@bits-store:8099"}, {"BITS_STORE_ADMIN_TOKEN_KID": "console-1"},
                     {"BITS_STORE_ADMIN_TOKEN_KID": "builds-1", "BITS_STORE_BUILD_TOKEN_KID": "builds-1"}):
            with self.assertRaises(ValueError, msg=over):
                config.Settings(env=dict(ENV, **over))
        for off in ("BITS_STORE_ADMIN_TOKEN_KEY", "BITS_STORE_ADMIN_TOKEN_KID", "BITS_STORE_ADMIN_URL"):
            self.assertFalse(config.Settings(env=dict(ENV, **{off: ""})).store_admin_configured(), off)
        self.assertTrue(config.Settings(env=ENV).store_admin_configured())
        self.assertTrue(config.Settings(env=dict(ENV, BITS_STORE_ADMIN_TOKEN_KEY="",
                                                 BITS_STORE_ADMIN_TOKEN_SIGN_ROUTE="r")).store_admin_configured())


if __name__ == "__main__":
    unittest.main()
