# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""bits-console backend — relying party and the ONLY client of the security-proxy.

Humans are identified by the GitLab bearer token their browser already holds (the
bits-console SPA obtains it via OAuth PKCE); this backend verifies it against
GitLab rather than running its own OAuth/session. CI uses a GitLab ID token. The
frontend is a separate origin (GitLab Pages), allowed via CORS.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.concurrency import run_in_threadpool

from . import (audit, auth_oidc, authz, build_args, catalog, config, credentials, credproxy,
               forge_ops, identity, session, signproxy, store_admin, store_series, store_token, store_where,
               webauthn_rp)
from fastapi.responses import RedirectResponse
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url

from .orch import approvals as orch_approvals
from .orch import events as orch_events
from .orch import read_tokens as orch_read_tokens

try:  # bits_helpers is provided by the surrounding bits repo (on PYTHONPATH).
    from bits_helpers import trust
    _BITS_HELPERS = True
except Exception:  # pragma: no cover - environment check only
    trust = None
    _BITS_HELPERS = False

settings = config.Settings()
credstore = credentials.CredentialStore(settings.credentials_path)
cli_signs = session.CliSignStore()
# Approved pre-approvals live in the orchestrator database when BITS_ORCH_DB is
# set (they survive a restart; grants and uses are audit events), else in memory.
preapprovals = orch_approvals.Preapprovals(lambda: settings)
cli_preapprovals = session.CliSignStore(max_entries=32)   # pending CLI pre-approvals
cli_store_tokens = session.CliSignStore(max_entries=32)   # pending `bits login`s
stepups = session.CliSignStore(ttl_seconds=120, max_entries=128)     # step-ups waiting for the passkey
stepup_grants = session.CliSignStore(ttl_seconds=120, max_entries=128)   # ... answered: one request each
enroll_grants = session.EnrollmentGrantStore()
reg_challenges = session.RegChallengeStore()
oidc_states = session.OidcStateStore()
sessions = session.SessionStore(ttl_seconds=settings.session_ttl)
catalog_cache = catalog.CatalogCache(token=settings.github_token, owners=settings.catalog_owners,
                                     github=(lambda: credproxy.github(settings))
                                     if settings.cred_proxy_agent_socket else None,
                                     ttl=settings.catalog_ttl)

app = FastAPI(title="bits-console backend", version="0.1.0")

from .orch import api as orch_api   # noqa: E402  (the orchestrator's routes)
from .orch import chat as orch_chat  # noqa: E402  (the help chat's)
from .orch import reconcile as orch_reconcile  # noqa: E402
app.include_router(orch_api.router)
app.include_router(orch_chat.router)


_unavailable_logged = [0.0]


@app.exception_handler(orch_approvals.StoreError)
async def _approvals_unavailable(request: Request, exc):
    """The orchestrator's database (approvals, the audit chain) cannot be read or
    written: fail closed. Logged at most once a minute."""
    if time.time() - _unavailable_logged[0] > 60:
        _unavailable_logged[0] = time.time()
        audit.record("approvals_unavailable", error=str(exc)[:200])
    return JSONResponse({"detail": "the orchestrator's database (approvals, audit chain) is "
                                   "unavailable: %s" % str(exc)[:200]}, status_code=503)


async def _pa(fn, *args, **kw):
    """Call a pre-approval store operation: off the event loop when it is the
    database (SQLite may wait for the worker's write lock), inline when it is the
    in-memory store (whose atomicity relies on running on the loop)."""
    if getattr(preapprovals, "uses_db", lambda: False)():
        return await run_in_threadpool(fn, *args, **kw)
    return fn(*args, **kw)

_STATIC = os.path.join(os.path.dirname(__file__), "static")


# The backend's own signing of CI and console builds, gone: the orchestrator signs;
# with it the manifests CI's pre-approval check (/preapproval/{build_id}).
RETIRED_SIGN_ROUTES = ("/sign", "/sign/request", "/sign/approve", "/sign/preapproved")


def _signing_retired(path):
    """The retired sign routes, and bits sign's (/sign/cli) once the orchestrator owns
    the set (M8b): the orchestrator is the only signer."""
    return (path in RETIRED_SIGN_ROUTES or path.startswith("/preapproval/")
            or settings.orch_owns_set and path.startswith("/sign/"))


@app.middleware("http")
async def _retired(request: Request, call_next):
    if _signing_retired(request.url.path):
        return JSONResponse({"detail": "signing moved to the orchestrator: certify with a"
                                       " pre-approval, decertify with the decertify action"},
                            status_code=410)
    return await call_next(request)


@app.middleware("http")
async def _cors(request: Request, call_next):
    """Allow the GitLab Pages frontend (a different origin) to call this API. The
    page sends its backend session as the bearer; no cookies are used, so
    credentials are not allowed and the origin is matched exactly."""
    origin = request.headers.get("origin")
    allow = settings.frontend_origin
    ok = bool(origin and allow and origin == allow)
    if request.method == "OPTIONS" and ok:
        resp = Response(status_code=204)
    else:
        resp = await call_next(request)
    # Vary on Origin whether or not this one matched, so a shared cache never
    # serves a CORS/no-CORS response to the wrong origin.
    vary = resp.headers.get("vary")
    if not vary:
        resp.headers["Vary"] = "Origin"
    elif "origin" not in vary.lower():
        resp.headers["Vary"] = vary + ", Origin"
    if ok:
        resp.headers["Access-Control-Allow-Origin"] = allow
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, " + STEPUP_HEADER
        resp.headers["Access-Control-Max-Age"] = "600"
    return resp


# The two pages' own: their scripts are files of this origin, no inline code.
PAGE_HEADERS = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                           "script-src 'self'; connect-src 'self'; form-action 'self'; "
                                           "frame-ancestors 'none'; base-uri 'none'",
                "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
                "X-Frame-Options": "DENY"}


def _page(name):
    media = "application/javascript" if name.endswith(".js") else "text/html"
    return FileResponse(os.path.join(_STATIC, name), media_type=media, headers=PAGE_HEADERS)


@app.get("/")
def index():
    """Dev convenience: serve the bundled approver page. In the split-origin
    deployment the real UI is the bits-console GitLab Pages site and this backend
    is API-only."""
    return _page("index.html")


@app.get("/index.js")
def index_script():
    return _page("index.js")


@app.get("/approve.js")
def approve_script():
    return _page("approve.js")


@app.get("/approve")
def approve_page():
    """The cross-device passkey approve page, served from THIS backend's own origin
    (not the SSO-gated Pages frontend). A phone opens the QR link here and approves
    with a passkey — identity comes from the passkey, so there is no login. Fetches
    to /sign/cli/* are same-origin (no CORS, no bearer)."""
    return _page("approve.html")


@app.get("/gh/{path:path}")
async def gh_proxy(path: str, request: Request):
    """Cached, authenticated passthrough for the console's GitHub package/recipe
    reads (repo trees, tags, branches, blobs). Public data, no bearer: the browser
    would otherwise hit GitHub unauthenticated at 60/hr per IP and run out. Locked
    to GET /repos/<allowed-owner>/... so it is never an open proxy."""
    full = "/" + path
    if not catalog_cache.allowed(full):
        raise HTTPException(status_code=403, detail="path not allowed")
    if request.url.query:
        full += "?" + request.url.query
    status, body, ctype = await run_in_threadpool(catalog_cache.fetch, full)
    return Response(content=body, status_code=status, media_type=ctype)


def _build_payload(payload):
    """(community, ref, name, variables) of a build request {community, ref?,
    name?, variables[]}, or a 400."""
    try:
        community = str(payload["community"]).strip().lower()
        ref = str(payload.get("ref") or "main").strip()
        name = payload.get("name")
        variables = payload.get("variables") or []
        if not community or len(community) > 64 \
                or not all(c.isalnum() or c in "-_." for c in community) \
                or not _valid_ref(ref) or not isinstance(variables, list) \
                or (name is not None and (not isinstance(name, str) or len(name) > 256)):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(400, "expected {community, ref?, name?, variables[]}")
    return community, ref, name, variables


# The variables a build started for a person may carry, and their values if not empty
# (unset, to the CI, which checks them again): a pipeline variable outranks the
# project's, so any other could point the job at other code, prepub, store or backend.
_NAME = r"[A-Za-z0-9._-]{1,128}"
_FLAG = r"true|false"
_REPO = build_args.RECIPE_REPO.pattern
_NO_UP = r"(?!/*\.\.(/|$))(?!.*/\.\.(/|$))"     # no ".." component
BUILD_VALUES = {
    "PACKAGE": r"[A-Za-z0-9._+-]{1,128}", "VERSION": r"[A-Za-z0-9._+~-]{1,128}",
    "PLATFORM": _NAME, "RUNNER_ARCH": _NAME, "RUNNER_GROUP": _NAME,
    "COMMUNITY": r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", "DEFAULTS": build_args.DEFAULTS_CHAIN.pattern,
    "BITS_PRIMARY_RECIPES": _REPO, "BITS_EXTRA_REPOS": "(%s)(;(%s)){0,31};?" % (_REPO, _REPO),
    "CVMFS_INSTALL_DIR": _NO_UP + r"[A-Za-z0-9_][A-Za-z0-9._/+-]{0,255}",    # a subdirectory
    "CERTIFY_MANIFEST": _NO_UP + r"[A-Za-z0-9._/+-]{1,512}", "NIGHTLY_SUFFIX": r" \[[a-z]{1,16}\]",
    "PREPUB_URL_OVERRIDE": r"https?://[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]{0,256})?",
    "PREPUB_PUBLISH_PATH": r"prepub|ingest|ingest-batch|staged", "PREPUB_PREPARE_FANOUT": r"[1-9][0-9]{0,2}",
    **{k: _FLAG for k in ("CVMFS_RELEASE_VIEW", "PUBLISH_CVMFS", "CERTIFY", "REFRESH_IMAGES", "REPUBLISH",
                          "PREPUB_DIRECT_S3", "PREPUB_OBJECT_LIST", "PREPUB_NO_STATS_DB",
                          "PREPUB_NO_PREPARE_LOCK", "PREPUB_PREWARM")}}
_BUILD_VALUE_RES = {k: re.compile(v, re.ASCII) for k, v in BUILD_VALUES.items()}
BUILD_VARIABLES = frozenset(BUILD_VALUES) | {"BITS_BUILD_ARGS", "BITS_RUNNER_TAG"}   # checked below
# What the pipeline no longer reads from a trigger (BITS_STRATUM0_URL: the community's
# config): dropped, as a re-publish of an older build carries them.
RETIRED_VARIABLES = frozenset(("GIT_THROUGH_STORE", "PIP_THROUGH_STORE", "BITS_STRATUM0_URL"))
_RUNNER_TAG = re.compile(r"bits-(build|host)-[A-Za-z0-9._-]{1,100}")


