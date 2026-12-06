# Reorganising the bits code: the plan

Working document of the `reorganisation` branch. It turns the review
"code organisation, naming and style" of 2026-11-26 into ordered steps.
**Delete this file before the branch is merged**: it is a plan, not documentation.

State when written (2026-12-02, `1536fe4`, equal to `optimisation`):
`bits_helpers/` has 108 Python files and 46,457 lines; `build.py` 5,054 and
`args.py` 2,720 lines; 371 `getattr(args, …)`, 113 `dieOnError(`, 62
`raise SystemExit`; `tests/` has 192 files.

## The aim

The same program, easier to read, test and change. No step changes what a build
produces, what a command prints, or its exit code, unless the step says so.

## Rules for every step

1. **One behaviour per patch.** A move or rename patch changes no logic and says so.
2. **Readers first.** Before a name or file moves, list everything that reads it:
   `tests/`, `docs/`, the `bits` and `bitsStore` scripts, `console-backend/`,
   bits-console's CI, the other repositories. The list goes in the commit message
   when it is short, in this file when it is not.
3. **Proof of "nothing changed"**, for every patch:
   - `python3 -m unittest discover -s tests` gives the same result as the baseline;
   - `bits status --json` of the reference package gives the same hashes on the
     patched and the unpatched tree (a native `--dry-run` stops on the test machine
     at a missing system requirement, before it prints any);
   - where a command's options were touched, its `--help` text is identical.
4. **Covered files.** `build_template.sh`, `initdotsh.py`, `relativize-configs.sh`,
   `relocate-references.sh`, `reuse_symlinks.py`, `relocate-me.sh`, `view-list.sh`
   are checked by `COVERED_SHA256` in `build_epoch.py`. A patch that moves or edits
   one updates the checksum and states that builds are unchanged. A change to the
   build script text in `build.py` is a `BUILD_EPOCH` decision, taken by review.
5. **Review.** Every code patch gets an independent review, and a new check is seen
   to fail once before it is trusted.
6. **Stubs for importers.** `console-backend` imports `bits_helpers.provenance`,
   `.cvmfs_release`, `.sync`, `.spdx_ids`, `.download` and others by name. A moved
   module leaves a one-line stub at the old path for one release.
7. **Other work goes on.** Fixes keep landing on `optimisation`. This branch takes
   them by merge, before each phase starts. Phases 1 to 5 edit files in place and
   merge easily; phases 6 and 8 move code, and start only when no other patch series
   is open.

## Decisions (taken 2026-12-02)

| | Decision | Consequence |
|---|---|---|
| D-1 | **snake_case** for functions and variables | The 112 other camelCase functions are renamed in phase 9; the 30 `doX` functions as in the tables below, when phase 6 moves the commands; option destinations when phase 4 replaces `args.X`. |
| D-2 | **2 spaces** in `bits_helpers` and in `console-backend`'s code; the tests are left as they are for now | To convert: 61 files of `bits_helpers` and the 63 of `console-backend/console_backend`, one whitespace-only patch each (phase 8). Not converted: `tests/` (154 files with 4 spaces, 32 with 2) and `console-backend/tests/` (60 with 4). A new test file uses 2 spaces. |
| D-3 | Comments: 3 lines, 5 where an invariant needs it | Phase 9. |
| D-4 | **Exit code 75** for "service unreachable" | Introduced in phase 7, only where no caller reads 1 today (the list of step 0.5). |
| D-5 | **Keep `bits`; as few other scripts as possible** | Phase 9, step 9.5. `bitsenv` is already gone: no file and no mention of it is left in the repository. |

### D-1 in detail: the `doX` functions

A function behind a command is named `bits_` plus the command as typed, with spaces
and hyphens as underscores: `bits build` is `bits_build`.

| Today | Command | New name |
|---|---|---|
| `doBuild` | `bits build` | `bits_build` |
| `doDeps` | `bits deps` | `bits_deps` |
| `doDoctor` | `bits doctor` | `bits_doctor` |
| `doStatus` | `bits status` | `bits_status` |
| `doStats` | `bits stats` | `bits_stats` |
| `doInit` | `bits init` | `bits_init` |
| `doClean` | `bits clean` | `bits_clean` |
| `doCleanup` | `bits prune` | `bits_prune` |
| `doChecksums` | `bits checksums` | `bits_checksums` |
| `doUpgrade` | `bits upgrade` | `bits_upgrade` |
| `doBrew` | `bits brew` | `bits_brew` |
| `doPublish` | `bits publish` | `bits_publish` |
| `doCvmfsPath` | `bits cvmfs-path` | `bits_cvmfs_path` |
| `doImport` | `bits import` | `bits_import` |
| `doRpm` | `bits rpm` | `bits_rpm` |
| `doCertify` | `bits certify` | `bits_certify` |
| `doSign` | `bits sign` | `bits_sign` |
| `doVerify` | `bits verify` | `bits_verify` |
| `doSbom` | `bits sbom` | `bits_sbom` |
| `doCompliance` | `bits compliance` | `bits_compliance` |
| `doGc` | `bits store gc` | `bits_store_gc` |
| `doStoreStats` | `bits store stats` | `bits_store_stats` |

Functions with no command of their own keep a name close to the old one:

| Today | Where | New name |
|---|---|---|
| `doMain` | `bitsBuild` | `build_main` |
| `doInitConfig` | `init.py` | `init_config` |
| `doPublishView` | `view_publish_cmd.py` | `publish_view` |
| `doParseArgs` | `args.py` | `parse_args` |
| `doDetectArch` | `arch.py` | `detect_arch` |
| `_doCheckout` | `build.py` | `_checkout_sources` |
| `doFinalSync` | `build.py` | `final_sync` |
| `doSerial` | `scheduler.py` | `run_serial` |

None of the new names exists today. `arch.py` also has `detectArch()`, which reads
the host and calls `doDetectArch`; plain snake_case would give both the same name.
So `detectArch` becomes **`detect_host_arch`** (16 uses in `bits_helpers`, 11 in
tests), and `doDetectArch` takes `detect_arch` (3 uses, 8 in tests). The two are
renamed in one patch, so no state exists in which `detect_arch` means the other one.

The tests name these functions 257 times and `bitsBuild` 23 times; those references
change in the patch that renames the function, the name only.

## Phase 0 — Baseline (no change to bits)

| Step | What | Done when |
|---|---|---|
| 0.1 | Merge `optimisation`; record the commit | this file names it |
| 0.2 | Run the test suite; record the count and the failures that come from the machine (no `botocore`, `docker`, `pytest`) | the numbers are written below |
| 0.3 | Choose the reference package and record its `--dry-run` hashes | written below |
| 0.4 | Save the `--help` text of every command | kept beside the baseline |
| 0.5 | List the exit codes and message texts that CI, bits-console and `console-backend` (`failures.py`) depend on | a table in this file |
| 0.6 | Re-count the figures of the review at this commit; strike what the fixes since 26 November already did | this file is corrected |

