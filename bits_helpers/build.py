# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

from os.path import abspath, exists, basename, dirname, join, realpath
from os import makedirs, unlink, readlink, rmdir
from pathlib import Path
from bits_helpers import __version__
from bits_helpers.log import debug, info, banner, warning
from bits_helpers.log import dieOnError
from bits_helpers import crates_registry, pip_pins, pypi_index, site
from bits_helpers.manifest import pip_recipe
from bits_helpers.repo_provider import (fetch_repo_providers_iteratively, load_always_on_providers,
                                        announce_providers, MAX_PROVIDER_ITERATIONS,
                                        no_recipes_hint)
from bits_helpers.memory import effective_jobs
from bits_helpers.checksum import (parse_entry as parse_checksum_entry,
                                    enforcement_mode as checksum_enforcement_mode,
                                    write_checksums_enabled,
                                    checksum_file as compute_checksum_file)
from bits_helpers.cmd import execute, DockerRunner, BASH, install_wrapper_script, getstatusoutput
from bits_helpers.cmd import credential_free_env
from bits_helpers.sandbox import container_without_network, without_network, wrap_build_command
from bits_helpers.container_engine import engine as container_engine
from bits_helpers.utilities import prunePaths, symlink, call_ignoring_oserrors, topological_sort
from bits_helpers.utilities import resolve_store_path, resolve_links_path, ver_rev, tarball_name, is_virtual_package, hook_names
from bits_helpers.utilities import cli_environment
from bits_helpers.arch import detectArch, effective_arch, SHARED_ARCH, compute_combined_arch, compute_own_hash_arch
from bits_helpers.defaults import parseDefaults, readDefaults
from bits_helpers.matchers import resolve_variables, exported_flavours
from bits_helpers.packages import getPackageList
from bits_helpers.initdotsh import generate_initdotsh
from bits_helpers.hashing import storeHashes
from bits_helpers.defaults import validateDefaults, incompatibleFlavorDefaults
from bits_helpers.utilities import Hasher
from bits_helpers.utilities import resolve_tag, resolve_version, short_commit_hash, resolve_spec_data
from bits_helpers.utilities import apply_version_from
from bits_helpers.rev_index import REVISION_TOKEN_PATTERN
from bits_helpers.paths import resolveLocalPath, getConfigPaths
from bits_helpers.git import Git, git
from bits_helpers.sl import Sapling
from bits_helpers.scm import SCMError
from bits_helpers.sync import NoRemoteSync, remote_from_url, store_urls
from bits_helpers.build_config import BuildConfig
from bits_helpers import plan as _plan
from bits_helpers import fetch_cache, packed_ledger
from bits_helpers.build_progress import BuildProgress, package_info, package_label, set_package_progress
from dataclasses import dataclass, field
from bits_helpers.workarea import (logged_scm, updateReferenceRepoSpec,
                                   checkout_sources, fetch_window)
try:
  from bits_helpers.resource_monitor import run_monitor_on_command
except Exception:
  pass
from bits_helpers.log import ProgressPrint, log_current_package
from glob import glob
from collections import OrderedDict
from shlex import quote
import tempfile

import concurrent.futures
import importlib
import json
import socket
import os
import urllib.parse
import re
import shutil
import shlex
import sys
import time
import subprocess

from jinja2.sandbox import SandboxedEnvironment

def writeAll(fn, txt) -> None:
  with open(fn, "w") as f:
    f.write(txt)


def apply_defaults_legacy_initdotsh(args, defaults_meta, explicit) -> bool:
  """Let a defaults file select the legacy (pre-modules) init.sh.

  A defaults profile may declare ``system: legacy_initdotsh: true`` (a bare
  top-level ``legacy_initdotsh`` is also honoured). When it does and the user
  did NOT choose explicitly (*explicit* False — no ``--legacy-initdotsh`` /
  ``--initdotsh-from-modules`` flag and no ``BITS_LEGACY_INITDOTSH`` env), flip
  ``args.initdotshFromModules`` to legacy and strip the ``BITS_INITDOTSH_FROM_
  MODULES`` marker that the defaults reader injected into the (hashed) defaults
  env during the parse — so package hashes come out byte-identical to
  pre-modules and alidist tarballs stay reusable.

  Returns True when it flipped to legacy, else False. No-op if already legacy
  or if the user was explicit.
  """
  sysd = defaults_meta.get("system", {}) or {}
  want_legacy = str(
      sysd.get("legacy_initdotsh", defaults_meta.get("legacy_initdotsh", ""))
      ).strip().lower() in ("1", "true", "yes", "on")
  if not (want_legacy and not explicit and getattr(args, "initdotshFromModules", False)):
    return False
  args.initdotshFromModules = False
  env = defaults_meta.get("env")
  if isinstance(env, dict):
    env.pop("BITS_INITDOTSH_FROM_MODULES", None)
  return True


def add_initdotsh_hash_marker(defaults_meta, enabled) -> None:
  """Add the module-based init.sh mode to the defaults package hash inputs."""
  if not enabled:
    return
  env = defaults_meta.get("env")
  if not isinstance(env, dict):
    env = OrderedDict()
    defaults_meta["env"] = env
  env["BITS_INITDOTSH_FROM_MODULES"] = "1"


def resolve_initdotsh_mode(args) -> bool:
  """Set ``args.initdotshFromModules``: the --initdotsh-from-modules /
  --legacy-initdotsh flag, else legacy when BITS_LEGACY_INITDOTSH is set (the
  aliBuild wrapper sets it), else from modules (the default). Returns whether
  the choice was explicit (flag or env var): only then does it win over a
  defaults file's ``legacy_initdotsh`` (apply_defaults_legacy_initdotsh)."""
  explicit = (getattr(args, "initdotshFromModules", None) is not None
              or os.environ.get("BITS_LEGACY_INITDOTSH", "").strip() != "")
  if getattr(args, "initdotshFromModules", None) is None:
    args.initdotshFromModules = os.environ.get(
      "BITS_LEGACY_INITDOTSH", "").strip().lower() not in ("1", "true", "yes", "on")
  return explicit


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


def prepare_hash_inputs(spec, specs, defaults, default_vars, config_dir,
                        branch_basename="", branch_stream="", devel=None,
                        devel_version=None, default_expand_recipe=False) -> None:
  """Resolve what storeHashes() hashes for *spec*: tag and commit, version,
  sources, patches, variables and recipe text. `bits build` and `bits status`
  both use it, so that they compute the same package identity.

  *devel* is called for a development package with a source, once its tag is
  resolved; it sets commit_hash, devel_hash and tag from the checkout.
  *devel_version*, if set, then replaces a development package's version
  (--devel-prefix). *default_expand_recipe* (the defaults' `expand_recipe`)
  expands every recipe body strictly. *spec* needs its scm_refs when it has a
  source.
  """
  spec["commit_hash"] = "0"
  # version_from: <var> — take version (and, for a source-less package, tag +
  # commit_hash) directly from a named defaults variable. Runs before the tag
  # defaulting / source blocks so a synthetic package can be versioned by e.g.
  # the LCG release without a source. No-op unless the recipe sets version_from.
  apply_version_from(spec, default_vars)
  if "tag" not in spec:
    spec["tag"] = spec["version"]
  if "source" in spec:
    # Tag may contain date params like %(year)s, %(month)s, %(day)s, %(hour),
    # plus any variable from the defaults profile / the recipe (e.g. an
    # override of tag: "%(release)s" driven by variables: release:).
    spec["tag"] = resolve_tag(spec, default_vars)
    # First, we try to resolve the "tag" as a branch name, and use its tip as
    # the commit_hash. If it's not a branch, it must be a tag or a raw commit
    # hash, so we use it directly. A development package then takes its
    # commit from the checkout (devel).
    spec["commit_hash"] = spec["scm_refs"].get("refs/heads/" + spec["tag"], spec["tag"])
    if spec.get("is_devel_pkg") and devel is not None:
      devel(spec)

  if "sources" in spec:
    # Expand a templated tag (e.g. "v%(version)s") for tarball sources too.
    # The git branch above only resolves it when a `source:` is present, so a
    # tarball-only recipe kept the raw tag, which then leaked into commit_hash
    # and the SOURCES/<pkg>/<version>/<tag> path. No-op for literal tags.
    spec["tag"] = resolve_tag(spec, default_vars)
    spec["sources"] = [resolveLocalPath(config_dir, s) for s in spec["sources"]]
    spec["commit_hash"] = spec["tag"]
  # Version may contain date params like tag, plus %(commit_hash)s,
  # %(short_hash)s and %(tag)s.
  spec["version"] = resolve_version(spec, defaults, branch_basename, branch_stream)

  spec.setdefault("variables", OrderedDict(spec.get("variables", {})))
  variables = spec["variables"]
  declared = bool(variables)   # the recipe's own, before the python_* ones
  # Python's own recipe gets them too (e.g. for its site-packages path), but
  # its body stays soft (below) as before: only a recipe that requires Python
  # has always been expanded strictly through them.
  if "Python" in spec.get("requires", []) or spec["package"] == "Python":
    # Find the Python package spec safely
    python_version_str = ""
    py_spec = specs.get("Python")
    if isinstance(py_spec, dict):
      python_version_str = (py_spec.get("version", "") or "").replace("v", "")
    python_version = python_version_str.split(".") if python_version_str else []

    # Safely extract major, minor, patch versions
    major = python_version[0] if len(python_version) > 0 else "0"
    minor = python_version[1] if len(python_version) > 1 else "0"
    patch = python_version[2] if len(python_version) > 2 else "0"

    # Populate variables dictionary
    variables.update({
        "python_major_version": major,
        "python_minor_version": minor,
        "python_patch_version": patch,
        "python_major_minor": f"{major}.{minor}",
        "python_major_minor_str": f"{major}{minor}",
    })
  for k, v in variables.items():
    if not isinstance(v, str):
      # YAML reads an unquoted 3.10 as the number 3.1: quote such values.
      if isinstance(v, float):
        warning("%s: variable %s is the number %r; quote it if it is a version",
                spec["package"], k, v)
      v = str(v)
    variables[k] = resolve_spec_data(spec, v, defaults, branch_basename, branch_stream)
  if "source" in spec:
    spec["source"] = resolve_spec_data(spec, spec["source"], defaults, branch_basename, branch_stream)
  if "sources" in spec:
    spec["sources"] = [resolve_spec_data(spec, src, defaults, branch_basename, branch_stream) for src in spec["sources"]]
  if "patches" in spec:
    spec["patches"] = [resolve_spec_data(spec, p, defaults, branch_basename, branch_stream) for p in spec["patches"]]
  # Variables defined in the active --defaults profile's `variables:` block are
  # available to every recipe body.  When a recipe does not itself opt into
  # expansion (no `variables:` / `expand_recipe: true`) we expand it in SOFT
  # mode: only known variables are substituted and any other %(...)s / bare %
  # is left untouched, so profile-wide variables never clobber or break a
  # recipe that happens to contain a literal %(...)s or shell `%`. A defaults
  # profile with `expand_recipe: true` makes every recipe body strict.
  default_vars = default_vars or None
  recipe_opts_in = bool(declared or "Python" in spec.get("requires", [])
                        or spec.get("expand_recipe", False) or default_expand_recipe)
  if recipe_opts_in or default_vars or variables:
    spec["recipe"] = resolve_spec_data(spec, spec["recipe"], defaults,
                                       branch_basename, branch_stream,
                                       default_vars=default_vars,
                                       strict=recipe_opts_in)

  if spec.get("is_devel_pkg") and devel_version is not None:
    spec["version"] = devel_version


def prefetch_wanted(build_order, states):
  """[(package, with its sources)] worth prefetching, from the plan *states*: an
  installed or linked package needs neither tarball nor sources, one from the
  store no sources. Without a plan, everything."""
  return [(p, states.get(p) != _plan.REMOTE) for p in build_order
          if states.get(p) not in (_plan.INSTALLED, _plan.LOCAL_TARBALL, _plan.OVERLAY,
                                   _plan.SYMLINK)]


def _prefetch_package(spec, sync_helper, work_dir, build_arch, source_arch=None,
                      sources=True) -> None:
  """Background task: prefetch the prebuilt tarball + all source archives.

  Uses the sentinel-file mechanism (``<path>.downloading`` files; see
  ``bits_helpers.download``) so that the main build loop can detect
  in-progress downloads and wait for completion.

  Sentinel for the tarball: ``<tar_hash_dir>.downloading``.
  Sentinels for source archives: ``<source_file>.downloading`` (managed inside
  ``download()`` via ``_acquire_download``/``_wait_for_sentinel``).

  This function is designed to be run in a thread pool; its result is never
  collected, so any exception it raises is silently swallowed by the executor.
  It must therefore not depend on state the main loop has not yet produced.

  In particular ``spec["hash"]`` is assigned per package inside the build loop
  (``storeHashes`` / the revision counter), in topological order because a hash
  folds in its dependencies' hashes. The prefetch pool, however, is submitted
  BEFORE that loop starts, so for any package not yet processed ``spec["hash"]``
  does not exist yet. Return quietly in that case instead of raising a swallowed
  KeyError: prefetch is a best-effort speedup, the main loop fetches the tarball
  synchronously anyway.
  """
  from bits_helpers.download import _acquire_download, _wait_for_sentinel, download
  from bits_helpers.checksum import parse_entry as _pe

  if not spec.get("hash"):
    debug("Prefetch skipped for %s: hash not computed yet", spec.get("package"))
    return

  arch = effective_arch(spec, build_arch)
  tar_hash_dir = os.path.join(work_dir, resolve_store_path(arch, spec["hash"]))

  # --- Tarball prefetch -------------------------------------------------------
  if not spec.get("is_devel_pkg"):
    # Try to atomically claim the tarball download slot.
    # sentinel path: tar_hash_dir + ".downloading"
    if _acquire_download(tar_hash_dir):
      try:
        os.makedirs(tar_hash_dir, exist_ok=True)
        sync_helper.fetch_tarball(spec)
      finally:
        # Always remove the sentinel so the main loop is never left waiting.
        sentinel = tar_hash_dir + ".downloading"
        try:
          os.unlink(sentinel)
        except OSError:
          pass
    else:
      # Another thread is already fetching this tarball; just wait.
      _wait_for_sentinel(tar_hash_dir)

  if not sources:              # reused from the store: its sources are not needed
    return
  # --- Source archive prefetch ------------------------------------------------
  # Warms the download cache (SOURCES/cache) only, file:// sources aside; checkout_sources
  # copies from there. download() uses _acquire_download/_wait_for_sentinel internally, so
  # concurrent prefetch threads coordinate automatically. The entries are
  # resolved exactly as checkout_sources resolves them ((arch)url gates,
  # $(...) expressions), for the raw build architecture it uses.
  from bits_helpers.workarea import active_source_entries
  # Same source-upload gate as checkout_sources: prefetch may be the first
  # fetch of an upstream archive, and a redistribution-forbidden source must
  # not be archived to a (possibly world-readable) store from here either.
  from bits_helpers.sync import source_sync_for
  sync_helper = source_sync_for(spec, sync_helper)
  checksums = spec.get("source_checksums") or {}
  try:
    entries = active_source_entries(spec, source_arch or build_arch)
  except OSError as exc:
    debug("Prefetch: cannot resolve sources of %s: %s", spec.get("package", "?"), exc)
    return
  for s in entries:
    url, inline_checksum = _pe(s)
    src_checksum = checksums.get(url) or inline_checksum
    try:
      download(url, None, work_dir, checksum=src_checksum,
               enforce_mode="off", sync_helper=sync_helper)
    except (Exception, SystemExit):  # dieOnError (bad URL) raises SystemExit
      # Prefetch is best-effort: log the error but don't abort.
      debug("Prefetch: error downloading %s for %s (will retry at build time)",
            url, spec.get("package", "?"))


def readHashFile(fn):
  try:
    with open(fn) as f:
      return f.read().strip("\n")
  except OSError:
    return "0"


def _localize_manifest(src, work_dir):
  """Return a local filesystem path for a manifest *src*.

  A local path is returned unchanged; a URL is fetched afresh (with its detached
  ``.sig``) into ``MANIFESTS/trust``, once per build, so the trust-index and
  trust-records loaders verify the same copy. A failed fetch raises: the
  callers then reuse nothing from that manifest (never an older cached copy).
  """
  from bits_helpers.download import fetch_signed_manifest
  return fetch_signed_manifest(src, os.path.join(work_dir, "MANIFESTS", "trust"), work_dir)


_TRUST_IMPORT_WARNED = False


def _try_import_trust():
  """Return the ``bits_helpers.trust`` module, or ``None`` if it can't be imported.

  ``trust`` hard-depends on the optional ``cryptography`` package. When it (or any
  other import dependency) is absent, signed-reuse verification is simply
  unavailable: every caller here fails CLOSED (no reuse -> rebuild) rather than
  letting an ``ImportError`` abort the build. Warns once so the operator knows to
  install ``cryptography`` to re-enable signed reuse.
  """
  global _TRUST_IMPORT_WARNED
  try:
    from bits_helpers import trust
    return trust
  except Exception as exc:  # ImportError (cryptography missing) or anything else
    if not _TRUST_IMPORT_WARNED:
      warning("Signed-reuse support is unavailable (%s). Install the "
              "'cryptography' package in the bits environment to enable "
              "--require-signed-reuse; until then remote tarballs are not "
              "verified and will be rebuilt instead of reused.", exc)
      _TRUST_IMPORT_WARNED = True
    return None


def _load_trusted_index(src, work_dir, accept_groups, fetched=None):
  """Verify one signed manifest (local path or URL) -> (key_id, {(arch, hash): sha256}).

  Returns ``(None, {})`` on any failure (missing/unreachable/untrusted, or the
  signing library not installed), so a caller can degrade to a rebuild rather
  than crash — fail-closed. *fetched* (a set) gets *src* once it is read.
  """
  trust = _try_import_trust()
  if trust is None:
    return None, {}
  try:
    local = _localize_manifest(src, work_dir)
    if fetched is not None:
      fetched.add(src)
    return trust.trusted_object_index(local, accept_groups=accept_groups)
  except Exception as exc:
    warning("--require-signed-reuse: could not fetch/verify %s (%s); those "
            "entries will not be reused.", src, exc)
    return None, {}


def _file_id(path):
  """(realpath, inode, size, mtime_ns) of *path*: the same file, unchanged."""
  st = os.stat(path)
  return (os.path.realpath(path), st.st_ino, st.st_size, st.st_mtime_ns)


def _flush_manifest(manifest):
  try:
    manifest.flush()
  except Exception as exc:          # pylint: disable=broad-except
    debug("manifest: not flushed at exit: %s", exc)


def _record_package(args, spec, outcome, work_dir):
  """Add *spec* to the build manifest, with its tarball in this work dir when there is
  one: its sha256 is what cvmfs-publish checks, for an installed package too."""
  arch = effective_arch(spec, args.architecture)
  tar = os.path.join(work_dir, resolve_store_path(arch, spec["hash"]),
                     tarball_name(spec, arch))
  args.manifest.add_package(spec, outcome, tar if os.path.isfile(tar) else None,
                            effective_architecture=arch)


def trusted_reuse_index(args, work_dir):
  """The index of load_trusted_reuse_index for this run's --trust-manifest and
  --trust-groups, loaded once and kept on *args*."""
  cached = getattr(args, "_trustedReuseIndex", None)
  if cached is not None:
    return cached
  raw = getattr(args, "trustManifest", None)
  sources = [s.strip() for s in str(raw or "").split(",") if s.strip()]
  raw_groups = getattr(args, "trustGroups", None)
  accept_groups = ([g.strip() for g in raw_groups.split(",") if g.strip()]
                   if raw_groups else None)
  args._trustedReuseIndex = load_trusted_reuse_index(
      sources, work_dir, accept_groups, getattr(args, "_guessedTrustManifests", None),
      getattr(args, "writeStore", ""))[0]
  return args._trustedReuseIndex


def load_trusted_reuse_index(sources, work_dir, accept_groups=None, guessed=None, write_store=""):
  """Return the verified {(effective_architecture, hash): tarball_sha256} index
  for --require-signed-reuse, with the sources that verified and those that did not.

  *sources* may name several signed manifests, one per architecture plus
  ``common-manifest-shared.json``; this merges their indexes.
  Each is signature-verified independently. A hash alone is not unique (it does
  not include the architecture), the stored object (architecture, hash) is.
  An empty map means nothing is attested, so every remote reuse fails closed.
  *guessed*: the sources whose names were guessed and may not exist.
  """
  index = {}
  if not sources:
    warning("--require-signed-reuse set without --trust-manifest; "
            "no remote tarball will be reused.")
  guessed = guessed or set()
  absent, unverified, verified, fetched = [], [], [], set()
  conflicts = set()
  for src in sources:
    kid, part = _load_trusted_index(src, work_dir, accept_groups, fetched)
    if not kid and src in guessed and _url_not_found(src):
      # A guessed name (e.g. the -shared manifest) that the store simply lacks.
      debug("--require-signed-reuse: no manifest at %s (name guessed); skipped", src)
      absent.append(src)
      continue
    if not kid:
      warning("--require-signed-reuse: could not verify signed manifest %s; "
              "its tarballs will not be reused.", src)
      if src in fetched or src not in guessed:    # a guess is there only once read
        unverified.append(src)
      continue
    verified.append(src)
    for key, sha in part.items():
      if key in conflicts:
        continue
      if key in index and index[key] != sha:
        # Two verified manifests disagree about one stored object: the store is
        # inconsistent somewhere, so neither is trusted for it.
        warning("--require-signed-reuse: %s@%s is certified with two sha256 (%s, %s); "
                "it will not be reused.", key[1], key[0], index[key], sha)
        conflicts.add(key)
        del index[key]
        continue
      index[key] = sha
    debug("Trusted reuse index from %s (signed by %s): %d entries%s",
          src, kid, len(part),
          "" if accept_groups is None else " (groups: %s + common)" % ",".join(accept_groups))
  if sources and len(absent) == len(sources):
    warning("--require-signed-reuse: no signed manifest found in the store (%s); "
            "no remote tarball will be reused.", ", ".join(absent))
  # Through bits-store, no manifest at all may be a /MANIFESTS binding pointing elsewhere:
  # its revision markers would be missed too. One that holds the orchestrator's marker is
  # right, and the architecture new: nothing certified for it yet.
  through = [w for w in store_urls(write_store) if w.startswith("bits-store+")]
  marker = (sources and len(absent) == len(sources) and through
            and _orchestrator_marker(through[0], work_dir))
  if marker:
    from bits_helpers import orchestrated
    warning("--require-signed-reuse: nothing is certified for this architecture yet (its first "
            "build?): nothing will be reused. The store's /MANIFESTS holds the marker of %s, "
            "so the build goes on: check that is this store's orchestrator.",
            orchestrated.describe(marker))
    through = []
  dieOnError(sources and not verified and through,
             "Stopping: the build writes through bits-store, but no signed manifest could be "
             "read (%s), so nothing would be reused and the store's revision markers may be "
             "out of reach too (check the store's /MANIFESTS binding, the trust manifests "
             "and the warnings above). If the store has no signed manifest yet, build with "
             "--no-require-signed-reuse." % ", ".join(sources))
  return index, verified, unverified


def _orchestrator_marker(store_url, work_dir):
  """The MANIFESTS/orchestrator.json the bits-store at *store_url* serves (its /MANIFESTS
  binding is one an orchestrator certifies in); None when none, or unsure."""
  from bits_helpers import orchestrated
  try:
    return orchestrated.for_store(store_url, work_dir)
  except orchestrated.Unknown as exc:
    debug("--require-signed-reuse: %s", exc)
    return None


def _url_not_found(url):
  """True only if *url* is an http(s) URL answering 404 (not on other errors)."""
  if not str(url).startswith(("http://", "https://")):
    return False
  import urllib.request
  import urllib.error
  try:
    urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=10).close()
  except urllib.error.HTTPError as exc:
    return exc.code == 404
  except Exception:  # pylint: disable=broad-except
    return False
  return False


def trusted_reuse_records(args, work_dir):
  """Verified common-manifest package entries — the primary rev-index source.

  Once the S3 store keeps only hash-keyed tarballs (no version links),
  the revision counter derives its ``(version, revision, hash)`` history from the
  signed common manifest instead of scanning ``TARS/<arch>/<pkg>/``. This returns
  the accepted package entries of every configured --trust-manifest (same sources
  and group policy as :func:`trusted_reuse_index`), each carrying
  ``package/version/revision/effective_architecture/hash``. Memoised on *args*;
  empty when signed reuse is off, in which case the counter falls back to the
  rev-index markers (and, until Phase 2d, the local version links).
  """
  cached = getattr(args, "_trustedReuseRecords", None)
  if cached is not None:
    return cached
  trust = _try_import_trust()
  if trust is None:
    args._trustedReuseRecords = []      # cache the miss: don't retry per package
    return []
  raw = getattr(args, "trustManifest", None)
  sources = [s.strip() for s in str(raw or "").split(",") if s.strip()]
  raw_groups = getattr(args, "trustGroups", None)
  accept_groups = ([g.strip() for g in raw_groups.split(",") if g.strip()]
                   if raw_groups else None)
  records = []
  for src in sources:
    try:
      kid, entries = trust.trusted_records(
        _localize_manifest(src, work_dir), accept_groups=accept_groups)
      if kid:
        records.extend(entries)
    except Exception as exc:
      debug("rev-index: could not load records from %s (%s)", src, exc)
  args._trustedReuseRecords = records
  return records


def _cached_store_listing(sync_helper, arch, pkg_hash):
  """The store listing for (arch, hash), from the plan's if it listed that key.

  The plan lists the keys this counter will need 16 at a time; asking again here
  costs a connection each, ~110 ms per reused package. Only listings made live
  in this run are published, and never when a write store makes our own uploads
  change what the store holds.
  """
  cache = getattr(sync_helper, "_planListings", None)
  if cache is None:
    return sync_helper.list_store_tarballs(arch, pkg_hash)
  key = (arch, pkg_hash)
  if key not in cache:
    cache[key] = sync_helper.list_store_tarballs(arch, pkg_hash)
  return cache[key]


def _store_revision_records(spec, spec_arch, work_dir, sync_helper):
  """``[(revision, hash), …]`` read from the NAMES of our own content objects.

  This is the authoritative ``hash -> revision`` direction, and the only source
  that can answer "what revision does the store already use for *my* hash?".

  Both other sources answer the opposite question. The rev-index markers are
  keyed ``revision -> hash`` and are write-once, so once revision 1 is claimed by
  hash A, a later build of hash B at revision 1 cannot record itself; the manifest
  likewise only lists revisions that were certified. When a hash is missing from
  both, the counter sees its revision as "busy", assigns N+1, and then
  ``fetch_tarball`` — which matches purely by hash — happily unpacks the tarball
  named ``-N`` into the ``-(N+1)`` install root. Every reused package then fails.

  Reading the name back makes the counter self-correcting, and keeps a wiped or
  diverged rev-index from ever desynchronising the install directory from the
  tarball it contains.

  A hash dir *should* hold exactly one object, but the upload HEAD-skip is keyed
  on the full key (hash AND file name, see ``upload_symlinks_and_tarball``), so a
  hash that was once uploaded under two revision labels keeps both. We therefore
  pick the LOWEST numeric revision — the label that landed first — which is stable
  across builders and matches what an earlier build would already have installed.

  Hashes are probed in ``remote_hashes`` preference order and we stop at the first
  that yields a record: that hash is the one ``better_tarball`` would pick anyway.
  Local files (already prefetched) are consulted before the network.

  Returns at most one ``(revision, hash)`` pair, so the fold cannot tie against
  itself.
  """
  from bits_helpers import rev_index

  def _revs(names):
    # Skip revision-less objects (force_revision="" -> ""), and localN objects:
    # _fold_revision_records only ever matches against remote_hashes, and local
    # revisions are never published, so a localN record here could only mislabel
    # a remote tarball. Mirrors the version-link scan's own local/remote split.
    return sorted(int(rev) for rev in
                  (rev_index.revision_from_tarball(n, spec["package"],
                                                   spec["version"], spec_arch)
                   for n in names or ())
                  if rev and not rev.startswith("local"))

  for pkg_hash in spec["remote_hashes"]:
    try:
      local = os.listdir(os.path.join(work_dir,
                                      resolve_store_path(spec_arch, pkg_hash)))
    except OSError:
      local = []
    # The local hash dir may exist but be EMPTY: _prefetch_package makes it before
    # downloading. Never let that suppress the remote lookup — an empty local
    # listing is "unknown", not "absent".
    revs = _revs(local)
    if not revs:
      revs = _revs(_cached_store_listing(sync_helper, spec_arch, pkg_hash))
    if revs:
      if len(revs) > 1:
        warning("Store holds %s revisions %s for %s %s under one hash (%s); "
                "using the lowest.", len(revs), ", ".join(map(str, revs)),
                spec["package"], spec["version"], pkg_hash)
      # preference order: the first hash that exists is the one better_tarball
      # would pick anyway, so stop here.
      return [(str(revs[0]), pkg_hash)]
  return []


def _select_cached_tarball(tarballs, spec, spec_arch):
  """Pick the tarball to unpack, or "" to force a rebuild.

  ``fetch_tarball`` matches purely by HASH, and its name regex makes the revision
  group optional, so it happily hands back an object named ``-1`` when the counter
  assigned revision 2. build_template.sh then extracts the archive and moves
  ``TMP/<hash>/<pkg>/<version>-<revision>`` into INSTALLROOT — a path that does not
  exist in the ``-1`` tree — and the reused package fails with no useful error.

  So require the name to agree with ``spec["revision"]``. A revision-less object
  (``force_revision=""``) is still accepted, since it has no revision to disagree
  with. Anything else is discarded: rebuilding is always safe, unpacking the wrong
  revision never is.
  """
  if not tarballs:
    return ""
  want = "{pkg}-{ver}-{rev}.{arch}.tar.gz".format(
    pkg=spec["package"], ver=spec["version"], rev=spec["revision"], arch=spec_arch)
  revless = "{pkg}-{ver}.{arch}.tar.gz".format(
    pkg=spec["package"], ver=spec["version"], arch=spec_arch)
  for name in (want, revless):
    for tarball in tarballs:
      if os.path.basename(tarball) == name:
        return tarball
  warning("Ignoring cached tarball(s) %s for %s: none matches the assigned "
          "revision %s. Rebuilding instead of unpacking a mismatched tree.",
          ", ".join(sorted(os.path.basename(t) for t in tarballs)),
          spec["package"], spec["revision"])
  return ""


