# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""A chain's runs of one version, test (build and report) or release (schedules that
publish under a standing approval and build tags), a row per step and cell. A chain
has at most one running run; starting one checks its version again."""

import datetime as dt
import json
import logging
import time

from . import approvals, chains, db, events, failures, nightlies, reconcile, schedules, watches

log = logging.getLogger("bits_orchestrator.chains")

MODES = ("test", "release")
TRIGGERS = ("manual", "time")               # watch comes with following branches
RUNNING, FINISHED = "running", "finished"                   # a run's states
WAITING, FIRED, NOT_RUN, STOPPED = "waiting", "fired", "not_run", "stopped"
DONE = ("passed", "failed", NOT_RUN, STOPPED)                # a row's last states, for the chain
PASS_S = 120                       # starting releases by time reads tags this long a pass
_FROM_RUN = {"queued": FIRED, "running": "running", "passed": "passed", "failed": "failed",
             "not_run": NOT_RUN}                             # a fired row's, from its schedule run


def cell(key):
  """(platform, variant) of a cell's name (schedules.cell_key): platforms have no space."""
  platform, _, variant = key.partition(" ")
  return platform, variant


def _who(s):
  return "%s (%s)" % (s["name"], s["community"])


def _builds(steps):
  """{schedule id: how many builds the steps make of it}."""
  n = {}
  for st in steps:
    n[st["schedule"]] = n.get(st["schedule"], 0) + len(st["cells"])
  return n


def _approved(conn, s, n, overwrite):
  """Why schedule *s* cannot publish *n* builds now, or ''."""
  if not schedules.publishes(s):
    return "%s does not publish (its publishing is off)" % _who(s)
  if overwrite and s["publish_path"] == "staged":
    return "%s publishes on the staged path, which cannot replace" % _who(s)
  a = approvals.standing_in_force(conn, "schedule:%d" % s["id"], s["content_sha256"])
  if not a or not set(s["certify_groups"]) <= set(a["groups"]):
    return "%s has no standing approval in force for its groups" % _who(s)
  if a["runs_left"] < n:
    return "%s: its standing approval has %d runs left, the chain builds it %d times" % (
        _who(s), a["runs_left"], n)
  return ""


def _tagged(s, group_recipes, get_tag, get_head):
  """Why schedule *s* does not build from tags, or ''; providers chosen by --set
  are not seen here (its manifest records them)."""
  if not s["version"]:
    return "%s builds its recipes' default branch: it has no version" % _who(s)
  try:
    url = group_recipes(s)
  except Exception as e:                       # anything: the other schedules are checked
    return "%s: cannot read its community's group_recipes: %s" % (_who(s), str(e)[:200])
  if not url:
    return "%s: its community has no group_recipes" % _who(s)
  try:
    names = ("%s-%s" % (s["package"], s["version"]), "v" + s["version"], s["version"])
    if not any(get_tag(url, n) for n in names):          # as bits-setup.sh looks for it
      return "%s: no tag %s in %s" % (_who(s), " or ".join(names), url)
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


def release_check(conn, cid, group_recipes, overwrite=False, get_tag=watches.tag, get_head=watches.head,
                  version=None, steps=None):
  """(why the chain's *version* (None: latest), or those of its *steps*, cannot run as a
  release: [str], {schedule id: content sha256}) for start, rerun or retry in the same
  request. Reads tags: outside a transaction. *group_recipes*: a schedule's repository URL."""
  v = _version(conn, cid, version)
  if v is None:
    return ["no such chain or version"], {}
  get_tag, get_head = _memo(get_tag), _memo(get_head)
  problems, checked = [], {}
  for sid, n in sorted(_builds(steps if steps is not None else v["steps"]).items()):
    s = schedules.get(conn, sid)
    if s is None:
      problems.append("schedule %d is gone" % sid)
      continue
    why = _approved(conn, s, n, overwrite) or _tagged(s, group_recipes, get_tag, get_head)
    if why:
      problems.append(why)
    else:
      checked[sid] = s["content_sha256"]
  return problems, checked


