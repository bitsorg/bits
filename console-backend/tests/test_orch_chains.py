# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Chains: their steps, checked, kept as versions, and the events."""

import os
import shutil
import tempfile
import unittest

from console_backend.orch import approvals, chains, db, events, jobs as sch, schedules
import job_fixture


def _schedule(conn, community, name, platforms, variants=(), cvmfs=False):
  p = {"name": name, "package": name, "platforms": platforms, "time": "02:00",
       "variants": list(variants), "cvmfs": cvmfs}
  return job_fixture.create(conn, p, community, "carol")["id"]


def own(conn, cid, sid):
  """Pipeline *cid*'s copy of community job *sid*."""
  return conn.execute("SELECT id FROM jobs WHERE chain_id = ? AND derived_from = ? AND deleted_ms = 0",
                      (cid, sid)).fetchone()["id"]


def approve_own(conn, cid, runs=9):
  """A standing approval for each of pipeline *cid*'s jobs, as an overall admin gives it."""
  for j in sch.of_chain(conn, cid):
    approvals.grant_standing(conn, sch.subject(j["id"]), j["content_sha256"], j["certify_groups"],
                             "alice", runs, 30, {"id": "x"}, b"\0" * 16)


class ChainsTest(unittest.TestCase):

  def setUp(self):
    d = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, d, True)
    self.conn = db.connect(os.path.join(d, "orch.db"))
    self.addCleanup(self.conn.close)
    db.migrate(self.conn)
    self.lcg = _schedule(self.conn, "lcg", "LCG", ["el9", "el10"], ["opt", "dbg"])
    self.k4h = _schedule(self.conn, "key4hep", "key4hep", ["el9", "el10"], ["opt", "dbg"], cvmfs=True)
    self.ship = _schedule(self.conn, "ship", "ship", ["el9"], ["opt"])

  def _steps(self, cid=None, **more):
    """The steps, naming the community jobs (pipeline *cid*'s copies of them)."""
    of = (lambda sid: own(self.conn, cid, sid)) if cid else (lambda sid: sid)
    steps = [{"name": "lcg", "job": of(self.lcg)},
             {"name": "k4h", "job": of(self.k4h), "after": [{"step": "lcg", "when": "published"}]},
             {"name": "ship", "job": of(self.ship), "cells": ["el9 opt"],
              "after": [{"step": "k4h", "when": "cvmfs"}]}]
    for i, q in more.items():
      steps[int(i[1:])].update(q)
    return steps

  def _invalid(self, steps, why):
    with self.assertRaises(chains.Invalid) as e:
      chains.check(self.conn, steps)
    self.assertIn(why, str(e.exception))

  def test_steps_and_their_defaults(self):
    steps = chains.check(self.conn, self._steps())
    self.assertEqual(steps[0], {"name": "lcg", "job": self.lcg, "after": [],
                                "cells": ["el10 dbg", "el10 opt", "el9 dbg", "el9 opt"]})
    self.assertEqual(steps[2]["after"], [{"step": "k4h", "when": "cvmfs"}])
    self.assertEqual(chains.communities(self.conn, steps), ["key4hep", "lcg", "ship"])

  def test_every_cell_of_a_step_is_built_before_it(self):
    self._invalid(self._steps(s0={"cells": ["el9 opt"]}), "k4h: after lcg: el10 dbg, el10 opt, el9 dbg")
    chains.check(self.conn, self._steps(s0={"cells": ["el9 opt"]}, s1={"cells": ["el9 opt"]}))

  def test_a_lane_is_the_compiler_and_build_type(self):
    for variant, lane in (("gcc14::opt", "gcc14::opt"), ("lhcb::gcc14::opt", "gcc14::opt"),
                          ("atlas::gcc15::dbg", "gcc15::dbg"), ("clang18::opt", "clang18::opt"),
                          ("gcc14::opt::cuda", "gcc14::opt"), ("opt", "opt"), ("", ""),
                          ("xgcc14::opt", "xgcc14::opt"), ("gcc14::optx", "gcc14::optx")):
      self.assertEqual(chains.lane(variant), lane, variant)
    keys = {"el9 gcc14::opt", "el9 gcc14::dbg", "el10 gcc14::opt"}
    self.assertEqual([chains.under(k, keys) for k in ("el9 lhcb::gcc14::opt", "el9 gcc14::opt", "el9 lhcb::gcc15::opt",
                                                      "el11 lhcb::gcc14::opt")],
                     ["el9 gcc14::opt", "el9 gcc14::opt", None, None])
    self.assertIsNone(chains.under("el9 lhcb::gcc14::opt", keys | {"el9 atlas::gcc14::opt"}))   # which one?

  def test_a_community_s_variant_follows_its_lane(self):
    lcg = _schedule(self.conn, "lcg", "LCG14", ["el9", "el10"], ["gcc14::opt", "gcc14::dbg"])
    lhcb = _schedule(self.conn, "lhcb", "LHCb", ["el9", "el10"], ["lhcb::gcc14::opt", "lhcb::gcc15::opt"])
    steps = [{"name": "lcg", "job": lcg}, {"name": "lhcb", "job": lhcb, "cells": ["el9 lhcb::gcc14::opt"],
                                           "after": [{"step": "lcg", "when": "published"}]}]
    self.assertEqual(chains.check(self.conn, steps)[1]["cells"], ["el9 lhcb::gcc14::opt"])
    steps[1]["cells"] = ["el9 lhcb::gcc14::opt", "el9 lhcb::gcc15::opt"]
    self._invalid(steps, "lhcb: after lcg: el9 lhcb::gcc15::opt not built by lcg, nor just one cell")
    steps[1]["cells"], steps[0]["cells"] = ["el10 lhcb::gcc14::opt"], ["el9 gcc14::opt"]
    self._invalid(steps, "el10 lhcb::gcc14::opt not built by lcg")

  def test_bad_steps(self):
    self._invalid([], "1-32 steps")
    self._invalid(self._steps(s1={"name": "lcg"}), "'lcg' is already a step")
    self._invalid(self._steps(s1={"name": "a b"}), "name: 1-64")
    self._invalid(self._steps(s1={"job": 999}), "999 is not a job of a community")
    self._invalid(self._steps(s1={"job": True}), "True is not a job of a community")
    self._invalid(self._steps(s2={"cells": ["el10 opt"]}), "el10 opt not built by job 'ship'")
    self._invalid(self._steps(s2={"cells": ["el9 opt", "el9 opt"]}), "different cells")
    self._invalid(self._steps(s2={"cells": []}), "different cells")
    self._invalid(self._steps(s1={"after": [{"step": "lcg", "when": "built"}]}), "when is one of")
    self._invalid(self._steps(s1={"after": [{"step": "nope", "when": "succeeded"}]}),
                  "'nope' is not another step")
    self._invalid(self._steps(s1={"after": [{"step": "k4h", "when": "succeeded"}]}),
                  "'k4h' is not another step")
    self._invalid(self._steps(s1={"after": [{"step": ["lcg"], "when": "succeeded"}]}), "step: a step's name")
    self._invalid(self._steps(s1={"after": [{"step": "lcg", "when": "succeeded"}] * 2}), "each step once")
    self._invalid(self._steps(s1={"after": ""}), "a list of {step, when}")
    self._invalid(self._steps(s1={"after": {}}), "a list of {step, when}")
    self._invalid(self._steps(s1={"job": 2 ** 70}), "is not a job")
    self._invalid(self._steps(s1={"after": [{"step": "lcg", "when": "cvmfs"}]}),
                  "k4h: after lcg: cvmfs, but job 'LCG' does not publish to CVMFS")
    self._invalid(self._steps(s1={"after": [{"step": "lcg"}]}), "{step, when}")
    self._invalid(self._steps(s1={"extra": 1}), "an object with")
    self._invalid([{"name": "s%d" % i, "job": self.lcg} for i in range(33)], "1-32 steps")
    sch.delete(self.conn, self.ship, "carol")
    self._invalid(self._steps(), "is not a job")

  def test_a_cycle_is_refused(self):
    steps = self._steps(s0={"after": [{"step": "k4h", "when": "succeeded"}]})
    self._invalid(steps, "a cycle: lcg after k4h after lcg")

  def test_dependencies_are_sorted(self):
    steps = self._steps(s2={"after": [{"step": "lcg", "when": "published"},
                                      {"step": "k4h", "when": "cvmfs"}]})
    again = self._steps(s2={"after": [{"step": "k4h", "when": "cvmfs"},
                                      {"step": "lcg", "when": "published"}]})
    self.assertEqual(chains.content_sha256(chains.check(self.conn, steps)),
                     chains.content_sha256(chains.check(self.conn, again)))

  def test_versions_are_added_never_changed(self):
    ch = chains.create(self.conn, "Upgrade LCG", self._steps(), "carol")
    self.assertEqual((ch["name"], ch["latest"]["version"]), ("Upgrade LCG", 1))
    one = chains.version(self.conn, ch["id"], 1)
    changed = self._steps(ch["id"], s2={"after": [{"step": "k4h", "when": "published"}]})
    ch = chains.save(self.conn, ch["id"], changed, "dave", based_on=1)
    self.assertEqual((ch["latest"]["version"], ch["latest"]["steps"], ch["latest"]["created_by"]),
                     (2, chains.check(self.conn, changed, ch["id"]), "dave"))
    self.assertEqual(chains.version(self.conn, ch["id"], 1), one)
    with self.assertRaises(chains.Conflict):
      chains.save(self.conn, ch["id"], self._steps(ch["id"]), "dave", based_on=1)
    with self.assertRaises(chains.Invalid):
      chains.save(self.conn, ch["id"], changed, "dave", based_on=2)       # nothing changed
    with self.assertRaises(chains.Invalid):
      chains.save(self.conn, ch["id"], changed, "dave", based_on=True)
    self.assertIsNone(chains.save(self.conn, 999, [], "dave", based_on=1))      # no chain before bad steps
    self.assertIsNone(chains.version(self.conn, ch["id"], 3))
    with self.assertRaises(chains.Invalid):                         # checked when saved
      chains.save(self.conn, ch["id"], [{"name": "x"}], "dave", based_on=2)
    chains.delete(self.conn, ch["id"], "dave")
    self.assertIsNone(chains.save(self.conn, ch["id"], changed, "dave", based_on=2))

  def test_a_step_s_stages(self):
    steps = self._steps()
    plain = chains.check(self.conn, steps)
    self.assertNotIn("stages", plain[0])                             # all: as before, a version stays the same
    every = chains.check(self.conn, [dict(steps[0], stages=["release", "test", "development"])] + steps[1:])
    self.assertEqual(every, plain)
    got = chains.check(self.conn, [dict(steps[0], stages=["release", "test"])] + steps[1:])
    self.assertEqual(got[0]["stages"], ["test", "release"])          # in the stages' order
    self.assertFalse(chains.runs_in(got[0], "development"))
    self.assertTrue(chains.runs_in(got[0], "test") and chains.runs_in(plain[0], "development"))
    for bad in ([], ["x"], ["test", "test"], "test", None, [["test"]], [{}]):     # unhashable: no 500
      with self.assertRaises(chains.Invalid, msg=bad):
        chains.check(self.conn, [dict(steps[0], stages=bad)] + steps[1:])

  def test_goals(self):
    steps = self._steps()
    g = {"LCG_110c": {"lcg": {"all": {"release": "LCG_110c"}, "release": {"release": "refs/tags/LCG_110d"}},
                      "k4h": {"test": {}}}}
    ch = chains.create(self.conn, "G", steps, "carol", goals=g)
    v = ch["latest"]
    self.assertEqual(v["goals"], {"LCG_110c": {"lcg": {"all": {"release": "LCG_110c"},
                                                       "release": {"release": "refs/tags/LCG_110d"}}}})  # empty dropped
    self.assertEqual(chains.goal_set(v, "LCG_110c", "lcg", "development"), {"release": "LCG_110c"})
    self.assertEqual(chains.goal_set(v, "LCG_110c", "lcg", "release"), {"release": "refs/tags/LCG_110d"})
    self.assertEqual(chains.goal_set(v, "LCG_110c", "k4h", "release"), {})
    self.assertEqual(chains.goal_set(v, "", "lcg", "release"), {})
    self.assertNotEqual(v["content_sha256"], chains.content_sha256(v["steps"]))   # goals count
    own_steps = [dict(st) for st in v["steps"]]
    with self.assertRaisesRegex(chains.Invalid, "the same as version 1"):
      chains.save(self.conn, ch["id"], own_steps, "dave", based_on=1)          # goals kept: unchanged
    v2 = chains.save(self.conn, ch["id"], own_steps, "dave", based_on=1, goals={})["latest"]
    self.assertEqual((v2["version"], v2["goals"], v2["content_sha256"]), (2, {}, chains.content_sha256(v2["steps"])))
    g3 = {"LCG_110c": dict(g["LCG_110c"], ship={"all": {"x": "1"}})}
    v3 = chains.save(self.conn, ch["id"], own_steps, "dave", based_on=2, goals=g3)["latest"]
    self.assertEqual(set(v3["goals"]["LCG_110c"]), {"lcg", "ship"})
    with self.assertRaisesRegex(chains.Invalid, "LCG_110c/ship name steps no longer there"):
      chains.save(self.conn, ch["id"], own_steps[:2], "dave", based_on=3)          # ship gone: said
    w = schedules.check({"kind": "nightly", "days": 1, "time": "02:00", "mode": "test", "goal": "LCG_110c"}, "chain")
    chains.add_schedule(self.conn, ch["id"], w, "dave")
    with self.assertRaisesRegex(chains.Invalid, "LCG_110c used by a schedule"):
      chains.save(self.conn, ch["id"], own_steps, "dave", based_on=3, goals={})
    self.assertEqual(chains.check_goals({"G": {"lcg": {"release": {"release": "refs/tags/v1.2-rc+1"}}}}, steps)["G"]
                     ["lcg"]["release"]["release"], "refs/tags/v1.2-rc+1")
    for bad in ({"x y": {}}, {"G": {"nope": {}}}, {"G": {"lcg": {"nightly": {}}}}, {"G": {"lcg": {"all": {"a": "b c"}}}},
                {"G": {"lcg": {"all": {"lcg_branch": "refs/tags/x"}}}}, {"G": {"lcg": {"all": {"release": "refs/tags/"}}}},
                {"G": {"lcg": {"all": {"release": "refs/tags/a..b"}}}}, {"G": {"lcg": {"all": {"release": "refs/tags/a/b"}}}},
                [], {"G%d" % i: {} for i in range(17)}):
      with self.assertRaises(chains.Invalid, msg=bad):
        chains.check_goals(bad, steps)

  def test_names_listing_and_delete(self):
    steps = self._steps()
    a = chains.create(self.conn, "A", steps, "carol")
    for bad in ("A", "a", "", "B ", " B"):
      with self.assertRaises(chains.Invalid, msg=bad):
        chains.create(self.conn, bad, steps, "carol")
    b = chains.create(self.conn, "B", steps, "carol")
    ap = chains.create(self.conn, "apple", steps, "carol")
    self.assertEqual([c["name"] for c in chains.listing(self.conn)], ["A", "apple", "B"])
    self.assertTrue(chains.delete(self.conn, a["id"], "carol"))
    self.assertFalse(chains.delete(self.conn, a["id"], "carol"))
    self.assertEqual([c["id"] for c in chains.listing(self.conn)], [ap["id"], b["id"]])
    self.assertIsNotNone(chains.version(self.conn, a["id"], 1))       # its versions stay
    chains.create(self.conn, "A", steps, "carol")                     # the name is free again

  def test_the_events_name_the_communities_acted_for(self):
    ch = chains.create(self.conn, "Upgrade", self._steps(), "carol")
    chains.delete(self.conn, ch["id"], "carol")
    got = [(e["kind"], e["actor"]["id"], e["payload"].get("for_communities"))
           for e in events.since(self.conn, 0, subject="chain:%d" % ch["id"])]
    acted_for = ["key4hep", "lcg", "ship"]
    self.assertEqual(got, [("chain.created", "carol", acted_for), ("chain.job_copied", "carol", ["lcg"]),
                           ("chain.job_copied", "carol", ["key4hep"]), ("chain.job_copied", "carol", ["ship"]),
                           ("chain.version_saved", "carol", acted_for),
                           ("chain.deleted", "carol", acted_for)])


