# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Chains (pipelines), for the overall admins and, of one community's jobs only, its
admins (api._chain_rights): steps, each building cells (platform +
variant) of one of the chain's own jobs (copied from a community's, jobs.copy_into)
after the steps before it on the same cells, or in the same lanes (under). Steps are kept
as versions, only ever added; each change is an event naming the communities acted for.
"""

import hashlib
import json
import re

from .. import build_args
from . import db, events, jobs, schedules

_NAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9 ._+()-]{0,98}[A-Za-z0-9._+()-])?", re.ASCII)
_STEP = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)
CONDITIONS = ("succeeded", "published", "cvmfs")
MAX_STEPS = 32
_LANE = re.compile(r"(?:^|::)((?:gcc|clang)\d*::(?:opt|dbg))(?:::|$)")


class Invalid(ValueError):
  """Steps that cannot be stored: why, for the person editing them."""


class Busy(Invalid):
  """A run of the chain is still running."""


class Conflict(Exception):
  """A newer version was saved since the one the change was made to."""


def lane(variant):
  """A variant's compiler and build type (lhcb::gcc14::opt: gcc14::opt), else itself."""
  m = _LANE.search(variant)
  return m.group(1) if m else variant


def under(key, keys):
  """The cell of *keys* that cell *key* builds on: itself, else the one on its platform
  in its lane (a community's variant of the same compiler and build type); None if
  there is none or more than one."""
  if key in keys:
    return key
  platform, _, variant = key.partition(" ")
  same = [k for k in keys if k.partition(" ")[0] == platform and lane(k.partition(" ")[2]) == lane(variant)]
  return same[0] if len(same) == 1 else None


def check(conn, p, cid=None):
  """The steps to store from the request *p* (a list), or Invalid. Each names a job
  of pipeline *cid* (None: of a community, for create). Steps keep their order;
  cells and dependencies are sorted."""
  if not isinstance(p, list) or not 1 <= len(p) <= MAX_STEPS:
    raise Invalid("steps: a list of 1-%d steps" % MAX_STEPS)
  steps, cells, found = [], {}, {}
  for i, q in enumerate(p):
    where = "step %d" % (i + 1)
    if not isinstance(q, dict) or set(q) - {"name", "job", "cells", "after", "stages"}:
      raise Invalid("%s: an object with name, job, cells, after and stages" % where)
    name = q.get("name")
    if not isinstance(name, str) or not _STEP.fullmatch(name):
      raise Invalid("%s: name: 1-64 letters, digits and ._-" % where)
    if name in cells:
      raise Invalid("%s: name: %r is already a step" % (where, name))
    sid = q.get("job")
    ok = isinstance(sid, int) and not isinstance(sid, bool) and 0 < sid < 2 ** 63
    s = jobs.get(conn, sid) if ok else None
    if s is None or s["chain_id"] != cid:
      raise Invalid("%s: job: %r is not a job of %s" % (name, sid, "this workflow" if cid else "a community"))
    builds = {jobs.cell_key(*c) for c in jobs.cells(s)}
    want = q.get("cells")
    if want is None:
      want = sorted(builds)
    if (not isinstance(want, list) or not want or not all(isinstance(c, str) for c in want)
            or len(set(want)) != len(want)):
      raise Invalid("%s: cells: a list of different cells of the job" % name)
    if set(want) - builds:
      raise Invalid("%s: cells: %s not built by job %r"
                    % (name, ", ".join(sorted(set(want) - builds)), s["name"]))
    after = q.get("after", [])
    if not isinstance(after, list) or not all(
            isinstance(a, dict) and set(a) == {"step", "when"} for a in after):
      raise Invalid("%s: after: a list of {step, when}" % name)
    for a in after:
      if a["when"] not in CONDITIONS:
        raise Invalid("%s: after: when is one of %s" % (name, ", ".join(CONDITIONS)))
      if not isinstance(a["step"], str):
        raise Invalid("%s: after: step: a step's name" % name)
    if len({a["step"] for a in after}) != len(after):
      raise Invalid("%s: after: each step once" % name)
    stages = q.get("stages", list(schedules.MODES))
    if (not isinstance(stages, list) or not stages or not all(isinstance(m, str) for m in stages)
            or len(set(stages)) != len(stages) or not set(stages) <= set(schedules.MODES)):
      raise Invalid("%s: stages: the stages it runs in, of %s" % (name, ", ".join(schedules.MODES)))
    cells[name], found[name] = set(want), s
    steps.append({"name": name, "job": sid, "cells": sorted(want),
                  "after": sorted((dict(a) for a in after), key=lambda a: a["step"])})
    if set(stages) != set(schedules.MODES):     # only when not all: older versions stay the same
      steps[-1]["stages"] = [m for m in schedules.MODES if m in stages]

  # A dependency names a step of the chain that builds every cell of this one, or one in its lane.
  for st in steps:
    for a in st["after"]:
      if a["step"] not in cells or a["step"] == st["name"]:
        raise Invalid("%s: after: %r is not another step" % (st["name"], a["step"]))
      missing = {c for c in cells[st["name"]] if under(c, cells[a["step"]]) is None}
      if missing:
        raise Invalid("%s: after %s: %s not built by %s, nor just one cell on its platform with its"
                      " compiler and build type" % (st["name"], a["step"], ", ".join(sorted(missing)), a["step"]))
      if a["when"] == "cvmfs" and not found[a["step"]]["cvmfs"]:
        raise Invalid("%s: after %s: cvmfs, but job %r does not publish to CVMFS" % (
            st["name"], a["step"], found[a["step"]]["name"]))
  _no_cycle(steps)
  return steps


