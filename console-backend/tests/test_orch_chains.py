# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Chains: their steps, checked, kept as versions, and the events."""

import os
import shutil
import tempfile
import unittest

from console_backend.orch import chains, db, events, schedules as sch


def _schedule(conn, community, name, platforms, variants=(), cvmfs=False):
  p = {"name": name, "package": name, "platforms": platforms, "time": "02:00",
       "variants": list(variants), "cvmfs": cvmfs}
  return sch.create(conn, sch.check(p, community), "carol")["id"]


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

  def _steps(self, **more):
    steps = [{"name": "lcg", "schedule": self.lcg},
             {"name": "k4h", "schedule": self.k4h, "after": [{"step": "lcg", "when": "published"}]},
             {"name": "ship", "schedule": self.ship, "cells": ["el9 opt"],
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
    self.assertEqual(steps[0], {"name": "lcg", "schedule": self.lcg, "after": [],
                                "cells": ["el10 dbg", "el10 opt", "el9 dbg", "el9 opt"]})
    self.assertEqual(steps[2]["after"], [{"step": "k4h", "when": "cvmfs"}])
    self.assertEqual(chains.communities(self.conn, steps), ["key4hep", "lcg", "ship"])

  def test_every_cell_of_a_step_is_built_before_it(self):
    self._invalid(self._steps(s0={"cells": ["el9 opt"]}), "k4h: after lcg: el10 dbg, el10 opt, el9 dbg")
    chains.check(self.conn, self._steps(s0={"cells": ["el9 opt"]}, s1={"cells": ["el9 opt"]}))

  def test_bad_steps(self):
    self._invalid([], "1-32 steps")
    self._invalid(self._steps(s1={"name": "lcg"}), "'lcg' is already a step")
    self._invalid(self._steps(s1={"name": "a b"}), "name: 1-64")
    self._invalid(self._steps(s1={"schedule": 999}), "999 is not a schedule")
    self._invalid(self._steps(s1={"schedule": True}), "True is not a schedule")
    self._invalid(self._steps(s2={"cells": ["el10 opt"]}), "el10 opt not built by schedule 'ship'")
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
    self._invalid(self._steps(s1={"schedule": 2 ** 70}), "is not a schedule")
    self._invalid(self._steps(s1={"after": [{"step": "lcg", "when": "cvmfs"}]}),
                  "k4h: after lcg: cvmfs, but schedule 'LCG' does not publish to CVMFS")
    self._invalid(self._steps(s1={"after": [{"step": "lcg"}]}), "{step, when}")
    self._invalid(self._steps(s1={"extra": 1}), "an object with")
    self._invalid([{"name": "s%d" % i, "schedule": self.lcg} for i in range(33)], "1-32 steps")
    sch.delete(self.conn, self.ship, "carol")
    self._invalid(self._steps(), "is not a schedule")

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
    changed = self._steps(s2={"after": [{"step": "k4h", "when": "published"}]})
    ch = chains.save(self.conn, ch["id"], changed, "dave", based_on=1)
    self.assertEqual((ch["latest"]["version"], ch["latest"]["steps"], ch["latest"]["created_by"]),
                     (2, chains.check(self.conn, changed), "dave"))
    self.assertEqual(chains.version(self.conn, ch["id"], 1), one)
    with self.assertRaises(chains.Conflict):
      chains.save(self.conn, ch["id"], self._steps(), "dave", based_on=1)
    with self.assertRaises(chains.Invalid):
      chains.save(self.conn, ch["id"], changed, "dave", based_on=2)       # nothing changed
    with self.assertRaises(chains.Invalid):
      chains.save(self.conn, ch["id"], changed, "dave", based_on=True)
    self.assertIsNone(chains.save(self.conn, 999, [], "dave", based_on=1))      # no chain before bad steps
    self.assertIsNone(chains.version(self.conn, ch["id"], 3))
    with self.assertRaises(chains.Invalid):                         # checked when saved
      chains.save(self.conn, ch["id"], [{"name": "x"}], "dave", based_on=2)
    chains.delete(self.conn, ch["id"], "dave")
    self.assertIsNone(chains.save(self.conn, ch["id"], self._steps(), "dave", based_on=2))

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
    self.assertEqual(got, [("chain.created", "carol", acted_for),
                           ("chain.version_saved", "carol", acted_for),
                           ("chain.deleted", "carol", acted_for)])


if __name__ == "__main__":
  unittest.main()
