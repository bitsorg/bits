# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Nightly schedules: what they are, when they run, and their API."""

import datetime as dt
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from console_backend import config, main
from console_backend.orch import chains, db, events, jobs as sch, schedules
from bearer_sessions import BearerSessions

ZURICH = ZoneInfo("Europe/Zurich")


def _p(**more):
    p = {"name": "ROOT nightly", "package": "ROOT", "platforms": ["x86_64-el9", "aarch64-el9"],
         "time": "02:00", "defaults": "release::gcc15", "certify": True}
    p.update(more)
    return p


def _ms(y, mo, d, h, mi, tz=dt.timezone.utc):
    return int(dt.datetime(y, mo, d, h, mi, tzinfo=tz).timestamp() * 1000)


class CheckTest(unittest.TestCase):
    def test_a_schedule_and_its_defaults(self):
        s = sch.check(_p(), "LCG")
        self.assertEqual((s["community"], s["days"], s["certify_groups"], s["enabled"], s["jobs"]),
                         ("lcg", sch.EVERY_DAY, ["lcg"], True, 0))

    def test_the_scenarios_and_their_defaults(self):
        s = sch.check(_p(), "LCG")
        self.assertEqual((s["nightly"], s["on_commit"], s["publish"], s["publish_days"], s["publish_time"],
                          s["release_view"]), (True, "", False, 0, "", False))
        bits = sch.check(_p(nightly=False, publish=True, on_commit="build", release_view=True,
                            watch="https://github.com/bitsorg/bits@main", publish_days=1, publish_time="05:30"), "Bits")
        self.assertEqual((bits["on_commit"], bits["publish_days"], bits["publish_time"]), ("build", 1, "05:30"))
        self.assertEqual(sch.check(_p(publish_days=1, publish_time="05:30"), "lcg")["publish_days"], 0)
        for bad in (dict(nightly=False), dict(on_commit="build"),
                    dict(on_commit="publish", publish=True, watch="https://x.org/y@main"),   # N2: retired
                    dict(on_commit="deploy", watch="https://x.org/y@main"), dict(publish=True, publish_days=1),
                    dict(publish=True, publish_days=128, publish_time="01:00")):
            with self.assertRaises(sch.Invalid, msg=bad):
                sch.check(_p(**bad), "lcg")
        plain = sch.content_sha256(s)                 # older schedules keep their hash
        self.assertEqual(plain, sch.content_sha256(sch.check(_p(nightly=False, on_commit="build",
                                                                watch="https://x.org/y@main"), "lcg")))
        for more in (dict(publish=True), dict(release_view=True)):
            self.assertNotEqual(plain, sch.content_sha256(sch.check(_p(**more), "lcg")), more)
        head = sch.check(_p(head=True), "lcg")             # a claim about scans, not what is built
        self.assertEqual((s["head"], head["head"], sch.content_sha256(head)), (False, True, plain))
        with self.assertRaises(sch.Invalid):
            sch.check(_p(head="yes"), "lcg")
        self.assertEqual([w["kind"] for w in sch.flat_when(bits) if w["enabled"]], ["ci", "publish"])   # no nightly
        self.assertEqual(schedules.next_ms({"days": bits["publish_days"], "time": bits["publish_time"]},
                                           _ms(2026, 11, 2, 1, 0), ZURICH), _ms(2026, 11, 2, 5, 30, ZURICH))

    def test_the_publish_route_and_its_defaults(self):
        s = sch.check(_p(), "lcg")
        self.assertEqual((s["publish_path"], s["direct_s3"]), ("", ""))
        s = sch.check(_p(publish_path="ingest", direct_s3=False), "lcg")
        self.assertEqual((s["publish_path"], s["direct_s3"]), ("ingest", "false"))
        self.assertEqual(sch.check(_p(direct_s3="true"), "lcg")["direct_s3"], "true")
        s2 = sch.check(_p(publish_path="ingest-batch", direct_s3="true"), "lcg")
        self.assertEqual((s2["publish_path"], s2["direct_s3"]), ("ingest-batch", "true"))
        self.assertEqual(sch.content_sha256(s), sch.content_sha256(sch.check(_p(), "lcg")))   # not in the hash
        for bad in ({"publish_path": "prepub"}, {"publish_path": 1}, {"direct_s3": "yes"},
                    {"publish_path": False}, {"direct_s3": 0}, {"direct_s3": []},
                    {"publish_path": "staged", "direct_s3": True},
                    {"replace_on_conflict": "yes"}, {"replace_on_conflict": 1},
                    {"replace_on_conflict": "TRUE"}, {"replace_on_conflict": []},
                    {"publish_path": "staged", "replace_on_conflict": True}):
            with self.assertRaises(sch.Invalid, msg=bad):
                sch.check(_p(**bad), "lcg")

    def test_replacing_counts_in_the_hash_only_when_it_is_on(self):
        plain = sch.content_sha256(sch.check(_p(), "lcg"))
        self.assertEqual(sch.check(_p(), "lcg")["replace_on_conflict"], "")
        # ON may overwrite another build's published package: an approver must see it.
        self.assertNotEqual(plain, sch.content_sha256(sch.check(_p(replace_on_conflict=True), "lcg")))
        # Explicitly OFF only hardens the slot, so it must not cost it its approval.
        off = sch.check(_p(replace_on_conflict="false"), "lcg")
        self.assertEqual((off["replace_on_conflict"], sch.content_sha256(off)), ("false", plain))

    def test_what_is_refused(self):
        for bad in ({"package": "ROOT; rm"}, {"platforms": []}, {"platforms": ["a", "a"]},
                    {"time": "2:00"}, {"time": "24:00"}, {"days": 0}, {"days": 128},
                    {"extra_repos": "http://x/y@main"}, {"set": {"a b": "c"}}, {"jobs": -1},
                    {"certify": "yes"}, {"extra_build_args": "--x '$(id)'"}, {"name": ""},
                    {"platforms": ["x86_64-el9\n"]}, {"set": {"k\n": "v"}}, {"set": {"k": "v\n"}},
                    {"extra_build_args": "--a\x1cb"}, {"extra_build_args": "--a\u2028b"},
                    {"extra_repos": "https://h/p@-x"}, {"extra_repos": "https://evil.example/x@main"}, {"extra_build_args": "--run-tests --defaults x"},
                    {"extra_build_args": "--defaults=x"}, {"extra_build_args": "--run-tests --insecure"},
                    {"extra_build_args": "--docker-extra-args=--privileged"},
                    {"set": {"lcg.ver": "1"}}, {"set": {"release": "a/b"}}, {"set": {"release": ".."}},
                    {"extra_build_args": "--day .."}, {"extra_build_args": "--docker"},
                    {"extra_build_args": "--docker-image=x"}, {"extra_build_args": "-a x"}):
            with self.assertRaises(sch.Invalid, msg=bad):
                sch.check(_p(**bad), "lcg")

    def _at(self, version):
        """A database of migration *version*."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        conn = db.connect(os.path.join(d, "old.db"))
        self.addCleanup(conn.close)
        for n in range(version):
            with db.transaction(conn):
                for stmt in db.MIGRATIONS[n]:
                    stmt(conn) if callable(stmt) else conn.execute(stmt)
                conn.execute("PRAGMA user_version=%d" % (n + 1))
        return conn

    def _migrate(self, conn, n):
        with db.transaction(conn):
            for stmt in db.MIGRATIONS[n - 1]:
                stmt(conn) if callable(stmt) else conn.execute(stmt)
            conn.execute("PRAGMA user_version=%d" % n)

    def test_a_commit_that_published_builds_after_the_migrations(self):
        conn = self._at(34)                                        # before migration 35
        with db.transaction(conn):
            sid = conn.execute("INSERT INTO schedules (community, community_dir, name, package, platforms, days,"
                               " time, watch, on_commit, publish, content_sha256, created_by, created_ms,"
                               " updated_by, updated_ms) VALUES ('lcg', 'LCG', 'n', 'ROOT', '[\"x86_64-el9\"]',"
                               " 127, '02:00', 'https://x.org/y@main', 'publish', 1, 'h', 'a', 0, 'a', 0)").lastrowid
            q = conn.execute("INSERT INTO build_queue (batch, community, requested_by, ref, variables, digest,"
                             " target, state, created_ms, updated_ms) VALUES ('b', 'lcg', 'schedule:1', 'main',"
                             " '[]', 'd', 't', 'queued', 0, 0)").lastrowid
            conn.execute("INSERT INTO schedule_runs (schedule_id, night, platform, attempt, state, content_sha256,"
                         " queue_entry, created_ms, updated_ms, fired_by, trigger) VALUES (?, '2026-12-01',"
                         " 'x86_64-el9', 1, 'queued', 'h', ?, 0, 0, 'publish', 'commit')", (sid, q))
        db.migrate(conn)
        self.assertEqual((sch.get(conn, sid)["on_commit"], sch.get(conn, sid)["watch"]), ("build", "https://x.org/y@main"))
        self.assertEqual(conn.execute("SELECT state FROM build_queue").fetchone()["state"], "canceled")

    def test_migration_49_makes_the_slots_jobs(self):
        conn = self._at(48)
        with db.transaction(conn):
            sid = conn.execute("INSERT INTO schedules (community, community_dir, name, package, platforms, days,"
                               " time, content_sha256, created_by, created_ms, updated_by, updated_ms) VALUES"
                               " ('lcg', 'LCG', 'n', 'ROOT', '[\"x86_64-el9\"]', 127, '02:00', 'h', 'a', 0, 'a', 0)"
                               ).lastrowid
            conn.execute("INSERT INTO schedule_runs (schedule_id, night, platform, attempt, state, content_sha256,"
                         " created_ms, updated_ms) VALUES (?, '2026-12-01', 'x86_64-el9', 1, 'passed', 'h', 0, 0)",
                         (sid,))
        self._migrate(conn, 49)
        self.assertEqual(conn.execute("SELECT name FROM jobs WHERE id = ?", (sid,)).fetchone()["name"], "n")
        self.assertEqual(conn.execute("SELECT job_id FROM schedule_runs").fetchone()["job_id"], sid)
        self.assertEqual({r["table"] for t in ("schedule_runs", "chain_run_steps", "schedule_watches")
                          for r in conn.execute("PRAGMA foreign_key_list(%s)" % t)
                          if r["from"] in ("job_id", "schedule_id")}, {"jobs"})
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual({r["name"] for r in conn.execute("PRAGMA table_info(chain_run_steps)")}
                         & {"job_id", "job_revision", "job_sha256", "schedule_id"}, {"job_id", "job_revision", "job_sha256"})
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        self.assertEqual(("jobs_name" in names, "schedules_name" in names), (True, False))
        with self.assertRaises(sqlite3.IntegrityError):                # names stay one per community
            conn.execute("INSERT INTO jobs (community, community_dir, name, package, platforms, days, time,"
                         " content_sha256, created_by, created_ms, updated_by, updated_ms) VALUES ('lcg', 'LCG',"
                         " 'n', 'X', '[]', 127, '02:00', 'h', 'a', 0, 'a', 0)")

    def test_migration_50_makes_the_times_schedules(self):
        conn = self._at(49)
        ins = ("INSERT INTO jobs (community, community_dir, name, package, platforms, days, time, nightly, watch,"
               " on_commit, publish, publish_days, publish_time, last_fired_ms, last_published_ms, deleted_ms,"
               " content_sha256, created_by, created_ms, updated_by, updated_ms) VALUES ('lcg', 'LCG', ?, 'ROOT',"
               " '[\"x86_64-el9\"]', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'h', 'a', 0, 'a', 0)")
        with db.transaction(conn):
            a = conn.execute(ins, ("a", 31, "03:00", 1, "https://x.org/y@main", "build", 1, 1, "05:30", 5, 7, 0)).lastrowid
            b = conn.execute(ins, ("b", 127, "02:00", 0, "https://x.org/z@dev", "", 0, 0, "", 0, 0, 0)).lastrowid
            gone = conn.execute(ins, ("c", 127, "02:00", 1, "", "", 0, 0, "", 0, 0, 9)).lastrowid
            conn.execute("INSERT INTO schedule_watches (schedule_id, repo, branch, sha, built_sha, changed_ms)"
                         " VALUES (?, 'https://x.org/y', 'main', 's', 'b', 1)", (a,))
        self._migrate(conn, 50)
        got = [(r["job_id"], r["kind"], r["days"], r["time"], r["watch"], r["enabled"], r["last_fired_ms"])
               for r in conn.execute("SELECT * FROM schedules ORDER BY job_id, kind")]
        self.assertEqual(got, [(a, "ci", 0, "", "https://x.org/y@main", 1, 0), (a, "nightly", 31, "03:00", "", 1, 5),
                               (a, "publish", 1, "05:30", "", 1, 7), (b, "ci", 0, "", "https://x.org/z@dev", 0, 0),
                               (b, "nightly", 127, "02:00", "", 0, 0)])
        ci = conn.execute("SELECT id FROM schedules WHERE job_id = ? AND kind = 'ci'", (a,)).fetchone()["id"]
        self.assertEqual([(r["schedule_id"], r["sha"]) for r in conn.execute("SELECT * FROM schedule_watches")],
                         [(ci, "s")])
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        db.migrate(conn)
        flat = lambda j: {k: sch.get(conn, j)[k] for k in ("days", "time", "nightly", "watch", "on_commit",  # noqa: E731
                                                            "publish_days", "publish_time")}
        self.assertEqual(flat(a), {"days": 31, "time": "03:00", "nightly": True, "watch": "https://x.org/y@main",
                                   "on_commit": "build", "publish_days": 1, "publish_time": "05:30"})
        self.assertEqual(flat(b), {"days": 127, "time": "02:00", "nightly": False, "watch": "https://x.org/z@dev",
                                   "on_commit": "", "publish_days": 0, "publish_time": ""})
        self.assertIsNone(sch.get(conn, gone))

    def test_migration_51_makes_a_pipeline_s_time_and_branches_schedules(self):
        conn = self._at(50)
        with db.transaction(conn):
            j = conn.execute("INSERT INTO jobs (community, community_dir, name, package, platforms, content_sha256,"
                             " created_by, created_ms, updated_by, updated_ms) VALUES ('lcg', 'LCG', 'n', 'ROOT',"
                             " '[\"x86_64-el9\"]', 'h', 'a', 0, 'a', 0)").lastrowid
            js = conn.execute("INSERT INTO schedules (job_id, kind, days, time, created_by, created_ms, updated_by,"
                              " updated_ms) VALUES (?, 'nightly', 127, '02:00', 'a', 0, 'a', 0)", (j,)).lastrowid
            conn.execute("INSERT INTO schedule_runs (job_id, schedule_id, night, platform, attempt, state,"
                         " content_sha256, created_ms, updated_ms) VALUES (?, ?, '2026-12-01', 'x86_64-el9', 1,"
                         " 'passed', 'h', 0, 0)", (j, js))
            jc = conn.execute("INSERT INTO schedules (job_id, kind, watch, created_by, created_ms, updated_by,"
                              " updated_ms) VALUES (?, 'ci', 'https://x.org/y@main', 'a', 0, 'a', 0)", (j,)).lastrowid
            conn.execute("INSERT INTO schedule_watches (schedule_id, repo, branch, sha, built_sha, changed_ms)"
                         " VALUES (?, 'https://x.org/y', 'main', 'j', 'j', 1)", (jc,))
            ins = ("INSERT INTO chains (name, created_by, created_ms, deleted_ms, days, time, mode, time_by,"
                   " last_fired_ms, watch, watch_by, watch_mode) VALUES (?, 'c', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)")
            a = conn.execute(ins, ("A", 0, 31, "03:00", "release", "erin", 5, "https://x.org/y@main", "frank",
                                   "test")).lastrowid
            b = conn.execute(ins, ("B", 0, 0, "", "test", "", 0, "", "", "test")).lastrowid
            gone = conn.execute(ins, ("C", 9, 127, "01:00", "test", "erin", 0, "https://x.org/z@dev", "erin",
                                      "test")).lastrowid
            conn.execute("INSERT INTO chain_watches (chain_id, repo, branch, sha, built_sha, changed_ms, moved_ms)"
                         " VALUES (?, 'https://x.org/y', 'main', 's', 'b', 1, 2)", (a,))
            conn.execute("INSERT INTO chain_watches (chain_id, repo, branch, sha, built_sha, changed_ms)"
                         " VALUES (?, 'https://x.org/z', 'dev', 'g', 'g', 1)", (gone,))
            conn.execute("INSERT INTO kv (key, value) VALUES ('chain_watches.checked_ms', '1')")
        self._migrate(conn, 51)
        got = [tuple(r) for r in conn.execute("SELECT id, job_id, chain_id, kind, days, time, watch, mode, set_by,"
                                              " enabled, last_fired_ms FROM schedules ORDER BY id")]
        self.assertEqual(got[:2], [(js, j, None, "nightly", 127, "02:00", "", "", "", 1, 0),   # a job's: ids kept
                                   (jc, j, None, "ci", 0, "", "https://x.org/y@main", "", "", 1, 0)])
        self.assertEqual(got[2:], [(jc + 1, None, a, "nightly", 31, "03:00", "", "release", "erin", 1, 5),
                                   (jc + 2, None, a, "ci", 0, "", "https://x.org/y@main", "test", "frank", 1, 0)])
        self.assertEqual([tuple(r) for r in conn.execute("SELECT * FROM schedule_watches ORDER BY schedule_id")],
                         [(jc, "https://x.org/y", "main", "j", "j", 1, 0),
                          (jc + 2, "https://x.org/y", "main", "s", "b", 1, 2)])      # a deleted chain's: gone
        self.assertEqual([r[0] for r in conn.execute("SELECT updated_by FROM schedules WHERE chain_id = ? ORDER BY id",
                                                     (a,))], ["erin", "frank"])
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM kv WHERE key LIKE 'chain_watches%'").fetchone()[0], 0)
        self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name = 'chain_watches'").fetchone())
        with self.assertRaises(sqlite3.IntegrityError):                # a job's or a pipeline's, not both
            conn.execute("INSERT INTO schedules (job_id, chain_id, kind, created_by, created_ms, updated_by,"
                         " updated_ms) VALUES (?, ?, 'ci', 'a', 0, 'a', 0)", (j, a))
        db.migrate(conn)
        self.assertEqual(([w["kind"] for w in schedules.of_chain(conn, a)], schedules.of_chain(conn, b)),
                         (["ci", "nightly"], []))
        self.assertIsNone(chains.get(conn, gone))

    def test_migration_53_names_a_step_s_job_job(self):
        conn = self._at(52)
        steps = [{"name": "s", "schedule": 7, "cells": ["el9"], "after": []},
                 {"name": "t", "schedule": 8, "cells": ["el9"], "after": [{"step": "s", "when": "succeeded"}]}]
        with db.transaction(conn):
            c = conn.execute("INSERT INTO chains (name, created_by, created_ms, deleted_ms) VALUES ('X', 'c', 0, 1)"
                             ).lastrowid                            # a deleted one's too
            conn.execute("INSERT INTO chain_versions (chain_id, version, steps, content_sha256, created_by,"
                         " created_ms) VALUES (?, 1, ?, 'old', 'c', 0)", (c, json.dumps(steps)))
        self._migrate(conn, 53)
        r = conn.execute("SELECT * FROM chain_versions").fetchone()
        want = [{"name": "s", "job": 7, "cells": ["el9"], "after": []},
                {"name": "t", "job": 8, "cells": ["el9"], "after": [{"step": "s", "when": "succeeded"}]}]
        self.assertEqual((r["steps"], r["content_sha256"]), (json.dumps(want), chains.content_sha256(want)))

    def test_migration_52_gives_each_pipeline_its_own_jobs(self):
        conn = self._at(51)
        ins = ("INSERT INTO jobs (community, community_dir, name, package, platforms, head, head_by, deleted_ms,"
               " content_sha256, created_by, created_ms, updated_by, updated_ms) VALUES (?, 'D', ?, 'P',"
               " '[\"el9\"]', ?, ?, ?, ?, 'a', 0, 'a', 0)")
        st = lambda name, sid, **more: dict({"name": name, "schedule": sid, "cells": ["el9"], "after": []}, **more)  # noqa: E731
        with db.transaction(conn):
            a = conn.execute(ins, ("lcg", "a", 1, "erin", 0, "ha")).lastrowid
            b = conn.execute(ins, ("key4hep", "b", 0, "", 0, "hb")).lastrowid
            gone = conn.execute(ins, ("lcg", "c", 0, "", 5, "hc")).lastrowid
            x = conn.execute("INSERT INTO chains (name, created_by, created_ms) VALUES ('X', 'c', 0)").lastrowid
            y = conn.execute("INSERT INTO chains (name, created_by, created_ms, deleted_ms) VALUES ('Y', 'c', 0, 1)"
                             ).lastrowid
            for cid, n, steps in ((x, 1, [st("s", a), st("t", b), st("u", a)]), (x, 2, [st("s", a), st("v", gone)]),
                                  (y, 1, [st("s", a)])):
                conn.execute("INSERT INTO chain_versions (chain_id, version, steps, content_sha256, created_by,"
                             " created_ms) VALUES (?, ?, ?, 'old', 'c', 0)", (cid, n, json.dumps(steps)))
        self._migrate(conn, 52)
        got = [tuple(r) for r in conn.execute("SELECT id, chain_id, derived_from, derived_sha256, name, community,"
                                              " content_sha256, head, head_by FROM jobs WHERE chain_id IS NOT NULL")]
        ca, cb = gone + 1, gone + 2
        took = sch._template_sha256
        self.assertEqual(got, [(ca, x, a, took(conn, a), "a", "lcg", "ha", 0, ""),
                               (cb, x, b, took(conn, b), "b", "key4hep", "hb", 0, "")])
        v = {(r["chain_id"], r["version"]): (json.loads(r["steps"]), r["content_sha256"])
             for r in conn.execute("SELECT * FROM chain_versions")}
        self.assertEqual([s["schedule"] for s in v[x, 1][0]], [ca, cb, ca])
        self.assertEqual([s["schedule"] for s in v[x, 2][0]], [ca, gone])             # a job gone stays named
        self.assertEqual([s["schedule"] for s in v[y, 1][0]], [a])                    # a pipeline gone: as it was
        self.assertEqual((v[x, 1][1], v[y, 1][1]), (chains.content_sha256(v[x, 1][0]), "old"))
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        with self.assertRaises(sqlite3.IntegrityError):                # a copy's name: one per pipeline
            conn.execute(ins.replace("deleted_ms,", "chain_id, deleted_ms,").replace("?, ?, 'a'", "?, ?, ?, 'a'"),
                         ("lcg", "a", 0, "", x, 0, "h"))
        db.migrate(conn)
        self.assertEqual([(j["id"], j["enabled"], sch.template(conn, j)) for j in sch.of_chain(conn, x)],
                         [(cb, True, None), (ca, True, None)])

    def test_variants_are_defaults_chains_and_count_in_the_hash_only_when_there(self):
        s = sch.check(_p(variants=["gcc15::opt", "clang::opt"]), "lcg")
        self.assertEqual((s["variants"], sch.cells(s)[:2]),
                         (["clang::opt", "gcc15::opt"], [("aarch64-el9", "clang::opt"), ("aarch64-el9", "gcc15::opt")]))
        plain = sch.check(_p(), "lcg")
        self.assertEqual(plain["variants"], [])
        self.assertEqual(sch.cells(plain), [("aarch64-el9", ""), ("x86_64-el9", "")])
        h = sch.content_sha256(plain)
        import hashlib                                          # the hash schedules had before variants
        before = hashlib.sha256(json.dumps({k: plain[k] for k in sch._CONTENT}, sort_keys=True,
                                           separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(h, before)
        self.assertNotEqual(h, sch.content_sha256(s))
        self.assertEqual(sch.check(_p(variants=["gcc15::", "::clang"]), "lcg")["variants"], ["clang", "gcc15"])
        for bad in (["a b"], [""], ["x", "x"], "gcc15", ["v%d" % i for i in range(17)], ["::"], ["a", "a::"],
                    ["v" * 150]):
            with self.assertRaises(sch.Invalid, msg=bad):
                sch.check(_p(variants=bad), "lcg")
        with self.assertRaises(sch.Invalid):                       # 32 platforms x 3 variants: too many builds
            sch.check(_p(platforms=["p%d" % i for i in range(32)], variants=["a", "b", "c"]), "lcg")
        self.assertEqual((sch.cell_key("x86_64-el9", ""), sch.cell_key("x86_64-el9", "gcc15::opt")),
                         ("x86_64-el9", "x86_64-el9 gcc15::opt"))

    def test_migration_22_keeps_the_runs_and_lets_variants_share_a_night(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        conn = db.connect(os.path.join(d, "old.db"))
        self.addCleanup(conn.close)
        for n in range(21):                                        # a database of migration 21
            with db.transaction(conn):
                for stmt in db.MIGRATIONS[n]:
                    conn.execute(stmt)
                conn.execute("PRAGMA user_version=%d" % (n + 1))
        with db.transaction(conn):
            conn.execute("INSERT INTO schedules (community, community_dir, name, package, version, defaults,"
                         " extra_repos, set_vars, platforms, rebuild, debug, jobs, extra_build_args, days, time,"
                         " certify, cvmfs, certify_groups, enabled, content_sha256, revision, last_fired_ms,"
                         " created_by, created_ms, updated_by, updated_ms) VALUES ('lcg', 'LCG', 'n', 'ROOT', '',"
                         " '', '', '{}', '[\"x86_64-el9\"]', 0, 0, 0, '', 127, '02:00', 0, 0, '[\"lcg\"]', 1,"
                         " 'h', 1, 0, 'a', 0, 'a', 0)")
            conn.execute("INSERT INTO schedule_runs (schedule_id, night, platform, attempt, state, content_sha256,"
                         " created_ms, updated_ms) VALUES (1, '2026-10-28', 'x86_64-el9', 1, 'passed', 'h', 0, 0)")
        db.migrate(conn)
        r = conn.execute("SELECT * FROM schedule_runs").fetchone()
        self.assertEqual((r["platform"], r["variant"], r["state"]), ("x86_64-el9", "", "passed"))
        self.assertEqual(sch.get(conn, 1)["variants"], [])
        with db.transaction(conn):
            conn.execute("INSERT INTO schedule_runs (job_id, night, platform, variant, attempt, state,"
                         " content_sha256, created_ms, updated_ms) VALUES (1, '2026-10-28', 'x86_64-el9', 'gcc15', 1,"
                         " 'queued', 'h', 0, 0)")
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'"
                                            " AND tbl_name = 'schedule_runs'")}
        self.assertTrue({"schedule_runs_night", "schedule_runs_entry", "schedule_runs_state"} <= names)

    def test_the_content_hash_leaves_out_when_and_whether(self):
        h = sch.content_sha256(sch.check(_p(), "lcg"))
        self.assertEqual(h, sch.content_sha256(sch.check(_p(time="03:30", days=1, enabled=False), "lcg")))
        self.assertNotEqual(h, sch.content_sha256(sch.check(_p(platforms=["x86_64-el9"]), "lcg")))
        self.assertNotEqual(h, sch.content_sha256(sch.check(_p(defaults="release"), "lcg")))
        self.assertEqual(h, sch.content_sha256(sch.check(_p(platforms=["aarch64-el9", "x86_64-el9"]), "lcg")))
        r = sch.content_sha256(sch.check(_p(extra_repos="https://github.com/o/p@main"), "lcg"))
        self.assertEqual(r, sch.content_sha256(sch.check(_p(extra_repos="https://github.com/o/p@main;"), "lcg")))


class WhenTest(unittest.TestCase):
    def test_the_weekdays(self):
        s = sch.check(_p(days=0b0000001), "lcg")                   # Mondays only
        got = schedules.occurrences(s, _ms(2026, 10, 26, 0, 0), _ms(2026, 11, 9, 23, 0), dt.timezone.utc)
        self.assertEqual([n for n, _ in got], ["2026-10-26", "2026-11-02", "2026-11-09"])

    def test_a_time_skipped_in_spring_runs_at_the_first_minute_after(self):
        s = sch.check(_p(time="02:30"), "lcg")
        (night, ms), = schedules.occurrences(s, _ms(2026, 3, 28, 12, 0), _ms(2026, 3, 29, 12, 0), ZURICH)
        self.assertEqual((night, dt.datetime.fromtimestamp(ms / 1000, ZURICH).strftime("%H:%M")),
                         ("2026-03-29", "03:00"))

    def test_a_time_repeated_in_autumn_runs_once(self):
        s = sch.check(_p(time="02:30"), "lcg")
        got = schedules.occurrences(s, _ms(2026, 10, 24, 12, 0), _ms(2026, 10, 25, 12, 0), ZURICH)
        self.assertEqual([(n, ms) for n, ms in got], [("2026-10-25", _ms(2026, 10, 25, 0, 30))])

    def test_the_next_run(self):
        s = sch.check(_p(time="02:00"), "lcg")
        self.assertEqual(schedules.next_ms(s, _ms(2026, 10, 28, 1, 0), ZURICH), _ms(2026, 10, 29, 1, 0))


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, main, "settings", main.settings)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "orch.db")
        self.conn = db.connect(path)
        db.migrate(self.conn)
        self.addCleanup(self.conn.close)
        main.settings = config.Settings(env={
            "GITLAB_API_URL": "https://gl/api/v4", "BITS_ORCH_DB": path,
            "BITS_ADMINS_POLICY": "lcg @alice\natlas @bob\n* @carol"})
        self.dirs = ["LCG", "atlas", "README.md"]

        class Console:                                  # the console project's communities/
            def tree(_, path, ref="main"):
                return [{"type": "blob" if "." in n else "tree", "name": n} for n in self.dirs]
        for p in (patch.object(main, "sessions", BearerSessions()),
                  patch.object(schedules, "time_zone", lambda: ZURICH),
                  patch("console_backend.orch.kinds.Deps.reader", lambda _: Console())):
            p.start()
            self.addCleanup(p.stop)
        self.client = TestClient(main.app)

    def _do(self, method, user, path, body=None):
        return self.client.request(method, path, json=body, headers={"Authorization": "Bearer " + user})

    def test_a_job_and_its_schedules_one_by_one(self):
        job = {k: v for k, v in _p().items() if k != "time"}
        self.assertEqual(self._do("POST", "bob", "/ops/jobs", dict(job, community="lcg")).status_code, 403)
        self.assertEqual(self._do("POST", "alice", "/ops/jobs", dict(job, platforms=[], community="lcg"))
                         .status_code, 400)
        j = self._do("POST", "alice", "/ops/jobs", dict(job, community="lcg")).json()
        self.assertEqual((j["schedules"], j["community_dir"], "days" in j, "time" in j), ([], "LCG", False, False))
        u = "/ops/jobs/%d/schedules" % j["id"]
        for bad in ({"kind": "hourly"}, {"kind": "nightly", "days": 0, "time": "02:00"},
                    {"kind": "nightly", "days": 1, "time": "2"}, {"kind": "ci", "watch": ""},
                    {"kind": "ci", "watch": "https://x.org/y"}, {"kind": "publish", "days": 1, "time": "02:00",
                                                                  "enabled": "yes"}, []):
            self.assertEqual(self._do("POST", "alice", u, bad).status_code, 400, bad)
        self.assertEqual(self._do("POST", "bob", u, {"kind": "nightly", "days": 1, "time": "02:00"}).status_code,
                         403)
        two = self._do("POST", "alice", u, {"kind": "nightly", "days": 127, "time": "02:00"}).json()
        late = self._do("POST", "alice", u, {"kind": "nightly", "days": 127, "time": "22:00"}).json()
        ci = self._do("POST", "alice", u, {"kind": "ci", "watch": "https://x.org/y@main"}).json()
        self.assertEqual((two["kind"], two["set_by"], ci["watching"], "next_run_ms" in ci), ("nightly", "alice", [], False))
        self.assertGreater(late["next_run_ms"], two["next_run_ms"] - 86400 * 1000)
        r = self._do("PUT", "alice", "%s/%d" % (u, two["id"]), {"kind": "nightly", "days": 1, "time": "03:00",
                                                               "enabled": False})
        self.assertEqual((r.status_code, r.json()["time"], r.json()["next_run_ms"]), (200, "03:00", None), r.text)
        self.assertEqual(self._do("PUT", "alice", "%s/%d" % (u, two["id"]), {"kind": "ci", "watch": ci["watch"]})
                         .status_code, 400)                    # a schedule keeps its kind
        other = self._do("POST", "alice", "/ops/jobs", dict(job, name="other", community="lcg")).json()
        self.assertEqual(self._do("PUT", "alice", "/ops/jobs/%d/schedules/%d" % (other["id"], ci["id"]),
                                  {"kind": "ci", "watch": ci["watch"]}).status_code, 404)   # not its schedule
        r = self._do("PUT", "alice", "/ops/jobs/%d" % j["id"], dict(job, platforms=["x86_64-el9"], revision=1))
        self.assertEqual((r.status_code, [w["id"] for w in r.json()["schedules"]]),
                         (200, [ci["id"], two["id"], late["id"]]))          # what is built: its schedules stay
        self.assertEqual(self._do("DELETE", "alice", "%s/%d" % (u, late["id"])).json(), {"deleted": late["id"]})
        self.assertEqual(self._do("DELETE", "alice", "%s/%d" % (u, late["id"])).status_code, 404)
        self._do("PUT", "alice", "%s/%d" % (u, two["id"]), {"kind": "nightly", "days": 1, "time": "03:00"})
        r = self._do("POST", "alice", "/ops/jobs/%d/pause" % j["id"]).json()
        self.assertEqual((r["enabled"], r["schedules"][1]["next_run_ms"]), (False, None))   # the job paused
        r = self._do("PUT", "alice", "%s/%d" % (u, two["id"]), {"kind": "nightly", "days": 1, "time": "03:00"})
        self.assertEqual(r.json()["next_run_ms"], None)
        r = self._do("POST", "alice", "/ops/jobs/%d/resume" % j["id"]).json()
        self.assertEqual((r["enabled"], r["schedules"][1]["next_run_ms"] > 0), (True, True))
        got = self._do("GET", "bob", "/ops/jobs?community=lcg").json()["jobs"]       # anyone reads them
        self.assertEqual([(x["name"], len(x["schedules"]), "approval" in x) for x in got],
                         [("ROOT nightly", 2, False), ("other", 0, False)])
        self.assertEqual(self._do("GET", "alice", "/ops/jobs?community=lcg").json()["jobs"][0]["approval"], None)
        kinds = [(e["kind"], e["payload"].get("schedule")) for e in events.since(self.conn, 0, subject=sch.subject(j["id"]))]
        self.assertEqual(kinds, [("job.created", None), ("schedule.added", two["id"]), ("schedule.added", late["id"]),
                                 ("schedule.added", ci["id"]), ("schedule.changed", two["id"]),
                                 ("job.updated", None), ("schedule.removed", late["id"]), ("schedule.changed", two["id"]),
                                 ("job.paused", None), ("schedule.changed", two["id"]),
                                 ("job.resumed", None)])
        self.assertEqual(self._do("DELETE", "alice", "/ops/jobs/%d" % j["id"]).json(), {"deleted": j["id"]})
        self.assertEqual(self._do("POST", "alice", u, {"kind": "nightly", "days": 1, "time": "02:00"}).status_code,
                         404)

    def test_another_community_s_admin_and_the_fields_of_one_of_each_kind(self):
        job = {k: v for k, v in _p().items() if k != "time"}
        j = self._do("POST", "alice", "/ops/jobs", dict(job, community="lcg")).json()
        u = "/ops/jobs/%d/schedules" % j["id"]
        w = self._do("POST", "alice", u, {"kind": "nightly", "days": 127, "time": "02:00"}).json()
        for method, path, body in (("PUT", "/ops/jobs/%d" % j["id"], dict(job, revision=1)),
                                   ("DELETE", "/ops/jobs/%d" % j["id"], None), ("POST", u, {"kind": "ci"}),
                                   ("PUT", "%s/%d" % (u, w["id"]), {"kind": "nightly", "days": 1, "time": "01:00"}),
                                   ("DELETE", "%s/%d" % (u, w["id"]), None),
                                   ("POST", "/ops/jobs/%d/pause" % j["id"], None)):
            self.assertEqual(self._do(method, "bob", path, body).status_code, 403, path)   # atlas's admin
        old = self._do("GET", "alice", "/ops/schedules?community=lcg").json()["schedules"][0]
        self.assertEqual(self._do("PUT", "alice", "/ops/schedules/%d" % j["id"], old).status_code, 200)
        self._do("POST", "alice", u, {"kind": "nightly", "days": 127, "time": "22:00"})
        r = self._do("PUT", "alice", "/ops/schedules/%d" % j["id"], dict(old, revision=2))   # two nightlies:
        self.assertEqual(r.status_code, 400)                                                 # not as one field
        self.assertIn("several schedules of a kind", r.json()["detail"])
        self.assertEqual(len(schedules.of_job(self.conn, j["id"])), 2)
        for i in range(6):
            self._do("POST", "alice", u, {"kind": "publish", "days": 1, "time": "0%d:00" % i})
        r = self._do("POST", "alice", u, {"kind": "publish", "days": 1, "time": "09:00"})
        self.assertEqual((r.status_code, len(schedules.of_job(self.conn, j["id"]))), (400, sch.MAX_SCHEDULES))

    def test_a_schedule_changed_or_added_fires_nothing_gone_by(self):
        j = sch.create(self.conn, sch.check_job(_p(), "LCG"), "alice", [])
        w = sch.add_schedule(self.conn, j["id"], schedules.check({"kind": "nightly", "days": 127, "time": "02:00"}),
                             "alice")
        with db.transaction(self.conn):
            self.conn.execute("UPDATE schedules SET last_fired_ms = 5 WHERE id = ?", (w["id"],))
        mode = schedules.check({"kind": "nightly", "days": 127, "time": "02:00", "enabled": True})
        self.assertEqual(sch.change_schedule(self.conn, j["id"], w["id"], mode, "bob")["last_fired_ms"], 5)
        for again in ({"time": "03:00"}, {"days": 1}):
            with db.transaction(self.conn):
                self.conn.execute("UPDATE schedules SET last_fired_ms = 5 WHERE id = ?", (w["id"],))
            new = schedules.check(dict({"kind": "nightly", "days": 127, "time": "02:00"}, **again))
            self.assertGreater(sch.change_schedule(self.conn, j["id"], w["id"], new, "bob")["last_fired_ms"], 5)
        off = schedules.check({"kind": "nightly", "days": 1, "time": "03:00", "enabled": False})
        sch.change_schedule(self.conn, j["id"], w["id"], off, "bob")
        with db.transaction(self.conn):
            self.conn.execute("UPDATE schedules SET last_fired_ms = 5 WHERE id = ?", (w["id"],))
        on = dict(off, enabled=True)                                   # a resume
        self.assertGreater(sch.change_schedule(self.conn, j["id"], w["id"], on, "bob")["last_fired_ms"], 5)
        self.assertGreater(w["last_fired_ms"], 0)                      # added: from now

    def test_the_old_schedule_files_are_counted_for_an_admin(self):
        asked = []

        class Reader:
            def tree(self, path, ref="main"):
                asked.append(path)
                return [{"type": "blob", "name": "a.json"}, {"type": "blob", "name": "x.md"},
                        {"type": "tree", "name": "b.json"}]
        with patch("console_backend.orch.kinds.Deps.reader", lambda self: Reader()):
            r = self._do("GET", "alice", "/ops/jobs/files-left?community=LCG")
            self.assertEqual((r.status_code, r.json()), (200, {"files": 1}))
            self.assertEqual(asked, ["communities/LCG/pipelines"])
            self.assertEqual(self._do("GET", "bob", "/ops/jobs/files-left?community=LCG").status_code, 403)
            self.assertEqual(self._do("GET", "alice", "/ops/jobs/files-left?community=../x").status_code, 400)

    def test_whoever_turns_the_head_claim_on_is_named(self):
        s = self._do("POST", "alice", "/ops/schedules", dict(_p(head=True), community="lcg")).json()
        self.assertEqual(s["head_by"], "alice")
        u = "/ops/schedules/%d" % s["id"]
        for user, head, rev, want in (("carol", True, 1, "alice"), ("carol", False, 2, ""),
                                      ("carol", True, 3, "carol")):
            r = self._do("PUT", user, u, dict(_p(head=head), revision=rev))
            self.assertEqual((r.status_code, r.json().get("head_by")), (200, want), r.text)

    def test_a_schedule_takes_its_directory_name_from_the_console(self):
        r = self._do("POST", "alice", "/ops/schedules", dict(_p(), community="lCg"))
        self.assertEqual((r.status_code, r.json()["community_dir"]), (200, "LCG"), r.text)
        self.dirs = ["LCG", "lcg"]
        r = self._do("POST", "alice", "/ops/schedules", dict(_p(name="b"), community="lcg"))
        self.assertEqual(r.status_code, 400)
        self.assertIn("differ only in case", r.json()["detail"])
        self.dirs = ["README.md"]
        self.assertIn("no directory communities/lcg", self._do(
            "POST", "alice", "/ops/schedules", dict(_p(name="c"), community="lcg")).json()["detail"])

    def test_admins_edit_a_communitys_schedules_and_anyone_reads_them(self):
        self.assertEqual(self._do("POST", "bob", "/ops/schedules", dict(_p(), community="lcg")).status_code, 403)
        self.assertEqual(self._do("POST", "alice", "/ops/schedules", dict(_p(time="9"), community="lcg"))
                         .status_code, 400)
        r = self._do("POST", "alice", "/ops/schedules", dict(_p(), community="LCG"))
        self.assertEqual(r.status_code, 200, r.text)
        s = r.json()
        self.assertEqual((s["community"], s["community_dir"], s["revision"], s["approval"]),
                         ("lcg", "LCG", 1, None))
        self.assertGreater(s["next_run_ms"], db.now_ms())
        self.assertEqual(self._do("POST", "alice", "/ops/schedules", dict(_p(), community="lcg"))
                         .status_code, 400)                                      # same name
        read = self._do("GET", "dave", "/ops/schedules?community=lcg").json()
        self.assertEqual((read["time_zone"], [x["id"] for x in read["schedules"]]), ("Europe/Zurich", [s["id"]]))
        self.assertNotIn("approval", read["schedules"][0])                        # admins only
        self.assertEqual(self._do("GET", "dave", "/ops/schedules").json()["schedules"], [])
        u = "/ops/schedules/%d" % s["id"]
        self.assertEqual(self._do("PUT", "bob", u, dict(_p(), revision=1)).status_code, 403)
        r = self._do("PUT", "alice", u, dict(_p(time="03:15"), revision=1))
        self.assertEqual(r.json()["community_dir"], "LCG")
        self.assertEqual((r.status_code, r.json()["revision"], r.json()["content_sha256"]),
                         (200, 2, s["content_sha256"]))                           # time: same content
        self.assertEqual(self._do("PUT", "alice", u, dict(_p(), revision=1)).status_code, 409)
        self.assertEqual(self._do("PUT", "alice", u, dict(_p(), revision="x")).status_code, 400)
        r = self._do("POST", "alice", u + "/pause")
        self.assertEqual((r.json()["enabled"], r.json()["next_run_ms"]), (False, None))
        r = self._do("PUT", "alice", u, dict(_p(time="01:00"), revision=3))   # no enabled: stays paused
        self.assertEqual((r.status_code, r.json()["enabled"]), (200, False))
        self.assertEqual(self._do("POST", "alice", "/ops/schedules",
                                  dict(_p(name="x", certify_groups=["atlas"]), community="lcg")).status_code, 403)
        self.assertTrue(self._do("POST", "alice", u + "/resume").json()["enabled"])
        self.assertEqual(self._do("POST", "alice", u + "/stop").status_code, 404)
        self.assertEqual(self._do("DELETE", "carol", u).json(), {"deleted": s["id"]})
        self.assertEqual(self._do("DELETE", "carol", u).status_code, 404)
        kinds = [(r["kind"], sorted(json.loads(r["payload"]))) for r in self.conn.execute(
            "SELECT kind, payload FROM events WHERE subject = ? ORDER BY seq", (sch.subject(s["id"]),))]
        self.assertEqual(kinds, [("job.created", ["after"]), ("job.updated", ["after", "before"]),
                                 ("job.paused", ["after", "before"]), ("job.updated", ["after", "before"]),
                                 ("job.resumed", ["after", "before"]), ("job.deleted", ["before"])])
        self.assertEqual(self.client.get("/ops/schedules").status_code, 401)

    def test_a_schedules_publish_route_is_kept(self):
        r = self._do("POST", "alice", "/ops/schedules",
                     dict(_p(publish_path="staged", direct_s3=False), community="lcg"))
        self.assertEqual((r.status_code, r.json()["publish_path"], r.json()["direct_s3"]), (200, "staged", "false"))
        read = self._do("GET", "dave", "/ops/schedules?community=lcg").json()["schedules"][0]
        self.assertEqual((read["publish_path"], read["direct_s3"]), ("staged", "false"))

    def test_a_publishing_schedule_shows_its_next_publish_and_its_approval(self):
        r = self._do("POST", "alice", "/ops/schedules", dict(_p(certify=False, nightly=False, publish=True,
                     publish_days=sch.EVERY_DAY, publish_time="05:00"), community="lcg"))
        self.assertEqual(r.status_code, 200, r.text)
        s = r.json()
        self.assertEqual((s["next_run_ms"], s["approval"]), (None, None))
        self.assertGreater(s["next_publish_ms"], db.now_ms())
        u = "/ops/schedules/%d/run" % s["id"]
        self.assertEqual(self._do("POST", "alice", u, {"publish": "yes"}).status_code, 400)
        self.assertEqual(self._do("POST", "alice", u, {"publish": True}).status_code, 503)   # the queue is off

    def test_publishing_on_a_commit_is_refused(self):
        r = self._do("POST", "alice", "/ops/schedules", dict(_p(certify=False, nightly=False, publish=True,
                     on_commit="publish", watch="https://x.org/y@main"), community="lcg"))
        self.assertEqual(r.status_code, 400)
        self.assertIn("on_commit: publish is retired", r.text)

    def test_a_client_without_the_scenarios_keeps_them(self):
        r = self._do("POST", "alice", "/ops/schedules", dict(_p(certify=False, nightly=False, publish=True,
                     on_commit="build", watch="https://x.org/y@main", release_view=True), community="lcg"))
        s = r.json()
        old = {k: v for k, v in _p(certify=False, watch="https://x.org/y@main", time="04:00").items()}
        r = self._do("PUT", "alice", "/ops/schedules/%d" % s["id"], dict(old, revision=1))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([r.json()[k] for k in sch.SCENARIO_FIELDS], [s[k] for k in sch.SCENARIO_FIELDS])
        self.assertEqual(r.json()["content_sha256"], s["content_sha256"])

    def test_a_change_may_come_from_the_console_and_the_app(self):
        main.settings.frontend_origin = "https://pages"            # another origin: a preflight
        r = self.client.options("/ops/schedules/1", headers={"Origin": "https://pages",
                                                            "Access-Control-Request-Method": "PUT"})
        self.assertIn("PUT", r.headers["Access-Control-Allow-Methods"])

    def test_the_matrix_for_anyone_and_run_now_for_admins(self):
        s = self._do("POST", "alice", "/ops/schedules", dict(_p(), community="LCG")).json()
        m = self._do("GET", "dave", "/ops/nightlies?community=lcg&nights=3").json()
        self.assertEqual((len(m["nights"]), [r["job"]["id"] for r in m["rows"]], m["time_zone"]),
                         (3, [s["id"]], "Europe/Zurich"))
        self.assertEqual(self._do("GET", "dave", "/ops/nightlies").json()["rows"], [])
        u = "/ops/schedules/%d/run" % s["id"]
        self.assertEqual(self._do("POST", "bob", u, {}).status_code, 403)
        self.assertEqual(self._do("POST", "alice", u, {}).status_code, 503)      # the queue is off
        self.assertEqual(self._do("POST", "alice", u, {"platforms": "x"}).status_code, 400)
        self.assertEqual(self._do("POST", "alice", u, {"cells": [1]}).status_code, 400)
        v = self._do("POST", "alice", "/ops/schedules", dict(_p(name="dev3", variants=["gcc15::opt"]),
                                                             community="LCG")).json()
        self.assertEqual(v["variants"], ["gcc15::opt"])
        row = [r for r in self._do("GET", "dave", "/ops/nightlies?community=lcg").json()["rows"]
               if r["job"]["id"] == v["id"]][0]
        self.assertEqual([c["key"] for c in row["job"]["cells"]],
                         ["aarch64-el9 gcc15::opt", "x86_64-el9 gcc15::opt"])
        ci = self._do("POST", "alice", "/ops/jobs/%d/schedules" % v["id"],
                      {"kind": "ci", "watch": "https://x.org/y@main", "enabled": False}).json()
        row = [r for r in self._do("GET", "dave", "/ops/nightlies?community=lcg").json()["rows"]
               if r["job"]["id"] == v["id"]][0]
        self.assertEqual({(w["kind"], w["enabled"], w["id"] == ci["id"]) for w in row["job"]["schedules"]},
                         {("nightly", True, False), ("ci", False, True)})        # each, by its own id
        self.assertFalse({"time", "days", "nightly", "on_commit", "watch"} & set(row["job"]))


if __name__ == "__main__":
    unittest.main()
