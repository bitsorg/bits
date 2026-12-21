# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""A chain's runs: started from its latest version, one at a time."""

import datetime as dt
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from console_backend import config
from console_backend.orch import (approvals, build_queue, chain_runs, chains, db, events, failures, nightlies,
                                   jobs as sch, schedules, watches, worker)
from test_orch_chains import _schedule, approve_own, own
from test_orch_nightlies import COMMUNITY, Reader
import job_fixture


class ChainRunsTest(unittest.TestCase):

  def setUp(self):
    d = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, d, True)
    self.conn = db.connect(os.path.join(d, "orch.db"))
    self.addCleanup(self.conn.close)
    db.migrate(self.conn)
    self.lcg = _schedule(self.conn, "lcg", "LCG", ["el9", "el10"], ["opt"])
    self.k4h = _schedule(self.conn, "key4hep", "key4hep", ["el9", "el10"], ["opt"])
    self.chain = chains.create(self.conn, "Upgrade", [
        {"name": "lcg", "job": self.lcg},
        {"name": "k4h", "job": self.k4h, "cells": ["el9 opt"],
         "after": [{"step": "lcg", "when": "succeeded"}]}], "carol")["id"]
    self.lcg, self.k4h = own(self.conn, self.chain, self.lcg), own(self.conn, self.chain, self.k4h)

  def _finish(self, rid):
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_runs SET state = 'finished' WHERE id = ?", (rid,))

  def test_a_run_waits_on_every_step_and_cell(self):
    run = chain_runs.start(self.conn, self.chain, "carol")
    self.assertEqual((run["version"], run["mode"], run["trigger"], run["state"]),
                     (1, "development", "manual", "running"))
    self.assertEqual([(s["step"], s["platform"], s["variant"], s["cell"], s["state"], s["job_id"])
                      for s in run["steps"]],
                     [("lcg", "el10", "opt", "el10 opt", "waiting", self.lcg),
                      ("lcg", "el9", "opt", "el9 opt", "waiting", self.lcg),
                      ("k4h", "el9", "opt", "el9 opt", "waiting", self.k4h)])
    e = events.since(self.conn, 0, subject="chain:%d" % self.chain)[-1]
    self.assertEqual((e["kind"], e["actor"]["id"], e["payload"]),
                     ("chain.run_started", "carol", {"run": run["id"], "version": 1, "mode": "development",
                                                     "overwrite": False, "goal": "", "trigger": "manual", "rerun_of": None, "heads": None,
                                                     "for_communities": ["key4hep", "lcg"]}))

  def test_one_run_at_a_time(self):
    first = chain_runs.start(self.conn, self.chain, "carol")
    with self.assertRaises(chains.Invalid) as e:
      chain_runs.start(self.conn, self.chain, "carol")
    self.assertIn("run %d of this workflow is still running" % first["id"], str(e.exception))
    with self.assertRaises(chains.Invalid):
      chains.delete(self.conn, self.chain, "carol")
    with self.assertRaises(sqlite3.IntegrityError):            # the schema holds it too
      with db.transaction(self.conn):
        self.conn.execute("INSERT INTO chain_runs (chain_id, version, mode, trigger, started_by,"
                          " created_ms) VALUES (?, 1, 'test', 'manual', 'x', 0)", (self.chain,))
    self._finish(first["id"])
    second = chain_runs.start(self.conn, self.chain, "dave")
    self.assertEqual([r["id"] for r in chain_runs.listing(self.conn, self.chain)],
                     [second["id"], first["id"]])

  def test_the_latest_version_is_checked_again(self):
    s = sch.get(self.conn, self.k4h)
    p = {"name": s["name"], "package": s["package"], "platforms": ["el10"], "time": "02:00",
         "variants": ["opt"]}
    job_fixture.update(self.conn, self.k4h, p, "key4hep", "carol", s["revision"])
    with self.assertRaises(chains.Invalid) as e:
      chain_runs.start(self.conn, self.chain, "carol")
    self.assertIn("version 1 no longer holds: k4h: cells: el9 opt not built", str(e.exception))
    self.assertEqual(chain_runs.listing(self.conn, self.chain), [])

  def test_a_cell_name(self):
    self.assertEqual((chain_runs.cell("el9 opt"), chain_runs.cell("el9")), (("el9", "opt"), ("el9", "")))

  def test_what_cannot_start(self):
    for bad in (dict(mode="release"), dict(mode="x"), dict(trigger="push"), dict(trigger="cron"),
                dict(overwrite=True), dict(overwrite="yes")):
      with self.assertRaises(chains.Invalid, msg=bad):
        chain_runs.start(self.conn, self.chain, "carol", **bad)
    self.assertIsNone(chain_runs.start(self.conn, 999, "carol"))
    chains.delete(self.conn, self.chain, "carol")
    self.assertIsNone(chain_runs.start(self.conn, self.chain, "carol"))
    self.assertIsNone(chain_runs.get(self.conn, 999))


REPOS = {"lcg": "https://github.com/bitsorg/stacks.bits", "key4hep": "https://github.com/bitsorg/key4hep.bits"}
TAGS = {(REPOS["lcg"], "LCG-110"), (REPOS["key4hep"], "v1.0"),
        ("https://github.com/bitsorg/lcg.bits", "LCG_110")}


def _tag(url, name):
  return "f" * 40 if (url, name) in TAGS else ""


def _no_branch(url, name):
  return ""


class ReleaseTest(unittest.TestCase):

  def setUp(self):
    d = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, d, True)
    self.conn = db.connect(os.path.join(d, "orch.db"))
    self.addCleanup(self.conn.close)
    db.migrate(self.conn)
    self.base = {}
    self.lcg = self._schedule("lcg", "LCG", version="110", set={"release": "refs/tags/LCG-110"})
    self.k4h = self._schedule("key4hep", "key4hep", version="1.0", set={"release": "refs/tags/v1.0"},
                              extra_repos="https://github.com/bitsorg/lcg.bits@LCG_110")
    self.chain = chains.create(self.conn, "Release", [
        {"name": "lcg", "job": self.lcg},
        {"name": "k4h", "job": self.k4h, "after": [{"step": "lcg", "when": "published"}]}],
        "carol")["id"]
    for name in ("lcg", "k4h"):                       # the pipeline's own jobs, approved as theirs
      sid = own(self.conn, self.chain, getattr(self, name))
      self.base[sid] = self.base[getattr(self, name)]
      setattr(self, name, sid)
    approve_own(self.conn, self.chain, 5)

  def _schedule(self, community, name, approve=True, **more):
    p = dict({"name": name, "package": name, "platforms": ["el9"], "time": "02:00", "publish": True,
              "certify": True}, **more)
    s = job_fixture.create(self.conn, p, community, "carol")
    self.base[s["id"]] = p
    if approve:
      self._approve(s)
    return s["id"]

  def _approve(self, s):
    approvals.grant_standing(self.conn, sch.subject(s["id"]), s["content_sha256"], s["certify_groups"],
                             "alice", 5, 30, {"id": "x"}, b"\0" * 16)

  def _check(self, get_tag=_tag, get_head=_no_branch, group_recipes=lambda s: REPOS.get(s["community"]),
             overwrite=False):
    return chain_runs.release_check(self.conn, self.chain, group_recipes, overwrite, get_tag, get_head)

  def _change(self, sid, **more):
    s = sch.get(self.conn, sid)
    p = dict(self.base[sid], **more)                  # each change from the schedule as created
    job_fixture.update(self.conn, sid, p, s["community"], "carol", s["revision"])
    return sch.get(self.conn, sid)

  def test_a_release_run(self):
    problems, checked = self._check()
    self.assertEqual(problems, [])
    run = chain_runs.start(self.conn, self.chain, "carol", mode="release", overwrite=True, checked=checked)
    self.assertEqual((run["mode"], run["overwrite"]), ("release", True))
    self.assertEqual({(st["job_id"], st["job_sha256"]) for st in run["steps"]},
                     set(checked.items()))                  # what firing holds them to
    e = events.since(self.conn, 0, subject="chain:%d" % self.chain)[-1]
    self.assertEqual((e["payload"]["mode"], e["payload"]["overwrite"]), ("release", True))

  def test_what_a_release_needs(self):
    for more, why in ((dict(set={}), "LCG (lcg): a release builds release=refs/tags/<tag> (its goal's or its own"
                       " variable), not without release"),
                      (dict(set={"release": "LCG-110"}), "not release=LCG-110"),          # a branch
                      (dict(set={"release": "refs/tags/LCG-111"}), "LCG (lcg): no tag LCG-111 in "),
                      (dict(publish=False), "LCG (lcg) does not publish"),
                      (dict(extra_repos="https://github.com/bitsorg/lcg.bits"), "has no tag (its default branch)"),
                      (dict(extra_repos="https://github.com/bitsorg/lcg.bits@main"),
                       "LCG (lcg): main is not a tag of https://github.com/bitsorg/lcg.bits")):
      s = self._change(self.lcg, **more)
      self._approve(s)                               # a new content needs its own approval
      problems, checked = self._check()
      self.assertEqual(len(problems), 1, more)
      self.assertIn(why, problems[0])
      self.assertNotIn(self.lcg, checked)
      self.assertIn(self.k4h, checked)
    self._change(self.lcg, platforms=["el9", "el10"])   # a new content, not approved
    self.assertEqual(self._check()[0], ["LCG (lcg) has no standing approval in force for its groups"])
    s = self._change(self.lcg, version="")              # its version is not what a release takes
    self._approve(s)
    self.assertEqual(self._check()[0], [])
    s = self._change(self.lcg, version="LCG-110", platforms=["el9", "el10"])
    approvals.grant_standing(self.conn, sch.subject(s["id"]), s["content_sha256"], ["other"],
                             "alice", 5, 30, {"id": "x"}, b"\0" * 16)
    self.assertEqual(self._check()[0], ["LCG (lcg) has no standing approval in force for its groups"])

  def test_a_release_with_a_goal(self):
    v = chains.version(self.conn, self.chain)
    goals = {"branch": {"lcg": {"release": {"release": "LCG_110c"}}},
             "other": {"lcg": {"all": {"release": "LCG_110c"}, "release": {"release": "refs/tags/LCG-111"}}},
             "tag": {"lcg": {"all": {"release": "LCG_110c", "x": "1"}, "release": {"release": "refs/tags/LCG-110"}}}}
    chains.save(self.conn, self.chain, v["steps"], "carol", based_on=1, goals=goals)

    def check(goal):
      return chain_runs.release_check(self.conn, self.chain, lambda s: REPOS.get(s["community"]), False, _tag,
                                      _no_branch, goal=goal)
    self.assertEqual(check("")[0], [])                                       # the jobs' own release= tags
    self.assertIn("LCG (lcg): a release builds release=refs/tags/<tag>", check("branch")[0][0])
    self.assertIn("not release=LCG_110c", check("branch")[0][0])
    problems, _ = check("tag")                                               # what it builds is not approved
    self.assertEqual(problems, ["LCG (lcg) has no standing approval in force for its groups"])
    built = sch.with_set(sch.get(self.conn, self.lcg), {"release": "refs/tags/LCG-110", "x": "1"})
    self.assertEqual(chain_runs.released_as(self.conn, sch.get(self.conn, self.lcg), "tag")["content_sha256"],
                     built["content_sha256"])
    self._approve(built)                                                     # approved as the goal builds it
    problems, checked = check("tag")
    self.assertEqual((problems, checked[self.lcg]), ([], built["content_sha256"]))
    run = chain_runs.start(self.conn, self.chain, "carol", mode="release", checked=checked, goal="tag")
    self.assertEqual({st["job_sha256"] for st in run["steps"] if st["job_id"] == self.lcg}, {built["content_sha256"]})
    self.assertIn("no tag LCG-111 in", check("other")[0][0])
    with self.assertRaises(chains.Invalid):                                  # checked for another goal
      with db.transaction(self.conn):
        self.conn.execute("UPDATE chain_runs SET state = 'finished'")
      chain_runs.start(self.conn, self.chain, "carol", mode="release", checked=check("")[1], goal="tag")

  def test_a_release_stored_with_another_release_argument(self):
    with db.transaction(self.conn):                  # stored before the job check refused it
      self.conn.execute("UPDATE jobs SET extra_build_args = '--set release=other' WHERE id = ?", (self.lcg,))
    problems, _ = self._check()
    self.assertIn("LCG (lcg): its extra build arguments give release= too: it goes in its set", problems)

  def test_a_release_builds_a_test_package_s_step_only(self):
    s = self._change(self.k4h, publish=False, certify=False, set={})   # a test package's job: no approval
    self.assertIn("key4hep (key4hep): a release builds release=refs/tags/<tag>", self._check()[0][0])  # but the tag
    s = self._change(self.k4h, publish=False, certify=False, publish_path="staged")
    problems, checked = self._check(overwrite=True)
    self.assertEqual((problems, checked[self.k4h]), ([], s["content_sha256"]))
    run = chain_runs.start(self.conn, self.chain, "carol", mode="release", checked=checked, overwrite=True)
    self.assertEqual(run["mode"], "release")

  def test_a_job_two_steps_build_differently(self):
    chains.save(self.conn, self.chain, [
        {"name": "lcg", "job": self.lcg},
        {"name": "again", "job": self.lcg, "after": [{"step": "lcg", "when": "succeeded"}]}], "carol", based_on=1,
        goals={"G": {"again": {"all": {"x": "1"}}}})
    problems, _ = chain_runs.release_check(self.conn, self.chain, lambda s: REPOS.get(s["community"]), False, _tag,
                                           _no_branch, goal="G")
    self.assertIn("LCG (lcg): steps build it with other variables of their goal", problems)
    self.assertIsNone(chain_runs.released_as(self.conn, sch.get(self.conn, self.lcg), "G"))

  def test_runs_left_for_every_build(self):
    s = self._change(self.k4h, platforms=["el9", "el10"])
    approvals.grant_standing(self.conn, sch.subject(s["id"]), s["content_sha256"], ["key4hep"],
                             "alice", 1, 30, {"id": "x"}, b"\0" * 16)
    chains.save(self.conn, self.chain, [
        {"name": "lcg", "job": self.lcg},
        {"name": "k4h", "job": self.k4h, "cells": ["el9"],
         "after": [{"step": "lcg", "when": "published"}]},
        {"name": "again", "job": self.k4h, "cells": ["el9"],
         "after": [{"step": "k4h", "when": "succeeded"}]}], "carol", based_on=1)
    self.assertEqual(self._check()[0], ["key4hep (key4hep): its standing approval has 1 runs left,"
                                        " the workflow builds it 2 times"])

  def test_a_branch_of_the_tags_name(self):
    problems, _ = self._check(get_head=lambda url, name: "e" * 40)
    self.assertEqual(problems, ["key4hep (key4hep): LCG_110 is a branch of"
                                " https://github.com/bitsorg/lcg.bits as well as a tag"])

  def test_the_recipe_repository(self):
    problems, _ = self._check(group_recipes=lambda s: "")
    self.assertEqual(problems, ["LCG (lcg): its community has no group_recipes",
                                "key4hep (key4hep): its community has no group_recipes"])

    def fails(s):
      raise KeyError("ui-config")
    problems, _ = self._check(group_recipes=fails)
    self.assertEqual(problems[0], "LCG (lcg): cannot read its community's group_recipes: 'ui-config'")

  def test_gone(self):
    self.assertEqual(chain_runs.release_check(self.conn, 999, None), (["no such workflow or version"], {}))
    with db.transaction(self.conn):
      self.conn.execute("UPDATE jobs SET deleted_ms = 1 WHERE id = ?", (self.lcg,))
    self.assertEqual(self._check()[0], ["job %d is gone" % self.lcg])

  def test_overwrite_cannot_go_staged(self):
    s = self._change(self.lcg, publish_path="staged")
    self._approve(s)
    problems, checked = self._check()
    self.assertEqual(problems, [])
    self.assertEqual(self._check(overwrite=True)[0],
                     ["LCG (lcg) publishes on the staged path, which cannot replace"])
    with self.assertRaises(chains.Invalid) as e:
      chain_runs.start(self.conn, self.chain, "carol", mode="release", overwrite=True, checked=checked)
    self.assertIn("LCG (lcg) publishes on the staged path, which cannot replace", str(e.exception))
    chain_runs.start(self.conn, self.chain, "carol", mode="release", checked=checked)

  def test_each_tag_is_read_once(self):
    calls = []

    def read(url, name):
      calls.append((url, name))
      if url == "dead":
        raise watches.WatchError("dead: HTTP 503")
      return name
    once = chain_runs._memo(read)
    self.assertEqual([once("u", "a"), once("u", "a"), once("u", "b")], ["a", "a", "b"])
    for name in ("a", "b"):
      with self.assertRaises(watches.WatchError):
        once("dead", name)
    self.assertEqual(calls, [("u", "a"), ("u", "b"), ("dead", "a")])

  def test_a_tag_that_cannot_be_read(self):
    def fails(url, name):
      raise watches.WatchError("%s: HTTP 503" % url)
    problems, _ = self._check(fails)
    self.assertEqual(problems, ["LCG (lcg): cannot read the tags: %s: HTTP 503" % REPOS["lcg"],
                                "key4hep (key4hep): cannot read the tags: %s: HTTP 503" % REPOS["key4hep"]])

  def test_start_holds_what_was_checked(self):
    _, checked = self._check()
    with self.assertRaises(chains.Invalid) as e:
      chain_runs.start(self.conn, self.chain, "carol", mode="release")
    self.assertIn("LCG (lcg) was not checked for release: check again", str(e.exception))
    s = self._change(self.k4h, version="2.0")         # changed between the check and the start
    self._approve(s)
    with self.assertRaises(chains.Invalid) as e:
      chain_runs.start(self.conn, self.chain, "carol", mode="release", checked=checked)
    self.assertIn("key4hep (key4hep) changed since it was checked for release", str(e.exception))
    self.assertEqual(chain_runs.listing(self.conn, self.chain), [])

  def test_an_approval_revoked_after_the_check(self):
    _, checked = self._check()
    with db.transaction(self.conn):
      self.conn.execute("UPDATE approvals SET revoked_ms = 1")
    with self.assertRaises(chains.Invalid) as e:
      chain_runs.start(self.conn, self.chain, "carol", mode="release", checked=checked)
    self.assertIn("no standing approval in force", str(e.exception))


