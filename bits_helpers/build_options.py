# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""What a build is asked to do, read once from the command line and the defaults
profile: trust, scheduling, reuse, publishing, resources and stores."""

import os
import time

from bits_helpers import fetch_cache
from bits_helpers.build_trust import stores_trust_manifest_srcs, trust_arches
from bits_helpers.log import banner, debug, dieOnError, warning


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
  dieOnError("::rw" in url and "," in url,
             "system: remote_store: ::rw takes one store, not a list (%s)" % url)
  from bits_helpers.sync import normalise_store_url
  return normalise_store_url(url[:-4] if writable else url), writable


def system_option(defaults_meta, key, default):
  """*key* of the defaults' system: section, else of the defaults themselves, else *default*."""
  system = defaults_meta.get("system", {}) or {}
  return system[key] if key in system else defaults_meta.get(key, default)


def truthy(value):
  """Whether a defaults value says yes: 1, true, yes or on, in any case. None says no."""
  return str(value).strip().lower() in ("1", "true", "yes", "on") if value is not None else False


def resolve_trust_options(args, defaultsMeta):
  """Fill in the signed-reuse options the command line left open: the trust manifest,
  whether reuse must be signed (on unless said otherwise) and the trust groups, from
  the defaults; then, with no manifest named, those of the read store."""
  # Trusted-reuse policy from the active defaults (system:), non-hashed. Lets a
  # community turn on signed reuse + point at its common manifest once, so a bare
  # `bits build` gets it. Precedence: CLI > system:.
  if not getattr(args, "trustManifest", None):
    _tm = system_option(defaultsMeta, "trust_manifest", None)
    if _tm:
      args.trustManifest = str(_tm).strip()
  # Signed reuse is ON by default: reusing an untrusted remote store is unsafe.
  # Precedence: explicit CLI flag (--require-signed-reuse / --no-require-signed-reuse,
  # True/False) > system: require_signed_reuse > built-in default (True). When on
  # but the store has no signed manifest, the reuse gate degrades to a rebuild
  # (see trusted_reuse_index), so this never breaks an uncertified store.
  if getattr(args, "requireSignedReuse", None) is None:
    _rsr = system_option(defaultsMeta, "require_signed_reuse", None)
    args.requireSignedReuse = truthy(_rsr) if _rsr is not None else True
  # Disabling the gate while a remote store is configured means recalled
  # tarballs are unpacked AND their relocate-me.sh executed with NO
  # verification at all — anyone who can write (or MITM, with --insecure) the
  # store can run code on this host. Allowed, but never silently.
  if not args.requireSignedReuse and getattr(args, "remoteStore", ""):
    warning("SIGNED REUSE IS DISABLED: tarballs recalled from %s will be "
            "unpacked and their relocation scripts executed WITHOUT any "
            "signature or checksum verification. Anyone with write access "
            "to that store can execute code on this host. Re-enable with "
            "--require-signed-reuse or system: require_signed_reuse: true.",
            args.remoteStore)
  if not getattr(args, "trustGroups", None):
    _tg = system_option(defaultsMeta, "trust_groups", None)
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
      getattr(args, "remoteStore", ""),
      system_option(defaultsMeta, "trust_manifest_prefix", "MANIFESTS/common-manifest"),
      getattr(args, "s3Endpoint", None), getattr(args, "workDir", None), trust_arches(args))
    if _guessed:
      args._guessedTrustManifests = _guessed     # names guessed, may not exist
    if _srcs:
      args.trustManifest, args._trustFromStore = ",".join(_srcs), True
      banner("Signed reuse: %d trust manifest(s) from\n  %s/",
             len(_srcs), os.path.dirname(os.path.commonprefix(_srcs)))
      debug("--require-signed-reuse: trust manifests -> %s", args.trustManifest)


def resolve_scheduling_options(args, defaultsMeta):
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
    _uf = system_option(defaultsMeta, "build_unleash_final", True)
    args.unleashFinal = _uf if isinstance(_uf, bool) \
        else str(_uf).strip().lower() in ("1", "true", "yes", "on")

  # Critical-path scheduling order for --builders (non-hashed; affects dispatch
  # order only, never build output). Precedence: explicit flag >
  # system.build_critical_path_schedule > on.
  if getattr(args, "criticalPathSchedule", None) is None:
    _cp = system_option(defaultsMeta, "build_critical_path_schedule", True)
    args.criticalPathSchedule = _cp if isinstance(_cp, bool) \
        else str(_cp).strip().lower() in ("1", "true", "yes", "on")