def _revision_index_records(spec, spec_arch, args, work_dir, sync_helper):
  """``[(revision, hash), …]`` candidates for (pkg, version, arch).

  Union of the store's own content-object names (authoritative for OUR hash), the
  certified common-manifest records, and the S3 rev-index markers (supplement, for
  uncertified rebuilds). A LIST of pairs, because one revision can legitimately
  carry several hashes (rebuilt after a recipe change). Best-effort: an empty list
  just means the counter relies on whatever local version links are present.

  For any hash the store has an object for, the object's NAME is definitive, so we
  drop every manifest/marker pair that mentions that same hash. Ordering alone
  would NOT achieve this: ``better_tarball`` tie-breaks on the position of the hash
  in ``remote_hashes``, and for two records with the SAME hash the tie resolves in
  favour of whichever is folded LAST. Filtering removes the tie entirely, so a
  stale ``(revision, our-hash)`` pairing can never out-rank the real object name.
  Pairs for other hashes are kept: they still reserve their revision numbers.
  """
  from bits_helpers import rev_index
  manifest_recs = rev_index.manifest_records(
    trusted_reuse_records(args, work_dir),
    spec["package"], spec["version"], spec_arch)
  markers = sync_helper.read_rev_markers(spec["package"], spec["version"], spec_arch)

  store_recs = _store_revision_records(spec, spec_arch, work_dir, sync_helper)
  covered = {h for _, h in store_recs}
  if covered:
    manifest_recs = [(r, h) for r, h in manifest_recs if h not in covered]
    markers = {r: h for r, h in markers.items() if h not in covered}
  return rev_index.merge_records(store_recs + manifest_recs, markers)


def reserve_revision(spec, arch, sync_helper, busy, attempts=20):
  """The revision just picked, or the next free one: its store marker is written now,
  before the build, so a build of another hash running meanwhile takes another number.
  A store that cannot be asked keeps the number (the upload records it, as before)."""
  first = rev = int(spec["revision"])
  mine = spec["remote_revision_hash"]
  for _ in range(attempts):
    try:
      holder = sync_helper.claim_rev_marker(spec["package"], spec["version"], str(rev), arch, mine)
    except Exception as exc:          # pylint: disable=broad-except
      warning("%s: could not reserve revision %d in the store (%s)", spec["package"], rev, exc)
      return str(rev)
    if holder is None or holder == mine:
      return str(rev)
    debug("%s: revision %d was taken by %s meanwhile", spec["package"], rev, holder)
    busy.add(rev)
    rev = min(set(range(1, max(busy) + 2)) - busy)
  warning("%s: no free revision to reserve after %d tries; using %d", spec["package"], attempts, first)
  return str(first)


def _fold_revision_records(records, spec, candidate, busy_revisions, revision_prefix):
  """Fold rev-index ``{revision: hash}`` records into the revision counter state.

  Mirrors the version-link scan: a record whose hash matches this
  build becomes a reuse candidate (via :func:`better_tarball`); any other reserves
  its revision number in *busy_revisions*. Records are remote-only — local
  revisions are never published, so they never appear here. Returns the updated
  ``(candidate, busy_revisions)``.

  Invoked when the scan found no candidate or only a local revision. Matching
  remote records take precedence over a local candidate.

  *records* is a list of ``(revision, hash)`` PAIRS, not a map: one revision may
  carry several hashes (rebuilt after a recipe change), and collapsing them would
  hide the very hash we are about to reuse — the counter would then mark that
  revision busy, assign a fresh one, and still unpack the old revision's tarball.
  A revision that matches on ANY of its hashes is reused; `busy` only collects
  revisions none of whose hashes we can use (and is ignored anyway once a
  candidate exists, since we then reuse instead of assigning).
  """
  for rev, rev_hash in (records or ()):
    if rev_hash in spec["remote_hashes"]:
      candidate = better_tarball(spec, candidate, (rev, rev_hash, None))
    elif rev.startswith(revision_prefix) and rev[len(revision_prefix):].isdigit():
      busy_revisions.add(int(rev[len(revision_prefix):]))
  return candidate, busy_revisions


def _store_container_root(store, endpoint=None):
  """Anonymous http(s) container root for a read store, or None if unsupported.

  http(s) stores host manifests directly beneath them; ``b3://``/``s3://`` map to
  the bucket's anonymous swift read URL (manifests are fetched over http).
  Non-swift S3 should pass an explicit --trust-manifest.
  """
  store = str(store or "")
  if store.startswith(("http://", "https://")):
    return store.rstrip("/")
  if store.startswith("bits-store+"):          # the service's root: its /MANIFESTS binding
    u = urllib.parse.urlsplit(store[len("bits-store+"):])
    return "%s://%s" % (u.scheme, u.netloc) if u.scheme in ("http", "https") and u.netloc else None
  if store.startswith(("b3://", "s3://")):
    bucket = store.split("://", 1)[1].split("/", 1)[0].split("::", 1)[0]
    if bucket:
      ep = str(endpoint or site.get("store.s3_endpoint") or "").rstrip("/")
      if not ep:
        return None
      return "%s/swift/v1/%s" % (ep, bucket)
  return None


def trust_manifest_srcs(store, prefixes, endpoint, work_dir, arch):
  """``(sources, guessed)``: the signed manifests a build trusts.

  *prefixes* is one prefix or several, comma-separated, in order of preference
  (e.g. ``STAGING/common-manifest,MANIFESTS/common-manifest``): for each
  architecture's manifest, the first prefix that has one is used, so a later
  prefix only fills in the architectures the earlier ones lack. The one used is
  not checked here: an expired or unverifiable one is not replaced by a later
  prefix's. Prefer the manifests actually in the store (arch-independent
  hashes) over names guessed from our own arch; *guessed* is the set of guessed
  names (they may not exist). With guesses only (no listing found any), every
  prefix's guesses are kept, so their indexes are merged, not preferred.
  """
  order = [p.strip().lstrip("/") for p in str(prefixes or "").split(",") if p.strip()] \
      or ["MANIFESTS/common-manifest"]
  listed = [(p, _list_store_manifest_srcs(store, p, endpoint, work_dir)) for p in order]
  if not any(found for _p, found in listed):
    # The store cannot be listed (or holds none): every prefix's guessed names,
    # all kept, since a guess that does not exist is skipped later.
    guessed = [s for p in order for s in derive_trust_manifest_srcs(store, p, arch, endpoint)]
    return guessed, set(guessed)
  chosen = {}
  for prefix, found in listed:
    leaf = os.path.basename(prefix)
    for src in found:
      name = os.path.basename(src)                 # <leaf>-<arch>.json
      chosen.setdefault(name[len(leaf):] if name.startswith(leaf) else name, src)
  return sorted(chosen.values()), set()


def stores_trust_manifest_srcs(stores, prefix, s3_endpoint, work_dir, arches):
  """``(sources, guessed)``: the signed manifests of every read store in *stores* (a
  b3:// one at its own endpoint), as :func:`trust_manifest_srcs` finds them."""
  # Endpoint precedence matches the S3 client: --s3-endpoint > env > CERN S3.
  ep = (s3_endpoint or os.environ.get("BITS_S3_ENDPOINT_URL") or os.environ.get("S3_ENDPOINT_URL")
        or os.environ.get("AWS_ENDPOINT_URL_S3") or os.environ.get("AWS_ENDPOINT_URL"))
  from bits_helpers.sync import store_urls, bucket_endpoint
  srcs, guessed = [], set()
  for store in store_urls(stores):
    sep = (bucket_endpoint(store[5:].split("/", 1)[0]) if store.startswith("b3://") else None) or ep
    s, g = trust_manifest_srcs(store, prefix, sep, work_dir, arches)
    srcs += [x for x in s if x not in srcs]
    guessed |= g
  return srcs, guessed


def trust_arches(args):
  """The architectures a build's packages are stored under, whose signed manifests a
  store that cannot be listed (bits-store) is asked for by name: its own and its
  toolchain's (build-type neutral, compute_own_hash_arch)."""
  return [str(getattr(args, a, "") or "") for a in ("architecture", "architecture_own_hash")]


def derive_trust_manifest_srcs(store, prefix, arch, endpoint=None):
  """Construct the signed common-manifest URLs for *arch* + the shared one.

  Fallback for stores that cannot be listed (see _list_store_manifest_srcs):
  own-arch first, then the always-shared one; [] if the store form is
  unsupported. ``endpoint`` defaults to CERN S3. *arch* may be several
  architectures (the build's and its toolchain's, see compute_own_hash_arch).
  """
  prefix = str(prefix or "MANIFESTS/common-manifest").lstrip("/")
  root = _store_container_root(store, endpoint)
  if not root:
    return []
  base = root + "/" + prefix
  arches = [arch] if isinstance(arch, str) else list(arch or ())
  srcs = ["%s-%s.json" % (base, a) for a in dict.fromkeys(a for a in arches if a)]
  srcs.append("%s-shared.json" % base)
  return srcs


def _list_store_manifest_srcs(store, prefix, endpoint, work_dir):
  """Every signed common-manifest present in the store (swift JSON listing).

  A build's packages are stored under more than its own architecture name (an
  own-hash toolchain under the arch without the build type, ``share`` packages
  under ``share``), so every manifest under the prefix is loaded; each entry
  still vouches only for its own (architecture, hash), and each manifest is
  signature + group verified downstream. [] on any failure -> the caller falls
  back to derive_trust_manifest_srcs.
  """
  prefix = str(prefix or "MANIFESTS/common-manifest").lstrip("/")
  root = _store_container_root(store, endpoint)
  if not root or not work_dir:
    return []
  try:
    from urllib.parse import quote
    from bits_helpers.download import downloadUrllib2
    dest = os.path.join(work_dir, "MANIFESTS", "trust")
    os.makedirs(dest, exist_ok=True)
    # Fresh name each call: downloadUrllib2 keeps a pre-existing file, so a fixed
    # name could read a stale listing; unique name always fetches anew.
    name = "_manifest_list.%d.%s.json" % (os.getpid(), os.urandom(4).hex())
    listing = os.path.join(dest, name)
    if not downloadUrllib2("%s/?prefix=%s&format=json" % (root, quote(prefix)),
                           dest, work_dir, dest_filename=name):
      debug("could not list manifests at %s; using name construction", root)
      return []
    try:
      with open(listing) as fh:
        objs = json.load(fh)
    finally:
      try:
        os.remove(listing)
      except OSError:
        pass
    names = sorted(o.get("name", "") for o in objs if isinstance(o, dict))
    return ["%s/%s" % (root, n) for n in names
            if n.endswith(".json") and n.startswith(prefix)]
  except Exception as exc:
    debug("store manifest listing failed (%s); using name construction", exc)
    return []

def wanted_refs(spec):
  """The refs a build of *spec* must find in the mirror, or () if unknowable.

  spec["tag"] is the obvious one. consumer_hash_as["tag"] is the other: hashing
  dies outright when it is not among the source's tags, so a mirror missing it
  must be fetched, not taken as current.

  Only %(version)s is substituted here - prepare_hash_inputs has not run yet and
  resolve_tag needs defaults it has not loaded. Anything still holding %(...)s
  afterwards (a date keyword, a variables: entry) makes this return (), which
  fetches. Erring that way is the point: a missed fetch is a broken build, an
  extra fetch is only a slow one.
  """
  if spec.get("version_from"):
    # apply_version_from rewrites version: before resolve_tag, so the tag this
    # build wants is not the one derived from the version we can see here.
    return ()
  version = str(spec.get("version", ""))
  out = []
  for raw in (spec.get("tag") or spec.get("version"),
              (spec.get("consumer_hash_as") or {}).get("tag")):
    if not raw:
      continue
    ref = str(raw).replace("%(version)s", version)
    if "%(" in ref:
      return ()
    out.append(ref)
  return tuple(out)


def force_fetch(args, _package):
  """Whether --force-fetch was given: every mirror this build touches.

  Per-repository scope comes from the command line - build the one package whose
  tag moved - rather than from a list this flag would have to parse.
  """
  return bool(getattr(args, "forceFetch", False))


def update_git_repos(args, specs, buildOrder):
    """Update and/or fetch required git repositories in parallel.

    If any repository fails to be fetched, then it is retried, while allowing the
    user to input their credentials if required.
    """

    def update_repo(package, git_prompt):
        # Note: spec["scm"] should already be initialized before this is called
        # This function just updates the repository and fetches refs
        assert "scm" in specs[package], f"specs[{package!r}] has no scm key"
        updateReferenceRepoSpec(args.referenceSources, package, specs[package],
                                fetch=args.fetchRepos, allowGitPrompt=git_prompt,
                                wanted_refs=wanted_refs(specs[package]),
                                fetch_window=0 if force_fetch(args, package) else fetch_window())

        # Retrieve git heads
        output = logged_scm(specs[package]["scm"], package, args.referenceSources,
                            specs[package]["scm"].listRefsCmd(specs[package].get("reference", specs[package]["source"])),
                            ".", prompt=git_prompt, logOutput=False)
        specs[package]["scm_refs"] = specs[package]["scm"].parseRefs(output)

    progress = ProgressPrint("Updating repositories")
    requires_auth = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        future_to_download = {
          executor.submit(update_repo, package, git_prompt=False): package
          for package in buildOrder if "source" in specs[package]
        }
        for i, future in enumerate(concurrent.futures.as_completed(future_to_download)):
            futurePackage = future_to_download[future]
            progress("[%d/%d] Updating repository for %s",
                     i, len(future_to_download), futurePackage)
            try:
                future.result()
            except SCMError:
                # The SCM failed. Let's assume this is because the user needs
                # to supply a password.
                debug("%r requires auth; will prompt later", futurePackage)
                requires_auth.add(futurePackage)
            except Exception as exc:
                progress.end("error", error=True)
                dieOnError(True, "Error on fetching %r: %s. Aborting." %
                           (futurePackage, exc))
            else:
                debug("%r package updated: %d refs found", futurePackage,
                      len(specs[futurePackage]["scm_refs"]))
    progress.end("done")

    # Now execute git commands for private packages one-by-one, so the user can
    # type their username and password without multiple prompts interfering.
    for package in requires_auth:
        banner("If prompted now, enter your username and password for %s below\n"
               "If you are prompted too often, see: "
               "https://github.com/bitsorg/bits/blob/main/docs/troubleshooting.markdown"
               "#bits-keeps-asking-for-my-password",
               specs[package]["source"])
        update_repo(package, git_prompt=True)
        debug("%r package updated: %d refs found", package,
              len(specs[package]["scm_refs"]))


# Creates a directory in the store which contains symlinks to the package
# and its direct / indirect dependencies
# The dependency-closure field that drives each dist* tree (graph -> symlinks).
#   dist         -> full build+runtime closure
#   dist-direct  -> direct requires only
#   dist-runtime -> full runtime closure
DIST_LINK_TYPES = (
    ("dist",         "full_requires"),
    ("dist-direct",  "requires"),
    ("dist-runtime", "full_runtime_requires"),
)


def _dist_links(spec, specs, arch, work_dir, repo_type, requires_key):
  """Rebuild one dist* tree for *spec* purely from the resolved *specs* graph.

  Writes ``TARS/<arch>/<repo_type>/<pkg>/<pkg>-<verrev>/`` with one symlink per
  (the package itself + its dependencies named in *requires_key*), each pointing
  at that dependency's content-addressed store tarball. Reads only the graph — no
  S3, no filenames — so it is the pure core of ``createDistLinks``.

  dist links are per-build-platform even when a package is ``shared``, so the
  tree arch is *arch* while each symlink target uses the dependency's own
  ``effective_arch``.  ``ver_rev()`` honours per-package ``force_revision``.
  """
  target_dir = "{work_dir}/TARS/{arch}/{repo}/{package}/{package}-{ver_rev}" \
    .format(work_dir=work_dir, arch=arch, repo=repo_type,
            ver_rev=ver_rev(spec), **spec)
  shutil.rmtree(target_dir.encode("utf-8"), ignore_errors=True)
  makedirs(target_dir, exist_ok=True)
  for pkg in [spec["package"]] + list(spec[requires_key]):
    dep_spec = specs[pkg]
    dep_arch = effective_arch(dep_spec, arch)
    dep_tarball = "../../../../../%s/%s" % (resolve_store_path(dep_arch, dep_spec["hash"]),
                                           tarball_name(dep_spec, dep_arch))
    symlink(dep_tarball, target_dir)


def createDistLinks(spec, specs, args, syncHelper, repoType, requiresType):
  # At the point we call this function, spec has a single, definitive hash.
  # Thin wrapper over the pure graph->symlink core (kept for the existing call
  # sites' signature; syncHelper is unused — dist links come from the graph).
  _dist_links(spec, specs, args.architecture, args.workDir, repoType, requiresType)


def tarball_link_regex(spec, arch):
  """Names of a package's version links under TARS/<arch>/<pkg>/. The revision
  group is optional (force_revision="" links have none) and takes every label
  form: numeric, localN and hash (REVISION_TOKEN_PATTERN)."""
  return re.compile(
    r"{package}-{version}(?:-{revision})?\.{arch}\.tar\.gz".format(
      package=re.escape(spec["package"]), version=re.escape(spec["version"]),
      revision=REVISION_TOKEN_PATTERN, arch=re.escape(arch)))


def tarball_target_regex(spec, arch):
  """Pattern for a version link's store target; groups (hash, revision)."""
  return (
    r"\.\./\.\./{arch}/store/[0-9a-f]{{2}}/([0-9a-f]+)/"
    r"{package}-{version}(?:-({rev_re}))?\.{arch}\.tar\.gz$"
  ).format(arch=re.escape(arch), package=re.escape(spec["package"]),
           version=re.escape(spec["version"]), rev_re=REVISION_TOKEN_PATTERN)


def check_untracked_labels(specs, targets):
  """A reused consumer's init.sh names an untracked dependency by the
  <version-revision> it was built with (#140): without a fixed label
  (force_revision) that path moves when the dependency changes."""
  for t in targets:
    if specs[t].get("force_revision") is None:
      warning("Untracked dependency %s has no fixed install label "
              "(force_revision): reused consumers keep the %s revision they "
              "were built with unless the new one is set up first.", t, t)


def check_fixed_label(spec, arch, sync_helper, write_store):
  """A fixed force_revision labels one package (#146): reused for a changed one,
  its write-once rev-index marker would keep naming the first. Stops the build."""
  rev = spec.get("revision") or ""
  if not write_store or not rev or spec.get("_revision_policy_hash_injected"):
    return
  recorded = sync_helper.read_rev_markers(spec["package"], spec["version"], arch).get(rev)
  from bits_helpers.rev_index import fixed_label_taken
  dieOnError(bool(recorded) and recorded not in spec["remote_hashes"],
             fixed_label_taken(spec["package"], spec["version"], rev, recorded,
                               spec["remote_revision_hash"]))


def create_version_link(spec, arch, work_dir):
  """Rebuild the version link from the graph (no S3 fetch).

  ``TARS/<eff>/<pkg>/<pkg>-<verrev>.<eff>.tar.gz`` -> the content-addressed store
  tarball, where ``eff = effective_arch(spec, arch)`` (``shared`` for noarch).
  Produces the exact link string the build/reuse paths write today
  (``../../<eff>/store/<h2>/<hash>/<file>``), so it is a drop-in for what
  ``fetch_symlinks`` currently downloads from S3.
  """
  eff = effective_arch(spec, arch)
  links_dir = os.path.join(work_dir, resolve_links_path(eff, spec["package"]))
  makedirs(links_dir, exist_ok=True)
  tarball = tarball_name(spec, eff)
  target = "../../{arch}/store/{short_hash}/{hash}/{tarball}".format(
      arch=eff, short_hash=spec["hash"][:2], hash=spec["hash"], tarball=tarball)
  symlink(target, os.path.join(links_dir, tarball))


def reconstruct_local_layout(spec, specs, arch, work_dir):
  """Rebuild a package's local version + dist*/closure symlinks from the graph.

  Foundation for the hash-only store: the S3 store keeps only the content-addressed
  tarballs, and this rebuilds the version/dist symlink layout on the node from
  the resolved dependency graph instead of fetching it from S3. Pure graph ->
  symlinks — no S3 access, and it does NOT change the upload/fetch paths yet
  (Phase 1). It reproduces what ``create_version_link`` + ``createDistLinks``
  (hence the build/reuse paths) produce today.
  """
  create_version_link(spec, arch, work_dir)
  for repo_type, requires_key in DIST_LINK_TYPES:
    _dist_links(spec, specs, arch, work_dir, repo_type, requires_key)

def storeHook(package, specs, defaults) -> bool:
    spec = specs.get(package)
    if not spec or package == f"defaults-{defaults}":
        return False

    defaults_key = f"defaults-{defaults}"
    default_spec = specs.get(defaults_key, {})
    default_hook = default_spec.get("hook", {})
    default_params = default_spec.get("hook_params", {})

    pkg_hook = spec.get("hook")

    # Handle disabled hooks
    if type(pkg_hook) is str and pkg_hook == "disable":
        spec["hook"] = {}
        spec["hook_params"] = {}
        return False

    # Set hook (inherit from defaults if package has none)
    spec["hook"] = pkg_hook if pkg_hook else default_hook.copy() if default_hook else {}

    # Merge params (package params override defaults)
    spec["hook_params"] = {**default_params, **spec.get("hook_params", {})}

    return bool(spec["hook"])





def hash_local_changes(spec):
  """Produce a hash of all local changes in the given git repo.

  If there are untracked files, this function returns a unique hash to force a
  rebuild, and logs a warning, as we cannot detect changes to those files.
  """
  directory = spec["source"]
  scm = spec["scm"]
  untrackedFilesDirectories = []
  class UntrackedChangesError(Exception):
    """Signal that we cannot detect code changes due to untracked files."""
  h = Hasher()
  if "track_env" in spec:
    assert isinstance(spec["track_env"], OrderedDict), \
        "spec[{!r}] was of type {!r}".format("track_env", type(spec["track_env"]))

    # Python 3.12 changed the string representation of OrderedDicts from
    # OrderedDict([(key, value)]) to OrderedDict({key: value}), so to remain
    # compatible, we need to emulate the previous string representation.
    h("OrderedDict([")
    h(", ".join(
        # XXX: We still rely on repr("str") being "'str'",
        # and on repr(["a", "b"]) being "['a', 'b']".
        "({!r}, {!r})".format(key, value) for key, value in spec["track_env"].items()))
    h("])")
  def hash_output(msg, args):
    lines = msg % args
    # `git status --porcelain` indicates untracked files using "??".
    # Lines from `git diff` never start with "??".
    if any(scm.checkUntracked(line) for line in lines.split("\n")):
      raise UntrackedChangesError()
    h(lines)
  cmd = scm.diffCmd(directory)
  try:
    err = execute(cmd, hash_output)
    debug("Command %s returned %d", cmd, err)
    dieOnError(err, "Unable to detect source code changes.")
  except UntrackedChangesError:
    untrackedFilesDirectories = [directory]
    warning("You have untracked changes in %s, so bits cannot detect "
            "whether it needs to rebuild the package. Therefore, the package "
            "is being rebuilt unconditionally. Please use 'git add' and/or "
            "'git commit' to track your changes in git.", directory)
    # If there are untracked changes, always rebuild (hopefully incrementally)
    # and let CMake figure out what needs to be rebuilt. Force a rebuild by
    # changing the hash to something basically random.
    h(str(time.time()))
  return (h.hexdigest(), untrackedFilesDirectories)


def better_tarball(spec, old, new):
  """Return which tarball we should prefer to reuse."""
  if not old: return new
  if not new: return old
  old_rev, old_hash, _ = old
  new_rev, new_hash, _ = new
  old_is_local, new_is_local = old_rev.startswith("local"), new_rev.startswith("local")
  # If one is local and one is remote, return the remote one.
  if old_is_local and not new_is_local: return new
  if new_is_local and not old_is_local: return old
  # Finally, return the one that appears in the list of hashes earlier.
  hashes = spec["local_hashes" if old_is_local else "remote_hashes"]
  return old if hashes.index(old_hash) < hashes.index(new_hash) else new


def _pkg_install_path(workDir, architecture, spec):
  """Return the path ``<workDir>/<arch>[/<family>]/<pkg>/<ver>[-<rev>]``.

  *architecture* should already be the *effective* architecture for *spec*
  (i.e. the result of ``effective_arch(spec, build_arch)``).  Callers are
  responsible for that substitution so that shared packages (``architecture:
  share``) install under ``sw/share/…`` rather than the build platform.

  When ``spec["pkg_family"]`` is also set the family directory is inserted
  between the architecture and the package name.  When it is empty the legacy
  two-level layout ``<arch>/<pkg>/<version>-<revision>`` is preserved.

  Uses :func:`ver_rev` so that packages with ``force_revision: ""`` in their
  defaults profile install under ``<version>/`` rather than
  ``<version>-<revision>/``.
  """
  family = spec.get("pkg_family", "")
  if family:
    return join(workDir, architecture, family, spec["package"], ver_rev(spec))
  return join(workDir, architecture, spec["package"], ver_rev(spec))




# Copyleft licenses carry a corresponding-source obligation when their binaries
# are redistributed, so a package under one of these gets a NOTICE that points at
# the exact source it was built from. Base id matched for "<id> WITH <exception>".
_COPYLEFT_LICENSES = frozenset({
    "GPL-2.0-only", "GPL-2.0-or-later", "GPL-3.0-only", "GPL-3.0-or-later",
    "LGPL-2.1-only", "LGPL-2.1-or-later", "LGPL-3.0-only", "LGPL-3.0-or-later",
    "AGPL-3.0-only", "AGPL-3.0-or-later", "MPL-2.0", "EPL-2.0", "CDDL-1.0",
})


def _is_copyleft(license_id):
    lic = (license_id or "").strip()
    return lic in _COPYLEFT_LICENSES or lic.split(" WITH ")[0].strip() in _COPYLEFT_LICENSES


def _notice_text(spec):
    """The per-package NOTICE body, or "" when none is warranted.

    Written "when necessary": a package gets a NOTICE only if it declares an
    ``acknowledgment`` (a permissive license that requires attribution) or its
    license is copyleft (source-provision obligation). Otherwise upstream's own
    LICENSE/COPYING files in the tree already suffice and no NOTICE is added.
    """
    lic = (spec.get("license") or "").strip()
    ack = (spec.get("acknowledgment") or spec.get("acknowledgement") or "").strip()
    copyleft = _is_copyleft(lic)
    if not ack and not copyleft:
        return ""
    lines = [("%s %s" % (spec.get("package", ""), spec.get("version", ""))).strip()]
    if lic:
        lines.append("License: %s" % lic)
    if ack:
        lines += ["", ack]
    if copyleft:
        lines += ["", "This component is copyleft-licensed. The corresponding source "
                      "for the exact version built is available at:"]
        listed = False
        try:
            from bits_helpers.checksum import parse_entry
        except ImportError:
            parse_entry = None
        for s in spec.get("sources") or []:
            if isinstance(s, str):
                url = parse_entry(s)[0] if parse_entry else s
                if url:
                    lines.append("  %s" % url)
                    listed = True
        if spec.get("source") and spec.get("tag"):
            lines.append("  git: %s @ %s" % (spec["source"], spec["tag"]))
            listed = True
        if not listed:
            lines.append("  (see the source: field of this package's recipe)")
    return "\n".join(lines).rstrip() + "\n"


def _notice_block(spec):
    """Shell that writes ``$INSTALLROOT/NOTICE``, or "" when no NOTICE is needed.

    A quoted here-doc (``<<\\TERM``) so the body is emitted verbatim with no shell
    expansion (safe for arbitrary URLs/text); the fixed terminator is defused if it
    ever appears in the body.
    """
    text = _notice_text(spec)
    if not text:
        return ""
    term = "BITS_NOTICE_EOF"
    body = text.replace(term, term + "_")
    return 'cat > "$INSTALLROOT/NOTICE" <<\\%s\n%s%s\n' % (term, body, term)


def _source_mode(defaults_meta):
    """'git' or 'tar' — which source a recipe that declares BOTH should build from.

    A group chooses in its defaults (``system.source_mode`` or a ``source_mode``
    variable in defaults-release.sh); the default is ``tar`` (build from the cached
    tarball ``sources:``). ``BITS_SOURCE_MODE`` overrides for a one-off build.
    Recipes that declare only one source form are unaffected either way.
    """
    val = os.environ.get("BITS_SOURCE_MODE", "").strip().lower()
    if not val:
        system = (defaults_meta or {}).get("system", {}) or {}
        variables = (defaults_meta or {}).get("variables", {}) or {}
        val = str(system.get("source_mode")
                  or variables.get("source_mode") or "tar").strip().lower()
    return "git" if val == "git" else "tar"


PIP_BUILDS = ("wheel", "source", "all")


def _pip_build(defaults_meta, args=None):
  """How PythonPipRecipe packages install: 'wheel' (pip's choice, prebuilt where it
  can), 'source' (the package from its sdist) or 'all' (its build tools too).
  --pip-build, else BITS_PIP_BUILD, else the defaults' system.pip_build."""
  val = getattr(args, "pipBuild", None) or os.environ.get("BITS_PIP_BUILD", "").strip().lower()
  if not val:
    val = str(((defaults_meta or {}).get("system") or {}).get("pip_build") or "wheel").strip().lower()
  dieOnError(val not in PIP_BUILDS, "pip_build %r: one of %s" % (val, ", ".join(PIP_BUILDS)))
  return val


def _apply_pip_build(spec, mode):
  """Mark a PythonPipRecipe package built otherwise than from wheels: its hash and
  build environment (BITS_PIP_BUILD) carry the mode. 'wheel' marks nothing."""
  if mode != "wheel" and pip_recipe(spec.get("recipe")):
    spec["pip_build"] = mode


def _apply_source_mode(spec, mode):
    """Disambiguate a recipe that declares BOTH a git source (``source:``/``tag:``)
    AND tarball ``sources:`` — keep only the selected form so the two build paths
    never both run. ``version:`` is untouched; in ``tar`` mode the git ``tag:`` is
    dropped so the tarball identity stays version-based (``tag`` defaults to
    ``version`` downstream). A recipe with only one form is left alone.
    """
    if "source" in spec and spec.get("sources"):
        if mode == "git":
            spec.pop("sources", None)          # build from git; ignore the tarballs
        else:                                  # tar (default)
            spec.pop("source", None)           # build from tarball; ignore git...
            spec.pop("tag", None)              # ...and its git ref (-> version)


