# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The build queue: the console's builds wait here, and the worker starts them
one per build host. Long builds then never wait in GitLab, where a pending job
counts against the project's limit of jobs in active pipelines (and blocks the
Pages pipeline), and never share a host.

A build names its host (BITS_RUNNER_TAG bits-host-<name>) or an architecture
(bits-build-<arch>), and may prefer a host of it (`prefer_host`: a pipeline step, the
host of the step it builds on): it waits for that host while it is online, which
other builds then leave to it, and after HOST_GONE_MS offline, paused or gone takes
any host of the architecture. The hosts are the build project's runners in GitLab: one
tagged bits-host-<name> is host <name>, of the architecture of its
bits-build-<arch> tag; a runner of no architecture takes only builds pinned to it.
Each pass (`dispatch`) starts every build that has a free host, pinned to that
host: re-runs of an earlier pipeline first (someone is debugging), then oldest first. A host is busy while a build pipeline runs on it: one the
queue started there, one pinned to it, or one with a job its runner took. A
running pipeline routed by architecture and not on a runner yet will take a
host of that architecture, so it holds one. A host whose runner GitLab does not
see online (switched off, asleep) or that is paused there is not free: its builds wait here,
not in GitLab, which drops a job no runner can take. One GitLab dropped all
the same (stuck, no job started) is queued again.

