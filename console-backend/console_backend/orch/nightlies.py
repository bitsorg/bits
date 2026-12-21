# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The nights of the jobs (ADR bits 0007, 0009): their nightly and publish schedules
firing them, one queued build per cell (platform, variant), and their runs
(schedule_runs), one per cell and night.

A schedule fires its job when its time has come since it last fired: one build per
platform goes to the build queue, with the variables the GitLab fan-out sends
(scripts/lib-pipeline-dispatch.sh in bits-console), resolved from the console's
config/platforms.yaml and the community's ui-config.yaml: its defaults with the
community's defaults_overlay, as DEFAULTS too, and the night's --day, so a
nightly layout is resolved as it was built. A night missed while
the worker was down fires on its return within GRACE_MS; older ones are not
run. A platform whose previous night still waits or builds skips this one.
A certifying schedule's builds certify under its standing approval in force
(schedule:<id>@<content_sha256>); without one they build and certify nothing.

A publishing run (fired_by publish; its trigger: time or manual) builds
what a night does but publishes to the final destination: --day= collapses a
template's {day}, as a Production build from the console. It publishes only
under the schedule's standing approval in force, covering its groups, with a run
left for each build (taken when it fires, not given back if it is canceled; a
certifying build's when it starts);
without one it only builds.
A chain's step (fired_by chain; its trigger: development, test or release) builds as a commit run
does or publishes as a publishing run does. Nights, commit runs, publishing runs
and chain steps do not hold each other.
"""

import datetime as dt
import json
import logging
import re
import secrets

import yaml

from ..build_args import problem as args_problem
from . import approvals, build_queue, db, events, jobs, schedules

log = logging.getLogger("bits_orchestrator.nightlies")

GRACE_MS = 6 * 3600 * 1000
SUFFIX = " [nightly]"              # the pipeline name's, as the GitLab fan-out's
PUBLISH_SUFFIX = " [publish]"      # ... of a publishing run
_KINDS = {"time": ("time", "manual"), "manual": ("time", "manual"),   # what holds what
          "commit": ("commit",), "publish": ("publish",), "chain": ("chain",)}
_OPEN = ("queued", "running")
_RESOLVED = re.compile(r"[A-Za-z0-9._:/@+-]{1,300}", re.ASCII)   # an image, a directory, an arch


class Unbuildable(ValueError):
  """A night that cannot be built as configured: why (recorded on its runs)."""


# --- what a night's build is ---------------------------------------------------

def resolve_platform(platform, defaults, community_cfg):
  """(image, install_dir, bits architecture, runner architecture) of *platform*:
  the community's platforms entry (name or name|image|install_dir|arch) first,
  then config/platforms.yaml, as lib-pipeline-dispatch.sh resolve_platform.
  Unbuildable when neither has it, or a value is not a plain word."""
  img = install_dir = arch = ""
  listed = False
  for e in (community_cfg.get("platforms") or []):
    if isinstance(e, str):
      parts = [x.strip() for x in e.split("|")]
      if parts and parts[0] == platform:
        img, install_dir, arch = (parts[1:] + ["", "", ""])[:3]
        listed = True
        break
  d = next((p for p in defaults if isinstance(p, dict) and p.get("name") == platform), None)
  if not listed and d is None:
    raise Unbuildable("platform %s is in neither the community's ui-config.yaml nor"
                      " config/platforms.yaml" % platform)
  d = d or {}
  img = img or str(d.get("image") or d.get("docker_image") or "")
  install_dir = install_dir or str(d.get("install_dir") or platform)
  arch = arch or str(d.get("arch") or platform)
  for what, v in (("image", img), ("install_dir", install_dir), ("arch", arch)):
    if v and not _RESOLVED.fullmatch(v):
      raise Unbuildable("platform %s: its %s %r is not a plain word" % (platform, what, v))
  return img, install_dir, arch, runner_arch(platform)


def runner_arch(platform):
  """The architecture of the build hosts that build *platform*."""
  return "aarch64" if "aarch64" in platform else "x86_64"


WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")     # bits' {day}


def defaults_chain(s, community_cfg, variant=""):
  """A cell's defaults: its *variant*, then the schedule's, with the community's
  defaults_overlay last, as the console's Build dialog sends them (Testbed's
  points the publish at its repo)."""
  overlay = str(community_cfg.get("defaults_overlay") or "").strip()
  parts = [p for p in (variant + "::" + s["defaults"]).split("::") if p and p != overlay]
  chain = "::".join(parts + ([overlay] if overlay else []))
  if not jobs.DEFAULTS_RE.fullmatch(chain):
    raise Unbuildable("the defaults %r (with the community's defaults_overlay %r) are not a defaults"
                      " chain of at most 200 characters" % (chain, overlay))
  return chain


def build_args(s, platform_arch, image, max_jobs, day="", defaults=None):
  """BITS_BUILD_ARGS, in lib-pipeline-dispatch.sh's order, with the schedule's
  `set` variables before its extra arguments; *day* (its night's) fills a
  nightly layout's {day}, whenever the queue starts the build (None: --day=,
  no {day}, the final destination); *defaults*: the chain (defaults_chain),
  else the schedule's."""
  defaults = s["defaults"] if defaults is None else defaults
  a = []
  if s["rebuild"]:
    a += ["--force-rebuild", s["package"]]
  if platform_arch:
    a += ["--architecture", platform_arch]
  if image:
    a += ["--docker", "--docker-image", image]
  if s["jobs"]:
    a += ["-j", str(s["jobs"])]
  if max_jobs > 0:
    a.append("--docker-extra-args=--cpus=%d" % max_jobs)
  a += ["--sandbox", "off"]
  if s["debug"]:
    a.append("--debug")
  if defaults:
    a += ["--defaults", defaults]
  if day is None:
    a.append("--day=")
  elif day:
    a += ["--day", day]
  for k, v in s["set"].items():                # release=refs/tags/X: bits takes X (BITS_REF_TAGS says a tag)
    a += ["--set", jobs.bits_set(k, v)]
  if s["extra_build_args"]:
    a.append(" ".join(s["extra_build_args"].split()))
  why = args_problem(" ".join(a).split(), image=image)     # a schedule saved before the check
  if why:
    raise Unbuildable("its bits build arguments: %s" % why)
  return " ".join(a)


