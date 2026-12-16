# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Jobs: what a community builds, on which platforms. When it runs are its
schedules (schedules.py), any number of each kind: nightly (days, time; it
publishes, with cvmfs, by the CVMFS templates with {day} the night's weekday),
CI (a commit to the branches it follows builds, never publishes) and publish
(to the final destination, publish: the templates without {day}, as a Production
build from the console does; at its own days and time, or by Publish now).

A job (a row of the nightly matrix) builds one package at one version, with
one defaults chain and recipe repositories, on several platforms, and each of
its variants (ADR bits 0009: defaults chains put before its own). Its content
hash covers what is built and where it goes, not when: a standing approval is
bound to it (approvals.standing_subject(subject(id), sha256)), so moving a nightly
to another time keeps its approval and adding a platform needs a new one.
Every change is an event with what it was before and after.

A schedule with head builds its package's development head (master): the scans
take its findings that a release fixes as not affecting it (sbom_scan.head_fix).
It is a claim about the scans, not what is built, so not in the content hash.

A pipeline (chains.py) owns its jobs, each copied from a community's job (copy):
they have no schedules of their own, and are not the community's (listing). When
what a copy takes from the job it was copied from changes (derived_sha256: its
hash then), template() says what differs: take() copies it again (new content: a
new approval), keep() remembers its new hash.
"""

import hashlib
import json
import re

from .. import build_args
from . import db, events, schedules
from .schedules import Invalid

# Matched whole (fullmatch), ASCII only: these become CI variables and bits arguments.
_RE = lambda p: re.compile(p, re.ASCII)
_NAME = _RE(r"[A-Za-z0-9][A-Za-z0-9 ._+()-]{0,99}")
_PKG = _RE(r"[A-Za-z0-9._+-]{1,100}")
_VERSION = _RE(r"[A-Za-z0-9._+-]{0,100}")
DEFAULTS_RE = _RE(r"[A-Za-z0-9._:+-]{0,200}")
_PLATFORM = _RE(r"[A-Za-z0-9._-]{1,64}")
_REPOS = _RE(r"[^\s]{0,2000}")
REF_TAG = "refs/tags/"                     # release=refs/tags/X: the tag X of the recipes, not a branch
REF_TAG_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}(?<!\.)", re.ASCII)   # X, as bits takes a --set value
RELEASE_ARG = re.compile(r"(^|\s)--(set|flavou?r)(=|\s+)(\S*,)?release=")       # another release= than set's
SET_KEY = _SET_KEY = _RE(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
SET_VALUE = _SET_VALUE = _RE(r"[A-Za-z0-9._:/@+=-]{0,200}")
_ARGS = _RE(r"[A-Za-z0-9 \t=_.,/:@#+%^-]{0,500}")   # lib-pipeline-dispatch.sh's, spaces as such
_GROUP = _RE(r"[a-z0-9._-]{1,64}")
_DIR = _RE(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
MAX_PLATFORMS = 32
MAX_VARIANTS = 16
MAX_CELLS = 64                     # platforms x variants: the builds of one night
PUBLISH_PATHS = ("", "ingest", "ingest-batch", "staged")   # "": the build job's default, ingest
MAX_SCHEDULES = 8                  # of a job: each CI one reads its branches every pass
MAX_CHAIN = 160                    # a variant::defaults, leaving room for a community's overlay


class Conflict(Exception):
  """The schedule changed since it was read (another revision)."""


def subject(jid):
  """A job's events, its standing approval and its queued builds are about job:<id>."""
  return "job:%d" % int(jid)


def _about(j):
  """(subject, more payload) of job *j*'s events: a pipeline's are the pipeline's."""
  if j["chain_id"]:
    return "chain:%d" % j["chain_id"], {"job": j["id"], "for_communities": [j["community"]]}
  return subject(j["id"]), {}


def legacy_subject(jid):
  """What they were about before jobs (until the approvals signed so expire)."""
  return "schedule:%d" % int(jid)


# --- what a schedule is -------------------------------------------------------

def _flag(p, key, default=False):
  v = p.get(key, default)
  if not isinstance(v, bool):
    raise Invalid("%s must be true or false" % key)
  return v


def _text(p, key, pattern, what):
  v = p.get(key, "")
  v = "" if v is None else v
  if not isinstance(v, str) or not pattern.fullmatch(v.strip()):
    raise Invalid("%s: %s" % (key, what))
  return v.strip()


def check_job(p, community):
  """The stored fields of a job from the request *p* (what is built), or Invalid."""
  if not isinstance(p, dict):
    raise Invalid("expected a JSON object")

  # community_dir: the community's directory in the console (communities/<dir>/).
  s = {"community": community.strip().lower(), "community_dir": community.strip()}
  if not _DIR.fullmatch(s["community_dir"]):
    raise Invalid("community: not a community name")
  s["name"] = _text(p, "name", _NAME, "1-100 letters, digits, spaces and ._+()-")
  s["package"] = _text(p, "package", _PKG, "a package name")
  s["version"] = _text(p, "version", _VERSION, "a version, or empty for the recipe's")
  s["defaults"] = _text(p, "defaults", DEFAULTS_RE, "a defaults chain (a::b), or empty")
  repos = [r for r in _text(p, "extra_repos", _REPOS, "url@branch;...").split(";") if r]
  for r in repos:
    if not build_args.RECIPE_REPO.fullmatch(r):
      raise Invalid("extra_repos: %r is not https://github.com|gitlab.cern.ch|gitlab.com"
                    "/path[@branch]" % r)
  s["extra_repos"] = ";".join(repos)
  sv = p.get("set") or {}
  if not isinstance(sv, dict) or len(sv) > 32 or not all(
          isinstance(k, str) and _SET_KEY.fullmatch(k) and isinstance(v, str) and _SET_VALUE.fullmatch(v)
          for k, v in sv.items()):
    raise Invalid("set: up to 32 variables, name=value without spaces")
  if any(v.startswith(REF_TAG) for k, v in sv.items() if k != "release"):
    raise Invalid("set: refs/tags/<tag> is for release only")
  rel = sv.get("release", "")
  if rel.startswith(REF_TAG) and (not REF_TAG_NAME.fullmatch(rel[len(REF_TAG):]) or ".." in rel):
    raise Invalid("set: release=refs/tags/<tag>: a tag name of letters, digits and ._+-")
  s["set"] = dict(sorted(sv.items()))
  plats = p.get("platforms")
  if not isinstance(plats, list) or not 0 < len(plats) <= MAX_PLATFORMS or not all(
          isinstance(x, str) and _PLATFORM.fullmatch(x) for x in plats) or len(set(plats)) != len(plats):
    raise Invalid("platforms: 1 to %d different platform names" % MAX_PLATFORMS)
  s["platforms"] = sorted(plats)
  var = p.get("variants") or []
  if not isinstance(var, list) or not all(isinstance(v, str) and DEFAULTS_RE.fullmatch(v) for v in var):
    raise Invalid("variants: defaults chains (a::b)")
  var = ["::".join(x for x in v.split("::") if x) for v in var]          # "a::" is "a"
  if len(var) > MAX_VARIANTS or not all(var) or len(set(var)) != len(var):
    raise Invalid("variants: up to %d different defaults chains (a::b)" % MAX_VARIANTS)
  if any(len(v) + 2 + len(s["defaults"]) > MAX_CHAIN for v in var):
    raise Invalid("variants: a variant and the defaults together over %d characters" % MAX_CHAIN)
  s["variants"] = sorted(var)
  if len(plats) * max(1, len(var)) > MAX_CELLS:
    raise Invalid("platforms x variants: at most %d builds a night" % MAX_CELLS)
  s["rebuild"], s["debug"] = _flag(p, "rebuild"), _flag(p, "debug")
  jobs = p.get("jobs", 0)
  if isinstance(jobs, bool) or not isinstance(jobs, int) or not 0 <= jobs <= 256:
    raise Invalid("jobs: 0 (the build host's) to 256")
  s["jobs"] = jobs
  s["extra_build_args"] = _text(p, "extra_build_args", _ARGS, "bits build arguments without quotes")
  if re.search(r"(^|\s)--defaults(=|\s|$)", s["extra_build_args"]):
    raise Invalid("extra_build_args: give the defaults in defaults (the build job resolves its CVMFS target with them)")
  if RELEASE_ARG.search(s["extra_build_args"]):
    raise Invalid("extra_build_args: give release= in set (a release checks that one)")

  # What the nights' builds will give bits (nightlies.build_args), as their pipeline checks it
  chains = ["::".join(filter(None, (c, s["defaults"]))) for c in s["variants"] or [""]]
  words = [w for c in chains if c for w in ("--defaults", c)]
  words += [w for k, v in s["set"].items() for w in ("--set", bits_set(k, v))] + s["extra_build_args"].split()
  why = build_args.problem(words)
  if why:
    raise Invalid("its bits build arguments: %s" % why)
  given = {w.split("=", 1)[0] for w in s["extra_build_args"].split()} \
      & {"--docker", "--docker-image", "-a", "--architecture"}
  if given:
    raise Invalid("extra_build_args: %s come from the platform" % ", ".join(sorted(given)))
  s["publish"] = _flag(p, "publish")
  s["release_view"] = _flag(p, "release_view")
  s["head"] = _flag(p, "head")
  s["certify"], s["cvmfs"] = _flag(p, "certify"), _flag(p, "cvmfs")

  # How the builds reach CVMFS, as the Build dialog sends it; "" each: the build
  # job's default (ingest) and the community's direct-S3 default.
  s["publish_path"] = "" if p.get("publish_path") is None else p["publish_path"]
  if s["publish_path"] not in PUBLISH_PATHS:
    raise Invalid("publish_path: ingest, ingest-batch or staged, or empty for the default (ingest)")
  d3 = "" if p.get("direct_s3") is None else p["direct_s3"]
  d3 = ("true" if d3 else "false") if isinstance(d3, bool) else d3
  if d3 not in ("", "true", "false"):
    raise Invalid("direct_s3: true, false, or empty for the community's default")
  if d3 == "true" and s["publish_path"] == "staged":
    raise Invalid("direct_s3: only on the ingest paths (ingest, ingest-batch)")
  s["direct_s3"] = d3

  # Whether this schedule's publishes may REPLACE a package another build put at
  # the same path with a different hash. Needed by a rotating nightly layout,
  # whose {day} path is rebuilt every week. "" leaves the community's default.
  roc = "" if p.get("replace_on_conflict") is None else p["replace_on_conflict"]
  roc = ("true" if roc else "false") if isinstance(roc, bool) else roc
  if roc not in ("", "true", "false"):
    raise Invalid("replace_on_conflict: true, false, or empty for the community's default")
  if roc == "true" and s["publish_path"] == "staged":
    raise Invalid("replace_on_conflict: only on the ingest paths (ingest, ingest-batch)")
  s["replace_on_conflict"] = roc
  groups = p.get("certify_groups") or [s["community"]]
  if not isinstance(groups, list) or not 0 < len(groups) <= 8 or not all(
          isinstance(g, str) and _GROUP.fullmatch(g) for g in groups):
    raise Invalid("certify_groups: 1 to 8 group names")
  s["certify_groups"] = sorted(set(groups))
  s["enabled"] = _flag(p, "enabled", True)
  return s


_CONTENT = ("community", "package", "version", "defaults", "extra_repos", "set", "platforms",
            "rebuild", "debug", "jobs", "extra_build_args", "certify", "cvmfs", "certify_groups")


def bits_set(k, v):
  """--set k=v as bits takes it: release=refs/tags/X is X (the build job is told a tag)."""
  return "%s=%s" % (k, v[len(REF_TAG):] if k == "release" and v.startswith(REF_TAG) else v)


def with_set(s, extra):
  """Job *s* with the variables *extra* over its own `set` (a workflow goal's), its
  content hash that of what is then built: what a release approval covers."""
  if not extra:
    return s
  out = dict(s, set=dict(sorted(dict(s["set"], **extra).items())))
  out["content_sha256"] = content_sha256(out)
  return out


def content_sha256(s):
  """What is built and where it goes, not when (days, time, the watch list), whether
  (enabled) or by which route (publish_path, direct_s3). Variants, publishing to the
  final destination, the release view and replacing count only when set: a schedule
  without keeps its hash. Replacing is in because it may overwrite another build's
  published package, which an approver should see; only ON counts, so hardening a
  slot never costs it its approval."""
  content = {k: s[k] for k in _CONTENT}
  for k in ("variants", "publish", "release_view"):   # only when set: older schedules keep their hash
    if s.get(k):
      content[k] = s[k]

  # Replacing counts only when ON: the capability moves the hash (so an approver
  # sees it), turning it explicitly OFF does not cost the slot its approval.
  if s.get("replace_on_conflict") == "true":
    content["replace_on_conflict"] = "true"
  text = json.dumps(content, sort_keys=True, separators=(",", ":"))
  return hashlib.sha256(text.encode()).hexdigest()


def cells(s):
  """[(platform, variant)] of a night: every platform x every variant ('' when none)."""
  return [(p, v) for p in s["platforms"] for v in (s.get("variants") or [""])]


def builds_only(s):
  """Whether the job neither certifies nor publishes (a test package's): a workflow
  release builds and tests it, approved by no one, publishing nothing."""
  return not s.get("certify") and not s.get("publish")


def publishes(s):
  """Whether the schedule publishes to the final destination (Publish now too)."""
  return bool(s.get("publish"))


def cell_key(platform, variant):
  """A cell's name in the matrix: its platform, and its variant if it has one."""
  return "%s %s" % (platform, variant) if variant else platform


# --- the rows -------------------------------------------------------------------

def _row(r):
  d = dict(r)
  for k in ("set", "platforms", "certify_groups", "variants"):
    d[k] = json.loads(d.pop("set_vars") if k == "set" else d[k])
  for k in ("rebuild", "debug", "certify", "cvmfs", "enabled", "publish", "release_view", "head"):
    d[k] = bool(d[k])
  return d


def get(conn, sid):
  r = conn.execute("SELECT * FROM jobs WHERE id = ? AND deleted_ms = 0", (int(sid),)).fetchone()
  return _row(r) if r else None


def listing(conn, communities=None):
  """The schedules of *communities* (lowercase; None = all), by community and name;
  not the pipelines' jobs."""
  q, args = "SELECT * FROM jobs WHERE deleted_ms = 0 AND chain_id IS NULL", []
  if communities is not None:
    names = sorted(communities)
    if not names:
      return []
    q += " AND community IN (%s)" % ",".join("?" * len(names))
    args.extend(names)
  return [_row(r) for r in conn.execute(q + " ORDER BY community, name, id", args)]


def _public(s):
  return {k: v for k, v in s.items() if k not in ("deleted_ms",)}


def _store(conn, s, sid=None):
  cols = ("community", "community_dir", "name", "package", "version", "defaults", "extra_repos", "set_vars",
          "platforms", "rebuild", "debug", "jobs", "extra_build_args", "certify",
          "cvmfs", "certify_groups", "enabled", "variants", "content_sha256",
          "publish_path", "direct_s3", "replace_on_conflict", "publish", "release_view", "head", "head_by")
  vals = (s["community"], s["community_dir"], s["name"], s["package"], s["version"], s["defaults"], s["extra_repos"],
          json.dumps(s["set"]), json.dumps(s["platforms"]), int(s["rebuild"]), int(s["debug"]),
          s["jobs"], s["extra_build_args"], int(s["certify"]),
          int(s["cvmfs"]), json.dumps(s["certify_groups"]), int(s["enabled"]),
          json.dumps(s["variants"]), content_sha256(s),
          s["publish_path"], s["direct_s3"], s["replace_on_conflict"], int(s["publish"]),
          int(s["release_view"]), int(s["head"]), s.get("head_by", ""))
  return cols, vals


def _taken(conn, s, sid=None):
  cid = s.get("chain_id")
  r = conn.execute("SELECT id FROM jobs WHERE community = ? AND name = ? AND deleted_ms = 0 AND id != ? AND "
                   + ("chain_id = ?" if cid else "chain_id IS NULL"),
                   (s["community"], s["name"], int(sid or 0)) + ((cid,) if cid else ())).fetchone()
  if r:
    raise Invalid("name: the %s has a job %r already" % ("workflow" if cid else "community", s["name"]))


def create(conn, s, user):
  """Store a checked job (check_job), without schedules; returns it."""
  now = db.now_ms()
  with db.transaction(conn):
    _taken(conn, s)
    cols, vals = _store(conn, dict(s, head_by=user if s["head"] else ""))
    cur = conn.execute("INSERT INTO jobs (%s, revision, created_by, created_ms, updated_by, updated_ms)"
                       " VALUES (%s, 1, ?, ?, ?, ?)" % (", ".join(cols), ", ".join("?" * len(cols))),
                       vals + (user, now, user, now))
    new = get(conn, cur.lastrowid)
    events.append(conn, "job.created", subject(new["id"]), events.Actor("person", user), {"after": _public(new)})
  return new


def update(conn, sid, s, user, revision):
  """Replace a job's fields; Conflict when it is no longer at *revision*. Its
  schedules stay; pause and resume alone change whether it runs."""
  if isinstance(revision, bool) or not isinstance(revision, int):
    raise Invalid("revision: the revision the change is made to")
  now = db.now_ms()
  with db.transaction(conn):
    old = get(conn, sid)
    if old is None:
      return None
    if s["community"] != old["community"]:
      raise Invalid("community: a job stays in its community")
    if revision != old["revision"]:
      raise Conflict("changed since: revision %d, not %d" % (old["revision"], revision))
    _taken(conn, dict(s, chain_id=old["chain_id"]), sid)

    # Who claims the development head: whoever turned it on (sbom_scan.head_claims says so).
    s = dict(s, head=s["head"] and not old["chain_id"])   # a pipeline's job never claims it
    head_by = (old["head_by"] if old["head"] else user) if s["head"] else ""
    cols, vals = _store(conn, dict(s, enabled=old["enabled"], community_dir=old["community_dir"],
                                   head_by=head_by))
    conn.execute("UPDATE jobs SET %s, revision = revision + 1, updated_by = ?, updated_ms = ? WHERE id = ?"
                 % ", ".join("%s = ?" % c for c in cols), vals + (user, now, int(sid)))
    new = get(conn, sid)
    about, more = _about(new)
    events.append(conn, "job.updated", about, events.Actor("person", user),
                  dict(more, before=_public(old), after=_public(new)))
  return new


def set_enabled(conn, sid, enabled, user):
  """Pause or resume; the schedule, or None when there is none (unchanged when
  it already is so: no event)."""
  now = db.now_ms()
  with db.transaction(conn):
    old = get(conn, sid)
    if old is None:
      return None
    if old["enabled"] != bool(enabled):
      # Resumed: from now on, no night missed while it was paused.
      conn.execute("UPDATE jobs SET enabled = ?, revision = revision + 1, updated_by = ?, updated_ms = ?"
                   " WHERE id = ?", (int(bool(enabled)), user, now, int(sid)))
      conn.execute("UPDATE schedules SET last_fired_ms = MAX(last_fired_ms, ?) WHERE job_id = ?",
                   (now if enabled else 0, int(sid)))
      events.append(conn, "job.resumed" if enabled else "job.paused", subject(old["id"]), events.Actor("person", user),
                    {"before": {"enabled": old["enabled"]}, "after": {"enabled": bool(enabled)}})
    return get(conn, sid)


def delete(conn, sid, user):
  """Gone from the matrix and from firing; its runs stay. False when there is none."""
  with db.transaction(conn):
    old = get(conn, sid)
    if old is None:
      return False
    delete_in(conn, old, user)
  return True


def delete_in(conn, old, user):
  """Within the caller's transaction: job *old* deleted (delete)."""
  now = db.now_ms()
  conn.execute("UPDATE jobs SET deleted_ms = ?, enabled = 0, updated_by = ?, updated_ms = ?"
               " WHERE id = ?", (now, user, now, old["id"]))
  for w in schedules.of_job(conn, old["id"]):
    schedules.remove(conn, w["id"], user, now)
  about, more = _about(old)
  events.append(conn, "job.deleted", about, events.Actor("person", user), dict(more, before=_public(old)))


# --- a job's schedules, one by one -------------------------------------------------

def _schedule_of(conn, jid, sid):
  """Community job *jid* and its schedule *sid*, or (None, None)."""
  j = get(conn, jid)
  w = schedules.get(conn, sid) if j and not j["chain_id"] else None
  return (j, w) if w and w["job_id"] == j["id"] else (None, None)


def _schedule_event(conn, kind, jid, user, sid, before, after):
  events.append(conn, kind, subject(jid), events.Actor("person", user),
                {"schedule": sid, "before": before, "after": after})


def add_schedule(conn, jid, w, user):
  """Community job *jid*'s new schedule *w* (schedules.check); None: no such job."""
  with db.transaction(conn):
    j = get(conn, jid)
    if j is None or j["chain_id"]:
      return None
    if len(schedules.of_job(conn, j["id"])) >= MAX_SCHEDULES:
      raise Invalid("schedules: at most %d a job" % MAX_SCHEDULES)
    schedules.unshared(conn, w, job_id=j["id"])
    sid = schedules.add(conn, w, user, db.now_ms(), job_id=j["id"])
    new = schedules.get(conn, sid)
    _schedule_event(conn, "schedule.added", j["id"], user, sid, None, new)
  return new


def change_schedule(conn, jid, sid, p, user):
  """Job *jid*'s schedule *sid* changed as the request *p* says (schedules.check: what it
  leaves out stays); None: no such schedule of the job."""
  with db.transaction(conn):
    j, old = _schedule_of(conn, jid, sid)
    if old is None:
      return None
    w = schedules.check(p, "job", old)
    schedules.unshared(conn, w, sid, job_id=j["id"])
    schedules.change(conn, old, w, user, db.now_ms())
    new = schedules.get(conn, sid)
    _schedule_event(conn, "schedule.changed", j["id"], user, sid, old, new)
  return new


def remove_schedule(conn, jid, sid, user):
  """Job *jid*'s schedule *sid* removed; False: no such schedule of the job."""
  with db.transaction(conn):
    j, old = _schedule_of(conn, jid, sid)
    if old is None:
      return False
    schedules.remove(conn, sid, user, db.now_ms())
    _schedule_event(conn, "schedule.removed", j["id"], user, sid, old, None)
  return True


# --- a pipeline's own jobs --------------------------------------------------------

# What a pipeline's job takes from the job it was copied from (as the API names them).
_TEMPLATE = ("package", "version", "defaults", "extra_repos", "set", "platforms", "variants", "rebuild", "debug",
             "jobs", "extra_build_args", "certify", "cvmfs", "certify_groups", "publish", "publish_path",
             "direct_s3", "replace_on_conflict", "release_view")
_COLUMN = {"set": "set_vars"}
_TEMPLATE_COLUMNS = tuple(_COLUMN.get(k, k) for k in _TEMPLATE)
_COPIED = ("community", "community_dir", "name", "content_sha256") + _TEMPLATE_COLUMNS


def _template_sha256(conn, jid):
  """The hash of what a copy takes from job *jid* (its columns as stored)."""
  r = conn.execute("SELECT %s FROM jobs WHERE id = ?" % ", ".join(_TEMPLATE_COLUMNS), (int(jid),)).fetchone()
  return hashlib.sha256(json.dumps(list(r)).encode()).hexdigest()


def of_chain(conn, cid):
  """A pipeline's jobs, by community and name."""
  return [_row(r) for r in conn.execute(
      "SELECT * FROM jobs WHERE chain_id = ? AND deleted_ms = 0 ORDER BY community, name, id", (int(cid),))]


def copy_into(conn, cid, s, user):
  """Within the caller's transaction: community job *s* copied as pipeline *cid*'s
  own, not claiming the development head; its id."""
  _taken(conn, dict(s, chain_id=cid))
  cols, now = ", ".join(_COPIED), db.now_ms()
  jid = conn.execute("INSERT INTO jobs (%s, chain_id, derived_from, derived_sha256, created_by, created_ms,"
                     " updated_by, updated_ms) SELECT %s, ?, id, ?, ?, ?, ?, ? FROM jobs WHERE id = ?"
                     % (cols, cols), (int(cid), _template_sha256(conn, s["id"]), user, now, user, now,
                                      s["id"])).lastrowid
  events.append(conn, "chain.job_copied", "chain:%d" % cid, events.Actor("person", user),
                {"job": jid, "from": s["id"], "name": s["name"], "for_communities": [s["community"]]})
  return jid


def chain_owners(conn, cid):
  """The communities whose jobs pipeline *cid* has copies of (its own jobs, not deleted)."""
  return [r["community"] for r in conn.execute("SELECT DISTINCT community FROM jobs WHERE chain_id = ? AND"
                                               " deleted_ms = 0 ORDER BY community", (int(cid),))]


def only_of(conn, cid, only):
  """Within the caller's transaction: Invalid when *only* (a community's admin changes
  pipeline *cid*) is set and the pipeline has jobs of another community."""
  if only is not None and set(chain_owners(conn, cid)) - {only}:
    raise Invalid("%s's admin changes a workflow of %s's jobs only" % (only, only))


def copy(conn, cid, sid, user, only=None):
  """Pipeline *cid*'s own copy of community job *sid*; None when either is gone, Invalid
  (*only*: a community's admin copies) when either is another community's. The copy that
  makes it build several communities' jobs makes its schedules run as *user*."""
  with db.transaction(conn):
    s = get(conn, sid)
    if s is None or s["chain_id"] or not conn.execute("SELECT 1 FROM chains WHERE id = ? AND deleted_ms = 0",
                                                      (int(cid),)).fetchone():
      return None
    if only is not None and s["community"] != only:
      raise Invalid("from: %s's admin copies %s's jobs only" % (only, only))
    only_of(conn, cid, only)
    before = chain_owners(conn, cid)
    jid = copy_into(conn, int(cid), s, user)
    after = chain_owners(conn, cid)
    if len(before) <= 1 < len(after):               # no longer one community's: not run as its admin
      _schedules_set_by(conn, int(cid), user, after)
  return get(conn, jid)


def _schedules_set_by(conn, cid, user, communities):
  """Pipeline *cid*'s schedules set by someone else now run as *user*, with an event."""
  ids = [r["id"] for r in conn.execute("SELECT id FROM schedules WHERE chain_id = ? AND deleted_ms = 0 AND"
                                       " set_by != ? ORDER BY id", (cid, user))]
  if ids:
    conn.execute("UPDATE schedules SET set_by = ?, updated_by = ?, updated_ms = ? WHERE id IN (%s)"
                 % ",".join("?" * len(ids)), [user, user, db.now_ms()] + ids)
    events.append(conn, "chain.schedules_set_by", "chain:%d" % cid, events.Actor("person", user),
                  {"schedules": ids, "set_by": user, "for_communities": communities})


def template(conn, j):
  """None while what pipeline job *j* takes from its template (the job it was copied
  from) is as when copied, taken or kept; else {from, gone, changes: {field: [this
  job's, the template's]}}."""
  if not j.get("derived_from"):
    return None
  t = get(conn, j["derived_from"])
  if t is not None and _template_sha256(conn, t["id"]) == j["derived_sha256"]:
    return None
  return {"from": j["derived_from"], "gone": t is None,
          "changes": {k: [j[k], t[k]] for k in _TEMPLATE if t is not None and j[k] != t[k]}}


def _template_event(conn, kind, j, sha, user, changes):
  events.append(conn, kind, "chain:%d" % j["chain_id"], events.Actor("person", user),
                {"job": j["id"], "from": j["derived_from"], "template_sha256": sha, "changes": changes,
                 "for_communities": [j["community"]]})


def take(conn, jid, user):
  """Pipeline job *jid* takes its template's fields again; None when it is no
  pipeline's job or its template is as it was, Invalid when the template is gone."""
  with db.transaction(conn):
    j = get(conn, jid)
    t = template(conn, j) if j and j["chain_id"] else None
    if t is None:
      return None
    if t["gone"]:
      raise Invalid("its template, job %d, is gone: keep it as it is" % t["from"])
    sha = _template_sha256(conn, t["from"])
    conn.execute("UPDATE jobs SET %s, derived_sha256 = ?, revision = jobs.revision + 1, updated_by = ?,"
                 " updated_ms = ? FROM jobs t WHERE t.id = jobs.derived_from AND jobs.id = ?"
                 % ", ".join("%s = t.%s" % (c, c) for c in _TEMPLATE_COLUMNS + ("content_sha256",)),
                 (sha, user, db.now_ms(), j["id"]))
    _template_event(conn, "chain.job_template_taken", j, sha, user, t["changes"])
  return get(conn, jid)


def keep(conn, jid, user):
  """Pipeline job *jid* stays as it is: its template's content now is the one it was
  derived at (a template gone: it no longer has one). None when nothing to keep."""
  with db.transaction(conn):
    j = get(conn, jid)
    t = template(conn, j) if j and j["chain_id"] else None
    if t is None:
      return None
    sha = "" if t["gone"] else _template_sha256(conn, t["from"])
    conn.execute("UPDATE jobs SET derived_from = ?, derived_sha256 = ?, updated_by = ?, updated_ms = ? WHERE id = ?",
                 (None if t["gone"] else t["from"], sha, user, db.now_ms(), j["id"]))
    _template_event(conn, "chain.job_template_kept", j, sha, user, t["changes"])
  return get(conn, jid)
