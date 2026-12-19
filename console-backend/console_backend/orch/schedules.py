# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Schedules: when a job runs (jobs.py: what is built), or a pipeline (chains.py).
A schedule is one trigger: a nightly (days, time), CI (the branches it follows: a
commit to one fires it, watches.py) or, a job's, a publish (days, time: to the final
destination). A pipeline's carry its mode and who set it (its runs go as them). Any
number of each; one changed never changes what is built, so needs no new approval.
Times are the instance's (site console.time_zone)."""

import datetime as dt
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

KINDS = ("nightly", "ci", "publish")
MODES = ("development", "test", "release")   # a workflow run's: build; build and test; publish from tags
EVERY_DAY = 0b1111111              # bit 0 Monday ... bit 6 Sunday
MAX_WATCHES = 8
OCCURRENCE_DAYS = 16               # a time missed longer ago is not looked at (nightlies: the last 14 said)
TIME = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]", re.ASCII)
_REPO = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]+)?/[A-Za-z0-9._~/-]+(@[A-Za-z0-9._/][A-Za-z0-9._/-]*)?", re.ASCII)


class Invalid(ValueError):
  """A job or a schedule that cannot be stored: why, for the person editing it."""


def time_zone():
  """The bits instance's time zone (site configuration console.time_zone)."""
  from bits import site
  name = str(site.get("console.time_zone") or "UTC")
  try:
    return ZoneInfo(name)
  except (ZoneInfoNotFoundError, ValueError):
    raise Invalid("console.time_zone %r is not a time zone" % name)


def _port_ok(url):
  m = re.match(r"https://[^/:]+:([0-9]+)/", url)
  return not m or 1 <= int(m.group(1)) <= 65535


def watch_list(text):
  """A watch list url@branch;... checked and sorted, or Invalid (chains follow branches too)."""
  watch = [w for w in text.split(";") if w]
  for w in watch:
    if not _REPO.fullmatch(w) or "@" not in w.split("/", 3)[-1] or not _port_ok(w):
      raise Invalid("watch: %r is not https://host/path@branch" % w)
  if len(watch) > MAX_WATCHES or len(set(watch)) != len(watch):
    raise Invalid("watch: up to %d different branches" % MAX_WATCHES)
  return ";".join(sorted(watch))


def branches(s):
  """[(repo, branch)] a CI schedule follows."""
  return [tuple(w.rsplit("@", 1)) for w in s["watch"].split(";") if w]


# --- when it runs ---------------------------------------------------------------

def _local(day, hhmm, tz):
  """The moment of *hhmm* on local *day*: a time skipped in spring is the first
  valid minute after it, one repeated in autumn its first occurrence."""
  h, m = (int(x) for x in hhmm.split(":"))
  naive = dt.datetime(day.year, day.month, day.day, h, m)
  for step in range(0, 180):
    t = naive + dt.timedelta(minutes=step)
    aware = t.replace(tzinfo=tz, fold=0)
    if aware.astimezone(dt.timezone.utc).astimezone(tz).replace(tzinfo=None) == t:
      return aware
  return naive.replace(tzinfo=tz)


def occurrences(s, after_ms, before_ms, tz):
  """[(night, ms)] of the times of *s* (days, time) in (after_ms, before_ms], oldest
  first, of the last OCCURRENCE_DAYS at most: night is the local date (ISO) of its time."""
  if not s["days"]:
    return []
  end = dt.datetime.fromtimestamp(before_ms / 1000, tz).date() + dt.timedelta(days=1)
  start = max(dt.datetime.fromtimestamp(max(after_ms, 0) / 1000, tz).date() - dt.timedelta(days=1),
              end - dt.timedelta(days=OCCURRENCE_DAYS))
  out, day = [], start
  while day <= end:
    if s["days"] >> day.weekday() & 1:
      ms = int(_local(day, s["time"], tz).timestamp() * 1000)
      if after_ms < ms <= before_ms:
        out.append((day.isoformat(), ms))
    day += dt.timedelta(days=1)
  return out


def next_ms(s, now_ms, tz):
  """The next time of *s* (days, time) after *now_ms*, or None."""
  found = occurrences(s, now_ms, now_ms + 8 * 86400 * 1000, tz)
  return found[0][1] if found else None


# --- the rows -------------------------------------------------------------------

def _row(r):
  return dict(r, enabled=bool(r["enabled"]))


def get(conn, sid):
  r = conn.execute("SELECT * FROM schedules WHERE id = ? AND deleted_ms = 0", (int(sid),)).fetchone()
  return _row(r) if r else None


def of_job(conn, job_id):
  """A job's schedules, by kind and id."""
  return [_row(r) for r in conn.execute("SELECT * FROM schedules WHERE job_id = ? AND deleted_ms = 0"
                                        " ORDER BY kind, id", (int(job_id),))]


def of_chain(conn, cid):
  """A pipeline's schedules, by kind and id."""
  return [_row(r) for r in conn.execute("SELECT * FROM schedules WHERE chain_id = ? AND deleted_ms = 0"
                                        " ORDER BY kind, id", (int(cid),))]


def firing(conn, kinds, owner="job"):
  """The enabled schedules of *kinds* of the enabled jobs (*owner* job), of the
  pipelines (chain), or of both (None)."""
  q = ("SELECT s.* FROM schedules s LEFT JOIN jobs j ON j.id = s.job_id LEFT JOIN chains c ON c.id = s.chain_id"
       " WHERE s.deleted_ms = 0 AND s.enabled = 1 AND s.kind IN (%s) AND ((j.id IS NOT NULL AND j.deleted_ms = 0"
       " AND j.enabled = 1) OR (c.id IS NOT NULL AND c.deleted_ms = 0))" % ",".join("?" * len(kinds)))
  if owner:
    q += " AND s.%s_id IS NOT NULL" % ("chain" if owner == "chain" else "job")
  return [_row(r) for r in conn.execute(q + " ORDER BY COALESCE(j.community, ''), COALESCE(j.name, c.name), s.id",
                                        tuple(kinds))]