def variables(s, platform, cfg, certifier, night="", variant="", final=False, tests=""):
  """The queued build of *platform* on *night* (ISO date): [{key, value}]. *cfg*:
  config(); *certifier*: who certifies (the standing approval's approver), or
  None. DEFAULTS too: the build job resolves its CVMFS target with it. *final*:
  a publishing run's, to the final destination (no {day}). *tests* (a workflow's
  test and release stages): "run" (--run-tests) or "retest" (--retest), and the job fails on them."""
  img, install_dir, arch, runner = resolve_platform(platform, cfg["platforms"], cfg["community"])
  day = None if final else WEEKDAYS[dt.date.fromisoformat(night).weekday()] if night else ""
  chain = defaults_chain(s, cfg["community"], variant)
  v = [("PACKAGE", s["package"]), ("PLATFORM", platform), ("RUNNER_ARCH", runner),
       ("BITS_RUNNER_TAG", build_queue.ARCH_TAG + runner), ("COMMUNITY", s["community_dir"]),
       ("CVMFS_INSTALL_DIR", install_dir),
       ("BITS_BUILD_ARGS", build_args(s, arch, img, cfg["max_jobs"], day, chain)
        + {"run": " --run-tests", "retest": " --retest"}.get(tests, "")), ("BITS_TESTS_GATE", "true" if tests else ""),
       ("DEFAULTS", chain), ("VERSION", s["version"]), ("BITS_EXTRA_REPOS", s["extra_repos"]),
       ("BITS_REF_TAGS", "release" if s["set"].get("release", "").startswith(jobs.REF_TAG) else ""),
       ("PUBLISH_CVMFS", "true" if s["cvmfs"] else ""),
       ("CVMFS_RELEASE_VIEW", "true" if s["cvmfs"] and s.get("release_view") else ""),
       ("CERTIFY", "true" if certifier else ""), ("BITS_CERTIFIER", certifier or ""),
       ("PREPUB_PUBLISH_PATH", s.get("publish_path") or ""), ("PREPUB_DIRECT_S3", s.get("direct_s3") or ""),
       ("PREPUB_REPLACE_ON_CONFLICT", s.get("replace_on_conflict") or ""),
       ("NIGHTLY_SUFFIX", PUBLISH_SUFFIX if final else SUFFIX)]
  return [{"key": k, "value": x} for k, x in v if x]


