# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The orchestrator worker: one process, one loop.

Each pass runs the steps in order. A step reads the database and the outside
world, then writes what it decided; a step that fails is logged, recorded as an
event when its error changes, and tried again on the next pass. The steps:
running due actions, then hints, discover, settle, index and index_cli (reconcile.py: what
is true of builds, from GitLab and S3; with BITS_ORCH_QUEUE, after settle, dispatch
starts queued builds on free hosts, build_queue.py), with BITS_ORCH_CVMFS_STATUS the console's
CVMFS status document (cvmfs_status.py), then collect and backfill (failures.py:
every failed job's record, deduplicated into issues), phases (phases.py:
what each finished build's job spent its time on), trace (trace.py: which
build published each CVMFS path), then ship (outside.py: the
events to the outside copy of the audit chain), with BITS_CHAT_URL the help
chat's docs index (chat.py), and the daily backup. Certification
in shadow (shadow.py) runs on a thread of its own, since a first comparison
hashes a whole architecture of the store; so do the worker's certifications
(certifier.py, M8a: the "certify" step only requests them), and the COLLECTORS
(failed jobs' logs, the nightly results, the store's problems, timelines, traces,
scans): a slow one never delays actions or dispatch.

    python -m console_backend.orch.worker      # BITS_ORCH_DB=/orch/orch.db