class OwnJobsTest(unittest.TestCase):

  def setUp(self):
    d = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, d, True)
    self.conn = db.connect(os.path.join(d, "orch.db"))
    self.addCleanup(self.conn.close)
    db.migrate(self.conn)
    self.lcg = _schedule(self.conn, "lcg", "LCG", ["el9", "el10"], ["opt"])
    self.k4h = _schedule(self.conn, "key4hep", "LCG", ["el9"], ["opt"])        # the same name elsewhere
    self.cid = chains.create(self.conn, "Up", [
        {"name": "a", "job": self.lcg, "cells": ["el9 opt"]},
        {"name": "b", "job": self.lcg, "cells": ["el10 opt"]},
        {"name": "k", "job": self.k4h}], "carol")["id"]
    self.mine = own(self.conn, self.cid, self.lcg)

  def _change(self, sid, **more):
    s = sch.get(self.conn, sid)
    p = {k: s[k] for k in ("name", "package", "platforms", "variants", "publish_path")}
    p.update(more)
    return job_fixture.update(self.conn, sid, p, s["community"], "erin", s["revision"])

  def test_a_pipeline_owns_copies_of_the_community_jobs(self):
    j, src = sch.get(self.conn, self.mine), sch.get(self.conn, self.lcg)
    self.assertEqual((j["chain_id"], j["derived_from"], j["derived_sha256"], j["content_sha256"], j["head"]),
                     (self.cid, self.lcg, sch._template_sha256(self.conn, self.lcg), src["content_sha256"], False))
    self.assertEqual([x["name"] for x in sch.of_chain(self.conn, self.cid)], ["LCG", "LCG"])   # one per job
    self.assertEqual({st["job"] for st in chains.get(self.conn, self.cid)["latest"]["steps"]},
                     {self.mine, own(self.conn, self.cid, self.k4h)})
    self.assertEqual([x["id"] for x in sch.listing(self.conn)], [self.k4h, self.lcg])      # not the community's
    self.assertEqual(schedules.of_job(self.conn, self.mine), [])                        # it runs by its pipeline
    j = self._change(self.mine, platforms=["el9"], head=True)                          # changed as its own
    self.assertEqual((schedules.of_job(self.conn, self.mine), j["head"], j["head_by"]), ([], False, ""))
    with self.assertRaises(chains.Invalid):                                             # not the pipeline's
      chains.save(self.conn, self.cid, [{"name": "a", "job": self.lcg}], "carol", based_on=1)
    other = chains.create(self.conn, "Other", [{"name": "a", "job": self.lcg}], "carol")["id"]
    with self.assertRaises(chains.Invalid) as e:                                        # nor another's
      chains.save(self.conn, self.cid, [{"name": "a", "job": own(self.conn, other, self.lcg)}], "carol", 1)
    self.assertIn("is not a job of this workflow", str(e.exception))
    chains.delete(self.conn, self.cid, "carol")
    self.assertEqual((sch.of_chain(self.conn, self.cid), sch.get(self.conn, self.mine)), ([], None))

  def test_a_job_built_by_the_latest_or_the_running_version_stays(self):
    from console_backend.orch import chain_runs
    k = own(self.conn, self.cid, self.k4h)
    run = chain_runs.start(self.conn, self.cid, "carol")                         # version 1 runs
    chains.save(self.conn, self.cid, [{"name": "a", "job": self.mine}], "carol", based_on=1)
    with self.assertRaises(chains.Conflict) as e:
      chains.delete_job(self.conn, self.cid, k, "carol")
    self.assertIn("step k of version 1 builds it", str(e.exception))
    with self.assertRaises(chains.Conflict):
      chains.delete_job(self.conn, self.cid, self.mine, "carol")              # version 2's
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_runs SET state = 'finished' WHERE id = ?", (run["id"],))
    self.assertTrue(chains.delete_job(self.conn, self.cid, k, "carol"))
    self.assertFalse(chains.delete_job(self.conn, self.cid, k, "carol"))
    self.assertFalse(chains.delete_job(self.conn, self.cid, self.lcg, "carol"))  # a community's

  def test_another_copy(self):
    with self.assertRaises(sch.Invalid):                                                # one per job
      sch.copy(self.conn, self.cid, self.lcg, "carol")
    third = job_fixture.create(self.conn, {"name": "ship", "package": "ship", "platforms": ["el9"], "time": "02:00",
                                           "head": True}, "ship", "erin")["id"]      # claims the head
    j = sch.copy(self.conn, self.cid, third, "carol")
    self.assertEqual((j["chain_id"], j["derived_from"], j["community"], j["head"], j["head_by"]),
                     (self.cid, third, "ship", False, ""))
    self.assertIsNone(sch.copy(self.conn, self.cid, self.mine, "carol"))              # of a community's only
    self.assertIsNone(sch.copy(self.conn, 999, third, "carol"))
    e = events.since(self.conn, 0, subject="chain:%d" % self.cid)[-1]
    self.assertEqual((e["kind"], e["payload"]["job"], e["payload"]["from"], e["payload"]["for_communities"]),
                     ("chain.job_copied", j["id"], third, ["ship"]))

  def test_a_community_s_admin_copies_and_saves_its_jobs_only(self):
    cid = chains.create(self.conn, "Mine", [{"name": "a", "job": self.lcg}], "alice")["id"]
    w = schedules.check({"kind": "nightly", "days": 127, "time": "02:00", "mode": "development"}, "chain")
    with db.transaction(self.conn):
      sid = schedules.add(self.conn, w, "alice", 0, chain_id=cid)
    with self.assertRaises(sch.Invalid) as e:                                           # another community's
      sch.copy(self.conn, cid, self.k4h, "alice", only="lcg")
    self.assertIn("lcg's admin copies lcg's jobs only", str(e.exception))
    mine = own(self.conn, cid, self.lcg)
    from console_backend.orch import chain_runs
    run = chain_runs.start(self.conn, cid, "alice")["id"]                               # while it was hers
    self.assertEqual(schedules.get(self.conn, sid)["set_by"], "alice")
    sch.copy(self.conn, cid, self.k4h, "carol")                                         # now of two: as carol
    self.assertEqual(schedules.get(self.conn, sid)["set_by"], "carol")
    e = events.since(self.conn, 0, subject="chain:%d" % cid)[-1]
    self.assertEqual((e["kind"], e["actor"]["id"], e["payload"]["schedules"], e["payload"]["for_communities"]),
                     ("chain.schedules_set_by", "carol", [sid], ["key4hep", "lcg"]))
    other = _schedule(self.conn, "lcg", "ROOT", ["el9"])
    seen = len(events.since(self.conn, 0, subject="chain:%d" % cid))
    for change in (lambda: chains.save(self.conn, cid, [{"name": "b", "job": mine}], "alice", 1, only="lcg"),
                   lambda: sch.copy(self.conn, cid, other, "alice", only="lcg"),
                   lambda: chains.add_schedule(self.conn, cid, w, "alice", only="lcg"),
                   lambda: chains.change_schedule(self.conn, cid, sid, {"time": "04:00"}, "alice", only="lcg"),
                   lambda: chains.remove_schedule(self.conn, cid, sid, "alice", only="lcg"),
                   lambda: chain_runs.start(self.conn, cid, "alice", only="lcg"),
                   lambda: chain_runs.rerun(self.conn, run, "alice", only="lcg"),
                   lambda: chain_runs.retry(self.conn, run, "alice", only="lcg"),
                   lambda: chain_runs.change_mode(self.conn, run, "alice", "test", only="lcg"),
                   lambda: chains.delete_job(self.conn, cid, mine, "alice", only="lcg"),
                   lambda: chains.delete(self.conn, cid, "alice", only="lcg")):
      with self.assertRaises(sch.Invalid) as e:                                         # no longer lcg's own
        change()
      self.assertIn("lcg's admin changes a workflow of lcg's jobs only", str(e.exception))
    self.assertEqual(len(events.since(self.conn, 0, subject="chain:%d" % cid)), seen)  # nothing done
    sch.copy(self.conn, cid, other, "erin")                                             # still of two: as before
    self.assertEqual(schedules.get(self.conn, sid)["set_by"], "carol")

  def test_the_template_changed(self):
    self.assertIsNone(sch.template(self.conn, sch.get(self.conn, self.mine)))
    self._change(self.lcg, time="05:00")                                                # when: not what
    self.assertIsNone(sch.template(self.conn, sch.get(self.conn, self.mine)))
    self._change(self.lcg, platforms=["el9", "el10", "el8"])
    t = sch.template(self.conn, sch.get(self.conn, self.mine))
    self.assertEqual(t, {"from": self.lcg, "gone": False,
                         "changes": {"platforms": [["el10", "el9"], ["el10", "el8", "el9"]]}})
    self.assertIsNone(sch.take(self.conn, own(self.conn, self.cid, self.k4h), "carol"))  # nothing to take
    j = sch.keep(self.conn, self.mine, "carol")
    self.assertEqual((j["platforms"], j["derived_sha256"]), (["el10", "el9"], sch._template_sha256(self.conn, self.lcg)))
    self.assertIsNone(sch.template(self.conn, j))
    with db.transaction(self.conn):                                   # the route: not in the content hash
      self.conn.execute("UPDATE jobs SET publish_path = 'staged' WHERE id = ?", (self.lcg,))
    self.assertEqual(sch.template(self.conn, j)["changes"], {"publish_path": ["", "staged"],    # all that differs
                                                             "platforms": [["el10", "el9"], ["el10", "el8", "el9"]]})
    sch.keep(self.conn, self.mine, "carol")
    src = self._change(self.lcg, platforms=["el9"], variants=["dbg"])
    before = sch.get(self.conn, self.mine)
    j = sch.take(self.conn, self.mine, "carol")
    self.assertEqual((j["platforms"], j["variants"], j["publish_path"], j["content_sha256"], j["derived_sha256"],
                      j["revision"]), (["el9"], ["dbg"], "staged", src["content_sha256"],
                                       sch._template_sha256(self.conn, self.lcg), before["revision"] + 1))
    self.assertEqual((j["name"], j["chain_id"], j["head"]), ("LCG", self.cid, False))
    self.assertIsNone(sch.template(self.conn, j))
    got = [(e["kind"], e["actor"]["id"], e["payload"]["changes"]) for e in events.since(self.conn, 0)
           if e["kind"].startswith("chain.job_template")]
    self.assertEqual(got, [("chain.job_template_kept", "carol", {"platforms": [["el10", "el9"], ["el10", "el8", "el9"]]}),
                           ("chain.job_template_kept", "carol", {"publish_path": ["", "staged"],
                                                                  "platforms": [["el10", "el9"], ["el10", "el8", "el9"]]}),
                           ("chain.job_template_taken", "carol", {"platforms": [["el10", "el9"], ["el9"]],
                                                                   "publish_path": ["", "staged"],
                                                                   "variants": [["opt"], ["dbg"]]})])
    sch.delete(self.conn, self.lcg, "erin")
    self.assertEqual(sch.template(self.conn, j), {"from": self.lcg, "gone": True, "changes": {}})
    with self.assertRaises(sch.Invalid):
      sch.take(self.conn, self.mine, "carol")
    j = sch.keep(self.conn, self.mine, "carol")
    self.assertEqual((j["derived_from"], j["derived_sha256"], sch.template(self.conn, j)), (None, "", None))


if __name__ == "__main__":
  unittest.main()