def _yaml(reader, path, ref):
  raw = reader.file_raw(path, ref)
  if raw is None:
    return {}
  doc = yaml.safe_load(raw.decode() if isinstance(raw, bytes) else raw) or {}
  return doc if isinstance(doc, dict) else {}


def config(reader, community_dir, ref):
  """What resolving a community's platforms needs, from the console project at *ref*.
  Unbuildable when its ui-config.yaml is not there or does not parse; a GitLab
  that cannot be read raises as it does (the night is tried again)."""
  try:
    community = _yaml(reader, "communities/%s/ui-config.yaml" % community_dir, ref)
    platforms = _yaml(reader, "config/platforms.yaml", ref).get("platforms") or []
    build = _yaml(reader, "config/monitoring.yaml", ref).get("build") or {}
  except yaml.YAMLError as e:
    raise Unbuildable("the console's configuration does not parse: %s" % str(e)[:200])
  if not community:
    raise Unbuildable("communities/%s/ui-config.yaml is not in the console project" % community_dir)
  try:
    max_jobs = int(build.get("max_jobs_per_container") or 0)
  except (TypeError, ValueError):
    max_jobs = 0
  return {"platforms": platforms if isinstance(platforms, list) else [], "community": community,
          "max_jobs": max_jobs}


# --- runs --------------------------------------------------------------------------

def _run(conn, s, night, cell, attempt, state, reason="", entry=None, now=None, fired_by="time", commits="",
         trigger="", schedule_id=None):
  now = now or db.now_ms()
  conn.execute("INSERT INTO schedule_runs (job_id, night, platform, variant, attempt, state,"
               " content_sha256, queue_entry, reason, created_ms, updated_ms, fired_by, commits, trigger,"
               " schedule_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (s["id"], night, cell[0], cell[1], attempt, state, s["content_sha256"], entry,
                reason[:500], now, now, fired_by, commits, trigger, schedule_id))


def _attempt(conn, sid, night, cell):
  r = conn.execute("SELECT MAX(attempt) AS a FROM schedule_runs WHERE job_id = ? AND"
                   " night = ? AND platform = ? AND variant = ?", (sid, night) + tuple(cell)).fetchone()
  return (r["a"] or 0) + 1


def still_open(conn, sid, cell, fired_by):
  # Nights, commit runs, publishing runs and chain steps do not hold each other.
  kinds = _KINDS[fired_by]
  return conn.execute("SELECT 1 FROM schedule_runs WHERE job_id = ? AND platform = ? AND variant = ?"
                      " AND state IN ('queued', 'running') AND fired_by IN (%s) LIMIT 1"
                      % ",".join("?" * len(kinds)), (sid,) + tuple(cell) + kinds).fetchone()


def _standing(conn, s, n):
  """(the standing approval in force that covers *n* builds of *s*: its groups,
  a run each; or None, why not). Certifying builds still waiting hold their runs."""
  a = approvals.standing_in_force(conn, jobs.subject(s["id"]), s["content_sha256"])
  if not a or not set(s["certify_groups"]) <= set(a["groups"]):
    return None, "no standing approval"

  # Each build's pre-approval takes a run when it starts: those still waiting count.
  waiting = conn.execute("SELECT COUNT(*) AS n FROM build_queue WHERE requested_by IN (?, ?) AND certify = 1"
                         " AND state IN ('queued', 'dispatching')",
                         (jobs.subject(s["id"]), jobs.legacy_subject(s["id"]))).fetchone()["n"]
  if a["runs_left"] - waiting < n:
    return None, "the standing approval has %d runs left%s" % (
        a["runs_left"], ", %d of them for builds still waiting" % waiting if waiting else "")
  return a, ""


def _certifier(conn, s, n):
  """(who certifies *n* builds of the night, or None; why not)."""
  if not s["certify"]:
    return None, ""
  a, why_not = _standing(conn, s, n)
  return (a["approver"], "") if a else (None, "built, not certified: " + why_not)