def resolve_reuse_policy(args, defaultsMeta, _reuse_from_policy):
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
    dieOnError(True,
               "--reuse-policy %s conflicts with --reuse-from ...::%s; "
               "specify the policy once." % (args.reusePolicy, _reuse_from_policy))
  if getattr(args, "reusePolicy", None) is None:
    args.reusePolicy = _reuse_from_policy \
        or str(system_option(defaultsMeta, "reuse_policy", "strict")).strip().lower()
  if args.reusePolicy not in ("strict", "relaxed"):
    args.reusePolicy = "strict"
  # Publish guard: relaxed builds are loose-provenance (their closure includes
  # unverified deployed binaries) and must never reach a write store / publish
  # pipeline. Refuse early and clearly.
  if args.reusePolicy == "relaxed" and getattr(args, "writeStore", ""):
    dieOnError(True,
               "--reuse-policy relaxed produces loose-provenance artifacts that cannot be "
               "published. Drop --write-store, or rebuild with --reuse-policy strict.")
  if (getattr(args, "symlinkPackagesFrom", None)
      and getattr(args, "symlinkPolicy", "strict") == "relaxed"
      and getattr(args, "writeStore", "")):
    dieOnError(True,
               "--symlink-policy relaxed produces loose-provenance artifacts that cannot be "
               "published. Drop --write-store, or use --symlink-policy strict.")


def resolve_publish_templates(args, defaultsMeta, branch_basename):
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
  from bits_helpers.cvmfs_layout import (
      resolve_cvmfs_templates, resolve_release, path_release, bake_release,
      resolve_day, bake_day, bake_variables)
  args.cvmfsTemplates = resolve_cvmfs_templates(
      defaultsMeta, os.environ.get("BITS_CVMFS_PREFIX") or None)
  # {release} is a build-level constant — the release LABEL resolved from the same
  # inputs that pick the lcg.bits branch (explicit non-trunk release: → recipe
  # branch → "main"). Bake its PATH form into the recorded templates so the publish
  # pipeline (and each .meta.json) carry a concrete slot; a trunk/main release
  # collapses the {release}/ segment out entirely (pre-release layout preserved).
  # `bits cvmfs-path` bakes the identical value for the reserve.
  # {family}/{pkg}/{tag}/{platform} stay as tokens (resolved per package).
  if args.cvmfsTemplates:
    _release_path = path_release(resolve_release(defaultsMeta, branch_basename))
    # {day} is a nightly deploy-path slot (layout-only: never hashed, never in the
    # store or manifest key). Resolve it only when a template actually uses it, so
    # non-nightly builds stay byte-identical. Frozen on args for the whole run.
    _tmpl_keys = ("path", "packages", "views", "modules", "shared", "prefix", "user_prefix")
    _has_day = any("{day}" in (args.cvmfsTemplates.get(_k) or "") for _k in _tmpl_keys)
    _day_override = getattr(args, "day", None)
    _day = resolve_day(defaultsMeta, _day_override) if _has_day else None
    if _day is not None:
      args.day = _day
      _sys_meta = (defaultsMeta or {}).get("system") or {}
      if _day_override is None and "day" not in (defaultsMeta or {}) \
         and "day" not in _sys_meta:
        warning("{day} path slot auto-filled to %r (UTC weekday). For a reserved "
                "build (bits cvmfs-path then build) pass --day explicitly so the "
                "reserve and publish agree across a UTC midnight.", _day)
    for _k in _tmpl_keys:
      if args.cvmfsTemplates.get(_k):
        _t = bake_release(args.cvmfsTemplates[_k], _release_path)
        _t = bake_day(_t, _day) if _day is not None else _t
        # Defaults variables as path slots, e.g. {root_release}; --set ones included.
        # Not in the prefixes: those are the authorization boundary.
        try:
          args.cvmfsTemplates[_k] = _t if _k in ("prefix", "user_prefix") else \
            bake_variables(_t, defaultsMeta.get("variables"))
        except ValueError as exc:
          dieOnError(True, "CVMFS %s template: %s" % (_k, exc))
    # The release (path form, "" on the main line): a release view needs one.
    args.cvmfsTemplates["release"] = _release_path
    if _day:   # a dated (nightly) path: cvmfs-publish tells it from the final destination
      args.cvmfsTemplates["day"] = _day


def resolve_run_options(args, defaultsMeta):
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
    from bits_helpers.sandbox import default_mode
    args.sandbox = default_mode(os.environ.get("BITS_SANDBOX"), system_option(defaultsMeta, "sandbox", None),
                                bool(getattr(args, "docker", False)))
  # A sandbox that cannot run, or a path its profile cannot hold: said now, not at
  # the first package built.
  if not args.dryRun:
    from bits_helpers.sandbox import refusal_at_start
    _why = refusal_at_start(args)
    dieOnError(bool(_why), "sandbox: %s" % _why)
  # The cache of sources builds download themselves (issue #129), if any.
  args.fetchCache = fetch_cache.cache_name(system_option(defaultsMeta, "fetch_cache", None))
  # Tests of the top package (--run-tests, or run_tests: under system:). Not hashed.
  if getattr(args, "runTests", None) is None:
    args.runTests = str(system_option(defaultsMeta, "run_tests", "")).strip().lower() in ("1", "true", "yes", "on")
  args.testRunId = "%d-%d" % (time.time(), os.getpid())   # ties a result to this run
  if getattr(args, "sandboxNetwork", None) is None:
    _dn = system_option(defaultsMeta, "sandbox_network", "on")
    if isinstance(_dn, bool):
      _dn = "on" if _dn else "off"
    args.sandboxNetwork = str(_dn).strip().lower()


