# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The checksum side of a build: which mode applies while sources are downloaded,
and the phase after the build that prints or writes the checksums of the sources
and patches of the packages built."""

from os.path import exists, join

from bits_helpers.checksum import (checksum_file as compute_checksum_file,
                                   enforcement_mode as checksum_enforcement_mode,
                                   write_checksums_enabled)
from bits_helpers.log import banner, debug, info, warning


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