def _holds(conn, steps, found, checked, overwrite):
  """Invalid unless the release_check of *checked* still holds for these *steps*,
  their schedules *found* {id: schedule} as they are now."""
  for sid, n in sorted(_builds(steps).items()):
    s = found[sid]
    if sid not in (checked or {}):
      raise chains.Invalid("%s was not checked for release: check again" % _who(s))
    if checked[sid] != s["content_sha256"]:
      raise chains.Invalid("%s changed since it was checked for release" % _who(s))
    why = _approved(conn, s, n, overwrite)
    if why:
      raise chains.Invalid(why)


def _checked_now(conn, v):
  """{schedule id: schedule} of version *v*, which must still hold."""
  try:
    chains.check(conn, v["steps"])               # a schedule may have changed since
  except chains.Invalid as e:
    raise chains.Invalid("version %d no longer holds: %s" % (v["version"], e))
  return {sid: schedules.get(conn, sid) for sid in _builds(v["steps"])}


def _not_busy(conn, cid):
  busy = conn.execute("SELECT id FROM chain_runs WHERE chain_id = ? AND state = ?", (cid, RUNNING)).fetchone()
  if busy:
    raise chains.Invalid("run %d of this chain is still running" % busy["id"])


def _add_row(conn, rid, step, key, s, attempt, user, now):
  # Firing a release step holds it to this content of its schedule.
  conn.execute("INSERT INTO chain_run_steps (run_id, step, platform, variant, attempt, state, schedule_id,"
               " schedule_revision, schedule_sha256, requested_by, created_ms, updated_ms)"
               " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (rid, step) + cell(key) + (attempt, WAITING, s["id"], s["revision"], s["content_sha256"], user,
                                          now, now))