def fire_night(conn, s, night, cells, cfg, ref, why, now=None, fired_by="time", commits="", trigger="",
               by="", schedule_id=None, hosts=None):
  """Within the caller's transaction: queue *night*'s builds of *cells*
  [(platform, variant)] (a cell still waiting or building skips it, one that
  cannot be built is not run). *fired_by*: time, manual, commit, publish or chain; a
  commit run certifies and publishes nothing, a publishing run (*trigger*: time
  or manual) publishes to the final destination under the standing
  approval, a chain step as one of them (*trigger*: development, test or release);
  *commits*: the heads when it fired, JSON; *by*: who asked (Run now); *schedule_id*:
  the schedule that fired it; *hosts*: {cell_key: the host its build prefers}. Returns the
  runs' states by cell_key."""
  note = ""
  publishing = fired_by == "publish" or (fired_by == "chain" and trigger == "release" and not jobs.builds_only(s))
  if fired_by == "commit" or (fired_by == "chain" and not publishing):
    s = dict(s, certify=False, cvmfs=False)
  run = lambda c, attempt, state, reason="", entry=None: _run(  # noqa: E731
      conn, s, night, c, attempt, state, reason, entry, now, fired_by, commits, trigger, schedule_id)
  # A workflow's test and release stages: each step's package is tested, also when reused
  # without a result that passed (--retest); the tests of what else its build builds run too.
  tests = "retest" if fired_by == "chain" and trigger in ("test", "release") else ""
  go, states = [], {}
  for c in cells:
    key, attempt = jobs.cell_key(*c), _attempt(conn, s["id"], night, c)
    if still_open(conn, s["id"], c, fired_by):
      if why == "scheduled":                 # Run now records nothing: its run still goes on
        run(c, attempt, "skipped", "the previous night still runs")
      states[key] = "skipped"
      continue
    try:
      variables(s, c[0], cfg, None, night, c[1], final=publishing, tests=tests)   # its arguments too
    except Unbuildable as e:
      run(c, attempt, "not_run", str(e))
      states[key] = "not_run"
      continue
    go.append((c, attempt))
  if publishing and go:
    a, why_not = _standing(conn, s, len(go))

    # A certifying build takes its run when it starts, one that only publishes now.
    if a and not s["certify"] and not approvals.take_runs(
            conn, a["id"], len(go), {"job": jobs.subject(s["id"]), "night": night, "trigger": trigger}):
      a, why_not = None, "the standing approval has no runs left"
    if not a and fired_by == "chain":              # a release step that cannot publish is not built
      for c, attempt in go:
        run(c, attempt, "not_run", "not published: " + why_not)
        states[jobs.cell_key(*c)] = "not_run"
      go = []
    s, note = (dict(s, cvmfs=True), note) if a else \
        (dict(s, cvmfs=False, certify=False), "built, not published: " + why_not)
  certifier, why_not = _certifier(conn, s, len(go))
  note = note or why_not or ("a commit build: not certified, not published" if fired_by == "commit" else
                             "%s: not certified, not published" % trigger if fired_by == "chain" and not publishing
                             else "")
  if go:
    builds = [("%s%s (%s)" % (s["package"], " " + s["version"] if s["version"] else "", ", ".join(filter(None, c))),
               variables(s, c[0], cfg, certifier, night, c[1], final=publishing, tests=tests), None,
               (hosts or {}).get(jobs.cell_key(*c), "")) for c, _a in go]
    batch, ids = build_queue.add_in(conn, s["community"], jobs.subject(s["id"]), ref, builds,
                                    events.WORKER, batch="%s:%s:%s" % (jobs.subject(s["id"]), night,
                                                                       secrets.token_hex(4)))
    for (c, attempt), entry in zip(go, ids):
      run(c, attempt, "queued", note, entry)
      states[jobs.cell_key(*c)] = "queued"
  events.append(conn, "schedule.fired", jobs.subject(s["id"]), events.WORKER,
                {"night": night, "why": why, "runs": states, "certifier": certifier,
                 "fired_by": fired_by, "trigger": trigger or None,
                 "commits": json.loads(commits) if commits else None, "requested_by": by or None,
                 "schedule": schedule_id})
  return states