def _checked_build(data, community, ref, variables, op="build"):
    """The variables of a build *data*'s user may start for *community*, with
    BITS_CERTIFIER set to that user; else an HTTPException. Shared by /ops/build
    and the build queue (POST /ops/queue)."""
    # Community isolation (all communities share ONE project, and the backend gate
    # is the only per-user check once we act with the project token):
    #   * ref is pinned to an allowlist, so an admin cannot trigger an arbitrary
    #     ref whose committed CI config could publish elsewhere; and
    #   * the build must carry exactly one COMMUNITY variable equal to the community
    #     we authorize, so a community-A admin cannot build/publish as B.
    #   * only BUILD_VARIABLES pass, each with a value BUILD_VALUES allows.
    if ref not in settings.forge_refs:
        raise HTTPException(400, "ref %r is not allowed for builds" % ref)
    comm_vars = [v for v in variables if isinstance(v, dict)
                 and str(v.get("key", "")).upper() == "COMMUNITY"]
    if len(comm_vars) != 1 or str(comm_vars[0].get("value", "")).strip().lower() != community:
        raise HTTPException(400, "exactly one COMMUNITY variable equal to the authorized community is required")
    variables = [v for v in variables if not (isinstance(v, dict) and (str(v.get("key", "")).strip().upper()
                                              in ("BITS_CERTIFIER", "BITS_QUEUE_ENTRY")   # set here
                                              or str(v.get("key")) in RETIRED_VARIABLES))]
    other = sorted({str(v.get("key"))[:64] if isinstance(v, dict) else "?" for v in variables
                    if not isinstance(v, dict) or not isinstance(v.get("key"), str) or v["key"] not in BUILD_VARIABLES
                    or not isinstance(v.get("value"), str) or set(v) - {"key", "value", "variable_type"}
                    or v.get("variable_type", "env_var") != "env_var"})
    if other:
        raise HTTPException(400, "variables a build may not set: %s" % ", ".join(other)[:500])
    given = {v["key"]: v["value"] for v in variables}
    if given.get("CERTIFY_MANIFEST") and given.get("REPUBLISH") != "true":
        raise HTTPException(400, "CERTIFY_MANIFEST: for a re-publish (REPUBLISH=true) only")
    bad = sorted({v["key"] for v in variables if v["key"] in _BUILD_VALUE_RES and v["value"]
                  and not _BUILD_VALUE_RES[v["key"]].fullmatch(v["value"])})
    if bad:
        raise HTTPException(400, "variables with a value a build may not give: %s" % ", ".join(bad))
    for v in variables:
        why = build_args.problem(v["value"].split()) if v["key"] == "BITS_BUILD_ARGS" else None
        if why:
            raise HTTPException(400, "BITS_BUILD_ARGS: %s" % why)
    tags = [v["value"] for v in variables if v["key"] == "BITS_RUNNER_TAG"]
    if any(not _RUNNER_TAG.fullmatch(t) for t in tags):
        raise HTTPException(400, "BITS_RUNNER_TAG: a build host's tag, bits-build-<arch> or bits-host-<name>")
    user = data["user"]
    resolved = _resolved_policy(data["token"])
    if not authz.is_admin_for(user, community, resolved):
        audit.record("ops_denied", op=op, user=user, community=community, principal="human")
        raise HTTPException(403, "%s is not an admin for community %s" % (user, community))
    # The pipeline runs with the ops token (GITLAB_USER_LOGIN is the bot): BITS_CERTIFIER
    # is the human authenticated and admin-checked above (a caller's own value is
    # stripped). BITS_QUEUE_ENTRY is the build queue's own mark of its pipelines.
    variables.append({"key": "BITS_CERTIFIER", "value": user})
    return variables


@app.post("/ops/build")
async def ops_build(request: Request):
    """Trigger a build pipeline on the shared project on the caller's behalf, using
    the backend's forge token — gated by the caller's identity AND their admin rights
    for the TARGET community (deny-by-default). The caller holds no forge write scope;
    this backend check is the only gate, so it must pass before anything is actuated.

    Body: {community, ref?, name?, variables?[]}. `community` is authorized against the
    single admin policy; group-admin of that community or an overall (bits-)admin may
    build. The community is resolved here — never taken from the pipeline variables."""
    data = await _current_async(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    forge = forge_ops.GitLabForge.from_settings(settings)   # per-call: settings may change
    if forge is None:
        raise HTTPException(503, "ops backend not configured (BITS_FORGE_OPS_TOKEN/PROJECT)")
    raw = await _read_capped(request, _MAX_BODY)
    try:
        payload = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "expected {community, ref?, name?, variables[]}")
    community, ref, name, variables = _build_payload(payload)
    variables = await run_in_threadpool(_checked_build, data, community, ref, variables)
    if settings.orch_queue and any(isinstance(v, dict) and str(v.get("key", "")).upper()
                                   == "PACKAGE" and v.get("value") for v in variables):
        raise HTTPException(409, "builds go through the build queue (POST /ops/queue): reload"
                                 " the console")
    user = data["user"]
    try:
        result = await run_in_threadpool(forge.trigger_pipeline, ref, variables, name)
    except forge_ops.ForgeError as e:
        audit.record("ops_error", op="build", user=user, community=community, status=e.status)
        raise HTTPException(502, "forge: %s" % e.message)
    audit.record("ops_build", user=user, community=community,
                 pipeline=result.get("id"), principal="human")
    return result


def _recorded_community(pid):
    """The community the orchestrator recorded for pipeline *pid*, None if none."""
    try:
        with orch_api._open() as conn:
            row = conn.execute("SELECT community FROM pipelines WHERE id = ?", (int(pid),)).fetchone()
    except Exception:                            # no orchestrator
        return None
    return None if row is None else str(row["community"] or "").strip().lower()