UTC = dt.timezone.utc
NOW = int(dt.datetime(2026, 12, 11, 12, 0, tzinfo=UTC).timestamp() * 1000)


class FireTest(unittest.TestCase):

  def setUp(self):
    d = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, d, True)
    self.conn = db.connect(os.path.join(d, "orch.db"))
    self.addCleanup(self.conn.close)
    db.migrate(self.conn)
    self.reader = Reader()
    self.reader.files["communities/Key4hep/ui-config.yaml"] = COMMUNITY.replace("LCG", "Key4hep")
    self.src = {"lcg": self._schedule("LCG", "LCG", version="110"),
                "k4h": self._schedule("Key4hep", "key4hep", version="1.0")}
    self.lcg, self.k4h = self.src["lcg"], self.src["k4h"]

  def _schedule(self, community, name, **more):
    p = dict({"name": name, "package": name, "platforms": ["x86_64-el9", "aarch64-el9"], "time": "02:00",
              "publish": True, "certify": True, "cvmfs": True, "set": {"release": "refs/tags/r1"}}, **more)
    return job_fixture.create(self.conn, p, community, "carol")["id"]

  def _made(self, cid):
    """Pipeline *cid*'s jobs approved; self.lcg and self.k4h its copies."""
    approve_own(self.conn, cid)
    for name, sid in self.src.items():
      r = self.conn.execute("SELECT id FROM jobs WHERE chain_id = ? AND derived_from = ?", (cid, sid)).fetchone()
      if r:
        setattr(self, name, r["id"])
    return cid

  def _chain(self, when="succeeded", mode="development", overwrite=False, lcg_stages=None):
    lcg = dict({"name": "lcg", "job": self.src["lcg"]}, **({"stages": lcg_stages} if lcg_stages else {}))
    cid = self._made(chains.create(self.conn, "Upgrade", [
        lcg, {"name": "k4h", "job": self.src["k4h"], "after": [{"step": "lcg", "when": when}]}], "carol")["id"])
    checked = chain_runs.release_check(self.conn, cid, lambda s: "r", overwrite, lambda u, n: "t",
                                       lambda u, n: "")[1] if mode == "release" else None
    return chain_runs.start(self.conn, cid, "carol", mode=mode, overwrite=overwrite, checked=checked)

  def _fire(self):
    return chain_runs.fire(self.conn, self.reader, "main", UTC, now=NOW)

  def _states(self, run):
    return [(r["step"], r["platform"], r["state"]) for r in chain_runs.get(self.conn, run["id"])["steps"]]

  def _run_of(self, run, step, platform):
    r = next(r for r in chain_runs.get(self.conn, run["id"])["steps"]
             if (r["step"], r["platform"]) == (step, platform))
    return r["schedule_run_id"]

  def _set(self, srid, **cols):
    with db.transaction(self.conn):
      self.conn.execute("UPDATE schedule_runs SET %s WHERE id = ?" % ", ".join("%s = ?" % c for c in cols),
                        tuple(cols.values()) + (srid,))

  def _variables(self, srid):
    q = self.conn.execute("SELECT q.variables FROM schedule_runs r JOIN build_queue q ON q.id = r.queue_entry"
                          " WHERE r.id = ?", (srid,)).fetchone()
    return {v["key"]: v["value"] for v in json.loads(q["variables"])}

  def test_test_was_development_s_name(self):
    run = self._chain()                                              # migration 55: what "test" was
    self.assertEqual(self._fire(), 1)
    srid = self._run_of(run, "lcg", "x86_64-el9")
    w = chains.add_schedule(self.conn, run["chain_id"], schedules.check(
        {"kind": "nightly", "days": 1, "time": "02:00", "mode": "development"}, "chain"), "erin")
    with db.transaction(self.conn):                                  # as stored before migration 55
      self.conn.execute("UPDATE schedules SET mode = 'test' WHERE id = ?", (w["id"],))
      self.conn.execute("UPDATE chain_runs SET mode = 'test' WHERE id = ?", (run["id"],))
      self.conn.execute("UPDATE schedule_runs SET trigger = 'test' WHERE id = ?", (srid,))
      self.conn.execute("UPDATE schedule_runs SET trigger = 'test', fired_by = 'publish' WHERE id = ?",
                        (self._run_of(run, "lcg", "aarch64-el9"),))  # not a workflow's: kept
      for stmt in db.MIGRATIONS[54]:
        self.conn.execute(stmt)
    self.assertEqual(chain_runs.get(self.conn, run["id"])["mode"], "development")
    self.assertEqual(schedules.get(self.conn, w["id"])["mode"], "development")
    got = dict(self.conn.execute("SELECT fired_by, trigger FROM schedule_runs WHERE id IN (?, ?)",
                                 (srid, self._run_of(run, "lcg", "aarch64-el9"))).fetchall())
    self.assertEqual(got, {"chain": "development", "publish": "test"})

  def test_a_test_run_fires_lane_by_lane(self):
    run = self._chain()
    self.assertEqual(self._fire(), 1)
    self.assertEqual(self._states(run), [("lcg", "aarch64-el9", "fired"), ("lcg", "x86_64-el9", "fired"),
                                         ("k4h", "aarch64-el9", "waiting"), ("k4h", "x86_64-el9", "waiting")])
    srid = self._run_of(run, "lcg", "x86_64-el9")
    r = self.conn.execute("SELECT * FROM schedule_runs WHERE id = ?", (srid,)).fetchone()
    self.assertEqual((r["fired_by"], r["trigger"], r["state"], r["job_id"]), ("chain", "development", "queued", self.lcg))
    v = self._variables(srid)
    self.assertNotIn("CERTIFY", v)
    self.assertNotIn("PUBLISH_CVMFS", v)
    self.assertEqual(self._fire(), 0)                       # nothing more until lcg is done
    self._set(srid, state="passed")
    self.assertEqual(self._fire(), 1)
    self.assertEqual(self._states(run)[2:], [("k4h", "aarch64-el9", "waiting"), ("k4h", "x86_64-el9", "fired")])
    e = [e for e in events.since(self.conn, 0) if e["kind"] == "chain.step_fired"]
    self.assertEqual([(x["payload"]["step"], x["payload"]["cells"], x["payload"]["for_communities"]) for x in e],
                     [("lcg", ["aarch64-el9", "x86_64-el9"], ["lcg"]), ("k4h", ["x86_64-el9"], ["key4hep"])])

  def test_a_test_run_tests_each_step_s_package_also_reused(self):
    run = self._chain(mode="test")
    self.assertEqual(self._fire(), 1)
    srid = self._run_of(run, "lcg", "x86_64-el9")
    r = self.conn.execute("SELECT * FROM schedule_runs WHERE id = ?", (srid,)).fetchone()
    self.assertEqual((r["trigger"], r["reason"]), ("test", "test: not certified, not published"))
    v = self._variables(srid)
    self.assertTrue(v["BITS_BUILD_ARGS"].endswith(" --retest"), v["BITS_BUILD_ARGS"])
    self.assertEqual(v["BITS_TESTS_GATE"], "true")
    self.assertNotIn("CERTIFY", v)
    self.assertNotIn("PUBLISH_CVMFS", v)
    self._set(srid, state="passed")
    self.assertEqual(self._fire(), 1)
    v = self._variables(self._run_of(run, "k4h", "x86_64-el9"))
    self.assertTrue(v["BITS_BUILD_ARGS"].endswith(" --retest"), v["BITS_BUILD_ARGS"])   # tested also when reused

  def test_a_development_run_runs_no_tests(self):
    run = self._chain()
    self._fire()
    v = self._variables(self._run_of(run, "lcg", "x86_64-el9"))
    self.assertNotIn("--run-tests", v["BITS_BUILD_ARGS"])
    self.assertNotIn("BITS_TESTS_GATE", v)

  def test_the_longest_column_is_queued_first(self):
    cid = self._made(chains.create(self.conn, "Longest", [
        {"name": "lcg", "job": self.src["lcg"]},
        {"name": "k4h", "job": self.src["k4h"], "cells": ["x86_64-el9"],
         "after": [{"step": "lcg", "when": "succeeded"}]}], "carol")["id"])
    run = chain_runs.start(self.conn, cid, "carol")
    self._fire()
    queued = self.conn.execute("SELECT r.platform FROM schedule_runs r JOIN build_queue q ON q.id = r.queue_entry"
                               " WHERE r.id IN (%s) ORDER BY q.id" % ",".join(
                                   str(self._run_of(run, "lcg", p)) for p in ("x86_64-el9", "aarch64-el9"))).fetchall()
    self.assertEqual([r["platform"] for r in queued], ["x86_64-el9", "aarch64-el9"])   # two steps there, one here

  def test_a_failed_cell_holds_its_lane_only(self):
    run = self._chain()
    self._fire()
    self._set(self._run_of(run, "lcg", "x86_64-el9"), state="failed")
    self._set(self._run_of(run, "lcg", "aarch64-el9"), state="passed")
    self._fire()
    self.assertEqual(self._states(run)[2:], [("k4h", "aarch64-el9", "fired"), ("k4h", "x86_64-el9", "waiting")])

  def _in_the_store_fires(self, when, mode="development"):
    run = self._chain(when, mode=mode)
    self._fire()
    self._set(self._run_of(run, "lcg", "x86_64-el9"), state="running", build_id="b1")
    self._fire()
    return self._states(run)[3][2] == "fired"

  def test_published_is_in_the_store(self):
    self.assertTrue(self._in_the_store_fires("published"))

  def test_a_test_run_takes_cvmfs_as_in_the_store(self):
    self.assertTrue(self._in_the_store_fires("cvmfs"))

  def _in_the_store_once_tested(self, mode):
    run = self._chain("published", mode=mode)
    self._fire()
    srid = self._run_of(run, "lcg", "x86_64-el9")
    self._set(srid, state="running", build_id="b1")        # in the store, its tests' gate still to come
    self._fire()
    self.assertEqual(self._states(run)[3], ("k4h", "x86_64-el9", "waiting"))
    self._set(srid, state="passed")
    self._fire()
    self.assertEqual(self._states(run)[3], ("k4h", "x86_64-el9", "fired"))

  def test_a_test_run_takes_published_as_in_the_store_once_tested(self):
    self._in_the_store_once_tested("test")

  def test_a_release_takes_published_as_in_the_store_once_tested(self):
    self._in_the_store_once_tested("release")

  def test_a_failed_release_build_waits_for_where_it_failed(self):
    run = self._chain("published", mode="release")
    self._fire()
    srid = self._run_of(run, "lcg", "x86_64-el9")
    self._set(srid, state="failed", build_id="b1", pipeline_id=7, updated_ms=NOW)   # phases not read yet
    self._fire()
    self.assertEqual(self._states(run)[3], ("k4h", "x86_64-el9", "waiting"))
    with db.transaction(self.conn):                                 # failed after its tests: published holds
      self.conn.execute("INSERT INTO pipeline_phases (pipeline_id, job_id, failed_in, recorded_ms) VALUES (7, 1, 'publish', 0)")
    self._fire()
    self.assertEqual(self._states(run)[3], ("k4h", "x86_64-el9", "fired"))

  def test_a_release(self):
    run = self._chain("cvmfs", mode="release", overwrite=True)
    self._fire()
    srid = self._run_of(run, "lcg", "x86_64-el9")
    v = self._variables(srid)
    self.assertEqual((v["CERTIFY"], v["PUBLISH_CVMFS"], v["PREPUB_REPLACE_ON_CONFLICT"], v["NIGHTLY_SUFFIX"]),
                     ("true", "true", "true", " [publish]"))
    self.assertEqual(self.conn.execute("SELECT trigger FROM schedule_runs WHERE id = ?", (srid,)).fetchone()[0],
                     "release")
    self.assertTrue(v["BITS_BUILD_ARGS"].endswith(" --retest"), v["BITS_BUILD_ARGS"])   # tested as a test run
    self.assertEqual(v["BITS_TESTS_GATE"], "true")
    self._set(srid, state="running", build_id="b1")         # in the store, not yet on CVMFS
    self._fire()
    self.assertEqual(self._states(run)[3], ("k4h", "x86_64-el9", "waiting"))
    self._set(srid, state="passed")
    self._fire()
    self.assertEqual(self._states(run)[3], ("k4h", "x86_64-el9", "fired"))

  def _mode_check(self, run, overwrite=False):
    return chain_runs.mode_check(self.conn, run["id"], lambda s: "r", overwrite, get_tag=lambda u, n: "t",
                                 get_head=lambda u, n: "")

  def _trigger(self, srid):
    return self.conn.execute("SELECT trigger FROM schedule_runs WHERE id = ?", (srid,)).fetchone()[0]

  def test_a_running_run_raised_to_a_release(self):
    run = self._chain("cvmfs")
    self._fire()
    lcg = self._run_of(run, "lcg", "x86_64-el9")
    with self.assertRaises(chains.Invalid) as e:
      chain_runs.change_mode(self.conn, run["id"], "dave", "release")
    self.assertIn("was not checked for release", str(e.exception))
    problems, checked = self._mode_check(run)
    self.assertEqual(problems, [])
    got = chain_runs.change_mode(self.conn, run["id"], "dave", "release", checked=checked)
    self.assertEqual((got["mode"], got["overwrite"]), ("release", False))
    self._set(lcg, state="passed")
    self._fire()
    k4h = self._run_of(run, "k4h", "x86_64-el9")
    v = self._variables(k4h)
    self.assertEqual((v["CERTIFY"], v["PUBLISH_CVMFS"], self._trigger(k4h)), ("true", "true", "release"))
    self.assertTrue(v["BITS_BUILD_ARGS"].endswith(" --retest"), v["BITS_BUILD_ARGS"])
    self.assertEqual(self._trigger(lcg), "development")              # fired before: keeps its mode
    e = [e for e in events.since(self.conn, 0) if e["kind"] == "chain.run_mode_changed"]
    self.assertEqual([(x["payload"]["from"], x["payload"]["mode"]) for x in e], [("development", "release")])

  def test_a_raise_to_a_release_releases_the_job_as_checked(self):
    run = self._chain()
    self._fire()
    s = sch.get(self.conn, self.k4h)                                 # changed after the run started
    p = {"name": s["name"], "package": s["package"], "platforms": s["platforms"], "time": "02:00",
         "publish": True, "certify": True, "cvmfs": True, "version": "2.0", "set": {"release": "refs/tags/r1"}}
    s = job_fixture.update(self.conn, self.k4h, p, "Key4hep", "carol", s["revision"])
    approvals.grant_standing(self.conn, sch.subject(s["id"]), s["content_sha256"], s["certify_groups"],
                             "alice", 9, 30, {"id": "x"}, b"\0" * 16)
    chain_runs.change_mode(self.conn, run["id"], "dave", "release", checked=self._mode_check(run)[1])
    self._set(self._run_of(run, "lcg", "x86_64-el9"), state="passed")
    self._fire()
    self.assertEqual(self._rows(run)["k4h", "x86_64-el9"], ("fired", ""))

  def test_a_fired_step_is_judged_in_the_mode_it_fired_in(self):
    run = self._chain("published", mode="test")
    self._step()
    srid = self._run_of(run, "lcg", "x86_64-el9")
    chain_runs.change_mode(self.conn, run["id"], "dave", "development")
    self._pipeline(srid, 7)
    self._set(srid, state="failed")                         # a test run's failure: what follows stops at once
    self._step()
    self.assertEqual(self._rows(run)["k4h", "x86_64-el9"], ("stopped", "lcg failed here"))

  def test_a_raise_to_a_release_checks_the_waiting_cells(self):
    run = self._chain()
    self._fire()
    with db.transaction(self.conn):
      self.conn.execute("UPDATE approvals SET runs_left = 0")
    problems, _checked = self._mode_check(run)
    self.assertEqual(len(problems), 1)                               # k4h waits; lcg fired already
    self.assertIn("key4hep", problems[0])

  def test_a_release_lowered_to_a_test(self):
    run = self._chain(mode="release", overwrite=True)
    self._fire()
    got = chain_runs.change_mode(self.conn, run["id"], "dave", "test")
    self.assertEqual((got["mode"], got["overwrite"]), ("test", False))
    self._set(self._run_of(run, "lcg", "x86_64-el9"), state="passed")
    self._fire()
    k4h = self._run_of(run, "k4h", "x86_64-el9")
    v = self._variables(k4h)
    self.assertEqual(self._trigger(k4h), "test")
    self.assertNotIn("CERTIFY", v)
    self.assertNotIn("PUBLISH_CVMFS", v)
    self.assertEqual(v["BITS_TESTS_GATE"], "true")

  def test_a_mode_change_refused(self):
    run = self._chain()
    for mode, ow, why in (("development", False, "in the development stage already"), ("x", False, "stage: one of"),
                          ("test", True, "true only for a release")):
      with self.assertRaises(chains.Invalid) as e:
        chain_runs.change_mode(self.conn, run["id"], "dave", mode, overwrite=ow)
      self.assertIn(why, str(e.exception))
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_runs SET state = 'finished' WHERE id = ?", (run["id"],))
    with self.assertRaises(chains.Invalid) as e:
      chain_runs.change_mode(self.conn, run["id"], "dave", "test")
    self.assertIn("the run has finished", str(e.exception))
    self.assertIsNone(chain_runs.change_mode(self.conn, 999, "dave", "test"))

  def test_a_step_not_run_in_the_stage_is_skipped_and_what_follows_goes_on(self):
    run = self._chain("published", lcg_stages=["test", "release"])  # development: lcg skipped
    self._step()
    self._step()                                                     # then what follows it
    rows = self._rows(run)
    self.assertEqual(rows["lcg", "x86_64-el9"], ("skipped", "runs in test, release, not development"))
    self.assertEqual(rows["k4h", "x86_64-el9"][0], "fired")          # though lcg built nothing
    self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM schedule_runs WHERE job_id = ?",
                                       (self.lcg,)).fetchone()[0], 0)
    for c in ("x86_64-el9", "aarch64-el9"):
      if ("k4h", c) in rows:
        self._set(self._run_of(run, "k4h", c), state="passed")
    chain_runs.settle(self.conn, now=NOW)
    got = chain_runs.get(self.conn, run["id"])
    self.assertEqual(got["state"], "finished")
    self.assertIn("2 skipped", got["reason"])
    self.assertEqual(chain_runs._again(self.conn, got, None, None), [])  # nothing to retry

  def test_a_step_run_in_the_stage_is_built(self):
    run = self._chain(mode="test", lcg_stages=["test", "release"])
    self._fire()
    self.assertEqual(self._rows(run)["lcg", "x86_64-el9"][0], "fired")

  def test_a_step_skipped_runs_when_the_run_moves_to_its_stage(self):
    run = self._chain("published", lcg_stages=["test", "release"])
    self._step()
    self.assertEqual(self._rows(run)["lcg", "x86_64-el9"][0], "skipped")
    problems, checked = self._mode_check(run)
    self.assertIn(self.lcg, checked)                                 # a release would build it: checked
    chain_runs.change_mode(self.conn, run["id"], "dave", "test")
    self.assertEqual(self._rows(run)["lcg", "x86_64-el9"], ("waiting", ""))
    self._fire()
    lcg = self._run_of(run, "lcg", "x86_64-el9")
    self.assertEqual((self._rows(run)["lcg", "x86_64-el9"][0], self._trigger(lcg)), ("fired", "test"))

  def test_a_release_retry_of_a_step_a_release_does_not_run(self):
    run = self._chain(lcg_stages=["development", "test"])
    self._fire()                                                     # lcg fired in development
    self._set(self._run_of(run, "lcg", "x86_64-el9"), state="failed")
    chain_runs.change_mode(self.conn, run["id"], "dave", "release", checked=self._mode_check(run)[1])
    chain_runs.settle(self.conn, now=NOW)                            # lcg failed, k4h stopped
    problems, checked = chain_runs.retry_check(self.conn, run["id"], lambda s: "r", get_tag=lambda u, n: "t",
                                               get_head=lambda u, n: "")
    self.assertEqual(problems, [])
    got = chain_runs.retry(self.conn, run["id"], "dave", checked=checked)   # not "lcg was not checked"
    self.assertEqual(got["state"], "running")

  def test_a_release_checks_only_the_steps_it_runs(self):
    cid = self._made(chains.create(self.conn, "Upgrade", [
        {"name": "lcg", "job": self.src["lcg"], "stages": ["development", "test"]},
        {"name": "k4h", "job": self.src["k4h"], "after": [{"step": "lcg", "when": "succeeded"}]}], "carol")["id"])
    with db.transaction(self.conn):
      self.conn.execute("UPDATE approvals SET runs_left = 0 WHERE subject LIKE ?", ("%%:%d@%%" % self.lcg,))
    problems, checked = chain_runs.release_check(self.conn, cid, lambda s: "r", False, lambda u, n: "t",
                                                 lambda u, n: "")
    self.assertEqual((problems, list(checked)), ([], [self.k4h]))  # lcg: not released, not checked
    run = chain_runs.start(self.conn, cid, "carol", mode="release", checked=checked)
    self._step()
    self.assertEqual(self._rows(run)["lcg", "x86_64-el9"][0], "skipped")

  def _goal_chain(self):
    cid = chain_runs.get(self.conn, self._chain()["id"])["chain_id"]
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_runs SET state = 'finished'")
    g = {"G": {"lcg": {"all": {"release": "LCG_110c", "x": "1"}, "test": {"release": "refs/tags/LCG_110d"}}}}
    chains.save(self.conn, cid, chains.version(self.conn, cid)["steps"], "carol", based_on=1, goals=g)
    return cid

  def test_a_goal_s_variables_are_built(self):
    cid = self._goal_chain()
    run = chain_runs.start(self.conn, cid, "dave", goal="G")                   # development
    self._fire()
    v = self._variables(self._run_of(run, "lcg", "x86_64-el9"))
    self.assertIn(" --set release=LCG_110c --set x=1", v["BITS_BUILD_ARGS"])
    self.assertNotIn("BITS_REF_TAGS", v)
    s = sch.get(self.conn, self.lcg)
    row = [r for r in chain_runs.get(self.conn, run["id"])["steps"] if r["step"] == "lcg"][0]
    self.assertEqual(row["job_sha256"], sch.with_set(s, {"release": "LCG_110c", "x": "1"})["content_sha256"])
    self.assertNotEqual(row["job_sha256"], s["content_sha256"])
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_runs SET state = 'finished'")
      self.conn.execute("UPDATE schedule_runs SET state = 'passed'")
    run = chain_runs.start(self.conn, cid, "dave", mode="test", goal="G")
    self._fire()
    v = self._variables(self._run_of(run, "lcg", "x86_64-el9"))
    self.assertIn(" --set release=LCG_110d --set x=1", v["BITS_BUILD_ARGS"])  # the tag, as bits takes it
    self.assertEqual(v["BITS_REF_TAGS"], "release")

  def test_a_job_s_own_tag(self):
    s = sch.get(self.conn, self.lcg)
    p = {"name": s["name"], "package": s["package"], "platforms": s["platforms"], "time": "02:00",
         "set": {"release": "refs/tags/v1"}}
    with self.assertRaisesRegex(sch.Invalid, "for release only"):
      job_fixture.create(self.conn, dict(p, name="other", set={"lcg_branch": "refs/tags/v1"}), "LCG", "carol")
    for bad, why in (({"release": "refs/tags/"}, "a tag name"), ({"release": "refs/tags/a..b"}, "a tag name")):
      with self.assertRaisesRegex(sch.Invalid, why):
        job_fixture.create(self.conn, dict(p, name="other", set=bad), "LCG", "carol")
    for extra in ("--set release=v2", "--set=a=1,release=v2", "--flavour release=v2"):
      with self.assertRaisesRegex(sch.Invalid, "give release= in set"):
        job_fixture.create(self.conn, dict(p, name="other", extra_build_args=extra), "LCG", "carol")

  def test_a_release_s_test_step_is_built_and_tested_not_published(self):
    s = sch.get(self.conn, self.src["k4h"])
    job_fixture.update(self.conn, self.src["k4h"], {"name": s["name"], "package": s["package"],
                                                    "platforms": s["platforms"], "time": "02:00",
                                                    "publish_path": "staged",   # publishes nothing: no matter
                                                    "set": {"release": "refs/tags/r1"}}, "Key4hep", "carol",
                       s["revision"])                                  # builds only: neither certifies nor publishes
    run = self._chain(mode="release", overwrite=True)
    self._fire()
    self._set(self._run_of(run, "lcg", "x86_64-el9"), state="passed")
    self._fire()
    k4h = self._run_of(run, "k4h", "x86_64-el9")
    v = self._variables(k4h)
    self.assertEqual(self._rows(run)["k4h", "x86_64-el9"][0], "fired")
    self.assertTrue(v["BITS_BUILD_ARGS"].endswith(" --retest"), v["BITS_BUILD_ARGS"])
    self.assertEqual(v["BITS_TESTS_GATE"], "true")
    for k in ("CERTIFY", "PUBLISH_CVMFS", "PREPUB_REPLACE_ON_CONFLICT"):
      self.assertNotIn(k, v)
    self.assertEqual(self._trigger(k4h), "release")

  def test_a_release_without_its_approval_builds_nothing(self):
    run = self._chain(mode="release")
    with db.transaction(self.conn):
      self.conn.execute("UPDATE approvals SET runs_left = 1")
    self._fire()
    got = {(r["step"], r["state"], r["reason"]) for r in chain_runs.get(self.conn, run["id"])["steps"]}
    self.assertEqual({g for g in got if g[0] == "lcg"},
                     {("lcg", "not_run", "not published: the standing approval has 1 runs left")})
    self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM build_queue").fetchone()[0], 0)
    self.assertEqual([e for e in events.since(self.conn, 0) if e["kind"] == "chain.step_fired"], [])

  def test_a_cell_that_cannot_be_built(self):
    self.reader.files["communities/LCG/ui-config.yaml"] = COMMUNITY.replace("aarch64-el9", "aarch64-el9|bad image")
    run = self._chain()
    self._fire()
    got = [(r["platform"], r["state"]) for r in chain_runs.get(self.conn, run["id"])["steps"][:2]]
    self.assertEqual(got, [("aarch64-el9", "not_run"), ("x86_64-el9", "fired")])
    e = [e for e in events.since(self.conn, 0) if e["kind"] == "chain.step_fired"]
    self.assertEqual(e[0]["payload"]["cells"], ["x86_64-el9"])

  def test_a_schedule_gone(self):
    run = self._chain()
    with db.transaction(self.conn):
      self.conn.execute("UPDATE jobs SET deleted_ms = 1 WHERE id = ?", (self.lcg,))
    self._fire()
    self.assertEqual({(r["step"], r["state"], r["reason"]) for r in chain_runs.get(self.conn, run["id"])["steps"]
                      if r["step"] == "lcg"}, {("lcg", "not_run", "its job is gone")})

  def test_a_release_step_holds_the_content_it_started_with(self):
    run = self._chain(mode="release")
    s = sch.get(self.conn, self.k4h)
    p = {"name": s["name"], "package": s["package"], "platforms": s["platforms"], "time": "03:00",
         "publish": True, "certify": True, "cvmfs": True, "version": "2.0", "set": {"release": "refs/tags/r1"}}
    job_fixture.update(self.conn, self.k4h, p, "Key4hep", "carol", s["revision"])
    self._fire()
    for c in ("aarch64-el9", "x86_64-el9"):
      self._set(self._run_of(run, "lcg", c), state="passed")
    self._fire()
    got = [(r["step"], r["state"], r["reason"]) for r in chain_runs.get(self.conn, run["id"])["steps"]][2:]
    self.assertEqual(got, [("k4h", "not_run", "its job changed since the run started")] * 2)

  def test_the_configuration(self):
    del self.reader.files["communities/Key4hep/ui-config.yaml"]
    run = self._chain()
    self._fire()
    for c in ("aarch64-el9", "x86_64-el9"):
      self._set(self._run_of(run, "lcg", c), state="passed")
    self._fire()
    self.assertEqual({(r["state"], r["reason"]) for r in chain_runs.get(self.conn, run["id"])["steps"][2:]},
                     {("not_run", "communities/Key4hep/ui-config.yaml is not in the console project")})

    class Down:
      def file_raw(self, path, ref, max_bytes=None):
        raise OSError("GitLab is down")
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_run_steps SET state = 'waiting', reason = '' WHERE step = 'k4h'")
    with self.assertRaises(RuntimeError):                  # the worker records the step's error
      chain_runs.fire(self.conn, Down(), "main", UTC, now=NOW)
    self.assertEqual({r["state"] for r in chain_runs.get(self.conn, run["id"])["steps"][2:]}, {"waiting"})

  def test_a_cell_still_building_for_the_run_before_waits(self):
    first = self._chain()
    self._fire()
    with db.transaction(self.conn):                         # canceled, its builds still going
      self.conn.execute("UPDATE chain_runs SET state = 'canceled' WHERE id = ?", (first["id"],))
    second = chain_runs.start(self.conn, first["chain_id"], "carol")
    fired = len([e for e in events.since(self.conn, 0) if e["kind"] == "schedule.fired"])
    self.assertEqual((self._fire(), self._fire()), (0, 0))
    self.assertEqual(len([e for e in events.since(self.conn, 0) if e["kind"] == "schedule.fired"]), fired)
    self.assertEqual({r["state"] for r in chain_runs.get(self.conn, second["id"])["steps"]}, {"waiting"})
    self._set(self._run_of(first, "lcg", "x86_64-el9"), state="passed")
    self.assertEqual(self._fire(), 1)
    self.assertEqual(self._states(second)[:2], [("lcg", "aarch64-el9", "waiting"), ("lcg", "x86_64-el9", "fired")])

  def test_another_pipeline_builds_its_own_copy_meanwhile(self):
    self._chain()
    self._fire()
    other = chains.create(self.conn, "Other", [{"name": "lcg", "job": self.src["lcg"]}], "carol")["id"]
    second = chain_runs.start(self.conn, other, "carol")
    self.assertEqual(self._fire(), 1)
    self.assertEqual({r["state"] for r in chain_runs.get(self.conn, second["id"])["steps"]}, {"fired"})

  def _while_reading(self, change):
    """A reader that runs *change* (SQL) once, as another writer would meanwhile."""
    reader, conn = self.reader, self.conn

    class Meanwhile:
      done = False

      def file_raw(self, path, ref, max_bytes=None):
        if not Meanwhile.done:
          Meanwhile.done = True
          with db.transaction(conn):
            conn.execute(change)
        return reader.file_raw(path, ref, max_bytes)
    return Meanwhile()

  def test_a_schedule_changed_while_the_configuration_is_read_waits(self):
    run = self._chain()
    r = self._while_reading("UPDATE jobs SET revision = revision + 1")
    self.assertEqual(chain_runs.fire(self.conn, r, "main", UTC, now=NOW), 0)
    self.assertEqual({x["state"] for x in chain_runs.get(self.conn, run["id"])["steps"]}, {"waiting"})
    self.assertEqual(self._fire(), 1)                       # the next pass

  def test_a_run_stopped_while_the_configuration_is_read_fires_nothing(self):
    self._chain()
    r = self._while_reading("UPDATE chain_runs SET state = 'canceled'")
    self.assertEqual(chain_runs.fire(self.conn, r, "main", UTC, now=NOW), 0)
    self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM schedule_runs").fetchone()[0], 0)

  def test_a_stage_changed_while_the_configuration_is_read_waits(self):
    run = self._chain(lcg_stages=["development", "test"])          # never released, not checked for it
    r = self._while_reading("UPDATE chain_runs SET mode = 'release'")
    self.assertEqual(chain_runs.fire(self.conn, r, "main", UTC, now=NOW), 0)
    self.assertEqual({x["state"] for x in chain_runs.get(self.conn, run["id"])["steps"]}, {"waiting"})
    self._fire()                                            # the next pass: as a release, lcg is not run
    self.assertEqual(self._rows(run)["lcg", "x86_64-el9"],
                     ("skipped", "runs in development, test, not release"))
    self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM schedule_runs").fetchone()[0], 0)

  def test_a_step_is_not_skipped_in_a_stage_it_no_longer_has(self):
    run = self._chain(lcg_stages=["release"])
    rows = [r for r in chain_runs.get(self.conn, run["id"])["steps"] if r["step"] == "lcg"]
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_runs SET mode = 'release'")   # after fire() decided to skip
    chain_runs._not_run(self.conn, run["id"], rows, "runs in release, not development", NOW,
                        ("development", 0), chain_runs.SKIPPED)
    self.assertEqual(self._rows(run)["lcg", "x86_64-el9"], ("waiting", ""))

  def test_an_overwrite_release_cannot_go_staged_later(self):
    run = self._chain(mode="release", overwrite=True)
    with db.transaction(self.conn):
      self.conn.execute("UPDATE jobs SET publish_path = 'staged'")   # not in the content hash
    self._fire()
    self.assertEqual({(r["state"], r["reason"]) for r in chain_runs.get(self.conn, run["id"])["steps"][:2]},
                     {("not_run", "its job publishes on the staged path, which cannot replace")})

  def test_a_chain_build_kept_waiting_says_why(self):
    run = self._chain()
    self._fire()
    srid = self._run_of(run, "lcg", "x86_64-el9")
    nightlies.results(self.conn, now=NOW + 23 * 3600 * 1000)        # a nightly's would be gone by now
    r = self.conn.execute("SELECT state, reason FROM schedule_runs WHERE id = ?", (srid,)).fetchone()
    entry = self.conn.execute("SELECT queue_entry FROM schedule_runs WHERE id = ?", (srid,)).fetchone()[0]
    self.assertEqual((r["state"], build_queue.get(self.conn, entry)["state"]), ("queued", "queued"))
    nightlies.results(self.conn, now=NOW + 25 * 3600 * 1000)
    r = self.conn.execute("SELECT state, reason FROM schedule_runs WHERE id = ?", (srid,)).fetchone()
    self.assertEqual(tuple(r), ("not_run", "waited 24 hours behind other builds"))
    self.assertEqual(build_queue.get(self.conn, entry)["state"], "canceled")

  def _three(self):
    ship = self._schedule("SHiP", "ship")
    self.reader.files["communities/SHiP/ui-config.yaml"] = COMMUNITY.replace("LCG", "SHiP")
    cid = self._made(chains.create(self.conn, "Three", [                # named and listed last first
        {"name": "a-ship", "job": ship, "after": [{"step": "b-k4h", "when": "published"}]},
        {"name": "b-k4h", "job": self.src["k4h"], "after": [{"step": "c-lcg", "when": "succeeded"}]},
        {"name": "c-lcg", "job": self.src["lcg"]}], "carol")["id"])
    return chain_runs.start(self.conn, cid, "carol")

  def _step(self):
    return chain_runs.step(self.conn, self.reader, "main", UTC, now=NOW)

  def _rows(self, run):
    return {(r["step"], r["platform"]): (r["state"], r["reason"]) for r in chain_runs.get(self.conn, run["id"])["steps"]}

  def _lanes(self):
    """A pipeline of LCG's gcc14::opt and gcc14::dbg, then LHCb's lhcb::gcc14::opt."""
    self.src["lhcb"] = self._schedule("LHCb", "lhcb", variants=["lhcb::gcc14::opt"])
    self.src["lcg"] = self._schedule("LCG", "LCG14", variants=["gcc14::opt", "gcc14::dbg"])
    self.reader.files["communities/LHCb/ui-config.yaml"] = COMMUNITY.replace("LCG", "LHCb")
    cid = self._made(chains.create(self.conn, "Lanes", [
        {"name": "lcg", "job": self.src["lcg"]},
        {"name": "lhcb", "job": self.src["lhcb"], "after": [{"step": "lcg", "when": "succeeded"}]}], "carol")["id"])
    return chain_runs.start(self.conn, cid, "carol")

  def _lane_rows(self, run):
    return {(r["step"], r["cell"]): r for r in chain_runs.get(self.conn, run["id"])["steps"]}

  def test_a_community_s_variant_waits_for_its_lane(self):
    run = self._lanes()
    self._step()
    rows = self._lane_rows(run)
    self.assertEqual(rows["lhcb", "x86_64-el9 lhcb::gcc14::opt"]["state"], "waiting")
    self._set(rows["lcg", "x86_64-el9 gcc14::dbg"]["schedule_run_id"], state="passed")    # another lane
    self._step()
    self.assertEqual(self._lane_rows(run)["lhcb", "x86_64-el9 lhcb::gcc14::opt"]["state"], "waiting")
    self._set(rows["lcg", "x86_64-el9 gcc14::opt"]["schedule_run_id"], state="passed")
    self._set(rows["lcg", "aarch64-el9 gcc14::opt"]["schedule_run_id"], state="failed", failed_at="ROOT (build)")
    self._step()
    rows = self._lane_rows(run)
    self.assertEqual((rows["lhcb", "x86_64-el9 lhcb::gcc14::opt"]["state"],
                      rows["lhcb", "aarch64-el9 lhcb::gcc14::opt"]["state"],
                      rows["lhcb", "aarch64-el9 lhcb::gcc14::opt"]["reason"]),
                     ("fired", "stopped", "lcg failed here"))

  def test_retry_of_a_cell_retries_its_lane(self):
    run = self._lanes()
    self._step()
    self._set(self._lane_rows(run)["lcg", "aarch64-el9 gcc14::opt"]["schedule_run_id"], state="failed")
    self._step()
    chain_runs.retry(self.conn, run["id"], "dave", cells=["aarch64-el9 gcc14::opt"])
    rows = chain_runs.get(self.conn, run["id"])["steps"]
    self.assertEqual(sorted((r["step"], r["cell"]) for r in rows if r["attempt"] == 2),
                     [("lcg", "aarch64-el9 gcc14::opt"), ("lhcb", "aarch64-el9 lhcb::gcc14::opt")])

  def test_a_community_s_variant_is_compared_with_its_lane_s_build(self):
    self.store = {}
    run = self._lanes()
    self._step()
    self._build(self._lane_rows(run)["lcg", "x86_64-el9 gcc14::dbg"]["schedule_run_id"], "lcg-dbg", {"ROOT": "d"})
    self._build(self._lane_rows(run)["lcg", "x86_64-el9 gcc14::opt"]["schedule_run_id"], "lcg-opt", {"ROOT": "r1"})
    self._step()
    self._build(self._lane_rows(run)["lhcb", "x86_64-el9 lhcb::gcc14::opt"]["schedule_run_id"], "lhcb-x",
                {"ROOT": "r1", "Gaudi": "g"})
    self._record()
    self.assertEqual(self._lane_rows(run)["lhcb", "x86_64-el9 lhcb::gcc14::opt"]["drift"],
                     {"against": {"lcg": "lcg-opt"}, "count": 0, "packages": []})

  def _ran_on(self, srid, host, ms):
    with db.transaction(self.conn):
      self.conn.execute("UPDATE build_queue SET host = ?, state = 'dispatched' WHERE id ="
                        " (SELECT queue_entry FROM schedule_runs WHERE id = ?)", (host, srid))
      self.conn.execute("UPDATE schedule_runs SET state = 'passed', updated_ms = ? WHERE id = ?", (ms, srid))

  def test_the_host_of_a_build_that_passed_is_kept_for_the_step_after_it(self):
    run = self._chain()
    self._step()
    lcg = self._run_of(run, "lcg", "x86_64-el9")
    def ended(outcome, ago, state="running", is_build=1):    # as reconcile records it: no finished_at
      with db.transaction(self.conn):
        self.conn.execute("INSERT OR REPLACE INTO pipelines (id, is_build, outcome, finished_at, checked_ms,"
                          " first_seen_ms) VALUES (900, ?, ?, '', ?, 0)", (is_build, outcome, NOW - ago))
        self.conn.execute("UPDATE build_queue SET host = 'h1', state = 'dispatched', pipeline_id = 900 WHERE id ="
                          " (SELECT queue_entry FROM schedule_runs WHERE id = ?)", (lcg,))
      self._set(lcg, state=state)
    ended("success", 15000)                       # passed; its schedule run not yet: k4h fires a pass later
    self.assertEqual(chain_runs.handover_hosts(self.conn, NOW), {"h1"})
    ended("success", 15000, state="passed")       # k4h not fired yet (the next pass): still kept
    self.assertEqual(chain_runs.handover_hosts(self.conn, NOW), {"h1"})
    ended("success", chain_runs.HANDOVER_MS + 1000)
    self.assertEqual(chain_runs.handover_hosts(self.conn, NOW), set())   # not held for good
    ended("failed", 15000)
    self.assertEqual(chain_runs.handover_hosts(self.conn, NOW), set())   # k4h will not fire
    ended("running", 0)
    self.assertEqual(chain_runs.handover_hosts(self.conn, NOW), set())   # still building: busy anyway
    ended("success", 15000, is_build=0)
    self.assertEqual(chain_runs.handover_hosts(self.conn, NOW), set())   # not a build's pipeline
    ended("success", 15000, state="passed")
    self._step()                                  # k4h fired: it prefers h1 itself
    self.assertEqual({r["step"]: r["state"] for r in chain_runs.get(self.conn, run["id"])["steps"]
                      if r["platform"] == "x86_64-el9"}["k4h"], "fired")
    self.assertEqual(chain_runs.handover_hosts(self.conn, NOW), set())

  def test_a_stopped_run_fires_nothing_more_and_its_queued_builds_leave_the_queue(self):
    run = self._chain()
    self._step()                                  # lcg's cells fired (queued), k4h's waiting
    x86, arm = self._run_of(run, "lcg", "x86_64-el9"), self._run_of(run, "lcg", "aarch64-el9")
    entry = lambda srid: self.conn.execute(       # noqa: E731
        "SELECT q.* FROM build_queue q JOIN schedule_runs r ON r.queue_entry = q.id WHERE r.id = ?", (srid,)).fetchone()
    with db.transaction(self.conn):               # aarch64's build runs, fired as a release
      self.conn.execute("INSERT INTO pipelines (id, is_build, outcome, first_seen_ms) VALUES (901, 1, 'running', 0)")
      self.conn.execute("UPDATE build_queue SET state = 'dispatched', host = 'h1', pipeline_id = 901 WHERE id = ?",
                        (entry(arm)["id"],))
    self._set(arm, state="running", trigger="release")
    out = chain_runs.stop(self.conn, run["id"], "dave")
    self.assertEqual((out["running"], out["publishing"], out["starting"]), ([], [901], 0))   # never cancelled
    rows = {(r["step"], r["platform"]): r for r in out["run"]["steps"]}
    self.assertEqual({(k, r["state"], r["reason"]) for k, r in rows.items() if k[0] == "k4h"},
                     {(k, "stopped", "stopped by dave") for k in rows if k[0] == "k4h"})
    why = "stopped by dave (workflow run %d)" % run["id"]
    self.assertEqual((entry(x86)["state"], entry(x86)["reason"]), ("canceled", why))
    self.assertEqual((rows[("lcg", "x86_64-el9")]["state"], rows[("lcg", "x86_64-el9")]["reason"]),
                     ("stopped", "stopped by dave"))       # at once: a retry before the next pass takes it
    self.assertTrue(self.conn.execute("SELECT 1 FROM events WHERE kind = 'chain.run_stopped'").fetchone())
    self._set(arm, trigger="development")
    again = chain_runs.stop(self.conn, run["id"], "erin")
    self.assertEqual((again["running"], again["run"]["stopped_by"]), ([901], "dave"))   # one it may cancel; dave's stop
    with self.assertRaisesRegex(chains.Invalid, "was stopped"):
      chain_runs.change_mode(self.conn, run["id"], "dave", "test")                       # its skipped steps stay so
    nightlies.results(self.conn, now=NOW)
    self._step()
    self.assertEqual(tuple(self.conn.execute("SELECT state, reason FROM schedule_runs WHERE id = ?", (x86,)).fetchone()),
                     ("not_run", why))
    self.assertEqual({(r["step"], r["platform"]): (r["state"], r["reason"]) for r in chain_runs.get(
        self.conn, run["id"])["steps"]}[("lcg", "x86_64-el9")], ("stopped", "stopped by dave"))   # not a failure
    self.assertEqual(chain_runs.get(self.conn, run["id"])["state"], "running")   # aarch64 still builds
    with db.transaction(self.conn):               # GitLab dropped it: the queue would start it again
      self.conn.execute("UPDATE build_queue SET state = 'dispatching', pipeline_id = NULL WHERE id = ?",
                        (entry(arm)["id"],))
    build_queue._requeue(self.conn, entry(arm), "GitLab dropped it", count=False)
    self.assertEqual((entry(arm)["state"], entry(arm)["reason"]), ("canceled", why))
    nightlies.results(self.conn, now=NOW)
    self._step()
    done = chain_runs.get(self.conn, run["id"])
    self.assertEqual((done["state"], {r["state"] for r in done["steps"]}), ("finished", {"stopped"}))
    chain_runs.report(self.conn, now=NOW)
    self.assertFalse(self.conn.execute("SELECT 1 FROM chain_run_steps WHERE run_id = ? AND reported_ms > 0",
                                       (run["id"],)).fetchone())                    # nothing filed as a failure
    with self.assertRaisesRegex(chains.Invalid, "has finished"):
      chain_runs.stop(self.conn, run["id"], "dave")
    self.assertIsNone(chain_runs.stop(self.conn, 999, "dave"))
    again = chain_runs.retry(self.conn, run["id"], "dave")                   # runs again: not stopped
    self.assertEqual((again["state"], again["stopped_by"]), ("running", ""))

  def test_a_step_prefers_the_host_of_the_step_before_it_that_finished_last(self):
    ship = self._schedule("SHiP", "ship")
    self.reader.files["communities/SHiP/ui-config.yaml"] = COMMUNITY.replace("LCG", "SHiP")
    cid = self._made(chains.create(self.conn, "Two before", [
        {"name": "lcg", "job": self.src["lcg"]},
        {"name": "k4h", "job": self.src["k4h"], "after": [{"step": "lcg", "when": "succeeded"}]},
        {"name": "ship", "job": ship, "after": [{"step": "lcg", "when": "succeeded"},
                                                {"step": "k4h", "when": "succeeded"}]}], "carol")["id"])
    run = chain_runs.start(self.conn, cid, "carol")
    self._step()
    self._ran_on(self._run_of(run, "lcg", "x86_64-el9"), "h1", NOW - 2000)
    self._step()
    k4h = self._run_of(run, "k4h", "x86_64-el9")
    self.assertEqual(self.conn.execute("SELECT prefer_host FROM build_queue WHERE id = (SELECT queue_entry FROM"
                                       " schedule_runs WHERE id = ?)", (k4h,)).fetchone()[0], "h1")
    self._ran_on(k4h, "h2", NOW - 3000)                       # finished before lcg
    self._step()
    rows = {(r["step"], r["platform"]): r for r in chain_runs.get(self.conn, run["id"])["steps"]}
    self.assertEqual((rows["ship", "x86_64-el9"]["prefer_host"], rows["k4h", "x86_64-el9"]["host"]), ("h1", "h2"))
    self.assertEqual(rows["lcg", "aarch64-el9"]["prefer_host"], "")          # nothing before it

  def test_states_follow_the_schedule_runs(self):
    run = self._chain()
    self._step()
    srid = self._run_of(run, "lcg", "x86_64-el9")
    self._set(srid, state="running")
    self._step()
    self.assertEqual(self._rows(run)["lcg", "x86_64-el9"], ("running", ""))
    self._set(srid, state="passed")
    self._step()
    self.assertEqual(self._rows(run)["lcg", "x86_64-el9"], ("passed", ""))
    self.assertEqual(self._rows(run)["k4h", "x86_64-el9"][0], "fired")

  def test_a_failure_stops_its_lane_down_to_the_last_step(self):
    run = self._three()
    self._step()
    self._set(self._run_of(run, "c-lcg", "x86_64-el9"), state="failed", failed_at="ROOT (build)")
    self._step()
    rows = self._rows(run)
    self.assertEqual((rows["c-lcg", "x86_64-el9"], rows["b-k4h", "x86_64-el9"], rows["a-ship", "x86_64-el9"]),
                     (("failed", "ROOT (build)"), ("stopped", "c-lcg failed here"),
                      ("stopped", "b-k4h stopped here")))
    self.assertEqual((rows["c-lcg", "aarch64-el9"][0], rows["b-k4h", "aarch64-el9"][0]), ("fired", "waiting"))

  def test_in_the_store_is_published_even_if_the_pipeline_then_failed(self):
    run = self._three()
    self._step()
    for c in ("x86_64-el9", "aarch64-el9"):
      self._set(self._run_of(run, "c-lcg", c), state="passed")
    self._step()
    self._set(self._run_of(run, "b-k4h", "x86_64-el9"), state="failed", build_id="b1")   # CVMFS failed
    self._step()
    self.assertEqual(self._rows(run)["a-ship", "x86_64-el9"][0], "fired")

  def _pipeline(self, srid, pid):
    with db.transaction(self.conn):
      self.conn.execute("INSERT INTO pipelines (id, is_build, outcome, first_seen_ms) VALUES (?, 1, 'failed', 0)",
                        (pid,))
      self.conn.execute("UPDATE schedule_runs SET pipeline_id = ? WHERE id = ?", (pid, srid))

  def test_a_failure_waits_for_its_build_to_reach_the_store(self):
    run = self._chain("published")
    self._step()
    srid = self._run_of(run, "lcg", "x86_64-el9")
    self._pipeline(srid, 7)
    self._set(srid, state="failed")                         # its build not found yet
    self._step()
    self.assertEqual(self._rows(run)["k4h", "x86_64-el9"][0], "waiting")
    with db.transaction(self.conn):
      self.conn.execute("INSERT INTO builds (pipeline_id, build_id, community, arches, bom_keys, top_level,"
                        " packages, published_at, recorded_ms) VALUES (7, 'b1', 'lcg', '[]', '[]', '[]', 1, '', 0)")
    self._step()
    self.assertEqual(self._rows(run)["k4h", "x86_64-el9"][0], "fired")

  def test_in_a_test_run_a_failure_stops_what_follows_at_once(self):
    run = self._chain("published", mode="test")
    self._step()
    srid = self._run_of(run, "lcg", "x86_64-el9")
    self._pipeline(srid, 7)
    self._set(srid, state="failed")                         # its tests failed (the job's gate)
    self._step()
    self.assertEqual(self._rows(run)["k4h", "x86_64-el9"], ("stopped", "lcg failed here"))

  def test_a_release_whose_tests_failed_stops_what_follows_at_once(self):
    run = self._chain("published", mode="release")
    self._step()
    srid = self._run_of(run, "lcg", "x86_64-el9")
    self._pipeline(srid, 7)
    self._set(srid, state="failed")                         # not yet known why: it may reach the store
    self._step()
    self.assertEqual(self._rows(run)["k4h", "x86_64-el9"][0], "waiting")
    with db.transaction(self.conn):                         # its job's tests' gate (tests_fail)
      self.conn.execute("INSERT INTO pipeline_phases (pipeline_id, job_id, failed_in, recorded_ms)"
                        " VALUES (7, 1, 'tests', 0)")
    self._set(srid, state="running")                        # retried in GitLab: its old marks are kept meanwhile
    self._step()
    self.assertEqual(self._rows(run)["k4h", "x86_64-el9"][0], "waiting")
    self._set(srid, state="failed")
    self._step()
    self.assertEqual(self._rows(run)["k4h", "x86_64-el9"], ("stopped", "lcg failed here"))

  def test_a_failure_with_no_build_in_the_store_for_six_hours_stops(self):
    run = self._chain("published")
    self._step()
    srid = self._run_of(run, "lcg", "x86_64-el9")
    self._pipeline(srid, 7)
    self._set(srid, state="failed", updated_ms=NOW - 6 * 3600 * 1000 - 1)
    self._step()
    self.assertEqual(self._rows(run)["k4h", "x86_64-el9"], ("stopped", "lcg failed here"))

  def test_a_canceled_pipeline_with_its_build_in_the_store_published(self):
    run = self._chain("published")
    self._step()
    self._set(self._run_of(run, "lcg", "x86_64-el9"), state="not_run", build_id="b1", reason="canceled")
    self._step()
    rows = self._rows(run)
    self.assertEqual((rows["lcg", "x86_64-el9"], rows["k4h", "x86_64-el9"][0]), (("not_run", "canceled"), "fired"))

  def test_failed_stays_failed(self):
    run = self._chain()                                     # succeeded
    self._step()
    srid = self._run_of(run, "lcg", "x86_64-el9")
    self._set(srid, state="failed", build_id="b1")
    self._step()
    self.assertEqual(self._rows(run)["k4h", "x86_64-el9"], ("stopped", "lcg failed here"))
    self._set(srid, state="passed")                         # retried in GitLab: a retry is the chain's
    self._step()
    self.assertEqual(self._rows(run)["lcg", "x86_64-el9"][0], "failed")
    other = self._run_of(run, "lcg", "aarch64-el9")           # recorded failed, its run passed since
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_run_steps SET state = 'failed' WHERE schedule_run_id = ?", (other,))
    self._set(other, state="passed")
    self._step()
    self.assertEqual(self._rows(run)["k4h", "aarch64-el9"], ("stopped", "lcg failed here"))

  def test_a_run_with_a_build_going_is_not_finished(self):
    run = self._chain()
    self._step()
    self.assertEqual(chain_runs.settle(self.conn, now=NOW), 0)
    self.assertEqual(chain_runs.get(self.conn, run["id"])["state"], "running")

  def test_a_run_finishes_when_every_row_is_done(self):
    run = self._chain()
    self._step()
    self._set(self._run_of(run, "lcg", "x86_64-el9"), state="passed")
    self._set(self._run_of(run, "lcg", "aarch64-el9"), state="not_run", reason="canceled")
    self._step()
    self._set(self._run_of(run, "k4h", "x86_64-el9"), state="passed")
    self.assertEqual(chain_runs.settle(self.conn, now=NOW), 1)
    r = chain_runs.get(self.conn, run["id"])
    self.assertEqual((r["state"], r["reason"], r["finished_ms"]), ("finished", "2 passed, 1 not run, 1 stopped", NOW))
    e = [e for e in events.since(self.conn, 0) if e["kind"] == "chain.run_finished"][0]["payload"]
    self.assertEqual((e["passed"], e["not_run"], e["stopped"], e["mode"], e["for_communities"]),
                     (2, 1, 1, "development", ["key4hep", "lcg"]))
    self.assertEqual(chain_runs.settle(self.conn, now=NOW), 0)    # finished: not settled again
    chain_runs.start(self.conn, run["chain_id"], "carol")       # the next run may start

  def _build(self, srid, build_id, hashes, set_build_id=True, boms=None):
    """Build *build_id* of schedule run *srid* in the store, its BOM listing *hashes*
    ({package: hash}, version 1); its schedule run passed."""
    boms = boms or [("el9", hashes)]
    keys = []
    for arch, packages in boms:
      key = "MANIFESTS/%s/%s.json" % (build_id, arch)
      self.store[key] = {"build_id": build_id, "effective_architecture": arch,
                         "packages": [{"package": p, "version": "1", "hash": h} for p, h in packages.items()]}
      keys.append(key)
    pid = 1000 + srid
    with db.transaction(self.conn):
      self.conn.execute("INSERT INTO pipelines (id, is_build, outcome, first_seen_ms) VALUES (?, 1, 'success', 0)",
                        (pid,))
      self.conn.execute("INSERT INTO builds (pipeline_id, build_id, community, arches, bom_keys, top_level,"
                        " packages, published_at, recorded_ms) VALUES (?, ?, 'x', '[]', ?, '[]', 1, '', 0)",
                        (pid, build_id, json.dumps(keys)))
      self.conn.execute("UPDATE schedule_runs SET build_id = ?, pipeline_id = ?, state = 'passed' WHERE id = ?",
                        (build_id if set_build_id else "", pid, srid))

  def _s3(self):
    store = self.store

    class S3:
      def get_object(self, Bucket, Key):
        if Key not in store:
          raise KeyError("NoSuchKey: %s" % Key)

        class Body:
          def read(self):
            return store[Key] if isinstance(store[Key], bytes) else json.dumps(store[Key]).encode()
        return {"Body": Body()}
    return S3(), "bucket"

  def _record(self, now=NOW):
    return chain_runs.record(self.conn, self._s3(), now=now)

  def _row(self, run, step, platform="x86_64-el9"):
    return next(r for r in chain_runs.get(self.conn, run["id"])["steps"] if (r["step"], r["platform"]) == (step, platform))

  def _built(self, lcg, k4h, **more):
    """A run whose lcg and k4h steps built *lcg* and *k4h* ({package: hash}) on x86_64-el9."""
    self.store = {}
    run = self._chain()
    self._step()
    self._build(self._run_of(run, "lcg", "x86_64-el9"), "lcg-x", lcg, **more)
    self._step()
    self._build(self._run_of(run, "k4h", "x86_64-el9"), "k4h-x", k4h)
    self._step()
    return run

  def test_a_step_records_its_build_and_what_it_built_differently(self):
    run = self._built({"ROOT": "r1", "zlib": "z1"}, {"ROOT": "r2", "zlib": "z1", "k4h": "k"})
    self.assertEqual(self._record(), 2)
    self.assertEqual(self._row(run, "lcg")["drift"], {"against": {}, "count": 0, "packages": []})
    k4h = self._row(run, "k4h")
    self.assertEqual(k4h["build_id"], "k4h-x")
    self.assertEqual(k4h["drift"], {"against": {"lcg": "lcg-x"}, "count": 1, "packages": [
        {"package": "ROOT", "version": "1", "hash": "r2", "step": "lcg", "theirs_version": "1", "theirs": "r1"}]})
    self.assertIsNone(self._row(run, "k4h", "aarch64-el9")["drift"])       # not fired
    self.assertEqual(self._record(), 0)                                   # each once
    self.assertEqual(chain_runs.record(self.conn, None, now=NOW), 0)

  def test_a_build_found_by_its_pipeline(self):
    run = self._built({"ROOT": "r1"}, {"ROOT": "r1"}, set_build_id=False)  # results read it before the index
    self._record()
    self.assertEqual(self._row(run, "k4h")["drift"]["against"], {"lcg": "lcg-x"})

  def test_every_architecture_of_a_build(self):
    self.store = {}
    run = self._chain()
    self._step()
    self._build(self._run_of(run, "lcg", "x86_64-el9"), "lcg-x", None,
                boms=[("el9", {"ROOT": "r1"}), ("shared", {"cmake-data": "c1"})])
    self._step()
    self._build(self._run_of(run, "k4h", "x86_64-el9"), "k4h-x", {"ROOT": "r1", "cmake-data": "c2"})
    self._step()
    self._record()
    self.assertEqual([p["package"] for p in self._row(run, "k4h")["drift"]["packages"]], ["cmake-data"])

  def test_the_count_and_the_first_packages(self):
    run = self._built({"p%03d" % i: "a" for i in range(60)}, {"p%03d" % i: "b" for i in range(60)})
    self._record()
    d = self._row(run, "k4h")["drift"]
    self.assertEqual((d["count"], len(d["packages"])), (60, chain_runs.MAX_DRIFT))

  def test_a_package_with_no_hash_is_not_drift(self):
    run = self._built({"ROOT": "r1"}, {"ROOT": "r1"})
    self.store["MANIFESTS/lcg-x/el9.json"]["packages"].append({"package": "zlib"})
    self.store["MANIFESTS/k4h-x/el9.json"]["packages"].append({"package": "zlib", "hash": "z"})
    self._record()
    self.assertEqual(self._row(run, "k4h")["drift"]["count"], 0)

  def test_a_store_error_is_tried_again_then_given_up(self):
    run = self._built({"ROOT": "r1"}, {"ROOT": "r2"})
    del self.store["MANIFESTS/lcg-x/el9.json"]
    with self.assertLogs("bits_orchestrator.chains", "WARNING"):
      self._record()
    self.assertIsNone(self._row(run, "k4h")["drift"])
    self._record(now=NOW + 6 * 3600 * 1000)
    d = self._row(run, "k4h")["drift"]
    self.assertEqual((d["count"], d["against"]), (None, {"lcg": "lcg-x"}))
    self.assertIn("NoSuchKey", d["error"])

  def test_a_long_build_is_not_given_up_on_one_store_error(self):
    self.store = {}
    run = self._chain()
    self._step()
    srid = self._run_of(run, "lcg", "x86_64-el9")
    self._build(srid, "lcg-x", {"ROOT": "r1"})
    self._set(srid, state="running")                               # in the store, still on CVMFS
    del self.store["MANIFESTS/lcg-x/el9.json"]
    with self.assertLogs("bits_orchestrator.chains", "WARNING"):
      self._record(now=NOW + 8 * 3600 * 1000)
    self.assertIsNone(self._row(run, "lcg")["drift"])
    self.assertEqual(self._row(run, "lcg")["build_id"], "lcg-x")             # shown before it is recorded

  def test_an_unreadable_bom(self):
    run = self._built({"ROOT": "r1"}, {"ROOT": "r2"})
    self.store["MANIFESTS/lcg-x/el9.json"] = {"not": "a BOM"}
    self._record(now=NOW + 6 * 3600 * 1000)
    self.assertIn("no readable BOM", self._row(run, "k4h")["drift"]["error"])

  def test_the_record_waits_for_the_builds_before_it(self):
    self.store = {}
    run = self._chain()
    self._step()
    srid = self._run_of(run, "lcg", "x86_64-el9")
    self._set(srid, state="passed")                                # its build not found yet
    self._step()
    self._build(self._run_of(run, "k4h", "x86_64-el9"), "k4h-x", {"ROOT": "r2"})
    self._step()
    with self.assertNoLogs("bits_orchestrator.chains", "WARNING"):
      self._record()
    self.assertIsNone(self._row(run, "k4h")["drift"])
    self._build(srid, "lcg-x", {"ROOT": "r1"})                     # in the store now
    self._record()
    self.assertEqual(self._row(run, "k4h")["drift"]["count"], 1)

  def test_a_build_before_it_never_found_is_not_waited_for_ever(self):
    self.store = {}
    run = self._chain()
    self._step()
    self._set(self._run_of(run, "lcg", "x86_64-el9"), state="passed")
    self._step()
    self._build(self._run_of(run, "k4h", "x86_64-el9"), "k4h-x", {"ROOT": "r2"})
    self._step()
    self._record(now=NOW + 6 * 3600 * 1000)
    self.assertEqual(self._row(run, "k4h")["drift"], {"against": {"lcg": None}, "count": 0, "packages": []})
    self.assertEqual(self._row(run, "lcg")["drift"], {"against": {}, "count": None, "error": "no build in the store"})
    self._set(self._run_of(run, "lcg", "aarch64-el9"), state="failed")
    self._step()
    self._record(now=NOW + 13 * 3600 * 1000)
    self.assertEqual(self._row(run, "lcg", "aarch64-el9")["drift"]["error"], "no build: it failed")

  def test_the_worker_records_in_its_own_thread(self):
    names = [n for n, _ in worker.Worker(self.conn, config.Settings(env={"BITS_ORCH_QUEUE": "1"})).steps]
    self.assertEqual(names[names.index("nightly_results") + 1], "chain_record")
    self.assertIn("chain_record", worker.COLLECTORS)
    self.assertNotIn("chain_record", [n for n, _ in worker.Worker(self.conn, config.Settings(env={})).steps])

  def _finish_with_x86_failed(self, run):
    self._step()
    self._set(self._run_of(run, "lcg", "x86_64-el9"), state="failed", failed_at="ROOT (build)")
    self._set(self._run_of(run, "lcg", "aarch64-el9"), state="passed")
    self._step()
    self._set(self._run_of(run, "k4h", "aarch64-el9"), state="passed")
    self._step()
    self.assertEqual(chain_runs.get(self.conn, run["id"])["state"], "finished")

  def test_retry_runs_the_failed_lane_again_from_its_failed_step(self):
    run = self._chain()
    self._finish_with_x86_failed(run)
    got = chain_runs.retry(self.conn, run["id"], "dave")
    self.assertEqual(got["state"], "running")
    latest = {(r["step"], r["platform"]): (r["attempt"], r["state"]) for r in got["steps"]}
    self.assertEqual(latest, {("lcg", "x86_64-el9"): (2, "waiting"), ("lcg", "aarch64-el9"): (1, "passed"),
                              ("k4h", "x86_64-el9"): (2, "waiting"), ("k4h", "aarch64-el9"): (1, "passed")})
    self.assertEqual(len(got["steps"]), 6)                     # the first attempts stay
    self._step()                                               # lcg on x86_64 fires again
    self._set(self._run_of_latest(run, "lcg", "x86_64-el9"), state="passed")
    self._step()
    self._set(self._run_of_latest(run, "k4h", "x86_64-el9"), state="passed")
    self._step()
    r = chain_runs.get(self.conn, run["id"])
    self.assertEqual((r["state"], r["reason"]), ("finished", "4 passed"))
    e = [e for e in events.since(self.conn, 0) if e["kind"] == "chain.run_retried"][0]
    self.assertEqual((e["actor"]["id"], e["payload"]["steps"], e["payload"]["cells"], e["payload"]["for_communities"]),
                     ("dave", ["k4h", "lcg"], ["x86_64-el9"], ["key4hep", "lcg"]))

  def _run_of_latest(self, run, step, platform):
    rows = [r for r in chain_runs.get(self.conn, run["id"])["steps"] if (r["step"], r["platform"]) == (step, platform)]
    return max(rows, key=lambda r: r["attempt"])["schedule_run_id"]

  def test_retry_some_cells_of_a_downstream_failure(self):
    run = self._chain()
    self._step()
    for c in ("x86_64-el9", "aarch64-el9"):
      self._set(self._run_of(run, "lcg", c), state="passed")
    self._step()
    for c in ("x86_64-el9", "aarch64-el9"):
      self._set(self._run_of(run, "k4h", c), state="failed")
    self._step()
    got = chain_runs.retry(self.conn, run["id"], "dave", cells=["aarch64-el9"])
    self.assertEqual(sorted((r["step"], r["platform"], r["attempt"]) for r in got["steps"] if r["attempt"] == 2),
                     [("k4h", "aarch64-el9", 2)])
    e = [e for e in events.since(self.conn, 0) if e["kind"] == "chain.run_retried"][0]["payload"]
    self.assertEqual(e["for_communities"], ["key4hep"])
    self._step()                                               # k4h fires again on aarch64
    self._set(self._run_of_latest(run, "k4h", "aarch64-el9"), state="passed")
    self._step()
    finished = [e for e in events.since(self.conn, 0) if e["kind"] == "chain.run_finished"]
    self.assertEqual([f["payload"]["failed"] for f in finished], [2, 1])   # finished again

  def test_the_record_pairs_an_attempt_with_what_it_built_on(self):
    self.store = {}
    run = self._chain("published")
    t1, t2 = NOW, NOW + 3600 * 1000
    chain_runs.step(self.conn, self.reader, "main", UTC, now=t1)
    lcg = self._run_of(run, "lcg", "x86_64-el9")
    self._build(lcg, "lcg-x", {"ROOT": "r1"})
    self._set(lcg, state="failed")                             # published, then failed at CVMFS
    chain_runs.step(self.conn, self.reader, "main", UTC, now=t1)
    self._build(self._run_of(run, "k4h", "x86_64-el9"), "k4h-x", {"ROOT": "r1"})
    chain_runs.step(self.conn, self.reader, "main", UTC, now=t1)
    chain_runs.retry(self.conn, run["id"], "dave", cells=["x86_64-el9"])
    chain_runs.step(self.conn, self.reader, "main", UTC, now=t2)
    self._build(self._run_of_latest(run, "lcg", "x86_64-el9"), "lcg-x2", {"ROOT": "r2"})
    chain_runs.record(self.conn, self._s3(), now=t2)
    first = next(r for r in chain_runs.get(self.conn, run["id"])["steps"]
                 if (r["step"], r["platform"], r["attempt"]) == ("k4h", "x86_64-el9", 1))
    self.assertEqual(first["drift"], {"against": {"lcg": "lcg-x"}, "count": 0, "packages": []})

  def test_rerun_and_retry_of_a_deleted_chain(self):
    run = self._chain()
    self._finish_with_x86_failed(run)
    chains.delete(self.conn, run["chain_id"], "carol")
    self.assertIsNone(chain_runs.rerun(self.conn, run["id"], "dave"))
    self.assertIsNone(chain_runs.retry(self.conn, run["id"], "dave"))

  def test_what_retry_refuses(self):
    run = self._chain()
    self._step()
    with self.assertRaises(chains.Invalid) as e:
      chain_runs.retry(self.conn, run["id"], "dave")
    self.assertIn("nothing failed to run again", str(e.exception))
    self._set(self._run_of(run, "lcg", "x86_64-el9"), state="failed")
    self._step()
    with self.assertRaises(chains.Invalid):
      chain_runs.retry(self.conn, run["id"], "dave", cells=["nope"])
    chain_runs.retry(self.conn, run["id"], "dave", cells=["x86_64-el9"])      # while it runs: allowed
    self.assertIsNone(chain_runs.retry(self.conn, 999, "dave"))

  def test_a_finished_run_reopens_only_when_its_chain_is_free(self):
    run = self._chain()
    self._finish_with_x86_failed(run)
    other = chain_runs.start(self.conn, run["chain_id"], "carol")
    with self.assertRaises(chains.Invalid) as e:
      chain_runs.retry(self.conn, run["id"], "dave")
    self.assertIn("run %d of this workflow is still running" % other["id"], str(e.exception))

  def _retry_check(self, run, cells=None):
    return chain_runs.retry_check(self.conn, run["id"], lambda s: "r", cells, get_tag=lambda u, n: "t",
                                  get_head=lambda u, n: "")

  def test_a_release_retry_is_checked_for_what_it_builds(self):
    run = self._chain(mode="release")
    self._finish_with_x86_failed(run)
    with self.assertRaises(chains.Invalid) as e:
      chain_runs.retry(self.conn, run["id"], "dave")
    self.assertIn("was not checked for release", str(e.exception))
    with db.transaction(self.conn):
      self.conn.execute("UPDATE approvals SET runs_left = 1")         # one build of each left
    problems, checked = self._retry_check(run)
    self.assertEqual(problems, [])
    got = chain_runs.retry(self.conn, run["id"], "dave", checked=checked)
    self.assertEqual((got["state"], got["reason"], got["finished_ms"]), ("running", "", 0))

  def test_a_retried_release_step_fires_on_its_own_content(self):
    run = self._chain(mode="release")
    self._step()
    self._set(self._run_of(run, "lcg", "x86_64-el9"), state="passed")
    self._step()                                               # k4h on x86 fires, aarch64 waits
    self._set(self._run_of(run, "k4h", "x86_64-el9"), state="failed")
    self._step()
    s = sch.get(self.conn, self.k4h)
    p = {"name": s["name"], "package": s["package"], "platforms": s["platforms"], "time": "02:00",
         "publish": True, "certify": True, "cvmfs": True, "version": "2.0", "set": {"release": "refs/tags/r1"}}
    s = job_fixture.update(self.conn, self.k4h, p, "Key4hep", "carol", s["revision"])
    approvals.grant_standing(self.conn, sch.subject(s["id"]), s["content_sha256"], s["certify_groups"],
                             "alice", 9, 30, {"id": "x"}, b"\0" * 16)
    chain_runs.retry(self.conn, run["id"], "dave", checked=self._retry_check(run)[1])
    self._set(self._run_of(run, "lcg", "aarch64-el9"), state="passed")
    self._step()                                               # both k4h rows ready together
    rows = {r["platform"]: (r["attempt"], r["state"], r["reason"])
            for r in chain_runs.get(self.conn, run["id"])["steps"] if r["step"] == "k4h" and r["attempt"] ==
            max(x["attempt"] for x in chain_runs.get(self.conn, run["id"])["steps"]
                if (x["step"], x["platform"]) == ("k4h", r["platform"]))}
    self.assertEqual(rows, {"x86_64-el9": (2, "fired", ""),
                            "aarch64-el9": (1, "not_run", "its job changed since the run started")})
    fired = [e for e in events.since(self.conn, 0) if e["kind"] == "schedule.fired"][-1]
    self.assertEqual(fired["payload"]["requested_by"], "dave")      # who retried

  def test_rerun_runs_the_same_version_again(self):
    run = self._chain()
    self._finish_with_x86_failed(run)
    chains.save(self.conn, run["chain_id"], [{"name": "lcg", "job": self.lcg}], "carol", based_on=1)
    again = chain_runs.rerun(self.conn, run["id"], "dave")
    self.assertEqual((again["version"], again["mode"], again["rerun_of"], len(again["steps"])),
                     (1, "development", run["id"], 4))
    e = [e for e in events.since(self.conn, 0) if e["kind"] == "chain.run_started"][-1]
    self.assertEqual((e["payload"]["version"], e["payload"]["rerun_of"]), (1, run["id"]))
    self.assertIsNone(chain_runs.rerun(self.conn, 999, "dave"))

  def test_a_release_rerun_is_checked_and_may_overwrite(self):
    run = self._chain(mode="release")
    self._finish_with_x86_failed(run)
    with self.assertRaises(chains.Invalid) as e:
      chain_runs.rerun(self.conn, run["id"], "dave")
    self.assertIn("was not checked for release", str(e.exception))
    checked = chain_runs.release_check(self.conn, run["chain_id"], lambda s: "r", True, lambda u, n: "t",
                                       lambda u, n: "", version=run["version"])[1]
    again = chain_runs.rerun(self.conn, run["id"], "dave", overwrite=True, checked=checked)
    self.assertEqual((again["mode"], again["overwrite"]), ("release", True))

  def test_a_test_rerun_cannot_overwrite(self):
    run = self._chain()
    self._finish_with_x86_failed(run)
    with self.assertRaises(chains.Invalid):
      chain_runs.rerun(self.conn, run["id"], "dave", overwrite=True)

  def _timed(self, mode="development", last=NOW - 3600 * 1000, time="11:30", days=schedules.EVERY_DAY, name="Nightly",
             steps=None):
    cid = self._made(chains.create(self.conn, name, steps or [
        {"name": "lcg", "job": self.src["lcg"]},
        {"name": "k4h", "job": self.src["k4h"], "after": [{"step": "lcg", "when": "succeeded"}]}], "carol")["id"])
    if days:
      self._when(cid, "erin", kind="nightly", days=days, time=time, mode=mode)
    with db.transaction(self.conn):
      self.conn.execute("UPDATE schedules SET last_fired_ms = ? WHERE chain_id = ?", (last, cid))
    return cid

  def _when(self, cid, user, **p):
    """The chain's one schedule of *p*'s kind, added or changed."""
    w, old = schedules.check(p, "chain"), [x for x in schedules.of_chain(self.conn, cid) if x["kind"] == p["kind"]]
    if old:
      return chains.change_schedule(self.conn, cid, old[0]["id"], w, user)
    return chains.add_schedule(self.conn, cid, w, user)

  def _of(self, cid, kind):
    return [w for w in schedules.of_chain(self.conn, cid) if w["kind"] == kind][0]

  def _time(self, now=NOW, **kw):
    return chain_runs.timed(self.conn, self.reader, "main", UTC, now=now, **kw)

  def _not_started(self):
    return [e["payload"]["why"] for e in events.since(self.conn, 0) if e["kind"] == "chain.not_started"]

  def test_a_chain_starts_at_its_time(self):
    cid = self._timed()
    self.assertEqual(self._time(now=NOW - 2 * 3600 * 1000 + 1), 0)      # before 11:30: not yet
    self.assertEqual(self._time(), 1)
    self.assertEqual(self._time(), 0)                                    # once
    run = chain_runs.listing(self.conn, cid)[0]
    self.assertEqual((run["trigger"], run["started_by"], run["mode"]), ("time", "erin", "development"))
    e = [e for e in events.since(self.conn, 0) if e["kind"] == "chain.run_started"][0]
    self.assertEqual(e["actor"], {"kind": "schedule", "id": "chain:%d" % cid})

  def test_a_run_s_goal(self):
    cid = self._timed(days=0)
    v = chains.version(self.conn, cid)
    g = {"LCG_110c": {"lcg": {"all": {"release": "LCG_110c"}}}, "dev3": {}}
    chains.save(self.conn, cid, v["steps"], "carol", based_on=1, goals=g)
    with self.assertRaisesRegex(chains.Invalid, "'nope' is not a goal of version 2"):
      chain_runs.start(self.conn, cid, "dave", goal="nope")
    run = chain_runs.start(self.conn, cid, "dave", goal="LCG_110c")
    self.assertEqual(run["goal"], "LCG_110c")
    e = [e for e in events.since(self.conn, 0) if e["kind"] == "chain.run_started"][-1]
    self.assertEqual(e["payload"]["goal"], "LCG_110c")
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_runs SET state = 'finished' WHERE id = ?", (run["id"],))
    again = chain_runs.rerun(self.conn, run["id"], "dave")
    self.assertEqual((again["goal"], again["version"]), ("LCG_110c", 2))           # its goal kept
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_runs SET state = 'finished' WHERE id = ?", (again["id"],))
    self.assertEqual(chain_runs.rerun(self.conn, run["id"], "dave", goal="")["goal"], "")   # or another

  def test_a_schedule_starts_runs_with_its_goal(self):
    cid = self._timed(days=0)
    chains.save(self.conn, cid, chains.version(self.conn, cid)["steps"], "carol", based_on=1,
                goals={"dev3": {"lcg": {"all": {"release": "dev3"}}}})
    with self.assertRaisesRegex(chains.Invalid, "not a goal of version 2"):
      self._when(cid, "erin", kind="nightly", days=schedules.EVERY_DAY, time="11:30", mode="test", goal="x")
    self._when(cid, "erin", kind="nightly", days=schedules.EVERY_DAY, time="11:30", mode="test", goal="dev3")
    with db.transaction(self.conn):
      self.conn.execute("UPDATE schedules SET last_fired_ms = ? WHERE chain_id = ?", (NOW - 3600 * 1000, cid))
    self.assertEqual(self._time(), 1)
    run = chain_runs.listing(self.conn, cid)[0]
    self.assertEqual((run["mode"], run["goal"], run["trigger"]), ("test", "dev3", "time"))

  def test_a_pipeline_s_schedules(self):
    cid = self._made(chains.create(self.conn, "C", [{"name": "lcg", "job": self.src["lcg"]}], "carol")["id"])
    for bad in (dict(days=128, time="02:00", mode="development"), dict(days=1, time="25:00", mode="development"),
                dict(days=1, time="02:00", mode="nightly"), dict(days=True, time="02:00", mode="development"),
                dict(days=1, time="02:00"), dict(kind="publish", days=1, time="02:00", mode="development")):
      with self.assertRaises(sch.Invalid, msg=bad):
        schedules.check(dict({"kind": "nightly"}, **bad), "chain")
    self.assertEqual(schedules.check({"kind": "nightly", "days": 1, "time": "02:00", "mode": "test"}, "chain")["mode"],
                     "test")                                         # the test stage (no longer development's)
    w = self._when(cid, "erin", kind="nightly", days=3, time="02:00", mode="release")
    self.assertEqual((w["chain_id"], w["days"], w["time"], w["mode"], w["set_by"]), (cid, 3, "02:00", "release", "erin"))
    late = chains.add_schedule(self.conn, cid, schedules.check(
        {"kind": "nightly", "days": 1, "time": "23:00", "mode": "development"}, "chain"), "frank")   # several
    w = self._when(cid, "frank", kind="nightly", days=3, time="02:00", mode="development")
    self.assertEqual((w["mode"], w["set_by"]), ("development", "frank"))                          # its runs: frank's
    self.assertTrue(chains.remove_schedule(self.conn, cid, late["id"], "frank"))
    self.assertFalse(chains.remove_schedule(self.conn, cid, late["id"], "frank"))
    other = self._made(chains.create(self.conn, "D", [{"name": "lcg", "job": self.src["lcg"]}], "carol")["id"])
    self.assertIsNone(chains.change_schedule(self.conn, other, w["id"], schedules.check(
        {"kind": "nightly", "days": 1, "time": "01:00", "mode": "development"}, "chain"), "frank"))   # not its schedule
    self.assertIsNone(chains.add_schedule(self.conn, 999, schedules.check(
        {"kind": "nightly", "days": 1, "time": "01:00", "mode": "development"}, "chain"), "frank"))
    got = [(e["kind"], e["payload"]["schedule"], e["payload"]["for_communities"])
           for e in events.since(self.conn, 0, subject="chain:%d" % cid) if e["kind"].startswith("schedule.")]
    self.assertEqual(got, [("schedule.added", w["id"], ["lcg"]), ("schedule.added", late["id"], ["lcg"]),
                           ("schedule.changed", w["id"], ["lcg"]), ("schedule.removed", late["id"], ["lcg"])])
    at = lambda h: schedules.check({"kind": "nightly", "days": 1, "time": "%02d:00" % h, "mode": "development"}, "chain")  # noqa: E731
    for h in range(sch.MAX_SCHEDULES - 1):
      chains.add_schedule(self.conn, cid, at(h), "frank")
    with self.assertRaises(chains.Invalid):                             # at most so many
      chains.add_schedule(self.conn, cid, at(23), "frank")

  def test_a_time_set_now_does_not_run_what_went_by(self):
    cid = self._made(chains.create(self.conn, "C", [{"name": "lcg", "job": self.src["lcg"]}], "carol")["id"])
    with mock.patch.object(db, "now_ms", lambda: NOW):
      self._when(cid, "erin", kind="nightly", days=schedules.EVERY_DAY, time="11:00", mode="development")   # an hour ago
    self.assertEqual((self._time(now=NOW + 60000), self._not_started()), (0, []))
    with mock.patch.object(db, "now_ms", lambda: NOW + 120000):
      self._when(cid, "frank", kind="nightly", days=schedules.EVERY_DAY, time="11:00", mode="release")   # only the mode
    self.assertEqual(self._of(cid, "nightly")["last_fired_ms"], NOW)

  def test_days_zero_never(self):
    self._timed(days=0)
    self.assertEqual((self._time(), self._not_started()), (0, []))

  def test_a_deleted_chain_or_a_version_that_no_longer_holds(self):
    self._timed()
    s = sch.get(self.conn, self.k4h)
    p = {"name": s["name"], "package": s["package"], "platforms": ["x86_64-el9"], "time": "02:00",
         "publish": True, "certify": True, "cvmfs": True, "version": "1.0"}
    job_fixture.update(self.conn, self.k4h, p, "Key4hep", "carol", s["revision"])
    self.assertEqual(self._time(), 0)
    self.assertIn("version 1 no longer holds", self._not_started()[0])
    other = self._timed(name="Other", steps=[{"name": "lcg", "job": self.src["lcg"]}])
    chains.delete(self.conn, other, "carol")
    self.assertEqual(self._time(now=NOW + 86400 * 1000), 0)        # cid: still no longer holds
    self.assertEqual(chain_runs.listing(self.conn, other), [])

  def test_a_time_changed_meanwhile_is_not_reported_missed(self):
    cid = self._timed()
    ch, w = chains.get(self.conn, cid), self._of(cid, "nightly")
    with db.transaction(self.conn):
      self.conn.execute("UPDATE schedules SET last_fired_ms = ? WHERE id = ?", (NOW, w["id"]))   # set_time meanwhile
    chain_runs._not_started(self.conn, ch, chain_runs._time_claim(w, NOW), "k", {"trigger": "time"}, "late", NOW)
    self.assertEqual(self._not_started(), [])

  def test_the_claim_is_taken_once(self):
    cid = self._timed()
    w = self._of(cid, "nightly")
    claim = lambda **c: chain_runs._time_claim(dict(w, **c), NOW)
    for changed in (dict(last_fired_ms=w["last_fired_ms"] - 1), dict(mode="release"), dict(set_by="frank")):
      self.assertIsNone(chain_runs.start(self.conn, cid, "erin", trigger="time", claim=claim(**changed)),
                        changed)                                       # changed meanwhile
    self.assertIsNotNone(chain_runs.start(self.conn, cid, "erin", trigger="time", claim=claim()))
    self.assertEqual(self._time(), 0)                                  # its time taken

  def test_a_start_that_raises_loses_nothing(self):
    cid = self._timed()
    with mock.patch.object(chain_runs, "_not_busy", side_effect=sqlite3.OperationalError("locked")):
      with self.assertRaises(sqlite3.OperationalError):
        self._time()
    self.assertEqual(self._time(), 1)                                  # its time still to take
    self.assertEqual(len(chain_runs.listing(self.conn, cid)), 1)

  def test_a_run_finished_in_this_pass_frees_its_chain(self):
    cid = self._timed()
    run = chain_runs.start(self.conn, cid, "carol")
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_run_steps SET state = 'passed' WHERE run_id = ?", (run["id"],))
    chain_runs.step(self.conn, self.reader, "main", UTC, now=NOW)
    self.assertEqual(len(chain_runs.listing(self.conn, cid)), 2)

  def test_daylight_saving(self):
    zurich = ZoneInfo("Europe/Zurich")
    spring = int(dt.datetime(2027, 3, 28, 1, 0, tzinfo=zurich).timestamp() * 1000)
    self._timed(last=spring, time="02:30")                             # 02:30 does not exist that day
    self.assertEqual(chain_runs.timed(self.conn, self.reader, "main", zurich, now=spring + 3600 * 1000 - 1), 0)
    self.assertEqual(chain_runs.timed(self.conn, self.reader, "main", zurich, now=spring + 3600 * 1000), 1)

  def test_a_time_waits_for_the_run_going_on(self):
    cid = self._timed()
    run = chain_runs.start(self.conn, cid, "carol")
    self.assertEqual((self._time(), self._not_started()), (0, []))      # it waits
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_runs SET state = 'finished' WHERE id = ?", (run["id"],))
    self.assertEqual(self._time(), 1)                                   # then starts
    self.assertEqual(self._time(), 0)                                   # once

  def test_a_release_time_waiting_reads_no_tags(self):
    cid = self._timed(mode="release")
    chain_runs.start(self.conn, cid, "carol")
    self.assertEqual((self._time(get_tag=lambda u, n: 1 / 0, get_head=lambda u, n: 1 / 0), self._not_started()),
                     (0, []))                                           # nothing read while it waits

  def test_two_times_at_once(self):
    cid = self._timed()                                                 # a test nightly at 11:30, and another
    chains.add_schedule(self.conn, cid, schedules.check({"kind": "nightly", "days": schedules.EVERY_DAY,
                                                         "time": "11:30", "mode": "development"}, "chain"), "erin")
    with db.transaction(self.conn):
      self.conn.execute("UPDATE schedules SET last_fired_ms = ? WHERE chain_id = ?", (NOW - 3600 * 1000, cid))
    self.assertEqual((self._time(), self._not_started()), (1, []))      # one starts, the other waits for it
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_runs SET state = 'finished' WHERE chain_id = ?", (cid,))
    self.assertEqual((self._time(), self._time()), (1, 0))             # then the other, once

  def test_a_run_going_on_past_the_grace(self):
    cid = self._timed()
    run = chain_runs.start(self.conn, cid, "carol")
    self.assertEqual(self._time(now=NOW + nightlies.GRACE_MS + 3600 * 1000), 0)
    self.assertEqual(self._not_started(), ["not started in time: run %d of it went on" % run["id"]])

  def test_a_time_missed_too_long_ago(self):
    self._timed(last=NOW - 20 * 3600 * 1000, time="04:00")                # 8 hours ago
    self.assertEqual(self._time(), 0)
    self.assertIn("not started in time", self._not_started()[0])

  def _group_recipes(self):
    self.reader.files["communities/LCG/ui-config.yaml"] += "group_recipes: https://github.com/x/stacks.bits\n"
    self.reader.files["communities/Key4hep/ui-config.yaml"] += "group_recipes: https://github.com/x/key4hep.bits\n"

  def test_a_release_by_time(self):
    self._group_recipes()
    cid = self._timed(mode="release")
    self.assertEqual(self._time(get_tag=lambda u, n: "", get_head=lambda u, n: ""), 0)
    self.assertIn("no tag r1 in", self._not_started()[0])
    self.assertEqual(self._time(get_tag=lambda u, n: "t", get_head=lambda u, n: ""), 0)   # not until its next time
    with db.transaction(self.conn):
      self.conn.execute("UPDATE schedules SET last_fired_ms = ? WHERE chain_id = ?", (NOW - 3600 * 1000, cid))
    self.assertEqual(self._time(get_tag=lambda u, n: "t", get_head=lambda u, n: ""), 1)
    self.assertEqual(chain_runs.listing(self.conn, cid)[0]["mode"], "release")

  def test_a_release_waits_for_tags_that_cannot_be_read(self):
    self._group_recipes()
    self._timed(mode="release")
    self._timed(mode="release", name="Second")                         # the same repositories
    calls = []

    def down(url, name):
      calls.append(url)
      raise watches.WatchError("%s: HTTP 503" % url)
    with self.assertRaises(RuntimeError) as e:                         # the worker shows it
      self._time(get_tag=down, get_head=lambda u, n: "")
    self.assertIn("HTTP 503", str(e.exception))
    self.assertEqual(self._not_started(), [])                          # tried again next pass
    self.assertEqual(len(calls), len(set(calls)))                       # each read once in the pass
    self.assertEqual(self._time(get_tag=lambda u, n: "t", get_head=lambda u, n: ""), 2)

  def test_a_mode_changed_while_the_tags_are_read(self):
    self._group_recipes()
    cid = self._timed(mode="release")

    def tag(url, name):
      with mock.patch.object(db, "now_ms", lambda: NOW):
        self._when(cid, "frank", kind="nightly", days=schedules.EVERY_DAY, time="11:30", mode="development")   # meanwhile
      return "t"
    self.assertEqual(self._time(get_tag=tag, get_head=lambda u, n: ""), 0)
    self.assertEqual(chain_runs.listing(self.conn, cid), [])

  def test_a_release_waits_for_gitlab(self):
    class Down:
      def file_raw(self, path, ref, max_bytes=None):
        raise OSError("GitLab is down")
    self._group_recipes()
    self._timed(mode="release")
    with self.assertRaises(RuntimeError):                              # the worker shows the step failing
      chain_runs.timed(self.conn, Down(), "main", UTC, now=NOW)
    self.assertEqual(self._not_started(), [])                           # tried again next pass
    self.assertEqual(self._time(get_tag=lambda u, n: "t", get_head=lambda u, n: ""), 1)

  def _failures(self, source="chain"):
    return [dict(f) for f in self.conn.execute("SELECT * FROM failures WHERE source = ? ORDER BY id", (source,))]

  def test_a_step_not_built_is_a_failure(self):
    run = self._chain(mode="release")
    with db.transaction(self.conn):
      self.conn.execute("UPDATE approvals SET runs_left = 1")       # lcg cannot publish both cells
    self._step()
    got = self._failures()
    self.assertEqual(len(got), 2)
    f = got[0]
    self.assertEqual((f["pipeline_id"], f["package"], f["version"], f["community"], f["failure_reason"]),
                     (0, "LCG", "110", "", "chain:not_run"))
    self.assertIn("chain Upgrade run %d (release), step lcg, attempt 1" % run["id"], f["excerpt"])
    self.assertEqual({g["platform"] for g in got}, {"x86_64-el9", "aarch64-el9"})
    self.assertIn("not published: the standing approval has 1 runs left", f["excerpt"])
    issue = self.conn.execute("SELECT * FROM issues WHERE id = ?", (f["issue_id"],)).fetchone()
    self.assertEqual((issue["source"], issue["count"]), ("chain", 2))   # one cause, one issue
    rows = {(r["step"], r["platform"]): r for r in chain_runs.get(self.conn, run["id"])["steps"]}
    self.assertEqual(len(rows["lcg", "x86_64-el9"]["failures"]), 1)
    self.assertEqual(chain_runs.report(self.conn, now=NOW), 0)          # once

  def test_a_canceled_step_is_a_failure_of_its_pipeline(self):
    run = self._chain()
    self._fire()
    srid = self._run_of(run, "lcg", "x86_64-el9")
    with db.transaction(self.conn):
      self.conn.execute("INSERT INTO pipelines (id, is_build, outcome, first_seen_ms) VALUES (77, 1, 'canceled', 0)")
      self.conn.execute("UPDATE schedule_runs SET pipeline_id = 77, state = 'not_run', reason = 'the pipeline"
                        " was canceled' WHERE id = ?", (srid,))
    failures.record_certification(self.conn, "k", 77, "ROOT", "boom", "certify:x")   # another of its failures
    self._step()
    f = self._failures()
    self.assertEqual((len(f), f[0]["pipeline_id"]), (1, 77))
    self.assertIn("not run: the pipeline was canceled", f[0]["excerpt"])
    row = next(r for r in chain_runs.get(self.conn, run["id"])["steps"] if r["schedule_run_id"] == srid)
    self.assertEqual([(f["package"], f["failure_reason"]) for f in row["failures"]],
                     [("ROOT", "certify:x"), ("LCG", "chain:not_run")])  # the pipeline's and its own
    self.assertEqual((row["pipeline_id"], row["tests"]), (77, None))      # a build without tests
    with db.transaction(self.conn):
      self.conn.execute("INSERT INTO pipeline_phases (pipeline_id, job_id, tests, recorded_ms)"
                        " VALUES (77, 1, '{\"state\": \"passed\"}', 0)")
    row = next(r for r in chain_runs.get(self.conn, run["id"])["steps"] if r["schedule_run_id"] == srid)
    self.assertEqual(row["tests"], {"state": "passed"})                 # its build's tests
    self.assertEqual([e["kind"] for e in events.since(self.conn, 0, subject="pipeline:77")],
                     ["failure.recorded"])                              # the certify one; not the chain's

  def test_a_stopped_step_is_not_a_failure(self):
    run = self._chain(mode="release")
    with db.transaction(self.conn):
      self.conn.execute("UPDATE approvals SET runs_left = 1")
    self._step()
    self._step()                                                        # k4h stopped after lcg
    self.assertEqual({r["state"] for r in chain_runs.get(self.conn, run["id"])["steps"] if r["step"] == "k4h"},
                     {"stopped"})
    self.assertEqual({f["package"] for f in self._failures()}, {"LCG"})

  def test_recorded_once_even_if_its_schedule_changed_meanwhile(self):
    run = self._chain(mode="release")
    with db.transaction(self.conn):
      self.conn.execute("UPDATE approvals SET runs_left = 1")
    self._step()
    with db.transaction(self.conn):                                     # a crash before it was marked
      self.conn.execute("UPDATE chain_run_steps SET reported_ms = 0 WHERE run_id = ?", (run["id"],))
      self.conn.execute("UPDATE jobs SET package = 'LCG2' WHERE id = ?", (self.lcg,))
    chain_runs.report(self.conn, now=NOW)
    self.assertEqual(len(self._failures()), 2)

  def test_failures_are_reported_even_when_firing_raises(self):
    run = self._chain(mode="release")
    with db.transaction(self.conn):
      self.conn.execute("UPDATE approvals SET runs_left = 1")
    self._step()
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_run_steps SET reported_ms = 0 WHERE run_id = ?", (run["id"],))
      self.conn.execute("DELETE FROM failures")
    with mock.patch.object(chain_runs, "fire", side_effect=RuntimeError("GitLab")):
      with self.assertRaises(RuntimeError):
        self._step()
    self.assertEqual(len(self._failures()), 2)

  def test_a_time_that_could_not_start_is_a_failure(self):
    cid = self._timed()
    chain_runs.start(self.conn, cid, "carol")
    self._time(now=NOW + nightlies.GRACE_MS + 3600 * 1000)              # its run went on past the grace
    f = self._failures()
    self.assertEqual((len(f), f[0]["package"], f[0]["failure_reason"]), (1, "chain Nightly", "chain:not_started"))
    self.assertIn("not started by time (development): not started in time: run", f[0]["excerpt"])

  LCG_BITS = "https://github.com/bitsorg/lcg.bits"
  FOLLOWED = "SELECT %s FROM schedule_watches w JOIN schedules s ON s.id = w.schedule_id WHERE s.chain_id IS NOT NULL"

  def _watching(self, mode="development", name="Followed"):
    cid = self._made(chains.create(self.conn, name, [
        {"name": "lcg", "job": self.src["lcg"]},
        {"name": "k4h", "job": self.src["k4h"], "after": [{"step": "lcg", "when": "succeeded"}]}], "carol")["id"])
    self._when(cid, "erin", kind="ci", watch=self.LCG_BITS + "@LCG_110", mode=mode)
    return cid

  def _watch(self, sha, now=NOW, **kw):
    return chain_runs.watched(self.conn, self.reader, "main", now=now, every_s=0,
                              get_head=lambda url, branch: sha, **kw)

  def test_setting_the_branches_a_chain_follows(self):
    cid = self._made(chains.create(self.conn, "C", [{"name": "lcg", "job": self.src["lcg"]}], "carol")["id"])
    for bad, mode in (("http://x/y@main", "development"), ("https://github.com/x/y", "development"), (7, "development"), ("", "development"),
                      (";".join("https://g.com/x/y@b%d" % i for i in range(9)), "development"),
                      ("https://github.com/x/y@main", "publish")):
      with self.assertRaises(sch.Invalid, msg=bad):
        schedules.check({"kind": "ci", "watch": bad, "mode": mode}, "chain")
    w = self._when(cid, "erin", kind="ci", watch="https://github.com/b/z@main;https://github.com/a/y@dev",
                   mode="release")
    self.assertEqual((w["watch"], w["mode"], w["set_by"], w["days"], w["time"]),
                     ("https://github.com/a/y@dev;https://github.com/b/z@main", "release", "erin", 0, ""))
    e = [e for e in events.since(self.conn, 0) if e["kind"] == "schedule.added"][0]["payload"]
    self.assertEqual((e["before"], e["for_communities"]), (None, ["lcg"]))

  def test_a_chain_starts_when_a_branch_it_follows_moved(self):
    cid = self._watching()
    self.assertEqual(self._watch("a" * 40), 0)                           # first seen: not built
    self.assertEqual(self._watch("b" * 40, now=NOW + 60000), 0)          # moved: held still?
    later = NOW + 60000 + 5 * 60 * 1000
    self.assertEqual(self._watch("b" * 40, now=later), 1)
    run = chain_runs.listing(self.conn, cid)[0]
    self.assertEqual((run["trigger"], run["started_by"], json.loads(run["heads"])),
                     ("watch", "erin", {self.LCG_BITS + "@LCG_110": "b" * 40}))
    self.assertEqual(self._watch("b" * 40, now=later + 1), 0)            # once

  def test_a_move_waits_for_the_run_going_on(self):
    cid = self._watching()
    self._watch("a" * 40)
    run = chain_runs.start(self.conn, cid, "carol")
    later = NOW + 10 * 60 * 1000
    self.assertEqual((self._watch("b" * 40, now=NOW + 1), self._watch("b" * 40, now=later)), (0, 0))
    self.assertEqual(self._not_started(), [])                           # it waits, says nothing
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_runs SET state = 'finished' WHERE id = ?", (run["id"],))
    self.assertEqual(self._watch("b" * 40, now=later + 1), 1)

  def test_a_release_on_a_move_that_cannot_start(self):
    self._group_recipes()
    cid = self._watching(mode="release")
    self._watch("a" * 40)
    self._watch("b" * 40, now=NOW + 1)
    later = NOW + 10 * 60 * 1000
    self.assertEqual(self._watch("b" * 40, now=later, get_tag=lambda u, n: ""), 0)
    self.assertIn("no tag r1 in", self._not_started()[0])
    self.assertEqual(self._failures()[0]["failure_reason"], "chain:not_started")
    self.assertEqual(self._watch("b" * 40, now=later + 1, get_tag=lambda u, n: "t"), 0)   # that move went
    self.assertEqual(chain_runs.listing(self.conn, cid), [])

  def test_a_setting_changed_while_starting(self):
    cid = self._watching()
    self._watch("a" * 40)
    self._watch("b" * 40, now=NOW + 1)
    w = self._of(cid, "ci")
    heads = chain_runs._moved(self.conn, w, NOW + 10 * 60 * 1000)
    self._when(cid, "frank", kind="nightly", days=1, time="02:00", mode="release")   # the time's mode: not the watch's
    claim = chain_runs._watch_claim(w, heads)
    self.assertTrue(claim.free(self.conn))
    self._when(cid, "frank", kind="ci", watch=w["watch"], mode="development")       # meanwhile: who
    self.assertIsNone(chain_runs.start(self.conn, cid, "erin", trigger="watch", claim=claim))
    run = chain_runs.start(self.conn, cid, "frank", trigger="watch",
                           claim=chain_runs._watch_claim(self._of(cid, "ci"), heads))
    self.assertIsNotNone(run)
    self.assertFalse(chain_runs._watch_claim(self._of(cid, "ci"), heads).free(self.conn))   # taken

  def test_a_release_watch_is_not_the_time_s_mode(self):
    cid = self._watching()                                              # test on a move
    self._when(cid, "frank", kind="nightly", days=1, time="02:00", mode="release")
    self._watch("a" * 40)
    self._watch("b" * 40, now=NOW + 1)
    self._watch("b" * 40, now=NOW + 10 * 60 * 1000)
    self.assertEqual(chain_runs.listing(self.conn, cid)[0]["mode"], "development")

  def test_a_branch_moving_all_the_time_still_starts(self):
    cid = self._watching()
    self._watch("a" * 40)
    t = NOW
    for i in range(40):                                                  # a push a minute
      t += 60000
      self._watch("%040x" % (i + 1), now=t)
      if chain_runs.listing(self.conn, cid):
        break
    self.assertEqual(len(chain_runs.listing(self.conn, cid)), 1)
    self.assertGreaterEqual(t - NOW, 30 * 60 * 1000)

  def test_a_branch_gone_and_back_is_not_a_move(self):
    cid = self._watching()
    self._watch("a" * 40)
    self._watch("", now=NOW + 1)
    self._watch("c" * 40, now=NOW + 2)
    self.assertEqual(self._watch("c" * 40, now=NOW + 10 * 60 * 1000), 0)
    self.assertEqual(chain_runs.listing(self.conn, cid), [])

  def test_a_branch_dropped_or_a_chain_deleted(self):
    cid = self._watching()
    self._watch("a" * 40)
    self._when(cid, "erin", kind="ci", watch="https://github.com/bitsorg/other.bits@main", mode="development")
    self._watch("b" * 40, now=NOW + 1)
    rows = [tuple(r) for r in self.conn.execute(self.FOLLOWED % "w.repo, w.branch")]
    self.assertEqual(rows, [("https://github.com/bitsorg/other.bits", "main")])
    chains.delete(self.conn, cid, "carol")
    self._watch("c" * 40, now=NOW + 2)
    self.assertEqual(self.conn.execute(self.FOLLOWED % "COUNT(*)").fetchone()[0], 0)

  def test_a_run_started_while_the_tags_are_read_keeps_the_move(self):
    self._group_recipes()
    cid = self._watching(mode="release")
    self._watch("a" * 40)
    self._watch("b" * 40, now=NOW + 1)

    def tag(url, name):
      if not chain_runs.listing(self.conn, cid):
        chain_runs.start(self.conn, cid, "carol")                       # meanwhile, by hand
      return "t"
    self.assertEqual(self._watch("b" * 40, now=NOW + 10 * 60 * 1000, get_tag=tag), 0)
    self.assertEqual(self._not_started(), [])
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_runs SET state = 'finished'")
    self.assertEqual(self._watch("b" * 40, now=NOW + 10 * 60 * 1000 + 1, get_tag=lambda u, n: "t"), 1)

  def test_back_to_the_head_it_was_built_at_is_no_move(self):
    self._group_recipes()
    cid = self._watching(mode="release")
    self._watch("a" * 40)
    self._watch("b" * 40, now=NOW + 1)
    self._watch("b" * 40, now=NOW + 10 * 60 * 1000, get_tag=lambda u, n: "")   # not started: b taken
    self._watch("a" * 40, now=NOW + 11 * 60 * 1000)
    self._watch("b" * 40, now=NOW + 12 * 60 * 1000)                     # back to b
    self._watch("b" * 40, now=NOW + 30 * 60 * 1000, get_tag=lambda u, n: "t")
    self.assertEqual((len(self._failures()), len(self._not_started()), chain_runs.listing(self.conn, cid)),
                     (1, 1, []))

  def test_the_step_says_every_trigger_s_error(self):
    self._watching()
    self._timed(mode="release", name="Timed")

    class Down:
      def file_raw(self, path, ref, max_bytes=None):
        raise OSError("GitLab is down")
    with mock.patch.object(watches, "head", side_effect=watches.WatchError("lcg.bits: HTTP 503")):
      with self.assertRaises(RuntimeError) as e:
        chain_runs.step(self.conn, Down(), "main", UTC, now=NOW, every_s=0)
    self.assertIn("GitLab is down", str(e.exception))
    self.assertIn("HTTP 503", str(e.exception))

  def test_branches_that_cannot_be_read(self):
    self._watching()
    def down(url, branch):
      raise watches.WatchError("%s: HTTP 503" % url)
    with self.assertRaises(RuntimeError) as e:
      chain_runs.watched(self.conn, self.reader, "main", now=NOW, every_s=0, get_head=down)
    self.assertIn("HTTP 503", str(e.exception))
    self.assertEqual(self.conn.execute(self.FOLLOWED % "COUNT(*)").fetchone()[0], 0)

  def test_the_heads_are_read_at_most_every_so_often(self):
    self._watching()
    reads = []
    head = lambda url, branch: reads.append(url) or "a" * 40
    chain_runs.watched(self.conn, self.reader, "main", now=NOW, every_s=120, get_head=head)
    chain_runs.watched(self.conn, self.reader, "main", now=NOW + 60000, every_s=120, get_head=head)
    self.assertEqual(len(reads), 1)

  def test_the_jobs_steps_leave_the_pipelines_schedules_alone(self):
    cid = self._timed()
    self._when(cid, "erin", kind="ci", watch=self.LCG_BITS + "@LCG_110", mode="development")
    with db.transaction(self.conn):
      self.conn.execute("UPDATE schedules SET enabled = 0 WHERE job_id IS NOT NULL")
    self.assertEqual(nightlies.step(self.conn, self.reader, "main", UTC, now=NOW), 0)
    for sha in ("a" * 40, "b" * 40, "b" * 40):
      self.assertEqual(watches.step(self.conn, self.reader, "main", UTC, now=NOW, every_s=0,
                                    get_head=lambda u, b, sha=sha: sha), 0)
    self.assertEqual(self._time(), 1)                                  # the chain's time: still its own

  def test_the_worker_fires_chains_after_the_nights(self):
    w = worker.Worker(self.conn, config.Settings(env={"BITS_ORCH_QUEUE": "1"}))
    names = [n for n, _ in w.steps]
    self.assertEqual(names[names.index("schedules"):names.index("schedules") + 3],
                     ["schedules", "chains", "watches"])