def create_provenance_info(package, specs, args):
  """Return a metadata record for storage in the package's install directory."""

  def spec_info(spec):
    return {
      "name": spec["package"],
      "pkg_family": spec.get("pkg_family", ""),
      # Where the package really lives: "share" for noarch recipes, the neutral
      # toolchain arch for own_hash packages, else the build arch (same name as
      # in the manifests). The top-level "architecture" stays the build arch.
      "effective_architecture": effective_arch(spec, args.architecture),
      "tag": spec.get("tag"),
      "source": spec.get("source"),
      "version": spec["version"],
      "revision": spec["revision"],
      "hash": spec["hash"],
    }

  def dependency_list(key):
    deps = specs[package].get(key, ())
    # Recursive closures are sets. Stabilize serialization without changing
    # execution order or the declaration order of direct dependencies.
    if key in ("full_build_requires", "full_runtime_requires"):
      deps = sorted(deps)
    return [spec_info(specs[dep]) for dep in deps]

  # Additive provenance: build_id / abi_tag / reuse_policy + a repro
  # block. Never enters the package hash and never alters behaviour (the simple
  # aliBuild case is unaffected); all reads are defensive so a minimal build
  # still produces a record. Stage 0: reuse_policy is always "strict" and
  # provenance "pure" (relaxed reuse, which sets "loose", lands in a later stage).
  from bits_helpers.provenance import (
    compute_build_id, compute_abi_tag, recipe_tools_ref,
  )
  # Contagious provenance: a build is "loose" when its closure decoupled a
  # dependency via untracked_requires — this package, or one below it, was hashed
  # as if that dependency never changed, so its identity no longer certifies its
  # full input closure. (Relaxed --reuse-from builds are kept non-publishable by
  # the reuse-policy publish guard, so they never reach a published record.)
  def _closure_untracked():
    if specs[package].get("untracked_requires"):
      return True
    for _key in ("full_build_requires", "full_runtime_requires"):
      for _dep in specs[package].get(_key, ()):
        _ds = specs.get(_dep)
        if isinstance(_ds, dict) and _ds.get("untracked_requires"):
          return True
    return False
  _untracked = list(specs[package].get("untracked_requires", ()))
  if specs[package].get("own_hash"):
    # own_hash deliberately excludes the merged defaults-release from the identity
    # hash, so the record must NOT claim to certify the full closure.
    # Record it honestly and list the excluded dep. Distinct from "loose" (a user
    # decoupling a linked dep) and NOT contagious: consumers fold the package's
    # stable hash and certify their own closure. Recorded only; spec not mutated.
    if "defaults-release" not in _untracked:
      _untracked = _untracked + ["defaults-release"]
    _provenance = "own_hash"
  else:
    _provenance = "loose" if _closure_untracked() else "pure"
  if (getattr(args, "symlinkPackagesFrom", None)
      and getattr(args, "symlinkPolicy", "strict") == "relaxed"):
    _provenance = "loose"
  from bits_helpers.deps import deps_graph
  from bits_helpers.build_epoch import BUILD_EPOCH

  record = {
    "comment": args.annotate.get(package),
    "bits_version": __version__,
    "build_epoch": BUILD_EPOCH,
    "dist": {
      "commit": os.environ["BITS_DIST_HASH"],
    },
    "architecture": args.architecture,
    "effective_architecture": effective_arch(specs[package], args.architecture),
    "defaults": args.defaults,
    "build_id": compute_build_id(specs, args),
    "abi_tag": compute_abi_tag(args),
    # The resolved CVMFS layout (install/module/views dirs), so publish and the
    # view client read the three tree paths from here, not by reloading defaults.
    # None when the profile declares no layout (additive; never hashed).
    "cvmfs_layout": getattr(args, "cvmfsLayout", None),
    # The group's CVMFS path templates (system.cvmfs_path_template / _modules_ /
    # _shared_), so the publish pipeline resolves the final path from the group's
    # own declaration instead of re-defining it. None when undeclared (additive;
    # never hashed — declared under system:, which is not part of any pkg hash).
    "cvmfs_templates": getattr(args, "cvmfsTemplates", None),
    "reuse_policy": getattr(args, "reusePolicy", "strict") or "strict",
    "symlink_policy": getattr(args, "symlinkPolicy", "strict"),
    "provenance": _provenance,
    # Dependencies this package linked but excluded from its identity hash.
    "untracked_requires": _untracked,
    "repro": {
      "dist_commit": os.environ.get("BITS_DIST_HASH"),
      "recipe_tools": recipe_tools_ref(specs),
      "defaults": args.defaults,
    },
    "package": spec_info(specs[package]),
    "dependencies": {
      "direct": {
        "build": dependency_list("build_requires"),
        "runtime": dependency_list("runtime_requires"),
      },
      "recursive": {  # includes direct deps and deps' deps
        "build": dependency_list("full_build_requires"),
        "runtime": dependency_list("full_runtime_requires"),
      },
    },
    "dependency_graph": deps_graph(specs, package, runtime_only=True),
  }
  # A reused package keeps this run's record, and who built it: its tarball's own.
  if specs[package].get("cachedTarball"):
    from bits_helpers.provenance import tarball_meta
    member = os.path.relpath(_pkg_install_path("", effective_arch(specs[package], args.architecture),
                                               specs[package])) + "/.meta.json"
    origin = tarball_meta(specs[package]["cachedTarball"], member)
    if origin is not None:
      record["origin"] = origin
  return json.dumps(record)


# High-signal patterns that usually pinpoint the proximate cause of a build
# failure. Used to surface a short excerpt in the failure message so users do
# not have to open and grep the full (often huge) log by hand.
_ERROR_PATTERNS = re.compile(
    r"(?i)("
    r"error:|"                        # gcc/clang "error:" and "CMake Error:"
    r"fatal error:|"                  # missing headers etc.
    r"configure: error:|"             # autotools
    r"CMake Error|"                   # cmake (non-colon form)
    r"undefined reference|"           # link errors
    r"collect2: error|"               # linker driver
    r"ld: (error|cannot|symbol)|"     # linker (avoid matching e.g. "build:")
    r"No such file or directory|"
    r"command not found|"
    r"Permission denied|"
    r"Traceback \(most recent call last\)|"
    r"ModuleNotFoundError|ImportError:|"
    r"\*\*\* \[.*\] Error [0-9]|"      # make: *** [target] Error N
    r"make(\[[0-9]+\])?: \*\*\*|"      # make: *** / make[1]: ***
    r"recipe for target|"
    r"Could NOT find|"                # cmake find_package failure reason
    r"missing: |"                     # cmake "(missing: VAR ...)" detail
    r"Configuring incomplete"         # cmake configure summary
    r")"
)


LOG_TAIL_BYTES = 16 << 20   # what a failure's report reads of a build log, at most


def _log_tail(log_path, max_bytes=None):
  """The last lines of *log_path* (with their newlines), from its last *max_bytes*
  (LOG_TAIL_BYTES) at most: a log can be gigabytes. OSError when it cannot be read."""
  max_bytes = max_bytes or LOG_TAIL_BYTES
  with open(log_path, "rb") as f:
    size = f.seek(0, os.SEEK_END)
    f.seek(max(0, size - max_bytes - 1))   # and the byte before the cut
    data = f.read()
  if size > max_bytes:   # drop the first line, unless the cut fell at its start
    data = data[1:] if data[:1] == b"\n" else data.partition(b"\n")[2]
  text = data.decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")
  return [ln for ln in re.split(r"(?<=\n)", text) if ln]


def _extract_error_excerpt(log_path, max_match=15, tail=12, scan_limit=20000):
  """Return a short, high-signal excerpt from a build log to speed up triage.

  Collects the last `max_match` lines matching known error patterns (scanning
  only the final `scan_limit` lines, since the proximate cause is near the end)
  plus the final `tail` lines (the actual failure point). Best-effort only:
  returns "" if the log is missing/empty/unreadable and never raises.
  """
  try:
    lines = _log_tail(log_path)
  except OSError:
    return ""
  if not lines:
    return ""
  window = lines[-scan_limit:]
  matched = []
  for ln in window:
    if _ERROR_PATTERNS.search(ln):
      s = ln.rstrip("\n")
      if not matched or matched[-1] != s:  # drop consecutive duplicates
        matched.append(s)
  matched = matched[-max_match:]
  tail_lines = [ln.rstrip("\n") for ln in lines[-tail:]]
  out = []
  if matched:
    out.append("  Matched error lines (last %d):" % len(matched))
    out.extend("    " + m for m in matched)
  if tail_lines:
    out.append("  Last %d lines of log:" % len(tail_lines))
    out.extend("    " + t for t in tail_lines)
  return "\n".join(out)


def _after_recipe(output, log_path, limit=8):
  """The error lines bits' build script printed after the recipe's log ended:
  the failure when the recipe itself succeeded (a missing rsync)."""
  try:
    last = [ln.rstrip("\n") for ln in _log_tail(log_path) if ln.strip()][-1:]
  except OSError:
    return []                              # no recipe log to start after
  output = list(output)
  start = max((i + 1 for i, ln in enumerate(output) if [ln] == last), default=None)
  if start is None:
    return []
  return _script_failure(output[start:], limit)


def _script_failure(lines, limit=8):
  """The error lines among the build script's output *lines*, else the step
  bits was in and the last lines it printed there."""
  errs = [ln for ln in lines if not ln.startswith("+")
          and (_ERROR_PATTERNS.search(ln) or re.search(r": line \d+: ", ln))]
  if errs:
    return errs[-limit:]
  stage = next((ln[len("bits:stage:"):] for ln in reversed(lines) if ln.startswith("bits:stage:")), "")
  plain = [ln for ln in lines if ln.strip() and not ln.startswith(("+", "bits:stage:"))][-limit:]
  return (["(in bits' %s step)" % stage] if stage and plain else []) + plain


def write_failure_summary(work_dir, scheduler, arch):
  """Write a concise per-run failure summary for a --builders build.

  Logs are written under ``<work_dir>/LOGS/<arch>/`` so that concurrent builds
  of *different* platforms sharing one work area do not clobber each other.

  The full per-package error messages collected by the scheduler are verbose
  (log paths, environment, next-steps, ...), so a whole-stack failure produces
  an unreadable wall of text.  This distils, into
  ``<work_dir>/LOGS/<arch>/build-summary.log``:
    * each package that *directly* failed to build, with its log path and the
      proximate error excerpt (the matched error lines);
    * the count of packages skipped only because a dependency failed.
  Also writes the full, verbose per-action errors to
  ``<work_dir>/LOGS/<arch>/build-errors-full.log`` so there is a single combined log to
  consult (the concise summary points at the individual per-package logs).

  Returns ``(summary_path, full_path)`` (either element may be None), or
  ``(None, None)`` if there were no failures.
  """
  fails = getattr(scheduler, "buildFailures", None) or []
  errors = getattr(scheduler, "errors", {}) or {}
  direct_names = {f["package"].split("@", 1)[0] for f in fails}
  cascaded = []
  for action, msg in errors.items():
    if "could not complete" in str(msg):
      pkg = str(action).split(":", 1)[-1]
      if pkg not in direct_names:
        cascaded.append(pkg)
  if not fails and not cascaded:
    return (None, None)
  _ansi = re.compile(r"\033\[[0-9;]*m")
  # Per-architecture log directory: one shared work area may be used to build
  # different effective platforms, and these run-level logs are not otherwise
  # arch-scoped, so write them under LOGS/<arch>/ to avoid cross-platform
  # clobbering. Fall back to the work-dir root if the directory can't be made.
  log_dir = os.path.join(abspath(work_dir), "LOGS", arch or "")
  try:
    os.makedirs(log_dir, exist_ok=True)
  except OSError as exc:
    warning("Could not create log dir %s (%s); writing logs to %s instead",
            log_dir, exc, work_dir)
    log_dir = abspath(work_dir)
  full_path = os.path.join(log_dir, "build-errors-full.log")
  try:
    with open(full_path, "w") as fh:
      for action, msg in errors.items():
        fh.write("* %s\n%s\n\n" % (action, _ansi.sub("", str(msg))))
  except OSError as exc:
    warning("Could not write full error log %s: %s", full_path, exc)
    full_path = None
  path = os.path.join(log_dir, "build-summary.log")
  try:
    with open(path, "w") as fh:
      fh.write("BUILD FAILURE SUMMARY\n=====================\n\n")
      fh.write("%d package(s) failed to build; %d skipped because a dependency failed.\n\n"
               % (len(fails), len(cascaded)))
      if fails:
        fh.write("Failed to build:\n")
        for f in sorted(fails, key=lambda x: x["package"].lower()):
          fh.write("  - %s\n" % f["package"])
        fh.write("\n")
      for f in sorted(fails, key=lambda x: x["package"].lower()):
        fh.write("-" * 72 + "\n")
        fh.write("FAILED: %s\n" % f["package"])
        fh.write("  log: %s\n" % f.get("log", "?"))
        if f.get("install_root"):
          fh.write("  install root: %s\n" % f["install_root"])
        if f.get("excerpt"):
          fh.write("\n")
          for line in f["excerpt"].splitlines():
            fh.write("  " + line + "\n")
        fh.write("\n")
      if cascaded:
        fh.write("-" * 72 + "\n")
        fh.write("Skipped (a dependency failed to build), %d package(s):\n  %s\n"
                 % (len(cascaded), ", ".join(sorted(cascaded))))
  except OSError as exc:
    warning("Could not write failure summary %s: %s", path, exc)
    return (None, full_path)
  return (path, full_path)


def report_failure_summary(work_dir, scheduler, arch):
  """Write failure reports and print the log paths for each failed package."""
  summary_path, full_path = write_failure_summary(work_dir, scheduler, arch)
  fails = getattr(scheduler, "buildFailures", None) or []
  if not (summary_path or full_path or fails):
    return
  info("=" * 70)
  info("Build finished with errors. Where to look:")
  if summary_path:
    info("  Summary (start here):   %s", summary_path)
  if full_path:
    info("  Full error log:         %s", full_path)
  if fails:
    info("  Failed package build logs:")
    for failure in sorted(fails, key=lambda x: x["package"].lower()):
      info("    %s: %s", failure["package"], failure["log"])
  info("=" * 70)


def failure_os_lines(args, detected_arch):
  """The OS lines of a failure report: a --docker build names host and container."""
  image = getattr(args, "docker", False) and getattr(args, "dockerImage", None)
  if image:
    return ["Host OS: %s" % detected_arch, "Container: %s" % image]
  return ["OS: %s" % detected_arch]


def _devel_suffix(spec, args):
  return "-" + args.develPrefix if "develPrefix" in args and spec["is_devel_pkg"] else ""


def mark_build_dir(spec, args):
  """BUILD/<pkg>-latest[-<devel prefix>] -> this build's hash, before a confined build
  runs (its log is there): the build script makes it otherwise."""
  build = join(build_work_dir(spec, args), "BUILD")
  call_ignoring_oserrors(makedirs, build, exist_ok=True)
  for suffix in dict.fromkeys(("", _devel_suffix(spec, args))):
    call_ignoring_oserrors(symlink, spec["hash"], join(build, spec["package"] + "-latest" + suffix))


def mark_latest(spec, args, work_dir):
  """Once a confined build succeeded: <pkg>/latest[-<build family>] -> its version, and
  its tarball's version link (TARS/<arch>/<pkg>/<file>)."""
  installed = dirname(_pkg_install_path(work_dir, effective_arch(spec, args.architecture), spec))
  for name in ["latest"] + (["latest-" + spec["build_family"]] if spec.get("build_family") else []):
    call_ignoring_oserrors(symlink, ver_rev(spec), join(installed, name))
  call_ignoring_oserrors(create_version_link, spec, args.architecture, work_dir)


def report_build_failure(scheduler, spec, specs, args, build_command, err, output, recipe_ran):
  """The message of a failed build, with its log, directories and an excerpt: returned
  (and noted for the end-of-run summary) with --builders > 1, else the run stops."""
  # We do not use the override for devel packages, because we
  # want to avoid having to rebuild things when the /tmp gets cleaned.
  buildWorkDir = build_work_dir(spec, args)

  # Determine paths
  devSuffix = _devel_suffix(spec, args)
  log_path = abspath(join(buildWorkDir, "BUILD", f"{spec['package']}-latest{devSuffix}", "log"))
  log_is_current = recipe_ran
  build_dir = f"{buildWorkDir}/BUILD/{spec['package']}-latest{devSuffix}/{spec['package']}"
  # Staging install prefix ($INSTALLROOT in the recipe): where the package's
  # files are installed before being tarred. Useful for inspecting a partial
  # install after a failure.
  try:
    install_root = _pkg_install_path(
      join(buildWorkDir, "INSTALLROOT", spec["hash"]),
      effective_arch(spec, args.architecture), spec)
  except Exception:  # pylint: disable=broad-except
    install_root = None

  # Relative paths for the build and install directories when they are under the
  # working directory; else, and always for the log, absolute (../../home/... helps no one).
  def _rel(p):
    try:
      r = os.path.relpath(p, os.getcwd())
    except (ValueError, OSError):
      return p
    return p if r == ".." or r.startswith(".." + os.sep) else r
  build_dir = _rel(build_dir)
  if install_root:
    install_root = _rel(install_root)

  # Color codes for error message (if TTY)
  bold = "\033[1m" if sys.stderr.isatty() else ""
  red = "\033[31m" if sys.stderr.isatty() else ""
  reset = "\033[0m" if sys.stderr.isatty() else ""

  # Build the error message
  devel_note = " (development package)" if spec["is_devel_pkg"] else ""
  buildErrMsg = f"{red}{bold}BUILD FAILED:{reset} {spec['package']}@{spec['version']}{devel_note}\n"
  buildErrMsg += "=" * 70 + "\n\n"

  buildErrMsg += f"{bold}Build Host:{reset}\n"
  buildErrMsg += f"  {socket.gethostname()} (the paths below are on it)\n\n"

  buildErrMsg += f"{bold}Log File:{reset}\n"
  buildErrMsg += (f"  {log_path}\n\n" if log_is_current
                  else "  none: the build stopped before its recipe started\n\n")

  buildErrMsg += f"{bold}Build Directory:{reset}\n"
  buildErrMsg += f"  {build_dir}\n"

  if install_root:
    buildErrMsg += f"{bold}Install Root:{reset}\n"
    buildErrMsg += f"  {install_root}\n"

  # Surface the proximate error so the user does not have to open the full log.
  excerpt = ""
  if err and not log_is_current:
    before = _script_failure(output)
    excerpt = "\n".join(before)
    if before:
      buildErrMsg += f"\n{bold}Before the recipe, bits' build script printed:{reset}\n"
      buildErrMsg += "".join("    %s\n" % ln for ln in before)
  elif err:
    excerpt = _extract_error_excerpt(log_path) or ""
    if excerpt:
      buildErrMsg += f"\n{bold}Error excerpt:{reset}\n"
      buildErrMsg += excerpt + "\n"
    after = _after_recipe(output, log_path)
    if after:
      buildErrMsg += f"\n{bold}After the recipe, bits' build script printed:{reset}\n"
      buildErrMsg += "".join("    %s\n" % ln for ln in after)
  if err:
    from bits_helpers.sandbox import failure_hint
    hint = failure_hint(build_command)
    if hint:
      buildErrMsg += f"\n{bold}Sandbox:{reset}\n  {hint}\n"

  updatablePkgs = [dep for dep in spec["requires"] if specs[dep]["is_devel_pkg"]]
  if spec["is_devel_pkg"]:
    updatablePkgs.append(spec["package"])

  # Gather build info for the error message
  try:
    detected_arch = detectArch()

    # Only show safe arguments (no tokens/secrets) in CLI-usable format
    safe_args = {
      "pkgname", "defaults", "architecture", "forceUnknownArch",
      "develPrefix", "jobs", "noSystem", "noDevel", "forceTracked", "plugin",
      "disable", "annotate", "onlyDeps", "docker"
    }
    
    cli_args = []
    for k, v in vars(args).items():
      if not v or k not in safe_args:
        continue
      
      # Format based on type for CLI usage
      if isinstance(v, bool):
        if v:  # Only show if True
          cli_args.append(f"--{k}")
      elif isinstance(v, list):
        if v:  # Only show non-empty lists
          # For lists, use multiple --flag=val entries; deduplicate while
          # preserving first-seen order (duplicates can arise from the
          # prefer_system / system_requirement resolution loop).
          seen = set()
          for item in v:
            if item not in seen:
              seen.add(item)
              cli_args.append(f"--{k}={quote(str(item))}")
      else:
        # Quote if needed
        cli_args.append(f"--{k}={quote(str(v))}")

    args_str = " ".join(cli_args)

    buildErrMsg += f"\n{bold}Environment:{reset}\n"
    buildErrMsg += "".join(f"  {line}\n" for line in failure_os_lines(args, detected_arch))
    buildErrMsg += f"  bits: {__version__ or 'unknown'} (bits@{os.environ['BITS_DIST_HASH'][:10]})\n"

    if detected_arch.startswith("osx"):
      xcode_info = getstatusoutput("xcodebuild -version")[1]
      # Combine XCode version lines into one
      xcode_lines = xcode_info.strip().split('\n')
      if len(xcode_lines) >= 2:
        xcode_str = f"{xcode_lines[0]} ({xcode_lines[1]})"
      else:
        xcode_str = xcode_lines[0] if xcode_lines else "Unknown"
      buildErrMsg += f"  XCode: {xcode_str}\n"

    buildErrMsg += f"  Arguments: {args_str}\n"

  except Exception as exc:
    warning("Failed to gather build info", exc_info=exc)

  # Add note about development packages if applicable
  if updatablePkgs:
    buildErrMsg += f"\n{bold}Development Packages:{reset}\n"
    buildErrMsg += "  Development sources are not updated automatically.\n"
    buildErrMsg += "  This may be due to outdated sources. To update:\n"
    buildErrMsg += "".join(f"\n    ( cd {dp} && git pull --rebase )" for dp in updatablePkgs)
    buildErrMsg += "\n"

  # Add Next Steps section
  buildErrMsg += f"\n{bold}Next Steps:{reset}\n"
  if log_is_current:
    buildErrMsg += f"  • View error log:          cat {log_path}\n"
  if not args.debug:
    buildErrMsg += f"  • Rebuild with debug:      bits build {spec['package']} --debug\n"
  buildErrMsg += f"  • Please upload the full log to CERNBox/Dropbox if you intend to request support.\n"

  if getattr(args, "manifest", None) is not None:
    args.manifest.fail("%s@%s" % (spec["package"], spec["version"]), "its build script failed")
  if args.builders > 1:
    # Record a concise entry for the end-of-run failure summary (write_failure_summary).
    fails = getattr(scheduler, "buildFailures", None)
    if fails is not None:
      try:
        with scheduler.buildFailuresLock:
          fails.append({"package": "%s@%s" % (spec["package"], spec["version"]),
                        "log": log_path if log_is_current else "none (stopped before the recipe)",
                        "install_root": install_root,
                        "excerpt": excerpt})
      except Exception:  # pylint: disable=broad-except
        pass
    return buildErrMsg.strip()
  dieOnError(err, buildErrMsg.strip())


def runBuildCommand(scheduler, p, specs, args, build_command, cachedTarball, scriptDir, workDir, syncHelper):
  if getattr(args, "manifest", None) is not None:
    args.manifest.flush()   # what was recorded is on disk before a long compile
  spec = specs[p]
  debug("Build command: %s", build_command)
  confined = bool(spec.get("_own_paths"))           # --confine-work-dir
  if confined:
    make_own_paths(spec["_own_paths"], abspath(args.workDir))
    mark_build_dir(spec, args)
  # Reuse marker (shown even without --debug): "[from store]" when a remote store
  # is configured (tarball from the shared cache), "[cached]" for a local-only
  # tarball. Blank when the package is compiled.
  _reuse_tag = ((" [from store]" if getattr(syncHelper, "remoteStore", "")
                 else " [cached]") if cachedTarball else "")
  stage = "Unpacking" + _reuse_tag if cachedTarball else "Building"
  if not cachedTarball and not args.debug:
    stage += " (use --debug for full output)"
  version = (args.develPrefix if "develPrefix" in args and spec["is_devel_pkg"]
             else spec["version"])
  progress = BuildProgress(package_label(spec, version), stage,
                           emit=scheduler.log if args.builders > 1 else info,
                           interactive=args.builders == 1)
  # Report progress (no-op unless running under gitlab-runner): this package is
  # now starting. defaults-release is excluded to match the planned total.
  if spec["package"] != "defaults-release":
    try:
      from bits_helpers import progress as _progress
      _progress.tick(spec["package"])
    except Exception:
      pass

  # Optional nice-ladder: claim a priority slot for this concurrent build so CPU
  # contention degrades gracefully (lead build at full speed, others backed off).
  # No-op unless --build-nice is set (nice_ladder stays None).
  #   * Native builds: wrap in `nice -n N /bin/sh -c <cmd>` so the whole build
  #     process tree inherits the niceness.  Robust for compound commands and
  #     thread-safe (no preexec_fn fork hazard in the scheduler's workers).
  #   * Docker/podman builds: each builder is a separate container (cgroup), so
  #     niceness inside one cannot rank it against the others — the host ranks
  #     the *containers* by cgroup CPU weight.  Inject `--cpu-shares=W` (the
  #     container-level equivalent, derived from the same ladder) into `… run`.
  nice_ladder = getattr(scheduler, "nice_ladder", None) if scheduler is not None else None
  nice_token = None
  if nice_ladder is not None:
    nice_token, nice_level = nice_ladder.acquire()
    if nice_level:  # nice 0 / default shares need no change
      from bits_helpers.args import _rootless_podman_controllers
      _ctrls = (_rootless_podman_controllers()
                if getattr(args, "docker", False) and getattr(args, "rootless_podman", False)
                else None)                      # None: unknown, nothing to leave out
      if _ctrls is not None and "cpu" not in _ctrls:
        debug("build-nice: the cpu controller is not delegated to this user: no --cpu-shares")
      elif getattr(args, "docker", False):
        from bits_helpers.nice_ladder import cpu_shares_for_nice
        shares = cpu_shares_for_nice(nice_level)
        # Name the build container (unique per build) so the straggler watchdog
        # can later restore its cpu-shares via `docker update <name>`.
        cname = "bits-build-%s-%s" % (re.sub(r'[^a-zA-Z0-9_.-]', '-', p), os.urandom(4).hex())
        build_command, _subbed = re.subn(
            r'\b(docker|podman)\s+run\s',
            r'\1 run --cpu-shares=%d --name %s ' % (shares, cname),
            build_command, count=1)
        if _subbed:
          _wd = getattr(scheduler, "renice_watchdog", None) if scheduler is not None else None
          if _wd is not None:
            _dbin = "podman" if build_command.lstrip().startswith("podman") else "docker"
            _wd.register_container(cname, _dbin)
        else:
          debug("build-nice: could not inject --cpu-shares/--name (no 'docker/podman run' "
                "in command); container build runs unthrottled this slot.")
      else:
        build_command = "nice -n %d /bin/sh -c %s" % (nice_level, shlex.quote(build_command))
  _cache = getattr(args, "fetchCache", "")
  _cache = _cache if not cachedTarball and fetch_cache.enabled(spec, _cache) else ""
  _arch = effective_arch(spec, args.architecture)
  if _cache:
    _cache_state = fetch_cache.restore(spec, syncHelper, workDir, _cache, _arch)
  from bits_helpers import monitor as _bits_monitor
  from collections import deque
  _output = deque(maxlen=400)        # the end of the build script's output
  _recipe_ran = []                   # BUILD/<pkg>-latest/log is this run's once the recipe ran

  def _printer(fmt, *a):
    line = fmt % a if a else fmt
    _output.append(line)
    if line.strip() in ("bits:stage:recipe", "bits:stage:incremental"):
      _recipe_ran.append(True)
    progress(fmt, *a)
  _bits_monitor.note_build(p, getattr(args, "architecture", ""), True)
  # A native build runs the recipe on this host: no tokens or keys, only what -e passes
  # (a container build gets nothing but its -e variables already).
  _env = None
  if not getattr(args, "docker", False):
    _env = credential_free_env()
    _env.update((n, os.environ[n]) for n in cli_environment(getattr(args, "environment", []))[1]
                if n in os.environ)
  try:
    if args.resourceMonitoring:
      err = run_monitor_on_command(build_command, "{}/{}.json".format(scriptDir, p), printer=_printer,
                                   env=_env)
    else:
      err = execute(build_command, printer=_printer, env=_env)
  except BaseException:
    progress.end(error=True)
    raise
  finally:
    _bits_monitor.note_build(p, getattr(args, "architecture", ""), False)
    if nice_ladder is not None:
      nice_ladder.release(nice_token)
    if confined:                     # its mount points, left empty: not an installation
      call_ignoring_oserrors(rmdir, join(workDir, "TMP", spec["hash"]))
      call_ignoring_oserrors(rmdir, _pkg_install_path(workDir, effective_arch(spec, args.architecture), spec))
  if err:
    progress.end(error=True)
  if _cache and not err:
    _bwd = build_work_dir(spec, args)
    fetch_cache.save(spec, syncHelper, workDir, _cache, _arch, _cache_state,
                     os.path.join(_bwd, "BUILD", spec["hash"], fetch_cache.LISTING))

  if err:
    return report_build_failure(scheduler, spec, specs, args, build_command, err,
                                list(_output), bool(_recipe_ran))

  if confined:
    mark_latest(spec, args, workDir)
  progress.update("Syncing package to store" if getattr(syncHelper, "writeStore", "")
                  else "Finalizing package", interactive=False)
  try:
    doFinalSync(spec, specs, args, syncHelper)
  except BaseException:
    progress.end(error=True)
    raise
  # Built and synced: its build trees go now, not when a later run finds it installed
  # (its SOURCES stay: the post-build checksum phase reads them).
  remove_build_dirs(spec, args, workDir, build_work_dir(spec, args))
  progress.end()


def _doCheckout(spec, workDir, referenceSources, docker, enforce_mode,
                syncHelper, parallel_sources, architecture):
  """Scheduler "download" task: fetch a package's sources.

  Used by the --builders path so that source clones/archive downloads run as
  scheduler tasks (capped by --parallel-downloads) overlapping compilation,
  instead of being executed serially in the preparation loop before any build
  starts.

  Returns an empty string on success or an error message on failure, matching
  the scheduler convention (a falsy result means the task succeeded).
  """
  try:
    checkout_sources(spec, workDir, referenceSources, docker,
                     enforce_mode=enforce_mode,
                     sync_helper=syncHelper,
                     parallel_sources=parallel_sources,
                     architecture=architecture)
  except OSError as e:
    return "Failed to fetch sources for %s@%s: %s" % (
      spec.get("package", "?"), spec.get("version", "?"), e)
  return ""


def _report_reuse(args, main_package, metrics_url, instance):
  """The end-of-build summary of what was reused and built (and why), and the
  same counts as metrics. Best-effort: never fails a finished build."""
  try:
    from bits_helpers import reuse_report
    packages = args.manifest.packages()
    text = reuse_report.format_summary(packages)
    if text:
      banner("%s", text)
    if metrics_url:
      from bits_helpers.metrics import push_prometheus
      from bits_helpers.monitor import default_instance
      push_prometheus(metrics_url, "\n".join(reuse_report.metric_lines(
          packages, instance() or default_instance(), args.architecture, main_package)) + "\n",
          timeout=5)
  except Exception as exc:  # pylint: disable=broad-except
    debug("reuse summary: %s", exc)


def _rebuild_reason(spec, sync_helper):
  """Why a package with no tarball to reuse is built here, in a few words."""
  from bits_helpers.sync import NoRemoteSync, may_upload
  if spec.get("is_devel_pkg"):
    return "development package"
  if spec.get("force_rebuild"):
    return "forced rebuild"
  if is_virtual_package(spec):
    return "never stored"
  if not may_upload(sync_helper, spec):
    return "licence: never stored"
  if sync_helper is None or isinstance(sync_helper, NoRemoteSync):
    return "no remote store"
  # (Absent, or the fetch failed: either way nothing came from the store.)
  return "not found in the store"


