# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""What a build is asked to do, read once from the command line and the defaults
profile: trust, scheduling, reuse, publishing, resources and stores."""

import os
import time

from bits.build import fetch_cache
from bits.build.trusted_reuse import stores_trust_manifest_srcs, trust_arches
from bits.log import banner, debug, die_on_error, warning
import argparse
import multiprocessing
from bits.commands.shared_options import (
    BUILDERS_AUTO, _WarnAliasAction, _add_container_engine, _add_s3_connection_opts)


def defaults_store_url(defaults_meta):
  """The binary store the active defaults name (``system: remote_store``, else a
  top-level ``remote_store``), as ``(url, writable)``: normalised, with a
  trailing ``::rw`` taken as writable. ``("", False)`` when there is none."""
  system = defaults_meta.get("system", {}) or {}
  url = system.get("remote_store", defaults_meta.get("remote_store"))
  if not url:
    return "", False
  url = str(url).strip()
  writable = url.endswith("::rw")
  die_on_error("::rw" in url and "," in url,
             "system: remote_store: ::rw takes one store, not a list (%s)" % url)
  from bits.store.sync import normalise_store_url
  return normalise_store_url(url[:-4] if writable else url), writable


def system_option(defaults_meta, key, default):
  """*key* of the defaults' system: section, else of the defaults themselves, else *default*."""
  system = defaults_meta.get("system", {}) or {}
  return system[key] if key in system else defaults_meta.get(key, default)


def truthy(value):
  """Whether a defaults value says yes: 1, true, yes or on, in any case. None says no."""
  return str(value).strip().lower() in ("1", "true", "yes", "on") if value is not None else False


def resolve_trust_options(args, defaults_meta):
  """Fill in the signed-reuse options the command line left open: the trust manifest,
  whether reuse must be signed (on unless said otherwise) and the trust groups, from
  the defaults; then, with no manifest named, those of the read store."""
  # Trusted-reuse policy from the active defaults (system:), non-hashed. Lets a
  # community turn on signed reuse + point at its common manifest once, so a bare
  # `bits build` gets it. Precedence: CLI > system:.
  if not getattr(args, "trustManifest", None):
    _tm = system_option(defaults_meta, "trust_manifest", None)
    if _tm:
      args.trustManifest = str(_tm).strip()

  # Signed reuse is ON by default: reusing an untrusted remote store is unsafe.
  # Precedence: explicit CLI flag (--require-signed-reuse / --no-require-signed-reuse,
  # True/False) > system: require_signed_reuse > built-in default (True). When on
  # but the store has no signed manifest, the reuse gate degrades to a rebuild
  # (see trusted_reuse_index), so this never breaks an uncertified store.
  if getattr(args, "requireSignedReuse", None) is None:
    _rsr = system_option(defaults_meta, "require_signed_reuse", None)
    args.requireSignedReuse = truthy(_rsr) if _rsr is not None else True

  # Disabling the gate while a remote store is configured means recalled
  # tarballs are unpacked AND their relocate-me.sh executed with NO
  # verification at all — anyone who can write (or MITM, with --insecure) the
  # store can run code on this host. Allowed, but never silently.
  if not args.requireSignedReuse and getattr(args, "remote_store", ""):
    warning("SIGNED REUSE IS DISABLED: tarballs recalled from %s will be "
            "unpacked and their relocation scripts executed WITHOUT any "
            "signature or checksum verification. Anyone with write access "
            "to that store can execute code on this host. Re-enable with "
            "--require-signed-reuse or system: require_signed_reuse: true.",
            args.remote_store)
  if not getattr(args, "trustGroups", None):
    _tg = system_option(defaults_meta, "trust_groups", None)
    if _tg:
      args.trustGroups = str(_tg).strip()

  # If signed reuse is on but no manifest was given, derive it from the (http[s])
  # read store. The signed manifest is partitioned by architecture, so a node
  # fetches its own arch file plus the always-shared one:
  #   <store>/<prefix>-<arch>.json , <store>/<prefix>-shared.json
  # (`bits sign` publishes exactly these). So `require_signed_reuse: true`
  # alone is enough.
  if getattr(args, "requireSignedReuse", False) and not getattr(args, "trustManifest", None):
    _srcs, _guessed = stores_trust_manifest_srcs(
      getattr(args, "remote_store", ""),
      system_option(defaults_meta, "trust_manifest_prefix", "MANIFESTS/common-manifest"),
      getattr(args, "s3Endpoint", None), getattr(args, "workDir", None), trust_arches(args))
    if _guessed:
      args._guessedTrustManifests = _guessed     # names guessed, may not exist
    if _srcs:
      args.trustManifest, args._trustFromStore = ",".join(_srcs), True
      banner("Signed reuse: %d trust manifest(s) from\n  %s/",
             len(_srcs), os.path.dirname(os.path.commonprefix(_srcs)))
      debug("--require-signed-reuse: trust manifests -> %s", args.trustManifest)


def resolve_scheduling_options(args, defaults_meta):
  """Fill in the two scheduling options the command line left open, from the defaults:
  whether the final package gets the full -j, and critical-path order. Both on unless
  said otherwise."""
  # The final target builds alone (every other package is one of its
  # already-finished dependencies), so the per-builder -j split needlessly
  # starves the largest compile of the run. Let it use the full -j; the memory
  # cap (mem_per_job) still applies. Non-hashed build-host policy like the knobs
  # above — JOBS never feeds a package hash, so this changes wall time only.
  # Precedence: --unleash-final/--no-unleash-final > system.build_unleash_final > on.
  if getattr(args, "unleashFinal", None) is None:
    _uf = system_option(defaults_meta, "build_unleash_final", True)
    args.unleashFinal = _uf if isinstance(_uf, bool) \
        else str(_uf).strip().lower() in ("1", "true", "yes", "on")

  # Critical-path scheduling order for --builders (non-hashed; affects dispatch
  # order only, never build output). Precedence: explicit flag >
  # system.build_critical_path_schedule > on.
  if getattr(args, "criticalPathSchedule", None) is None:
    _cp = system_option(defaults_meta, "build_critical_path_schedule", True)
    args.criticalPathSchedule = _cp if isinstance(_cp, bool) \
        else str(_cp).strip().lower() in ("1", "true", "yes", "on")


