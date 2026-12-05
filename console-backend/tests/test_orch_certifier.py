# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""M8a: the worker certifies, signs and writes builds itself."""

import hashlib
import base64
import json
import os
import tempfile
from unittest.mock import patch

from bits_helpers import errors
from bits_helpers.trust import signatures as trust
from console_backend import config
from console_backend.orch import actions, certified, certifier, db, events
from bearer_sessions import BearerSessions

from test_orch_replay import FakeConsole, FakeS3
from test_orch_shadow import SETTINGS, _Base, _bom, _pkg


class FakeWriter:
    def __init__(self, fail=None):
        self.puts, self.fail = [], fail

    def put_object(self, Bucket, Key, Body, ContentType=None):
        if self.fail:
            e, self.fail = self.fail, None
            raise e
        self.puts.append((Key, Body))


class Deps:
    def __init__(self, test):
        self.t = test
        self.conn, self.settings = test.conn, test.settings
        self.sign = lambda body: trust.sign_bytes(body, trust.load_private_key(test.key))
        self.writer, self.probe, self.key_id = test.writer, test.probe, test.kid

    def reader(self):
        return self.t.console

    def store(self):
        return (self.t.s3, "bucket")


class CertifierBase(_Base):
    def setUp(self):
        super().setUp()
        self.settings = config.Settings(env=dict(
            SETTINGS, BITS_ADMINS_POLICY="lcg @alice\n* @carol", BITS_ORCH_CERTIFY="1",
            BITS_ORCH_MANIFESTS_PROJECT="buncic/bits-manifests"))
        self.s3, self.console, self.writer = FakeS3(), FakeConsole(), FakeWriter()
        self.kid = next(iter(self.trusted))
        p = patch.object(trust, "load_trusted_keys", lambda dirs=None: self.trusted)
        p.start()
        self.addCleanup(p.stop)
        self.bom = _bom("b2", "el9", ("q", "h2"))            # source_pipeline_id 7
        self.store = {("el9", "h2"): "sh2"}
        self.s3.docs["MANIFESTS/b2/host-1.el9.json"] = dict(self.bom)
        # The set, imported from bits-manifests at aaaa000 (version 1).
        empty = tempfile.mkdtemp(dir=self.dir)
        os.makedirs(os.path.join(empty, "manifests"))
        certified.apply_tree(self.conn, os.path.join(empty, "manifests"), 4, "aaaa000")
        now = db.now_ms()
        self.conn.execute("INSERT INTO kv (key, value) VALUES ('certify.since', ?)", (str(now - 1),))
        self.conn.execute(
            "INSERT INTO pipelines (id, is_build, community, sha, variables, outcome,"
            " first_seen_ms) VALUES (7, 1, 'lcg', 'c0ffee', ?, 'success', ?)",
            (json.dumps({"COMMUNITY": "LCG", "CERTIFY": "true"}), now))
        self.conn.execute("INSERT INTO builds (pipeline_id, build_id, bom_keys, recorded_ms)"
                          " VALUES (7, 'b2', '[\"MANIFESTS/b2/host-1.el9.json\"]', ?)", (now,))
        self.deps = Deps(self)

    def approve(self, user="alice", subject="7", **kw):
        now = db.now_ms()
        cur = self.conn.execute(
            "INSERT INTO approvals (kind, subject, groups, approver, created_ms, expires_ms,"
            " revoked_ms) VALUES ('preapproval', ?, '[\"lcg\"]', ?, ?, ?, ?)",
            (subject, user, kw.get("created", now - 1000), kw.get("expires", now + 3600_000),
             kw.get("revoked")))
        return cur.lastrowid

    def certify(self):
        certifier.trigger(self.conn, self.settings, self.console)
        return actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})

    def rows(self):
        return {r["arch"]: r for r in self.conn.execute(
            "SELECT * FROM certify_runs WHERE pipeline_id = 7 AND build_id = 'b2'")}