States: queued -> dispatching -> dispatched; queued -> canceled | refused. A
build being started carries BITS_QUEUE_ENTRY, a token new for each attempt, so
one left dispatching (the worker stopped, GitLab's answer lost) is found among
the recorded pipelines (`recover`), not started twice. While GitLab refuses
pipelines (its job limit), no build is started for PAUSE_MS.

GitLab starts a pipeline on a ref, not a commit. A batch that certifies records
the ref's commit when it is queued, in what its passkey approves, and the
pipeline's when it starts: a build whose ref moved in between is not certified.
"""

import hashlib
import json
import logging
import re
import secrets
import time

from . import db, events

log = logging.getLogger("bits_orchestrator.queue")

HOST_TAG, ARCH_TAG = "bits-host-", "bits-build-"
ENTRY_VAR = "BITS_QUEUE_ENTRY"
MAX_ATTEMPTS = 5                   # GitLab refusing one build this often: refused
RECOVER_MS = 15 * 60 * 1000        # a crashed start not among the pipelines by then: queued again
UNRECORDED_MS = 24 * 3600 * 1000   # a started pipeline never recorded holds its host this long
RECENT_MS = 24 * 3600 * 1000       # finished entries the listing shows
PAUSE_MS = 5 * 60 * 1000           # GitLab refusing pipelines: none started for this long
HOSTS_TTL_S = 300
HOST_GONE_MS = 3600 * 1000         # a build's host or arch not in GitLab this long: refused
CONFIG_WAIT_MS = 6 * 3600 * 1000   # a CI configuration GitLab rejects: its builds wait this long
CI_CONFIG = re.compile(r"\bconfig\b|yaml|jobs:|included file", re.I)   # GitLab's words for it
MAX_BUILDS = 64                    # in one request (the console's matrix cap)
_JOB_DONE = {"success", "failed", "canceled", "skipped", "manual"}
_STUCK = {"stuck_or_timeout_failure", "no_matching_runner"}   # GitLab dropped it, unstarted


class Stop(Exception):
  """GitLab cannot start pipelines now (unreachable, its token, the job
  limit): the pass ends, the build keeps its place."""


def _vars(variables):
  """{key: value} of a [{key, value}] list."""
  return {str(v["key"]): str(v.get("value") or "") for v in variables
          if isinstance(v, dict) and v.get("key")}


def digest(ref, name, variables, commit=""):
  """What a build is, as a passkey approves it: its ref (and the ref's *commit*,
  when recorded), name and variables."""
  text = json.dumps([ref, name or "", sorted(_vars(variables).items())] + ([commit] if commit else []))
  return hashlib.sha256(text.encode()).hexdigest()


def certifies(variables):
  return _vars(variables).get("CERTIFY", "").strip().lower() == "true"


def check_target(variables):
  """The build's routing tag, or a ValueError: the queue routes only to a
  build host or an architecture."""
  tag = _vars(variables).get("BITS_RUNNER_TAG", "").strip()
  if not any(tag.startswith(p) and len(tag) > len(p) for p in (HOST_TAG, ARCH_TAG)):
    raise ValueError("BITS_RUNNER_TAG must be %s<host> or %s<arch>, not %r"
                     % (HOST_TAG, ARCH_TAG, tag))
  return tag


# --- requests ---------------------------------------------------------------

def add(conn, community, user, ref, builds, commit=""):
  """Queue *builds* ([(name, variables[, rerun_of[, prefer_host]])], checked by the API)
  for *user*; rerun_of is the build pipeline of this community a build re-runs (kept
  only if the orchestrator knows it as one); *commit*: the ref's, as approved.
  Returns (batch, [ids])."""
  with db.transaction(conn):
    return add_in(conn, community, user, ref, builds, events.Actor("person", user), commit=commit)


def add_in(conn, community, requested_by, ref, builds, actor, batch=None, commit=""):
  """add, within the caller's transaction, by *actor* (a schedule: the worker)."""
  if not 0 < len(builds) <= MAX_BUILDS:
    raise ValueError("1 to %d builds in one request" % MAX_BUILDS)
  batch, now, ids = batch or secrets.token_hex(8), db.now_ms(), []
  for b in builds:
    name, variables = b[0], b[1]
    rerun = b[2] if len(b) > 2 else None
    prefer = b[3] if len(b) > 3 else ""
    if rerun is not None and not conn.execute(
            "SELECT 1 FROM pipelines WHERE id = ? AND is_build = 1 AND lower(community) = ?",
            (rerun, community.lower())).fetchone():
      rerun = None
    cur = conn.execute(
        "INSERT INTO build_queue (batch, community, requested_by, ref, name, variables,"
        " digest, target, certify, state, created_ms, updated_ms, rerun_of, commit_sha, prefer_host)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)",
        (batch, community, requested_by, ref, name or "", json.dumps(variables),
         digest(ref, name, variables, commit), check_target(variables),
         int(certifies(variables)), now, now, rerun, commit, prefer or ""))
    ids.append(cur.lastrowid)
  events.append(conn, "queue.requested", "queue:%s" % batch, actor,
                {"batch": batch, "community": community, "entries": ids})
  return batch, ids


def cancel(conn, entry_id, by):
  """Take a build that has not started out of the queue; False when it has."""
  with db.transaction(conn):
    r = conn.execute("SELECT * FROM build_queue WHERE id = ?", (int(entry_id),)).fetchone()
    cur = conn.execute("UPDATE build_queue SET state = 'canceled', updated_ms = ? WHERE id = ?"
                       " AND state = 'queued'", (db.now_ms(), int(entry_id)))
    if cur.rowcount != 1:
      return False
    events.append(conn, "queue.canceled", "queue:%s" % r["batch"], events.Actor("person", by),
                  {"entry": r["id"]})
  return True


def dismiss(conn, entry_id, by):
  """Take a refused build out of the listing (it stays in the database); False when
  it is not refused or already dismissed."""
  with db.transaction(conn):
    r = conn.execute("SELECT * FROM build_queue WHERE id = ?", (int(entry_id),)).fetchone()
    cur = conn.execute("UPDATE build_queue SET dismissed_ms = ? WHERE id = ? AND state = 'refused'"
                       " AND dismissed_ms = 0", (db.now_ms(), int(entry_id)))
    if cur.rowcount != 1:
      return False
    events.append(conn, "queue.dismissed", "queue:%s" % r["batch"], events.Actor("person", by),
                  {"entry": r["id"]})
  return True


def get(conn, entry_id):
  return conn.execute("SELECT * FROM build_queue WHERE id = ?", (int(entry_id),)).fetchone()


def started(conn, pipeline):
  """The entry the console dispatched as *pipeline* (its row): its community and
  platform as queued; "dispatching" while its attempt's token says it may become
  one (recover decides); None for a pipeline started elsewhere."""
  r = conn.execute("SELECT * FROM build_queue WHERE pipeline_id = ? AND state = 'dispatched'"
                   " ORDER BY id DESC LIMIT 1", (int(pipeline["id"]),)).fetchone()
  if r is None:
    token = json.loads(pipeline["variables"] or "{}").get(ENTRY_VAR) or ""
    if token and conn.execute("SELECT 1 FROM build_queue WHERE state = 'dispatching'"
                              " AND token = ?", (str(token),)).fetchone():
      return "dispatching"
    return None
  return {"community": r["community"].strip().lower(),
          "platform": _vars(json.loads(r["variables"])).get("PLATFORM", "")}


def public(r, ahead=None):
  v = _vars(json.loads(r["variables"]))
  d = {k: r[k] for k in ("id", "batch", "community", "requested_by", "name", "target", "state",
                         "reason", "host", "pipeline_id", "created_ms", "dispatched_ms",
                         "rerun_of", "prefer_host")}
  d.update(certify=bool(r["certify"]), package=v.get("PACKAGE", ""),
           version=v.get("VERSION", ""), platform=v.get("PLATFORM", ""))
  if ahead is not None:
    d["ahead"] = ahead
  return d


def refused(conn, communities=None, days=7, limit=100):
  """The builds refused in the last *days* (never started: no pipeline, no failure
  record), newest first, dismissed ones too; *communities* as listing's."""
  q, args = "SELECT * FROM build_queue WHERE state = 'refused' AND updated_ms > ?", \
      [db.now_ms() - int(days * 86400 * 1000)]
  if communities is not None:
    names = sorted(communities)
    q += " AND lower(community) IN (%s)" % ",".join("?" * len(names)) if names else " AND 0"
    args.extend(names)
  rows = conn.execute(q + " ORDER BY id DESC LIMIT ?", args + [max(1, min(int(limit), 500))])
  keep = ("id", "batch", "community", "name", "reason", "created_ms", "package", "version", "platform")
  return [dict({k: p[k] for k in keep}, refused_ms=r["updated_ms"], dismissed=bool(r["dismissed_ms"]))
          for r, p in ((r, public(r)) for r in rows)]


def in_turn(conn):
  """The queued builds in the order they start: the community with the fewest
  builds running goes next (the older build on a tie), each with its re-runs
  first, then its oldest; chain builds last, taking no turn while queued."""
  turns = {r["c"]: r["n"] for r in conn.execute(
      "SELECT lower(trim(q.community)) AS c, count(*) AS n" + _RUNNING + " GROUP BY 1",
      (db.now_ms() - UNRECORDED_MS,))}

  def turn(r):                     # n running: its next build's turn is n
    c = r["community"].strip().lower()
    n = turns.get(c, 0)
    turns[c] = n + 1
    return n, r["id"]
  rows = conn.execute("SELECT q.*, EXISTS (SELECT 1 FROM schedule_runs r WHERE r.queue_entry = q.id AND"
                      " r.fired_by = 'chain') AS chain FROM build_queue q WHERE q.state = 'queued'"
                      " ORDER BY chain, q.rerun_of IS NULL, q.id").fetchall()
  return [r for _, r in sorted((((r["chain"],) + turn(r), r) for r in rows), key=lambda t: t[0])]


def listing(conn, communities=None, limit=200):
  """Builds waiting or starting, then those that left the queue in the last
  day (a refused one until dismissed), newest first; *communities* (lowercase;
  None = all). A waiting build says how many wait before it (of every community)."""
  q, args = "SELECT * FROM build_queue WHERE (state IN ('queued', 'dispatching') OR updated_ms > ?)" \
      " AND dismissed_ms = 0", [db.now_ms() - RECENT_MS]
  if communities is not None:
    names = sorted(communities)
    q += " AND lower(community) IN (%s)" % ",".join("?" * len(names)) if names else " AND 0"
    args.extend(names)
  rows = conn.execute(q + " ORDER BY id DESC LIMIT ?", args + [max(1, min(int(limit), 500))]).fetchall()
  place = {r["id"]: n for n, r in enumerate(in_turn(conn))}
  return [public(r, place.get(r["id"])) for r in rows]


def host_status(conn):
  """The hosts as the last pass saw them: [{name, arch, busy, offline, paused}]."""
  r = conn.execute("SELECT value FROM kv WHERE key = 'queue.hosts'").fetchone()
  return json.loads(r["value"]) if r else []


def paused(conn):
  """{until (ms), why} while GitLab's refusal keeps every build waiting, else None."""
  r = conn.execute("SELECT value FROM kv WHERE key = 'queue.pause'").fetchone()
  pause = json.loads(r["value"]) if r else {}
  return pause if pause.get("until", 0) > db.now_ms() else None


# --- the hosts ----------------------------------------------------------------

_hosts_cache = {}


def hosts(forge):
  """The build hosts, [{name, tag, arch}] by name: the project's own runners
  (not the instance's shared ones) tagged bits-host-<name>, read at most every
  HOSTS_TTL_S (a runner's tags are only in its details; one the token may not
  see is left out). None when GitLab cannot tell."""
  from .. import forge_ops
  now, hit = time.monotonic(), _hosts_cache.get("hosts")
  if hit and now - hit[0] < HOSTS_TTL_S:
    return hit[1]
  found = {}
  try:
    for x in forge.list_runners() or []:
      if not isinstance(x, dict) or shared_runner(x):
        continue
      try:
        d = forge.runner(x["id"])
      except forge_ops.ForgeError as e:
        if e.status in (0, 429) or e.status >= 500:
          raise
        _warn_once(("runner", x["id"]), "runner %s: its tags cannot be read (%s): left out",
                   x["id"], e)
        continue
      tags = [str(t) for t in ((d if isinstance(d, dict) else {}).get("tag_list") or [])]
      arch = sorted(t[len(ARCH_TAG):] for t in tags if t.startswith(ARCH_TAG) and t != ARCH_TAG)
      for t in tags:
        if t.startswith(HOST_TAG) and t != HOST_TAG:
          h = found.setdefault(t, {"name": t[len(HOST_TAG):], "tag": t, "arch": ""})
          h["arch"] = h["arch"] or (arch[0] if arch else "")
          every = sorted(set(arch) | {h["arch"]} - {""})
          if len(every) > 1:
            _warn_once(("arch", t), "build host %s: its runners have the architectures"
                       " %s; it takes %s", h["name"], ", ".join(every), h["arch"])
  except (forge_ops.ForgeError, ValueError, KeyError, TypeError) as e:
    log.warning("cannot list the build hosts from GitLab's runners (%s)", e)
    return None
  out = sorted(found.values(), key=lambda h: h["name"])
  _hosts_cache["hosts"] = (now, out)
  return out


def shared_runner(runner):
  """An instance runner, shared by every project: never a build host."""
  return bool(runner.get("is_shared")) or runner.get("runner_type") == "instance_type"


def _warn_once(key, msg, *args):
  if key not in _warned:
    _warned.add(key)
    log.warning(msg, *args)


def last_hosts(conn):
  """The hosts as GitLab last gave them, for a pass that cannot read it."""
  return [{"name": h["name"], "tag": HOST_TAG + h["name"], "arch": h.get("arch") or ""}
          for h in host_status(conn) if h.get("name")]


# The builds of the queue holding a host: starting, running, or started and not yet recorded.
_RUNNING = (" FROM build_queue q LEFT JOIN pipelines p ON p.id = q.pipeline_id"
            " WHERE q.state = 'dispatching' OR (q.state = 'dispatched' AND"
            " ((p.is_build = 1 AND p.outcome = 'running') OR"
            " ((p.id IS NULL OR p.is_build = 0) AND q.dispatched_ms > ?)))")


def _occupancy(conn, hs, named):
  """(names of busy hosts, {arch: running pipelines not on a runner yet});
  *named* maps a runner's id and description to its host."""
  now, busy, waiting = db.now_ms(), set(), {}
  for r in conn.execute("SELECT q.host" + _RUNNING, (now - UNRECORDED_MS,)):
    busy.add(r["host"])
  by_tag = {h["tag"]: h["name"] for h in hs}
  for r in conn.execute(
          "SELECT variables, jobs FROM pipelines WHERE is_build = 1 AND outcome = 'running'"
          " AND id NOT IN (SELECT pipeline_id FROM build_queue WHERE pipeline_id IS NOT NULL)"):
    try:
      tag = str(json.loads(r["variables"] or "{}").get("BITS_RUNNER_TAG") or "")
      runners = {j.get("runner_id") or str(j.get("runner") or "").strip()
                 for j in json.loads(r["jobs"] or "[]") if j.get("status") not in _JOB_DONE}
    except (ValueError, AttributeError):
      continue
    on = {named[x] for x in runners if x in named}
    if on:
      busy |= on
    elif tag in by_tag:
      busy.add(by_tag[tag])
    elif tag.startswith(ARCH_TAG):
      arch = tag[len(ARCH_TAG):]
      waiting[arch] = waiting.get(arch, 0) + 1
  return busy, waiting


# --- starting builds ------------------------------------------------------------

def _unanswered(e):
  """GitLab may have created the pipeline: the answer was lost, or it failed."""
  return e.status == 0 or e.status >= 500


def _refusing(e):
  """GitLab refuses every pipeline now (its token, its job limit)."""
  msg = str(e.message or "").lower()
  return e.status in (401, 403, 429) or "exceeded" in msg or "retry later" in msg


def _ci_broken(conn, r, why):
  """A CI configuration GitLab rejects is its ref's, every build's on it: that ref's
  builds wait for a fix (PAUSE_MS at a time, nothing counted), a build up to
  CONFIG_WAIT_MS after it was queued, then refused; other refs' go on."""
  if _requeue(conn, r, why, count=False) is False:
    return False                                   # canceled: its workflow run was stopped
  if db.now_ms() - r["created_ms"] > CONFIG_WAIT_MS:
    _refuse(conn, get(conn, r["id"]), "%s (for %d hours)" % (why, CONFIG_WAIT_MS // 3600000))
    return False
  from .failures import redact
  with db.transaction(conn):
    held = dict(ci_held(conn), **{r["ref"]: {"until": db.now_ms() + PAUSE_MS, "why": redact(why)}})
    conn.execute("INSERT INTO kv (key, value) VALUES ('queue.ci_broken', ?) ON CONFLICT(key)"
                 " DO UPDATE SET value = excluded.value", (json.dumps(held),))
  log.info("builds on %s wait: %s", r["ref"], held[r["ref"]]["why"])
  return False


def ci_held(conn):
  """{ref: {until (ms), why}} of the refs whose CI configuration GitLab rejected:
  their builds wait."""
  r = conn.execute("SELECT value FROM kv WHERE key = 'queue.ci_broken'").fetchone()
  now = db.now_ms()
  return {k: v for k, v in (json.loads(r["value"]) if r else {}).items() if v.get("until", 0) > now}


def _pause(conn, why):
  with db.transaction(conn):
    conn.execute("INSERT INTO kv (key, value) VALUES ('queue.pause', ?) ON CONFLICT(key)"
                 " DO UPDATE SET value = excluded.value",
                 (json.dumps({"until": db.now_ms() + PAUSE_MS, "why": why}),))


def _requeue(conn, r, reason, count=True, state="dispatching", then=None):
  """Back in its place, or refused after MAX_ATTEMPTS refusals, or canceled when its
  workflow run was stopped (False); *then(conn)* runs in the same transaction."""
  from .failures import redact
  refused, reason = count and r["attempts"] >= MAX_ATTEMPTS, redact(reason)
  with db.transaction(conn):
    if then is not None:
      then(conn)
    stopped = conn.execute(                       # a build of a stopped workflow run: not again
        "SELECT c.id, c.stopped_by FROM schedule_runs s JOIN chain_run_steps t ON t.schedule_run_id = s.id"
        " JOIN chain_runs c ON c.id = t.run_id WHERE s.queue_entry = ? AND c.stopped_by != '' LIMIT 1",
        (r["id"],)).fetchone()
    if stopped:
      if conn.execute("UPDATE build_queue SET state = 'canceled', reason = ?, host = '', pipeline_id = NULL,"
                      " updated_ms = ? WHERE id = ? AND state = ?",
                      ("stopped by %s (workflow run %d)" % (stopped["stopped_by"], stopped["id"]), db.now_ms(),
                       r["id"], state)).rowcount:
        events.append(conn, "queue.canceled", "queue:%s" % r["batch"], events.WORKER,
                      {"entry": r["id"], "reason": "workflow run %d stopped" % stopped["id"]})
      return False
    conn.execute("UPDATE build_queue SET state = ?, reason = ?, host = '', attempts = ?,"
                 " pipeline_id = NULL, updated_ms = ? WHERE id = ? AND state = ?",
                 ("refused" if refused else "queued", reason[:500],
                  r["attempts"] if count else max(0, r["attempts"] - 1), db.now_ms(), r["id"],
                  state))
    events.append(conn, "queue.refused" if refused else "queue.requeued", "queue:%s" % r["batch"],
                  events.WORKER, {"entry": r["id"], "reason": reason[:500]})
  if refused:
    log.warning("build %s (%s) refused: %s", r["id"], r["batch"], reason[:500])


def _refuse(conn, r, reason):
  from .failures import redact
  reason = redact(reason)
  with db.transaction(conn):
    conn.execute("UPDATE build_queue SET state = 'refused', reason = ?, updated_ms = ?"
                 " WHERE id = ? AND state = 'queued'", (reason[:500], db.now_ms(), r["id"]))
    events.append(conn, "queue.refused", "queue:%s" % r["batch"], events.WORKER,
                  {"entry": r["id"], "reason": reason[:500]})
  log.warning("build %s (%s) refused: %s", r["id"], r["batch"], reason[:500])


def _wait_or_refuse(conn, r, why):
  """Its host or architecture is not among GitLab's runners: a runner being
  registered again or retagged comes back, so it waits HOST_GONE_MS first
  (since host_missing_ms: a restart does not start the wait again)."""
  now = db.now_ms()
  if r["host_missing_ms"] and now - r["host_missing_ms"] > HOST_GONE_MS:
    _refuse(conn, r, why)
  elif r["reason"] != why or not r["host_missing_ms"]:
    with db.transaction(conn):
      conn.execute("UPDATE build_queue SET reason = ?, updated_ms = ?, host_missing_ms ="
                   " CASE host_missing_ms WHEN 0 THEN ? ELSE host_missing_ms END"
                   " WHERE id = ? AND state = 'queued'", (why[:500], now, now, r["id"]))


WAITS_FOR = "waits for host "


def _preferred(conn, r, hs, busy, offline, paused):
  """The host *r* prefers (None: any of its architecture; False: it waits). Away (offline,
  paused, gone) for HOST_GONE_MS since host_missing_ms, it prefers none from then on."""
  arch, now = r["target"][len(ARCH_TAG):], db.now_ms()
  h = next((h for h in hs if h["name"] == r["prefer_host"]), None)
  if h is not None and h["arch"] != arch:            # it cannot build this architecture
    with db.transaction(conn):
      conn.execute("UPDATE build_queue SET prefer_host = '' WHERE id = ? AND state = 'queued'", (r["id"],))
    return None
  if h is not None and h["name"] not in offline:
    why = WAITS_FOR + "%s (busy)" % h["name"] if h["name"] in busy else ""
    if r["host_missing_ms"] or r["reason"] != why:
      with db.transaction(conn):
        conn.execute("UPDATE build_queue SET host_missing_ms = 0, reason = ? WHERE id = ? AND state = 'queued'",
                     (why, r["id"]))
    return False if why else h
  if r["host_missing_ms"] and now - r["host_missing_ms"] > HOST_GONE_MS:
    with db.transaction(conn):
      conn.execute("UPDATE build_queue SET prefer_host = '', host_missing_ms = 0, reason = ?, updated_ms = ?"
                   " WHERE id = ? AND state = 'queued'",
                   ("host %s away: any host of %s" % (r["prefer_host"], arch), now, r["id"]))
    log.info("build %s: host %s away, any of %s from now", r["id"], r["prefer_host"], r["target"])
    return None
  why = WAITS_FOR + "%s (%s)" % (r["prefer_host"], "paused" if h and h["name"] in paused else "offline" if h else "gone")
  if r["reason"] != why or not r["host_missing_ms"]:
    with db.transaction(conn):
      conn.execute("UPDATE build_queue SET reason = ?, updated_ms = ?, host_missing_ms ="
                   " CASE host_missing_ms WHEN 0 THEN ? ELSE host_missing_ms END"
                   " WHERE id = ? AND state = 'queued'", (why, now, now, r["id"]))
  return False


def _host_found(conn, r):
  if r["host_missing_ms"]:
    with db.transaction(conn):
      conn.execute("UPDATE build_queue SET host_missing_ms = 0 WHERE id = ?", (r["id"],))


def _dispatched(conn, entry_id, pipeline_id, then=None, sha=""):
  """The build started as *pipeline_id* at commit *sha*: its request is amended
  with them. *then(conn, row)* runs in the same transaction (the worker's: a
  certifying build's pre-approval, approvals.preapprove_queued)."""
  now = db.now_ms()
  with db.transaction(conn):
    conn.execute("UPDATE build_queue SET state = 'dispatched', pipeline_id = ?, reason = '',"
                 " started_sha = ?, dispatched_ms = ?, updated_ms = ? WHERE id = ?",
                 (int(pipeline_id), sha or "", now, now, entry_id))
    r = get(conn, entry_id)
    events.append(conn, "queue.dispatched", "queue:%s" % r["batch"], events.WORKER,
                  {"entry": r["id"], "pipeline": int(pipeline_id), "host": r["host"],
                   "digest": r["digest"]}, cause="pipeline:%d" % int(pipeline_id))
    if then is not None:
      then(conn, r)


def recover(conn, then=None):
  """A build left dispatching (the worker stopped while starting it, or
  GitLab's answer was lost): adopted when the pipeline of this attempt was
  recorded, else queued again after RECOVER_MS."""
  for r in conn.execute("SELECT * FROM build_queue WHERE state = 'dispatching'").fetchall():
    p = conn.execute("SELECT id, sha FROM pipelines WHERE json_extract(variables, ?) = ?"
                     " ORDER BY id LIMIT 1", ("$." + ENTRY_VAR, r["token"])).fetchone()
    if p is not None and r["token"]:
      _dispatched(conn, r["id"], p["id"], then, p["sha"])
    elif db.now_ms() - r["updated_ms"] > RECOVER_MS:
      _requeue(conn, r, "not started: no pipeline of it was seen", count=False)


def dropped(jobs):
  """Did GitLab drop the pipeline of *jobs* before any runner took one of them
  (stuck pending: no runner it could give them to)?"""
  return (any(j.get("failure_reason") in _STUCK for j in jobs)
          and not any(j.get("runner") or j.get("runner_id") or j.get("started_at") for j in jobs))


def unstick(conn):
  """The builds GitLab dropped unstarted (a host's runner went away after the
  build was started there): queued again, refused after MAX_ATTEMPTS."""
  for r in conn.execute(
          "SELECT q.*, p.jobs AS p_jobs FROM build_queue q JOIN pipelines p ON p.id = q.pipeline_id"
          " WHERE q.state = 'dispatched' AND p.outcome = 'failed'").fetchall():
    try:
      jobs = [j for j in json.loads(r["p_jobs"] or "[]") if isinstance(j, dict)]
    except ValueError:
      continue
    if dropped(jobs):
      from . import approvals
      _requeue(conn, r, "GitLab dropped pipeline %d on %s: no runner took it"
               % (r["pipeline_id"], r["host"] or "?"), state="dispatched",
               then=lambda c, pid=r["pipeline_id"]: approvals.release_preapproval(c, pid))


def runner_hosts(forge, hs):
  """({hosts a runner with their unique tag serves, online and not paused},
  {runner id, and description: host}, {hosts all of whose runners are paused})
  from GitLab; None when it cannot tell (then every host counts as online)."""
  from .. import forge_ops
  online, named, shared, paused, running = set(), {}, set(), set(), set()
  try:
    for h in hs:
      for x in forge.list_runners(h["tag"]) or []:
        if not isinstance(x, dict) or shared_runner(x):
          continue
        rid, d = x.get("id"), str(x.get("description") or "").strip()
        if named.get(rid, h["name"]) != h["name"] and rid not in _warned:
          _warned.add(rid)
          log.warning("runner %s serves hosts %s and %s: give it one bits-host- tag",
                      rid, named[rid], h["name"])
        if d and named.get(d, h["name"]) != h["name"]:
          shared.add(d)                    # a description of several hosts: no use
        named.update({k: h["name"] for k in (rid, d) if k})
        if x.get("paused") or x.get("active") is False:
          paused.add(h["name"])
          continue
        running.add(h["name"])
        if (x.get("status") or ("online" if x.get("online") else "")) == "online":
          online.add(h["name"])
  except (forge_ops.ForgeError, ValueError) as e:
    log.warning("cannot list the runners (%s): hosts are taken as online", e)
    return None
  for d in shared:
    named.pop(d, None)
  paused -= running
  _named.clear()
  _named.update(named)
  for h in hs:
    if h["name"] not in named.values() and h["name"] not in _warned:
      _warned.add(h["name"])
      log.warning("build host %s: no runner of the project has its tag %s", h["name"], h["tag"])
  return online, named, paused


_warned, _named = set(), {}            # the last runner ids and descriptions GitLab gave


def _start(conn, forge, r, host, then):
  token = secrets.token_hex(12)
  with db.transaction(conn):
    cur = conn.execute("UPDATE build_queue SET state = 'dispatching', host = ?, token = ?,"
                       " attempts = attempts + 1, updated_ms = ? WHERE id = ?"
                       " AND state = 'queued'", (host["name"], token, db.now_ms(), r["id"]))
    if cur.rowcount != 1:
      return False                   # canceled meanwhile
  r = get(conn, r["id"])
  variables = [v for v in json.loads(r["variables"])
               if str(v.get("key")) not in ("BITS_RUNNER_TAG", ENTRY_VAR)]
  variables += [{"key": "BITS_RUNNER_TAG", "value": host["tag"]},
                {"key": ENTRY_VAR, "value": token}]
  from .. import forge_ops
  try:
    res = forge.trigger_pipeline(r["ref"], variables, r["name"] or None)
  except forge_ops.ForgeError as e:
    why = "GitLab %s: %s" % (e.status, e.message)
    if _unanswered(e):
      raise Stop(why)                # left dispatching: recover decides
    if e.status == 400 and CI_CONFIG.search(str(e.message or "")):
      return _ci_broken(conn, r, why)
    _requeue(conn, r, why, count=not _refusing(e))
    if _refusing(e):
      _pause(conn, why)
      raise Stop(why)
    return False
  if not res.get("id") or res.get("status") == "failed":
    # Created failed, with no jobs: it never ran. GitLab's job limit, or (with
    # yaml_errors) a CI configuration it rejects.
    own = res.get("yaml_errors")
    why = "GitLab created pipeline %s failed%s" % (res.get("id"), ": %s" % str(own)[:300] if own else "")
    if res.get("id"):
      try:
        forge.delete_pipeline(res["id"])
      except forge_ops.ForgeError as e:
        log.warning("cannot delete pipeline %s: %s", res["id"], e)
      else:
        try:
          from .reconcile import add_hint  # out of the builds' list, if recorded
          add_hint(conn, res["id"], "deleted")
        except Exception as e:               # a hint never holds up the queue
          log.warning("pipeline %s: no hint: %s", res["id"], e)
    if own:                            # the same reason at each retry: no pipeline id
      return _ci_broken(conn, r, "GitLab rejects the CI configuration: %s" % str(own)[:300])
    _requeue(conn, r, why, count=False)
    _pause(conn, why)
    raise Stop(why)
  _dispatched(conn, r["id"], res["id"], then, res.get("sha"))
  return True


def dispatch(conn, forge, hs, then=None):
  """Start every waiting build that has a free host, its runner online. Returns how many."""
  recover(conn, then)
  unstick(conn)
  r = conn.execute("SELECT value FROM kv WHERE key = 'queue.pause'").fetchone()
  pause = json.loads(r["value"]) if r else {}
  if pause.get("until", 0) > db.now_ms():
    raise Stop(pause["why"])           # the same text: one event for the pause
  if not hs:
    with db.transaction(conn):        # none now: not the ones of an earlier pass
      conn.execute("INSERT INTO kv (key, value) VALUES ('queue.hosts', '[]') ON CONFLICT(key)"
                   " DO UPDATE SET value = excluded.value")
    if conn.execute("SELECT 1 FROM build_queue WHERE state = 'queued' LIMIT 1").fetchone():
      raise RuntimeError("builds are queued but there are no build hosts"
                         " (no runner of the project is tagged %s<name>)" % HOST_TAG)
    return 0
  seen = runner_hosts(forge, hs)
  online, named, paused = seen or (None, {**{h["name"]: h["name"] for h in hs}, **_named}, set())
  busy, waiting = _occupancy(conn, hs, named)
  offline = {h["name"] for h in hs if online is not None and h["name"] not in online}
  snapshot = [{"name": h["name"], "arch": h["arch"], "busy": h["name"] in busy,
               "offline": h["name"] in offline - paused, "paused": h["name"] in paused}
              for h in hs]
  with db.transaction(conn):
    conn.execute("INSERT INTO kv (key, value) VALUES ('queue.hosts', ?) ON CONFLICT(key)"
                 " DO UPDATE SET value = excluded.value", (json.dumps(snapshot),))
  by_tag = {h["tag"]: h for h in hs}

  queued = in_turn(conn)
  held = ci_held(conn)
  claimed = {r["prefer_host"] for r in queued if r["prefer_host"] and r["ref"] not in held}   # left to their builds
  try:                                 # and the hosts workflow steps about to fire will want
    from . import chain_runs
    claimed |= chain_runs.handover_hosts(conn)
  except Exception:                    # pylint: disable=broad-except  -- builds still start
    log.warning("the hosts workflow steps are about to want could not be read", exc_info=True)

  def free(arch):
    return [h for h in hs if h["arch"] == arch and h["name"] not in busy | offline]
  n = 0
  for r in queued:
    if r["ref"] in ci_held(conn):      # its CI configuration rejected: it waits
      continue
    if r["target"].startswith(HOST_TAG):
      if r["target"] not in by_tag:
        _wait_or_refuse(conn, r, "%s is not a build host (no runner of the project has"
                        " the tag)" % r["target"])
        continue
      _host_found(conn, r)
      pick = by_tag[r["target"]] if by_tag[r["target"]]["name"] not in busy | offline else None
      arch = pick["arch"] if pick else ""
    else:
      arch = r["target"][len(ARCH_TAG):]
      if not any(h["arch"] == arch for h in hs):
        if r["reason"].startswith(WAITS_FOR):     # the wait for its host started then, not this one
          with db.transaction(conn):
            conn.execute("UPDATE build_queue SET host_missing_ms = 0 WHERE id = ?", (r["id"],))
          r = get(conn, r["id"])
        _wait_or_refuse(conn, r, "no build host of architecture %s (a runner tagged %s%s"
                        " and %s<name>)" % (arch, ARCH_TAG, arch, HOST_TAG))
        continue
      want = _preferred(conn, r, hs, busy, offline, paused) if r["prefer_host"] else None
      if want is False:
        continue                         # its host: busy or away, it waits
      if want:
        pick = want
      else:
        _host_found(conn, r)
        pick = next((h for h in free(arch) if h["name"] not in claimed), None)

    # A pipeline routed to this architecture and not on a runner yet will
    # take one of its free hosts: those stay free for it.
    if pick is None or (arch and len(free(arch)) <= waiting.get(arch, 0)):
      continue
    busy.add(pick["name"])
    if _start(conn, forge, r, pick, then):
      n += 1
  return n
