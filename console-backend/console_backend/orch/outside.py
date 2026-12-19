# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The outside copy of the audit chain (M4).

The worker sends every event to the audit-log service on another node
(bits-services/audit-log, on cvmfs-bits-01). That service keeps only what links
onto the chain it already has, and has no way to change or remove an event, so
once an event is there a rewrite of this host's database shows.

Each pass the worker asks the service for its head, the last event it holds:

  * that event must be this database's event of the same seq, with the same
    hash. If not, the two chains have diverged (this database was rewritten, or
    restored from a copy older than the outside one), or the service refused a
    batch: the worker records outside.diverged, stops sending, and GET
    /ops/outside reports it until someone resolves the cause and runs
    `outside clear --by <user>`;
  * then it sends the events after the head, in batches.

    python -m console_backend.orch.outside verify [--db PATH]

walks the outside copy and this database side by side and reports the first
event where they differ; `status` shows the last head and any alarm.

After this database is restored from a copy older than the outside one, the
worker does not start (it would append onto the old chain and fork it), unless the
gap is at most BITS_ORCH_AUTO_RECOVER (20) of its own observations (UNATTENDED; what
a power cut loses): those it takes back itself, with the same checks
(worker.Worker._check_outside). Else, with the worker stopped,

    python -m console_backend.orch.outside recover --by <user>

