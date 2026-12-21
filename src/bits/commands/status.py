# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The `bits status` command: where each package of a build would come from,
as a table or as JSON."""

from __future__ import annotations

import json
import os
import shutil
import sys
from glob import glob
from os.path import abspath, basename, join
from pathlib import Path
from typing import Dict, List

from bits.arch import SHARED_ARCH
from bits.commands.shared_options import _add_container_engine
from bits.scm.git import Git
from bits.log import debug, warning
from bits.scm.sl import Sapling
from bits import plan
from bits.status import (
    ALREADY_INSTALLED, BUILD_FROM_SOURCE, FROM_REMOTE_STORE, FROM_STORE, HASH_UNKNOWN,
    LOCAL_CHECKOUT, LOCAL_CHECKOUT_UNCHANGED, NOT_NEEDED, SYMLINK_FROM_DEPLOYMENT, _ANSI, _RESET,
    _STATE_LABEL, _classify, _fetch_refs_with_clone, _local_build, _try_populate_refs, resolve_specs)
from bits.utilities import is_virtual_package, topological_sort
from copy import deepcopy
import concurrent.futures


def add_status_arguments(subparsers, ctx):
  """`bits status` — show what bits build would do for each package."""
  status_parser = subparsers.add_parser(
      "status",
      help="show what bits build would do for each package (dry run)",
      description=(
          "Resolve the full dependency tree for the requested package(s) and "
          "report what bits build would do for each package without actually "
          "building anything.  Each package is classified as: already_installed, "
          "from_store (local tarball), from_remote_store (remote tarball, requires "
          "--check-store), local_checkout (development package, will rebuild), "
          "local_checkout_unchanged (development package, nothing changed), "
          "symlink_from_deployment (matching deployed package), "
          "build_from_source (will compile), or hash_unknown (the hash could not be "
          "computed; run with --debug to see why)."
      ),
  )

  # Options for the status subcommand
  status_parser.add_argument(
      "pkgname", metavar="PACKAGE", nargs="+",
      help="One or more packages to resolve (including all dependencies).",
  )
  ctx.defaults(status_parser,
               help="Use defaults from CONFIGDIR/defaults-%(metavar)s.sh.")
  ctx.architecture(status_parser,
                   help=("Target architecture. Default is the current system architecture, "
                         "which is '%(default)s'."))
  ctx.work_dir(status_parser,
               help="The bits work directory to inspect. Default '%(default)s'.")
  ctx.config_dir(status_parser,
                 help="The directory containing build recipes. Default '%(default)s'.")
  ctx.search_path(status_parser)
  ctx.chdir(status_parser,
            help=("Change to the specified directory before doing anything. "
                  "Default '%(default)s'."))
  status_parser.add_argument(
      "--reference-sources", dest="referenceSources", metavar="MIRRORDIR",
      default="%(workDir)s/MIRROR",
      help=("Directory where reference git repos are cached. "
            "'%%(workDir)s' will be substituted. Default '%(default)s'."),
  )
  status_parser.add_argument(
      "--flavour", "--flavor", "--set", dest="flavours", action="append",
      default=[], metavar="NAME[=VALUE]",
      help="Same as `bits build --set`; pass the build's values (e.g. "
           "release=LCG_110) for the same package hashes.")
  status_parser.add_argument(
      "--no-local", dest="noDevel", metavar="PACKAGE", default=[],
      action="append",
      help=("Do not treat the named package as a local checkout even if a "
            "matching directory exists in the current directory. "
            "May be repeated or comma-separated."),
  )
  status_parser.add_argument(
      "--force-tracked", dest="forceTracked", default=False, action="store_true",
      help="Ignore all local checkouts; treat every package as remote.",
  )
  status_parser.add_argument(
      "--disable", dest="disable", metavar="PACKAGE", default=[],
      action="append",
      help="Disable the given package(s) from the build. May be repeated.",
  )
  status_parser.add_argument(
      "--force-rebuild", dest="force_rebuild", metavar="PACKAGE", default=[],
      action="append",
      help="Force a rebuild status for the given package(s). May be repeated.",
  )
  status_parser.add_argument(
      "-u", "--fetch-repos", dest="fetchRepos", action="store_true", default=True,
      help=("Fetch / clone reference repositories, so a branch resolves to its "
            "current commit, as bits build does (the default)."),
  )
  status_parser.add_argument(
      "--no-fetch-repos", dest="fetchRepos", action="store_false",
      help=("Use only the refs in the local mirrors (offline): a branch is its "
            "commit in the local mirror, and a package without a mirror is hashed "
            "by its tag or branch name (for a branch, maybe not a build's commit)."),
  )
  status_parser.add_argument(
      "--remote-store", dest="remote_store", metavar="STORE", default="",
      help=("Remote binary store URL. Used only when --check-store is given. "
            "Default: as for bits build, the site configuration's read store."),
  )
  status_parser.add_argument(
      "--write-store", dest="write_store", metavar="STORE", default="",
      help=("Writable binary store URL. Used to predict whether a hash-policy "
            "package will use its remote or local hash."),
  )
  status_parser.add_argument(
      "--no-remote-store", dest="no_remote_store", action="store_true", default=False,
      help="Disable any remote store (even if a default is configured).",
  )
  status_parser.add_argument(
      "--check-store", dest="checkStore", action="store_true", default=False,
      help=("Probe the remote store to detect tarballs not yet mirrored "
            "locally. Implies a network round-trip per package."),
  )
  status_parser.add_argument(
      "--symlink-packages-from", dest="symlinkPackagesFrom", metavar="DEPLOYMENT-ROOT",
      help="Report packages that bits build would link from this deployment.",
  )
  status_parser.add_argument(
      "--symlink-policy", dest="symlinkPolicy", choices=["strict", "relaxed"],
      default="strict", help="Match deployed packages by hash (strict) or path (relaxed).",
  )
  status_parser.add_argument(
      "--build-local", dest="buildLocal", metavar="PKG[,PKG...]", default="",
      help="Exclude these packages from deployment symlink selection.",
  )
  status_parser.add_argument(
      "--json", dest="json_output", action="store_true", default=False,
      help="Emit a machine-readable JSON report instead of the human-readable table.",
  )
  status_parser.add_argument(
      "--why", dest="why", action="store_true", default=False,
      help=("For each PACKAGE, say why its hash is not the one of an earlier build "
            "(from its .meta.json): which input changed (recipe, version, sources, "
            "patches, environment, BUILD_EPOCH, a dependency), following a changed "
            "dependency down, with the commits to a recipe that changed."),
  )
  status_parser.add_argument(
      "--against", dest="against", metavar="ROOT", action="append", default=[],
      help=("With --why, compare with the builds in ROOT: a deployment "
            "(ROOT/ARCH/PACKAGE/VERSION or ROOT/PACKAGE/VERSION, as CVMFS Packages/) "
            "or one package's directory. May be repeated; the work directory is "
            "searched after them. Implies --why."),
  )
  status_system = status_parser.add_mutually_exclusive_group()
  status_system.add_argument(
      "--prefer-system", "--always-prefer-system", dest="preferSystem",
      action="store_true", default=False,
      help="As bits build: always use system packages when compatible.")
  status_system.add_argument(
      "--no-system", dest="noSystem", nargs="?", const="*", default=None,
      metavar="PACKAGES",
      help=("As bits build: never use system packages for the given, comma-separated, "
            "PACKAGES (all without a value), even if compatible."))
  status_docker = status_parser.add_argument_group(
      title="Use a Docker container",
      description="As bits build --docker: the system packages and the container "
                  "fingerprint (in the toolchain's hash) come from the container. "
                  "Without --docker, the system packages are checked on this host, "
                  "as bits build does.")
  _add_container_engine(status_docker)
  status_docker.add_argument("--docker", dest="docker", action="store_true",
                             help="Check for system packages inside a Docker container.")
  status_docker.add_argument("--docker-image", dest="dockerImage", metavar="IMAGE", default=None,
                             help=("The Docker image to use, as for the build. Implies --docker. "
                                   "By default, an image is chosen from the architecture."))
  status_docker.add_argument("--docker-extra-args", metavar="ARGLIST", default="",
                             help="Command-line arguments to pass to 'docker run'. Implies --docker.")
  return status_parser


def _tty_colour() -> bool:
  """Return True when stdout supports ANSI colour."""
  return sys.stdout.isatty() and os.environ.get("NO_COLOR", "") == ""


def _emit_table(rows: List[dict], architecture: str) -> None:
  """Print a human-readable coloured table."""
  if not rows:
    print("No packages to report.")
    return

  use_colour = _tty_colour()
  col_w = [max(len(r[k]) for r in rows) for k in ("package", "version", "state_label")]
  col_w[0] = max(col_w[0], len("Package"))
  col_w[1] = max(col_w[1], len("Version"))
  col_w[2] = max(col_w[2], len("State"))

  header = "  {:<{w0}}  {:<{w1}}  {:<{w2}}".format(
      "Package", "Version", "State",
      w0=col_w[0], w1=col_w[1], w2=col_w[2]
  )
  sep = "  " + "-" * (col_w[0] + 2 + col_w[1] + 2 + col_w[2])
  print("\nBuild plan for architecture: {}\n".format(architecture))
  print(header)
  print(sep)
  for r in rows:
    state = r["state"]
    label = r["state_label"]
    if use_colour:
      colour = _ANSI.get(state, "")
      line = "  {:<{w0}}  {:<{w1}}  {colour}{:<{w2}}{reset}".format(
          r["package"], r["version"], label,
          colour=colour, reset=_RESET,
          w0=col_w[0], w1=col_w[1], w2=col_w[2],
      )
    else:
      line = "  {:<{w0}}  {:<{w1}}  {:<{w2}}".format(
          r["package"], r["version"], label,
          w0=col_w[0], w1=col_w[1], w2=col_w[2],
      )
    print(line)
  print()

  # Summary line
  counts: Dict[str, int] = {}
  for r in rows:
    counts[r["state"]] = counts.get(r["state"], 0) + 1
  parts = []
  for state in (ALREADY_INSTALLED, SYMLINK_FROM_DEPLOYMENT, FROM_STORE, FROM_REMOTE_STORE,
                LOCAL_CHECKOUT_UNCHANGED, LOCAL_CHECKOUT, BUILD_FROM_SOURCE, NOT_NEEDED,
                HASH_UNKNOWN):
    n = counts.get(state, 0)
    if n:
      parts.append("{} {}".format(n, "not needed" if state == NOT_NEEDED
                                  else _STATE_LABEL[state].split()[0].split("(")[0].strip()))
  print("Summary: " + ", ".join(parts))


def _emit_json(rows: List[dict], architecture: str, why=None) -> None:
  """Print a machine-readable JSON report."""
  report = {
      "architecture": architecture,
      "packages": [
          {
              "package": r["package"],
              "version": r["version"],
              "hash": r.get("hash", ""),
              "state": r["state"],
              **({"source": r["source"]} if r.get("source") else {}),
          }
          for r in rows
      ],
      **({"why": why} if why is not None else {}),
  }
  print(json.dumps(report, indent=2))


def bits_status(args, parser) -> None:
  """Resolve the dependency tree and report the build state of each package."""

  # Deferred heavy imports (build/run.py pulls in jinja2, analytics, etc.)
  from bits.build.run import (
      _apply_pip_build, _apply_source_mode, _pip_build, _source_mode,
      hash_local_changes, prepare_hash_inputs, store_hook)
  from bits.build.options import defaults_store_url
  from bits.hashing import store_hashes
  from bits.build.config import BuildConfig

  source_root = getattr(args, "symlinkPackagesFrom", None)
  if source_root:
    args.symlinkPackagesFrom = abspath(os.path.expanduser(source_root))
    if not os.path.isdir(args.symlinkPackagesFrom):
      parser.error("--symlink-packages-from is not a directory: %s" %
                   args.symlinkPackagesFrom)
  symlink_cfg = BuildConfig.from_args(args)

  r = resolve_specs(args, parser, host_checks=True)
  specs, work_dir, failed = r["specs"], r["work_dir"], r["failed"]
  branch_basename, branch_stream = r["branch_basename"], r["branch_stream"]
  raw_architecture, defaults_meta = r["raw_architecture"], r["defaults_meta"]

  if failed:
    warning(
        "The following packages are listed as system requirements "
        "(status check continues without them): %s",
        ", ".join(sorted(failed))
    )

  for x in specs.values():
    x["requires"]         = [r for r in x["requires"]         if r not in args.disable]
    x["build_requires"]   = [r for r in x["build_requires"]   if r not in args.disable]
    x["runtime_requires"] = [r for r in x["runtime_requires"] if r not in args.disable]

  build_order = list(topological_sort(specs))

  # ── Devel package detection ────────────────────────────────────────────────
  if args.forceTracked:
    devel_pkgs: set = set()
  else:
    devel_candidates = (
        {basename(d) for d in glob("*") if os.path.isdir(d)}
        - frozenset(args.noDevel)
    )
    devel_pkgs = frozenset(build_order) & devel_candidates

    # Warn on case mismatches (mirroring build/run.py's die_on_error check)
    upper_candidates = {d.upper() for d in devel_candidates}
    upper_pkgs = {p for p in build_order if p.upper() in upper_candidates}
    mismatched = upper_pkgs - devel_pkgs
    if mismatched:
      warning("Checkouts named in another case, not taken (bits build stops on them): %s",
              ", ".join(sorted("%s (the package is %s)" % (d, p) for p in mismatched
                               for d in devel_candidates if d.upper() == p.upper() and d != p)))

  # As bits build: a recipe with both a git source and tarball sources keeps
  # the form the defaults' source_mode picks (tar: no clone, version identity).
  source_mode = _source_mode(defaults_meta)
  pip_build = _pip_build(defaults_meta)
  for pkg, spec in specs.items():
    spec["is_devel_pkg"] = pkg in devel_pkgs
    if spec["is_devel_pkg"]:
      spec["source"] = str(Path.cwd() / pkg)
    else:
      _apply_source_mode(spec, source_mode)
    _apply_pip_build(spec, pip_build)

    # Initialise SCM (Sapling or Git)
    use_sapling = False
    if "source" in spec:
      source_path = Path(spec["source"])
      has_sl = ((source_path / ".sl").exists()
                or (source_path / ".git" / "sl").exists())
      if has_sl and shutil.which("sl"):
        use_sapling = True
    spec["scm"] = Sapling() if use_sapling else Git()
    spec["commit_hash"] = "0"

  # ── Reference sources ──────────────────────────────────────────────────────
  reference_sources = getattr(args, "referenceSources",
                              join(work_dir, "MIRROR"))

  # ── Per-package hash computation ───────────────────────────────────────────
  # Processed in topological order so dependency hashes are available.
  rows: List[dict] = []

  # Resolve the same read/write store inputs as `bits build`. Status does not
  # write anything, but the presence of a write store changes the hash-policy
  # label selected for packages that are not reusable from the read store.
  write_store_url = (getattr(args, "write_store", "")
                     or os.environ.get("BITS_WRITE_STORE")
                     or os.environ.get("WRITE_STORE") or "")
  remote_store_url = (getattr(args, "remote_store", "")
                      or os.environ.get("BITS_REMOTE_STORE")
                      or os.environ.get("REMOTE_STORE") or "")

  # As in build: without a store from the command line or environment, the
  # one the defaults name (system: remote_store, ::rw for a writable one).
  if not remote_store_url and not getattr(args, "no_remote_store", False):
    remote_store_url, defaults_rw = defaults_store_url(defaults_meta)
    if defaults_rw and not write_store_url:
      write_store_url = remote_store_url
  if not remote_store_url and not getattr(args, "no_remote_store", False):
    from bits import site
    remote_store_url = site.read_store(raw_architecture, fallback=not write_store_url)
  if "::rw" in remote_store_url and "," in remote_store_url:
    parser.error("::rw takes one store; give several write stores with --write-store")
  if remote_store_url.endswith("::rw"):
    if write_store_url:
      parser.error("cannot specify ::rw and --write-store at the same time")
    remote_store_url = remote_store_url[:-4]
    write_store_url = remote_store_url
  if getattr(args, "no_remote_store", False):
    remote_store_url = ""
  if not remote_store_url and write_store_url:
    remote_store_url = write_store_url
  if (symlink_cfg.symlink_packages_from and symlink_cfg.symlink_policy == "relaxed"
          and write_store_url):
    parser.error("--symlink-policy relaxed cannot be combined with --write-store")

  # Optional remote store for --check-store probing
  sync_helper = None
  if getattr(args, "checkStore", False) and remote_store_url:
    try:
      from bits.store.sync import remote_from_url
      sync_helper = remote_from_url(
          remote_store_url, "", args.architecture, work_dir,
          getattr(args, "insecure", False)
      )
    except Exception as exc:
      warning("Cannot initialise remote store for --check-store: %s", exc)

  # Git refs: clone/fetch the mirrors, 8 at a time as bits build does, or
  # (--no-fetch-repos) read what they have.
  fetch_repos = getattr(args, "fetchRepos", True)
  if fetch_repos:
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
      list(pool.map(lambda p: _fetch_refs_with_clone(specs[p], reference_sources, p),
                    [p for p in build_order
                     if "source" in specs[p] and not specs[p]["is_devel_pkg"]]))

  for p in build_order:
    spec = specs[p]

    if "source" in spec and not spec["is_devel_pkg"]:
      if not fetch_repos:
        _try_populate_refs(spec, reference_sources, p)
    elif spec["is_devel_pkg"]:
        # Devel packages: read refs from the local checkout directly
      try:
        scm = spec["scm"]
        out = scm.exec(
            scm.list_refs_cmd(spec["source"]),
            directory=".",
            check=False,
            prompt=False,
        )[1]
        spec["scm_refs"] = scm.parse_refs(out)
      except Exception as exc:
        debug("%s: its refs could not be listed: %s", spec["package"], exc)
        spec.setdefault("scm_refs", {})
    else:
      spec.setdefault("scm_refs", {})

    # Devel package: compute devel_hash from local changes
    def devel(spec):
      try:
        out = spec["scm"].checked_out_commit_name(directory=spec["source"])
        spec["commit_hash"] = out.strip()
        local_hash, _ = hash_local_changes(spec)
        spec["devel_hash"] = spec["commit_hash"] + local_hash
        out = spec["scm"].branch_or_ref(directory=spec["source"])
        spec["tag"] = out.replace("/", "-")
        spec["commit_hash"] = "0"
      except Exception as exc:
        debug("Could not compute devel_hash for %s: %s", spec["package"], exc)
        spec.setdefault("devel_hash", "")

    # Resolve exactly the hash inputs that bits_build prepares before
    # store_hashes (the same function): tags/versions, templated sources and
    # patches, variables, and recipe text. Hashing the raw recipe fields
    # makes status look under a different store key from the build.
    prepare_hash_inputs(
        spec, specs, args.defaults, defaults_meta.get("variables"),
        args.configDir, branch_basename, branch_stream, devel=devel,
        default_expand_recipe=bool(defaults_meta.get("expand_recipe", False)))


  # The hashes and states as bits build plans them (plan.decide, issue #193): a
  # hash-policy package takes its local hash only when it is built, so a package
  # reused is not shown rebuilt for a build-only dependency missing here.
  reused = (ALREADY_INSTALLED, FROM_STORE, FROM_REMOTE_STORE, SYMLINK_FROM_DEPLOYMENT)
  hash_policy = any(s.get("revision_policy") == "hash" for s in specs.values())
  fallback = set() if hash_policy and not write_store_url else None
  original = deepcopy(specs) if fallback is not None else None
  if sync_helper is not None:                 # the store asked once, whatever the passes
    _listed, _list = {}, sync_helper.list_store_tarballs
    sync_helper.list_store_tarballs = lambda a, h: (_listed[(a, h)] if (a, h) in _listed
                                                    else _listed.setdefault((a, h), _list(a, h)))
  wanted = {n.lower() for n in args.pkgname}
  targets = [p for p in build_order if p.lower() in wanted] or build_order[-1:]

  def statuses(fallback):
    rows, hash_error_pkgs, status_write_store = [], [], bool(write_store_url)
    for p in build_order:
      spec = specs[p]
      # Compute build hashes (same as bits_build main loop)
      consider_relocation = (
          raw_architecture.startswith("osx")
          and spec.get("architecture") != SHARED_ARCH
      )
      try:
        store_hook(p, specs, args.defaults[0])
        store_hashes(p, specs, consider_relocation=consider_relocation)
        debug("Status hashes for %s: remote %s; local %s", p,
              spec.get("remote_revision_hash", "?"),
              spec.get("local_revision_hash", "?"))
      except Exception as exc:
        debug("Hash computation failed for %s: %s", p, exc)
        hash_error_pkgs.append(p)
        rows.append({
            "package":     spec.get("package", p),
            "version":     spec.get("version", "?"),
            "hash":        "",
            "state":       HASH_UNKNOWN,
            "state_label": _STATE_LABEL[HASH_UNKNOWN],
        })
        continue

      # Assign the final hash (mirrors the logic in bits_build after symlink scan)
      if "force_revision" in spec:
        spec["hash"] = spec["remote_revision_hash"]
        spec["revision"] = spec["force_revision"]     # its install dir, as the build names it
      else:
        spec["hash"] = spec["remote_revision_hash"]
        spec["revision"] = "1"
        if not status_write_store:
          local = _local_build(spec, work_dir, args.architecture)
          if local:
            spec["revision"], spec["hash"] = local
          elif spec["is_devel_pkg"]:
            spec["hash"] = spec["local_revision_hash"]

      state = _classify(spec, work_dir, args.architecture, sync_helper,
                        write_store=status_write_store, symlink_cfg=symlink_cfg,
                        fallback=fallback is None or p in fallback)
      if (state == BUILD_FROM_SOURCE and not status_write_store
              and "force_revision" not in spec):
        spec["hash"] = spec["local_revision_hash"]
      if spec["is_devel_pkg"]:
          # Build disables remote writes after reaching a development package.
        status_write_store = False
      version_str = spec.get("version", "?")
      if spec["is_devel_pkg"]:
        version_str = "{} (dev)".format(version_str)

      rows.append({
          "package":     spec.get("package", p),
          "version":     version_str,
          "hash":        spec.get("hash", ""),
          "state":       state,
          "state_label": _STATE_LABEL[state],
          "source": spec.get("symlink_source") if state == SYMLINK_FROM_DEPLOYMENT else None,
      })
    return rows, hash_error_pkgs

  while True:
    rows, hash_error_pkgs = statuses(fallback)
    states = {r["package"]: (plan.INSTALLED if r["state"] in reused else plan.BUILD) for r in rows}
    need = (set(build_order) if getattr(symlink_cfg, "fetch_build_requires", False)
            else plan.needed(build_order, specs, states, targets))
    if not getattr(args, "initdotshFromModules", True):   # legacy init.sh sources them all
      need = plan.sourced_needed(build_order, specs, states, need)
    more = set() if fallback is None else {
        r["package"] for r in rows if r["package"] in need and r["state"] == BUILD_FROM_SOURCE
        and specs[r["package"]].get("_revision_policy_hash_injected")
        and not is_virtual_package(specs[r["package"]])} - fallback
    if not more:
      break
    fallback |= more
    specs.clear()                              # afresh: the next pass hashes them again
    specs.update(deepcopy(original))
  for r in rows:                               # as the plan says: neither fetched nor built
    if r["package"] not in need and r["state"] in (BUILD_FROM_SOURCE, FROM_STORE, FROM_REMOTE_STORE):
      users = [q for q in build_order if q in need and states.get(q) in plan.REUSED
               and r["package"] in (specs[q].get("full_requires") or specs[q].get("requires") or ())]
      r["state"] = NOT_NEEDED
      r["state_label"] = _STATE_LABEL[NOT_NEEDED] + ("  (build-only, for reused %s%s)" % (
          ", ".join(users[:3]), ", ..." if len(users) > 3 else "") if users else "")

  if hash_error_pkgs:
    warning(
        "Hash computation failed for %d package(s): %s\n"
        "These packages are listed as '%s'; run with --debug to see why.",
        len(hash_error_pkgs), ", ".join(hash_error_pkgs), HASH_UNKNOWN,
    )

  why = None
  if getattr(args, "why", False) or getattr(args, "against", None):
    from bits.explain import why as explain_why
    why = explain_why(args, specs)
  if getattr(args, "json_output", False):
    _emit_json(rows, args.architecture, why)
  else:
    _emit_table([r for r in rows if not r["package"].startswith("defaults-")],
                args.architecture)
    if why:
      from bits.explain import format_text
      print("\nWhy:\n" +"\n".join(line for tree in why for line in format_text(tree)))
