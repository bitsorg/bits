# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The orchestrator's API, mounted on the console backend.

    GET  /ops/actions/catalogue        every action kind, its schema, its approval
    POST /ops/actions                  request an action {kind, params, idempotency_key?}
    GET  /ops/actions                  actions of the communities the caller administers
    GET  /ops/actions/{id}
    POST /ops/actions/{id}/approve
    POST /ops/actions/{id}/reject      {reason?}
    GET  /ops/events?after=&limit=&wait=&subject=&newest=   the event log (overall admins; a
                                       pipeline's, subject=chain:<id>, also those reading it),
                                       long-polled; newest=1: the last *limit* events
    GET  /ops/builds?community=&outcome=&pipelines=&limit=&progress=
                                       build pipelines, their jobs and builds (and phases:
                                       what each job spent its time on; with progress=1,
                                       running ones' progress); any signed-in user, of
                                       the community named (_reads)
    GET  /ops/builds/{pipeline}        one, with its jobs (variables and events: admins)
    GET  /ops/builds/{pipeline}/sbom?format=&build=&vulnerabilities=   the SBOM a build
                                       published (CycloneDX or SPDX): its community's admins
                                       and developers; with vulnerabilities=1 (CycloneDX, the
                                       admins of its community), with its last good scan's
                                       findings and their triage (VEX analysis)
    GET  /ops/sbom/scans?community=&flagged=&limit=   the builds' vulnerability scans,
                                       most severe first (the caller's communities)
    GET  /ops/sbom/packages?name=&version=&community=&limit=   the scanned builds that
                                       contain a package (2.9 covers 2.9.x), with findings
    GET  /ops/sbom/names?community=    the package names in them
    GET  /ops/sbom/history?community=&days=   each release's open findings and risk
                                       over time, and when its builds came out
    POST /ops/sbom/history/hidden      {community, top, hidden}: a release off the
                                       chart (a test package), or back: by its admins
    GET  /ops/sbom/vulnerabilities/{id}?community=&limit=   the builds it was found in
    GET  /ops/sbom/plan?community=     upgrade plans: per release line, and converged
                                       across those of the caller's communities
    GET  /ops/sbom/triage?community=&revoked=   the triage rules (VEX) of the communities
    POST /ops/sbom/triage              {community, vuln_id (* with a package: all of
                                       its), package?, version?, state,
                                       justification?, reason, days?}: by its admins
    POST /ops/sbom/triage/{id}/revoke  by an admin of its community
    GET  /ops/trace?repo=&path=&build_id=   who built and approved a CVMFS path (bits trace)
    POST /ops/ci/published, /ops/ci/failed   {pipeline}: a CI job's hint to look
                                       at its pipeline now (GitLab CI ID token)
    GET  /ops/ci/certify?pipeline=     its builds' certification states and whether a
                                       pre-approval is in force, no reasons (its CI ID token)
    GET  /ops/cvmfs-status             what is on CVMFS (the worker's cvmfs-status.json): signed in
    GET  /ops/monitoring?community=    the Monitoring tab's snapshot (push-agent's): whole for
                                       the community's admins and developers, else its overview
    POST /ops/ci/logs                  the build job's host journal (journalctl -o json lines,
                                       its CI ID token) into VictoriaLogs (BITS_LOGS_URL)
    POST /ops/ci/store-token           a store token for the build job (its CI ID token):
                                       its pipeline's group and platform, until its ID token expires
    GET  /ops/issues?community=&package=&limit=   deduplicated failures, last seen first
    GET  /ops/issues/{id}              one, with its occurrences
    GET  /ops/failures?pipeline=&community=&limit=   failed jobs' records, with excerpts, and
                                       (without pipeline) the builds refused in the last week
                                       (the admins of their community; overall admins all)
    GET  /ops/signatures               the reviewed patterns that name a cause
    GET  /ops/certifications?state=&limit=   bits-manifests certifications and their
                                       sign runs: the worker's shadow comparison
    GET  /ops/certifications/summary?days=   sign runs by state, from the git tree,
                                       from the certified set and the worker's own
                                       certification (the M4, M5 and M8a gates)
    GET  /ops/certify?pipeline=&limit=  the worker's certifications (M8a), whether it
                                       owns the set (overall and community admins)
    GET  /ops/outside                  the outside audit copy: its head, any alarm
    GET  /ops/certified?group=&arch=&build=&removed=&limit=   the certified set (the groups
                                       the caller administers), its version and summary
    GET  /ops/certified/bom/{sha256}   one certified BOM, its exact bytes
    POST /ops/queue                    {community, ref?, builds: [{name?, variables[], rerun_of?}],
                                       certify_groups?[]}: queue builds, started one per
                                       build host; with certify_groups, a passkey challenge
                                       over the builds that certify
    POST /ops/queue/approve            {request_id, assertion}: the batch's approval, each
                                       certifying build's pre-approval when it starts
    GET  /ops/queue?community=&limit=  queued builds and those started in the last day
                                       (as /ops/builds), with the build hosts for admins
    POST /ops/queue/{id}/cancel        take a build that has not started out of the queue
    POST /ops/queue/{id}/dismiss       take a refused build out of the listing
    GET  /ops/worker?community=        the worker's last pass and its failing steps (admins,
                                       see _reads; their errors: overall admins)
    GET  /ops/hosts/prune-targets?community=   the free space (GiB) each build host is
                                       pruned to, and the default (admins, see _reads)
    PUT  /ops/hosts/{host}/prune-target   {min_free_gb}: by an overall admin
    GET  /ops/jobs/files-left?community=   how many old schedule files the GitLab nightly
                                       fan-out still runs (an admin of the community)
    GET  /ops/jobs?community=          the jobs (what is built), each with its schedules (when:
                                       nightly, ci, publish; next times, followed heads) (any
                                       signed-in user, of the community named; the approval in
                                       force: admins)
    POST /ops/jobs                     {community, name, package, platforms[], ...}: a job
                                       without schedules, by an admin of the community (jobs.check_job)
    PUT  /ops/jobs/{id}                the same fields and the revision it changes
    DELETE /ops/jobs/{id}
    POST /ops/jobs/{id}/pause, /resume  all its schedules
    POST /ops/jobs/{id}/run            {platforms?[], cells?[], publish?}: Run now (all) or Run
                                       again (some), today's night, each cell's next attempt;
                                       with publish: true, Publish now (to the final destination)
    POST /ops/jobs/{id}/schedules      {kind, days, time, watch, enabled} (schedules.check)
    PUT  /ops/jobs/{id}/schedules/{sid} (the fields left out stay), DELETE /ops/jobs/{id}/schedules/{sid}
    GET  /ops/nightlies?community=&nights=   the nightly matrix, a row per job (as /ops/builds)
    GET  /ops/chains                   the chains, each with the communities it acts for, its
                                       next time, the heads it follows, its running and last run
                                       (/ops/chains?community=: its admins too; each with
                                       may_change. A chain is read by an admin of a community
                                       whose job it builds, changed by an overall admin or, its
                                       jobs all of one community, by that community's admins)
    POST /ops/chains                   {name, steps[], goals?} (chains.check): version 1, each step's
                                       community job copied as the chain's own
    GET  /ops/chains/{id}              one, with its versions and its jobs (each with what
                                       changed in the job it was copied from, `template`)
    GET  /ops/chains/{id}/versions/{n}  one version, its steps ({name, job, cells, after, stages?})
    PUT  /ops/chains/{id}              {steps[], based_on, goals?}: its next version, of its own jobs
    DELETE /ops/chains/{id}
    POST /ops/chains/{id}/jobs         {from}: a community's job copied as its own
    PUT  /ops/chains/{id}/jobs/{job}   as PUT /ops/jobs/{id}; DELETE: unless its latest version
                                       builds it; POST .../take, .../keep: the template's changes
    POST /ops/chains/{id}/schedules    {kind: nightly|ci, days, time, watch, mode (or stage), goal?, enabled}: its
                                       runs start in that mode as by the caller; PUT, DELETE
                                       /ops/chains/{id}/schedules/{sid}
    GET  /ops/chains/{id}/runs?limit=  its runs, newest first
    POST /ops/chains/{id}/runs         {mode (or stage), goal?, overwrite?}: run its latest version now; a
                                       release is checked first (409 with why not)
    GET  /ops/chains/{id}/runs/{run}   one, a row per step, cell and attempt, with its pipeline
                                       and failures
    POST /ops/chains/{id}/runs/{run}/rerun   {mode (or stage)?, goal?, overwrite?}: its version again,
                                       in its stage or the one given
    POST /ops/chains/{id}/runs/{run}/retry   {cells?[]}: its failed lanes again
    POST /ops/chains/{id}/runs/{run}/stop    a running run: its waiting cells stopped, its queued builds
                                       out of the queue; its running builds' pipelines listed
    POST /ops/chains/{id}/runs/{run}/mode    {mode (or stage), overwrite?}: a running run's
                                       waiting cells go on in it
    POST /approvals/standing/request   {schedule, sha256, groups[], runs, days, goal?}: a passkey
                                       challenge bound to them (goal: a workflow job as that
                                       goal's release builds it, chain_runs.released_as)
    POST /approvals/standing/approve   {request_id, assertion}
    GET  /approvals?kind=&all=         approvals of the caller's communities
    POST /approvals/{id}/revoke        by an admin of all its groups

The API writes only requests and decisions; the worker runs actions. Identity
and the admin policy are the backend's own (`main._current`, `_resolved_policy`).
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import sqlite3
import time

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from .. import audit, authz, ci_auth, session, store_series, store_token
from . import (actions, approvals, build_progress, build_queue, canary, certified, certifier,
               chain_runs, chains, ci_logs, cvmfs_status, db, events, failures, hosts, jobs, kinds, monitoring,
               nightlies, outside, phases, read_tokens, reconcile, replay, sbom_history, sbom_licences,
               sbom_plan, sbom_scan, schedules, shadow, trace, vuln_triage, watches)

log = logging.getLogger("bits_orchestrator.api")
router = APIRouter()
_MAX_BODY = 64 * 1024


def _m():
  from .. import main          # imported late: main mounts this router
  return main


@contextlib.contextmanager
def _open():
  path = _m().settings.orch_db
  if not path:
    raise HTTPException(503, "orchestrator not configured (BITS_ORCH_DB)")
  try:
    conn = db.open_checked(path)
  except db.SchemaError as e:
    raise HTTPException(503, str(e))
  try:
    yield conn
  finally:
    conn.close()


def _read_token_caller(request, token):
  """The caller of a read token: only GET of its ROUTES, only its communities."""
  with _open() as conn:
    got = read_tokens.verify(conn, _m().settings, token)
  if not got:
    raise HTTPException(401, "not authenticated")
  route = getattr(request.scope.get("route"), "path", "")
  if request.method != "GET" or route not in read_tokens.ROUTES:
    raise HTTPException(403, "a read token reads only %s" % ", ".join(sorted(read_tokens.ROUTES)))
  asked = request.query_params.get("community", "").strip().lower()
  if asked and got["communities"] is not None and asked not in got["communities"]:
    raise HTTPException(403, "this read token is not for %s" % asked)
  return {"user": "read-token:%s" % got["sub"], "token": None, "read_token": got}


async def _caller(request):
  auth = request.headers.get("authorization", "")
  bearer = auth[len("Bearer "):].strip() if auth.startswith("Bearer ") else ""
  if bearer.startswith(read_tokens.PREFIX):
    return await run_in_threadpool(_read_token_caller, request, bearer)
  data = await _m()._current_async(request)
  if not data:
    raise HTTPException(401, "not authenticated")
  return data


def _policy(data):
  return _m()._resolved_policy(data["token"])


def _may_act(data, community):
  resolved = _policy(data)
  if community:
    return authz.is_admin_for(data["user"], community, resolved)
  return authz.admin_groups(data["user"], resolved)[0]


async def _body(request):
  raw = await _m()._read_capped(request, _MAX_BODY)
  try:
    payload = json.loads(raw or b"{}")
  except (ValueError, RecursionError):
    raise HTTPException(400, "expected a JSON object")
  if not isinstance(payload, dict):
    raise HTTPException(400, "expected a JSON object")
  return payload


def _public(row):
  keep = ("id", "kind", "params", "subject", "community", "state", "requested_by_kind",
          "requested_by_id", "approved_by_kind", "approved_by_id", "attempts",
          "result", "error", "created_ms", "updated_ms")
  return {k: row[k] for k in keep}


@router.get("/ops/actions/catalogue")
async def catalogue(request: Request):
  await _caller(request)
  return {"actions": actions.catalogue()}


@router.post("/ops/actions")
async def request_action(request: Request):
  data = await _caller(request)
  payload = await _body(request)
  name, params = payload.get("kind"), payload.get("params")
  key = payload.get("idempotency_key")
  if not isinstance(name, str) or (key is not None and not isinstance(key, str)):
    raise HTTPException(400, "expected {kind, params, idempotency_key?}")
  try:
    k = actions.kind(name)
    if data.get("via") == "cli" and name not in _m().CLI_ACTIONS:
      raise actions.ActionError("a bits login session requests only %s"
                                % ", ".join(_m().CLI_ACTIONS))
    if "person" not in k.requesters or k.approval == "preapproval":
      raise actions.ActionError("%s is not requested by a person" % name)
    actions.check_params(k, params)
    community = await run_in_threadpool(k.scope, params, kinds.Deps(_m().settings))
  except actions.ActionError as e:
    raise HTTPException(400, str(e))
  except kinds.NotConfigured as e:
    raise HTTPException(503, str(e))
  except Exception as e:                # e.g. the forge could not be read
    raise HTTPException(502, "cannot resolve the action's community: %s" % e)
  allowed = await run_in_threadpool(_may_act, data, community)
  if not allowed:
    audit.record("ops_denied", op="action", kind=name, user=data["user"],
                 community=community or "*", principal="human")
    raise HTTPException(403, "%s is not an admin for %s"
                        % (data["user"], community or "every community"))
  if name in _m().STEPUP_ACTIONS:     # it empties or stops a build host: a passkey touch (H1)
    _m().stepped_up(request, data, {"action": name, "params": params})

  def write():
    with _open() as conn:
      return actions.request(conn, name, params, events.Actor("person", data["user"]),
                             community, True, idempotency_key=key)
  try:
    row, created = await run_in_threadpool(write)
  except actions.ActionError as e:
    raise HTTPException(400, str(e))
  audit.record("ops_action", kind=name, action=row["id"], user=data["user"],
               community=community or "*", principal="human", via=data.get("via"),
               session=_m()._short(data["session"]) if data.get("via") else None)
  return JSONResponse(_public(row), status_code=201 if created else 200)


@router.get("/ops/actions")
async def list_actions(request: Request, state: str = "", limit: int = 100):
  data = await _caller(request)
  if state and state not in actions.STATES:
    raise HTTPException(400, "unknown state")
  overall, groups = await run_in_threadpool(lambda: authz.admin_groups(data["user"], _policy(data)))

  mine = None if overall else {g.lower() for g in groups}

  def read():
    with _open() as conn:
      return [_public(r) for r in actions.listing(
          conn, state=state or None, communities=mine, limit=limit)]
  return {"actions": await run_in_threadpool(read)}


async def _visible(data, action_id):
  def read():
    with _open() as conn:
      return actions.get(conn, action_id)
  row = await run_in_threadpool(read)
  if row is None or not await run_in_threadpool(_may_act, data, row["community"]):
    raise HTTPException(404, "no such action")
  return row


@router.get("/ops/actions/{action_id}")
async def get_action(action_id: int, request: Request):
  data = await _caller(request)
  return _public(await _visible(data, action_id))


async def _decide(action_id, request, approve):
  data = await _caller(request)
  payload = await _body(request)
  row = await _visible(data, action_id)       # also the authority check
  actor = events.Actor("person", data["user"])

  def write():
    with _open() as conn:
      if approve:
        return actions.approve(conn, row["id"], actor, True)
      return actions.reject(conn, row["id"], actor, True,
                            str(payload.get("reason") or ""))
  try:
    out = await run_in_threadpool(write)
  except actions.ActionError as e:
    raise HTTPException(409, str(e))
  audit.record("ops_action_" + ("approve" if approve else "reject"), action=row["id"],
               kind=row["kind"], user=data["user"], community=row["community"] or "*",
               principal="human")
  return _public(out)


@router.post("/ops/actions/{action_id}/approve")
async def approve_action(action_id: int, request: Request):
  return await _decide(action_id, request, True)


@router.post("/ops/actions/{action_id}/reject")
async def reject_action(action_id: int, request: Request):
  return await _decide(action_id, request, False)


@router.get("/ops/events")
async def list_events(request: Request, after: int = 0, limit: int = 200, wait: int = 0,
                      subject: str = "", newest: int = 0):
  """Events after *after* (of *subject*, e.g. chain:1; newest=1: the last *limit*). With
  wait (seconds, at most 25) and nothing new yet, answer as soon as an event arrives or
  the wait ends. Overall admins only until events carry their community (M1); a
  pipeline's (chain:<id>) also whoever reads it (_chain_reader)."""
  data = await _caller(request)
  if not await run_in_threadpool(lambda: authz.admin_groups(data["user"], _policy(data))[0]):
    m = re.fullmatch(r"chain:([1-9][0-9]{0,17})", subject)
    if not m:
      raise HTTPException(403, "%s is not an overall admin" % data["user"])
    await _chain_reader(request, int(m.group(1)))

  def read():
    with _open() as conn:
      return events.since(conn, after, limit, subject or None, bool(newest))
  deadline = asyncio.get_running_loop().time() + max(0, min(int(wait), 25))
  while True:
    out = await run_in_threadpool(read)
    if out or asyncio.get_running_loop().time() >= deadline:
      return JSONResponse({"events": out}, headers={"Cache-Control": "no-store"})
    await asyncio.sleep(1)


async def _overall(request):
  data = await _caller(request)
  if not await run_in_threadpool(lambda: authz.admin_groups(data["user"], _policy(data))[0]):
    raise HTTPException(403, "%s is not an overall admin" % data["user"])
  return data


@router.get("/ops/certifications")
async def list_certifications(request: Request, state: str = "", limit: int = 50):
  """Certifications of bits-manifests, newest first, with the worker's shadow
  comparison of each architecture (overall admins: they cover every group)."""
  await _overall(request)
  if state and state not in ("pending", "compared", "skipped", "failed"):
    raise HTTPException(400, "unknown state %r" % state)
  return {"certifications": await run_in_threadpool(_read, shadow.runs, limit, state)}


@router.get("/ops/certifications/summary")
async def certifications_summary(request: Request, days: float = 14):
  await _overall(request)
  since = db.now_ms() - int(max(0.0, min(float(days), 366.0)) * 86400 * 1000)
  return {"since_ms": since,
          "sign_runs": await run_in_threadpool(_read, shadow.summary, since),
          "from_set": await run_in_threadpool(_read, shadow.summary, since, "set"),
          "replay": await run_in_threadpool(_read, shadow.summary, since, "replay"),
          "certify": await run_in_threadpool(_read, certifier.summary, since),
          "canary": await run_in_threadpool(_read, canary.summary, since),
          "owns_set": bool(_m().settings.orch_owns_set)}


@router.get("/ops/certify")
async def list_certify(request: Request, pipeline: str = "", limit: int = 100):
  """The worker's certifications (M8a), newest first, without their bytes, and
  whether it owns the certified set (M8b): an overall admin's with the reasons
  and, until M8b, the canary's comparison; a community admin's of their
  communities' pipelines, without the reasons (raw error text, at times)."""
  data = await _caller(request)
  mine = await _scope(data)
  if pipeline and not pipeline.isdigit():
    raise HTTPException(400, "pipeline must be an id")

  def read(conn):
    rows = certifier.listing(conn, int(pipeline) if pipeline else None, limit,
                             communities=mine)
    if mine is not None:
      return [dict(r, reason="") for r in rows]
    return canary.annotate(conn, certifier.with_retries(conn, rows))
  return {"certify": await run_in_threadpool(_read, read),
          "owns_set": bool(_m().settings.orch_owns_set)}


@router.get("/ops/certified")
async def list_certified(request: Request, group: str = "", arch: str = "", removed: int = 0,
                         limit: int = 1000, build: str = ""):
  """The certified set: an overall admin sees every group, a community admin
  their own."""
  data = await _caller(request)
  groups = await _scope(data)
  return await run_in_threadpool(_read, certified.listing, groups, group.strip(), arch.strip(),
                                 bool(removed), limit, build_id=build.strip())


@router.get("/ops/certified/bom/{sha256}")
async def certified_bom(sha256: str, request: Request):
  if not re.fullmatch(r"[0-9a-f]{64}", sha256):
    raise HTTPException(400, "expected a sha256")
  data = await _caller(request)
  groups = await _scope(data)
  body = await run_in_threadpool(_read, certified.bom, sha256, groups)
  if body is None:
    raise HTTPException(404, "no such certified BOM")
  return Response(content=body, media_type="application/json",
                  headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/ops/outside")
async def outside_status(request: Request):
  await _overall(request)
  return await run_in_threadpool(_read, outside.status, _m().settings)


# --- builds -------------------------------------------------------------------

async def _scope(data):
  """None for an overall admin (every community), else the communities the
  caller administers (lowercase); for a read token, its communities."""
  if data.get("read_token"):
    mine = data["read_token"]["communities"]
    return None if mine is None else set(mine)
  overall, groups = await run_in_threadpool(lambda: authz.admin_groups(data["user"], _policy(data)))
  return None if overall else {g.lower() for g in groups}


async def _debug_scope(data):
  """What a debugging read (logs, failures, issues, explaining a build) covers: as
  _scope, and also the communities the caller is a developer of."""
  mine = await _scope(data)
  if mine is None or data.get("read_token"):
    return mine
  devs = await run_in_threadpool(lambda: authz.developer_groups(
      data["user"], _m()._resolved_developers(data["token"])))
  return mine | {g.lower() for g in devs}


def _reads(mine, community):
  """What a read of builds or the queue covers, and whether as an admin.
  Admins read their communities (*mine*; None = all), narrowed to *community*;
  any signed-in user reads the *community* named, read-only, and none without one."""
  c = community.strip().lower()
  if not c:
    return mine, mine is None or bool(mine)
  return {c}, mine is None or c in mine


def _with_certify(conn, rows, reasons=False, approver=True):
  """Each build of *rows* (reconcile's pipelines) with the worker's
  certification of it, when it considered the build: its decision and, per
  architecture, what it signed and (until M8b) how that compared with the CI.
  The reasons (raw error text, at times) only with *reasons* (overall admins),
  who approved it only with *approver* (admins). A failure leaves the rows without it."""
  try:
    cert = certifier.for_builds(conn, {(r["pipeline"], b["build_id"])
                                       for r in rows for b in r.get("builds") or ()})
    canary.annotate(conn, [a for d in cert.values() for a in d["archs"]])
  except Exception:
    log.exception("the worker's certification of builds")
    return rows
  for r in rows:
    for b in r.get("builds") or ():
      c = cert.get((r["pipeline"], b["build_id"]))
      if c:
        for a in c["archs"]:
          a.pop("id", None)
          if not reasons:
            a.pop("reason", None)
        if not reasons:
          c.pop("reason", None)
        if not approver:
          c.pop("approver", None)
        b["certify"] = c
  return rows


def _with_requester(conn, rows):
  """Each row the build queue started with who queued it (queued_by): for admins."""
  ids = [int(r["pipeline"]) for r in rows]
  found = dict(conn.execute("SELECT pipeline_id, requested_by FROM build_queue WHERE pipeline_id"
                            " IN (%s)" % ",".join("?" * len(ids)), ids).fetchall()) if ids else {}
  for r in rows:
    if r["pipeline"] in found:
      r["queued_by"] = found[r["pipeline"]]
  return rows


def _with_phases(conn, rows):
  """Each row with what its build job spent its time on, when recorded."""
  found = phases.for_pipelines(conn, [r["pipeline"] for r in rows])
  for r in rows:
    if r["pipeline"] in found:
      r["phases"] = found[r["pipeline"]]
  return rows


async def _with_progress(rows):
  """Each running build of *rows* with its progress, as its job pushes it
  (build/progress.py); without, when that is off or does not answer."""
  url = _m().settings.metrics_url
  running = [r["pipeline"] for r in rows if r.get("outcome") in ("running", None)]
  if not (url and running):
    return rows
  try:
    found = await run_in_threadpool(build_progress.for_pipelines, url, running)
  except store_series.Unreachable as e:
    log.info("builds' progress not read: %s", e)
    return rows
  for r in rows:
    if r["pipeline"] in found:
      r["progress"] = found[r["pipeline"]]
  return rows


@router.get("/ops/builds")
async def list_builds(request: Request, community: str = "", outcome: str = "",
                      pipelines: str = "", limit: int = 50, build: str = None,
                      progress: bool = False):
  """Build pipelines newest first, with the builds they published (see _reads).
  *pipelines* is a comma-separated list of ids (the console asks for the rows
  it shows); *build* a build id, for those that published it, newest first (the
  Store page; an empty one names none); with *progress*, running ones' progress."""
  data = await _caller(request)
  mine = await _scope(data)
  overall = mine is None
  mine, admin = _reads(mine, community)
  if outcome and outcome not in ("running", "success", "failed", "canceled"):
    raise HTTPException(400, "unknown outcome")
  ids = None
  if pipelines:
    try:
      ids = [int(x) for x in pipelines.split(",") if x.strip()]
    except ValueError:
      raise HTTPException(400, "pipelines must be comma-separated ids")

  def read():
    with _open() as conn:
      rows = _with_phases(conn, _with_certify(conn, reconcile.list_builds(
          conn, communities=mine, outcome=outcome or None, pipelines=ids, limit=limit,
          build=build),
          reasons=overall, approver=admin))
      return _with_requester(conn, rows) if admin else rows
  rows = await run_in_threadpool(read)
  return JSONResponse({"builds": await _with_progress(rows) if progress else rows},
                      headers={"Cache-Control": "no-store"})


@router.get("/ops/builds/{pipeline}")
async def get_build(pipeline: int, request: Request):
  """Any signed-in user; its variables, events and approver for its community's admins."""
  data = await _caller(request)
  mine = await _scope(data)

  def read():
    with _open() as conn:
      b = reconcile.get_build(conn, pipeline)
      if b is None:
        return None
      admin = mine is None or str(b["community"]).lower() in mine
      if not admin and data.get("read_token"):
        return None                   # a read token reads its communities only
      if not admin:
        b.pop("variables", None)
        b.pop("events", None)
      rows = _with_phases(conn, _with_certify(conn, [b], reasons=mine is None,
                                              approver=admin))
      return (_with_requester(conn, rows) if admin else rows)[0]
  b = await run_in_threadpool(read)
  if b is None:
    raise HTTPException(404, "no such build")
  return JSONResponse((await _with_progress([b]))[0], headers={"Cache-Control": "no-store"})


LOG_FILES = ("trace", "bits-build.log", "bits-publish.log", "bits-tests.log")
LOG_BYTES, LOG_BYTES_MAX = 1 << 20, 4 << 20


@router.get("/ops/builds/{pipeline}/jobs/{job_id}/log")
async def get_job_log(pipeline: int, job_id: int, request: Request, file: str = "trace",
                      size: int = Query(LOG_BYTES, alias="bytes")):
  """The end of one of the build's jobs' log, or of a bits log it kept
  (bits-build.log, bits-publish.log, bits-tests.log: its tests' output), cleaned and
  redacted, as text: for the
  admins and developers of the build's community (a read token: of its communities)."""
  data = await _caller(request)
  if file not in LOG_FILES:
    raise HTTPException(400, "file is one of %s" % ", ".join(LOG_FILES))
  size = max(1024, min(int(size), LOG_BYTES_MAX))
  mine = await _debug_scope(data)

  def build():
    with _open() as conn:
      return reconcile.get_build(conn, pipeline)
  b = await run_in_threadpool(build)
  if b is None:
    raise HTTPException(404, "no such build")
  if not (mine is None or str(b["community"]).lower() in mine):
    if data.get("read_token"):
      raise HTTPException(404, "no such build")
    raise HTTPException(403, "a build's logs are for its community's admins and developers")
  if not any(str(j.get("id")) == str(job_id) for j in b.get("jobs") or ()):
    raise HTTPException(404, "no such job in pipeline %d" % pipeline)

  def read():
    reader = kinds.Deps(_m().settings).reader()
    if file == "trace":
      return reader.job_log_tail(job_id, size)
    return reader.job_artifact_tail(job_id, file, size)
  try:
    raw = await run_in_threadpool(read)
  except kinds.NotConfigured as e:
    raise HTTPException(503, str(e))
  except Exception as e:                  # GitLab: say so, not a 500
    said = failures.redact(str(e))[:200]
    log.warning("log of job %d: %s", job_id, said)
    raise HTTPException(502, "GitLab did not give the log: %s" % said)
  if raw is None:
    raise HTTPException(404, "GitLab no longer has the log of job %d (its pipeline deleted?)"
                        % job_id if file == "trace" else
                        "job %d has no %s (not written, or its pipeline deleted)" % (job_id, file))
  if data.get("read_token"):

    def record():
      with _open() as conn, db.transaction(conn):
        events.append(conn, "log.read", "pipeline:%d" % pipeline,
                      events.Actor("person", data["user"]),
                      {"job": job_id, "file": file, "jti": data["read_token"]["jti"]})
    await run_in_threadpool(record)
  lines = await run_in_threadpool(failures.redacted_tail, raw, len(raw) >= size)
  return Response("\n".join(lines) + "\n",
                  media_type="text/plain; charset=utf-8", headers={"Cache-Control": "no-store"})


@router.get("/ops/trace")
async def trace_path(request: Request, repo: str = "", path: str = "", build_id: str = ""):
  """Who built and who approved what is at *path* (repo-relative) on CVMFS, and
  the build *build_id* that compiled its package (bits trace). Pipelines of
  communities the caller does not administer are named by id only."""
  data = await _caller(request)
  mine = await _scope(data)

  def read():
    with _open() as conn:
      return trace.lookup(conn, repo.strip(), path, build_id.strip(), visible=mine)
  return JSONResponse(await run_in_threadpool(read), headers={"Cache-Control": "no-store"})


SBOM_FILES = {"cyclonedx": "sbom.cdx.json", "spdx": "sbom.spdx.json"}


_deps = None


def _store():
  """(s3 client, bucket) of BITS_ORCH_STORE, or None; one client per settings."""
  global _deps
  if _deps is None or _deps.settings is not _m().settings:
    _deps = kinds.Deps(_m().settings)
  return _deps.store()


def _no_such_key(e):
  # Without ListBucket a missing key answers 403: there is nothing to read either way.
  code = str(getattr(e, "response", {}).get("Error", {}).get("Code", ""))
  return code in ("NoSuchKey", "404", "NotFound", "AccessDenied", "403")


async def _pipeline_build(pipeline, build):
  """The build id *pipeline* published (*build*, when it published several);
  else HTTPException."""
  def ids(conn):
    return [r["build_id"] for r in conn.execute(
        "SELECT build_id FROM builds WHERE pipeline_id = ? ORDER BY build_id", (pipeline,))]
  builds = [b for b in await run_in_threadpool(_read, ids) if not build or b == build]
  if not builds:
    raise HTTPException(404, "pipeline %d published no build%s" % (
        pipeline, " %s" % build if build else ""))
  if len(builds) > 1:
    raise HTTPException(400, "pipeline %d published several builds; give build= one of: %s"
                        % (pipeline, ", ".join(builds)))
  return builds[0]


async def _published_sbom(pipeline, name, build):
  """(build id, bytes) of the SBOM file *name* that *pipeline* published beside
  its BOMs (MANIFESTS/<build_id>/); else HTTPException."""
  builds = [await _pipeline_build(pipeline, build)]
  try:
    store = await run_in_threadpool(_store)
  except kinds.NotConfigured as e:
    raise HTTPException(503, str(e))
  except Exception as e:                    # pylint: disable=broad-except
    log.warning("the store for SBOMs: %s", e)     # e.g. the credentials proxy down
    raise HTTPException(503, "the store is not reachable")
  if store is None:
    raise HTTPException(503, "no store configured (BITS_ORCH_STORE)")
  s3, bucket = store
  from bits.provenance import pipeline_prefix
  for leaf in (pipeline_prefix(pipeline) + name, name):     # its own, else an older build's
    key = "MANIFESTS/%s/%s" % (builds[0], leaf)
    try:
      body = await run_in_threadpool(sbom_scan.read_sbom, s3, bucket, key)
    except sbom_scan.TooLarge as e:
      raise HTTPException(413, str(e))
    except Exception as e:                # pylint: disable=broad-except
      if _no_such_key(e):
        continue
      log.warning("reading %s: %s", key, e)
      raise HTTPException(502, "the store did not answer")
    return builds[0], body
  raise HTTPException(404, "build %s has no %s" % (builds[0], name))


async def _with_findings(data, pipeline, bid, body):
  """The CycloneDX *body* with its last good scan's findings (none published with
  it), their triage and those of components not shipped, marked with
  bits:community and bits:scanned (that scan's database, or empty), if the
  caller administers the build's community; else None."""
  mine = await _scope(data)

  def read(conn):
    r = conn.execute("SELECT community FROM builds WHERE pipeline_id = ? AND build_id = ?",
                     (pipeline, bid)).fetchone()
    community = r["community"] if r else ""
    if mine is not None and community not in mine:
      return None
    try:
      doc = json.loads(body)
    except (ValueError, RecursionError):
      return body
    if not isinstance(doc, dict):
      return body
    vulns = sbom_scan.vulnerabilities(_m().settings.orch_scans_dir, bid)
    scan = conn.execute("SELECT db_built FROM sbom_scans WHERE build_id = ?", (bid,)).fetchone()
    doc.pop("vulnerabilities", None)
    if vulns is not None:
      comps = doc.get("components") if isinstance(doc.get("components"), list) else []
      unshipped = {r["ref"]: r["not_shipped"] for r in conn.execute(
          "SELECT ref, not_shipped FROM sbom_packages WHERE build_id = ? AND not_shipped != ''",
          (bid,))}
      doc["vulnerabilities"] = vuln_triage.annotate(
          vulns, {c.get("bom-ref"): c for c in comps if isinstance(c, dict)},
          vuln_triage.Rules.load(conn, {community}), community, unshipped,
          sbom_scan.head_claims(conn, bid))
    if not isinstance(doc.get("metadata"), dict):
      doc["metadata"] = {}
    props = doc["metadata"].get("properties")
    doc["metadata"]["properties"] = [
        p for p in (props if isinstance(props, list) else [])
        if isinstance(p, dict) and p.get("name") not in ("bits:community", "bits:scanned")] + [
        {"name": "bits:community", "value": community},
        {"name": "bits:scanned", "value": scan["db_built"] if scan and vulns is not None else ""}]
    return json.dumps(doc).encode()
  return await run_in_threadpool(_read, read)


@router.get("/ops/builds/{pipeline}/sbom")
async def build_sbom(pipeline: int, request: Request, format: str = "cyclonedx", build: str = "",
                     vulnerabilities: bool = False):
  """The SBOM a build published beside its BOMs (MANIFESTS/<build_id>/), as
  published, for its community: its admins and developers (it names an unpublished
  build's or a restricted package's contents too). Its findings: its admins."""
  data = await _caller(request)
  name = SBOM_FILES.get(format)
  if name is None:
    raise HTTPException(400, "format is one of: %s" % ", ".join(sorted(SBOM_FILES)))
  if vulnerabilities and format != "cyclonedx":
    raise HTTPException(400, "vulnerabilities come with the CycloneDX SBOM only")

  # The pipeline's community (its builds' too) first: what it published is theirs to know.
  mine = await _debug_scope(data)
  community = await run_in_threadpool(_read, lambda conn: (conn.execute(
      "SELECT community FROM pipelines WHERE id = ?", (pipeline,)).fetchone()
      or {"community": ""})["community"] or "")
  if mine is not None and community.strip().lower() not in mine:
    raise HTTPException(403, "the SBOM is for the admins and developers of the build's community")
  bid, body = await _published_sbom(pipeline, name, build)
  if vulnerabilities:
    body = await _with_findings(data, pipeline, bid, body)
    if body is None:
      raise HTTPException(403, "the findings are for the admins of the build's community")
  return Response(content=body, media_type="application/json",
                  headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/ops/sbom/scans")
async def sbom_scans(request: Request, community: str = "", flagged: bool = False, limit: int = 200):
  """The builds' vulnerability scans, most severe first: those of the
  communities the caller administers (all, for an overall admin)."""
  data = await _caller(request)
  mine = await _scope(data)
  if community:
    c = community.strip().lower()
    if mine is not None and c not in mine:
      return {"scans": []}
    mine = {c}
  rows = await run_in_threadpool(_read, sbom_scan.listing, communities=mine,
                                 flagged=flagged, limit=max(1, min(int(limit), 1000)))
  return JSONResponse({"scans": rows}, headers={"Cache-Control": "no-store"})


@router.get("/ops/sbom/packages")
async def sbom_packages(request: Request, name: str = "", version: str = "", community: str = "",
                        limit: int = 500):
  """The scanned builds of the caller's communities that contain a package."""
  data = await _caller(request)
  if not name.strip():
    raise HTTPException(400, "name is required")
  mine = await _communities(data, community)
  rows = await run_in_threadpool(_read, sbom_scan.packages, name, version, communities=mine,
                                 limit=max(1, min(int(limit), 2000)))
  return JSONResponse({"packages": rows}, headers={"Cache-Control": "no-store"})


@router.get("/ops/sbom/names")
async def sbom_names(request: Request, community: str = ""):
  data = await _caller(request)
  mine = await _communities(data, community)
  out = await run_in_threadpool(_read, sbom_scan.names, communities=mine)
  return JSONResponse({"names": out}, headers={"Cache-Control": "no-store"})


@router.get("/ops/sbom/history")
async def sbom_risk_history(request: Request, community: str = "", days: int = 90):
  """Each release's open findings and risk over the last *days* (0: all), of
  the caller's communities: the Vulnerabilities page's chart."""
  data = await _caller(request)
  mine = await _communities(data, community)
  out = await run_in_threadpool(_read, sbom_history.history, communities=mine,
                                days=max(0, min(int(days), 3660)))
  return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.post("/ops/sbom/history/hidden")
async def hide_sbom_release(request: Request):
  """A release hidden from the risk chart, or shown again, by an admin of its community."""
  data = await _caller(request)
  p = await _body(request)
  community, top = str(p.get("community") or "").strip().lower(), str(p.get("top") or "")
  if not community or not await run_in_threadpool(_may_act, data, community):
    raise HTTPException(403, "not an admin of community %r" % community)
  hide = p.get("hidden")
  if not isinstance(hide, bool):
    raise HTTPException(400, "expected {community, top, hidden: true|false}")

  def write():
    with _open() as conn:
      return sbom_history.set_hidden(conn, community, top, hide, data["user"])
  try:
    changed = await run_in_threadpool(write)
  except sbom_history.Unknown as e:
    raise HTTPException(404, str(e))
  if changed:
    audit.record("sbom_release_hidden" if hide else "sbom_release_shown", user=data["user"],
                 community=community, top=top)
  return {"hidden": hide, "changed": changed}


@router.get("/ops/sbom/vulnerabilities/{vuln_id}")
async def sbom_vulnerability(vuln_id: str, request: Request, community: str = "", limit: int = 500):
  """The scanned builds of the caller's communities a vulnerability was found in."""
  data = await _caller(request)
  mine = await _communities(data, community)
  rows = await run_in_threadpool(_read, sbom_scan.affected, vuln_id, communities=mine,
                                 limit=max(1, min(int(limit), 2000)))
  return JSONResponse({"builds": rows}, headers={"Cache-Control": "no-store"})


@router.get("/ops/sbom/plan")
async def sbom_upgrade_plan(request: Request, community: str = ""):
  """The upgrade plans of the release lines of the caller's communities
  (sbom_plan): each line's waves, and one version per package for all."""
  data = await _caller(request)
  mine = await _communities(data, community)
  out = await run_in_threadpool(_read, sbom_plan.plan, communities=mine)
  return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.get("/ops/sbom/licences")
async def sbom_licence_lines(request: Request, community: str = ""):
  """The release lines of the caller's communities, with their open licence
  findings by kind (sbom_licences)."""
  data = await _caller(request)
  mine = await _communities(data, community)
  out = await run_in_threadpool(_read, sbom_licences.licence_lines, communities=mine)
  return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.get("/ops/sbom/licences/{build_id}")
async def sbom_licence_report(build_id: str, request: Request, community: str = ""):
  """The licence analysis of a release line's newest build: licence classes,
  findings with their paths, copyleft reach, packages not redistributed."""
  data = await _caller(request)
  mine = await _communities(data, community)
  out = await run_in_threadpool(_read, sbom_licences.licence_report, build_id,
                                communities=mine)
  if out is None:
    raise HTTPException(404, "not the newest build of a release line of your communities")
  return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.get("/ops/sbom/dependencies")
async def sbom_dependency_lines(request: Request, community: str = ""):
  """The release lines of the caller's communities, and the packages their
  newest builds have in several versions."""
  data = await _caller(request)
  mine = await _communities(data, community)
  out = await run_in_threadpool(_read, sbom_licences.dependency_lines, communities=mine)
  return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.get("/ops/sbom/dependencies/{build_id}")
async def sbom_dependency_report(build_id: str, request: Request, community: str = ""):
  """The dependency analysis of a release line's newest build, with what
  changed since the line's previous build."""
  data = await _caller(request)
  mine = await _communities(data, community)
  out = await run_in_threadpool(_read, sbom_licences.dependency_report, build_id,
                                communities=mine)
  if out is None:
    raise HTTPException(404, "not the newest build of a release line of your communities")
  return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.get("/ops/sbom/triage")
async def sbom_triage(request: Request, community: str = "", revoked: bool = False):
  """The triage rules of the caller's communities: active ones, or all."""
  data = await _caller(request)
  mine = await _communities(data, community)
  rows = await run_in_threadpool(_read, vuln_triage.listing, communities=mine, revoked=revoked)
  return JSONResponse({"rules": rows}, headers={"Cache-Control": "no-store"})


@router.post("/ops/sbom/triage")
async def add_sbom_triage(request: Request):
  """A triage rule, by an admin of its community."""
  data = await _caller(request)
  p = await _body(request)
  community = str(p.get("community") or "").strip().lower()
  if not community or not await run_in_threadpool(_may_act, data, community):
    raise HTTPException(403, "not an admin of community %r" % community)

  def write():
    with _open() as conn:
      return vuln_triage.add(conn, community, p.get("vuln_id"), p.get("state"),
                             p.get("reason"), data["user"], package=p.get("package"),
                             version=p.get("version"), justification=p.get("justification"),
                             days=p.get("days"))
  try:
    rid = await run_in_threadpool(write)
  except vuln_triage.Invalid as e:
    raise HTTPException(400, str(e))
  audit.record("sbom_triaged", user=data["user"], community=community, rule=rid,
               vuln=str(p.get("vuln_id")), state=str(p.get("state")))
  return {"id": rid}


@router.post("/ops/sbom/triage/{rule_id}/revoke")
async def revoke_sbom_triage(rule_id: int, request: Request):
  data = await _caller(request)
  r = await run_in_threadpool(_read, vuln_triage.get, rule_id)
  if r is None:
    raise HTTPException(404, "no such triage rule")
  if not await run_in_threadpool(_may_act, data, r["community"]):
    raise HTTPException(403, "not an admin of community %r" % r["community"])

  def write():
    with _open() as conn:
      return vuln_triage.revoke(conn, rule_id, data["user"])
  if not await run_in_threadpool(write):
    raise HTTPException(409, "triage rule %d is already revoked" % rule_id)
  audit.record("sbom_triage_revoked", user=data["user"], community=r["community"], rule=rule_id)
  return {"status": "revoked"}


# --- CI hints -------------------------------------------------------------------

async def _ci_claims(request, settings):
  """The verified claims of the caller's CI ID token, from the build project on
  a protected ref; else HTTPException. Verified off the event loop: fetching
  GitLab's keys is network I/O."""
  auth = request.headers.get("authorization", "")
  if not auth.startswith("Bearer "):
    raise HTTPException(401, "CI ID token required")
  aud = settings.orch_ci_audience
  if not aud or aud == settings.oidc_ci_audience:
    raise HTTPException(503, "BITS_ORCH_CI_AUDIENCE must be set, and differ from"
                             " BITS_OIDC_CI_AUDIENCE")
  try:
    claims = await run_in_threadpool(ci_auth.verify_ci_token,
                                     auth[len("Bearer "):].strip(), settings, None, aud)
  except ValueError as e:
    raise HTTPException(503, str(e))
  except Exception:
    raise HTTPException(401, "invalid CI ID token")
  project = str(settings.forge_project)
  if project not in (str(claims.get("project_id", "")), str(claims.get("project_path", ""))):
    raise HTTPException(403, "not the build project")
  if str(claims.get("ref_protected", "")).lower() != "true":
    raise HTTPException(403, "not a protected ref")
  return claims


async def _ci_pipeline(request, pipeline=None):
  """*pipeline* (None: the body's) as a number, when the caller's CI ID token is
  from it; else HTTPException."""
  claims = await _ci_claims(request, _m().settings)
  if pipeline is None:
    pipeline = (await _body(request)).get("pipeline", "")
  try:
    pid = int(str(pipeline))
  except ValueError:
    raise HTTPException(400, "expected {pipeline}")
  if str(claims.get("pipeline_id", "")) != str(pid):
    raise HTTPException(403, "the token is not from pipeline %d" % pid)
  return pid


async def _hint(request, kind):
  pid = await _ci_pipeline(request)

  def write():
    with _open() as conn:
      reconcile.add_hint(conn, pid, kind)
  await run_in_threadpool(write)
  return {"status": "noted"}


@router.post("/ops/ci/published")
async def ci_published(request: Request):
  """A hint only: the worker looks at the pipeline on its next pass and reads
  what was published from S3, never from this request."""
  return await _hint(request, "published")


@router.post("/ops/ci/failed")
async def ci_failed(request: Request):
  return await _hint(request, "failed")


@router.get("/ops/ci/certify")
async def ci_certify(request: Request, pipeline: str = ""):
  """For the publish step of *pipeline*, which waits for its signature: each build's
  certification state and whether a pre-approval is in force. No reasons: the job
  log is read by the admins of every community."""
  pid = await _ci_pipeline(request, pipeline)

  def read():
    with _open() as conn:
      bids = [r[0] for r in conn.execute("SELECT build_id FROM builds WHERE pipeline_id = ?"
                                         " ORDER BY build_id", (pid,))]
      cert = certifier.for_builds(conn, {(pid, b) for b in bids})
      pre = replay.preapproval_at(conn, pid, db.now_ms()) is not None
    builds = []
    for b in bids:
      c = cert.get((pid, b)) or {"state": "", "archs": []}
      builds.append({"build_id": b, "state": c["state"],
                     "archs": {a["arch"]: a["state"] for a in c["archs"]}})
    return {"pipeline": pid, "preapproved": pre, "builds": builds}
  return JSONResponse(await run_in_threadpool(read), headers={"Cache-Control": "no-store"})


_logs_sent = {}   # job id → bytes taken (one backend process), for ci_logs.JOB_BYTES


@router.get("/ops/cvmfs-status")
async def get_cvmfs_status(request: Request):
  """What is on CVMFS: the worker's cvmfs-status.json (orch/cvmfs_status.py), as
  it last wrote it; any signed-in user."""
  await _caller(request)
  doc = await run_in_threadpool(_read, cvmfs_status.document)
  if doc is None:
    raise HTTPException(404, "the worker has not written the CVMFS status yet")
  return JSONResponse(doc, headers={"Cache-Control": "no-store"})


@router.get("/ops/monitoring")
async def monitoring_snapshot(request: Request, community: str = ""):
  """The Monitoring tab's snapshot (orch/monitoring.py): whole for the admins and
  developers of *community* (overall admins: always), else its overview."""
  data = await _caller(request)
  path = _m().settings.monitoring_snapshot
  if not path:
    raise HTTPException(503, "monitoring is off (BITS_MONITORING_SNAPSHOT)")
  snap = await run_in_threadpool(monitoring.read, path)
  if snap is None:
    raise HTTPException(404, "no recent monitoring snapshot (push-agent)")
  reads, c = await _debug_scope(data), community.strip().lower()
  whole = reads is None or bool(c and c in reads)
  return JSONResponse(snap if whole else monitoring.overview(snap),
                      headers={"Cache-Control": "no-store"})


@router.post("/ops/ci/logs")
async def ci_logs_post(request: Request):
  """A build job's host journal, into VictoriaLogs' ops tenant (see orch/ci_logs.py):
  any job of the build project with its CI ID token, also while it is being canceled
  (after_script), so the job and pipeline each line carries are the token's."""
  settings = _m().settings
  if not settings.logs_url:
    raise HTTPException(503, "logs are off (BITS_LOGS_URL)")
  claims = await _ci_claims(request, settings)
  try:
    pid, job = int(str(claims["pipeline_id"])), int(str(claims["job_id"]))
  except (KeyError, TypeError, ValueError):
    raise HTTPException(403, "the CI ID token names no pipeline or job")
  body = bytearray()
  async for chunk in request.stream():
    body += chunk
    if len(body) > ci_logs.MAX_BYTES:
      raise HTTPException(413, "at most %d bytes a request" % ci_logs.MAX_BYTES)
  if body.count(b"\n") > ci_logs.MAX_LINES:
    raise HTTPException(413, "at most %d lines a request" % ci_logs.MAX_LINES)
  sent = _logs_sent.pop(job, 0)                    # reserved now, before any await
  if sent + len(body) > ci_logs.JOB_BYTES:
    _logs_sent[job] = sent
    raise HTTPException(429, "this job has sent its %d bytes" % ci_logs.JOB_BYTES)
  _logs_sent[job] = sent + len(body)               # last: the most recent jobs are kept
  if len(_logs_sent) > 10000:
    for old in list(_logs_sent)[:5000]:
      del _logs_sent[old]

  def community():
    with _open() as conn:
      row = conn.execute("SELECT community FROM pipelines WHERE id = ?", (pid,)).fetchone()
    return (row["community"] if row else "") or ""
  stamp = {"job_id": str(job), "pipeline": str(pid), "runner_id": str(claims.get("runner_id", "")),
           "community": await run_in_threadpool(community)}

  def refund():
    _logs_sent[job] = max(0, _logs_sent.get(job, 0) - len(body))
  try:
    lines = await run_in_threadpool(lambda: ci_logs.rows(body.decode("utf-8", "replace"), stamp))
  except ValueError as e:
    refund()
    raise HTTPException(400, "not journal JSON lines: %s" % str(e)[:200])
  if lines:
    try:
      await run_in_threadpool(ci_logs.write, settings.logs_url, lines)
    except Exception as e:                       # VictoriaLogs: the job sends it again
      refund()
      log.warning("logs of job %d not written: %s", job, e)
      raise HTTPException(502, "the logs were not written")
  return {"accepted": len(lines)}


class _Refused(Exception):
  """A store token the policy refuses (403, audited)."""


@router.post("/ops/ci/store-token")
async def ci_store_token(request: Request):
  """A store token for the build job asking (ADR 0004 C), never from the request:
  its job running (GitLab's word) in a build pipeline the console dispatched; the
  community queued (checked then), its platform's packages, until the job's ID token ends."""
  m = _m()
  settings = m.settings
  if not settings.store_build_tokens_configured():
    raise HTTPException(503, "build store tokens are not configured")
  if not settings.orch_queue:
    raise HTTPException(503, "build store tokens need the build queue (BITS_ORCH_QUEUE)")
  claims = await _ci_claims(request, settings)
  try:
    pid, job, exp = int(str(claims["pipeline_id"])), int(str(claims["job_id"])), int(claims["exp"])
  except (KeyError, TypeError, ValueError):
    raise HTTPException(403, "the CI ID token names no pipeline, job or expiry")
  who = {"user": "build:%d" % job, "pipeline": pid, "principal": "build",
         "user_login": str(claims.get("user_login", "")), "ref": str(claims.get("ref", ""))}

  def pipeline():
    reader = kinds.Deps(settings).reader()
    j = reader.get_job(job)
    if j.get("status") != "running" or str((j.get("pipeline") or {}).get("id")) != str(pid):
      raise _Refused("job %d is not running in pipeline %d" % (job, pid))
    with _open() as conn:
      row = conn.execute("SELECT * FROM pipelines WHERE id = ?", (pid,)).fetchone()
      if row is None:                  # started before the worker's next pass
        try:
          row = reconcile.record_pipeline(conn, reader, reader.get_pipeline(pid))
        except sqlite3.IntegrityError:   # the worker recorded it meanwhile
          row = conn.execute("SELECT * FROM pipelines WHERE id = ?", (pid,)).fetchone()
      return row, row and build_queue.started(conn, row)

  def deny(why):
    audit.record("store_token_denied", reason=why, **who)
    return HTTPException(403, "pipeline %d: %s" % (pid, why))
  try:
    row, entry = await run_in_threadpool(pipeline)
    who["group"] = group = row["community"]
    if not (row["is_build"] and group):
      raise _Refused("not a build pipeline of a community")
    if entry == "dispatching":       # GitLab's answer lost: the worker's next pass adopts it
      raise HTTPException(503, "pipeline %d is still being dispatched: retry the job" % pid)

    # its variables name any community: only one the console checked counts
    if entry is None:
      raise _Refused("not a build the console dispatched")
    if (entry["community"], entry["platform"]) != (group, row["platform"]):
      raise _Refused("not the community and platform it was queued for")
    arch = await run_in_threadpool(_build_arch, kinds.Deps(settings).reader(), row)
    try:
      caps = store_token.build_capabilities(row["platform"], pid, arch)
    except ValueError as exc:
      raise _Refused(str(exc))
    ttl = min(exp - int(time.time()), settings.store_build_token_max_ttl)
    if ttl < 60:
      raise _Refused("the job's ID token expires within a minute")
  except HTTPException:
    raise
  except kinds.NotConfigured as exc:
    raise HTTPException(503, str(exc))
  except _Refused as exc:
    raise deny(str(exc))
  except Exception as exc:
    if reconcile._gone(exc):
      raise deny("GitLab does not know the job or pipeline")
    log.warning("store token for pipeline %s: %s", pid, exc)
    raise HTTPException(502, "pipeline %d could not be read" % pid)
  who.pop("user"), who.pop("principal"), who.pop("group")   # _sign_store_token's own
  out = await run_in_threadpool(m._sign_store_token, "build:%d" % job, group, caps, ttl,
                                signer="build", platform=row["platform"], **who)
  return JSONResponse(out, headers={"Cache-Control": "no-store"})


def _build_arch(reader, row):
  """The architecture a build pipeline writes: its platform's in the community's
  ui-config.yaml, else config/platforms.yaml, at its commit (as the runner resolves
  it); the platform itself when they cannot be read."""
  if not row["sha"]:
    return row["platform"]
  try:
    _, cfg = replay.community_config(reader, row)
    platforms = nightlies._yaml(reader, "config/platforms.yaml", row["sha"]).get("platforms") or []
    return nightlies.resolve_platform(row["platform"], platforms, cfg)[2]
  except Exception as exc:
    log.warning("store token for pipeline %s: its architecture: %s", row["id"], exc)
    return row["platform"]


# --- failures -------------------------------------------------------------------

async def _communities(data, community, debug=False):
  """The communities a read covers: the caller's (None = all, for an overall
  admin; with *debug*, also those they develop), narrowed to *community* when given."""
  mine = await (_debug_scope(data) if debug else _scope(data))
  if community:
    c = community.strip().lower()
    if mine is not None and c not in mine:
      return set()
    return {c}
  return mine


def _read(fn, *args, **kw):
  with _open() as conn:
    return fn(conn, *args, **kw)


@router.get("/ops/issues")
async def list_issues(request: Request, community: str = "", package: str = "", limit: int = 100):
  """Issues seen in the caller's communities. An issue seen in several shows
  its full counts; its occurrences (GET /ops/issues/{id}) are only theirs."""
  data = await _caller(request)
  mine = await _communities(data, community, debug=True)
  overall = await _debug_scope(data) is None
  if community and overall:
    mine = mine | {""}       # an overall admin's: also what is no community's (certified set, chains)
  out = await run_in_threadpool(_read, failures.list_issues, communities=mine,
                                package=package or None, limit=limit, reasons=overall)
  return JSONResponse({"issues": out}, headers={"Cache-Control": "no-store"})


@router.get("/ops/issues/{issue_id}")
async def get_issue(issue_id: int, request: Request):
  data = await _caller(request)
  mine = await _debug_scope(data)
  out = await run_in_threadpool(_read, failures.get_issue, issue_id, communities=mine)
  if out is None:
    raise HTTPException(404, "no such issue")
  return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.get("/ops/failures")
async def list_failures(request: Request, pipeline: int = 0, community: str = "",
                        limit: int = 100):
  """Failed jobs' records: of the communities the caller administers or is a
  developer of (all, for an overall admin); another community named is refused."""
  data = await _caller(request)
  scope = await _debug_scope(data)
  mine, admin = _reads(scope, community)
  if community.strip() and not admin:
    raise HTTPException(403, "%s is neither an admin nor a developer of %s"
                        % (data["user"], community.strip()))
  if community.strip() and scope is None:
    mine = mine | {""}       # an overall admin's: also what is no community's (certified set, chains)
  out = {"failures": await run_in_threadpool(_read, failures.list_failures, communities=mine,
                                             pipeline=pipeline or None, limit=limit,
                                             reasons=scope is None)}
  if not pipeline:   # builds GitLab never started: no pipeline, so no failure of one
    out["refused"] = await run_in_threadpool(_read, build_queue.refused, communities=mine)
  return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.get("/ops/signatures")
async def list_signatures(request: Request):
  await _caller(request)
  return {"signatures": await run_in_threadpool(_read, failures.list_signatures)}


# --- approvals ------------------------------------------------------------------

# --- the build queue ------------------------------------------------------------

def _queue_on():
  if not _m().settings.orch_queue:
    raise HTTPException(503, "the build queue is off (BITS_ORCH_QUEUE)")


@router.post("/ops/queue")
async def queue_builds(request: Request):
  """Queue builds of one community, checked as /ops/build checks a build: the
  caller an admin of the community, the ref allowed, one COMMUNITY variable,
  BITS_CERTIFIER the caller. The worker starts them one per build host. With
  certify_groups (the caller an admin of each), the answer has a passkey
  challenge over the builds that certify (CERTIFY=true), for
  /ops/queue/approve; the builds wait in the queue either way."""
  data = await _caller(request)
  _queue_on()
  m = _m()
  payload = await _body(request)
  builds = payload.get("builds")
  groups = payload.get("certify_groups") or []
  if not isinstance(groups, list) or not all(isinstance(g, str) and _GROUP_RE.fullmatch(g)
                                             for g in groups):
    raise HTTPException(400, "certify_groups is a list of group names")
  groups = sorted(set(groups))
  if groups and not await run_in_threadpool(_admin_of_all, data, groups):
    raise HTTPException(403, "%s is not an admin for all of: %s"
                        % (data["user"], ", ".join(groups)))
  if not isinstance(builds, list) or not 0 < len(builds) <= build_queue.MAX_BUILDS:
    raise HTTPException(400, "expected {community, ref?, builds: [1-%d of {name?, variables[]}]}"
                        % build_queue.MAX_BUILDS)
  checked = []
  for b in builds:
    if not isinstance(b, dict):
      raise HTTPException(400, "each build is {name?, variables[]}")
    community, ref, name, variables = m._build_payload(
        dict(b, community=payload.get("community"), ref=payload.get("ref")))
    variables = await run_in_threadpool(m._checked_build, data, community, ref, variables,
                                        "queue")
    try:
      build_queue.check_target(variables)
    except ValueError as e:
      raise HTTPException(400, str(e))
    if not any(str(v.get("key", "")).upper() == "PACKAGE" and v.get("value")
               for v in variables if isinstance(v, dict)):
      raise HTTPException(400, "a queued build names its PACKAGE")
    keys = [str(v.get("key", "")) for v in variables if isinstance(v, dict)]
    if len(keys) != len(set(keys)) or len(keys) != len(variables):
      raise HTTPException(400, "each variable is a {key, value}, every key once")
    rerun = b.get("rerun_of")
    if rerun is not None and (type(rerun) is not int or not 0 < rerun < 2**63):
      raise HTTPException(400, "rerun_of is the id of the pipeline a build re-runs")
    checked.append((name, variables, rerun))

  # Without a passkey the builds are queued all the same; certifying them
  # waits for a pre-approval of each pipeline (the Certifications page).
  creds, why, commit = None, "", ""
  if groups and any(build_queue.certifies(v) for _n, v, _r in checked):
    if not m.settings.webauthn_configured():
      why = "WebAuthn is not configured"
    else:
      creds = m.credstore.get(data["user"])
      why = "" if creds else "no passkey enrolled; enrol first"
  if creds:
    # The ref's commit now, in what the passkey approves (Q1): GitLab starts the
    # pipeline on the ref, and one started at another commit is not certified.
    try:
      commit = await run_in_threadpool(lambda: str(kinds.Deps(m.settings).reader().commit(ref)["id"]))
    except Exception as e:
      creds, why = None, "cannot read the commit of %s: %s" % (ref, failures.redact(str(e))[:200])
  digests = [build_queue.digest(ref, n, v, commit) for n, v, _ in checked
             if build_queue.certifies(v)]

  def write():
    with _open() as conn:
      return build_queue.add(conn, community, data["user"], ref, checked, commit)
  batch, ids = await run_in_threadpool(write)
  audit.record("queued", user=data["user"], community=community, batch=batch, entries=ids,
               principal="human")
  out = {"batch": batch, "entries": ids, "approval": None, "approval_error": why}
  if creds:
    nonce = secrets.token_bytes(16)
    challenge = approvals.bound_challenge(
        approvals.queue_binding(batch, community, groups, digests), nonce)
    req_id = secrets.token_urlsafe(24)
    _queue_pending.put(req_id, {"user": data["user"], "batch": batch,
                                   "community": community, "groups": groups,
                                   "digests": digests, "challenge": challenge,
                                   "nonce": nonce})
    out["approval"] = {"request_id": req_id, "builds": len(digests), "groups": groups,
                       "ref": ref, "commit": commit,
                       "publicKey": json.loads(m.webauthn_rp.authentication_options(
                           m.settings, challenge, creds))}
  return out


@router.post("/ops/queue/approve")
async def approve_queued(request: Request):
  """The passkey's answer to a queued batch's challenge: the batch's approval
  (a standing approval, one run per certifying build, 7 days). A build that
  started already gets its pre-approval now; the others as they start."""
  data = await _caller(request)
  _queue_on()
  m = _m()
  payload = await _body(request)
  req_id, assertion = payload.get("request_id"), payload.get("assertion")
  if not isinstance(req_id, str) or not isinstance(assertion, dict):
    raise HTTPException(400, "expected {request_id, assertion}")
  req = _queue_pending.get(req_id)
  if not req:
    raise HTTPException(400, "unknown or expired request")
  if req["user"] != data["user"]:
    raise HTTPException(403, "the request belongs to another user")
  _queue_pending._store.pop(req_id, None)            # single use, before any await
  if not await run_in_threadpool(_admin_of_all, data, req["groups"]):
    raise HTTPException(403, "%s is no longer an admin for all of: %s"
                        % (data["user"], ", ".join(req["groups"])))
  cred_id = assertion.get("rawId") or assertion.get("id")
  cred = next((c for c in m.credstore.get(data["user"]) if c["id"] == cred_id), None)
  if not cred:
    raise HTTPException(400, "unknown credential")
  try:
    count = await run_in_threadpool(m.webauthn_rp.verify_authentication, m.settings,
                                    json.dumps(assertion), req["challenge"], cred)
  except Exception:
    audit.record("queue_approval_denied", user=data["user"], batch=req["batch"],
                 reason="approval_failed", principal="human")
    raise HTTPException(403, "approval verification failed")
  m.credstore.update_sign_count(data["user"], cred_id, count)

  def write():
    with _open() as conn:
      with db.transaction(conn):
        return approvals.grant_queue(conn, req["batch"], req["community"], req["groups"],
                                     req["digests"], data["user"], assertion, req["nonce"])
  got = await run_in_threadpool(write)
  if got is None:
    raise HTTPException(409, "this batch is approved already")
  aid, done = got
  audit.record("queue_approved", user=data["user"], batch=req["batch"], approval=aid,
               builds=len(req["digests"]), principal="human")
  return {"status": "approved", "approval": aid, "preapproved": done}


@router.get("/ops/queue")
async def list_queue(request: Request, community: str = "", limit: int = 200):
  """Queued builds (see _reads), why no build starts for now (paused: GitLab
  refusing pipelines), if so, and for admins the build hosts as the worker
  last saw them."""
  data = await _caller(request)
  _queue_on()
  mine, admin = _reads(await _scope(data), community)

  def read():
    with _open() as conn:
      entries = build_queue.listing(conn, communities=mine, limit=limit)
      if not admin:                  # who queued it: not in GitLab yet
        entries = [{k: v for k, v in e.items() if k != "requested_by"} for e in entries]
      return {"entries": entries,
              "hosts": build_queue.host_status(conn) if admin else [],
              "paused": build_queue.paused(conn),
              "ci_held": build_queue.ci_held(conn)}
  return JSONResponse(await run_in_threadpool(read), headers={"Cache-Control": "no-store"})


@router.post("/ops/queue/{entry_id}/cancel")
async def cancel_queued(entry_id: int, request: Request):
  """By an admin of its community (as whoever queued it was)."""
  data = await _caller(request)
  _queue_on()

  def read():
    with _open() as conn:
      return build_queue.get(conn, entry_id)
  r = await run_in_threadpool(read)
  if r is None:
    raise HTTPException(404, "no such queued build")
  if not await run_in_threadpool(_may_act, data, r["community"]):
    raise HTTPException(403, "not authorized for queued build %d" % entry_id)

  def write():
    with _open() as conn:
      return build_queue.cancel(conn, entry_id, data["user"])
  if not await run_in_threadpool(write):
    raise HTTPException(409, "build %d is no longer waiting" % entry_id)
  audit.record("queue_canceled", user=data["user"], entry=entry_id, principal="human")
  return {"status": "canceled", "entry": entry_id}


@router.post("/ops/queue/{entry_id}/dismiss")
async def dismiss_refused(entry_id: int, request: Request):
  """By an admin of its community, as Cancel."""
  data = await _caller(request)
  _queue_on()

  def read():
    with _open() as conn:
      return build_queue.get(conn, entry_id)
  r = await run_in_threadpool(read)
  if r is None:
    raise HTTPException(404, "no such queued build")
  if not await run_in_threadpool(_may_act, data, r["community"]):
    raise HTTPException(403, "not authorized for queued build %d" % entry_id)

  def write():
    with _open() as conn:
      return build_queue.dismiss(conn, entry_id, data["user"])
  if not await run_in_threadpool(write):
    raise HTTPException(409, "build %d is not refused, or already dismissed" % entry_id)
  audit.record("queue_dismissed", user=data["user"], entry=entry_id, principal="human")
  return {"status": "dismissed", "entry": entry_id}


# --- the worker -----------------------------------------------------------------

@router.get("/ops/worker")
async def worker_state(request: Request, community: str = ""):
  """When the worker last passed and which of its steps fail since when: for
  admins (see _reads), the errors for overall admins."""
  data = await _caller(request)
  mine = await _scope(data)
  _, admin = _reads(mine, community)
  if not admin:
    raise HTTPException(403, "%s is not an admin" % data["user"])
  failing = await run_in_threadpool(_read, events.failing_steps)
  try:
    beat = int(os.path.getmtime(_m().settings.orch_db + ".heartbeat") * 1000)
  except OSError:
    beat = None
  return JSONResponse({
      "last_pass_ms": beat, "interval_s": _m().settings.orch_interval,
      "failing": [dict({"step": k, "since_ms": v["since_ms"]},
                       **({"error": v["error"]} if mine is None else {}))
                  for k, v in sorted(failing.items())]},
      headers={"Cache-Control": "no-store"})


# --- build hosts ----------------------------------------------------------------

def _targets_out(targets):
  return {"default": hosts.PRUNE_TARGET_GB, "hosts": targets}


@router.get("/ops/hosts/prune-targets")
async def host_prune_targets(request: Request, community: str = ""):
  """The free space each build host is pruned to: for admins (see _reads)."""
  data = await _caller(request)
  _, admin = _reads(await _scope(data), community)
  if not admin:
    raise HTTPException(403, "%s is not an admin" % data["user"])
  return _targets_out(await run_in_threadpool(_read, hosts.prune_targets))


@router.put("/ops/hosts/{host}/prune-target")
async def set_host_prune_target(host: str, request: Request):
  """{min_free_gb}: what host.prune is asked for on *host*, by an overall admin."""
  data = await _overall(request)
  gb = (await _body(request)).get("min_free_gb")

  def write():
    with _open() as conn:
      return hosts.set_prune_target(conn, host, gb, events.Actor("person", data["user"]))
  try:
    targets = await run_in_threadpool(write)
  except ValueError as e:
    raise HTTPException(400, str(e))
  audit.record("ops_host_prune_target", user=data["user"], host=host, min_free_gb=gb,
               principal="human")
  return _targets_out(targets)


_standing_pending = session.CliSignStore(ttl_seconds=300, max_entries=64)
_queue_pending = session.CliSignStore(ttl_seconds=300, max_entries=64)
_GROUP_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_SCHEDULE_RE = re.compile(r"communities/[A-Za-z0-9._-]+/pipelines/[A-Za-z0-9._-]+\.json"
                          r"|(schedule|job):[1-9][0-9]{0,8}")


def _admin_of_all(data, groups):
  resolved = _policy(data)
  return all(authz.is_admin_for(data["user"], g, resolved) for g in groups)


# --- jobs and their schedules -------------------------------------------------------
# What a community builds (jobs.py) and when (schedules.py), one schedule at a time.

def _tz():
  try:
    return schedules.time_zone()
  except jobs.Invalid as e:
    raise HTTPException(503, str(e))


_COMMUNITY_DIR = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


@router.get("/ops/jobs/files-left")
async def files_left(request: Request, community: str):
  """communities/<community>/pipelines/*.json in the console project, read with the
  console's token: the page cannot, the project being private."""
  data = await _caller(request)
  if not _COMMUNITY_DIR.fullmatch(community or ""):
    raise HTTPException(400, "community: a directory name")
  if not await run_in_threadpool(_may_act, data, community.lower()):
    raise HTTPException(403, "not an admin of community %r" % community)
  settings = _m().settings
  try:
    tree = await run_in_threadpool(kinds.Deps(settings).reader().tree,
                                   "communities/%s/pipelines" % community)
  except Exception as e:                                         # GitLab: not now
    raise HTTPException(502, "the console project cannot be read: %s" % failures.redact(str(e))[:200])
  n = sum(1 for f in tree if f.get("type") == "blob" and str(f.get("name", "")).endswith(".json"))
  return {"files": n}


def _community_dir(community):
  """The console project's communities/<dir> whose name is *community* in any case;
  LookupError unless there is one only: admins go by the lowercase name."""
  refs = _m().settings.forge_refs
  tree = kinds.Deps(_m().settings).reader().tree("communities", "main" if "main" in refs else sorted(refs)[0])
  names = [str(e["name"]) for e in tree
           if e.get("type") == "tree" and str(e.get("name", "")).lower() == community]
  if not names:
    raise LookupError("community: the console has no directory communities/%s" % community)
  if len(names) > 1:
    raise LookupError("community: the directories %s differ only in case" % ", ".join(names))
  return names[0]


async def _job_admin(data, jid):
  """Community job *jid*, or 404 (a pipeline's job too); 403 unless the caller
  administers its community."""
  s = await run_in_threadpool(_read, jobs.get, jid)
  if s is None or s["chain_id"]:
    raise HTTPException(404, "no such job")
  if not await run_in_threadpool(_may_act, data, s["community"]):
    raise HTTPException(403, "not an admin of community %r" % s["community"])
  return s


async def _job_approver(data, request, jid):
  """Job *jid* when the caller may approve it: a pipeline's job whoever changes the
  pipeline (_chain_editor), a community's its admin (_job_admin); 403 or 404 otherwise."""
  j = await run_in_threadpool(_read, jobs.get, jid)
  if j and j["chain_id"]:
    await _chain_editor(request, j["chain_id"])
    return j
  return await _job_admin(data, jid)


async def _job_write(fn, *args):
  """*fn(conn, *args)*'s job as the API shows it (None: there is none); a delete's
  True or False as it is."""
  tz = _tz()

  def write():
    with _open() as conn:
      s = fn(conn, *args)
      return s if s is None or isinstance(s, bool) else _job_out(conn, s, True, tz, db.now_ms())
  try:
    return await run_in_threadpool(write)
  except jobs.Invalid as e:
    raise HTTPException(400, str(e))
  except jobs.Conflict as e:
    raise HTTPException(409, str(e))
  except sqlite3.IntegrityError:                 # the same name, by a change just before
    raise HTTPException(409, "the community has a job of that name already")


async def _certify_groups(data, s):
  """403 unless the caller administers every group the job certifies for."""
  if s["certify"] and not await run_in_threadpool(_admin_of_all, data, s["certify_groups"]):
    raise HTTPException(403, "not an admin of every group it certifies for: %s"
                        % ", ".join(s["certify_groups"]))


@router.post("/ops/jobs/{jid}/run")
async def run_job(jid: int, request: Request):
  """Run now (or Publish now), by an admin of its community: the builds take the queue's turn."""
  data = await _caller(request)
  old = await _job_admin(data, jid)
  p = await _body(request)
  plats, cells, publish = p.get("platforms") or [], p.get("cells") or [], p.get("publish", False)
  if not all(isinstance(x, list) and all(isinstance(y, str) for y in x) for x in (plats, cells)):
    raise HTTPException(400, "platforms, cells: lists of the job's platforms and cells")
  if not isinstance(publish, bool):
    raise HTTPException(400, "publish: true or false")
  _queue_on()
  tz, m = _tz(), _m()
  refs = m.settings.forge_refs
  ref = "main" if "main" in refs else sorted(refs)[0]
  try:
    cfg = await run_in_threadpool(lambda: nightlies.config(kinds.Deps(m.settings).reader(),
                                                           old["community_dir"], ref))
  except nightlies.Unbuildable as e:
    raise HTTPException(409, str(e))
  except Exception as e:
    raise HTTPException(503, "the console's configuration cannot be read: %s" % e)

  def write():
    with _open() as conn:
      with db.transaction(conn):
        return nightlies.run_now(conn, jid, plats, cfg, ref, tz, data["user"], cells=cells,
                                 publish=publish)
  try:
    states = await run_in_threadpool(write)
  except jobs.Invalid as e:
    raise HTTPException(400, str(e))
  if states is None:
    raise HTTPException(404, "no such job")
  audit.record("job_published" if publish else "job_run", user=data["user"],
               community=old["community"], job=jid, cells=sorted(states))
  return {"runs": states}


@router.get("/ops/nightlies")
async def nightly_matrix(request: Request, community: str = "", nights: int = 7):
  """The nightly matrix (see _reads): a row per job, a cell per platform and night."""
  data = await _caller(request)
  mine, _ = _reads(await _scope(data), community)
  tz = _tz()
  out = await run_in_threadpool(_read, nightlies.matrix, mine, max(1, min(int(nights), 31)), tz)
  return JSONResponse(dict(out, time_zone=tz.key), headers={"Cache-Control": "no-store"})


def _when_out(conn, w, now, tz, on=True):
  """A schedule as the API shows it: its next time (*on*: its job runs), or the heads it follows."""
  out = {k: v for k, v in w.items() if k != "deleted_ms"}
  if w["kind"] == "ci":
    out["watching"] = watches.heads(conn, w["id"], "schedule")
  else:
    out["next_run_ms"] = schedules.next_ms(w, now, tz) if on and w["enabled"] else None
  return out


def _job_out(conn, j, admin, tz, now):
  """A job as the API shows it: what is built, its schedules, and for admins the
  approval in force."""
  out = {k: v for k, v in j.items() if k != "deleted_ms"}
  out["schedules"] = [_when_out(conn, w, now, tz, j["enabled"]) for w in schedules.of_job(conn, j["id"])]
  if admin and (j["certify"] or j["publish"]):
    out["approval"] = approvals.standing_in_force(conn, jobs.subject(j["id"]), j["content_sha256"])
  if j["chain_id"]:
    out["template"] = jobs.template(conn, j)
  return out


@router.get("/ops/jobs")
async def list_jobs(request: Request, community: str = ""):
  """The communities' jobs (see _reads), each with its schedules, their next times
  in the instance's time zone."""
  data = await _caller(request)
  mine, admin = _reads(await _scope(data), community)
  tz = _tz()

  def read():
    with _open() as conn:
      now = db.now_ms()
      return [_job_out(conn, j, admin, tz, now) for j in jobs.listing(conn, mine)]
  return JSONResponse({"time_zone": tz.key, "jobs": await run_in_threadpool(read)},
                      headers={"Cache-Control": "no-store"})


@router.post("/ops/jobs")
async def create_job(request: Request):
  """A community's new job, by an admin of it: what is built, no schedule yet."""
  data = await _caller(request)
  p = await _body(request)
  community = str((p.get("community") if isinstance(p, dict) else "") or "").strip().lower()
  if not community or not await run_in_threadpool(_may_act, data, community):
    raise HTTPException(403, "not an admin of community %r" % community)
  try:
    directory = await run_in_threadpool(_community_dir, community)
  except LookupError as e:
    raise HTTPException(400, str(e))
  except Exception as e:                                         # GitLab: not now
    raise HTTPException(502, "the console project cannot be read: %s" % failures.redact(str(e))[:200])
  try:
    j = jobs.check_job(p, directory)
  except jobs.Invalid as e:
    raise HTTPException(400, str(e))
  await _certify_groups(data, j)
  out = await _job_write(jobs.create, j, data["user"])
  audit.record("job_created", user=data["user"], community=community, job=out["id"])
  return out


@router.put("/ops/jobs/{jid}")
async def update_job(jid: int, request: Request):
  """What a job builds, at the *revision* it was read; its schedules stay."""
  data = await _caller(request)
  old = await _job_admin(data, jid)
  p = await _body(request)
  try:
    j = jobs.check_job(p, old["community_dir"])
  except jobs.Invalid as e:
    raise HTTPException(400, str(e))
  await _certify_groups(data, j)
  out = await _job_write(jobs.update, jid, j, data["user"], p.get("revision"))
  if out is None:
    raise HTTPException(404, "no such job")
  audit.record("job_updated", user=data["user"], community=old["community"], job=jid)
  return out


@router.delete("/ops/jobs/{jid}")
async def delete_job(jid: int, request: Request):
  data = await _caller(request)
  old = await _job_admin(data, jid)
  if not await _job_write(jobs.delete, jid, data["user"]):
    raise HTTPException(404, "no such job")
  audit.record("job_deleted", user=data["user"], community=old["community"], job=jid)
  return {"deleted": jid}


@router.post("/ops/jobs/{jid}/pause")
@router.post("/ops/jobs/{jid}/resume")
async def pause_job(jid: int, request: Request):
  """Pause or resume all of a job's schedules."""
  data = await _caller(request)
  old = await _job_admin(data, jid)
  resume = request.url.path.endswith("/resume")
  out = await _job_write(jobs.set_enabled, jid, resume, data["user"])
  if out is None:
    raise HTTPException(404, "no such job")
  if out["enabled"] != old["enabled"]:
    audit.record("job_" + ("resumed" if resume else "paused"), user=data["user"], community=old["community"], job=jid)
  return out


async def _when_write(job, fn, *args):
  """*fn(conn, *args)*'s schedule of *job* as the API shows it, Invalid as 400; None or False: 404."""
  tz = _tz()

  def write():
    with _open() as conn:
      w = fn(conn, *args)
      return w if w is None or isinstance(w, bool) else _when_out(conn, w, db.now_ms(), tz, job["enabled"])
  try:
    out = await run_in_threadpool(write)
  except jobs.Invalid as e:
    raise HTTPException(400, str(e))
  if out is None or out is False:
    raise HTTPException(404, "no such schedule")
  return out


@router.post("/ops/jobs/{jid}/schedules")
async def add_job_schedule(jid: int, request: Request):
  """A job's new schedule {kind: nightly|ci|publish, days, time, watch, enabled}."""
  data = await _caller(request)
  old = await _job_admin(data, jid)
  try:
    w = schedules.check(await _body(request))
  except jobs.Invalid as e:
    raise HTTPException(400, str(e))
  out = await _when_write(old, jobs.add_schedule, jid, w, data["user"])
  audit.record("schedule_added", user=data["user"], community=old["community"], job=jid, schedule=out["id"])
  return out


@router.put("/ops/jobs/{jid}/schedules/{sid}")
async def change_job_schedule(jid: int, sid: int, request: Request):
  """A job's schedule changed: the fields the body leaves out stay as they are."""
  data = await _caller(request)
  old = await _job_admin(data, jid)
  out = await _when_write(old, jobs.change_schedule, jid, sid, await _body(request), data["user"])
  audit.record("schedule_changed", user=data["user"], community=old["community"], job=jid, schedule=sid)
  return out


@router.delete("/ops/jobs/{jid}/schedules/{sid}")
async def remove_job_schedule(jid: int, sid: int, request: Request):
  data = await _caller(request)
  old = await _job_admin(data, jid)
  await _when_write(old, jobs.remove_schedule, jid, sid, data["user"])
  audit.record("schedule_removed", user=data["user"], community=old["community"], job=jid, schedule=sid)
  return {"deleted": sid}


# --- chains -----------------------------------------------------------------------

def _goals_out(conn, j, v):
  """{goal: what a release of it builds of workflow job *j*}, for the goals of version *v*
  (its latest) that change it: its set, content hash and the approval in force for that
  (what the console approves); none for a job that neither certifies nor publishes."""
  if not (j["certify"] or j["publish"]):
    return {}
  out = {}
  for g in sorted(v["goals"]):
    r = chain_runs.released_as(conn, j, g, v)
    if r is None:
      out[g] = {"error": "its steps build it with other variables of this goal"}
    elif r["content_sha256"] != j["content_sha256"]:
      out[g] = {"set": r["set"], "content_sha256": r["content_sha256"],
                "approval": approvals.standing_in_force(conn, jobs.subject(j["id"]), r["content_sha256"])}
  return out


def _chain_out(conn, ch, tz, now):
  """A chain as the API shows it: also the communities it acts for, its schedules (and
  the next of their times), its running run and its last run."""
  out = {k: v for k, v in ch.items() if k != "deleted_ms"}
  whens = [_when_out(conn, w, now, tz) for w in schedules.of_chain(conn, ch["id"])]
  out.update(for_communities=chains.communities(conn, ch["latest"]["steps"]), schedules=whens,
             next_run_ms=min((w["next_run_ms"] for w in whens if w.get("next_run_ms")), default=None),
             running=chain_runs.running(conn, ch["id"]),
             last_run=next(iter(chain_runs.listing(conn, ch["id"], 1)), None))
  return out


def _chain_rights(data, conn, ch, resolved):
  """(reads, changes, only): whether the caller reads chain *ch* (an overall admin, or an
  admin of a community whose job it builds) and changes it (an overall admin, or an admin
  of the one community all its jobs are of: *only*, None for an overall admin)."""
  if authz.admin_groups(data["user"], resolved)[0]:
    return True, True, None
  mine = set(chains.owners(conn, ch["id"])) | set(chains.communities(conn, ch["latest"]["steps"]))
  admin = any(authz.is_admin_for(data["user"], c, resolved) for c in mine)
  return admin, admin and len(mine) == 1, next(iter(mine)) if len(mine) == 1 else None


async def _chain_access(request, cid, change):
  """(the caller, *only*: _chain_rights) when it reads (*change* 0) or changes (1) chain *cid*."""
  data = await _caller(request)

  def read():
    with _open() as conn:
      ch = chains.get(conn, cid)
      return ch and _chain_rights(data, conn, ch, _policy(data))
  rights = await run_in_threadpool(read)
  if rights is None:
    raise HTTPException(404, "no such workflow")
  if not rights[change]:
    raise HTTPException(403, "%s may not %s this workflow%s" % (
        data["user"], "change" if change else "read",
        ": it builds other communities' jobs, an overall admin changes it" if rights[0] else ""))
  return data, rights[2]


def _only_its(only, job):
  """403 when a community's admin (*only*, _chain_access) would change *job* of another."""
  if only is not None and job["community"] != only:
    raise HTTPException(403, "a job of %s: an overall admin changes it" % job["community"])


async def _chain_reader(request, cid):
  """The caller, if it reads pipeline *cid* (_chain_rights); 403 or 404 otherwise."""
  return (await _chain_access(request, cid, 0))[0]


async def _chain_editor(request, cid):
  """The caller, if it changes pipeline *cid* (_chain_rights); 403 or 404 otherwise."""
  return (await _chain_access(request, cid, 1))[0]


def _shown(fn, tz):
  """*fn* returning the chain as the API shows it (None as it is)."""
  def call(conn, *args):
    ch = fn(conn, *args)
    return ch and _chain_out(conn, ch, tz, db.now_ms())
  return call


async def _chain_call(fn, *args, **kw):
  """*fn(conn, *args)*, its refusals as HTTP errors; None or False: 404."""
  try:
    out = await run_in_threadpool(_read, fn, *args, **kw)
  except (chains.Busy, chains.Conflict) as e:
    raise HTTPException(409, str(e))
  except (chains.Invalid, jobs.Invalid) as e:      # jobs': a copy's name taken
    raise HTTPException(400, str(e))
  if out is None or out is False:
    raise HTTPException(404, "no such workflow, or nothing of that id in it")
  return out


def _run_of(conn, cid, rid):
  """Run *rid* of chain *cid*, not deleted, or None."""
  run = chain_runs.get(conn, rid) if chains.get(conn, cid) else None
  return run if run and run["chain_id"] == cid else None


async def _release_checked(check):
  """*check(conn, recipes)*'s checked (release_check), the configuration read once;
  409 with why it cannot run as a release, 503 when the configuration cannot be read."""
  m = _m()
  refs = m.settings.forge_refs
  ref, cfgs = "main" if "main" in refs else sorted(refs)[0], {}
  try:
    reader = await run_in_threadpool(kinds.Deps(m.settings).reader)
  except kinds.NotConfigured as e:
    raise HTTPException(503, str(e))
  problems, checked = await _chain_call(lambda conn: check(conn, chain_runs.recipes_reader(reader, ref, cfgs)))
  unread = sorted({str(e) for e in cfgs.values() if isinstance(e, Exception)})
  if unread:
    raise HTTPException(503, "the console's configuration cannot be read: %s"
                        % failures.redact("; ".join(unread))[:500])
  if problems:
    raise HTTPException(409, "cannot run as a release: " + "; ".join(problems))
  return checked


def _goal_of(p, default=""):
  """A run request's goal: a name, '' for none, *default* when not given; 400 otherwise."""
  goal = p.get("goal")
  if goal is None:
    return default
  if not isinstance(goal, str):
    raise HTTPException(400, "goal: a goal's name, or none")
  return goal


def _as_mode(p):
  """A run request's `stage` (the console's word) as `mode`; 400 when both differ."""
  try:
    return schedules.as_mode(p)
  except schedules.Invalid as e:
    raise HTTPException(400, str(e))


def _bool(p, key):
  v = p.get(key, False)
  if not isinstance(v, bool):
    raise HTTPException(400, "%s: true or false" % key)
  return v


@router.get("/ops/chains")
async def list_chains(request: Request, community: str = ""):
  """Every chain (an overall admin), or those building *community*'s jobs (its admins
  too), each with whether the caller changes it (`may_change`)."""
  data = await _caller(request)
  c, tz = community.strip().lower(), _tz()

  def read():
    resolved = _policy(data)
    if not authz.admin_groups(data["user"], resolved)[0] and not (c and authz.is_admin_for(data["user"], c, resolved)):
      return None
    with _open() as conn:
      now, out = db.now_ms(), []
      for ch in chains.listing(conn):
        if c and c not in set(chains.owners(conn, ch["id"])) | set(chains.communities(conn, ch["latest"]["steps"])):
          continue
        out.append(dict(_chain_out(conn, ch, tz, now), may_change=_chain_rights(data, conn, ch, resolved)[1]))
      return out
  out = await run_in_threadpool(read)
  if out is None:
    raise HTTPException(403, "%s is not an admin of %s" % (data["user"], c or "every community"))
  return JSONResponse({"time_zone": tz.key, "chains": out}, headers={"Cache-Control": "no-store"})


async def _community_maker(data, ids):
  """403 unless the caller is an overall admin, or an admin of the one community whose
  jobs *ids* are: a community's admin makes pipelines of its own jobs only."""
  def ok():
    resolved = _policy(data)
    if authz.admin_groups(data["user"], resolved)[0]:
      return True
    with _open() as conn:
      found = {j["community"] for j in (jobs.get(conn, i) for i in ids
                                        if isinstance(i, int) and not isinstance(i, bool) and 0 < i < 2 ** 63) if j}
    return len(found) == 1 and authz.is_admin_for(data["user"], found.pop(), resolved)
  if not await run_in_threadpool(ok):
    raise HTTPException(403, "%s may not: a community's admin makes workflows of that community's jobs only"
                        % data["user"])


@router.post("/ops/chains")
async def create_chain(request: Request):
  data = await _caller(request)
  p = await _body(request)
  steps = p.get("steps") if isinstance(p.get("steps"), list) else []
  await _community_maker(data, [st.get("job") for st in steps if isinstance(st, dict)])
  out = await _chain_call(_shown(chains.create, _tz()), p.get("name"), p.get("steps"), data["user"], p.get("goals"))
  audit.record("chain_created", user=data["user"], chain=out["id"])
  return out


@router.get("/ops/chains/{cid}")
async def get_chain(cid: int, request: Request):
  data = await _chain_reader(request, cid)
  tz = _tz()

  def read(conn):
    ch, now = chains.get(conn, cid), db.now_ms()
    return ch and dict(_chain_out(conn, ch, tz, now), versions=chains.versions(conn, cid),
                       jobs=[dict(_job_out(conn, j, True, tz, now), goals=_goals_out(conn, j, ch["latest"]))
                             for j in jobs.of_chain(conn, cid)],
                       may_change=_chain_rights(data, conn, ch, _policy(data))[1])
  return JSONResponse(await _chain_call(read), headers={"Cache-Control": "no-store"})


@router.get("/ops/chains/{cid}/versions/{n}")
async def get_chain_version(cid: int, n: int, request: Request):
  await _chain_reader(request, cid)
  return await _chain_call(lambda conn: chains.get(conn, cid) and chains.version(conn, cid, n))


@router.put("/ops/chains/{cid}")
async def save_chain(cid: int, request: Request):
  data, only = await _chain_access(request, cid, 1)
  p = await _body(request)
  out = await _chain_call(_shown(chains.save, _tz()), cid, p.get("steps"), data["user"], p.get("based_on"), only,
                          p.get("goals"))
  audit.record("chain_saved", user=data["user"], chain=cid, version=out["latest"]["version"])
  return out


@router.delete("/ops/chains/{cid}")
async def delete_chain(cid: int, request: Request):
  data, only = await _chain_access(request, cid, 1)
  await _chain_call(chains.delete, cid, data["user"], only)
  audit.record("chain_deleted", user=data["user"], chain=cid)
  return {"deleted": cid}


def _chain_job_out(fn, tz, *args):
  """*fn(conn, *args)*'s job of a chain as the API shows it (None as it is)."""
  def call(conn):
    j = fn(conn, *args)
    return j and _job_out(conn, j, True, tz, db.now_ms())
  return call


def _chain_when_out(fn, tz, *args):
  """*fn(conn, *args)*'s schedule of a chain as the API shows it (None as it is)."""
  def call(conn):
    w = fn(conn, *args)
    return w and _when_out(conn, w, db.now_ms(), tz)
  return call


async def _chain_job(cid, jid):
  """Job *jid* of chain *cid*, or 404."""
  j = await run_in_threadpool(_read, jobs.get, jid)
  if j is None or j["chain_id"] != cid:
    raise HTTPException(404, "no such job of this workflow")
  return j


@router.post("/ops/chains/{cid}/jobs")
async def copy_chain_job(cid: int, request: Request):
  """{from: a community's job}: copied as the chain's own (jobs.copy)."""
  data, only = await _chain_access(request, cid, 1)
  p = await _body(request)
  src = p.get("from") if isinstance(p, dict) else None
  if isinstance(src, bool) or not isinstance(src, int) or not 0 < src < 2 ** 63:
    raise HTTPException(400, "from: the id of a community's job")
  if only is not None:                                   # a 403 here; jobs.copy checks it again
    ch = await _chain_call(chains.get, cid)
    await _community_maker(data, [src] + [st["job"] for st in ch["latest"]["steps"]])
  out = await _chain_call(_chain_job_out(jobs.copy, _tz(), cid, src, data["user"], only))
  audit.record("chain_job_copied", user=data["user"], chain=cid, job=out["id"], source=src)
  return out


@router.put("/ops/chains/{cid}/jobs/{jid}")
async def update_chain_job(cid: int, jid: int, request: Request):
  """What the chain's job builds (as PUT /ops/jobs/{id}), at the *revision* it was read."""
  data, only = await _chain_access(request, cid, 1)
  old = await _chain_job(cid, jid)
  _only_its(only, old)
  p = await _body(request)
  try:
    j = jobs.check_job(p, old["community_dir"])
  except jobs.Invalid as e:
    raise HTTPException(400, str(e))
  await _certify_groups(data, j)
  out = await _job_write(jobs.update, jid, j, data["user"], p.get("revision"))
  if out is None:
    raise HTTPException(404, "no such job of this workflow")
  audit.record("chain_job_updated", user=data["user"], chain=cid, job=jid)
  return out


@router.delete("/ops/chains/{cid}/jobs/{jid}")
async def delete_chain_job(cid: int, jid: int, request: Request):
  data, only = await _chain_access(request, cid, 1)
  await _chain_call(chains.delete_job, cid, jid, data["user"], only)
  audit.record("chain_job_deleted", user=data["user"], chain=cid, job=jid)
  return {"deleted": jid}


@router.post("/ops/chains/{cid}/jobs/{jid}/take")
@router.post("/ops/chains/{cid}/jobs/{jid}/keep")
async def answer_chain_job_template(cid: int, jid: int, request: Request):
  """The job it was copied from changed: take its changes, or keep this one as it is."""
  data, only = await _chain_access(request, cid, 1)
  _only_its(only, await _chain_job(cid, jid))
  take = request.url.path.endswith("/take")
  try:
    out = await run_in_threadpool(_read, _chain_job_out(jobs.take if take else jobs.keep, _tz(), jid, data["user"]))
  except jobs.Invalid as e:
    raise HTTPException(400, str(e))
  if out is None:
    raise HTTPException(409, "the job it was copied from is as it was: nothing to take or keep")
  audit.record("chain_job_" + ("taken" if take else "kept"), user=data["user"], chain=cid, job=jid)
  return out


@router.post("/ops/chains/{cid}/schedules")
async def add_chain_schedule(cid: int, request: Request):
  """A chain's new schedule {kind: nightly|ci, days, time, watch, mode (or stage):
  development|test|release, enabled}:
  its runs start as by the caller."""
  data, only = await _chain_access(request, cid, 1)
  try:
    w = schedules.check(await _body(request), "chain")
  except jobs.Invalid as e:
    raise HTTPException(400, str(e))
  out = await _chain_call(_chain_when_out(chains.add_schedule, _tz(), cid, w, data["user"], only))
  audit.record("chain_schedule_added", user=data["user"], chain=cid, schedule=out["id"])
  return out


@router.put("/ops/chains/{cid}/schedules/{sid}")
async def change_chain_schedule(cid: int, sid: int, request: Request):
  """A pipeline's schedule changed: the fields the body leaves out stay as they are."""
  data, only = await _chain_access(request, cid, 1)
  out = await _chain_call(_chain_when_out(chains.change_schedule, _tz(), cid, sid, await _body(request),
                                          data["user"], only))
  audit.record("chain_schedule_changed", user=data["user"], chain=cid, schedule=sid)
  return out


@router.delete("/ops/chains/{cid}/schedules/{sid}")
async def remove_chain_schedule(cid: int, sid: int, request: Request):
  data, only = await _chain_access(request, cid, 1)
  await _chain_call(chains.remove_schedule, cid, sid, data["user"], only)
  audit.record("chain_schedule_removed", user=data["user"], chain=cid, schedule=sid)
  return {"deleted": sid}


@router.get("/ops/chains/{cid}/runs")
async def list_chain_runs(cid: int, request: Request, limit: int = 50):
  await _chain_reader(request, cid)
  runs = await _chain_call(lambda conn: chains.get(conn, cid) and chain_runs.listing(conn, cid, limit))
  return JSONResponse({"runs": runs}, headers={"Cache-Control": "no-store"})


@router.get("/ops/chains/{cid}/activity")
async def chain_activity(cid: int, request: Request, since: int = 0, until: int = 0):
  """What ran on the workflow's build hosts from *since* to *until* (ms; the last day by
  default, at most 7 days): chain_runs.host_activity, other builds named to overall admins."""
  data = await _chain_reader(request, cid)
  now = db.now_ms()
  until = until or now
  since = since or until - 24 * 3600 * 1000
  if not 0 < since < until or until - since > chain_runs.MAX_ACTIVITY_MS:
    raise HTTPException(400, "since, until: a period of at most 7 days")
  details = await run_in_threadpool(lambda: authz.admin_groups(data["user"], _policy(data))[0])
  out = await _chain_call(lambda conn: chains.get(conn, cid) and dict(
      chain_runs.host_activity(conn, cid, since, until, now, details), since=since, until=until, now=now))
  return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.post("/ops/chains/{cid}/runs")
async def start_chain_run(cid: int, request: Request):
  """Run the latest version now: a release is checked (approvals, tags) and that
  version started here, on what the check saw; its builds go after the nightlies."""
  data, only = await _chain_access(request, cid, 1)
  p = _as_mode(await _body(request))
  mode, overwrite = p.get("mode", "development"), _bool(p, "overwrite")
  _queue_on()
  version, checked = (await _chain_call(chains.get, cid))["latest"]["version"], None
  if mode == "release":
    checked = await _release_checked(lambda conn, recipes: chain_runs.release_check(
        conn, cid, recipes, overwrite, version=version, goal=_goal_of(p)))
  run = await _chain_call(chain_runs.start, cid, data["user"], mode=mode, overwrite=overwrite, checked=checked,
                          version=version, only=only, goal=_goal_of(p))
  audit.record("chain_run_started", user=data["user"], chain=cid, run=run["id"], mode=mode, goal=run["goal"])
  return run


@router.get("/ops/chains/{cid}/runs/{rid}")
async def get_chain_run(cid: int, rid: int, request: Request):
  await _chain_reader(request, cid)
  return JSONResponse(await _chain_call(_run_of, cid, rid), headers={"Cache-Control": "no-store"})


@router.post("/ops/chains/{cid}/runs/{rid}/rerun")
async def rerun_chain_run(cid: int, rid: int, request: Request):
  """Run again the version a run ran, in its stage or the one given (overwrite: a release
  replaces)."""
  data, only = await _chain_access(request, cid, 1)
  p = _as_mode(await _body(request))
  overwrite = _bool(p, "overwrite")
  _queue_on()
  old, checked = await _chain_call(_run_of, cid, rid), None
  mode = p.get("mode") or old["mode"]
  if mode == "release":
    goal = _goal_of(p, old["goal"])
    checked = await _release_checked(lambda conn, recipes: chain_runs.release_check(
        conn, cid, recipes, overwrite, version=old["version"], goal=goal))
  run = await _chain_call(chain_runs.rerun, rid, data["user"], overwrite=overwrite, checked=checked, mode=mode,
                          goal=_goal_of(p, None), only=only)
  audit.record("chain_run_started", user=data["user"], chain=cid, run=run["id"], rerun_of=rid, mode=mode,
               goal=run["goal"])
  return run


@router.post("/ops/chains/{cid}/runs/{rid}/retry")
async def retry_chain_run(cid: int, rid: int, request: Request):
  """Run a run's failed lanes again: on *cells* (all when not given), every step that
  failed, was not run or was stopped."""
  data, only = await _chain_access(request, cid, 1)
  p = await _body(request)
  cells = p.get("cells")
  _queue_on()
  old, checked = await _chain_call(_run_of, cid, rid), None
  if old["mode"] == "release":
    checked = await _release_checked(lambda conn, recipes: chain_runs.retry_check(conn, rid, recipes, cells))
  run = await _chain_call(chain_runs.retry, rid, data["user"], cells=cells, checked=checked, only=only)
  audit.record("chain_run_retried", user=data["user"], chain=cid, run=rid)
  return run


@router.post("/ops/chains/{cid}/runs/{rid}/stop")
async def stop_chain_run(cid: int, rid: int, request: Request):
  """Stop a running run: its waiting cells stop and its queued builds leave the queue; its
  running builds go on, their pipelines listed (the console cancels them, when asked, one by
  one as any pipeline: the caller must be an admin of each one's community)."""
  data, only = await _chain_access(request, cid, 1)
  await _chain_call(_run_of, cid, rid)
  out = await _chain_call(chain_runs.stop, rid, data["user"], only=only)
  audit.record("chain_run_stopped", user=data["user"], chain=cid, run=rid)
  return out


@router.post("/ops/chains/{cid}/runs/{rid}/mode")
async def change_chain_run_mode(cid: int, rid: int, request: Request):
  """Change a running run's mode: its waiting cells fire in it (a release is checked
  first, on them: approvals, tags); those fired keep theirs."""
  data, only = await _chain_access(request, cid, 1)
  p = _as_mode(await _body(request))
  mode, overwrite = p.get("mode"), _bool(p, "overwrite")
  if (await _chain_call(_run_of, cid, rid))["state"] != "running":
    raise HTTPException(400, "the run has finished: start a new one")
  checked = None
  if mode == "release":
    checked = await _release_checked(lambda conn, recipes: chain_runs.mode_check(conn, rid, recipes, overwrite))
  run = await _chain_call(chain_runs.change_mode, rid, data["user"], mode, overwrite=overwrite, checked=checked,
                          only=only)
  audit.record("chain_run_mode_changed", user=data["user"], chain=cid, run=rid, mode=mode)
  return run


@router.post("/approvals/standing/request")
async def standing_request(request: Request):
  """A community admin approves a schedule's builds for certification without a
  person each time: bound to the schedule file's content (sha256) and its groups,
  for *runs* runs or *days* days (at most 30), whichever ends first. Step 1:
  a passkey challenge over exactly that."""
  data = await _caller(request)
  m = _m()
  if not m.settings.webauthn_configured():
    raise HTTPException(503, "WebAuthn is not configured")
  if not m.settings.orch_db:
    raise HTTPException(503, "orchestrator not configured (BITS_ORCH_DB)")
  payload = await _body(request)
  try:
    schedule = str(payload["schedule"])
    sha = str(payload["sha256"]).lower()
    groups = sorted(set(payload["groups"]))
    runs = payload["runs"]
    days = payload["days"]
    if not _SCHEDULE_RE.fullmatch(schedule) or ".." in schedule or not _HEX64.fullmatch(sha) \
            or not groups or not all(isinstance(g, str) and _GROUP_RE.fullmatch(g) for g in groups) \
            or not isinstance(runs, int) or isinstance(runs, bool) \
            or not 1 <= runs <= approvals.STANDING_MAX_RUNS \
            or not isinstance(days, (int, float)) or isinstance(days, bool) \
            or not 0 < days <= approvals.STANDING_MAX_DAYS:
      raise ValueError
  except (KeyError, TypeError, ValueError):
    raise HTTPException(400, "expected {schedule, sha256, groups[], runs (1-%d), days (<= %d)}"
                        % (approvals.STANDING_MAX_RUNS, approvals.STANDING_MAX_DAYS))
  if not await run_in_threadpool(_admin_of_all, data, groups):
    audit.record("standing_denied", user=data["user"], groups=groups, schedule=schedule,
                 principal="human")
    raise HTTPException(403, "%s is not an admin for all of: %s"
                        % (data["user"], ", ".join(groups)))
  if schedule.startswith(("schedule:", "job:")):
    # A job that certifies or publishes to the final destination: as it is now, for
    # the groups it certifies (and publishes) for, by its community's admin (a
    # pipeline's: by whoever changes the pipeline, _chain_editor).
    s = await _job_approver(data, request, int(schedule.split(":")[1]))
    schedule = jobs.subject(s["id"])                 # schedule:<id>: a client from before jobs
    goal = payload.get("goal") or ""
    if goal:                                         # a workflow job as its goal's release builds it
      if not isinstance(goal, str):
        raise HTTPException(400, "goal: a goal's name")
      s = await _chain_call(lambda conn: chain_runs.released_as(conn, s, goal) or False)
    if not (s["certify"] or s["publish"]) or sha != s["content_sha256"] or groups != s["certify_groups"]:
      raise HTTPException(409, "the job neither certifies nor publishes, or no longer has this"
                               " content (sha256) or these groups: reload it")
  creds = m.credstore.get(data["user"])
  if not creds:
    raise HTTPException(400, "no passkey enrolled; enrol first")

  # The passkey signs exactly this binding (plus a fresh nonce); the record keeps
  # both, so the approval can be checked again later (approvals.verify_binding).
  nonce = secrets.token_bytes(16)
  challenge = approvals.bound_challenge(
      approvals.standing_binding(schedule, sha, groups, runs, days), nonce)
  req_id = secrets.token_urlsafe(24)
  _standing_pending.put(req_id, {"user": data["user"], "schedule": schedule, "sha256": sha,
                                 "groups": groups, "runs": runs, "days": days,
                                 "challenge": challenge, "nonce": nonce})
  options = json.loads(m.webauthn_rp.authentication_options(m.settings, challenge, creds))
  return {"request_id": req_id, "schedule": schedule, "sha256": sha, "groups": groups,
          "runs": runs, "days": days, "publicKey": options}


@router.post("/approvals/standing/approve")
async def standing_approve(request: Request):
  data = await _caller(request)
  m = _m()
  payload = await _body(request)
  req_id, assertion = payload.get("request_id"), payload.get("assertion")
  if not isinstance(req_id, str) or not isinstance(assertion, dict):
    raise HTTPException(400, "expected {request_id, assertion}")
  req = _standing_pending.get(req_id)
  if not req:
    raise HTTPException(400, "unknown or expired request")
  if req["user"] != data["user"]:
    raise HTTPException(403, "the request belongs to another user")
  _standing_pending._store.pop(req_id, None)         # single use, before any await
  if not await run_in_threadpool(_admin_of_all, data, req["groups"]):
    raise HTTPException(403, "%s is no longer an admin for all of: %s"
                        % (data["user"], ", ".join(req["groups"])))
  if req["schedule"].startswith("job:"):             # still who may approve it
    await _job_approver(data, request, int(req["schedule"][4:]))
  cred_id = assertion.get("rawId") or assertion.get("id")
  cred = next((c for c in m.credstore.get(data["user"]) if c["id"] == cred_id), None)
  if not cred:
    raise HTTPException(400, "unknown credential")
  try:
    count = await run_in_threadpool(m.webauthn_rp.verify_authentication, m.settings,
                                    json.dumps(assertion), req["challenge"], cred)
  except Exception:
    audit.record("standing_denied", user=data["user"], groups=req["groups"],
                 schedule=req["schedule"], reason="approval_failed", principal="human")
    raise HTTPException(403, "approval verification failed")
  m.credstore.update_sign_count(data["user"], cred_id, count)

  def write():
    with _open() as conn:
      return approvals.grant_standing(conn, req["schedule"], req["sha256"], req["groups"],
                                      data["user"], req["runs"], req["days"], assertion,
                                      req["nonce"])
  aid = await run_in_threadpool(write)
  if aid is None:
    raise HTTPException(409, "this job (as it is now) already has a standing approval")
  audit.record("standing_approved", user=data["user"], groups=req["groups"], approval=aid,
               schedule=req["schedule"], sha256=req["sha256"], runs=req["runs"],
               days=req["days"], principal="human")
  return {"status": "approved", "approval": aid}


@router.get("/approvals")
async def list_approvals(request: Request, kind: str = "", include_all: int = Query(0, alias="all"),
                         limit: int = 200):
  """Approvals any of whose groups the caller administers, or that they gave
  (every one, for an overall admin); active ones unless all=1."""
  data = await _caller(request)
  if kind and kind not in ("preapproval", "standing"):
    raise HTTPException(400, "unknown kind")
  mine = await _scope(data)

  def read():
    with _open() as conn:
      rows = approvals.listing(conn, kind=kind or None, active_only=not include_all,
                               limit=limit, communities=mine, user=data["user"])
    return [approvals.public(r) for r in rows]
  return JSONResponse({"approvals": await run_in_threadpool(read)},
                      headers={"Cache-Control": "no-store"})


@router.post("/approvals/{approval_id}/revoke")
async def revoke_approval(approval_id: int, request: Request):
  """Revoke an approval at once. No passkey: it only takes authority away. The
  caller must administer every one of its groups."""
  data = await _caller(request)

  def read():
    with _open() as conn:
      return approvals.get(conn, approval_id)
  r = await run_in_threadpool(read)
  if r is None:
    raise HTTPException(404, "no such approval")
  groups = json.loads(r["groups"])

  # Its approver, an admin of every one of its groups, or an overall admin. A
  # pre-approval declared with no groups is for its approver and overall admins
  # only (all([]) would let anyone).
  overall = (await _scope(data)) is None
  allowed = overall or r["approver"] == data["user"] or (
      groups and await run_in_threadpool(_admin_of_all, data, groups))
  if not allowed:
    raise HTTPException(403, "not authorized to revoke approval %d" % approval_id)

  def write():
    with _open() as conn:
      return approvals.revoke(conn, approval_id, data["user"])
  if not await run_in_threadpool(write):
    raise HTTPException(409, "already revoked")
  audit.record("approval_revoked", user=data["user"], approval=approval_id, kind=r["kind"],
               subject=r["subject"], principal="human")
  return {"status": "revoked", "approval": approval_id}