def start(conn, cid, user, mode="test", trigger="manual", overwrite=False, checked=None, version=None,
          rerun_of=None, actor=None, claim=None):
  """A new run of the chain's *version* (None: latest), every step and cell waiting;
  None when there is no such chain or version, Invalid when it cannot run now.
  *checked*: release_check's, never a client's; *overwrite* (release only); *claim*:
  ((last_fired_ms, days, time, mode, time_by) read, now) of a start by time: once."""
  if mode not in MODES:
    raise chains.Invalid("mode: one of %s" % ", ".join(MODES))
  if trigger not in TRIGGERS:
    raise chains.Invalid("trigger: one of %s" % ", ".join(TRIGGERS))
  if not isinstance(overwrite, bool) or (overwrite and mode != "release"):
    raise chains.Invalid("overwrite: true or false, true only for a release")
  now = db.now_ms()
  with db.transaction(conn):
    v = _version(conn, cid, version)
    if v is None:
      return None
    if claim and conn.execute("UPDATE chains SET last_fired_ms = ? WHERE id = ? AND last_fired_ms = ? AND"
                              " days = ? AND time = ? AND mode = ? AND time_by = ?",
                              (claim[1], cid) + tuple(claim[0])).rowcount != 1:
      return None                                # by time: its time changed meanwhile
    _not_busy(conn, cid)
    found = _checked_now(conn, v)
    if mode == "release":                        # what release_check saw, still so
      _holds(conn, v["steps"], found, checked, overwrite)
    rid = conn.execute("INSERT INTO chain_runs (chain_id, version, mode, overwrite, trigger,"
                       " started_by, created_ms, rerun_of) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (cid, v["version"], mode, int(overwrite), trigger, user, now, rerun_of)).lastrowid
    for st in v["steps"]:
      for key in st["cells"]:
        _add_row(conn, rid, st["name"], key, found[st["schedule"]], 1, user, now)
    events.append(conn, "chain.run_started", "chain:%d" % cid, actor or events.Actor("person", user),
                  {"run": rid, "version": v["version"], "mode": mode, "overwrite": overwrite,
                   "trigger": trigger, "rerun_of": rerun_of,
                   "for_communities": chains.communities(conn, v["steps"])})
  return get(conn, rid)


def rerun(conn, rid, user, overwrite=False, checked=None):
  """Run again what run *rid* ran: its chain's version, in its mode; None when there is
  no such run (or its chain was deleted). A release needs release_check of that version."""
  r = conn.execute("SELECT * FROM chain_runs WHERE id = ?", (int(rid),)).fetchone()
  if r is None:
    return None
  return start(conn, r["chain_id"], user, mode=r["mode"], overwrite=overwrite, checked=checked,
               version=r["version"], rerun_of=r["id"])


def _again(conn, run, v, cells):
  """The latest rows of *run* to retry: failed, not run or stopped, on *cells* (None: all)."""
  latest = _latest(conn, run["id"])
  keys = {schedules.cell_key(p, va) for _s, p, va in latest}
  if cells is not None and (not isinstance(cells, list) or not all(isinstance(c, str) for c in cells)
                            or not set(cells) <= keys):
    raise chains.Invalid("cells: a list of the run's cells")
  return [r for (_s, p, va), r in latest.items() if r["state"] in ("failed", NOT_RUN, STOPPED)
          and (cells is None or schedules.cell_key(p, va) in cells)]


def _again_steps(v, again):
  """*again* as steps, for _builds: one per row, its cell."""
  steps = {st["name"]: st for st in v["steps"]}
  return [dict(steps[r["step"]], cells=[schedules.cell_key(r["platform"], r["variant"])]) for r in again]


def retry_check(conn, rid, group_recipes, cells=None, **kw):
  """release_check of what retry(rid, cells) would build: (problems, checked)."""
  run = conn.execute("SELECT * FROM chain_runs WHERE id = ?", (int(rid),)).fetchone()
  v = _version(conn, run["chain_id"], run["version"]) if run else None
  if v is None:
    return ["no such run"], {}
  return release_check(conn, run["chain_id"], group_recipes, bool(run["overwrite"]), version=run["version"],
                       steps=_again_steps(v, _again(conn, run, v, cells)), **kw)


def retry(conn, rid, user, cells=None, checked=None):
  """Run *rid*'s failed lanes again: on each cell (of *cells*, None: all) every step
  that failed, was not run or was stopped gets a new attempt, waiting; the run runs
  again. None: no such run or chain. A release needs retry_check's *checked*."""
  now = db.now_ms()
  with db.transaction(conn):
    run = conn.execute("SELECT * FROM chain_runs WHERE id = ?", (int(rid),)).fetchone()
    v = _version(conn, run["chain_id"], run["version"]) if run else None
    if v is None:
      return None
    if run["state"] != RUNNING:
      _not_busy(conn, run["chain_id"])
    found = _checked_now(conn, v)
    again = _again(conn, run, v, cells)
    if not again:
      raise chains.Invalid("nothing failed to run again")
    steps = {st["name"]: st for st in v["steps"]}
    if run["mode"] == "release":
      _holds(conn, _again_steps(v, again), found, checked, bool(run["overwrite"]))
    for r in again:
      _add_row(conn, run["id"], r["step"], schedules.cell_key(r["platform"], r["variant"]),
               found[steps[r["step"]]["schedule"]], r["attempt"] + 1, user, now)
    conn.execute("UPDATE chain_runs SET state = ?, reason = '', finished_ms = 0 WHERE id = ?", (RUNNING, run["id"]))
    events.append(conn, "chain.run_retried", "chain:%d" % run["chain_id"], events.Actor("person", user),
                  {"run": run["id"], "steps": sorted({r["step"] for r in again}),
                   "cells": sorted({schedules.cell_key(r["platform"], r["variant"]) for r in again}),
                   "for_communities": chains.communities(conn, [steps[r["step"]] for r in again])})
  return get(conn, rid)


def get(conn, rid):
  """A run with its steps (by step order of its version, then cell and attempt), or None."""
  r = conn.execute("SELECT * FROM chain_runs WHERE id = ?", (int(rid),)).fetchone()
  if r is None:
    return None
  order = {st["name"]: i for i, st in enumerate(chains.version(conn, r["chain_id"], r["version"])["steps"])}
  rows = [dict(s, cell=schedules.cell_key(s["platform"], s["variant"]), drift=json.loads(s["drift"] or "null"),
               build_id=s["build_id"] or _build_of(conn, s), failures=failures_of(conn, s))
          for s in conn.execute("SELECT * FROM chain_run_steps WHERE run_id = ?", (r["id"],))]
  rows.sort(key=lambda s: (order[s["step"]], s["cell"], s["attempt"]))
  return dict(r, overwrite=bool(r["overwrite"]), steps=rows)


def listing(conn, cid, limit=50):
  """A chain's runs, newest first, without their steps."""
  rows = conn.execute("SELECT * FROM chain_runs WHERE chain_id = ? ORDER BY id DESC LIMIT ?",
                      (int(cid), max(1, min(int(limit), 500))))
  return [dict(r, overwrite=bool(r["overwrite"])) for r in rows]


# --- firing, the worker step ------------------------------------------------------

def _outcome(conn, row, when, mode, now):
  """Whether step *row* reached *when* on its cell: True, False (it never will) or
  None (not yet). Published is in the store, even if its pipeline then failed; cvmfs
  its pipeline passed (a test publishes nothing: in the store). Failed stays failed."""
  if row["state"] == STOPPED:
    return False
  r = conn.execute("SELECT * FROM schedule_runs WHERE id = ?", (row["schedule_run_id"] or 0,)).fetchone()
  if r is None:
    return False if row["state"] == NOT_RUN else None
  store = when == "published" or (when == "cvmfs" and mode != "release")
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


def _ready(conn, run, steps, now):
  """The waiting rows of *run* whose steps before them reached their condition on
  the same cell, by step name."""
  latest, out = _latest(conn, run["id"]), {}
  for (name, platform, variant), r in latest.items():
    before = [(latest.get((a["step"], platform, variant)), a["when"]) for a in steps[name]["after"]]
    if r["state"] == WAITING and all(b is not None and _outcome(conn, b, when, run["mode"], now)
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
      for r in latest.values():
        sr = conn.execute("SELECT state, reason, failed_at FROM schedule_runs WHERE id = ?",
                          (r["schedule_run_id"] or 0,)).fetchone()
        new = _FROM_RUN.get(sr["state"], r["state"]) if sr and r["state"] in (FIRED, "running") else r["state"]
        if new != r["state"]:
          why = (sr["failed_at"] or sr["reason"]) if new == "failed" else sr["reason"] if new == NOT_RUN else ""
          r.update(state=new, reason=why)
          changed[r["id"]] = r

      stopping = True                            # until a stop has gone down the whole lane
      while stopping:
        stopping = False
        for (name, platform, variant), r in latest.items():
          for a in steps[name]["after"] if r["state"] == WAITING else ():
            b = latest.get((a["step"], platform, variant))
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


def step(conn, reader, ref, tz, now=None):
  """The worker step: settle the running runs (a finished one frees its chain), start
  the chains whose time came, then fire what became ready, even when starting raised."""
  settle(conn, now)
  try:
    timed(conn, reader, ref, tz, now)
  finally:
    try:
      fired = fire(conn, reader, ref, tz, now)
    finally:
      report(conn, now)
  return fired


# --- by time ----------------------------------------------------------------------

def _group_recipes(conn, ch, reader, ref, cfgs):
  """{community dir: its ui-config's group_recipes} of the chain's schedules, read once
  per pass (Unbuildable: ''); another error raises: the chain is started on a later pass."""
  for sid in _builds(ch["latest"]["steps"]):
    s = schedules.get(conn, sid)
    if s is not None and s["community_dir"] not in cfgs:
      try:
        cfgs[s["community_dir"]] = str(nightlies.config(reader, s["community_dir"], ref)["community"]
                                       .get("group_recipes") or "")
      except nightlies.Unbuildable:
        cfgs[s["community_dir"]] = ""
  return lambda s: cfgs[s["community_dir"]]


def _not_started(conn, ch, at_ms, why, now):
  """The time *at_ms* of chain *ch* went by without a run, and why (once): a failure (first:
  it is recorded once per time), then an event."""
  if conn.execute("SELECT 1 FROM chains WHERE id = ? AND last_fired_ms = ?", (ch["id"], ch["last_fired_ms"])).fetchone():
    try:
      failures.record_chain(conn, "chain:%d:%d" % (ch["id"], at_ms), "chain " + ch["name"], "", "",
                            "chain %s: not started at its time (%s): %s" % (ch["name"], ch["mode"], why),
                            "chain:not_started", at_ms)
    except Exception as e:                         # the event still says it
      log.warning("chain %s: recording its failure: %s", ch["id"], e)
  with db.transaction(conn):
    if conn.execute("UPDATE chains SET last_fired_ms = ? WHERE id = ? AND last_fired_ms = ?",
                    (now, ch["id"], ch["last_fired_ms"])).rowcount != 1:
      return
    events.append(conn, "chain.not_started", "chain:%d" % ch["id"], events.Actor("schedule", "chain:%d" % ch["id"]),
                  {"why": why[:2000], "at_ms": at_ms, "mode": ch["mode"],
                   "for_communities": chains.communities(conn, ch["latest"]["steps"])})


def timed(conn, reader, ref, tz, now=None, get_tag=watches.tag, get_head=watches.head):
  """Start each chain whose time came since it last did, as by the admin who set its
  time; one missed for longer than nightlies.GRACE_MS, or that cannot start, is a
  chain.not_started event. Returns how many started; raises when GitLab could not be read."""
  now, started, cfgs, unread, t0 = now or db.now_ms(), 0, {}, [], time.monotonic()
  failed = {}                                      # repositories whose tags could not be read: why

  def read(f):
    once = _memo(f)                                # each tag read once in the pass

    def g(url, name):
      try:
        return once(url, name)
      except watches.WatchError as e:
        failed[url] = str(e)                       # each chain that needs it sees it
        raise
    return g
  get_tag, get_head = read(get_tag), read(get_head)
  for ch in chains.listing(conn):
    occ = schedules.occurrences(ch, ch["last_fired_ms"], now, tz) if ch["days"] else []
    if not occ:
      continue
    at = occ[-1][1]
    if now - at > nightlies.GRACE_MS:
      _not_started(conn, ch, at, "not started in time: the orchestrator was not running, or the"
                                 " console's configuration or the tags could not be read", now)
      continue
    checked = None
    if ch["mode"] == "release":                    # reads tags: before the write lock
      if time.monotonic() - t0 > PASS_S:
        continue                                   # its turn on the next pass, within the grace
      try:
        group_recipes = _group_recipes(conn, ch, reader, ref, cfgs)
      except Exception as e:                       # GitLab: a later pass
        unread.append("chain %d: %s" % (ch["id"], e))
        continue
      failed.clear()
      problems, checked = release_check(conn, ch["id"], group_recipes, False, get_tag, get_head)
      if failed:                                   # a tag could not be read: a later pass
        unread.append("chain %d: the tags: %s" % (ch["id"], "; ".join(sorted(failed.values()))[:500]))
        continue
      if problems:
        _not_started(conn, ch, at, "; ".join(problems), now)
        continue
    try:
      seen = tuple(ch[k] for k in ("last_fired_ms", "days", "time", "mode", "time_by"))
      if start(conn, ch["id"], ch["time_by"], mode=ch["mode"], trigger="time", checked=checked,
               actor=events.Actor("schedule", "chain:%d" % ch["id"]), claim=(seen, now)):
        started += 1
    except chains.Invalid as e:
      _not_started(conn, ch, at, str(e), now)
  if unread:
    raise RuntimeError("chains not started yet, their configuration or tags unread: %s" % "; ".join(unread))
  return started


def _not_run(conn, rid, rows, why, now):
  with db.transaction(conn):
    if not conn.execute("SELECT 1 FROM chain_runs WHERE id = ? AND state = ?", (rid, RUNNING)).fetchone():
      return
    for r in rows:
      conn.execute("UPDATE chain_run_steps SET state = ?, reason = ?, updated_ms = ? WHERE id = ?"
                   " AND state = ?", (NOT_RUN, why[:500], now, r["id"], WAITING))


def fire(conn, reader, ref, tz, now=None):
  """The worker step: each running run's steps whose steps before them reached
  their condition, cell by cell, fired as chain runs of their schedules (a release
  step only on the content it started with). Returns how many steps fired."""
  now = now or db.now_ms()
  fired, cfgs, unread = 0, {}, set()
  for run in conn.execute("SELECT * FROM chain_runs WHERE state = ? ORDER BY id", (RUNNING,)).fetchall():
    steps = {st["name"]: st for st in chains.version(conn, run["chain_id"], run["version"])["steps"]}
    for name, rows in _ready(conn, run, steps, now).items():
      s = schedules.get(conn, steps[name]["schedule"])
      if s is None:
        _not_run(conn, run["id"], rows, "its schedule is gone", now)
        continue
      # A cell where a chain build of this schedule still runs waits for it.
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
      fired += _fire(conn, run["id"], name, rows, s["id"], s["revision"], cfgs[s["community_dir"]], ref, tz, now)
  if unread:
    raise RuntimeError("the console's configuration could not be read for %s" % ", ".join(sorted(unread)))
  return fired


def _why_not(run, s, row):
  """Why a release step cannot fire on schedule *s* as it is now, or ''."""
  if run["mode"] != "release":
    return ""
  if s["content_sha256"] != row["schedule_sha256"]:
    return "its schedule changed since the run started"
  if run["overwrite"] and s["publish_path"] == "staged":
    return "its schedule publishes on the staged path, which cannot replace"
  return ""


def _fire(conn, rid, name, rows, sid, revision, cfg, ref, tz, now):
  with db.transaction(conn):
    run = conn.execute("SELECT * FROM chain_runs WHERE id = ? AND state = ?", (rid, RUNNING)).fetchone()
    s = schedules.get(conn, sid)
    if run is None or s is None or s["revision"] != revision:
      return 0                                       # changed while the configuration was read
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
    nightlies.fire_night(
        conn, dict(s, replace_on_conflict="true") if run["overwrite"] else s, night,
        [(r["platform"], r["variant"]) for r in rows], cfg, ref,
        "chain %d run %d: %s" % (run["chain_id"], rid, name), now,
        fired_by="chain", trigger=run["mode"], by=", ".join(sorted({r["requested_by"] or run["started_by"]
                                                                     for r in rows})))
    cells = []
    for r in rows:
      sr = conn.execute("SELECT id, state, reason FROM schedule_runs WHERE schedule_id = ? AND night = ? AND"
                        " platform = ? AND variant = ? AND fired_by = 'chain' AND created_ms = ?"
                        " ORDER BY attempt DESC LIMIT 1", (s["id"], night, r["platform"], r["variant"], now)
                        ).fetchone()
      if sr is None:                                 # not fired: tried again on a later pass
        continue
      state, reason = (FIRED, "") if sr["state"] != "not_run" else (NOT_RUN, sr["reason"])
      conn.execute("UPDATE chain_run_steps SET state = ?, reason = ?, schedule_run_id = ?,"
                   " schedule_revision = ?, schedule_sha256 = ?, fired_ms = ?, updated_ms = ? WHERE id = ?",
                   (state, reason[:500], sr["id"], s["revision"], s["content_sha256"], now, now, r["id"]))
      if state == FIRED:
        cells.append(schedules.cell_key(r["platform"], r["variant"]))
    if cells:
      events.append(conn, "chain.step_fired", "chain:%d" % run["chain_id"], events.WORKER,
                    {"run": rid, "step": name, "schedule": s["id"], "cells": cells,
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
  before it on its cell are in the store, records its build and the packages both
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
                             every)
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
      b = next((b for b in reversed(every.get((a["step"], row["platform"], row["variant"]), []))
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
    sch = schedules.get(conn, r["schedule_id"]) or {"package": "", "version": ""}
    # The cell is the failure's platform, not in the excerpt: one cause, one issue.
    excerpt = "chain %s run %d (%s), step %s, attempt %d: not run: %s" % (
        r["chain"], r["run_id"], r["mode"], r["step"], r["attempt"], r["reason"])
    try:
      n += failures.record_chain(conn, _key(r), sch["package"] or "chain " + r["chain"], sch["version"],
                                 schedules.cell_key(r["platform"], r["variant"]), excerpt, "chain:not_run",
                                 r["updated_ms"], r["pipeline"] or 0)[0] is not None
      with db.transaction(conn):
        conn.execute("UPDATE chain_run_steps SET reported_ms = ? WHERE id = ?", (now, r["id"]))
    except Exception as e:                         # tried again on the next pass
      log.warning("chain run %s step %s: recording its failure: %s", r["run_id"], r["step"], e)
  return n


def failures_of(conn, row):
  """The failures recorded for step *row*: its build pipeline's and its own."""
  sr = conn.execute("SELECT pipeline_id FROM schedule_runs WHERE id = ?", (row["schedule_run_id"] or 0,)).fetchone()
  return [f["id"] for f in conn.execute("SELECT id FROM failures WHERE job_id = ? OR (pipeline_id = ? AND ? != 0)"
                                        " ORDER BY id", (failures.certify_job_id(_key(row)),
                                                         (sr and sr["pipeline_id"]) or 0,
                                                         (sr and sr["pipeline_id"]) or 0))]