appends the events the restored database lacks, each checked to link onto it,
then records outside.recovered; the worker then starts and continues the chain.
Until then the worker marks the database (outside.behind) and nothing,
the worker's or the console's, appends an event. The certified set's tables are
brought up to the recovered events (a removal since the copy stays removed, and a
build decertified since needs a new pre-approval); BOMs it gained since come
from `--mirror <a bits-manifests checkout>`, never from the events alone. The
worker signs only while the outside copy is in step with this database
(`sign_hold`), so a restored database never signs again before it has caught up.
"""

import argparse
import json
import logging
import os
import re
import sqlite3
import sys

import requests

from . import db, events
from urllib.parse import urlparse
import hashlib

log = logging.getLogger("bits_orchestrator.outside")

BATCH = 500
BATCH_BYTES = 4 << 20         # the service takes at most 8 MB a request
MAX_BATCHES = 10
FULL_VERIFY_MS = 24 * 3600 * 1000
ALARM = "outside.alarm"
# What the worker takes back unattended: its own observations, nothing but the log
# entry (no approval, set, signature, queue or table state), which it would record
# again anyway. The outside copy's token could otherwise change state with no person.
# Each kind with the subject it must have (readers such as the signing cap go by subject).
UNATTENDED = {"pipeline.seen": r"pipeline:[1-9][0-9]{0,17}", "worker.started": "worker",
              "worker.stopped": "worker", "worker.step_failed": "worker",
              "worker.step_recovered": "worker"}


def _unattended(r, since_ms, now_ms, known):
  """Whether recovered row *r* is one the worker wrote itself, in the time it was lost:
  with no cause, and the first sight of a pipeline (*known*: this database has it)."""
  subject = UNATTENDED.get(r["kind"])
  return (subject is not None and re.fullmatch(subject, r["subject"] or "") is not None
          and (r["actor_kind"], r["actor_id"]) == (events.WORKER.kind, events.WORKER.id)
          and r["cause"] is None and since_ms <= r["ts_ms"] <= now_ms
          and not (r["kind"] == "pipeline.seen" and known(int(r["subject"].split(":")[1]))))


class OutsideError(Exception):
  pass


def _token(value):
  """The token, or the contents of the file it names."""
  if value and value.startswith("/"):
    if not os.path.isfile(value):
      raise OutsideError("BITS_ORCH_AUDIT_TOKEN names %s, which is not a file" % value)
    with open(value) as fh:
      return fh.read().strip()
  return value


def _local_http(url):
  """http to localhost, or to a single-label host name: a compose service on
  an internal network (audit-log on this host), never one across the network."""
  u = urlparse(url)
  host = u.hostname or ""
  return u.scheme == "http" and (host in ("localhost", "127.0.0.1") or (host and "." not in host))


class Client:
  """HTTP client of the audit-log service."""

  def __init__(self, url, token, cafile=None, timeout=20, session=None):
    self.url = url.rstrip("/")
    self.headers = {"Authorization": "Bearer " + _token(token)}
    self.verify = cafile or True
    self.timeout = timeout
    self.http = session or requests

  @classmethod
  def from_settings(cls, settings):
    if not settings.orch_audit_url:
      return None
    if not settings.orch_audit_token:
      raise OutsideError("BITS_ORCH_AUDIT_URL is set but BITS_ORCH_AUDIT_TOKEN is not")
    url = settings.orch_audit_url
    if not (url.startswith("https://") or _local_http(url)):
      raise OutsideError("BITS_ORCH_AUDIT_URL must be https (the token is a bearer),"
                         " or http to a container on this host's internal network")
    return cls(settings.orch_audit_url, settings.orch_audit_token,
               settings.orch_audit_cafile or None)

  def _call(self, method, path, body=None, ok=(200,)):
    try:
      r = self.http.request(method, self.url + path, headers=self.headers, json=body,
                            timeout=self.timeout, verify=self.verify)
    except requests.RequestException as e:
      raise OutsideError("audit log unreachable: %s" % str(e)[:200])
    try:
      data = r.json()
    except ValueError:
      data = {}
    if r.status_code not in ok:
      raise OutsideError("audit log %s %s -> %s: %s" % (method, path, r.status_code,
                                                         str(data.get("error", ""))[:300]))
    return r.status_code, data

  def head(self):
    return self._call("GET", "/v1/head")[1]

  def send(self, rows):
    status, data = self._call("POST", "/v1/events", {"events": rows}, ok=(200, 409))
    return status == 200, data

  def events(self, after, limit=1000):
    return self._call("GET", "/v1/events?after=%d&limit=%d" % (after, limit))[1].get("events", [])


FIELDS = ("seq", "ts_ms", "kind", "subject", "actor_kind", "actor_id", "cause", "payload",
          "prev_hash", "hash")


def _row(r):
  return {k: r[k] for k in FIELDS}


def _kv(conn, key):
  r = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
  return r["value"] if r else None


def _alarm(conn, reason, head):
  if _kv(conn, ALARM):
    return
  with db.transaction(conn):
    conn.execute("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key)"
                 " DO UPDATE SET value = excluded.value",
                 (ALARM, json.dumps({"reason": reason, "head": head, "ms": db.now_ms()})))
    events.append(conn, "outside.diverged", "outside", events.WORKER,
                  {"reason": reason, "outside_head": head})
  log.error("outside audit copy diverged: %s", reason)


def _check_local(conn, now=None):
  """Verify this chain before vouching for it: every pass, the events after
  the last verified one; once a day, all of it. Returns a problem or None."""
  now = now or db.now_ms()
  mark = json.loads(_kv(conn, "outside.verified") or "null") or {}
  full = now - int(mark.get("full_ms") or 0) >= FULL_VERIFY_MS
  if full:
    n, broken = events.verify(conn)
    if broken is not None:
      return "this database's chain breaks at event %d" % broken
    last = conn.execute("SELECT seq, hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
    mark = {"seq": last["seq"] if last else 0, "hash": last["hash"] if last else events.GENESIS,
            "full_ms": now}
  else:
    seq, prev = int(mark.get("seq") or 0), mark.get("hash") or events.GENESIS
    if seq:
      r = conn.execute("SELECT hash FROM events WHERE seq = ?", (seq,)).fetchone()
      if r is None or r["hash"] != prev:
        return "this database's event %d changed since it was verified" % seq
    for r in conn.execute("SELECT * FROM events WHERE seq > ? ORDER BY seq", (seq,)):
      if r["seq"] != seq + 1 or r["prev_hash"] != prev or events._digest(prev, r) != r["hash"]:
        return "this database's chain breaks at event %d" % r["seq"]
      seq, prev = r["seq"], r["hash"]
    mark = dict(mark, seq=seq, hash=prev)
  with db.transaction(conn):
    conn.execute("INSERT INTO kv (key, value) VALUES ('outside.verified', ?) ON CONFLICT(key)"
                 " DO UPDATE SET value = excluded.value", (json.dumps(mark),))
  return None


NOT_CONFIGURED = ("no outside audit copy (BITS_ORCH_AUDIT_URL): the chain is checked only"
                  " against itself, and signing is not held when it diverges")


def missing(settings):
  """The warning when the worker certifies without an outside copy, else None."""
  return NOT_CONFIGURED if settings.orch_certify and not settings.orch_audit_url else None


def status(conn, settings=None):
  alarm = _kv(conn, ALARM)
  last = conn.execute("SELECT seq FROM events ORDER BY seq DESC LIMIT 1").fetchone()
  shipped = _kv(conn, "outside.head")
  out = {"local_seq": last["seq"] if last else 0,
         "outside": json.loads(shipped) if shipped else None,
         "alarm": json.loads(alarm) if alarm else None}
  if settings is not None:
    out.update(configured=bool(settings.orch_audit_url), warning=missing(settings))
  return out


def ship(conn, client, batch=BATCH, max_batches=MAX_BATCHES):
  """Check the outside head against this chain, then send what follows it.
  Returns the number of events sent."""
  if client is None or _kv(conn, ALARM):
    return 0          # an alarm stops shipping until it is cleared by hand
  problem = _check_local(conn)
  if problem:
    _alarm(conn, problem, None)
    return 0
  head = client.head()
  seq, h = int(head.get("seq") or 0), str(head.get("hash") or events.GENESIS)
  last = json.loads(_kv(conn, "outside.head") or "null") or {}
  if seq < int(last.get("seq") or 0):
    _alarm(conn, "the outside copy went back from event %d to %d: it lost events"
                 % (last["seq"], seq), head)
    return 0
  if seq:
    mine = conn.execute("SELECT hash FROM events WHERE seq = ?", (seq,)).fetchone()
    if mine is None:
      _alarm(conn, "the outside copy has event %d, this database does not: it was"
                   " restored from an older copy, or rewritten" % seq, head)
      return 0
    if mine["hash"] != h:
      _alarm(conn, "event %d differs from the outside copy: this database was"
                   " rewritten" % seq, head)
      return 0
  elif h != events.GENESIS:
    _alarm(conn, "the outside copy is empty but its head is not genesis", head)
    return 0
  sent = 0
  for _ in range(max_batches):
    rows, size = [], 0
    for r in conn.execute("SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT ?",
                          (seq, batch)):
      size += len(r["payload"]) + 512
      if rows and size > BATCH_BYTES:
        break
      rows.append(_row(r))
    if not rows:
      break
    ok, data = client.send(rows)
    if not ok:
      _alarm(conn, "the outside copy refused events after %d: %s"
             % (seq, str(data.get("error", ""))[:300]), data.get("head"))
      return sent
    sent += len(rows)
    seq, h = rows[-1]["seq"], rows[-1]["hash"]
  with db.transaction(conn):
    conn.execute("INSERT INTO kv (key, value) VALUES ('outside.head', ?) ON CONFLICT(key)"
                 " DO UPDATE SET value = excluded.value",
                 (json.dumps({"seq": seq, "hash": h, "ms": db.now_ms()}),))
  return sent


def _last(conn):
  return conn.execute("SELECT * FROM events ORDER BY seq DESC LIMIT 1").fetchone()


def behind(conn, client):
  """``(local_seq, outside_seq)`` when the outside copy holds events after this
  database's last one and this database is a prefix of it (restored from an
  older copy); None otherwise (in step, or diverged: ship says how)."""
  head = client.head()
  theirs = int(head.get("seq") or 0)
  last = _last(conn)
  mine = last["seq"] if last else 0
  if theirs <= mine:
    return None
  if mine:
    got = client.events(mine - 1, 1)
    if not got or _row(last) != {k: got[0].get(k) for k in FIELDS}:
      return None
  return mine, theirs


def ahead(conn, client):
  """Whether the outside copy holds more events than this database (linked or not)."""
  last = _last(conn)
  return int(client.head().get("seq") or 0) > (last["seq"] if last else 0)


def _well_formed(o):
  """An event as this database writes them (what events._public can read)."""
  try:
    canonical = events._canonical(json.loads(o["payload"])) == o["payload"]
  except (TypeError, ValueError):
    return False
  return (canonical and len(o["payload"]) <= events.MAX_PAYLOAD
          and all(isinstance(o.get(k), int) and not isinstance(o.get(k), bool) for k in ("seq", "ts_ms"))
          and all(isinstance(o.get(k), str) and o.get(k) for k in ("kind", "subject",
                                                                     "actor_id"))
          and o.get("actor_kind") in events.ACTOR_KINDS
          and (o.get("cause") is None or isinstance(o.get("cause"), str)))


def _bodies(missing, mirror):
  """The bytes of the *missing* BOMs ({sha256: path}) from *mirror*, a checkout
  of the bits-manifests mirror (manifests/<path>), each checked by its sha256."""
  got = {}
  for sha, path in missing.items():
    try:
      with open(os.path.join(mirror, "manifests", path), "rb") as fh:
        body = fh.read()
    except OSError:
      continue
    if hashlib.sha256(body).hexdigest() == sha:
      got[sha] = body
  return got


def recover(conn, client, who, page=1000, mirror=None, actor=None, limit=None):
  """Append the events this database lacks from the outside copy, each checked
  to link onto this chain (all or none), and bring the certified set's tables
  up to them; then outside.recovered. BOMs the set gained meanwhile come from
  *mirror* (a bits-manifests checkout). Run with the worker stopped, or by it at
  start (*actor*): then at most *limit* events, all the worker's own UNATTENDED
  kinds, and no alarm pending. Returns how many events were appended."""
  n, broken = events.verify(conn)
  if broken is not None:
    raise OutsideError("this database's own chain breaks at event %d: restore another"
                       " copy" % broken)
  gap = behind(conn, client)
  if gap is None:
    return 0
  mine, theirs = gap
  if actor is not None:
    if theirs - mine > (limit or 0):
      raise OutsideError("the outside copy holds %d events more, over the %d taken back"
                         " unattended: nothing recovered" % (theirs - mine, limit or 0))
    if _kv(conn, ALARM):
      raise OutsideError("an alarm is pending: nothing recovered")
  last = _last(conn)
  prev, after, rows = (last["hash"] if last else events.GENESIS), mine, []
  while after < theirs:
    got = client.events(after, page)
    if not got:
      break
    for o in got:
      seq = o.get("seq")
      if (seq != after + 1 or not _well_formed(o)
              or o.get("prev_hash") != prev or events._digest(prev, o) != o.get("hash")):
        raise OutsideError("the outside copy does not link at event %s: nothing recovered"
                           % seq)
      rows.append({k: o.get(k) for k in FIELDS})
      prev, after = o["hash"], seq
      if after == theirs:
        break
  if after != theirs:
    raise OutsideError("the outside copy ends at event %d, before its head %d: nothing"
                       " recovered" % (after, theirs))
  if actor is not None:
    since, now = (last["ts_ms"] if last else 0), db.now_ms()
    known = lambda pid: conn.execute("SELECT 1 FROM pipelines WHERE id = ?", (pid,)).fetchone() is not None  # noqa: E731
    odd = sorted({"%s %s" % (r["kind"], r["subject"]) for r in rows if not _unattended(r, since, now, known)})
    if odd:
      raise OutsideError("events a person must look at (%s): nothing recovered" % ", ".join(odd[:5]))
  kinds = {}
  for r in rows:
    kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
  from . import certified

  # What the set gained comes from the mirror, not from these events alone: the
  # outside copy's token could otherwise add to what the worker signs.
  try:
    live, decertified = certified.recovered_changes(rows)
  except (KeyError, ValueError) as e:
    raise OutsideError("a recovered event of the set is malformed (%s): nothing recovered"
                       % e)
  bodies = _bodies(live, mirror) if mirror and live else {}
  lacking = sorted("%s (%s)" % (path, sha[:12]) for sha, path in live.items()
                   if sha not in bodies)
  if lacking:
    raise OutsideError("the certified set gained %d BOM(s) since this copy: pass --mirror"
                       " <a checkout of the bits-manifests mirror holding them>; missing: %s;"
                       " nothing recovered" % (len(lacking), ", ".join(lacking[:5])))
  with db.transaction(conn):
    last = _last(conn)
    if (last["seq"] if last else 0) != mine:
      raise OutsideError("this database changed while recovering: stop the worker and"
                         " the console backend, then try again")
    conn.execute("DELETE FROM kv WHERE key = 'outside.behind'")
    conn.executemany("INSERT INTO events (seq, ts_ms, kind, subject, actor_kind, actor_id,"
                     " cause, payload, prev_hash, hash) VALUES (:seq, :ts_ms, :kind,"
                     " :subject, :actor_kind, :actor_id, :cause, :payload, :prev_hash,"
                     " :hash)", rows)
    try:
      replayed = certified.replay(conn, rows, bodies)
    except (ValueError, KeyError, sqlite3.IntegrityError) as e:
      raise OutsideError("the certified set cannot follow the recovered events (%s:"
                         " %s): nothing recovered" % (type(e).__name__, e))
    if decertified:
      # Their pre-approvals in this copy predate it: a new one certifies them.
      blocked = json.loads(_kv(conn, "certify.decertified") or "{}")
      blocked.update({b: db.now_ms() for b in decertified})
      conn.execute("INSERT INTO kv (key, value) VALUES ('certify.decertified', ?) ON"
                   " CONFLICT(key) DO UPDATE SET value = excluded.value",
                   (json.dumps(blocked, sort_keys=True),))
    alarm = _kv(conn, ALARM)
    conn.execute("DELETE FROM kv WHERE key = ?", (ALARM,))
    conn.execute("INSERT INTO kv (key, value) VALUES ('outside.head', ?) ON CONFLICT(key)"
                 " DO UPDATE SET value = excluded.value",
                 (json.dumps({"seq": theirs, "hash": prev, "ms": db.now_ms()}),))
    events.append(conn, "outside.recovered", "outside", actor or events.Actor("person", who),
                  {"from": mine + 1, "to": theirs, "count": len(rows), "kinds": kinds,
                   "set_events": replayed, "decertified": decertified,
                   "first_ms": rows[0]["ts_ms"], "last_ms": rows[-1]["ts_ms"],
                   "alarm": json.loads(alarm) if alarm else None})
  return len(rows)


def sign_hold(conn, settings, now=None):
  """Why the worker must not sign now, or None. It signs only while the outside
  copy is in step with this database: not diverged, and checked by a recent
  pass (BITS_ORCH_SIGN_OUTSIDE_MINUTES)."""
  if not settings.orch_audit_url:
    return None
  alarm = _kv(conn, ALARM)
  if alarm:
    return ("the outside audit copy diverged (%s): no signing until it is resolved"
            % str(json.loads(alarm).get("reason", ""))[:200])
  head = json.loads(_kv(conn, "outside.head") or "null") or {}
  age = (now or db.now_ms()) - int(head.get("ms") or 0)
  if age > settings.orch_sign_outside_minutes * 60 * 1000:
    return ("the outside audit copy has not been checked for %d minutes: no signing until"
            " it is" % (age // 60000) if head else
            "the outside audit copy has not been checked yet: no signing until it is")
  return None


def clear(conn, who):
  """Clear the alarm once its cause is resolved, so shipping resumes."""
  alarm = _kv(conn, ALARM)
  if not alarm:
    return False
  with db.transaction(conn):
    # Forget the last head too: after a re-seeded outside copy, its head is
    # the one to follow.
    conn.execute("DELETE FROM kv WHERE key IN (?, 'outside.head')", (ALARM,))
    events.append(conn, "outside.cleared", "outside", events.Actor("person", who),
                  {"alarm": json.loads(alarm)})
  return True


def verify(conn, client, page=1000):
  """Walk both copies. Returns (checked, problem): problem is None when the
  outside copy is an intact prefix of (or equal to) this chain."""
  after, prev, checked = 0, events.GENESIS, 0
  while True:
    got = client.events(after, page)
    if not got:
      return checked, None
    for o in got:
      seq = int(o.get("seq") or 0)
      if seq != after + 1:
        return checked, "outside copy skips from %d to %d" % (after, seq)
      if o.get("prev_hash") != prev or events._digest(prev, o) != o.get("hash"):
        return checked, "outside copy's own chain breaks at %d" % seq
      mine = conn.execute("SELECT * FROM events WHERE seq = ?", (seq,)).fetchone()
      if mine is None:
        return checked, "event %d is outside but not here" % seq
      if _row(mine) != {k: o.get(k) for k in _row(mine)}:
        return checked, "event %d differs between here and outside" % seq
      prev, after, checked = o["hash"], seq, checked + 1


def main(argv=None):
  from .. import config
  ap = argparse.ArgumentParser(prog="python -m console_backend.orch.outside")
  ap.add_argument("command", choices=["verify", "status", "clear", "recover"])
  ap.add_argument("--db", default=None, help="the orchestrator database (default BITS_ORCH_DB)")
  ap.add_argument("--by", default=None, help="clear, recover: who did it (recorded)")
  ap.add_argument("--mirror", default=None,
                  help="recover: a checkout of the bits-manifests mirror, for the BOMs the"
                       " set gained since the restored copy")
  args = ap.parse_args(argv)
  settings = config.Settings()
  conn = db.open_checked(args.db or settings.orch_db)
  if args.command == "status":
    print(json.dumps(status(conn), indent=1))
    return 0
  if args.command == "clear":
    if not args.by:
      raise SystemExit("clear needs --by <user>")
    print("cleared" if clear(conn, args.by) else "no alarm")
    return 0
  client = Client.from_settings(settings)
  if client is None:
    raise SystemExit("BITS_ORCH_AUDIT_URL is not set")
  if args.command == "recover":
    if not args.by:
      raise SystemExit("recover needs --by <user>")
    path = args.db or settings.orch_db
    try:
      with db.worker_lock(path):
        n = recover(conn, client, args.by, mirror=args.mirror)
    except db.LockedError:
      raise SystemExit("the worker is running: stop it first")
    except OutsideError as e:
      raise SystemExit(str(e))
    if not n:
      print("nothing to recover: not behind the outside copy (or diverged from it:"
            " see `verify`)")
      return 0
    got = events.since(conn, after=conn.execute("SELECT MAX(seq) FROM events")
                       .fetchone()[0] - 1)[-1]["payload"]
    print("recovered %d event(s), %d to %d: %s" % (n, got["from"], got["to"], ", ".join(
        "%s %d" % kv for kv in sorted(got["kinds"].items()))))
    return 0
  n, local_break = events.verify(conn)
  checked, problem = verify(conn, client)
  print("local chain: %d events, %s" % (n, "intact" if local_break is None
                                        else "breaks at %d" % local_break))
  print("outside copy: %d events checked, %s" % (checked, problem or "matches this chain"))
  return 0 if (problem is None and local_break is None) else 1


if __name__ == "__main__":
  sys.exit(main())