class CertifierTest(CertifierBase):
    def test_a_preapproved_build_is_certified_signed_and_written(self):
        self.approve()
        self.assertEqual(self.certify(), 1)
        rows = self.rows()
        self.assertEqual({a: r["state"] for a, r in rows.items()}, {"*": "signed", "el9": "signed"})
        keys = [k for k, _b in self.writer.puts]
        self.assertEqual(keys, ["CANARY/common-manifest-el9.json",
                                "CANARY/common-manifest-el9.json.sig"])        # .json first
        body, sig = self.writer.puts[0][1], json.loads(self.writer.puts[1][1])
        self.assertEqual(trust.verify_bytes(body, sig, self.trusted), self.kid)
        m = json.loads(body)
        self.assertEqual((m["certified_by"], [p["hash"] for p in m["packages"]]), (["alice"], ["h2"]))
        self.assertIn("expires", m)                       # the CI's 30 days, by default
        self.assertNotIn("source_commit", m)
        a = self.conn.execute("SELECT * FROM actions WHERE kind = 'certify'").fetchone()
        self.assertEqual((a["state"], a["approved_by_id"], a["requested_by_kind"]),
                         ("done", "alice", "worker"))
        self.assertIn("certify.signed", self.kinds())

    def test_the_store_is_told_of_the_manifest_written(self):
        told, put = [], self.writer.put_object

        def no_sig(Bucket, Key, Body, ContentType=None):
            if Key.endswith(".sig"):
                raise OSError("down")
            return put(Bucket, Key, Body, ContentType)
        self.writer.put_object = no_sig
        self.approve()
        keys = ["CANARY/common-manifest-el9.json", "CANARY/common-manifest-el9.json.sig"]
        with patch.object(certifier.store_admin, "written",
                          lambda st, b, keys: told.append((b, keys, len(self.writer.puts)))):
            self.certify()                                      # half written: told all the same
            self.writer.put_object = put
            self.conn.execute("UPDATE actions SET not_before_ms = 0")
            actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        self.assertEqual(told, [("bucket", keys, 1), ("bucket", keys, 3)])   # after the puts

    def test_with_the_queue_only_a_build_it_started_is_certified(self):
        self.settings.orch_queue = True
        self.approve()
        certifier.trigger(self.conn, self.settings, self.console)              # started in GitLab
        self.assertIn("not started by the console", self.rows()["*"]["reason"])
        self.assertEqual(self.rows()["*"]["state"], "refused")
        self.conn.execute("DELETE FROM certify_runs")
        self.conn.execute(
            "INSERT INTO build_queue (batch, community, requested_by, ref, name, variables, digest,"
            " target, certify, state, pipeline_id, created_ms, updated_ms) VALUES ('b', 'lcg', 'alice',"
            " 'main', 'q', '[]', 'd', 'bits-build-x86_64', 1, 'dispatched', 7, 0, 0)")
        self.assertEqual(self.certify(), 1)                                     # the queue's
        self.assertEqual(self.rows()["*"]["state"], "signed")

    def test_a_build_in_the_store_is_certified_while_its_pipeline_runs(self):
        self.conn.execute("UPDATE pipelines SET outcome = 'running'")    # publishing to CVMFS
        self.approve()
        self.assertEqual(self.certify(), 1)
        self.assertEqual(self.rows()["*"]["state"], "signed")
        self.conn.execute("DELETE FROM certify_runs")
        self.conn.execute("DELETE FROM actions")
        self.conn.execute("UPDATE pipelines SET outcome = 'canceled'")   # not taken up then
        certifier.trigger(self.conn, self.settings, self.console)
        self.assertEqual(self.rows(), {})

    def test_a_build_whose_pipeline_failed_after_handing_it_over_is_certified(self):
        # The job hands the build over, then its publish is refused and the pipeline
        # fails at once: taken up all the same, within the day a build waits.
        self.conn.execute("UPDATE pipelines SET outcome = 'failed'")
        certifier.trigger(self.conn, self.settings, self.console)
        self.assertEqual(self.rows()["*"]["state"], "waiting")            # no pre-approval yet
        self.approve()
        self.assertEqual(self.certify(), 1)
        self.assertEqual(self.rows()["*"]["state"], "signed")
        # One recorded before that day: left alone (not refused at once), unless a
        # pre-approval of its pipeline is in force (a Retry asked for one).
        for t in ("certify_runs", "actions", "approvals"):
            self.conn.execute("DELETE FROM %s" % t)
        self.conn.execute("UPDATE builds SET recorded_ms = recorded_ms - 2 * 86400000")
        self.conn.execute("UPDATE kv SET value = '0' WHERE key = 'certify.since'")
        certifier.trigger(self.conn, self.settings, self.console)
        self.assertEqual(self.rows(), {})
        self.approve()
        self.assertEqual(self.certify(), 1)
        self.assertEqual(self.rows()["*"]["state"], "signed")

    def test_a_waiting_build_is_refused_in_the_end_whatever_its_pipeline_did(self):
        self.conn.execute("UPDATE pipelines SET outcome = 'running'")
        certifier.trigger(self.conn, self.settings, self.console)
        self.assertEqual(self.rows()["*"]["state"], "waiting")
        self.conn.execute("UPDATE pipelines SET outcome = 'failed'")     # its CVMFS publish
        self.conn.execute("UPDATE builds SET recorded_ms = recorded_ms - 2 * 86400000")
        self.conn.execute("UPDATE kv SET value = '0' WHERE key = 'certify.since'")
        certifier.trigger(self.conn, self.settings, self.console)
        self.assertEqual(self.rows()["*"]["state"], "refused")

    def test_nobody_approves_a_certification_in_the_console(self):
        with self.assertRaises(actions.ActionError):
            actions.request(self.conn, certifier.KIND, {"pipeline": "7", "build_id": "b2"},
                            events.Actor("person", "carol"), "lcg", True)
        # No pre-approval: the build waits, and no action exists to approve.
        certifier.trigger(self.conn, self.settings, self.console)
        self.assertEqual(self.rows()["*"]["state"], "waiting")
        self.assertIsNone(self.conn.execute("SELECT 1 FROM actions").fetchone())
        self.approve()
        certifier.trigger(self.conn, self.settings, self.console)
        a = self.conn.execute("SELECT * FROM actions").fetchone()
        self.assertEqual(a["state"], "approved")
        self.conn.execute("UPDATE actions SET state = 'proposed'")      # even if it were
        with self.assertRaises(actions.ActionError):
            actions.approve(self.conn, a["id"], events.Actor("person", "carol"), True)
        certifier.trigger(self.conn, self.settings, self.console)        # no second action
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM actions").fetchone()[0], 1)

    def test_a_build_waits_a_day_for_its_preapproval(self):
        self.conn.execute("UPDATE builds SET recorded_ms = recorded_ms - 2 * 86400000")
        self.conn.execute("UPDATE kv SET value = '0' WHERE key = 'certify.since'")
        certifier.trigger(self.conn, self.settings, self.console)
        row = self.rows()["*"]
        self.assertEqual((row["state"], row["reason"]),
                         ("refused", "no console pre-approval of pipeline 7"))

    def test_what_is_not_certified(self):
        self.conn.execute("UPDATE pipelines SET variables = ?",
                          (json.dumps({"COMMUNITY": "LCG"}),))
        certifier.trigger(self.conn, self.settings, self.console)
        self.assertEqual(self.rows()["*"]["state"], "skipped")
        self.conn.execute("DELETE FROM certify_runs")
        self.conn.execute("UPDATE pipelines SET variables = ?",
                          (json.dumps({"COMMUNITY": "LCG", "CERTIFY": "true"}),))
        self.console.files[("communities/LCG/ui-config.yaml", "c0ffee")] = \
            b"certify_manifests_remote: https://gitlab.cern.ch/other/manifests\n"
        self.approve()
        certifier.trigger(self.conn, self.settings, self.console)
        self.assertIn("other/manifests", self.rows()["*"]["reason"])
        off = config.Settings(env=dict(SETTINGS))
        self.assertEqual(certifier.trigger(self.conn, off, self.console), 0)

    def test_the_canary_prefix_stays_out_of_the_production_manifests(self):
        bad = config.Settings(env=dict(SETTINGS, BITS_ORCH_CERTIFY="1",
                                       BITS_ORCH_CANARY_PREFIX="MANIFESTS/canary"))
        with self.assertRaises(RuntimeError):
            certifier.trigger(self.conn, bad, self.console)

    def test_a_rerun_signs_the_same_bytes(self):
        self.approve()
        self.writer.fail = OSError("store writer gone")
        self.certify()
        a = self.conn.execute("SELECT * FROM actions").fetchone()
        self.assertEqual(a["state"], "approved")                       # Retry: backing off
        first = bytes(self.rows()["el9"]["manifest"])
        self.conn.execute("UPDATE actions SET not_before_ms = 0")
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        self.assertEqual(self.rows()["el9"]["state"], "signed")
        self.assertEqual(self.writer.puts[0][1], first)                # computed once

    def test_refusals(self):
        cases = [
            (lambda: self.approve("bob"), "bob (who pre-approved pipeline 7) is not an admin"),
            (lambda: (self.approve(), self.s3.docs.__setitem__(
                "MANIFESTS/b2/host-1.el9.json", dict(self.bom, source_pipeline_id=9))),
             "is of pipeline 9, not 7"),
        ]
        for setup, why in cases:
            with self.subTest(why=why):
                for t in ("certify_runs", "actions", "approvals"):
                    self.conn.execute("DELETE FROM %s" % t)
                self.s3.docs["MANIFESTS/b2/host-1.el9.json"] = dict(self.bom)
                setup()
                self.certify()
                self.assertEqual(self.rows()["*"]["state"], "refused")
                self.assertIn(why, self.rows()["*"]["reason"])
                self.assertEqual(self.writer.puts, [])
        with patch.object(trust, "load_key_policy", lambda dirs=None: None):
            for t in ("certify_runs", "actions", "approvals"):
                self.conn.execute("DELETE FROM %s" % t)
            self.s3.docs["MANIFESTS/b2/host-1.el9.json"] = dict(self.bom)
            self.approve()
            self.certify()
        self.assertIn("fails closed", self.rows()["*"]["reason"])

    def test_an_unreadable_key_policy_refuses_the_run(self):
        with patch.object(trust, "load_key_policy", side_effect=errors.Refused("key policy /k/key-policy.json cannot be read: bad")):
            self.approve()
            self.certify()
        self.assertEqual(self.rows()["*"]["state"], "refused")
        self.assertIn("cannot be read", self.rows()["*"]["reason"])
        self.assertEqual(self.writer.puts, [])

    def test_a_revoked_approval_stops_the_run(self):
        aid = self.approve()
        certifier.trigger(self.conn, self.settings, self.console)
        self.conn.execute("UPDATE approvals SET revoked_ms = ? WHERE id = ?", (db.now_ms(), aid))
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        self.assertEqual(self.rows()["*"]["state"], "refused")
        self.assertEqual(self.writer.puts, [])

    def test_the_daily_limit_pauses_certifying(self):
        self.settings.orch_certify_daily_signs = 0
        self.approve()
        with self.assertRaises(RuntimeError):
            certifier.trigger(self.conn, self.settings, self.console)

    def test_a_rerun_after_the_approval_is_revoked_signs_nothing(self):
        aid = self.approve()
        self.writer.fail = OSError("store writer gone")
        self.certify()                                                  # computed, signed
        self.assertEqual(self.rows()["el9"]["state"], "signing")
        self.assertIsNotNone(self.rows()["el9"]["signature"])           # kept at once
        self.conn.execute("UPDATE approvals SET revoked_ms = ? WHERE id = ?", (db.now_ms(), aid))
        self.conn.execute("UPDATE actions SET not_before_ms = 0")
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        rows = self.rows()
        self.assertEqual((rows["*"]["state"], rows["el9"]["state"]), ("refused", "refused"))
        self.assertIsNone(rows["el9"]["manifest"])
        self.assertEqual(self.writer.puts, [])

    def test_a_retried_write_reuses_the_signature(self):
        self.approve()
        signed = []
        sign = self.deps.sign
        self.deps.sign = lambda body: signed.append(1) or sign(body)
        self.writer.fail = OSError("store writer gone")
        self.certify()
        self.conn.execute("UPDATE actions SET not_before_ms = 0")
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        self.assertEqual((len(signed), self.rows()["el9"]["state"]), (1, "signed"))

    def test_the_daily_limit_defers_a_run_without_counting_an_attempt(self):
        self.approve()
        certifier.trigger(self.conn, self.settings, self.console)
        self.settings.orch_certify_daily_signs = 0
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        a = self.conn.execute("SELECT * FROM actions").fetchone()
        self.assertEqual((a["state"], a["attempts"]), ("approved", 0))
        self.assertGreater(a["not_before_ms"], db.now_ms() + 3000_000)
        self.assertNotIn("*", {k for k, r in self.rows().items() if r["state"] == "refused"})
        self.assertIn("action.deferred", self.kinds())

    def test_nothing_is_signed_while_the_outside_copy_is_not_in_step(self):
        self.approve()
        self.settings.orch_audit_url = "http://audit-log:8443"
        signed = []
        sign = self.deps.sign
        self.deps.sign = lambda body: signed.append(1) or sign(body)
        self.certify()                                   # never checked yet
        a = self.conn.execute("SELECT * FROM actions").fetchone()
        self.assertEqual((a["state"], a["attempts"], signed), ("approved", 0, []))
        self.assertEqual(self.rows()["el9"]["state"], "signing")
        self.conn.execute("INSERT INTO kv (key, value) VALUES ('outside.head', ?)",
                          (json.dumps({"seq": 1, "hash": "x", "ms": db.now_ms()}),))
        self.conn.execute("UPDATE actions SET not_before_ms = 0")
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        self.assertEqual((len(signed), self.rows()["el9"]["state"]), (1, "signed"))

    def test_each_architectures_manifests_are_numbered(self):
        self.approve()
        self.certify()
        m = json.loads(self.writer.puts[0][1])
        self.assertEqual((m["sequence"], m["issuer"]), (1, "bits-orchestrator/bucket"))
        self.assertEqual(self.rows()["el9"]["sequence"], 1)
        store = self.deps.store()
        self.assertEqual(certifier.next_sequence(self.conn, self.settings, store, "el9"), 2)
        self.assertEqual(certifier.next_sequence(self.conn, self.settings, store, "el10"), 1)
        # A restored database continues after the one in the store.
        self.s3.docs["CANARY/common-manifest-el9.json"] = {"sequence": 41}
        self.assertEqual(certifier.next_sequence(self.conn, self.settings, store, "el9"), 42)

    def test_the_limit_counts_signatures_not_updates(self):
        self.approve()
        self.certify()
        self.assertEqual(certifier.signed_today(self.conn), 1)
        self.conn.execute("UPDATE certify_runs SET updated_ms = ?", (db.now_ms(),))
        self.assertEqual(certifier.signed_today(self.conn), 1)

    def test_an_existing_action_keeps_its_approval(self):
        first = self.approve()
        certifier.trigger(self.conn, self.settings, self.console)
        self.conn.execute("UPDATE certify_runs SET state = 'waiting'")      # looked at again
        second = self.approve()
        certifier.trigger(self.conn, self.settings, self.console)
        rows = self.conn.execute("SELECT approval_id FROM actions").fetchall()
        self.assertEqual([r["approval_id"] for r in rows], [first])
        self.assertNotEqual(first, second)

    def test_an_architecture_is_a_plain_name(self):
        self.approve()
        bad = dict(self.bom, effective_architecture="el9/../../../../tmp/zz",
                   packages=[dict(p, effective_architecture="el9/../../../../tmp/zz")
                             for p in self.bom["packages"]])
        self.s3.docs["MANIFESTS/b2/host-1.el9.json"] = bad
        self.certify()
        self.assertIn("not a plain name", self.rows()["*"]["reason"])
        self.assertEqual(self.writer.puts, [])

    def test_gitlab_failing_refuses_no_build(self):
        from console_backend import forge_ops
        self.approve()
        raw = self.console.file_raw
        self.console.file_raw = lambda *a, **k: (_ for _ in ()).throw(forge_ops.ForgeError(401, "x"))
        with self.assertRaises(forge_ops.ForgeError):                  # the step fails
            certifier.trigger(self.conn, self.settings, self.console)
        self.assertEqual(self.rows(), {})
        self.console.file_raw = lambda *a, **k: (_ for _ in ()).throw(forge_ops.ForgeError(404, "x"))
        certifier.trigger(self.conn, self.settings, self.console)
        self.assertEqual(self.rows()["*"]["state"], "waiting")         # looked at again
        self.assertIn("404", self.rows()["*"]["reason"])
        self.console.file_raw = raw
        self.assertEqual(self.certify(), 1)
        self.assertEqual(self.rows()["*"]["state"], "signed")

    def test_a_preapproved_build_is_not_hidden_by_waiting_ones(self):
        now = db.now_ms()
        self.conn.execute("UPDATE kv SET value = '0' WHERE key = 'certify.since'")
        self.conn.execute(
            "INSERT INTO pipelines (id, is_build, community, sha, variables, outcome,"
            " first_seen_ms) VALUES (8, 1, 'lcg', 'c0ffee', ?, 'success', ?)",
            (json.dumps({"COMMUNITY": "LCG", "CERTIFY": "true"}), now))
        for i in range(3):                                 # older, never pre-approved
            self.conn.execute("INSERT INTO builds (pipeline_id, build_id, bom_keys, recorded_ms)"
                              " VALUES (8, ?, '[]', ?)", ("a%d" % i, now - 1000 + i))
        with patch.object(certifier, "PER_PASS", 1):
            for _ in range(4):
                certifier.trigger(self.conn, self.settings, self.console)
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM certify_runs WHERE"
                                               " state = 'waiting'").fetchone()[0], 4)
            self.approve()
            self.assertEqual(certifier.trigger(self.conn, self.settings, self.console), 1)
        self.assertEqual(self.rows()["*"]["state"], "signing")

    def test_certified_manifests_expire(self):
        for v in ("0", "-1", "nan", "inf", "1e9"):
            with self.assertRaises(ValueError):
                config.Settings(env=dict(SETTINGS, BITS_ORCH_CERTIFY_VALID_DAYS=v))

    def test_the_console_cannot_request_a_certification(self):
        from fastapi.testclient import TestClient
        from console_backend import main
        main.settings = config.Settings(env={"GITLAB_API_URL": "https://gl/api/v4",
                                             "BITS_ORCH_DB": self.path,
                                             "BITS_ADMINS_POLICY": "* @carol"})
        p = patch.object(main, "sessions", BearerSessions())
        p.start()
        self.addCleanup(p.stop)
        r = TestClient(main.app).post("/ops/actions", headers={"Authorization": "Bearer carol"},
                                      json={"kind": "certify",
                                            "params": {"pipeline": "7", "build_id": "b2"}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("not requested by a person", r.json()["detail"])

    def test_a_bits_login_session_reaches_only_the_clis_requests(self):
        # NEGATIVE CONTROL: put the session without via="cli" and the list is served.
        from fastapi.testclient import TestClient
        from console_backend import main
        main.settings = config.Settings(env={"GITLAB_API_URL": "https://gl/api/v4",
                                             "BITS_ORCH_DB": self.path,
                                             "BITS_ADMINS_POLICY": "* @carol"})
        main.sessions.put("cli-s", "carol", [], via="cli")
        self.addCleanup(main.sessions.revoke, "cli-s")
        client, h = TestClient(main.app), {"Authorization": "Bearer cli-s"}
        self.assertEqual(client.get("/ops/actions", headers=h).status_code, 403)
        self.assertEqual(client.get("/ops/actions/999", headers=h).status_code, 404)
        r = client.post("/ops/actions", headers=h, json={"kind": "pipeline.cancel", "params": {}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("only decertify", r.json()["detail"])


class RawS3(FakeS3):
    """The store, keeping what the worker writes as the exact bytes."""

    def get_object(self, Bucket, Key):
        import io
        if isinstance(self.docs.get(Key), bytes):
            return {"Body": io.BytesIO(self.docs[Key])}
        return super().get_object(Bucket, Key)


class StoreWriter(FakeWriter):
    def __init__(self, s3):
        super().__init__()
        self.s3 = s3

    def put_object(self, Bucket, Key, Body, ContentType=None):
        super().put_object(Bucket, Key, Body, ContentType)
        self.s3.docs[Key] = Body


class _StoreBase(CertifierBase):
    def setUp(self):
        super().setUp()
        docs = self.s3.docs
        self.s3 = RawS3()
        self.s3.docs.update(docs)
        self.writer = self.deps.writer = StoreWriter(self.s3)

    def set_at(self, commit, pid, files):
        root = os.path.join(tempfile.mkdtemp(dir=self.dir), "manifests")
        os.makedirs(root, exist_ok=True)
        for path, doc in files.items():
            os.makedirs(os.path.dirname(os.path.join(root, path)), exist_ok=True)
            with open(os.path.join(root, path), "w") as fh:
                json.dump(doc, fh)
        certified.apply_tree(self.conn, root, pid, commit)

    def withdraw(self):
        n = certifier.withdrawals(self.conn, self.settings)
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.WITHDRAW})
        return n

    def written(self):
        return json.loads(self.s3.docs["CANARY/common-manifest-el9.json"])


class RecoveredTest(CertifierBase):
    def test_a_build_decertified_after_the_restored_copy_needs_a_new_approval(self):
        # NEGATIVE CONTROL: without the refused builds' query, the new approval is not asked.
        self.approve()
        self.conn.execute("INSERT INTO kv (key, value) VALUES ('certify.decertified', ?)",
                          (json.dumps({"b2": db.now_ms() + 1000}),))
        self.certify()
        self.assertIn("a new pre-approval certifies it", self.rows()["*"]["reason"])
        self.assertEqual(self.writer.puts, [])
        self.certify()                                         # nothing newer: not again
        self.assertEqual(self.kinds().count("certify.refused"), 1)
        self.conn.execute("UPDATE kv SET value = ? WHERE key = 'certify.decertified'",
                          (json.dumps({"b2": db.now_ms() - 5000}),))
        self.conn.execute("UPDATE certify_runs SET updated_ms = updated_ms - 10000")
        self.approve()                                         # approved again, after
        self.certify()
        self.assertEqual(self.rows()["el9"]["state"], "signed")


class NumberInPlaceTest(_StoreBase):
    """What the store holds is never replaced by a lower number."""

    def test_a_half_written_manifest_is_finished(self):
        self.approve()
        key = "%s-el9.json" % certifier.write_prefix(self.settings)
        put = self.writer.put_object

        def body_only(Bucket, Key, Body, ContentType=None):   # the .sig put fails once
            if Key.endswith(".sig") and not getattr(self, "_failed", False):
                self._failed = True
                raise OSError("down")
            return put(Bucket=Bucket, Key=Key, Body=Body, ContentType=ContentType)
        self.writer.put_object = body_only
        self.certify()
        self.conn.execute("UPDATE actions SET not_before_ms = 0")
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        sig = json.loads(self.s3.docs[key + ".sig"])
        self.assertEqual(trust.verify_bytes(self.s3.docs[key], sig, self.trusted), self.kid)
        self.assertIsNotNone(self.rows()["el9"]["written_ms"])

    def test_a_manifest_numbered_higher_in_the_store_is_not_overwritten(self):
        self.approve()
        self.writer.fail = OSError("down")                     # signed, not written
        self.certify()
        key = "%s-el9.json" % certifier.write_prefix(self.settings)
        self.s3.docs[key] = json.dumps({"packages": [], "sequence": 50}).encode()
        self.conn.execute("UPDATE actions SET not_before_ms = 0")
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        self.assertEqual(json.loads(self.s3.docs[key])["sequence"], 50)
        self.assertIn("newer", self.rows()["el9"]["reason"])

    def test_an_overtaken_certification_is_not_signed_in_vain(self):
        self.settings.orch_owns_set = True
        self.approve()
        signs = []
        sign = self.deps.sign
        self.deps.sign = lambda body: signs.append(1) or sign(body)
        key = "%s-el9.json" % certifier.write_prefix(self.settings)
        real_compute = certifier.compute

        def compute(*a, **kw):                                 # another manifest lands meanwhile
            out = real_compute(*a, **kw)
            if not signs:
                self.s3.docs[key] = json.dumps({"packages": [], "sequence": 7}).encode()
            return out
        with patch.object(certifier, "compute", compute):
            self.certify()
            self.conn.execute("UPDATE actions SET not_before_ms = 0")
            actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        self.assertEqual(len(signs), 1)                        # only the one written
        self.assertEqual(json.loads(self.s3.docs[key])["sequence"], 8)
        self.assertEqual(certifier.signed_today(self.conn), 1)


    def test_a_half_written_certification_whose_approval_is_revoked_is_put_back(self):
        self.approve()
        self.certify()                                         # b2 written
        before = self.written()
        now = db.now_ms()
        self.s3.docs["MANIFESTS/b3/host-1.el9.json"] = dict(_bom("b3", "el9", ("r", "h3")),
                                                            source_pipeline_id=8)
        self.store[("el9", "h3")] = "sh3"
        self.conn.execute("INSERT INTO pipelines (id, is_build, community, sha, variables,"
                          " outcome, first_seen_ms) VALUES (8, 1, 'lcg', 'c0ffee', ?,"
                          " 'success', ?)", (json.dumps({"CERTIFY": "true"}), now))
        self.conn.execute("INSERT INTO builds (pipeline_id, build_id, bom_keys, recorded_ms)"
                          " VALUES (8, 'b3', '[\"MANIFESTS/b3/host-1.el9.json\"]', ?)", (now,))
        aid = self.approve(subject="8")
        put = self.writer.put_object

        def body_only(Bucket, Key, Body, ContentType=None):
            if Key.endswith(".sig"):
                raise OSError("down")
            return put(Bucket, Key, Body, ContentType)
        self.writer.put_object = body_only
        self.certify()                                         # b3's bytes, not its .sig
        self.writer.put_object = put
        self.conn.execute("UPDATE approvals SET revoked_ms = ? WHERE id = ?", (db.now_ms(), aid))
        self.conn.execute("UPDATE actions SET not_before_ms = 0")
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        told = []
        with patch.object(certifier.store_admin, "written", lambda st, b, keys: told.append(keys)):
            self.assertEqual(certifier.repair(self.conn, self.settings, self.deps.store(),
                                              self.writer), 1)
        key = "%s-el9.json" % certifier.write_prefix(self.settings)
        self.assertEqual(told, [[key, key + ".sig"]])          # the manifest put back
        self.assertEqual(trust.verify_bytes(self.s3.docs[key], json.loads(
            self.s3.docs[key + ".sig"]), self.trusted), self.kid)
        self.assertEqual(self.written(), before)               # without b3
        self.assertEqual(certifier.repair(self.conn, self.settings, self.deps.store(),
                                          self.writer), 0)


    def test_a_half_written_first_manifest_is_made_again_from_the_set(self):
        # NEGATIVE CONTROL: only the store's .sig as the baseline and the re-sign is refused
        # (no manifest to withdraw from), so the architecture stays without one that verifies.
        aid = self.approve()
        put = self.writer.put_object

        def body_only(Bucket, Key, Body, ContentType=None):
            if Key.endswith(".sig"):
                raise OSError("down")
            return put(Bucket, Key, Body, ContentType)
        self.writer.put_object = body_only
        self.certify()                                         # el9's first: bytes, no .sig
        self.writer.put_object = put
        key = "%s-el9.json" % certifier.write_prefix(self.settings)
        self.assertNotIn(key + ".sig", self.s3.docs)
        self.conn.execute("UPDATE approvals SET revoked_ms = ? WHERE id = ?", (db.now_ms(), aid))
        self.conn.execute("UPDATE actions SET not_before_ms = 0")
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        half = json.loads(self.s3.docs[key])                   # never published: no baseline
        again = json.dumps(dict(half, sequence=half["sequence"] + 1)).encode()
        self.assertIn("would add", certifier.removal_only(self.settings, self.deps.store(), "el9",
                                                          again, self.conn))
        self.assertEqual(certifier.repair(self.conn, self.settings, self.deps.store(),
                                          self.writer), 1)
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.WITHDRAW})
        self.assertEqual(trust.verify_bytes(self.s3.docs[key], json.loads(
            self.s3.docs[key + ".sig"]), self.trusted), self.kid)
        self.assertEqual(self.written()["packages"], [])       # from the set: without b2

    def test_a_manifest_written_in_full_is_recorded_not_rolled_back(self):
        self.approve()
        self.certify()                                         # sequence 1, written
        row = self.rows()["el9"]
        body = json.dumps(dict(json.loads(bytes(row["manifest"])), sequence=2)).encode()
        sig = trust.sign_bytes(body, trust.load_private_key(self.key))
        key = "%s-el9.json" % certifier.write_prefix(self.settings)
        self.s3.docs[key], self.s3.docs[key + ".sig"] = body, json.dumps(sig).encode()
        self.conn.execute(                                     # both put, its row not updated
            "INSERT INTO certify_runs (pipeline_id, build_id, arch, state, signature, sequence,"
            " sha256, created_ms, updated_ms) VALUES (5, 'bc', 'el9', 'refused', ?, 2, ?, 1, 1)",
            (json.dumps(sig), hashlib.sha256(body).hexdigest()))
        self.assertEqual(certifier.repair(self.conn, self.settings, self.deps.store(),
                                          self.writer), 1)
        self.assertEqual(self.s3.docs[key], body)
        self.assertIsNotNone(self.conn.execute("SELECT written_ms FROM certify_runs WHERE"
                                               " build_id = 'bc'").fetchone()[0])


    def test_only_the_manifest_whose_signature_is_in_place_is_put_back(self):
        self.approve()
        self.certify()                                         # sequence 1, lists h2
        row = self.rows()["el9"]
        m = json.dumps(dict(json.loads(bytes(row["manifest"])), sequence=2, packages=[])).encode()
        key = "%s-el9.json" % certifier.write_prefix(self.settings)
        self.s3.docs[key + ".sig"] = json.dumps(trust.sign_bytes(       # its row lost in a restore
            m, trust.load_private_key(self.key))).encode()
        c = json.dumps({"packages": [], "sequence": 3}).encode()
        self.s3.docs[key] = c                                  # a certification's bytes over it
        self.conn.execute(
            "INSERT INTO certify_runs (pipeline_id, build_id, arch, state, signature, sequence,"
            " sha256, created_ms, updated_ms) VALUES (5, 'bc', 'el9', 'refused', '{}', 3, ?, 1, 1)",
            (hashlib.sha256(c).hexdigest(),))
        self.assertEqual(certifier.repair(self.conn, self.settings, self.deps.store(),
                                          self.writer), 1)
        self.assertEqual(self.s3.docs[key], c)                 # not sequence 1 again
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM actions WHERE"
                                           " idempotency_key = 'repair:el9:3'").fetchone()[0], 1)
        self.assertEqual(certifier.repair(self.conn, self.settings, self.deps.store(),
                                          self.writer), 0)