def resolve_resource_options(args, defaultsMeta):
  """Fill in, from the defaults, the CPU oversubscription factor the command line
  left open, and set the memory assumed per job for recipes that state none."""
  # CPU oversubscription factor for the per-builder -j share. Precedence:
  #   explicit --oversubscribe  >  defaults system.build_oversubscribe  >  1.0.
  # Memory budgeting is unaffected (see effective_jobs).
  if getattr(args, "oversubscribe", None) is None:
    try:
      args.oversubscribe = float(system_option(defaultsMeta, "build_oversubscribe", 1.0))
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
  from bits_helpers.memory import parse_memory as _parse_mem
  _mpjd = system_option(defaultsMeta, "mem_per_job_default", "2 GiB")
  if str(_mpjd).strip().lower() in ("0", "off", "false", "no", "none", ""):
    args.memPerJobDefault = 0
  else:
    try:
      args.memPerJobDefault = _parse_mem(str(_mpjd))
    except ValueError:
      warning("Invalid system.mem_per_job_default %r — using 2 GiB", _mpjd)
      args.memPerJobDefault = 2048


def resolve_store_options(args, defaultsMeta):
  """Take the stores from the defaults when the command line named none, and make a
  write store given alone the read store too."""
  # Binary store URL from the active defaults (system.remote_store). Under
  # system: it is NOT hashed, so a stack-wide store never invalidates package
  # hashes (unlike env:). Precedence: CLI/bits.rc/env > system.remote_store >
  # built-in arch default. '::rw' shorthand is honoured as on the CLI.
  if (not getattr(args, "remoteStoreExplicit", False)
      and not getattr(args, "no_remote_store", False)):
    _rs, _rw = defaults_store_url(defaultsMeta)
    if _rs:
      if _rw and not getattr(args, "writeStore", ""):
        args.writeStore = _rs
      args.remoteStore = _rs

  for _old, _new in dict(getattr(args, "normalisedStores", None) or []).items():
    debug("Store %s -> %s (bits lists CERN S3 stores via swift)", _old, _new)

  # A write store alone is also the read store (as with ::rw). Set it here, not
  # only in remote_from_url, so the signed-reuse checks below see that store.
  if not getattr(args, "remoteStore", "") and getattr(args, "writeStore", ""):
    args.remoteStore = args.writeStore


def resolve_reuse_source(args, defaultsMeta, _cvmfs, raw_architecture, branch_basename):
  """Settle args.reuseFrom, the modules tree packages are reused from: --reuse-from, else
  $BITS_REUSE_FROM; "cvmfs" is the layout's (*_cvmfs*) or the templates' modules path.
  Returns the policy given with it (::strict, ::relaxed), or None."""
  # Resolve --reuse-from into an absolute modules-tree path ('cvmfs' -> the
  # defaults system: layout module_path). Nothing consumes it yet (later step).
  from bits_helpers.cvmfs_layout import (resolve_reuse_from, split_reuse_policy,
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
        defaultsMeta, raw_architecture, os.environ.get("BITS_CVMFS_PREFIX") or None,
        path_release(resolve_release(defaultsMeta, branch_basename)),
        arch=args.architecture)
    if _mp:
      _reuse_layout = dict(_cvmfs or {}, module_path=_mp)
  try:
    args.reuseFrom = resolve_reuse_from(_reuse_src, _reuse_layout)
  except ValueError as exc:
    # Only the env default 'cvmfs' for recipes without a CVMFS layout is skipped;
    # an explicit --reuse-from, or a malformed default, still stops the build.
    dieOnError(not (_reuse_env and _reuse_src == "cvmfs"), str(exc))
    warning("BITS_REUSE_FROM=%s not used: %s", os.environ.get("BITS_REUSE_FROM"), exc)
    args.reuseFrom, _reuse_from_policy = None, None
  # Nor does the env default reuse from a tree that is not there (nothing deployed
  # for this architecture, or a template bits cannot expand).
  if _reuse_env and args.reuseFrom and not os.path.isdir(args.reuseFrom):
    warning("BITS_REUSE_FROM=%s not used: %s is not a directory",
            os.environ.get("BITS_REUSE_FROM"), args.reuseFrom)
    args.reuseFrom, _reuse_from_policy = None, None
  return _reuse_from_policy
