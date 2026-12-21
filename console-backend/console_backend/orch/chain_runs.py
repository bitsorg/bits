# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""A chain's runs of one version, development (build and report), test (build, and
test each step's package, also when reused) or release (jobs that
publish under a standing approval and build tags), a row per step and cell. A chain
has at most one running run; starting one checks its version again."""

import datetime as dt
import hashlib
import json
import logging
import time

from . import approvals, build_queue, chains, db, events, failures, jobs, nightlies, phases, reconcile, schedules, watches

log = logging.getLogger("bits_orchestrator.chains")

MODES = schedules.MODES
TRIGGERS = ("manual", "time", "watch")
RUNNING, FINISHED = "running", "finished"                   # a run's states
WAITING, FIRED, NOT_RUN, STOPPED = "waiting", "fired", "not_run", "stopped"
SKIPPED = "skipped"                                           # its step does not run in the run's stage
DONE = ("passed", "failed", NOT_RUN, STOPPED, SKIPPED)       # a row's last states, for the chain
PASS_S = 120                       # starting releases by time or watch reads tags this long a pass
_FROM_RUN = {"queued": FIRED, "running": "running", "passed": "passed", "failed": "failed",
             "not_run": NOT_RUN}                             # a fired row's, from its schedule run


def cell(key):
  """(platform, variant) of a cell's name (jobs.cell_key): platforms have no space."""
  platform, _, variant = key.partition(" ")
  return platform, variant


def _who(s):
  return "%s (%s)" % (s["name"], s["community"])


def _builds(steps):
  """{job id: how many builds the steps make of it}."""
  n = {}
  for st in steps:
    n[st["job"]] = n.get(st["job"], 0) + len(st["cells"])
  return n


def _approved(conn, s, n, overwrite):
  """Why job *s* cannot publish *n* builds now, or ''."""
  if not jobs.publishes(s):
    return "%s does not publish (its publishing is off)" % _who(s)
  if overwrite and s["publish_path"] == "staged":
    return "%s publishes on the staged path, which cannot replace" % _who(s)
  a = approvals.standing_in_force(conn, jobs.subject(s["id"]), s["content_sha256"])
  if not a or not set(s["certify_groups"]) <= set(a["groups"]):
    return "%s has no standing approval in force for its groups" % _who(s)
  if a["runs_left"] < n:
    return "%s: its standing approval has %d runs left, the workflow builds it %d times" % (
        _who(s), a["runs_left"], n)
  return ""


def _tagged(s, group_recipes, get_tag, get_head):
  """Why job *s* (as a release builds it: with its goal's variables) does not build from
  tags, or ''. release=refs/tags/X: X a tag of its community's recipes (bits then takes
  lcg.bits at X too, and fails without it); its extra recipe repositories at tags."""
  rel = s["set"].get("release", "")
  if jobs.RELEASE_ARG.search(s["extra_build_args"]):
    return "%s: its extra build arguments give release= too: it goes in its set" % _who(s)
  if not rel.startswith(chains.TAG):
    return "%s: a release builds release=refs/tags/<tag> (its goal's or its own variable), not %s" % (
        _who(s), "release=" + rel if rel else "without release")
  tag = rel[len(chains.TAG):]
  try:
    url = group_recipes(s)
  except Exception as e:                       # anything: the other jobs are checked
    return "%s: cannot read its community's group_recipes: %s" % (_who(s), str(e)[:200])
  if not url:
    return "%s: its community has no group_recipes" % _who(s)
  try:
    if not get_tag(url, tag):
      return "%s: no tag %s in %s" % (_who(s), tag, url)
    for r in filter(None, s["extra_repos"].split(";")):
      repo, at, ref = r.rpartition("@")
      if not at:
        return "%s: extra repository %s has no tag (its default branch)" % (_who(s), r)
      if not get_tag(repo, ref):
        return "%s: %s is not a tag of %s" % (_who(s), ref, repo)
      if get_head(repo, ref):
        return "%s: %s is a branch of %s as well as a tag" % (_who(s), ref, repo)
  except watches.WatchError as e:
    return "%s: cannot read the tags: %s" % (_who(s), e)
  return ""


def _memo(f):
  """*f*(url, name), each read once per check; a repository that failed fails again."""
  seen, failed = {}, {}

  def read(url, name):
    if url in failed:
      raise failed[url]
    if (url, name) not in seen:
      try:
        seen[url, name] = f(url, name)
      except watches.WatchError as e:
        failed[url] = e
        raise
    return seen[url, name]
  return read


def _version(conn, cid, n=None):
  """Version *n* (None: the latest) of a chain not deleted, or None."""
  return chains.version(conn, cid, n) if chains.get(conn, cid) else None


def _per_job(steps, job_of):
  """{job id: [its job as job_of(step) gives it, builds]} of *steps*, and why not, when
  two steps build one job differently (their goal's variables)."""
  out, why = {}, []
  for st in steps:
    s, n = job_of(st), len(st["cells"])
    if st["job"] in out:
      o = out[st["job"]]
      if s and o[0] and s["content_sha256"] != o[0]["content_sha256"]:
        why.append("%s: steps build it with other variables of their goal" % _who(s))
      o[1] += n
    else:
      out[st["job"]] = [s, n]
  return out, why


def release_check(conn, cid, group_recipes, overwrite=False, get_tag=None, get_head=None, version=None,
                  steps=None, goal=""):
  """(why the chain's *version* (None: latest), or those of its *steps*, cannot run as a
  release: [str], {job id: content sha256}) for start, rerun or retry in the same
  request. Reads tags: outside a transaction. *group_recipes*: a job's repository URL."""
  v = _version(conn, cid, version)
  if v is None:
    return ["no such workflow or version"], {}
  get_tag, get_head = _memo(get_tag or watches.tag), _memo(get_head or watches.head)
  problems, checked = [], {}
  steps = [st for st in (steps if steps is not None else v["steps"]) if chains.runs_in(st, "release")]
  per, problems = _per_job(steps, lambda st: _in_run(jobs.get(conn, st["job"]), v, goal, st["name"], "release"))
  for sid, (s, n) in sorted(per.items()):
    if s is None:
      problems.append("job %d is gone" % sid)
      continue
    # A test package's job (builds only) needs no approval, but the tag: its recipes must be
    # the release's, or it rebuilds and tests another stack.
    why = _tagged(s, group_recipes, get_tag, get_head) or ("" if jobs.builds_only(s) else _approved(conn, s, n, overwrite))
    if why:
      problems.append(why)
    else:
      checked[sid] = s["content_sha256"]
  return problems, checked


def _holds(conn, steps, job_of, checked, overwrite):
  """Invalid unless the release_check of *checked* still holds for these *steps*,
  their jobs as job_of(step) gives them now (with the run's goal, for a release)."""
  per, why = _per_job(steps, job_of)
  if why:
    raise chains.Invalid(why[0])
  for sid, (s, n) in sorted(per.items()):
    if sid not in (checked or {}):
      raise chains.Invalid("%s was not checked for release: check again" % _who(s))
    if checked[sid] != s["content_sha256"]:
      raise chains.Invalid("%s changed since it was checked for release" % _who(s))
    why = "" if jobs.builds_only(s) else _approved(conn, s, n, overwrite)
    if why:
      raise chains.Invalid(why)


def _in_run(s, v, goal, step, mode):
  """Job *s* as step *step* of a run of version *v* with *goal* in stage *mode* builds it:
  with the goal's variables for it (jobs.with_set)."""
  return jobs.with_set(s, chains.goal_set(v, goal, step, mode)) if s is not None else None


def released_as(conn, s, goal, v=None):
  """Workflow job *s* as a release of its workflow's latest version (*v*, read when not
  given) with *goal* builds it (what its approval covers), or None: no such goal, or its
  steps differ."""
  v = v or (chains.version(conn, s["chain_id"]) if s.get("chain_id") else None)
  if v is None or (goal and goal not in v["goals"]):
    return None
  steps = [st for st in v["steps"] if st["job"] == s["id"] and chains.runs_in(st, "release")]
  per, why = _per_job(steps, lambda st: _in_run(s, v, goal, st["name"], "release"))
  return None if why else (per[s["id"]][0] if per else s)