### Baseline (taken 2026-12-02 at `6c31b93`)

The files are in the workspace, `notes/bits/reorganisation-baseline/`, with a README
saying how each was made.

| What | Result |
|---|---|
| bits tests, `python3 -m unittest discover -s tests` | 3,095 run, 8 errors, 41 skipped. The 8 are `PermissionError` on the test machine's `/tmp/tmp`, all in `test_cvmfs_publish.TestPackagesAndReleaseView` |
| console-backend tests | 915 run, all pass, 1 skipped |
| Reference hashes | ROOT, 39 packages: `bits status --json --defaults gcc15::opt -a x86_64-el9 ROOT` in `stacks.bits` at `661df38`, `lcg.bits` at `6b54c10666` |
| `--help` texts | 44 files: 22 commands and the `store`, `cvmfs`, `use`, `overlay`, `preload`, `enter` groups, at `COLUMNS=100` |

### What others depend on (step 0.5)

bits-console's pipeline (`.gitlab/cvmfs-prepub-publish.yml`, `bits-certify.sh`,
`.gitlab-ci.yml`, at `d1906ee`):

| Command | How its result is used |
|---|---|
| `bits build` | its exit code becomes the job's; only zero or not is tested |
| `bits cvmfs publish` | zero or not. Also `bits cvmfs publish --help` is searched for `--require-signed-installed` |
| `bits cvmfs-path` | its output, and zero or not |
| `bits certify` | zero or not; a failure is reported and the job goes on |
| `bits prune` | ignored (`\|\| true`). One call passes `--store`, the old spelling |
| `bits architecture` | its output |

No caller reads a particular non-zero code, so 75 (D-4) can be used anywhere.

Texts that are matched:

| Reader | Text |
|---|---|
| `console-backend/…/orch/failures.py` | `BUILD FAILED: <package>@<version>`; a line `bits: <version>`; the log prefix `ERROR:` / `CRITICAL:` with an optional time; the block ends `Environment:`, `Development Packages:`, `Next Steps` |
| bits-console's pipeline | drops log lines matching `:WARNING:.*Ignoring dangling` |
| bits itself | the "missing system requirements" message tells the user to run `bitsDoctor` (`build.py`); it changes with step 9.5 |

### The review's figures today (step 0.6)

| Figure | 26 November | Now |
|---|---|---|
| `doBuild` | about 2,600 lines | 1,305; `build_one_package` (1,082) was split off since |
| Functions above 150 lines | not counted | 22 |
| `getattr(args, …)` | 369 | 380 in 24 files |
| `dieOnError(` / `sys.exit(` / `raise SystemExit` / `parser.error(` | 112 / 70 / 54 / 86 | 113 / 69 / 62 / 85 |
| `print(` | 148 | 153 in 22 files |
| `except` handlers; `except Exception`; only `pass` or `continue` | 621; 215; 112 | 660; 219; 118 |
| Exception classes | 16 | 18 |
| `json.load(s)` | 49 in 29 files | 72 in 39 |
| `hashlib.sha256(` | 11 files | 22 |
| `os.replace(` | 14 files | 15 |
| `subprocess.` | 24 files | 25 |
| `doX` functions | 27 | 30 |
| Comment blocks above 5 lines; docstrings above 5 | 140; 359 | 138; 352 |

Already there, so the steps that name them start from an existing function:
`checksum.checksum_file` (2.2), `cvmfs_publish.unpack_package` (2.4), `sync.store_urls`
(2.8), `cmd.secret_free_env` and `cmd.credential_free_env` (2.7),
`cvmfs_publish.certified_tarball` (3.1). Not there yet: `write_atomic`,
`safe_relpath`, `s3_endpoint`, `s3_client`, `BitsError`.

Phase 5 is smaller than planned: half of `doBuild` is already a function of its own.
Its steps apply to `doBuild` and to `build_one_package`.

## Phase 1 — One way to fail (small, in place)

Makes every later step safer: a failure becomes an exception the tests can see.

| Step | Patch | State |
|---|---|---|
| 1.1 | `bits_helpers/errors.py`: `BitsError(message, exit_code=None, hint=None)`, `UsageError` (2), `Unavailable` (75), `Refused` (1); `report(exc)` logs it and returns the code. A code outside 1 to 255 is ignored | done |
| 1.2 | The dispatcher in `bitsBuild` catches `BitsError`: message, hint, its exit code; the traceback goes to `--debug` | done |
| 1.2a | Ctrl-C exits 130, not 1 | done |
| 1.2b | Any other exception keeps its traceback and exit 1 (decided 2026-12-02: in a job log the traceback is the clue) | decided; no change |
| 1.2c | Ctrl-C never prints a traceback: `errors.quiet_interrupt()`, called first by `bitsBuild`, `bitsStore`, `bitsModules` and the ten Python one-liners of `bits` | done |
| 1.4 | Seven failure classes get `BitsError` as base: `StoreWriteError`, `CertifyError` (and `CertifyConflict`), `ReleaseError`, `RequestError`, `SpecError`, `SCMError`, `SourceUploadError`. One that escapes `bitsBuild` prints its message, not a traceback | done |
| 1.4a | `BitsError` takes `exit_code` and `hint` by name only | done |
| 1.4b | `MalformedUrl` (`download.py`): a failure nobody catches, with its own constructor and "ERROR:" in its text. To become a `BitsError` in a patch of its own | done 2026-12-05 with step 7.5b: it is an `InvalidValue`, and its text has no "ERROR:" |

Not made `BitsError`s, on purpose:

- **Signals, not failures:** `FastPathUnavailable`, `AlreadyPublished`, `Unsupported`,
  `Unknown`, `NeedsHand`, `UntrackedChangesError`, `PartialDownloadError`. Each is
  caught by its caller to choose another path; a later `except BitsError` must not
  catch them.
- **`StageError`** (and `PrepareTimeout`): `cvmfs/stage.py` is also imported on its
  own, outside the package (`cvmfs-testbed` does), so it cannot depend on
  `bits_helpers.errors`.

**Step 1.3 is moved to phase 7 (as 7.8).** `dieOnError` cannot raise `BitsError` yet.
`BitsError` is an `Exception`; `dieOnError` today ends the program with `SystemExit`,
which the 219 `except Exception` handlers do not catch. Changing it now would let
those handlers swallow fatal errors, and 173 tests assert `SystemExit`. It becomes
safe after steps 7.3 and 7.4 have gone through the handlers.

