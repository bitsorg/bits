# Working with bits

This document describes the complete bits development-to-deployment workflow — from a first local build on a developer's workstation through group-wide CI and final publication to CVMFS.
The console's **Workflows**, which build several communities' jobs as one, are in
[Step 7](#step-7--run-several-communities-jobs-as-one-workflow).

---

## Overview

```
 WORKSTATION                  RECIPE REPO            CI (bits-console)         CVMFS
 ───────────                  ───────────            ─────────────────         ─────

 [Phase 1 — Setup]
 git clone alice.bits ──────── shared across ────────────────────────────────────────
 bits build ROOT ←──────────── all developers ←── binary store (pre-built tarballs)
 bits enter ROOT/latest

 [Phase 2 — Develop]
 git clone <pkg-source>
 bits status <pkg>            (preview what will rebuild)
 bits build <pkg>             (local checkout detected automatically)
 bits build --docker <pkg>    (validate in the CI image before pushing)
 bits clean                   (reclaim workDir disk space)

 [Phase 3 — Share]
 git push <source branch>
 update recipe tag: ──────────→ MR → peer review → merge
 bits build --write-checksums <pkg>

 [Phase 4 — Publish]                        Trigger Build      ───→ /cvmfs/<cvmfs_prefix>/...
                                            Nightly job        ───→ /cvmfs/.../nightlies/<day>/
 git push <recipe or source branch> ──────→ CI build of the job (store only)

 [Phase 5 — Verify]
 bits verify --from-manifest sw/MANIFESTS/bits-manifest-latest.json
```

The key insight is that **a single, shared toolchain connects every developer's laptop to the experiment's CVMFS software repository**. There is no separate "local build system" and "CI build system". Every phase of a package's lifecycle — from the first `./configure` on your workstation to the CVMFS transaction that makes the software available to thousands of grid jobs — runs the same `bits build` command against the same recipes.

---

## Phase 1 — Local setup from shared recipes

Everything starts by cloning the community recipe repository and letting bits build the full software stack for your platform:

```bash
git clone https://github.com/bitsorg/alice.bits.git
bits build -c alice.bits ROOT   # resolves the dependency graph and builds everything
bits enter ROOT/latest          # opens a sub-shell with the environment loaded
```

Run bits from the directory that holds the recipe checkout: `-c alice.bits` says where the recipes are, and the work directory `sw/` is made beside it. The later phases work from the same directory.

Bits resolves the complete dependency graph, downloads sources, and compiles in the right topological order. Because the recipe repository is shared across the whole group, every developer and every CI runner starts from the same definition of "the full stack". There is no per-person or per-machine configuration that can silently diverge.

Remote binary stores ([§21 of REFERENCE.md](REFERENCE.md#21-remote-binary-store-backends)) mean that pre-built artifacts are downloaded when available and a local build is only triggered for packages that are missing or have changed. The first `bits build` on a fresh workstation typically takes a few minutes for the last few packages and seconds for everything else.

Multiple recipe repositories can be composed. For example, `alice.bits` builds the ALICE software stack on the recipes of `alidist.bits` (ALICE's alidist), and the other communities build on `stacks.bits` and `lcg.bits` (the LCG release stack). The [repository provider feature](REFERENCE.md#13-repository-provider-feature) lets bits load additional recipe repos dynamically at dependency-resolution time, with no manual configuration required.

---

## Phase 2 — Local development and validation

Suppose you want to modify `mylib`. Clone its source repository next to your recipe checkout, in the directory bits runs in:

```bash
git clone https://github.com/example/mylib.git
```

### Preview what will rebuild

Before committing to a build, use `bits status` to see how bits will classify every package in the dependency tree — what comes from the store, what will be rebuilt from source, and what will use your local checkout:

```bash
bits status -c alice.bits mylib
```

This runs the full resolver without building anything. Packages already installed show as `already_installed`; those that need compiling show as `build_from_source`; `mylib` itself shows as `local_checkout` because a matching directory was found.

To see why a package is rebuilt rather than reused, add `--why` (and `--against ROOT` to compare with a deployment, e.g. a nightly on CVMFS): it names the input that changed since an earlier build, such as a recipe or a dependency. See [bits status](REFERENCE.md#bits-status).

### Build with the local checkout

```bash
bits build -c alice.bits mylib
```

When `bits build` resolves the dependency graph it looks in the directory it runs in (after `-C`) for sub-directories named exactly as a package of the build; the recipe checkout's own directory is not searched. If it finds one, it treats that directory as the source for that package instead of fetching from the upstream remote. All other packages in the graph continue to resolve from the recipe repository, so `mylib` is compiled against the exact same versions of ROOT, Geant4, and everything else that CI uses. The local override is transparent: there is no flag to pass, no environment variable to set, and no copy of the recipe to edit (`--no-local mylib` or `--force-tracked` ignores the checkout).

```
alice.bits/       ← recipe repo (-c alice.bits: bits looks here for recipes)
mylib/            ← local source checkout (bits detects and uses this automatically)
sw/               ← bits workDir (output of all builds)
  slc9_x86-64/
    ROOT/6.30.00-1/
    Geant4/11.2.0-1/
    mylib/<version>-local1/  ← your build, overrides any upstream version
```

Because the build environment — compiler, flags, dependency versions — is identical to CI, a package that builds and passes tests locally will behave the same in CI. **"Works on my machine" is a meaningful guarantee**, not a lucky coincidence.

### Validate in the CI image

To be sure a change will build in CI before you push it, build it inside the same Docker image that CI uses:

```bash
bits build --docker --architecture slc9_x86-64 \
           --docker-image registry.cern.ch/alisw/slc9-builder -c alice.bits mylib
```

This spins up the official builder container, bind-mounts the current directory (including the local `mylib/` checkout), and runs the build inside it. If this succeeds, CI will succeed for the same reason.

You can then run integration tests or an interactive analysis workflow against the full locally-built stack:

```bash
bits enter ROOT/latest
root -b -q 'myAnalysis.C'
exit
```

### Clean up the workDir

After iterating on several packages, the workDir accumulates stale build directories and old installed versions. Reclaim disk space with:

```bash
bits clean                # remove TMP/, INSTALLROOT/, stale BUILD/ directories and installed versions no `latest` link points to
bits prune --max-age 14   # evict packages not used in the last 14 days
```

`bits clean -n` lists what it would remove; `--aggressive-cleanup` also removes the local tarballs and `SOURCES/`. The git mirrors are kept.

---

## Phase 3 — Commit and share

When local testing passes, push the source changes and update the recipe to point at the new commit or tag:

```bash
# In mylib/ — commit and push the source changes
cd mylib
git commit -am "Fix the covariance matrix initialisation"
git push origin my-fix-branch

# In alice.bits/ — update the recipe tag
cd ../alice.bits
# Edit mylib.sh: set `tag:` to the new tag, branch or commit

# Back in the directory holding both: recompute and record checksums for the
# new source (--no-local: from the new tag, not from your checkout)
cd ..
bits build -c alice.bits --no-local mylib --write-checksums mylib

bits doctor -c alice.bits mylib    # check that this machine has what mylib and its dependencies need from the system
cd alice.bits
git commit -am "mylib: bump to my-fix-branch"
git push
```

Opening a merge request on the recipe repository initiates the standard peer-review cycle. Other developers can check out your recipe branch and run `bits build -c alice.bits mylib` to reproduce the build themselves before approving.

---

## Phase 4 — CI build and CVMFS publication via bits-console

Once the recipe MR is merged, publication is driven entirely through **[bits-console](https://bits-console.web.cern.ch)** — a browser-based interface that triggers GitLab CI pipelines on registered build runners. There are no CLI commands to run at this stage.

Who may build is **not a command-line flag**. The console backend decides it for the person signed in with CERN SSO, from its admin policy: only the community's admins and the bits admins can start a build, and the backend answers 403 ("not an admin for community") to anyone else. The backend also fixes the community and the variables a build may carry; the pipeline itself runs as the console's bot. The `GROUP_ADMINS_*` CI variables are no longer used.

### Step 1 — Connect to bits-console

To log in, open **[bits-console.web.cern.ch](https://bits-console.web.cern.ch)**, select your community, and click **Sign in**: you sign in with your CERN account (CERN SSO). See the [bits-console documentation](https://gitlab.cern.ch/buncic/bits-console#getting-access) for the access you need.

### Step 2 — Browse and trigger a build

The **Packages** page lists the packages of the community's recipe repositories, with their version, build status and CVMFS publication status. Click **Build & Publish** on a package to open the Build dialog, choose the platform and defaults, and click **🔨 Trigger Build**. It is the dialog's one build button, and only the community's admins and bits admins can use it: for anyone else the backend refuses the build (403, "not an admin for community").

By default a build goes to the binary store only, where others reuse it at once. Tick **Publish to CVMFS** to publish it too. It is published under the community's `cvmfs_prefix` (e.g. `/cvmfs/bits.cern.ch/lcg`), at the path its defaults' CVMFS templates give; the dialog shows it as *CVMFS target path*. There is no personal area. A successful build can also be published later, without rebuilding, with **⤴ CVMFS…** on the Builds page. Such a build is what the jobs below call a Production build.

### Step 3 — Monitor progress

The **Builds** page in bits-console lists the builds and updates them every 8 seconds while builds run (every 30 seconds otherwise). A build's log opens with **Logs** and is reloaded with **↻ Refresh**. A build that published carries the tag *on CVMFS* there (with *copy path*), once the stratum-0 transaction is published. Published builds become available experiment-wide — to all developers' `bits enter` sessions, to batch grid jobs at WLCG sites, and to downstream CI pipelines. Stratum-1 replicas propagate the change automatically.

### Step 4 — Schedule nightly builds

To build without anyone clicking, make a **job**: a build defined once (what it
builds) and run by its **schedules** (when), approved in advance. Jobs are on
the console's **Jobs** tab and their schedules on its **Schedules** tab, which
only the community's admins see; they make, change and approve them (a
certifying job: admins of every group it certifies for). Everyone signed in sees the results on the **Nightlies** and **CI builds**
pages, and the jobs in the phone app. A job has any number of schedules (8 at
most), each of one kind and turned on or off on its own:

- **nightly**: it builds on given days at a given time (this step); with
  *Its nightlies publish to CVMFS* it publishes by its templates, `{day}` being
  the night's weekday.
- **on commits**: a new commit to a branch it follows builds it (CI, Step 5).
  A commit never publishes.
- **publish**: it builds and publishes where a Production build goes, without
  `{day}`, on given days at a given time; **⇪ Publish now** does it at once
  (Step 6).

What a job builds:

| Field | What it sets |
|-------|--------------|
| Package, Version | What is built (a blank version: the recipe's). |
| Defaults chain | How it is built and **where its builds go**. With stacks.bits' `dev3`, builds go to `…/nightlies/dev3/{day}/…`; the orchestrator gives each build its night's weekday as `{day}`, so a build that starts after midnight still lands in its night's directory. Blank: `release`. |
| Variants | Defaults chains put before it, one a line: `gcc15::opt` and `clang::opt` with `dev3` build `gcc15::opt::dev3` and `clang::opt::dev3`. |
| Platforms | Each platform × each variant is one build of a night, a *cell* (64 at most). |
| Variables, Extra recipe repositories, Extra build arguments, CPUs per build | As in the Build dialog: `--set` (e.g. `release=LCG_110`), more recipe repositories, more `bits build` options (not `--defaults`), `-j`. |
| Its nightlies publish to CVMFS | Whether its nightly builds are published by the templates, `{day}` included. |
| Publishes to the final destination, Create release view | Whether it publishes there (its publish schedules fire only then: Step 6), and what a publishing build adds. |
| Certify, Groups it certifies and publishes for | Whether its builds are certified, and for whom. |

To set one up:

1. On **Jobs**, click **+ New job**, fill it in and **Save**. Or set up a build
   in the Build dialog (package, platforms, defaults) and click
   **💾 Save as job**: a full platforms × defaults matrix (2 to 16 chains)
   becomes one job with the chains as its variants, any other one job per
   chain. A package's details have **📅 New job** too, and a new job may start
   from one of this browser's pinned templates (the package list's 📌📌 rows,
   whose **📅 Job** does the same). A new job has no schedule: **Save and
   schedule it…** goes on to its first one.
2. On **Schedules**, click **+ New schedule**, choose the job and the kind:
   *nightly* (days and a time, in the instance's time zone, shown beside it),
   *on commits* (Step 5) or *publish* (Step 6). The tab lists every schedule
   of the community's jobs, by job and kind (a job's schedules on Jobs open
   them there); each has **Turn off**/**Turn on**, **Edit** and **✕**, and a
   new time fires nothing that went by.
3. If it certifies or publishes to the final destination, click **Approve**, then
   **Use your passkey**. The approval covers 30 nights of every cell, but 100
   builds at most (fewer nights for a job of more than 3 cells), or 30 days,
   whichever ends first; **▶ Run now** uses it up too. A night it cannot cover
   whole, and a job without one, builds but certifies nothing (nor publishes to
   the final destination). Each build that publishes uses one too. A change of
   what it builds or where, or publishing turned on, needs a new approval; a
   schedule added, changed or turned off does not.

At its time the orchestrator queues a build per cell, and they start as build
hosts become free. A night missed by less than 6 hours still runs; a cell whose
last build still runs skips the night; a build that finds no free host for 12
hours is not run. **▶ Run now** builds every cell not still running, as
today's night; **Pause** stops all of the job's schedules until **Resume**,
and **✕** deletes it with its schedules; its name opens what it builds, to
change it.

Each night's results are in the nightly matrix, on the console's **Nightlies**
page (14 nights; a build opens its log) and the phone app's **Nightlies** tab
(7): a row per job, a cell per platform, variant and night (queued, running,
passed, failed and where, or not run and why). A job's page in the app lists
its schedules, has **Run again** for the failed cells of its last night, and
lets its admins change a schedule's time, days or on/off, and its platforms.

### Step 5 — Build on each push (CI)

A job can also build whenever a branch it follows gets a new commit: give it an
**on commits** schedule (on **Schedules**, **+ New schedule**) and list up to 8
`https://host/path.git@branch` entries, separated by `;`: the recipe repository
at its release branch, and the sources of packages built from git, e.g.
`https://github.com/root-project/root.git@master`.
The list only decides *when* the job builds: the build takes its recipes and
versions as a nightly does, so following a source branch helps only when the
job's recipes build that branch (as dev3 builds ROOT `master`).
*Follow its recipe repositories* fills the list with the community's recipe
repository at the branch the job's `release` variable names (else `main`), and
those of its extra recipe repositories that name a branch.

- The orchestrator reads each branch's head every 2 minutes: no webhook and no
  token in the repository. Only public repositories can be followed.
- A branch just added is not built; its next commit is. A schedule turned off,
  or a paused job, follows nothing, and after **Turn on** or **Resume** the heads
  it finds count as just added.
- Pushes come in bursts, so it waits until the branches have not moved for
  5 minutes (30 minutes at most after the first new commit), then builds every
  cell of the job once for the burst.
- A job runs one CI build at a time. Commits pushed meanwhile are built
  together when it ends, and nothing is cancelled. Nightlies and CI builds do
  not wait for each other.
- A CI build goes to the binary store only: it is never certified nor published
  to CVMFS. It shows whether the branches build. To publish the latest version, see Step 6.
- Each build fetches its recipes and sources when it starts, so it may hold
  commits newer than the heads recorded when it fired. A commit that changes no package's hash still makes a short
  build, which finds everything built.

The schedule shows each followed branch's head, marked *new: builds soon*
until it is built. CI builds have a matrix of their own, apart from the
nightlies: the console's **CI builds** page shows each such job's latest 10, a
column per build with the heads when it fired and a row per cell, and the phone
app's **CI** tab the same, its latest 7.

### Step 6 — Publish the latest version to its final destination

A job that *Publishes to the final destination* can have **publish** schedules:
they build what its nightly builds and publish it where a Production build of
the Build dialog goes: its defaults' CVMFS templates without `{day}` (the build
gets `--day=`). Use it to keep a package's latest version published in place,
e.g. bits itself, which the CVMFS entry point runs from
`/cvmfs/bits.cern.ch/bits/views/current/<arch>`.

- A publish schedule fires on its days at its time, and **⇪ Publish now** on
  the job's row fires one at once. A commit does not trigger it, so a push is
  not published the moment it lands; what is published is what the branches
  hold when it fires.
- It publishes only under the job's standing approval in force when it fires
  (Step 4, item 3), for the job's groups, and each build that publishes takes
  one of its runs; without one its builds go to the store only, marked *built,
  not published: no standing approval* (or *... the standing approval has N runs
  left*). After approving, use **⇪ Publish now** or wait for its time.
- *Create release view* makes every build the job publishes (here, and its
  nightly with *Its nightlies publish to CVMFS*) publish the release view too,
  as the Build dialog's option does. The merged view at a fixed path (bits'
  `views/current`) is replaced by one that differs when the prepub node runs
  with `replace_on_conflict`; release views are never replaced. The community's
  `replace_on_conflict` (or the job's *Replace a package at the same path*)
  decides the same for packages.
- An unchanged build has the same hash, so publishing it again changes nothing.
  Publishing runs, nightlies and CI builds do not wait for each other.
- Its runs are on the console's **CI builds** page, under *Publishing to the
  final destination*, with what fired each (its time, Publish now).

For bits, in the **Bits** community: a job for `bits` on `x86_64-el8` and
`aarch64-el9` that *Publishes to the final destination*, with *Create release
view*; an **on commits** schedule with the branches
`https://github.com/bitsorg/bits.git@main;https://github.com/bitsorg/bits.bits.git@main`
and a **publish** schedule every day at a time of your choice (and
**⇪ Publish now** after a release), then Approve.

### Step 7 — Run several communities' jobs as one workflow

A stack built on another, such as Key4hep on LCG, can be built as one
**workflow** on the **Workflows** page of the console's overall admin view
(**🔑 bits-admin** at the top right of the community picker, for bits admins only),
and a community's admins make workflows of their own jobs on the Workflows tab of
their community's console, where they also see the others that build their jobs.
A workflow's steps build its own copies of communities' jobs, platform by
platform, each step after the steps it names have succeeded, published to the
store (in a test or release run, once its tests have passed) or reached CVMFS on
the same platform, so a failure stops only that platform. A step follows the cell above it with the same variant or else with
the same compiler and build type, as across communities: LHCb's
`lhcb::gcc14::opt` after LCG's `gcc14::opt`, on the same platform. A step's
build goes to the build host of the step before it, to reuse what that build
left there; after an hour with that host offline, to any host. It has
nightly and on-commit schedules of its own, each starting a
*development* run (store only), a *test* run (also their tests: each step's package is
tested, also when reused, and failed tests fail it and stop what follows; test packages
such as `ROOT-test` or `lcg-stack-test` are steps like any other, and a step can run in some stages only:
*runs in* test and release skips it in development, and the steps after it go on) or a *release* run (tested as a test run, then
its jobs publish under their standing approvals, built from the tag `release=refs/tags/<tag>` names; nothing is
published when its tests fail). Its *goals*, saved with its steps, set each step's job variables for every stage
and per stage (e.g. `release=LCG_110c` in development and test, `release=refs/tags/LCG_110d` in release); a run
or a schedule chooses one, and a release needs each job approved as its goal builds it (a job that neither
certifies nor publishes, a test package's, is built and tested only, with no approval, from the same tag);
a running run's stage can be changed, for the steps still waiting, and its runs can be retried by platform, or run again in any stage.
Its **Activity** shows what ran on its build hosts, over one of its latest ten runs, the last 24 hours or the last 7 days.
See *Workflows* in the bits-console README.

**For operators:** jobs and workflows need the orchestrator's build queue
(`BITS_ORCH_QUEUE=1`). The instance's time zone is the site setting
`console.time_zone`; `BITS_ORCH_WATCH_S` (120 s, at least 30) sets how often
heads are read, and the worker must reach the repositories' hosts over HTTPS.
See *Jobs and their schedules* and *Commit CI* in `backend/README.md` in bits-console.

### GitLab pipeline internals (for runner admins)

The following is relevant to teams setting up or maintaining build runners, not to developers triggering builds through the UI.

Clicking **Trigger Build** queues the build; with the orchestrator's build queue on, it waits there (not in GitLab) for a free build host, and then starts a GitLab CI pipeline pinned to that host. The pipeline runs `bits build --docker --docker-image <the platform's image>` on the build host and uploads the result to the binary store. Packages are built relocatable in the work directory; `cvmfs_prefix` is where they are published, and each package is relocated to its CVMFS path when it is published. With **Publish to CVMFS**, the packages are then published through cvmfs-prepub (`publish_pipeline: .gitlab/cvmfs-prepub-publish.yml`, the only value accepted): the build host hands each package to the `cvmfs-prepub` REST API, which commits it through the CVMFS gateway. No ingest or publisher runners are needed.

See the [bits-console repository](https://gitlab.cern.ch/buncic/bits-console) for the full `ui-config.yaml` reference, runner registration guide, and scheduled build configuration.

---

## Phase 5 — Verify the deployment

After a build completes, confirm that its package tarballs match what was built:

```bash
bits verify --from-manifest sw/MANIFESTS/bits-manifest-latest.json -w sw
```

`bits verify` reads the SHA-256 digests and provider commit SHAs recorded in the manifest (written automatically to `$WORK_DIR/MANIFESTS/` during the build) and checks them: each package tarball is looked for in a tarball store (`<root>/TARS/<arch>/store/…`) under `--cvmfs-root`, then under the work directory, and hashed again, and each provider's commit is compared with its local checkout, when there is one. Run it where the tarballs are: on the build host, or with `--cvmfs-root` pointing at a tarball store. A CVMFS repository published through bits-console holds installed packages, not tarballs, so against it every package is reported MISS. Any mismatch is reported with PASS/FAIL/MISS status and a non-zero exit code. This is particularly useful for:

- physics analyses that must demonstrate reproducibility for a journal submission,
- audit trails required by experiment computing boards,
- catching silent divergence when a CVMFS repository is rolled back or hotpatched.

See [§23 bits verify](REFERENCE.md#23-bits-verify--deployment-verification) for full options including `--no-providers` and `--json` output.

---

## End-to-end summary

```
Developer workstation            bits-console (browser)            CVMFS
──────────────────────────────────────────────────────────────────────────
git clone <recipe-repo>          Sign in → select community
bits build ROOT                  Browse packages
bits enter ROOT/latest

git clone <pkg-source>
bits status <pkg>
bits build <pkg>

bits build --docker <pkg>        open the Build dialog
git push + recipe MR ──────────→ merge; click ────→ [Trigger Build] (admins) → <cvmfs_prefix>/…
bits build --write-checksums
                                 Monitor: Builds page (tag: on CVMFS)
                                 Jobs: a nightly schedule ────────→ nightlies/<day>/…
git push (a followed branch) ──→ the job's CI build ──→ store only

bits verify --from-manifest …                                            ← confirm ✓
```

---

## Related documentation

| Topic | Location |
|-------|----------|
| Jobs, their schedules and CI builds (the orchestrator) | bits-console's `backend/README.md`: *Jobs and their schedules*, *Commit CI* |
| Full command reference (`bits build`, `bits status`, `bits verify`, …) | [REFERENCE.md §16](REFERENCE.md#16-command-line-reference) |
| Docker builds | [REFERENCE.md §22](REFERENCE.md#22-docker-support) |
| Remote binary store backends (S3, HTTP, rsync) | [REFERENCE.md §21](REFERENCE.md#21-remote-binary-store-backends) |
| Repository provider feature | [REFERENCE.md §13](REFERENCE.md#13-repository-provider-feature) |
| CVMFS publishing pipeline | [REFERENCE.md §26](REFERENCE.md#26-cvmfs-publishing-pipeline) |
| Build manifest and `--from-manifest` replay | [REFERENCE.md §25](REFERENCE.md#25-build-manifest) |
| Deployment verification (`bits verify`) | [REFERENCE.md §23](REFERENCE.md#23-bits-verify--deployment-verification) |
| Writing recipes | [REFERENCE.md §17](REFERENCE.md#17-recipe-format-reference) |
| bits-console web interface | [bits-console repository](https://gitlab.cern.ch/buncic/bits-console) |
