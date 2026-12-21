# bits-console backend

The relying party for manifest signing and the **only** client of the
security-proxy. A Python/FastAPI service that reuses the `bits` package (`trust` for
signing via the proxy, `forge`/authz for GitLab group policy). Runs on its **own
origin** (e.g. `bits.cern.ch`), reached by the GitLab Pages frontend
(`bits-console.web.cern.ch`); holds **no** signing key.

Auth is a **backend session**: the console signs the user in through the
backend's OIDC login (`/auth/login`, `/auth/callback`), which issues an opaque
session the SPA sends as `Authorization: Bearer <session>`; `bits login` gets one
for a terminal, limited to the CLI's requests. A GitLab token is not taken. CI
callers send a GitLab CI **ID token** on the same header. The Pages frontend is a different origin, allowed via CORS
(`BITS_FRONTEND_ORIGIN`); the WebAuthn `rp_id`/origin are the **Pages** host, not
this backend's.

Endpoints: `/healthz`, `/me`, `/sign/cli/*` (`bits sign`, cross-device; before the
orchestrator owns the set), `/preapprove/*` (build pre-approvals),
`/webauthn/*` (enrolment + bits-admin grant), and `/gh/{path}` (cached,
authenticated GitHub read proxy for package browsing — see `BITS_GITHUB_TOKEN`,
`BITS_CATALOG_OWNERS`, `BITS_CATALOG_TTL`).

The cross-device requests of the CLI (`/store/cli/request` for `bits login`,
`/sign/cli/request`, `/preapprove/cli/request` for `bits certify`) need no sign-in:
the passkey approval is the authorization. Their stores are small and drop the
oldest when full, so each user a client address names may have
`BITS_CLI_PENDING_PER_ADDRESS` (4; 0: no limit) of them waiting for an approval at a
time, and the address `BITS_CLI_PENDING_PER_HOST` (8, at most 8, for a shared login
node; 0: no limit) in all; a 429 refuses more. The user is only what the client says,
so the ceiling is what bounds one address: filling a store (72 pre-approvals or
manifests to sign, 128 logins) takes more than 8 addresses. The backend must see the clients' own addresses,
or every client shares the one limit: a Docker port published on a host reached over IPv6 shows the docker-proxy's
(enable IPv6 on the network, or set 0). It makes pushing out others' requests cost
more addresses; it does not prevent it.

## Part of bits

The backend signs, certifies and reads the store with the same `bits` package
code as the bits CLI (`trust`, `certify`, `forge`, `sync`, `cvmfs_release`), so
the formats cannot drift apart. It is therefore not released on its own: it is
deployed from the bits commit that bits-console pins as a submodule, and it
uses only the public functions of those modules (no `_private` helpers).

## Run / test (dev)

    # from bits/console-backend, with the bits package (../src) on the path
    # (the tests' own dependency: pip install '.[test]'):
    PYTHONPATH=.:../src python3 -m unittest discover -s tests
    PYTHONPATH=.:../src uvicorn console_backend.main:app --port 8080   # /healthz

## Orchestrator

`console_backend/orch/` is the bits orchestrator: a worker that records builds,
runs actions, and (in later milestones) signs per architecture, starts
schedules and collects failures. It runs as its own process from the same
image, beside this API, and shares one SQLite database with it:

    BITS_ORCH_DB=/orch/orch.db python3 -m console_backend.orch.worker

The worker owns the database: it creates its directory mode 0700 (an existing one
that is not: a warning; the backend runs as the same user) and makes the backups'
0700, takes a lock beside it
(a second worker exits), applies the numbered migrations, and runs one pass every
`BITS_ORCH_INTERVAL` seconds (default 30), touching `<db>.heartbeat` after each.
The API only writes requests and decisions, and answers 503 until the worker
has created and migrated the database. The worker has no user token, so when
the admin policy names GitLab groups (`&group` lines or `BITS_ADMINS_GROUP`) it
needs `BITS_ADMIN_RESOLVE_TOKEN`, and refuses to start without it; the API, whose
callers are backend sessions, resolves it with the same token. A group's
members count when active at Developer level or above (not Guest or Reporter).
A change of the policy or of a group's members counts within 60 seconds; while
GitLab cannot be read, the last policy read is used for up to 15 minutes, after
which every request that needs it is refused.