For the same reason, a rule for every later patch: **where a `raise BitsError` is
added, the call chain above it is checked for `except Exception`**, and for worker
threads, which pass an exception on only when the caller asks for the result.
`Refused` matters most: a broad handler that logs and goes on turns "no" into "yes".

Noted for step 6.5: `doParseArgs()` runs before the dispatcher's `try`, so a
`UsageError` raised while parsing would not be caught there. Done after 6.4: `main()`
reports a `BitsError` from parsing. Only that: moving the whole call inside the `try` would
make Ctrl-C while parsing silent, since the logger has no level yet.

## Phase 2 — One copy of each small helper

Each row: add or pick the one function, replace the copies module by module, delete
them. Behaviour changes only where the row says so.

| Step | Helper | Replaces | Changes behaviour? |
|---|---|---|---|
| 2.1 | `files.write_atomic(path, data, mode)` with a temporary name of its own per writer. **Done** for `checksum`, `store_integrity`, `download` (both), `crates_registry`, `trust`, `store_cache`, `certify` (digest cache), `manifest` and `cvmfs_publish` (relocation; keeps the file's mode, setuid and setgid included) | the pattern in 14 files | the three fixed temporary names (`.sha256.tmp`, ledger `.tmp`, ETag `.part`) are gone |
| 2.2 | `checksum.file_hexdigest(path)` is the one loop that hashes a file; `checksum_file` adds the `sha256:` prefix. **Done** for `fetch_cache`, `packed_ledger`, `prepub` (`sha256_file` removed) and the publish fingerprint. Not files, left as they are: the four loops that hash an S3 object as it is read (`certify`, `stale_boms`, `sync`, `bitsStore`) and everything that hashes a string | 3 private copies and 1 inline loop | no |
| 2.3 | `files.safe_relpath(p)`: not empty, not absolute, no `..` component, no NUL, `\` counts as a separator. **Done** for `cvmfs_publish._list_tree` (which already refused `..`), `preload_bundle` and `cvmfs_import`. `fetch_cache._safe_path` is stricter and stays; the tar member check in `workarea` goes with 2.4 | 3 private checks | each site also refuses a NUL and a backslash that climbs out or starts the path |
| 2.4 | **Nothing to do.** Every unpack already has a tar-slip guard: package tarballs in `cvmfs_publish.unpack_package` (also used by `publish.py`) and in `build_template.sh`; source archives in `workarea` (which also checks link targets). `cvmfs_import` and `reuse_symlinks` no longer unpack. The guards stay where they are | — | no |
| 2.5 | **Dropped.** The retry and polling loops (27 `sleep` calls in 15 files) share a skeleton but differ in what counts as a failure, what is logged and how they end; one `retry(fn, …)` would turn each body into a closure and be more code than it replaces. They stay as they are | — | no |
| 2.6 | **Reduced.** Every `urlopen` and `requests` call already had a timeout except the PyPI lookup of a pip source, which now has one. No shared `http.get`: the calls go to different services with their own TLS settings, sessions, sign-in and error handling, and none can be proven here against the real service | one missing timeout | yes: that lookup fails after 120 s where it could hang |
| 2.7 | **Reduced to a guard test.** The 11 places that run recipe or package code already pass a credential-free environment; the other 76 calls are bits' own tools (`git`, `tar`, `rsync`, `s3cmd`, `gpg`, …) and need the caller's, so a cleaned default in `cmd.py` would be wrong. `tests/test_command_env.py` fails when a command is run without `env=` at a place not on its reviewed list | — | no |
| 2.8 | **Passed over for now.** `store_urls()` is already the only parser of a store list, and all three S3 clients take their settings from `sync.s3_settings`. Two possible improvements, not done: (a) `sync.s3_endpoint(explicit)`, one copy of the endpoint order; `build.stores_trust_manifest_srcs` has its own, which does not read the endpoint from the keys file, so trust manifests are sought at the site default when the endpoint is only there; (b) `sync.s3_client(settings, config)`, the argument building the three clients repeat; the compliance client would then also pass the bucket's region | — | (a) and (b) would each change behaviour slightly |

Not `write_atomic`'s job, and left as they are: downloads streamed to a temporary
file and renamed (`bits_store_sync`, `source_store`, `download.fetch_fresh`), moves
(`fetch_cache`, `packed_ledger`, `rpm`), the signed manifest with its signature
(`certify`), the `latest` link (`manifest`), and `store_login`, whose files are
opened before they are written.

Found while doing 2.1, not changed: `trust.check_sequence` treats an unreadable
state file as "no state" and starts again, with a warning. A crash that leaves that
file empty therefore switches the rollback check off for that key. `write_atomic`
does not `fsync`; neither did the code it replaces.

## Phase 3 — One definition of each shared idea

| Step | Patch | Order inside the step |
|---|---|---|
| 3.1 | **No change.** `bits publish PACKAGE` now goes through `cvmfs_publish.certified_tarball`, so the unchecked path is closed. The build's reuse gate decides separately on purpose: other sources (packed ledger, a private store's signature) and another policy (discard and rebuild) | — |
| 3.2 | **Done, reduced: no dataclass.** `utilities.tarball_name(spec, arch)` names a tarball; `store_integrity`, `build`, `sync`, `bits_store_sync`, `doctor` and `publish` use it. The store and links paths written by hand in `cleanup`, `sandbox`, `status`, `cvmfs_publish`, `doctor`, `publish` and `build` come from `resolve_store_path` / `resolve_links_path`. Left: names put together from parts that are not a spec (`rev_index`, `plan`, `publish PACKAGE`, the shell templates in `sync`), and globs and key prefixes (`cleanup`, `gc`, `clean`) | a table test first; one group of modules per patch |
| 3.3 | **Postponed.** 73 `json.load` calls in 40 files, each reader checking different things: needs its own survey, reader by reader. Nothing later depends on it | — |
| 3.4 | **Not done.** A base class with shared defaults exists (`RemoteSync`). Rewriting the five backends cannot be proven without running each against a real store | — |
| 3.5 | **No change.** `build_args.py` lives only in the backend and bits-console's CI checks it. The copies left (`_groups_of`, `_norm_sha256`, `_GROUP_RE`) are small, and the two normalisers accept slightly different input | — |


## Phase 4 — Settings objects instead of `args`

| Step | Patch |
|---|---|
| 4.1 | **Not needed as planned.** `BuildConfig` (`build_config.py`) already holds 27 build settings, filled once from `args`. No store, trust or sandbox dataclass: the modules they were for take plain values |
| 4.2 | **Done.** `build.load_trusted_reuse_index(sources, work_dir, accept_groups, guessed, write_store)` returns the index with what verified and what did not. `trusted_reuse_index(args, work_dir)` is the build's wrapper that keeps the result. `signed_index` and `cvmfs release` call the plain function; their stand-in namespaces are gone |
| 4.3 | **Already so.** `sync.py` reads nothing from `args`; `remote_from_url` takes plain values |
| 4.4 | **Already so.** `sandbox.py` reads nothing from `args` |
| 4.5 | **Not as a sweep; with phase 5.** 380 `getattr(args, …)` on 181 names, 127 in `build.py`. The 14 names read with more than one default are deliberate (`None` asks whether the option was given). Each function takes `cfg` when phase 5 moves it out of `build.py` |

## Phase 5 — `build.py`: `doBuild` as a list of calls

One block per patch, each a function that takes what it reads and returns what it
produces. No new module-level state.

| Step | Block of `doBuild` (its 14 blocks, measured 2026-12-03) | Lines | State |
|---|---|---|---|
| 5.0 | `system_option` and `truthy` as module functions (five blocks used the closures) | | done |
| 5.1 | Trust set-up → `resolve_trust_options(args, defaultsMeta)` | 52 | done |
| 5.2 | Scheduling and reuse policy → `resolve_scheduling_options`, `resolve_reuse_policy` | 46 | done |
| 5.3 | Options from the defaults' `system:` section → `resolve_publish_templates`, `resolve_run_options`, `resolve_resource_options`, `resolve_store_options` | 124 | done |
| 5.4 | `--reuse-from` → `resolve_reuse_source` (returns the policy given with it), `import_reuse_overlay`. The 15 lines that resolve the CVMFS layout stay in `doBuild` | 87 | done |
| 5.5 | The store helper → `open_stores(args)`, which returns it. The settings object is one line and stays | 20 | done |
| 5.6 | The end → `run_checksum_phase`, `report_build_done`, `finish_manifest`. The test report (3 lines) stays | 94 | done |
| 5.7 | Nine blocks that move as they are → `locate_recipes`, `resolve_architecture`, `identify_recipes`, `prepare_environment`, `start_manifest`, `announce_build`, `start_host_monitor`, `make_scheduler`, `start_prefetch` | 261 | done |
| 5.7b | Between the three places where `doBuild` ends early (nothing to build, a build plugin, a dry run), which stay in `doBuild` → `compute_full_requires`, `record_brewfile`, `plan_what_to_build` | 84 | done |
| 5.7c | The package list and what follows it → `resolve_packages` (the whole container block and the two stops after it), `prepare_specs` | 103 | done |
| 5.7d | Development packages, sources and hashes → `find_devel_packages`, `announce_build_order`, `warn_untracked_dependencies`, `set_sources`, `resolve_hash_inputs` (with its nested function; one line added so it can return the branch for an empty order) | 143 | done |
| 5.7e | The last two → `load_defaults` (with the reader function the two parses share), `run_scheduled_builds` (the same text four spaces to the left). **`doBuild` is done:** 212 lines, 119 of them code, the rest comments. What stays in it: the three early exits, the loop context and the loop itself. `identify_recipes` returns a value `doBuild` no longer uses | 113 | done |
| 5.8 | `build_one_package` (1,082 lines, eleven steps, seven early returns). **Done:** the last three steps before the hand-over → `prepare_build_script`, `package_environment`, `package_build_command` | 321 | started |
| 5.8b | Without an early return: hashes → `compute_package_hashes`; the shared-architecture warning → `warn_shared_with_arch_deps`; tarball links, build family and the revision → `pick_revision` (188 lines, moved together because they share local names; to be split when it is next touched); the hand-over → `schedule_package_build`. Left for later: `mainBuildFamily` is set in `pick_revision` and never read; the `packages` field of `_BuildLoopCtx` is no longer read | 224 | done 2026-12-03 |
| 5.8c | The steps that can settle a package return true and `build_one_package` returns: `reuse_from_symlinks`, `reuse_from_overlay`, `devel_package_unchanged`, `use_installed_or_clear`, `find_reusable_tarball` (made of `fetch_cached_tarball`, `gate_tarball_by_signature`, `fall_back_to_local_hash`), `requeue_skipped_dependencies` (takes the loop context). `handle_already_installed` is a module function; `link_devel_builds` moved as it is. Left for later: `handle_already_installed` has an unreachable branch (incremental recipe of a development package); the symlink step reports a manifest error as "Cannot symlink package" | 470 | done 2026-12-03 |
| 5.9 | Functions that belong together move to a module of their own, which must not import `build.py` back; no compatibility names are kept in `build.py`, so a stale reference fails loudly. `build_checksums.py` (7 functions), `build_failure.py` (8), `build_trust.py` (14), `build_options.py` (11), `build_revision.py` (12), `build_package.py` (15), `build_reuse.py` (9); eight small helpers to `utilities.py` and one to `manifest.py`. `build.py` 5,473 → 2,595 lines: the build loop and what it calls directly. Each move was checked with `scripts/bits/reorg-stale-patches.py`: no test patches on `build` a name a moved function uses | 2,878 | done 2026-12-04 |
| 5.9b | Found on the way, left: nothing tests what `trusted_reuse_records` returns when there are records; the tests leave their temporary directories behind (about 250 per run); `SandboxedEnvironment` is imported in `build.py` and not used; `test_coverDoBuild` needs a patch per module for each name it replaces | | open |

For `build_one_package` the dry run proves nothing (it stops before). Instead the mocked builds
of `tests/test_build.py` are recorded before and after: every file written (three complete
`build.sh`, 106 kB) and every build command with its environment must be identical
(`scripts/bits/reorg-golden-build.sh` in the workspace).

Each patch moves text as it is; a function takes `args` and what it reads. Proof beyond the
usual: a dry run (`bits build --dry-run --debug cppgsl`) compared before and after, its log
normalised for times, order and version. The dry run runs the blocks up to the plan for real.

Target: no function above 150 lines. Extra proof: where the build script text could
change, it is compared before and after.

## Phase 6 — Commands (needs a quiet branch)

Rule: the library in `x.py`, taking no `args`; the command in `x_cmd.py`, holding
`doX(args, parser)` and its options, nothing reusable.

Agreed 2026-12-04: the split into `x.py` and `x_cmd.py` is made only for the eight modules
that other modules import (publish, certify, cleanup, status, deps, sbom, doctor, brew);
6.4 moves to phase 7, with the error type it needs.

| Step | Patch |
|---|---|
| 6.0 | Each command's options next to the command (was part of 6.3, done first: the biggest gain). The six pieces several commands share go to `args_common.py`; `doParseArgs` imports the option functions when it builds the parser. **Done** for clean, init, verify, stats, import, cvmfs-path, rpm, compliance, checksums, upgrade and build (`build_options.py`): `args.py` 2,720 → 1,648 lines. The options of prune, deps, doctor, brew, status, publish, certify, sign and sbom move with their command in 6.1 and 6.2. Left as found: the moved functions are 2-space in modules that are 4-space (phase 8) |
| 6.0b | The pattern for a command with a library, settled on the two smallest: `brew_cmd.py` (`doBrew`, its helper, its options) and `sbom_cmd.py` (`doSbom`, its options); `brew.py` and `sbom.py` are libraries. A function that comes from a 4-space module is re-indented to two spaces for the new file, with the parsed function unchanged (`scripts/bits/reorg-reindent.py`; it converts all 53 four-space modules to the same program, ready for phase 8). **Done** |
| 6.0c | The same split for deps, status, doctor and prune: `deps_cmd.py`, `status_cmd.py`, `doctor_cmd.py`, `prune_cmd.py` (the command of `cleanup.py`, named after what people type). Each holds the command function, the functions only it uses for output, and its options; `deps.py`, `status.py`, `doctor.py` and `cleanup.py` are libraries. `args.py` 2,720 → 1,166 lines. Tools: `reorg-move-between-modules.py`, `reorg-retarget-tests.py`, `reorg-stale-patches.py` (now for any module). **Done** |
| 6.1 | `publish.py` held two commands: `doPublish` with what only it uses → `publish_cmd.py`, `doCertify` with what only it uses → `certify_cmd.py`, each with its options. `publish.py` (1,147 → 696 lines) keeps what both share and what other modules import. **Done** |
| 6.2 | `certify.py` held `bits sign`: `doSign`, the two functions that report through its parser and its options → `sign_cmd.py`. `certify.py` (976 → 806 lines) keeps the signing itself; it is the library of `bits sign`, not of `bits certify`, which is worth a rename in phase 9. sbom, deps, status, doctor, prune and brew were done in 6.0b and 6.0c; compliance, verify, rpm, stats, clean, init, checksums, upgrade, import and cvmfs-path are not split (nothing imports them). **Done** |
| 6.3 | The remaining commands: their options moved in 6.0; they are not split. `args.py` keeps the shared context, `doParseArgs` and `finaliseArgs`. **Done** |
| 6.4 | Every `doX` returns nothing and raises `BitsError` on failure, and no `sys.exit(n)` is left in a command (agreed 2026-12-04); its line in the dispatcher becomes a plain call. Exit codes stay as they are. Order: deps, brew, import, cvmfs-path (**done**: no bools) → clean, prune, init (**done**: no `sys.exit`; `retention_sweep` raises `Refused`) → the commands whose code is a result: sbom, compliance, checksums (**done**: a `BitsError` with the code and one line saying how many), then verify, doctor, upgrade (**done**: the documented codes travel in the `BitsError`) → rpm, stats, publish (**done**; `publish._find_installroot` and what `cvmfs_publish.py` raises as `SystemExit` are libraries: step 7.1) → build (**done**: the Brewfile stop) → the dispatcher as a table (**done**: `cli.COMMANDS`; an action without a function is a `UsageError`). **6.4 is done**; what is left of `sys.exit` is `dieOnError` (7.8) and the libraries (7.1) |
| 6.5 | The dispatcher moved to `bits_helpers/cli.py` as it is: `doMain`, and what ran under `__main__` as `main()`. `bitsBuild` imports `main` and calls it. One line differs: `requirements.txt`, named when a Python module is missing, is looked up beside the package. Found on the way: the parser rejects `--profile`, so the profiler in `main()` cannot be started. **Done** |

Extra proof for 6.1–6.3: `--help` of the command is identical.

## Phase 7 — Finish error handling and reporting

| Step | Patch |
|---|---|
| 7.1a | Before any library raises: every entry point reports a `BitsError`. `errors.run(main)` in the ten one-liners of `bits`, `bitsStore`, `bitsModules`, eleven `__main__` blocks and the `cvmfs-stage` subprocess. **Done** |
| 7.1b | `cvmfs_publish.py`: its 31 `raise SystemExit` are 19 `BitsError` and 12 `Refused`; `NotCertified` is a `Refused`. Before converting a module, `scripts/bits/reorg-audit-raises.py MODULE` lists the handlers above each raise: a module is converted only when none catches `Exception` alone, and a handler that names `SystemExit` alone gets `BitsError` too. A function called through a variable is not seen by the tool and is looked for by hand. **Done** |
| 7.1c | `publish.py` (8 of 11) and `prepub.py` (6 of 6). Left in `publish.py`, on purpose: `_normalize_s3_store` (2), which `bits compliance` calls under `except Exception`, so a `BitsError` there would be listed as an audit issue and the run would go on; and one `sys.exit` inside a `try … except Exception: warning` near the end of `_publish_from_manifest`, where a `BitsError` would let a refused publish pass. **Done** |
| 7.1d | `sign_console.py` (14) and `store_login.py` (10): 7 `Refused`, 17 `BitsError`. The two `except SystemExit` around the https check (`bits logout`, `orchestrated.Console.check`) are `except Refused`. **Done** |
| 7.1e | `trace.py` (4) and `store_integrity.py` (2: a tarball that fails its ledger check is `Refused`). **Done** |
| 7.1 | **Closed 2026-12-04.** `raise SystemExit` and `sys.exit` in libraries are `BitsError` or `Refused`: 75 places in seven modules (7.1b to 7.1e). Left on purpose, each because a handler above it catches `Exception` and would turn the stop into "logged and carried on", or because the audit cannot follow the call: `publish.py` 3 (see 7.1c), `site.py` 2 and `defaults.py` 2 (a broken site or defaults file, read under `except Exception` by `bits compliance`, `recipeSourceLabel` and `publish._system_from_manifest`), `container_engine.py` 1 (reached from the monitor thread under `except Exception`), `sync.py` 2 (in a method, called through objects, among the `dieOnError` calls that stay). `upload_cmd.py` is an entry point and keeps its 3 |
| 7.2a | The four warnings outside `cvmfs_publish.py` and the subprocess entry points (`args`, `bits_use`, `sign_console`, `store_login`) are `warning()`; three stderr writes that pass on a tool's output or a notice are marked `# output`. Not done by design: `cvmfs_stage_cmd.py` and `upload_cmd.py` (their stderr is read by the parent, one phrase decides a retry), `cvmfs_catalog.py` (exit-code contract with the launcher), and the `ERROR:` text inside `download.MalformedUrl` (goes with 7.5). **Done** |
| 7.2b | `cvmfs_publish.py`: 11 warnings are `warning()` (a `[publish] …` line gains `WARNING: `, agreed 2026-12-04); 10 progress lines keep their text through `_say()`, the module's one stderr write. Not `info()`: `bits cvmfs publish` sets no log level, and setting one would also show every library's `info` lines. **Done** |
| 7.2c | The 138 writes to stdout, read one by one: 126 are a command's result or its dialogue and stay. One was a warning (`psutil` missing) and is `warning()` now. **Done**. Of the eleven messages on stdout, five are converted (decided 2026-12-04): the monitor's three and two of the scheduler's. Staying on stdout: the five answers of `bits cvmfs show/platforms/summary` ("not found" is the reply to the question asked) and the scheduler's internal log helper |
| 7.2d | No `# output` marker on each line (decided 2026-12-04): `tests/test_direct_output.py` holds the reviewed count of direct writes per file, to stdout and to stderr, as `tests/test_command_env.py` does for commands. **Done**; this is the `print(` part of 7.7. **7.2 is done** |
| 7.2 | `print(…, file=sys.stderr)`, `sys.stderr.write` and literal `"WARNING: …"` → the logger. A `print` that is the command's output stays, marked `# output` |
| 7.3a | Trust: a `key-policy.json` that cannot be read or understood is refused (it was skipped like a missing one, which lifted its restrictions); build, prune and console-backend let that refusal through. A key file that cannot be used is named at debug level; a malformed key id in a signature is no longer a traceback. **Done** |
| 7.3b | The 59 silent handlers that caught `Exception`, read one by one: 14 narrowed to the error they expect, 12 name the error at debug level (three of them among the narrowed), one `try` around calls that never raise removed, the rest say in one line why they are broad. **Done**: 144 silent handlers are left, 34 of them broad, each with its reason. The 110 that name a type (`OSError`, `ValueError` around one file or one conversion) stay as they are |
| 7.3 | The handlers that only `pass` or `continue`: narrow the type, or log at debug, or keep with a one-line reason. Trust, store and publish code first. **Done 2026-12-05** |
| 7.4 | `except Exception`: narrower, or kept at a boundary and logging the object. **Done 2026-12-05.** Of 229 such handlers, 179 already logged, kept, converted or re-raised the error, or were the silent ones of 7.3. The other 50 used a default and dropped it: 10 are narrowed, 9 name the error at debug level, 19 say in one line why they are broad, the rest already did. 219 are left. Narrowing was kept to handlers around one call with a known set of errors: a broad handler around an optional import or untrusted input is right as it is |
| 7.5a | `errors.InvalidValue` (a `BitsError` and a `ValueError`) and `errors.ToolFailed` (a `BitsError` and a `RuntimeError`), agreed 2026-12-05: 119 handlers in bits name `ValueError`, and console-backend retries on `RuntimeError`, so a plain `BitsError` would stop being caught. First use: `trust.py` (a key that is not Ed25519 or not PEM, the sign proxy's failures). **Done** |
| 7.5b | The rest, one command at a time, and only where a command line is seen to end in a traceback first: of 100 such raises most are already caught and turned into a usage error by their command (`bits checksums`, `sbom`, `cvmfs-path`, `publish`, `sign --require-approval`). Two more did end in a traceback: a source that is not a URL in a build (`download.MalformedUrl` is an `InvalidValue` now, without its literal `ERROR: `) and `bits preload` on a tree outside `/cvmfs`. **Done**. Left: `bits sign --key` with a file that does not exist (`FileNotFoundError`: an `OSError` cannot also be a `BitsError`) |
| 7.5 | `ValueError` / `RuntimeError` raised for failures the user reads → `BitsError`. **Done 2026-12-05** |
| 7.6 | One end-of-run summary for per-package failures, used by build, publish, cleanup and sign. **Done 2026-12-05, without a shared summary:** the four were compared and only publish had a gap. The build has its own summary (logs, excerpts, skipped dependents); prune has no per-package failure a user must act on; sign stops on a real failure and already counts what it drops. `bits publish` now ends on one error that names the packages not uploaded (five, then "and N more") |
| 7.7 | A test that fails on a new `sys.exit`, `raise SystemExit`, `print(` or `except Exception` outside a shrinking list of files. **Done 2026-12-05**: `tests/test_direct_output.py` (step 7.2d) for the writes, `tests/test_exits_and_handlers.py` for the rest, each with a reviewed count per file: 24 ways out of the process in 9 files, 219 broad handlers in 67. `dieOnError` calls are not counted (step 7.8) |
| 7.8 | `dieOnError` raises `BitsError`. **Left as it is (decided 2026-12-04):** 113 calls in 28 modules; 17 handlers catch `SystemExit` because of it and would stop catching, and about 69 `except Exception` handlers in those modules would start catching a failure that passes through them today |

Security checks fail closed throughout: a check that cannot be made raises `Refused`
or `Unavailable`; continuing needs an option whose name says so.

## Phase 8 — Directories and indentation (needs a quiet branch)

Decided 2026-12-05: the package is renamed to `bits` and moves to `src/bits`; the
launchers stay in the repository root; console-backend stays where it is, as a
separate distribution. The earlier phases above say `bits_helpers`, the name the
code had when they were done.

A directory is made when three or more modules share a subject, at any level
(`build/scheduling`), and never for two.

One package per patch: `git mv` to the final path under `src/bits`, then the import
lines. No stub per module: the temporary `bits_helpers` alias in the root is `bits` under
another name (`bits_helpers.store.sync`); a module's old flat path is gone when it moves. Where a package would have the name of a module, the module gets a name inside the
package and the `__init__.py` stays empty (`trust/signatures`, `compliance/audit`,
`build/run`). The one exception is a package's base class: it is the `__init__.py`
(`bits.scm` is `SCM`, `bits.scm.git` is `Git`) when it imports nothing heavy
(`scm` imports only `bits.errors`).

| Step | Package | Contents |
|---|---|---|
| 8.0a | — | `paths.bits_dir()` and `PACKAGE_DIR` say where bits and its helper scripts are; the build template finds its scripts through `BITS_HELPERS_DIR`. `BITS_SCRIPT_DIR` keeps its meaning: where the `bits` launcher is. **Done** |
| 8.0b | `src/bits/` | `bits_helpers` → `src/bits`, imported as `bits`; `pyproject.toml`, the launchers and the docs follow; `bits_helpers` in the root is a temporary alias that gives the same module objects. **Done** |
| 8.0c | — | The tests and console-backend import `bits`. **Done**: console-backend needs `src/` on `PYTHONPATH` (`bits-services/docker-compose.yml`); its health reply keeps the key `bits_helpers` |
| 8.0d | — | The other repositories no longer use the old name (`bits-services`, `cvmfs-bits`, `cvmfs-testbed`, `bits.bits`, `bits-console`, `atlas.bits`, `lhcb.bits`), and the alias is gone. **Done**. `bits_helpers/` stays as two files, for good: `bits_helpers.utilities` with `yamlLoad` and `yamlDump`, which the generators of `cms.bits` import |
| 8.1 | `src/bits/store/` | `sync` (the backends), `bits_store_sync`, `source_store`, `checksum_store`, `rev_index`, `packed_ledger`, and `store_cache`, `store_integrity`, `store_login`, `store_stats` without their prefix (`store/cache` …). **Done**: every reference follows in the same patch (`scripts/bits/reorg-move-to-package.py` in the workspace); the three tests that count per file now look into sub-packages, which brought `overlay/` under them for the first time |
| 8.2 | `src/bits/trust/` | `trust` → `trust/signatures`, and `certify`, `sign_console`, `orchestrated`, `httpsig`, `forge`. **Done**. The package's `__init__.py` is empty (decided 2026-12-05, replacing "the module becomes the `__init__.py`"): `signatures` loads the cryptography library, and `orchestrated`, `httpsig` and `forge` must not need it. Callers keep the name they used: `from bits.trust import signatures as trust` |
| 8.3 | `src/bits/cvmfs/` | the `cvmfs_*` modules without the prefix, `prepub`. **Done**. Two take another name: `cvmfs_import` → `cvmfs/importer` (`import` is a keyword) and `cvmfs_inspect` → `cvmfs/inspection` (an `inspect.py` would hide the standard library when a file beside it runs as a script). `stage.py` imported on its own on a publisher needs `catalog.py` beside it |
| 8.4a | `src/bits/build/` | `build` → `build/run` (the `bits build` command), the `build_*` modules without the prefix (`build_trust` → `build/trusted_reuse`: it is the build's use of `bits.trust`, not more trust), and `workarea`, `sandbox`, `download`, `reuse_symlinks`. **Done**. `.gitignore` ignored every `build`; it now ignores `/build` |
| 8.4b | `src/bits/build/scripts/` | the shell scripts (`build_template.sh`, `relocate-*.sh`, `relativize-configs.sh`, `view-list.sh`) **Done**. `paths.SCRIPTS_DIR` is where they are and what `BITS_HELPERS_DIR` is set to; `pyproject.toml` packages `build/scripts/*.sh` |
| 8.4c | `src/bits/scm/` | `scm` (the base class) is the `__init__.py`; `git`, `sl`, `git_mirror`. **Done** |
| 8.5 | `src/bits/compliance/` | `compliance` → `compliance/audit`, and `notice`, `sbom`, `spdx_ids`. **Done**. The commands (`sbom_cmd`) stay with the other commands |
| 8.5a | `src/bits/store/` | also `gc`, `stale_boms`, `source_upload`, `upload_cmd`: they act on the store and nothing else. **Done** |
| 8.5b | `src/bits/cvmfs/` | also `preload_cmd` → `cvmfs/preload`, `preload_bundle`, `modulefile_env`. **Done**. No `cvmfs/preload/` directory: two modules |
| 8.5c | `src/bits/build/scheduling/` | `scheduler`, `resource_manager`, `nice_ladder`, `memory`: the layer between `build/run` and the builders. **Done** |
| 8.5d | `src/bits/build/` | also `fetch_cache`, `initdotsh`, `pip_pins`, `crates_registry`, `pypi_index`, `reuse_report`, `test_results`: only the build uses them. **Done** |
| 8.5e | `src/bits/recipes/` | `recipe` → `recipes/reader`, and `defaults`, `packages`, `matchers`, `repo_provider`. **Done** |
| 8.5f | `src/bits/monitoring/` | `monitor` → `monitoring/host`, `progress` → `monitoring/commit_status` (not `build/progress`), and `resource_monitor`, `metrics`, `beacon`. **Done** |
| 8.5g | `src/bits/commands/` | `bits NAME` is `commands/NAME.py`: the thirteen `*_cmd` modules without the suffix, and `clean`, `init`, `rpm`, `stats`, `verify`, `trace`, `bits_use` → `commands/use`, `args_common` → `commands/shared_options` (not merged into `args`, which imports every command). **Done**. The commands of a package stay in it (`cvmfs/import_cmd`, `cvmfs/stage_cmd`, `cvmfs/preload`, `compliance/audit`); `view` is not a package, since its commands are here. `bits doctor` is three modules and so a directory, `commands/doctor/` (`command`, `checks`, `setup`) |
| 8.5h | `site.d/` | The site configuration is one directory, the first of `$BITS_SITE_DIR`, `~/.bits/site.d`, `/etc/bits/site.d` and `site.d/` beside the `bits` script, which holds what the package held (`00-bits.yaml`, `10-CERN.yaml`). Directories are no longer merged, `~/.config/bits/site.d` is no longer read, and a pip-installed bits ships no site files. A `$BITS_SITE_DIR` that is not a directory stops bits (`site.py` has 3 exits now, for the reason of the other two). **Done** |
| 8.5i | — | One place makes a boto3 client: `store.sync.s3_client(settings, anonymous, **config)`. The store backend, `bits doctor` and `bits compliance` built their own; they pass only what differs (pool, timeouts, anonymous). `bits compliance` now honours a bucket's region, and all three set the checksum options. **Done** |
| 8.5j | — | `bits overlay lcg --entries FILE` and `--add NAME=DIR`: the `lcg-view` recipes of `atlas.bits` and `lhcb.bits` imported `bits_helpers.overlay.lcg` to write that file themselves. The overlay's messages go through the logger. **Done** |
| 8.6 | `pyproject.toml` finds the new packages and still packages the `.sh` files; an installed copy is tested, not only the checkout. A wheel was built and installed: every tracked file of the package is in it, the tests pass against it, a build gives the same hash. `bitsStore` was not installed, so `bits store` failed there: now in `script-files`. The commands `bits` starts with `python3 -c` (store, use, cvmfs, overlay, preload) took `python3` from PATH, so a virtual environment that is not activated did not find the package: `bits` and `bitsStore` run the `python3` beside them when there is one (not pipx, whose scripts are links). **Done** |
| 8.7 | Imports inside functions: 185 of 650 moved to the top (`src/bits` 168, `console-backend` 17): the standard library, `requests`, `yaml`, and in `src/bits` our own modules imported as modules. The rest stay, by the rules below. **Done** |
| 8.8 | Indentation to 2 spaces (D-2): one patch per package, whitespace only. `src/bits` (11 patches), then `console-backend` (3). Test files are not converted. **Done** |

What stays inside a function after 8.7, and why (the rule is in `AGENTS.md`), 465 imports:
a name imported from another module of ours (257): the tests replace such a name where it
is defined, and a value (`TOKEN_FILE`, `PACKAGE_DIR`) is read when used, not at start;
`console-backend`'s imports of its own modules (45) and of `bits` (32), loaded where used;
an import inside `try` (45); `bits.trust` (27): it needs `cryptography`, whose absence is
reported, not fatal; the command modules in `args.py` (23), imported when the parser is
built; `boto3`, `botocore`, `psutil`, `qrcode`, `setuptools_scm`, `distro`, `uvicorn` (23),
loaded on use; a standard-library name the tests replace in its module (7); the profiler
in `cli.py` (3); `pwd` (2); one marked lazy by its comment. Moving the 257 names needs 61
patch targets in 28 test files retargeted and each remaining failure understood; the tools
for that are `scripts/bits/reorg-hoist-*.py` in the workspace.

Proof for 8.8, per file: the syntax tree is the same before and after
(`ast.dump` of both versions is equal, docstrings compared without their margin), and
the tests pass. Multi-line strings that are not docstrings are data and are not touched. `reuse_symlinks.py` is a covered file
with 4 spaces: its patch updates `COVERED_SHA256`. The conversion commits are listed
in `.git-blame-ignore-revs` so `git blame` skips them. `AGENTS.md` and the comment in
`pyproject.toml` already ask for 2 spaces; `ruff format` stays off.

8.4 moves the covered files: the checksum update and the "builds unchanged"
statement are in that patch.

## Phase 9 — Names, comments, scripts

| Step | Patch |
|---|---|
| 9.1 | The naming rule (snake_case; classes CapWords; constants UPPER_SNAKE) in `AGENTS.md`, next to the indentation rule, which now says 2 spaces throughout. **Done** |
| 9.2 | Renames, one patch per area: the commands' functions (`bits_<command>`, the tables above), the build, the SCM methods, the recipes, the rest; 116 functions and methods, every use in the code, the tests, comments and messages. `bits_helpers.utilities` keeps `yamlLoad` and `yamlDump`. The store client's `remoteStore` and `writeStore` and the option destinations `args.remoteStore` and `args.writeStore` became `remote_store` and `write_store`. **Done** |
| 9.3 | Comments: an empty line above each block (706 added); shortening the old ones dropped, it lost context. The rule is in AGENTS.md. **Done** |
| 9.4 | Lint, one rule at a time, each green before the next: `F401` (**done**: 88 removed, rule on), `F841` (**done**: 35 removed, rule on), naming (**done** for functions, imports, class and module names: `N802`, `N812`, `N814`, `N815`, `N816`; parameters `N803` and locals `N806` remain), blind `except`, `print` |
| 9.5 | Scripts: as few as possible beside `bits` (table below), one script per patch, each with a CHANGELOG line. `bitsDeps`, `bitsDoctor`, `pb` and `bitsModules` are removed; `aliBuild` and `bitsBuild` stay; `bitsStore` is step 9.6. No other repository, the Debian packaging or the documentation names a removed script. **Done** |
| 9.6 | `bitsStore` (bash, 1,272 lines, of which 1,190 were Python in a heredoc): the Python is `bits.store.command`, moved as it was; importing it reads nothing (`configure()`); it finds the keys file and the store itself; `bits store` runs it as the other commands run theirs; the script is removed. **Done** |
| 9.7 | `bits` (bash, 1,295 lines): what is not environment set-up moves to Python, one subcommand per patch |

Scripts today, and what happens to each (step 9.5):

| Script | What it is | Used by | Plan |
|---|---|---|---|
| `bits` | bash entry point | everyone | stays |
| `aliBuild` | bash, 45 lines: ALICE's names and defaults, then `bits` | ALICE; three other repositories mention it | stays |
| `bitsBuild` | 15 lines: calls `main()` of `bits.cli` | `bits` (three calls), tox, tests, `bits-console` CI; `cms.bits` takes the directory of the running script, this one, as its `PYTHONPATH` | **stays** (decided 2026-12-06) |
| `bitsModules` | Python, 24 lines | `bits` (two calls) | **Removed**: `bits` runs `bits.cvmfs.catalog` itself (its function `catalogList`) |
| `bitsDeps`, `bitsDoctor`, `pb` | 10 to 16 lines each: run `bitsBuild` | no other repository | **Removed**; `bits deps`, `bits doctor`, `bits build` are the commands |
| `bitsStore` | bash | `bits store` | **Removed**: `bits store` runs `bits.store.command` |

Each removal also edits `script-files` in `pyproject.toml` and the Debian packaging,
and is preceded by a search of the other repositories for the name.

## Phase 10 — Close

| Step | What |
|---|---|
| 10.1 | Remove the stubs of rule 6, after `console-backend` and the tests import the new paths |
| 10.2 | `docs/DEVELOPING.md`: the "Key source files" table follows the new layout |
| 10.3 | Delete this file; merge |

## Order and gates

Phases 1 to 5 are independent of each other after phase 1 and can interleave with
fixes. Within a phase the steps are in order. Each phase ends with a full run of
rule 3 and a note here: what was done, what was left, and why.

Stop and report, instead of adapting, when: a "no change" patch changes a hash or a
`--help` text; a test must be edited to keep passing in a move patch; a reader turns
up that the list of rule 2 did not have.

## Progress

| Phase | State | Commit range | Notes |
|---|---|---|---|
| 0 | done 2026-12-02 | `6c31b93` | baseline in `notes/bits/reorganisation-baseline/` |
| 1 | done 2026-12-05 | | 1.4b done with step 7.5b; 1.3 moved to 7.8 |
| 2 | done 2026-12-03 | | 2.1, 2.2 and 2.3 done; 2.4 needs no change; 2.5 dropped; 2.6 reduced to one fix; 2.7 reduced to a guard test; 2.8 passed over, improvements noted |
| 3 | done 2026-12-03 | | 3.2 done, reduced; 3.3 postponed; 3.1, 3.4, 3.5 no change |
| 4 | done 2026-12-03 | | 4.2 done; 4.3 and 4.4 already so; 4.5 goes with phase 5 |
| 5 | done 2026-12-04 | | 5.0 to 5.8 done: `doBuild` 1,305 → 212 lines (34 functions), `build_one_package` 1,082 → 123 (18 functions). 5.9 done: `build.py` is 2,595 lines, with seven modules beside it. Phase 5 is done |
| 6 | done 2026-12-04 | | Every command's options are next to the command and nine commands are split into library and command: `args.py` 2,720 → 937 lines. The dispatcher is `bits_helpers/cli.py` (6.5). 6.4 goes to phase 7; with that, phase 6 is done |
| 7 | done 2026-12-05 | | Libraries raise `BitsError` and only entry points end the process (24 exits left in 9 files, each reviewed); messages go through the logger; every silent or broad handler catches less, names the error at debug level, or says why it is broad (219 left); `InvalidValue` and `ToolFailed` are also `ValueError` and `RuntimeError`. A `key-policy.json` that cannot be read is refused. Two tests guard the counts. Left as it is: `dieOnError` (7.8) |