def _not_run(conn, s, night, reason, now, when):
  """Job *s*'s *night* that schedule *when* did not fire, and why."""
  kind = dict(fired_by="publish", trigger="time") if when["kind"] == "publish" else {}
  for c in jobs.cells(s):
    _run(conn, s, night, c, _attempt(conn, s["id"], night, c), "not_run", reason, now=now, schedule_id=when["id"],
         **kind)
  events.append(conn, "schedule.not_run", jobs.subject(s["id"]), events.WORKER,
                {"night": night, "reason": reason, "publish": when["kind"] == "publish", "schedule": when["id"]})


def run_now(conn, sid, platforms, cfg, ref, tz, user, now=None, cells=None, publish=False):
  """Within the caller's transaction: Run now (every cell) or Run again (the
  cells of some *platforms*, or some *cells* by cell_key): today's night, each
  cell's next attempt; *publish*: Publish now, a publishing run. The states, or
  None when the schedule is not there."""
  s = jobs.get(conn, sid)
  if s is None:
    return None
  if publish and not jobs.publishes(s):
    raise jobs.Invalid("publish: the job does not publish to the final destination")
  now = now or db.now_ms()
  night = dt.datetime.fromtimestamp(now / 1000, tz).date().isoformat()
  every = {jobs.cell_key(*c): c for c in jobs.cells(s)}
  for what, asked, known in (("platforms", platforms or [], s["platforms"]), ("cells", cells or [], every)):
    if len(set(asked)) != len(asked):
      raise jobs.Invalid("%s: each once" % what)
    unknown = set(asked) - set(known)
    if unknown:
      raise jobs.Invalid("%s: not the job's: %s" % (what, ", ".join(sorted(unknown))))
  chosen = [c for k, c in every.items() if (not platforms and not cells) or c[0] in (platforms or [])
            or k in (cells or [])]
  if publish:
    return fire_night(conn, s, night, chosen, cfg, ref, "publish now by %s" % user, now,
                      fired_by="publish", trigger="manual", by=user)
  return fire_night(conn, s, night, chosen, cfg, ref, "run now by %s" % user, now, fired_by="manual",
                    by=user)


def due(conn, now, tz):
  """[(job, schedule, [(night, ms)])] of the enabled nightly and publish schedules
  whose time came since they last fired (a publish one's job must publish)."""
  out = []
  for w in schedules.firing(conn, ("nightly", "publish")):
    s = jobs.get(conn, w["job_id"])
    occ = schedules.occurrences(w, w["last_fired_ms"], now, tz)
    if s and occ and (w["kind"] != "publish" or jobs.publishes(s)):     # deleted meanwhile: none
      out.append((s, w, occ))
  return out


def step(conn, reader, ref, tz, now=None):
  """The worker step: fire each job whose nightly or publish schedule is due.
  Returns how many fired."""
  now = now or db.now_ms()
  fired, cfgs, unread = 0, {}, {}
  for s, w, occ in due(conn, now, tz):
    night, ms = occ[-1]
    late = now - ms > GRACE_MS
    cfg = None
    if not late:
      if s["community_dir"] not in cfgs:             # read before the write lock
        try:
          cfgs[s["community_dir"]] = config(reader, s["community_dir"], ref)
        except Unbuildable as e:
          cfgs[s["community_dir"]] = e
        except Exception as e:                     # GitLab: this night again next pass
          log.warning("schedule %s: the console's configuration: %s", s["id"], e)
          unread.setdefault(s["community_dir"], []).append(str(s["id"]))
          continue
      cfg = cfgs[s["community_dir"]]
    with db.transaction(conn):
      fresh, again = jobs.get(conn, s["id"]), schedules.get(conn, w["id"])
      if fresh is None or not fresh["enabled"] or fresh["content_sha256"] != s["content_sha256"] \
              or again is None or again != w:
        continue                                    # changed meanwhile: the next pass
      for n, _ms in occ[-15:-1]:                    # the last two weeks' at most
        _not_run(conn, s, n, "the orchestrator was not running", now, w)
      if late:
        _not_run(conn, s, night, "not fired in time: the orchestrator was not running,"
                                 " or the console's configuration could not be read", now, w)
      elif isinstance(cfg, Unbuildable):
        _not_run(conn, s, night, str(cfg), now, w)
      elif w["kind"] == "publish":
        fire_night(conn, s, night, jobs.cells(s), cfg, ref, "scheduled publish", now,
                   fired_by="publish", trigger="time", schedule_id=w["id"])
        fired += 1
      else:
        fire_night(conn, s, night, jobs.cells(s), cfg, ref, "scheduled", now, schedule_id=w["id"])
        fired += 1
      conn.execute("UPDATE schedules SET last_fired_ms = ? WHERE id = ?", (now, w["id"]))
  if unread:
    raise RuntimeError("the console's configuration could not be read for %s" % "; ".join(
        "community %s (schedules %s)" % (c, ", ".join(ids)) for c, ids in sorted(unread.items())))
  return fired