def build_work_dir(spec, args):
  """Where a package's BUILD/ tree is: $BITS_BUILD_WORK_DIR, else the work dir. A
  devel package and a --docker build (its container builds in the work dir) ignore it."""
  if spec["is_devel_pkg"] or getattr(args, "docker", False):
    return args.workDir
  return os.environ.get("BITS_BUILD_WORK_DIR") or args.workDir


def remove_build_dirs(spec, args, workDir, buildWorkDir, sources=False):
  """Delete a built package's BUILD/<hash>, INSTALLROOT/<hash> (SOURCES/<pkg> too
  with *sources*) and its BUILD/<pkg>-latest link when it points there; a devel
  package's and with --no-auto-cleanup, keep. Read-only directories are made writable."""
  if spec["is_devel_pkg"] or not getattr(args, "autoCleanup", False):
    return
  dirs = [join(buildWorkDir, "BUILD", spec["hash"]), join(workDir, "INSTALLROOT", spec["hash"])]
  if sources:
    dirs.append(join(workDir, "SOURCES", spec["package"]))
  debug("Cleaning up:\n%s", "\n".join(dirs))
  writable = lambda q: os.chmod(q, os.stat(q).st_mode | 0o700)
  for d in dirs:
    shutil.rmtree(d, ignore_errors=True)
    if os.path.isdir(d) and not os.path.islink(d):   # read-only directories (Go)
      call_ignoring_oserrors(writable, d)
      for root, subdirs, _ in os.walk(d):
        for name in subdirs:
          if not os.path.islink(join(root, name)):
            call_ignoring_oserrors(writable, join(root, name))
      shutil.rmtree(d, ignore_errors=True)
    if os.path.lexists(d):
      warning("%s: could not remove %s", spec["package"], d)
  links = [spec["package"] + "-latest"]
  if "develPrefix" in args:
    links.append(spec["package"] + "-latest-" + args.develPrefix)
  for link in links:   # another run of the work dir may have pointed it at its build
    link = join(buildWorkDir, "BUILD", link)
    if call_ignoring_oserrors(readlink, link) == spec["hash"]:
      call_ignoring_oserrors(unlink, link)


def doFinalSync(spec, specs, args, syncHelper):
  # We need to create 2 sets of links, once with the full requires,
  # once with only direct dependencies, since that's required to
  # register packages.
  createDistLinks(spec, specs, args, syncHelper, "dist", "full_requires")
  createDistLinks(spec, specs, args, syncHelper, "dist-direct", "requires")
  createDistLinks(spec, specs, args, syncHelper, "dist-runtime", "full_runtime_requires")

  # Make sure not to upload local-only packages! These might have been
  # produced in a previous run with a read-only remote store.
  #
  # Repository packages (provides_repository: true, e.g. lcg.bits) exist only to
  # trigger recipe-repo loading during resolution; they carry no publishable
  # artifacts and must NOT be pushed to the store (nor published to CVMFS). Skip
  # their upload the same way local-only builds are skipped.
  from bits_helpers.sync import may_upload
  if not spec["revision"].startswith("local") and not is_virtual_package(spec) \
     and not may_upload(syncHelper, spec):
    # redistributable: sources|none (QGRAF, the CPC family, vendor EULAs …): never
    # to a store that may be world-readable, only to one keeping it private
    # (bits-store's /restricted); else it never leaves this host.
    if getattr(syncHelper, "writeStore", ""):
      package_info("%s: not uploaded (redistributable: %s)", package_label(spec),
                   spec.get("redistributable"))
  elif not spec["revision"].startswith("local") and not is_virtual_package(spec):
    stored = syncHelper.upload_symlinks_and_tarball(spec) is not False   # False: kept here
    if stored and getattr(syncHelper, "writeStore", ""):  # the store has it: prune may drop the local copy
      from bits_helpers.cleanup import mark_in_store
      mark_in_store(args.workDir, effective_arch(spec, args.architecture), spec["hash"])
    # Log (info level) that a freshly built tarball was pushed to the write store.
    # Reused packages (cachedTarball) are already there and were marked
    # "[from store]" at build time, so they are skipped here.
    if stored and getattr(syncHelper, "writeStore", "") and not spec.get("cachedTarball"):
      package_info("%s: uploaded", package_label(spec))
    # Record the tarball's SHA-256 in the local integrity ledger so that
    # future recalls from the store can be verified against it.
    # Only active when --store-integrity is set (or store_integrity = true
    # in bits.rc); off by default for backward compatibility.
    if getattr(args, "storeIntegrity", False):
      from bits_helpers.store_integrity import record_tarball_checksum
      record_tarball_checksum(spec, args.workDir, args.architecture)

  # A pip package: what pip installed recorded; built here and unpinned, pinned
  if pip_recipe(spec.get("recipe")) and not spec["revision"].startswith("local"):
    _arch = effective_arch(spec, args.architecture)
    pip_pins.after_build(spec, syncHelper, pip_pins.key(spec, specs, _arch),
                         _pkg_install_path(args.workDir, _arch, spec),
                         built=not spec.get("cachedTarball"))

  # --aggressive-cleanup + a write store: the build script kept the tarball (it
  # would otherwise have skipped it) only so it could be uploaded above. Now that
  # the upload is done, reclaim the space — mirroring the in-build CAN_DELETE
  # behaviour for the no-write-store case. Safe if it was never created.
  if getattr(args, "aggressiveCleanup", False) and getattr(syncHelper, "writeStore", ""):
    _arch = effective_arch(spec, args.architecture)
    _tar = os.path.join(args.workDir, resolve_store_path(_arch, spec["hash"]),
                        tarball_name(spec, _arch))
    try:
      os.remove(_tar)
      # Its checksum sidecar goes with it: left behind, it could describe a
      # later tarball of the same name.
      if os.path.exists(_tar + ".sha256"):
        os.remove(_tar + ".sha256")
    except OSError as err:
      # Best-effort cleanup: inability to remove this tarball must not fail the build.
      debug("Skipping aggressive cleanup for %s: %s", _tar, err)

  # ── Manifest recording ─────────────────────────────────────────────────────
  # Record the completed package in the incremental build manifest so that a
  # partial build still yields a useful record.  The outcome is:
  #   • "from_store"         — spec["cachedTarball"] was non-empty (we unpacked
  #                            a tarball recalled from the remote store).
  #   • "built_from_source"  — the build script ran; the tarball was produced
  #                            locally and (for non-local revisions) uploaded.
  # Accumulate reused-from-store hashes for the best-effort reuse beacon, fired
  # once at the end of the build (never per package, never blocking).
  if spec.get("cachedTarball") and getattr(syncHelper, "remoteStore", ""):
    # args._reusedHashes is pre-created single-threaded in doBuild; set.add is
    # safe under the GIL for concurrent builder threads.
    _rh = getattr(args, "_reusedHashes", None)
    if _rh is not None:
      _rh.add(spec["hash"])

  if getattr(args, "manifest", None) is not None:
    _cached = spec.get("cachedTarball", "")
    _record_package(args, spec, "from_store" if _cached else "built_from_source", args.workDir)

  # Touch the sentinel so the cleanup command counts this package as recently
  # used, and record the package's disk usage in it (computed once, here) so
  # cleanup never has to walk the install tree to size this package.
  try:
    from bits_helpers.cleanup import touch_sentinel as _touch_sentinel
    _touch_sentinel(args.workDir, effective_arch(spec, args.architecture), spec["package"],
                    ver_rev(spec), record_size=True, family=spec.get("pkg_family", ""))
  except Exception as exc:   # pylint: disable=broad-except
    warning("%s: not marked as used for bits cleanup: %s", spec["package"], exc)


def _download_time_mode(mode: str) -> str:
  """Return the enforcement mode to apply *during* source download.

  ``warn`` and ``enforce`` are security gates — they must fire before the
  compiler ever sees a source file, so they remain active during download.

  ``print`` and ``off`` have no pre-build security purpose: ``print`` is
  deferred to :func:`_run_post_build_checksum_phase` so that it covers
  packages whose tarball was already cached (and whose sources were therefore
  not re-downloaded this run).
  """
  return mode if mode in ("warn", "enforce") else "off"


def _cached_sources(spec, work_dir, architecture):
  """``[(url, path_or_None)]`` for the tarball sources *spec* fetches on
  *architecture* (arch-gated entries resolved as checkout_sources resolves
  them), found in the download cache ``SOURCES/cache/`` or, failing that, the
  package's source directory."""
  from bits_helpers.checksum import parse_entry as _pe
  from bits_helpers.download import fixUrl, getUrlChecksum
  from bits_helpers.utilities import short_commit_hash
  from bits_helpers.workarea import active_source_entries
  src_dir = join(work_dir, "SOURCES", spec.get("package", ""), spec.get("version", ""),
                 short_commit_hash(spec))
  out = []
  try:
    entries = active_source_entries(spec, architecture)
  except OSError as exc:
    warning("Cannot resolve the sources of %s: %s", spec.get("package", "?"), exc)
    entries = []
  for entry in entries:
    url, _ = _pe(entry)
    fixed = fixUrl(url)
    url_hash = getUrlChecksum(fixed)
    fname = fixed.rsplit("/", 1)[-1]
    local = [fixed[len("file:/"):]] if fixed.startswith("file:/") else []   # never cached
    path = next((c for c in local + [join(work_dir, "SOURCES", "cache", url_hash[:2], url_hash, fname),
                                     join(src_dir, fname)] if exists(c)), None)
    out.append((url, path))
  return out


def _recipe_patches(spec):
  """``[(name, path)]`` of *spec*'s active patches, in the recipe's patches/."""
  from bits_helpers.checksum import parse_entry as _pe
  return [(name, join(spec.get("pkgdir", ""), "patches", name))
          for name in (_pe(p)[0] for p in spec.get("patches") or [])]


def _print_checksums_for_spec(spec, work_dir, architecture=""):
  """Print computed checksums for all sources and patches of *spec*.

  Reads from the download cache (``SOURCES/cache/``) so that this works even
  when the package tarball was cached and ``checkout_sources()`` was not called
  this run.  Missing cache entries are warned about but do not abort.
  """
  pkgname = spec.get("package", "")
  sources, patches = [], []
  for url, path in _cached_sources(spec, work_dir, architecture):
    if path:
      sources.append("  %s: %s" % (url, compute_checksum_file(path)))
    else:
      warning("--print-checksums: cannot find cached source for %s in %s", pkgname, url)
  for name, path in _recipe_patches(spec):
    if exists(path):
      patches.append("  %s: %s" % (name, compute_checksum_file(path)))
  if sources or patches:
    print("# %s" % pkgname)
    for title, lines in (("sources:", sources), ("patches:", patches)):
      if lines:
        print(title)
        print("\n".join(lines))
    print()   # blank line between packages


def _run_post_build_checksum_phase(specs, work_dir, do_print, do_write, architecture=""):
  """Run print / write checksum operations for *all* packages in one pass.

  Called after the main build loop so that:

  * Output from ``--print-checksums`` appears as a single consolidated block
    rather than being scattered through the build log.
  * Both operations cover packages whose tarball was already cached (and whose
    sources were therefore not re-downloaded this run), as long as the source
    files are still present in ``SOURCES/cache/``.

  ``warn`` / ``enforce`` verification is intentionally **not** handled here —
  those modes are security gates that run during download via
  :func:`_download_time_mode`.
  """
  if do_print:
    banner("Checksums")
  for spec in specs:
    if do_print:
      _print_checksums_for_spec(spec, work_dir, architecture)
    if do_write:
      _write_checksums_for_spec(spec, work_dir, architecture)


def _write_checksums_for_spec(spec, work_dir, architecture=""):
  """Record *spec*'s checksums in a ``checksums/<pkgname>.checksum`` file.

  Called when ``--write-checksums`` is active: the SHA-256 of every source
  tarball in the download cache, of every patch in the recipe's patches/, and
  the checked-out commit of a git ``tag:`` (not of a branch, which moves).
  Entries not yet recorded are added to the recipe repository's file, or to
  the file of the profile repository whose override changed the sources; a
  recorded one that disagrees is kept and warned about.  Entries whose files
  cannot be found are skipped.
  """
  from bits_helpers.checksum_store import update_checksum_file
  from bits_helpers.utilities import short_commit_hash

  pkgdir = spec.get("pkgdir", "")
  pkgname = spec.get("package", "")
  if not pkgdir or not pkgname or spec.get("is_devel_pkg"):
    return

  new = {"commits": {}, "sources": {}, "patches": {}}
  for url, path in _cached_sources(spec, work_dir, architecture):
    if path:
      new["sources"][url] = compute_checksum_file(path)
    else:
      warning("--write-checksums: could not find downloaded file for %s", url)
  for name, path in _recipe_patches(spec):
    if exists(path):
      new["patches"][name] = compute_checksum_file(path)

  # A tag, not a branch: the build resolves a branch to its tip commit_hash.
  tag = str(spec.get("tag") or "")
  scm = spec.get("scm")
  if spec.get("source") and tag and scm is not None and spec.get("commit_hash") == tag:
    src_dir = join(work_dir, "SOURCES", pkgname, spec.get("version", ""), short_commit_hash(spec))
    try:
      new["commits"][tag] = scm.checkedOutCommitName(src_dir).strip().lower()
    except Exception as exc:  # noqa: BLE001
      warning("--write-checksums: could not read HEAD for %s: %s", pkgname, exc)

  # Entries the build already knows (from any checksum file) stay where they
  # are; the rest go to the recipe repository or, for a package a defaults
  # profile's override changed, to that profile's repository.
  from bits_helpers.checksum_store import _same_checksum
  known = {"sources": spec.get("source_checksums") or {},
           "patches": spec.get("patch_checksums") or {},
           "commits": spec.get("pin_commits") or {}}
  legacy = spec.get("pin_commit")   # the recipe's own tag: a match migrates it
  for section, entries in new.items():
    for key, value in list(entries.items()):
      have = known[section].get(key)
      if section == "commits" and not have and legacy and not _same_checksum(legacy, value):
        have = legacy
      if have:
        del entries[key]
        if not _same_checksum(have, value):
          warning("--write-checksums: %s %s %s: kept the recorded %s, computed %s",
                  pkgname, section, key, have, value)
  target = spec.get("checksums_dir") or pkgdir
  try:
    path, conflicts = update_checksum_file(target, pkgname, new)
  except (OSError, ValueError) as exc:
    warning("--write-checksums: %s: %s", pkgname, exc)
    return
  for section, key, old, value in conflicts:
    warning("--write-checksums: %s %s %s: kept the recorded %s, computed %s",
            pkgname, section, key, old, value)
  if path:
    info("Wrote checksum file: %s", path)
  else:
    debug("--write-checksums: nothing new to record for %s", pkgname)


@dataclass
class _BuildLoopCtx:
  """Enclosing state the per-package build loop body reads/mutates."""
  args: object; cfg: object; specs: dict; workDir: str
  syncHelper: object; scheduler: object; mainPackage: str
  raw_architecture: str; develPackageBranch: str; defaultsMeta: dict
  buildTargets: str; packages: object
  prefetch_executor: object; cmake_prefix_env: bool
  specs_for_checksum_phase: object; monitoredDirs: dict
  build_work_dir: str = ""
  # Issue #141: the plan's states, the packages it found not needed (build-only
  # dependencies of reused packages), the live build order (they go back into it
  # when such a package is built after all) and the full order they are sorted by.
  planned: dict = field(default_factory=dict)
  skipped: set = field(default_factory=set)
  build_order: list = field(default_factory=list)
  full_order: list = field(default_factory=list)


def container_mounts(work_dir, container_work_dir, ro_sources, config_dir, script_dir, bits_dir,
                     own=None):
  """The volumes of a build's container: its work dir read-write (the build writes
  there), the rest read-only: the recipes, its build.sh and bits itself, which the
  host runs again for the next build. With *own* (--confine-work-dir) the work dir
  is read-only too, but for those paths of it: the package's own."""
  rw = "".join("-v %s:%s " % (quote(p), quote(container_work_dir + "/" + os.path.relpath(p, work_dir)))
               for p in own or ())
  return ("-v %s:%s%s %s-v %s:/pkgdist.bits:ro -v %s:/build.sh:ro -v %s:/bits:ro %s"
          % (quote(work_dir), container_work_dir, ":ro" if own is not None else "", ro_sources,
             quote(config_dir), quote(script_dir + "/build.sh"), quote(bits_dir), rw))


def check_architecture(arch):
  """Stop unless *arch* (with what the defaults append) is a plain directory name."""
  dieOnError(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", arch or "") or ".." in arch,
             "architecture %r is not a directory name (append_arch or architecture: in the "
             "defaults?)" % arch)


SENTINEL_MAX_AGE = 600   # s: a waiter gives up after as long (download._wait_for_sentinel)


def remove_stale_sentinels(work_dir):
  """Remove the *.downloading sentinels a killed run left: its PID gone, ours (a new
  container reuses it), or older than a waiter waits. Another bits run's, on this host
  and in this PID namespace, is kept. Sentinels sit at SOURCES/cache/<h2>/<sum>/<file>
  and TARS/<arch>/store/<h2>/<hash>."""
  from bits_helpers.download import _sentinel_is_stale
  for pattern in (os.path.join(work_dir, "SOURCES", "cache", "*", "*", "*.downloading"),
                  os.path.join(work_dir, "TARS", "*", "store", "*", "*.downloading")):
    for sentinel in glob(pattern):
      try:
        with open(sentinel) as f:
          ours = f.read().strip() == str(os.getpid())
        old = time.time() - os.path.getmtime(sentinel) > SENTINEL_MAX_AGE
      except OSError:
        continue
      if ours or old or _sentinel_is_stale(sentinel):
        debug("Removing stale sentinel: %s", sentinel)
        call_ignoring_oserrors(os.unlink, sentinel)


def own_install_dir(work_dir, path):
  """Stop unless *path* (made by _pkg_install_path) is a plain path under the work dir:
  no "", "." or ".." in what the architecture, family, name and version made of it."""
  rest = path[len(work_dir):] if path.startswith(join(work_dir, "")) else None
  dieOnError(rest is None or any(c in ("", ".", "..") for c in rest.strip(os.sep).split(os.sep)),
             "%s is not an install dir of its own under %s: check the architecture, "
             "package_family, name and version" % (path, work_dir))


def own_paths(env, work_dir):
  """The package's own paths in the work dir (sandbox.package_own_paths)."""
  from bits_helpers.sandbox import package_own_paths
  return package_own_paths(env, work_dir, work_dir)


def make_own_paths(paths, work_dir):
  """Make the package's own paths just before its container mounts them; one reached
  through a symlink stops the build (a build may have made it, to have it mounted)."""
  real = realpath(work_dir)
  for p in paths:
    dieOnError(os.path.normpath(p) != p or not p.startswith(join(work_dir, "")),
               "%s is not a plain path in the work dir: a confined build mounts only "
               "its own directories" % p)
    dieOnError(realpath(p) != join(real, os.path.relpath(p, work_dir)),
               "%s is reached through a symlink: a confined build mounts only the work "
               "dir's own directories; check what put the link there" % p)
  for p in paths:                    # none made unless all are its own
    makedirs(p, exist_ok=True)


def shell_env(env, option=""):
  """*env*'s (name, value) pairs as shell words, each quoted whole after *option*:
  a recipe's hook name is part of a name, and the command runs in the host's shell."""
  return " ".join(option + quote("%s=%s" % (name, value)) for name, value in env)


def hook_params_exports(package, params):
  """build.sh's exports of a recipe's hook_params, each value quoted: taken as written."""
  bad = [k for k in params if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k))]
  dieOnError(bad, "%s: hook_params %s: not a shell variable name" % (package, ", ".join(map(repr, bad))))
  return "\n  ".join("export %s=%s" % (k, quote(str(v))) for k, v in params.items())


def hooks_env(hooks):
  """The <TYPE>_HOOKS variables of a recipe's hook: {type: "a,b"}, run_hooks splits on commas."""
  return [(name + "_HOOKS", ",".join(hook_names(value))) for name, value in hooks.items()]


def host_dirs_read_only(work_dir, container_work_dir, reference_sources):
  """Read-only overlays of what the host uses in the work dir after a build: its git
  repositories (the mirrors, REPOS/, a CI job's recipe clones in jobs/), where it
  writes LOGS/ and MANIFESTS/. Made first, so a build cannot make them itself."""
  made = ["REPOS", "LOGS", "MANIFESTS"] + ([abspath(reference_sources)] if reference_sources else [])
  out = ""
  for d in dict.fromkeys([os.path.join(work_dir, m) for m in made] + [os.path.join(work_dir, "jobs")]):
    rel = os.path.relpath(d, work_dir)
    if rel == "." or rel.startswith(".."):
      continue                                   # a mirror elsewhere: /mirror, read-only
    dieOnError(os.path.islink(d), "%s is a symlink: a build may have made it; remove it" % d)
    if not d.endswith("/jobs"):
      call_ignoring_oserrors(os.makedirs, d, exist_ok=True)
    if os.path.isdir(d):
      out += "-v %s:%s:ro " % (quote(d), quote(container_work_dir + "/" + rel))
  return out


def package_environment(spec, specs, args, cfg, syncHelper, mainPackage, raw_architecture,
                        develPrefix, cachedTarball, _reuse_relocations_file):
  """The environment build.sh runs in for *spec*: its identity, dependencies, sources
  and patches, hooks, the pip index and pin, --environment and its tracked variables.
  Returns it as (name, value) pairs, the bits directory, the --environment names given
  without a value (taken from bits' own environment), and the string values as a dict."""
  # Define the environment so that it can be passed up to the
  # actual build script
  bits_dir = dirname(dirname(realpath(__file__)))
  buildEnvironment = [
    ("BITS_REUSE_RELOCATIONS_FILE", _reuse_relocations_file),
    ("ARCHITECTURE", raw_architecture),
    ("EFFECTIVE_ARCHITECTURE", effective_arch(spec, args.architecture)),
    ("BUILD_REQUIRES", " ".join(spec["build_requires"])),
    ("CACHED_TARBALL", cachedTarball),
    ("BITS_TARBALL_VOUCHED", "1" if cachedTarball and spec.get("_tarball_vouched") else ""),
    ("CAN_DELETE", args.aggressiveCleanup and "1" or ""),
    # Whether a write store will need this package's tarball for upload. Under
    # --aggressive-cleanup the build script otherwise skips creating the tarball
    # (to save space), but doFinalSync still needs it to upload — so keep it when
    # a write store is configured. The space is reclaimed after upload below.
    ("BITS_HAS_WRITE_STORE", "1" if getattr(syncHelper, "writeStore", "") else ""),
    ("COMMIT_HASH", short_commit_hash(spec)),
    # The machine the build runs on (a container's hostname is not it): on top of the log.
    ("BITS_BUILD_HOST", socket.gethostname()),
    ("DEPS_HASH", spec.get("deps_hash", "")),
    ("DEVEL_HASH", spec.get("devel_hash", "")),
    ("DEVEL_PREFIX", develPrefix),
    ("BUILD_FAMILY", spec["build_family"]),
    ("GIT_COMMITTER_NAME", "unknown"),
    ("GIT_COMMITTER_EMAIL", "unknown"),
    ("INCREMENTAL_BUILD_HASH", spec.get("incremental_hash", "0")),
    # The final (top-level) package builds alone once its dependencies finish,
    # so give it the full -j instead of the per-builder share (builders=1).
    # mainPackage is buildOrder[-1] (in --only-deps it is popped off and never
    # built, so nothing matches and nothing is unleashed). No-op for
    # --builders == 1, keeping the common path byte-identical.
    ("JOBS", str(effective_jobs(
      args.jobs, spec,
      builders=(1 if (cfg.unleash_final
                      and args.builders > 1
                      and spec["package"] == mainPackage)
                else args.builders),
      oversubscribe=cfg.oversubscribe,
      default_mem_per_job=cfg.mem_per_job_default))),
    # bits-recipe-tools run UnitTest() for the top package only (TestRecipe).
    ("BITS_RUN_TESTS", "1" if getattr(args, "runTests", False) and spec["package"] == mainPackage else ""),
    ("BITS_TEST_RUN_ID", getattr(args, "testRunId", "") if spec["package"] == mainPackage else ""),
    ("PKGFAMILY", spec.get("pkg_family", "")),
    ("PKGHASH", spec["hash"]),
    ("PKGNAME", spec["package"]),
    ("PKGDIR", spec["pkgdir"]),
    ("PKGREVISION", spec["revision"]),
    ("PKGVERSION", spec["version"]),
    ("BITS_MODULE_VIEW", "1" if spec.get("view") else ""),
    ("RELOCATE_PATHS", " ".join(spec.get("relocate_paths", []))),
    ("REQUIRES", " ".join(spec["requires"])),
    ("RUNTIME_REQUIRES", " ".join(spec["runtime_requires"])),
    ("FULL_RUNTIME_REQUIRES", " ".join(spec["full_runtime_requires"])),
    ("FULL_BUILD_REQUIRES", " ".join(spec["full_build_requires"])),
    ("FULL_REQUIRES", " ".join(spec["full_requires"])),
    ("BITS_PREFER_SYSTEM_KEY", spec.get("key", "")),
    ("BITS_SCRIPT_DIR", "/bits" if args.docker else bits_dir),
    # In legacy mode (aliBuild/alidist) recipes patch their source in place;
    # build_template.sh makes a private writable copy so the shared read-only
    # SOURCES tree is never mutated. Empty (off) for modern out-of-tree builds.
    ("BITS_PRIVATE_SOURCE", "1" if not getattr(args, "initdotshFromModules", True) else ""),
    # fetch_cache: true (issue #129), relative to WORK_DIR; empty when off.
    ("BITS_FETCH_CACHE", fetch_cache.relative_dir(spec, effective_arch(spec, args.architecture))
     if fetch_cache.enabled(spec, getattr(args, "fetchCache", "")) else ""),
  ]
  if getattr(args, "confineWorkDir", False) and args.docker:
    buildEnvironment.append(("BITS_CONFINE_WORK_DIR", "1"))   # build_template.sh: its own paths only
  if "sources" in spec:
    for idx, src in enumerate(spec["sources"]):
      url, _ = parse_checksum_entry(src)   # strip any ,algo:digest suffix
      buildEnvironment.append(("SOURCE%s" % idx, basename(url)))
    buildEnvironment.append(("SOURCE_COUNT", str(len(spec["sources"]))))
  else:
    buildEnvironment.append(("SOURCE_COUNT", "0"))
  if "patches" in spec:
    for idx, src in enumerate(spec["patches"]):
      patch_name, _ = parse_checksum_entry(src)  # strip any ,algo:digest suffix
      buildEnvironment.append(("PATCH%s" % idx, basename(patch_name)))
    buildEnvironment.append(("PATCH_COUNT", str(len(spec["patches"]))))
  else:
    buildEnvironment.append(("PATCH_COUNT", "0"))
  # Add resolved hooks as environment variables (POST_INSTALL -> POST_INSTALL_HOOKS)
  buildEnvironment.extend(hooks_env(spec.get("hook", {})))

  # pip's index: the site's bits-store /pypi when it answers (before -e, which wins)
  buildEnvironment += pypi_index.build_environment(bool(getattr(args, "docker", False)),
                                                   getattr(args, "dockerImage", None))
  if spec.get("pip_build"):
    buildEnvironment.append(("BITS_PIP_BUILD", spec["pip_build"]))   # PythonPipRecipe reads it
  if pip_recipe(spec.get("recipe")) and not cachedTarball:   # the file the first build installed (pip_pins)
    _pin_key = pip_pins.key(spec, specs, effective_arch(spec, args.architecture))
    spec["pip_pin"] = pip_pins.read(syncHelper, _pin_key)
    if spec["pip_pin"]:
      buildEnvironment.append(("BITS_PIP_PIN", "%(file)s %(sha256)s" % spec["pip_pin"]))

  # Add the extra environment as passed from the command line.
  _cli_env, _cli_names = cli_environment(args.environment)
  buildEnvironment += _cli_env

  # Add the computed track_env environment
  buildEnvironment += [(key, value) for key, value in spec.get("track_env", {}).items()]


  # What the macOS sandbox lets this package's build write is derived from it.
  _pkg_env = {k: v for k, v in buildEnvironment if isinstance(v, str)}
  return buildEnvironment, bits_dir, _cli_names, _pkg_env


