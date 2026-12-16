# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The nights of the schedules: firing them into the build queue, and their runs."""

import datetime as dt
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from console_backend.orch import approvals, build_queue as bq, db, events, nightlies as nl, jobs as sch, schedules
import job_fixture

UTC = dt.timezone.utc
PLATFORMS = """
platforms:
  - {name: x86_64-el9, image: registry/el9, install_dir: el9-x86_64, arch: el9-x86_64-gcc}
  - {name: aarch64-el9, image: registry/el9-arm}
"""
COMMUNITY = """
title: LCG
platforms:
  - x86_64-el9|registry/lcg-el9||el9-lcg
  - aarch64-el9
"""


class Reader:
    def __init__(self):
        self.files = {"config/platforms.yaml": PLATFORMS, "communities/LCG/ui-config.yaml": COMMUNITY,
                      "config/monitoring.yaml": "build:\n  max_jobs_per_container: 16\n"}
        self.read = []

    def file_raw(self, path, ref, max_bytes=None):
        self.read.append((path, ref))
        return self.files.get(path, "").encode() or None


def _ms(y, mo, d, h, mi):
    return int(dt.datetime(y, mo, d, h, mi, tzinfo=UTC).timestamp() * 1000)


def _vars(variables):
    return {v["key"]: v["value"] for v in variables}


class VariablesTest(unittest.TestCase):
    def setUp(self):
        self.s = sch.check_job({"name": "n", "package": "ROOT", "version": "v6-36", "platforms": ["x86_64-el9"],
                            "time": "02:00", "defaults": "release::gcc15", "set": {"release": "LCG_110b"},
                            "extra_repos": "https://github.com/bitsorg/lcg.bits.git@LCG_110b",
                            "extra_build_args": "--run-tests\t--fetch-repos", "rebuild": True, "jobs": 8,
                            "cvmfs": True}, "LCG")
        r = Reader()
        self.cfg = nl.config(r, "LCG", "main")

    def test_the_platform_from_the_community_then_the_defaults(self):
        self.assertEqual(nl.resolve_platform("x86_64-el9", self.cfg["platforms"], self.cfg["community"]),
                         ("registry/lcg-el9", "el9-x86_64", "el9-lcg", "x86_64"))
        self.assertEqual(nl.resolve_platform("aarch64-el9", self.cfg["platforms"], self.cfg["community"]),
                         ("registry/el9-arm", "aarch64-el9", "aarch64-el9", "aarch64"))
        with self.assertRaises(nl.Unbuildable):
            nl.resolve_platform("other", [], {})
        with self.assertRaises(nl.Unbuildable):
            nl.resolve_platform("x", [], {"platforms": ["x|img with space"]})
        self.assertEqual(nl.resolve_platform("osx", [{"name": "osx"}], {}), ("", "osx", "osx", "x86_64"))

    def test_a_schedule_saved_before_the_check_is_not_built(self):
        with self.assertRaisesRegex(nl.Unbuildable, "--insecure"):
            nl.variables(dict(self.s, extra_build_args="--run-tests --insecure"), "x86_64-el9", self.cfg, None)
        with self.assertRaisesRegex(nl.Unbuildable, "only the platform's image"):
            nl.variables(dict(self.s, extra_build_args="--docker-image other"), "x86_64-el9", self.cfg, None)

    def test_a_nights_build_is_what_the_gitlab_fan_out_sends_with_its_defaults_and_day(self):
        v = _vars(nl.variables(self.s, "x86_64-el9", self.cfg, None, "2026-10-29"))
        self.assertEqual(v, {
            "PACKAGE": "ROOT", "PLATFORM": "x86_64-el9", "RUNNER_ARCH": "x86_64",
            "BITS_RUNNER_TAG": "bits-build-x86_64", "COMMUNITY": "LCG", "CVMFS_INSTALL_DIR": "el9-x86_64",
            "BITS_BUILD_ARGS": "--force-rebuild ROOT --architecture el9-lcg --docker --docker-image"
                               " registry/lcg-el9 -j 8 --docker-extra-args=--cpus=16 --sandbox off"
                               " --defaults release::gcc15 --day Thu --set release=LCG_110b"
                               " --run-tests --fetch-repos",
            "DEFAULTS": "release::gcc15", "VERSION": "v6-36", "BITS_EXTRA_REPOS": "https://github.com/bitsorg/lcg.bits.git@LCG_110b",
            "PUBLISH_CVMFS": "true", "NIGHTLY_SUFFIX": " [nightly]"})
        v = _vars(nl.variables(self.s, "x86_64-el9", self.cfg, "alice"))
        self.assertEqual((v["CERTIFY"], v["BITS_CERTIFIER"]), ("true", "alice"))
        self.assertNotIn("--day", v["BITS_BUILD_ARGS"])

    def test_a_schedules_publish_route_goes_with_its_builds(self):
        s = dict(self.s, publish_path="ingest", direct_s3="false")
        v = _vars(nl.variables(s, "x86_64-el9", self.cfg, None, "2026-10-29"))
        self.assertEqual((v["PREPUB_PUBLISH_PATH"], v["PREPUB_DIRECT_S3"]), ("ingest", "false"))
        v = _vars(nl.variables(self.s, "x86_64-el9", self.cfg, None, "2026-10-29"))
        self.assertNotIn("PREPUB_PUBLISH_PATH", v)             # the build job's defaults

    def test_a_schedule_can_let_its_publishes_replace(self):
        s = dict(self.s, replace_on_conflict="true")
        v = _vars(nl.variables(s, "x86_64-el9", self.cfg, None, "2026-10-29"))
        self.assertEqual(v["PREPUB_REPLACE_ON_CONFLICT"], "true")
        # "false" overrides a community default of on, so it must be SENT, not dropped.
        s = dict(self.s, replace_on_conflict="false")
        v = _vars(nl.variables(s, "x86_64-el9", self.cfg, None, "2026-10-29"))
        self.assertEqual(v["PREPUB_REPLACE_ON_CONFLICT"], "false")
        # Unset leaves the community's default: the variable is not sent at all.
        v = _vars(nl.variables(self.s, "x86_64-el9", self.cfg, None, "2026-10-29"))
        self.assertNotIn("PREPUB_REPLACE_ON_CONFLICT", v)

    def test_the_communitys_defaults_overlay_comes_last_as_in_the_console(self):
        cfg = dict(self.cfg, community=dict(self.cfg["community"], defaults_overlay="testbed"))
        v = _vars(nl.variables(self.s, "x86_64-el9", cfg, None, "2026-10-29"))
        self.assertEqual(v["DEFAULTS"], "release::gcc15::testbed")
        self.assertIn("--defaults release::gcc15::testbed --day Thu", v["BITS_BUILD_ARGS"])
        s = dict(self.s, defaults="testbed::gcc15")
        self.assertEqual(nl.defaults_chain(s, cfg["community"]), "gcc15::testbed")
        self.assertEqual(nl.defaults_chain(dict(self.s, defaults=""), cfg["community"]), "testbed")
        with self.assertRaises(nl.Unbuildable) as e:
            nl.defaults_chain(self.s, {"defaults_overlay": "a b"})
        self.assertIn("release::gcc15::a b", str(e.exception))