def resolve_reuse_policy(args, defaults_meta, _reuse_from_policy):
  """Settle args.reusePolicy: --reuse-policy, else the policy given with --reuse-from
  (*_reuse_from_policy*), else the defaults', else strict. Stops when the two given
  disagree, or when a relaxed policy would be published."""
  # Reuse policy (strict/relaxed) for the --reuse-from module overlay. Strict
  # reuses only on exact content-hash match (publishable); relaxed matches any
  # version in the one-release overlay (loose provenance, non-publishable).
  # An explicit --reuse-policy is canonical; the --reuse-from '::policy' suffix
  # is sugar. If both are given they must agree; otherwise the suffix fills in.
  # Precedence: --reuse-policy > --reuse-from ::policy > defaults > strict.
  if getattr(args, "reusePolicy", None) is not None and _reuse_from_policy \
     and args.reusePolicy != _reuse_from_policy:
    die_on_error(True,
               "--reuse-policy %s conflicts with --reuse-from ...::%s; "
               "specify the policy once." % (args.reusePolicy, _reuse_from_policy))
  if getattr(args, "reusePolicy", None) is None:
    args.reusePolicy = _reuse_from_policy \
        or str(system_option(defaults_meta, "reuse_policy", "strict")).strip().lower()
  if args.reusePolicy not in ("strict", "relaxed"):
    args.reusePolicy = "strict"

  # Publish guard: relaxed builds are loose-provenance (their closure includes
  # unverified deployed binaries) and must never reach a write store / publish
  # pipeline. Refuse early and clearly.
  if args.reusePolicy == "relaxed" and getattr(args, "write_store", ""):
    die_on_error(True,
               "--reuse-policy relaxed produces loose-provenance artifacts that cannot be "
               "published. Drop --write-store, or rebuild with --reuse-policy strict.")
  if (getattr(args, "symlinkPackagesFrom", None)
      and getattr(args, "symlinkPolicy", "strict") == "relaxed"
      and getattr(args, "write_store", "")):
    die_on_error(True,
               "--symlink-policy relaxed produces loose-provenance artifacts that cannot be "
               "published. Drop --write-store, or use --symlink-policy strict.")


def resolve_publish_templates(args, defaults_meta, branch_basename):
  """Set args.cvmfsTemplates: the CVMFS path templates of the defaults with the release,
  the day and the defaults' variables filled in (and args.day when a template uses it).
  *branch_basename*: the recipes' branch, which names the release when nothing else does."""
  # CVMFS publish-path templates declared by the group under system: (never
  # affect a package hash), recorded in .meta.json.cvmfs_templates so the publish
  # pipeline and the pre-build reserve (`bits cvmfs-path`) resolve the same path.
  # BITS_CVMFS_PREFIX (the community's authoritative root, supplied by bits-console)
  # is the ROOT and OVERRIDES any recipe system.prefix — the prefix is an auth
  # boundary, so a recipe cannot redirect the publish into another group's tree; a
  # recipe prefix is only a local-dev fallback. The recipe still owns the LAYOUT.
  from bits.cvmfs.layout import (
      resolve_cvmfs_templates, resolve_release, path_release, bake_release,
      resolve_day, bake_day, bake_variables, nightly_slot_gap)
  args.cvmfsTemplates = resolve_cvmfs_templates(
      defaults_meta, os.environ.get("BITS_CVMFS_PREFIX") or None)

  # {release} is a build-level constant — the release LABEL resolved from the same
  # inputs that pick the lcg.bits branch (explicit non-trunk release: → recipe
  # branch → "main"). Bake its PATH form into the recorded templates so the publish
  # pipeline (and each .meta.json) carry a concrete slot; a trunk/main release
  # collapses the {release}/ segment out entirely (pre-release layout preserved).
  # `bits cvmfs-path` bakes the identical value for the reserve.
  # {family}/{pkg}/{tag}/{platform} stay as tokens (resolved per package).
  if args.cvmfsTemplates:
    _release_path = path_release(resolve_release(defaults_meta, branch_basename))
    # {day} is a nightly deploy-path slot (layout-only: never hashed, never in the
    # store or manifest key). Resolve it only when a template actually uses it, so
    # non-nightly builds stay byte-identical. Frozen on args for the whole run.
    _tmpl_keys = ("path", "packages", "views", "modules", "shared", "prefix", "user_prefix",
                  "nightly_path")
    _has_day = any("{day}" in (args.cvmfsTemplates.get(_k) or "") for _k in _tmpl_keys)
    _day_override = getattr(args, "day", None)
    _day = resolve_day(defaults_meta, _day_override) if _has_day else None
    if _day is not None:
      args.day = _day
      _sys_meta = (defaults_meta or {}).get("system") or {}
      if _day_override is None and "day" not in (defaults_meta or {}) \
         and "day" not in _sys_meta:
        warning("{day} path slot auto-filled to %r (UTC weekday). For a reserved "
                "build (bits cvmfs-path then build) pass --day explicitly so the "
                "reserve and publish agree across a UTC midnight.", _day)
    _gap = nightly_slot_gap(args.cvmfsTemplates.get("nightly_path"), _release_path, _day)
    die_on_error(bool(_gap), "system: nightly: path names %s, but it has no value: pass "
                 "--set release=... and --day ..." % _gap)
    for _k in _tmpl_keys:
      if args.cvmfsTemplates.get(_k):
        _t = bake_release(args.cvmfsTemplates[_k], _release_path)
        _t = bake_day(_t, _day) if _day is not None else _t

        # Defaults variables as path slots, e.g. {root_release}; --set ones included.
        # Not in the prefixes: those are the authorization boundary.
        try:
          args.cvmfsTemplates[_k] = _t if _k in ("prefix", "user_prefix") else \
            bake_variables(_t, defaults_meta.get("variables"))
        except ValueError as exc:
          die_on_error(True, "CVMFS %s template: %s" % (_k, exc))

    # The release (path form, "" on the main line): a release view needs one.
    args.cvmfsTemplates["release"] = _release_path
    if _day:   # a dated (nightly) path: cvmfs-publish tells it from the final destination
      args.cvmfsTemplates["day"] = _day


def resolve_run_options(args, defaults_meta):
  """Fill in, from the environment and the defaults, what the command line left open
  about how packages are run: the sandbox and its network, the fetch cache, the tests
  of the top package. Stops when the sandbox asked for cannot run."""
  # Global build-time network policy for the recipe sandbox. Precedence:
  #   explicit --sandbox-network  >  defaults system.sandbox_network  >  "on".
  # A recipe's own sandbox_network field still overrides this per package
  # (handled in sandbox.wrap_build_command). YAML parses bare on/off as bools,
  # so normalise to the "on"/"off" strings the sandbox layer expects.
  # The sandbox, when --sandbox is not given: $BITS_SANDBOX, else the defaults'
  # `sandbox:` (on/off), turns on sandbox-exec for a macOS build outside Docker.
  if getattr(args, "sandbox", None) is None:
    from bits.build.sandbox import default_mode
    args.sandbox = default_mode(os.environ.get("BITS_SANDBOX"), system_option(defaults_meta, "sandbox", None),
                                bool(getattr(args, "docker", False)))

  # A sandbox that cannot run, or a path its profile cannot hold: said now, not at
  # the first package built.
  if not args.dryRun:
    from bits.build.sandbox import refusal_at_start
    _why = refusal_at_start(args)
    die_on_error(bool(_why), "sandbox: %s" % _why)

  # The cache of sources builds download themselves (issue #129), if any.
  args.fetchCache = fetch_cache.cache_name(system_option(defaults_meta, "fetch_cache", None))

  # Tests of the packages built (--run-tests, or run_tests: under system:). Not hashed.
  if getattr(args, "retest", False):
    args.runTests = True
  # --test-packages: tests on, for only the packages named (None: every package built).
  raw = getattr(args, "testPackages", None) or ""
  names = raw if isinstance(raw, (set, frozenset)) else [n.strip() for n in raw.split(",") if n.strip()]
  args.testPackages = frozenset(names) or None
  if args.testPackages:
    args.runTests = True
  if getattr(args, "runTests", None) is None:
    args.runTests = str(system_option(defaults_meta, "run_tests", "")).strip().lower() in ("1", "true", "yes", "on")
  args.testRunId = "%d-%d" % (time.time(), os.getpid())   # ties a result to this run
  if getattr(args, "sandboxNetwork", None) is None:
    _dn = system_option(defaults_meta, "sandbox_network", "on")
    if isinstance(_dn, bool):
      _dn = "on" if _dn else "off"
    args.sandboxNetwork = str(_dn).strip().lower()