def package_build_command(spec, specs, args, cfg, buildEnvironment, _pkg_env, _cli_names,
                          bits_dir, container_workDir, scriptDir):
  """The command that runs build.sh for *spec* with its environment: inside the build
  container with --docker, else with bash on the host; then wrapped in the sandbox the
  build asks for."""
  # In case the --docker options is passed, we setup a docker container which
  # will perform the actual build. Otherwise build as usual using bash.
  if args.docker:
    _docker_platform = getattr(args, "dockerPlatform", None)
    # Tripwire: mount the shared SOURCES tree read-only so a recipe that mutates
    # its source in place (in-tree patching, codegen, in-tree downloads) fails
    # loudly with EROFS instead of silently poisoning the reused tree for the
    # next build/arch — or a build of the same package from a DIFFERENT recipe
    # repo, since SOURCES is keyed by name+version+commit, not by hash. Modern
    # bits recipes build out-of-tree so they never hit it. Legacy
    # (aliBuild/alidist) recipes patch in place, so bits hands them a private
    # writable copy of the source (BITS_PRIVATE_SOURCE below / build_template.sh)
    # and the shared tree stays read-only for them too. Disable the tripwire
    # with BITS_READONLY_SOURCES=0. It overlays the read-write workdir mount and
    # the more-specific :ro mount wins. No chmod of the host tree.
    _src_dir = os.path.join(abspath(args.workDir), "SOURCES")
    _ro_enabled = os.environ.get("BITS_READONLY_SOURCES", "1").strip().lower() \
                  not in ("0", "false", "no", "off", "")
    _ro_sources = ("-v %s:%s/SOURCES:ro " % (quote(_src_dir), container_workDir)
                   if _ro_enabled and os.path.isdir(_src_dir)
                   else "")
    # What the host uses later (its git repositories, LOGS/, MANIFESTS/): read-only
    # too, or a recipe's hook, config or symlink there acts on the host.
    _ro_sources += host_dirs_read_only(abspath(args.workDir), container_workDir,
                                       getattr(args, "referenceSources", None))
    # Run as the host uid so files in the mounted workdir stay the user's. Rootless
    # podman cannot setresuid to the host uid (unmapped in its user namespace);
    # --userns=keep-id maps it and runs as it.
    # --user $(id -u):$(id -g) runs as the host uid, which usually has no
    # passwd entry inside the image, so $HOME is unset and expands to "" — any
    # recipe that writes under ~/ then targets the filesystem root and fails
    # (e.g. gflags' CMake package registry -> //.cmake, IJulia's kernelspec ->
    # /.local). Point HOME at the container-local /tmp (world-writable, and per
    # container so concurrent builds never collide). HOME is not a hash input,
    # so this changes no package hash.
    # Same passwd-entry problem for SHELL: bash fills it in from the login shell
    # of whatever account happens to own the host uid inside the image, which on
    # EL is typically a system account with /sbin/nologin — every recipe running
    # `$SHELL -c ...` then dies with "This account is currently not available".
    # Pin it to bash. Not a hash input either.
    # Stamp the container with the CI job id so a cancel can force-remove only
    # THIS job's containers (a runner that kills just the shell — e.g. the
    # gitlab-runner 19.1.x regression — otherwise orphans the container and the
    # build keeps running). Label only; no hash impact.
    _job_id = (os.environ.get("BITS_JOB_ID") or os.environ.get("CI_JOB_ID") or "").strip()
    # --confine-work-dir: made in runBuildCommand, when the build starts.
    spec["_own_paths"] = (own_paths(_pkg_env, abspath(args.workDir))
                          if getattr(args, "confineWorkDir", False) else None)
    build_command = (
      "{engine} run --rm --entrypoint= {userArg}{jobLabel}"
      "{platformArg}"
      "{mounts}"
      "{cvmfsMount}"
      "{mirrorVolume} {develVolumes} {additionalEnv} {additionalVolumes} "
      "-e HOME=/tmp -e SHELL=/bin/bash -e WORK_DIR_OVERRIDE={container_workDir} -e BITS_CONFIG_DIR_OVERRIDE=/pkgdist.bits {extraArgs} {image} bash -ex /build.sh"
    ).format(
      engine=container_engine(),
      userArg=("--userns=keep-id " if getattr(args, "rootless_podman", False)
               else "--user $(id -u):$(id -g) "),
      jobLabel=("--label bits-job=%s " % quote(_job_id)) if _job_id else "",
      # Mount /cvmfs read-only when reusing deployed components, so a reused
      # dep's init.sh (and its files under /cvmfs) resolve inside the container.
      cvmfsMount=(("-v /cvmfs:/cvmfs:ro " if cfg.reuse_cvmfs_base or
                   (cfg.symlink_packages_from and
                    (cfg.symlink_packages_from == "/cvmfs" or
                     cfg.symlink_packages_from.startswith("/cvmfs/"))) else "") +
                  "".join(
                    "-v %s " % quote("%s:%s:ro" % (root, root))
                    for root in dict.fromkeys((cfg.reuse_cvmfs_base,
                                               cfg.symlink_packages_from))
                    if cfg.symlink_packages_from and root and root.rstrip("/") != "/cvmfs"
                    and not root.startswith("/cvmfs/"))),
      platformArg="--platform %s " % quote(_docker_platform) if _docker_platform else "",
      image=quote(args.dockerImage),
      mounts=container_mounts(abspath(args.workDir), container_workDir, _ro_sources,
                              abspath(args.configDir), scriptDir, bits_dir, spec["_own_paths"]),
      container_workDir=container_workDir,
      extraArgs=" ".join(map(quote, without_network(args.docker_extra_args)
                             if container_without_network(spec, args, True)
                             else args.docker_extra_args)),
      additionalEnv=" ".join([shell_env(buildEnvironment, "-e ")] + ["-e " + quote(n) for n in _cli_names]),
      # Used e.g. by O2DPG-sim-tests to find the O2DPG repository.
      develVolumes=" ".join(
        '-v "$PWD/$(readlink {pkg} || echo {pkg})":/{pkg}:rw'.format(pkg=quote(spec["package"]))
        for spec in specs.values() if spec["is_devel_pkg"]),
      # cargo's registry: the site's bits-store, by /.cargo/config.toml (crates_registry)
      additionalVolumes=" ".join(
        "-v %s" % quote(volume) for volume in
        list(args.volumes) + [v for v in [crates_registry.container_volume(args.workDir)] if v]),
      mirrorVolume=("-v %s:/mirror:ro" % quote(dirname(spec["reference"]))
                    if "reference" in spec else ""),
    )
  else:
    env_vars = shell_env(buildEnvironment)
    build_command =  "env -- {} {} -e -x {}/build.sh 2>&1".format(env_vars, BASH, quote(scriptDir))

  # Apply recipe sandbox (the build container / podman / sandbox-exec) if configured.
  # sandbox=auto selects the best available mode; sandbox=off is a no-op.
  # Per-recipe: sandbox_network: on (default) blocks outgoing network;
  #             sandbox_network: off allows it.
  build_command = wrap_build_command(
      build_command,
      spec,
      args,
      workdir=abspath(args.workDir),
      docker_active=bool(getattr(args, "docker", False)),
      pkg_env=_pkg_env,
      build_workdir=abspath(build_work_dir(spec, args)),
      script_dir=abspath(scriptDir),
  )
  return build_command


def prepare_build_script(p, spec, specs, args, cfg, defaultsMeta, syncHelper, workDir,
                         raw_architecture, develPrefix, _cmake_prefix_env, monitoredDirs,
                         specs_for_checksum_phase):
  """Write build.sh and the recipe copy of package *p* into its SPECS directory. On the
  way: fetch its sources when it is built from source by a single builder, add it to the
  checksum phase, and write the relocation table of reused packages. Returns the tarball
  to reuse as the build sees it, the work directory inside the container, the checksum
  mode, the script directory and the relocation table's path."""
  # The actual build script.
  with open(dirname(realpath(__file__)) + "/build_template.sh") as fp:
    cmd_raw = fp.read()

  container_workDir = ""
  cachedTarball = spec["cachedTarball"]
  if args.docker:
    if not args.containerUseWorkDir:
      container_workDir = "/container/bits/sw"
      cachedTarball = re.sub("^" + re.escape(workDir), container_workDir, cachedTarball)
    else:
      container_workDir = workDir

  # Resolve the effective checksum mode for this package, taking into account
  # CLI flags, per-recipe enforce_checksums, and the defaults-profile
  # checksum_mode field (via defaultsMeta).
  effective_checksum_mode = checksum_enforcement_mode(spec, args, defaultsMeta)

  if not cachedTarball:
    # During download only apply warn/enforce — these are security gates that
    # must fire before compilation.  print/write are deferred to the
    # post-build phase so they work for already-cached packages too.
    #
    # In --builders mode (args.builders > 1) we defer the checkout:
    # it is registered below as a scheduler "download" task (fetch:<pkg>) that
    # the build task depends on, so source downloads overlap compilation
    # instead of running serially here before any build starts.  Only the
    # single-builder path still checks out inline.
    if args.builders == 1:
      try:
        checkout_sources(spec, workDir, args.referenceSources, args.docker,
                         enforce_mode=_download_time_mode(effective_checksum_mode),
                         sync_helper=syncHelper,
                         parallel_sources=cfg.parallel_sources,
                         architecture=raw_architecture)
      except OSError as e:
        dieOnError(True, "Failed to fetch sources for %s@%s: %s" % (
          spec.get("package", "?"), spec.get("version", "?"), e))

  # Collect every processed spec for the post-build checksum phase.
  # This includes specs whose tarball was cached (cachedTarball != "").
  specs_for_checksum_phase.append(spec)

  family = spec.get("pkg_family", "")
  # ver_rev(spec) is used so that the SPECS directory name matches the actual
  # install path when force_revision is set (e.g. "" drops the revision suffix).
  scriptDir = join(workDir, "SPECS", effective_arch(spec, args.architecture),
                   *([family] if family else []),
                   spec["package"],
                   ver_rev(spec))

  init_workDir = container_workDir if args.docker else args.workDir
  # Reused deps are set up by sourcing their deployed init.sh from the CVMFS
  # Packages base (an absolute /cvmfs path, identical on host and in the
  # container once /cvmfs is mounted).
  _reuse_cvmfs_base = cfg.reuse_cvmfs_base
  _reuse_relocations = {}
  _reuse_relocations_text = ""
  if cfg.symlink_packages_from:
    from bits_helpers.reuse_symlinks import serialize_relocation_table
    for _reused_spec in specs.values():
      if _reused_spec.get("reuse_symlinked"):
        _reuse_relocations.update(_reused_spec.get("reuse_reference_paths", {}))
    if _reuse_relocations:
      # Exact package mappings above preserve families and effective arches.
      # The fallback maps other paths under the deployment's Packages root.
      _reuse_relocations[cfg.symlink_packages_from.rstrip("/")] = abspath(init_workDir)
    try:
      _reuse_relocations_text = serialize_relocation_table(_reuse_relocations)
    except ValueError as exc:
      dieOnError(True, str(exc))
  makedirs(scriptDir, exist_ok=True)
  _reuse_relocations_file = ""
  if _reuse_relocations_text:
    _map_name = "reuse-relocations.tsv"
    writeAll(join(scriptDir, _map_name), _reuse_relocations_text + "\n")
    _reuse_relocations_file = join(
        abspath(init_workDir), os.path.relpath(scriptDir, abspath(args.workDir)),
        _map_name)
  # Remember where the resource monitor will write this package's trace so we
  # can aggregate build stats once the run finishes (P3).
  if args.resourceMonitoring:
    monitoredDirs[p] = scriptDir
  writeAll("{}/{}.sh".format(scriptDir, spec["package"]), spec["recipe"])
  hook_params_locals = hook_params_exports(spec["package"], spec.get("hook_params", {}))
  writeAll("%s/build.sh" % scriptDir, cmd_raw % {
    "provenance": create_provenance_info(spec["package"], specs, args),
    "initdotsh_deps": generate_initdotsh(p, specs, args.architecture, workDir=init_workDir, post_build=False,
                                         from_modules=getattr(args, "initdotshFromModules", False),
                                         cmake_prefix_env=_cmake_prefix_env,
                                         reuse_cvmfs_base=_reuse_cvmfs_base),
    "initdotsh_full": generate_initdotsh(p, specs, args.architecture, workDir=init_workDir, post_build=True,
                                         from_modules=getattr(args, "initdotshFromModules", False),
                                         cmake_prefix_env=_cmake_prefix_env,
                                         reuse_cvmfs_base=_reuse_cvmfs_base),
    "develPrefix": develPrefix,
    "workDir": workDir,
    "configDir": abspath(args.configDir),
    "incremental_recipe": spec.get("incremental_recipe", ":"),
    "requires": " ".join(spec["requires"]),
    "build_requires": " ".join(spec["build_requires"]),
    "runtime_requires": " ".join(spec["runtime_requires"]),
    "BITS_HOOK_PARAMS": hook_params_locals,
    "notice_block": _notice_block(spec),
  })
  return cachedTarball, container_workDir, effective_checksum_mode, scriptDir, _reuse_relocations_file


def compute_package_hashes(p, spec, specs, args, raw_architecture):
  """Give *spec* its hashes. Called in build order, so the hashes of what it
  depends on are already final."""
  # Calculate the hashes. We do this in build order so that we can guarantee
  # that the hashes of the dependencies are calculated first. Do this inside
  # the main build loop to make sure that our dependencies have been assigned
  # a single, definitive hash.
  debug("Calculating hash.")
  debug("develPkgs = %r", sorted(spec["package"] for spec in specs.values() if spec["is_devel_pkg"]))
  storeHook(p, specs, args.defaults[0])
  storeHashes(p, specs, considerRelocation=(
    raw_architecture.startswith("osx") and spec.get("architecture") != SHARED_ARCH
  ))
  debug("Hashes for recipe %s are %s (remote); %s (local)", p,
        ", ".join(spec["remote_hashes"]), ", ".join(spec["local_hashes"]))


def warn_shared_with_arch_deps(spec, specs):
  """Warn when a package shared between architectures depends on one that is not."""
  # Warn if a package declares architecture: share but has arch-specific
  # deps — the shared label would be misleading in that case because its
  # hash (and therefore install path) will differ across platforms.
  if spec.get("architecture") == SHARED_ARCH:
    arch_specific_deps = [
      dep for dep in spec.get("requires", [])
      if dep != "defaults-release" and specs[dep].get("architecture") != SHARED_ARCH
    ]
    if arch_specific_deps:
      warning(
        "Package %s declares 'architecture: share' but depends on "
        "arch-specific package(s): %s. Its hash may differ across platforms.",
        spec["package"], ", ".join(arch_specific_deps),
      )


def pick_revision(p, spec, args, workDir, syncHelper, mainPackage, develPackageBranch):
  """Give *spec* its revision, hash and build family: a revision already built
  with a matching hash, or else the next free one. Returns the development prefix."""
  # Decide how it should be called, based on the hash and what is already
  # available.
  debug("Checking for packages already built.")

  # ---- force_revision bypass -----------------------------------------------
  # When force_revision is provided in defaults-*.sh (per-package overrides:
  # block or top-level global field), skip the symlink-scanning and revision
  # counter logic entirely.  The content-addressed store still uses the
  # package hash, so binary integrity is preserved regardless of the label.
  #
  # Risk: if force_revision is "" (empty), two incompatible builds of the
  # same version will share the same install path (<pkg>/<version>/) and the
  # convenience symlink will be silently overwritten by the later build.
  # The hash-addressed store path is NOT affected.
  if "force_revision" in spec:
    forced = spec["force_revision"]   # "" → revision-less; "X" → literal
    spec["revision"] = forced
    if not forced:
      warning(
        "Package %s: force_revision is empty — install path will omit "
        "the revision suffix (%s/%s). If two incompatible builds of "
        "this version coexist the convenience symlink will be silently "
        "overwritten.", spec["package"], spec["package"], spec["version"],
      )
    # Keep the remote hash for lookup and reuse. A policy-injected label can
    # fall back to the local hash after the remote reuse attempt below.
    spec["hash"] = spec["remote_revision_hash"]
    check_fixed_label(spec, effective_arch(spec, args.architecture), syncHelper,
                      getattr(syncHelper, "writeStore", None))
  else:
    # Normal revision-counter logic: scan existing symlinks and find the
    # next free (or already-matching) revision number.
    #
    # Make sure this regex broadly matches the regex below that parses the
    # symlink's target. Overly-broadly matching the version, for example,
    # can lead to false positives that trigger a warning below.
    spec_arch = effective_arch(spec, args.architecture)
    links_regex = tarball_link_regex(spec, spec_arch)
    symlink_dir = join(workDir, resolve_links_path(spec_arch, spec["package"]))
    try:
      packages = [join(symlink_dir, symlink_path)
                  for symlink_path in os.listdir(symlink_dir)
                  if links_regex.fullmatch(symlink_path)]
    except OSError:
      # If symlink_dir does not exist or cannot be accessed, return an empty
      # list of packages.
      packages = []
    del links_regex, symlink_dir

  # Calculate the build_family for the package.
  #
  # If the package is a devel package, we need to associate it a devel
  # prefix, either via the -z option or using its checked out branch. This
  # affects its build hash.
  #
  # Moreover we need to define a global "buildFamily" which is used
  # to tag all the packages incurred in the build, this way we can have
  # a latest-<buildFamily> link for all of them an we will not incur in the
  # flip - flopping described in https://github.com/alisw/alibuild/issues/325.
  develPrefix = ""
  possibleDevelPrefix = getattr(args, "develPrefix", develPackageBranch)
  if spec["is_devel_pkg"]:
    develPrefix = possibleDevelPrefix

  if possibleDevelPrefix:
    spec["build_family"] = "{}-{}".format(possibleDevelPrefix, "_".join(args.defaults))
  else:
    spec["build_family"] = "_".join(args.defaults)
  if spec["package"] == mainPackage:
    mainBuildFamily = spec["build_family"]

  if "force_revision" not in spec:
    # Normal revision-counter path: scan existing symlinks to find a reusable
    # or the next free revision number.
    # In case there is no installed software, revision is 1
    # If there is already an installed package:
    # - Remove it if we do not know its hash
    # - Use the latest number in the version, to decide its revision
    debug("Packages already built using this version\n%s", "\n".join(packages))

    candidate = None
    busyRevisions = set()
    # We can tell that the remote store is read-only if it has an empty or
    # no writeStore property. See below for explanation of why we need this.
    revisionPrefix = "" if getattr(syncHelper, "writeStore", "") else "local"
    for symlink_path in packages:
      # Skip dangling symlinks: a missing target means the tarball was deleted
      # from the store (e.g. by a partial cleanup) and cannot be reused.
      # readlink() succeeds even for dangling symlinks, so we must check
      # existence explicitly.
      if not os.path.isfile(symlink_path):
        # Benign and self-healing: a leftover from a failed build or a cleanup
        # that removed the store tarball. The scan skips it and the build
        # rebuilds, so this is diagnostic noise, not actionable — keep it debug.
        debug("Ignoring dangling symlink in tarball directory: %s", symlink_path)
        continue
      realPath = readlink(symlink_path)
      match = re.match(tarball_target_regex(spec, spec_arch), realPath)
      if not match:
        warning("Symlink %s -> %s couldn't be parsed", symlink_path, realPath)
        continue
      rev_hash, revision = match.groups()
      if revision is None:
        # Symlink points to a revision-less tarball (force_revision="").
        # Treat it as a busy slot so we do not overwrite it inadvertently.
        continue

      if not (("local" in revision and rev_hash in spec["local_hashes"]) or
              ("local" not in revision and rev_hash in spec["remote_hashes"])):
        # This tarball's hash doesn't match what we need. Remember that its
        # revision number is taken, in case we assign our own later.
        if revision.startswith(revisionPrefix) and revision[len(revisionPrefix):].isdigit():
          # Strip revisionPrefix; the rest is an integer. Convert it to an int
          # so we can get a sensible max() existing revision below.
          busyRevisions.add(int(revision[len(revisionPrefix):]))
        continue

      # Don't re-use local revisions when we have a read-write store, so that
      # packages we'll upload later don't depend on local revisions.
      if getattr(syncHelper, "writeStore", False) and "local" in revision:
        debug("Skipping revision %s because we want to upload later", revision)
        continue

      # If we have an hash match, we use the old revision for the package
      # and we do not need to build it. Because we prefer reusing remote
      # revisions, only store a local revision if there is no other candidate
      # for reuse yet.
      candidate = better_tarball(spec, candidate, (revision, rev_hash, symlink_path))

    # A local reuse candidate must not hide a matching remote package. Its
    # local hash would also change the identities of dependent packages.
    # Remote candidates already satisfy our preference; devel packages stay local.
    if (not spec["is_devel_pkg"] and
        (candidate is None or candidate[0].startswith("local"))):
      try:
        candidate, busyRevisions = _fold_revision_records(
          _revision_index_records(spec, spec_arch, args, workDir, syncHelper),
          spec, candidate, busyRevisions, revisionPrefix)
      except Exception as exc:
        # The rev-index is a best-effort supplement; never let a manifest/marker
        # read (network, S3, parse) abort or misdirect a build. Fall back to the
        # local scan's result.
        debug("rev-index fold failed for %s: %s", spec["package"], exc)

    try:
      revision, rev_hash, symlink_path = candidate
    except TypeError:  # raised if candidate is still None
      # If we can't reuse an existing revision, assign the next free revision
      # to this package. If we're not uploading it, name it localN to avoid
      # interference with the remote store -- in case this package is built
      # somewhere else, the next revision N might be assigned there, and would
      # conflict with our revision N.
      # The code finding busyRevisions above already ensures that revision
      # numbers start with revisionPrefix, and has left us plain ints.
      spec["revision"] = revisionPrefix + str(
        min(set(range(1, max(busyRevisions) + 2)) - busyRevisions)
        if busyRevisions else 1)
      if not revisionPrefix:          # a write store: take the number in it before building
        spec["revision"] = reserve_revision(spec, spec_arch, syncHelper, busyRevisions)
    else:
      spec["revision"] = revision
      # Remember what hash we're actually using.
      spec["local_revision_hash" if revision.startswith("local")
           else "remote_revision_hash"] = rev_hash
      if spec["is_devel_pkg"] and "incremental_recipe" in spec:
        spec["obsolete_tarball"] = symlink_path
      else:
        debug("Package %s with hash %s is already found in %s. Not building.",
              p, rev_hash, symlink_path)
        # Ignore errors here, because the path we're linking to might not
        # exist (if this is the first run through the loop). On the second run
        # through, the path should have been created by the build process.
        call_ignoring_oserrors(symlink, ver_rev(spec),
                               join(dirname(_pkg_install_path(workDir, effective_arch(spec, args.architecture), spec)),
                                    "latest-{build_family}".format(**spec)))
        call_ignoring_oserrors(symlink, ver_rev(spec),
                               join(dirname(_pkg_install_path(workDir, effective_arch(spec, args.architecture), spec)), "latest"))

    # Now we know whether we're using a local or remote package, so we can
    # set the proper hash and tarball directory.
    if spec["revision"].startswith("local"):
      spec["hash"] = spec["local_revision_hash"]
    else:
      spec["hash"] = spec["remote_revision_hash"]
  return develPrefix


def schedule_package_build(p, spec, specs, args, cfg, scheduler, syncHelper, workDir, raw_architecture,
                           buildTargets, build_command, cachedTarball, scriptDir, effective_checksum_mode):
  """Hand the package over: built at once with one builder, otherwise queued
  after the dependencies built in this run and, without a tarball, its download."""
  buildTargets.append(p)
  if args.builders == 1:
    runBuildCommand(scheduler, p, specs, args, build_command, cachedTarball, scriptDir, workDir, syncHelper)
  else:
    build_deps = ["build:%s" % d for d in specs[p]["full_requires"] if d in buildTargets]
    # When the package must be built from source, register its checkout as a
    # scheduler "download" task (capped by --parallel-downloads) and make the
    # build wait on it.  The scheduler then compiles ready packages while
    # other packages' sources are still downloading, removing the up-front
    # serial download loop.  Packages restored from a cached tarball need no
    # source download, so they get no fetch task.
    if not cachedTarball:
      fetch_id = "fetch:%s" % p
      scheduler.parallel(fetch_id, [], "download", _doCheckout, spec, workDir,
                         args.referenceSources, args.docker,
                         _download_time_mode(effective_checksum_mode), syncHelper,
                         cfg.parallel_sources, raw_architecture)
      build_deps = build_deps + [fetch_id]
    scheduler.parallel("build:%s" % p, build_deps, "build", runBuildCommand, scheduler, p, specs, args, build_command,cachedTarball, scriptDir, workDir, syncHelper)


def handle_already_installed(spec, args, workDir, buildWorkDir, syncHelper, hashPath):
  """Is the package installed at *hashPath* with the selected hash? If so finish
  with it (clean up, upload a tarball the store lacks, record it) and return true."""
  hashFile = hashPath + "/.build-hash"
  if os.path.islink(hashPath) and os.path.isdir(hashPath):
    fileHash = spec["hash"]
  else:
    fileHash = readHashFile(hashFile)
  if fileHash == spec["hash"] and not spec["is_devel_pkg"]:
    # If we get here, the installed package matches the selected hash. It is
    # already usable, so we can register its dependency closure and skip work.
    debug("%s: Already installed", package_label(spec))
    # own_hash arch bridge (reuse compatibility): an own_hash package (the
    # toolchain) is installed ONLY under its build-type-NEUTRAL arch. A consumer
    # whose init.sh was generated by the current initdotsh sources it from that
    # neutral arch, but a consumer — or the own_hash package's own init.sh —
    # reused from an OLDER store tarball carries a baked path under the build arch
    # ($BITS_ARCH_PREFIX). Materialise a build-arch -> neutral symlink so those
    # older references resolve, instead of forcing a toolchain rebuild. Only when
    # the effective (neutral) arch actually differs from the build arch.
    _bridge_eff = effective_arch(spec, args.architecture)
    if spec.get("own_hash") and _bridge_eff != args.architecture:
      _bridge_neutral = _pkg_install_path(workDir, _bridge_eff, spec)
      _bridge_build   = _pkg_install_path(workDir, args.architecture, spec)
      if os.path.isdir(_bridge_neutral) and not os.path.exists(_bridge_build):
        try:
          os.makedirs(os.path.dirname(_bridge_build), exist_ok=True)
          symlink(os.path.relpath(_bridge_neutral, os.path.dirname(_bridge_build)),
                  _bridge_build)
          debug("own_hash arch bridge: %s -> %s", _bridge_build, _bridge_neutral)
        except OSError as _bridge_exc:
          debug("own_hash arch bridge symlink failed (%s)", _bridge_exc)
    # If using incremental builds, next time we execute the script we need to remove
    # the placeholders which avoid rebuilds.
    if spec["is_devel_pkg"] and "incremental_recipe" in spec:
      unlink(hashFile)
    if "obsolete_tarball" in spec:
      unlink(realpath(spec["obsolete_tarball"]))
      unlink(spec["obsolete_tarball"])
    # We can now delete the INSTALLROOT and BUILD directories,
    # assuming the package is not a development one. We also can
    # delete the SOURCES in case we have aggressive-cleanup enabled.
    if not spec["is_devel_pkg"] and args.autoCleanup:
      remove_build_dirs(spec, args, workDir, buildWorkDir, sources=args.aggressiveCleanup)
      try:
        rmdir(join(buildWorkDir, "BUILD"))
        rmdir(join(workDir, "INSTALLROOT"))
      except Exception:
        pass
    # The install dir is present at the right hash, but that does NOT prove the
    # content tarball is in the write store: a store wipe (or the first publish
    # from a node whose local cache stayed warm) leaves a package installed
    # locally yet absent from S3. Don't assume "installed => published" — when a
    # write store is configured and the local content tarball is present, push
    # it. upload_symlinks_and_tarball HEAD-skips when the object already exists,
    # so this is a cheap no-op in the common case. Guards mirror doFinalSync
    # (skip local revisions, repository packages, non-redistributable binaries).
    from bits_helpers.sync import may_upload
    if getattr(syncHelper, "writeStore", "") \
       and not spec["revision"].startswith("local") \
       and not spec.get("provides_repository") \
       and may_upload(syncHelper, spec):
      _eff_arch = effective_arch(spec, args.architecture)
      _tarname  = tarball_name(spec, _eff_arch)
      _local_tar = os.path.join(workDir, resolve_store_path(_eff_arch, spec["hash"]), _tarname)
      # Gate on the WRITE-store object itself (a HEAD), never the manifest or the
      # read store: after a store wipe the package is installed locally but the
      # S3 object is gone.
      # The existence HEAD is itself best-effort: _s3_key_exists re-raises any
      # non-404 (403 expired creds, 503 SlowDown), and a connection timeout is
      # not even a ClientError — so an un-guarded call here would propagate and
      # fail an ALREADY-INSTALLED (reused) package, which has an empty BUILD dir
      # and no log. Under a -j build doing one HEAD per reused package a transient
      # throttle/timeout is near-certain, so we must never let it fail the package:
      # on error we fall through and try the (idempotent) publish anyway.
      _in_write_store = False
      try:
        _in_write_store = syncHelper.writestore_has_tarball(spec, args.architecture)
      except Exception as exc:
        warning("%s@%s write-store check failed (%s); will try to publish anyway",
                spec["package"], spec["version"], exc)
      if _in_write_store:
        debug("%s@%s already in the write store; nothing to publish.",
              spec["package"], spec["version"])
      elif os.path.isfile(_local_tar):
        # Absent from the store but present locally: publish it. Best-effort — a
        # store hiccup (expired creds / transient network) must NOT fail an
        # otherwise-complete package, unlike a freshly built one in doFinalSync.
        try:
          syncHelper.upload_symlinks_and_tarball(spec)
          package_info("%s: uploaded from local cache", package_label(spec))
        except Exception as exc:
          warning("%s@%s store sync failed: %s", spec["package"], spec["version"], exc)
      else:
        warning("%s@%s installed locally but absent from the store and no local "
                "tarball — rebuild to publish it.", spec["package"], spec["version"])
    # Record in the build manifest that this package was already installed.
    if getattr(args, "manifest", None) is not None:
      _record_package(args, spec, "already_installed", workDir)
    # Touch the sentinel so the cleanup command knows this package was used.
    try:
      from bits_helpers.cleanup import touch_sentinel as _touch_sentinel
      _touch_sentinel(workDir, effective_arch(spec, args.architecture), spec["package"],
                      ver_rev(spec), family=spec.get("pkg_family", ""))
    except Exception:
      pass
    return True
  return False


def reuse_from_symlinks(p, spec, cfg, args, workDir):
  """Take the package from --symlink-packages-from when it is there: linked into
  the work directory, or already installed from it. True when that settled it."""
  # Direct deployment selection needs neither a modulefile nor an overlay.
  # Resolve the effective architecture (including share) before looking up
  # the package, and retain the selected revision even when it is empty.
  from bits_helpers.reuse_symlinks import (
      select_symlink_package, matching_local_install, stage_reused_package, stage_hook_scripts)
  try:
    _linked = select_symlink_package(
        spec, cfg, args.architecture,
        trusted=(trusted_reuse_index(args, workDir)
                 if getattr(cfg, "symlink_packages_from", None) and cfg.require_signed_reuse
                 else None))
    if _linked:
      _existing = matching_local_install(spec, _linked, workDir, args.architecture)
      if _existing:
        spec["revision"] = _linked["revision"]
        spec["hash"] = _linked["hash"]
        spec["cachedTarball"] = ""
        spec.setdefault("deps_hash", "")
        package_info("%s: Already installed at %s (%s)", package_label(spec), _existing,
                     _linked["hash"][:12])
        if getattr(args, "manifest", None) is not None:
          _record_package(args, spec, "already_installed", workDir)
        return True
      _runtime_work = workDir
      if args.docker:
        _runtime_work = workDir if args.containerUseWorkDir else "/container/bits/sw"
      _local_reuse = stage_reused_package(
          spec, _linked["install_base"], workDir, args.architecture,
          runtime_work_dir=_runtime_work, source_path=_linked["source"],
          stage_hooks=stage_hook_scripts(spec, getattr(args, "configDir", "")))
      spec["revision"] = _linked["revision"]
      spec["hash"] = _linked["hash"]
      spec["reuse_symlinked"] = True
      spec["symlink_source"] = _linked["source"]
      spec["symlink_policy"] = cfg.symlink_policy
      spec["cachedTarball"] = ""
      spec.setdefault("deps_hash", "")
      package_info("%s: Linked from %s (%s policy) to %s", package_label(spec),
                   _linked["source"], cfg.symlink_policy, _local_reuse)
      if getattr(args, "manifest", None) is not None:
        _record_package(args, spec, "already_installed", workDir)
      return True
  except (OSError, ValueError) as exc:
    dieOnError(True, "Cannot symlink package %s: %s" % (p, exc))
  return False