# --- what became of them -----------------------------------------------------

NO_HOST_MS = 12 * 3600 * 1000      # still waiting for a host this long after it fired: not run
CHAIN_WAIT_MS = 24 * 3600 * 1000   # a workflow's build: its step's other cells may hold the hosts that long
RETRIED_MS = 3 * 86400 * 1000      # a failed run's pipeline looked at again (retried in GitLab)


def _outcome(conn, pid):
  """(state, build_id, failed_at) of a run's pipeline, or None while not recorded."""
  p = conn.execute("SELECT outcome FROM pipelines WHERE id = ? AND is_build = 1", (pid,)).fetchone()
  if p is None:
    return None
  b = conn.execute("SELECT build_id FROM builds WHERE pipeline_id = ? ORDER BY build_id LIMIT 1",
                   (pid,)).fetchone()
  f = conn.execute("SELECT package, job_name FROM failures WHERE pipeline_id = ? AND"
                   " source != 'certify' ORDER BY id LIMIT 1", (pid,)).fetchone()
  state = {"running": "running", "success": "passed", "failed": "failed",
           "canceled": "not_run"}.get(p["outcome"], "running")
  where = "%s (%s)" % (f["package"], f["job_name"]) if f and state == "failed" else ""
  return state, b["build_id"] if b else "", where


