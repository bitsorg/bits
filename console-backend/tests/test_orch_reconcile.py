# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The orchestrator's M1: reconciling builds from GitLab and S3, the read API,
and the CI hints."""

import json
import os
import shutil
import tempfile
import unittest
import time
from unittest.mock import patch

from fastapi.testclient import TestClient

from console_backend import ci_auth, config, forge_ops, main
from console_backend.orch import certifier, db, events, kinds, reconcile, sbom_scan, worker
from bearer_sessions import BearerSessions

# The pipelines' day: yesterday, so they stay inside the lookback window and
# short of being stale whenever the tests run.
DAY = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400))


def _job(i, name, status, stage="build", **kw):
    return dict({"id": i, "name": name, "stage": stage, "status": status,
                 "allow_failure": False}, **kw)


class FakeReader:
    """GitLab as the worker reads it: pipelines (by id), their variables, jobs."""

    def __init__(self):
        self.pipelines, self.variables, self.jobs = {}, {}, {}
        self.calls = []

    def add(self, pid, status="running", updated=DAY + "T10:00:00Z", source="api",
            community="testbed", package="ROOT", jobs=None):
        self.pipelines[pid] = {"id": pid, "status": status, "source": source,
                               "name": "[%s] %s 6.32 (el9)" % (community, package),
                               "ref": "main", "sha": "abc", "web_url": "https://gl/p/%d" % pid,
                               "created_at": DAY + "T09:00:00Z", "updated_at": updated}
        self.variables[pid] = ([{"key": "COMMUNITY", "value": community.upper()},
                                {"key": "PACKAGE", "value": package},
                                {"key": "VERSION", "value": "6.32"},
                                {"key": "PLATFORM", "value": "el9"}] if package else [])
        self.jobs[pid] = jobs if jobs is not None else [_job(pid * 10, "build", "running")]

    def list_pipelines(self, updated_after, page=1, per_page=100):
        self.calls.append(("list", updated_after, page))
        w = reconcile._when
        got = sorted((p for p in self.pipelines.values() if w(p["updated_at"]) > w(updated_after)),
                     key=lambda p: (w(p["updated_at"]), p["id"]))
        return [dict(p) for p in got[(page - 1) * per_page: page * per_page]]   # a snapshot

    def get_pipeline(self, pid):
        self.calls.append(("get", pid))
        if pid not in self.pipelines:
            raise forge_ops.ForgeError(404, "404 Not found")
        return dict(self.pipelines[pid])

    def pipeline_variables(self, pid):
        self.calls.append(("vars", pid))
        return self.variables[pid]

    def pipeline_jobs(self, pid):
        self.calls.append(("jobs", pid))
        if isinstance(self.jobs.get(pid), Exception):
            raise self.jobs[pid]
        if pid not in self.pipelines:
            raise forge_ops.ForgeError(404, "404 Not found")
        return self.jobs[pid]


class NoSuchKey(KeyError):
    response = {"Error": {"Code": "NoSuchKey"}}               # as boto3's ClientError says it


class FakeS3:
    def __init__(self, objects=None, page=2):
        self.objects = {k: json.dumps(v).encode() for k, v in (objects or {}).items()}
        self.page = page

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise NoSuchKey(Key)

        class B:
            def __init__(s, d):
                s.d = d

            def read(s, n=-1):
                return s.d if n < 0 else s.d[:n]
        return {"Body": B(self.objects[Key])}

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        chunk = keys[start:start + self.page]
        more = start + self.page < len(keys)
        return {"Contents": [{"Key": k} for k in chunk], "IsTruncated": more,
                "NextContinuationToken": str(start + self.page) if more else None}


def _bom(arch, n=2, build_id="b-1"):
    return {"build_id": build_id, "effective_architecture": arch, "published_at": DAY + "T11:00:00Z",
            "requested_packages": ["ROOT"],
            "packages": [{"package": "p%d" % i, "hash": "h%d" % i} for i in range(n)]}


class _DB(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "orch.db")
        self.conn = db.connect(self.path)
        self.addCleanup(self.conn.close)
        db.migrate(self.conn)
        self.gl = FakeReader()

    def _kinds(self):
        return [e["kind"] for e in events.since(self.conn, limit=1000)]

    def _row(self, pid):
        return self.conn.execute("SELECT * FROM pipelines WHERE id = ?", (pid,)).fetchone()

    def _pass(self, store=None):
        reconcile.apply_hints(self.conn, self.gl)
        reconcile.discover(self.conn, self.gl)
        reconcile.settle(self.conn, self.gl)
        reconcile.index(self.conn, store)


class HostTest(_DB):
    """Where a build job ran, from the start of its log: what the console shows."""

    RUNNER = ("\x1b[0K2026-11-27T06:30:27.785771Z 00O Running with gitlab-runner 19.6.1\x1b[0;m\n"
              "\x1b[0K2026-11-27T06:30:27.785791Z 00O   on pcphsft204 wvjTPcCQT, system ID: s_8a\x1b[0;m\n")
    SETUP = ('2026-11-27T06:30:29Z 01O \x1b[32;1m$ echo "[setup] build host: $(timeout 5 hostname -f)"'
             '\x1b[0;m\n2026-11-27T06:30:29Z 01O [setup] build host: pcphsft204.cern.ch\n')

    def setUp(self):
        super().setUp()
        self.gl.logs, self.gl.heads = {}, []

        def job_log_head(job_id, max_bytes=64 << 10):
            self.gl.heads.append(job_id)
            return self.gl.logs.get(job_id)
        self.gl.job_log_head = job_log_head

    def _host(self, pid):
        return {k: v for k, v in json.loads(self._row(pid)["jobs"])[0].items() if k.startswith("host")}

    def test_the_host_the_job_names_else_the_runners_name(self):
        self.gl.add(1, jobs=[_job(10, "build", "pending")])
        self._pass()
        self.assertEqual((self._host(1), self.gl.heads), ({}, []))      # not started: not read
        self.gl.add(1, updated=DAY + "T10:05:00Z", jobs=[_job(10, "build", "running", started_at="t")])
        self.gl.logs[10] = self.RUNNER.encode()
        self._pass()
        self.assertEqual(self._host(1), {"host": "pcphsft204"})          # the runner's name, for now
        self.gl.logs[10] = (self.RUNNER + self.SETUP).encode()
        self.conn.execute("UPDATE pipelines SET checked_ms = 1 WHERE id = 1")
        self._pass()
        self.assertEqual(self._host(1), {"host": "pcphsft204.cern.ch", "host_exact": True})
        self.conn.execute("UPDATE pipelines SET checked_ms = 1 WHERE id = 1")
        self._pass()
        self.assertEqual(self.gl.heads, [10, 10])                         # exact: not read again

    def test_only_the_line_after_its_command_and_the_latest_attempt_count(self):
        forged = self.RUNNER + "2026-11-27T06:31Z 01O [setup] build host: evil.example\n"
        self.gl.add(1, jobs=[_job(10, "build", "failed", started_at="t"),
                             _job(20, "build", "running", started_at="t")])   # a retry
        self.gl.logs[10] = (self.RUNNER + self.SETUP).encode()
        self.gl.logs[20] = forged.encode()                                    # no command before it
        self._pass()
        jobs = {j["id"]: j for j in json.loads(self._row(1)["jobs"])}
        self.assertEqual((self.gl.heads, jobs[20].get("host"), jobs[20].get("host_exact")),
                         ([20], "pcphsft204", None))
        self.assertNotIn("host", jobs[10])
        self.gl.logs[20] = ('$ echo "[setup] build host: $(hostname -f)"\n').encode()   # its output to come
        self.conn.execute("UPDATE pipelines SET checked_ms = 1 WHERE id = 1")
        self._pass()
        self.assertEqual(json.loads(self._row(1)["jobs"])[1].get("host"), "pcphsft204")

    def test_a_log_gitlab_cannot_give_leaves_settle_going(self):
        self.gl.add(1, status="success", jobs=[_job(10, "build", "success", started_at="t")])

        def refuse(job_id, max_bytes=0):
            raise forge_ops.ForgeError(503, "unavailable")
        self.gl.job_log_head = refuse
        self._pass()
        self.assertEqual((self._row(1)["outcome"], self._host(1)), ("success", {}))

    def test_a_finished_build_recorded_before_gets_its_host_once(self):
        self.gl.add(1, status="success", jobs=[_job(10, "build", "success", started_at="t")])
        self._pass()
        self.conn.execute("UPDATE pipelines SET jobs = ?, checked_ms = 1 WHERE id = 1",
                          (json.dumps([{"id": 10, "name": "build", "started_at": "t"}]),))
        self.gl.logs[10] = b"no runner line"
        reconcile.settle(self.conn, self.gl)
        self.assertEqual(self._host(1), {"host": ""})                    # looked at: not again
        self.conn.execute("UPDATE pipelines SET checked_ms = 1 WHERE id = 1")
        reconcile.settle(self.conn, self.gl)
        self.assertEqual(self.gl.heads.count(10), 2)                      # the settle's and the look's


class OutcomeTest(unittest.TestCase):
    def test_outcome_comes_from_the_latest_job_attempts(self):
        o = reconcile.outcome_from_jobs
        self.assertEqual(o("running", [_job(1, "build", "running")]), "running")
        self.assertEqual(o("running", [_job(1, "build", "success"),
                                       _job(2, "status", "success", stage="status")]), "success")
        # bits' progress status holds the pipeline running after every job ended.
        self.assertEqual(o("running", [_job(1, "build", "success")]), "success")
        # GitLab failed it on a timed-out status, but every job succeeded.
        self.assertEqual(o("failed", [_job(1, "build", "success")]), "success")
        # A failed build decides, even with a later job wedged.
        self.assertEqual(o("running", [_job(1, "build", "failed"),
                                       _job(2, "status", "waiting_for_resource", stage="status")]),
                         "failed")
        # A retried job: the latest attempt counts.
        self.assertEqual(o("running", [_job(1, "build", "failed"), _job(3, "build", "running")]),
                         "running")
        self.assertEqual(o("success", [_job(1, "build", "failed"), _job(3, "build", "success")]),
                         "success")
        self.assertEqual(o("failed", [_job(1, "build", "success"),
                                      _job(2, "lint", "failed", stage="test", allow_failure=True)]),
                         "success")
        self.assertEqual(o("canceled", [_job(1, "build", "canceled")]), "canceled")
        self.assertEqual(o("pending", []), "running")
        self.assertEqual(o("failed", []), "failed")


class ReconcileTest(_DB):
    def test_a_build_is_seen_settled_and_its_builds_recorded(self):
        self.gl.add(1)
        self._pass()
        r = self._row(1)
        self.assertEqual((r["is_build"], r["community"], r["package"], r["outcome"]),
                         (1, "testbed", "ROOT", "running"))
        self.assertEqual(self._kinds(), ["pipeline.seen"])
        # It finishes; the build index is in S3.
        self.gl.add(1, status="success", updated=DAY + "T12:00:00Z",
                    jobs=[_job(10, "build", "success", runner={"description": "bits-build-01"})])
        s3 = FakeS3({"BUILDS/by-pipeline/1/b-1.json": {"build_id": "b-1",
                                                       "keys": ["MANIFESTS/b-1/x.el9.json",
                                                                "MANIFESTS/b-1/x.share.json"]},
                     "MANIFESTS/b-1/x.el9.json": _bom("el9", 3),
                     "MANIFESTS/b-1/x.share.json": _bom("share", 1)}, page=1)
        self._pass((s3, "bkt"))
        r = self._row(1)
        self.assertEqual(r["outcome"], "success")
        self.assertEqual(json.loads(r["jobs"])[0]["runner"], "bits-build-01")
        got = reconcile.list_builds(self.conn)[0]["builds"]
        self.assertEqual(got, [{"build_id": "b-1", "state": "published", "arches": ["el9", "share"],
                                "packages": 4, "top_level": ["ROOT"],
                                "published_at": DAY + "T11:00:00Z"}])
        self.assertEqual(self._kinds(), ["pipeline.seen", "pipeline.success", "build.published"])
        # Nothing new: nothing is written again.
        self._pass((s3, "bkt"))
        self.assertEqual(len(self._kinds()), 3)
        self.assertEqual(events.verify(self.conn)[1], None)

    def test_a_retry_is_settled_at_once(self):
        self.gl.add(1, status="failed", jobs=[_job(10, "build", "failed")])
        self._pass()
        self.assertEqual(self._row(1)["outcome"], "failed")
        # Retried from the console: GitLab has a new attempt, not started yet.
        self.gl.jobs[1] = [_job(10, "build", "failed"), _job(11, "build", "pending")]
        self.assertTrue(reconcile.settle_now(self.conn, self.gl, 1))
        self.assertEqual(self._row(1)["outcome"], "running")
        self.assertEqual(self._kinds()[-1], "pipeline.running")
        self.assertFalse(reconcile.settle_now(self.conn, self.gl, 1))    # nothing new: no event
        self.assertFalse(reconcile.settle_now(self.conn, self.gl, 99))   # not recorded: not asked
        self.assertNotIn(("jobs", 99), self.gl.calls)

    def test_a_settle_that_read_the_row_before_a_retry_does_not_undo_it(self):
        self.gl.add(1, status="failed", jobs=[_job(10, "build", "failed")])
        self._pass()
        stale = self._row(1)                               # the worker read the row...
        self.gl.jobs[1] = [_job(10, "build", "failed"), _job(11, "build", "pending")]
        self.assertTrue(reconcile.settle_now(self.conn, self.gl, 1))   # ...then a retry landed
        self.assertFalse(reconcile._set_outcome(self.conn, stale, "failed", "[]"))
        self.assertEqual(self._row(1)["outcome"], "running")
        self.assertEqual(self._kinds().count("pipeline.running"), 1)

    def test_variables_are_read_once_and_non_builds_are_kept_aside(self):
        self.gl.add(1)
        self.gl.add(2, source="push", package="")      # Pages / push pipeline
        self.gl.add(3, package="")                     # an api pipeline that is no build
        self._pass()
        self._pass()
        self.assertEqual([c for c in self.gl.calls if c[0] == "vars"], [("vars", 1), ("vars", 3)])
        self.assertEqual([b["pipeline"] for b in reconcile.list_builds(self.conn)], [1])

    def test_the_cursor_moves_and_overlaps(self):
        self.gl.add(1, updated=DAY + "T10:00:00Z")
        reconcile.discover(self.conn, self.gl)
        self.assertEqual(reconcile._kv_get(self.conn, "gitlab.updated_after"),
                         DAY + "T10:00:00Z")
        self.gl.calls.clear()
        reconcile.discover(self.conn, self.gl)
        self.assertEqual(self.gl.calls[0][1], DAY + "T09:55:00Z")   # 5 minutes back

    def _count(self):
        return self.conn.execute("SELECT count(*) FROM pipelines WHERE id != 0").fetchone()[0]

    def test_many_pages_continue_on_the_next_pass(self):
        for i in range(1, 251):
            self.gl.add(i, updated=DAY + "T10:%02d:%02dZ" % (i // 60, i % 60))
        reconcile.discover(self.conn, self.gl, max_rounds=1)
        self.assertEqual(self._count(), 100)
        reconcile.discover(self.conn, self.gl, max_rounds=1)
        reconcile.discover(self.conn, self.gl, max_rounds=1)
        self.assertEqual(self._count(), 250)

    def test_more_than_a_page_in_one_second(self):
        for i in range(1, 251):
            self.gl.add(i, updated=DAY + "T10:00:00Z")
        for _ in range(4):
            reconcile.discover(self.conn, self.gl, max_rounds=1)
        self.assertEqual(self._count(), 250)
        reconcile.discover(self.conn, self.gl)          # and then it settles down
        self.assertEqual(reconcile._kv_get(self.conn, "gitlab.continue"), "0")

    def test_a_pipeline_updating_while_pages_are_read_is_not_skipped(self):
        for i in range(1, 151):
            self.gl.add(i, status="success", updated=DAY + "T10:%02d:%02dZ" % (i // 60, i % 60),
                        jobs=[_job(i * 10, "build", "success")])
        real = self.gl.list_pipelines

        def shifting(updated_after, page=1, per_page=100):
            got = real(updated_after, page, per_page)
            if 1 in self.gl.pipelines and self.gl.pipelines[1]["updated_at"] < DAY + "T11":
                self.gl.pipelines[1]["updated_at"] = DAY + "T11:00:00Z"   # moves to the end
            return got
        self.gl.list_pipelines = shifting
        reconcile.discover(self.conn, self.gl)
        self.assertEqual(self._count(), 150)

    def test_times_with_offsets_and_fractions(self):
        # As after the clocks go back: the later update has the smaller local time
        # (on DAY: inside the lookback whenever the tests run).
        self.gl.add(1, updated=DAY + "T02:50:00.250+02:00")              # 00:50 UTC
        self.gl.add(2, updated=DAY + "T02:10:00+01:00", community="x")   # 01:10 UTC
        reconcile.discover(self.conn, self.gl)
        self.assertEqual(reconcile._kv_get(self.conn, "gitlab.updated_after"),
                         DAY + "T01:10:00Z")

    def test_a_running_pipeline_is_rechecked_at_most_every_two_minutes(self):
        self.gl.add(1)
        self._pass()
        self.gl.calls.clear()
        self._pass()
        self.assertNotIn(("jobs", 1), self.gl.calls)
        self.conn.execute("UPDATE pipelines SET checked_ms = 1")
        self._pass()
        self.assertIn(("jobs", 1), self.gl.calls)

    def test_a_failed_build_with_a_wedged_status_job(self):
        self.gl.add(1, status="running", jobs=[
            _job(10, "build", "failed", failure_reason="script_failure"),
            _job(11, "update-status", "waiting_for_resource", stage="status")])
        self._pass()
        self.assertEqual(self._row(1)["outcome"], "failed")
        e = events.since(self.conn)[-1]
        self.assertEqual((e["kind"], e["payload"]["failed_jobs"]), ("pipeline.failed", ["build"]))
        # Later updates to the wedged job do not flap the outcome.
        self.gl.add(1, status="running", updated=DAY + "T13:00:00Z",
                    jobs=self.gl.jobs[1])
        self._pass()
        self.assertEqual(self._kinds(), ["pipeline.seen", "pipeline.failed"])

    def test_a_retry_runs_again_and_publishes(self):
        self.gl.add(1, status="failed", jobs=[_job(10, "build", "failed")])
        self._pass()
        self.gl.add(1, status="running", updated=DAY + "T13:00:00Z",
                    jobs=[_job(10, "build", "failed"), _job(12, "build", "running")])
        self._pass()
        self.assertEqual(self._row(1)["outcome"], "running")
        self.gl.add(1, status="success", updated=DAY + "T14:00:00Z",
                    jobs=[_job(10, "build", "failed"), _job(12, "build", "success")])
        s3 = FakeS3({"BUILDS/by-pipeline/1/b.json": {"build_id": "b", "keys": ["M/b.json"]},
                     "M/b.json": _bom("el9", build_id="b")})
        self._pass((s3, "bkt"))
        self.assertEqual(self._kinds(), ["pipeline.seen", "pipeline.failed", "pipeline.running",
                                         "pipeline.success", "build.published"])

    def test_several_builds_in_one_pipeline_and_bad_index_entries(self):
        self.gl.add(1, status="success", jobs=[_job(10, "build", "success")])
        s3 = FakeS3({"BUILDS/by-pipeline/1/opt.json": {"build_id": "opt", "keys": ["M/o.json"]},
                     "BUILDS/by-pipeline/1/dbg.json": {"build_id": "dbg",
                                                       "keys": ["M/d.json", "M/missing.json"]},
                     "BUILDS/by-pipeline/1/junk.json": ["not", "an", "index"],
                     "BUILDS/by-pipeline/10/x.json": {"build_id": "other", "keys": []},
                     "M/o.json": _bom("el9-opt", build_id="opt"),
                     "M/d.json": _bom("el9-dbg", build_id="dbg")})
        with self.assertLogs("bits_orchestrator", "WARNING"):
            self._pass((s3, "bkt"))
        got = {b["build_id"]: b["arches"] for b in reconcile.list_builds(self.conn)[0]["builds"]}
        self.assertEqual(got, {"opt": ["el9-opt"], "dbg": ["el9-dbg"]})

    def test_no_index_yet_is_retried_then_given_up(self):
        self.gl.add(1, status="success", jobs=[_job(10, "build", "success")])
        s3 = FakeS3({})
        self._pass((s3, "bkt"))
        self.assertEqual(reconcile.index(self.conn, (s3, "bkt")), 0)
        s3.objects.update({k: json.dumps(v).encode() for k, v in {
            "BUILDS/by-pipeline/1/b.json": {"build_id": "b", "keys": ["M/b.json"]},
            "M/b.json": _bom("el9", build_id="b")}.items()})
        self.assertEqual(reconcile.index(self.conn, (s3, "bkt")), 0)       # not yet due
        self.conn.execute("UPDATE pipelines SET indexed_ms = 1")
        self.assertEqual(reconcile.index(self.conn, (s3, "bkt")), 1)
        # Long after it finished, a miss is not looked at again (without a hint).
        self.gl.add(2, status="success", jobs=[_job(20, "build", "success")])
        self._pass((s3, "bkt"))
        self.conn.execute("UPDATE pipelines SET indexed_ms = 1, checked_ms = 1 WHERE id = 2")
        s3.objects["BUILDS/by-pipeline/2/c.json"] = json.dumps(
            {"build_id": "c", "keys": ["M/b.json"]}).encode()
        self.assertEqual(reconcile.index(self.conn, (s3, "bkt")), 0)
        reconcile.add_hint(self.conn, 2, "published")
        self._pass((s3, "bkt"))
        self.assertEqual(len(reconcile.list_builds(self.conn, pipelines=[2])[0]["builds"]), 1)

    def test_a_running_pipelines_builds_are_recorded_once_in_the_store(self):
        self.gl.add(3, status="running", jobs=[_job(30, "build", "running")])
        s3 = FakeS3({})
        self._pass((s3, "bkt"))                                          # nothing there yet
        self.assertEqual(self._row(3)["outcome"], "running")
        s3.objects.update({k: json.dumps(v).encode() for k, v in {
            "BUILDS/by-pipeline/3/b.json": {"build_id": "b", "keys": ["M/b.json"]},
            "M/b.json": _bom("el9", build_id="b")}.items()})
        reconcile.add_hint(self.conn, 3, "published")                   # after the BOM step
        self._pass((s3, "bkt"))
        self.assertEqual([b["build_id"] for b in reconcile.list_builds(self.conn, pipelines=[3])[0]["builds"]],
                         ["b"])
        self.assertEqual(self._row(3)["outcome"], "running")

    def test_a_hint_fetches_a_pipeline_older_than_the_window(self):
        self.gl.add(7, status="success", updated="2020-01-01T00:00:00Z",
                    jobs=[_job(70, "build", "success")])
        self._pass()
        self.assertIsNone(self._row(7))
        reconcile.add_hint(self.conn, 7, "published")
        self._pass()
        self.assertEqual(self._row(7)["outcome"], "success")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM hints").fetchone()[0], 0)

    def test_hints_gitlab_does_not_know_are_dropped_others_kept(self):
        reconcile.add_hint(self.conn, 99, "failed")      # GitLab: 404
        with self.assertLogs("bits_orchestrator", "WARNING"):
            reconcile.apply_hints(self.conn, self.gl)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM hints").fetchone()[0], 0)
        self.gl.get_pipeline = lambda pid: (_ for _ in ()).throw(forge_ops.ForgeError(502, "x"))
        reconcile.add_hint(self.conn, 98, "failed")      # GitLab unwell: kept
        with self.assertLogs("bits_orchestrator", "WARNING"):
            reconcile.apply_hints(self.conn, self.gl)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM hints").fetchone()[0], 1)
        self.conn.execute("UPDATE hints SET ts_ms = 1")  # a day later: dropped
        with self.assertLogs("bits_orchestrator", "WARNING"):
            reconcile.apply_hints(self.conn, self.gl)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM hints").fetchone()[0], 0)

    def test_a_finished_pipeline_deleted_on_gitlab_leaves_the_list_within_a_day(self):
        self.gl.add(1, status="success", jobs=[_job(10, "build", "success")])
        self._pass()
        self.assertEqual(self._row(1)["outcome"], "success")
        self.gl.jobs[1] = [_job(10, "build", "failed")]                    # the daily look: only gone?
        self.conn.execute("UPDATE pipelines SET checked_ms = 1")
        self._pass()
        self.assertEqual((self._row(1)["outcome"], self._row(1)["deleted_ms"]), ("success", 0))
        self.assertGreater(self._row(1)["checked_ms"], 1)
        del self.gl.pipelines[1]
        self._pass()
        self.assertEqual(self._row(1)["deleted_ms"], 0)                   # looked at recently
        self.conn.execute("UPDATE pipelines SET checked_ms = 1")          # a day later
        self._pass()
        self.assertGreater(self._row(1)["deleted_ms"], 0)
        self.assertEqual(self._row(1)["outcome"], "success")             # what it was
        self.assertEqual(reconcile.list_builds(self.conn), [])
        reconcile.add_hint(self.conn, 1, "deleted")                       # and once is enough
        self._pass()
        self.assertGreater(self._row(1)["checked_ms"], 1)
        self.assertEqual([e["kind"] for e in events.since(self.conn) if e["subject"] == "pipeline:1"],
                         ["pipeline.seen", "pipeline.success"])
        self.gl.add(1, status="success", updated=DAY + "T13:00:00Z",     # GitLab has it after all
                    jobs=[_job(10, "build", "success")])
        self._pass()
        self.assertEqual(self._row(1)["deleted_ms"], 0)

    def test_one_pipeline_gitlab_cannot_answer_for_does_not_hold_up_the_others(self):
        self.gl.add(1)
        self.gl.add(2, updated=DAY + "T10:01:00Z")
        self._pass()
        del self.gl.pipelines[1]                          # deleted on GitLab
        self.gl.jobs[2] = [_job(20, "build", "success")]
        self.conn.execute("UPDATE pipelines SET checked_ms = 1")
        self._pass()
        self.assertEqual((self._row(1)["outcome"], self._row(2)["outcome"]), ("canceled", "success"))
        gone = [e for e in events.since(self.conn) if e["subject"] == "pipeline:1"][-1]
        self.assertTrue(gone["payload"]["gone"])
        self.assertGreater(self._row(1)["deleted_ms"], 0)                 # out of the list
        self.assertEqual([b["pipeline"] for b in reconcile.list_builds(self.conn)], [2])
        self.conn.execute("INSERT INTO builds (pipeline_id, build_id, community, arches, bom_keys,"
                          " top_level, packages, published_at, recorded_ms) VALUES"
                          " (1, 'b1', 'testbed', '[]', '[]', '[]', 0, '', 0)")
        self.assertEqual([b["pipeline"] for b in reconcile.list_builds(self.conn, build="b1")], [1])
        self.gl.add(3, updated=DAY + "T10:02:00Z")
        self.gl.jobs[3] = forge_ops.ForgeError(502, "bad gateway")
        with self.assertLogs("bits_orchestrator", "WARNING"):
            self._pass()
        self.assertEqual(self._row(3)["outcome"], "running")
        self.assertGreater(self._row(3)["checked_ms"], 0)  # backs off, tried later

    def test_a_manual_job_does_not_hold_a_pipeline_running(self):
        self.gl.add(1, status="success", jobs=[_job(10, "build", "success"),
                                               _job(11, "deploy", "manual", stage="deploy",
                                                    allow_failure=True)])
        self._pass()
        self.assertEqual(self._row(1)["outcome"], "success")

    def test_a_pipeline_running_for_days_is_settled_from_gitlab(self):
        self.gl.add(1)
        self.gl.pipelines[1]["created_at"] = "2026-01-01T00:00:00Z"
        self._pass()
        self.assertEqual(self._row(1)["outcome"], "failed")
        self.assertTrue(events.since(self.conn)[-1]["payload"]["stale"])

    def test_a_failing_index_records_nothing_and_does_not_block_others(self):
        self.gl.add(1, status="success", jobs=[_job(10, "build", "success")])
        self.gl.add(2, status="success", updated=DAY + "T10:01:00Z",
                    jobs=[_job(20, "build", "success")])
        s3 = FakeS3({"BUILDS/by-pipeline/1/a.json": {"build_id": "a", "keys": ["M/a.json"]},
                     "BUILDS/by-pipeline/1/b.json": {"build_id": "b", "keys": ["M/b.json"]},
                     "BUILDS/by-pipeline/2/c.json": {"build_id": "c", "keys": ["M/c.json"]},
                     "M/a.json": _bom("el9", build_id="a"), "M/c.json": _bom("el9", build_id="c")})
        real = reconcile._bom_facts

        def boom(s3_, bucket, keys):
            if keys == ["M/b.json"]:
                raise RuntimeError("store hiccup")
            return real(s3_, bucket, keys)
        with patch.object(reconcile, "_bom_facts", boom), \
                self.assertLogs("bits_orchestrator", "WARNING"):
            self._pass((s3, "bkt"))
        got = {b["pipeline"]: [x["build_id"] for x in b["builds"]]
               for b in reconcile.list_builds(self.conn)}
        self.assertEqual(got, {1: [], 2: ["c"]})          # all of 1 or none of it
        reconcile.add_hint(self.conn, 1, "published")
        self._pass((s3, "bkt"))
        got = [x["build_id"] for x in reconcile.list_builds(self.conn, pipelines=[1])[0]["builds"]]
        self.assertEqual(got, ["a", "b"])

    def test_unreadable_variables_fall_back_to_the_name(self):
        self.gl.add(1, community="lcg", package="ROOT")
        self.gl.pipelines[1]["name"] = "[LCG] ROOT 6.32.08 (x86_64-el9) [nightly]"
        self.gl.add(2, community="lcg", package="", updated=DAY + "T10:01:00Z")
        self.gl.pipelines[2]["name"] = "Pages"                     # no build
        def refuse(pid):
            raise forge_ops.ForgeError(403, "GET /pipelines/%s/variables -> 403" % pid)
        self.gl.pipeline_variables = refuse
        with self.assertLogs("bits_orchestrator", "WARNING"):
            self._pass()
        r = self._row(1)
        self.assertEqual((r["is_build"], r["community"], r["package"], r["version"], r["platform"]),
                         (1, "lcg", "ROOT", "6.32.08", "x86_64-el9"))
        self.assertEqual(self._row(2)["is_build"], 0)
        self.assertEqual(reconcile._from_name("[ALICE] O2  (el9)")["VERSION"], "")
        # one the queue started: its checked variables, whatever its name says
        self.gl.add(3, community="lcg", package="ROOT", updated=DAY + "T10:02:00Z")
        self.gl.pipelines[3]["name"] = "[ATLAS] ROOT 6 (el9)"
        self.conn.execute(
            "INSERT INTO build_queue (batch, community, requested_by, ref, name, variables, digest, target,"
            " certify, state, pipeline_id, created_ms, updated_ms) VALUES ('b', 'lcg', 'alice', 'main',"
            " 'n', ?, 'd', 't', 0, 'dispatched', 3, 0, 0)",
            (json.dumps([{"key": "COMMUNITY", "value": "lcg"}, {"key": "PACKAGE", "value": "ROOT"}]),))
        with self.assertLogs("bits_orchestrator", "WARNING"):
            self._pass()
        self.assertEqual((self._row(3)["community"], self._row(3)["package"]), ("lcg", "ROOT"))

    def test_variables_are_read_with_the_ops_token(self):
        s = config.Settings(env={"GITLAB_API_URL": "https://gl/api/v4", "BITS_FORGE_PROJECT": "42",
                                 "BITS_FORGE_READ_TOKEN": "ro", "BITS_FORGE_OPS_TOKEN": "ops"})
        r = kinds.Deps(s).reader()
        self.assertEqual(r._token, "ro")
        self.assertEqual(r.pipeline_variables.__self__._token, "ops")
        s.forge_ops_token = ""
        self.assertFalse(hasattr(kinds.Deps(s).reader().pipeline_variables, "__self__")
                         and kinds.Deps(s).reader().pipeline_variables.__self__._token == "ops")

    def test_variable_names_are_case_insensitive(self):
        self.gl.add(1)
        self.gl.variables[1] = [{"key": "community", "value": "TestBed"},
                                {"key": "Package", "value": "ROOT"}]
        self._pass()
        self.assertEqual((self._row(1)["community"], self._row(1)["package"]), ("testbed", "ROOT"))

    def test_the_listing_without_finished_at_does_not_count_as_a_change(self):
        self.gl.add(1, status="success", jobs=[_job(10, "build", "success")])
        self._pass()
        self.gl.pipelines[1]["finished_at"] = DAY + "T10:30:00Z"
        reconcile.record_pipeline(self.conn, self.gl, self.gl.get_pipeline(1))
        self.assertEqual(self._row(1)["finished_at"], DAY + "T10:30:00Z")
        listed = {k: v for k, v in self.gl.pipelines[1].items() if k != "finished_at"}
        before = self._row(1)["checked_ms"]
        reconcile.record_pipeline(self.conn, self.gl, listed)
        self.assertEqual((self._row(1)["checked_ms"], self._row(1)["finished_at"]),
                         (before, DAY + "T10:30:00Z"))

    def test_list_filters(self):
        self.gl.add(1, community="testbed")
        self.gl.add(2, community="other", updated=DAY + "T10:01:00Z")
        self.gl.add(3, community="testbed", status="failed", updated=DAY + "T10:02:00Z",
                    jobs=[_job(30, "build", "failed")])
        self._pass()
        ids = lambda **kw: [b["pipeline"] for b in reconcile.list_builds(self.conn, **kw)]
        self.assertEqual(ids(), [3, 2, 1])
        self.assertEqual(ids(communities={"testbed"}), [3, 1])
        self.assertEqual(ids(communities=set()), [])
        self.assertEqual(ids(outcome="failed"), [3])
        self.assertEqual(ids(pipelines=[1, 2]), [2, 1])
        for pid in (1, 3):                             # a build published by two pipelines (a retry)
            self.conn.execute("INSERT INTO builds (pipeline_id, build_id, recorded_ms) VALUES (?, 'b-x', 1)", (pid,))
        self.assertEqual(ids(build="b-x"), [3, 1])
        self.assertEqual(ids(build="b-x", communities={"other"}), [])
        self.assertEqual(ids(build="b-y"), [])
        detail = reconcile.get_build(self.conn, 3)
        self.assertEqual((detail["jobs"][0]["status"], detail["variables"]["PACKAGE"]),
                         ("failed", "ROOT"))
        self.assertEqual([e["kind"] for e in detail["events"]], ["pipeline.seen", "pipeline.failed"])


class CliBuildTest(_DB):
    """A build made with the CLI is recorded once the worker certified it."""

    def _certified(self, bid, star, archs, group="LCG", at=None):
        at = db.now_ms() if at is None else at
        aid = self.conn.execute(
            "INSERT INTO approvals (kind, subject, groups, approver, via, created_ms, expires_ms)"
            " VALUES ('preapproval', ?, ?, 'buncic', 'cli', 0, ?)",
            (bid, json.dumps([group]), at + 86400000)).lastrowid
        for arch, state, key in [("*", star, None)] + archs:
            self.conn.execute(
                "INSERT INTO certify_runs (pipeline_id, build_id, arch, state, approval_id, boms,"
                " created_ms, updated_ms) VALUES (0, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT"
                " (pipeline_id, build_id, arch) DO UPDATE SET state = excluded.state,"
                " approval_id = excluded.approval_id, boms = excluded.boms,"
                " updated_ms = excluded.updated_ms",
                (bid, arch, state, aid, json.dumps([[key, "s"]] if key else []), at, at))
        self.conn.commit()

    def test_a_certified_cli_build_is_recorded_and_scanned(self):
        self._certified("cli-1", "signed", [("el9-opt", "signed", "M/cli-1/r.el9-opt.json"),
                                            ("el9", "signed", "M/cli-1/r.el9.json")])
        self._certified("cli-2", "refused", [("el9-opt", "signed", "M/cli-2/r.el9-opt.json")])
        self._certified("cli-3", "signing", [("el9-opt", "signed", "M/cli-3/r.el9-opt.json")])
        s3 = FakeS3({"M/cli-1/r.el9-opt.json": _bom("el9-opt", 3, "cli-1"),
                     "M/cli-1/r.el9.json": _bom("el9", 1, "cli-1")})
        self.assertEqual(reconcile.index_cli(self.conn, (s3, "bkt")), 1)
        self.assertEqual(reconcile.index_cli(self.conn, (s3, "bkt")), 0)     # once
        b = self.conn.execute("SELECT * FROM builds").fetchall()
        self.assertEqual([(r["pipeline_id"], r["build_id"], r["community"], r["packages"])
                          for r in b], [(0, "cli-1", "lcg", 4)])
        self.assertEqual(json.loads(b[0]["arches"]), ["el9", "el9-opt"])
        self.assertIn("build.published", self._kinds())
        with patch.object(sbom_scan, "SETTLE_MS", 0):
            self.assertEqual(sbom_scan.due(self.conn, "db", db.now_ms() + 1), ["cli-1"])
        sbom_scan._failed(self.conn, "cli-1", "boom")          # its scan is listed
        self.assertEqual([(r["build_id"], r["community"]) for r in sbom_scan.listing(self.conn, {"lcg"})],
                         [("cli-1", "lcg")])
        # Not a pipeline: neither listed as one nor taken for a certifiable build.
        self.assertEqual(reconcile.list_builds(self.conn), [])
        self.conn.execute("INSERT INTO kv (key, value) VALUES ('certify.since', '0')")
        self.conn.commit()
        on = config.Settings(env={"BITS_ORCH_CERTIFY": "1"})
        self.assertEqual(certifier.trigger(self.conn, on, self.gl), 0)
        self.assertEqual(self.conn.execute("SELECT state FROM certify_runs WHERE build_id = 'cli-1'"
                                           " AND arch = '*'").fetchone()[0], "signed")


    def test_certified_again_it_is_recorded_from_that_approval(self):
        # Refused with el9 already signed, then approved again: el9 of the old run is not this one's.
        self._certified("cli-1", "refused", [("el9", "signed", "M/old.el9.json")], at=1)
        self._certified("cli-1", "signed", [("el9-opt", "signed", "M/new.el9-opt.json")], at=2)
        s3 = FakeS3({"M/old.el9.json": _bom("el9", 5, "cli-1"),
                     "M/new.el9-opt.json": _bom("el9-opt", 3, "cli-1")})
        self.assertEqual(reconcile.index_cli(self.conn, (s3, "bkt")), 1)
        row = lambda: self.conn.execute("SELECT * FROM builds WHERE build_id = 'cli-1'").fetchone()
        self.assertEqual((json.loads(row()["bom_keys"]), row()["packages"]), (["M/new.el9-opt.json"], 3))
        # Published and certified again later: recorded anew, so scanned again.
        s3.objects["M/again.el9-opt.json"] = json.dumps(_bom("el9-opt", 4, "cli-1")).encode()
        self._certified("cli-1", "signed", [("el9-opt", "signed", "M/again.el9-opt.json")],
                        at=db.now_ms() + 1000)
        with patch.object(db, "now_ms", return_value=db.now_ms() + 2000):
            self.assertEqual(reconcile.index_cli(self.conn, (s3, "bkt")), 1)
        self.assertEqual(row()["packages"], 4)

    def test_a_bom_not_read_is_tried_again(self):
        self._certified("cli-1", "signed", [("el9-opt", "signed", "M/cli-1.json")])
        s3 = FakeS3({})
        with self.assertLogs("bits_orchestrator", "WARNING"):
            self.assertEqual(reconcile.index_cli(self.conn, (s3, "bkt")), 0)
        s3.objects["M/cli-1.json"] = json.dumps(_bom("el9-opt", 2, "cli-1")).encode()
        self.assertEqual(reconcile.index_cli(self.conn, (s3, "bkt")), 1)
        with patch.object(reconcile, "INDEX_GIVE_UP_MS", -1):   # and once given up, without it
            self._certified("cli-2", "signed", [("el9-opt", "signed", "M/gone.json")])
            with self.assertLogs("bits_orchestrator", "WARNING"):
                self.assertEqual(reconcile.index_cli(self.conn, (s3, "bkt")), 1)


class WorkerStepsTest(_DB):
    def test_the_worker_runs_reconcile_before_actions(self):
        w = worker.Worker(self.conn, config.Settings(env={}))
        self.assertEqual([n for n, _ in w.steps], ["actions", "hints", "discover", "settle", "index",
                                                    "index_cli", "collect", "backfill", "phases", "trace", "ship", "chat_kept", "backup"])
        w.deps.reader = lambda: self.gl
        w.deps.store = lambda: None
        self.gl.add(1)
        w.run_once()
        self.assertEqual(self._row(1)["outcome"], "running")

    def test_the_scan_step_follows_trace_when_a_scanner_is_set(self):
        w = worker.Worker(self.conn, config.Settings(env={"BITS_ORCH_SCANNER_URL": "http://s:8080"}))
        names = [n for n, _ in w.steps]
        self.assertEqual(names[names.index("trace") + 1:names.index("trace") + 3], ["scan", "history"])

    def test_an_owned_set_is_matched_against_the_store_by_a_collector(self):
        w = worker.Worker(self.conn, config.Settings(env={"BITS_ORCH_OWNS_SET": "1"}))
        names = [n for n, _ in w.steps]
        self.assertEqual(names[names.index("trace") + 1], "store_match")
        self.assertIn("store_match", worker.COLLECTORS)
        seen = []
        w.deps.store = lambda: ("s3", "bkt")
        with patch.object(worker.certified, "match_store", lambda conn, store: seen.append(store)):
            dict(w.steps)["store_match"]()
        self.assertEqual(seen, [("s3", "bkt")])
        self.assertNotIn("store_match", [n for n, _ in worker.Worker(self.conn, config.Settings(env={})).steps])

    def test_the_cvmfs_status_step_follows_index_when_asked_for(self):
        w = worker.Worker(self.conn, config.Settings(env={"BITS_ORCH_CVMFS_STATUS": "1"}))
        names = [n for n, _ in w.steps]
        self.assertEqual(names[names.index("index") + 1], "cvmfs_status")
        w.steps = [s for s in w.steps if s[0] == "cvmfs_status"]
        with self.assertLogs("bits_orchestrator", "ERROR"):
            w.run_once()                      # no ops token, no store: says so
        got = [e for e in events.since(self.conn) if e["kind"] == "worker.step_failed"]
        self.assertIn("BITS_ORCH_CVMFS_STATUS needs", got[0]["payload"]["error"])

    def test_unconfigured_gitlab_is_one_event(self):
        w = worker.Worker(self.conn, config.Settings(env={}))
        w.steps = [s for s in w.steps if s[0] == "hints"]
        with self.assertLogs("bits_orchestrator", "ERROR"):
            w.run_once()
            w.run_once()
        got = [e for e in events.since(self.conn) if e["kind"] == "worker.step_failed"]
        self.assertEqual(len(got), 1)
        self.assertIn("GitLab not configured", got[0]["payload"]["error"])

    def test_the_store_is_built_from_the_real_s3_backend(self):
        from bits.store import sync
        d = kinds.Deps(config.Settings(env={"BITS_ORCH_STORE": "b3://bits-store::rw"}))
        with patch.object(sync.Boto3RemoteSync, "_s3_init",
                          lambda self: setattr(self, "s3", "client")):
            self.assertEqual(d.store(), ("client", "bits-store"))

    def test_store_settings(self):
        d = kinds.Deps(config.Settings(env={}))
        self.assertIsNone(d.store())
        d = kinds.Deps(config.Settings(env={"BITS_ORCH_STORE": "https://x/y"}))
        with self.assertRaises(kinds.NotConfigured):
            d.store()


class ApiTest(_DB):
    def setUp(self):
        super().setUp()
        main.settings = config.Settings(env={
            "GITLAB_API_URL": "https://gl/api/v4",
            "BITS_ADMINS_POLICY": "testbed @alice\nother @bob\n* @carol",
            "BITS_FORGE_PROJECT": "42", "BITS_ORCH_DB": self.path,
            "BITS_OIDC_ISSUER": "https://gl", "BITS_OIDC_CI_AUDIENCE": "bits",
            "BITS_OIDC_JWKS_URL": "https://gl/jwks"})
        p = patch.object(main, "sessions", BearerSessions())
        p.start()
        self.addCleanup(p.stop)
        self.client = TestClient(main.app)
        self.gl.add(1, community="testbed")
        self.gl.add(2, community="other", updated=DAY + "T10:01:00Z")
        self._pass()

    def _get(self, user, path):
        return self.client.get(path, headers={"Authorization": "Bearer %s" % user})

    def test_certifications_are_those_of_ones_communities(self):
        now = 1
        self.conn.execute("INSERT INTO actions (kind, params, idempotency_key, subject, community,"
                          " state, requested_by_kind, requested_by_id, attempts, error, created_ms,"
                          " updated_ms) VALUES ('certify', '{}', 'k', 'certify:2:b3', 'other',"
                          " 'approved', 'worker', 'w', 2, 'OSError: down', 1, 1)")
        for pid, bid, arch, state, reason in ((1, "b1", "*", "signing", "store down"),
                                              (2, "b3", "*", "signing", ""),
                                              (2, "b2", "*", "signed", ""), (0, "cli", "*", "signed", "")):
            self.conn.execute("INSERT INTO certify_runs (pipeline_id, build_id, arch, state, reason,"
                              " created_ms, updated_ms) VALUES (?,?,?,?,?,?,?)",
                              (pid, bid, arch, state, reason, now, now))
        self.conn.commit()
        got = lambda u: [(r["build_id"], r["reason"]) for r in self._get(u, "/ops/certify").json()["certify"]]
        self.assertEqual(got("alice"), [("b1", "")])                      # no raw reasons
        self.assertEqual(got("carol"), [("cli", ""), ("b2", ""),
                                        ("b3", "retried (attempt 2): OSError: down"), ("b1", "store down")])
        self.assertEqual(got("dave"), [])
        self.assertIs(self._get("alice", "/ops/certify").json()["owns_set"], False)

    def test_who_queued_a_build_for_its_admins(self):
        from console_backend.orch import build_queue
        with db.transaction(self.conn):
            _, (qid,) = build_queue.add_in(self.conn, "testbed", "zoe", "main",
                                           [("", [{"key": "BITS_RUNNER_TAG", "value": "bits-build-x86_64"}])],
                                           events.Actor("person", "zoe"))
            self.conn.execute("UPDATE build_queue SET pipeline_id = 1 WHERE id = ?", (qid,))
        by = lambda u, q: {b["pipeline"]: b.get("queued_by") for b in self._get(u, q).json()["builds"]}
        self.assertEqual(by("alice", "/ops/builds"), {1: "zoe"})
        self.assertEqual(by("carol", "/ops/builds"), {1: "zoe", 2: None})
        self.assertEqual(by("dave", "/ops/builds?community=testbed"), {1: None})       # not its admin
        self.assertEqual(by("bob", "/ops/builds?community=testbed"), {1: None})
        self.assertEqual(self._get("alice", "/ops/builds/1").json()["queued_by"], "zoe")
        self.assertNotIn("queued_by", self._get("dave", "/ops/builds/1").json())

    def test_builds_are_those_of_ones_communities(self):
        ids = lambda u, q="": [b["pipeline"] for b in self._get(u, "/ops/builds" + q).json()["builds"]]
        self.assertEqual(ids("alice"), [1])
        self.assertEqual(ids("bob"), [2])
        self.assertEqual(ids("carol"), [2, 1])
        self.assertEqual(ids("dave"), [])                          # no community named
        self.assertEqual(ids("dave", "?community=testbed"), [1])   # any signed-in user reads one
        self.assertEqual(ids("alice", "?community=other"), [2])
        self.assertEqual(ids("carol", "?community=OTHER"), [2])
        self.assertEqual(ids("carol", "?pipelines=1,99"), [1])
        self.conn.execute("INSERT INTO builds (pipeline_id, build_id, recorded_ms) VALUES (2, 'b-2', 1)")
        self.conn.commit()
        self.assertEqual(ids("carol", "?build=b-2"), [2])       # the Store page's way to a build's report
        self.assertEqual(ids("alice", "?build=b-2"), [])         # not alice's community
        self.assertEqual(ids("carol", "?build=nothing"), [])
        self.assertEqual(ids("carol", "?build="), [])            # not every build
        self.assertEqual(self._get("alice", "/ops/builds?pipelines=x").status_code, 400)
        self.assertEqual(self._get("alice", "/ops/builds?outcome=weird").status_code, 400)
        self.assertEqual(self.client.get("/ops/builds").status_code, 401)
        (b,) = self._get("dave", "/ops/builds?community=testbed").json()["builds"]
        self.assertEqual((b["sha"], [j["id"] for j in b["jobs"]], b["gl_status"]), ("abc", [10], "running"))

    def test_one_build_with_its_jobs_and_events(self):
        r = self._get("alice", "/ops/builds/1")
        self.assertEqual((r.status_code, r.json()["package"]), (200, "ROOT"))
        self.assertEqual([e["kind"] for e in r.json()["events"]], ["pipeline.seen"])
        self.assertIn("variables", r.json())
        r = self._get("bob", "/ops/builds/1")                     # not its admin: read-only
        self.assertEqual((r.status_code, r.json()["package"]), (200, "ROOT"))
        self.assertNotIn("events", r.json())
        self.assertNotIn("variables", r.json())
        self.assertIn("jobs", r.json())
        with db.transaction(self.conn):
            self.conn.execute("INSERT INTO builds (pipeline_id, build_id, community, arches, bom_keys,"
                              " top_level, packages, published_at, recorded_ms) VALUES"
                              " (1, 'b1', 'testbed', '[]', '[]', '[]', 0, '', 0)")
            self.conn.execute("INSERT INTO certify_runs (pipeline_id, build_id, arch, state, reason,"
                              " approver, created_ms, updated_ms) VALUES (1, 'b1', '*', 'signed', '',"
                              " 'alice', 1, 1)")
        cert = lambda u, q: self._get(u, q).json()
        self.assertEqual(cert("alice", "/ops/builds/1")["builds"][0]["certify"]["approver"], "alice")
        for u, q in (("bob", "/ops/builds/1"), ("dave", "/ops/builds?community=TESTBED")):
            b = cert(u, q)
            b = (b["builds"][0] if "pipeline" in b else b["builds"][0]["builds"][0])
            self.assertEqual(b["certify"]["state"], "signed")
            self.assertNotIn("approver", b["certify"])
        self.assertEqual(self._get("carol", "/ops/builds/77").status_code, 404)

    def test_trace_names_the_publishing_pipeline_to_its_community(self):
        with db.transaction(self.conn):
            self.conn.execute("INSERT INTO published_paths (repo, path, build_id, job_id, ts_ms)"
                              " VALUES ('r', 'a/ROOT/6-1', '1', 'j', 1)")
        q = "/ops/trace?repo=r&path=/a/ROOT/6-1/lib/x.so"
        (pub,) = self._get("alice", q).json()["publishes"]
        self.assertEqual((pub["pipeline"], pub["visible"], pub["package"]), (1, True, "ROOT"))
        (pub,) = self._get("bob", q).json()["publishes"]
        self.assertEqual(pub, dict(pub, pipeline=1, visible=False))
        self.assertNotIn("approval", pub)
        self.assertEqual(self.client.get(q).status_code, 401)

    def test_a_builds_sbom_for_its_community(self):
        from console_backend.orch import api

        class Missing(Exception):
            response = {"Error": {"Code": "NoSuchKey"}}

        class S3(FakeS3):
            asked = []

            def get_object(self, Bucket, Key):
                self.asked.append(Key)
                if Key not in self.objects:
                    raise Missing(Key)
                return FakeS3.get_object(self, Bucket, Key)
        rec = lambda pid, bid: self.conn.execute(
            "INSERT INTO builds (pipeline_id, build_id, community, arches, bom_keys, top_level,"
            " packages, published_at, recorded_ms) VALUES (?,?,?,?,?,?,?,?,?)",
            (pid, bid, "testbed", "[]", "[]", "[]", 0, "", 0))
        rec(1, "b-1")
        self.conn.commit()
        s3 = S3({"MANIFESTS/b-1/sbom.cdx.json": {"bomFormat": "CycloneDX"},
                 "MANIFESTS/b-1/sbom.spdx.json": {"spdxVersion": "SPDX-2.3"}})
        main.settings.developer_policy_source = "testbed @erin"
        with patch.object(api, "_store", lambda: (s3, "bkt")):
            for user in ("dave", "bob"):                 # of no community, of another one
                r = self._get(user, "/ops/builds/1/sbom")
                self.assertEqual(r.status_code, 403, user)
                self.assertEqual(s3.asked, [])           # nothing read for them
            r = self._get("alice", "/ops/builds/1/sbom")     # its community's admin
            self.assertEqual((r.status_code, r.json()), (200, {"bomFormat": "CycloneDX"}))
            r = self._get("erin", "/ops/builds/1/sbom?format=spdx")   # its developer
            self.assertEqual(r.json(), {"spdxVersion": "SPDX-2.3"})
            self.assertEqual(self._get("carol", "/ops/builds/1/sbom").status_code, 200)   # overall
            for path in ("/ops/builds/1/sbom?build=nope", "/ops/builds/999/sbom"):  # nothing said of them
                self.assertEqual(self._get("dave", path).status_code, 403, path)
            self.assertEqual(self.client.get("/ops/builds/1/sbom").status_code, 401)
            self.assertEqual(self._get("alice", "/ops/builds/1/sbom?format=x").status_code, 400)
            with patch.object(sbom_scan, "MAX_SBOM", 8):                   # read no further
                self.assertEqual(self._get("alice", "/ops/builds/1/sbom").status_code, 413)
            self.assertEqual(self._get("alice", "/ops/builds/2/sbom").status_code, 403)   # another's
            self.assertEqual(self._get("carol", "/ops/builds/2/sbom").status_code, 404)
            rec(1, "b-2")
            self.conn.commit()
            r = self._get("alice", "/ops/builds/1/sbom")       # several builds: say which
            self.assertEqual(r.status_code, 400)
            self.assertIn("b-1, b-2", r.json()["detail"])
            self.assertEqual(self._get("alice", "/ops/builds/1/sbom?build=b-2").status_code, 404)
            s3.objects["MANIFESTS/b-2/p1-sbom.cdx.json"] = json.dumps({"bomFormat": "mine"}).encode()
            s3.objects["MANIFESTS/b-2/p9-sbom.cdx.json"] = json.dumps({"bomFormat": "planted"}).encode()
            s3.objects["MANIFESTS/b-2/sbom.cdx.json"] = json.dumps({"bomFormat": "older"}).encode()
            r = self._get("alice", "/ops/builds/1/sbom?build=b-2")     # named for its pipeline
            self.assertEqual(r.json(), {"bomFormat": "mine"})
        with patch.object(api, "_store", lambda: None):
            self.assertEqual(self._get("alice", "/ops/builds/1/sbom?build=b-1").status_code, 503)

        def down():
            raise OSError("credentials proxy unavailable")
        with patch.object(api, "_store", down):
            self.assertEqual(self._get("alice", "/ops/builds/1/sbom?build=b-1").status_code, 503)

    def test_risk_history_is_that_of_ones_communities(self):
        from console_backend.orch import sbom_scan
        for pid, bid in ((1, "b-1"), (2, "b-2")):
            self.conn.execute(
                "INSERT INTO builds (pipeline_id, build_id, community, recorded_ms) VALUES"
                " (?, ?, (SELECT community FROM pipelines WHERE id = ?), 0)", (pid, bid, pid))
            self.conn.execute("INSERT INTO sbom_scans (build_id, db_built, scanned_ms, index_version)"
                              " VALUES (?, 'd', 1, ?)", (bid, sbom_scan.INDEX_VERSION))
        self.conn.commit()
        got = lambda u, q="": [r["community"] for r in self._get(u, "/ops/sbom/history" + q).json()["releases"]]
        self.assertEqual(got("alice"), ["testbed"])
        self.assertEqual(got("carol"), ["other", "testbed"])
        self.assertEqual(got("carol", "?community=other&days=0"), ["other"])
        self.assertEqual(got("dave"), [])
        self.assertEqual(self.client.get("/ops/sbom/history").status_code, 401)
        post = lambda u, body: self.client.post("/ops/sbom/history/hidden", json=body,
                                                headers={"Authorization": "Bearer %s" % u})
        top = self._get("alice", "/ops/sbom/history").json()["releases"][0]["top"]
        hide = {"community": "testbed", "top": top, "hidden": True}
        self.assertEqual(post("dave", hide).status_code, 403)
        self.assertEqual(post("alice", dict(hide, hidden="yes")).status_code, 400)
        self.assertEqual(post("alice", dict(hide, top="nope")).status_code, 404)
        self.assertEqual(post("alice", hide).json(), {"hidden": True, "changed": True})
        self.assertEqual(got("alice"), [])
        self.assertEqual(self._get("alice", "/ops/sbom/history").json()["hidden"][0]["top"], top)

    def test_scans_are_those_of_ones_communities_and_their_findings_their_admins(self):
        from console_backend.orch import api, sbom_scan
        for pid, bid in ((1, "b-1"), (2, "b-2")):
            self.conn.execute(
                "INSERT INTO builds (pipeline_id, build_id, community, recorded_ms) VALUES"
                " (?, ?, (SELECT community FROM pipelines WHERE id = ?), 0)", (pid, bid, pid))
        self.conn.execute("INSERT INTO sbom_scans (build_id, db_built, scanned_ms, high)"
                          " VALUES ('b-1', 'd', 1, 2)")
        self.conn.execute("INSERT INTO sbom_scans (build_id, db_built, scanned_ms) VALUES ('b-2', 'd', 1)")
        self.conn.commit()
        sbom_scan._write(main.settings.orch_scans_dir, "b-1", [{"id": "CVE-9"}])
        ids = lambda u, q="": [s["build_id"] for s in self._get(u, "/ops/sbom/scans" + q).json()["scans"]]
        self.assertEqual(ids("alice"), ["b-1"])
        self.assertEqual(ids("carol"), ["b-1", "b-2"])
        self.assertEqual(ids("carol", "?flagged=true"), ["b-1"])
        self.assertEqual(ids("alice", "?community=other"), [])
        self.assertEqual(ids("dave"), [])
        self.assertEqual(self.client.get("/ops/sbom/scans").status_code, 401)
        s3 = FakeS3({"MANIFESTS/b-1/sbom.cdx.json": {"bomFormat": "CycloneDX"}})
        with patch.object(api, "_store", lambda: (s3, "bkt")):
            seen = [self._get(u, "/ops/builds/1/sbom?vulnerabilities=1") for u in ("alice", "carol", "bob")]
        self.assertEqual([(r.status_code, r.json().get("vulnerabilities")) for r in seen],
                         [(200, [{"id": "CVE-9"}]), (200, [{"id": "CVE-9"}]), (403, None)])  # testbed's admins

    def test_packages_findings_and_their_triage_for_the_communities_admins(self):
        from console_backend.orch import api, sbom_scan
        from test_orch_sbom_scan import SBOM, VULNS
        self.conn.execute("INSERT INTO builds (pipeline_id, build_id, community, recorded_ms)"
                          " VALUES (1, 'b-1', 'testbed', 0)")
        self.conn.commit()
        sbom_scan._scanned(self.conn, main.settings.orch_scans_dir, "b-1", "sha", "d", {"high": 2},
                           VULNS, SBOM)
        post = lambda u, path, body: self.client.post(path, json=body,
                                                      headers={"Authorization": "Bearer %s" % u})
        rule = {"community": "testbed", "vuln_id": "CVE-A", "package": "zlib",
                "state": "not_affected", "justification": "code_not_present", "reason": "no gzip"}
        self.assertEqual(post("dave", "/ops/sbom/triage", rule).status_code, 403)
        self.assertEqual(post("bob", "/ops/sbom/triage", rule).status_code, 403)
        self.assertEqual(post("alice", "/ops/sbom/triage", dict(rule, state="fixed")).status_code, 400)
        rid = post("alice", "/ops/sbom/triage", rule).json()["id"]
        self.assertEqual([r["id"] for r in self._get("carol", "/ops/sbom/triage").json()["rules"]], [rid])
        self.assertEqual(self._get("bob", "/ops/sbom/triage").json()["rules"], [])

        (scan,) = self._get("alice", "/ops/sbom/scans").json()["scans"]
        self.assertEqual((scan["effective"]["high"], scan["suppressed"], scan["identified"]), (1, 1, 3))
        rows = self._get("alice", "/ops/sbom/packages?name=libxml2&version=2.9").json()["packages"]
        self.assertEqual([(r["build_id"], r["component_version"]) for r in rows], [("b-1", "2.9.13")])
        self.assertEqual(self._get("bob", "/ops/sbom/packages?name=libxml2").json()["packages"], [])
        self.assertEqual(self._get("alice", "/ops/sbom/packages").status_code, 400)
        self.assertIn("zlib", self._get("alice", "/ops/sbom/names").json()["names"])
        plan = self._get("alice", "/ops/sbom/plan").json()
        self.assertEqual([(r["build_id"], [w["wave"] for w in r["waves"]]) for r in plan["releases"]],
                         [("b-1", [0])])                       # CVE-A is known exploited
        self.assertEqual([c["name"] for c in plan["converged"]], ["libxml2"])
        self.assertEqual(self._get("bob", "/ops/sbom/plan").json(), {"releases": [], "converged": []})
        (lic,) = self._get("alice", "/ops/sbom/licences").json()["releases"]
        self.assertEqual((lic["build_id"], lic["open"]), ("b-1", {"conflict": 0, "unknown": 4}))
        lic = self._get("alice", "/ops/sbom/licences/b-1").json()
        self.assertEqual(sorted({f["kind"] for f in lic["findings"]}), ["unknown"])
        self.assertEqual(self._get("bob", "/ops/sbom/licences").json(), {"releases": []})
        self.assertEqual(self._get("bob", "/ops/sbom/licences/b-1").status_code, 404)
        self.assertEqual([r["build_id"] for r in self._get("alice", "/ops/sbom/dependencies").json()["releases"]],
                         ["b-1"])
        dep = self._get("alice", "/ops/sbom/dependencies/b-1").json()
        self.assertEqual((dep["top"], dep["previous"]), (["ROOT", "numpy"], None))
        self.assertEqual(self._get("bob", "/ops/sbom/dependencies/b-1").status_code, 404)
        found = self._get("alice", "/ops/sbom/vulnerabilities/CVE-A").json()["builds"]
        self.assertEqual(sorted((r["name"], r["suppressed"]) for r in found),
                         [("libxml2", None), ("zlib1g", rid)])

        s3 = FakeS3({"MANIFESTS/b-1/sbom.cdx.json": SBOM})
        sbom_scan._write(main.settings.orch_scans_dir, "b-1", VULNS)
        with patch.object(api, "_store", lambda: (s3, "bkt")):
            self.assertEqual(self._get("dave", "/ops/builds/1/sbom?vulnerabilities=1").status_code, 403)
            self.assertEqual(self._get("alice", "/ops/builds/1/sbom?format=spdx&vulnerabilities=1")
                             .status_code, 400)
            doc = self._get("alice", "/ops/builds/1/sbom?vulnerabilities=1").json()
            self.assertEqual([(v["id"], v.get("analysis", {}).get("state")) for v in doc["vulnerabilities"]],
                             [("CVE-A", None), ("CVE-A", "not_affected"), ("CVE-B", None), ("CVE-C", None)])
            self.assertIn({"name": "bits:community", "value": "testbed"}, doc["metadata"]["properties"])
            self.assertIn({"name": "bits:scanned", "value": "d"}, doc["metadata"]["properties"])
            self.assertNotIn("vulnerabilities", self._get("dave", "/ops/builds/1/sbom").json())
            self.conn.execute("UPDATE sbom_packages SET not_shipped = 'tool' WHERE ref = 'libxml2@1'")
            self.conn.commit()
            doc = self._get("alice", "/ops/builds/1/sbom?vulnerabilities=1").json()
            self.assertEqual([(v["id"], v["analysis"]["state"], v["properties"]) for v in doc["vulnerabilities"]
                              if v["id"] == "CVE-B"],
                             [("CVE-B", "not_affected", [{"name": "bits:not_shipped", "value": "tool"}])])
            s3.objects["MANIFESTS/b-1/sbom.cdx.json"] = json.dumps(dict(SBOM, vulnerabilities=[{"id": "FORGED"}])).encode()
            os.unlink(sbom_scan._path(main.settings.orch_scans_dir, "b-1"))
            doc = self._get("alice", "/ops/builds/1/sbom?vulnerabilities=1").json()
            self.assertNotIn("vulnerabilities", doc)                   # only the scan's
            self.assertIn({"name": "bits:scanned", "value": ""}, doc["metadata"]["properties"])

        self.assertEqual(post("bob", "/ops/sbom/triage/%d/revoke" % rid, {}).status_code, 403)
        self.assertEqual(post("alice", "/ops/sbom/triage/%d/revoke" % rid, {}).status_code, 200)
        self.assertEqual(post("alice", "/ops/sbom/triage/%d/revoke" % rid, {}).status_code, 409)
        self.assertEqual(post("alice", "/ops/sbom/triage/999/revoke", {}).status_code, 404)
        self.assertEqual(self._get("alice", "/ops/sbom/scans").json()["scans"][0]["suppressed"], 0)

    def _ci(self, claims, body, kind="published"):
        seen = {}

        def verify(t, s, key=None, audience=None):
            seen["aud"] = audience
            return claims
        with patch.object(ci_auth, "verify_ci_token", verify):
            r = self.client.post("/ops/ci/" + kind, json=body,
                                 headers={"Authorization": "Bearer jwt"})
        self.assertEqual(seen.get("aud"), "bits-orchestrator")    # never the signing audience
        return r

    def test_ci_hints_need_an_audience_of_their_own(self):
        good = {"project_id": "42", "ref_protected": "true", "pipeline_id": "5"}
        main.settings.orch_ci_audience = ""
        with patch.object(ci_auth, "verify_ci_token", lambda *a, **k: good):
            r = self.client.post("/ops/ci/published", json={"pipeline": 5},
                                 headers={"Authorization": "Bearer jwt"})
        self.assertEqual(r.status_code, 503)
        main.settings.orch_ci_audience = main.settings.oidc_ci_audience
        with patch.object(ci_auth, "verify_ci_token", lambda *a, **k: good):
            r = self.client.post("/ops/ci/published", json={"pipeline": 5},
                                 headers={"Authorization": "Bearer jwt"})
        self.assertEqual(r.status_code, 503)

    def test_ci_hints_need_the_build_projects_token_for_that_pipeline(self):
        good = {"project_id": "42", "project_path": "bits/console", "ref_protected": "true",
                "pipeline_id": "5"}
        self.assertEqual(self._ci(good, {"pipeline": 5}).json(), {"status": "noted"})
        with patch.object(ci_auth, "_jwks_client") as jw:   # the real check: its own audience
            import jwt as _jwt
            with patch.object(_jwt, "decode", lambda *a, **k: dict(good, aud=k["audience"])):
                jw.return_value.get_signing_key_from_jwt.return_value.key = "k"
                c = ci_auth.verify_ci_token("t", main.settings, audience="bits-orchestrator")
        self.assertEqual(c["aud"], "bits-orchestrator")
        self.assertEqual(self._ci(good, {"pipeline": 5}, "failed").status_code, 200)
        self.assertEqual(self.conn.execute("SELECT kind FROM hints").fetchall()[0][0], "failed")
        self.assertEqual(self._ci(dict(good, project_id="7", project_path="x/y"),
                                  {"pipeline": 5}).status_code, 403)
        self.assertEqual(self._ci(dict(good, ref_protected="false"), {"pipeline": 5}).status_code,
                         403)
        self.assertEqual(self._ci(good, {"pipeline": 6}).status_code, 403)
        self.assertEqual(self._ci(good, {"pipeline": "x"}).status_code, 400)
        self.assertEqual(self.client.post("/ops/ci/published", json={"pipeline": 5}).status_code,
                         401)

        def bad(t, s, key=None, audience=None):
            raise Exception("bad signature")
        with patch.object(ci_auth, "verify_ci_token", bad):
            r = self.client.post("/ops/ci/published", json={"pipeline": 5},
                                 headers={"Authorization": "Bearer jwt"})
        self.assertEqual(r.status_code, 401)

    def test_a_build_job_reads_its_pipelines_signing_state_without_reasons(self):
        good = {"project_id": "42", "ref_protected": "true", "pipeline_id": "1"}

        def ask(claims, query="?pipeline=1"):
            with patch.object(ci_auth, "verify_ci_token", lambda *a, **k: claims):
                return self.client.get("/ops/ci/certify" + query, headers={"Authorization": "Bearer jwt"})
        self.assertEqual(ask(good).json(), {"pipeline": 1, "preapproved": False, "builds": []})
        self.conn.execute("INSERT INTO builds (pipeline_id, build_id, recorded_ms) VALUES (1, 'b1', 1)")
        self.assertEqual(ask(good).json()["builds"], [{"build_id": "b1", "state": "", "archs": {}}])
        for arch in ("*", "el9"):
            self.conn.execute("INSERT INTO certify_runs (pipeline_id, build_id, arch, state, reason,"
                              " approver, created_ms, updated_ms) VALUES (1, 'b1', ?, 'refused',"
                              " 'the secret why', 'buncic', 1, 1)", (arch,))
        now = db.now_ms()
        self.conn.execute("INSERT INTO approvals (kind, subject, groups, approver, via, created_ms,"
                          " expires_ms) VALUES ('preapproval', '1', '[]', 'buncic', 'console', ?, ?)",
                          (now - 1000, now + 60000))
        r = ask(good)
        self.assertEqual(r.json(), {"pipeline": 1, "preapproved": True, "builds": [
            {"build_id": "b1", "state": "refused", "archs": {"el9": "refused"}}]})
        self.assertNotIn("secret", r.text)                    # the job log is every community's admins'
        self.assertNotIn("buncic", r.text)
        self.assertEqual(ask(good, "?pipeline=2").status_code, 403)
        self.assertEqual(ask(good, "").status_code, 400)
        self.assertEqual(ask(dict(good, ref_protected="false")).status_code, 403)
        self.assertEqual(ask(dict(good, project_id="7")).status_code, 403)
        self.assertEqual(self.client.get("/ops/ci/certify?pipeline=1").status_code, 401)


if __name__ == "__main__":
    unittest.main()