def _no_cycle(steps):
  before = {st["name"]: [a["step"] for a in st["after"]] for st in steps}
  done, path = set(), []

  def visit(name):
    if name in path:
      raise Invalid("after: a cycle: %s" % " after ".join(path[path.index(name):] + [name]))
    if name not in done:
      path.append(name)
      for b in before[name]:
        visit(b)
      path.pop()
      done.add(name)
  for name in before:
    visit(name)


MAX_GOALS = 16
LAYERS = ("all",) + schedules.MODES          # a goal's variables for every stage, then per stage
TAG = jobs.REF_TAG                           # release=refs/tags/X: the tag X, not a branch
_TAG_NAME = jobs.REF_TAG_NAME


def check_goals(p, steps):
  """The goals to store from the request *p*: {goal: {step: {layer: {var: value}}}},
  each naming steps of *steps*; empty layers and steps dropped. A value refs/tags/X
  only for `release`."""
  if p is None:
    return {}
  if not isinstance(p, dict) or len(p) > MAX_GOALS:
    raise Invalid("goals: up to %d named goals" % MAX_GOALS)
  names, out = {st["name"] for st in steps}, {}
  for goal, per in sorted(p.items()):
    if not isinstance(goal, str) or not _STEP.fullmatch(goal):
      raise Invalid("goals: %r: a name of 1-64 letters, digits and ._-" % (goal,))
    if not isinstance(per, dict) or set(per) - names:
      raise Invalid("goal %s: an object of this version's steps (%s)" % (goal, ", ".join(sorted(set(per) - names))
                                                                        if isinstance(per, dict) else "not one"))
    g = {}
    for step, layers in sorted(per.items()):
      if not isinstance(layers, dict) or set(layers) - set(LAYERS):
        raise Invalid("goal %s, step %s: its variables by %s" % (goal, step, ", ".join(LAYERS)))
      for layer, sv in layers.items():
        if not isinstance(sv, dict) or len(sv) > 32 or not all(
                isinstance(k, str) and jobs.SET_KEY.fullmatch(k) and isinstance(v, str) and jobs.SET_VALUE.fullmatch(v)
                for k, v in sv.items()):
          raise Invalid("goal %s, step %s, %s: up to 32 variables, name=value without spaces" % (goal, step, layer))
        for k, v in sv.items():
          if v.startswith(TAG) and (k != "release" or not _TAG_NAME.fullmatch(v[len(TAG):]) or ".." in v):
            raise Invalid("goal %s, step %s, %s: %s=%s: refs/tags/<tag> is for release only" % (goal, step, layer, k, v))
        why = build_args.problem([w for k, v in sv.items() for w in ("--set", jobs.bits_set(k, v))])
        if why:                                  # as the build's pipeline checks it
          raise Invalid("goal %s, step %s, %s: %s" % (goal, step, layer, why))
      kept = {layer: dict(sorted(layers[layer].items())) for layer in LAYERS if layers.get(layer)}
      if kept:
        g[step] = kept
    out[goal] = g
  return out