"""

import hashlib
import json
import logging
import os
import signal
import threading
import time

from .. import config, store_admin
from . import (actions, approvals, authority, build_queue, certified, certifier, chain_runs, chat, cvmfs_status,
               db, events,
               failures, kinds, mirror, nightlies, outside, phases, reconcile, sbom_history,
               sbom_scan, schedules, shadow, store_problems, trace, watches)

log = logging.getLogger("bits_orchestrator")

# Steps that record what the outside world says, and the nightly results read from them:
# no other step waits for them.
COLLECTORS = ("collect", "nightly_results", "chain_record", "backfill", "store_problems", "phases", "trace", "scan",
              "history", "store_match")
STALE_S = 3600                     # the collectors with no step ended this long: a failing step
RESTARTS = 3                       # their thread stopped this often in an hour: not started again

# The steps and thread that certify: their failures are certification failures too.
CERTIFY_STEPS = ("certify", "withdraw", "certifier", "mirror", "marker")


class Worker:
  def __init__(self, conn, settings, interval=30.0, heartbeat=None, path=None):
    self.conn = conn
    self.settings = settings
    self.interval = interval
    self.heartbeat = heartbeat
    self.path = path
    self.outside = outside.Client.from_settings(settings)
    self.shadow = None
    self.certifier = None
    self.collectors = None
    self._local = threading.local()      # the collectors thread's connection
    self._collected = time.monotonic()   # and when a step of theirs last ended
    self._restarts = []                  # when their thread was started again
    self._errors_lock = threading.Lock()
    self.deps = kinds.Deps(settings)
    self.authorize = authority.checker(settings)

    # Actions first, so an approved cancel never waits behind a long catch-up.
    self.steps = [
        ("actions", self._run_actions),
        ("hints", lambda: reconcile.apply_hints(self.conn, self.deps.reader())),
        ("discover", lambda: reconcile.discover(self.conn, self.deps.reader(),
                                                settings.orch_lookback_days)),
        ("settle", lambda: reconcile.settle(self.conn, self.deps.reader())),
        ("index", lambda: reconcile.index(self.conn, self.deps.store())),
        ("index_cli", lambda: reconcile.index_cli(self.conn, self.deps.store())),
        ("collect", lambda: failures.collect(self._c(), self.deps.reader())),
        ("backfill", lambda: failures.backfill(self._c(), self.deps.reader(),
                                               settings.orch_backfill_days,
                                               settings.orch_lookback_days)),
        # What each finished build's job spent its time on (the timeline).
        ("phases", lambda: phases.step(self._c(), self.deps.reader())),
        # Which build published each CVMFS path (bits trace).
        ("trace", lambda: trace.step(self._c(), settings.orch_prepub_urls)),
        ("ship", lambda: outside.ship(self.conn, self.outside)),
        # The help chat's votes and unanswered questions older than 90 days, chat on or off.
        ("chat_kept", lambda: chat.expire(self.conn)),
        ("backup", self._backup),
    ]
    if settings.store_admin_configured():
      # bits-store's warnings and errors, as issues beside the builds' (store_problems.py).
      self.steps.insert(self.steps.index(next(s for s in self.steps if s[0] == "backfill")) + 1,
                        ("store_problems", lambda: store_problems.collect(
                            self._c(), lambda since: store_admin.problems(settings, since))))
    if settings.orch_certify:
      # Request the certifications of new builds, after they are
      # recorded; the certifier thread runs them.
      at = [n for n, _ in self.steps].index("index") + 1
      self.steps.insert(at, ("certify", lambda: certifier.trigger(
          self.conn, settings, self.deps.reader())))

      # Its own step: a paused or failing certify step never holds back a
      # revocation.
      self.steps.insert(at, ("withdraw", lambda: certifier.withdrawals(self.conn, settings)))
    if settings.orch_cvmfs_status:
      # The console's CVMFS status, from the builds just recorded.
      at = [n for n, _ in self.steps].index("index") + 1
      self.steps.insert(at, ("cvmfs_status", self._cvmfs_status))
    if settings.orch_queue:
      # Queued builds start on free hosts, once the running ones are settled.
      at = [n for n, _ in self.steps].index("settle") + 1
      self.steps.insert(at, ("dispatch", self._dispatch))

      # The nightly schedules that are due queue their builds, for this dispatch,
      # and those whose followed branches moved their commit builds.
      self.steps.insert(at, ("watches", self._watches))
      self.steps.insert(at, ("chains", self._chains))       # after the nights: they go first
      self.steps.insert(at, ("schedules", self._schedules))

      # What became of their runs, once pipelines and failures are recorded.
      at = [n for n, _ in self.steps].index("collect") + 1
      self.steps.insert(at, ("nightly_results", lambda: nightlies.results(self._c())))
      self.steps.insert(at + 1, ("chain_record", lambda: chain_runs.record(self._c(), self.deps.store())))
    if settings.orch_scanner_url:
      # The published builds' SBOMs against the scanner's vulnerability database.
      at = [n for n, _ in self.steps].index("trace") + 1
      self.steps.insert(at, ("scan", lambda: sbom_scan.step(
          self._c(), self.deps.store(), settings.orch_scanner_url, settings.orch_scans_dir)))

      # Each release's risk, once a day (the Vulnerabilities page's chart).
      self.steps.insert(at + 1, ("history", lambda: sbom_history.snapshot(self._c())))
    if settings.orch_owns_set:
      # M8b: the set is the worker's; bits-manifests mirrors it, and the
      # store says whose manifests these are.
      self.steps.insert(len(self.steps) - 3, ("mirror", self._mirror))
      self.steps.insert(len(self.steps) - 3, ("marker", self._marker))

      # Each certified BOM against its build's copy in the store (shadow.py did it
      # before M8b; without it the set stayed "unchecked").
      at = [n for n, _ in self.steps].index("trace") + 1
      self.steps.insert(at, ("store_match", lambda: certified.match_store(self._c(), self.deps.store())))
    if settings.chat_url:
      # The help chat's docs index, from GitHub.
      self.steps.insert(len(self.steps) - 2, ("chat_docs", lambda: chat.step(self.conn, settings)))
    self._errors = {}                 # step -> last error text
    self._stop = threading.Event()

  def _c(self):
    """This thread's connection: the collectors' own, else the worker's."""
    return getattr(self._local, "conn", None) or self.conn

  def _cvmfs_status(self):
    from .. import forge_ops
    forge, store = forge_ops.GitLabForge.from_settings(self.settings), self.deps.store()
    if forge is None or store is None:
      raise RuntimeError("BITS_ORCH_CVMFS_STATUS needs the ops token (BITS_FORGE_OPS_TOKEN)"
                         " and the store (BITS_ORCH_STORE)")
    cvmfs_status.step(self.conn, forge, store)

  def _dispatch(self):
    forge = self.deps.forge()
    hs = build_queue.hosts(forge)
    if hs is None:                    # GitLab cannot tell: the hosts it last gave
      hs = build_queue.last_hosts(self.conn)
    try:
      # A certifying build's batch approval becomes its pipeline's pre-approval.
      build_queue.dispatch(self.conn, forge, hs, approvals.preapprove_queued)
    except build_queue.Stop as e:
      raise RuntimeError("builds wait: %s" % e)

  def _schedules(self):
    refs = self.settings.forge_refs
    nightlies.step(self.conn, self.deps.reader(), "main" if "main" in refs else sorted(refs)[0],
                   schedules.time_zone())

  def _chains(self):
    refs = self.settings.forge_refs
    chain_runs.step(self.conn, self.deps.reader(), "main" if "main" in refs else sorted(refs)[0],
                    schedules.time_zone(), every_s=self.settings.orch_watch_s)

  def _watches(self):
    refs = self.settings.forge_refs
    watches.step(self.conn, self.deps.reader(), "main" if "main" in refs else sorted(refs)[0],
                 schedules.time_zone(), every_s=self.settings.orch_watch_s)

  def _mirror(self):
    from .. import forge_ops
    forge = forge_ops.GitLabForge.from_settings(self.settings, "mirror",
                                                project=self.settings.orch_manifests_project)
    mirror.push(self.conn, self.settings, forge)

  def _marker(self):
    if self._errors.get("marker") is None and getattr(self, "_marked", False):
      return
    from .. import credproxy
    store = self.deps.store()
    if store is None:
      raise RuntimeError("BITS_ORCH_STORE is not set: the worker that owns the set"
                         " writes its manifests there")
    mirror.write_marker(self.conn, self.settings, store, credproxy.s3_writer(self.settings)[0],
                        certifier.issuer(store), certifier.write_prefix(self.settings))
    self._marked = True

  def _backup(self):
    if self.settings.orch_backup_dir:
      path = db.backup(self.conn, self.settings.orch_backup_dir)
      if path:
        log.info("database copied to %s", path)

  def _run_actions(self):
    # Certifications run on the certifier thread: hashing a stack must
    # never delay a cancel.
    actions.run_due(self.conn, self.deps, self.authorize, exclude={certifier.KIND, certifier.WITHDRAW,
                                                               certifier.DECERTIFY,
                                                               certifier.DECERTIFY_PACKAGE})

  def _note(self, step, error, conn=None):
    """Record a step's failure or recovery as an event, but only when it
    changes, so a step failing every pass does not flood the log. *conn*:
    the connection of the thread the step runs on. Redacted: the chain keeps it."""
    error = None if error is None else failures.redact(error)
    with self._errors_lock:          # the collectors' thread and the certifier's note too
      if self._errors.get(step) == error:
        return
      self._errors[step] = error
    conn = conn or self._c()
    try:
      with db.transaction(conn):
        events.append(conn, "worker.step_failed" if error else "worker.step_recovered",
                      "worker", events.WORKER, {"step": step, "error": error})
      if error and step in CERTIFY_STEPS:           # on the Failures page too, once a day
        day = time.strftime("%Y-%m-%d", time.gmtime())
        digest = hashlib.sha256(failures.normalize(error).encode()).hexdigest()[:16]
        certifier._report(
            conn, "step:%s:%s:%s" % (step, day, digest), 0, failures.CERTIFIED_SET,
            "the worker's %s step failed: %s" % (step, error), "certify:step")
    except Exception:
      log.exception("cannot record step state for %s", step)

  def run_once(self):
    self._run([s for s in self.steps if self.collectors is None or s[0] not in COLLECTORS])
    if self.collectors is not None:
      self._watch_collectors()
    if self.heartbeat:            # whole or not at all: the health check reads it
      with open(self.heartbeat + ".new", "w") as fh:
        fh.write(str(int(time.time())))
      os.replace(self.heartbeat + ".new", self.heartbeat)

  def _watch_collectors(self):
    """Their thread started again if it stopped, at most RESTARTS times an hour; no step
    of theirs ended for STALE_S (a call that hangs) is a failing step."""
    late, now = max(STALE_S, 10 * self.interval), time.monotonic()
    if not self.collectors.is_alive() and not self._stop.is_set():
      self._restarts = [t for t in self._restarts if now - t < 3600]
      if len(self._restarts) >= RESTARTS:
        self._note("collectors", "their thread stopped %d times in an hour; started"
                   " again an hour after the first" % RESTARTS)
        return
      self._restarts.append(now)
      self._note("collectors", "their thread stopped; started again")
      self._start_collectors()
    elif now - self._collected > late:
      self._note("collectors", "no step of theirs ended for over %d minutes" % (late // 60))
    elif self._errors.get("collectors"):
      self._note("collectors", None)

  def _run(self, steps):
    for name, step in steps:
      if self._stop.is_set():
        break
      try:
        step()
      except Exception as exc:
        log.exception("step %s failed", name)
        self._note(name, "%s: %s" % (type(exc).__name__, exc))
      else:
        if self._errors.get(name):
          self._note(name, None)
      finally:
        if threading.current_thread() is self.collectors:
          self._collected = time.monotonic()    # progress: a step of theirs ended

  def _collect(self):
    """The COLLECTORS, on this thread with a connection of its own, every interval."""
    while not self._stop.is_set():
      try:
        self._local.conn = db.connect(self.path)
      except Exception:
        log.exception("collectors: cannot open %s; trying again", self.path)
        self._stop.wait(max(60.0, self.interval))
        continue
      try:
        while not self._stop.is_set():
          began = time.monotonic()
          self._run([s for s in self.steps if s[0] in COLLECTORS])
          self._stop.wait(max(1.0, self.interval - (time.monotonic() - began)))
      finally:
        self._local.conn.close()

  def _check_outside(self):
    """Refuse to start on a database restored from a copy older than the
    outside one: the first event appended would fork the chain."""
    if self.outside is None:
      return

    # Signing waits for this run's first comparison, not one the database
    # (perhaps a restored copy) remembers.
    with db.transaction(self.conn):
      r = self.conn.execute("SELECT value FROM kv WHERE key = 'outside.head'").fetchone()
      if r:
        self.conn.execute("UPDATE kv SET value = ? WHERE key = 'outside.head'",
                          (json.dumps(dict(json.loads(r["value"]), ms=0)),))
    try:
      gap = outside.behind(self.conn, self.outside)
    except outside.OutsideError as e:
      log.warning("cannot compare with the outside audit copy (%s); signing waits until"
                  " it is in step", e)
      return
    why = "not taken back unattended (BITS_ORCH_AUTO_RECOVER=0)"
    if gap and self.settings.orch_auto_recover:
      gap, why = self._take_back(gap)
    if not gap:      # an earlier start's mark: cleared once the copy is not ahead (fixed)
      try:
        clear = not outside.ahead(self.conn, self.outside)     # diverged: kept
      except outside.OutsideError as e:
        log.warning("cannot compare with the outside audit copy (%s)", e)
        return
      if clear:
        with db.transaction(self.conn):
          if self.conn.execute("DELETE FROM kv WHERE key = 'outside.behind'").rowcount:
            log.warning("the outside audit copy is no longer ahead of this database:"
                        " events are recorded again")
      return
    with db.transaction(self.conn):
      self.conn.execute("INSERT INTO kv (key, value) VALUES ('outside.behind', ?)"
                        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (json.dumps({"seq": gap[0], "outside": gap[1]}),))
    raise outside.OutsideError(
        "this database ends at event %d, the outside audit copy at %d: it was restored"
        " from an older copy (%s). With the worker stopped, run `python -m"
        " console_backend.orch.outside recover --by <you>`" % (gap + (why,)))

  def _take_back(self, gap):
    """Events a power cut lost (the outside copy fsyncs each one, this database may
    not have): the worker's own few taken back with every check of recover.
    (None, '') when done or no longer behind, else ((local seq, outside seq), why not)."""
    try:
      n = outside.recover(self.conn, self.outside, None, actor=events.WORKER,
                          limit=self.settings.orch_auto_recover)
    except outside.OutsideError as e:
      try:
        now = outside.behind(self.conn, self.outside)
      except outside.OutsideError:
        now = gap
      if now is None:                                   # the backend forked it meanwhile: ship says
        log.warning("not taken back unattended (%s); no longer a prefix of the outside copy", e)
      return now, "not taken back unattended: %s" % e
    if n:
      log.warning("took back %d event(s) from the outside audit copy, %d to %d (this"
                  " database lost them)", n, gap[0] + 1, gap[0] + n)
    return None, ""

  def start(self):
    self._check_outside()
    with db.transaction(self.conn):
      events.append(self.conn, "worker.started", "worker", events.WORKER,
                    {"schema": db.SCHEMA_VERSION})
    failures.seed_signatures(self.conn)
    n = actions.recover(self.conn)
    if n:
      log.warning("recovered %d interrupted action(s)", n)
    if self.path and self.settings.orch_manifests_project and not self.settings.orch_owns_set:
      # Until M8b: the set is read from bits-manifests and its certifications
      # compared. Once the worker owns the set, it mirrors it there instead.
      self.shadow = shadow.Runner(self.path, self.settings, self.deps, self.interval,
                                  self._stop, lambda c, step, err: self._note(step, err, c))
      self.shadow.start()
    if self.path and self.settings.orch_certify:
      self.certifier = certifier.Certifier(
          self.path, self.settings, lambda: kinds.Deps(self.settings), self.authorize,
          self.interval, self._stop, lambda c, step, err: self._note(step, err, c))
      self.certifier.start()
    if self.path:
      self._start_collectors()

  def _start_collectors(self):
    self._collected = time.monotonic()
    self.collectors = threading.Thread(target=self._collect, name="collectors", daemon=True)
    self.collectors.start()

  def loop(self):
    self.start()
    while not self._stop.is_set():
      began = time.monotonic()
      self.run_once()
      self._stop.wait(max(1.0, self.interval - (time.monotonic() - began)))
    for t in (self.shadow, self.certifier, self.collectors):
      if t is not None:
        t.join(timeout=5)
    with db.transaction(self.conn):
      events.append(self.conn, "worker.stopped", "worker", events.WORKER, {})

  def stop(self, *_):
    self._stop.set()


def main():
  logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
  settings = config.Settings()
  if not settings.orch_db:
    raise SystemExit("BITS_ORCH_DB is not set")
  problem = authority.unresolvable(settings)
  if problem:
    raise SystemExit(problem)
  path = settings.orch_db
  db.private_dir(os.path.dirname(os.path.abspath(path)))
  try:
    with db.worker_lock(path):
      conn = db.connect(path)
      db.migrate(conn)
      w = Worker(conn, settings, interval=settings.orch_interval,
                 heartbeat=path + ".heartbeat", path=path)
      signal.signal(signal.SIGTERM, w.stop)
      signal.signal(signal.SIGINT, w.stop)
      log.info("orchestrator worker on %s (schema %d, every %ss)",
               path, db.SCHEMA_VERSION, settings.orch_interval)
      if outside.missing(settings):
        log.warning("%s", outside.missing(settings))
      w.loop()
  except db.LockedError as e:
    raise SystemExit("bits-orchestrator: %s; not starting a second worker" % e)
  except outside.OutsideError as e:
    raise SystemExit("bits-orchestrator: %s" % e)


if __name__ == "__main__":
  main()