async def _ops_pipeline_ctx(request, pid, gone_ok=False):
    """Shared gate for pipeline lifecycle ops: authenticate, resolve the pipeline's
    OWN community (its COMMUNITY variable), and require the caller be an admin for it
    (group-admin of that community, or an overall/bits-admin via '*'). A pipeline
    whose community can't be resolved authorizes only for an overall admin. With
    *gone_ok*, one GitLab no longer has is authorized by its recorded community."""
    data = await _current_async(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    forge = forge_ops.GitLabForge.from_settings(settings)
    if forge is None:
        raise HTTPException(503, "ops backend not configured")
    if not _valid_build_id(pid):
        raise HTTPException(400, "invalid pipeline id")
    try:
        community = await run_in_threadpool(forge.pipeline_community, pid)
    except forge_ops.ForgeError as e:
        community = (await run_in_threadpool(_recorded_community, pid)
                     if gone_ok and e.status == 404 else None)
        if community is None:
            raise HTTPException(502, "forge: %s" % e.message)
    user = data["user"]
    resolved = await run_in_threadpool(_resolved_policy, data["token"])
    # A pipeline whose community can't be resolved (no COMMUNITY var — a Pages/push
    # or legacy pipeline in the shared project) authorizes ONLY an overall admin.
    # is_admin_for(user, "", ...) must NOT be used: an empty group falls back to the
    # 'common' group, which would let any common-admin act on every untagged pipeline.
    if community:
        allowed = authz.is_admin_for(user, community, resolved)
    else:
        allowed, _ = authz.admin_groups(user, resolved)   # overall admin only
    if not allowed:
        audit.record("ops_denied", op="pipeline", user=user,
                     community=community or "?", pipeline=pid, principal="human")
        raise HTTPException(403, "not authorized for pipeline %s" % pid)
    return forge, user, community


log = logging.getLogger("console_backend.main")


async def _look_again(pid, kind):
    """The orchestrator looks at the pipeline on its next pass (its builds' list
    follows a cancel, retry or delete then); best effort."""
    def write():
        with orch_api._open() as conn:
            orch_reconcile.add_hint(conn, int(pid), kind)
    try:
        await run_in_threadpool(write)
    except Exception as e:                       # no orchestrator: nothing to tell
        log.info("pipeline %s: no hint (%s)", pid, e)


@app.post("/ops/pipeline/{pid}/cancel")
async def ops_cancel(pid: str, request: Request):
    forge, user, community = await _ops_pipeline_ctx(request, pid)
    try:
        await run_in_threadpool(forge.cancel_pipeline, pid)
    except forge_ops.ForgeError as e:
        raise HTTPException(502, "forge: %s" % e.message)
    await _look_again(pid, "canceled")
    audit.record("ops_cancel", user=user, community=community, pipeline=pid, principal="human")
    return {"status": "canceled"}


@app.post("/ops/pipeline/{pid}/retry")
async def ops_retry(pid: str, request: Request):
    forge, user, community = await _ops_pipeline_ctx(request, pid)
    try:
        await run_in_threadpool(forge.retry_pipeline, pid)
    except forge_ops.ForgeError as e:
        raise HTTPException(502, "forge: %s" % e.message)
    await _look_again(pid, "retried")
    audit.record("ops_retry", user=user, community=community, pipeline=pid, principal="human")
    return {"status": "retried"}


@app.get("/ops/pipeline/{pid}/variables")
async def ops_variables(pid: str, request: Request):
    """The pipeline's variables ({key, value}), which the console's Re-run and
    Re-publish start from. Read with the ops token under the same gate as the
    lifecycle ops: GitLab does not show a pipeline's variables to the user's own
    token for pipelines the ops bot created, so the direct read got 403."""
    forge, user, community = await _ops_pipeline_ctx(request, pid)
    try:
        variables = await run_in_threadpool(forge.pipeline_variables, pid)
    except forge_ops.ForgeError as e:
        raise HTTPException(502, "forge: %s" % e.message)
    # Trigger-time variables only (never project/group CI variables): the console
    # sets them and passes no credentials that way. Keep it so.
    return JSONResponse(
        [{"key": str(v["key"]), "value": str(v.get("value") or "")}
         for v in variables if isinstance(v, dict) and v.get("key")],
        headers={"Cache-Control": "no-store"})


@app.delete("/ops/pipeline/{pid}")
async def ops_delete(pid: str, request: Request):
    """Delete the pipeline on GitLab; one GitLab no longer has is deleted already
    (it leaves the builds' list once the worker has looked)."""
    forge, user, community = await _ops_pipeline_ctx(request, pid, gone_ok=True)
    try:
        await run_in_threadpool(forge.delete_pipeline, pid)
    except forge_ops.ForgeError as e:
        if e.status != 404:
            raise HTTPException(502, "forge: %s" % e.message)
    await _look_again(pid, "deleted")
    audit.record("ops_delete", user=user, community=community, pipeline=pid, principal="human")
    return {"status": "deleted"}


# Schedule files live at communities/<community>/pipelines/<name>.json. The path is
# the ONLY thing that says which community a write belongs to, so it is pinned hard:
# the community segment is what we authorize, and no other repo path is writable.
# Charset-restricted and fullmatch'd so no spaces/newlines/encoded separators slip
# into the segment (an empty/space community would fall back to the 'common' group;
# a trailing newline would ride through a '$'-anchored match).
_OPS_FILE_RE = re.compile(r"communities/([A-Za-z0-9._-]+)/pipelines/[A-Za-z0-9._-]+\.json")


async def _ops_file_ctx(request):
    """Shared gate for schedule-file writes: authenticate, pin the path (so a
    community-A admin cannot write B's tree or any other repo file), pin the branch
    to the ref allowlist, and require the caller be an admin for that community."""
    data = await _current_async(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    forge = forge_ops.GitLabForge.from_settings(settings)
    if forge is None:
        raise HTTPException(503, "ops backend not configured")
    raw = await _read_capped(request, _MAX_BODY)
    try:
        payload = json.loads(raw)
        path = str(payload["path"])
        branch = str(payload.get("branch") or "main").strip()
    except Exception:
        raise HTTPException(400, "expected {path, branch?, ...}")
    m = _OPS_FILE_RE.fullmatch(path)
    if not m or ".." in path:
        raise HTTPException(400, "path must be communities/<community>/pipelines/<name>.json")
    if branch not in settings.forge_refs:
        raise HTTPException(400, "branch %r is not allowed" % branch)
    # The community is lowercased for the policy match (policy keys are lowercase);
    # the path keeps its original case for the write (the on-disk dirs are cased,
    # e.g. ALICE). Never authorize an empty community — it would hit the 'common'
    # fallback in approved_for_group. (The charset regex already forbids empty.)
    community = m.group(1).strip().lower()
    if not community:
        raise HTTPException(400, "path has no community segment")
    user = data["user"]
    if not authz.is_admin_for(user, community, await run_in_threadpool(_resolved_policy, data["token"])):
        audit.record("ops_denied", op="file", user=user, community=community, principal="human")
        raise HTTPException(403, "%s is not an admin for community %s" % (user, community))
    return forge, user, community, path, branch, payload


@app.post("/ops/file")
async def ops_file_put(request: Request):
    forge, user, community, path, branch, payload = await _ops_file_ctx(request)
    content = payload.get("content")
    if not isinstance(content, str) or not content:
        raise HTTPException(400, "content (base64) is required")
    message = str(payload.get("message") or ("pipelines: update " + path))
    try:
        await run_in_threadpool(forge.put_file, path, branch, content, message)
    except forge_ops.ForgeError as e:
        raise HTTPException(502, "forge: %s" % e.message)
    audit.record("ops_file_put", user=user, community=community, path=path, principal="human")
    return {"status": "saved"}


@app.delete("/ops/file")
async def ops_file_delete(request: Request):
    forge, user, community, path, branch, payload = await _ops_file_ctx(request)
    message = str(payload.get("message") or ("pipelines: delete " + path))
    try:
        await run_in_threadpool(forge.delete_file, path, branch, message)
    except forge_ops.ForgeError as e:
        raise HTTPException(502, "forge: %s" % e.message)
    audit.record("ops_file_delete", user=user, community=community, path=path, principal="human")
    return {"status": "deleted"}


async def _require_overall_admin(request):
    """Gate for infrastructure ops that are not scoped to a community (a global CI
    variable, an image refresh): authenticate and require an overall (bits-)admin."""
    data = await _current_async(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    forge = forge_ops.GitLabForge.from_settings(settings)
    if forge is None:
        raise HTTPException(503, "ops backend not configured")
    user = data["user"]
    overall, _ = authz.admin_groups(user, await run_in_threadpool(_resolved_policy, data["token"]))
    if not overall:
        audit.record("ops_denied", op="admin", user=user, principal="human")
        raise HTTPException(403, "%s is not an overall admin" % user)
    return forge, user


# CI/CD variables the admin endpoint may set — an allowlist so this never becomes a
# way to write arbitrary pipeline variables (e.g. tokens) through the backend.
_OPS_ADMIN_VARS = {"BITS_DESIRED_REF"}


@app.post("/ops/admin/ci-var")
async def ops_admin_ci_var(request: Request):
    forge, user = await _require_overall_admin(request)
    raw = await _read_capped(request, _MAX_BODY)
    try:
        payload = json.loads(raw)
        key = str(payload["key"])
        value = str(payload.get("value", ""))
    except Exception:
        raise HTTPException(400, "expected {key, value}")
    if key not in _OPS_ADMIN_VARS:
        raise HTTPException(400, "variable %r is not allowed" % key)
    try:
        await run_in_threadpool(forge.set_ci_variable, key, value)
    except forge_ops.ForgeError as e:
        raise HTTPException(502, "forge: %s" % e.message)
    audit.record("ops_ci_var", user=user, key=key, principal="human")
    return {"status": "set"}


@app.get("/ops/admin/ci-var")
async def ops_admin_ci_var_read(request: Request, key: str = ""):
    """An allowlisted variable's value (null: not set), for any admin."""
    data = await _current_async(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    overall, groups = authz.admin_groups(data["user"],
                                         await run_in_threadpool(_resolved_policy, data["token"]))
    if not overall and not groups:
        raise HTTPException(403, "%s is not an admin" % data["user"])
    if key not in _OPS_ADMIN_VARS:
        raise HTTPException(400, "variable %r is not allowed" % key)
    forge = forge_ops.GitLabForge.from_settings(settings)
    if forge is None:
        raise HTTPException(503, "ops backend not configured")
    try:
        value = await run_in_threadpool(forge.ci_variable, key)
    except forge_ops.ForgeError as e:
        raise HTTPException(502, "forge: %s" % e.message)
    return {"key": key, "value": value}


@app.post("/ops/admin/refresh")
async def ops_admin_refresh(request: Request):
    """Trigger the builder-image refresh pipeline (REFRESH_IMAGES_JOB), optionally
    pinned to one runner tag. No COMMUNITY variable — it is an infra op, so it does
    not go through /ops/build; overall-admin only."""
    forge, user = await _require_overall_admin(request)
    raw = await _read_capped(request, _MAX_BODY)
    try:
        payload = json.loads(raw)
        tag = str(payload.get("tag", "")).strip()
    except Exception:
        raise HTTPException(400, "expected {tag?}")
    variables = [{"key": "REFRESH_IMAGES_JOB", "value": "true"}]
    if tag:
        variables.append({"key": "BITS_RUNNER_TAG", "value": tag})
    try:
        result = await run_in_threadpool(forge.trigger_pipeline, "main", variables, None)
    except forge_ops.ForgeError as e:
        raise HTTPException(502, "forge: %s" % e.message)
    audit.record("ops_refresh", user=user, tag=tag or "*",
                 pipeline=result.get("id"), principal="human")
    return result


def _return_allowed(url):
    """The post-login redirect target must be one of the allow-listed frontend
    origins — never an attacker-supplied URL (open-redirect / token exfiltration)."""
    if not url:
        return False
    from urllib.parse import urlparse
    try:
        p = urlparse(url)
    except Exception:
        return False
    return ("%s://%s" % (p.scheme, p.netloc)) in settings.login_return_allow


@app.get("/auth/login")
def auth_login(return_to: str = ""):
    """Phase 2 login, step 1: remember state + PKCE, redirect to GitLab's authorize.
    `return_to` is the allow-listed frontend URL we hand the session back to."""
    if not settings.oidc_login_configured():
        raise HTTPException(503, "OIDC login not configured")
    rt = return_to or (settings.login_return_allow[0] if settings.login_return_allow else "")
    if not _return_allowed(rt):
        raise HTTPException(400, "return_to is not an allowed frontend origin")
    state = secrets.token_urlsafe(24)
    verifier, challenge = auth_oidc.new_pkce()
    oidc_states.put(state, {"return": rt, "verifier": verifier})
    resp = RedirectResponse(
        auth_oidc.authorize_url(settings, state, challenge,
                                max_age=(settings.login_max_age or None)),
        status_code=302)
    # Bind the callback to THIS browser (login-CSRF defense). A SameSite=Lax cookie
    # is still sent on the top-level GET return from GitLab; the callback requires it
    # to equal `state`, so an attacker cannot feed a victim a pre-made callback link
    # (which would log the victim in as the attacker's identity).
    resp.set_cookie("bits_login_state", state, max_age=600, httponly=True,
                    secure=True, samesite="lax", path="/auth")
    return resp


@app.get("/auth/callback")
async def auth_callback(request: Request, code: str = "", state: str = ""):
    """Login step 2: verify state (single-use + browser-bound cookie), exchange the
    code (confidential client), verify the id_token, issue a backend session, and hand
    it back to the frontend in the URL fragment so it never hits a server log."""
    if not settings.oidc_login_configured():
        raise HTTPException(503, "OIDC login not configured")
    cookie_state = request.cookies.get("bits_login_state")
    st = oidc_states.pop(state) if state else None
    if not code or not st or not cookie_state or cookie_state != state:
        raise HTTPException(400, "invalid or expired login state")
    try:
        tokens = await run_in_threadpool(auth_oidc.exchange_code, settings, code, st["verifier"])
        claims = await run_in_threadpool(auth_oidc.verify_id_token, settings, tokens["id_token"])
    except Exception as e:                              # noqa: BLE001 - report, don't leak
        audit.record("login_failed", reason=str(e)[:120])
        raise HTTPException(401, "login verification failed")
    user, groups = auth_oidc.claims_user_groups(claims)
    if not user and tokens.get("access_token"):
        # id_token carried no username claim (scope openid without profile) — resolve
        # it from GET /user with the read_api access token (used once, not stored).
        user = await run_in_threadpool(identity.verify_gitlab_token,
                                       settings.gitlab_api_url, tokens["access_token"])
    if not user:
        raise HTTPException(401, "no user identity in token")
    token = secrets.token_urlsafe(32)
    sessions.put(token, user, groups)
    audit.record("login", user=user, groups=groups, principal="human")
    sep = "&" if "#" in st["return"] else "#"
    resp = RedirectResponse(st["return"] + sep + "bits_session=" + token, status_code=302)
    resp.delete_cookie("bits_login_state", path="/auth")
    return resp


@app.post("/auth/logout")
async def auth_logout(request: Request):
    """Revoke the caller's backend session."""
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        sessions.revoke(auth[len("Bearer "):].strip())
    return {"status": "logged out"}


# What a `bits login` session reaches: the requests the bits CLI makes, and
# of the actions only decertify (orch/api.py). The browser signs in itself.
CLI_ROUTES = {("GET", "/me"), ("GET", "/ops/certified"), ("POST", "/ops/actions"),
              ("GET", "/ops/actions/{action_id}"), ("GET", "/ops/trace")}
CLI_ACTIONS = ("decertify", "decertify-package")


def _current(request: Request):
    """The caller of the backend session they send as the bearer (the console's
    sign-in, or bits login), or None. A GitLab token is not taken: the policy is
    resolved with the service's own token ('token' None)."""
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[len("Bearer "):].strip()
    if not token or token.startswith(orch_read_tokens.PREFIX):
        return None                       # a read token is the orchestrator's
    sess = sessions.get(token)
    if sess:
        if sess.get("via") == "cli" and (request.method, getattr(
                request.scope.get("route"), "path", None)) not in CLI_ROUTES:
            raise HTTPException(403, "a bits login session is for the bits CLI; "
                                     "sign in on the console for this")
        return {"user": sess["user"], "groups": sess["groups"],
                "token": None, "session": token, "via": sess.get("via")}
    return None


async def _current_async(request: Request):
    """`_current` for the async handlers (it reads the in-memory sessions only)."""
    return _current(request)


@app.get("/healthz")
def healthz():
    """Liveness + wiring status. No secrets in the response."""
    return {
        "status": "ok",
        "bits_helpers": _BITS_HELPERS,
        "sign_proxy_configured": settings.sign_proxy_configured(),
        "webauthn_configured": settings.webauthn_configured(),
        "build_queue": bool(settings.orch_queue and settings.orch_db),
    }


_pubkey_cache = {"kid": None, "exp": 0.0}


@app.get("/trust/pubkey")
def trust_pubkey():
    """Public: the current signing key's id, so a signer (e.g. the certify CI job)
    can do its producer-side key/group check without holding the key. Read from the
    proxy; the private key never leaves it. Cached briefly so an unauthenticated
    flood doesn't translate 1:1 into proxy calls (the key rarely rotates)."""
    _require_sign_proxy()
    now = time.time()
    if _pubkey_cache["kid"] and _pubkey_cache["exp"] > now:
        return {"key_id": _pubkey_cache["kid"]}
    kid, _pub = _proxy_call("signing proxy pubkey failed", trust.proxy_pubkey)
    _pubkey_cache.update(kid=kid, exp=now + 60)
    return {"key_id": kid}


def _resolved_policy(token):
    return authz.resolved_admin_policy(settings, token)


def _resolved_developers(token):
    return authz.resolved_developer_policy(settings, token)


@app.get("/me")
def me(request: Request):
    """The authenticated user, the communities they administer and those they are a
    developer of. 401 when there is no valid session."""
    data = _current(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    overall, groups = authz.admin_groups(data["user"], _resolved_policy(data["token"]))
    return {"user": data["user"], "overall_admin": overall, "admin_groups": groups,
            "developer_groups": authz.developer_groups(data["user"], _resolved_developers(data["token"]))}


_MAX_BODY = 32 * 1024 * 1024   # 32 MiB cap on a submitted manifest
_APPROVE_MAX = 256 * 1024      # a request_id + WebAuthn assertion is small
# The CLI store retains the manifest until approval and is reachable
# unauthenticated, so cap it hard (manifests are KiB/low-MiB JSON) — bounds
# memory. A per-IP rate limit at the reverse proxy is the belt-and-suspenders.
_CLI_MANIFEST_MAX = 4 * 1024 * 1024


def _groups_of(manifest) -> list:
    """The set of package groups in a common manifest (untagged/malformed entries
    -> 'common', so authz never crashes and stays fail-closed)."""
    pkgs = manifest.get("packages")
    if not isinstance(pkgs, list):
        pkgs = []
    groups = set()
    for p in pkgs:
        g = p.get("group") if isinstance(p, dict) else None
        groups.add(g if isinstance(g, str) and g else "common")
    return sorted(groups) or ["common"]


def _require_sign_proxy():
    """503 early (before any authz/WebAuthn work) when signing is not configured."""
    try:
        signproxy.check(settings)
    except signproxy.Unavailable as exc:
        raise HTTPException(503, str(exc))


def _proxy_call(what, fn, *args):
    """Call the sign route via signproxy; map failures to HTTP errors."""
    try:
        return signproxy.call(settings, fn, *args)
    except signproxy.Unavailable as exc:
        raise HTTPException(503, str(exc))
    except (RuntimeError, OSError) as exc:
        raise HTTPException(502, "%s: %s" % (what, exc))


async def _read_capped(request: Request, maxb: int) -> bytes:
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > maxb:
        raise HTTPException(413, "request too large")
    body = await request.body()
    if len(body) > maxb:
        raise HTTPException(413, "request too large")
    return body


def _parse_manifest(body: bytes) -> list:
    try:
        manifest = json.loads(body)
        if not isinstance(manifest, dict):
            raise ValueError
    except (ValueError, RecursionError):
        raise HTTPException(400, "request body is not a JSON manifest")
    return _groups_of(manifest)


async def _do_sign(body, groups, signer, principal):
    """Key-policy check + sign the EXACT bytes via the proxy + audit. Assumes
    authorization (and, on the approval path, the WebAuthn assertion) passed."""
    kid, _pub = await run_in_threadpool(
        _proxy_call, "signing proxy pubkey failed", trust.proxy_pubkey)
    policy = trust.load_key_policy()
    if policy is not None:
        badk = [g for g in groups if not trust.key_authorized(kid, g, policy)]
        if badk:
            audit.record("sign_denied", signer=signer, groups=groups,
                         reason="key_not_authorized", key_id=kid, denied=badk,
                         **principal)
            raise HTTPException(403, "signing key %s is not authorized for: %s"
                                % (kid, ", ".join(badk)))
    envelope = await run_in_threadpool(
        _proxy_call, "signing failed", trust.sign_bytes_via_proxy, body)
    digest = hashlib.sha256(body).hexdigest()
    audit.record("sign", signer=signer, groups=groups, digest=digest,
                 key_id=envelope["key_id"], **principal)
    return {"envelope": envelope, "groups": groups, "signed_by": signer, "digest": digest}


@app.post("/store/token")
async def store_token_issue(request: Request):
    """A store token for a group, to read and write the store without storage keys
    (bits-store). Community admins only for now; members follow with the store's
    own roles. Body: {group}."""
    if not settings.store_tokens_configured():
        raise HTTPException(503, "store tokens are not configured")
    data = await _current_async(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    try:
        group = json.loads(await _read_capped(request, 4096))["group"]
        caps = store_token.admin_capabilities(group)
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "expected {group}, a community name")
    user = data["user"]
    if not authz.is_admin_for(user, group, await run_in_threadpool(_resolved_policy, data["token"])):
        audit.record("store_token_denied", user=user, group=group, principal="human")
        raise HTTPException(403, "%s is not an admin for community %s" % (user, group))
    out = await run_in_threadpool(_sign_store_token, user, group, caps, settings.store_token_ttl)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/store-admin/series")
async def store_admin_series(request: Request, window: str = "1w"):
    """bits-store's history for the Store page, overall admins only: fixed queries
    over *window* to VictoriaMetrics (BITS_METRICS_URL)."""
    if not settings.metrics_url:
        raise HTTPException(503, "the store's history is not configured (BITS_METRICS_URL)")
    data = await _current_async(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    overall, _ = authz.admin_groups(data["user"], await run_in_threadpool(_resolved_policy, data["token"]))
    if not overall:
        audit.record("store_admin_denied", user=data["user"], view="series", principal="human")
        raise HTTPException(403, "only a bits admin may see the store's admin views")
    if window not in store_series.WINDOWS:
        raise HTTPException(400, "window: one of %s" % ", ".join(store_series.WINDOWS))
    try:
        out = await run_in_threadpool(store_series.series, settings.metrics_url, window)
    except store_series.Unreachable as exc:
        raise HTTPException(502, str(exc))
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/store-admin/sbom/{pipeline}")
async def store_admin_sbom(pipeline: int, request: Request, build: str = ""):
    """Where the packages of *pipeline*'s build are kept in bits-store, from its SBOM,
    for overall admins (the SBOM report): each one's tarball, sources, pip file and
    git origin, found by one minute's admin token (bits-store 0.8.8: POST where)."""
    if not settings.store_admin_configured():
        raise HTTPException(503, "bits-store's admin API is not configured")
    data = await _current_async(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    overall, _ = authz.admin_groups(data["user"], await run_in_threadpool(_resolved_policy, data["token"]))
    if not overall:
        audit.record("store_admin_denied", user=data["user"], view="sbom", principal="human")
        raise HTTPException(403, "only a bits admin may see the store's admin views")
    bid, body = await orch_api._published_sbom(pipeline, orch_api.SBOM_FILES["cyclonedx"], build)
    try:
        doc = json.loads(body)
    except (ValueError, RecursionError):
        doc = None
    if not isinstance(doc, dict):
        raise HTTPException(502, "build %s's SBOM is not a JSON object" % bid)
    row = await run_in_threadpool(orch_api._read, lambda conn: conn.execute(
        "SELECT community FROM builds WHERE pipeline_id = ? AND build_id = ?", (pipeline, bid)).fetchone())
    from bits_helpers.download import getUrlChecksum  # the surrounding bits repo's
    url, sub = settings.store_admin_url, "admin:" + data["user"]
    # a token per question: one with POST is refused whole by a bits-store before 0.8.8
    sign = lambda caps: _sign_store_token(sub, "admin", caps, store_admin.TOKEN_TTL, "admin",
                                          chained=False, view="sbom")["token"]   # reads only

    def ask():
        _, access = store_admin.get(url, "access", [], sign([("GET", "/_admin/access")]))
        bindings = [b for b in access.get("bindings") or [] if isinstance(b, dict) and isinstance(b.get("prefix"), str)]
        places, questions = store_where.looks(doc, bindings, row["community"] if row else "", getUrlChecksum)
        if len(questions) > store_where.PLACES_MAX:
            raise HTTPException(413, "build %s's SBOM asks about more than %d places" % (bid, store_where.PLACES_MAX))
        found = []
        for i in range(0, len(questions), store_where.WHERE_MAX):
            found += store_admin.where(url, questions[i:i + store_where.WHERE_MAX], sign([("POST", "/_admin/where")]))
        code, git = 404, {}
        if any(k["what"] == "git" for ks in places.values() for k in ks):    # it walks the mirrors: only when asked
            code, git = store_admin.get(url, "git", [], sign([("GET", "/_admin/git")]))
        repos = git.get("repos") if code == 200 and isinstance(git.get("repos"), list) else []
        return store_where.answer(places, questions, found, repos, bindings)
    try:
        places = await run_in_threadpool(ask)
    except store_admin.Unreachable as exc:
        raise HTTPException(502, str(exc))
    return JSONResponse({"build": bid, "places": places}, headers={"Cache-Control": "no-store"})


@app.get("/store-admin/{view:path}")
async def store_admin_view(view: str, request: Request):
    """bits-store's admin API, read only, for overall admins (the Store page): the
    query passed on, a minute's admin token per request (audited as store tokens are)."""
    if view not in store_admin.VIEWS:
        raise HTTPException(404, "no such view")
    if not settings.store_admin_configured():
        raise HTTPException(503, "bits-store's admin API is not configured")
    data = await _current_async(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    overall, _ = authz.admin_groups(data["user"], await run_in_threadpool(_resolved_policy, data["token"]))
    if not overall:
        audit.record("store_admin_denied", user=data["user"], view=view, principal="human")
        raise HTTPException(403, "only a bits admin may see the store's admin views")
    try:
        pairs = store_admin.params(request.url.query)
    except ValueError as exc:
        raise HTTPException(400, "query: %s" % exc)
    out = await run_in_threadpool(_sign_store_token, "admin:" + data["user"], "admin",
                                  [("GET", "/_admin/**")], store_admin.TOKEN_TTL, "admin",
                                  chained=False, view=view)                     # a read
    try:
        code, body = await run_in_threadpool(store_admin.get, settings.store_admin_url, view, pairs, out["token"])
    except store_admin.Unreachable as exc:
        raise HTTPException(502, str(exc))
    if isinstance(body, str):                   # a collection's log
        return PlainTextResponse(body, headers={"Cache-Control": "no-store"})
    return JSONResponse(body, status_code=code, headers={"Cache-Control": "no-store"})


@app.put("/store-admin/{action:path}")
async def store_admin_action(action: str, request: Request):
    """bits-store's admin actions (withdraw, lift, delete, a collection's plan and
    apply) for overall admins: the JSON body passed on with a minute's token allowed
    that action alone; each audited, with bits-store's answer."""
    if action not in store_admin.ACTIONS:
        raise HTTPException(404, "no such action")
    if not settings.store_admin_configured():
        raise HTTPException(503, "bits-store's admin API is not configured")
    data = await _current_async(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    overall, _ = authz.admin_groups(data["user"], await run_in_threadpool(_resolved_policy, data["token"]))
    if not overall:
        audit.record("store_admin_denied", user=data["user"], action=action, principal="human")
        raise HTTPException(403, "only a bits admin may act on the store")
    body = await _read_capped(request, store_admin.MAX_BODY)
    try:
        payload = store_admin.body(body)
    except ValueError as exc:
        raise HTTPException(400, "body: %s" % exc)
    if action in STEPUP_STORE:     # it removes from the store: a touch of the admin's passkey (SA1)
        stepped_up(request, data, {"store": action, "body_sha256": hashlib.sha256(body).hexdigest()})
    what = {k: str(v)[:500] for k, v in payload.items() if k in store_admin.AUDITED}
    # Its token is an event of the audit chain, with what it is for: before the action.
    out = await run_in_threadpool(_sign_store_token, "admin:" + data["user"], "admin",
                                  [("PUT", "/_admin/" + action)], store_admin.TOKEN_TTL, "admin",
                                  action=action, **what)
    try:
        code, answer = await run_in_threadpool(store_admin.put, settings.store_admin_url, action, body, out["token"])
    except store_admin.Unreachable as exc:
        audit.record("store_admin_action", user=data["user"], action=action, code=502, principal="human", **what)
        raise HTTPException(502, str(exc))
    if code == 202 and isinstance(answer.get("id"), str):
        what["id"] = answer["id"][:64]          # a plan's: its later apply names it
    audit.record("store_admin_action", user=data["user"], action=action, code=code, principal="human", **what)
    return JSONResponse(answer, status_code=code, headers={"Cache-Control": "no-store"})


def _store_key(signer):
    """(kid, route, prefix, seed) of the store tokens' key of *signer*: user, build or admin."""
    s = settings
    return {"user": (s.store_token_kid, s.store_token_sign_route, s.store_token_sign_prefix, s.store_token_key),
            "build": (s.store_build_token_kid, s.store_build_token_sign_route,
                      s.store_build_token_sign_prefix, s.store_build_token_key),
            "admin": (s.store_admin_token_kid, s.store_admin_token_sign_route,
                      s.store_admin_token_sign_prefix, s.store_admin_token_key)}[signer]


def _store_token_signature(data, signer="user"):
    """Ed25519 signature of *data* by the security proxy's route for *signer*'s key."""
    if trust is None:
        raise signproxy.Unavailable("bits_helpers is not installed")
    _, route, prefix, _ = _store_key(signer)
    env = signproxy.call(settings, trust.sign_bytes_via_proxy, data, route=route, prefix=prefix,
                         agent_socket=settings.store_token_sign_socket or None,
                         host=(settings.store_token_sign_host or None) if settings.store_token_sign_socket else None)
    try:
        sig = base64.b64decode(env["sig"], validate=True)
    except (KeyError, TypeError, ValueError):
        sig = b""
    if len(sig) != 64:                      # the proxy's fault: 502, not ours
        raise RuntimeError("the sign proxy returned no Ed25519 signature")
    return sig


def _sign_store_token(user, group, caps, ttl, signer="user", chained=True, **audit_extra):
    """Sign and audit a store token: {token, group, expires, capabilities}, with the
    key of *signer*: user, build (*user* build:<job>) or admin (admin:<user>). Unless
    not *chained* (an admin's read of a view), it is an event in the orchestrator's
    audit chain first (with BITS_ORCH_DB): not written, no token (503)."""
    args = (settings.store_token_issuer, settings.store_token_audience)
    kid, route, _, key = _store_key(signer)
    kind = {"signer": signer}
    try:
        signer_ = (store_token.StoreTokenSigner(kid, lambda d: _store_token_signature(d, signer), *args, **kind)
                   if route else store_token.StoreTokenSigner.from_seed(kid, key, *args, **kind))
    except ValueError as exc:
        raise HTTPException(503, "store tokens: %s" % exc)
    jti = secrets.token_urlsafe(16)
    now = int(time.time())
    try:
        tok = signer_.sign(user, group, caps, ttl, now=now, jti=jti)
    except ValueError as exc:    # e.g. a user name the token format reserves
        raise HTTPException(500, "store token not signed: %s" % exc)
    except signproxy.Unavailable as exc:
        raise HTTPException(503, "store tokens: %s" % exc)
    except (RuntimeError, OSError) as exc:
        raise HTTPException(502, "store token not signed: %s" % exc)
    if chained and settings.orch_db:
        actor = (orch_events.Actor("ci", user[:128]) if signer == "build"
                 else orch_events.Actor("person", user.split(":", 1)[-1][:128]))
        orch_approvals.record(settings.orch_db, "store.token", "store:%s" % group, actor,
                              dict(audit_extra, jti=jti, signer=signer, expires=now + ttl,
                                   capabilities=[[m, p] for m, p in caps]))
    audit.record("store_token", user=user, group=group, jti=jti, exp=now + ttl,
                 principal="build" if signer == "build" else "human", **audit_extra)
    return {"token": tok, "group": group, "expires": now + ttl,
            "capabilities": [{"m": m, "p": p} for m, p in caps]}


def _require_store_cli():
    if not (settings.store_tokens_configured() and settings.webauthn_configured()):
        raise HTTPException(503, "store tokens or WebAuthn are not configured")


def _require_webauthn():
    if not settings.webauthn_configured():
        raise HTTPException(503, "WebAuthn is not configured")


# --- step-up: a passkey touch for one request that removes or stops (H1, SA1) ---------
STEPUP_HEADER = "X-Bits-Stepup"
STEPUP_ACTIONS = ("host.prune", "host.pause")       # orchestrator actions
STEPUP_STORE = ("delete", "gc/apply")               # bits-store admin actions
STEPUP_BULK = 100                                   # deletes one touch may cover
STEPUP_PENDING = 4                                  # step-ups one admin may have waiting


def _what(value):
    """The canonical text of what a step-up is for: a JSON object of at most 40 KB."""
    if not isinstance(value, dict):
        raise ValueError
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    if len(text) > 40000:
        raise ValueError
    return text


def _bodies(what):
    """The body hashes of a bulk store delete's step-up ({store: delete, bodies}), else None."""
    bodies = what.get("bodies") if set(what) == {"store", "bodies"} and what["store"] == "delete" else None
    if bodies is not None and not (isinstance(bodies, list) and 0 < len(bodies) <= STEPUP_BULK and all(
            isinstance(b, str) and re.fullmatch(r"[0-9a-f]{64}", b) for b in bodies)):
        raise ValueError
    return bodies


@app.post("/stepup/request")
async def stepup_request(request: Request):
    """Step 1: {what} (the request to be made, as stepped_up checks it): a challenge over
    it for the caller's own passkey."""
    _require_webauthn()
    data = await _current_async(request)
    if not data or data.get("via") == "cli":
        raise HTTPException(401, "not authenticated")
    try:
        asked = json.loads(await _read_capped(request, 65536))["what"]
        what, bodies = _what(asked), _bodies(asked)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(400, "expected {what: {...}}")
    overall, _ = authz.admin_groups(data["user"], await run_in_threadpool(_resolved_policy, data["token"]))
    if not overall:                      # what it guards is an overall admin's
        raise HTTPException(403, "only a bits admin steps up")
    creds = credstore.get(data["user"])
    if not creds:
        raise HTTPException(400, "no passkey enrolled; enrol first")
    if stepups.held_by(data["user"]) >= STEPUP_PENDING:   # nor can one admin push out the others'
        raise HTTPException(429, "%d step-ups of yours are waiting" % STEPUP_PENDING)
    req_id = secrets.token_urlsafe(24)
    challenge = _new_challenge(hashlib.sha256(json.dumps(["stepup", data["user"], what]).encode()).digest())
    stepups.put(req_id, {"user": data["user"], "addr": data["user"], "status": "pending", "what": what,
                         "bodies": bodies, "challenge": challenge})
    return {"request_id": req_id,
            "publicKey": json.loads(webauthn_rp.authentication_options(settings, challenge, creds))}


@app.post("/stepup/approve")
async def stepup_approve(request: Request):
    """Step 2: {request_id, assertion}: a grant for that one request (or a bulk delete's
    bodies, each once), for two minutes, sent as the X-Bits-Stepup header."""
    _require_webauthn()
    data = await _current_async(request)
    if not data or data.get("via") == "cli":
        raise HTTPException(401, "not authenticated")
    try:
        body = json.loads(await _read_capped(request, _APPROVE_MAX))
        req_id, assertion = str(body["request_id"]), body["assertion"]
        cred_id = assertion.get("rawId") or assertion.get("id")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(400, "expected {request_id, assertion}")
    req = stepups.take(req_id)              # one try: a failed answer asks again
    if not req or req["user"] != data["user"]:
        raise HTTPException(400, "unknown or expired step-up")
    cred = next((c for c in credstore.get(data["user"]) if c["id"] == cred_id), None)
    if not cred:
        raise HTTPException(400, "not one of your passkeys")
    try:
        count = await run_in_threadpool(webauthn_rp.verify_authentication, settings, json.dumps(assertion),
                                        req["challenge"], cred)
    except Exception:
        audit.record("stepup_denied", user=data["user"], what=req["what"][:500], principal="human")
        raise HTTPException(403, "the passkey's answer did not verify")
    credstore.update_sign_count(data["user"], cred_id, count)
    grant = secrets.token_urlsafe(24)
    stepup_grants.put(grant, {"user": data["user"], "what": req["what"], "bodies": req["bodies"]})
    audit.record("stepup", user=data["user"], what=req["what"][:500], principal="human")
    return {"grant": grant}


def stepped_up(request, data, what):
    """428 unless the X-Bits-Stepup header holds this user's grant for exactly *what*,
    which it then uses up; a bulk delete's covers each of its bodies once."""
    grant = request.headers.get(STEPUP_HEADER, "")
    entry = stepup_grants.get(grant) if grant else None
    ok = bool(entry) and entry["user"] == data.get("user")
    if ok and entry["bodies"] is not None:
        sha = what.get("body_sha256") if what.get("store") == "delete" else None
        ok = sha in entry["bodies"]
        if ok:
            entry["bodies"].remove(sha)
            if not entry["bodies"]:
                stepup_grants.take(grant)
    elif ok:
        ok = entry["what"] == _what(what)
        if ok:
            stepup_grants.take(grant)
    if not ok:
        raise HTTPException(428, "confirm this with your passkey first (/stepup/request)")


@app.post("/store/cli/request")
async def store_cli_request(request: Request):
    """`bits login`, step 1: a terminal asks for a console session (CLI) and, with a
    group, its store token; the user approves on another device with a passkey (a
    store token: an admin of the group). Unauthenticated, as /preapprove/cli: the
    approval is the authorization. The terminal polls with its own `poll` secret."""
    try:
        payload = json.loads(await _read_capped(request, 4096))
        group = payload.get("group") or None
        if group is not None:
            store_token.admin_capabilities(group)
        shown = {k: _shown(payload.get(k)) for k in ("host", "user")}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(400, "expected {group?, host?, user?}")
    if group is None:
        _require_webauthn()
    else:
        _require_store_cli()
    addr = _caller_address(cli_store_tokens, request)
    req_id, poll = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
    code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
    digest = hashlib.sha256(json.dumps(["store-token" if group else "cli-session", group,
                                        req_id]).encode()).digest()
    cli_store_tokens.put(req_id, {"group": group, "code": code, "shown": shown, "addr": addr,
                                  "poll": hashlib.sha256(poll.encode()).digest(),
                                  "challenge": _new_challenge(digest), "status": "pending",
                                  "token": None})
    return {"request_id": req_id, "poll": poll, "code": code, "group": group}


@app.get("/store/cli/{req_id}")
def store_cli_pending(req_id: str):
    """Approver: the pending request and its WebAuthn challenge."""
    _require_webauthn()
    req = cli_store_tokens.get(req_id)
    if not req:
        raise HTTPException(404, "no such request")
    if req["status"] != "pending":
        return {"status": req["status"], "group": req["group"]}
    options = json.loads(webauthn_rp.authentication_options(settings, req["challenge"], []))
    return {"status": "pending", "group": req["group"],
            "requested_by": req["shown"], "seen": _seen(req), "hours": settings.store_cli_token_ttl / 3600,
            "session_hours": settings.cli_session_ttl / 3600,
            "publicKey": options}


@app.post("/store/cli/{req_id}/approve")
async def store_cli_approve(req_id: str, request: Request):
    """Approver: verify the passkey assertion; keep a console session of its user for
    the terminal and, with a group its user administers, the group's store token. A
    verified assertion is spent: any refusal after it ends the request."""
    _require_webauthn()
    raw = await _read_capped(request, _APPROVE_MAX)
    try:
        body = json.loads(raw)
        assertion = body["assertion"]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "expected {assertion, code}")
    req = cli_store_tokens.get(req_id)
    if not req or req["status"] != "pending":
        raise HTTPException(400, "unknown or already-handled request")
    _typed_code(req, body.get("code"), "login", req_id)
    cred_id = (assertion.get("rawId") or assertion.get("id")
               if isinstance(assertion, dict) else None)
    found = credstore.user_for(cred_id)
    if not found:
        raise HTTPException(400, "unknown credential")
    user, cred = found
    req["status"] = "approving"     # claimed before the first await, as cli_approve
    try:
        new_count = await run_in_threadpool(
            webauthn_rp.verify_authentication, settings, json.dumps(assertion),
            req["challenge"], cred)
    except Exception:
        req["status"] = "pending"
        audit.record("store_token_denied" if req["group"] else "login_denied", user=user,
                     group=req["group"], reason="approval_failed", principal="human", via="cli")
        raise HTTPException(403, "approval verification failed")
    except BaseException:          # e.g. client disconnect: don't strand the claim
        req["status"] = "pending"
        raise
    try:
        credstore.update_sign_count(user, cred_id, new_count)
        group = req["group"]
        out = {"user": user}
        if group is not None:
            if not authz.is_admin_for(user, group, await run_in_threadpool(_resolved_policy, None)):
                audit.record("store_token_denied", user=user, group=group, principal="human",
                             via="cli")
                raise HTTPException(403, "%s is not an admin for community %s" % (user, group))
            out.update(await run_in_threadpool(
                _sign_store_token, user, group, store_token.admin_capabilities(group),
                settings.store_cli_token_ttl, via="cli", requested_by=req["shown"]))
        session_token = secrets.token_urlsafe(32)
        sessions.put(session_token, user, [], ttl=settings.cli_session_ttl, via="cli")
        audit.record("login", user=user, principal="human", via="cli", requested_by=req["shown"],
                     session=_short(session_token))
        req["token"] = dict(out, session=session_token,
                            session_expires=int(time.time()) + settings.cli_session_ttl)
    except BaseException:
        req["status"] = "refused"
        raise
    req["status"] = "approved"
    return {"status": "approved", "group": group}


@app.post("/store/cli/{req_id}/result")
async def store_cli_result(req_id: str, request: Request):
    """Terminal: poll with {poll}. The token is handed over once, then forgotten."""
    try:
        poll = json.loads(await _read_capped(request, 1024))["poll"]
        poll_h = hashlib.sha256(poll.encode()).digest()
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(400, "expected {poll}")
    req = cli_store_tokens.get(req_id)
    if not req or not hmac.compare_digest(req["poll"], poll_h):
        raise HTTPException(404, "no such request")
    if req["status"] == "approved" and req["token"]:
        out, req["token"], req["status"] = req["token"], None, "delivered"
        return JSONResponse(dict(out, status="approved"), headers={"Cache-Control": "no-store"})
    return {"status": req["status"]}


def _valid_build_id(build_id) -> bool:
    """A CI pipeline id or a deterministic bits build_id (<defaults label>-<digest>):
    ASCII alnum plus - _ . (starting alnum, so never "." / ".."), bounded to stay
    safe as a store key and in audit lines."""
    return bool(build_id) and len(build_id) <= 128 and build_id[0].isalnum() \
        and all(c.isascii() and (c.isalnum() or c in "-_.") for c in build_id)


def _valid_ref(ref) -> bool:
    """A git ref (branch/tag) to build. Bounded, no shell/log-hostile characters."""
    return bool(ref) and len(ref) <= 255 \
        and all(c.isalnum() or c in "-_./" for c in ref)


def _new_challenge(digest):
    """A per-request WebAuthn challenge binding the manifest digest (content) AND a
    fresh 128-bit nonce. The digest keeps the assertion tied to these exact bytes;
    the nonce makes it single-use — a captured assertion for a manifest can't be
    replayed against a NEW request for the same (identical) manifest."""
    return hashlib.sha256(digest + secrets.token_bytes(16)).digest()


@app.post("/sign/cli/request")
async def cli_request(request: Request):
    """CLI, step 1: submit a manifest to be approved in the browser. Unauthenticated
    (the human approval is the authorization); bounded/expiring store limits abuse."""
    if not settings.webauthn_configured():
        raise HTTPException(503, "WebAuthn is not configured")
    addr = _caller_address(cli_signs, request)
    body = await _read_capped(request, _CLI_MANIFEST_MAX)
    groups = _parse_manifest(body)
    digest = hashlib.sha256(body).digest()
    req_id = secrets.token_urlsafe(24)
    code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
    _caller_address(cli_signs, request)     # again: other requests came in while it was read
    cli_signs.put(req_id, {"digest": digest, "challenge": _new_challenge(digest),
                           "groups": groups, "manifest": body, "code": code, "addr": addr,
                           "status": "pending", "envelope": None, "signed_by": None})
    # The caller (CLI) builds the approve URL itself from the backend URL it already
    # connected to (its --console arg) + /approve?approve=<request_id>. The backend
    # does NOT construct it: that avoids trusting a proxied Host header and needs no
    # backend-origin config. The approve page is served here at /approve.
    return {"request_id": req_id, "digest": digest.hex(), "groups": groups, "code": code}


@app.get("/sign/cli/{req_id}")
def cli_pending(req_id: str):
    """Browser approver: review a pending CLI request and get the WebAuthn
    challenge (== the digest). Unauthenticated by bearer: the 192-bit req_id is
    the secret (as with /result), and the approver is identified by their passkey
    at approve time. Uses discoverable credentials (empty allowCredentials) so the
    device can offer any enrolled passkey for the RP — no user is named here."""
    if not settings.webauthn_configured():
        raise HTTPException(503, "WebAuthn is not configured")
    req = cli_signs.get(req_id)
    if not req:
        raise HTTPException(404, "no such request")
    if req["status"] != "pending":
        return {"status": req["status"], "groups": req["groups"]}
    options = json.loads(webauthn_rp.authentication_options(settings, req["challenge"], []))
    return {"status": "pending", "groups": req["groups"], "digest": req["digest"].hex(),
            "manifest": req["manifest"].decode("utf-8", "replace"), "seen": _seen(req),
            "publicKey": options}


@app.post("/sign/cli/{req_id}/approve")
async def cli_approve(req_id: str, request: Request):
    """Browser approver: verify the digest-bound assertion and sign the stored
    manifest, storing the result for the CLI to poll. Passkey-only (no bearer):
    the approver is the enrolled user the assertion's credential maps to — which
    is safe because enrolment is the gated step (admin + grant). Admin authority
    is re-checked from that user against the service-token-resolved policy."""
    _require_sign_proxy()
    raw = await _read_capped(request, _APPROVE_MAX)
    try:
        body = json.loads(raw)
        assertion = body["assertion"]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "expected {assertion, code}")
    if not cli_signs.get(req_id):
        raise HTTPException(400, "unknown or already-handled request")
    # The policy (with the service token: no approver token on this path) before the
    # request is read again, so the section from get to the claim below has no await.
    resolved = await run_in_threadpool(_resolved_policy, None)
    req = cli_signs.get(req_id)
    if not req or req["status"] != "pending":
        raise HTTPException(400, "unknown or already-handled request")
    _typed_code(req, body.get("code"), "sign", req_id)
    cred_id = (assertion.get("rawId") or assertion.get("id")
               if isinstance(assertion, dict) else None)
    found = credstore.user_for(cred_id)
    if not found:
        raise HTTPException(400, "unknown credential")
    user, cred = found
    # Re-check admin from the passkey's user.
    denied = [g for g in req["groups"] if not authz.is_admin_for(user, g, resolved)]
    if denied:
        audit.record("sign_denied", signer=user, groups=req["groups"],
                     denied=denied, principal="human", via="cli")
        raise HTTPException(403, "%s is not a community admin for: %s"
                            % (user, ", ".join(denied)))
    # Claim before the first await so concurrent approves can't both sign. The
    # section above (get -> user_for -> is_admin_for) is all synchronous,
    # so under the single-threaded event loop it runs to here atomically — keep it
    # await-free or this guarantee breaks.
    req["status"] = "signing"
    try:
        new_count = await run_in_threadpool(
            webauthn_rp.verify_authentication, settings, json.dumps(assertion),
            req["challenge"], cred)
    except Exception:
        req["status"] = "pending"
        audit.record("sign_denied", signer=user, groups=req["groups"],
                     reason="approval_failed", principal="human", via="cli")
        raise HTTPException(403, "approval verification failed")
    try:      # any failure past the claim leaves it retryable, not stuck "signing"
        credstore.update_sign_count(user, cred_id, new_count)
        result = await _do_sign(
            req["manifest"], req["groups"], user,
            {"principal": "human", "approval": "webauthn", "via": "cli"})
    except BaseException:
        req["status"] = "pending"
        raise
    req["status"] = "signed"
    req["envelope"] = result["envelope"]
    req["signed_by"] = user
    return {"status": "signed"}


@app.get("/sign/cli/{req_id}/result")
def cli_result(req_id: str):
    """CLI, step 2: poll for the signature. The signature is public, so this is
    unauthenticated (the request id is a 192-bit secret)."""
    req = cli_signs.get(req_id)
    if not req:
        raise HTTPException(404, "no such request")
    if req["status"] == "signed":
        return {"status": "signed", "envelope": req["envelope"],
                "signed_by": req["signed_by"], "groups": req["groups"]}
    return {"status": req["status"]}


@app.post("/preapprove/request")
async def preapprove_request(request: Request):
    """Build/publish pre-approval, step 1. A logged-in admin authorizes signing the
    manifest a specific build (build_id) will produce, BEFORE it exists. Returns a
    WebAuthn challenge; the human approves the BUILD, and the orchestrator certifies
    what it uploads, gated by this pre-approval."""
    data = await _current_async(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    if not settings.webauthn_configured():
        raise HTTPException(503, "WebAuthn is not configured")
    raw = await _read_capped(request, _APPROVE_MAX)
    try:
        payload = json.loads(raw)
        bid = payload["build_id"]
        if not isinstance(bid, (str, int)):
            raise ValueError
        build_id = str(bid).strip()
        groups = payload.get("groups")
        # At least one group: with none the admin check passes for anyone, and the
        # record blocks the build's real pre-approval (409) for its lifetime.
        if not _valid_build_id(build_id) or not isinstance(groups, list) or not groups \
                or not all(isinstance(g, str) and _GROUP_RE.fullmatch(g) for g in groups):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "expected {build_id, groups[1+]}")
    user = data["user"]
    resolved = await run_in_threadpool(_resolved_policy, data["token"])
    denied = [g for g in groups if not authz.is_admin_for(user, g, resolved)]
    if denied:
        audit.record("preapprove_denied", signer=user, groups=groups, denied=denied,
                     principal="human")
        raise HTTPException(403, "%s is not a community admin for: %s"
                            % (user, ", ".join(denied)))
    # Don't let a fresh request silently replace a live approval of the build.
    existing = await _pa(preapprovals.get, build_id)
    if existing and existing["status"] == "approved":
        raise HTTPException(409, "build %s is already pre-approved" % build_id)
    creds = credstore.get(user)
    if not creds:
        raise HTTPException(400, "no passkey enrolled; enrol first")
    # No manifest yet: the passkey signs the build and its groups (and a nonce), so
    # the record can be checked against its assertion later (verify_binding).
    nonce = secrets.token_bytes(16)
    challenge = orch_approvals.bound_challenge(orch_approvals.preapproval_binding(build_id, groups, []),
                                               nonce)
    await _pa(preapprovals.put, build_id, {"groups": groups, "user": user, "challenge": challenge,
                                           "nonce": nonce, "status": "pending"})
    options = json.loads(webauthn_rp.authentication_options(settings, challenge, creds))
    return {"build_id": build_id, "groups": groups, "publicKey": options}


@app.post("/preapprove/approve")
async def preapprove_approve(request: Request):
    """Build/publish pre-approval, step 2. Verify the passkey assertion and mark the
    build_id pre-approved for signing (by this admin); the certifier consumes it."""
    data = await _current_async(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    raw = await _read_capped(request, _APPROVE_MAX)
    try:
        payload = json.loads(raw)
        build_id = str(payload["build_id"]).strip()
        assertion = payload["assertion"]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "expected {build_id, assertion}")
    req = await _pa(preapprovals.get, build_id)
    if not req or req["status"] != "pending":
        raise HTTPException(400, "unknown or already-handled pre-approval")
    user = data["user"]
    if req["user"] != user:
        raise HTTPException(403, "pre-approval belongs to another user")
    # Re-check admin now (close the revoke-within-window gap).
    resolved = await run_in_threadpool(_resolved_policy, data["token"])
    denied = [g for g in req["groups"] if not authz.is_admin_for(user, g, resolved)]
    if denied:
        audit.record("preapprove_denied", signer=user, groups=req["groups"],
                     denied=denied, principal="human")
        raise HTTPException(403, "%s is not a community admin for: %s"
                            % (user, ", ".join(denied)))
    cred_id = (assertion.get("rawId") or assertion.get("id")
               if isinstance(assertion, dict) else None)
    cred = next((c for c in credstore.get(user) if c["id"] == cred_id), None)
    if not cred:
        raise HTTPException(400, "unknown credential")
    try:
        new_count = await run_in_threadpool(
            webauthn_rp.verify_authentication, settings, json.dumps(assertion),
            req["challenge"], cred)
    except Exception:
        audit.record("preapprove_denied", signer=user, groups=req["groups"],
                     reason="approval_failed", principal="human")
        raise HTTPException(403, "approval verification failed")
    credstore.update_sign_count(user, cred_id, new_count)
    # Re-fetch the live record: a concurrent request could have replaced it (or a
    # second approve already flipped it) during the verify await. Only flip if it is
    # still the same pending record for this user.
    live = await _pa(preapprovals.get, build_id)
    if not live or live["status"] != "pending" or live.get("user") != user:
        raise HTTPException(409, "pre-approval changed during approval; retry")
    # Stored with the assertion that approved it; refused if another approval
    # of this build landed meanwhile.
    if not await _pa(preapprovals.approve, build_id,
                     dict(live, status="approved", via="console"), assertion=assertion):
        raise HTTPException(409, "build %s is already pre-approved" % build_id)
    audit.record("preapproved", signer=user, groups=live["groups"], build_id=build_id,
                 principal="human")
    return {"status": "approved", "build_id": build_id}


_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I/L
_CODE_TRIES = 3


def _typed_code(req, typed, flow, req_id):
    """Refuse unless *typed* is the code the terminal printed (the approve page never
    shows it: a phished link cannot be approved). Three wrong codes end the request."""
    if isinstance(typed, str) and hmac.compare_digest(
            typed.strip().upper().encode(), req["code"].encode()):
        return
    req["tries"] = req.get("tries", 0) + 1
    if req["tries"] >= _CODE_TRIES:
        req["status"] = "refused"
    context = {k: req[k] for k in ("group", "groups", "build_id") if k in req}
    audit.record("approval_code_wrong", flow=flow, request=_short(req_id), tries=req["tries"],
                 refused=req["status"] == "refused", requested_by=req.get("shown"),
                 principal="human", via="cli", **context)
    raise HTTPException(403, "that is not the code the terminal shows")


def _short(secret):
    """A secret's 12-hex fingerprint: names it in the audit without giving it away."""
    return hashlib.sha256(secret.encode()).hexdigest()[:12]


_GROUP_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_HEX64_RE = re.compile(r"[0-9a-f]{64}")
# CLI keys are deterministic <defaults label>-<12 hex> build_ids, never a console
# (numeric) pipeline id, so the two flows can't touch each other's records.
_CLI_BUILD_ID_RE = re.compile(r"[A-Za-z0-9._-]+-[0-9a-f]{12}")
_CLI_PREAPPROVE_MAX = 2 * 1024 * 1024
_CLI_PREAPPROVE_MAX_PKGS = 5000


def _parse_cli_preapproval(payload):
    """Validate a CLI pre-approval request: {build_id, groups[], boms[], host, user}.
    Each BOM is one per-arch build manifest as `bits publish` writes it; its
    (arch, hash, tarball_sha256) triples are what the approval binds. Raises
    ValueError on anything malformed."""
    build_id = str(payload["build_id"]).strip()
    groups = payload["groups"]
    boms = payload["boms"]
    if not _valid_build_id(build_id) or not _CLI_BUILD_ID_RE.fullmatch(build_id) \
            or not isinstance(groups, list) or not groups \
            or not all(isinstance(g, str) and _GROUP_RE.fullmatch(g) for g in groups) \
            or not isinstance(boms, list) or not boms:
        raise ValueError
    packages = set()
    for bom in boms:
        arch = bom.get("effective_architecture") if isinstance(bom, dict) else None
        if not (isinstance(arch, str) and _GROUP_RE.fullmatch(arch)) \
                or str(bom.get("build_id", "")) != build_id \
                or not isinstance(bom.get("packages"), list):
            raise ValueError
        for e in bom["packages"]:
            h, sha = (e.get("hash"), e.get("tarball_sha256")) if isinstance(e, dict) else (None, None)
            sha = _norm_sha256(sha)
            if not (isinstance(h, str) and h.isascii() and h.isalnum() and len(h) <= 64
                    and sha and _HEX64_RE.fullmatch(sha)):
                raise ValueError
            # who uploaded the object, when not this build: shown, and bound as it is
            by = e.get("stored_by") or ""
            if not (isinstance(by, str) and by.isprintable() and len(by) <= 128):
                raise ValueError
            packages.add((arch, h, sha, _shown(e.get("package")), _shown(e.get("version")), by))
    if not packages or len(packages) > _CLI_PREAPPROVE_MAX_PKGS:
        raise ValueError
    return build_id, sorted(set(groups)), sorted(packages), \
        {k: _shown(payload.get(k)) for k in ("host", "user")}


def _caller_address(store, request):
    """The caller's address, while it has fewer than BITS_CLI_PENDING_PER_ADDRESS of
    *store*'s requests waiting; else 429: one address cannot push out everyone else's
    (S7). Call it again just before the put, with no await in between."""
    addr = request.client.host if request.client else ""
    cap = settings.cli_pending_per_address
    if cap and store.held_by(addr) >= cap:
        raise HTTPException(429, "%d requests from this address are waiting: approve them "
                                 "or let them expire (10 minutes)" % cap)
    return addr


def _seen(req):
    """Where a CLI request came from and when, as this server saw it (V7): the
    approver can tell a request from someone else's machine, link and code alike."""
    return {"address": req.get("addr") or "", "asked_ms": int(req.get("asked", 0) * 1000)}


def _shown(value):
    """A display-only string: printable characters, bounded."""
    return "".join(c for c in str(value or "")[:64] if c.isprintable())


@app.post("/preapprove/cli/request")
async def cli_preapprove_request(request: Request):
    """CLI pre-approval, step 1: a terminal asks for a build (by its deterministic
    build_id) to be pre-approved; a human approves on another device with a passkey.
    Unauthenticated like /sign/cli/request: the passkey approval is the
    authorization, and the pending store is bounded and short-lived."""
    if not settings.webauthn_configured():
        raise HTTPException(503, "WebAuthn is not configured")
    addr = _caller_address(cli_preapprovals, request)
    raw = await _read_capped(request, _CLI_PREAPPROVE_MAX)
    try:
        build_id, groups, packages, shown = _parse_cli_preapproval(json.loads(raw))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise HTTPException(400, "expected {build_id, groups[], boms[]} as written by bits publish")
    existing = await _pa(preapprovals.get, build_id)
    if existing and existing["status"] == "approved":
        raise HTTPException(409, "build %s is already pre-approved" % build_id)
    # The passkey signs exactly what is approved (and a nonce: verify_binding).
    nonce = secrets.token_bytes(16)
    challenge = orch_approvals.bound_challenge(
        orch_approvals.preapproval_binding(build_id, groups, packages), nonce)
    req_id = secrets.token_urlsafe(24)
    code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
    _caller_address(cli_preapprovals, request)   # again, after the awaits above
    cli_preapprovals.put(req_id, {"build_id": build_id, "groups": groups, "addr": addr,
                                  "packages": packages, "code": code, "shown": shown,
                                  "challenge": challenge, "nonce": nonce, "status": "pending",
                                  "approved_by": None})
    return {"request_id": req_id, "code": code, "build_id": build_id, "groups": groups,
            "packages": len(packages)}


@app.get("/preapprove/cli/{req_id}")
def cli_preapprove_pending(req_id: str):
    """Approver: review a pending CLI pre-approval and get the WebAuthn challenge.
    The 192-bit req_id is the secret; the approver is identified by the passkey."""
    if not settings.webauthn_configured():
        raise HTTPException(503, "WebAuthn is not configured")
    req = cli_preapprovals.get(req_id)
    if not req:
        raise HTTPException(404, "no such request")
    if req["status"] != "pending":
        return {"status": req["status"], "build_id": req["build_id"]}
    archs, uploads, unknown = {}, [], 0
    for arch, _h, _s, name, version, *by in req["packages"]:
        archs.setdefault(arch, []).append("%s %s" % (name, version))
        if by and by[0] == "unknown":                           # a store that does not say
            unknown += 1
        elif by and by[0] and not by[0].startswith("build:"):   # a person's upload, not a build's
            uploads.append({"arch": arch, "package": name, "version": version, "by": _shown(by[0])})
    options = json.loads(webauthn_rp.authentication_options(settings, req["challenge"], []))
    return {"status": "pending", "build_id": req["build_id"], "groups": req["groups"],
            "requested_by": req["shown"], "verified": False, "seen": _seen(req),
            "architectures": archs, "uploads": uploads, "uploads_unknown": unknown,
            "publicKey": options}


@app.post("/preapprove/cli/{req_id}/approve")
async def cli_preapprove_approve(req_id: str, request: Request):
    """Approver: verify the assertion and record an APPROVED pre-approval for the
    build_id, binding the approved packages. Passkey-only, as /sign/cli: the
    approver is the enrolled user owning the credential; admin is checked after
    the assertion verifies, so an unverified caller learns nothing about users."""
    if not settings.webauthn_configured():
        raise HTTPException(503, "WebAuthn is not configured")
    raw = await _read_capped(request, _APPROVE_MAX)
    try:
        body = json.loads(raw)
        assertion = body["assertion"]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "expected {assertion, code}")
    req = cli_preapprovals.get(req_id)
    if not req or req["status"] != "pending":
        raise HTTPException(400, "unknown or already-handled request")
    _typed_code(req, body.get("code"), "preapprove", req_id)
    cred_id = (assertion.get("rawId") or assertion.get("id")
               if isinstance(assertion, dict) else None)
    found = credstore.user_for(cred_id)
    if not found:
        raise HTTPException(400, "unknown credential")
    user, cred = found
    # Claim before the first await (synchronous above), as cli_approve does.
    req["status"] = "approving"
    try:
        new_count = await run_in_threadpool(
            webauthn_rp.verify_authentication, settings, json.dumps(assertion),
            req["challenge"], cred)
    except Exception:
        req["status"] = "pending"
        raise HTTPException(403, "approval verification failed")
    except BaseException:          # e.g. client disconnect: don't strand the claim
        req["status"] = "pending"
        raise
    try:      # past the claim: never leave it stuck in "approving"
        credstore.update_sign_count(user, cred_id, new_count)
        resolved = await run_in_threadpool(_resolved_policy, None)
        denied = [g for g in req["groups"] if not authz.is_admin_for(user, g, resolved)]
        if denied:
            audit.record("preapprove_denied", signer=user, groups=req["groups"],
                         denied=denied, build_id=req["build_id"], principal="human", via="cli")
            raise HTTPException(403, "%s is not a community admin for: %s"
                                % (user, ", ".join(denied)))
        existing = await _pa(preapprovals.get, req["build_id"])
        if existing and existing["status"] == "approved":
            raise HTTPException(409, "build %s is already pre-approved" % req["build_id"])
        if not await _pa(preapprovals.approve, req["build_id"], {
                "groups": req["groups"], "user": user, "status": "approved", "via": "cli",
                "packages": req["packages"], "challenge": req["challenge"], "nonce": req["nonce"]},
                assertion=assertion):
            raise HTTPException(409, "build %s is already pre-approved" % req["build_id"])
    except BaseException:
        # A verified assertion is spent: end the request rather than re-offer
        # the same challenge.
        req["status"] = "refused"
        raise
    req["status"] = "approved"
    req["approved_by"] = user
    audit.record("preapproved", signer=user, groups=req["groups"], build_id=req["build_id"],
                 packages=len(req["packages"]), principal="human", via="cli")
    return {"status": "approved", "build_id": req["build_id"]}


@app.get("/preapprove/cli/{req_id}/result")
def cli_preapprove_result(req_id: str):
    """CLI: poll a pre-approval request (the 192-bit req_id is the secret)."""
    req = cli_preapprovals.get(req_id)
    if not req:
        raise HTTPException(404, "no such request")
    out = {"status": req["status"], "build_id": req["build_id"]}
    if req["status"] == "approved":
        out["approved_by"] = req["approved_by"]
    return out


def _norm_sha256(value):
    """'sha256:HEX' / 'HEX' -> lowercase hex ('' for anything else)."""
    s = value.lower() if isinstance(value, str) else ""
    return s[len("sha256:"):] if s.startswith("sha256:") else s


@app.post("/webauthn/grant")
async def webauthn_grant(request: Request):
    """A bits-admin grants a user permission to enrol their FIRST passkey."""
    data = await _current_async(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    if not settings.webauthn_configured():
        raise HTTPException(503, "WebAuthn is not configured")
    overall, _ = authz.admin_groups(data["user"],
                                    await run_in_threadpool(_resolved_policy, data["token"]))
    if not overall:
        raise HTTPException(403, "only a bits admin may grant enrolment")
    raw = await _read_capped(request, 65536)
    try:
        target = json.loads(raw)["user"]
        if not isinstance(target, str) or not target:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "expected {user}")
    enroll_grants.put(target)
    audit.record("enroll_grant", granted_by=data["user"], user=target)
    return {"status": "granted", "user": target}


@app.post("/webauthn/register/begin")
def webauthn_register_begin(request: Request):
    """Start passkey enrolment. A first passkey needs a bits-admin grant (checked
    at finish); adding another needs step-up with an existing passkey (challenged
    here). The in-flight challenge is held server-side keyed by user (auth is
    stateless)."""
    data = _current(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    if not settings.webauthn_configured():
        raise HTTPException(503, "WebAuthn is not configured")
    user = data["user"]
    existing = credstore.get(user)
    options_json, challenge = webauthn_rp.registration_options(settings, user, existing)
    entry = {"reg_challenge": bytes_to_base64url(challenge), "stepup_challenge": None}
    resp = {"publicKey": json.loads(options_json)}
    if existing and settings.enrollment_authority:
        stepup = secrets.token_bytes(32)
        entry["stepup_challenge"] = bytes_to_base64url(stepup)
        resp["stepup"] = json.loads(
            webauthn_rp.authentication_options(settings, stepup, existing))
    reg_challenges.put(user, entry)
    return resp


@app.post("/webauthn/register/finish")
async def webauthn_register_finish(request: Request):
    data = await _current_async(request)
    if not data:
        raise HTTPException(401, "not authenticated")
    user = data["user"]
    pending = reg_challenges.pop(user)   # single-use
    challenge = pending.get("reg_challenge") if pending else None
    stepup_challenge = pending.get("stepup_challenge") if pending else None
    if not challenge:
        raise HTTPException(400, "no registration in progress")
    body = await _read_capped(request, 65536)
    try:
        payload = json.loads(body)
        attestation = payload["attestation"]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "expected {attestation, [stepup]}")

    existing = credstore.get(user)
    if settings.enrollment_authority:
        if existing:
            # Adding another passkey: prove control of an existing one (step-up).
            su = payload.get("stepup")
            if not stepup_challenge or not isinstance(su, dict):
                raise HTTPException(403, "step-up with an existing passkey required")
            su_id = su.get("rawId") or su.get("id")
            su_cred = next((c for c in existing if c["id"] == su_id), None)
            if not su_cred:
                raise HTTPException(400, "unknown step-up credential")
            try:
                su_count = await run_in_threadpool(
                    webauthn_rp.verify_authentication, settings, json.dumps(su),
                    base64url_to_bytes(stepup_challenge), su_cred)
            except Exception:
                raise HTTPException(403, "step-up verification failed")
            credstore.update_sign_count(user, su_cred["id"], su_count)   # clone detection
        elif not enroll_grants.take(user):
            # First passkey: requires a one-time bits-admin grant.
            raise HTTPException(403, "first enrolment requires a bits-admin grant")

    try:
        cred = webauthn_rp.verify_registration(
            settings, json.dumps(attestation), base64url_to_bytes(challenge))
    except Exception:
        raise HTTPException(400, "registration verification failed")
    credstore.add(user, cred)
    audit.record("enroll", user=user, credential_id=cred["id"],
                 authority=("stepup" if existing else "grant"))
    return {"status": "enrolled", "credential_id": cred["id"]}