def resolve_resource_options(args, defaults_meta):
  """Fill in, from the defaults, the CPU oversubscription factor the command line
  left open, and set the memory assumed per job for recipes that state none."""
  # CPU oversubscription factor for the per-builder -j share. Precedence:
  #   explicit --oversubscribe  >  defaults system.build_oversubscribe  >  1.0.
  # Memory budgeting is unaffected (see effective_jobs).
  if getattr(args, "oversubscribe", None) is None:
    try:
      args.oversubscribe = float(system_option(defaults_meta, "build_oversubscribe", 1.0))
    except (TypeError, ValueError):
      args.oversubscribe = 1.0

  # Default per-job memory footprint for recipes that declare no mem_per_job
  # (system: mem_per_job_default — NON-hashed build-host policy: -j never
  # changes what a build produces). Defaults to 2 GiB so a hint-less recipe
  # set (e.g. alidist: aliBuild has no mem_per_job) cannot OOM the host with a
  # large -j (O2Physics at -j32). Set to 0/"off" to disable. Recipes with an
  # explicit mem_per_job are unaffected. Combined with the cgroup-aware
  # available_memory_mib(), this also makes builds self-throttle instead of
  # being OOM-killed inside a --memory-limited container.
  from bits.build.scheduling.memory import parse_memory as _parse_mem
  _mpjd = system_option(defaults_meta, "mem_per_job_default", "2 GiB")
  if str(_mpjd).strip().lower() in ("0", "off", "false", "no", "none", ""):
    args.memPerJobDefault = 0
  else:
    try:
      args.memPerJobDefault = _parse_mem(str(_mpjd))
    except ValueError:
      warning("Invalid system.mem_per_job_default %r — using 2 GiB", _mpjd)
      args.memPerJobDefault = 2048


def resolve_store_options(args, defaults_meta):
  """Take the stores from the defaults when the command line named none, and make a
  write store given alone the read store too."""
  # Binary store URL from the active defaults (system.remote_store). Under
  # system: it is NOT hashed, so a stack-wide store never invalidates package
  # hashes (unlike env:). Precedence: CLI/bits.rc/env > system.remote_store >
  # built-in arch default. '::rw' shorthand is honoured as on the CLI.
  if (not getattr(args, "remoteStoreExplicit", False)
      and not getattr(args, "no_remote_store", False)):
    _rs, _rw = defaults_store_url(defaults_meta)
    if _rs:
      if _rw and not getattr(args, "write_store", ""):
        args.write_store = _rs
      args.remote_store = _rs

  for _old, _new in dict(getattr(args, "normalisedStores", None) or []).items():
    debug("Store %s -> %s (bits lists CERN S3 stores via swift)", _old, _new)

  # A write store alone is also the read store (as with ::rw). Set it here, not
  # only in remote_from_url, so the signed-reuse checks below see that store.
  if not getattr(args, "remote_store", "") and getattr(args, "write_store", ""):
    args.remote_store = args.write_store


def resolve_reuse_source(args, defaults_meta, _cvmfs, raw_architecture, branch_basename):
  """Settle args.reuseFrom, the modules tree packages are reused from: --reuse-from, else
  $BITS_REUSE_FROM; "cvmfs" is the layout's (*_cvmfs*) or the templates' modules path.
  Returns the policy given with it (::strict, ::relaxed), or None."""
  # Resolve --reuse-from into an absolute modules-tree path ('cvmfs' -> the
  # defaults system: layout module_path). Nothing consumes it yet (later step).
  from bits.cvmfs.layout import (resolve_reuse_from, split_reuse_policy,
                                         reuse_module_path_from_templates,
                                         resolve_release, path_release, reuse_from_option)

  # $BITS_REUSE_FROM is the default of --reuse-from (see reuse_from_option).
  args.reuseFrom, _reuse_env = reuse_from_option(getattr(args, "reuseFrom", None))

  # Sugar: a trailing '::relaxed'/'::strict' on --reuse-from sets the reuse
  # policy alongside the source (reconciled with --reuse-policy below). An
  # explicit --reuse-policy wins over the suffix of the env default.
  _reuse_src, _reuse_from_policy = split_reuse_policy(getattr(args, "reuseFrom", None))
  if _reuse_env and getattr(args, "reusePolicy", None) is not None:
    _reuse_from_policy = None

  # --reuse-from cvmfs prefers the system: layout module_path; if that is not
  # declared, fall back to the group's cvmfs_modules_template (one declaration
  # drives both publish and reuse). Expanded with raw_architecture — the DEPLOYED
  # arch — not the build-qualified family, so it matches the deployment.
  _reuse_layout = _cvmfs
  if _reuse_src == "cvmfs" and not (_cvmfs and _cvmfs.get("module_path")):
    _mp = reuse_module_path_from_templates(
        defaults_meta, raw_architecture, os.environ.get("BITS_CVMFS_PREFIX") or None,
        path_release(resolve_release(defaults_meta, branch_basename)),
        arch=args.architecture)
    if _mp:
      _reuse_layout = dict(_cvmfs or {}, module_path=_mp)
  try:
    args.reuseFrom = resolve_reuse_from(_reuse_src, _reuse_layout)
  except ValueError as exc:
    # Only the env default 'cvmfs' for recipes without a CVMFS layout is skipped;
    # an explicit --reuse-from, or a malformed default, still stops the build.
    die_on_error(not (_reuse_env and _reuse_src == "cvmfs"), str(exc))
    warning("BITS_REUSE_FROM=%s not used: %s", os.environ.get("BITS_REUSE_FROM"), exc)
    args.reuseFrom, _reuse_from_policy = None, None

  # Nor does the env default reuse from a tree that is not there (nothing deployed
  # for this architecture, or a template bits cannot expand).
  if _reuse_env and args.reuseFrom and not os.path.isdir(args.reuseFrom):
    warning("BITS_REUSE_FROM=%s not used: %s is not a directory",
            os.environ.get("BITS_REUSE_FROM"), args.reuseFrom)
    args.reuseFrom, _reuse_from_policy = None, None
  return _reuse_from_policy