A community's **developers** read what debugging a build needs, as its admins do:
its jobs' logs and bits logs, its failure records and issues, and explaining a failed
build in the help chat (with the logs, without the build's variables). Nothing else:
no actions, approvals, variables or vulnerability findings. They are the direct
members of a `developers` subgroup of the community's subgroup in `BITS_ADMINS_GROUP`
(`bits-admins/lcg/developers`), and `BITS_DEVELOPERS_POLICY` in the admins' format
(`lcg @alice`, `lcg &group`); `GET /me` names their communities (`developer_groups`).

The **Store** page reads bits-store's admin API (`GET /store-admin/<view>`): an overall
admin all of it; a community's admins its summary, objects, object and withdrawn
views, cut to their communities' folders of the gated bindings (`<key prefix>/<community>/`;
a withdrawal without its object's key is not among them), and nothing else. `GET /me` lists the views a user may read (`store_views`).

Every change of state is an **action**, of a kind with a JSON schema
(`GET /ops/actions/catalogue`). A person who administers the action's community
requests it (`POST /ops/actions`); kinds marked `requester` are approved by
that request, `approver` kinds need `POST /ops/actions/{id}/approve`. An
`advisor` actor can only propose. The worker re-checks the approver's authority
when it runs an action, retries transient failures with backoff (at most 5
attempts), and runs one action at a time per subject.

Everything that happens is an **event** (`GET /ops/events?after=&wait=`, overall
admins): an append-only log whose hash chain is the audit trail.
`GET /ops/worker` tells admins when the worker last passed (its heartbeat file)
and which of its steps fail since when, from those events; the errors only to
overall admins. The steps that only record what the outside world says (failed
jobs' logs, the nightly results, the store's problems, timelines, traces, scans:
`worker.COLLECTORS`) run on a thread of their own, so a slow one never delays
actions or dispatch; the worker starts the thread again if it stops (three times an
hour at most), and one where no step has ended for an hour is a failing step
(`collectors`).

Each pass first **reconciles** builds (`orch/reconcile.py`), trusting GitLab and
S3 rather than what jobs report: it lists the build project's pipelines updated
since the last pass (`BITS_ORCH_LOOKBACK_DAYS`, default 7, on an empty
database), reads a new pipeline's variables once, decides each build pipeline's
outcome from its CI jobs (bits' progress status can hold a pipeline "running" or
fail it late), and reads a pipeline's builds from the S3 build index (written
once a build's tarballs and BOMs are in the store, while the job may still be
publishing to CVMFS) in
`BITS_ORCH_STORE` (`b3://<bucket>`). GitLab is read with `BITS_FORGE_READ_TOKEN`
(read_api) when set. `GET /ops/builds` and `GET /ops/builds/{pipeline}` serve
what it recorded: to admins for their communities, and to any signed-in user,
read-only, for the community named (`?community=`; without who approved a
certification, a build without its variables and events; who queued it, `queued_by`, to
its admins). A running build also
carries its `progress` (`/ops/builds?progress=1`; packages `started` of `total`, the last
`package` started, `ended` once bits is done, and `at`, when its job last reported), from
the metrics its job pushes with `--monitor` (`BITS_METRICS_URL`; none when that is off or
does not answer). `GET
/ops/builds/{pipeline}/jobs/{job}/log?file=trace|bits-build.log|bits-publish.log|bits-tests.log&bytes=`
gives the end (1 MiB, at most 4 MiB) of one of its jobs' log or bits logs, cleaned and
redacted, to the build's community's admins and developers (and a read token, for
agents); GitLab must still have the job. `bits-tests.log` is the tests'
output of a build that ran them (`--run-tests` or `--retest`, as a workflow's test and release stages do; failed packages last); the build's `phases.tests` names the failed packages and
tests, and its failures (`/ops/failures`, source `tests`) carry each one's first error:
one per package the job log's tests' gate failed (its last line), from that package's section.
`GET /ops/cvmfs-status` serves, to anyone signed in, what is on CVMFS: the worker's
cvmfs-status.json as it last wrote it. `GET /ops/monitoring?community=` serves the
Monitoring tab's snapshot, which bits-console's push-agent writes beside VictoriaMetrics every minute (`BITS_MONITORING_SNAPSHOT`, a path;
404 when older than 10 minutes): whole to the community's admins and developers, to anyone
else signed in its overview, the hosts unnamed and without their history. A build job may
send a hint (`POST /ops/ci/published|failed {pipeline}`) with a CI ID token for
the audience `BITS_ORCH_CI_AUDIENCE` (default `bits-orchestrator`), from the
build project on a protected ref; the worker then looks at that pipeline on
its next pass. With that token the publish step reads its pipeline's signing state
(`GET /ops/ci/certify?pipeline=`: each build's certification state per architecture,
and whether a pre-approval is in force; no reasons, which only overall admins read). With the same token it sends its host's journal (`POST /ops/ci/logs`,
`journalctl -o json --all` lines, at most 8 MiB and 20000 lines a request, 64 MiB a job),
which the backend writes to VictoriaLogs (`BITS_LOGS_URL`, off when empty) in the ops
tenant (overall admins): each message redacted (audit records, which hold command lines,
left out) and cut to 32 KiB, a few journal fields (host, unit, priority, process) and the
job, pipeline, runner and community from the token and the records. Only those four are
proven: host, unit and time are what the job's host says. Also while the job is being
canceled: no per-host setup.