def results(conn, now=None):
  """The worker step: each open run (and a recently failed one) from its queued
  build and its pipeline; one waiting NO_HOST_MS (a workflow's CHAIN_WAIT_MS) is taken out of the queue."""
  now = now or db.now_ms()
  rows = conn.execute(
      "SELECT r.*, q.state AS q_state, q.reason AS q_reason, q.pipeline_id AS q_pipeline"
      " FROM schedule_runs r LEFT JOIN build_queue q ON q.id = r.queue_entry"
      " WHERE r.state IN ('queued', 'running') OR (r.state = 'failed' AND r.created_ms > ?)",
      (now - RETRIED_MS,)).fetchall()
  for r in rows:
    new = dict(state=r["state"], reason=r["reason"], pipeline_id=r["pipeline_id"],
               build_id=r["build_id"], failed_at=r["failed_at"])
    cancel = False
    if r["q_state"] is None:
      new.update(state="not_run", reason="its queued build is gone")
    elif r["q_state"] == "canceled":
      new.update(state="not_run", reason=r["q_reason"] or "canceled")
    elif r["q_state"] == "refused":
      new.update(state="not_run", reason=r["q_reason"] or "refused by the queue")
    elif r["q_state"] == "queued" and now - r["created_ms"] > (CHAIN_WAIT_MS if r["fired_by"] == "chain" else NO_HOST_MS):
      new.update(state="not_run", reason="waited %d hours behind other builds" % (CHAIN_WAIT_MS // 3600000)
                 if r["fired_by"] == "chain" else "no free build host for %d hours" % (NO_HOST_MS // 3600000))
      cancel = True
    elif r["q_pipeline"] is not None:
      got = _outcome(conn, r["q_pipeline"])
      if got is not None:
        new.update(state=got[0], build_id=got[1], failed_at=got[2], pipeline_id=r["q_pipeline"],
                   reason=r["reason"] if got[0] != "not_run" else "the pipeline was canceled")
    if new == {k: r[k] for k in new}:
      continue
    with db.transaction(conn):
      if cancel:
        if conn.execute("UPDATE build_queue SET state = 'canceled', reason = ?, updated_ms = ?"
                        " WHERE id = ? AND state = 'queued'",
                        (new["reason"], now, r["queue_entry"])).rowcount != 1:
          continue                                # it started meanwhile
        q = build_queue.get(conn, r["queue_entry"])
        events.append(conn, "queue.canceled", "queue:%s" % q["batch"], events.WORKER,
                      {"entry": q["id"], "reason": new["reason"]})
      conn.execute("UPDATE schedule_runs SET state = ?, reason = ?, pipeline_id = ?, build_id = ?,"
                   " failed_at = ?, updated_ms = ? WHERE id = ?",
                   (new["state"], new["reason"][:500], new["pipeline_id"], new["build_id"],
                    new["failed_at"], now, r["id"]))


# --- the matrix --------------------------------------------------------------------

COMMIT_ROWS = 10                   # a job's latest commit (and publishing) runs in the matrix,
COMMIT_DAYS = 30                   # of these days


def _commit_rows(conn, jid, now, fired_by="commit"):
  """Job *jid*'s latest commit (or publishing) runs of COMMIT_DAYS, newest first:
  one per fire, [{commits (the heads when it fired), trigger, fired_ms, cells}]."""
  since = now - COMMIT_DAYS * 86400 * 1000
  nth = conn.execute("SELECT created_ms FROM (SELECT DISTINCT created_ms FROM schedule_runs WHERE"
                     " job_id = ? AND fired_by = ? AND created_ms >= ? ORDER BY created_ms"
                     " DESC LIMIT 1 OFFSET ?)", (jid, fired_by, since, COMMIT_ROWS - 1)).fetchone()
  out = {}
  for r in conn.execute("SELECT * FROM schedule_runs WHERE job_id = ? AND fired_by = ?"
                        " AND created_ms >= ? ORDER BY created_ms, attempt",
                        (jid, fired_by, max(since, nth["created_ms"] if nth else 0))):
    row = out.setdefault((r["created_ms"], r["commits"]), {"commits": json.loads(r["commits"] or "{}"),
                                                           "trigger": r["trigger"],
                                                           "fired_ms": r["created_ms"], "cells": {}})
    row["cells"][jobs.cell_key(r["platform"], r["variant"])] = {
        k: r[k] for k in ("state", "attempt", "reason", "failed_at", "pipeline_id", "build_id")}
  return sorted(out.values(), key=lambda x: -x["fired_ms"])


def matrix(conn, communities, nights, tz, now=None):
  """The nightly matrix of *communities* (lowercase; None = all) over the last
  *nights* nights: one row per job (with its schedules' kinds), a cell per platform
  and night, its latest attempt of a night (a time or manual run); and its latest
  commit runs and publishing runs, each with the heads when it fired and a run per cell."""
  now = now or db.now_ms()
  today = dt.datetime.fromtimestamp(now / 1000, tz).date()
  days = [(today - dt.timedelta(days=i)).isoformat() for i in range(nights - 1, -1, -1)]
  rows = []
  for s in jobs.listing(conn, communities):
    cells = {}
    for r in conn.execute(
            "SELECT * FROM schedule_runs WHERE job_id = ? AND night >= ?"
            " AND fired_by IN ('time', 'manual') ORDER BY attempt", (s["id"], days[0])):
      cells.setdefault(jobs.cell_key(r["platform"], r["variant"]), {})[r["night"]] = {
          k: r[k] for k in ("state", "attempt", "reason", "failed_at", "pipeline_id", "build_id")}
    rows.append({"job": dict({k: s[k] for k in ("id", "name", "package", "version", "defaults",
                                                "platforms", "variants", "enabled", "publish")},
                             cells=[{"key": jobs.cell_key(*c), "platform": c[0], "variant": c[1]}
                                    for c in jobs.cells(s)],
                             schedules=[{k: w[k] for k in ("id", "kind", "enabled")}
                                        for w in schedules.of_job(conn, s["id"])]),
                 "cells": cells,
                 "commits": _commit_rows(conn, s["id"], now),
                 "publishes": _commit_rows(conn, s["id"], now, "publish"),
                 "failed": {n: sum(1 for p in cells.values() if p.get(n, {}).get("state") == "failed")
                            for n in days}})
  return {"nights": days, "rows": rows}
