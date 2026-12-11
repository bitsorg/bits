# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""A chain's runs: started from its latest version, one at a time."""

import os
import shutil
import sqlite3
import tempfile
import unittest

from console_backend.orch import chain_runs, chains, db, events, schedules as sch
from test_orch_chains import _schedule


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
        {"name": "lcg", "schedule": self.lcg},
        {"name": "k4h", "schedule": self.k4h, "cells": ["el9 opt"],
         "after": [{"step": "lcg", "when": "succeeded"}]}], "carol")["id"]

  def _finish(self, rid):
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_runs SET state = 'finished' WHERE id = ?", (rid,))

  def test_a_run_waits_on_every_step_and_cell(self):
    run = chain_runs.start(self.conn, self.chain, "carol")
    self.assertEqual((run["version"], run["mode"], run["trigger"], run["state"]),
                     (1, "test", "manual", "running"))
    self.assertEqual([(s["step"], s["platform"], s["variant"], s["cell"], s["state"], s["schedule_id"])
                      for s in run["steps"]],
                     [("lcg", "el10", "opt", "el10 opt", "waiting", self.lcg),
                      ("lcg", "el9", "opt", "el9 opt", "waiting", self.lcg),
                      ("k4h", "el9", "opt", "el9 opt", "waiting", self.k4h)])
    e = events.since(self.conn, 0, subject="chain:%d" % self.chain)[-1]
    self.assertEqual((e["kind"], e["actor"]["id"], e["payload"]),
                     ("chain.run_started", "carol", {"run": run["id"], "version": 1, "mode": "test",
                                                     "trigger": "manual",
                                                     "for_communities": ["key4hep", "lcg"]}))

  def test_one_run_at_a_time(self):
    first = chain_runs.start(self.conn, self.chain, "carol")
    with self.assertRaises(chains.Invalid) as e:
      chain_runs.start(self.conn, self.chain, "carol")
    self.assertIn("run %d of this chain is still running" % first["id"], str(e.exception))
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
    sch.update(self.conn, self.k4h, sch.check(p, "key4hep"), "carol", s["revision"])
    with self.assertRaises(chains.Invalid) as e:
      chain_runs.start(self.conn, self.chain, "carol")
    self.assertIn("version 1 no longer holds: k4h: cells: el9 opt not built", str(e.exception))
    self.assertEqual(chain_runs.listing(self.conn, self.chain), [])

  def test_a_cell_name(self):
    self.assertEqual((chain_runs.cell("el9 opt"), chain_runs.cell("el9")), (("el9", "opt"), ("el9", "")))

  def test_what_cannot_start(self):
    for bad in (dict(mode="release"), dict(mode="x"), dict(trigger="time"), dict(trigger="cron")):
      with self.assertRaises(chains.Invalid, msg=bad):
        chain_runs.start(self.conn, self.chain, "carol", **bad)
    self.assertIsNone(chain_runs.start(self.conn, 999, "carol"))
    chains.delete(self.conn, self.chain, "carol")
    self.assertIsNone(chain_runs.start(self.conn, self.chain, "carol"))
    self.assertIsNone(chain_runs.get(self.conn, 999))


if __name__ == "__main__":
  unittest.main()