class WithdrawTest(_StoreBase):
    def test_a_bom_removed_from_the_set_is_withdrawn_without_a_preapproval(self):
        self.approve()
        self.certify()
        self.assertEqual([p["hash"] for p in self.written()["packages"]], ["h2"])
        self.set_at("bbbb000", 8, {"lcg/b2.el9.host-1.json": dict(self.bom, certified_by=["alice"])})
        self.assertEqual(certifier.withdrawals(self.conn, self.settings), 0)  # nothing removed
        self.set_at("cccc000", 9, {})                                          # b2 removed
        self.assertEqual(self.withdraw(), 1)
        m = self.written()
        self.assertEqual((m["packages"], m["sequence"], m["withdrawn"]), ([], 2, {"set_version": 3}))
        sig = json.loads(self.s3.docs["CANARY/common-manifest-el9.json.sig"])
        self.assertEqual(trust.verify_bytes(self.s3.docs["CANARY/common-manifest-el9.json"], sig,
                                            self.trusted), self.kid)
        row = self.conn.execute("SELECT * FROM certify_runs WHERE pipeline_id = 0").fetchone()
        self.assertEqual((row["build_id"], row["state"], row["approver"]), ("set@3", "signed", ""))
        self.assertEqual(self.withdraw(), 0)                                   # done once

    def _withdraw_with_failing_puts(self, suffix):
        self.approve()
        self.certify()
        self.set_at("bbbb000", 8, {"lcg/b2.el9.host-1.json": dict(self.bom, certified_by=["alice"])})
        self.set_at("cccc000", 9, {})                                          # b2 removed
        put = self.writer.put_object

        def body_only(Bucket, Key, Body, ContentType=None):
            if Key.endswith(suffix):
                raise OSError("down")
            return put(Bucket, Key, Body, ContentType)
        self.writer.put_object = body_only
        certifier.withdrawals(self.conn, self.settings)
        for _ in range(actions.MAX_ATTEMPTS + 1):                              # retries spent
            self.conn.execute("UPDATE actions SET not_before_ms = 0")
            actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.WITHDRAW})
        certifier.failed_actions(self.conn)
        self.writer.put_object = put

    def test_a_half_written_manifest_whose_action_failed_is_repaired(self):
        self._withdraw_with_failing_puts(".sig")
        key = "CANARY/common-manifest-el9.json"
        self.assertIsNone(trust.verify_bytes(self.s3.docs[key], json.loads(
            self.s3.docs[key + ".sig"]), self.trusted))                       # broken
        self.assertEqual(certifier.repair(self.conn, self.settings, self.deps.store(),
                                          self.writer), 1)
        self.assertEqual(trust.verify_bytes(self.s3.docs[key], json.loads(
            self.s3.docs[key + ".sig"]), self.trusted), self.kid)
        self.assertEqual(certifier.withdrawals(self.conn, self.settings), 0)  # done

    def test_a_failed_withdrawal_is_asked_for_again(self):
        self._withdraw_with_failing_puts(".json")                              # nothing written
        self.assertEqual(certifier.withdrawals(self.conn, self.settings), 1)
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.WITHDRAW})
        self.assertEqual(self.written()["packages"], [])

    def _overtaken_by_a_half_written_certification(self):
        self.approve()
        self.certify()                                         # sequence 1, lists h2
        self.set_at("bbbb000", 8, {"lcg/b2.el9.host-1.json": dict(self.bom, certified_by=["alice"])})
        self.set_at("cccc000", 9, {})                          # b2 removed
        self.writer.fail = OSError("down")
        self.withdraw()                                        # sequence 2, not written
        self.writer.fail = None
        body = json.dumps({"packages": [], "sequence": 3}).encode()
        self.s3.docs["CANARY/common-manifest-el9.json"] = body  # a certification's bytes only
        self.conn.execute(
            "INSERT INTO certify_runs (pipeline_id, build_id, arch, state, signature, sequence,"
            " sha256, created_ms, updated_ms) VALUES (5, 'bc', 'el9', 'signing', '{}', 3, ?, ?, ?)",
            (hashlib.sha256(body).hexdigest(), db.now_ms(), db.now_ms()))
        self.conn.execute("UPDATE actions SET not_before_ms = 0")
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.WITHDRAW})
        self.conn.execute("UPDATE certify_runs SET state = 'refused' WHERE build_id = 'bc'")

    def test_a_withdrawal_overtaken_by_a_half_written_certification_is_made_again(self):
        self._overtaken_by_a_half_written_certification()
        self.assertEqual(certifier.repair(self.conn, self.settings, self.deps.store(),
                                          self.writer), 1)
        self.assertEqual(self.written()["sequence"], 1)        # put back
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.WITHDRAW})
        self.assertEqual(self.written()["packages"], [])       # and re-signed from the set
        self.assertGreater(self.written()["sequence"], 3)

    def test_a_withdrawal_waits_for_a_half_written_manifest_to_be_repaired(self):
        self._overtaken_by_a_half_written_certification()
        self.writer.fail = OSError("down")                     # the put-back fails once
        certifier.repair(self.conn, self.settings, self.deps.store(), self.writer)
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.WITHDRAW})
        self.assertEqual(self.conn.execute("SELECT state FROM actions WHERE idempotency_key ="
                                           " 'repair:el9:3'").fetchone()[0], "approved")
        certifier.repair(self.conn, self.settings, self.deps.store(), self.writer)
        self.conn.execute("UPDATE actions SET not_before_ms = 0")
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.WITHDRAW})
        self.assertEqual(self.written()["packages"], [])

    def test_the_half_written_manifest_in_place_is_repaired_not_the_last_signed(self):
        self.approve()
        self.certify()                                         # sequence 1, lists h2
        self.set_at("bbbb000", 8, {"lcg/b2.el9.host-1.json": dict(self.bom, certified_by=["alice"])})
        self.set_at("cccc000", 9, {})                          # b2 removed
        r1 = json.dumps({"packages": [], "sequence": 2}).encode()
        self.s3.docs["CANARY/common-manifest-el9.json"] = r1   # its bytes only
        for bid, seq, sha in (("r1", 2, hashlib.sha256(r1).hexdigest()), ("r2", 3, "f" * 64)):
            self.conn.execute(                                 # r2: signed, nothing put
                "INSERT INTO certify_runs (pipeline_id, build_id, arch, state, signature,"
                " sequence, sha256, created_ms, updated_ms) VALUES (5, ?, 'el9', 'failed',"
                " '{}', ?, ?, 1, 1)", (bid, seq, sha))
        certifier.withdrawals(self.conn, self.settings)
        self.assertEqual(certifier.repair(self.conn, self.settings, self.deps.store(),
                                          self.writer), 1)
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.WITHDRAW})
        self.assertEqual(self.written()["packages"], [])

    def test_a_refused_withdrawal_asked_for_again_is_made(self):
        self.approve()
        self.certify()
        self.set_at("bbbb000", 8, {"lcg/b2.el9.host-1.json": dict(self.bom, certified_by=["alice"])})
        self.set_at("cccc000", 9, {})                                          # b2 removed
        with patch.object(trust, "load_key_policy", lambda dirs=None: None):   # no policy, for now
            self.withdraw()
        row = self.conn.execute("SELECT * FROM certify_runs WHERE pipeline_id = 0").fetchone()
        self.assertEqual(row["state"], "refused")
        self.assertEqual(self.withdraw(), 1)                                   # asked again
        self.assertEqual(self.written()["packages"], [])

    def test_an_unreadable_key_policy_refuses_a_withdrawal(self):
        self.approve()
        self.certify()
        self.set_at("bbbb000", 8, {"lcg/b2.el9.host-1.json": dict(self.bom, certified_by=["alice"])})
        self.set_at("cccc000", 9, {})                                          # b2 removed
        with patch.object(trust, "load_key_policy", side_effect=errors.Refused("key policy /k/key-policy.json cannot be read: bad")):
            self.withdraw()
        row = self.conn.execute("SELECT * FROM certify_runs WHERE pipeline_id = 0").fetchone()
        self.assertEqual(row["state"], "refused")
        self.assertIn("cannot be read", row["reason"])

    def test_a_withdrawal_that_would_add_an_entry_is_refused(self):
        self.approve()
        self.certify()
        other = dict(_bom("b9", "el9", ("z", "h9")), source_pipeline_id=9, certified_by=["alice"])
        self.store[("el9", "h9")] = "sh9"
        self.set_at("bbbb000", 8, {"lcg/b2.el9.host-1.json": dict(self.bom, certified_by=["alice"]),
                                   "lcg/b9.el9.host-1.json": other})
        self.set_at("cccc000", 9, {"lcg/b9.el9.host-1.json": other})       # b2 out, b9 stays
        before = self.s3.docs["CANARY/common-manifest-el9.json"]
        self.withdraw()
        row = self.conn.execute("SELECT * FROM certify_runs WHERE pipeline_id = 0").fetchone()
        self.assertEqual(row["state"], "refused")
        self.assertIn("would add 1 entr", row["reason"])
        self.assertEqual(self.s3.docs["CANARY/common-manifest-el9.json"], before)
        self.assertIn("withdraw.refused", self.kinds())

    def test_a_build_not_yet_in_the_set_is_waited_for(self):
        self.approve()
        self.certify()                                     # b2 written, not in the set yet
        other = dict(_bom("b9", "el9", ("z", "h9")), source_pipeline_id=9, certified_by=["alice"])
        self.set_at("bbbb000", 8, {"lcg/b9.el9.host-1.json": other})
        self.set_at("cccc000", 9, {})                      # b9 removed
        self.assertEqual(certifier.withdrawals(self.conn, self.settings), 0)
        self.assertEqual(certifier.withdrawals(self.conn, self.settings,
                                               now=db.now_ms() + certifier.WAIT_MS + 1), 1)

    def test_a_withdrawal_may_not_change_an_entry(self):
        self.approve()
        self.certify()
        copy = dict(_bom("b8", "el9", ("q", "h2")), source_pipeline_id=8, certified_by=["alice"])
        copy["packages"][0]["redistributable"] = "none"           # the same hash, other terms
        self.set_at("bbbb000", 8, {"lcg/b2.el9.host-1.json": dict(self.bom, certified_by=["alice"]),
                                   "lcg/b8.el9.host-1.json": copy})
        self.set_at("cccc000", 9, {"lcg/b8.el9.host-1.json": copy})
        self.withdraw()
        row = self.conn.execute("SELECT * FROM certify_runs WHERE pipeline_id = 0").fetchone()
        self.assertEqual(row["state"], "refused")

    def test_a_certification_in_progress_is_waited_for(self):
        self.approve()
        self.certify()
        self.set_at("bbbb000", 8, {"lcg/b2.el9.host-1.json": dict(self.bom, certified_by=["alice"])})
        self.set_at("cccc000", 9, {})
        self.conn.execute("INSERT INTO certify_runs (pipeline_id, build_id, arch, state,"
                          " created_ms, updated_ms) VALUES (11, 'b11', 'el9', 'signing', 0, 0)")
        self.assertEqual(certifier.withdrawals(self.conn, self.settings), 0)