def goal_set(version, goal, step, mode):
  """The variables goal *goal* of *version* sets for *step* in a run of stage *mode*:
  its every-stage layer, then its *mode* layer ({} without a goal)."""
  layers = (version.get("goals") or {}).get(goal, {}).get(step, {}) if goal else {}
  return dict(layers.get("all", {}), **layers.get(mode, {}))


def content_sha256(steps, goals=None):
  """A version's hash: its steps, and its goals when it has some (an older version's stays)."""
  text = json.dumps({"steps": steps, "goals": goals} if goals else steps, sort_keys=True, separators=(",", ":"))
  return hashlib.sha256(text.encode()).hexdigest()


def owners(conn, cid):
  """The communities whose jobs chain *cid* has copies of (its own jobs, not deleted)."""
  return jobs.chain_owners(conn, cid)


def runs_in(step, mode):
  """Whether *step* runs in a run of stage *mode* (else it is skipped)."""
  return mode in step.get("stages", schedules.MODES)


def communities(conn, steps):
  """The communities whose jobs *steps* build (a deleted job's too)."""
  ids = sorted({st["job"] for st in steps})
  rows = conn.execute("SELECT DISTINCT community FROM jobs WHERE id IN (%s)"
                      % ",".join("?" * len(ids)), ids)
  return sorted(r["community"] for r in rows)


# --- the rows -------------------------------------------------------------------

def get(conn, cid):
  """A chain with its latest version, or None."""
  r = conn.execute("SELECT * FROM chains WHERE id = ? AND deleted_ms = 0", (int(cid),)).fetchone()
  return dict(r, latest=version(conn, cid)) if r else None


def version(conn, cid, n=None):
  """Version *n* of a chain (None: the latest), or None."""
  q, args = "SELECT * FROM chain_versions WHERE chain_id = ?", [int(cid)]
  if n is not None:
    q, args = q + " AND version = ?", args + [int(n)]
  r = conn.execute(q + " ORDER BY version DESC LIMIT 1", args).fetchone()
  return dict(r, steps=json.loads(r["steps"]), goals=json.loads(r["goals"] or "{}")) if r else None


def versions(conn, cid):
  """A chain's versions, newest first, without their steps."""
  return [dict(r) for r in conn.execute("SELECT version, content_sha256, created_by, created_ms FROM chain_versions"
                                        " WHERE chain_id = ? ORDER BY version DESC", (int(cid),))]


def listing(conn):
  return [get(conn, r["id"]) for r in
          conn.execute("SELECT id FROM chains WHERE deleted_ms = 0 ORDER BY name COLLATE NOCASE, id")]


def _add_version(conn, cid, n, steps, user, goals=None):
  conn.execute("INSERT INTO chain_versions (chain_id, version, steps, goals, content_sha256, created_by,"
               " created_ms) VALUES (?, ?, ?, ?, ?, ?, ?)",
               (cid, n, json.dumps(steps), json.dumps(goals or {}), content_sha256(steps, goals), user, db.now_ms()))
  events.append(conn, "chain.version_saved", "chain:%d" % cid, events.Actor("person", user),
                dict({"version": n, "steps": steps, "for_communities": communities(conn, steps)},
                     **({"goals": goals} if goals else {})))