**The build queue** (`orch/build_queue.py`, with `BITS_ORCH_QUEUE=1`): the
console queues its builds (`POST /ops/queue {community, ref?, builds[]}`, each
checked as `/ops/build` checks one) instead of starting them, and the worker
starts them: the community with the fewest builds running goes next (the older
build on a tie), and within a community re-runs first (a build with `rerun_of`, a
build pipeline of the same community it re-runs: someone is debugging), then oldest
first. At most one per build host, so a long build never
waits in GitLab (where its pending jobs count against the project's job limit)
nor shares a host. The hosts are the build project's runners in GitLab (its own
and its groups', not the instance's shared ones): one tagged `bits-host-<name>` is
host `<name>`, of the architecture of its `bits-build-<arch>` tag (none: it takes
only builds pinned to it). Their tags are read from each runner's details
(`GET /runners/:id`) every 5 minutes, which the ops token must be allowed to see
(a Maintainer of the project, or of the group for a group runner); a runner it
cannot see is left out and logged. While GitLab cannot be read, the hosts it last
gave are kept. A build whose host or architecture is not among them waits an hour
(a runner registered again comes back; a restart of the worker does not start
the hour again), then is refused. A build pinned to
a host (`BITS_RUNNER_TAG=bits-host-<name>`) waits for it; one routed by
architecture (`bits-build-<arch>`) takes the first free host of that arch and is
pinned to it, unless it prefers a host of that arch (`prefer_host`, migration 54: a
workflow step, the host of the step before it on that cell whose build finished last,
for the packages left in its work directory). Such a build waits for that host while
it is online, however busy (other builds leave it to it), and once the host has been
offline, paused or gone for an hour it takes any; its reason says what it waits for,
and `GET /ops/queue` shows `prefer_host`. A step after one *published* waits for
that build to end on the host. A host is busy while a build pipeline runs on it,
the queue's or not, and takes nothing while GitLab does not see its runner online (switched off,
asleep, paused: `GET /projects/:id/runners`, which needs the worker's token to be
a Maintainer's; without it every host counts as online): its builds wait in the
queue, as long as it takes, not in GitLab, which drops a job no runner can take
within hours. A build GitLab drops all the same before any runner took it is
queued again, its pre-approval given back to the batch (a retry of the dropped
pipeline would build it twice, and certify nothing). A host's runner is the one
with its unique tag (`bits-host-<name>`), whatever its description; a host no
runner carries the tag of is logged once. GitLab refusing a pipeline (its job limit) leaves the build in its place;
refusing one build five times refuses it. A CI configuration GitLab rejects (a pipeline
created failed with `yaml_errors`, or a 400 saying so) is its ref's: that ref's builds
wait for a fix (the other refs' go on; `GET /ops/queue` gives them as `ci_held`), and a build still refused 6 hours after it was queued is refused for good. `GET /ops/queue` lists the waiting
builds (to whom `/ops/builds` shows them; who queued them, to admins), the hosts
(to admins) and the pause (GitLab refusing pipelines: why, until when), `POST /ops/queue/{id}/cancel` takes one out before it
starts, and `POST /ops/queue/{id}/dismiss` takes a refused one out of the listing. A Retry of a pipeline restarts it at once, outside the queue. With
`certify_groups` the answer carries a passkey challenge over the builds that
certify (by digest of ref, the ref's commit then, name and variables); `POST /ops/queue/approve
{request_id, assertion}` records it as the batch's standing approval (one run
per build, 7 days), and each such build, as it starts, takes a run that becomes
the console pre-approval of its pipeline (24 hours), which the worker's
certification needs, unless the pipeline GitLab started is at another commit
than the one approved (the ref moved: the entry says so, and the build is not
certified). Without a passkey the builds are queued all the same
(`approval_error` says why). Revoking the batch's approval revokes the
pre-approvals it gave.

**Build hosts** (`orch/hosts.py`): an overall admin acts on a host as an
action of no community: `host.pause` and `host.resume` set `paused` on the
runners tagged `bits-host-<name>` the build project uses, not the instance's
shared ones (`PUT /runners/:id`, as the ops token's Maintainer; a group's runner
is paused for the whole group), and `host.refresh` starts the builder-image refresh
pipeline pinned to the host (`REFRESH_IMAGES_JOB`). `host.prune {host,
min_free_gb}` starts bits-console's `prune-host` job there (`HOST_PRUNE_JOB`,
`BITS_PRUNE_MIN_FREE_GB`): `bits prune --disk-pressure-only`, architecture by
architecture, until sw has that much free. Such a pipeline starts when the
host's runner takes it: not while it is paused. The app asks for the free space
saved for the host (`PUT /ops/hosts/{host}/prune-target {min_free_gb}`, overall
admins; 200 GiB when none is; `GET /ops/hosts/prune-targets`, admins).

**Step-up** (`main.stepped_up`): a request that empties or stops a build host
(`host.prune`, `host.pause`) or removes from the store (`/store-admin/delete`,
`/store-admin/gc/apply`) needs, besides the session, a touch of an overall admin's
own passkey for exactly that request: `POST /stepup/request {what}` gives a
challenge over it (4 waiting per admin at most), `POST /stepup/approve {request_id,
assertion}` a grant for two minutes, sent once as the `X-Bits-Stepup` header. `what`
is `{action, params}` for an action, `{store, body_sha256}` (of the body as sent) for
the store, and `{store: "delete", bodies: [...]}` (up to 100) for a bulk delete, each
body once. Without it: 428. So these need WebAuthn configured and a console passkey;
`host.prune` and `host.pause` are requested by people only.

**Phases** (`orch/phases.py`): for each build pipeline finished in the last week,
what its build job spent its time on, for the console's timeline: queued (from
the build queue's request, else the pipeline's creation), setup, build, and per
package prepub's work and the gateway's commit. They come from the job's
`bits-phases.txt` and prepub's measurement records (`measurements-<pipeline>.json`),
both kept as job artifacts, else from the job's own times; a retried pipeline is
looked at again. A failed job's `failed_in` says where it stopped, from the
marks of the steps it passed (`build_ok`, `publish_start`, `finish_start`):
`build`, `certify` (after the build, before the publish), `publish`, `finish`
(after the publish step), or `''` (not known). Without the `build_ok` mark (an
older bits-console) every failure reads `build`. `GET /ops/builds` returns them
as `phases: {host, segments, failed_in}`; `host` is the build host a pinned
build ran on (`BITS_RUNNER_TAG=bits-host-<name>`), else its runner's description.

**Trace** (`orch/trace.py`, with `BITS_ORCH_PREPUB_URLS`, the prepub nodes,
comma-separated): which build published each CVMFS path, read from every prepub's
measurement records (`GET /api/v1/measurements`), which prepub keeps for every
build, so the index reaches back before the orchestrator; a recent build is read
again while its records still come. `GET /ops/trace?repo=&path=&build_id=`
answers `bits trace`: the publishes of the longest published path above *path*,
and for each publishing pipeline and each pipeline of the build *build_id* (from
the package's `.meta.json`) who requested it (`BITS_CERTIFIER`, or the queue's
requester) and its passkey pre-approval with its event in the audit chain; for a
caller who does not administer the pipeline's community, the pipeline id only.

Every failed job of a failed build pipeline is then **recorded**
(`orch/failures.py`): the end of its log, or of its `bits-build.log` artifact
when GitLab cut the log at its size limit, is parsed for bits' `BUILD FAILED:
<pkg>@<version>` blocks and their error excerpt (else the job's last lines and
GitLab's failure reason), and the excerpt is **redacted** (tokens, auth headers,
URL passwords, key=value secrets, private keys) before it is stored. Failures
with the same package and error lines, once paths, hashes, numbers and times
are taken out, are one **issue**; an active **signature** (a regular expression
over the excerpt and `reason:<failure_reason>`) names its cause and suggested
action. Four signatures are seeded once. `BITS_ORCH_BACKFILL_DAYS` (default 0)
reads that many days of older failed pipelines from GitLab, a page per pass,
once. `GET /ops/issues`, `/ops/issues/{id}`, `/ops/failures` and
`/ops/signatures` serve the record, limited to the caller's communities
(overall admins: all; another community named is refused; explaining a build
in the help chat is for its community's admins too; an issue seen in several
shows a community admin only their own occurrences, counts and excerpt).
`/ops/failures` also lists, as `refused`, the builds of the last week GitLab never
started (no pipeline, so no failure record; the worker logs each as a warning). A
pipeline whose logs cannot be read is tried again every 10 minutes for a day.
Where a build failed (the job, its phase) stays on /ops/builds and the nightlies.

bits-store's **problems** (its warnings and errors, `GET /_admin/problems`) are
issues too (`orch/store_problems.py`): with bits-store's admin API configured
(`BITS_STORE_ADMIN_URL` and its admin key), the worker reads them every 5
minutes with a minute's admin token allowed that view alone. An issue's `source`
is `build` or `store` (package `bits-store`); a store issue's fingerprint is the
problem's kind and its message without the subject (the key, volume or
repository), so one fault on many objects is one issue, and signatures read the
message and `reason:store:<kind>`. Store issues have no community: overall
admins and read tokens of all communities see them, with their problems
(`/ops/issues/{id}`: `problems`). Three are seeded (`disk_low`,
`volume_unreachable`, `tag_moved`).

**Approvals** are kept in the same database when `BITS_ORCH_DB` is set
(`orch/approvals.py`): an approved pre-approval (console or CLI) is stored with
the passkey assertion that approved it, survives a restart, expires 24 hours
after approval, and its signs are counted atomically (one per architecture, at
most 16); pending ones wait in memory for their passkey, 10 minutes. Without the
database, they stay in memory as before. A **standing approval**
(`POST /approvals/standing/request` then `/approve`, with a passkey) lets a
job's builds be certified (and published) without a person each time: bound to the
job's content sha256 (`job:<id>`; or a schedule file's, which the GitLab fan-out
still runs) and its groups, for 1-100 runs or up to 30 days. `GET
/approvals` lists the approvals of the caller's communities, and `POST
/approvals/{id}/revoke` (by its approver, an admin of all its groups, or an
overall admin; no passkey) ends one at once. Every grant, use and revocation is an event. With `BITS_ORCH_BACKUP_DIR`
the worker copies the database there once a day and keeps a week.

**Certification in shadow** (`orch/shadow.py`, M4), when
`BITS_ORCH_MANIFESTS_PROJECT` names bits-manifests: for every main pipeline whose
certify job signed, the worker computes the same manifests itself, with bits'
own merge and store check (`certify.build_by_arch`), from the tree at that commit,
the architectures the push changed (worked out as the CI job does) and the store
(`BITS_ORCH_STORE`). It compares them with what the job signed (its artifacts, or
the store's copy while it still carries that commit), once their signature
verifies; timestamps and `certified_by` aside, they must be equal. Each
architecture is a sign run and a `shadow.match` or `shadow.mismatch` event; `GET
/ops/certifications` and `/ops/certifications/summary?days=` show them to overall
admins. It signs, commits and writes nothing, runs on a thread of its own, and
remembers the sha256 of store objects so only new ones are hashed.

**The certified set** (`orch/certified.py`, M5): the worker keeps its own record
of which BOMs are certified, so that bits-manifests no longer decides it (it stays as
the set's mirror: below). Each
certified BOM's exact bytes are kept in the database, named by their sha256;
the set is a sequence of versions, until the switch below one per bits-manifests
main pipeline (the first imports the whole tree), each adding and removing BOMs as
that commit did; after it, the worker's own. Every addition and removal is an event (`certified.added`,
`certified.removed`) with the path, group, architecture, build and sha256. Each
BOM is also matched to its build's copy in the store, ignoring the
`certified_by` certification adds (`same`, `differs`, `absent`): by the shadow, and once
the worker owns the set (`BITS_ORCH_OWNS_SET`) by its `store_match` collector. The shadow
computes every certification from the set as well (sign runs of mode `set`);
the two must agree. `GET /ops/certified` lists the set, `GET
/ops/certified/bom/{sha256}` returns one BOM.

**The worker's own certification, replayed** (`orch/replay.py`, M8a, first step):
for each certification the shadow compares, the worker also works out what it
would have certified for that build on its own terms, and compares it with what
the CI signed (sign runs of mode `replay`, events `replay.*`): the build the push
added BOMs for (console builds only); its console pre-approval, in force when the
CI signed (no pre-approval, no certification); the build's own BOMs from the
store (the keys of its build index), at the merge request's paths; its certify
group from the community's `ui-config.yaml` at the pipeline's commit; the
pre-approver an admin of every group in the result; the key policy (none is a
refusal); the store's objects as the shadow checks them. A refusal or a build it has nothing
to certify from is a sign run too (`refused`, `missing`). It signs nothing.
`/ops/certifications/summary` counts them under `replay`.

**Worker certification** (`orch/certifier.py`, M8a on; on with `BITS_ORCH_CERTIFY=1`):
the worker certifies each new build that asked for it (`CERTIFY=true`) itself,
as soon as the build is in the store (its pipeline running, succeeded, or failed after
handing it over, within the day a build waits for its pre-approval), not
after its CVMFS publish; a certification stands if that publish fails later,
since the store content it vouches for is unchanged. With the build queue, only a build
the queue started is certified (one started in GitLab by hand is refused: its variables
were never checked). Only the build's console pre-approval approves it: the
worker requests a `certify` action already approved by it, and nobody can
approve one in the console. A build refused or failed is asked again once a newer
pre-approval of it is in force (one decertified since a restored database's copy
needs one). It runs on a thread of its own: the build's BOMs
from the store, the certified set at its latest version as the baseline, bits'
merge and store check, and per architecture: the approver an admin of the
build's group (the set vouches for the rest), the key policy for every group, none being a refusal. The
bytes are kept before they are signed, so a rerun signs the same bytes again;
signatures are verified, and written through the store writer
(`BITS_STORE_WRITER_AGENT_SOCKET`, a security-proxy instance only the worker
reaches), at most `BITS_ORCH_CERTIFY_DAILY_SIGNS` a day; with bits-store's admin API
configured, the worker then tells it which keys it wrote (`PUT /_admin/written`), so they
cause no `index_drift` there. Manifests are valid
`BITS_ORCH_CERTIFY_VALID_DAYS` (30). `GET /ops/certify` (overall admins: with
the reasons, and why a build still signing is retried; community admins: their
pipelines' builds) and `/ops/certifications/summary` say whether the worker owns
the certified set (`owns_set`).

**What a console pre-approval means**: approving pipeline N certifies whatever N's
jobs upload as their BOMs, approved before that content exists. The certifier checks
that the BOMs are that pipeline's and that the bytes match; it cannot check that the
runner built what was asked. The trust is in the build host and in the CI file on a
protected ref. (A CLI pre-approval, `bits certify`, names the packages' hashes and
tarball checksums.)

**The canary** (`orch/canary.py`, M8a until M8b): the worker writes its
manifests under `CANARY/` (`BITS_ORCH_CANARY_PREFIX`; production reads
`MANIFESTS/`), and each is compared with the CI's certification of the same
build (`match`, `mismatch`, or `rebased` when the set was at another commit;
`unmatched` and `missing` for one side alone): `canary` in
`/ops/certifications/summary` and on the rows of `GET /ops/certify`. M8b
deletes it.

**The worker owns the certified set** (M8b, `BITS_ORCH_OWNS_SET=1`; unset it
to go back to M8a): the set is no longer read from bits-manifests but kept by
the worker, which writes the production manifests (`BITS_ORCH_MANIFEST_PREFIX`,
default `MANIFESTS/common-manifest`) and is the only signer; `bits sign`'s
`/sign/cli` answers 410 (the backend's own `/sign`, `/sign/request`, `/sign/approve` and
`/sign/preapproved` are gone whatever the setting). Each architecture's manifests are numbered
(`sequence`, after the one in the store, which is never overwritten by a lower
number), so build nodes refuse an older one put back. `orch/mirror.py` commits
every version of the set to bits-manifests (`BITS_FORGE_MIRROR_TOKEN`, or the
credentials proxy's `gitlab-mirror` route): bits-manifests is then no longer where
manifests are signed or merged; it stays as the account of the certified set: every
change to it is a commit there, a backup copy of all the manifests that cannot be
easily altered (its `main` takes only the mirror bot's pushes, and git keeps every
earlier version).
`MANIFESTS/orchestrator.json`
in the store tells bits clients that the worker owns the set (`bits certify`
then stops after the pre-approval and `bits sign` refuses the store). A
community admin takes builds out of the set with `decertify` (the requesting
group's BOMs of a build, every architecture or one; other groups that certify
it are named in the result) and `decertify-package` (each of a group's BOMs
replaced by itself without the package; `bits compliance --enforce` asks for
these). The worker then requests `withdraw` itself: an architecture's manifest
re-signed with fewer entries, never more. A decision and its architectures are one
transaction; a certification overtaken by a withdrawal is made again; a
half-written manifest is repaired on the next pass (it is written before its
signature and refused until both are there; written in full: recorded;
a withdrawal's: its signature put back; a certification's: the previous
manifest back and a re-sign from the set; an architecture's first, with no previous:
the re-sign from the set, checked against the newest manifest this database wrote for it, none:
nothing to keep). Every signature is an event, and the
daily limit counts them. With an outside copy (`BITS_ORCH_AUDIT_URL`), the
worker signs only while it is in step (checked within
`BITS_ORCH_SIGN_OUTSIDE_MINUTES`, 10); `python -m
console_backend.orch.outside recover --by <you> --mirror <bits-manifests checkout>`, with
the worker stopped, brings a restored database up to the outside copy's events.
The worker does that itself at start for a gap of at most `BITS_ORCH_AUTO_RECOVER`
events (20; 0 = never), what a power cut loses, when they are all its own
observations (`outside.UNATTENDED`: pipeline.seen, worker.*), with no cause, none a
pipeline.seen of a pipeline the database has, and no alarm is pending; with the same
checks. No recovered event is larger than the database writes (64 KB). Anything else (approvals, the set, signatures, a
person's action) waits for a person, as the outside copy's token could forge it.
A worker that starts and finds the copy no longer ahead (the copy fixed, or
`BITS_ORCH_AUDIT_URL` pointed at the right one) clears that mark and records again;
one ahead on another chain keeps it (the alarm says so), as does no copy set.

**The CVMFS status document** (`orch/cvmfs_status.py`, with
`BITS_ORCH_CVMFS_STATUS=1`): the worker writes the console's `cvmfs-status.json`
(the build project's generic package registry), one record per CVMFS publish of
a successful pipeline, as the per-build CI job did. It is the only writer.

**SBOM scans** (`orch/sbom_scan.py`, with `BITS_ORCH_SCANNER_URL`, the
bits-services sbom-scanner): each published build's `sbom.cdx.json` is matched
with grype, again whenever the scanner's vulnerability database is newer than
that of the build's last good scan, and when a newer pipeline publishes the
build. The counts by severity are kept in the database, the vulnerabilities
beside it (`sbom-scans/`, rebuilt by scanning again). A scan also indexes the
SBOM: which builds contain a package, what matched, and how many components a
scanner can identify (a CPE, or a purl of an ecosystem it knows). Findings of
components the stack does not ship (host tools, what only they use, system
packages only the build needs) are left out of the counts. `GET
/ops/builds/{pipeline}/sbom?format=cyclonedx|spdx` serves a build's SBOM as
published to its community's admins and developers (and overall admins), with its
findings only for its admins; `GET /ops/sbom/scans`, `/ops/sbom/packages?name=`, `/ops/sbom/names`
and `/ops/sbom/vulnerabilities/{id}` serve the admins' communities.

**Risk over time** (`orch/sbom_history.py`): once a day the worker records each
release's open findings by severity and their risk (grype's), from its newest
scanned build; a release is a community's top-level package, whose compiler and
build-type variants share their sources. A day with a build but no record
(before the first record) gets that build's counts as they are when recorded. `GET /ops/sbom/history?community=&days=`
serves it with today's point computed afresh (the Vulnerabilities page's chart).
A community's admins may hide a release from it, a test package built once say
(`POST /ops/sbom/history/hidden` `{community, top, hidden}`, an event each): it is
then only listed (`hidden`), and still recorded, so shown again it has its history.

**The help chat** (`orch/chat.py`, `orch/chat_docs.py`, with `BITS_CHAT_URL`, the
address of Ollama on this host, e.g. `http://127.0.0.1:11434`, or from a container
`http://host.docker.internal:11434` (bits-services' DEPLOYMENT.md), and `BITS_CHAT_MODEL`,
default `gemma4:12b`): any signed-in user asks how to use bits (`POST /ops/chat
{question, community?, history?}`) or why a build failed (`{pipeline}`), and gets the
answer as server-sent events: the documentation sections used (`sources`), a reviewed
cause when a signature matched (`cause`), the text, then `done` or `error`. The model
gets no tools. The backend sends it the best docs sections and, for a build, what the
orchestrator recorded of it (outcome, where it stopped, failed jobs, the redacted
excerpts, the issue), how it differs from the last successful build of the same package
and platform (version, CI commit, build host, followed heads and, for admins, its build
variables), and for a failed build the end of its job logs and of `bits-build.log` or
`bits-publish.log`, read from GitLab when asked (kept 10 minutes) and redacted, all
marked as data never to be followed. The worker's `chat_docs` step
reads the docs (`BITS_CHAT_DOCS`: a GitHub repository `owner/repo` or file
`owner/repo/path`, a GitLab project `https://host/group/project` or a raw `…/file.md`;
default every markdown file of the bits repositories on GitHub, each on its default
branch, and the site's `console.docs`, at CERN bits-console) every
`BITS_CHAT_DOCS_REFRESH_S` (3600), when they changed, into a full-text index
(SQLite FTS5) in this database; a section of a few lines comes with its subsections.
The site's own GitLab (`GITLAB_API_URL`'s host) is read through its API with the
console's read token, so a project kept private is read as the console reads it; its
sections are then answered to any signed-in user of the chat. What the answers say is
the model's, from what it read: whoever can commit markdown to those repositories
writes them too, and a line of a build's log can still steer an explanation ("the fix
is to run ..."), though it is marked as data. The console shows an answer as text
(a few markdown forms, links only to its sources' hosts) and says it can be wrong.
With `BITS_CHAT_EMBED_MODEL` (an Ollama embedding model, e.g. `embeddinggemma`) the
worker also gives each section a vector, and a question finds sections by meaning as well
as by its words (one embedding call per question; ten sections instead of six). Limits: one question at a time per user,
`BITS_CHAT_PER_MINUTE` (6), `BITS_CHAT_PARALLEL` (2) answers at once and
`BITS_CHAT_QUEUE` (4) waiting; per answer `BITS_CHAT_CONTEXT` (16384 tokens, best set
as Ollama's `OLLAMA_CONTEXT_LENGTH` too), `BITS_CHAT_ANSWER_TOKENS` (1500) and
`BITS_CHAT_TIMEOUT_S` (90); a thinking model thinks first only to explain a failure
(`BITS_CHAT_EXPLAIN_THINK`, on, when the model can and the context is 8192 or more;
twice the time) or with `BITS_CHAT_THINK=1`. Nothing of a chat is kept except a vote (`POST
/ops/chat/feedback`), with its question, answer and sources, for 90 days (migration 24;
`GET /ops/chat/feedback` for overall admins; 50 a user a day), and a question the docs did
not answer, without who asked, for 90 days (migration 28; 500 a day): none of the sections
found, or an answer starting "The documentation does not cover this" (`not_covered`) or ending with "The
documentation does not cover:" (`partly`); a question not about bits is kept as `off_topic`, not
for the docs. `GET /ops/chat/gaps?after=<id>&community=` lists
them oldest first for overall admins, so whoever improves the docs keeps the last id it read.
The worker's `chat_kept` step expires both, chat on or off. `GET /ops/chat` says whether it
is on and whether Ollama has the model. `chat-eval/run.py` measures the search on `chat-eval/cases.yaml` and,
with `--model` (and `--judge`, `--judge-model` for another model to check them), the answers;
in the service's container it searches the docs index of `$BITS_ORCH_DB`, without the FAQ.

**Read tokens** (`orch/read_tokens.py`): what a script or an agent reads the orchestrator
with instead of a session, `bitsread.v1.<payload>.<signature>`, signed (HMAC-SHA256) with
`BITS_READ_TOKEN_KEY` (32 characters at least, e.g. `openssl rand -hex 32`; unset, no token is
accepted; a new key voids every token). A token is good while its row in `read_tokens`
(migration 29) is unrevoked and unexpired (90 days at most). It reads only by GET, only
`/ops/failures`, `/ops/builds/{pipeline}`, its jobs' logs (`/ops/builds/{pipeline}/jobs/{job}/log`),
`/ops/chat/gaps` and `/ops/chat/feedback`, and only
its communities: a community's token reads that community's failures and builds (403 for
another), a token for `*` every community and the chat's records, as an overall admin.
Everything else answers 403; the console's other routes do not take it, and it is never
sent to GitLab.

**Jobs and their schedules** (`orch/jobs.py`, ADR bits 0007): a job builds
one package at one version, with one defaults chain and recipe repositories, on
several platforms; its nightly schedules at given weekdays and a time of the bits
instance's time zone (site `console.time_zone`; UTC, at CERN Europe/Zurich). Its `variants` (ADR bits
0009) are defaults chains put before its own: a night builds every cell of
platforms × variants (`gcc15::opt` with `dev3` builds `gcc15::opt::dev3`), at
most 64, and a run is one cell's (`schedule_runs.variant`; migration 22). A time skipped in spring
runs at the first minute after it, one repeated in autumn once. Its
`content_sha256` covers what is built and where it goes, not when or whether, so
a standing approval bound to `job:<id>@<sha256>` outlives a new time but not
a new platform or variant (a job without variants keeps the hash it had). `GET /ops/jobs?community=` lists them, with their schedules,
to any signed-in user (the approval in force to admins); a community's admins
create, change (`PUT` with the `revision` it changes; 409 when another change came
first), pause, resume and delete them, each change an event with before and after.
A new job's community directory is the console project's `communities/<dir>`
of that name in any case (refused when there is none, or two that differ only in
case: admins go by the lowercase name).
When a job runs are its schedules (`orch/schedules.py`, migration 50): nightly
(days, time), CI (the branches it follows) and publish (days, time), any number of
each, every one firing on its own and named on the runs it fired
(`schedule_runs.schedule_id`); `enabled` pauses the job as a whole. A workflow's
(chain's) times and the branches it follows are schedules too (migration 51), each
with its mode and who set it. Their branches are
read with the jobs' (`watches.read`), so a branch that cannot be read is said by both steps.
A workflow's steps build its own jobs (migration 52), each copied from a community's
job (`jobs.copy_into`, at creation or later) and not the community's (not on its pages,
not fired by its schedules); a copy needs its own standing approval to publish. When the
job it was copied from changes, `jobs.template` says what differs: take it or keep its own.
`/ops/jobs` shows and changes a community's jobs with their schedules one by one (a
schedule's change keeps the fields it leaves out, so turning it off sends `enabled` alone;
the API before jobs, `/ops/schedules`, is gone).
A job's events, standing approval and queued builds are about `job:<id>`; an
approval signed before jobs, as `schedule:<id>`, counts for the same job until it expires.
A workflow's jobs and schedules are under `/ops/chains/{id}/jobs` and `/schedules` (its
time and followed branches, each with its stage (the API's `stage`, or `mode`) and goal; its runs start as whoever set it last),
for whoever changes the workflow, who also approves its jobs; a step names its job as `job`
(migration 53). The copy that adds a second community's job sets its schedules to the
copier (`chain.schedules_set_by`).
An admin of a community reads the workflows that build its jobs (`/ops/chains?community=`)
and makes, changes, runs and approves those whose jobs are all its community's
(`may_change`); a workflow of several communities' jobs is an overall admin's to change.
A step's cell builds after the cell it builds on in the steps it names: the same cell,
or the one on its platform with its variant's compiler and build type (`chains.under`:
`lhcb::gcc14::opt` after `gcc14::opt`); a check refuses a cell with none, or several
and not the same cell. A retry of a cell retries the cells in its lane. A step's build
prefers the host the step before it built on (the build queue's `prefer_host`), a
retry too; a run's rows show `host` and `prefer_host`. A step's cells are queued longest
column first (the most steps still to run on that platform and lane), so the hosts take them first.
`/ops/chains/{id}/activity?since=&until=` (ms; the last day by default, at most 7 days) is what
ran on the workflow's hosts (those of its platforms' architectures and those it built on, with the
queue's busy, offline and paused; gone: no longer a build host), for
whoever reads it: each build's span from its job's start, its own named by run, step and cell,
another's by package and community only to an overall admin; a build still running is drawn
from its dispatch, as the queue counts its host busy (migration 58 indexes the builds by when recorded).
A workflow's runs (`orch/chain_runs.py`): `POST /ops/chains/{id}/runs` (`stage` or `mode`:
development, the default, test or release; `goal`; `overwrite`) runs its latest version;
`GET /ops/chains/{id}/runs` lists them, newest first (`limit`, 50 by default), and `/runs/{rid}`
shows one with a row per step, cell and attempt. A step
runs in the stages its `stages` names (all when unset); in another its rows are *skipped*, and
the steps after it go on. A run's goal is one of the version's goals
(`{goal: {step: {layer: {var: value}}}}`, layer `all` or a stage, `chains.goal_set`): those
variables go over the step's job's `--set` for its builds. A development run builds to the
store only. A test run gives each build `--retest` and `BITS_TESTS_GATE=true`: each step's
package is tested, also when reused, and a step whose build or tests fail stops the steps
after it on that cell at once. A release is tested as a test run, then publishes; before it
starts (`release_check`), each job must be on a tag of its recipes (`release=refs/tags/X`, a
goal's or the job's, gives bits `release=X` and the build `BITS_REF_TAGS=release`) and, unless
it neither certifies nor publishes (a test package's: built and tested only), publishing with
a standing approval in force for that content that covers its groups and has a run left for
each of its builds; the transaction that starts the run (or reruns, retries it, or changes its
stage to a release) holds the check again, by each job's content sha256. In a test or
release run, a step after one that is *published* waits for that build's pipeline to end (its
tests' gate). `/runs/{rid}/rerun` runs a finished run's version again, in its stage or the
one given; `/runs/{rid}/retry` runs again, on the `cells` given (all when not), every step
that failed, was not run or was stopped; `/runs/{rid}/mode` changes a running run's stage:
what still waits fires in it, and a row skipped for a step that runs in the new stage waits
again (to a release, checked first); what fired keeps its own. A
community's admin gets each refused when the workflow came to build another community's job.
With the build queue on, the worker's `schedules` step (`orch/nightlies.py`) fires
each schedule whose time has come since it last fired: one queued build per
platform, with the variables the GitLab fan-out sends, resolved from the
console's `config/platforms.yaml`, `config/monitoring.yaml` and the community's
`ui-config.yaml`, and one `schedule_runs` row each. Its defaults are the
job's with the community's `defaults_overlay` last, as the console's Build
dialog sends them, and go as `DEFAULTS` too, with which the build job resolves its
CVMFS target; `--defaults` in the extra arguments is refused. Its `publish_path`
(`ingest`, `staged`) and `direct_s3` (`true`, `false`) go as `PREPUB_PUBLISH_PATH`
and `PREPUB_DIRECT_S3`; empty, the build job's defaults apply (ingest, and the
community's `direct_s3_default`; migration 25). Its `replace_on_conflict`
(`true`, `false`) goes as `PREPUB_REPLACE_ON_CONFLICT`, which lets this
job's publishes replace a package another build put at the same path with a
different hash — what a rotating nightly layout needs, its `{day}` path being
rebuilt every week; empty leaves the community's `replace_on_conflict`
(migration 40). It counts in `content_sha256` only when set, so existing
schedules keep their hash and turning it on asks for a new approval. Its night's weekday
goes as `--day` (the local date of the scheduled time; for Run now, today's), so a
nightly layout's `{day}` is the night's whenever the queue starts it; it wins over
a `day:` in the defaults. A night missed while the
worker was down fires on its return within 6 hours, older ones are `not_run`; a
platform whose previous night still waits or builds `skipped`. A certifying
job's builds certify as the approver of its standing approval in force (its
pipeline's pre-approval takes one run when it starts); without one they build and
certify nothing ("built, not certified: no standing approval").
`/approvals/standing/request` takes `job:<id>` (`schedule:<id>` from older clients) with the job's
`content_sha256` and `certify_groups` as they are now. The `nightly_results` step
keeps each run up to date from its queued build and pipeline: `running`, `passed`,
`failed` (where: the failed job's package and job), `not_run` (canceled, refused,
or no free build host 12 hours after it fired, a workflow's 24 hours: then taken out of the queue); a
failed run's pipeline is looked at again for 3 days (a retry in GitLab).
`GET /ops/nightlies?community=&nights=` is the matrix (a row per job, `job` with its
cells and its schedules' kinds; a cell per platform (and variant) and night, its latest attempt; to whom `/ops/builds` shows builds);
**Commit CI** (`orch/watches.py`, ADR bits 0009; migration 23): a schedule may
follow branches (`watch`, `url@branch;…`, at most 8; not in its content hash: it
says when, not what); two CI schedules of one job, or of one workflow, both on, cannot follow the same branch. Every `BITS_ORCH_WATCH_S` (120 s, at least 30) the worker's
`watches` step reads each branch's head with git's protocol v2 over HTTPS
(`ls-refs` on `<url>[.git]/git-upload-pack`: no git binary, no API quota; public
repositories on public addresses, no redirects, no credentials, 64 KiB and 15 s
at most an answer). A branch first seen, or seen again after it was gone, is not
built. Once a head has moved and every moved head has held still for 5 minutes
(or the first has waited 30), and none of the job's commit runs is queued or
running, it fires a commit run of every cell (`fired_by` `commit`, `commits` the
heads when it fired, JSON; each build reads its branches when it starts): nothing
is cancelled, and commits seen meanwhile are built together. Nightlies and commit
runs do not hold each other. A commit run certifies nothing and publishes nothing
to CVMFS. `GET /ops/jobs` shows a CI schedule's heads as `watching`; the matrix keeps
commit runs out of the nightly cells and gives a job's latest 10 fires (of 30
days) as `commits` rows.
`POST /ops/jobs/{id}/run {platforms?, cells?}`, by its community's admins, is
Run now (every cell) or Run again (the cells of some platforms, or some cells by
their matrix name, `<platform> <variant>`), today's night, each cell's next attempt.

**Publishing to the final destination** (`publish`, migration 26): a job's publish
schedule fires a publishing run (`fired_by` `publish`, `trigger` `time` or `manual`)
that builds the night's cells with `--day=`, so
a template's `{day}` is left out and the builds go where a Production build of the
console goes, with `PUBLISH_CVMFS`, `CVMFS_RELEASE_VIEW` when `release_view` (as a
night that publishes, `cvmfs`, does), and `NIGHTLY_SUFFIX` ` [publish]`. It fires at
its schedule's days and time, and by `POST /ops/jobs/{id}/run {publish: true}`
(Publish now). A commit never publishes (migration 35 turned the commits of the
schedules that did into commit runs). It publishes
only under the job's standing approval in force when it fires, for its
`certify_groups`, with a run left for each build: one that only publishes takes it
then (not given back if it is canceled), one that also certifies when it starts.
That is decided when it fires: revoking the approval before its builds start does not
stop them publishing, and they build what the followed branches (`@ref`, the recipe
repositories) hold then, which the approval covers as branch heads, not as commits.
Else it builds only ("built, not published: no standing approval", or "... has N
runs left"); `/approvals/standing/request` takes a job that certifies
or publishes. `publish` and `release_view` enter `content_sha256` only when set, so
older jobs keep their hash and turning publishing on needs a new approval.
Nights, commit runs and publishing runs do not hold each other; `GET /ops/jobs`
gives each publish schedule's `next_run_ms`, the approval in force to admins of a
publishing job too, and the matrix a job's latest publishing runs as
`publishes` rows (with their `trigger`).

**Triage** (`orch/vuln_triage.py`): a community admin's rule says a
vulnerability does not matter there, for one version of a package, every
version, every package, or every vulnerability of a package (`vuln_id` `*`):
`not_affected` (with a CycloneDX justification), `false_positive` or
`will_not_fix`, with a reason and an optional expiry. Covered findings leave the
effective counts and are served in the SBOM with the rule as their `analysis`.
`GET|POST /ops/sbom/triage`, `POST /ops/sbom/triage/{id}/revoke`; adding and
revoking are events.

**Upgrade plans and licences** (`orch/sbom_plan.py`, `orch/sbom_licences.py`),
from the scans' index, per release line (a community's build of one release on
one platform, its newest build): `GET /ops/sbom/plan` gives the versions that
fix the open findings in waves (known exploited, within the major version,
major; system packages apart), ordered by the risk removed per package rebuilt,
and one version per package converged across lines, with pinned versions as
exceptions. `GET /ops/sbom/licences[/{build_id}]` gives licence conflicts along
runtime paths and unknown licences (accepted as triage rules on
`licence:<kind>`), copyleft reach and restricted packages;
`/ops/sbom/dependencies[/{build_id}]` the most depended-on, build-only and
unneeded packages, and what changed since the line's previous build.

**Credentials** (`credproxy.py`, M6): with `BITS_CRED_PROXY_AGENT_SOCKET`, the
backend and the worker hold no GitLab token or store key. They call GitLab and
the store through the credentials proxy (bits-services `credentials-proxy`, a
second security-proxy instance), sending its gate token where the real token
went (`PRIVATE-TOKEN`, or the S3 access key); the proxy adds the real one on the
way out. Routes: `gitlab-ops`, `gitlab-read`, `gitlab-groups`, `gitlab-mirror`, `s3`. Without
the socket, `BITS_FORGE_OPS_TOKEN`, `BITS_FORGE_READ_TOKEN`,
`BITS_ADMIN_RESOLVE_TOKEN` and the S3 keys are used as before. `BITS_ORCH_STORE_ANONYMOUS=1` reads a public
store with unsigned requests (at `BITS_ORCH_S3_ENDPOINT`, https).

**What an approval proves**: each approval record keeps the passkey assertion, the
challenge it answered, and the binding and nonce the challenge was computed from
(`approvals.verify_binding`): a pre-approval names its build and groups (a CLI one its
packages too), a standing approval its schedule's content, a batch's its builds. The
worker certifies on these rows of `orch.db`, which the backend writes, and does not
check the assertions again: a backend taken over can write itself an approval. The
backend is therefore inside the signing trust boundary, although it never holds the
signer's or the store writer's credentials. The worker checking each assertion against
a copy of the passkeys of its own is planned.

**The backend's own records**: a store token it issues (`/store/token`, `bits login
--group`, a build job's, a store-admin action's, with what the action is for) is a
`store.token` event in the audit chain, written before the token is handed out: when
it cannot be written, there is no token (503, with the reason; a build job then fails).
One event per token, so every build needs the chain (`BITS_ORCH_DB`) writable to start:
a full disk or a locked database stops the builds, not only the audit.
An admin's read of the store's views is not, nor the worker's own minute tokens for
`PUT /_admin/written` and the problems read (logged, `principal=worker`). Logins,
builds started and refusals are log lines (`audit.py`), not chained.

**The outside copy** (`orch/outside.py`, M4): with `BITS_ORCH_AUDIT_URL` and
`BITS_ORCH_AUDIT_TOKEN`, the worker sends the event log to the audit-log service
(bits-services `audit-log/`; on the same host for now, on another node later),
which keeps only what links onto its chain. Each pass it checks the service's head against its own event of that
seq; a difference (a rewritten database, or one restored from an older copy)
stops the sending, is recorded as `outside.diverged` and shown by `GET
/ops/outside`. `python -m console_backend.orch.outside verify` compares the two
copies event by event; `status` and `clear --by <user>` handle the alarm. A worker
that certifies without one says so when it starts (a warning) and in `GET /ops/outside`
(`configured: false`, `warning`): its chain is then checked only against itself.

**What the database's own checks do not cover**: whatever can write `orch.db` can
rewrite events and work out every hash again (no trigger refuses an UPDATE or DELETE on
`events`): a change is found only against the outside copy. The alarm, the
`outside.head` mark and `outside.behind` are rows of the same database: they guard
against a file restored or edited, not against a process that writes it. So is the
digest cache (`shadow.DigestCache`), which takes a store object's key, ETag and size
for its bytes: an object replaced by one of the same ETag and size is not hashed
again; the store's first writer per hash and the client's own check of the sha256
stand behind it. Hence the approvals (above): the backend and the worker are inside
the signing trust boundary.
