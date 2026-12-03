# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""What goes wrong in certifying is on the Failures page, once each."""

import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

from console_backend import config
from console_backend.orch import certifier, db, failures, worker


class CertifyFailuresTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.conn = db.connect(os.path.join(d, "orch.db"))
        self.addCleanup(self.conn.close)
        db.migrate(self.conn)
        with db.transaction(self.conn):
            self.conn.execute("INSERT INTO pipelines (id, is_build, community, package, version, platform,"
                              " web_url, first_seen_ms) VALUES (5, 1, 'lcg', 'ROOT', '6.38', 'el9',"
                              " 'https://gl/p/5', 0)")

    def _failures(self):
        return [dict(r) for r in self.conn.execute(
            "SELECT f.*, i.source AS issue_source FROM failures f JOIN issues i ON i.id = f.issue_id"
            " ORDER BY f.id")]

    def test_a_refused_or_failed_build_is_a_failure_of_its_pipeline_once(self):
        certifier._decide(self.conn, 5, "b-1", "refused", "no console pre-approval of pipeline 5")
        certifier._decide(self.conn, 5, "b-2", "skipped", "certification not requested")
        certifier._decide(self.conn, 0, "cli-1", "failed", "OSError: the signer is down")
        self.assertEqual(certifier.report_failures(self.conn), 2)
        self.assertEqual(certifier.report_failures(self.conn), 0)                # once
        f = self._failures()
        self.assertEqual([(x["pipeline_id"], x["package"], x["community"], x["platform"], x["version"],
                           x["source"], x["issue_source"], x["failure_reason"]) for x in f],
                         [(5, "ROOT", "lcg", "el9", "6.38", "certify", "certify", "certify:refused"),
                          (0, "certified-set", "", "", "", "certify", "certify", "certify:failed")])
        self.assertTrue(all(x["job_id"] < 0 for x in f))
        self.assertIn("no console pre-approval", f[0]["excerpt"])
        self.assertEqual(f[0]["log_url"], "https://gl/p/5")
        # Refused again under a new pre-approval: a failure again, of the same issue.
        certifier._decide(self.conn, 5, "b-1", "refused", "no console pre-approval of pipeline 5",
                          approval_id=7)
        self.assertEqual(certifier.report_failures(self.conn), 1)
        f = self._failures()
        self.assertEqual(f[0]["issue_id"], f[2]["issue_id"])

    def test_a_failed_withdrawal_or_decertification_is_the_certified_sets(self):
        now = db.now_ms()
        with db.transaction(self.conn):
            for i, (kind, params) in enumerate([("withdraw", {"arch": "el9", "set_version": "3"}),
                                                ("decertify", {"build_id": "b-1"}),
                                                ("certify", {"pipeline": "5", "build_id": "b-1"})]):
                self.conn.execute(
                    "INSERT INTO actions (kind, params, idempotency_key, subject, community, state,"
                    " requested_by_kind, requested_by_id, error, created_ms, updated_ms)"
                    " VALUES (?, ?, ?, ?, '', 'failed', 'worker', 'orchestrator', ?, ?, ?)",
                    (kind, json.dumps(params), "k%d" % i, "s%d" % i, "Refused: the key policy", now, now))
        self.assertEqual(certifier.report_failures(self.conn), 2)    # the certify one: its build's
        f = self._failures()
        self.assertEqual([(x["package"], x["platform"], x["failure_reason"], x["community"]) for x in f],
                         [("certified-set", "el9", "certify:withdraw", ""),
                          ("certified-set", "", "certify:decertify", "")])

    def test_an_action_deferred_for_a_day(self):
        now = db.now_ms()
        with db.transaction(self.conn):
            self.conn.execute(
                "INSERT INTO actions (kind, params, idempotency_key, subject, community, state,"
                " requested_by_kind, requested_by_id, error, deferrals, deferred_ms, created_ms,"
                " updated_ms) VALUES ('certify', ?, 'k', 's', 'lcg', 'approved', 'worker',"
                " 'orchestrator', 'no publish run of build b-1 in the store', 3, ?, ?, ?)",
                (json.dumps({"pipeline": "5", "build_id": "b-1"}), now - 3600 * 1000, now, now))
        self.assertEqual(certifier.report_failures(self.conn), 0)                  # an hour: not yet
        self.assertEqual(certifier.report_failures(self.conn, now=now + 86400 * 1000), 1)
        f = self._failures()
        self.assertEqual([(x["pipeline_id"], x["package"], x["failure_reason"]) for x in f],
                         [(5, "ROOT", "certify:certify:deferred")])

    def test_reporting_never_stops_certifying(self):
        certifier._decide(self.conn, 5, "b-1", "refused", "no console pre-approval of pipeline 5")
        with patch.object(failures, "_record", side_effect=RuntimeError("database is behind")):
            self.assertEqual(certifier.report_failures(self.conn), 0)
        self.assertEqual(certifier.report_failures(self.conn), 1)

    def test_a_manifest_that_cannot_be_repaired(self):
        with db.transaction(self.conn):
            certifier._upsert(self.conn, 5, "b-1", "el9", "signed", signature="sig", sequence=4)
        with patch.object(certifier, "_repairable", side_effect=RuntimeError("store down")):
            certifier.repair(self.conn, config.Settings(env={}), ("s3", "bkt"))
            certifier.repair(self.conn, config.Settings(env={}), ("s3", "bkt"))
        f = self._failures()
        self.assertEqual([(x["package"], x["platform"], x["failure_reason"]) for x in f],
                         [("certified-set", "el9", "certify:repair")])
        self.assertIn("store down", f[0]["excerpt"])

    def test_a_failing_certify_step_once_a_day(self):
        w = worker.Worker.__new__(worker.Worker)
        w._errors_lock, w._errors = threading.Lock(), {}
        w._note("certify", "RuntimeError: GitLab answered 502", self.conn)
        w._note("certify", None, self.conn)
        w._note("certify", "RuntimeError: GitLab answered 502", self.conn)   # again, same day
        w._note("collect", "RuntimeError: GitLab answered 502", self.conn)   # not certifying
        self.assertEqual([(x["package"], x["failure_reason"]) for x in self._failures()],
                         [("certified-set", "certify:step")])


if __name__ == "__main__":
    unittest.main()