def reuse_from_overlay(spec, cfg, args, workDir):
  """Take the package as a module of the deployment overlay when the reuse
  policy allows it. True when that settled it."""
  # 4b: select reused packages from the module overlay. Consumers source init.sh
  # from the deployment. Local symlink staging is selected independently by
  # --symlink-packages-from above.
  # Both paths skip building/unpacking. Strict = same remote hash (publishable);
  # relaxed = any version in the one-release overlay. defaults-*, --build-local
  # and development packages are never grafted.
  if (cfg.reuse_overlay and not spec["is_devel_pkg"]
      and not spec["package"].startswith("defaults-")):
    _bl_raw = cfg.build_local or []
    if isinstance(_bl_raw, str):
      _bl_raw = _bl_raw.split(",")
    _bl = set(x for x in _bl_raw if x)
    _relaxed = cfg.reuse_policy == "relaxed"
    _want = None if _relaxed else spec.get("remote_revision_hash")
    # In strict mode a missing hash must NOT fall through to match-any.
    if spec["package"] not in _bl and (_relaxed or _want):
      from bits_helpers.cvmfs_import import overlay_reuse_module
      # want_version guards against reusing a DIFFERENT version than the recipe
      # asks for (relaxed used to graft any deployed version by name alone).
      _mid = overlay_reuse_module(cfg.reuse_overlay, spec["package"],
                                  want_hash=_want, want_version=spec.get("version"))
      if _mid:
        # Adopt a consistent identity for the manifest, then skip the build.
        spec["reuse_module_id"] = _mid
        _verrev = _mid.split("/", 1)[1]
        spec["revision"] = (_verrev[len(spec["version"]) + 1:]
                            if _verrev.startswith(spec["version"] + "-") else _verrev)
        spec["hash"] = spec.get("remote_revision_hash") or spec.get("hash", "")
        spec["cachedTarball"] = ""
        spec.setdefault("deps_hash", "")
        package_info("%s: Reusing CVMFS overlay module %s (not built)", package_label(spec), _mid)
        if getattr(args, "manifest", None) is not None:
          _record_package(args, spec, "already_installed", workDir)
        return True
  return False


def link_devel_builds(spec, args, workDir, buildWorkDir, develPrefix):
  """Read the hash of the last successful build and, for a development
  package, point the latest links at this build."""
  buildRoot = join(buildWorkDir, "BUILD", spec["hash"])

  spec["old_devel_hash"] = readHashFile(join(
    buildRoot, spec["package"], ".build_succeeded"))

  # Recreate symlinks to this development package builds.
  if spec["is_devel_pkg"]:
    debug("Creating symlinks to builds of devel package %s", spec["package"])
    # Ignore errors here, because the path we're linking to might not exist
    # (if this is the first run through the loop). On the second run
    # through, the path should have been created by the build process.
    call_ignoring_oserrors(symlink, spec["hash"], join(buildWorkDir, "BUILD", spec["package"] + "-latest"))
    if develPrefix:
      call_ignoring_oserrors(symlink, spec["hash"], join(buildWorkDir, "BUILD", spec["package"] + "-latest-" + develPrefix))
    # Last package built gets a "latest" mark.
    call_ignoring_oserrors(symlink, ver_rev(spec),
                           join(dirname(_pkg_install_path(workDir, effective_arch(spec, args.architecture), spec)), "latest"))
    # Latest package built for a given devel prefix gets a "latest-<family>" mark.
    if spec["build_family"]:
      call_ignoring_oserrors(symlink, ver_rev(spec),
                             join(dirname(_pkg_install_path(workDir, effective_arch(spec, args.architecture), spec)),
                                  "latest-" + spec["build_family"]))


def devel_package_unchanged(spec, args, workDir):
  """True when a development package has the sources and dependencies of its
  last successful build and its install directory is there."""
  # Check if this development package needs to be rebuilt.
  if spec["is_devel_pkg"]:
    debug("Checking if devel package %s needs rebuild", spec["package"])
    # The source is unchanged only if devel_hash+deps_hash still matches the
    # sentinel.  But the install directory is named after ver_rev(spec), and
    # the *revision* can change without a source change (e.g. the dependency
    # hash shifted, so a new localN was assigned in the revision scan above).
    # When that happens the new revision's directory was never populated, yet
    # every consumer's init.sh sources this dependency at the new ver_rev --
    # so skipping the rebuild would leave them pointing at a missing
    # .../<pkg>/<ver_rev>/etc/profile.d/init.sh.  Only skip when that
    # directory actually exists.
    devel_install_dir = _pkg_install_path(
      workDir, effective_arch(spec, args.architecture), spec)
    if spec["devel_hash"]+spec["deps_hash"] == spec["old_devel_hash"] \
       and os.path.isdir(devel_install_dir):
      package_info("%s: Development package does not need rebuild", package_label(spec))
      return True
    if spec["devel_hash"]+spec["deps_hash"] == spec["old_devel_hash"]:
      debug("Devel package %s source unchanged but install dir %s is missing "
            "(revision changed to %s); rebuilding to populate it.",
            spec["package"], devel_install_dir, ver_rev(spec))
  return False


def use_installed_or_clear(spec, args, workDir, buildWorkDir, syncHelper):
  """True when the package is installed with the selected hash. Otherwise
  whatever is in its install directory is removed."""
  # Now that we have all the information about the package we want to build, let's
  # check if it wasn't built / unpacked already.
  hashPath = _pkg_install_path(workDir, effective_arch(spec, args.architecture), spec)
  own_install_dir(workDir, hashPath)     # removed below: never another's
  hashFile = hashPath + "/.build-hash"
  # If the folder is a symlink that resolves to an existing directory,
  # we consider it to be on CVMFS and take the hash for good.
  # We must also check os.path.isdir() (which follows symlinks) so that
  # dangling symlinks — e.g. created by a previous interrupted run that
  # wrote fetch_symlinks() entries before the actual tarball existed —
  # are NOT mistaken for a successfully installed package.
  # Development packages have their own rebuild-detection logic above.
  # spec["hash"] is only useful here for regular packages.
  if handle_already_installed(spec, args, workDir, buildWorkDir, syncHelper, hashPath):
    return True

  if os.path.islink(hashPath) and os.path.isdir(hashPath):
    fileHash = spec["hash"]
  else:
    fileHash = readHashFile(hashFile)
  if fileHash != "0":
    debug("Mismatch between local area (%s) and the one which I should build (%s). Redoing.",
          fileHash, spec["hash"])
  # shutil.rmtree under Python 2 fails when hashFile is unicode and the
  # directory contains files with non-ASCII names, e.g. Golang/Boost.
  shutil.rmtree(dirname(hashFile).encode("utf-8"), True)
  return False


def fetch_cached_tarball(spec, args, syncHelper, tar_hash_dir, _prefetch_executor):
  """Ask the store for the package's tarball and set spec["cachedTarball"] to the
  one to use, or "". Returns the tarballs that were here before the fetch (none
  when the directory was pruned meanwhile)."""
  # Mutual exclusion with the prefetch pool: while we hold its sentinel it
  # downloads nothing here; if it holds it, we wait for its download to end.
  # (Which tarballs the gate exempts no longer depends on it: packed_ledger.)
  _hold_sentinel = False
  if _prefetch_executor is not None:   # a prefetch pool actually started
    from bits_helpers.download import (
        _acquire_download as _acq, _sentinel_is_stale as _stale,
        _sentinel_path as _spath, _wait_for_sentinel as _wfs)
    # The sentinel lives NEXT TO the hash dir; make sure its parent exists
    # before trying to create it (fresh work dirs).
    os.makedirs(dirname(tar_hash_dir), exist_ok=True)
    while not _acq(tar_hash_dir):
      _wfs(tar_hash_dir)
      _s = _spath(tar_hash_dir)
      if os.path.exists(_s):
        if _stale(_s):
          try:
            os.unlink(_s)
          except OSError:
            pass
        else:
          break                     # live owner past timeout: go on, the gate still checks
    else:
      _hold_sentinel = True
  try:
    _on_disk = set(glob(os.path.join(tar_hash_dir, "*gz")))   # before the fetch
    if not spec.get("store_tarball_refused"):   # refused once this run: built instead
      syncHelper.fetch_tarball(spec)
    tarballs = [t for t in glob(os.path.join(tar_hash_dir, "*gz"))
                if os.path.isfile(t)]  # skip dangling symlinks
  finally:
    if _hold_sentinel:
      try:
        os.unlink(os.path.join(tar_hash_dir + ".downloading"))
      except OSError:
        pass
  spec["cachedTarball"] = _select_cached_tarball(
    tarballs, spec, effective_arch(spec, args.architecture))
  if spec["cachedTarball"]:
    try:
      os.utime(tar_hash_dir)        # in use: bits prune keeps one touched within a day
    except OSError:                 # pruned this moment: from the store again (and its gate)
      _on_disk = set()
      syncHelper.fetch_tarball(spec)
      tarballs = [t for t in glob(os.path.join(tar_hash_dir, "*gz")) if os.path.isfile(t)]
      spec["cachedTarball"] = _select_cached_tarball(
        tarballs, spec, effective_arch(spec, args.architecture))
  debug("Found tarball in %s" % spec["cachedTarball"]
        if spec["cachedTarball"] else "No cache tarballs found")
  return _on_disk


def gate_tarball_by_signature(spec, args, cfg, workDir, syncHelper, tar_hash_dir, _on_disk):
  """With signed reuse required, keep spec["cachedTarball"] only if it was packed
  here or a verified signed manifest vouches for it; otherwise the package is
  built. Always notes in the spec whether the tarball was packed here earlier."""
  # Trusted-reuse gate (--require-signed-reuse): a tarball not packed here, as it
  # is now (packed_ledger), is reused only if a verified signed manifest vouches
  # for it (hash AND sha256). Otherwise it is quarantined and the package built.
  spec.pop("_tarball_vouched", None)   # packed here or certified: its listing is skipped
  spec.pop("_checked_tarball", None)
  # an earlier run's on this host, as an installed tree is (the manifest says so)
  spec["_packed_earlier"] = bool(spec["cachedTarball"] and not cfg.require_signed_reuse
                                 and packed_ledger.packed_here(workDir, spec["cachedTarball"]))
  for _attempt in (1, 2):
    _tarball = spec["cachedTarball"]
    if not (_tarball and cfg.require_signed_reuse):
      break
    if packed_ledger.packed_here(workDir, _tarball):
      spec["_tarball_vouched"] = spec["_packed_earlier"] = True
      break
    _idx = trusted_reuse_index(args, workDir)
    _key = (effective_arch(spec, args.architecture), spec["hash"])
    # a restricted build: vouched for by bits-store's signature, checked on download
    _sha, _by = _idx.get(_key), None
    if _sha is None:                # vouched for by its upload's signature: whose upload
      _sha = syncHelper.verified_private(*_key)
      _by = _sha and (syncHelper.writer_of(*_key) or "unknown")
    if _sha is None:
      warning("Trusted reuse: %s@%s not vouched for by the signed manifest; "
              "discarding the tarball and rebuilding.",
              spec["package"], spec["hash"])
      spec["cachedTarball"] = ""
      spec["reuse_note"] = "store tarball not certified"
    else:
      _actual = compute_checksum_file(_tarball)
      if _actual != _sha:
        # A mismatched remote tarball is never reused, but that is not fatal:
        # discard it and rebuild locally (same self-healing path as an
        # unvouched hash). Warn loudly so the store inconsistency is visible.
        warning("Trusted reuse: tarball %s does not match the signed "
                "manifest (expected %s, got %s); discarding and rebuilding.",
                os.path.basename(_tarball), _sha, _actual)
        spec["cachedTarball"] = ""
        spec["reuse_note"] = "store tarball differs from the certified one"
      else:
        debug("Trusted reuse: %s@%s verified against signed manifest",
              spec["package"], spec["hash"])
        spec.pop("reuse_note", None)
        spec["_tarball_vouched"] = True
        spec["_checked_tarball"] = (_file_id(_tarball), _actual)   # for the manifest
        if _by:
          spec["store_tarball_by"] = _by
        break
    if not _idx:                    # the manifests vouch for nothing (offline?): left in place
      break
    try:                            # kept aside, never unpacked
      info("Trusted reuse: %s moved to %s", os.path.basename(_tarball),
           packed_ledger.quarantine(workDir, _tarball))
    except OSError as exc:
      warning("Trusted reuse: could not move %s aside (%s)", _tarball, exc)
      spec["store_tarball_refused"] = True
      break
    if _tarball not in _on_disk or _attempt == 2:
      spec["store_tarball_refused"] = True   # the store's this run: built, not fetched again
      break
    # On disk before the fetch, which then kept it: the store's copy is asked for once.
    syncHelper.fetch_tarball(spec)
    spec["cachedTarball"] = _select_cached_tarball(
      [t for t in glob(os.path.join(tar_hash_dir, "*gz")) if os.path.isfile(t)],
      spec, effective_arch(spec, args.architecture))


def fall_back_to_local_hash(spec, args, workDir, buildWorkDir, syncHelper):
  """When the remote identity found nothing to reuse and the policy allows it,
  switch the package to its local hash. True when it is installed with that."""
  # A hash-policy package first looks up the remote identity, so read-only
  # builds can reuse CI artifacts. Only after that lookup misses do we switch
  # the label and store path to the local identity for this build.
  from bits_helpers.hashing import apply_local_hash_fallback
  remote_eff = effective_arch(spec, args.architecture)
  remote_link = os.path.join(
      workDir, resolve_links_path(remote_eff, spec["package"]),
      tarball_name(spec, remote_eff))
  remote_hash = spec["hash"]
  if apply_local_hash_fallback(
      spec, getattr(syncHelper, "writeStore", ""), spec["cachedTarball"]):
    if spec["hash"] != remote_hash:
      call_ignoring_oserrors(unlink, remote_link)
    create_version_link(spec, args.architecture, workDir)
    local_hash_dir = os.path.join(
        workDir, resolve_store_path(effective_arch(spec, args.architecture), spec["hash"]))
    local_tarballs = [t for t in glob(os.path.join(local_hash_dir, "*gz"))
                      if os.path.isfile(t)]
    spec["cachedTarball"] = _select_cached_tarball(
        local_tarballs, spec, effective_arch(spec, args.architecture))

    local_hash_path = _pkg_install_path(
        workDir, effective_arch(spec, args.architecture), spec)
    buildRoot = join(buildWorkDir, "BUILD", spec["hash"])
    if handle_already_installed(spec, args, workDir, buildWorkDir, syncHelper, local_hash_path):
      return True
    own_install_dir(workDir, local_hash_path)
    shutil.rmtree(local_hash_path.encode("utf-8"), True)
  return False


def find_reusable_tarball(spec, args, cfg, workDir, syncHelper, buildWorkDir, _prefetch_executor):
  """Set spec["cachedTarball"] to a tarball that may be unpacked instead of
  building, or to "". True when the package turned out to be installed already."""
  tar_hash_dir = os.path.join(workDir, resolve_store_path(effective_arch(spec, args.architecture), spec["hash"]))
  debug("Looking for cached tarball in %s", tar_hash_dir)
  spec["cachedTarball"] = ""
  # Virtual packages (provides_repository, defaults-release) are never in the
  # store: skip the fetch/select/trusted-reuse scan entirely and build locally.
  if not spec["is_devel_pkg"] and not is_virtual_package(spec):
    _on_disk = fetch_cached_tarball(spec, args, syncHelper, tar_hash_dir, _prefetch_executor)
    # Verify the recalled tarball against the local integrity ledger.
    # Only active when --store-integrity is set (or store_integrity = true
    # in bits.rc); off by default for backward compatibility.
    if spec["cachedTarball"] and cfg.store_integrity:
      from bits_helpers.store_integrity import verify_tarball_checksum
      verify_tarball_checksum(spec, workDir, args.architecture, spec["cachedTarball"])
    gate_tarball_by_signature(spec, args, cfg, workDir, syncHelper, tar_hash_dir, _on_disk)

    if fall_back_to_local_hash(spec, args, workDir, buildWorkDir, syncHelper):
      return True
  return False


def requeue_skipped_dependencies(p, spec, specs, args, workDir, syncHelper, ctx):
  """A package planned as reused has to be built after all: put what it needs to
  build, and then itself, back at the front of the build order (true when it did).
  A tarball the store turned out not to have is forgotten in the store cache."""
  # Planned as reused but built after all (e.g. its tarball failed the signed
  # manifest check): the build-only dependencies the plan skipped for it come
  # back first, then this package again. Its remote tarballs stay gated.
  _back = []
  if ctx.skipped and not spec["cachedTarball"] and ctx.planned.get(p) in _plan.REUSED:
    _want = _plan.needed(ctx.full_order, specs, ctx.planned, [p], build_targets={p})
    _back = [d for d in ctx.full_order if d in ctx.skipped and d in _want]
  if ctx.planned.get(p) == _plan.REMOTE and not spec["cachedTarball"]:
    try:                     # not in the store after all: asked for again next time
      from bits_helpers.store_cache import StoreCache, store_id
      _kept = StoreCache(workDir, store_id(syncHelper))
      _kept.forget(effective_arch(spec, args.architecture), spec.get("remote_hashes") or ())
      _kept.save()
    except Exception as exc:          # pylint: disable=broad-except
      debug("could not update the store cache: %s", exc)
  if _back:
    warning("%s is built after all: fetching or building first what it needs to build: %s",
            p, ", ".join(_back))
    ctx.skipped.difference_update(_back)
    for d in _back:                          # their own loop pass decides afresh
      for k in ("hash", "revision", "not_needed"):
        specs[d].pop(k, None)
    ctx.build_order[0:0] = _back + [p]
    return True
  return False


def build_one_package(p, ctx):
  """Process one package from the build order: hash, resolve reuse, set up
  the build command, and register its scheduler download/build tasks. A bare
  return skips the package (the former loop-level continue)."""
  args = ctx.args
  cfg = ctx.cfg
  specs = ctx.specs
  workDir = ctx.workDir
  syncHelper = ctx.syncHelper
  scheduler = ctx.scheduler
  mainPackage = ctx.mainPackage
  raw_architecture = ctx.raw_architecture
  develPackageBranch = ctx.develPackageBranch
  defaultsMeta = ctx.defaultsMeta
  buildTargets = ctx.buildTargets
  _prefetch_executor = ctx.prefetch_executor
  _cmake_prefix_env = ctx.cmake_prefix_env
  specs_for_checksum_phase = ctx.specs_for_checksum_phase
  monitoredDirs = ctx.monitoredDirs

  spec = specs[p]
  debug("%s: Preparing (checking installed packages and cache)", package_label(spec))
  log_current_package(p, mainPackage, specs, getattr(args, "develPrefix", None))

  compute_package_hashes(p, spec, specs, args, raw_architecture)

  if reuse_from_symlinks(p, spec, cfg, args, workDir):
    return

  if reuse_from_overlay(spec, cfg, args, workDir):
    return

  warn_shared_with_arch_deps(spec, specs)

  if spec["is_devel_pkg"] and getattr(syncHelper, "writeStore", None):
    warning("Disabling remote write store from now since %s is a development package.", spec["package"])
    syncHelper.writeStore = ""

  # Since we can execute this multiple times for a given package, in order to
  # ensure consistency, we need to reset things and make them pristine.
  spec.pop("revision", None)

  debug("Updating from tarballs")
  # If we arrived here it really means we have a tarball which was created
  # using the same recipe. We will use it as a cache for the build. This means
  # that while we will still perform the build process, rather than
  # executing the build itself we will:
  #
  # - Unpack it in a temporary place.
  # - Invoke the relocation specifying the correct work_dir and the
  #   correct path which should have been used.
  # - Move the version directory to its final destination, including the
  #   correct revision.
  # - Repack it and put it in the store with the
  #
  # this will result in a new package which has the same binary contents of
  # the old one but where the relocation will work for the new dictory. Here
  # we simply store the fact that we can reuse the contents of cachedTarball.
  # Not for a package the plan found installed: the revision scan below skips
  # dangling links, so one naming a tarball that is not here changes nothing.
  # Querying the store per package delayed a full pool's first build by ~90 s.
  # On the s3cmd and rsync backends it also stops a --delete of the links dir.
  if ctx.planned.get(p) != _plan.INSTALLED:
    syncHelper.fetch_symlinks(spec)

  develPrefix = pick_revision(p, spec, args, workDir, syncHelper, mainPackage, develPackageBranch)

  # Hash-only store: rebuild this package's local version link from the graph now that
  # its revision and hash are final. The version link
  # (TARS/<eff>/<pkg>/<pkg>-<verrev>.<eff>.tar.gz -> the content-addressed
  # store) used to come from the S3 version-link object — written by the upload
  # for freshly-built packages, fetched by fetch_symlinks for reused ones. With
  # the store keeping only hash-keyed tarballs (Phase 2d) it is reconstructed
  # locally instead, so the single local artefact the CVMFS publish step reads
  # is present for BOTH built and reused packages.
  #
  # Done for every package: a *reused*
  # package would otherwise get no local link now that the S3 version link is
  # gone (upload is hash-only and fetch_symlinks finds nothing). Recreating it
  # here is idempotent for the built case (same symlink, same target).
  # Best-effort: never abort the build over a link (a genuine miss surfaces as a
  # publish skip, exactly as a system-provided package does).
  try:
    create_version_link(spec, args.architecture, workDir)
  except Exception as exc:
    debug("Could not reconstruct version link for %s: %s", spec["package"], exc)

  # We do not use the override for devel packages, because we
  # want to avoid having to rebuild things when the /tmp gets cleaned.
  buildWorkDir = ctx.build_work_dir = build_work_dir(spec, args)

  link_devel_builds(spec, args, workDir, buildWorkDir, develPrefix)

  if devel_package_unchanged(spec, args, workDir):
    return

  if use_installed_or_clear(spec, args, workDir, buildWorkDir, syncHelper):
    return

  if find_reusable_tarball(spec, args, cfg, workDir, syncHelper, buildWorkDir, _prefetch_executor):
    return

  if requeue_skipped_dependencies(p, spec, specs, args, workDir, syncHelper, ctx):
    return

  # Why this package is built here (the end-of-build reuse summary says).
  if not spec["cachedTarball"] and not spec.get("reuse_note"):
    spec["reuse_note"] = _rebuild_reason(spec, syncHelper)

  cachedTarball, container_workDir, effective_checksum_mode, scriptDir, _reuse_relocations_file = \
      prepare_build_script(p, spec, specs, args, cfg, defaultsMeta, syncHelper, workDir,
                           raw_architecture, develPrefix, _cmake_prefix_env, monitoredDirs,
                           specs_for_checksum_phase)

  buildEnvironment, bits_dir, _cli_names, _pkg_env = package_environment(
      spec, specs, args, cfg, syncHelper, mainPackage, raw_architecture, develPrefix,
      cachedTarball, _reuse_relocations_file)

  build_command = package_build_command(spec, specs, args, cfg, buildEnvironment, _pkg_env,
                                        _cli_names, bits_dir, container_workDir, scriptDir)

  schedule_package_build(p, spec, specs, args, cfg, scheduler, syncHelper, workDir, raw_architecture,
                         buildTargets, build_command, cachedTarball, scriptDir, effective_checksum_mode)


def enter_target(package, spec, build_family):
  """The module to enter: the version just built, else the family's latest alias."""
  if spec is not None:
    return "%s/%s" % (package, ver_rev(spec))
  return "%s/latest-%s" % (package, build_family)


def latest_alias_note(package, spec, build_family):
  """A note naming the family's latest alias, when the hint names the version built."""
  if spec is None or not build_family:
    return ""
  return "\n\n(%s/latest-%s enters the newest build of this family.)" % (package, build_family)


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


def import_reuse_overlay(args, _cvmfs, workDir):
  """Import the modules of the deployment at args.reuseFrom into the work directory and
  set args.reuseOverlay, reuseBuildId and reuseCvmfsBase (None when nothing is reused or
  the release is not closed). Also checks --symlink-packages-from."""
  # Build the local, re-anchored overlay from the deployment named by
  # --reuse-from, so reused deps can be set up via modules. The install base (the
  # deployment's Packages root) comes from the layout — available for
  # --reuse-from cvmfs. Dormant until packages are marked reused (next step): the
  # overlay is produced and its path threaded to generate_initdotsh, but nothing
  # is grafted yet, so the build is unchanged.
  args.reuseOverlay = None
  args.reuseBuildId = None
  args.reuseCvmfsBase = None
  if getattr(args, "symlinkPackagesFrom", None):
    args.symlinkPackagesFrom = os.path.abspath(os.path.expanduser(args.symlinkPackagesFrom))
    dieOnError(not os.path.isdir(args.symlinkPackagesFrom),
               "--symlink-packages-from is not a directory: %s" %
               args.symlinkPackagesFrom)
    info("Symlink packages: %s (%s policy)", args.symlinkPackagesFrom,
         getattr(args, "symlinkPolicy", "strict"))
  if args.reuseFrom:
    info("Reuse-from modules: %s", args.reuseFrom)
    _install_base = _cvmfs.get("install_path") if _cvmfs else None
    if not _install_base and "Modules/modulefiles" in args.reuseFrom:
      # Explicit --reuse-from path, no layout: derive the Packages root by the
      # deployment convention (the same Modules/modulefiles<->Packages map the
      # BASE module uses).
      _install_base = args.reuseFrom.replace("Modules/modulefiles", "Packages")
    dieOnError(not _install_base,
               "--reuse-from needs the deployment's Packages root; declare "
               "install_dir / cvmfs_dir in the defaults system: layout, or point "
               "--reuse-from at a .../Modules/modulefiles tree.")
    from bits_helpers.cvmfs_import import import_trusted_release
    _res = import_trusted_release(args.reuseFrom, _install_base, args.architecture,
                                  os.path.join(workDir, "MODULES"))
    if _res.get("build_id"):
      args.reuseOverlay = _res["overlay_path"]   # host path, for reading
      args.reuseBuildId = _res["build_id"]
      args.reuseCvmfsBase = _install_base         # CVMFS Packages base for init.sh
      info("Reuse overlay: %d module(s) -> %s",
           len(_res["written"]), args.reuseOverlay)
    else:
      warning("Reuse overlay: release under %s is not closed (missing: %s); "
              "no modules imported.", args.reuseFrom,
              ", ".join(_res.get("dangling", [])))


def open_stores(args):
  """The sync helper for the stores of *args*, without the read-only ones that cannot be
  reached. When none is left, args.remoteStore is emptied, and with it a trust manifest
  that had been taken from that store."""
  # syncHelper is constructed after defaults loading so that it receives the
  # (potentially combined) architecture string.
  syncHelper = remote_from_url(args.remoteStore, args.writeStore, args.architecture,
                               args.workDir, getattr(args, "insecure", False),
                               s3_endpoint=getattr(args, "s3Endpoint", None),
                               s3_access_key=getattr(args, "s3AccessKey", None),
                               s3_secret_key=getattr(args, "s3SecretKey", None),
                               s3_region=getattr(args, "s3Region", None),
                               s3_addressing_style=getattr(args, "s3AddressingStyle", None))
  # Read-only stores that cannot be reached (an offline laptop): build without them
  # rather than retry every request. With a write store nothing changes.
  from bits_helpers.sync import drop_unreachable, NoRemoteSync
  syncHelper, _down = drop_unreachable(syncHelper, getattr(args, "insecure", False))
  for _url, _why in _down:
    warning("The store %s cannot be reached (%s): building without it "
            "(--no-remote-store does so without trying).", _url, _why)
  if _down and isinstance(syncHelper, NoRemoteSync):
    args.remoteStore = ""
    if getattr(args, "_trustFromStore", False):
      args.trustManifest = None            # derived from that store: nothing to verify
  return syncHelper


def run_checksum_phase(args, defaultsMeta, specs_for_checksum_phase, workDir, raw_architecture):
  """After the build: print or write the source checksums of the packages in
  *specs_for_checksum_phase*, when the run asks for either."""
  # ── Post-build checksum phase ──────────────────────────────────────────────
  # Runs after all packages have been built (or confirmed up-to-date) so that
  # output is consolidated and so that already-cached packages are covered.
  # warn/enforce remain in checkout_sources (pre-build security gate);
  # only print/write are handled here.
  #
  # The mode is resolved from the global config (CLI flags + defaults profile),
  # not from the per-spec effective_checksum_mode of the last loop iteration.
  _global_mode = checksum_enforcement_mode({}, args, defaultsMeta)
  _do_print = (_global_mode == "print")
  _do_write = write_checksums_enabled(args, defaultsMeta)
  if (_do_print or _do_write) and specs_for_checksum_phase:
    _run_post_build_checksum_phase(specs_for_checksum_phase, workDir,
                                   do_print=_do_print, do_write=_do_write,
                                   architecture=raw_architecture)



def report_build_done(args, specs, mainPackage, mainBuildFamily, raw_architecture, buildWorkDir,
                      untrackedFilesDirectories):
  """Say that the build of *mainPackage* is done: where it is installed and how to enter
  it, the build directories of development packages, and the directories whose untracked
  files caused rebuilds."""
  if not args.onlyDeps:
      # Resolve the main package's install root (sw/<arch>/<pkg>/<ver-rev>) so
      # the success summary points at the package directory, not just the arch
      # root -- mirroring the Install Root shown on failure.
      _install_root_line = ""
      _main_spec = specs.get(mainPackage)
      if _main_spec is not None:
        try:
          _install_root_line = "\nThe %s install root is:\n\n  %s\n" % (
            mainPackage,
            abspath(_pkg_install_path(args.workDir,
                                      effective_arch(_main_spec, args.architecture),
                                      _main_spec)))
        except Exception:  # pylint: disable=broad-except
          _install_root_line = ""
      # When --defaults qualified the architecture (qualify_arch), the install
      # tree lives under the combined arch string, but `bits enter` auto-detects
      # only the raw base arch -- so the suggested command must pass -a
      # explicitly, otherwise it would look in the wrong sw/<arch>.
      if args.architecture != raw_architecture:
        _arch_flag = "-a %s " % args.architecture
        _chain = "::".join(d for d in args.defaults if d != "release")
        _arch_note = (
            "\n\n(This build used the defaults-qualified architecture "
            f"`{args.architecture}'; pass it with -a as above, or record the platform "
            f"and defaults with `bits use --architecture {raw_architecture} --defaults {_chain}'.)")
      else:
        _arch_flag, _arch_note = "", ""
      # A --docker build targets the container's OS: prefer_system deps
      # (libxml2, ...) come from there, so `enter` must run inside a matching
      # container, not the host. Point at the enter command shown above.
      if getattr(args, "docker", False):
        _container_note = (
            "\n\nBuilt with --docker: run the `enter` command above inside a "
            "matching container, not on the host (prefer_system deps such as "
            "libxml2 come from the container's OS).")
      else:
        _container_note = ""
      banner(f"Build of {mainPackage} successfully completed on `{socket.gethostname()}'.\n"
             "Your software installation is at:"
             f"\n\n  {abspath(join(args.workDir, args.architecture))}\n"
             f"{_install_root_line}\n"
             "You can use this package by loading the environment:"
             f"\n\n  bits {_arch_flag}enter {enter_target(mainPackage, _main_spec, mainBuildFamily)}"
             f"{latest_alias_note(mainPackage, _main_spec, mainBuildFamily)}"
             f"{_arch_note}{_container_note}",
             )
  else:
      banner("Successfully built dependencies for package %s on `%s'.\n",
             mainPackage, socket.gethostname()
            )
  for spec in specs.values():
    if spec["is_devel_pkg"]:
      banner("Build directory for devel package %s:\n%s/BUILD/%s-latest%s/%s",
             spec["package"], abspath(buildWorkDir), spec["package"],
             ("-" + args.develPrefix) if "develPrefix" in args else "",
             spec["package"])
  if untrackedFilesDirectories:
    banner("Untracked files in the following directories resulted in a rebuild of "
           "the associated package and its dependencies:\n%s\n\nPlease commit or remove them to avoid useless rebuilds.", "\n".join(untrackedFilesDirectories))



