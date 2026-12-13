# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests' jobs written short: a job's fields with one schedule of each kind among
them (time, days, nightly; watch, on_commit; publish_days, publish_time)."""

from console_backend.orch import db, jobs, schedules


def when(p):
  """The schedules of *p*: a nightly at its time (off with nightly false), CI while
  it has branches (off with on_commit ""), a publish while it has days."""
  out = []
  if p.get("time"):
    out.append({"kind": "nightly", "days": p.get("days", schedules.EVERY_DAY), "time": p["time"],
                "enabled": p.get("nightly", True)})
  if p.get("watch"):
    out.append({"kind": "ci", "watch": p["watch"], "enabled": p.get("on_commit", "build") == "build"})
  if p.get("publish_days"):
    out.append({"kind": "publish", "days": p["publish_days"], "time": p["publish_time"]})
  return [schedules.check(w) for w in out]


def create(conn, p, community, user):
  """Job *p* of *community* and its schedules, as jobs.create returns it."""
  j = jobs.create(conn, jobs.check_job(p, community), user)
  with db.transaction(conn):
    for w in when(p):
      schedules.add(conn, w, user, db.now_ms(), job_id=j["id"])
  return j


def update(conn, jid, p, community, user, revision):
  """Job *jid* becomes *p* (what is built); its schedules stay."""
  return jobs.update(conn, jid, jobs.check_job(p, community), user, revision)


def change(conn, jid, kind, user, **more):
  """Job *jid*'s one schedule of *kind* with *more* (time, watch, ...), the rest kept."""
  (w,) = [w for w in schedules.of_job(conn, jid) if w["kind"] == kind]
  return jobs.change_schedule(conn, jid, w["id"], schedules.check(dict(w, **more)), user)