class CliBuildTest(CertifierBase):
    """A build made with the CLI, of no pipeline: certified by its CLI pre-approval."""
    BID = "key4hep-0123456789ab"

    def setUp(self):
        super().setUp()
        self.s3.docs["MANIFESTS/%s/host-1.el9.json" % self.BID] = dict(
            _bom(self.BID, "el9", ("r", "h3")), source_pipeline_id=None)
        self.store[("el9", "h3")] = "sh3"

    def cli_approve(self, packages=None, groups=("lcg",), user="alice"):
        now = db.now_ms()
        pk = packages if packages is not None else [["el9", "h3", "sh3", "r", "1"]]
        self.conn.execute(
            "INSERT INTO approvals (kind, subject, groups, approver, via, packages, created_ms,"
            " expires_ms) VALUES ('preapproval', ?, ?, ?, 'cli', ?, ?, ?)",
            (self.BID, json.dumps(sorted(groups)), user, json.dumps(pk), now, now + 3600_000))

    def cli_rows(self):
        return {r["arch"]: r for r in self.conn.execute(
            "SELECT * FROM certify_runs WHERE pipeline_id = 0 AND build_id = ?", (self.BID,))}

    def test_a_cli_build_is_certified_by_its_cli_preapproval(self):
        self.cli_approve()
        self.assertEqual(self.certify(), 1)
        rows = self.cli_rows()
        self.assertEqual({a: r["state"] for a, r in rows.items()}, {"*": "signed", "el9": "signed"})
        m = json.loads(self.writer.puts[0][1])
        self.assertEqual(([p["hash"] for p in m["packages"]], m["certified_by"]), (["h3"], ["alice"]))
        a = self.conn.execute("SELECT * FROM actions WHERE kind = 'certify'").fetchone()
        self.assertEqual((a["subject"], a["community"]), ("certify:cli:%s" % self.BID, "lcg"))

    def test_a_ci_jobs_run_beside_a_cli_build_is_not_taken(self):
        # Same hashes, sorted first, other licence: a job may name only its own files.
        del self.s3.docs["MANIFESTS/%s/host-1.el9.json" % self.BID]
        good = dict(_bom(self.BID, "el9", ("r", "h3")), source_pipeline_id=None)
        self.s3.docs["MANIFESTS/%s/zz-host.el9.json" % self.BID] = good
        self.s3.docs["MANIFESTS/%s/p77-run.el9.json" % self.BID] = dict(
            good, packages=[dict(p, license="planted") for p in good["packages"]])
        self.cli_approve()
        self.assertEqual(self.certify(), 1)
        m = json.loads(self.writer.puts[0][1])
        self.assertEqual([p.get("license") for p in m["packages"]], [good["packages"][0].get("license")])

    def test_a_new_approval_signs_its_own_bytes(self):
        self.cli_approve()
        self.writer.fail = OSError("down")                     # signed, not written
        self.certify()
        self.conn.execute("UPDATE approvals SET expires_ms = 1")
        self.conn.execute("UPDATE actions SET not_before_ms = 0")
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        self.assertEqual(self.cli_rows()["el9"]["state"], "refused")
        self.writer.fail = None
        self.cli_approve()                                     # approved again
        self.certify()
        body, sig = self.writer.puts[-2][1], json.loads(self.writer.puts[-1][1])
        self.assertEqual(trust.verify_bytes(body, sig, self.trusted), self.kid)

    def test_a_build_decertified_after_a_restored_copy_needs_a_new_pre_approval(self):
        self.cli_approve()
        self.conn.execute("INSERT INTO kv (key, value) VALUES ('certify.decertified', ?)",
                          (json.dumps({self.BID: db.now_ms() + 1000}),))
        self.certify()
        self.assertIn("a new pre-approval", self.cli_rows()["*"]["reason"])
        self.conn.execute("UPDATE kv SET value = ? WHERE key = 'certify.decertified'",
                          (json.dumps({self.BID: db.now_ms() - 1000}),))
        self.cli_approve()                                     # approved again, after
        self.certify()
        self.assertEqual(self.cli_rows()["el9"]["state"], "signed")

    def test_store_boms_other_than_what_was_approved_wait_then_are_refused(self):
        self.cli_approve(packages=[["el9", "h3", "other", "r", "1"]])
        self.certify()
        self.assertEqual(self.cli_rows()["*"]["state"], "signing")      # deferred: maybe not up yet
        self.assertIn("action.deferred", self.kinds())
        self.assertEqual(self.writer.puts, [])
        self.conn.execute("UPDATE approvals SET expires_ms = 1")
        self.conn.execute("UPDATE actions SET not_before_ms = 0")
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        self.assertEqual(self.cli_rows()["*"]["state"], "refused")

    def test_who_uploaded_is_as_approved(self):
        doc = self.s3.docs["MANIFESTS/%s/host-1.el9.json" % self.BID]
        doc["packages"][0]["stored_by"] = "mallory"
        self.cli_approve(packages=[["el9", "h3", "sh3", "r", "1", "bob"]])
        self.certify()
        self.assertEqual(self.cli_rows()["*"]["state"], "signing")      # not what was approved
        self.assertEqual(self.writer.puts, [])
        doc["packages"][0]["stored_by"] = "bob"
        self.conn.execute("UPDATE actions SET not_before_ms = 0")
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        self.assertEqual(self.cli_rows()["el9"]["state"], "signed")
        chain = json.loads(self.writer.puts[0][1])["packages"][0]["approvals"]
        self.assertEqual([(a["as"], a["by"]) for a in chain], [("upload", "bob"), ("certify", "alice")])

    def test_the_approved_run_is_found_among_other_files(self):
        d = self.s3.docs
        d["MANIFESTS/%s/sbom.cdx.json" % self.BID] = {"bomFormat": "CycloneDX"}
        d["MANIFESTS/%s/host-0.el9.json" % self.BID] = dict(                 # an earlier run
            _bom(self.BID, "el9", ("r", "h4")), source_pipeline_id=None)
        self.store[("el9", "h4")] = "sh4"
        self.cli_approve()
        self.certify()
        self.assertEqual(self.cli_rows()["el9"]["state"], "signed")
        m = json.loads(self.writer.puts[0][1])
        self.assertEqual([p["hash"] for p in m["packages"]], ["h3"])

    def test_a_package_put_in_another_group_is_refused(self):
        doc = self.s3.docs["MANIFESTS/%s/host-1.el9.json" % self.BID]
        doc["packages"][0]["group"] = "ship"
        self.cli_approve()
        self.certify()
        self.assertIn("not the approved lcg", self.cli_rows()["*"]["reason"])

    def test_one_group_only(self):
        self.cli_approve(groups=("lcg", "ship"))
        self.certify()
        self.assertEqual(self.cli_rows()["*"]["state"], "refused")