def finish_manifest(args, cfg, defaultsMeta, specs, mainPackage, _mon_url, _mon_on):
  """Complete the build manifest, report what was reused, sign the manifest when asked,
  and send the reuse beacon when one is configured."""
  # Finalise the build manifest.
  if getattr(args, "manifest", None) is not None:
    args.manifest.complete()
    banner("Build manifest written to:\n  %s", args.manifest.path)
    _report_reuse(args, mainPackage, _mon_url if _mon_on else None,
                  lambda: cfg.monitor_instance or system_option(defaultsMeta, "monitor_instance", None))
    if getattr(args, "signManifest", None):
      from bits_helpers import trust
      sig = trust.sign_manifest(args.manifest.path, args.signManifest)
      banner("Signed build manifest for trusted reuse:\n  %s", sig)

  # Best-effort reuse beacon: report which shared hashes this build consumed.
  # Fire-and-forget in a daemon thread — never blocks or fails the build.
  _beaconUrl = cfg.reuse_beacon or os.environ.get("BITS_REUSE_BEACON")
  _reused = getattr(args, "_reusedHashes", None)
  if _beaconUrl and _reused:
    from bits_helpers.beacon import send_reuse_beacon
    from bits_helpers.provenance import compute_build_id
    send_reuse_beacon(_beaconUrl, compute_build_id(specs, args), sorted(_reused))



def locate_recipes(args, workDir):
  """Make sure args.configDir is a recipes directory: the current directory when it
  holds recipes, else the community's repository fetched through bits-providers; stops
  when there is none. Returns its branch and the branch's stream ("" for neither)."""
  if not exists(args.configDir):
    from bits_helpers.repo_provider import bootstrap_default_config, cwd_is_recipe_dir
    _default_config_dir = os.environ.get("BITS_REPO_DIR", "alidist")

    # Step 1 — CWD detection: if the user is sitting inside a checked-out
    # recipe repository (e.g. they did "git clone …/lhcb.bits && cd lhcb.bits")
    # and did NOT explicitly override --config-dir, use "." so bits picks up the
    # local recipes without any further configuration.
    if args.configDir == _default_config_dir and cwd_is_recipe_dir():
      debug("Recipe files detected in current directory; using '.' as config dir")
      args.configDir = "."

    # Step 2 — Network bootstrap: when still no config dir, fetch bits-providers
    # and follow the community pointer (default.bits.sh or <org>.bits.sh) to
    # clone a recipe repo automatically.
    elif not exists(args.configDir):
      bootstrapped = bootstrap_default_config(args, workDir)
      if bootstrapped:
        args.configDir = bootstrapped

  dieOnError(not exists(args.configDir), no_recipes_hint(args.configDir))

  # A non-zero exit (detached HEAD, or not a git checkout) means no branch: git's
  # error text must never be taken for a branch name.
  _branch_err, value = git(("symbolic-ref", "-q", "HEAD"), directory=args.configDir, check=False)
  branch_basename = re.sub("refs/heads/", "", value) if _branch_err == 0 else ""
  branch_stream = re.sub("-patches$", "", branch_basename)
  # In case the basename and the stream are the same,
  # the stream becomes empty.
  if branch_stream == branch_basename:
    branch_stream = ""
  return branch_basename, branch_stream


def resolve_architecture(args, defaultsMeta):
  """Set args.architecture to the one the defaults qualify it to, and
  args.architecture_own_hash to the one of own-hash packages. Returns the architecture
  as it was given."""
  # When any loaded defaults file sets ``qualify_arch: true`` the install tree
  # is placed under a combined architecture string, e.g. "slc7_x86-64-dev-gcc13"
  # instead of "slc7_x86-64".  This lets multiple defaults combinations coexist
  # in the same work directory.  The original raw architecture is preserved so
  # that it can be passed as $ARCHITECTURE to the build script (where it is
  # used, for example, to detect macOS via ${ARCHITECTURE:0:3}).
  raw_architecture = args.architecture
  args.architecture = compute_combined_arch(defaultsMeta, args.defaults, raw_architecture)
  # own_hash packages (the toolchain) use a build-type-neutral arch so one compiler
  # build serves every build type; identical to args.architecture until a defaults
  # profile marks an append_arch own_hash_neutral (e.g. -opt/-dbg).
  args.architecture_own_hash = compute_own_hash_arch(
      defaultsMeta, args.defaults, raw_architecture)
  for _a in (args.architecture, args.architecture_own_hash):   # a directory name in every path
    check_architecture(_a)
  if args.architecture != raw_architecture:
    debug("qualify_arch active: using combined architecture %s (raw: %s)",
          args.architecture, raw_architecture)
  return raw_architecture


def identify_recipes(args, workDir):
  """Record the commit of the recipes checkout in $BITS_DIST_HASH (stops when it is not
  a checkout) and install the git wrapper. Returns whether the checkout uses Sapling."""
  # If the bits workdir contains a .sl directory (or .git/sl for git repos
  # with Sapling enabled), we use Sapling as SCM. Otherwise, we default to git
  # (without checking for the actual presence of .git). We mustn't check for a
  # .git directory, because some tests use a subdirectory of the bits source
  # tree as the "*.bits" checkout, and that won't have a .git directory.
  config_path = Path(args.configDir)
  has_sapling = (config_path / ".sl").exists() or (config_path / ".git" / "sl").exists()
  if has_sapling and shutil.which("sl"):
    scm = Sapling()
  else:
    scm = Git()
  try:
    checkedOutCommitName = scm.checkedOutCommitName(directory=args.configDir)
  except SCMError:
    # Usually not a recipe repository at all (plain `bits` in an empty dir).
    dieOnError(True, no_recipes_hint(args.configDir)
               if not glob(join(args.configDir, "defaults-*.sh"))
               else "Cannot find SCM directory in %s." % args.configDir)
  os.environ["BITS_DIST_HASH"] = checkedOutCommitName

  debug("Building for architecture %s", args.architecture)
  debug("Number of parallel builds: %d", args.jobs)
  debug("Using bitsBuild from bits@%s recipes in dist@%s",
        __version__ or "unknown", os.environ["BITS_DIST_HASH"])

  install_wrapper_script("git", workDir)
  return has_sapling


def prepare_environment(args, cfg, workDir):
  """The environment handed to the system checks and the container: the recipes
  directory, --environment, and the --brew switch. With --brew on macOS, a Brewfile
  kept from an earlier build is installed first."""
  extra_env = {"BITS_CONFIG_DIR": "/pkgdist.bits" if args.docker else os.path.abspath(args.configDir)}
  extra_env.update(dict([e.partition('=')[::2] for e in args.environment]))
  # --brew lets prefer_system_check scripts run `brew install <formula>` when a
  # Homebrew-sourced system package is missing (macOS dev platform). The checks
  # run unsandboxed during resolution and read this from the environment; the
  # sandboxed build phase only symlinks the (now-present) Homebrew prefix.
  if cfg.brew:
    extra_env["BITS_BREW"] = "1"

  # Reuse a Brewfile recorded by a previous build (or `bits brew`): install it in
  # one shot up front so the per-recipe on-demand `brew install` checks below are
  # no-ops. Best-effort — per-recipe on-demand install remains the fallback.
  if cfg.brew and not args.dryRun and str(args.architecture).startswith("osx"):
    from bits_helpers.brew import default_brewfile_path as _bf_path
    _brewfile = _bf_path(workDir, args.architecture)
    if os.path.isfile(_brewfile):
      info("brew: reusing %s (brew bundle) before resolution", _brewfile)
      try:
        _rc = subprocess.call(["brew", "bundle", "--file", _brewfile])
      except OSError as _e:
        _rc = 0  # brew absent: nothing bundled, per-recipe on-demand is the fallback
        warning("brew: could not run 'brew bundle' (%s); using per-recipe "
                "on-demand install.", _e)
      if _rc != 0:
        warning("brew: 'brew bundle --file %s' exited %d; falling back to "
                "per-recipe on-demand install.", _brewfile, _rc)
  return extra_env


def start_manifest(args, packages, provider_dirs, workDir):
  """Start the build manifest as args.manifest, with the providers in it, and make
  sure what a build recorded is written even when it is aborted."""
  # ── Build manifest initialisation ─────────────────────────────────────────
  # The manifest is always written; it records every package, provider, and
  # checksum so the build can be reproduced later with --from-manifest.
  from bits_helpers.manifest import BuildManifest
  args.manifest = BuildManifest(
    work_dir          = workDir,
    requested_packages= packages,
    architecture      = args.architecture,
    defaults          = args.defaults,
    config_dir        = args.configDir,
    config_commit     = os.environ.get("BITS_DIST_HASH", ""),
    # This build's CVMFS layout: the publish places the whole closure with it.
    cvmfs_templates   = getattr(args, "cvmfsTemplates", None),
    # Use the last (top-level) requested package as the filename identifier.
    # This mirrors how mainPackage = buildOrder[-1] is resolved later; using
    # packages[-1] here avoids having to delay manifest creation until after
    # the full dependency graph has been resolved.
    target            = packages[-1] if packages else "",
  )
  import atexit
  atexit.register(_flush_manifest, args.manifest)   # what an aborted build recorded
  args.manifest.add_providers(provider_dirs)



def announce_build(args, defaultsMeta):
  """Say what is about to be built with what: the container, the host, the release,
  the bits version and branch, the recipes directory and the recipe search path."""
  if args.docker and getattr(args, "dockerImage", None):
    banner("Building in container:\n%s", args.dockerImage)
  # Make the release label and the bits build tool explicit up front — both are
  # otherwise only embedded in the raw argument line. The release is the resolved
  # {release} slot (an explicit "--set release=" wins); it drives the lcg.bits
  # branch override and the CVMFS path, so surfacing it prevents silent
  # mis-targeting from a copy-pasted command.
  _release = (defaultsMeta.get("variables") or {}).get("release")
  banner("Build host: %s", socket.gethostname())
  banner("Release: %s", _release if _release else "<not set>")
  try:
    _bits_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _bits_branch = subprocess.check_output(
        ["git", "-C", _bits_src, "rev-parse", "--abbrev-ref", "HEAD"],
        stderr=subprocess.DEVNULL).decode().strip()
  except Exception:
    _bits_branch = ""
  banner("bits build tool: %s%s (dist@%s)",
         __version__ or "unknown",
         " on branch %s" % _bits_branch if _bits_branch and _bits_branch != "HEAD" else "",
         (os.environ.get("BITS_DIST_HASH") or "?")[:10])
  banner("Configured directory:\n%s", os.path.abspath(args.configDir))
  banner("Package Recipe will be searched in the following order \n%s", os.environ.get("BITS_PATH"))



def start_host_monitor(args, cfg, defaultsMeta):
  """Start the build-host monitor when it is on and has a URL to push to. On: --monitor,
  else the defaults' monitor:, else whenever a URL is configured. Returns the URL and
  whether monitoring is on. Never stops a build."""
  # Opt-in build-host monitor (--monitor / system 'monitor'): a best-effort
  # background sampler of this runner (load / memory / build filesystem / sw
  # size) and the building packages, pushed to --monitor-url. It never blocks
  # or fails the build and is stopped at process exit. Runtime only — no hash
  # impact. Runs for sequential and --builders builds alike.
  _mon_url = (cfg.monitor_url or os.environ.get("METRICS_URL")
              or system_option(defaultsMeta, "monitor_url", None))
  _mon_on = cfg.monitor
  if _mon_on is None:
    _sys_mon = system_option(defaultsMeta, "monitor", None)
    # Default ON when a metrics endpoint is configured (e.g. $METRICS_URL under
    # bits-console) so no CLI flag is needed — a plain `bits build` with
    # METRICS_URL set just works, and an older bits without --monitor is
    # unaffected. Explicit --monitor/--no-monitor or system 'monitor' still win.
    _mon_on = truthy(_sys_mon) if _sys_mon is not None else bool(_mon_url)
  if _mon_on and _mon_url:
    try:
      from bits_helpers import monitor as _bits_monitor
      _bits_monitor.start_monitor(
          url=_mon_url,
          instance=cfg.monitor_instance or system_option(defaultsMeta, "monitor_instance", None),
          interval=float(cfg.monitor_interval or system_option(defaultsMeta, "monitor_interval", 15) or 15),
          disk_interval=float(cfg.monitor_disk_interval or system_option(defaultsMeta, "monitor_disk_interval", 60) or 60),
          sw_dir=abspath(args.workDir))
      import atexit as _atexit
      _atexit.register(_bits_monitor.stop_monitor)
      info("build-host monitor: pushing per-runner metrics to %s", _mon_url)
    except Exception as _mon_err:  # pylint: disable=broad-except
      # Still never fails the build, but must be visible: a silently missing
      # monitor is indistinguishable from an idle host on the dashboard.
      warning("build-host monitor not started: %s: %s",
              type(_mon_err).__name__, _mon_err)
  elif cfg.monitor:   # explicit --monitor only; a system default may expect CI's URL
    warning("build-host monitor requested but no URL (--monitor-url / $METRICS_URL)")
  return _mon_url, _mon_on


def make_scheduler(args, cfg, buildOrder, workDir):
  """The scheduler for a build with more than one builder and something to build, else
  None. With --auto-resources it loads the statistics of an earlier run and turns
  resource monitoring on; with --build-nice it gets a nice ladder and its watchdog."""
  scheduler = None
  if (args.builders > 1) and buildOrder:
    from bits_helpers.scheduler import Scheduler
    from bits_helpers.log import logger

    # --- Self-tuning resource stats (P3) --------------------------------------
    # When building many packages in parallel, hand the scheduler per-package
    # CPU/RAM estimates so its ResourceManager only admits a new build when the
    # machine still has budget — preventing N heavy builds from starting at once
    # and thrashing the node.  We auto-load the stats file a previous run left
    # behind (re-stamped for this machine), and auto-enable monitoring so the
    # current run refreshes it.
    #
    # This measurement-driven gating is OPT-IN (--auto-resources), off by
    # default: without it, concurrency is bounded purely by --builders, which is
    # more predictable.  Explicit --resources / --resource-monitoring still take
    # precedence and work regardless of the flag.
    if cfg.auto_resources:
      if not args.resources:
        from bits_helpers.build_stats import autoload_stats_path
        _auto_stats = autoload_stats_path(workDir, args.architecture)
        if _auto_stats:
          args.resources = _auto_stats
          info("Auto-loaded build resource stats from a previous run: %s", _auto_stats)
      if not args.resourceMonitoring:
        try:
          import psutil  # noqa: F401  (availability probe only)
          args.resourceMonitoring = True
          debug("Enabled resource monitoring (--builders > 1) to record build stats")
        except Exception:  # pylint: disable=broad-except
          debug("psutil unavailable; resource monitoring stays off")

    scheduler = Scheduler(args.builders, logDelegate=logger, buildStats=args.resources,
                          parallelDownloads=max(1, cfg.parallel_downloads),
                          criticalPath=cfg.critical_path_schedule)

    # Collect concise per-package failures during the run so we can write a
    # readable summary at the end (write_failure_summary), instead of leaving the
    # user to scroll the full verbose error dump.
    import threading as _threading
    scheduler.buildFailures = []
    scheduler.buildFailuresLock = _threading.Lock()

    # Optionally stagger concurrent build jobs across OS 'nice' levels so CPU
    # contention degrades gracefully (lead build at nice 0, others niced down).
    # OPT-IN (--build-nice), off by default: the default --builders path does no
    # command wrapping and starts no renice-watchdog thread.
    scheduler.nice_ladder = None
    scheduler.renice_watchdog = None
    if getattr(args, "buildNice", False):
      from bits_helpers.nice_ladder import NiceLadder, ReniceWatchdog
      scheduler.nice_ladder = NiceLadder(args.builders, step=getattr(args, "buildNiceStep", 5))
      info("Build nice-ladder enabled (--build-nice): %d slots, step %d (lead build at nice 0).",
           args.builders, getattr(args, "buildNiceStep", 5))
      # A build backed off by the ladder can become the last straggler and
      # crawl; a watchdog boosts the longest such build back to full speed, one
      # at a time.  Native builds are reniced toward 0; docker builds (each in
      # its own named container) get their cgroup cpu-shares restored via
      # `docker update`.
      _boost_after = getattr(args, "buildNiceBoostAfter", 600)
      if _boost_after:
        scheduler.renice_watchdog = ReniceWatchdog(boost_after=_boost_after, log=info).start()
  return scheduler


def start_prefetch(args, cfg, specs, buildOrder, _states, syncHelper, workDir, raw_architecture):
  """Remove the download claims a killed run left, then start fetching the tarballs
  and sources the plan (*_states*) wants, in the background. Returns the pool and its
  futures: (None, []) when prefetch is off, nothing is wanted or there is no store."""
  # --- Stale sentinel cleanup -------------------------------------------------
  # Before the prefetch pool starts: the claims a killed run left, not a live one's.
  remove_stale_sentinels(workDir)

  # --- Optional prefetch pool -------------------------------------------------
  # Default (-1) means "auto": scale with the number of builders so that, on the
  # serial preparation loop, downloads overlap instead of blocking — capped at 4
  # to avoid hammering the store.  0 explicitly disables prefetch; N>0 forces N.
  _prefetch_workers = cfg.prefetch_workers
  if _prefetch_workers < 0:
    _prefetch_workers = min(max(int(getattr(args, "builders", 1)), 1), 4)
  _prefetch_executor, _prefetch_futures = None, []
  _prefetch_order = prefetch_wanted(buildOrder, _states)
  if _prefetch_workers > 0 and _prefetch_order and not isinstance(syncHelper, NoRemoteSync):
    debug("Starting %d prefetch worker(s)", _prefetch_workers)
    _prefetch_executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=_prefetch_workers,
        thread_name_prefix="bits-prefetch",
    )
    _prefetch_futures = [
        _prefetch_executor.submit(_prefetch_package, specs[_pkg], syncHelper, workDir,
                                  args.architecture, raw_architecture, sources=_src)
        for _pkg, _src in _prefetch_order]
  return _prefetch_executor, _prefetch_futures


def compute_full_requires(specs, buildOrder):
  """Give each spec its full_requires, full_runtime_requires and full_build_requires:
  its own and those of its dependencies. In build order, so a dependency has its own
  before it is read. Build dependencies of runtime dependencies count as build ones."""
  # Now that we have the main package set, we can print out Useful information
  # which we will be able to associate with this build. Also lets make sure each package
  # we need to build can be built with the current default.
  for p in buildOrder:
    spec = specs[p]
    if "source" in spec:
      debug("Commit hash for %s@%s is %s", spec["source"], spec["tag"], spec["commit_hash"])

  # We recursively calculate the full set of requires "full_requires"
  # including build_requires and the subset of them which are needed at
  # runtime "full_runtime_requires". Do this in build order, so that we can
  # rely on each spec's dependencies already having their full_*_requires
  # properties populated.
  for p in buildOrder:
    spec = specs[p]
    for key in ("requires", "runtime_requires", "build_requires"):
      full_key = "full_" + key
      spec[full_key] = set()
      for dep in spec.get(key, ()):
        spec[full_key].add(dep)
        # Runtime deps of build deps should count as build deps.
        spec[full_key] |= specs[dep]["full_requires" if key == "build_requires" else full_key]
    # Propagate build deps of runtime deps, so that they are not added into
    # the generated modulefile by bits-generate-module.
    for dep in spec["runtime_requires"]:
      spec["full_build_requires"] |= specs[dep]["full_build_requires"]
    # If something requires or runtime_requires a package, then it's not a
    # pure build_requires only anymore, so we drop it from the list.
    spec["full_build_requires"] -= spec["full_runtime_requires"]



def record_brewfile(args, cfg, provider_dirs, workDir):
  """On macOS, write the Brewfile of this build's recipes under the work directory.
  The first time, without --brew and outside a dry run, say how to install it and
  exit with status 2: the system packages are not there yet."""
  # Record the macOS Homebrew "system layer" as a local per-arch artifact at
  # <work-dir>/<arch>/Brewfile. Scan recipes (config dir + provider repos), not
  # resolved specs — on osx the homebrew_formula lives on the original recipe and
  # is dropped when prefer_system replaces it. Runs for all plugins and dry runs.
  if str(args.architecture).startswith("osx"):
    from bits_helpers.brew import collect_homebrew, default_brewfile_path, write_brewfile
    _formulae, _taps = collect_homebrew([args.configDir] + list(provider_dirs), args.architecture)
    _brewfile = default_brewfile_path(workDir, args.architecture)
    _brewfile_existed = os.path.isfile(_brewfile)
    write_brewfile(_brewfile, _formulae, _taps, args.architecture)
    info("brew: recorded %d formulae to %s", len(_formulae), _brewfile)
    # First macOS run (no Brewfile, no --brew): system layer not provisioned.
    # Stop with a non-zero exit (CI must not read "built nothing" as success)
    # rather than failing later on a missing Homebrew library. --brew never
    # stops; a later build finds the Brewfile and proceeds.
    if not _brewfile_existed and not cfg.brew and not args.dryRun and _formulae:
      banner("macOS system dependencies are not installed yet.\n\n"
             "Generated the Homebrew manifest for this build (%d formulae):\n"
             "  %s\n\n"
             "Install them, then re-run your build:\n\n"
             "\tbrew bundle --file %s\n\n"
             "Or re-run with --brew to install them on demand during the build.",
             len(_formulae), _brewfile, _brewfile)
      # Exit 2: the one non-zero code bitsBuild does not wrap in a misleading
      # "malformed defaults" message, so the banner above stands on its own.
      sys.exit(2)



def plan_what_to_build(args, cfg, specs, buildOrder, syncHelper, workDir, raw_architecture,
                       _plan_args):
  """Decide where each package comes from and drop from the build order those not
  needed (build-only dependencies of reused packages). Returns the order left, the
  full order, the packages skipped and each package's planned state. When the plan
  cannot be made, every package stays in the order."""
  _full_order, _skipped, _states = list(buildOrder), set(), {}
  try:
    import copy
    _planned = copy.deepcopy(specs)
    _, _plan_states, _need = _plan.decide(
        buildOrder, _planned, args, workDir, syncHelper, raw_architecture, cfg,
        lambda: trusted_reuse_index(args, workDir), title="Build plan", **_plan_args)
    _plan.adopt(specs, _planned, set(buildOrder) - _need)
    _skipped, _states = set(buildOrder) - _need, _plan_states
    buildOrder = [x for x in buildOrder if x in _need]
  except Exception as exc:          # pylint: disable=broad-except
    warning("Could not plan the build (%s): every package is fetched or built.", exc)
  try:
    from bits_helpers.cleanup import touch_sentinel as _touch
    for d in _skipped:     # kept by bits cleanup: an older init.sh may still source them
      if _states.get(d) == _plan.INSTALLED:
        _touch(workDir, effective_arch(specs[d], args.architecture), d, ver_rev(specs[d]),
               family=specs[d].get("pkg_family", ""))
  except OSError as exc:
    debug("Could not mark the installed packages not needed as used: %s", exc)
  # Tell the progress reporter how many packages will be built, so it can post
  # a percentage to the GitLab commit status as each one starts (no-op unless
  # running under gitlab-runner). defaults-release is excluded, as in the plan.
  try:
    from bits_helpers import progress as _progress
    _progress.set_total(len([x for x in buildOrder if x != "defaults-release"])
                        - (1 if args.onlyDeps and len(buildOrder) > 1 else 0))
  except Exception:
    pass
  return buildOrder, _full_order, _skipped, _states


def resolve_packages(args, packages, specs, raw_architecture, overrides, taps, provider_dirs,
                     defaultsMeta, extra_env):
  """Fill *specs* with the recipes of *packages* and all they need, running the system
  checks on the host or in the build container, and read the container's fingerprint
  into args. Stops when the defaults do not fit the packages or a system requirement is
  missing. Returns the packages taken from the system, those that will be built, the
  system requirements found present and what their checks said about them."""
  with DockerRunner(args.dockerImage, args.docker_extra_args, extra_env=extra_env,
                    extra_volumes=[f"{os.path.abspath(args.configDir)}:/pkgdist.bits:ro"] if args.docker else [],
                    platform=getattr(args, "dockerPlatform", None)) as getstatusoutput_docker:
    def performPreferCheckWithTempDir(pkg, cmd):
      with tempfile.TemporaryDirectory(prefix=f"bits_prefer_check_{pkg['package']}_") as temp_dir:
        return getstatusoutput_docker(cmd, cwd=temp_dir)

    _satisfied_reqs = set()   # system_requirement packages found present (SBOM)
    _system_info = {}         # their versions and references, as their checks said
    systemPackages, ownPackages, failed, validDefaults = \
      getPackageList(packages                = packages,
                     specs                   = specs,
                     configDir               = args.configDir,
                     preferSystem            = args.preferSystem,
                     noSystem                = args.noSystem,
                     architecture            = raw_architecture,
                     disable                 = args.disable,
                     force_rebuild           = args.force_rebuild,
                     defaults                = args.defaults,
                     performPreferCheck      = performPreferCheckWithTempDir,
                     performRequirementCheck = performPreferCheckWithTempDir,
                     performValidateDefaults = lambda spec: validateDefaults(spec, args.defaults),
                     overrides               = overrides,
                     taps                    = taps,
                     log                     = debug,
                     provider_dirs          = provider_dirs,
                     defaults_meta           = defaultsMeta,
                     satisfied_requirements  = _satisfied_reqs,
                     system_info             = _system_info)

    # Read the container fingerprint (only present in a bits-containers image), so
    # own_hash packages can fold the build environment — bison/flex/glibc/binutils
    # + base compiler versions, the inputs that pruned system_requirements hide
    # Empty on non-container builds; best-effort inside the runner.
    args.container_fingerprint = ""
    try:
      _fp_rc, _fp_out = getstatusoutput_docker(
        "cat /opt/bits/container-fingerprint.hash 2>/dev/null || true")
      if _fp_rc == 0 and _fp_out.strip():
        args.container_fingerprint = _fp_out.strip()
    except Exception:
      pass

  _bad_defaults, _missing_flavor = incompatibleFlavorDefaults(validDefaults, args.defaults, defaultsMeta)
  dieOnError(bool(_bad_defaults) or _missing_flavor,
             "Specified default `%s' is not compatible with the packages you want to build.\n"
             "Valid defaults:\n\n- %s" % ("::".join(args.defaults), "\n- ".join(sorted(validDefaults or []))))
  dieOnError(failed,
             "The following packages are system requirements and could not be found:\n\n- %s\n\n"
             "Please run:\n\n\tbitsDoctor --defaults %s %s\n\nto get a full diagnosis." %
             ("\n- ".join(sorted(failed)), "::".join(args.defaults), " ".join(args.pkgname)))
  return systemPackages, ownPackages, _satisfied_reqs, _system_info


def prepare_specs(args, cfg, defaultsMeta, specs, systemPackages, ownPackages, _satisfied_reqs,
                  _system_info):
  """Finish the specs once the package list is known: record the system packages in
  the manifest, drop disabled packages from every requires, set auto_patch, and give
  own-hash packages the container fingerprint and their architecture. Says which
  packages come from the system and which are built instead."""
  # Resolve the effective auto-patch flag for every package. Default behaviour is
  # unchanged: patches are applied automatically. A recipe opts out individually
  # with `auto_patch: false` in its header (already in spec via YAML); the global
  # --no-auto-patch CLI flag or `auto_patch: false` in the active defaults force
  # it off for every package. When off, bits still stages the patch files in
  # $SOURCEDIR and exports $PATCH0..$PATCH_COUNT, but the recipe applies them.
  _global_auto_patch = (bool(cfg.auto_patch)
                        and bool(defaultsMeta.get("auto_patch", True)))
  # The system-provided dependencies are about to leave the specs' requires;
  # the manifest keeps them for the SBOM dependency graph.
  if getattr(args, "manifest", None) is not None:
    # prefer_system replacements, plus system_requirement packages found present.
    _sys = set(systemPackages or ()) | _satisfied_reqs
    _edges = {}
    for n, x in specs.items():
      _u = x.get("unfiltered_requires") or {}
      _edges[n] = ([r for r in _u.get("runtime") or [] if r in _sys],
                   [r for r in _u.get("build") or [] if r in _sys])
    args.manifest.set_system_packages(_sys, _edges,
                                      {n: i for n, i in _system_info.items() if n in _sys})
  for x in specs.values():
    x["requires"] = [r for r in x["requires"] if r not in args.disable]
    x["build_requires"] = [r for r in x["build_requires"] if r not in args.disable]
    x["runtime_requires"] = [r for r in x["runtime_requires"] if r not in args.disable]
    x["auto_patch"] = _global_auto_patch and bool(x.get("auto_patch", True))

  # own_hash packages fold the container fingerprint into their identity so the
  # build environment they build the compiler with is captured.
  # Fail loud rather than fold "none" if a --docker build cannot read it: an empty
  # read would hash a container build under the native identity, letting a later
  # native build wrongly reuse it. Off-container (native) "none" is legitimate.
  _own_specs = [x for x in specs.values() if x.get("own_hash")]
  if _own_specs:
    _fp = getattr(args, "container_fingerprint", "")
    dieOnError(bool(args.docker) and not _fp,
               "own_hash package(s) %s need the container fingerprint, but the build "
               "image has no readable /opt/bits/container-fingerprint.hash. Use a "
               "bits-containers image, or build without --docker."
               % ", ".join(sorted(x["package"] for x in _own_specs)))
    for _s in _own_specs:
      _s["container_fingerprint"] = _fp
      # Build-type-neutral store/deploy arch (effective_arch reads this), so the
      # one compiler build is shared across -opt/-dbg instead of forked per type.
      _s["_own_hash_arch"] = getattr(args, "architecture_own_hash", args.architecture)

  if systemPackages:
    banner("bits can take the following packages from the system and will not build them:\n  %s",
           ", ".join(systemPackages))

  if ownPackages:
    banner("The following packages cannot be taken from the system and will be built:\n  %s",
           ", ".join(ownPackages))