def _checked_now(conn, v):
  """{job id: job} of version *v*, which must still hold."""
  try:
    chains.check(conn, v["steps"], v["chain_id"])   # a job may have changed since
  except chains.Invalid as e:
    raise chains.Invalid("version %d no longer holds: %s" % (v["version"], e))
  return {sid: jobs.get(conn, sid) for sid in _builds(v["steps"])}


def running(conn, cid):
  """The id of the chain's running run, or None."""
  r = conn.execute("SELECT id FROM chain_runs WHERE chain_id = ? AND state = ?", (int(cid), RUNNING)).fetchone()
  return r["id"] if r else None


def _not_busy(conn, cid):
  busy = running(conn, cid)
  if busy:
    raise chains.Busy("run %d of this workflow is still running" % busy)


def _add_row(conn, rid, step, key, s, attempt, user, now):
  # Firing a release step holds it to this content of its job.
  conn.execute("INSERT INTO chain_run_steps (run_id, step, platform, variant, attempt, state, job_id,"
               " job_revision, job_sha256, requested_by, created_ms, updated_ms)"
               " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (rid, step) + cell(key) + (attempt, WAITING, s["id"], s["revision"], s["content_sha256"], user,
                                          now, now))


def start(conn, cid, user, mode="development", trigger="manual", overwrite=False, checked=None, version=None,
          rerun_of=None, actor=None, claim=None, heads="", only=None, goal=""):
  """A new run of the chain's *version* (None: latest), every step and cell waiting;
  None when there is no such chain or version, Invalid when it cannot run now.
  *checked*: release_check's, never a client's; *overwrite* (release only); *claim*:
  a start by time or watch takes its trigger once (_Claim); *heads*: what it started on;
  *only*: jobs.only_of; *goal*: one of the version's goals ('' none)."""
  if mode not in MODES:
    raise chains.Invalid("stage: one of %s" % ", ".join(MODES))
  if trigger not in TRIGGERS:
    raise chains.Invalid("trigger: one of %s" % ", ".join(TRIGGERS))
  if not isinstance(overwrite, bool) or (overwrite and mode != "release"):
    raise chains.Invalid("overwrite: true or false, true only for a release")
  if not isinstance(goal, str):
    raise chains.Invalid("goal: a goal's name, or none")
  now = db.now_ms()
  with db.transaction(conn):
    v = _version(conn, cid, version)
    if v is None:
      return None
    if goal and goal not in v["goals"]:
      raise chains.Invalid("goal: %r is not a goal of version %d" % (goal, v["version"]))
    jobs.only_of(conn, cid, only)
    if claim and not (claim.free(conn) and claim.take(conn)):
      return None                                # its trigger changed meanwhile
    _not_busy(conn, cid)
    found = _checked_now(conn, v)
    if mode == "release":                        # what release_check saw, still so
      _holds(conn, [st for st in v["steps"] if chains.runs_in(st, "release")],
             lambda st: _in_run(found[st["job"]], v, goal, st["name"], "release"), checked, overwrite)
    rid = conn.execute("INSERT INTO chain_runs (chain_id, version, mode, overwrite, trigger,"
                       " started_by, created_ms, rerun_of, heads, goal) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (cid, v["version"], mode, int(overwrite), trigger, user, now, rerun_of, heads, goal)).lastrowid
    for st in v["steps"]:
      for key in st["cells"]:
        _add_row(conn, rid, st["name"], key, _in_run(found[st["job"]], v, goal, st["name"], mode), 1, user, now)
    events.append(conn, "chain.run_started", "chain:%d" % cid, actor or events.Actor("person", user),
                  {"run": rid, "version": v["version"], "mode": mode, "overwrite": overwrite, "goal": goal,
                   "trigger": trigger, "rerun_of": rerun_of, "heads": json.loads(heads) if heads else None,
                   "for_communities": chains.communities(conn, v["steps"])})
  return get(conn, rid)


def rerun(conn, rid, user, overwrite=False, checked=None, mode=None, goal=None, only=None):
  """Run again what run *rid* ran: its chain's version, in its stage or *mode*, with its
  goal or *goal*; None when there is no such run (or its chain was deleted). A release
  needs release_check of that version. *only*: jobs.only_of."""
  r = conn.execute("SELECT * FROM chain_runs WHERE id = ?", (int(rid),)).fetchone()
  if r is None:
    return None
  return start(conn, r["chain_id"], user, mode=mode or r["mode"], overwrite=overwrite, checked=checked,
               version=r["version"], rerun_of=r["id"], goal=r["goal"] if goal is None else goal, only=only)


def _again(conn, run, v, cells):
  """The latest rows of *run* to retry: failed, not run or stopped, on *cells* and the
  cells in their lanes (chains.lane: LHCb's lhcb::gcc14::opt with LCG's gcc14::opt), None: all."""
  latest = _latest(conn, run["id"])
  keys = {jobs.cell_key(p, va) for _s, p, va in latest}
  if cells is not None and (not isinstance(cells, list) or not all(isinstance(c, str) for c in cells)
                            or not set(cells) <= keys):
    raise chains.Invalid("cells: a list of the run's cells")
  lanes = None if cells is None else {(p, chains.lane(va)) for p, va in map(cell, cells)}
  return [r for (_s, p, va), r in latest.items() if r["state"] in ("failed", NOT_RUN, STOPPED)
          and (lanes is None or (p, chains.lane(va)) in lanes)]


def _again_steps(v, again):
  """*again* as steps, for _builds: one per row, its cell."""
  steps = {st["name"]: st for st in v["steps"]}
  return [dict(steps[r["step"]], cells=[jobs.cell_key(r["platform"], r["variant"])]) for r in again]


def retry_check(conn, rid, group_recipes, cells=None, **kw):
  """release_check of what retry(rid, cells) would build: (problems, checked)."""
  run = conn.execute("SELECT * FROM chain_runs WHERE id = ?", (int(rid),)).fetchone()
  v = _version(conn, run["chain_id"], run["version"]) if run else None
  if v is None:
    return ["no such run"], {}
  return release_check(conn, run["chain_id"], group_recipes, bool(run["overwrite"]), version=run["version"],
                       goal=run["goal"],
                       steps=_again_steps(v, _again(conn, run, v, cells)), **kw)


def retry(conn, rid, user, cells=None, checked=None, only=None):
  """Run *rid*'s failed lanes again: on each cell (of *cells*, None: all) every step
  that failed, was not run or was stopped gets a new attempt, waiting; the run runs
  again. None: no such run or chain. A release needs retry_check's *checked*. *only*:
  jobs.only_of."""
  now = db.now_ms()
  with db.transaction(conn):
    run = conn.execute("SELECT * FROM chain_runs WHERE id = ?", (int(rid),)).fetchone()
    v = _version(conn, run["chain_id"], run["version"]) if run else None
    if v is None:
      return None
    jobs.only_of(conn, run["chain_id"], only)
    if run["state"] != RUNNING:
      _not_busy(conn, run["chain_id"])
    found = _checked_now(conn, v)
    again = _again(conn, run, v, cells)
    if not again:
      raise chains.Invalid("nothing failed to run again")
    steps = {st["name"]: st for st in v["steps"]}
    if run["mode"] == "release":                 # as retry_check: the steps a release runs
      _holds(conn, [st for st in _again_steps(v, again) if chains.runs_in(st, "release")],
             lambda st: _in_run(found[st["job"]], v, run["goal"], st["name"], "release"), checked,
             bool(run["overwrite"]))
    for r in again:
      _add_row(conn, run["id"], r["step"], jobs.cell_key(r["platform"], r["variant"]),
               _in_run(found[steps[r["step"]]["job"]], v, run["goal"], r["step"], run["mode"]), r["attempt"] + 1,
               user, now)
    conn.execute("UPDATE chain_runs SET state = ?, reason = '', finished_ms = 0, stopped_by = '' WHERE id = ?",
                 (RUNNING, run["id"]))
    events.append(conn, "chain.run_retried", "chain:%d" % run["chain_id"], events.Actor("person", user),
                  {"run": run["id"], "steps": sorted({r["step"] for r in again}),
                   "cells": sorted({jobs.cell_key(r["platform"], r["variant"]) for r in again}),
                   "for_communities": chains.communities(conn, [steps[r["step"]] for r in again])})
  return get(conn, rid)


def _resumed(conn, run, v, mode):
  """The latest rows of *run* that a change to *mode* fires in it: those waiting, and
  those skipped of steps that run in *mode* (skipped in the stage before)."""
  steps = {st["name"]: st for st in v["steps"]}
  return [r for r in _latest(conn, run["id"]).values() if r["state"] == WAITING
          or (r["state"] == SKIPPED and chains.runs_in(steps[r["step"]], mode))]


def _waiting_steps(conn, run, v):
  """The rows a change of *run* to a release fires, as steps for _builds (those of
  steps a release runs)."""
  steps = _again_steps(v, _resumed(conn, run, v, "release"))
  return [st for st in steps if chains.runs_in(st, "release")]


def stop(conn, rid, user, only=None, now=None):
  """Stop running run *rid*: its waiting cells are stopped and its builds still queued leave
  the queue at once, as do those the queue would start again later (stopped_by); its running
  builds go on, the console cancels them when asked as any pipeline, never one fired as a
  release (it may be publishing). None: no such run or chain. *only*: jobs.only_of. Returns
  {run, running: the pipelines it may cancel, publishing: the release ones, starting}."""
  now = now or db.now_ms()
  with db.transaction(conn):
    run = conn.execute("SELECT * FROM chain_runs WHERE id = ?", (int(rid),)).fetchone()
    v = _version(conn, run["chain_id"], run["version"]) if run else None
    if v is None:
      return None
    jobs.only_of(conn, run["chain_id"], only)
    if run["state"] != RUNNING:
      raise chains.Invalid("the run has finished")
    by = run["stopped_by"] or user                # stopped again: by whom first
    why = "stopped by %s" % by
    conn.execute("UPDATE chain_runs SET stopped_by = ? WHERE id = ?", (by, run["id"]))
    n = conn.execute("UPDATE chain_run_steps SET state = ?, reason = ?, updated_ms = ? WHERE run_id = ? AND state = ?",
                     (STOPPED, why, now, run["id"], WAITING)).rowcount
    live = conn.execute(                           # of every attempt: a failed row's build may be requeued
        "SELECT DISTINCT q.id, q.batch, q.state, q.pipeline_id, p.outcome, r.trigger FROM chain_run_steps s JOIN"
        " schedule_runs r ON r.id = s.schedule_run_id JOIN build_queue q ON q.id = r.queue_entry LEFT JOIN pipelines p"
        " ON p.id = q.pipeline_id WHERE s.run_id = ? AND q.state IN ('queued', 'dispatching', 'dispatched')",
        (run["id"],)).fetchall()
    for q in live:
      if q["state"] == "queued":                   # here: dispatch cannot start it meanwhile
        conn.execute("UPDATE build_queue SET state = 'canceled', reason = ?, updated_ms = ? WHERE id = ?",
                     ("%s (workflow run %d)" % (why, run["id"]), now, q["id"]))
        n += conn.execute(                         # its cell at once: a retry now takes it again
            "UPDATE chain_run_steps SET state = ?, reason = ?, updated_ms = ? WHERE run_id = ? AND state IN (?, 'running')"
            " AND schedule_run_id IN (SELECT id FROM schedule_runs WHERE queue_entry = ?)",
            (STOPPED, why, now, run["id"], FIRED, q["id"])).rowcount
        events.append(conn, "queue.canceled", "queue:%s" % q["batch"], events.Actor("person", user), {"entry": q["id"]})
    events.append(conn, "chain.run_stopped", "chain:%d" % run["chain_id"], events.Actor("person", user),
                  {"run": run["id"], "stopped": n, "for_communities": chains.communities(conn, v["steps"])})
  up = [q for q in live if q["pipeline_id"] and q["state"] == "dispatched" and q["outcome"] in (None, "running")]
  return {"run": get(conn, rid),
          "running": sorted({q["pipeline_id"] for q in up if q["trigger"] != "release"}),
          "publishing": sorted({q["pipeline_id"] for q in up if q["trigger"] == "release"}),
          "starting": sum(1 for q in live if q["state"] == "dispatching")}


def mode_check(conn, rid, group_recipes, overwrite=False, **kw):
  """release_check of the waiting cells of running run *rid*, before change_mode to a release."""
  run = conn.execute("SELECT * FROM chain_runs WHERE id = ?", (int(rid),)).fetchone()
  v = _version(conn, run["chain_id"], run["version"]) if run else None
  if v is None:
    return ["no such run"], {}
  return release_check(conn, run["chain_id"], group_recipes, overwrite, version=run["version"], goal=run["goal"],
                       steps=_waiting_steps(conn, run, v), **kw)


def change_mode(conn, rid, user, mode, overwrite=False, checked=None, only=None):
  """Running run *rid* goes on in *mode*: its waiting cells fire in it, those fired
  keep theirs. To a release needs mode_check's *checked*; *overwrite* only for a
  release. None: no such run or chain. *only*: jobs.only_of."""
  if mode not in MODES:
    raise chains.Invalid("stage: one of %s" % ", ".join(MODES))
  if not isinstance(overwrite, bool) or (overwrite and mode != "release"):
    raise chains.Invalid("overwrite: true or false, true only for a release")
  with db.transaction(conn):
    run = conn.execute("SELECT * FROM chain_runs WHERE id = ?", (int(rid),)).fetchone()
    v = _version(conn, run["chain_id"], run["version"]) if run else None
    if v is None:
      return None
    jobs.only_of(conn, run["chain_id"], only)
    if run["state"] != RUNNING:
      raise chains.Invalid("the run has finished: start a new one")
    if run["stopped_by"]:                        # its skipped steps would wait, and fire, again
      raise chains.Invalid("the run was stopped: retry it or start a new one")
    if (mode, overwrite) == (run["mode"], bool(run["overwrite"])):
      raise chains.Invalid("the run is in the %s stage already" % mode)
    if mode == "release":                        # what mode_check saw, still so
      waiting = _waiting_steps(conn, run, v)
      if not waiting:
        raise chains.Invalid("nothing a release runs is waiting: there is nothing to release")
      found = _checked_now(conn, v)
      _holds(conn, waiting, lambda st: _in_run(found[st["job"]], v, run["goal"], st["name"], "release"), checked,
             overwrite)
      for st in waiting:                         # they release the content checked
        s = _in_run(found[st["job"]], v, run["goal"], st["name"], "release")
        conn.execute("UPDATE chain_run_steps SET job_revision = ?, job_sha256 = ? WHERE run_id = ? AND step = ?"
                     " AND state IN (?, ?)", (s["revision"], s["content_sha256"], run["id"], st["name"],
                                              WAITING, SKIPPED))
    # A step skipped in the stage before that runs in this one (a test package) waits again,
    # and so do the waiting rows after it.
    for r in _resumed(conn, run, v, mode):
      if r["state"] == SKIPPED:
        conn.execute("UPDATE chain_run_steps SET state = ?, reason = '' WHERE id = ?", (WAITING, r["id"]))
    conn.execute("UPDATE chain_runs SET mode = ?, overwrite = ? WHERE id = ?", (mode, int(overwrite), run["id"]))
    events.append(conn, "chain.run_mode_changed", "chain:%d" % run["chain_id"], events.Actor("person", user),
                  {"run": run["id"], "from": run["mode"], "mode": mode, "overwrite": overwrite,
                   "for_communities": chains.communities(conn, v["steps"])})
  return get(conn, rid)


def get(conn, rid):
  """A run with its steps (by step order of its version, then cell and attempt), or None."""
  r = conn.execute("SELECT * FROM chain_runs WHERE id = ?", (int(rid),)).fetchone()
  if r is None:
    return None
  v = chains.version(conn, r["chain_id"], r["version"])
  order = {st["name"]: i for i, st in enumerate(v["steps"])}
  rows = []
  for s in conn.execute("SELECT * FROM chain_run_steps WHERE run_id = ?", (r["id"],)).fetchall():
    pid = _pipeline_of(conn, s)
    q = conn.execute("SELECT q.host, q.prefer_host FROM schedule_runs r JOIN build_queue q ON q.id = r.queue_entry"
                     " WHERE r.id = ?", (s["schedule_run_id"] or 0,)).fetchone()
    rows.append(dict(s, cell=jobs.cell_key(s["platform"], s["variant"]), drift=json.loads(s["drift"] or "null"),
                     build_id=s["build_id"] or _build_of(conn, s), pipeline_id=pid or None,
                     failures=failures_of(conn, s, pid), host=q["host"] if q else "",
                     prefer_host=q["prefer_host"] if q else ""))
  rows.sort(key=lambda s: (order[s["step"]], s["cell"], s["attempt"]))
  tests = phases.for_pipelines(conn, [s["pipeline_id"] for s in rows if s["pipeline_id"]])
  for s in rows:                       # its build's tests (bits build --run-tests), if any
    s["tests"] = (tests.get(s["pipeline_id"]) or {}).get("tests")
  return dict(r, overwrite=bool(r["overwrite"]), steps=rows, for_communities=chains.communities(conn, v["steps"]))


def listing(conn, cid, limit=50):
  """A chain's runs, newest first, without their steps."""
  rows = conn.execute("SELECT * FROM chain_runs WHERE chain_id = ? ORDER BY id DESC LIMIT ?",
                      (int(cid), max(1, min(int(limit), 500))))
  return [dict(r, overwrite=bool(r["overwrite"])) for r in rows]


# --- firing, the worker step ------------------------------------------------------

PHASES_WAIT_MS = 3600 * 1000                   # for where a failed release build failed (phases)


def _outcome(conn, row, when, mode, now):
  """Whether step *row* reached *when* on its cell: True, False (it never will) or
  None (not yet). Published is in the store, even if its pipeline then failed (in a test
  or release, once its pipeline ended: its tests' gate has spoken); cvmfs its pipeline passed
  (a run not a release publishes nothing: in the store). Failed stays failed; at once in a
  test run, or when its tests failed (nothing of it is certified or published)."""
  if row["state"] == SKIPPED:                 # not run in this stage: those after it go on
    return True
  if row["state"] == STOPPED:
    return False
  r = conn.execute("SELECT * FROM schedule_runs WHERE id = ?", (row["schedule_run_id"] or 0,)).fetchone()
  if r is None:
    return False if row["state"] == NOT_RUN else None
  mode = r["trigger"] if r["trigger"] in MODES else mode   # the mode it fired in (change_mode)
  if mode == "test" and (row["state"] in ("failed", NOT_RUN) or r["state"] in ("failed", "not_run")):
    return False
  store = when == "published" or (when == "cvmfs" and mode != "release")
  if r["state"] in ("failed", "not_run") and r["pipeline_id"]:
    ph = phases.for_pipelines(conn, [r["pipeline_id"]]).get(int(r["pipeline_id"]))
    if (ph or {}).get("failed_in") == "tests":
      return False
    if ph is None and store and mode == "release" and now - r["updated_ms"] < PHASES_WAIT_MS:
      return None                               # where it failed not read yet: maybe its tests
  if store and mode in ("test", "release") and r["state"] not in ("passed", "failed", "not_run"):
    return None                                 # in the store before its tests' verdict
  if store and (r["build_id"] or conn.execute("SELECT 1 FROM builds WHERE pipeline_id = ?",
                                              (r["pipeline_id"] or 0,)).fetchone()):
    return True
  ended = row["state"] in ("failed", NOT_RUN) or r["state"] in ("failed", "not_run")
  if not ended:
    return True if r["state"] == "passed" else None
  if store and r["pipeline_id"] and now - r["updated_ms"] < reconcile.INDEX_GIVE_UP_MS:
    return None                                 # its build may yet be found in the store, as reconcile looks
  return False


def _latest(conn, rid):
  """{(step, platform, variant): the row of its latest attempt} of run *rid*."""
  out = {}
  for r in conn.execute("SELECT * FROM chain_run_steps WHERE run_id = ? ORDER BY attempt", (rid,)):
    out[r["step"], r["platform"], r["variant"]] = dict(r)
  return out


class _Cells:
  """*d* (keyed by step, platform, variant) with each step's cells on each platform, so
  that above() looks at those only, not at all of *d*."""

  def __init__(self, d):
    self.d, self.keys = d, {}
    for s, p, va in d:
      self.keys.setdefault((s, p), set()).add(jobs.cell_key(p, va))

  def above(self, step, platform, variant):
    """*d*'s value for *step* on the cell that this one builds on (chains.under), or None."""
    k = chains.under(jobs.cell_key(platform, variant), self.keys.get((step, platform), set()))
    return None if k is None else self.d[(step,) + cell(k)]


def _ready(conn, run, steps, now):
  """The waiting rows of *run* whose steps before them reached their condition on
  the cell it builds on, by step name."""
  latest, out = _latest(conn, run["id"]), {}
  cells = _Cells(latest)
  for (name, platform, variant), r in latest.items():
    if r["state"] != WAITING:
      continue
    before = [(cells.above(a["step"], platform, variant), a["when"]) for a in steps[name]["after"]]
    if all(b is not None and _outcome(conn, b, when, run["mode"], now)
                                     for b, when in before):
      out.setdefault(name, []).append(r)
  return out


def settle(conn, now=None):
  """Each running run's fired rows take their schedule runs' states, a waiting row
  whose step before it never will reach its condition is stopped, and a run with
  every row done is finished. Returns how many runs finished."""
  now, finished = now or db.now_ms(), 0
  for rid, in conn.execute("SELECT id FROM chain_runs WHERE state = ? ORDER BY id", (RUNNING,)).fetchall():
    with db.transaction(conn):
      run = conn.execute("SELECT * FROM chain_runs WHERE id = ? AND state = ?", (rid, RUNNING)).fetchone()
      if run is None:
        continue
      steps = {st["name"]: st for st in chains.version(conn, run["chain_id"], run["version"])["steps"]}
      latest, changed = _latest(conn, rid), {}
      cells = _Cells(latest)
      for r in latest.values():
        sr = conn.execute("SELECT state, reason, failed_at FROM schedule_runs WHERE id = ?",
                          (r["schedule_run_id"] or 0,)).fetchone()
        new = _FROM_RUN.get(sr["state"], r["state"]) if sr and r["state"] in (FIRED, "running") else r["state"]
        if new != r["state"]:
          why = (sr["failed_at"] or sr["reason"]) if new == "failed" else sr["reason"] if new == NOT_RUN else ""
          if new == NOT_RUN and run["stopped_by"]:   # its build canceled by the stop: no failure of it
            new, why = STOPPED, "stopped by %s%s" % (run["stopped_by"], "" if not why or why.startswith("stopped by")
                                                       else " (%s)" % why)
          r.update(state=new, reason=why)
          changed[r["id"]] = r

      stopping = True                            # until a stop has gone down the whole lane
      while stopping:
        stopping = False
        for (name, platform, variant), r in latest.items():
          for a in steps[name]["after"] if r["state"] == WAITING else ():
            b = cells.above(a["step"], platform, variant)
            if b is not None and _outcome(conn, b, a["when"], run["mode"], now) is False:
              r.update(state=STOPPED, reason="%s %s here" % (a["step"], b["state"].replace("_", " ")))
              changed[r["id"]], stopping = r, True
              break
      for r in changed.values():
        conn.execute("UPDATE chain_run_steps SET state = ?, reason = ?, updated_ms = ? WHERE id = ?",
                     (r["state"], r["reason"][:500], now, r["id"]))
      if all(r["state"] in DONE for r in latest.values()):
        counts = {k: sum(r["state"] == k for r in latest.values()) for k in DONE}
        why = ", ".join("%d %s" % (n, k.replace("_", " ")) for k, n in counts.items() if n)
        conn.execute("UPDATE chain_runs SET state = ?, reason = ?, finished_ms = ? WHERE id = ?",
                     (FINISHED, why, now, rid))
        events.append(conn, "chain.run_finished", "chain:%d" % run["chain_id"], events.WORKER,
                      dict(counts, run=rid, version=run["version"], mode=run["mode"],
                           for_communities=chains.communities(conn, list(steps.values()))))
        finished += 1
  return finished


def step(conn, reader, ref, tz, now=None, every_s=120):
  """The worker step: settle the running runs (a finished one frees its chain), start
  the chains whose time came or whose branches moved, then fire what became ready."""
  settle(conn, now)
  errors, starter = [], _Starter(reader, ref, lambda u, n: watches.tag(u, n),   # one reading budget
                                 lambda u, n: watches.head(u, n))
  for starting in (lambda: timed(conn, reader, ref, tz, now, starter=starter),
                   lambda: watched(conn, reader, ref, now, every_s, starter=starter), starter.done):
    try:
      starting()
    except Exception as e:                         # said after firing, which goes on
      log.warning("chains: starting: %s", e, exc_info=not isinstance(e, (RuntimeError, watches.WatchError)))
      errors.append(str(e))
  try:
    fired = fire(conn, reader, ref, tz, now)
  finally:
    report(conn, now)
  if errors:
    raise RuntimeError("; ".join(errors)[:2000])
  return fired


# --- by time or by the branches it follows --------------------------------------------

def recipes_reader(reader, ref, cfgs):
  """For release_check: a job's community group_recipes (its ui-config), each
  community read once into *cfgs* (Unbuildable: ''); another error is kept and raised."""
  def read(s):
    d = s["community_dir"]
    if d not in cfgs:
      try:
        cfgs[d] = str(nightlies.config(reader, d, ref)["community"].get("group_recipes") or "")
      except nightlies.Unbuildable:
        cfgs[d] = ""
      except Exception as e:                       # GitLab: not read again for its other jobs
        cfgs[d] = e
    if isinstance(cfgs[d], Exception):
      raise cfgs[d]
    return cfgs[d]
  return read


def _group_recipes(conn, ch, reader, ref, cfgs):
  """recipes_reader with the chain's communities read now: an error raises, and the
  chain is started on a later pass."""
  read = recipes_reader(reader, ref, cfgs)
  for sid in _builds(ch["latest"]["steps"]):
    s = jobs.get(conn, sid)
    if s is not None:
      read(s)
  return read


class _Claim:
  """A chain's trigger, taken once: *still* (SQL, args) says it is as read, *take*
  (SQL, args) takes it, every statement one row."""

  def __init__(self, still, take):
    self.still, self.take_sql = still, take

  def free(self, conn):
    return all(conn.execute(q, a).fetchone() for q, a in self.still)

  def take(self, conn):
    return all(conn.execute(q, a).rowcount == 1 for q, a in self.take_sql)


def _not_started(conn, ch, claim, key, what, why, now):
  """Chain *ch*'s trigger (*what*: trigger, mode, and when or on what) went by without
  a run, and why, once: a failure (first: once per *key*), then an event."""
  if claim.free(conn):
    try:
      failures.record_chain(conn, key, "chain " + ch["name"], "", "", "chain %s: not started by %s (%s): %s"
                            % (ch["name"], what["trigger"], what["mode"], why), "chain:not_started",
                            what.get("at_ms") or now)
    except Exception as e:                         # the event still says it
      log.warning("chain %s: recording its failure: %s", ch["id"], e)
  with db.transaction(conn):
    if not (claim.free(conn) and claim.take(conn)):
      return
    events.append(conn, "chain.not_started", "chain:%d" % ch["id"], events.Actor("schedule", "chain:%d" % ch["id"]),
                  dict(what, why=why[:2000], for_communities=chains.communities(conn, ch["latest"]["steps"])))


class _Starter:
  """Starting chains by time or watch in one worker pass: the console's configuration
  and the tags read once, PASS_S of reading for releases, and what could not be read."""

  def __init__(self, reader, ref, get_tag, get_head):
    self.reader, self.ref, self.cfgs, self.unread, self.t0 = reader, ref, {}, [], time.monotonic()
    self.failed = {}                               # repositories whose tags could not be read: why

    def read(f):
      once = _memo(f)

      def g(url, name):
        try:
          return once(url, name)
        except watches.WatchError as e:
          self.failed[url] = str(e)                # each chain that needs it sees it
          raise
      return g
    self.get_tag, self.get_head = read(get_tag), read(get_head)

  def start(self, conn, ch, by, claim, key, what, now, heads="", wait_busy=False):
    """True started, False not (said why, or its trigger changed), None: on a later pass
    (*wait_busy*: also while a run of it runs). *what*: trigger, mode and more."""
    checked, mode = None, what["mode"]
    if mode == "release":                          # reads tags: before the write lock
      if time.monotonic() - self.t0 > PASS_S:
        return None
      try:
        recipes = _group_recipes(conn, ch, self.reader, self.ref, self.cfgs)
      except Exception as e:                       # GitLab: a later pass
        self.unread.append("chain %d: %s" % (ch["id"], e))
        return None
      self.failed.clear()
      problems, checked = release_check(conn, ch["id"], recipes, False, self.get_tag, self.get_head,
                                        goal=what.get("goal", ""))
      if self.failed:
        self.unread.append("chain %d: the tags: %s" % (ch["id"], "; ".join(sorted(self.failed.values()))[:500]))
        return None
      if problems:
        _not_started(conn, ch, claim, key, what, "; ".join(problems), now)
        return False
    try:
      return start(conn, ch["id"], by, mode=mode, trigger=what["trigger"], checked=checked,
                   actor=events.Actor("schedule", "chain:%d" % ch["id"]), claim=claim, heads=heads,
                   goal=what.get("goal", "")) is not None
    except chains.Invalid as e:
      if wait_busy and isinstance(e, chains.Busy):
        return None
      _not_started(conn, ch, claim, key, what, str(e), now)
      return False

  def done(self):
    if self.unread:
      raise RuntimeError("chains not started yet, their configuration or tags unread: %s" % "; ".join(self.unread))


def _time_claim(w, now):
  """A pipeline's time schedule *w*, as read with its whole setting (mode, admin): taken once."""
  seen = tuple(w[k] for k in ("last_fired_ms", "days", "time", "mode", "set_by", "goal"))
  return _Claim([("SELECT 1 FROM schedules WHERE id = ? AND last_fired_ms = ? AND deleted_ms = 0",
                  (w["id"], w["last_fired_ms"]))],
                [("UPDATE schedules SET last_fired_ms = ? WHERE id = ? AND last_fired_ms = ? AND days = ? AND"
                  " time = ? AND mode = ? AND set_by = ? AND goal = ? AND enabled = 1 AND deleted_ms = 0",
                  (now, w["id"]) + seen)])


def timed(conn, reader, ref, tz, now=None, get_tag=None, get_head=None, starter=None):
  """Start each chain whose time schedule came since it last did, as by the admin who
  set it, in its mode, once the run going on (if any) ended; one missed for longer
  than nightlies.GRACE_MS, or that cannot start, is a chain.not_started event.
  Returns how many started; *starter*'s done() says what was unread."""
  now, started, own = now or db.now_ms(), 0, starter is None
  starter = starter or _Starter(reader, ref, get_tag or watches.tag, get_head or watches.head)
  for w in schedules.firing(conn, ("nightly",), owner="chain"):
    ch, occ = chains.get(conn, w["chain_id"]), schedules.occurrences(w, w["last_fired_ms"], now, tz)
    if ch is None or not occ:
      continue
    at, claim = occ[-1][1], _time_claim(w, now)
    key, what = "chain:%d:%d:%d" % (ch["id"], w["id"], at), {"trigger": "time", "mode": w["mode"], "goal": w["goal"],
                                                            "at_ms": at}
    if now - at > nightlies.GRACE_MS:
      busy = running(conn, ch["id"])
      _not_started(conn, ch, claim, key, what, "not started in time: run %d of it went on" % busy if busy else
                   "not started in time: the orchestrator was not running, or the console's configuration or the"
                   " tags could not be read", now)
    elif running(conn, ch["id"]):
      continue                                     # after the run going on: a release's tags read then
    elif starter.start(conn, ch, w["set_by"], claim, key, what, now, wait_busy=True):
      started += 1
  if own:
    starter.done()
  return started


# --- by the branches a chain follows -----------------------------------------------

def _moved(conn, w, now):
  """{repo@branch: (sha, moved)} of a pipeline's CI schedule *w* once a branch moved and
  they held still (watches.settled), else None."""
  rows = watches.settled(conn, w, now)
  return None if rows is None else {"%s@%s" % (r["repo"], r["branch"]): (r["sha"], r["sha"] != r["built_sha"])
                                    for r in rows}


def _watch_claim(w, heads):
  """A pipeline's CI schedule *w*'s *heads* (repo@branch: (sha, moved)), as read with its
  list, admin and mode: taken once, each branch then built at its head."""
  setting = ("SELECT 1 FROM schedules WHERE id = ? AND watch = ? AND set_by = ? AND mode = ? AND goal = ?"
             " AND enabled = 1 AND deleted_ms = 0", (w["id"], w["watch"], w["set_by"], w["mode"], w["goal"]))
  rows = [((w["id"],) + tuple(b.rsplit("@", 1)) + (sha,), moved) for b, (sha, moved) in sorted(heads.items())]
  return _Claim([setting] + [("SELECT 1 FROM schedule_watches WHERE schedule_id = ? AND repo = ? AND branch = ?"
                              " AND sha = ?" + (" AND built_sha != sha" if moved else ""), r) for r, moved in rows],
                [("UPDATE schedule_watches SET built_sha = sha, moved_ms = 0 WHERE schedule_id = ? AND repo = ? AND"
                  " branch = ? AND sha = ?", r) for r, _m in rows])


def watched(conn, reader, ref, now=None, every_s=120, get_head=None, get_tag=None, starter=None):
  """Read the branches followed (watches.read), then start each chain whose CI schedule's
  branches moved and held still, as by the admin who set it, in its mode, once the run
  going on (if any) ended. One that cannot start is a chain.not_started event and failure.
  Returns how many started."""
  now, errors, started = now or db.now_ms(), [], 0
  try:
    watches.read(conn, now, every_s, get_head or watches.head)
  except watches.WatchError as e:
    errors.append(str(e))                          # start on what was read; say so after
  own = starter is None
  starter = starter or _Starter(reader, ref, get_tag or watches.tag, get_head or watches.head)
  for w in schedules.firing(conn, ("ci",), owner="chain"):
    ch, heads = chains.get(conn, w["chain_id"]), _moved(conn, w, now)
    if ch is None or heads is None or conn.execute("SELECT 1 FROM chain_runs WHERE chain_id = ? AND state = ?",
                                                   (ch["id"], RUNNING)).fetchone():
      continue                                     # still moving, or after the run going on
    claim, shas = _watch_claim(w, heads), {b: sha for b, (sha, _m) in heads.items()}
    text = json.dumps(shas, sort_keys=True)
    key = "chain-watch:%d:%d:%s" % (ch["id"], w["id"], hashlib.sha256(text.encode()).hexdigest()[:16])
    if starter.start(conn, ch, w["set_by"], claim, key, {"trigger": "watch", "mode": w["mode"],
                                                         "goal": w["goal"], "heads": shas}, now, text, wait_busy=True):
      started += 1
  try:
    if own:
      starter.done()
  except RuntimeError as e:
    errors.append(str(e))
  if errors:
    raise RuntimeError("; ".join(errors[:5]))
  return started


def _seen(run):
  """What fire() decided a run's steps by: its stage and overwrite."""
  return run["mode"], run["overwrite"]


def _not_run(conn, rid, rows, why, now, seen, state=NOT_RUN):
  with db.transaction(conn):
    run = conn.execute("SELECT * FROM chain_runs WHERE id = ? AND state = ?", (rid, RUNNING)).fetchone()
    if run is None or _seen(run) != seen:            # changed meanwhile: the next pass decides
      return
    for r in rows:
      conn.execute("UPDATE chain_run_steps SET state = ?, reason = ?, updated_ms = ? WHERE id = ?"
                   " AND state = ?", (state, why[:500], now, r["id"], WAITING))


def fire(conn, reader, ref, tz, now=None):
  """The worker step: each running run's steps whose steps before them reached
  their condition, cell by cell, fired as chain runs of their jobs (a release
  step only on the content it started with). Returns how many steps fired."""
  now = now or db.now_ms()
  fired, cfgs, unread = 0, {}, set()
  for run in conn.execute("SELECT * FROM chain_runs WHERE state = ? ORDER BY id", (RUNNING,)).fetchall():
    steps = {st["name"]: st for st in chains.version(conn, run["chain_id"], run["version"])["steps"]}
    longest = _longest_first(_latest(conn, run["id"]))
    for name, rows in _ready(conn, run, steps, now).items():
      if not chains.runs_in(steps[name], run["mode"]):
        _not_run(conn, run["id"], rows, "runs in %s, not %s" % (", ".join(steps[name]["stages"]), run["mode"]),
                 now, _seen(run), SKIPPED)
        continue
      rows.sort(key=longest)
      s = jobs.get(conn, steps[name]["job"])
      if s is None:
        _not_run(conn, run["id"], rows, "its job is gone", now, _seen(run))
        continue
      # A cell where a chain build of this job still runs waits for it.
      rows = [r for r in rows if not nightlies.still_open(conn, s["id"], (r["platform"], r["variant"]), "chain")]
      if not rows or s["community_dir"] in unread:
        continue
      if s["community_dir"] not in cfgs:            # read before the write lock
        try:
          cfgs[s["community_dir"]] = nightlies.config(reader, s["community_dir"], ref)
        except nightlies.Unbuildable as e:
          cfgs[s["community_dir"]] = e
        except Exception as e:                      # GitLab: fired on a later pass
          log.warning("chain run %s: the console's configuration: %s", run["id"], e)
          unread.add(s["community_dir"])
          continue
      fired += _fire(conn, run["id"], name, rows, s["id"], s["revision"], cfgs[s["community_dir"]], ref, tz, now,
                     _seen(run))
  if unread:
    raise RuntimeError("the console's configuration could not be read for %s" % ", ".join(sorted(unread)))
  return fired


def _longest_first(latest):
  """The order to queue a step's rows in: the cell whose column (its platform and lane)
  has the most steps still waiting first, which the build hosts then take first."""
  n = {}
  for (_s, p, va), r in latest.items():
    if r["state"] == WAITING:
      n[p, chains.lane(va)] = n.get((p, chains.lane(va)), 0) + 1
  return lambda r: (-n.get((r["platform"], chains.lane(r["variant"])), 0), r["platform"], r["variant"])


def _why_not(run, s, row):
  """Why a release step cannot fire on job *s* as it is now, or ''."""
  if run["mode"] != "release":
    return ""
  if s["content_sha256"] != row["job_sha256"]:
    return "its job changed since the run started"
  if run["overwrite"] and s["publish_path"] == "staged" and not jobs.builds_only(s):
    return "its job publishes on the staged path, which cannot replace"
  return ""


def _host_above(conn, cells, after, platform, variant):
  """The build host of the step before this cell (of *after*) whose build finished last, or ''."""
  best = None
  for a in after:
    b = cells.above(a["step"], platform, variant)
    q = b and conn.execute("SELECT q.host, r.updated_ms FROM schedule_runs r JOIN build_queue q ON q.id = r.queue_entry"
                           " WHERE r.id = ?", (b["schedule_run_id"] or 0,)).fetchone()
    if q and q["host"] and (best is None or q["updated_ms"] > best["updated_ms"]):
      best = q
  return best["host"] if best else ""


HANDOVER_MS = 10 * 60 * 1000      # a host kept for the step after a build this long after it passed


def handover_hosts(conn, now=None):
  """The hosts of builds that passed in the last HANDOVER_MS, as the worker recorded it
  (checked_ms: GitLab's listing has no finished_at), while a step after them still waits:
  it fires a pass later at the earliest (nightlies.results), and dispatch keeps the host for it."""
  now, out = now or db.now_ms(), set()
  for run in conn.execute("SELECT * FROM chain_runs c WHERE state = ? AND EXISTS (SELECT 1 FROM"
                          " chain_run_steps s WHERE s.run_id = c.id AND s.state = ?)", (RUNNING, WAITING)).fetchall():
    steps = {st["name"]: st for st in chains.version(conn, run["chain_id"], run["version"])["steps"]}
    latest = _latest(conn, run["id"])
    cells = _Cells(latest)
    for (name, platform, variant), r in latest.items():
      for a in steps.get(name, {}).get("after", []) if r["state"] == WAITING else ():
        b = cells.above(a["step"], platform, variant)
        q = b and conn.execute(
            "SELECT q.host FROM schedule_runs s JOIN build_queue q ON q.id = s.queue_entry"
            " JOIN pipelines p ON p.id = q.pipeline_id WHERE s.id = ? AND p.is_build = 1"
            " AND p.outcome = 'success' AND p.checked_ms > ?",
            (b["schedule_run_id"] or 0, now - HANDOVER_MS)).fetchone()
        if q and q["host"]:
          out.add(q["host"])
  return out


def _fire(conn, rid, name, rows, sid, revision, cfg, ref, tz, now, seen):
  with db.transaction(conn):
    run = conn.execute("SELECT * FROM chain_runs WHERE id = ? AND state = ?", (rid, RUNNING)).fetchone()
    s = jobs.get(conn, sid)
    if run is None or _seen(run) != seen or s is None or s["revision"] != revision:
      return 0                                       # changed while the configuration was read
    v = chains.version(conn, run["chain_id"], run["version"])
    s = _in_run(s, v, run["goal"], name, run["mode"])   # with its goal's variables
    waiting = {r["id"] for r in conn.execute("SELECT id FROM chain_run_steps WHERE run_id = ? AND"
                                             " state = ?", (rid, WAITING))}
    go = []
    for r in (r for r in rows if r["id"] in waiting):  # attempts of a retry may hold other contents
      why = str(cfg) if isinstance(cfg, nightlies.Unbuildable) else _why_not(run, s, r)
      if why:
        conn.execute("UPDATE chain_run_steps SET state = ?, reason = ?, updated_ms = ? WHERE id = ?",
                     (NOT_RUN, why[:500], now, r["id"]))
      else:
        go.append(r)
    rows = go
    if not rows:
      return 0
    night = dt.datetime.fromtimestamp(now / 1000, tz).date().isoformat()
    after = {st["name"]: st for st in v["steps"]}[name]["after"]
    before = _Cells(_latest(conn, rid))
    nightlies.fire_night(
        conn, dict(s, replace_on_conflict="true") if run["overwrite"] and not jobs.builds_only(s) else s, night,
        [(r["platform"], r["variant"]) for r in rows], cfg, ref,
        "chain %d run %d: %s" % (run["chain_id"], rid, name), now,
        fired_by="chain", trigger=run["mode"], by=", ".join(sorted({r["requested_by"] or run["started_by"]
                                                                     for r in rows})),
        hosts={jobs.cell_key(r["platform"], r["variant"]): _host_above(conn, before, after, r["platform"], r["variant"])
               for r in rows})
    cells = []
    for r in rows:
      sr = conn.execute("SELECT id, state, reason FROM schedule_runs WHERE job_id = ? AND night = ? AND"
                        " platform = ? AND variant = ? AND fired_by = 'chain' AND created_ms = ?"
                        " ORDER BY attempt DESC LIMIT 1", (s["id"], night, r["platform"], r["variant"], now)
                        ).fetchone()
      if sr is None:                                 # not fired: tried again on a later pass
        continue
      state, reason = (FIRED, "") if sr["state"] != "not_run" else (NOT_RUN, sr["reason"])
      conn.execute("UPDATE chain_run_steps SET state = ?, reason = ?, schedule_run_id = ?,"
                   " job_revision = ?, job_sha256 = ?, fired_ms = ?, updated_ms = ? WHERE id = ?",
                   (state, reason[:500], sr["id"], s["revision"], s["content_sha256"], now, now, r["id"]))
      if state == FIRED:
        cells.append(jobs.cell_key(r["platform"], r["variant"]))
    if cells:
      events.append(conn, "chain.step_fired", "chain:%d" % run["chain_id"], events.WORKER,
                    {"run": rid, "step": name, "job": s["id"], "cells": cells,
                     "for_communities": [s["community"]]})
  return 1 if cells else 0


# --- the record, a collector ------------------------------------------------------

MAX_DRIFT = 50                     # packages listed per step; the count says how many in all


def _build_of(conn, row):
  """The build step *row* made (its schedule run's, else its pipeline's first in
  the store, as nightlies.results takes it), or ''."""
  r = conn.execute("SELECT build_id, pipeline_id FROM schedule_runs WHERE id = ?",
                   (row["schedule_run_id"] or 0,)).fetchone()
  if r is None:
    return ""
  if r["build_id"]:
    return r["build_id"]
  b = conn.execute("SELECT build_id FROM builds WHERE pipeline_id = ? ORDER BY build_id LIMIT 1",
                   (r["pipeline_id"] or 0,)).fetchone()
  return b["build_id"] if b else ""


def _packages(conn, s3, bucket, build_id):
  """{package: (version, hash)} of a build's BOMs in the store (one per architecture,
  'shared' too); ValueError when none of them reads as a BOM."""
  from bits.cvmfs.release import get_json, is_bom
  b = conn.execute("SELECT bom_keys FROM builds WHERE build_id = ? ORDER BY pipeline_id DESC LIMIT 1",
                   (build_id,)).fetchone()
  boms = [bom for bom in (get_json(s3, bucket, k) for k in json.loads(b["bom_keys"])) if is_bom(bom)]
  if not boms:
    raise ValueError("build %s has no readable BOM" % build_id)
  return {p["package"]: (str(p.get("version", "")), p["hash"])
          for bom in boms for p in bom["packages"] if p.get("hash")}


def record(conn, store, now=None):
  """The worker collector: each fired step, once its build and those of the steps
  before it on the cell it builds on are in the store, records its build and the packages both
  BOMs list with other hashes (it did not build on theirs). Returns how many."""
  if store is None:
    return 0
  s3, bucket = store
  now, n, read = now or db.now_ms(), 0, {}

  def packages(build_id):
    if build_id not in read:
      try:
        read[build_id] = _packages(conn, s3, bucket, build_id)
      except Exception as e:                       # the store: tried again on a later pass
        read[build_id] = e
    return read[build_id]

  late = lambda r: now - r["updated_ms"] >= reconcile.INDEX_GIVE_UP_MS   # noqa: E731
  runs = {}
  for row in conn.execute("SELECT * FROM chain_run_steps WHERE schedule_run_id IS NOT NULL AND recorded_ms = 0"
                          " ORDER BY id").fetchall():
    if row["run_id"] not in runs:
      run = conn.execute("SELECT * FROM chain_runs WHERE id = ?", (row["run_id"],)).fetchone()
      every = {}
      for r in conn.execute("SELECT * FROM chain_run_steps WHERE run_id = ? ORDER BY attempt", (row["run_id"],)):
        every.setdefault((r["step"], r["platform"], r["variant"]), []).append(r)
      runs[row["run_id"]] = ({st["name"]: st for st in chains.version(conn, run["chain_id"], run["version"])["steps"]},
                             _Cells(every))
    steps, every = runs[row["run_id"]]
    mine = _build_of(conn, row)
    if not mine:
      if row["state"] in DONE and late(row):       # it never reached the store
        why = "no build in the store" if row["state"] == "passed" else "no build: it %s" % row["state"].replace("_", " ")
        _record(conn, row, "", {"against": {}, "count": None, "error": why}, now)
        n += 1
      continue
    against, theirs, wait = {}, [], False
    for a in steps[row["step"]]["after"]:
      # The attempt it built on: the last one fired before it.
      b = next((b for b in reversed(every.above(a["step"], row["platform"], row["variant"]) or [])
                if 0 < b["fired_ms"] <= row["fired_ms"]), None)
      build = _build_of(conn, b) if b is not None else ""
      if not build and b is not None and not late(b):
        wait = True                                # its build may yet be in the store
      against[a["step"]] = build or None
      if build:
        theirs.append((a["step"], build))
    if wait:
      continue
    got = [packages(mine)] + [packages(b) for _, b in theirs]
    failed = next((g for g in got if isinstance(g, Exception)), None)
    if failed is not None:
      if not (row["state"] in DONE and late(row)):
        log.warning("chain run %s step %s: its BOMs: %s", row["run_id"], row["step"], failed)
        continue
      drift = {"against": against, "count": None, "error": str(failed)[:300]}
    else:
      mine_p, found = got[0], []
      for (step, _b), t in zip(theirs, got[1:]):
        found += [{"package": p, "version": v, "hash": h, "step": step, "theirs_version": t[p][0],
                   "theirs": t[p][1]} for p, (v, h) in sorted(mine_p.items()) if p in t and t[p][1] != h]
      drift = {"against": against, "count": len(found), "packages": found[:MAX_DRIFT]}
    _record(conn, row, mine, drift, now)
    n += 1
  return n


def _record(conn, row, build_id, drift, now):
  with db.transaction(conn):
    conn.execute("UPDATE chain_run_steps SET build_id = ?, drift = ?, recorded_ms = ? WHERE id = ?"
                 " AND recorded_ms = 0", (build_id, json.dumps(drift), now, row["id"]))


# --- failures, for debugging -------------------------------------------------------

def _key(row):
  return "chain-step:%d" % row["id"]


def report(conn, now=None):
  """Each step not run (refused, not built, canceled, its schedule changed or gone...) is
  a failure once (failures.record_chain), beside those its build pipeline has. Stopped
  ones follow from the step before: not. Returns how many were recorded."""
  now, n = now or db.now_ms(), 0
  for r in conn.execute(
          "SELECT s.*, r.chain_id, r.mode, c.name AS chain, p.pipeline_id AS pipeline FROM chain_run_steps s"
          " JOIN chain_runs r ON r.id = s.run_id JOIN chains c ON c.id = r.chain_id"
          " LEFT JOIN schedule_runs p ON p.id = s.schedule_run_id"
          " WHERE s.state = ? AND s.reported_ms = 0 ORDER BY s.id", (NOT_RUN,)).fetchall():
    sch = jobs.get(conn, r["job_id"]) or {"package": "", "version": ""}
    # The cell is the failure's platform, not in the excerpt: one cause, one issue.
    excerpt = "chain %s run %d (%s), step %s, attempt %d: not run: %s" % (
        r["chain"], r["run_id"], r["mode"], r["step"], r["attempt"], r["reason"])
    try:
      n += failures.record_chain(conn, _key(r), sch["package"] or "chain " + r["chain"], sch["version"],
                                 jobs.cell_key(r["platform"], r["variant"]), excerpt, "chain:not_run",
                                 r["updated_ms"], r["pipeline"] or 0)[0] is not None
      with db.transaction(conn):
        conn.execute("UPDATE chain_run_steps SET reported_ms = ? WHERE id = ?", (now, r["id"]))
    except Exception as e:                         # tried again on the next pass
      log.warning("chain run %s step %s: recording its failure: %s", r["run_id"], r["step"], e)
  return n


def _pipeline_of(conn, row):
  sr = conn.execute("SELECT pipeline_id FROM schedule_runs WHERE id = ?", (row["schedule_run_id"] or 0,)).fetchone()
  return (sr and sr["pipeline_id"]) or 0


def failures_of(conn, row, pid):
  """The failures recorded for step *row*, its build pipeline's (*pid*) and its own:
  what failed and the issue it is."""
  return [dict(f) for f in conn.execute(
      "SELECT id, package, version, failure_reason, issue_id FROM failures WHERE job_id = ? OR"
      " (pipeline_id = ? AND ? != 0) ORDER BY id", (failures.certify_job_id(_key(row)), pid, pid))]


# --- the build hosts' activity, for a workflow's Runs -------------------------------

MAX_ACTIVITY_MS = 7 * 24 * 3600 * 1000      # the longest period shown
MAX_BARS = 5000
_SHOWN = "p.outcome, p.package, p.version, p.community"


def host_activity(conn, cid, since, until, now, details):
  """What ran on chain *cid*'s build hosts in [*since*, *until*]: {hosts: [{name, arch, gone, busy, offline, paused}],
  bars: [{host, start_ms, end_ms (None: running), outcome, mine, ...}], truncated}. Its
  hosts: those of its platforms' architectures and those its builds ran on. A bar of its
  own names its run, step and cell; another's its package and community only with *details*."""
  mine = {}
  for r in conn.execute(
      "SELECT s.run_id, s.step, s.platform, s.variant, COALESCE(r.pipeline_id, q.pipeline_id) AS pid"
      " FROM chain_run_steps s JOIN chain_runs c ON c.id = s.run_id JOIN schedule_runs r ON r.id = s.schedule_run_id"
      " LEFT JOIN build_queue q ON q.id = r.queue_entry WHERE c.chain_id = ? AND s.fired_ms BETWEEN ? AND ?",
      (int(cid), since - MAX_ACTIVITY_MS, until)):
    if r["pid"]:
      mine[int(r["pid"])] = r
  bars = []

  def bar(pid, host, start, end, p):
    b = {"host": host, "start_ms": start, "end_ms": end, "outcome": p["outcome"] if end else "running",
         "mine": pid in mine}
    if pid in mine:
      m = mine[pid]
      b.update(pipeline=pid, run=m["run_id"], step=m["step"], cell=jobs.cell_key(m["platform"], m["variant"]))
    elif details:
      b.update(pipeline=pid, package=p["package"], version=p["version"], community=p["community"])
    bars.append(b)

  for p in conn.execute("SELECT ph.pipeline_id, ph.host, ph.segments, %s FROM pipeline_phases ph JOIN pipelines p"
                        " ON p.id = ph.pipeline_id WHERE ph.recorded_ms BETWEEN ? AND ? AND ph.host != ''"
                        " AND p.outcome != 'running'" % _SHOWN, (since, until + phases.MAX_AGE_MS)):
    try:                                    # on the host: from its job's start
      segs = [(int(s[1]), int(s[2])) for s in json.loads(p["segments"] or "[]") if s[0] != "queued"]
    except (ValueError, TypeError, IndexError, KeyError):
      continue
    if segs and min(s[0] for s in segs) <= until and max(s[1] for s in segs) >= since:
      bar(p["pipeline_id"], p["host"], min(s[0] for s in segs), max(s[1] for s in segs), p)
  # running as the queue counts its hosts busy (a retried build: from its first dispatch)
  for p in conn.execute("SELECT q.pipeline_id, q.host, q.dispatched_ms, %s" % _SHOWN + build_queue._RUNNING,
                        (now - build_queue.UNRECORDED_MS,)):
    if p["pipeline_id"] and p["host"] and p["dispatched_ms"] and p["dispatched_ms"] <= until:
      bar(p["pipeline_id"], p["host"], p["dispatched_ms"], None, p)
  archs = {nightlies.runner_arch(pl) for j in jobs.of_chain(conn, cid) for pl in j["platforms"]}
  used = {b["host"] for b in bars if b["mine"]}
  hosts = [{"name": h["name"], "arch": h.get("arch") or "", "gone": False,
            **{k: bool(h.get(k)) for k in ("busy", "offline", "paused")}}
           for h in build_queue.host_status(conn) if h.get("name") and (h.get("arch") in archs or h["name"] in used)]
  names = {h["name"] for h in hosts}
  hosts += [{"name": n, "arch": "", "gone": True, "busy": False, "offline": True, "paused": False}
            for n in sorted(used - names)]
  names |= used
  bars = sorted((b for b in bars if b["host"] in names), key=lambda b: (not b["mine"], -b["start_ms"]))
  kept = sorted(bars[:MAX_BARS], key=lambda b: (b["host"], b["start_ms"]))   # its own, then the latest
  return {"hosts": hosts, "bars": kept, "truncated": len(bars) > MAX_BARS}
