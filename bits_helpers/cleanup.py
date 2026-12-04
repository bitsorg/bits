# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""bits cleanup — evict stale packages from a persistent build workDir.

Sentinel files
--------------
Every package installed by bits (or used as a dependency) is tracked via a
sentinel file at::

    workDir/.packages/<arch>/[<family>/]<package>/<version>

beside the install tree it stands for (workDir/<arch>/[<family>/]<package>/<version>,
<arch> the effective one: share, an own-hash architecture).

The sentinel's ``mtime`` records the last time the package was touched —
either built from source or pulled in as a transitive dependency of a
subsequent build.  Transitive touching ensures that a dependency that has not
been built directly in N days is not evicted while a dependent package that
*was* built recently still references it.

The cleanup command supports two eviction modes, which may be combined:

* **Age-based** (``--max-age N``): remove packages whose sentinel ``mtime``
  is older than N days.  Intended to be run as a nightly cron job on the
  build runner host.
* **Disk-pressure** (``--min-free G``): when free space on the workDir
  filesystem drops below G GiB, remove least-recently-used packages (oldest
  sentinel first) until the threshold is satisfied.  Intended to be called
  as a pre-build hook in the CI pipeline.

Concurrency safety
------------------
A build records each tree it touches in its own file under ``workDir/.in-use/``,
on which it holds a shared ``flock`` until it exits (crash, kill or OOM
included: the OS releases it). Eviction takes an exclusive lock on the
sentinel, then skips what a held in-use file lists; the retention sweep keeps
those trees and their hashes. A file no process holds is stale and removed.
Multiple concurrent build jobs from the same community are fully supported.
"""

import atexit
import fcntl
import glob
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from os.path import abspath, basename, dirname, exists, join
from typing import List, NamedTuple, Optional

from bits_helpers.log import debug, error, info, warning


# ---------------------------------------------------------------------------
# Sentinel helpers — used by both cleanup.py and build.py
# ---------------------------------------------------------------------------

def sentinel_path(work_dir: str, architecture: str, package: str, version: str,
                  family: str = "") -> str:
    """The sentinel of the install tree <arch>/[<family>/]<package>/<version>."""
    return join(abspath(work_dir), ".packages", architecture, *([family] if family else []),
                package, version)


def touch_sentinel(work_dir: str, architecture: str, package: str, version: str,
                   record_size: bool = False, family: str = "") -> None:
    """Create or update the sentinel for *package*/*version*.

    Updates the sentinel's ``mtime`` to *now* so that the cleanup command
    counts this package as recently used.  A brief shared flock is held
    during the touch to prevent a concurrent cleanup from evicting the
    package at the exact moment we are registering it.

    When *record_size* is true (call this from the build/install path, once),
    the package's disk usage is computed and written as the sentinel's content
    so that the cleanup command can read it back instead of walking the whole
    install tree on every invocation.  Transitive "package was used" touches
    leave *record_size* false: they only bump the mtime and preserve any
    previously recorded size.

    Safe to call from multiple concurrent processes — the flock, the optional
    rewrite and the ``utime`` call are all done while holding the lock.
    """
    path = sentinel_path(work_dir, architecture, package, version, family)
    os.makedirs(dirname(path), exist_ok=True)
    try:
        with open(path, "a+") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
                if record_size:
                    # Compute du once, here, and cache it.
                    pkg_dir = _install_dir(path)
                    size_bytes = _du(pkg_dir) if exists(pkg_dir) else 0
                    fh.seek(0)
                    fh.truncate()
                    fh.write("%d\n" % size_bytes)
                    fh.flush()
                os.utime(path, None)          # set mtime = now
                _record_in_use(work_dir, _split_sentinel(path)[1])
                fcntl.flock(fh, fcntl.LOCK_UN)
            except BlockingIOError:
                _record_in_use(work_dir, _split_sentinel(path)[1])   # a cleanup may only be checking
                # Cleanup is about to evict this package — log and carry on.
                # The build will fail shortly with a "not found" error, which
                # is the correct outcome when a package has been evicted.
                warning(
                    "Cannot touch sentinel for %s/%s — eviction may be in progress",
                    package, version,
                )
    except OSError as exc:
        warning("Could not update sentinel for %s/%s: %s", package, version, exc)


def _read_cached_size(sentinel_file: str) -> Optional[int]:
    """Return the disk usage recorded in a sentinel, or None if unavailable.

    Tolerates empty / legacy / partially-written sentinels by returning None,
    so callers fall back to computing the size on demand.
    """
    try:
        with open(sentinel_file) as fh:
            return int(fh.readline().strip())
    except (OSError, ValueError):
        return None


IN_USE = ".in-use"     # workDir/.in-use/<file>: one per running build
_in_use_files = {}      # work dir -> this process's in-use file, held while it runs
_in_use_lock = threading.Lock()    # builder threads touch concurrently


@atexit.register
def _close_in_use() -> None:
    """The in-use files closed at exit, their locks with them (not left to the collector)."""
    with _in_use_lock:
        files = list(_in_use_files.values())
        _in_use_files.clear()
    for fh in files:
        fh.close()


def _record_in_use(work_dir: str, rel: str) -> None:
    """Add *rel* (<arch>/[<family>/]<pkg>/<ver>) to this process's in-use file."""
    work = abspath(work_dir)
    with _in_use_lock:
        _append_in_use(work, rel)


def _append_in_use(work: str, rel: str) -> None:
    fh, new = _in_use_files.get(work), None
    try:
        if fh is None:
            d = join(work, IN_USE)
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=d, prefix=".new-")
            fh = new = os.fdopen(fd, "a")
            fcntl.flock(fh, fcntl.LOCK_SH)    # before it is named: never seen unheld
            os.rename(tmp, join(d, basename(tmp)[len(".new-"):]))
            _in_use_files[work], new = fh, None
        fh.write(rel + "\n")
        fh.flush()
    except OSError as exc:
        if new is not None:                   # not kept: neither left open nor on disk
            new.close()
            try:
                os.unlink(tmp)
            except OSError:
                pass
        warning("Could not record %s as in use: %s", rel, exc)


def _in_use(work_dir: str, prune: bool = False) -> set:
    """The trees running builds use (what their held in-use files list). With
    *prune*, an in-use file no process holds is removed."""
    d = join(abspath(work_dir), IN_USE)
    live = set()
    for name in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if name.startswith("."):
            continue
        try:
            fh = open(join(d, name), "r+")    # NFS grants LOCK_EX only on a writable fd
        except OSError:
            continue
        with fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:               # held, or not lockable here: live either way
                live.update(line.strip() for line in fh if line.strip())
                continue
            if prune:
                _unlink_quiet(join(d, name))
    return live


# ---------------------------------------------------------------------------
# Package inventory
# ---------------------------------------------------------------------------

class _SentinelEntry(NamedTuple):
    sentinel_path: str          # full path to the sentinel file
    pkg_dir: str                # full path to the installed package directory
    mtime: float                # sentinel mtime (seconds since epoch)
    size_bytes: Optional[int]   # cached disk usage, or None if not recorded yet


def _resolve_size(entry: "_SentinelEntry") -> int:
    """Return the package size, using the cached value or computing it on demand.

    Only ever called on the eviction path, so a cache miss (legacy sentinel)
    walks the tree for at most the handful of packages actually being evicted —
    never for the whole inventory.
    """
    if entry.size_bytes is not None:
        return entry.size_bytes
    return _du(entry.pkg_dir) if exists(entry.pkg_dir) else 0


def _du(path: str) -> int:
    """Return total disk usage of *path* in bytes (best-effort, follows symlinks)."""
    total = 0
    try:
        for dirpath, _dirs, filenames in os.walk(path):
            for fname in filenames:
                fp = join(dirpath, fname)
                try:
                    total += os.path.getsize(fp)
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _split_sentinel(path: str):
    """(work dir, path below .packages/) of a sentinel."""
    marker = os.sep + ".packages" + os.sep
    work, _, rel = path.rpartition(marker)
    return work or os.sep, rel


def _install_dir(path: str) -> str:
    """The install tree a sentinel stands for: the same path, without .packages/."""
    work, rel = _split_sentinel(path)
    return join(work, rel)


def _list_sentinels(work_dir: str, architecture: str) -> List[_SentinelEntry]:
    """Return all known packages sorted by mtime ascending (oldest first)."""
    sentinel_root = join(abspath(work_dir), ".packages", architecture)
    entries = []
    for root, dirs, files in os.walk(sentinel_root):   # [<family>/]<pkg>/<version>
        dirs.sort()
        for version in sorted(files):
            spath = join(root, version)
            if os.path.relpath(spath, sentinel_root).count(os.sep) not in (1, 2):
                continue
            try:
                mtime = os.path.getmtime(spath)
            except OSError:
                continue
            # Read the size the build recorded in the sentinel. Do NOT walk the
            # install tree here: sizes are only needed for packages we actually
            # evict, so we defer that to _resolve_size on the eviction path.
            entries.append(_SentinelEntry(
                sentinel_path=spath,
                pkg_dir=_install_dir(spath),
                mtime=mtime,
                size_bytes=_read_cached_size(spath),
            ))

    entries.sort(key=lambda e: e.mtime)
    return entries


def _list_all_sentinels(work_dir: str) -> List[_SentinelEntry]:
    """Every architecture's packages under .packages, oldest first."""
    root = join(abspath(work_dir), ".packages")
    try:
        archs = sorted(d for d in os.listdir(root) if os.path.isdir(join(root, d)))
    except OSError:
        return []
    entries = [e for arch in archs for e in _list_sentinels(work_dir, arch)]
    entries.sort(key=lambda e: e.mtime)
    return entries


def _pressure_order(entries: List[_SentinelEntry], keep_recent_days: float,
                    now: Optional[float] = None) -> List[_SentinelEntry]:
    """What disk pressure may evict, in order: not used in *keep_recent_days*; the
    most whole days since last use first and, within as many, the biggest first
    (the recorded size; a legacy sentinel without one counts as 0)."""
    now = now or time.time()
    old = [e for e in entries if e.mtime < now - keep_recent_days * 86400]
    return sorted(old, key=lambda e: (-int((now - e.mtime) // 86400), -(e.size_bytes or 0)))


# ---------------------------------------------------------------------------
# Leftovers: what failed builds and jobs left behind
# ---------------------------------------------------------------------------

_HASH = re.compile(r"[0-9a-f]{40}")
LEFTOVER_MIN_DAYS = 1.0     # a CI job runs 24 h at most: older is no running job's
_DOOMED = re.compile(r"[0-9a-f]{40}\.bits-prune-\d+")   # a removal cut short


def _newest_mtime(path: str, depth: int = 2) -> Optional[float]:
    """The newest mtime of *path* and what lies *depth* levels below it."""
    try:
        newest = os.lstat(path).st_mtime
    except OSError:
        return None
    if depth and os.path.isdir(path) and not os.path.islink(path):
        try:
            names = os.listdir(path)
        except OSError:
            return newest
        for name in names:
            t = _newest_mtime(join(path, name), depth - 1)
            if t is not None and t > newest:
                newest = t
    return newest


def _leftovers(work_dir: str, keep_recent_days: float, now: Optional[float] = None,
               assume_stored: bool = False, builds: bool = True,
               stored_tarballs: Optional[float] = None):
    """[(last written, path)], oldest first: the BUILD/<hash> and INSTALLROOT/<hash>
    a failed build kept, the tmp/ entries of jobs and the TARS/<arch>/store/<h2>/<hash>
    of no installed package, none written in *keep_recent_days* (a build's activity is
    its BUILD/<hash>/log); without *builds*, none of them. With *stored_tarballs* (days),
    also any tarball not written in that many days. Only tarballs the store has."""
    now = now or time.time()
    cutoff = now - keep_recent_days * 86400
    tar_cutoff = None if stored_tarballs is None else now - stored_tarballs * 86400
    root = abspath(work_dir)
    out = []
    for sub in ("BUILD", "INSTALLROOT", "tmp") if builds else ():
        top = join(root, sub)
        try:
            names = os.listdir(top)
        except OSError:
            continue
        for name in names:
            path = join(top, name)
            if os.path.islink(path) or not os.path.isdir(path):
                continue
            if _DOOMED.fullmatch(name):
                out.append((0.0, path))
                continue
            if sub != "tmp" and not _HASH.fullmatch(name):
                continue
            t = _newest_mtime(path)
            log = join(root, "BUILD", name, "log")
            if sub != "tmp" and exists(log):
                t = max(t or 0.0, os.path.getmtime(log))
            if t is not None and t < cutoff:
                out.append((t, path))
    installed = None
    for path in glob.glob(join(root, "TARS", "*", "store", "*", "*")):
        name = basename(path)
        if os.path.islink(path) or not os.path.isdir(path):
            continue
        if _DOOMED.fullmatch(name):
            out.append((0.0, path))
            continue
        if not _HASH.fullmatch(name):
            continue
        t = _newest_mtime(path)
        if t is None or not _stored(path, assume_stored):
            continue
        if installed is None:
            installed = _installed_hashes(root) if builds else set()
        orphan = builds and name not in installed and t < cutoff
        if orphan or (tar_cutoff is not None and t < tar_cutoff):
            out.append((t, path))
    return sorted(out)


def _remove_leftovers(work_dir: str, keep_recent_days: float, dry_run: bool,
                      assume_stored: bool = False, builds: bool = True,
                      stored_tarballs: Optional[float] = None) -> int:
    """Remove _leftovers(), never one written in the last LEFTOVER_MIN_DAYS. Each is
    renamed first, then checked again: one a build began on since is put back."""
    root = os.path.realpath(work_dir)
    removed = 0
    for t, path in _leftovers(root, max(keep_recent_days, LEFTOVER_MIN_DAYS),
                              assume_stored=assume_stored, builds=builds,
                              stored_tarballs=None if stored_tarballs is None
                              else max(stored_tarballs, LEFTOVER_MIN_DAYS)):
        what = os.path.relpath(path, root)
        days = (time.time() - t) / 86400 if t else 0
        if dry_run:
            info("dry-run: would remove %s  (%.0f days old)", what, days)
            removed += 1
            continue
        doomed = path if _DOOMED.fullmatch(basename(path)) else "%s.bits-prune-%d" % (path, os.getpid())
        try:
            if doomed != path:
                os.rename(path, doomed)
        except OSError:
            continue
        if t and (_newest_mtime(doomed) or 0.0) > t:
            try:
                os.rename(doomed, path)       # a build began on it: give it back
            except OSError:
                warning("%s was written while being removed; left as %s", what, doomed)
            continue
        info("Removing %s  (%.0f days old)", what, days)
        shutil.rmtree(doomed, ignore_errors=True)
        removed += 1
    if not dry_run:
        _unlink_dangling(join(root, "BUILD", "*-latest*"))
    return removed


# ---------------------------------------------------------------------------
# Eviction
# ---------------------------------------------------------------------------

def _work_dir_of(entry: _SentinelEntry) -> str:
    """WORK of WORK/.packages/<arch>/[<family>/]<pkg>/<ver>."""
    return _split_sentinel(entry.sentinel_path)[0]


IN_STORE = ".in-store"       # in a TARS/<arch>/store/<h2>/<hash>/: the write store has it


def mark_in_store(work_dir: str, architecture: str, spec_hash: str) -> None:
    """After an upload to the write store (or its finding the tarball there)."""
    from bits_helpers.utilities import resolve_store_path
    d = join(abspath(work_dir), resolve_store_path(architecture, spec_hash))
    if os.path.isdir(d):
        try:
            with open(join(d, IN_STORE), "w"):
                pass
        except OSError:
            pass


def _stored(d: str, assume_stored: bool) -> bool:
    return assume_stored or exists(join(d, IN_STORE))


def _package_tarballs(entry: _SentinelEntry, assume_stored: bool = False) -> List[str]:
    """TARS/<arch>/store/<h2>/<hash> of the installed package (its .build-hash) that
    the store has: one only here is kept."""
    try:
        with open(join(entry.pkg_dir, ".build-hash")) as fh:
            h = fh.read().split()[0]
    except (OSError, IndexError):
        return []
    if not _HASH.fullmatch(h):
        return []
    return [d for d in glob.glob(join(_work_dir_of(entry), "TARS", "*", "store", h[:2], h))
            if os.path.isdir(d) and not os.path.islink(d) and _stored(d, assume_stored)]


def _remove_dangling_tarball_links(work_dir: str) -> int:
    """Symlinks under TARS (version links, dist trees) to tarballs no longer there, and
    the directories only that emptied (never one a build just made); store/ is not walked."""
    tars = join(abspath(work_dir), "TARS")
    removed = 0
    for arch in (os.listdir(tars) if os.path.isdir(tars) else []):
        archdir = join(tars, arch)
        if os.path.islink(archdir) or not os.path.isdir(archdir):
            continue
        emptied = set()
        for sub in os.listdir(archdir):
            top = join(archdir, sub)
            if sub == "store":
                continue
            if os.path.islink(top):
                if not exists(top):
                    _unlink_quiet(top)
                    removed += 1
                continue
            for root, dirs, files in os.walk(top):
                for n in files + dirs:
                    p = join(root, n)
                    if os.path.islink(p) and not exists(p):
                        _unlink_quiet(p)
                        emptied.add(root)
                        removed += 1
        for d in sorted(emptied, key=len, reverse=True):
            while d != archdir:                 # up to <arch>, while each is empty
                try:
                    os.rmdir(d)
                except OSError:
                    break
                d = dirname(d)
    return removed


def _report_dangling(work_dir: str) -> None:
    n = _remove_dangling_tarball_links(work_dir)
    if n:
        info("Removed %d link(s) under TARS to tarballs no longer there", n)


def _unlink_dangling(pattern: str) -> None:
    for link in glob.glob(pattern):
        if os.path.islink(link) and not exists(link):
            try:
                os.unlink(link)
            except OSError:
                pass


def _installed_hashes(root: str) -> set:
    """The .build-hash of every install tree in the work dir."""
    got = set()
    for arch in _on_disk_arches(root):
        archdir = join(root, arch)
        if not os.path.isdir(archdir):
            continue
        for d in _iter_install_dirs(archdir):
            try:
                with open(join(d, ".build-hash")) as fh:
                    got.update(fh.read().split()[:1])
            except OSError:
                pass
    return got


def _free_bytes(path: str) -> int:
    """Return available bytes on the filesystem containing *path*."""
    st = os.statvfs(path)
    return st.f_frsize * st.f_bavail


def _try_evict(entry: _SentinelEntry, dry_run: bool, assume_stored: bool = False) -> Optional[int]:
    """Attempt to evict a single package.

    Tries an exclusive non-blocking flock on the sentinel.  Returns the number
    of bytes that were (or would be, in dry-run mode) freed, or None if the
    package is currently in use by another build job or cannot be removed.
    """
    try:
        fh = open(entry.sentinel_path, "r+")
    except OSError:
        return None
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        debug("Skipping %s — held by another job", entry.pkg_dir)
        fh.close()
        return None

    # We hold the exclusive lock: no build can record it in use meanwhile.
    try:
        work, label = _split_sentinel(entry.sentinel_path)   # <arch>/[<family>/]<pkg>/<ver>
        if label in _in_use(work):
            debug("Skipping %s — a running build uses it", entry.pkg_dir)
            return None
        age_days = (time.time() - entry.mtime) / 86400
        linked = os.path.islink(entry.pkg_dir)   # not its tree (an old sentinel at a bridge link)
        tars = [] if linked else _package_tarballs(entry, assume_stored)
        size_bytes = 0 if linked else _resolve_size(entry) + sum(_du(t) for t in tars)
        size_mib = size_bytes / 1e6
        what = "the sentinel of linked %s" % label if linked else label
        if dry_run:
            info("dry-run: would evict %s  (%.1f MiB, %.0f days old)", what, size_mib, age_days)
            return size_bytes

        info("Evicting %s  (%.1f MiB, %.0f days old)", what, size_mib, age_days)
        if exists(entry.pkg_dir) and not linked:
            shutil.rmtree(entry.pkg_dir, ignore_errors=True)
        for t in tars:                       # the store has it; the local copy goes too
            shutil.rmtree(t, ignore_errors=True)
        # Remove sentinel; ignore errors (e.g. raced with another cleanup).
        try:
            os.unlink(entry.sentinel_path)
        except OSError:
            pass
        # Clean up empty parent directories.
        d, top = dirname(entry.sentinel_path), join(_work_dir_of(entry), ".packages")
        while d != top and d.startswith(top + os.sep):
            try:
                os.rmdir(d)
            except OSError:
                break   # not empty — fine
            d = dirname(d)
        return size_bytes
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()


# ---------------------------------------------------------------------------
# Retention sweep (--retain)
# ---------------------------------------------------------------------------
#
# Policy, per architecture (mirrors `bits gc`'s manifest-rooted, fail-closed
# design, but sweeps the LOCAL workDir instead of the S3 store):
#
#   KEEP
#     * every package of the newest --keep-builds local build manifests
#       (MANIFESTS/bits-manifest-*.json) — "the last builds";
#     * every package of each VERIFIED signed common manifest given via
#       --trust-manifest — the groups' last certified sets (entries carry
#       their group). A manifest that does not verify ABORTS the sweep.
#     For each kept package BOTH artefacts stay, so it remains re-publishable
#     and uploadable to CVMFS without a rebuild:
#       - install tree   <arch>/[<family>/]<pkg>/<ver>-<rev>/   (CVMFS publish)
#       - store tarball  TARS/<arch>/store/<h2>/<hash>/         (S3 re-publish)
#
#   EVICT (older than --grace-days)
#     * install trees (identified by their .build-hash marker) not kept;
#     * TARS/<arch>/store/<h2>/<hash>/ dirs whose hash is not kept;
#     * BUILD/<hash> dirs whose hash is not kept;
#     * dangling symlinks under TARS/ and BUILD/;
#     * sentinels whose install dir is gone.

_NON_ARCH_DIRS = {"TARS", "BUILD", "TMP", "INSTALLROOT", "SOURCES", "SPECS",
                  "MIRROR", "REPOS", "MANIFESTS", "LOGS", "MODULES", "FETCH_CACHE",
                  "PACKED", "QUARANTINE",
                  "wrapper-scripts"}
_HEX_HASH_RE = None   # compiled lazily (re imported locally)


def _entry_paths(work_dir, e):
    """(install_dir, content_hash) for a manifest package entry."""
    arch = str(e.get("effective_architecture") or "")
    pkg  = str(e.get("package") or "")
    if not arch or not pkg:
        return None, None
    ver = str(e.get("version") or "")
    rev = str(e.get("revision") or "")
    verrev = "%s-%s" % (ver, rev) if rev else ver
    fam = str(e.get("pkg_family") or "")
    parts = [work_dir, arch] + ([fam] if fam else []) + [pkg, verrev]
    return join(*parts), str(e.get("hash") or "")


def _local_build_manifests(work_dir, keep_builds):
    """Newest *keep_builds* build manifests per top-level architecture."""
    import glob
    import json
    files = [f for f in glob.glob(join(work_dir, "MANIFESTS",
                                       "bits-manifest-*.json"))
             if not os.path.islink(f)]
    files.sort(key=os.path.getmtime, reverse=True)
    kept, per_arch = [], {}
    for f in files:
        try:
            with open(f) as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        arch = str(data.get("architecture") or "?")
        if per_arch.get(arch, 0) >= keep_builds:
            continue
        per_arch[arch] = per_arch.get(arch, 0) + 1
        kept.append((f, data))
    return kept


def _iter_install_dirs(archdir, max_depth=3):
    """Yield install trees under an architecture dir, identified by their
    .build-hash marker (never descending into one). Symlinks (latest, CVMFS
    indirections) are never followed."""
    base_depth = archdir.rstrip(os.sep).count(os.sep)
    for root, dirs, files in os.walk(archdir):
        dirs[:] = [d for d in dirs if not os.path.islink(join(root, d))]
        if ".build-hash" in files:
            dirs[:] = []
            yield root
            continue
        if root.count(os.sep) - base_depth >= max_depth:
            dirs[:] = []


def adopt_unsentinelled(work_dir, dry_run=False):
    """Give every install tree without a sentinel one, used now: a bits before 2026-11-27
    put a family's or another effective architecture's elsewhere, and such trees were never
    evicted. Not touch_sentinel (it marks a tree in use), nor a tree a build may be writing."""
    root, added = abspath(work_dir), 0
    recent = time.time() - LEFTOVER_MIN_DAYS * 86400     # a CI job runs 24 h at most
    for arch in sorted(_on_disk_arches(root)):
        for tree in _iter_install_dirs(join(root, arch)):
            rel = os.path.relpath(tree, root)
            if rel.count(os.sep) not in (2, 3):         # <arch>/[<family>/]<pkg>/<version>
                continue
            spath = join(root, ".packages", rel)
            try:
                if exists(spath) or os.path.getmtime(join(tree, ".build-hash")) > recent:
                    continue
            except OSError:          # removed meanwhile
                continue
            try:
                if not dry_run:
                    os.makedirs(dirname(spath), exist_ok=True)
                    os.close(os.open(spath, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
                added += 1
            except FileExistsError:
                pass
            except OSError as exc:
                warning("Could not write a sentinel for %s: %s", rel, exc)
    if added:
        info("%d install tree(s) without a sentinel %s one", added,
             "would get" if dry_run else "got")
    return added


def _unlink_quiet(p):
    try:
        os.unlink(p)
    except OSError:
        pass


def _prune_empty_dirs(top):
    # Re-check emptiness with listdir: walk's dirs snapshot predates the rmdir
    # of children, so relying on it leaves the parents of pruned dirs behind.
    for root, _dirs, _files in os.walk(top, topdown=False):
        if root == top:
            continue
        try:
            if not os.listdir(root):
                os.rmdir(root)
        except OSError:
            pass


# ── CVMFS publish record ────────────────────────────────────────────────────
# CVMFS publication is asynchronous (prepub service), so the build node learns
# about it from the console's cvmfs-status.json publish record. Markers under
# workDir/.published/<arch>/<pkg>/<ver>-<rev> persist that knowledge locally:
# a certified package is only considered "released" (and thus evictable) once
# its marker exists.

def published_marker_path(work_dir, arch, pkg, verrev):
    return join(work_dir, ".published", arch, pkg, verrev)


def record_published(work_dir, arch, pkg, verrev, into=None):
    """Persist "this package build is on CVMFS" (idempotent); False when refused.
    With *into* (a set, a dry run), the marker's path is added to it, not written."""
    if any(not c or "/" in c or c in (".", "..") for c in (arch, pkg, verrev)):
        warning("retention: %r/%r/%r is not a package build: no marker", arch, pkg, verrev)
        return False   # the record is fetched: it must not name a path elsewhere
    p = published_marker_path(work_dir, arch, pkg, verrev)
    if into is not None:
        into.add(p)
        return True
    os.makedirs(dirname(p), exist_ok=True)
    with open(p, "a"):
        pass
    return True


def mark_published_from(work_dir, src, into=None):
    """Backfill publish markers from a cvmfs-status.json record (path/URL).

    An entry names the build's architecture and <version>-<revision>
    (``architecture``, ``version_dir``); an older one only package/version/platform
    and a pkg_id ``<package>-<version>-<revision>-<platform>``, the revision taken
    from it. Returns the number recorded (*into*: see record_published).
    """
    import json
    path = src
    if "://" in str(src):
        from bits_helpers.download import fetch_fresh
        path = fetch_fresh(src, join(work_dir, "MANIFESTS", "retention"),
                           "cvmfs-status.json", work_dir)
    with open(path) as fh:
        data = json.load(fh)
    n = 0
    for e in data.get("packages") or []:
        pkg, vdir = str(e.get("package") or ""), str(e.get("version_dir") or "")
        arch = str(e.get("architecture") or "")
        if pkg and vdir and arch:   # the platform is the console's, not the build's
            n += record_published(work_dir, arch, pkg, vdir, into)
            continue
        ver  = str(e.get("version") or "")
        plat = str(e.get("platform") or "")
        if not (pkg and ver and plat):
            continue
        pid  = str(e.get("pkg_id") or "")
        head, tail = "%s-%s-" % (pkg, ver), "-%s" % plat
        rev = pid[len(head):-len(tail)] \
            if pid.startswith(head) and pid.endswith(tail) else ""
        n += record_published(work_dir, plat, pkg, "%s-%s" % (ver, rev) if rev else ver, into)
    info("retention: %d CVMFS publish marker(s) recorded from %s", n, src)
    return n


def _on_disk_arches(work_dir):
    """Architecture names present in the workDir (install trees and TARS)."""
    arches = set()
    for d in (os.listdir(work_dir) if exists(work_dir) else []):
        if d not in _NON_ARCH_DIRS and not d.startswith(".") \
           and os.path.isdir(join(work_dir, d)):
            arches.add(d)
    tars = join(work_dir, "TARS")
    for d in (os.listdir(tars) if exists(tars) else []):
        if os.path.isdir(join(tars, d)):
            arches.add(d)
    return arches


def retention_sweep(args, parser):
    """Manifest-rooted retention for the local workDir. Returns exit code.

    Policy (all architectures found in the workDir):
      * released content — uploaded to the store, in the arch's VERIFIED
        signed manifest AND marked published to CVMFS — is evicted (it is
        safe upstream and can be fetched back);
      * certified-but-not-yet-published content is kept (still needed to
        publish);
      * the newest --keep-builds build manifests' packages are kept unless
        released — this preserves the latest (possibly failed) iterations;
      * anything younger than --grace-days is never touched;
      * per-arch fail-closed: an architecture whose signed manifest cannot
        be fetched/verified, or certifies nothing, is skipped entirely.
    """
    from bits_helpers import trust
    from bits_helpers.build_trust import derive_trust_manifest_srcs
    from bits_helpers.gc import _localize_manifest

    work_dir = abspath(args.workDir)
    dry_run  = getattr(args, "dryRun", False)
    grace_s  = max(0.0, getattr(args, "graceDays", 1.0)) * 86400
    keep_n   = max(1, getattr(args, "keepBuilds", 2))
    now      = time.time()
    hex_re   = _HASH       # a bits hash is SHA-1, as the leftovers sweep matches

    # 0. Publish record → markers.
    src = getattr(args, "markPublishedFrom", None)
    dry_marks = set() if dry_run else None   # a dry run writes no markers
    if src:
        try:
            mark_published_from(work_dir, src, dry_marks)
        except Exception as exc:            # noqa: BLE001 — record only
            warning("retention: could not read publish record %s (%s) — "
                    "continuing; unpublished-looking content stays kept",
                    src, exc)

    def _is_published(e):
        install, _h = _entry_paths(work_dir, e)
        if not install:
            return False
        arch = str(e.get("effective_architecture") or "")
        marker = published_marker_path(work_dir, arch, str(e.get("package")), basename(install))
        return exists(marker) or marker in (dry_marks or ())

    # 1. Certified sets, per architecture found on disk (plus explicit ones).
    #    Fail-closed PER ARCH: only arches with a verified manifest are swept.
    arches = _on_disk_arches(work_dir)
    sources = {}                       # src -> arch it certifies ('' = explicit)
    store = str(getattr(args, "retainStore", None) or "")
    if store:
        base = store.split("::", 1)[0] if store.startswith(("http://", "https://")) else store
        for arch in sorted(arches):
            for s in derive_trust_manifest_srcs(base, None, arch):
                sources.setdefault(s, arch if ("-%s.json" % arch) in s else "shared")
    for s in (getattr(args, "trustManifests", None) or []):
        sources.setdefault(s, "")

    verified_arches = set()
    certified = []                     # verified entries across all manifests
    for s, arch_hint in sources.items():
        try:
            path = _localize_manifest(s, work_dir)
            kid, entries = trust.trusted_records(path)
        except Exception as exc:        # noqa: BLE001
            kid, entries = None, []
            debug("retention: %s: %s", s, exc)
        if not kid:
            warning("retention: %s not available/verified — architecture "
                    "'%s' will NOT be swept", s, arch_hint or "?")
            continue
        if not entries:   # a transiently empty certification must not evict everything
            warning("retention: %s certifies nothing — architecture '%s' will NOT "
                    "be swept", s, arch_hint or "?")
            continue
        certified.extend(entries)
        verified_arches.update({str(e.get("effective_architecture") or "")
                                for e in entries})
        if arch_hint:
            verified_arches.add(arch_hint)
    if not sources:
        warning("retention: no --store/--trust-manifest — no architecture "
                "has a verified certified set, nothing will be swept")

    keep_paths, keep_hashes, released_n = set(), set(), 0

    def _keep_hash(root):
        try:
            with open(join(root, ".build-hash")) as fh:
                keep_hashes.update(fh.read().split()[:1])
        except OSError:
            pass

    for rel in _in_use(work_dir, prune=not dry_run):   # what running builds use stays
        keep_paths.add(os.path.normpath(join(work_dir, rel)))
        _keep_hash(join(work_dir, rel))

    def _keep(e):
        install, h = _entry_paths(work_dir, e)
        if install:
            keep_paths.add(os.path.normpath(install))
        if h:
            keep_hashes.add(h)

    # 2. Certified but not yet on CVMFS → keep (needed to publish).
    #    Certified AND published → evictable (safe upstream).
    for e in certified:
        if _is_published(e):
            released_n += 1
        else:
            _keep(e)

    # 3. The last builds (newest N local manifests per arch): keep their
    #    packages unless released — the latest iterations, failed ones
    #    included, are exactly what makes the next attempt fast.
    manifests = _local_build_manifests(work_dir, keep_n)
    released_keys = {os.path.normpath(_entry_paths(work_dir, e)[0])
                     for e in certified if _is_published(e)
                     and _entry_paths(work_dir, e)[0]}
    for _f, data in manifests:
        for e in data.get("packages") or []:
            install, _h = _entry_paths(work_dir, e)
            if install and os.path.normpath(install) in released_keys:
                continue
            _keep(e)
    info("retention: arches on disk: %s | verified: %s | certified: %d "
         "(released: %d) | last-build manifests: %d",
         ", ".join(sorted(arches)) or "-",
         ", ".join(sorted(a for a in verified_arches if a)) or "-",
         len(certified), released_n, len(manifests))

    if not verified_arches:
        error("retention: no architecture has a verified certified set — "
              "refusing to sweep")
        return 1

    stats = {"evicted": 0, "freed": 0}

    def _young(path):
        try:
            return (now - os.path.getmtime(path)) < grace_s
        except OSError:
            return True

    def _rm(path, what):
        size = _du(path)
        if dry_run:
            info("dry-run: would evict %s %s (%.1f MiB)", what, path, size / 1e6)
        else:
            info("evicting %s %s (%.1f MiB)", what, path, size / 1e6)
            shutil.rmtree(path, ignore_errors=True)
        stats["evicted"] += 1
        stats["freed"]   += size

    def _rm_unused(root):
        """Remove an install tree unless a build has begun to use it since."""
        rel = os.path.relpath(root, work_dir)
        if dry_run:
            if rel not in _in_use(work_dir):
                _rm(root, "install")
            return
        sentinel = join(work_dir, ".packages", rel)   # locked: no touch meanwhile
        try:
            os.makedirs(dirname(sentinel), exist_ok=True)
            fh = open(sentinel, "a")
        except OSError:
            return
        with fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return _keep_hash(root)   # a build is touching it now
            if rel in _in_use(work_dir):
                return _keep_hash(root)
            _rm(root, "install")

    # 4. Install trees — ALL architectures with a verified certified set.
    for arch in sorted(arches):
        if arch not in verified_arches:
            continue                    # per-arch fail-closed
        archdir = join(work_dir, arch)
        if not os.path.isdir(archdir) or os.path.islink(archdir):
            continue
        for root in list(_iter_install_dirs(archdir)):
            if os.path.normpath(root) in keep_paths or _young(root):
                continue
            _rm_unused(root)
        if not dry_run:
            _prune_empty_dirs(archdir)

    # 5. Store tarball dirs, by content hash (defense in depth: only
    #    well-formed <h2>/<hash> paths are ever considered).
    tars = join(work_dir, "TARS")
    for arch in sorted(os.listdir(tars) if exists(tars) else []):
        if arch not in verified_arches:
            continue                    # per-arch fail-closed
        store = join(tars, arch, "store")
        if not os.path.isdir(store):
            continue
        for shard in sorted(os.listdir(store)):
            sh = join(store, shard)
            if not os.path.isdir(sh):
                continue
            for h in sorted(os.listdir(sh)):
                d = join(sh, h)
                if (not hex_re.fullmatch(h) or h[:2] != shard
                        or not os.path.isdir(d) or h in keep_hashes
                        or _young(d)):
                    continue
                _rm(d, "store tarball")
        if not dry_run:
            _prune_empty_dirs(store)

    # 6. BUILD dirs by hash; dangling *-latest links.
    bdir = join(work_dir, "BUILD")
    for name in sorted(os.listdir(bdir) if exists(bdir) else []):
        p = join(bdir, name)
        if os.path.islink(p):
            if not exists(p) and not dry_run:
                _unlink_quiet(p)
            continue
        if (hex_re.fullmatch(name) and name not in keep_hashes
                and os.path.isdir(p) and not _young(p)):
            _rm(p, "build dir")

    # 7. Dangling symlinks under TARS (version links, dist-link trees).
    if not dry_run:
        _remove_dangling_tarball_links(work_dir)

    # 8. Sentinels whose install dir is gone.
    pkroot = join(work_dir, ".packages")
    if exists(pkroot):
        for root, _dirs, files in os.walk(pkroot):
            for n in files:
                s = join(root, n)
                tree = join(work_dir, os.path.relpath(s, pkroot))   # <arch>/[<family>/]<pkg>/<ver>
                if (not exists(tree) or os.path.islink(tree)) and not dry_run:
                    _unlink_quiet(s)
        if not dry_run:
            _prune_empty_dirs(pkroot)

    info("retention: %s%d item(s), %.2f GiB — kept %d install tree(s), "
         "%d content hash(es)",
         "dry-run — would evict " if dry_run else "evicted ",
         stats["evicted"], stats["freed"] / 1e9,
         len(keep_paths), len(keep_hashes))
    return 0


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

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