def add_build_arguments(subparsers, ctx):
  """`bits build` — build a package."""
  build_parser = subparsers.add_parser("build", help="build a package",
                                       description="Build a package.")

  # Options for the build command
  # Optional for argparse: --from-manifest names the packages too (finalise_args asks for one).
  build_parser.add_argument("pkgname", metavar="PACKAGE", nargs="*",
                            help=("One of the packages in CONFIGDIR. May be specified multiple times. "
                                  "Required unless --from-manifest names them."))

  ctx.defaults(build_parser,
               help="Use defaults from CONFIGDIR/defaults-%(metavar)s.sh.")

  build_parser.add_argument("--flavour", "--flavor", "--set", dest="flavours", action="append",
                            default=[], metavar="NAME[=VALUE]",
                            help=("Set a build-wide flavour variable (repeatable, comma-separated); "
                                  "--set is an alias. "
                                  "NAME -> true, NAME=VALUE -> VALUE, !NAME -> false. Flavours gate "
                                  "conditional requires/sources/patches via (?NAME) and are exported "
                                  "into the build environment; they override a defaults `variables:` "
                                  "entry of the same name."))

  ctx.architecture(build_parser,
                   help=("Build as if on the specified architecture. When used with --docker, build "
                         "inside a Docker image for the specified architecture. Default is the current "
                         "system architecture, which is '%(default)s'."))
  build_parser.add_argument("--run-tests", dest="runTests", action="store_true", default=None,
                            help="Run the UnitTest() (bits-recipe-tools) of every package built and "
                                 "report the results; a test failure does not fail the build. Default: "
                                 "run_tests under the defaults' system:.")
  build_parser.add_argument("--test-packages", dest="testPackages", metavar="PKG[,PKG...]", default=None,
                            help="With --run-tests (implied): run the UnitTest() of only these packages "
                                 "(comma separated); the others are built as without --run-tests. With --retest, "
                                 "only those also named to build are tested again.")
  build_parser.add_argument("--retest", dest="retest", action="store_true", default=False,
                            help="With --run-tests (implied): then run again, for its tests only, the "
                                 "recipe of each package named (not its dependencies; with --only-deps, none) "
                                 "with no test result, "
                                 "neither of this build nor kept in the store for its hash; nothing of it is "
                                 "installed or uploaded.")
  build_parser.add_argument("--day", dest="day", metavar="DAY", default=None,
                            help="Value for the {day} nightly path slot (e.g. Fri). "
                                 "Default: bits auto-fills the UTC weekday when a "
                                 "template uses {day}; pass '' to collapse the slot.")
  build_parser.add_argument("--force-unknown-architecture", dest="forceUnknownArch", action="store_true",
                            help="Build on this system, even if it doesn't have a supported architecture.")
  build_parser.add_argument("-z", "--devel-prefix", nargs="?", dest="develPrefix", default=argparse.SUPPRESS,
                            help="Version name to use for development packages. Defaults to branch name.")
  build_parser.add_argument("--pip-build", dest="pipBuild", choices=("wheel", "source", "all"), default=None,
                            help=("How PythonPipRecipe packages install, for this build: wheel (prebuilt "
                                  "where there is one), source (each from its sdist) or all (its build "
                                  "tools too). Default: the defaults' system.pip_build, else wheel."))
  build_parser.add_argument("-e", dest="environment", action="append", default=[],
                            help=("KEY=VALUE binding to add to the build environment, or KEY alone: the build script "
                                  "gets its value here, as with docker run -e (not on a command line). Repeatable."))
  build_parser.add_argument("-j", "--jobs", dest="jobs", type=int, default=multiprocessing.cpu_count(),
                            help=("The number of parallel compilation processes to run. "
                                  "Default for this system: %(default)d."))
  build_parser.add_argument("--parallel", "--builders", dest="builders", type=int,
                            nargs="?", const=BUILDERS_AUTO, default=1, metavar="N",
                            help=("Build N independent packages in parallel. Given with no "
                                  "number it uses %(const)d; omitted entirely the build is "
                                  "serial. (--builders is a kept alias.)"))
  build_parser.add_argument("--oversubscribe", dest="oversubscribe", type=float, default=None,
                            metavar="FACTOR",
                            help=("CPU oversubscription factor (>= 1.0) for the per-builder "
                                  "-j share. A deep dependency tree rarely keeps all --builders "
                                  "busy, so each package's -j = ceil(jobs * FACTOR / builders), "
                                  "still clamped to -j and to the (unscaled) memory cap. >1.0 "
                                  "fills idle cores at the cost of mild overshoot when all "
                                  "builders are busy (absorbed by the OS scheduler / nice ladder). "
                                  "When unset, falls back to `build_oversubscribe:` in the active "
                                  "defaults, then 1.0 (no oversubscription)."))

  # The final (top-level) package builds alone — everything else is one of its
  # already-finished dependencies — so dividing its -j by --builders needlessly
  # starves the single largest compile of the run (e.g. ROOT getting -j7 of 32).
  # Tri-state on a shared dest: neither flag set (None) → resolved from
  # `build_unleash_final:` in the active defaults, then on.
  build_parser.add_argument("--unleash-final", dest="unleashFinal",
                            action="store_const", const=True, default=None,
                            help=("Let the final (top-level) package use the full -j instead of the "
                                  "per-builder share, since it builds alone once its dependencies "
                                  "finish. The memory cap (mem_per_job) still applies. On by default; "
                                  "only affects --builders > 1. Falls back to `build_unleash_final:` "
                                  "in the active defaults when unset."))
  build_parser.add_argument("--no-unleash-final", dest="unleashFinal",
                            action="store_const", const=False,
                            help="Keep the final package on the per-builder -j share (disable unleashing).")

  # Critical-path scheduling for --builders: order ready jobs by the longest
  # (history-weighted) path to the final target, so the build's long pole starts
  # as early as its dependencies allow. ON by default; tri-state so the active
  # defaults can override via `build_critical_path_schedule:`.
  build_parser.add_argument("--critical-path-schedule", dest="criticalPathSchedule",
                            action="store_const", const=True, default=None,
                            help=("Order --builders jobs by their critical-path weight (longest "
                                  "history-weighted path to the final target). Weights come from a "
                                  "previous run's bits_build_stats.json; with no history this is "
                                  "graph depth. On by default; does not affect what is built or any "
                                  "hash."))
  build_parser.add_argument("--no-critical-path-schedule", dest="criticalPathSchedule",
                            action="store_const", const=False,
                            help="Disable critical-path ordering; dispatch ready jobs in registration order.")
  build_parser.add_argument("--no-auto-patch", dest="autoPatch", action="store_false", default=True,
                            help=("Do not apply recipe patches: automatically. Patch files are "
                                  "still staged in $SOURCEDIR and exported as $PATCH0..$PATCH_COUNT, "
                                  "but each recipe must apply its own patches (e.g. via the "
                                  "bits_apply_patches helper). Default: patches are auto-applied. "
                                  "A recipe can opt out individually with `auto_patch: false`."))

  # --build-nice / --no-build-nice as a pair of store_true/store_false on the
  # same dest (argparse.BooleanOptionalAction is only available on Python 3.9+).
  # OFF by default: the priority ladder (and its renice watchdog) is opt-in, so
  # the default --builders path is the plain scheduler with no command wrapping
  # or background threads. Enable with --build-nice.
  build_parser.add_argument("--build-nice", dest="buildNice", action="store_true", default=False,
                            help=("Opt in to staggering concurrent --builders jobs across OS 'nice' "
                                  "levels so CPU contention degrades gracefully: one build runs at top "
                                  "priority and the others are progressively backed off, with a watchdog "
                                  "boosting long-running stragglers. Native builds use 'nice'; "
                                  "--docker/podman builds use 'docker run --cpu-shares'. Off by default; "
                                  "only affects --builders > 1. Memory is capped separately (mem_per_job)."))
  build_parser.add_argument("--no-build-nice", dest="buildNice", action="store_false",
                            help="Explicitly disable the --build-nice priority ladder (this is the default).")
  build_parser.add_argument("--build-nice-step", dest="buildNiceStep", type=int, default=5, metavar="N",
                            help=("Nice increment between concurrent build slots when --build-nice is set "
                                  "(slot k -> nice min(k*N, 19)). N=1 gives a gentle 0,1,2,3 ladder; larger "
                                  "values separate slots more aggressively. Default: %(default)d."))
  build_parser.add_argument("--build-nice-boost-after", dest="buildNiceBoostAfter", type=int, default=600,
                            metavar="SECONDS",
                            help=("With --build-nice on native builds, a watchdog renices a build that has "
                                  "been running longer than this (and was niced down) back up to top "
                                  "priority, one straggler at a time, so a long low-priority compile does not "
                                  "drag out the end of the build. Requires privilege to raise priority "
                                  "(root / CAP_SYS_NICE); a no-op otherwise. 0 disables. Default: %(default)d."))
  build_parser.add_argument("--resource-monitoring", dest="resourceMonitoring",
                            action="store_const", const=True, default=None,
                            help=("Enable per-package resource monitoring. Defaults to ON in "
                                  "parallel mode (--builders > 1)."))
  build_parser.add_argument("--no-resource-monitoring", dest="resourceMonitoring",
                            action="store_const", const=False,
                            help="Disable per-package resource monitoring even when --builders > 1.")
  build_parser.add_argument("--resources", dest="resources", default=None,
                            help="JSON files containing resources utilization of packages.")
  build_parser.add_argument("--auto-resources", dest="autoResources", action="store_true",
                            help=("Opt in to the self-tuning resource scheduler for --builders > 1: "
                                  "auto-load the build-stats file a previous run left behind and use it "
                                  "to gate how many build jobs start concurrently, and auto-enable "
                                  "resource monitoring to refresh it. Off by default; concurrency is then "
                                  "bounded only by --builders. Explicit --resources / --resource-monitoring "
                                  "still work without this flag."))
  build_parser.add_argument("-u", "--fetch-repos", dest="fetchRepos", action="store_true",
                            default=True,
                            help=("Fetch updates to repositories in MIRRORDIR, so a branch (tag: main) "
                                  "builds its current commit (the default). A mirror fetched within "
                                  "the last 8 hours is left alone unless a tag this build needs is "
                                  "not in it yet; $BITS_FETCH_TTL changes that window, 0 disables it."))

  # Opposite instructions about the same mirrors, so asking for both is an error
  # rather than a silent precedence. -u stays out of the group: it is the
  # default, and `-u --no-fetch-repos` has always been accepted.
  build_fetch = build_parser.add_mutually_exclusive_group()
  build_fetch.add_argument("--no-fetch-repos", dest="fetchRepos", action="store_false",
                            help=("Do not fetch (offline): a branch builds the commit the local mirror "
                                  "has. Required but nonexistent repositories are still cloned."))
  build_fetch.add_argument("--force-fetch", dest="forceFetch", action="store_true",
                            default=False,
                            help=("Fetch the mirrors now, ignoring the 8-hour window: for a tag moved "
                                  "upstream, which nothing can notice without asking. Refreshes what "
                                  "the mirror holds; it does not by itself rebuild a package, because "
                                  "a tag build is identified by the tag name, not the commit. It "
                                  "applies to every mirror this build touches."))

  build_parser.add_argument("--no-local", dest="noDevel", metavar="PACKAGE", default=[], action="append",
                            help=("Do not pick up the following packages from a local checkout. "
                                  "You can specify this option multiple times or separate "
                                  "multiple arguments with commas."))
  build_parser.add_argument("--force-tracked", dest="forceTracked", default=False, action="store_true",
                            help=("Do not pick up any packages from a local checkout. "))
  build_parser.add_argument("--plugin", dest="plugin", default="legacy", help=("Plugin to use to do the actual build. "))
  build_parser.add_argument("--disable", dest="disable", default=[], metavar="PACKAGE", action="append",
                            help=("Do not build %(metavar)s and all its (unique) dependencies. "
                                  "You can specify this option multiple times or separate "
                                  "multiple arguments with commas."))
  build_parser.add_argument("--force-rebuild", default=[], metavar="PACKAGE", action="append",
                            help=("Always rebuild the following packages from scratch, even if "
                                  "they were built before. Specifying a package here has the "
                                  "same effect as adding 'force_rebuild: true' to its recipe "
                                  "in CONFIGDIR. You can specify this option multiple times or "
                                  "separate multiple arguments with commas."))
  build_parser.add_argument("--annotate", default=[], action="append", metavar="PACKAGE=COMMENT",
                            help=("Store COMMENT in the build metadata for PACKAGE. This option "
                                  "can be given multiple times, if you want to store comments "
                                  "in multiple packages. The comment will only be stored if "
                                  "PACKAGE is compiled or downloaded during this run; if it "
                                  "already exists, this does not happen."))
  build_parser.add_argument("--only-deps", dest="onlyDeps", default=False, action="store_true",
                            help="Only build dependencies, not the main package (e.g. for caching)")

  build_docker = build_parser.add_argument_group(title="Build inside a container", description="""\
  Builds can be done inside a Docker container, to make it easier to get a
  common, usable environment. The Docker daemon must be installed and running
  on your system. With --docker and no --docker-image, the image is derived from
  the architecture as <registry>/<machine>-<distro>[-cuda]:<tag>. The registry is
  BITS_DOCKER_REGISTRY, else system: docker_registry in defaults-release, else
  the site configuration's containers.registry; the tag likewise BITS_DOCKER_TAG,
  system: docker_tag, containers.tag. BITS_LEGACY_REGISTRY=1 (set by the aliBuild
  wrapper) uses containers.legacy_image. Images are fetched if unavailable.
  """)
  _add_container_engine(build_docker)
  build_docker.add_argument("--docker", dest="docker", action="store_true",
                            help="Build inside a Docker container.")
  build_docker.add_argument("--docker-image", dest="dockerImage", metavar="IMAGE", default=None,
                            help=("The Docker image to build inside of. Implies --docker. "
                                  "By default an image is derived from the architecture and the "
                                  "configured registry (BITS_DOCKER_REGISTRY / defaults-release "
                                  "docker_registry / built-in default); BITS_LEGACY_REGISTRY=1 "
                                  "selects the legacy alisw builder."))
  build_docker.add_argument("--docker-extra-args", metavar="ARGLIST", default="",
                            help=("Command-line arguments to pass to 'docker run'. "
                                  "Passed through verbatim -- separate multiple arguments "
                                  "with spaces, and make sure quoting is correct! Implies --docker. "
                                  "bits appends --network=host unless a network is given here "
                                  "(--network=none for a recipe the sandbox keeps offline) and, "
                                  "unless already present, "
                                  "--cpuset-cpus=<host-online-CPUs> so that make -j "
                                  "see the full host core count. Pass --cpuset-cpus=... explicitly "
                                  "to override the automatic value."))
  build_docker.add_argument("--container-use-workdir", dest="containerUseWorkDir", action="store_true", default=False,
                            help="Use the host work directory inside container. "
                                 "By default it uses /container/bits/sw directory inside container.")
  build_docker.add_argument("--docker-platform", dest="dockerPlatform", metavar="PLATFORM", default=None,
                            help=("Docker --platform argument for cross-compilation "
                                  "(e.g. linux/arm64, linux/amd64, linux/ppc64le). "
                                  "When not set, bits derives the platform automatically from --architecture: "
                                  "if the target architecture differs from the host, the matching platform is used "
                                  "so that QEMU transparently emulates the target inside the builder container. "
                                  "Pass 'native' to suppress automatic platform injection and always use "
                                  "the daemon-default (host-native) image variant. "
                                  "Requires QEMU binfmt handlers to be registered on the Docker host; "
                                  "see the cross-compilation section in the reference manual."))
  build_docker.add_argument("--confine-work-dir", dest="confineWorkDir", action="store_true", default=False,
                            help=("Mount the work directory read-only in the build container, but for "
                                  "the package's own paths (its BUILD, INSTALLROOT, TMP, tarball folder, "
                                  "installation, fetch cache and, when it packs its tarball, its PACKED/ record "
                                  "and (built with tests) TESTS/<package>), so that "
                                  "a build cannot change another package's files. For shared build hosts; needs --docker."))
  build_docker.add_argument("-v", dest="volumes", action="append", default=[],
                            help=("Additional volume to be mounted inside the Docker container, if one is used. "
                                  "May be specified multiple times. Passed verbatim to 'docker run'."))

  build_sandbox = build_parser.add_argument_group(title="Recipe sandbox", description="""\
  Run each recipe build script inside an isolated sandbox to limit the impact
  of malicious or buggy recipes.  On macOS, the built-in sandbox-exec is used
  (no VM, no overhead).  With --docker the build container is the sandbox: it
  sees only its mounts and runs without network unless the recipe allows it.
  On Linux without --docker, podman (rootless) is used only when requested with
  --sandbox=podman; a plain local Linux build is not sandboxed and never invokes podman. In the macOS sandbox a build may write
  only its own files in the work dir, the temp dirs and a few caches.
  """)
  build_sandbox.add_argument(
      "--sandbox", dest="sandbox", metavar="MODE", default=None,
      choices=["off", "auto", "podman", "sandbox-exec"],
      help=(
          "Recipe sandbox mode. "
          "'off' (default): no sandboxing, unless $BITS_SANDBOX=1 or `sandbox: on` "
          "in the active defaults asks for sandbox-exec on a macOS build without "
          "--docker ($BITS_SANDBOX=0 overrides the defaults). "
          "'auto': sandbox-exec on macOS, the build container (no network unless "
          "the recipe allows it) with --docker, and off on a local Linux build. "
          "'podman': as auto with --docker, else podman with --sandbox-image. "
          "'sandbox-exec': macOS only."
      ),
  )
  build_sandbox.add_argument(
      "--sandbox-allow-write", dest="sandboxAllowWrite", metavar="PATH", default=[],
      action="append",
      help="With sandbox-exec, also let builds write under PATH (repeatable).")
  build_sandbox.add_argument(
      "--sandbox-image", dest="sandboxImage", metavar="IMAGE", default=None,
      help=(
          "Container image to use for --sandbox=podman when not using --docker. "
          "Implies --sandbox=podman."
      ),
  )
  build_sandbox.add_argument(
      "--sandbox-network", dest="sandboxNetwork", metavar="MODE", default=None,
      choices=["on", "off"],
      help=(
          "Global default for build-time network access inside the sandbox: "
          "'on' blocks outgoing network, 'off' allows it. A recipe's own "
          "`sandbox_network:` field always overrides this. Has no effect where "
          "sandboxing is off (e.g. a plain local Linux build). When not given "
          "on the command line, the value falls back to `sandbox_network:` in "
          "the active defaults (e.g. defaults-release.sh), then to 'on'. "
          "Setting it once in defaults is the recommended way to enable network "
          "for a stack with many recipes that pip-install at build time."
      ),
  )

  build_remote = build_parser.add_argument_group(title="Re-use prebuilt tarballs", description="""\
  Reusing prebuilt tarballs saves compilation time, as common packages need not
  be rebuilt from scratch. rsync://, https://, b3:// and s3:// remote stores
  are recognised. Some of these require credentials: s3:// remotes require an
  ~/.s3cfg; b3:// remotes require AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY
  environment variables. Without --remote-store, the site configuration's
  store.read_by_arch / store.read (at CERN: ALICE's public alibuild-repo for its
  architectures, else lcgapp-bits-testing; store.read not with --write-store
  alone) or the community's system: remote_store is used. To archive to
  and reuse from your own bucket, use a b3://<bucket> store (append ::rw to
  --remote-store, or add --write-store) and set the connection via the --s3-*
  options / env vars below; a non-CERN endpoint (AWS, MinIO, Ceph) is supported
  with --s3-endpoint.
  """)
  build_remote.add_argument("--no-remote-store", action="store_true",
                            help=("Disable the use of the remote store, even if it is enabled by default. "
                                  "A --write-store is still read from."))
  build_remote.add_argument("--remote-store", dest="remote_store", metavar="STORE", default="",
                            help="""\
                            Where to find prebuilt tarballs to reuse. See above for available remote stores.
                            End with ::rw if you want to upload (in that case, ::rw is stripped and --write-store
                            is set to the same value). May be set to a default store on some
                            architectures; use --no-remote-store to disable it in that case.
                            """)
  build_remote.add_argument("--sign-manifest", dest="signManifest", default=None, metavar="KEY.pem",
                            help=("After the build, sign the build manifest with this Ed25519 private key "
                                  "(PEM) so consumers can verify it for trusted reuse. Public verification "
                                  "keys ship in the package's etc/keys/."))
  build_remote.add_argument("--trust-manifest", dest="trustManifest", default=None, metavar="URL|PATH",
                            help=("Signed release manifest to trust as the authority for remote reuse. Its "
                                  "signature is verified against the shipped trust keys; a remote tarball is "
                                  "reused only if its hash is listed there and its sha256 matches."))
  build_remote.add_argument("--require-signed-reuse", dest="requireSignedReuse", action="store_true", default=None,
                            help=("Fail-closed: only reuse remote tarballs vouched for by a verified signed "
                                  "manifest (see --trust-manifest, auto-derived from the store when unset). "
                                  "This is the DEFAULT — reusing an untrusted remote store is unsafe. A "
                                  "tarball packed in this work dir (PACKED/) and CVMFS artifacts are "
                                  "unaffected; a refused tarball is moved to QUARANTINE/."))
  build_remote.add_argument("--no-require-signed-reuse", dest="requireSignedReuse", action="store_false",
                            help=("Disable the signed-reuse gate and reuse any remote tarball unverified "
                                  "(insecure; for a store with no signed manifest yet, or bootstrap)."))
  build_remote.add_argument("--trust-groups", dest="trustGroups", default=None, metavar="G1,G2,…",
                            help=("Comma-separated groups to trust in the signed manifest, on top of the "
                                  "always-trusted 'common' base. When omitted, every signed entry is trusted. "
                                  "Use to reuse only your own group's app layer plus the shared base."))
  build_remote.add_argument("--reuse-beacon", dest="reuseBeacon", default=None, metavar="URL",
                            help=("Console base URL to report reused-from-store hashes to (best-effort, "
                                  "fire-and-forget; never blocks or fails the build). Falls back to "
                                  "$BITS_REUSE_BEACON. Only small references are sent, never artifact data."))
  build_remote.add_argument("--monitor", dest="monitor", action="store_true", default=None,
                            help=("Run a best-effort background thread that samples this runner host (load, "
                                  "memory, build filesystem, sw/ size) and the building packages and pushes "
                                  "them to --monitor-url. Never blocks or fails the build; off by default "
                                  "(bits-console enables it). Falls back to the system 'monitor' option."))
  build_remote.add_argument("--no-monitor", dest="monitor", action="store_false",
                            help="Disable the build-host monitor even if the system config enables it.")
  build_remote.add_argument("--monitor-url", dest="monitorUrl", default=None, metavar="URL",
                            help=("VictoriaMetrics/Prometheus base URL for --monitor (POSTs to "
                                  "<URL>/api/v1/import/prometheus). Falls back to $METRICS_URL, then the "
                                  "system 'monitor_url' option."))
  build_remote.add_argument("--monitor-interval", dest="monitorInterval", type=float, default=None, metavar="SECS",
                            help="Host load/memory sample interval for --monitor (default 15s).")
  build_remote.add_argument("--monitor-disk-interval", dest="monitorDiskInterval", type=float, default=None, metavar="SECS",
                            help=("sw/ du + filesystem sample interval for --monitor (default 60s; never "
                                  "more often than --monitor-interval)."))
  build_remote.add_argument("--monitor-instance", dest="monitorInstance", default=None, metavar="NAME",
                            help="Override the per-runner instance label (default <fqdn>-<runner-id>).")
  build_remote.add_argument("--reuse-policy", dest="reusePolicy", choices=["strict", "relaxed"],
                            default=None,
                            help=("CVMFS reuse strictness. 'strict' (default): reuse only on "
                                  "exact content-hash match; result is publishable. 'relaxed': also graft "
                                  "deployed packages of a blessed release matched by (name, architecture, "
                                  "build_id) for fast local dev; the result is loose-provenance and is "
                                  "refused by the publish path. Falls back to the defaults `reuse_policy:` "
                                  "value, else 'strict'."))
  build_remote.add_argument("--reuse-from", dest="reuseFrom", metavar="PATH|cvmfs", default=None,
                            help=("Reuse deployed components via their published modulefiles at this "
                                  "absolute modules-tree path (distinct from --remote-store, which is the "
                                  "tarball store). The literal 'cvmfs' resolves the exact location from the "
                                  "defaults' layout (module_dir under cvmfs_dir, top-level fields); fails if that is "
                                  "not configured. A trailing '::relaxed' or '::strict' also sets the reuse "
                                  "policy (e.g. 'cvmfs::relaxed'); it must agree with --reuse-policy if both "
                                  "are given. Defaults to $BITS_REUSE_FROM; an empty value turns reuse off."))
  build_remote.add_argument("--symlink-packages-from", dest="symlinkPackagesFrom",
                            metavar="DEPLOYMENT-ROOT", default=None,
                            help=("Find installed packages under ROOT/<architecture>/[family/]<package>/"
                                  "<version[-revision]>, or ROOT/share for shared packages. "
                                  "Link matches into the work directory with private relocated "
                                  "initialization files. No modulefiles or --reuse-from are needed."))
  build_remote.add_argument("--symlink-policy", dest="symlinkPolicy",
                            choices=["strict", "relaxed"], default="strict",
                            help=("Package symlink selection: strict (default) requires .build-hash "
                                  "to match a computed package hash (with signed reuse, a certified one); "
                                  "relaxed matches the architecture, "
                                  "family and version path without checking the hash. "
                                  "Independent of --reuse-policy."))
  build_remote.add_argument("--build-local", dest="buildLocal", metavar="PKG[,PKG...]", default="",
                            help=("Comma-separated packages to always build locally even under "
                                  "--reuse-policy relaxed (e.g. a package you need patched), rather than "
                                  "grafting them from the base."))
  build_parser.add_argument("--initdotsh-from-modules", dest="initdotshFromModules",
                            action="store_const", const=True, default=None,
                            help=("(default) Set up each build's dependency environment from the "
                                  "dependencies' modulefiles — the single source of truth for runtime "
                                  "AND development — instead of the legacy build-time init.sh. Because "
                                  "this changes build behaviour it is a HASHED input; --legacy-initdotsh "
                                  "restores the pre-modules (aliBuild-compatible) hashes."))
  build_parser.add_argument("--legacy-initdotsh", dest="initdotshFromModules",
                            action="store_const", const=False,
                            help=("Use the legacy build-time init.sh instead of deriving the dependency "
                                  "environment from modulefiles. Produces hashes byte-identical to the "
                                  "pre-modules default, so bits can still reuse alidist tarballs. Also "
                                  "selectable with BITS_LEGACY_INITDOTSH=1 in the environment — the "
                                  "aliBuild compatibility wrapper sets it."))
  build_remote.add_argument("--write-store", dest="write_store", metavar="STORE", default="",
                            help=("Where to upload newly built packages. Same syntax as --remote-store, "
                                  "except ::rw is not recognised."))
  build_remote.add_argument("--insecure", dest="insecure", action="store_true",
                            help="Don't validate TLS certificates when connecting to an https:// remote store.")
  _add_s3_connection_opts(build_remote)
  build_remote.add_argument("--prefetch-workers", dest="prefetchWorkers", type=int, default=-1,
                            metavar="N",
                            help="""\
                            Start N background threads that pre-download pre-built tarballs and source
                            archives for the packages the build needs before it needs them, so that
                            downloads overlap the (serial) preparation loop instead of blocking it. A
                            .downloading sentinel file coordinates with the build loop so no file is
                            fetched twice. Default: -1 (auto = min(builders, 4)); 0 disables prefetch.
                            Works in all build modes.
                            """)
  build_remote.add_argument("--fetch-build-requires", dest="fetchBuildRequires", action="store_true",
                            help=("Fetch or build the build-only dependencies of packages that are "
                                  "reused from a store too (by default they are skipped: nothing needs them)."))
  build_remote.add_argument("--parallel-downloads", dest="parallelDownloads", type=int, default=2,
                            metavar="N",
                            help="""\
                            Maximum number of package downloads the build scheduler runs concurrently
                            (the scheduler's "download" task cap, separate from the --builders compile
                            cap). Default: 2. Works with --builders > 1.
                            """)
  build_remote.add_argument("--parallel-sources", dest="parallelSources", type=int, default=1,
                            metavar="N",
                            help="""\
                            Download up to N source URLs in parallel within a single package's sources:
                            list. Default: 1 (sequential, preserving existing behaviour). Works in all
                            build modes.
                            """)

  build_dirs = build_parser.add_argument_group(title="Customise bits directories")
  ctx.chdir(build_dirs,
            help=("Change to the specified directory before building. "
                  "Alternatively, set BITS_CHDIR. Default '%(default)s'."))
  ctx.work_dir(build_dirs,
               help=("The toplevel directory under which builds should be done and build results "
                     "should be installed. Default '%(default)s'."))
  ctx.config_dir(build_dirs,
                 help="The directory containing build recipes. Default '%(default)s'.")
  ctx.search_path(build_dirs)
  build_dirs.add_argument("--reference-sources", dest="referenceSources", metavar="MIRRORDIR",
                          default="%(workDir)s/MIRROR",
                          help=("The directory where reference git repositories will be cloned. "
                                "'%%(workDir)s' will be substituted by WORKDIR. Default '%(default)s'."))

  build_cleanup = build_parser.add_argument_group(title="Cleaning up after building")
  build_cleanup.add_argument("--aggressive-cleanup", dest="aggressiveCleanup", action="store_true",
                             help="Delete as much build data as possible when cleaning up.")
  build_cleanup.add_argument("--no-auto-cleanup", dest="autoCleanup", action="store_false",
                             help="Do not clean up build directories automatically after a build.")

  build_system = build_parser.add_mutually_exclusive_group()
  build_system.add_argument("--prefer-system", "--always-prefer-system", dest="preferSystem",
                            nargs=0, const=True, default=False, action=_WarnAliasAction,
                            help="Always use system packages when compatible.")
  build_system.add_argument("--no-system", dest="noSystem", nargs="?", const="*", default=None, metavar="PACKAGES",
                            help="Never use system packages for the provided, command separated, PACKAGES, even if compatible.")
  build_parser.add_argument(
      "--brew", dest="brew", action="store_true", default=False,
      help=(
          "macOS only: allow recipes that source a system package from Homebrew "
          "to run 'brew install <formula>' automatically when the formula is "
          "missing. Without --brew, such recipes fail with a message telling you "
          "which formula to 'brew install'. Exported to recipe checks as "
          "BITS_BREW=1."
      ),
  )

  build_checksums = build_parser.add_argument_group(
      title="Source and patch checksum verification",
      description="Verify the integrity of downloaded source tarballs and patch files "
                  "declared with an inline checksum suffix (e.g. "
                  "\"https://example.com/foo.tar.gz,sha256:abc123...\"). "
                  "These flags override the checksum_mode / write_checksums fields "
                  "that can be set in a defaults-*.sh profile.")
  build_checksums_mode = build_checksums.add_mutually_exclusive_group()
  build_checksums_mode.add_argument(
      "--check-checksums", dest="checkChecksums", action="store_true", default=False,
      help="Verify checksums during download; warn on mismatch. "
           "Missing declarations are silently ignored. "
           "Overrides checksum_mode in the active defaults profile.")
  build_checksums_mode.add_argument(
      "--enforce-checksums", dest="enforceChecksums", action="store_true", default=False,
      help="Verify checksums during download; abort on mismatch. "
           "Also abort when a source or patch entry carries no checksum declaration. "
           "Overrides checksum_mode in the active defaults profile.")
  build_checksums_mode.add_argument(
      "--print-checksums", dest="printChecksums", action="store_true", default=False,
      help="Compute and print checksums for all sources and patches in "
           "ready-to-paste YAML format after the build completes. "
           "Works for already-compiled packages (reads from the download cache). "
           "Overrides checksum_mode in the active defaults profile.")
  build_checksums.add_argument(
      "--write-checksums", dest="writeChecksums", action="store_true", default=False,
      help="Write (or update) the checksums/<package>.checksum file in the "
           "recipe directory after the build completes. Works for already-compiled "
           "packages (reads from the download cache). Also records the pinned git "
           "commit SHA for source: + tag: packages. Independent of the mode flags "
           "above; overrides write_checksums in the active defaults profile.")

  build_cdash = build_parser.add_argument_group(
      title="Report to CDash",
      description="Submit the build's result to a CDash project at the end of the run, "
                  "as lcgcmake's ctest_submit does. Off unless --cdash is given.")
  build_cdash.add_argument(
      "--cdash", dest="cdash", metavar="URL", default=None,
      help="The project's submit.php, e.g. https://cdash.cern.ch/submit.php?project=Bits. "
           "Each failed package is a build error with its log excerpt and its log uploaded; "
           "each package built, taken from the store, or failed is reported as a CDash test; "
           "the build manifest is a note. A failed submission is only a warning.")
  build_cdash.add_argument(
      "--cdash-group", dest="cdashGroup", metavar="GROUP", default="Experimental",
      help="The CDash group (ctest's TRACK). Default: %(default)s.")
  build_cdash.add_argument(
      "--cdash-build-name", dest="cdashBuildName", metavar="NAME", default=None,
      help="The build's name on CDash. Default: PACKAGES-DEFAULTS-ARCH.")

  # Store-integrity flag
  build_parser.add_argument(
      "--store-integrity", dest="storeIntegrity", action="store_true", default=False,
      help=(
          "Enable local tarball integrity ledger.  After each upload the tarball's "
          "SHA-256 is recorded in $WORK_DIR/STORE_CHECKSUMS/.  On every subsequent "
          "recall the digest is recomputed and compared; a mismatch is a fatal error "
          "that indicates the file may have been tampered with in the remote store.  "
          "Disabled by default for backward compatibility.  "
          "Record it with 'bits use build --store-integrity' to enable it persistently."
      ),
  )

  # Provider-policy flag
  build_parser.add_argument(
      "--provider-policy", dest="providerPolicy", metavar="POLICY", default=None,
      help=(
          "Control where each repository-provider's checkout is inserted into "
          "BITS_PATH.  Format: a comma-separated list of NAME:POSITION pairs, "
          "where POSITION is either 'prepend' or 'append' (case-insensitive).  "
          "Example: --provider-policy bits-providers:prepend,myorg:append  "
          "By default every provider uses 'append' (safe mode) regardless of "
          "what its recipe declares.  This flag is the only way to grant a "
          "provider prepend access."
      ),
  )

  # From-manifest flag (build replay)
  build_parser.add_argument(
      "--from-manifest", dest="fromManifest", metavar="FILE", default=None,
      help=(
          "Rebuild the packages a manifest JSON file written by bits requested "
          "('requested_packages'); versions, defaults and tarballs are resolved "
          "afresh from the current invocation.  The PACKAGE positional argument "
          "is optional; if given, it replaces the manifest's package list.  "
          "Recalled tarballs are not checked against the manifest (remote reuse "
          "is still gated by the signed-manifest check, see --require-signed-reuse).  "
          "Example: bits build --from-manifest bits-manifest-latest.json"
      ),
  )
  return build_parser
