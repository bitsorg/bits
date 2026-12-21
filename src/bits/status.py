# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""bits status — dry-run build-plan resolver.

Classifies every package in the dependency tree without building anything.

States
------
local_checkout            A directory matching the package name exists in cwd;
                          the package will be (re)compiled from the local sources.
local_checkout_unchanged  Devel package whose devel_hash + deps_hash has not
                          changed; bits build would skip the rebuild.
already_installed         The installed .build-hash matches the expected hash;
                          nothing will happen.
from_store                A matching tarball exists in the local TARS store;
                          will be unpacked (fast path, no compilation).
from_remote_store         Tarball only in the remote store; will be downloaded
                          then unpacked (requires --check-store to detect).
symlink_from_deployment   A deployed package matches --symlink-packages-from;
                          its payload will be linked into the work directory.
build_from_source         Nothing found; will compile from scratch.
not_needed                A build-only dependency of packages that are reused:
                          neither fetched nor built (as `bits build`'s plan).
hash_unknown              The hash could not be computed (an error while
                          hashing); state cannot be determined.
"""
from __future__ import annotations

import os
import re
import tempfile
from glob import glob
from os.path import abspath, join
from typing import Dict

from bits.scm.git import Git
from bits.log import debug, info, warning
from bits.recipes.packages import get_package_list
from bits.utilities import (
    prune_paths, resolve_links_path, resolve_store_path, ver_rev, is_virtual_package)
from bits.recipes.defaults import parse_defaults, read_defaults, validate_defaults
from bits.arch import compute_combined_arch, compute_own_hash_arch, effective_arch
from bits.cmd import DockerRunner
from bits.store.rev_index import REVISION_TOKEN_PATTERN
from bits.build.workarea import update_reference_repo_spec

# NOTE: bits.build.run is imported lazily inside resolve_specs() to avoid pulling
# in jinja2, analytics, and other heavy initialisation at import time (which
# would slow down `bits status` startup and break test isolation).


# ── Inlined helpers (copied from the build to avoid the heavy import) ──────────────

def _read_hash_file(fn: str) -> str:
  """Read a .build-hash sentinel file; return "0" if absent."""
  try:
    with open(fn) as f:
      return f.read().strip("\n")
  except OSError:
    return "0"


def _pkg_install_path_local(work_dir: str, architecture: str, spec: dict) -> str:
  """Return ``<workDir>/<arch>/<pkg>/<version>-<revision>`` for *spec*."""
  family = spec.get("pkg_family", "")
  if family:
    return join(work_dir, architecture, family,
                spec["package"], ver_rev(spec))
  return join(work_dir, architecture, spec["package"], ver_rev(spec))


# ── State constants ────────────────────────────────────────────────────────────

LOCAL_CHECKOUT           = "local_checkout"
LOCAL_CHECKOUT_UNCHANGED = "local_checkout_unchanged"
ALREADY_INSTALLED        = "already_installed"
FROM_STORE               = "from_store"
FROM_REMOTE_STORE        = "from_remote_store"
BUILD_FROM_SOURCE        = "build_from_source"
HASH_UNKNOWN             = "hash_unknown"
SYMLINK_FROM_DEPLOYMENT  = "symlink_from_deployment"
NOT_NEEDED               = "not_needed"

# Human-readable labels and terminal colours for each state
_STATE_LABEL: Dict[str, str] = {
    LOCAL_CHECKOUT:           "local checkout   (will rebuild)",
    LOCAL_CHECKOUT_UNCHANGED: "local checkout   (up to date)",
    ALREADY_INSTALLED:        "already installed",
    FROM_STORE:               "from store       (local tarball)",
    FROM_REMOTE_STORE:        "from store       (remote tarball)",
    SYMLINK_FROM_DEPLOYMENT:  "symlink from deployment",
    BUILD_FROM_SOURCE:        "build from source",
    NOT_NEEDED:               "not needed",
    HASH_UNKNOWN:             "unknown          (hash failed)",
}

_ANSI: Dict[str, str] = {
    LOCAL_CHECKOUT:           "\033[33m",   # yellow
    LOCAL_CHECKOUT_UNCHANGED: "\033[32m",   # green
    ALREADY_INSTALLED:        "\033[32m",   # green
    FROM_STORE:                "\033[36m",   # cyan
    FROM_REMOTE_STORE:         "\033[36m",   # cyan
    SYMLINK_FROM_DEPLOYMENT:   "\033[36m",   # cyan
    BUILD_FROM_SOURCE:         "\033[31m",   # red
    NOT_NEEDED:                "\033[2m",    # dim
    HASH_UNKNOWN:              "\033[35m",   # magenta
}
_RESET = "\033[0m"


# ── Internal helpers ───────────────────────────────────────────────────────────

def _try_populate_refs(spec: dict, reference_sources: str, package: str) -> None:
  """Populate spec["scm_refs"] from the local mirror without any network I/O.

  If the reference repository mirror does not exist on disk, spec["scm_refs"]
  is set to an empty dict, which will cause commit_hash to fall back to the
  tag string — correct for tagged releases, approximate for branch builds.
  """
  reference_repo = join(abspath(reference_sources), package.lower())
  if not os.path.isdir(reference_repo):
    spec.setdefault("scm_refs", {})
    return

  # Use the same path the full build would use as a reference repo.
  spec["reference"] = reference_repo
  scm = spec.get("scm", Git())
  try:
    output = scm.exec(
        scm.list_refs_cmd(reference_repo),
        directory=".",
        check=False,
        prompt=False,
    )[1]
    spec["scm_refs"] = scm.parse_refs(output)
  except Exception as exc:
    debug("%s: its refs could not be listed: %s", package, exc)
    spec.setdefault("scm_refs", {})


def _fetch_refs_with_clone(spec: dict, reference_sources: str,
                           package: str) -> None:
  """Populate spec["scm_refs"] by cloning / fetching the reference repo.

  The default (unless --no-fetch-repos); equivalent to what bits_build does.
  """
  try:
    update_reference_repo_spec(reference_sources, package, spec,
                            fetch=True, allow_git_prompt=False)
    scm = spec.get("scm", Git())
    ref_repo = spec.get("reference", "")
    if ref_repo and os.path.isdir(ref_repo):
      output = scm.exec(
          scm.list_refs_cmd(ref_repo),
          directory=".",
          check=False,
          prompt=False,
      )[1]
      spec["scm_refs"] = scm.parse_refs(output)
    else:
      spec.setdefault("scm_refs", {})
  except SystemExit:
    spec.setdefault("scm_refs", {})


def _scan_local_tars(spec: dict, work_dir: str, architecture: str) -> bool:
  """Return True if a matching tarball exists in the local TARS symlink tree."""
  spec_arch = effective_arch(spec, architecture)
  links_regex = re.compile(
      r"{package}-{version}(?:-{revision})?\.{arch}\.tar\.gz".format(
          package=re.escape(spec["package"]),
          version=re.escape(spec["version"]),
          revision=REVISION_TOKEN_PATTERN,
          arch=re.escape(spec_arch),
      )
  )
  symlink_dir = join(work_dir, resolve_links_path(spec_arch, spec["package"]))
  try:
    entries = os.listdir(symlink_dir)
  except OSError:
    return False

  for name in entries:
    if not links_regex.fullmatch(name):
      continue
    full = join(symlink_dir, name)
    if not os.path.isfile(full):
      continue   # dangling symlink
    real = os.readlink(full)

    # Extract the hash from the store path:
    # ../../{arch}/store/{hash[:2]}/{hash}/{tarball}
    match = re.match(
        r"../../{arch}/store/[0-9a-f]{{2}}/([0-9a-f]+)/".format(
            arch=re.escape(spec_arch)
        ),
        real,
    )
    if not match:
      continue
    rev_hash = match.group(1)
    if (spec.get("_revision_policy_local_fallback")
            and rev_hash == spec.get("hash")
            and name.endswith("-{}.{}.tar.gz".format(spec["hash"], spec_arch))):
      return True
    if "local" in name:
      if rev_hash in spec.get("local_hashes", []):
        return True
    else:
      if rev_hash in spec.get("remote_hashes", []):
        return True
  return False


def _local_build(spec: dict, work_dir: str, architecture: str):
  """The (revision, hash) of a local build in TARS that bits build would reuse,
  or None. A build there with a remote hash is preferred, as the build does."""
  spec_arch = effective_arch(spec, architecture)
  links_regex = re.compile(
      r"{package}-{version}-(local[0-9]+)\.{arch}\.tar\.gz".format(
          package=re.escape(spec["package"]),
          version=re.escape(spec["version"]),
          arch=re.escape(spec_arch),
      )
  )
  remote_regex = re.compile(
      r"{package}-{version}(?:-{revision})?\.{arch}\.tar\.gz".format(
          package=re.escape(spec["package"]),
          version=re.escape(spec["version"]),
          revision=REVISION_TOKEN_PATTERN,
          arch=re.escape(spec_arch),
      )
  )
  target_regex = re.compile(
      r"\.\./\.\./{arch}/store/[0-9a-f]{{2}}/([0-9a-f]+)/".format(
          arch=re.escape(spec_arch)))
  symlink_dir = join(work_dir, resolve_links_path(spec_arch, spec["package"]))
  try:
    entries = sorted(os.listdir(symlink_dir))
  except OSError:
    return None
  local_hashes = spec.get("local_hashes", [])
  best = None
  for name in entries:
    full = join(symlink_dir, name)
    if not remote_regex.fullmatch(name) or not os.path.isfile(full):
      continue
    match = target_regex.match(os.readlink(full))
    if not match:
      continue
    rev_hash = match.group(1)
    local = links_regex.fullmatch(name)
    if not local:
      if rev_hash in spec.get("remote_hashes", []):
        return None
      continue
    if rev_hash in local_hashes and (
        best is None or local_hashes.index(rev_hash) < local_hashes.index(best[1])):
      best = (local.group(1), rev_hash)
  return best


def _is_already_installed(spec: dict, work_dir: str, architecture: str) -> bool:
  """Return True if the package's install path already has the expected hash."""
  hash_path = _pkg_install_path_local(work_dir, effective_arch(spec, architecture), spec)
  hash_file = hash_path + "/.build-hash"

  # CVMFS symlink → trust it
  if os.path.islink(hash_path) and os.path.isdir(hash_path):
    return True
  return _read_hash_file(hash_file) == spec.get("hash", "")


def _classify(spec: dict, work_dir: str, architecture: str,
              sync_helper=None, write_store=None, symlink_cfg=None, fallback=True) -> str:
  """Return the state string for one resolved package spec. *fallback*: False keeps
  a hash-policy package's remote hash when nothing reuses it (plan.classify)."""
  pkg = spec["package"]

  if spec.get("is_devel_pkg"):
    old_devel_hash = _read_hash_file(
        join(work_dir, "BUILD", spec.get("hash", "X"),
             pkg, ".build_succeeded")
    )
    if spec.get("devel_hash", "") + spec.get("deps_hash", "") == old_devel_hash:
      return LOCAL_CHECKOUT_UNCHANGED
    return LOCAL_CHECKOUT

  if symlink_cfg is not None:
    from bits.build.reuse_symlinks import select_symlink_package, matching_local_install
    match = select_symlink_package(spec, symlink_cfg, architecture)
    if match:
      spec["hash"] = match["hash"]
      spec["revision"] = match["revision"]
      if matching_local_install(spec, match, work_dir, architecture):
        return ALREADY_INSTALLED
      spec["symlink_source"] = match["source"]
      return SYMLINK_FROM_DEPLOYMENT

  # Non-devel: check in order of cost
  if _is_already_installed(spec, work_dir, architecture):
    return ALREADY_INSTALLED
  if _scan_local_tars(spec, work_dir, architecture):
    return FROM_STORE

  # Remote store probe (opt-in). List the store where possible (one request per
  # hash); only stores that cannot list fall back to downloading the tarball.
  if sync_helper is not None:
    from bits.plan import pick_revision, store_can_list
    eff = effective_arch(spec, architecture)
    if store_can_list(sync_helper):
      for h in spec.get("remote_hashes", []):
        names = sync_helper.list_store_tarballs(eff, h)
        debug("Remote status lookup for %s@%s hash %s: %d candidate(s)",
              pkg, spec.get("version", "?"), h, len(names))
        if pick_revision(names, spec, eff) is not None:
          return FROM_REMOTE_STORE
    else:
      try:
        sync_helper.fetch_tarball(spec)
        tar_hash_dir = join(
            work_dir, resolve_store_path(effective_arch(spec, architecture), spec["hash"]))
        tarballs = [t for t in glob(join(tar_hash_dir, "*gz"))
                    if os.path.isfile(t)]
        if tarballs:
          return FROM_REMOTE_STORE
      except Exception as exc:
        # A store that cannot be asked counts as one without the tarball.
        debug("%s: could not be fetched from the store: %s", spec["package"], exc)
  has_write_store = (bool(getattr(sync_helper, "write_store", ""))
                     if write_store is None else bool(write_store))
  if (fallback and spec.get("_revision_policy_hash_injected") and not has_write_store
          and not is_virtual_package(spec)):
    from bits.hashing import apply_local_hash_fallback
    apply_local_hash_fallback(spec, write_store=False, reusable=False)
    if _is_already_installed(spec, work_dir, architecture):
      return ALREADY_INSTALLED
    if _scan_local_tars(spec, work_dir, architecture):
      return FROM_STORE
  return BUILD_FROM_SOURCE


# ── Output formatters ──────────────────────────────────────────────────────────


# ── Main entry point ───────────────────────────────────────────────────────────

def resolve_specs(args, parser, host_checks=False):
  """The specs of *args.pkgname* resolved exactly as ``bits build`` resolves them
  (providers, defaults, overrides, pins), and the context that came with them.
  The system checks run in the container with --docker, on this host with
  *host_checks* (as bits build without --docker), else not at all: every package
  is then built. Also used by ``bits upgrade``."""
  # Deferred heavy imports (build/run.py pulls in jinja2, analytics, etc.)
  from bits.build.run import (
      add_initdotsh_hash_marker, apply_defaults_legacy_initdotsh,
      providers_and_defaults, resolve_defaults_variables, resolve_initdotsh_mode)
  from bits.recipes.repo_provider import announce_providers
  from bits.log import die_on_error
  from bits.scm.git import git

  packages = args.pkgname
  specs: dict = {}
  work_dir = abspath(args.workDir)
  prune_paths(work_dir)

  from bits.recipes.repo_provider import resolve_config_dir
  resolve_config_dir(args)
  _branch_err, _branch_value = git(
      ("symbolic-ref", "-q", "HEAD"), directory=args.configDir, check=False)
  branch_basename = (re.sub("refs/heads/", "", _branch_value)
                     if _branch_err == 0 else "")
  branch_stream = re.sub("-patches$", "", branch_basename)
  if branch_stream == branch_basename:
    branch_stream = ""

  # ── Defaults and overrides ─────────────────────────────────────────────────
  # The init.sh mode is part of the defaults-release hash: decide it as build
  # does (BITS_LEGACY_INITDOTSH, else a defaults file's legacy_initdotsh, else
  # from modules), so that status computes the same package identities.
  initdotsh_explicit = resolve_initdotsh_mode(args)

  def defaults_reader():
    meta, body = read_defaults(
        args.configDir, args.defaults, parser.error, args.architecture
    )
    resolve_defaults_variables(meta, args, branch_basename)   # as build does
    add_initdotsh_hash_marker(meta, args.initdotshFromModules)
    return meta, body

  _cli_disable = list(args.disable)
  err, overrides, taps, defaults_meta = parse_defaults(
      args.disable, defaults_reader, debug, args.architecture, args.configDir
  )
  die_on_error(err, err)

  # The providers and the defaults they hold, exactly as bits build gets them.
  overrides, taps, defaults_meta, provider_dirs, fetched = providers_and_defaults(
      args, packages, work_dir, defaults_reader, _cli_disable, overrides, taps,
      defaults_meta, parse=parse_defaults)
  announce_providers(fetched)
  apply_defaults_legacy_initdotsh(args, defaults_meta, initdotsh_explicit)

  raw_architecture = args.architecture
  args.architecture = compute_combined_arch(defaults_meta, args.defaults, raw_architecture)
  own_hash_arch = compute_own_hash_arch(defaults_meta, args.defaults, raw_architecture)

  # ── Package list resolution ────────────────────────────────────────────────
  # With --docker, as bits build --docker: the system packages and the container
  # fingerprint (own_hash packages hash it) come from the build image.
  docker = bool(getattr(args, "docker", False))
  checks = docker or host_checks
  os.makedirs(join(work_dir, "SPECS"), exist_ok=True)

  config_dir = abspath(args.configDir)
  with DockerRunner(args.dockerImage if docker else None,
                    args.docker_extra_args if docker else [],
                    extra_env={"BITS_CONFIG_DIR": "/pkgdist.bits" if docker else config_dir},
                    extra_volumes=[config_dir + ":/pkgdist.bits:ro"] if docker else [],
                    platform=getattr(args, "dockerPlatform", None)) as run:
    def _check(pkg, cmd):
      if not checks:
        return 0, ""
      with tempfile.TemporaryDirectory(prefix="bits_status_check_") as tmp:
        return run(cmd, cwd=tmp)

    system_packages, own_packages, failed, valid_defaults = get_package_list(
        packages                = packages,
        specs                   = specs,
        config_dir               = args.configDir,
        prefer_system            = bool(getattr(args, "preferSystem", False)) and checks,
        no_system                = getattr(args, "noSystem", None) if checks else "*",
        architecture            = raw_architecture,
        disable                 = args.disable,
        force_rebuild           = args.force_rebuild,
        defaults                = args.defaults,
        perform_prefer_check      = _check,
        perform_requirement_check = _check,
        perform_validate_defaults = lambda spec: validate_defaults(spec, args.defaults),
        overrides               = overrides,
        taps                    = taps,
        log                     = debug,
        provider_dirs           = provider_dirs,
        defaults_meta           = defaults_meta,
    )

    # As build: from the container, or from this host when it is a bits image.
    rc, out = run("cat /opt/bits/container-fingerprint.hash 2>/dev/null || true")
    fingerprint = out.strip() if rc == 0 else ""

  if system_packages:
    info("Taken from the system: %s", ", ".join(sorted(system_packages)))
  own = sorted(p for p, s in specs.items() if s.get("own_hash"))
  if docker and own and not fingerprint:
    warning("%s has no readable /opt/bits/container-fingerprint.hash: the hashes of "
            "%s are not those of a build in it", args.dockerImage, ", ".join(own))
  for p in own:   # as bits build: the build environment, and the build-type-neutral arch
    specs[p]["container_fingerprint"] = fingerprint
    specs[p]["_own_hash_arch"] = own_hash_arch
  return dict(specs=specs, packages=packages, work_dir=work_dir,
              branch_basename=branch_basename, branch_stream=branch_stream,
              raw_architecture=raw_architecture, failed=failed,
              defaults_meta=defaults_meta, provider_dirs=provider_dirs, taps=taps)