class _Nights(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.conn = db.connect(os.path.join(d, "orch.db"))
        self.addCleanup(self.conn.close)
        db.migrate(self.conn)
        self.reader = Reader()

    def _schedule(self, last_fired, **more):
        p = {"name": "ROOT nightly", "package": "ROOT", "platforms": ["x86_64-el9", "aarch64-el9"],
             "time": "02:00"}
        p.update(more)
        s = job_fixture.create(self.conn, p, "LCG", "alice")
        with db.transaction(self.conn):
            self.conn.execute("UPDATE schedules SET last_fired_ms = ? WHERE job_id = ?", (last_fired, s["id"]))
        return sch.get(self.conn, s["id"])

    def _done(self):
        with db.transaction(self.conn):
            self.conn.execute("UPDATE schedule_runs SET state = 'passed'")

    def _runs(self):
        return [(r["night"], r["platform"], r["attempt"], r["state"], r["reason"]) for r in self.conn.execute(
            "SELECT * FROM schedule_runs ORDER BY night, platform, attempt")]



class StepTest(_Nights):
    def test_a_schedule_fires_once_at_its_time(self):
        s = self._schedule(_ms(2026, 10, 27, 12, 0))
        self.assertEqual(nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 1, 59)), 0)
        self.assertEqual(nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 2, 1)), 1)
        self.assertEqual(nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 2, 5)), 0)
        self.assertEqual(self._runs(), [("2026-10-28", "aarch64-el9", 1, "queued", ""),
                                        ("2026-10-28", "x86_64-el9", 1, "queued", "")])
        q = [(r["requested_by"], r["batch"].rsplit(":", 1)[0], r["community"],
              _vars(json.loads(r["variables"]))["PLATFORM"])
             for r in self.conn.execute("SELECT * FROM build_queue ORDER BY id")]
        self.assertEqual(q, [(sch.subject(s["id"]), "job:%d:2026-10-28" % s["id"], "lcg", p)
                             for p in ("aarch64-el9", "x86_64-el9")])
        self.assertIn(("communities/LCG/ui-config.yaml", "main"), self.reader.read)

    def test_each_schedule_fires_its_job_on_its_own(self):
        s = self._schedule(_ms(2026, 10, 27, 12, 0), platforms=["x86_64-el9"])
        at = lambda t, on=True: {"kind": "nightly", "days": schedules.EVERY_DAY, "time": t, "watch": "",  # noqa: E731
                                 "enabled": on}
        with db.transaction(self.conn):
            for w in schedules.of_job(self.conn, s["id"]):
                schedules.remove(self.conn, w["id"], "alice", _ms(2026, 10, 27, 23, 0))
            for w in (at("02:00"), at("14:00"), at("20:00", False)):
                schedules.add(self.conn, schedules.check(w), "alice", _ms(2026, 10, 27, 23, 0), job_id=s["id"])
        two, afternoon, off = (w["id"] for w in schedules.of_job(self.conn, s["id"]))
        step = lambda h, m: nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, h, m))  # noqa: E731
        self.assertEqual((step(2, 1), step(2, 5)), (1, 0))
        self._done()
        self.assertEqual((step(14, 1), step(20, 1)), (1, 0))      # the second, not the one that is off
        self.assertEqual([(r["attempt"], r["schedule_id"]) for r in self.conn.execute(
            "SELECT * FROM schedule_runs ORDER BY id")], [(1, two), (2, afternoon)])
        self.assertEqual([e["payload"]["schedule"] for e in events.since(self.conn, 0)
                          if e["kind"] == "schedule.fired"], [two, afternoon])

    def test_a_nights_day_is_its_local_date_not_utcs(self):
        from zoneinfo import ZoneInfo
        self._schedule(_ms(2026, 10, 28, 12, 0), platforms=["x86_64-el9"], time="00:30",
                       defaults="gcc15::opt::dev3")
        nl.step(self.conn, self.reader, "main", ZoneInfo("Europe/Zurich"), now=_ms(2026, 10, 28, 23, 31))
        v = _vars(json.loads(self.conn.execute("SELECT variables FROM build_queue").fetchone()[0]))
        self.assertEqual(self._runs()[0][0], "2026-10-29")              # Wed 23:31 UTC, Thu in Zurich
        self.assertIn("--defaults gcc15::opt::dev3 --day Thu", v["BITS_BUILD_ARGS"])
        self.assertEqual(v["DEFAULTS"], "gcc15::opt::dev3")

    def test_a_missed_night_fires_within_the_grace_and_older_ones_are_not_run(self):
        self._schedule(_ms(2026, 10, 25, 12, 0), platforms=["x86_64-el9"])
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 7, 0))      # 5 h late
        self.assertEqual([r[0::3] for r in self._runs()], [("2026-10-26", "not_run"), ("2026-10-27", "not_run"),
                                                           ("2026-10-28", "queued")])
        self._schedule(_ms(2026, 10, 27, 12, 0), name="late", platforms=["x86_64-el9"])
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 9, 0))      # 7 h late
        self.assertEqual(self._runs()[-1][0::3], ("2026-10-28", "not_run"))

    def test_a_platform_still_running_skips_the_next_night(self):
        self._schedule(_ms(2026, 10, 27, 12, 0))
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 2, 1))
        with db.transaction(self.conn):
            self.conn.execute("UPDATE schedule_runs SET state = 'passed' WHERE platform = 'aarch64-el9'")
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 29, 2, 1))
        self.assertEqual(self._runs()[2:], [("2026-10-29", "aarch64-el9", 1, "queued", ""),
                                            ("2026-10-29", "x86_64-el9", 1, "skipped",
                                             "the previous night still runs")])

    def test_a_night_that_cannot_be_built_is_not_run(self):
        self._schedule(_ms(2026, 10, 27, 12, 0), platforms=["x86_64-el9", "sparc"])
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 2, 1))
        self.assertEqual([r[1::2] for r in self._runs()], [("sparc", "not_run"), ("x86_64-el9", "queued")])
        del self.reader.files["communities/LCG/ui-config.yaml"]
        self._done()
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 29, 2, 1))
        self.assertEqual({r[3:] for r in self._runs()[2:]},
                         {("not_run", "communities/LCG/ui-config.yaml is not in the console project")})

    def test_a_night_whose_arguments_cannot_be_built_is_not_run_and_others_fire(self):
        bad = self._schedule(_ms(2026, 10, 27, 12, 0))
        with db.transaction(self.conn):                   # saved before the check
            self.conn.execute("UPDATE jobs SET extra_build_args = '--insecure' WHERE id = ?", (bad["id"],))
        self._schedule(_ms(2026, 10, 27, 12, 0), name="ROOT other")
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 2, 1))
        runs = {(r["job_id"], r["platform"]): (r["state"], r["reason"])
                for r in self.conn.execute("SELECT * FROM schedule_runs")}
        self.assertEqual(len(runs), 4)
        self.assertEqual(runs[bad["id"], "x86_64-el9"][0], "not_run")
        self.assertIn("--insecure", runs[bad["id"], "x86_64-el9"][1])
        self.assertEqual({v[0] for k, v in runs.items() if k[0] != bad["id"]}, {"queued"})

    def test_gitlab_unreadable_leaves_the_night_for_the_next_pass_and_others_fire(self):
        from console_backend import forge_ops
        a = self._schedule(_ms(2026, 10, 27, 12, 0), platforms=["x86_64-el9"])
        job_fixture.create(self.conn, {"name": "other", "package": "X", "platforms": ["p"], "time": "02:00"}, "ATLAS", "carol")
        with db.transaction(self.conn):
            self.conn.execute("UPDATE schedules SET last_fired_ms = ?", (_ms(2026, 10, 27, 12, 0),))
        self.reader.files.update({"communities/ATLAS/ui-config.yaml": "platforms: [p]\n"})
        real = self.reader.file_raw

        def flaky(path, ref, max_bytes=None):
            if "LCG" in path:
                raise forge_ops.ForgeError(503, "down")
            return real(path, ref)
        self.reader.file_raw = flaky
        with self.assertRaisesRegex(RuntimeError, r"community LCG \(schedules \d+\)"):
            nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 2, 1))
        self.assertEqual([r[1] for r in self._runs()], ["p"])                    # ATLAS's fired
        self.assertEqual(self.conn.execute("SELECT last_fired_ms FROM schedules WHERE job_id = ?", (a["id"],))
                         .fetchone()[0], _ms(2026, 10, 27, 12, 0))
        self.reader.file_raw = real
        self.assertEqual(nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 3, 0)), 1)

    def test_paused_and_changed_schedules_do_not_fire(self):
        s = self._schedule(_ms(2026, 10, 27, 12, 0))
        sch.set_enabled(self.conn, s["id"], False, "alice")
        self.assertEqual(nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 2, 1)), 0)

    def test_a_change_while_the_configuration_is_read_fires_nothing(self):
        p = {"name": "n", "package": "ROOT", "platforms": ["x86_64-el9"], "time": "02:00"}
        for change in (lambda s: sch.set_enabled(self.conn, s["id"], False, "alice"),
                       lambda s: job_fixture.change(self.conn, s["id"], "nightly", "alice", time="02:30")):
            self.setUp()
            s, reader = self._schedule(_ms(2026, 10, 27, 12, 0), **p), self.reader

            def changing(path, ref, max_bytes=None, first=[]):      # the change, then the configuration
                if not first:
                    first.append(change(s))
                return reader.__class__.file_raw(reader, path, ref, max_bytes)
            reader.file_raw = changing
            with mock.patch.object(db, "now_ms", lambda: _ms(2026, 10, 28, 2, 2)):
                self.assertEqual(nl.step(self.conn, reader, "main", UTC, now=_ms(2026, 10, 28, 2, 3)), 0)

    def test_a_new_time_or_a_resume_fires_nothing_gone_by(self):
        s = self._schedule(_ms(2026, 10, 27, 12, 0), platforms=["x86_64-el9"])
        with mock.patch.object(db, "now_ms", lambda: _ms(2026, 10, 28, 1, 0)):
            job_fixture.change(self.conn, s["id"], "nightly", "alice", time="00:30")
        self.assertEqual(nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 1, 5)), 0)
        with mock.patch.object(db, "now_ms", lambda: _ms(2026, 10, 28, 1, 10)):
            sch.set_enabled(self.conn, s["id"], False, "alice")
        with mock.patch.object(db, "now_ms", lambda: _ms(2026, 10, 30, 12, 0)):
            sch.set_enabled(self.conn, s["id"], True, "alice")
        self.assertEqual(nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 30, 12, 1)), 0)
        self.assertEqual(self._runs(), [])                                   # not even as not run
        self.assertEqual(nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 31, 0, 31)), 1)

    def test_a_deleted_job_fires_no_more(self):
        s = self._schedule(_ms(2026, 10, 27, 12, 0))
        sch.delete(self.conn, s["id"], "alice")
        self.assertEqual(nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 2, 1)), 0)
        self.assertEqual(schedules.of_job(self.conn, s["id"]), [])
        live = self._schedule(_ms(2026, 10, 27, 12, 0), name="other")
        self.assertEqual([x[0]["id"] for x in nl.due(self.conn, _ms(2026, 10, 28, 2, 1), UTC)], [live["id"]])
        with mock.patch.object(sch, "get", lambda conn, sid: None):         # deleted while the pass reads
            self.assertEqual(nl.due(self.conn, _ms(2026, 10, 28, 2, 1), UTC), [])

    def test_an_approval_signed_before_jobs_still_holds(self):
        s = self._schedule(_ms(2026, 10, 27, 12, 0), certify=True, platforms=["x86_64-el9"])
        aid = approvals.grant_standing(self.conn, sch.legacy_subject(s["id"]), s["content_sha256"], ["lcg"],
                                       "alice", 1, 30, {"id": "x"}, b"\0" * 16)
        self.assertEqual(approvals.standing_in_force(self.conn, sch.subject(s["id"]), s["content_sha256"])["id"], aid)
        self.assertIsNone(approvals.grant_standing(self.conn, sch.subject(s["id"]), s["content_sha256"], ["lcg"],
                                                   "alice", 1, 30, {"id": "x"}, b"\1" * 16))   # one in force
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 2, 1))
        entry = self.conn.execute("SELECT * FROM build_queue").fetchone()
        self.assertEqual(_vars(json.loads(entry["variables"]))["CERTIFY"], "true")
        with db.transaction(self.conn):                      # queued before jobs, still waiting
            self.conn.execute("UPDATE build_queue SET requested_by = ?", (sch.legacy_subject(s["id"]),))
        self._done()
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 29, 2, 1))
        self.assertIn("1 of them for builds still waiting", self._runs()[-1][4])
        with db.transaction(self.conn):                      # it starts: its pipeline is pre-approved
            self.conn.execute("UPDATE build_queue SET pipeline_id = 77, state = 'dispatched' WHERE id = ?",
                              (entry["id"],))
            pre = approvals.preapprove_queued(self.conn, bq.get(self.conn, entry["id"]))
        self.assertEqual((pre is not None, approvals.get(self.conn, aid)["runs_left"]), (True, 0))
        now = approvals.grant_standing(self.conn, sch.subject(s["id"]), s["content_sha256"], ["lcg"], "alice", 1, 30,
                                       {"id": "x"}, b"\2" * 16)          # the old one used up: a new one
        with db.transaction(self.conn):                      # another build queued before jobs starts
            self.conn.execute("UPDATE build_queue SET pipeline_id = 78 WHERE id = ?", (entry["id"],))
            pre = approvals.preapprove_queued(self.conn, bq.get(self.conn, entry["id"]))
        self.assertEqual((pre is not None, approvals.get(self.conn, now)["runs_left"]), (True, 0))

    def test_a_certifying_night_certifies_under_its_standing_approval(self):
        s = self._schedule(_ms(2026, 10, 27, 12, 0), certify=True, platforms=["x86_64-el9"])
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 2, 1))
        self.assertEqual(self._runs()[0][3:], ("queued", "built, not certified: no standing approval"))
        entry = self.conn.execute("SELECT * FROM build_queue").fetchone()
        self.assertNotIn("CERTIFY", _vars(json.loads(entry["variables"])))
        aid = approvals.grant_standing(self.conn, sch.subject(s["id"]), s["content_sha256"], ["lcg"], "alice",
                                       2, 30, {"id": "x"}, b"\0" * 16)
        self._done()
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 29, 2, 1))
        entry = self.conn.execute("SELECT * FROM build_queue ORDER BY id DESC").fetchone()
        v = _vars(json.loads(entry["variables"]))
        self.assertEqual((v["CERTIFY"], v["BITS_CERTIFIER"], entry["certify"]), ("true", "alice", 1))
        with db.transaction(self.conn):                      # it starts: its pipeline is pre-approved
            self.conn.execute("UPDATE build_queue SET pipeline_id = 77, state = 'dispatched' WHERE id = ?",
                              (entry["id"],))
            pre = approvals.preapprove_queued(self.conn, bq.get(self.conn, entry["id"]))
        self.assertIsNotNone(pre)
        self.assertEqual(approvals.get(self.conn, aid)["runs_left"], 1)
        self.assertEqual(approvals.get(self.conn, pre)["subject"], "77")
        with db.transaction(self.conn):                      # another's approval: not this pipeline's
            self.conn.execute("UPDATE approvals SET approver = 'bob' WHERE id = ?", (aid,))
            other = dict(bq.get(self.conn, entry["id"]))
            other.update(id=entry["id"], pipeline_id=78)
            self.assertIsNone(approvals.preapprove_queued(self.conn, other))
            self.conn.execute("UPDATE approvals SET approver = 'alice' WHERE id = ?", (aid,))
        self._done()
        s2 = self._schedule(_ms(2026, 10, 28, 12, 0), name="two", certify=True)   # 2 platforms, 1 run left
        approvals.grant_standing(self.conn, sch.subject(s2["id"]), s2["content_sha256"], ["lcg"], "alice",
                                 1, 30, {"id": "x"}, b"\1" * 16)
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 29, 2, 2))
        self.assertEqual({r["reason"] for r in self.conn.execute(
            "SELECT reason FROM schedule_runs WHERE job_id = ?", (s2["id"],))},
            {"built, not certified: the standing approval has 1 runs left"})
        job_fixture.update(self.conn, s["id"], {"name": "ROOT nightly", "package": "ROOT", "time": "02:00",
                                                "platforms": ["x86_64-el9", "aarch64-el9"], "certify": True},
                           "LCG", "alice", 1)
        with db.transaction(self.conn):                      # changed the day before, not today
            self.conn.execute("UPDATE schedules SET last_fired_ms = ? WHERE job_id = ?",
                              (_ms(2026, 10, 29, 12, 0), s["id"]))
        self._done()
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 30, 2, 1))    # new content: none
        self.assertEqual({r["reason"] for r in self.conn.execute(
            "SELECT reason FROM schedule_runs WHERE job_id = ? AND night = '2026-10-30'", (s["id"],))},
            {"built, not certified: no standing approval"})


