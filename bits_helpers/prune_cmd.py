# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The `bits prune` command: free disk space in a work directory, by age or
until enough is free, with the retention rules of cleanup.py."""

import argparse
import sys
import time
from os.path import abspath, exists

from bits_helpers.cleanup import (
    _free_bytes, _in_use, _list_all_sentinels, _list_sentinels, _pressure_order,
    _remove_leftovers, _report_dangling, _try_evict, adopt_unsentinelled, retention_sweep)
from bits_helpers.log import debug, info, warning


def _days(text):
  """A number of days, 0 or more."""
  try:
    v = float(text)
  except ValueError:
    v = -1.0
  if not v >= 0 or v == float("inf"):          # also nan
    raise argparse.ArgumentTypeError("%r is not a number of days" % text)
  return v


def add_prune_arguments(subparsers, ctx):
  """`bits prune` — evict stale packages from a persistent workDir."""
  cleanup_parser = subparsers.add_parser(
      "prune",
      help="evict stale packages from a persistent workDir (was: cleanup)",
      description=(
          "Evict packages from the persistent build workDir whose sentinel files "
          "have not been touched within the configured age window, and/or free space "
          "when disk usage exceeds a threshold (least-recently-used first). "
          "Safe to run concurrently with active build jobs."
      ),
  )
  # Options for the cleanup subcommand
  ctx.work_dir(cleanup_parser,
               help="Persistent bits work directory to clean. Default: %(default)s.")
  ctx.architecture(cleanup_parser,
                   help="Architecture sub-directory to scan. Default: %(default)s.")
  ctx.arch_defaults(cleanup_parser)
  cleanup_parser.add_argument("--max-age", dest="maxAgeDays", type=float, default=7.0, metavar="DAYS",
                              help=("Evict packages whose sentinel has not been touched in more than "
                                    "DAYS days. Default: %(default)s. Set to 0 to disable age-based "
                                    "eviction (only disk-pressure mode runs)."))
  cleanup_parser.add_argument("--min-free", dest="minFreeGb", type=float, default=None, metavar="GIB",
                              help=("When free space on the workDir filesystem is below GIB gibibytes, "
                                    "evict least-recently-used packages until the threshold is met. "
                                    "Disabled by default; set a value to enable disk-pressure eviction."))
  cleanup_parser.add_argument("--all-architectures", dest="allArchitectures", action="store_true",
                              default=False,
                              help=("Evict from every architecture under WORKDIR/.packages, as one "
                                    "list (instead of -a's): also shared (share) and own-hash packages."))
  cleanup_parser.add_argument("--leftovers", dest="leftovers", action="store_true", default=False,
                              help=("First remove what failed builds and jobs left: BUILD/<hash> and "
                                    "INSTALLROOT/<hash> whose build has not run, and tmp/ entries not "
                                    "written, in --keep-recent days (1 at least). Installed packages "
                                    "are untouched."))
  cleanup_parser.add_argument("--stored-tarballs", dest="storedTarballs", type=_days, nargs="?",
                              const=-1.0, default=None, metavar="DAYS",
                              help=("Remove every local store tarball the write store has (see "
                                    "--assume-stored), its package installed or not, once not used in "
                                    "DAYS days (without DAYS, --keep-recent's; 1 at least): the installed "
                                    "tree and the store serve without it."))
  cleanup_parser.add_argument("--assume-stored", dest="assumeStored", action="store_true", default=False,
                              help=("Take every local store tarball as in the write store, also those "
                                    "bits has not marked so (from before it marked them): for a host whose "
                                    "builds always upload. Otherwise one only here is never removed."))
  cleanup_parser.add_argument("--keep-recent", dest="keepRecentDays", type=float, default=2.0,
                              metavar="DAYS",
                              help=("Disk pressure never evicts a package used in the last DAYS days; "
                                    "it stops short of --min-free instead, with a warning. "
                                    "Default: %(default)s; 0 for none."))
  cleanup_parser.add_argument("--disk-pressure-only", dest="diskPressureOnly", action="store_true",
                              default=False,
                              help="Run only disk-pressure eviction; skip age-based eviction.")
  cleanup_parser.add_argument("--retain", dest="retain", action="store_true", default=False,
                              help=("Manifest-rooted retention sweep over ALL architectures in the "
                                    "workDir. Keeps the packages of the newest --keep-builds local build "
                                    "manifests per architecture (the latest iterations, including failed "
                                    "ones) and certified packages NOT yet published to CVMFS; evicts "
                                    "content that is safe upstream — uploaded to the store, in the "
                                    "verified signed manifest AND recorded as published to CVMFS — plus "
                                    "superseded old attempts, orphan store tarballs, BUILD dirs and "
                                    "dangling links. Per-architecture fail-closed: an arch whose signed "
                                    "manifest cannot be fetched/verified is skipped entirely."))
  cleanup_parser.add_argument("--keep-builds", dest="keepBuilds", type=int, default=2, metavar="N",
                              help="With --retain: keep the newest %(metavar)s build manifests per "
                                   "architecture. Default %(default)s.")
  ctx.remote_store(cleanup_parser, dest="retainStore", default=None,
                   help=("With --retain: remote store to reconstruct the signed common "
                         "manifests from, one per architecture found on disk (plus 'shared') — "
                         "same derivation as bits build's signed reuse. http(s) and b3:///s3:// "
                         "forms accepted."))
  cleanup_parser.add_argument("--trust-manifest", dest="trustManifests", metavar="PATH|URL",
                              action="append", default=[],
                              help=("With --retain: explicit signed common manifest(s) in addition to (or "
                                    "instead of) --store derivation (repeatable; URLs are fetched with "
                                    "their .sig)."))
  cleanup_parser.add_argument("--mark-published-from", dest="markPublishedFrom", metavar="PATH|URL",
                              default=None,
                              help=("With --retain: backfill CVMFS publish markers (.published/) from a "
                                    "cvmfs-status.json publish record before sweeping, so released "
                                    "content becomes evictable."))
  cleanup_parser.add_argument("--grace-days", dest="graceDays", type=float, default=1.0, metavar="DAYS",
                              help="With --retain: never evict anything modified more recently than "
                                   "%(metavar)s days ago. Default %(default)s.")
  cleanup_parser.add_argument("-n", "--dry-run", dest="dryRun", action="store_true", default=False,
                              help="Print what would be evicted without actually removing anything.")
  return cleanup_parser


def doCleanup(args, parser):
  """Dispatch target for ``bits cleanup``."""
  work_dir    = abspath(args.workDir)
  arch        = args.architecture
  max_age     = getattr(args, "maxAgeDays", None)
  min_free_gb = getattr(args, "minFreeGb", None)
  dry_run     = getattr(args, "dryRun", False)
  disk_only   = getattr(args, "diskPressureOnly", False)

  if not exists(work_dir):
    info("workDir %s does not exist — nothing to clean", work_dir)
    sys.exit(0)

  # Manifest-rooted retention mode: standalone sweep, then exit.
  if getattr(args, "retain", False):
    sys.exit(retention_sweep(args, parser))

  all_archs = getattr(args, "allArchitectures", False)
  keep_recent = max(0.0, getattr(args, "keepRecentDays", 2.0) or 0.0)
  assume_stored = getattr(args, "assumeStored", False)
  leftovers = getattr(args, "leftovers", False)
  stored_tarballs = getattr(args, "storedTarballs", None)
  if stored_tarballs is not None and stored_tarballs < 0:
    stored_tarballs = keep_recent             # --stored-tarballs without DAYS (its const)
  _in_use(work_dir, prune=not dry_run)          # the in-use files of builds gone
  adopt_unsentinelled(work_dir, dry_run)
  if leftovers or stored_tarballs is not None:
    before = _free_bytes(work_dir)
    n = _remove_leftovers(work_dir, keep_recent, dry_run, assume_stored, leftovers,
                          stored_tarballs)
    info("Leftovers%s: %d %s",
         " and stored tarballs" if stored_tarballs is not None else " of failed builds and jobs", n,
         "would be removed (dry-run)" if dry_run else "removed, %.1f GiB freed"
         % ((_free_bytes(work_dir) - before) / 1024 ** 3))
    if not dry_run:
      _report_dangling(work_dir)
  entries = _list_all_sentinels(work_dir) if all_archs else _list_sentinels(work_dir, arch)
  if not entries:
    info("No package sentinels found under %s/.packages/%s", work_dir,
         "*" if all_archs else arch)
    sys.exit(0)

  evicted = 0
  freed   = 0

  # ── Disk-pressure eviction (LRU — oldest sentinel first) ──────────────
  if min_free_gb is not None:
    threshold = int(min_free_gb * 1024 ** 3)
    free = _free_bytes(work_dir)
    if free < threshold:
      info("Disk pressure: %.1f GiB free < %.1f GiB threshold — "
           "evicting LRU packages", free / 1e9, min_free_gb)
      for entry in _pressure_order(entries, keep_recent):
          # a dry run frees nothing: count what it would have
        free = _free_bytes(work_dir) + (freed if dry_run else 0)
        if free >= threshold:
          break
        freed_bytes = _try_evict(entry, dry_run, assume_stored)
        if freed_bytes is not None:
          evicted += 1
          freed += freed_bytes
          entries.remove(entry)
      else:
        free = _free_bytes(work_dir)
      if free < threshold and not dry_run:
        warning("Disk pressure: %.1f GiB free, short of %.1f GiB; packages used in the "
                "last %g day(s) (--keep-recent) and those a running build holds are kept",
                free / 1024 ** 3, min_free_gb, keep_recent)
    else:
      debug("Disk OK: %.1f GiB free (threshold %.1f GiB)",
            free / 1e9, min_free_gb)

  # ── Age-based eviction ────────────────────────────────────────────────
  if not disk_only and max_age:  # max_age=0 or None → age-based eviction disabled
    cutoff = time.time() - max_age * 86400
    for entry in list(entries):
      if entry.mtime >= cutoff:
        break   # list is sorted oldest-first; nothing older follows
      freed_bytes = _try_evict(entry, dry_run, assume_stored)
      if freed_bytes is not None:
        evicted += 1
        freed += freed_bytes

  if evicted and not dry_run:
    _report_dangling(work_dir)
  if evicted:
    info("Evicted %d package(s), freed %.1f MiB%s",
         evicted, freed / 1e6, " (dry-run)" if dry_run else "")
  else:
    info("Nothing to evict%s", " (dry-run)" if dry_run else "")