def find_devel_packages(args, buildOrder):
  """The packages of the build order that have a checkout in the current directory:
  those are built from it. None with --force-tracked; --no-local leaves some out.
  Stops when a directory matches a package name except for its case."""
  # Check if any of the packages can be picked up from a local checkout
  if args.forceTracked:
    develPkgs = set()
  else:
    develCandidates = {basename(d) for d in glob("*") if os.path.isdir(d)} - frozenset(args.noDevel)
    develCandidatesUpper = {d.upper() for d in develCandidates}
    develPkgs = frozenset(buildOrder) & develCandidates
    develPkgsUpper = {p for p in buildOrder if p.upper() in develCandidatesUpper}
    dieOnError(develPkgs != develPkgsUpper,
               "The following development packages have the wrong spelling: %s.\n"
               "Please check your local checkout and adapt to the correct one indicated." %
               ", ".join(develPkgsUpper - develPkgs))
    del develCandidates, develCandidatesUpper, develPkgsUpper
  return develPkgs


def announce_build_order(args, specs, buildOrder, develPkgs):
  """Say in which order packages will be built, and from where each recipe comes, when
  a build plugin is used (the legacy build prints its plan instead); and name the
  packages in development mode."""
  if buildOrder:
    if args.onlyDeps:
      builtPackages = buildOrder[:-1]
    else:
      builtPackages = buildOrder
    # Expand %(version)s etc. in the tag for this display only. Per-spec tag
    # resolution (resolve_tag, further below) hasn't run yet here, so a templated
    # tag like "v%(version)s" would otherwise print raw. strict=False makes it
    # best-effort: unknown placeholders are left as-is and it never aborts.
    def _display_ref(pkg):
      spec = specs[pkg]
      return resolve_spec_data(spec, str(spec.get("tag", spec.get("version", "?"))),
                               args.defaults, strict=False)
    if args.plugin != "legacy" and len(builtPackages) > 1:
      # The legacy build prints its plan instead (further below).
      # One row per package as (name/ref, source); source is the recipe origin
      # "repo@commit" (already includes its own '@'), or the devel marker. Align
      # the source column so a long build order is easy to scan, e.g.:
      #   - CMake/3.30.6   [lcg.bits@c4087be6c3]
      #   - Boost/1.90.0   [lcg.bits@c4087be6c3]
      #   - MyPkg/feature  [development package]
      def _build_row(pkg):
        label = "{}/{}".format(pkg, _display_ref(pkg))
        # noqa on next line: `develPkgs` is defined above in the enclosing scope
        # (2733/2737); ruff's F821 is a false positive confused by the later
        # `del develPkgs`, but this closure only runs before that del.
        source = ("development package" if pkg in develPkgs  # noqa: F821
                  else specs[pkg].get("recipe_source", "?"))
        return label, source
      _rows = [_build_row(x) for x in builtPackages if x != "defaults-release"]
      _w = max((len(label) for label, _ in _rows), default=0)
      banner("Packages will be built in the following order:\n - %s",
             "\n - ".join("{}  [{}]".format(label.ljust(_w), source)
                          for label, source in _rows))
    elif len(builtPackages) <= 1:
      banner("No dependencies of package %s to build.", buildOrder[-1])


  if develPkgs:
    banner("You have packages in development mode (%s).\n"
           "This means their source code can be freely modified under:\n\n"
           "  %s/<package_name>\n\n"
           "bits does not automatically update such packages to avoid work loss.\n"
           "In most cases this is achieved by doing in the package source directory:\n\n"
           "  git pull --rebase\n",
           ", ".join(develPkgs),
           os.getcwd())



def warn_untracked_dependencies(specs):
  """Name the dependencies that are left out of the hash of what requires them, and
  check their labels."""
  # Check before storeHashes can inject a hash as force_revision.
  untrackedTargets = sorted({d for s in specs.values()
                             for d in s.get("untracked_requires", ()) if d in specs})
  if untrackedTargets:
    banner("Untracked dependencies (%s).\n"
           "These are linked at runtime but excluded from the identity hash of the\n"
           "packages that require them, so editing one does NOT rebuild the packages\n"
           "above it. Builds whose closure includes one are marked loose-provenance\n"
           "in .meta.json. You are responsible for keeping them ABI-compatible.",
           ", ".join(untrackedTargets))
    check_untracked_labels(specs, untrackedTargets)



def set_sources(args, defaultsMeta, specs, develPkgs):
  """Settle where each package's source comes from: its local checkout for a
  development package, else git or tarballs as the defaults' source_mode says; then
  the pip build mode, the version control used and a reference repository if there is
  one."""
  # A recipe may declare BOTH a git source (source:/tag:) and cached tarball
  # sources (sources:); the group's source_mode (defaults-release.sh) picks which
  # one every such recipe builds from. Applied before scm setup so the unused form
  # is gone. Devel packages always build from their local checkout, so they are
  # exempt (their source is forced just below).
  _smode = _source_mode(defaultsMeta)
  _pmode = _pip_build(defaultsMeta, args)
  for pkg, spec in specs.items():
    spec["is_devel_pkg"] = pkg in develPkgs
    if spec["is_devel_pkg"]:
      spec["source"] = str(Path.cwd() / pkg)
    else:
      _apply_source_mode(spec, _smode)
    _apply_pip_build(spec, _pmode)

    # Only initialize Sapling if it's in PATH and the repo uses it
    use_sapling = False
    if "source" in spec:
        source_path = Path(spec["source"])
        has_sapling = ( (source_path / ".sl").exists() or (source_path / ".git" / "sl").exists() )
        if has_sapling and shutil.which("sl"):
            use_sapling = True
    spec["scm"] = Sapling() if use_sapling else Git()

    reference_repo = join(os.path.abspath(args.referenceSources), pkg.lower())
    if exists(reference_repo):
      spec["reference"] = reference_repo



def resolve_hash_inputs(args, defaultsMeta, specs, buildOrder, branch_basename, branch_stream):
  """For every package in build order, resolve its tag to a commit and settle the other
  inputs of its hash; a development package takes them from its checkout. Returns the
  directories with untracked files, an empty list of build targets for the build loop
  to fill, and the branch of the last package when that is a development one, else ""."""
  # This is the list of packages which have untracked files in their
  # source directory, and which are rebuilt every time. We will warn
  # about them at the end of the build.
  untrackedFilesDirectories = []

  buildTargets = []
  develPackageBranch = ""   # for an empty build order; each turn of the loop sets it again

  # Resolve the tag to the actual commit ref, and every other hash input.
  for p in buildOrder:
    spec = specs[p]
    develPackageBranch = ""
    # This is a development package (i.e. a local directory named like
    # spec["package"]), but there is no "source" key in its bits recipe,
    # so there shouldn't be any code for it! Presumably, a user has
    # mistakenly named a local directory after one of our packages.
    dieOnError("source" not in spec and spec["is_devel_pkg"],
               "Found a directory called {package} here, but we're not "
               "expecting any code for the package {package}. If this is a "
               "mistake, please rename the {package} directory or use the "
               "'--no-local {package}' option. If bits should pick up "
               "source code from this directory, add a 'source:' key to "
               "{recipe}.sh instead."
               .format(package=p, recipe=p.lower()))
    assert "source" not in spec or "scm_refs" in spec

    # We are in development mode, we need to rebuild if the commit hash is
    # different or if there are extra changes on top.
    def _devel(spec):
      nonlocal develPackageBranch
      # Devel package: we get the commit hash from the checked source, not from remote.
      out = spec["scm"].checkedOutCommitName(directory=spec["source"])
      spec["commit_hash"] = out.strip()
      local_hash, untracked = hash_local_changes(spec)
      untrackedFilesDirectories.extend(untracked)
      spec["devel_hash"] = spec["commit_hash"] + local_hash
      out = spec["scm"].branchOrRef(directory=spec["source"])
      develPackageBranch = out.replace("/", "-")
      spec["tag"] = args.develPrefix if "develPrefix" in args else develPackageBranch
      spec["commit_hash"] = "0"

    prepare_hash_inputs(
      spec, specs, args.defaults, defaultsMeta.get("variables"), args.configDir,
      branch_basename, branch_stream, devel=_devel,
      devel_version=(args.develPrefix if "develPrefix" in args
                     and args.develPrefix != "ali-master" else None),
      default_expand_recipe=bool(defaultsMeta.get("expand_recipe", False)))
  return untrackedFilesDirectories, buildTargets, develPackageBranch


def load_defaults(args, parser, packages, workDir, branch_basename):
  """Read the defaults, fetch the repositories they and the packages need, and read the
  defaults again with those in place. Settles the init.sh mode on the way and stops when
  a named defaults file exists nowhere. Returns the overrides, the taps, the defaults
  themselves, the provider directories, and whether dependency roots go on
  CMAKE_PREFIX_PATH."""
  def defaultsReader():
    meta, body = readDefaults(args.configDir, args.defaults, parser.error, args.architecture)
    # Resolve the `variables:` block into a flat map. Entries may be gated
    # (`name: {value: V, when: MATCHER}`) on CLI flavours, the predefined
    # architecture variables (osx/linux/arm64/...), or earlier entries; the CLI
    # --flavour values are folded in as inputs. The resulting map feeds the
    # (?NAME) conditional matchers that gate package requires and %(NAME)s recipe
    # templating. CLI flavours override a defaults entry of the same name.
    resolve_defaults_variables(meta, args, branch_basename)
    # init.sh-from-modules (the default) publishes a build-mode marker through the
    # defaults-release env. Routing it here is deliberate: the defaults env is
    # (a) folded into every package's hash, so the mode yields a distinct,
    # reproducible identity rather than silently colliding with legacy artifacts,
    # and (b) exported into the build environment before each recipe is sourced, so
    # bits_pythonpath_from_deps / CMakeRecipe can gate their now-redundant
    # reconstruction on it. In legacy mode (--legacy-initdotsh) nothing is added,
    # so its hashes are byte-identical to the pre-modules default (alidist tarballs
    # stay reusable).
    add_initdotsh_hash_marker(meta, getattr(args, "initdotshFromModules", False))
    return meta, body
  # Deriving the dependency env from the dependencies' modulefiles is the default.
  # --legacy-initdotsh (CLI) or BITS_LEGACY_INITDOTSH=1 (the environment — the
  # aliBuild wrapper sets it) selects the legacy build-time init.sh, which injects
  # nothing above and so hashes byte-identically to the pre-modules default (bits
  # can still reuse alidist tarballs). Resolved here, before parseDefaults runs the
  # reader closure above that reads args.initdotshFromModules.
  # Whether legacy mode was chosen EXPLICITLY (CLI flag or env var). Only then
  # does it win over a defaults-file request below; the CLI flags set
  # initdotshFromModules to True/False (None when absent), env is
  # BITS_LEGACY_INITDOTSH.
  _initdotsh_explicit = resolve_initdotsh_mode(args)
  # Preserve the CLI-supplied disables: parseDefaults appends the config-dir
  # disables to this list in place, so the re-parse below must start clean.
  _cli_disable = list(args.disable)
  (err, overrides, taps, defaultsMeta) = parseDefaults(args.disable,
                                        defaultsReader, debug, args.architecture, args.configDir)
  dieOnError(err, err)

  # ── Repository-provider discovery (must precede the FULL defaults resolve) ──
  # The parse above only saw the config dir, so it captured `requires:` (enough to
  # seed discovery) but NOT the defaults that live INSIDE provider repos — the
  # shared stacks base `defaults-release` and the compiler axes `defaults-gccNN`.
  # Clone the providers now (seeded by those requires), extending BITS_PATH, THEN
  # re-resolve the chain so every provider-supplied env / package_family / override
  # / append_arch / system knob is merged before anything downstream consumes it.
  # provider_policy is CLI-sourced, so discovery needs no BuildConfig yet.
  # Discovery is transitive (fetch_repo_providers_iteratively re-reads each
  # cloned provider's own requires), so the config-dir seed only needs the
  # first hop and a single re-parse then covers the whole provider graph.
  overrides, taps, defaultsMeta, provider_dirs, _fetched_dirs = providers_and_defaults(
    args, packages, workDir, defaultsReader, _cli_disable, overrides, taps, defaultsMeta)
  announce_providers(_fetched_dirs)
  # A defaults name with no defaults-<name>.sh anywhere on the (now complete)
  # search path is a typo or a missing repository, not a flavour: say so, rather
  # than a misleading "not found"/"not compatible" later. 'release' is injected and optional.
  _missing_defaults = [d for d in defaultsMeta.get("_missing_defaults", []) if d != "release"]
  dieOnError(bool(_missing_defaults),
             "No defaults-%s.sh found for --defaults %s. Searched:\n  %s\n"
             "Check the name, or add the repository that provides it."
             % ("/defaults-".join(_missing_defaults), "::".join(args.defaults),
                "\n  ".join(getConfigPaths(args.configDir))))
  # A defaults file may request the legacy (pre-modules) init.sh via
  # `system: legacy_initdotsh: true` (top-level key also honoured) — this is how
  # `--defaults alidist` makes bits reuse the alibuild-repo tarballs without any
  # env var or the aliBuild wrapper. CLI/env still win.
  if apply_defaults_legacy_initdotsh(args, defaultsMeta, _initdotsh_explicit):
    info("defaults request the legacy init.sh (system.legacy_initdotsh) — using "
         "pre-modules hashes so alidist tarballs stay reusable")
  # Legacy/alidist builds may opt in to exporting dependency roots on the
  # CMAKE_PREFIX_PATH environment variable in the generated init.sh (see
  # generate_initdotsh). The knob deliberately lives in the defaults `env:`
  # block — env: is a hashed input, so flipping it re-hashes the whole chain
  # (build behaviour must never change under an unchanged hash), and the
  # off-state init.sh stays byte-identical to aliBuild's.
  _cmake_prefix_env = str((defaultsMeta.get("env") or {}).get(
      "BITS_LEGACY_CMAKE_PREFIX_PATH", "")).strip().lower() in ("1", "true", "yes", "on")
  if _cmake_prefix_env:
    info("defaults env BITS_LEGACY_CMAKE_PREFIX_PATH: dependency roots will be "
         "exported on CMAKE_PREFIX_PATH in each build's init.sh")
  return overrides, taps, defaultsMeta, provider_dirs, _cmake_prefix_env


def run_scheduled_builds(args, cfg, scheduler, monitoredDirs, workDir):
  """Run the builds the loop queued on *scheduler* and report on them: refresh the
  resource statistics when they were monitored, list what did not complete, write the
  failure summary, and stop when a build failed. On a clean run it may suggest better
  --builders and --oversubscribe values."""
  _run_t0 = time.monotonic()
  try:
    scheduler.run()
  finally:
    # Always stop the straggler-renice watchdog, even if run() raised.
    if getattr(scheduler, "renice_watchdog", None) is not None:
      scheduler.renice_watchdog.stop()
  _run_wall = time.monotonic() - _run_t0
  # Refresh the self-tuning resource-stats file from this run's monitor traces
  # so the next --builders invocation can schedule with up-to-date estimates (P3).
  # Also estimate CPU utilisation and, when there is headroom, record/print a
  # suggestion for --builders / --oversubscribe.
  _tuning = None
  if args.resourceMonitoring and monitoredDirs:
    try:
      from bits_helpers.build_stats import aggregate_and_write, tuning_report, default_stats_path
      _tuning = tuning_report(monitoredDirs, _run_wall, args.builders, args.jobs,
                              cfg.oversubscribe)
      aggregate_and_write(workDir, monitoredDirs, tuning=_tuning, arch=args.architecture)
    except Exception as exc:  # pylint: disable=broad-except
      warning("Could not update build resource stats: %s", exc)
  for (action, error) in scheduler.errors.items():
    info("* The action \"{}\" was not completed successfully because {}".format(action, error))
  # Write a concise failure summary plus a combined full error log, and tell
  # the user where to find them and the individual per-package logs.
  report_failure_summary(workDir, scheduler, args.architecture)
  # End-of-run resource-tuning hint. Only on a clean build — the utilisation
  # numbers are meaningless for a partial/failed run. The full report is in
  # bits_build_stats.json under "tuning".
  if _tuning and _tuning.get("headroom") and not scheduler.brokenJobs:
    banner("Resource tuning (recorded in %s):\n  %s",
           default_stats_path(workDir, args.architecture), _tuning["recommendation"])
  if scheduler.brokenJobs:
    dieOnError(True, "Please fix the above errors.")


def providers_and_defaults(args, packages, workDir, defaultsReader, _cli_disable,
                           overrides, taps, defaultsMeta, parse=parseDefaults):
  """Clone the repository providers and re-read the defaults until both settle
  (bits status uses this too, for the same defaults and hashes). Returns
  (overrides, taps, defaultsMeta, provider_dirs, fetched provider dirs)."""
  always_on_dirs = load_always_on_providers(
    config_dir        = args.configDir,
    work_dir          = workDir,
    reference_sources = args.referenceSources,
    fetch_repos       = getattr(args, "fetchRepos", True),
    bits_providers    = getattr(args, "bits_providers", None),
    taps              = taps,
    provider_policy   = getattr(args, "provider_policy", {}),
    force_tracked     = getattr(args, "forceTracked", False),
    overrides         = overrides,
    defaults          = args.defaults,
    default_vars      = defaultsMeta.get("variables"),
  )
  # Discovery <-> defaults resolution is a FIXED POINT, not one pass. The override
  # that turns the `release` variable into an lcg.bits branch tag
  # (`overrides: lcg.bits: tag: "%(release)s"`) can itself live INSIDE a provider
  # (the shared stacks base), so it is invisible on the first, config-dir-only
  # parse: a stacks-inheriting community (key4hep/ship/lhcb) would otherwise fetch
  # lcg.bits at the bare `requires:` default (main) regardless of `release` or a
  # `--set release=` on the CLI, because there is no override yet to consume the
  # value. So fetch with the overrides/variables known so far, re-parse now that
  # the providers (and their overrides) are on BITS_PATH, and repeat until the set
  # of (provider, commit) pins stops moving. Re-pointing a provider changes its
  # checkout dir, so BITS_PATH is rebuilt from a stable base each pass to stop a
  # superseded tag from shadowing the new one. atlas declares the override in its
  # own config dir, so it converges on the first fetch (the second pass just
  # confirms the fixed point); an inheriting community converges once the stacks
  # override/release become visible.
  _base_bits_path = os.environ.get("BITS_PATH", "")
  provider_dirs = {}
  _prev_pin_sig = None
  for _disc_pass in range(MAX_PROVIDER_ITERATIONS):
    os.environ["BITS_PATH"] = _base_bits_path
    defaults_provider_seed = (
      list(defaultsMeta.get("requires", []))
      + list(defaultsMeta.get("build_requires", []))
      + list(getattr(args, "_bootstrap_provider_requires", []) or [])
    )
    provider_dirs = fetch_repo_providers_iteratively(
      packages          = packages + defaults_provider_seed,
      config_dir        = args.configDir,
      work_dir          = workDir,
      reference_sources = args.referenceSources,
      fetch_repos       = getattr(args, "fetchRepos", True),
      taps              = taps,
      provider_policy   = getattr(args, "provider_policy", {}),
      overrides         = overrides,
      defaults          = args.defaults,
      default_vars      = defaultsMeta.get("variables"),
      force_tracked     = getattr(args, "forceTracked", False),
      announce          = False,  # once, after the loop converges
    )
    _fetched_dirs = dict(provider_dirs)
    provider_dirs.update(always_on_dirs)
    # (provider, commit) pin set: order-independent and re-point-sensitive.
    _pin_sig = frozenset((_n, _h) for (_d, (_n, _h)) in provider_dirs.items())
    # Re-resolve the defaults chain now that the provider repos are on BITS_PATH,
    # so the full stacks base + compiler axis contribute their env / package_family
    # / overrides / append_arch / system. Reset disable to the original CLI set so
    # a provider-supplied disable is picked up without double-counting config-dir
    # ones.
    args.disable = list(_cli_disable)
    (err, overrides, taps, defaultsMeta) = parse(args.disable,
                                          defaultsReader, debug, args.architecture, args.configDir)
    dieOnError(err, err)
    if _pin_sig == _prev_pin_sig:
      break
    _prev_pin_sig = _pin_sig
  else:
    warning("Provider discovery did not reach a fixed point after %d passes; "
            "using the last resolved provider set (some provider pins may still "
            "be moving).", MAX_PROVIDER_ITERATIONS)
  return overrides, taps, defaultsMeta, provider_dirs, _fetched_dirs


def resolve_defaults_variables(meta, args, branch_basename):
  """The defaults' variables as a build resolves them: gated entries, the --set
  flavours, the release (bits status uses this too, for the same hashes)."""
  flavours = getattr(args, "flavours", None) or {}
  exported = exported_flavours(meta.get("variables"), flavours)
  meta["variables"] = resolve_variables(
      meta.get("variables"), flavours, args.architecture, args.defaults)
  # The release: an explicit non-trunk release:, else the recipe branch, else
  # main; %(release)s then picks the lcg.bits branch, as the CVMFS {release} does.
  from bits_helpers.cvmfs_layout import (
      resolve_release as _resolve_release, _declared_release as _declared)
  if isinstance(meta.get("variables"), dict) and _declared(meta):
    meta["variables"]["release"] = _resolve_release(meta, branch_basename)
  # Flavours also go into the env (so the hash), not those of `export: false` variables.
  if exported:
    from collections import OrderedDict as _OD
    # An empty `env:` block parses to None, so setdefault would keep it None.
    if not isinstance(meta.get("env"), dict):
      meta["env"] = _OD()
    for _k, _v in exported.items():
      meta["env"][_k] = _v


def doBuild(args, parser):
  packages = args.pkgname
  specs = {}
  buildOrder = []
  workDir = abspath(args.workDir)
  prunePaths(workDir)

  # Pre-create the reuse-beacon hash set here (single-threaded) so the parallel
  # per-package finalisers only ever .add() to it — no lazy-init race.
  args._reusedHashes = set()

  buildTargets = " ".join(args.pkgname)

  branch_basename, branch_stream = locate_recipes(args, workDir)

  overrides, taps, defaultsMeta, provider_dirs, _cmake_prefix_env = load_defaults(
      args, parser, packages, workDir, branch_basename)

  makedirs(join(workDir, "SPECS"), exist_ok=True)

  raw_architecture = resolve_architecture(args, defaultsMeta)

  # ── CVMFS layout (templated dirs from defaults-release) ────────────────────
  # When defaults declare cvmfs_dir / install_dir / module_dir (templates that
  # may use %(architecture)s), resolve them so create_provenance_info can record
  # the tree paths in each package's .meta.json. Reusing deployed components is
  # driven by --reuse-from (module overlay), not the remote/tarball store.
  from bits_helpers.cvmfs_layout import resolve_cvmfs_layout
  _cvmfs = resolve_cvmfs_layout(defaultsMeta, args.architecture)
  # Stash the resolved layout so create_provenance_info can record it in each
  # package's .meta.json — that way publish (targets) and the view client
  # (views_dir) read the three tree paths from the package metadata without
  # re-loading the defaults profile.
  args.cvmfsLayout = _cvmfs
  if _cvmfs:
    info("CVMFS layout: install=%s  modules=%s  views=%s",
         _cvmfs["install_path"], _cvmfs["module_path"], _cvmfs["views_path"])

  _reuse_from_policy = resolve_reuse_source(args, defaultsMeta, _cvmfs, raw_architecture,
                                            branch_basename)
  import_reuse_overlay(args, _cvmfs, workDir)

  # Build-host policy knobs live under a single `system:` entry in defaults.
  # These control *how* the build runs (network, CPU) — not *what* it produces —
  # so, unlike `env:`, they are NOT folded into any package hash and changing
  # them never triggers a rebuild. For backward compatibility a bare top-level
  # key is still honoured (system: wins).
  resolve_publish_templates(args, defaultsMeta, branch_basename)
  resolve_run_options(args, defaultsMeta)
  resolve_resource_options(args, defaultsMeta)
  resolve_store_options(args, defaultsMeta)
  if getattr(args, "docker", False) and os.environ.get("BITS_BUILD_WORK_DIR"):
    warning("BITS_BUILD_WORK_DIR is ignored with --docker: the container builds in the work dir")
  if getattr(args, "confineWorkDir", False) and not getattr(args, "docker", False):
    warning("--confine-work-dir needs --docker: the build is not confined")
  resolve_trust_options(args, defaultsMeta)
  resolve_scheduling_options(args, defaultsMeta)
  resolve_reuse_policy(args, defaultsMeta, _reuse_from_policy)

  # Snapshot the resolved build knobs now that the resolution phase above has
  # settled them, so downstream reads use typed cfg.<knob> instead of repeating
  # getattr(args, …, default). See build_config.py.
  cfg = BuildConfig.from_args(args)

  syncHelper = open_stores(args)

  has_sapling = identify_recipes(args, workDir)

  extra_env = prepare_environment(args, cfg, workDir)

  start_manifest(args, packages, provider_dirs, workDir)

  systemPackages, ownPackages, _satisfied_reqs, _system_info = resolve_packages(
      args, packages, specs, raw_architecture, overrides, taps, provider_dirs, defaultsMeta,
      extra_env)

  announce_build(args, defaultsMeta)

  prepare_specs(args, cfg, defaultsMeta, specs, systemPackages, ownPackages, _satisfied_reqs,
                _system_info)

  buildOrder = list(topological_sort(specs))

  develPkgs = find_devel_packages(args, buildOrder)
  announce_build_order(args, specs, buildOrder, develPkgs)
  warn_untracked_dependencies(specs)
  set_sources(args, defaultsMeta, specs, develPkgs)
  del develPkgs

  # Clone/update repos
  update_git_repos(args, specs, buildOrder)
  untrackedFilesDirectories, buildTargets, develPackageBranch = resolve_hash_inputs(
      args, defaultsMeta, specs, buildOrder, branch_basename, branch_stream)

  # Decide what is the main package we are building and at what commit.
  #
  # We emit an event for the main package, when encountered, so that we can use
  # it to index builds of the same hash on different architectures. We also
  # make sure add the main package and it's hash to the debug log, so that we
  # can always extract it from it.
  # If one of the special packages is in the list of packages to be built,
  # we use it as main package, rather than the last one.
  if not buildOrder:
    banner("Nothing to be done.")
    return
  mainPackage = buildOrder[-1]
  mainHash = specs[mainPackage]["commit_hash"]

  debug("Main package is %s@%s", mainPackage, mainHash)
  log_current_package(None, mainPackage, specs, getattr(args, "develPrefix", None))

  compute_full_requires(specs, buildOrder)

  record_brewfile(args, cfg, provider_dirs, workDir)

   # Use the selected plugin to build, instead of the default behaviour, if a
  # plugin was selected.
  if args.plugin != "legacy":
    return importlib.import_module("bits_helpers.%s_plugin" % args.plugin) \
                    .build_plugin(specs, args, buildOrder)

  debug("We will build packages in the following order: %s", " ".join(buildOrder))

  # The plan: where each package comes from, decided as the loop will decide it
  # (read-only; the store is only listed). Build-only dependencies of reused
  # packages are not needed, so not fetched nor built (issue #141).
  _plan_args = dict(
      targets=[x for x in packages if x in specs] or buildOrder[-1:],
      build_targets={buildOrder[-1]} if args.onlyDeps else set(),
      source=lambda x: specs[x].get("recipe_source", "?"))
  if args.dryRun:
    _plan.plan_build(buildOrder, specs, args, workDir, syncHelper, raw_architecture,
                     cfg, lambda: trusted_reuse_index(args, workDir), **_plan_args)
    info("--dry-run / -n specified. Not building.")
    return
  buildOrder, _full_order, _skipped, _states = plan_what_to_build(
      args, cfg, specs, buildOrder, syncHelper, workDir, raw_architecture, _plan_args)

  # We now iterate on all the packages, making sure we build correctly every
  # single one of them. This is done this way so that the second time we run we
  # can check if the build was consistent and if it is, we bail out.

  # Specs collected during the build loop for the post-build checksum phase.
  # Every processed spec is appended here, including those whose tarball was
  # already cached, so that --print-checksums / --write-checksums (and the
  # equivalent defaults-profile fields) cover the full build closure.
  specs_for_checksum_phase = []
  # If we are building only the dependencies, the last package in
  # the build order can be considered done.
  if args.onlyDeps and len(buildOrder) > 1:
    mainPackage = buildOrder.pop()
    warning("Not rebuilding %s because --only-deps option provided.", mainPackage)

  # Records {package: scriptDir} for packages whose build we resource-monitor,
  # so we can distil per-package CPU/RAM stats at the end of the run (P3).
  monitoredDirs = {}

  _mon_url, _mon_on = start_host_monitor(args, cfg, defaultsMeta)

  scheduler = make_scheduler(args, cfg, buildOrder, workDir)

  _prefetch_executor, _prefetch_futures = start_prefetch(
      args, cfg, specs, buildOrder, _states, syncHelper, workDir, raw_architecture)

  # Default build_family for the final banner, matching the in-loop formula
  # (build.py sets it per-package below). Needed so a reused/skipped MAIN package
  # does not leave mainBuildFamily unset; the in-loop assignment overrides it
  # whenever the main package is actually built.
  _mdp = getattr(args, "develPrefix", develPackageBranch)
  mainBuildFamily = ("{}-{}".format(_mdp, "_".join(args.defaults)) if _mdp
                     else "_".join(args.defaults))
  ctx = _BuildLoopCtx(
      args=args, cfg=cfg, specs=specs, workDir=workDir, syncHelper=syncHelper,
      scheduler=scheduler, mainPackage=mainPackage, raw_architecture=raw_architecture,
      develPackageBranch=develPackageBranch, defaultsMeta=defaultsMeta,
      buildTargets=buildTargets, packages=packages,
      prefetch_executor=_prefetch_executor, cmake_prefix_env=_cmake_prefix_env,
      specs_for_checksum_phase=specs_for_checksum_phase, monitoredDirs=monitoredDirs,
      planned=_states, skipped=_skipped, build_order=buildOrder, full_order=_full_order)
  set_package_progress(specs, buildOrder)
  try:
    while buildOrder:
      build_one_package(buildOrder.pop(0), ctx)
    buildWorkDir = ctx.build_work_dir

    if (args.builders > 1) and buildTargets:
      run_scheduled_builds(args, cfg, scheduler, monitoredDirs, workDir)
  finally:
    # The queued prefetches nobody needs any more: at exit Python would wait
    # for every one (a pool worker drains its queue before it stops).
    for _f in _prefetch_futures:
      _f.cancel()

  # Every package built or reused: the build's progress says it is done (monitor.py).
  try:
    from bits_helpers import progress as _progress
    _progress.finish()
  except Exception:
    pass

  run_checksum_phase(args, defaultsMeta, specs_for_checksum_phase, workDir, raw_architecture)

  report_build_done(args, specs, mainPackage, mainBuildFamily, raw_architecture, buildWorkDir,
                    untrackedFilesDirectories)

  if getattr(args, "runTests", False):
    from bits_helpers.test_results import report_tests
    report_tests(args.workDir, specs[mainPackage], args.testRunId)

  finish_manifest(args, cfg, defaultsMeta, specs, mainPackage, _mon_url, _mon_on)

  debug("Everything done")