class PublishTest(_Nights):
    """Publishing to the final destination: at its own times, by Publish now; the
    nightly on or off on its own."""

    def _publishing(self, **more):
        p = dict(nightly=False, publish=True, publish_days=schedules.EVERY_DAY, publish_time="06:00", release_view=True)
        p.update(more)
        return self._schedule(_ms(2026, 10, 27, 12, 0), **p)

    def _queued(self):
        return [_vars(json.loads(r["variables"])) for r in self.conn.execute("SELECT * FROM build_queue ORDER BY id")]

    def test_it_publishes_at_its_time_without_day_and_not_the_nightly(self):
        s = self._publishing()
        with db.transaction(self.conn):
            self.conn.execute("UPDATE schedules SET last_fired_ms = ? WHERE job_id = ? AND kind = 'publish'",
                              (_ms(2026, 10, 27, 12, 0), s["id"]))
        approvals.grant_standing(self.conn, sch.subject(s["id"]), s["content_sha256"], ["lcg"], "alice",
                                 5, 30, {"id": "x"}, b"\1" * 16)
        self.assertEqual(nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 2, 1)), 0)
        self.assertEqual(nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 6, 1)), 1)
        self.assertEqual({(r["fired_by"], r["trigger"]) for r in self.conn.execute("SELECT * FROM schedule_runs")},
                         {("publish", "time")})
        for v in self._queued():
            self.assertEqual((v["PUBLISH_CVMFS"], v["CVMFS_RELEASE_VIEW"]), ("true", "true"))
            self.assertIn("--day=", v["BITS_BUILD_ARGS"].split())
            self.assertNotIn("--day", v["BITS_BUILD_ARGS"].split())
        m = nl.matrix(self.conn, None, 2, UTC, now=_ms(2026, 10, 28, 7, 0))["rows"][0]
        self.assertEqual((m["cells"], len(m["publishes"]), m["publishes"][0]["trigger"]), ({}, 1, "time"))

    def test_without_a_standing_approval_it_only_builds(self):
        s = self._publishing()
        with db.transaction(self.conn):
            nl.run_now(self.conn, s["id"], [], nl.config(self.reader, "LCG", "main"), "main", UTC, "alice",
                       now=_ms(2026, 10, 28, 9, 0), publish=True)
        self.assertEqual({(r["fired_by"], r["trigger"], r["reason"]) for r in self.conn.execute(
            "SELECT * FROM schedule_runs")}, {("publish", "manual", "built, not published: no standing approval")})
        for v in self._queued():
            self.assertNotIn("PUBLISH_CVMFS", v)
            self.assertNotIn("CVMFS_RELEASE_VIEW", v)

    def test_each_publishing_build_takes_a_run_of_an_approval_of_its_groups(self):
        # N1: publishing without certifying took no run, and the groups were not checked.
        s = self._publishing()
        cfg = nl.config(self.reader, "LCG", "main")
        cells = len(sch.cells(s))

        def publish(hour):
            with db.transaction(self.conn):
                nl.run_now(self.conn, s["id"], [], cfg, "main", UTC, "alice",
                           now=_ms(2026, 10, 28, hour, 0), publish=True)
            self._done()
            return [v.get("PUBLISH_CVMFS") for v in self._queued()[-cells:]]
        other = approvals.grant_standing(self.conn, sch.subject(s["id"]), s["content_sha256"], ["atlas"],
                                         "alice", 5, 30, {"id": "x"}, b"\1" * 16)
        self.assertEqual(publish(9), [None] * cells)                  # not the schedule's group
        self.assertEqual(approvals.get(self.conn, other)["runs_left"], 5)
        approvals.revoke(self.conn, other, "alice")
        aid = approvals.grant_standing(self.conn, sch.subject(s["id"]), s["content_sha256"], ["lcg"], "alice",
                                       cells + 1, 30, {"id": "x"}, b"\2" * 16)
        self.assertEqual(publish(10), ["true"] * cells)
        self.assertEqual(approvals.get(self.conn, aid)["runs_left"], 1)
        self.assertEqual(publish(11), [None] * cells)                 # 1 run left for 2 builds
        self.assertEqual(approvals.get(self.conn, aid)["runs_left"], 1)
        self.assertIn("built, not published: the standing approval has 1 runs left",
                      {r["reason"] for r in self.conn.execute("SELECT reason FROM schedule_runs")})

    def test_publish_now_needs_a_publishing_schedule(self):
        s = self._schedule(_ms(2026, 10, 27, 12, 0))
        with self.assertRaises(sch.Invalid):
            nl.run_now(self.conn, s["id"], [], nl.config(self.reader, "LCG", "main"), "main", UTC, "alice",
                       now=_ms(2026, 10, 28, 9, 0), publish=True)

    def test_a_nightly_that_publishes_keeps_its_day_and_may_make_its_release_view(self):
        self._schedule(_ms(2026, 10, 27, 12, 0), cvmfs=True, release_view=True)
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 2, 1))
        for v in self._queued():
            self.assertEqual((v["PUBLISH_CVMFS"], v["CVMFS_RELEASE_VIEW"], v["NIGHTLY_SUFFIX"]),
                             ("true", "true", " [nightly]"))
            self.assertIn("--day Wed", v["BITS_BUILD_ARGS"])