# --- one schedule, as asked for -----------------------------------------------------

_FIELDS = ("kind", "days", "time", "watch", "mode", "goal", "enabled")
_GOAL = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]{0,63})?", re.ASCII)   # chains' goal names, '' none


def as_mode(p):
  """*p* with `stage` (what the console calls a workflow run's mode) as `mode`."""
  if isinstance(p, dict) and "stage" in p:
    if "mode" in p and p["mode"] != p["stage"]:
      raise Invalid("stage and mode differ: give one")
    p = dict(p)
    p["mode"] = p.pop("stage")
  return p


def check(p, owner="job", old=None):
  """The fields of a schedule from the request *p*, or Invalid: a job's is nightly,
  ci or publish; a pipeline's nightly or ci, with the mode its runs go in. A change
  of schedule *old*: the fields *p* leaves out stay as they are."""
  if not isinstance(p, dict):
    raise Invalid("expected a JSON object")
  p = as_mode(p)
  if old is not None:
    if p.get("kind", old["kind"]) != old["kind"]:
      raise Invalid("kind: a schedule keeps its kind (add another one)")
    p = dict({k: old[k] for k in _FIELDS}, **p)
  kinds = KINDS if owner == "job" else ("nightly", "ci")
  if p.get("kind") not in kinds:
    raise Invalid("kind: one of %s" % ", ".join(kinds))
  w = {"kind": p["kind"], "days": 0, "time": "", "watch": "", "mode": "", "goal": ""}
  if w["kind"] == "ci":
    if not isinstance(p.get("watch"), str) or not p["watch"].strip():
      raise Invalid("watch: the branches whose commits fire it, url@branch;...")
    w["watch"] = watch_list(p["watch"].strip())
  else:
    days, time = p.get("days"), p.get("time")
    if isinstance(days, bool) or not isinstance(days, int) or not 0 < days <= EVERY_DAY:
      raise Invalid("days: a weekday mask, 1 (Monday) to 127 (every day)")
    if not isinstance(time, str) or not TIME.fullmatch(time):
      raise Invalid("time: HH:MM")
    w["days"], w["time"] = days, time
  if owner != "job":
    if p.get("mode") not in MODES:
      raise Invalid("stage: development, test or release")
    w["mode"] = p["mode"]
    goal = p.get("goal", "")                # a goal of the version a run starts on: checked then
    if not isinstance(goal, str) or not _GOAL.fullmatch(goal):
      raise Invalid("goal: a goal's name, or none")
    w["goal"] = goal
  w["enabled"] = p.get("enabled", True)
  if not isinstance(w["enabled"], bool):
    raise Invalid("enabled must be true or false")
  return w


def unshared(conn, w, sid=None, job_id=None, chain_id=None):
  """Invalid when CI schedule *w*, on, follows a branch another CI schedule of its job (or
  pipeline) that is on follows: each commit would be built twice. *sid*: *w*'s own id, if any."""
  if w["kind"] != "ci" or not w["enabled"]:
    return
  col, oid = ("job_id", job_id) if job_id else ("chain_id", chain_id)
  others = conn.execute("SELECT id, watch FROM schedules WHERE %s = ? AND kind = 'ci' AND enabled = 1 AND"
                        " deleted_ms = 0 AND id != ?" % col, (oid, sid or 0)).fetchall()
  for o in others:
    both = set(branches(w)) & set(branches(o))
    if both:
      raise Invalid("watch: %s is followed by its CI schedule %d already" % (", ".join(
          sorted("%s@%s" % b for b in both)), o["id"]))


def add(conn, w, user, now, job_id=None, chain_id=None):
  """Within the caller's transaction: a new schedule *w* (check) of a job or a
  pipeline, set by *user*; a time fires nothing that went by before *now*. Its id."""
  return conn.execute(
      "INSERT INTO schedules (job_id, chain_id, kind, days, time, watch, mode, goal, set_by, enabled, last_fired_ms,"
      " created_by, created_ms, updated_by, updated_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
      (job_id, chain_id, w["kind"], w["days"], w["time"], w["watch"], w["mode"], w["goal"], user, int(w["enabled"]),
       now, user, now, user, now)).lastrowid


def change(conn, old, w, user, now):
  """Within the caller's transaction: schedule *old* becomes *w*, set by *user*;
  Invalid for another kind. A new time, or a resume, fires nothing that went by
  before *now*."""
  if w["kind"] != old["kind"]:
    raise Invalid("kind: a schedule keeps its kind (add another one)")
  again = (w["days"], w["time"]) != (old["days"], old["time"]) or (w["enabled"] and not old["enabled"])
  conn.execute("UPDATE schedules SET days = ?, time = ?, watch = ?, mode = ?, goal = ?, set_by = ?, enabled = ?,"
               " last_fired_ms = ?, updated_by = ?, updated_ms = ? WHERE id = ?",
               (w["days"], w["time"], w["watch"], w["mode"], w["goal"], user, int(w["enabled"]),
                max(old["last_fired_ms"], now) if again else old["last_fired_ms"], user, now, old["id"]))


def remove(conn, sid, user, now):
  """Within the caller's transaction: schedule *sid* fires no more."""
  conn.execute("UPDATE schedules SET deleted_ms = ?, updated_by = ?, updated_ms = ? WHERE id = ?",
               (now, user, now, int(sid)))