class ActivityTest(unittest.TestCase):
  """What ran on a workflow's build hosts."""

  setUp, _schedule, _made, _chain, _fire, _run_of = (FireTest.setUp, FireTest._schedule, FireTest._made,
                                                    FireTest._chain, FireTest._fire, FireTest._run_of)

  def _ran(self, pid, outcome, host, segments, package="ROOT", srid=None, recorded=None):
    with db.transaction(self.conn):
      self.conn.execute("INSERT INTO pipelines (id, is_build, outcome, package, version, community, first_seen_ms)"
                        " VALUES (?, 1, ?, ?, '6.36', 'LCG', 0)", (pid, outcome, package))
      self.conn.execute("INSERT INTO pipeline_phases (pipeline_id, job_id, host, segments, recorded_ms)"
                        " VALUES (?, 1, ?, ?, ?)", (pid, host, json.dumps(segments), recorded or segments[-1][-1]))
      if srid:
        self.conn.execute("UPDATE schedule_runs SET pipeline_id = ? WHERE id = ?", (pid, srid))

  def _hosts(self):
    run = self._chain()
    self.assertEqual(self._fire(), 1)
    hosts = [{"name": "h1", "arch": "x86_64", "busy": True}, {"name": "h2", "arch": "aarch64", "paused": True},
             {"name": "h3", "arch": "ppc64le"},
             {"arch": "x86_64"}]
    with db.transaction(self.conn):
      self.conn.execute("INSERT INTO kv (key, value) VALUES ('queue.hosts', ?)", (json.dumps(hosts),))
    self._ran(101, "success", "h1", [["queued", NOW, NOW + 1000], ["build", NOW + 1000, NOW + 5000],
                                     ["publish", NOW + 5000, NOW + 6000]], srid=self._run_of(run, "lcg", "x86_64-el9"))
    self._ran(102, "failed", "h1", [["build", NOW + 2000, NOW + 3000]])
    self._ran(103, "success", "h3", [["build", NOW + 2000, NOW + 3000]])        # not a host of this workflow
    self._ran(105, "success", "h1", [["build", NOW - 3000, NOW - 2000]])        # before the period
    self._ran(106, "success", "h1", [["build", NOW + 20000, NOW + 30000]])      # after it
    self._ran(107, "running", "h1", [["build", NOW + 7000, NOW + 8000]])        # retried: running again
    self._ran(109, "success", "h1", [["build", NOW + 7000]])                   # not a span
    self._ran(110, "success", "h1", [["build", NOW + 7000, NOW + 8000]],       # recorded too late to be
              recorded=NOW + 10000 + chain_runs.phases.MAX_AGE_MS + 1)          # of the period
    with db.transaction(self.conn):
      for pid, host in ((107, "h1"), (108, "h2")):                              # 108: not seen yet
        self.conn.execute("INSERT INTO build_queue (batch, community, requested_by, ref, name, variables, digest,"
                          " target, certify, state, host, pipeline_id, created_ms, updated_ms, dispatched_ms)"
                          " VALUES ('b', 'lcg', 'x', 'main', 'q', '[]', 'd', 'bits-build-x86_64', 0, 'dispatched',"
                          " ?, ?, 0, 0, ?)", (host, pid, NOW + 6500))
    srid = self._run_of(run, "lcg", "aarch64-el9")                              # still running, on a host since gone
    with db.transaction(self.conn):
      self.conn.execute("INSERT INTO pipelines (id, is_build, outcome, first_seen_ms) VALUES (104, 1, 'running', 0)")
      self.conn.execute("UPDATE build_queue SET state = 'dispatched', host = 'h9', pipeline_id = 104,"
                        " dispatched_ms = ? WHERE id = (SELECT queue_entry FROM schedule_runs WHERE id = ?)",
                        (NOW + 500, srid))
    return run

  def test_its_hosts_and_what_ran_on_them(self):
    run = self._hosts()
    got = chain_runs.host_activity(self.conn, run["chain_id"], NOW, NOW + 10000, NOW + 9000, False)
    no = dict(busy=False, offline=False, paused=False, gone=False)
    self.assertEqual(got["hosts"], [dict(no, name="h1", arch="x86_64", busy=True), dict(no, name="h2", arch="aarch64", paused=True),
                                    dict(no, name="h9", arch="", offline=True, gone=True)])        # h9: no longer a host
    self.assertEqual(got["bars"], [
        {"host": "h1", "start_ms": NOW + 1000, "end_ms": NOW + 6000, "outcome": "success", "mine": True,
         "pipeline": 101, "run": run["id"], "step": "lcg", "cell": "x86_64-el9"},
        {"host": "h1", "start_ms": NOW + 2000, "end_ms": NOW + 3000, "outcome": "failed", "mine": False},
        {"host": "h1", "start_ms": NOW + 6500, "end_ms": None, "outcome": "running", "mine": False},
        {"host": "h2", "start_ms": NOW + 6500, "end_ms": None, "outcome": "running", "mine": False},
        {"host": "h9", "start_ms": NOW + 500, "end_ms": None, "outcome": "running", "mine": True,
         "pipeline": 104, "run": run["id"], "step": "lcg", "cell": "aarch64-el9"}])
    self.assertFalse(got["truncated"])

  def test_another_s_build_named_to_an_overall_admin(self):
    run = self._hosts()
    got = chain_runs.host_activity(self.conn, run["chain_id"], NOW, NOW + 10000, NOW + 9000, True)
    self.assertEqual(got["bars"][1], {"host": "h1", "start_ms": NOW + 2000, "end_ms": NOW + 3000, "outcome": "failed",
                                      "mine": False, "pipeline": 102, "package": "ROOT", "version": "6.36",
                                      "community": "LCG"})
    with mock.patch.object(chain_runs, "MAX_BARS", 2):
      got = chain_runs.host_activity(self.conn, run["chain_id"], NOW, NOW + 10000, NOW + 9000, True)
    self.assertEqual(([b["pipeline"] for b in got["bars"]], got["truncated"]), ([101, 104], True))   # its own first


if __name__ == "__main__":
  unittest.main()