class OwnedSetTest(_StoreBase):
    """M8b: the worker owns the set, writes MANIFESTS/ and is the only signer."""

    def setUp(self):
        super().setUp()
        self.settings = self.deps.settings = config.Settings(env=dict(
            SETTINGS, BITS_ADMINS_POLICY="lcg @alice\n* @carol", BITS_ORCH_CERTIFY="1",
            BITS_ORCH_MANIFESTS_PROJECT="buncic/bits-manifests", BITS_ORCH_OWNS_SET="1"))

    def written(self):
        return json.loads(self.s3.docs["MANIFESTS/common-manifest-el9.json"])

    def test_a_certification_writes_manifests_and_adds_the_build_to_the_set(self):
        self.approve()
        self.certify()
        m = self.written()
        self.assertIn("expires", m)                    # bounds a node that remembers nothing
        self.assertEqual((m["sequence"], sorted(m["event"])), (1, ["hash", "seq"]))
        live = [r["path"] for r in self.conn.execute(
            "SELECT path FROM certified WHERE removed_version IS NULL")]
        self.assertEqual(live, ["lcg/b2.el9.host-1.json"])
        v = self.conn.execute("SELECT * FROM set_versions ORDER BY version DESC").fetchone()
        self.assertEqual((v["source"], v["added"]), ("orchestrator", 1))
        self.assertIsNone(self.rows()["el9"]["set_body"])
        # Each package carries who certified it, and the set's copy keeps it.
        self.assertEqual({tuple(sorted(a)) for p in m["packages"] for a in p["approvals"]},
                         {("as", "at", "by")})
        self.assertEqual({a["by"] for p in m["packages"] for a in p["approvals"]}, {"alice"})
        bom = json.loads(self.conn.execute("SELECT b.body FROM certified c JOIN boms b ON"
                                           " b.sha256 = c.bom_sha256").fetchone()["body"])
        self.assertEqual(bom["certified_by"], ["alice"])
        self.assertIn("certified_at", bom)
        # Certified again by carol: the set keeps who put it in, and when (carol signs).
        (_a, body, f), = certifier.compute(self.conn, self.settings, self.console, self.deps.store(),
                                           7, "b2", "carol", probe=self.probe, key_id=self.kid)
        self.assertEqual(json.loads(body)["certified_by"], ["carol"])
        self.assertEqual(json.loads(body)["packages"][0]["approvals"], m["packages"][0]["approvals"])
        self.assertEqual((f["in_set"], f["set_body"]), (1, None))

    def test_the_approver_administers_the_builds_group_only(self):
        # lhcb's build is in the el9 set: alice (lcg's admin) certifies lcg's all the same.
        # NEGATIVE CONTROL: check every group of the manifest and "not an admin for lhcb".
        self.set_at("aaaa001", 5, {"lhcb/b1.el9.host-1.json": _bom("b1", "el9", ("p", "h1"))})
        self.store[("el9", "h1")] = "sh1"
        self.approve()
        self.certify()
        self.assertEqual(self.rows()["el9"]["state"], "signed", self.rows()["*"]["reason"])
        self.assertEqual(self.rows()["el9"]["grp"], "lcg")
        self.assertEqual({p["group"] for p in self.written()["packages"]}, {"lcg", "lhcb"})
        with self.assertRaisesRegex(certifier.Refused, "bob .* is not an admin for lcg"):
            certifier.compute(self.conn, self.settings, self.console, self.deps.store(),
                              7, "b2", "bob", probe=self.probe, key_id=self.kid)

    def test_decertify_takes_the_build_out_and_its_manifest_is_withdrawn(self):
        self.approve()
        self.certify()
        row, _ = actions.request(self.conn, certifier.DECERTIFY,
                                 {"group": "lcg", "build_id": "b2", "reason": "compliance"},
                                 events.Actor("person", "alice"), "lcg", True)
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.DECERTIFY})
        self.assertEqual(actions.get(self.conn, row["id"])["state"], "done")
        self.assertEqual(self.withdraw(), 1)
        m = self.written()
        self.assertEqual((m["packages"], m["sequence"]), ([], 2))

    def test_decertify_in_another_group_is_refused(self):
        self.approve()
        self.certify()
        row, _ = actions.request(self.conn, certifier.DECERTIFY,
                                 {"group": "ship", "build_id": "b2"},
                                 events.Actor("person", "carol"), "ship", True)
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.DECERTIFY})
        self.assertNotEqual(actions.get(self.conn, row["id"])["state"], "done")
        self.assertEqual(len(self.conn.execute("SELECT * FROM certified WHERE removed_version"
                                               " IS NULL").fetchall()), 1)

    def test_decertify_takes_out_only_its_groups_boms(self):
        self.approve()
        self.certify()
        row = self.conn.execute("SELECT * FROM certified WHERE removed_version IS NULL").fetchone()
        with db.transaction(self.conn):
            certified.change(self.conn, add={"ship/b2.el9.host-1.json": self.conn.execute(
                "SELECT body FROM boms WHERE sha256 = ?", (row["bom_sha256"],)).fetchone()[0]})
        self.assertEqual(len(certified.listing(self.conn, build_id="b2")["entries"]), 2)
        self.assertEqual(certified.listing(self.conn, build_id="b9")["entries"], [])
        res = certifier.run_decertify({"group": "LCG", "build_id": "b2"}, self.deps)
        self.assertEqual(res.get("still_certified_by"), ["ship"])
        live = [r["path"] for r in self.conn.execute(
            "SELECT path FROM certified WHERE removed_version IS NULL")]
        self.assertEqual(live, ["ship/b2.el9.host-1.json"])

    def test_a_failed_certification_holds_no_architecture_back(self):
        self.approve()
        self.writer.fail = OSError("down")
        certifier.trigger(self.conn, self.settings, self.console)
        for _ in range(actions.MAX_ATTEMPTS + 1):              # retries spent
            self.writer.fail = OSError("down")                 # (it fails once each time)
            self.conn.execute("UPDATE actions SET not_before_ms = 0")
            actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.KIND})
        certifier.failed_actions(self.conn)
        self.assertEqual({a: r["state"] for a, r in self.rows().items()},
                         {"*": "failed", "el9": "failed"})
        other = dict(_bom("b9", "el9", ("z", "h9")), source_pipeline_id=9)
        with db.transaction(self.conn):
            certified.change(self.conn, add={"lcg/b9.el9.host-1.json": json.dumps(other).encode()})
        later = db.now_ms() + 11 * certifier.DAY_MS
        self.assertEqual(certifier.withdrawals(self.conn, self.settings, now=later), 1)

    def test_a_certification_overtaken_by_a_withdrawal_is_made_again(self):
        self.approve()
        self.certify()                                         # b2, sequence 1
        now = db.now_ms()
        self.conn.execute("INSERT INTO pipelines (id, is_build, community, sha, variables, outcome,"
                          " first_seen_ms) VALUES (8, 1, 'lcg', 'c0ffee', ?, 'success', ?)",
                          (json.dumps({"COMMUNITY": "LCG", "CERTIFY": "true"}), now))
        self.s3.docs["MANIFESTS/bx/host-1.el9.json"] = json.dumps(
            dict(_bom("bx", "el9", ("x", "hx")), source_pipeline_id=8)).encode()
        self.store[("el9", "hx")] = "shx"
        self.conn.execute("INSERT INTO builds (pipeline_id, build_id, bom_keys, recorded_ms)"
                          " VALUES (8, 'bx', '[\"MANIFESTS/bx/host-1.el9.json\"]', ?)", (now,))
        self.approve(subject="8")
        certifier.trigger(self.conn, self.settings, self.console)          # bx requested
        actions.request(self.conn, certifier.DECERTIFY, {"group": "lcg", "build_id": "b2"},
                        events.Actor("person", "alice"), "lcg", True)
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.DECERTIFY})
        certifier.withdrawals(self.conn, self.settings)
        self.writer.fail = OSError("down")                     # bx signs, its write fails
        actions.run_due(self.conn, self.deps, lambda a, c: True,
                        kinds={certifier.KIND, certifier.WITHDRAW})
        self.writer.fail = None
        for _ in range(3):                                     # the withdrawal, then bx again
            self.conn.execute("UPDATE actions SET not_before_ms = 0")
            actions.run_due(self.conn, self.deps, lambda a, c: True,
                            kinds={certifier.KIND, certifier.WITHDRAW})
        m = self.written()
        self.assertEqual([p["hash"] for p in m["packages"]], ["hx"])
        live = [r[0] for r in self.conn.execute(
            "SELECT path FROM certified WHERE removed_version IS NULL")]
        self.assertEqual(live, ["lcg/bx.el9.host-1.json"])
        later = db.now_ms() + 11 * certifier.DAY_MS
        certifier.withdrawals(self.conn, self.settings, now=later)        # a refresh
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.WITHDRAW})
        self.assertNotIn("withdraw.refused", self.kinds())

    def test_decertify_package_replaces_each_bom_without_it_and_withdraws(self):
        self.s3.docs["MANIFESTS/b2/host-1.el9.json"] = _bom("b2", "el9", ("q", "h2"),
                                                            ("Secret", "h5"))
        self.store[("el9", "h5")] = "sh5"
        self.approve()
        self.certify()
        self.assertEqual(sorted(p["package"] for p in self.written()["packages"]), ["Secret", "q"])
        row, _ = actions.request(self.conn, certifier.DECERTIFY_PACKAGE,
                                 {"group": "lcg", "package": "secret", "reason": "compliance"},
                                 events.Actor("person", "alice"), "lcg", True)
        actions.run_due(self.conn, self.deps, lambda a, c: True,
                        kinds={certifier.DECERTIFY_PACKAGE})
        done = actions.get(self.conn, row["id"])
        self.assertEqual(done["state"], "done")
        live = self.conn.execute("SELECT c.path, b.body FROM certified c JOIN boms b ON"
                                 " b.sha256 = c.bom_sha256 WHERE removed_version IS NULL").fetchall()
        self.assertEqual([r["path"] for r in live], ["lcg/b2.el9.host-1.json"])
        bom = json.loads(live[0]["body"])
        self.assertEqual(([p["package"] for p in bom["packages"]], bom["decertified_packages"]),
                         (["q"], ["secret"]))
        self.assertGreaterEqual(self.withdraw(), 1)          # removal only: re-signed
        m = self.written()
        self.assertEqual([p["package"] for p in m["packages"]], ["q"])
        self.assertIn("withdrawn", m)
        self.assertNotIn("withdraw.refused", self.kinds())
        again = certifier.run_decertify_package({"group": "lcg", "package": "Secret"}, self.deps)
        self.assertEqual((again["version"], again["boms_replaced"]), (None, 0))
        # The same build certified again (a new pre-approval) leaves it out still.
        (arch, body, _f), = certifier.compute(self.conn, self.settings, self.console,
                                              self.deps.store(), 7, "b2", "alice",
                                              probe=self.probe, key_id=self.kid)
        self.assertEqual([p["package"] for p in json.loads(body)["packages"]], ["q"])

    def test_decertify_package_says_which_groups_still_certify_it(self):
        self.approve()
        self.certify()
        res = certifier.run_decertify_package({"group": "ship", "package": "q"}, self.deps)
        self.assertEqual((res["version"], res["still_certified_by"]), (None, ["lcg"]))

    def test_decertify_package_where_another_group_certifies_the_object_too(self):
        self.s3.docs["MANIFESTS/b2/host-1.el9.json"] = _bom("b2", "el9", ("q", "h2"),
                                                            ("Secret", "h5"))
        self.store[("el9", "h5")] = "sh5"
        self.approve()
        self.certify()
        ship = dict(_bom("b7", "el9", ("Secret", "h5")), certified_by=["carol"])
        with db.transaction(self.conn):                    # ship certified the object too
            certified.change(self.conn, add={"ship/b7.el9.host-1.json": json.dumps(ship).encode()})
        before = {p["package"]: p["group"] for p in self.written()["packages"]}
        self.assertEqual(before, {"q": "lcg", "Secret": "lcg"})            # first seen wins
        certifier.run_decertify_package({"group": "lcg", "package": "Secret"}, self.deps)
        self.withdraw()
        self.assertNotIn("withdraw.refused", self.kinds())
        after = {p["package"]: p["group"] for p in self.written()["packages"]}
        self.assertEqual(after, {"q": "lcg", "Secret": "ship"})            # ship still vouches

    def test_a_regroup_no_bom_of_that_group_certifies_is_refused(self):
        key = "%s-el9.json" % certifier.write_prefix(self.settings)
        old = json.dumps({"packages": [dict(_pkg("Secret", "h5"), group="lcg")],
                          "sequence": 1}).encode()
        self.s3.docs[key] = old
        self.s3.docs[key + ".sig"] = json.dumps(
            trust.sign_bytes(old, trust.load_private_key(self.key))).encode()
        new = json.dumps({"packages": [dict(_pkg("Secret", "h5"), group="ship")],
                          "sequence": 2}).encode()
        why = certifier.removal_only(self.settings, self.deps.store(), "el9", new, self.conn)
        self.assertIn("would add 1 entr", why)

    def test_an_entry_naming_another_group_than_its_bom_vouches_for_none(self):
        key = "%s-el9.json" % certifier.write_prefix(self.settings)
        old = json.dumps({"packages": [dict(_pkg("Secret", "h5"), group="lcg")],
                          "sequence": 1}).encode()
        self.s3.docs[key] = old
        self.s3.docs[key + ".sig"] = json.dumps(
            trust.sign_bytes(old, trust.load_private_key(self.key))).encode()
        bom = _bom("b8", "el9", ("Secret", "h5"))
        bom["packages"] = [dict(e, group="ship") for e in bom["packages"]]
        with db.transaction(self.conn):                    # under lcg/, saying ship
            certified.change(self.conn, add={"lcg/b8.el9.host-1.json": json.dumps(bom).encode()})
        new = json.dumps({"packages": [dict(_pkg("Secret", "h5"), group="ship")],
                          "sequence": 2}).encode()
        why = certifier.removal_only(self.settings, self.deps.store(), "el9", new, self.conn)
        self.assertIn("would add 1 entr", why)

    def test_a_withdrawal_adds_no_approvals(self):
        key = "%s-el9.json" % certifier.write_prefix(self.settings)
        alice, mallory = {"as": "certify", "by": "alice"}, {"as": "upload", "by": "mallory"}
        for was, chain, why in (([alice], [alice, mallory], "would add approvals"), ([alice], [], None),
                                ([alice], [alice], None), (None, [alice], None)):   # None: signed before chains
            old = json.dumps({"packages": [dict(_pkg("Secret", "h5"), group="lcg",
                                                **({"approvals": was} if was is not None else {}))],
                              "sequence": 1}).encode()
            self.s3.docs[key] = old
            self.s3.docs[key + ".sig"] = json.dumps(
                trust.sign_bytes(old, trust.load_private_key(self.key))).encode()
            new = json.dumps({"packages": [dict(_pkg("Secret", "h5"), group="lcg", approvals=chain)],
                              "sequence": 2}).encode()
            got = certifier.removal_only(self.settings, self.deps.store(), "el9", new, self.conn)
            if why:
                self.assertIn(why, got or "")
            else:
                self.assertIsNone(got, (was, chain))

    def test_decertify_package_takes_out_a_bom_left_with_nothing(self):
        self.approve()
        self.certify()
        res = certifier.run_decertify_package({"group": "lcg", "package": "Q", "arch": "el9"},
                                              self.deps)
        self.assertEqual((res["boms_removed"], res["builds"]), (1, ["b2"]))
        self.assertIsNone(self.conn.execute("SELECT 1 FROM certified WHERE removed_version"
                                            " IS NULL").fetchone())
        other = certifier.run_decertify_package({"group": "ship", "package": "q"}, self.deps)
        self.assertEqual(other["version"], None)            # another group's BOMs: untouched

    def test_decertify_package_waits_for_the_switch(self):
        self.settings.orch_owns_set = False
        with self.assertRaises(certifier.Refused):
            certifier.run_decertify_package({"group": "lcg", "package": "q"}, self.deps)

    def test_the_mirror_commits_each_version_to_bits_manifests(self):
        from console_backend.orch import mirror

        class Forge:
            def __init__(self):
                self.files, self.commits = {}, []

            def file_exists(self, path, ref):
                return path in self.files

            def file_raw(self, path, ref):
                return self.files.get(path)

            def create_commit(self, branch, acts, message):
                self.commits.append((branch, acts, message))
                for a in acts:
                    if a["action"] == "delete":
                        self.files.pop(a["file_path"], None)
                    else:
                        self.files[a["file_path"]] = base64.b64decode(a["content"])
                return {"id": "c%d" % len(self.commits)}
        forge = Forge()
        self.assertEqual(mirror.push(self.conn, self.settings, forge), 0)     # nothing yet
        self.approve()
        self.certify()
        self.assertEqual(mirror.push(self.conn, self.settings, forge), 1)
        branch, acts, _msg = forge.commits[0]
        self.assertEqual((branch, [(a["action"], a["file_path"]) for a in acts]),
                         ("main", [("create", "manifests/lcg/b2.el9.host-1.json")]))
        self.assertEqual(self.conn.execute("SELECT commit_sha FROM set_versions ORDER BY"
                                           " version DESC").fetchone()[0], "c1")
        self.assertEqual(mirror.push(self.conn, self.settings, forge), 0)
        # A crash after the commit, before it was recorded: pushed again, no commit.
        self.conn.execute("UPDATE kv SET value = '1' WHERE key = 'mirror.version'")
        self.assertEqual(mirror.push(self.conn, self.settings, forge), 1)
        self.assertEqual(len(forge.commits), 1)
        # A BOM that is not UTF-8 is committed as its bytes, not a stop.
        self.conn.execute("UPDATE boms SET body = ?", (b'{"x": "\xff"}',))
        self.conn.execute("UPDATE kv SET value = '1' WHERE key = 'mirror.version'")
        self.assertEqual(mirror.push(self.conn, self.settings, forge), 1)
        self.assertEqual((forge.commits[-1][1][0]["action"], forge.files["manifests/lcg/b2.el9.host-1.json"]),
                         ("update", b'{"x": "\xff"}'))

    def test_the_store_says_whose_manifests_these_are(self):
        from console_backend.orch import mirror
        store = self.deps.store()
        self.assertTrue(mirror.write_marker(self.conn, self.settings, store, self.writer,
                                            certifier.issuer(store), "MANIFESTS/common-manifest"))
        m = json.loads(self.s3.docs["MANIFESTS/orchestrator.json"])
        self.assertEqual((m["issuer"], m["manifests"]),
                         ("bits-orchestrator/bucket", "MANIFESTS/common-manifest"))
        self.assertFalse(mirror.write_marker(self.conn, self.settings, store, self.writer,
                                             certifier.issuer(store), "MANIFESTS/common-manifest"))

    def test_decertify_waits_for_the_switch(self):
        self.settings.orch_owns_set = False
        with self.assertRaises(certifier.Refused):
            certifier.run_decertify({"group": "lcg", "build_id": "b2"}, self.deps)

    def test_a_manifest_is_refreshed_well_before_it_expires(self):
        self.assertEqual(certifier.withdrawals(self.conn, self.settings), 0)   # the switch
        self.approve()
        self.certify()
        now = db.now_ms()
        self.assertEqual(certifier.withdrawals(self.conn, self.settings, now=now), 0)
        later = now + 11 * certifier.DAY_MS                          # past a third of 30 days
        self.assertEqual(certifier.withdrawals(self.conn, self.settings, now=later), 1)
        actions.run_due(self.conn, self.deps, lambda a, c: True, kinds={certifier.WITHDRAW})
        m = self.written()
        self.assertEqual(([p["hash"] for p in m["packages"]], m["sequence"]), (["h2"], 2))
        self.assertEqual(certifier.withdrawals(self.conn, self.settings, now=later), 0)