class ResultsTest(_Nights):
    def _pipeline(self, pid, outcome):
        with db.transaction(self.conn):
            self.conn.execute("INSERT OR REPLACE INTO pipelines (id, is_build, outcome, variables, jobs,"
                              " first_seen_ms) VALUES (?, 1, ?, '{}', '[]', 0)", (pid, outcome))

    def _start(self, entry, pid):
        with db.transaction(self.conn):
            self.conn.execute("UPDATE build_queue SET state = 'dispatched', pipeline_id = ? WHERE id = ?",
                              (pid, entry))

    def _fired(self):
        s = self._schedule(_ms(2026, 10, 27, 12, 0))
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 2, 1))
        return s, [r["queue_entry"] for r in self.conn.execute(
            "SELECT queue_entry FROM schedule_runs ORDER BY platform")]      # aarch64, x86_64

    def test_a_run_follows_its_pipeline(self):
        s, (arm, x86) = self._fired()
        self._start(arm, 500)
        nl.results(self.conn, now=_ms(2026, 10, 28, 3, 0))
        self.assertEqual([r[3] for r in self._runs()], ["queued", "queued"])       # not recorded yet
        self._pipeline(500, "running")
        nl.results(self.conn, now=_ms(2026, 10, 28, 3, 0))
        self.assertEqual([r[3] for r in self._runs()], ["running", "queued"])
        self._pipeline(500, "failed")
        with db.transaction(self.conn):
            self.conn.execute("INSERT INTO issues (fingerprint, package, title, excerpt, first_seen, last_seen,"
                              " created_ms) VALUES ('f', 'tiff', 't', 'e', '', '', 0)")
            self.conn.execute("INSERT INTO failures (job_id, pipeline_id, package, job_name, excerpt, source,"
                              " fingerprint, issue_id, recorded_ms) VALUES (1, 500, 'tiff', 'build', 'e', 'log',"
                              " 'f', 1, 0)")
        nl.results(self.conn, now=_ms(2026, 10, 28, 4, 0))
        r = self.conn.execute("SELECT * FROM schedule_runs WHERE queue_entry = ?", (arm,)).fetchone()
        self.assertEqual((r["state"], r["failed_at"], r["pipeline_id"]), ("failed", "tiff (build)", 500))
        self._pipeline(500, "success")                                            # retried in GitLab
        with db.transaction(self.conn):
            self.conn.execute("INSERT INTO builds (pipeline_id, build_id, community, recorded_ms)"
                              " VALUES (500, 'b-1', 'lcg', 0)")
        nl.results(self.conn, now=_ms(2026, 10, 28, 6, 0))
        r = self.conn.execute("SELECT * FROM schedule_runs WHERE queue_entry = ?", (arm,)).fetchone()
        self.assertEqual((r["state"], r["build_id"], r["failed_at"]), ("passed", "b-1", ""))
        self.assertEqual(bq.get(self.conn, x86)["state"], "queued")
        nl.results(self.conn, now=_ms(2026, 10, 28, 15, 0))                       # 13 h without a host
        self.assertEqual(bq.get(self.conn, x86)["state"], "canceled")
        self.assertEqual(self._runs()[1][3:], ("not_run", "no free build host for 12 hours"))
        ev = self.conn.execute("SELECT kind, payload FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        self.assertEqual((ev["kind"], json.loads(ev["payload"])["entry"]), ("queue.canceled", x86))

    def test_a_canceled_build_is_not_run_and_frees_its_platform(self):
        s, (arm, x86) = self._fired()
        bq.cancel(self.conn, arm, "alice")
        nl.results(self.conn, now=_ms(2026, 10, 28, 3, 0))
        self.assertEqual(self._runs()[0][3], "not_run")
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 29, 2, 1))
        self.assertEqual([r[1::2] for r in self._runs()[2:]], [("aarch64-el9", "queued"), ("x86_64-el9", "skipped")])

    def test_run_now_and_the_matrix(self):
        s, (arm, x86) = self._fired()
        self._start(arm, 500)
        self._pipeline(500, "failed")
        nl.results(self.conn, now=_ms(2026, 10, 28, 3, 0))
        with self.assertRaises(sch.Invalid):
            with db.transaction(self.conn):
                nl.run_now(self.conn, s["id"], ["sparc"], nl.config(self.reader, "LCG", "main"), "main", UTC,
                           "alice", now=_ms(2026, 10, 28, 9, 0))
        with db.transaction(self.conn):                                           # Run again: the failed one
            got = nl.run_now(self.conn, s["id"], ["aarch64-el9"], nl.config(self.reader, "LCG", "main"), "main",
                             UTC, "alice", now=_ms(2026, 10, 28, 9, 0))
        self.assertEqual(got, {"aarch64-el9": "queued"})
        fired = [e for e in events.since(self.conn, limit=1000) if e["kind"] == "schedule.fired"]
        self.assertEqual((fired[-1]["payload"]["requested_by"], fired[0]["payload"]["requested_by"]),
                         ("alice", None))                                         # Run now: who; a night: none
        with db.transaction(self.conn):                                           # still waiting: nothing
            got = nl.run_now(self.conn, s["id"], [], nl.config(self.reader, "LCG", "main"), "main",
                             UTC, "alice", now=_ms(2026, 10, 28, 9, 5))
        self.assertEqual(got, {"aarch64-el9": "skipped", "x86_64-el9": "skipped"})
        with self.assertRaises(sch.Invalid):
            with db.transaction(self.conn):
                nl.run_now(self.conn, s["id"], ["aarch64-el9"] * 2, {}, "main", UTC, "alice")
        m = nl.matrix(self.conn, {"lcg"}, 3, UTC, now=_ms(2026, 10, 28, 9, 0))
        self.assertEqual(m["nights"], ["2026-10-26", "2026-10-27", "2026-10-28"])
        (row,) = m["rows"]
        self.assertEqual({p: (c["2026-10-28"]["state"], c["2026-10-28"]["attempt"]) for p, c in row["cells"].items()},
                         {"aarch64-el9": ("queued", 2), "x86_64-el9": ("queued", 1)})
        self.assertEqual(row["failed"]["2026-10-28"], 0)                         # its latest attempt
        self.assertEqual(nl.matrix(self.conn, set(), 3, UTC)["rows"], [])



