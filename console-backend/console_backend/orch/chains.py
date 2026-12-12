# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Chains (pipelines), for the overall admins: steps, each building cells (platform +
variant) of one of the chain's own jobs (copied from a community's, jobs.copy_into)
after the steps before it on the same cells. Steps are kept
as versions, only ever added; each change is an event naming the communities acted for.
"""

import hashlib
import json
import re

from . import db, events, jobs, schedules

_NAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9 ._+()-]{0,98}[A-Za-z0-9._+()-])?", re.ASCII)
_STEP = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)
CONDITIONS = ("succeeded", "published", "cvmfs")
MAX_STEPS = 32


class Invalid(ValueError):
  """Steps that cannot be stored: why, for the person editing them."""


class Busy(Invalid):
  """A run of the chain is still running."""


class Conflict(Exception):
  """A newer version was saved since the one the change was made to."""


def check(conn, p, cid=None):
  """The steps to store from the request *p* (a list), or Invalid. Each names a job
  of pipeline *cid* (None: of a community, for create). Steps keep their order;
  cells and dependencies are sorted."""
  if not isinstance(p, list) or not 1 <= len(p) <= MAX_STEPS:
    raise Invalid("steps: a list of 1-%d steps" % MAX_STEPS)
  steps, cells, found = [], {}, {}
  for i, q in enumerate(p):
    where = "step %d" % (i + 1)
    if not isinstance(q, dict) or set(q) - {"name", "schedule", "cells", "after"}:
      raise Invalid("%s: an object with name, schedule, cells and after" % where)
    name = q.get("name")
    if not isinstance(name, str) or not _STEP.fullmatch(name):
      raise Invalid("%s: name: 1-64 letters, digits and ._-" % where)
    if name in cells:
      raise Invalid("%s: name: %r is already a step" % (where, name))
    sid = q.get("schedule")
    ok = isinstance(sid, int) and not isinstance(sid, bool) and 0 < sid < 2 ** 63
    s = jobs.get(conn, sid) if ok else None
    if s is None or s["chain_id"] != cid:
      raise Invalid("%s: schedule: %r is not a job of %s" % (name, sid, "this pipeline" if cid else "a community"))
    builds = {jobs.cell_key(*c) for c in jobs.cells(s)}
    want = q.get("cells")
    if want is None:
      want = sorted(builds)
    if (not isinstance(want, list) or not want or not all(isinstance(c, str) for c in want)
            or len(set(want)) != len(want)):
      raise Invalid("%s: cells: a list of different cells of the schedule" % name)
    if set(want) - builds:
      raise Invalid("%s: cells: %s not built by schedule %r"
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
    cells[name], found[name] = set(want), s
    steps.append({"name": name, "schedule": sid, "cells": sorted(want),
                  "after": sorted((dict(a) for a in after), key=lambda a: a["step"])})

  # A dependency names a step of the chain that builds every cell of this one.
  for st in steps:
    for a in st["after"]:
      if a["step"] not in cells or a["step"] == st["name"]:
        raise Invalid("%s: after: %r is not another step" % (st["name"], a["step"]))
      missing = cells[st["name"]] - cells[a["step"]]
      if missing:
        raise Invalid("%s: after %s: %s not built by %s" % (
            st["name"], a["step"], ", ".join(sorted(missing)), a["step"]))
      if a["when"] == "cvmfs" and not found[a["step"]]["cvmfs"]:
        raise Invalid("%s: after %s: cvmfs, but schedule %r does not publish to CVMFS" % (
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


def content_sha256(steps):
  text = json.dumps(steps, sort_keys=True, separators=(",", ":"))
  return hashlib.sha256(text.encode()).hexdigest()


def communities(conn, steps):
  """The communities whose schedules *steps* use (a deleted schedule's too)."""
  ids = sorted({st["schedule"] for st in steps})
  rows = conn.execute("SELECT DISTINCT community FROM jobs WHERE id IN (%s)"
                      % ",".join("?" * len(ids)), ids)
  return sorted(r["community"] for r in rows)


# --- the rows -------------------------------------------------------------------

def get(conn, cid):
  """A chain with its latest version, or None; its first schedule of each kind as its
  own fields (days, time, mode, time_by; watch, watch_mode, watch_by), as the API shows it."""
  r = conn.execute("SELECT * FROM chains WHERE id = ? AND deleted_ms = 0", (int(cid),)).fetchone()
  if r is None:
    return None
  by = {}
  for w in schedules.of_chain(conn, r["id"]):
    by.setdefault(w["kind"], w)
  n, c = by.get("nightly"), by.get("ci")
  return dict(r, latest=version(conn, cid), days=n["days"] if n else 0, time=n["time"] if n else "",
              mode=n["mode"] if n else "test", time_by=n["set_by"] if n else "",
              last_fired_ms=n["last_fired_ms"] if n else 0, watch=c["watch"] if c else "",
              watch_mode=c["mode"] if c else "test", watch_by=c["set_by"] if c else "")


def version(conn, cid, n=None):
  """Version *n* of a chain (None: the latest), or None."""
  q, args = "SELECT * FROM chain_versions WHERE chain_id = ?", [int(cid)]
  if n is not None:
    q, args = q + " AND version = ?", args + [int(n)]
  r = conn.execute(q + " ORDER BY version DESC LIMIT 1", args).fetchone()
  return dict(r, steps=json.loads(r["steps"])) if r else None


def versions(conn, cid):
  """A chain's versions, newest first, without their steps."""
  return [dict(r) for r in conn.execute("SELECT version, content_sha256, created_by, created_ms FROM chain_versions"
                                        " WHERE chain_id = ? ORDER BY version DESC", (int(cid),))]


def listing(conn):
  return [get(conn, r["id"]) for r in
          conn.execute("SELECT id FROM chains WHERE deleted_ms = 0 ORDER BY name COLLATE NOCASE, id")]


def _add_version(conn, cid, n, steps, user):
  conn.execute("INSERT INTO chain_versions (chain_id, version, steps, content_sha256, created_by,"
               " created_ms) VALUES (?, ?, ?, ?, ?, ?)",
               (cid, n, json.dumps(steps), content_sha256(steps), user, db.now_ms()))
  events.append(conn, "chain.version_saved", "chain:%d" % cid, events.Actor("person", user),
                {"version": n, "steps": steps, "for_communities": communities(conn, steps)})


def create(conn, name, p, user):
  """A new chain with the steps of the request *p* as its version 1, each step's
  community job copied as the chain's own (jobs.copy_into)."""
  if not isinstance(name, str) or not _NAME.fullmatch(name):
    raise Invalid("name: 1-100 letters, digits, spaces and ._+()-, not ending in a space")
  with db.transaction(conn):              # checked here: a schedule may change meanwhile
    steps = check(conn, p)
    if conn.execute("SELECT 1 FROM chains WHERE name = ? COLLATE NOCASE AND deleted_ms = 0",
                    (name,)).fetchone():
      raise Invalid("name: there is a chain %r already" % name)
    cid = conn.execute("INSERT INTO chains (name, created_by, created_ms) VALUES (?, ?, ?)",
                       (name, user, db.now_ms())).lastrowid
    events.append(conn, "chain.created", "chain:%d" % cid, events.Actor("person", user),
                  {"name": name, "for_communities": communities(conn, steps)})
    copies = {}
    for st in steps:
      if st["schedule"] not in copies:
        copies[st["schedule"]] = jobs.copy_into(conn, cid, jobs.get(conn, st["schedule"]), user)
      st["schedule"] = copies[st["schedule"]]
    _add_version(conn, cid, 1, steps, user)
  return get(conn, cid)


def save(conn, cid, p, user, based_on):
  """Add the steps of the request *p* as the chain's next version; Conflict when
  *based_on* is no longer its latest, Invalid when unchanged. None: no chain."""
  if isinstance(based_on, bool) or not isinstance(based_on, int):
    raise Invalid("based_on: the version the change is made to")
  with db.transaction(conn):
    ch = get(conn, cid)
    if ch is None:
      return None
    steps = check(conn, p, ch["id"])
    latest = ch["latest"]
    if based_on != latest["version"]:
      raise Conflict("a version %d was saved since version %d" % (latest["version"], based_on))
    if content_sha256(steps) == latest["content_sha256"]:
      raise Invalid("steps: the same as version %d" % latest["version"])
    _add_version(conn, ch["id"], latest["version"] + 1, steps, user)
  return get(conn, cid)


def delete(conn, cid, user):
  """Gone from the list; its versions and runs stay. False when there is none,
  Invalid while it runs."""
  with db.transaction(conn):
    ch = get(conn, cid)
    if ch is None:
      return False
    busy = conn.execute("SELECT id FROM chain_runs WHERE chain_id = ? AND state = 'running'",
                        (ch["id"],)).fetchone()
    if busy:
      raise Busy("run %d of this chain is still running" % busy["id"])
    conn.execute("UPDATE chains SET deleted_ms = ? WHERE id = ?", (db.now_ms(), ch["id"]))
    for t in ("schedules", "jobs"):               # its schedules and jobs with it
      conn.execute("UPDATE %s SET deleted_ms = ?, updated_by = ?, updated_ms = ? WHERE chain_id = ? AND"
                   " deleted_ms = 0" % t, (db.now_ms(), user, db.now_ms(), ch["id"]))
    events.append(conn, "chain.deleted", "chain:%d" % ch["id"], events.Actor("person", user),
                  {"name": ch["name"], "version": ch["latest"]["version"],
                   "for_communities": communities(conn, ch["latest"]["steps"])})
  return True


def _set(conn, cid, kind, want, user, last):
  """Within the caller's transaction: the pipeline's one schedule of *kind* becomes
  *want* (None: none), set by *user*; a time's last fire *last*."""
  now, old = db.now_ms(), [w for w in schedules.of_chain(conn, cid) if w["kind"] == kind]
  for w in old[1:] + (old[:1] if not want else []):
    conn.execute("UPDATE schedules SET deleted_ms = ?, updated_by = ?, updated_ms = ? WHERE id = ?",
                 (now, user, now, w["id"]))
  if want and old:
    conn.execute("UPDATE schedules SET days = ?, time = ?, watch = ?, mode = ?, set_by = ?, last_fired_ms = ?,"
                 " updated_by = ?, updated_ms = ? WHERE id = ?", (want["days"], want["time"], want["watch"],
                                                                 want["mode"], user, last, user, now, old[0]["id"]))
  elif want:
    conn.execute("INSERT INTO schedules (chain_id, kind, days, time, watch, mode, set_by, last_fired_ms, created_by,"
                 " created_ms, updated_by, updated_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (cid, kind, want["days"], want["time"], want["watch"], want["mode"], user, last, user, now, user, now))


def set_time(conn, cid, days, time, mode, user):
  """When the chain runs by itself: on *days* (a weekday bitmask, as schedules; 0:
  never) at *time* (HH:MM, the instance's time zone), in *mode*, started as by *user*
  (also once removed from the admins). A new time does not run those gone by; a time
  moved later on a day it ran runs again. The chain, or None when there is none."""
  if isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= schedules.EVERY_DAY:
    raise Invalid("days: a weekday bitmask, 0 for never")
  if days and (not isinstance(time, str) or not schedules.TIME.fullmatch(time)):
    raise Invalid("time: HH:MM")
  if mode not in ("test", "release"):
    raise Invalid("mode: test or release")
  with db.transaction(conn):
    ch = get(conn, cid)
    if ch is None:
      return None
    after = {"days": days, "time": time if days else "", "mode": mode if days else "test", "time_by": user if days else ""}
    same = (days, after["time"]) == (ch["days"], ch["time"])      # only the mode or who: nothing skipped
    _set(conn, ch["id"], "nightly", days and dict(days=days, time=time, watch="", mode=mode), user,
         ch["last_fired_ms"] if same else db.now_ms())
    events.append(conn, "chain.time_set", "chain:%d" % ch["id"], events.Actor("person", user),
                  {"before": {k: ch[k] for k in after}, "after": after,
                   "for_communities": communities(conn, ch["latest"]["steps"])})
  return get(conn, cid)


def set_watch(conn, cid, watch, mode, user):
  """The branches the chain follows (url@branch;..., '' none): when one moved and they
  held still, it runs in *mode* as by *user*. The chain, or None when there is none."""
  if not isinstance(watch, str) or len(watch) > 2000:
    raise Invalid("watch: url@branch;..., up to %d" % schedules.MAX_WATCHES)
  if mode not in ("test", "release"):
    raise Invalid("mode: test or release")
  try:
    watch = schedules.watch_list(watch)
  except schedules.Invalid as e:
    raise Invalid(str(e))
  with db.transaction(conn):
    ch = get(conn, cid)
    if ch is None:
      return None
    after = {"watch": watch, "watch_mode": mode if watch else "test", "watch_by": user if watch else ""}
    _set(conn, ch["id"], "ci", watch and dict(days=0, time="", watch=watch, mode=mode), user, 0)
    events.append(conn, "chain.watch_set", "chain:%d" % ch["id"], events.Actor("person", user),
                  {"before": {k: ch[k] for k in after}, "after": after,
                   "for_communities": communities(conn, ch["latest"]["steps"])})
  return get(conn, cid)
