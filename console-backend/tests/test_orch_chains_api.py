# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The chains' API: overall admins only; a release is checked by the server."""

import os
import shutil
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from console_backend import config, main
from console_backend.orch import approvals, chains, db, kinds, jobs as sch, schedules, watches
from bearer_sessions import BearerSessions
from test_orch_chains import approve_own, own
from test_orch_nightlies import COMMUNITY, Reader

TAGS = {"LCG-110", "v1.0"}


class ChainsApiTest(unittest.TestCase):

  def setUp(self):
    self.addCleanup(setattr, main, "settings", main.settings)
    d = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, d, True)
    self.path = path = os.path.join(d, "orch.db")
    self.conn = db.connect(path)
    db.migrate(self.conn)
    self.addCleanup(self.conn.close)
    main.settings = config.Settings(env={
        "GITLAB_API_URL": "https://gl/api/v4", "BITS_ORCH_DB": path, "BITS_ORCH_QUEUE": "1",
        "BITS_ADMINS_POLICY": "lcg @alice\n* @carol"})
    self.reader = Reader()
    for c in ("LCG", "Key4hep"):
      self.reader.files["communities/%s/ui-config.yaml" % c] = (
          COMMUNITY.replace("LCG", c) + "group_recipes: https://github.com/x/%s.bits\n" % c)
    self.tags = []
    for p in (mock.patch.object(main, "sessions", BearerSessions()),
              mock.patch.object(schedules, "time_zone", lambda: ZoneInfo("Europe/Zurich")),
              mock.patch("console_backend.orch.kinds.Deps.reader", lambda _: self.reader),
              mock.patch.object(watches, "tag", self._tag), mock.patch.object(watches, "head", lambda u, n: "")):
      p.start()
      self.addCleanup(p.stop)
    self.client = TestClient(main.app)
    self.lcg = self._schedule("LCG", "LCG", version="110")
    self.k4h = self._schedule("Key4hep", "key4hep", version="1.0")
    self.steps = [{"name": "lcg", "schedule": self.lcg},
                  {"name": "k4h", "schedule": self.k4h, "after": [{"step": "lcg", "when": "succeeded"}]}]

  def _tag(self, url, name):
    self.tags.append(name)
    return "t" if name in TAGS else ""

  def _schedule(self, community, name, **more):
    p = dict({"name": name, "package": name, "platforms": ["x86_64-el9"], "time": "02:00",
              "publish": True, "certify": True}, **more)
    s = sch.create(self.conn, sch.check(p, community), "carol")
    approvals.grant_standing(self.conn, "schedule:%d" % s["id"], s["content_sha256"], s["certify_groups"],
                             "alice", 9, 30, {"id": "x"}, b"\0" * 16)
    return s["id"]

  def _do(self, method, path, body=None, user="carol"):
    return self.client.request(method, path, json=body, headers={"Authorization": "Bearer " + user})

  def _ok(self, method, path, body=None):
    r = self._do(method, path, body)
    self.assertEqual(r.status_code, 200, r.text)
    return r.json()

  def _chain(self):
    ch = self._ok("POST", "/ops/chains", {"name": "Upgrade", "steps": self.steps})
    approve_own(self.conn, ch["id"])
    return ch

  def _own(self, cid, steps):
    """*steps* naming pipeline *cid*'s copies of the community jobs."""
    return [dict(st, schedule=own(self.conn, cid, st["schedule"])) for st in steps]

  def _fail(self, run):
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_run_steps SET state = 'failed' WHERE run_id = ?", (run,))
      self.conn.execute("UPDATE chain_runs SET state = 'finished' WHERE id = ?", (run,))

  def test_overall_admins_only(self):
    u = "/ops/chains/%d" % self._chain()["id"]
    for method, path in (("GET", "/ops/chains"), ("POST", "/ops/chains"), ("GET", u), ("PUT", u), ("DELETE", u),
                         ("GET", u + "/versions/1"), ("PUT", u + "/time"), ("PUT", u + "/watch"),
                         ("GET", u + "/runs"), ("POST", u + "/runs"), ("GET", u + "/runs/1"),
                         ("POST", u + "/runs/1/rerun"), ("POST", u + "/runs/1/retry")):
      self.assertEqual(self._do(method, path, {}, user="alice").status_code, 403, path)
    self.assertEqual(self.client.get("/ops/chains").status_code, 401)

  def test_a_pipeline_s_jobs_are_not_the_community_s(self):
    mine = own(self.conn, self._chain()["id"], self.lcg)
    self.assertEqual([s["id"] for s in self._ok("GET", "/ops/schedules")["schedules"]], [self.k4h, self.lcg])
    for method, path in (("PUT", ""), ("DELETE", ""), ("POST", "/pause"), ("POST", "/run")):
      r = self._do(method, "/ops/schedules/%d%s" % (mine, path), {"revision": 1})
      self.assertEqual(r.status_code, 404, path)
    self.assertEqual(self._do("POST", "/ops/schedules/%d/pause" % self.lcg).status_code, 200)    # the control

  def test_a_chain_its_versions_and_events(self):
    ch = self._chain()
    self.assertEqual((ch["for_communities"], ch["running"], ch["last_run"], ch["next_run_ms"], ch["watching"]),
                     (["key4hep", "lcg"], None, None, None, []))
    self.assertNotIn("deleted_ms", ch)
    u = "/ops/chains/%d" % ch["id"]
    self.assertEqual(self._do("POST", "/ops/chains", {"name": "Upgrade", "steps": self.steps}).status_code, 400)
    self.assertEqual(self._do("PUT", u, {"steps": self.steps[:1], "based_on": 1}).status_code, 400)   # not its own
    self.assertEqual(self._do("PUT", u, {"steps": self._own(ch["id"], self.steps[:1]), "based_on": 1}).status_code,
                     200)
    self.assertEqual(self._do("PUT", u, {"steps": self._own(ch["id"], self.steps), "based_on": 1}).status_code, 409)
    self.assertEqual(self._do("PUT", u, {"steps": [], "based_on": 2}).status_code, 400)
    got = self._ok("GET", u)
    self.assertEqual(([v["version"] for v in got["versions"]], got["for_communities"]), ([2, 1], ["lcg"]))
    self.assertEqual(self._ok("GET", u + "/versions/1")["steps"][1]["name"], "k4h")
    self.assertEqual(self._do("GET", u + "/versions/3").status_code, 404)
    self.assertEqual([c["id"] for c in self._ok("GET", "/ops/chains")["chains"]], [ch["id"]])
    kinds = [e["kind"] for e in self._ok("GET", "/ops/events?subject=chain:%d" % ch["id"])["events"]]
    self.assertEqual(kinds, ["chain.created", "chain.job_copied", "chain.job_copied", "chain.version_saved",
                             "chain.version_saved"])
    last = self._ok("GET", "/ops/events?subject=chain:%d&limit=2&newest=1" % ch["id"])["events"]
    self.assertEqual([e["payload"]["version"] for e in last], [1, 2])                # the last two, in order
    self.assertEqual(self._ok("DELETE", u), {"deleted": ch["id"]})
    for path in (u, u + "/runs", u + "/versions/1"):
      self.assertEqual(self._do("GET", path).status_code, 404, path)
    self.assertEqual(self._do("DELETE", u).status_code, 404)

  def test_its_time_and_the_branches_it_follows(self):
    u = "/ops/chains/%d" % self._chain()["id"]
    ch = self._ok("PUT", u + "/time", {"days": sch.EVERY_DAY, "time": "03:00", "mode": "release"})
    self.assertEqual((ch["time"], ch["mode"], ch["time_by"]), ("03:00", "release", "carol"))
    self.assertGreater(ch["next_run_ms"], db.now_ms())
    self.assertEqual(self._do("PUT", u + "/time", {"days": 1, "time": "3"}).status_code, 400)
    ch = self._ok("PUT", u + "/watch", {"watch": "https://x.org/y@main", "mode": "test"})
    self.assertEqual((ch["watch"], ch["watch_by"]), ("https://x.org/y@main", "carol"))
    watches.read(self.conn, every_s=0, get_head=lambda u, n: "a" * 40)
    self.assertEqual([(w["repo"], w["sha"]) for w in self._ok("GET", u)["watching"]], [("https://x.org/y", "a" * 40)])
    self.assertEqual(self._do("PUT", u + "/watch", {"watch": "y@main", "mode": "test"}).status_code, 400)
    self.assertEqual(self._do("PUT", "/ops/chains/99/watch", {"watch": "", "mode": "test"}).status_code, 404)

  def test_a_test_run(self):
    u = "/ops/chains/%d" % self._chain()["id"]
    main.settings.orch_queue = False
    self.assertEqual(self._do("POST", u + "/runs", {}).status_code, 503)
    main.settings.orch_queue = True
    run = self._ok("POST", u + "/runs", {})
    self.assertEqual((run["mode"], run["started_by"], run["trigger"], run["for_communities"]),
                     ("test", "carol", "manual", ["key4hep", "lcg"]))
    self.assertEqual(self._do("POST", u + "/runs", {}).status_code, 409)            # one at a time
    got = self._ok("GET", u)
    self.assertEqual((got["running"], got["last_run"]["id"], got["last_run"]["state"]), (run["id"], run["id"], "running"))
    self.assertEqual({s["pipeline_id"] for s in run["steps"]}, {None})                 # not fired yet
    self.assertEqual([r["id"] for r in self._ok("GET", u + "/runs")["runs"]], [run["id"]])
    self.assertEqual(len(self._ok("GET", u + "/runs/%d" % run["id"])["steps"]), 2)
    other = self._ok("POST", "/ops/chains", {"name": "Other", "steps": self.steps[:1]})["id"]
    self.assertEqual(self._do("GET", "/ops/chains/%d/runs/%d" % (other, run["id"])).status_code, 404)
    self.assertIn("true only for a release", self._do("POST", u + "/runs", {"overwrite": True}).text)
    self.assertEqual(self._do("POST", u + "/runs", {"overwrite": "yes"}).status_code, 400)
    self.assertEqual(self._do("POST", "/ops/chains/99/runs", {}).status_code, 404)
    self.assertEqual(self.tags, [])                                                 # a test reads no tags
    self.assertIn("still running", self._do("DELETE", u).text)
    self.assertEqual(self._do("DELETE", u).status_code, 409)
    self._fail(run["id"])
    self._ok("DELETE", u)
    self.assertEqual(self._do("GET", u + "/runs/%d" % run["id"]).status_code, 404)

  def test_a_release_is_checked_by_the_server(self):
    u = "/ops/chains/%d" % self._chain()["id"]
    TAGS.discard("v1.0")
    self.addCleanup(TAGS.add, "v1.0")
    fake = {str(self.lcg): "x", str(self.k4h): "x"}                                # never the client's
    r = self._do("POST", u + "/runs", {"mode": "release", "checked": fake})
    self.assertEqual(r.status_code, 409)
    self.assertIn("no tag key4hep-1.0 or v1.0 or 1.0 in https://github.com/x/Key4hep.bits", r.json()["detail"])
    self.assertEqual(self._ok("GET", u + "/runs")["runs"], [])
    TAGS.add("v1.0")
    run = self._ok("POST", u + "/runs", {"mode": "release", "overwrite": True})
    self.assertEqual((run["mode"], run["overwrite"]), ("release", True))

  def test_a_release_starts_the_version_checked(self):
    cid = self._chain()["id"]
    mine = self._own(cid, self.steps[:1])

    def tag(url, name):                                                            # saved meanwhile
      conn = db.connect(self.path)
      if chains.versions(conn, cid)[0]["version"] == 1:
        chains.save(conn, cid, mine, "frank", 1)
      conn.close()
      return "t"
    with mock.patch.object(watches, "tag", tag):
      run = self._ok("POST", "/ops/chains/%d/runs" % cid, {"mode": "release"})
    self.assertEqual((run["version"], len(run["steps"])), (1, 2))

  def test_a_release_when_the_configuration_cannot_be_read(self):
    u = "/ops/chains/%d/runs" % self._schedule_more()
    read = []

    class Down:
      def file_raw(self, path, ref, max_bytes=None):
        read.append(path)
        raise OSError("GitLab is down")
    with mock.patch("console_backend.orch.kinds.Deps.reader", lambda _: Down()):
      r = self._do("POST", u, {"mode": "release"})
    self.assertEqual(r.status_code, 503)
    self.assertIn("GitLab is down", r.text)
    self.assertEqual(len(read), len(set(read)))                                     # each read once
    with mock.patch("console_backend.orch.kinds.Deps.reader", mock.Mock(side_effect=kinds.NotConfigured("no"))):
      self.assertEqual(self._do("POST", u, {"mode": "release"}).status_code, 503)

  def _schedule_more(self):
    """A chain of two LCG schedules and key4hep's."""
    more = self._schedule("LCG", "LCG2", version="110")
    cid = self._ok("POST", "/ops/chains", {"name": "More", "steps": self.steps + [
        {"name": "lcg2", "schedule": more}]})["id"]
    approve_own(self.conn, cid)
    return cid

  def test_rerun_and_retry(self):
    u = "/ops/chains/%d" % self._chain()["id"]
    run = self._ok("POST", u + "/runs", {"mode": "release"})["id"]
    self.assertIn("nothing failed", self._do("POST", u + "/runs/%d/retry" % run, {}).text)
    self._fail(run)
    self.assertEqual(self._do("POST", u + "/runs/%d/retry" % run, {"cells": ["nope"]}).status_code, 400)
    TAGS.discard("LCG-110")
    self.assertIn("no tag LCG-110", self._do("POST", u + "/runs/%d/retry" % run, {}).text)
    TAGS.add("LCG-110")
    self.tags.clear()
    again = self._ok("POST", u + "/runs/%d/retry" % run, {"cells": ["x86_64-el9"]})
    self.assertEqual((again["id"], [s["attempt"] for s in again["steps"]]), (run, [1, 2, 1, 2]))
    self.assertIn("LCG-110", self.tags)                                             # checked again
    self._fail(run)
    TAGS.discard("LCG-110")
    self.addCleanup(TAGS.add, "LCG-110")
    self.assertEqual(self._do("POST", u + "/runs/%d/rerun" % run, {"overwrite": True}).status_code, 409)
    TAGS.add("LCG-110")
    new = self._ok("POST", u + "/runs/%d/rerun" % run, {"overwrite": True})
    self.assertEqual((new["rerun_of"], new["mode"], new["overwrite"]), (run, "release", True))
    self.assertEqual(self._do("POST", u + "/runs/99/rerun", {}).status_code, 404)


if __name__ == "__main__":
  unittest.main()