class VariantsTest(_Nights):
    def test_a_night_builds_every_cell_with_its_variant_first(self):
        self._schedule(_ms(2026, 10, 27, 12, 0), platforms=["x86_64-el9", "aarch64-el9"], defaults="dev3",
                       variants=["gcc15::opt", "clang::opt"])
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 28, 2, 1))
        runs = [(r["platform"], r["variant"], r["state"]) for r in self.conn.execute(
            "SELECT * FROM schedule_runs ORDER BY platform, variant")]
        self.assertEqual(runs, [(p, v, "queued") for p in ("aarch64-el9", "x86_64-el9")
                                for v in ("clang::opt", "gcc15::opt")])
        q = {(_vars(json.loads(r["variables"]))["PLATFORM"], r["name"], _vars(json.loads(r["variables"]))["DEFAULTS"])
             for r in self.conn.execute("SELECT * FROM build_queue")}
        self.assertIn(("x86_64-el9", "ROOT (x86_64-el9, gcc15::opt)", "gcc15::opt::dev3"), q)
        self.assertEqual(len(q), 4)
        m = nl.matrix(self.conn, {"lcg"}, 1, UTC, now=_ms(2026, 10, 28, 9, 0))
        (row,) = m["rows"]
        self.assertEqual([c["key"] for c in row["job"]["cells"]],
                         ["aarch64-el9 clang::opt", "aarch64-el9 gcc15::opt", "x86_64-el9 clang::opt",
                          "x86_64-el9 gcc15::opt"])
        self.assertEqual(row["cells"]["x86_64-el9 gcc15::opt"]["2026-10-28"]["state"], "queued")
        # the next night: each cell still waits, each is skipped on its own
        nl.step(self.conn, self.reader, "main", UTC, now=_ms(2026, 10, 29, 2, 1))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM schedule_runs WHERE state = 'skipped'").fetchone()[0], 4)

    def test_run_again_takes_cells_or_platforms(self):
        s = self._schedule(_ms(2026, 10, 27, 12, 0), platforms=["x86_64-el9"], variants=["gcc15::opt", "clang::opt"])
        cfg = nl.config(self.reader, "LCG", "main")
        with db.transaction(self.conn):
            got = nl.run_now(self.conn, s["id"], [], cfg, "main", UTC, "alice", now=_ms(2026, 10, 28, 9, 0),
                             cells=["x86_64-el9 clang::opt"])
        self.assertEqual(got, {"x86_64-el9 clang::opt": "queued"})
        for bad in ({"cells": ["x86_64-el9"]}, {"cells": ["x86_64-el9 clang::opt"] * 2}):
            with self.assertRaises(sch.Invalid, msg=bad):
                with db.transaction(self.conn):
                    nl.run_now(self.conn, s["id"], [], cfg, "main", UTC, "alice", **bad)
        with db.transaction(self.conn):
            got = nl.run_now(self.conn, s["id"], ["x86_64-el9"], cfg, "main", UTC, "alice", now=_ms(2026, 10, 28, 9, 5))
        self.assertEqual(got, {"x86_64-el9 clang::opt": "skipped", "x86_64-el9 gcc15::opt": "queued"})

if __name__ == "__main__":
    unittest.main()