def create(conn, name, p, user, goals=None):
  """A new chain with the steps of the request *p* (and its *goals*) as its version 1,
  each step's community job copied as the chain's own (jobs.copy_into)."""
  if not isinstance(name, str) or not _NAME.fullmatch(name):
    raise Invalid("name: 1-100 letters, digits, spaces and ._+()-, not ending in a space")
  with db.transaction(conn):              # checked here: a job may change meanwhile
    steps = check(conn, p)
    goals = check_goals(goals, steps)
    if conn.execute("SELECT 1 FROM chains WHERE name = ? COLLATE NOCASE AND deleted_ms = 0",
                    (name,)).fetchone():
      raise Invalid("name: there is a workflow %r already" % name)
    cid = conn.execute("INSERT INTO chains (name, created_by, created_ms) VALUES (?, ?, ?)",
                       (name, user, db.now_ms())).lastrowid
    events.append(conn, "chain.created", "chain:%d" % cid, events.Actor("person", user),
                  {"name": name, "for_communities": communities(conn, steps)})
    copies = {}
    for st in steps:
      if st["job"] not in copies:
        copies[st["job"]] = jobs.copy_into(conn, cid, jobs.get(conn, st["job"]), user)
      st["job"] = copies[st["job"]]
    _add_version(conn, cid, 1, steps, user, goals)
  return get(conn, cid)


def save(conn, cid, p, user, based_on, only=None, goals=None):
  """Add the steps of the request *p* and its *goals* (None: the latest's) as the chain's
  next version; Conflict when *based_on* is no longer its latest, Invalid when unchanged
  or (*only*: a community's admin saves it) when it builds jobs of another community.
  None: no chain."""
  if isinstance(based_on, bool) or not isinstance(based_on, int):
    raise Invalid("based_on: the version the change is made to")
  with db.transaction(conn):
    ch = get(conn, cid)
    if ch is None:
      return None
    steps = check(conn, p, ch["id"])
    jobs.only_of(conn, ch["id"], only)
    latest = ch["latest"]
    if based_on != latest["version"]:
      raise Conflict("a version %d was saved since version %d" % (latest["version"], based_on))
    if goals is None:                            # kept: a step they name renamed or gone is said
      names = {st["name"] for st in steps}
      gone = sorted("%s/%s" % (g, k) for g, per in latest["goals"].items() for k in per if k not in names)
      if gone:
        raise Invalid("goals: %s name steps no longer there: change the goals too" % ", ".join(gone))
      goals = latest["goals"]
    goals = check_goals(goals, steps)
    used = sorted({w["goal"] for w in schedules.of_chain(conn, ch["id"]) if w["goal"] and w["goal"] not in goals})
    if used:
      raise Invalid("goals: %s used by a schedule: change it first" % ", ".join(used))
    if content_sha256(steps, goals) == latest["content_sha256"]:
      raise Invalid("steps and goals: the same as version %d" % latest["version"])
    _add_version(conn, ch["id"], latest["version"] + 1, steps, user, goals)
  return get(conn, cid)


def delete(conn, cid, user, only=None):
  """Gone from the list; its versions and runs stay. False when there is none,
  Invalid while it runs or (*only*: jobs.only_of) builds another community's jobs."""
  with db.transaction(conn):
    ch = get(conn, cid)
    if ch is None:
      return False
    jobs.only_of(conn, ch["id"], only)
    busy = conn.execute("SELECT id FROM chain_runs WHERE chain_id = ? AND state = 'running'",
                        (ch["id"],)).fetchone()
    if busy:
      raise Busy("run %d of this workflow is still running" % busy["id"])
    conn.execute("UPDATE chains SET deleted_ms = ? WHERE id = ?", (db.now_ms(), ch["id"]))
    for t in ("schedules", "jobs"):               # its schedules and jobs with it
      conn.execute("UPDATE %s SET deleted_ms = ?, updated_by = ?, updated_ms = ? WHERE chain_id = ? AND"
                   " deleted_ms = 0" % t, (db.now_ms(), user, db.now_ms(), ch["id"]))
    events.append(conn, "chain.deleted", "chain:%d" % ch["id"], events.Actor("person", user),
                  {"name": ch["name"], "version": ch["latest"]["version"],
                   "for_communities": communities(conn, ch["latest"]["steps"])})
  return True


