# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The chains' API: overall admins, and a community's admins for its own jobs; a release is checked by the server."""

import json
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
import job_fixture


def _p(j):
  """What a PUT of job *j* takes back."""
  return {k: j[k] for k in ("name", "package", "version", "platforms", "variants", "defaults", "extra_repos", "set",
                            "publish", "certify", "cvmfs", "certify_groups")}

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
    self.lcg = self._schedule("LCG", "LCG", version="110", set={"release": "refs/tags/LCG-110"})
    self.k4h = self._schedule("Key4hep", "key4hep", version="1.0", set={"release": "refs/tags/v1.0"})
    self.steps = [{"name": "lcg", "job": self.lcg},
                  {"name": "k4h", "job": self.k4h, "after": [{"step": "lcg", "when": "succeeded"}]}]

  def _tag(self, url, name):
    self.tags.append(name)
    return "t" if name in TAGS else ""

  def _schedule(self, community, name, **more):
    p = dict({"name": name, "package": name, "platforms": ["x86_64-el9"], "time": "02:00",
              "publish": True, "certify": True}, **more)
    s = job_fixture.create(self.conn, p, community, "carol")
    approvals.grant_standing(self.conn, sch.subject(s["id"]), s["content_sha256"], s["certify_groups"],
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
    return [dict(st, job=own(self.conn, cid, st["job"])) for st in steps]

  def _fail(self, run):
    with db.transaction(self.conn):
      self.conn.execute("UPDATE chain_run_steps SET state = 'failed' WHERE run_id = ?", (run,))
      self.conn.execute("UPDATE chain_runs SET state = 'finished' WHERE id = ?", (run,))

  def test_a_community_s_admin_reads_another_s_pipeline_of_its_jobs(self):
    u = "/ops/chains/%d" % self._chain()["id"]                       # LCG, then key4hep
    cid = int(u.rsplit("/", 1)[1])
    for path in (u, u + "/versions/1", u + "/runs", u + "/activity", "/ops/events?subject=chain:%d" % cid):
      self.assertEqual(self._do("GET", path, user="alice").status_code, 200, path)     # lcg's admin reads it
    for path in ("/ops/events", "/ops/events?subject=job:%d" % self.lcg, "/ops/events?subject=chain:99"):
      self.assertIn(self._do("GET", path, user="alice").status_code, (403, 404), path)
    for method, path in (("PUT", u), ("DELETE", u), ("POST", u + "/jobs"), ("PUT", u + "/jobs/1"),
                         ("DELETE", u + "/jobs/1"), ("POST", u + "/jobs/1/take"), ("POST", u + "/jobs/1/keep"),
                         ("POST", u + "/schedules"), ("PUT", u + "/schedules/1"), ("DELETE", u + "/schedules/1"),
                         ("POST", u + "/runs"), ("POST", u + "/runs/1/rerun"), ("POST", u + "/runs/1/retry"),
                         ("POST", u + "/runs/1/mode"), ("POST", u + "/runs/1/stop")):
      r = self._do(method, path, {}, user="alice")
      self.assertEqual((r.status_code, "an overall admin changes it" in r.text), (403, True), path)
    for path in (u, "/ops/chains?community=lcg"):
      self.assertEqual(self._do("GET", path, user="dave").status_code, 403, path)      # no admin
    self.assertEqual(self._do("GET", "/ops/chains", user="alice").status_code, 403)    # not every community's
    got = self._ok("GET", "/ops/chains?community=lcg")["chains"]
    mine = self._do("GET", "/ops/chains?community=lcg", user="alice").json()["chains"]
    self.assertEqual(([c["may_change"] for c in got], [c["may_change"] for c in mine]), ([True], [False]))
    self.assertEqual(self._do("GET", "/ops/chains?community=atlas", user="alice").status_code, 403)
    self.assertEqual(self.client.get("/ops/chains").status_code, 401)
    for path in ("/ops/chains/%d" % 2 ** 64, "/ops/chains/%d" % 2 ** 63, "/ops/chains/1/runs/%d" % 2 ** 70,
                 "/ops/chains/-%d" % 2 ** 64, "/ops/chains/%d.0" % 2 ** 64, "/ops/chains/%d%%20" % 2 ** 64,
                 "/ops/chains/1_%d" % 2 ** 64, "/ops/events?after=%d" % 2 ** 64):
      self.assertEqual(self._do("GET", path).status_code, 404, path)     # nothing's id, not a 500
    from fastapi.testclient import TestClient
    served = TestClient(main.app, raise_server_exceptions=False)
    with mock.patch.object(main.orch_api.chains, "get", side_effect=OverflowError("a bug")):   # another
      r = served.get("/ops/chains/1", headers={"Authorization": "Bearer carol"})               # overflow
    self.assertEqual(r.status_code, 500)

  def test_a_community_s_admin_makes_pipelines_of_its_own_jobs(self):
    dev = self._schedule("LCG", "LCG dev", package="LCG", version="dev")
    steps = [{"name": "a", "job": self.lcg}, {"name": "b", "job": dev, "after": [{"step": "a", "when": "succeeded"}]}]
    r = self._do("POST", "/ops/chains", {"name": "Mixed", "steps": self.steps}, user="alice")
    self.assertEqual((r.status_code, "its own jobs only" in r.text or "that community's jobs only" in r.text),
                     (403, True))                                      # key4hep's job too
    big = [{"name": "a", "job": 2 ** 64}]
    self.assertEqual(self._do("POST", "/ops/chains", {"name": "Big", "steps": big}, user="alice").status_code, 403)
    ch = self._do("POST", "/ops/chains", {"name": "LCG only", "steps": steps}, user="alice").json()
    u = "/ops/chains/%d" % ch["id"]
    self.assertEqual((self._do("GET", u, user="alice").json()["may_change"],
                      [c["name"] for c in self._do("GET", "/ops/chains?community=lcg", user="alice").json()["chains"]
                       if c["may_change"]]), (True, ["LCG only"]))
    self.assertEqual(self._do("POST", u + "/jobs", {"from": self.k4h}, user="alice").status_code, 403)  # another's
    self.assertEqual(self._do("POST", u + "/jobs", {"from": 2 ** 64}, user="alice").status_code, 400)
    self.assertEqual(self._do("POST", u + "/schedules", {"kind": "nightly", "days": 1, "time": "03:00", "mode": "development"},
                              user="alice").status_code, 200)
    main.settings.orch_queue = True
    self.assertEqual(self._do("POST", u + "/runs", {}, user="alice").status_code, 200)
    j = self._do("GET", u, user="alice").json()["jobs"][0]
    body = {"schedule": "job:%d" % j["id"], "sha256": j["content_sha256"], "groups": j["certify_groups"],
            "runs": 5, "days": 30}
    with mock.patch.object(main.settings, "webauthn_configured", lambda: True), \
            mock.patch.object(main.credstore, "get", lambda user: []):        # no passkey: past the checks only
      r = self._do("POST", "/approvals/standing/request", body, user="alice")     # its job: hers to approve
      self.assertEqual((r.status_code, "passkey" in r.text), (400, True), r.text)
    self._ok("POST", u + "/jobs", {"from": self.k4h})                 # an overall admin adds key4hep's
    self.assertEqual([s["set_by"] for s in self._ok("GET", u)["schedules"]], ["carol"])
    self.assertEqual(self._do("PUT", u, {"steps": [], "based_on": 1}, user="alice").status_code, 403)  # no longer hers

  def test_a_pipeline_s_jobs_are_not_the_community_s(self):
    mine = own(self.conn, self._chain()["id"], self.lcg)
    self.assertEqual([j["id"] for j in self._ok("GET", "/ops/jobs")["jobs"]], [self.k4h, self.lcg])
    for method, path in (("PUT", ""), ("DELETE", ""), ("POST", "/pause"), ("POST", "/run"), ("POST", "/schedules")):
      r = self._do(method, "/ops/jobs/%d%s" % (mine, path), {"revision": 1})
      self.assertEqual(r.status_code, 404, path)
    self.assertEqual(self._do("POST", "/ops/jobs/%d/pause" % self.lcg).status_code, 200)    # the control

  def test_a_chain_its_versions_and_events(self):
    ch = self._chain()
    self.assertEqual((ch["for_communities"], ch["running"], ch["last_run"], ch["next_run_ms"], ch["schedules"]),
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
    self.assertEqual(([v["version"] for v in got["versions"]], got["for_communities"]), ([2, 1], ["lcg"]))  # before goals
    self.assertEqual(self._ok("GET", u + "/versions/1")["steps"][1]["name"], "k4h")
    g = {"LCG_110c": {"lcg": {"all": {"release": "LCG_110c"}, "release": {"release": "refs/tags/LCG_110d"}}}}
    v3 = self._ok("PUT", u, {"steps": self._own(ch["id"], self.steps[:1]), "based_on": 2, "goals": g})["latest"]
    self.assertEqual((v3["version"], v3["goals"]), (3, g))
    self.assertEqual(self._ok("GET", u + "/versions/3")["goals"], g)
    self.assertIn("for release only", self._do("PUT", u, {"steps": self._own(ch["id"], self.steps[:1]), "based_on": 3,
                                                          "goals": {"G": {"lcg": {"all": {"x": "refs/tags/y"}}}}}).text)
    self.assertEqual(self._do("GET", u + "/versions/4").status_code, 404)
    self.assertEqual([c["id"] for c in self._ok("GET", "/ops/chains")["chains"]], [ch["id"]])
    kinds = [e["kind"] for e in self._ok("GET", "/ops/events?subject=chain:%d" % ch["id"])["events"]]
    self.assertEqual(kinds, ["chain.created", "chain.job_copied", "chain.job_copied", "chain.version_saved",
                             "chain.version_saved", "chain.version_saved"])
    last = self._ok("GET", "/ops/events?subject=chain:%d&limit=2&newest=1" % ch["id"])["events"]
    self.assertEqual([e["payload"]["version"] for e in last], [2, 3])                # the last two, in order
    self.assertEqual(last[1]["payload"]["goals"], g)
    self.assertEqual(self._ok("DELETE", u), {"deleted": ch["id"]})
    for path in (u, u + "/runs", u + "/versions/1", u + "/activity"):
      self.assertEqual(self._do("GET", path).status_code, 404, path)
    self.assertEqual(self._do("DELETE", u).status_code, 404)

  def test_what_ran_on_its_hosts(self):
    u = "/ops/chains/%d/activity" % self._chain()["id"]
    now = db.now_ms()
    with db.transaction(self.conn):
      self.conn.execute("INSERT INTO kv (key, value) VALUES ('queue.hosts', ?)",
                        (json.dumps([{"name": "h1", "arch": "x86_64"}, {"name": "h2", "arch": "aarch64"}]),))
      self.conn.execute("INSERT INTO pipelines (id, is_build, outcome, package, community, first_seen_ms)"
                        " VALUES (7, 1, 'success', 'ROOT', 'LCG', 0)")
      self.conn.execute("INSERT INTO pipeline_phases (pipeline_id, job_id, host, segments, recorded_ms)"
                        " VALUES (7, 1, 'h1', ?, ?)", (json.dumps([["build", now - 9000, now - 5000]]), now - 5000))
    got = self._do("GET", u, user="alice").json()                    # the last day; lcg's admin
    self.assertEqual((got["hosts"], got["until"] - got["since"]), ([{"name": "h1", "arch": "x86_64", "gone": False, "busy": False, "offline": False,
                                                  "paused": False}], 86400000))
    self.assertEqual(got["bars"], [{"host": "h1", "start_ms": now - 9000, "end_ms": now - 5000,
                                    "outcome": "success", "mine": False}])
    self.assertEqual(self._ok("GET", u)["bars"][0]["package"], "ROOT")             # an overall admin's
    self.assertEqual(self._ok("GET", u + "?since=%d&until=%d" % (now - 4000, now))["bars"], [])
    for q in ("since=%d&until=%d" % (now - 7 * 86400000 - 1, now), "since=%d&until=%d" % (now, now),
              "since=-5", "until=-1"):
      self.assertEqual(self._do("GET", u + "?" + q).status_code, 400, q)
    self.assertEqual(self._do("GET", u + "?since=x").status_code, 422)
    self.assertEqual(self._do("GET", u, user="dave").status_code, 403)

  def test_its_schedules(self):
    u = "/ops/chains/%d" % self._chain()["id"]
    w = self._ok("POST", u + "/schedules", {"kind": "nightly", "days": schedules.EVERY_DAY, "time": "03:00",
                                            "mode": "release"})
    self.assertEqual((w["time"], w["mode"], w["set_by"]), ("03:00", "release", "carol"))
    self.assertGreater(self._ok("GET", u)["next_run_ms"], db.now_ms())
    for bad in ({"kind": "nightly", "days": 1, "time": "3", "mode": "development"}, {"kind": "publish", "days": 1,
                "time": "03:00", "mode": "development"}, {"kind": "ci", "watch": "y@main", "mode": "development"}):
      self.assertEqual(self._do("POST", u + "/schedules", bad).status_code, 400, bad)
    ci = self._ok("POST", u + "/schedules", {"kind": "ci", "watch": "https://x.org/y@main", "mode": "development"})
    watches.read(self.conn, every_s=0, get_head=lambda u, n: "a" * 40)
    got = {x["kind"]: x for x in self._ok("GET", u)["schedules"]}
    self.assertEqual([(h["repo"], h["sha"]) for h in got["ci"]["watching"]], [("https://x.org/y", "a" * 40)])
    w = self._ok("PUT", "%s/schedules/%d" % (u, w["id"]), {"kind": "nightly", "days": 1, "time": "04:00",
                                                           "mode": "development", "enabled": False})
    self.assertEqual((w["time"], w["next_run_ms"]), ("04:00", None))
    w = self._ok("PUT", "%s/schedules/%d" % (u, w["id"]), {"enabled": True})     # what it leaves out stays
    self.assertEqual((w["time"], w["days"], w["mode"], w["enabled"]), ("04:00", 1, "development", True))
    self.assertEqual(self._ok("PUT", "%s/schedules/%d" % (u, w["id"]), {"time": "05:00"})["enabled"], True)
    w = self._ok("PUT", "%s/schedules/%d" % (u, w["id"]), {"stage": "test"})     # the console's word, over its mode
    self.assertEqual((w["mode"], w["time"]), ("test", "05:00"))
    r = self._do("POST", u + "/schedules", {"kind": "ci", "watch": "https://x.org/y@main", "mode": "release"})
    self.assertEqual((r.status_code, "followed by its CI schedule" in r.text), (400, True))   # each commit once
    self.assertEqual(self._do("PUT", "%s/schedules/%d" % (u, w["id"]), {"kind": "ci", "watch": "https://x.org/y@main",
                                                                        "mode": "development"}).status_code, 400)   # its kind
    other = "/ops/chains/%d" % self._ok("POST", "/ops/chains", {"name": "Other", "steps": self.steps[:1]})["id"]
    self.assertEqual(self._do("DELETE", "%s/schedules/%d" % (other, ci["id"])).status_code, 404)   # not its own
    self.assertEqual(self._ok("DELETE", "%s/schedules/%d" % (u, ci["id"])), {"deleted": ci["id"]})
    self.assertEqual(self._do("POST", "/ops/chains/99/schedules", {"kind": "ci", "watch": "https://x.org/y@main",
                                                                   "mode": "development"}).status_code, 404)

  def test_its_jobs(self):
    cid = self._chain()["id"]
    u = "/ops/chains/%d" % cid
    mine = {j["derived_from"]: j for j in self._ok("GET", u)["jobs"]}
    self.assertEqual(({j["template"] for j in mine.values()}, sorted(mine)), ({None}, [self.lcg, self.k4h]))
    s = sch.get(self.conn, self.lcg)
    sch.update(self.conn, self.lcg, sch.check_job(dict(_p(s), platforms=["x86_64-el9", "aarch64-el9"]), "LCG"),
               "alice", s["revision"])
    j = {x["derived_from"]: x for x in self._ok("GET", u)["jobs"]}[self.lcg]
    self.assertEqual(j["template"]["changes"]["platforms"], [["x86_64-el9"], ["aarch64-el9", "x86_64-el9"]])
    j = self._ok("POST", "%s/jobs/%d/take" % (u, j["id"]))
    self.assertEqual((j["template"], j["platforms"]), (None, ["aarch64-el9", "x86_64-el9"]))
    self.assertEqual(self._do("POST", "%s/jobs/%d/keep" % (u, j["id"])).status_code, 409)       # nothing to keep
    j = self._ok("PUT", "%s/jobs/%d" % (u, j["id"]), dict(_p(j), version="111", revision=j["revision"]))
    self.assertEqual((j["version"], j["chain_id"], j["schedules"]), ("111", cid, []))
    self.assertEqual(self._do("DELETE", "%s/jobs/%d" % (u, j["id"])).status_code, 409)          # a step builds it
    other = "/ops/chains/%d" % self._ok("POST", "/ops/chains", {"name": "Other", "steps": self.steps[:1]})["id"]
    for method, path, body in (("PUT", "/jobs/%d" % j["id"], dict(_p(j), revision=j["revision"])),
                               ("POST", "/jobs/%d/take" % j["id"], None), ("POST", "/jobs/%d/keep" % j["id"], None),
                               ("DELETE", "/jobs/%d" % j["id"], None)):
      self.assertEqual(self._do(method, other + path, body).status_code, 404, path)          # not its job
    self.assertEqual(self._do("POST", u + "/jobs", {"from": self.k4h}).status_code, 400)       # it has it
    ship = self._schedule("SHiP", "ship")
    copy = self._ok("POST", u + "/jobs", {"from": ship})
    self.assertEqual((copy["derived_from"], copy["community"]), (ship, "ship"))
    for bad, code in (("1", 400), (j["id"], 404), (999, 404)):
      self.assertEqual(self._do("POST", u + "/jobs", {"from": bad}).status_code, code, bad)
    self.assertEqual(self._do("PUT", "/ops/chains/99/jobs/%d" % copy["id"], dict(_p(copy), revision=1)).status_code,
                     404)
    self.assertEqual(self._ok("DELETE", "%s/jobs/%d" % (u, copy["id"])), {"deleted": copy["id"]})
    got = [(e["kind"], e["payload"].get("job")) for e in self._ok("GET", "/ops/events?subject=chain:%d" % cid)["events"]
           if e["kind"].startswith(("job.", "chain.job"))]
    self.assertEqual(got[-4:], [("chain.job_template_taken", j["id"]), ("job.updated", j["id"]),
                                ("chain.job_copied", copy["id"]), ("job.deleted", copy["id"])])   # the pipeline's
    body = {"schedule": "job:%d" % j["id"], "sha256": j["content_sha256"], "groups": j["certify_groups"],
            "runs": 5, "days": 30}
    with mock.patch.object(main.settings, "webauthn_configured", lambda: True):
      r = self._do("POST", "/approvals/standing/request", body, user="alice")    # lcg's admin: not enough
      self.assertEqual(r.status_code, 403, r.text)
      r = self._do("POST", "/approvals/standing/request", body)                 # an overall admin's
      self.assertEqual((r.status_code, "passkey" in r.text), (400, True), r.text)   # past the checks
    v = self._ok("GET", u)["latest"]
    self._ok("PUT", u, {"steps": v["steps"], "based_on": v["version"],
                        "goals": {"G": {"lcg": {"release": {"release": "refs/tags/LCG-111", "x": "1"}}}}})
    built = sch.with_set(sch.get(self.conn, j["id"]), {"release": "refs/tags/LCG-111", "x": "1"})
    shown = [x for x in self._ok("GET", u)["jobs"] if x["id"] == j["id"]][0]["goals"]
    self.assertEqual(shown, {"G": {"set": built["set"], "content_sha256": built["content_sha256"], "approval": None}})
    approvals.grant_standing(self.conn, sch.subject(j["id"]), built["content_sha256"], j["certify_groups"],
                             "alice", 3, 30, {"id": "x"}, b"\0" * 16)
    shown = [x for x in self._ok("GET", u)["jobs"] if x["id"] == j["id"]][0]["goals"]
    self.assertEqual(shown["G"]["approval"]["runs_left"], 3)
    with mock.patch.object(main.settings, "webauthn_configured", lambda: True):
      r = self._do("POST", "/approvals/standing/request", dict(body, goal="G"))  # the job as it is: not the goal's
      self.assertEqual(r.status_code, 409, r.text)
      r = self._do("POST", "/approvals/standing/request", dict(body, goal="G", sha256=built["content_sha256"]))
      self.assertEqual((r.status_code, "passkey" in r.text), (400, True), r.text)   # past the checks
      r = self._do("POST", "/approvals/standing/request", dict(body, goal="nope", sha256=built["content_sha256"]))
      self.assertEqual(r.status_code, 404, r.text)

  def test_a_test_run(self):
    u = "/ops/chains/%d" % self._chain()["id"]
    main.settings.orch_queue = False
    self.assertEqual(self._do("POST", u + "/runs", {}).status_code, 503)
    main.settings.orch_queue = True
    self.assertIn("'nope' is not a goal of version 1", self._do("POST", u + "/runs", {"goal": "nope"}).text)
    for bad in ([], {}, 1):
      self.assertEqual(self._do("POST", u + "/runs", {"goal": bad, "mode": "release"}).status_code, 400, bad)
    run = self._ok("POST", u + "/runs", {})
    self.assertEqual((run["mode"], run["started_by"], run["trigger"], run["for_communities"]),
                     ("development", "carol", "manual", ["key4hep", "lcg"]))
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
    self.assertIn("key4hep (key4hep): no tag v1.0 in https://github.com/x/Key4hep.bits", r.json()["detail"])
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
    more = self._schedule("LCG", "LCG2", version="110", set={"release": "refs/tags/LCG-110"})
    cid = self._ok("POST", "/ops/chains", {"name": "More", "steps": self.steps + [
        {"name": "lcg2", "job": more}]})["id"]
    approve_own(self.conn, cid)
    return cid

  def test_a_running_run_s_mode_changed(self):
    u = "/ops/chains/%d" % self._chain()["id"]
    run = self._ok("POST", u + "/runs", {})["id"]
    m = u + "/runs/%d/mode" % run
    self.assertIn("stage: one of", self._do("POST", m, {"mode": "x"}).text)
    self.assertIn("stage and mode differ", self._do("POST", m, {"mode": "test", "stage": "release"}).text)
    self.assertEqual(self._do("POST", m, {"mode": "test", "overwrite": "yes"}).status_code, 400)
    self.assertEqual(self._do("POST", u + "/runs/99/mode", {"mode": "test"}).status_code, 404)
    self.assertEqual(self._ok("POST", m, {"stage": "test"})["mode"], "test")      # the console's word
    TAGS.discard("LCG-110")
    self.addCleanup(TAGS.add, "LCG-110")
    r = self._do("POST", m, {"mode": "release", "checked": {str(self.lcg): "x"}})  # never the client's
    self.assertEqual(r.status_code, 409)
    self.assertIn("no tag LCG-110", r.text)
    TAGS.add("LCG-110")
    got = self._ok("POST", m, {"mode": "release", "overwrite": True})
    self.assertEqual((got["mode"], got["overwrite"]), ("release", True))
    self._fail(run)
    self.assertIn("the run has finished", self._do("POST", m, {"mode": "test"}).text)

  def test_a_run_again_in_another_stage(self):
    u = "/ops/chains/%d" % self._chain()["id"]
    run = self._ok("POST", u + "/runs", {})["id"]                                   # development
    self._fail(run)
    again = self._ok("POST", u + "/runs/%d/rerun" % run, {"stage": "test"})
    self.assertEqual(again["goal"], "")
    self.assertEqual((again["rerun_of"], again["mode"], again["version"]), (run, "test", 1))
    self._fail(again["id"])
    self.assertIn("stage: one of", self._do("POST", u + "/runs/%d/rerun" % run, {"stage": "x"}).text)
    self.assertIn("not a goal", self._do("POST", u + "/runs/%d/rerun" % run, {"goal": "nope"}).text)
    TAGS.discard("LCG-110")
    self.addCleanup(TAGS.add, "LCG-110")
    r = self._do("POST", u + "/runs/%d/rerun" % run, {"stage": "release"})       # checked as a release
    self.assertEqual(r.status_code, 409)
    self.assertIn("no tag LCG-110", r.text)
    TAGS.add("LCG-110")
    self.assertEqual(self._ok("POST", u + "/runs/%d/rerun" % run, {"stage": "release"})["mode"], "release")

  def test_stop(self):
    u = "/ops/chains/%d" % self._chain()["id"]
    run = self._ok("POST", u + "/runs", {})["id"]
    out = self._ok("POST", u + "/runs/%d/stop" % run, {})
    self.assertEqual(out["running"], [])
    self.assertIn("stopped", {s["state"] for s in out["run"]["steps"]})
    self.assertEqual(self._do("POST", u + "/runs/99/stop", {}).status_code, 404)
    self._fail(run)
    self.assertIn("has finished", self._do("POST", u + "/runs/%d/stop" % run, {}).text)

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