def _schedule_of(conn, cid, sid):
  ch = get(conn, cid)
  w = schedules.get(conn, sid) if ch else None
  return (ch, w) if w and w["chain_id"] == ch["id"] else (None, None)


def _schedule_event(conn, kind, ch, user, sid, before, after):
  events.append(conn, kind, "chain:%d" % ch["id"], events.Actor("person", user),
                {"schedule": sid, "before": before, "after": after,
                 "for_communities": communities(conn, ch["latest"]["steps"])})


def _has_goal(ch, w):
  if w["goal"] and w["goal"] not in ch["latest"]["goals"]:
    raise Invalid("goal: %r is not a goal of version %d" % (w["goal"], ch["latest"]["version"]))


def add_schedule(conn, cid, w, user, only=None):
  """Pipeline *cid*'s new schedule *w* (schedules.check, owner chain): its runs start
  in its mode as by *user* (also once removed from the admins). None: no pipeline.
  *only*: jobs.only_of."""
  with db.transaction(conn):
    ch = get(conn, cid)
    if ch is None:
      return None
    jobs.only_of(conn, ch["id"], only)
    if len(schedules.of_chain(conn, ch["id"])) >= jobs.MAX_SCHEDULES:
      raise Invalid("schedules: at most %d a workflow" % jobs.MAX_SCHEDULES)
    _has_goal(ch, w)
    schedules.unshared(conn, w, chain_id=ch["id"])
    sid = schedules.add(conn, w, user, db.now_ms(), chain_id=ch["id"])
    new = schedules.get(conn, sid)
    _schedule_event(conn, "schedule.added", ch, user, sid, None, new)
  return new


def change_schedule(conn, cid, sid, p, user, only=None):
  """Pipeline *cid*'s schedule *sid* changed as the request *p* says (schedules.check:
  what it leaves out stays), its runs then as by *user*; a new time does not run those
  gone by. None: no such schedule of the pipeline. *only*: jobs.only_of."""
  with db.transaction(conn):
    ch, old = _schedule_of(conn, cid, sid)
    if old is None:
      return None
    jobs.only_of(conn, ch["id"], only)
    w = schedules.check(p, "chain", old)
    if w["goal"] != old["goal"]:                 # one kept may have gone from a later version: its runs say so
      _has_goal(ch, w)
    schedules.unshared(conn, w, sid, chain_id=ch["id"])
    schedules.change(conn, old, w, user, db.now_ms())
    new = schedules.get(conn, sid)
    _schedule_event(conn, "schedule.changed", ch, user, sid, old, new)
  return new


def remove_schedule(conn, cid, sid, user, only=None):
  """Pipeline *cid*'s schedule *sid* removed; False: no such schedule of the pipeline.
  *only*: jobs.only_of."""
  with db.transaction(conn):
    ch, old = _schedule_of(conn, cid, sid)
    if old is None:
      return False
    jobs.only_of(conn, ch["id"], only)
    schedules.remove(conn, sid, user, db.now_ms())
    _schedule_event(conn, "schedule.removed", ch, user, sid, old, None)
  return True


def delete_job(conn, cid, jid, user, only=None):
  """Pipeline *cid*'s job *jid* removed; Conflict while its latest version, or that of
  its running run, builds it. False: no such job of the pipeline. *only*: jobs.only_of."""
  with db.transaction(conn):
    ch, j = get(conn, cid), jobs.get(conn, jid)
    if ch is None or j is None or j["chain_id"] != ch["id"]:
      return False
    jobs.only_of(conn, ch["id"], only)
    run = conn.execute("SELECT version FROM chain_runs WHERE chain_id = ? AND state = 'running'",
                       (ch["id"],)).fetchone()
    for v in [ch["latest"]] + ([version(conn, ch["id"], run["version"])] if run else []):
      used = [st["name"] for st in v["steps"] if st["job"] == j["id"]]
      if used:
        raise Conflict("job %r: step %s of version %d builds it" % (j["name"], ", ".join(used), v["version"]))
    jobs.delete_in(conn, j, user)
  return True
