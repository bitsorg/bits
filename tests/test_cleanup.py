# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for src/bits/cleanup.py.

Covers:
  - sentinel file creation and mtime touching
  - package inventory listing and mtime-sorting
  - age-based eviction (evicts old, keeps recent)
  - disk-pressure eviction (LRU order, stops at threshold)
  - flock concurrency: packages held by another job are skipped
  - dry-run: reports without deleting
  - graceful handling of missing workDir or empty sentinel tree
  - what a running build uses (its in-use file) is neither evicted nor swept
"""
import fcntl
import glob
import os
import shutil
import tempfile
import time
import unittest
from argparse import Namespace
from unittest.mock import MagicMock, patch

from bits.cleanup import (
    _leftovers,
    _on_disk_arches,
    _list_all_sentinels,
    _list_sentinels,
    _pressure_order,
    _try_evict,
    mark_in_store,
    retention_sweep,
    sentinel_path,
    touch_sentinel,
    _SentinelEntry,
)
from bits.errors import Refused
from bits.commands.prune import bits_prune


ARCH = "x86_64-el9"


def _end_build():
    """What the end of a build process does: its in-use files are released."""
    from bits import cleanup
    for fh in cleanup._in_use_files.values():
        fh.close()
    cleanup._in_use_files.clear()


def _used(*args, **kwargs):
    """A package a build touched, and the build has ended since."""
    touch_sentinel(*args, **kwargs)
    _end_build()


class SentinelPathTest(unittest.TestCase):
    """sentinel_path() returns a deterministic, correctly structured path."""

    def test_path_structure(self):
        p = sentinel_path("/data/sw", ARCH, "ROOT", "6.32.0-1")
        self.assertEqual(p, "/data/sw/.packages/x86_64-el9/ROOT/6.32.0-1")

    def test_abspath_normalised(self):
        # Relative paths are made absolute.
        p = sentinel_path("sw", ARCH, "zlib", "1.3-1")
        self.assertTrue(os.path.isabs(p))
        self.assertTrue(p.endswith("/.packages/x86_64-el9/zlib/1.3-1"))


class TouchSentinelTest(unittest.TestCase):
    """touch_sentinel() creates and refreshes sentinel files."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_creates_sentinel_and_parent_dirs(self):
        touch_sentinel(self.tmpdir, ARCH, "ROOT", "6.32.0-1")
        spath = sentinel_path(self.tmpdir, ARCH, "ROOT", "6.32.0-1")
        self.assertTrue(os.path.isfile(spath), "sentinel file should be created")

    def test_updates_mtime(self):
        touch_sentinel(self.tmpdir, ARCH, "zlib", "1.3-1")
        spath = sentinel_path(self.tmpdir, ARCH, "zlib", "1.3-1")
        mtime_first = os.path.getmtime(spath)
        time.sleep(0.02)
        touch_sentinel(self.tmpdir, ARCH, "zlib", "1.3-1")
        mtime_second = os.path.getmtime(spath)
        self.assertGreater(mtime_second, mtime_first)

    def test_idempotent_no_exception(self):
        for _ in range(3):
            touch_sentinel(self.tmpdir, ARCH, "Geant4", "11.2-1")

    @patch("fcntl.flock", side_effect=BlockingIOError)
    def test_blocked_flock_logs_warning_no_exception(self, _mock_flock):
        # If another process holds an exclusive lock, we log a warning
        # but do NOT raise — the function must be non-fatal.
        with self.assertLogs("bits", level="WARNING"):
            touch_sentinel(self.tmpdir, ARCH, "ROOT", "6.32.0-1")


class ListSentinelsTest(unittest.TestCase):
    """_list_sentinels() enumerates and sorts sentinels correctly."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_sentinel(self, package, version, age_days):
        """Create a sentinel with mtime set to `age_days` days ago."""
        _used(self.tmpdir, ARCH, package, version)
        spath = sentinel_path(self.tmpdir, ARCH, package, version)
        old_mtime = time.time() - age_days * 86400
        os.utime(spath, (old_mtime, old_mtime))

    def test_empty_sentinel_dir(self):
        result = _list_sentinels(self.tmpdir, ARCH)
        self.assertEqual(result, [])

    def test_missing_packages_dir(self):
        result = _list_sentinels("/nonexistent/path", ARCH)
        self.assertEqual(result, [])

    def test_sorted_oldest_first(self):
        self._make_sentinel("ROOT",   "6.32.0-1", age_days=10)
        self._make_sentinel("Geant4", "11.2-1",   age_days=3)
        self._make_sentinel("zlib",   "1.3-1",    age_days=7)

        entries = _list_sentinels(self.tmpdir, ARCH)
        self.assertEqual(len(entries), 3)
        packages = [os.path.basename(os.path.dirname(e.sentinel_path))
                    for e in entries]
        self.assertEqual(packages, ["ROOT", "zlib", "Geant4"],
                         "entries should be sorted oldest → newest")

    def test_size_bytes_none_when_not_recorded(self):
        # A plain (transitive) touch records no size; _list_sentinels must not
        # walk the tree, so the cached size is None until resolved on demand.
        _used(self.tmpdir, ARCH, "orphan", "1.0-1")
        entries = _list_sentinels(self.tmpdir, ARCH)
        self.assertIsNone(entries[0].size_bytes)

    def test_size_recorded_zero_for_missing_pkg_dir(self):
        # Recording a size for a package with no install dir yields 0.
        _used(self.tmpdir, ARCH, "orphan", "1.0-1", record_size=True)
        entries = _list_sentinels(self.tmpdir, ARCH)
        self.assertEqual(entries[0].size_bytes, 0)

    def test_pkg_dir_populated(self):
        # Create a fake package directory so the recorded size > 0.
        pkg_dir = os.path.join(self.tmpdir, ARCH, "ROOT", "6.32.0-1")
        os.makedirs(pkg_dir)
        with open(os.path.join(pkg_dir, "libROOT.so"), "wb") as f:
            f.write(b"x" * 1024)
        _used(self.tmpdir, ARCH, "ROOT", "6.32.0-1", record_size=True)
        entries = _list_sentinels(self.tmpdir, ARCH)
        self.assertGreater(entries[0].size_bytes, 0)


class TryEvictTest(unittest.TestCase):
    """_try_evict() removes package and sentinel, respects flock."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_entry(self, package="ROOT", version="6.32.0-1", age_days=10):
        _used(self.tmpdir, ARCH, package, version)
        spath = sentinel_path(self.tmpdir, ARCH, package, version)
        old_mtime = time.time() - age_days * 86400
        os.utime(spath, (old_mtime, old_mtime))
        pkg_dir = os.path.join(self.tmpdir, ARCH, package, version)
        os.makedirs(pkg_dir, exist_ok=True)
        return _SentinelEntry(
            sentinel_path=spath,
            pkg_dir=pkg_dir,
            mtime=old_mtime,
            size_bytes=0,
        )

    def test_evicts_package_directory(self):
        entry = self._make_entry()
        result = _try_evict(entry, dry_run=False)
        self.assertIsNotNone(result)   # returns freed bytes (may be 0)
        self.assertFalse(os.path.exists(entry.pkg_dir),
                         "package directory should be removed")
        self.assertFalse(os.path.exists(entry.sentinel_path),
                         "sentinel file should be removed")

    def test_dry_run_does_not_delete(self):
        entry = self._make_entry()
        result = _try_evict(entry, dry_run=True)
        self.assertIsNotNone(result)   # returns bytes that would be freed
        # Neither the package dir nor the sentinel should be removed.
        self.assertTrue(os.path.exists(entry.sentinel_path),
                        "sentinel should survive dry-run")

    def test_skips_when_flock_blocked(self):
        """Packages held by an active build job must not be evicted."""
        entry = self._make_entry()
        # Simulate another process holding a shared lock.
        with patch("fcntl.flock",
                   side_effect=[BlockingIOError, None]):  # first call → blocked
            result = _try_evict(entry, dry_run=False)
        self.assertFalse(result, "eviction should be skipped when lock is held")
        self.assertTrue(os.path.exists(entry.sentinel_path),
                        "sentinel must survive when eviction is skipped")

    def test_returns_false_for_missing_sentinel(self):
        entry = self._make_entry()
        os.unlink(entry.sentinel_path)
        result = _try_evict(entry, dry_run=False)
        self.assertFalse(result)

    def test_cleans_up_empty_parent_dirs(self):
        entry = self._make_entry(package="orphan", version="1.0-1")
        _try_evict(entry, dry_run=False)
        pkg_sentinel_dir = os.path.dirname(entry.sentinel_path)
        self.assertFalse(os.path.exists(pkg_sentinel_dir),
                         "empty package sentinel dir should be removed")


class DoCleanupAgeBasedTest(unittest.TestCase):
    """bits_prune() age-based eviction."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_pkg(self, package, version, age_days):
        _used(self.tmpdir, ARCH, package, version)
        spath = sentinel_path(self.tmpdir, ARCH, package, version)
        mtime = time.time() - age_days * 86400
        os.utime(spath, (mtime, mtime))
        pkg_dir = os.path.join(self.tmpdir, ARCH, package, version)
        os.makedirs(pkg_dir, exist_ok=True)

    def _args(self, max_age=7.0, min_free_gb=None, dry_run=False, disk_only=False):
        return Namespace(
            workDir=self.tmpdir,
            architecture=ARCH,
            maxAgeDays=max_age,
            minFreeGb=min_free_gb,
            dryRun=dry_run,
            diskPressureOnly=disk_only,
        )

    def test_evicts_stale_keeps_fresh(self):
        self._make_pkg("stale_pkg",  "1.0-1", age_days=10)  # older than 7d
        self._make_pkg("fresh_pkg",  "2.0-1", age_days=3)   # younger than 7d

        bits_prune(self._args(max_age=7.0), parser=None)

        stale_sentinel = sentinel_path(self.tmpdir, ARCH, "stale_pkg", "1.0-1")
        fresh_sentinel = sentinel_path(self.tmpdir, ARCH, "fresh_pkg", "2.0-1")
        self.assertFalse(os.path.exists(stale_sentinel), "stale package should be evicted")
        self.assertTrue(os.path.exists(fresh_sentinel),  "fresh package should be kept")

    def test_dry_run_evicts_nothing(self):
        self._make_pkg("old_pkg", "1.0-1", age_days=30)
        bits_prune(self._args(max_age=7.0, dry_run=True), parser=None)
        spath = sentinel_path(self.tmpdir, ARCH, "old_pkg", "1.0-1")
        self.assertTrue(os.path.exists(spath), "dry-run must not delete anything")

    def test_zero_max_age_skips_age_eviction(self):
        self._make_pkg("very_old", "1.0-1", age_days=365)
        # max_age=0 → no age-based eviction; disk-pressure also disabled.
        bits_prune(self._args(max_age=0.0, min_free_gb=None), parser=None)
        spath = sentinel_path(self.tmpdir, ARCH, "very_old", "1.0-1")
        self.assertTrue(os.path.exists(spath), "max_age=0 should disable age-based eviction")

    def test_missing_workdir_exits_cleanly(self):
        args = self._args()
        args.workDir = "/nonexistent/path/xyzzy"
        self.assertIsNone(bits_prune(args, parser=None))

    def test_retain_runs_the_sweep_and_nothing_else(self):
        args = self._args()
        args.retain = True
        with patch("bits.commands.prune.retention_sweep") as sweep, \
             patch("bits.commands.prune._in_use") as listed:
            self.assertIsNone(bits_prune(args, parser="p"))
        sweep.assert_called_once_with(args, "p")
        listed.assert_not_called()

    def test_empty_sentinel_tree_exits_cleanly(self):
        # workDir exists but has no .packages directory.
        self.assertIsNone(bits_prune(self._args(), parser=None))

    def test_a_tree_without_a_sentinel_gets_one_and_is_evicted_later(self):
        tree = os.path.join(self.tmpdir, "share", "fam", "pkg", "1.0-1")   # family, other arch
        os.makedirs(tree)
        open(os.path.join(tree, ".build-hash"), "w").close()
        args = dict(vars(self._args(max_age=7.0)), allArchitectures=True)
        spath = sentinel_path(self.tmpdir, "share", "pkg", "1.0-1", family="fam")
        bits_prune(Namespace(**args), parser=None)                          # no sentinel at all
        self.assertFalse(os.path.exists(spath))                            # a build may be on it
        t = time.time() - 2 * 86400
        os.utime(os.path.join(tree, ".build-hash"), (t, t))
        os.makedirs(os.path.join(self.tmpdir, ARCH, "pkg", "2.0-1"))        # not a tree: no hash
        old = sentinel_path(self.tmpdir, ARCH, "pkg", "1.0-1")               # where 0388 put it
        os.makedirs(os.path.dirname(old))
        open(old, "w").close()
        bits_prune(Namespace(**dict(args, dryRun=True)), parser=None)
        self.assertFalse(os.path.exists(spath))                            # a dry run writes none
        bits_prune(Namespace(**args), parser=None)
        self.assertTrue(os.path.exists(spath))                             # used now: kept
        self.assertTrue(os.path.isdir(tree))
        self.assertFalse(os.path.exists(sentinel_path(self.tmpdir, ARCH, "pkg", "2.0-1")))
        t = time.time() - 10 * 86400
        os.utime(spath, (t, t))
        bits_prune(Namespace(**args), parser=None)
        self.assertFalse(os.path.exists(tree))                             # and evicted when old

    def test_locked_package_not_evicted(self):
        """A package whose sentinel flock is held by another job is skipped."""
        self._make_pkg("locked_pkg", "1.0-1", age_days=20)

        original_flock = fcntl.flock

        def flock_that_blocks_exclusive(fd, op):
            if op == fcntl.LOCK_EX | fcntl.LOCK_NB:
                raise BlockingIOError
            return original_flock(fd, op)

        with patch("fcntl.flock", side_effect=flock_that_blocks_exclusive):
            bits_prune(self._args(max_age=7.0), parser=None)

        spath = sentinel_path(self.tmpdir, ARCH, "locked_pkg", "1.0-1")
        self.assertTrue(os.path.exists(spath),
                        "locked package must not be evicted")


class DoCleanupDiskPressureTest(unittest.TestCase):
    """bits_prune() disk-pressure eviction."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_pkg(self, package, version, age_days):
        _used(self.tmpdir, ARCH, package, version)
        spath = sentinel_path(self.tmpdir, ARCH, package, version)
        mtime = time.time() - age_days * 86400
        os.utime(spath, (mtime, mtime))
        pkg_dir = os.path.join(self.tmpdir, ARCH, package, version)
        os.makedirs(pkg_dir, exist_ok=True)

    def _args(self, min_free_gb, dry_run=False, max_age=None, disk_only=True):
        return Namespace(
            workDir=self.tmpdir,
            architecture=ARCH,
            maxAgeDays=max_age,
            minFreeGb=min_free_gb,
            dryRun=dry_run,
            diskPressureOnly=disk_only,
        )

    def test_evicts_lru_until_threshold_met(self):
        """Evict oldest packages first until free space exceeds threshold."""
        # Three packages: oldest first.
        self._make_pkg("pkg_old",    "1.0-1", age_days=30)
        self._make_pkg("pkg_medium", "1.0-1", age_days=15)
        self._make_pkg("pkg_new",    "1.0-1", age_days=2)

        # Simulate 40 GiB free (below 50 GiB threshold).
        # After first eviction simulate 60 GiB free (above threshold).
        free_sequence = [
            40 * 1024**3,   # initial check: below threshold → start evicting
            40 * 1024**3,   # check before evicting pkg_old
            60 * 1024**3,   # check after evicting pkg_old → above threshold, stop
        ]
        with patch("bits.commands.prune._free_bytes",
                   side_effect=free_sequence):
            bits_prune(self._args(min_free_gb=50), parser=None)

        # Only the oldest package should be gone.
        self.assertFalse(
            os.path.exists(sentinel_path(self.tmpdir, ARCH, "pkg_old", "1.0-1")),
            "oldest package should be evicted first",
        )
        self.assertTrue(
            os.path.exists(sentinel_path(self.tmpdir, ARCH, "pkg_medium", "1.0-1")),
            "medium package should be kept once threshold is met",
        )
        self.assertTrue(
            os.path.exists(sentinel_path(self.tmpdir, ARCH, "pkg_new", "1.0-1")),
            "newest package should be kept",
        )

    def test_no_eviction_when_above_threshold(self):
        self._make_pkg("big_pkg", "1.0-1", age_days=100)
        # 100 GiB free — well above the 50 GiB threshold.
        with patch("bits.commands.prune._free_bytes",
                   return_value=100 * 1024**3):
            bits_prune(self._args(min_free_gb=50), parser=None)
        spath = sentinel_path(self.tmpdir, ARCH, "big_pkg", "1.0-1")
        self.assertTrue(os.path.exists(spath),
                        "nothing should be evicted when free space is sufficient")

    def test_disk_pressure_only_skips_age_eviction(self):
        """With disk_pressure_only=True, age-based eviction is suppressed."""
        self._make_pkg("ancient", "1.0-1", age_days=365)
        # Well above threshold → no disk-pressure eviction;
        # and disk_only=True → age-based eviction suppressed.
        with patch("bits.commands.prune._free_bytes",
                   return_value=200 * 1024**3):
            bits_prune(self._args(min_free_gb=50, max_age=7.0, disk_only=True),
                      parser=None)
        spath = sentinel_path(self.tmpdir, ARCH, "ancient", "1.0-1")
        self.assertTrue(os.path.exists(spath),
                        "age-based eviction should not run in disk-pressure-only mode")


class AllArchitecturesTest(unittest.TestCase):
    """--all-architectures: one list, oldest day first, biggest first within it,
    nothing used in the last --keep-recent days."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        day = 86400
        self.t30 = (time.time() // day - 30) * day + 3600     # one day, 30 days ago
        self._make("x86_64-ubuntu2604-gcc15-dbg", "Rec", time.time() - day, 5000)
        self._make("slc8_x86-64", "small", self.t30, 1)
        self._make("x86_64-el9", "big", self.t30, 900)
        self._make("slc8_x86-64", "mid", time.time() - 10 * day, 50)

    def _make(self, arch, package, mtime, size):
        _used(self.tmpdir, arch, package, "1-1")
        spath = sentinel_path(self.tmpdir, arch, package, "1-1")
        with open(spath, "w") as fh:
            fh.write("%d\n" % size)
        os.utime(spath, (mtime, mtime))
        os.makedirs(os.path.join(self.tmpdir, arch, package, "1-1"), exist_ok=True)

    def _left(self):
        return sorted(e.sentinel_path.split("/.packages/")[1] for e in _list_all_sentinels(self.tmpdir))

    def _args(self, keep_recent=2.0, dry_run=False):
        return Namespace(workDir=self.tmpdir, architecture="x86_64-el9", maxAgeDays=None,
                         minFreeGb=50, dryRun=dry_run, diskPressureOnly=True,
                         allArchitectures=True, keepRecentDays=keep_recent)

    def test_the_order(self):
        got = [e.sentinel_path.split("/.packages/")[1]
               for e in _pressure_order(_list_all_sentinels(self.tmpdir), 2.0)]
        self.assertEqual(got, ["x86_64-el9/big/1-1", "slc8_x86-64/small/1-1", "slc8_x86-64/mid/1-1"])

    def test_it_stops_at_the_target(self):
        with patch("bits.commands.prune._free_bytes", side_effect=[0, 0, 60 * 1024**3]):
            bits_prune(self._args(), parser=None)
        self.assertEqual(self._left(), ["slc8_x86-64/mid/1-1", "slc8_x86-64/small/1-1",
                                        "x86_64-ubuntu2604-gcc15-dbg/Rec/1-1"])

    def test_recent_packages_stay_and_it_says_so(self):
        with patch("bits.commands.prune._free_bytes", return_value=0), \
             patch("bits.commands.prune.warning") as warn:
            bits_prune(self._args(), parser=None)
        self.assertEqual(self._left(), ["x86_64-ubuntu2604-gcc15-dbg/Rec/1-1"])
        self.assertIn("--keep-recent", warn.call_args[0][0])

    def test_keep_recent_zero(self):
        with patch("bits.commands.prune._free_bytes", return_value=0):
            bits_prune(self._args(keep_recent=0), parser=None)
        self.assertEqual(self._left(), [])

    def test_a_package_a_running_build_uses_stays(self):
        # NEGATIVE CONTROL: drop the in-use check in _try_evict and big goes.
        touch_sentinel(self.tmpdir, "x86_64-el9", "big", "1-1")    # this build is running
        self.addCleanup(_end_build)
        spath = sentinel_path(self.tmpdir, "x86_64-el9", "big", "1-1")
        os.utime(spath, (self.t30, self.t30))
        with patch("bits.commands.prune._free_bytes", return_value=0):
            bits_prune(self._args(keep_recent=0), parser=None)
        self.assertEqual(self._left(), ["x86_64-el9/big/1-1"])

    def test_dry_run(self):
        with patch("bits.commands.prune._free_bytes", return_value=0), \
             patch("bits.commands.prune.warning") as warn:
            bits_prune(self._args(dry_run=True), parser=None)
        self.assertEqual(len(self._left()), 4)
        warn.assert_not_called()

    def test_a_dry_run_stops_where_the_real_one_would(self):
        # NEGATIVE CONTROL: do not count what the dry run would free and it names all three.
        args = self._args(dry_run=True)
        args.minFreeGb = 900 / 1024 ** 3            # big alone (900 bytes) is enough
        with patch("bits.commands.prune._free_bytes", return_value=0), \
             patch("bits.cleanup.info") as said, patch("bits.commands.prune.info"):
            bits_prune(args, parser=None)
        would = [c[0][1] for c in said.call_args_list if "would evict" in c[0][0]]
        self.assertEqual(would, ["x86_64-el9/big/1-1"])


class LeftoversTest(unittest.TestCase):
    """--leftovers: a failed build's BUILD/<hash> and INSTALLROOT/<hash>, and jobs'
    tmp/ entries, once not written for --keep-recent days; nothing else."""
    OLD, NEW, BARE = "a" * 40, "b" * 40, "c" * 40

    def setUp(self):
        self.wd = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.wd, True)
        self.old = time.time() - 10 * 86400
        self._dir("BUILD/%s/Rec" % self.OLD, self.old, log=self.old)
        self._dir("BUILD/%s/Moore" % self.NEW, self.old, log=time.time())   # running now
        self._dir("INSTALLROOT/%s/x86_64-el9/Rec" % self.OLD, self.old)
        self._dir("INSTALLROOT/%s/x86_64-el9/Moore" % self.NEW, self.old)  # its log is new
        self._dir("INSTALLROOT/%s/x86_64-el9/Gaudi" % self.BARE, self.old)
        self._dir("BUILD/not-a-hash", self.old)
        self._dir("tmp/bits-pub.old", self.old)
        self._dir("tmp/bits-pub.new", time.time())
        self._dir("x86_64-el9/Rec/v1-1", self.old)                          # installed
        os.symlink(self.OLD, os.path.join(self.wd, "BUILD", "Rec-latest"))
        os.symlink(self.NEW, os.path.join(self.wd, "BUILD", "Moore-latest"))

    def _dir(self, rel, mtime, log=None):
        path = os.path.join(self.wd, rel)
        os.makedirs(path)
        if log is not None:
            top = os.path.join(self.wd, *rel.split("/")[:2])
            with open(os.path.join(top, "log"), "w") as fh:
                fh.write("x")
            os.utime(os.path.join(top, "log"), (log, log))
        while path != self.wd:
            os.utime(path, (mtime, mtime))
            path = os.path.dirname(path)

    def _run(self, dry_run=False, keep_recent=2.0):
        args = Namespace(workDir=self.wd, architecture="x86_64-el9", maxAgeDays=None, minFreeGb=None,
                         dryRun=dry_run, diskPressureOnly=True, allArchitectures=True,
                         keepRecentDays=keep_recent, leftovers=True)
        bits_prune(args, parser=None)                 # no package sentinels: it ends there

    def _there(self):
        return sorted("%s/%s" % (d, n)
                      for d in ("BUILD", "INSTALLROOT", "tmp")
                      for n in os.listdir(os.path.join(self.wd, d)))

    def test_what_goes_and_what_stays(self):
        self._run()
        self.assertEqual(self._there(), [
            "BUILD/Moore-latest", "BUILD/%s" % self.NEW, "BUILD/not-a-hash",
            "INSTALLROOT/%s" % self.NEW, "tmp/bits-pub.new"])
        self.assertTrue(os.path.isdir(os.path.join(self.wd, "x86_64-el9", "Rec", "v1-1")))

    def test_dry_run_removes_nothing(self):
        before = self._there()
        self._run(dry_run=True)
        self.assertEqual(self._there(), before)

    def test_keep_recent_longer_than_their_age(self):
        before = self._there()
        self._run(keep_recent=30)
        self.assertEqual(self._there(), before)

    def test_never_younger_than_a_day(self):
        self._dir("INSTALLROOT/%s/x" % ("e" * 40), time.time() - 3600)
        self._run(keep_recent=0)
        self.assertIn("INSTALLROOT/%s" % ("e" * 40), self._there())

    def test_a_build_started_since_is_left(self):
        real = _leftovers
        def stale(wd, days, now=None, **kw):
            got = real(wd, days, now, **kw)
            os.utime(os.path.join(self.wd, "INSTALLROOT", self.BARE), None)   # a build began
            return got
        with patch("bits.cleanup._leftovers", side_effect=stale):
            self._run()
        self.assertIn("INSTALLROOT/%s" % self.BARE, self._there())             # given back

    def test_a_removal_cut_short_is_finished(self):
        self._dir("BUILD/%s.bits-prune-123/x" % ("d" * 40), time.time())
        self._run(keep_recent=30)
        self.assertNotIn("BUILD/%s.bits-prune-123" % ("d" * 40), self._there())


class TarballsTest(unittest.TestCase):
    """A package's store tarball goes with it; one of no installed package is a leftover."""
    ARCH, H1, H2, H3 = "x86_64-el9", "1" * 40, "2" * 40, "3" * 40

    def setUp(self):
        self.wd = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.wd, True)
        self.old = time.time() - 10 * 86400
        self._package("ROOT", self.H1)
        self._package("Gaudi", self.H2)
        self._tarball("ROOT", self.H1)
        self._tarball("Gaudi", self.H2)
        self._tarball("Moore", self.H3)                  # its package is not installed

    def _package(self, pkg, h):
        _used(self.wd, self.ARCH, pkg, "1-1")
        spath = sentinel_path(self.wd, self.ARCH, pkg, "1-1")
        os.utime(spath, (self.old, self.old))
        d = os.path.join(self.wd, self.ARCH, pkg, "1-1")
        os.makedirs(d)
        with open(os.path.join(d, ".build-hash"), "w") as fh:
            fh.write(h + "\n")

    def _tarball(self, pkg, h, mtime=None, stored=True):
        d = os.path.join(self.wd, "TARS", self.ARCH, "store", h[:2], h)
        os.makedirs(d)
        if stored:
            mark_in_store(self.wd, self.ARCH, h)
        name = "%s-1-1.%s.tar.gz" % (pkg, self.ARCH)
        with open(os.path.join(d, name), "w") as fh:
            fh.write("x" * 100)
        links = os.path.join(self.wd, "TARS", self.ARCH, pkg)
        os.makedirs(links)
        os.symlink("../../%s/store/%s/%s/%s" % (self.ARCH, h[:2], h, name), os.path.join(links, name))
        self._dist(pkg, pkg, h)
        for p in [os.path.join(d, n) for n in os.listdir(d)] + [d]:
            os.utime(p, (mtime or self.old,) * 2)

    def _dist(self, pkg, dep, h):
        """TARS/<arch>/dist/<pkg>/<pkg>-1-1/ links to its own and its dependencies' tarballs."""
        d = os.path.join(self.wd, "TARS", self.ARCH, "dist", pkg, "%s-1-1" % pkg)
        os.makedirs(d, exist_ok=True)
        name = "%s-1-1.%s.tar.gz" % (dep, self.ARCH)
        os.symlink("../../../store/%s/%s/%s" % (h[:2], h, name), os.path.join(d, name))

    def _dist_links(self):
        top = os.path.join(self.wd, "TARS", self.ARCH, "dist")
        return sorted(os.path.relpath(os.path.join(r, n), top)
                      for r, ds, fs in os.walk(top) for n in fs + ds
                      if os.path.islink(os.path.join(r, n)))

    def _stored(self):
        return sorted(os.path.basename(d) for d in
                      glob.glob(os.path.join(self.wd, "TARS", "*", "store", "*", "*")))

    def _links(self):
        return sorted(os.path.relpath(p, os.path.join(self.wd, "TARS")) for p in
                      glob.glob(os.path.join(self.wd, "TARS", self.ARCH, "*", "*.tar.gz")))

    def _args(self, **kw):
        a = dict(workDir=self.wd, architecture=self.ARCH, maxAgeDays=None, minFreeGb=None, dryRun=False,
                 diskPressureOnly=True, allArchitectures=True, keepRecentDays=2.0, leftovers=False)
        a.update(kw)
        return Namespace(**a)

    def test_an_evicted_package_takes_its_tarball(self):
        self._dist("ROOT", "Gaudi", self.H2)                         # ROOT's dist names Gaudi
        with patch("bits.commands.prune._free_bytes", side_effect=[0, 0, 50 * 1024**3]):
            bits_prune(self._args(minFreeGb=10), parser=None)          # Gaudi goes (first by name)
        self.assertEqual(len(_list_all_sentinels(self.wd)), 1)
        self.assertEqual(self._stored(), [self.H1, self.H3])
        self.assertEqual(self._links(), ["x86_64-el9/Moore/Moore-1-1.x86_64-el9.tar.gz",
                                         "x86_64-el9/ROOT/ROOT-1-1.x86_64-el9.tar.gz"])
        self.assertEqual(self._dist_links(), ["Moore/Moore-1-1/Moore-1-1.x86_64-el9.tar.gz",
                                              "ROOT/ROOT-1-1/ROOT-1-1.x86_64-el9.tar.gz"])
        self.assertFalse(os.path.exists(os.path.join(self.wd, "TARS", self.ARCH, "dist", "Gaudi")))

    def test_an_empty_directory_a_build_just_made_stays(self):
        fresh = os.path.join(self.wd, "TARS", self.ARCH, "dist", "Allen", "Allen-1-1")
        os.makedirs(fresh)
        bits_prune(self._args(leftovers=True), parser=None)
        self.assertTrue(os.path.isdir(fresh))

    def test_a_tarball_of_no_installed_package_is_a_leftover(self):
        self._tarball("Rec", "4" * 40, mtime=time.time())             # recent: stays
        bits_prune(self._args(leftovers=True), parser=None)
        self.assertEqual(self._stored(), [self.H1, self.H2, "4" * 40])
        self.assertNotIn("x86_64-el9/Moore/Moore-1-1.x86_64-el9.tar.gz", self._links())
        self.assertFalse(os.path.exists(os.path.join(self.wd, "TARS", self.ARCH, "dist", "Moore")))
        self.assertTrue(os.path.isdir(os.path.join(self.wd, "TARS", self.ARCH, "store")))

    def test_a_tarball_only_here_stays(self):
        self._package("Rec", "5" * 40)
        self._tarball("Rec", "5" * 40, stored=False)
        self._tarball("Allen", "6" * 40, stored=False)               # not installed either
        with patch("bits.commands.prune._free_bytes", return_value=0):
            bits_prune(self._args(minFreeGb=10, keepRecentDays=0, leftovers=True), parser=None)
        self.assertEqual(_list_all_sentinels(self.wd), [])           # every package evicted
        self.assertEqual(self._stored(), ["5" * 40, "6" * 40])        # not their unstored tarballs

    def test_assume_stored(self):
        self._tarball("Allen", "6" * 40, stored=False)
        bits_prune(self._args(leftovers=True, assumeStored=True), parser=None)
        self.assertNotIn("6" * 40, self._stored())

    def test_stored_tarballs_also_of_installed_packages(self):
        self._tarball("Rec", "5" * 40, stored=False)                  # only here: stays
        self._tarball("Allen", "6" * 40, mtime=time.time())           # recent: stays
        build = os.path.join(self.wd, "BUILD", "7" * 40)
        os.makedirs(build)
        os.utime(build, (self.old, self.old))                          # not asked for: stays
        bits_prune(self._args(storedTarballs=-1.0), parser=None)
        self.assertEqual(self._stored(), ["5" * 40, "6" * 40])
        self.assertEqual(len(_list_all_sentinels(self.wd)), 2)        # the packages stay
        self.assertTrue(os.path.isdir(build))
        self.assertEqual(self._links(), ["x86_64-el9/Allen/Allen-1-1.x86_64-el9.tar.gz",
                                         "x86_64-el9/Rec/Rec-1-1.x86_64-el9.tar.gz"])

    def test_stored_tarballs_by_their_own_age(self):
        self._tarball("Rec", "5" * 40, mtime=time.time() - 5 * 86400)   # 5 days
        bits_prune(self._args(storedTarballs=7.0, keepRecentDays=14.0), parser=None)
        self.assertEqual(self._stored(), ["5" * 40])                    # only the 10-day ones went
        self.assertEqual(len(_list_all_sentinels(self.wd)), 2)

    def test_dry_run_counts_the_tarball(self):
        entry = [e for e in _list_all_sentinels(self.wd) if "ROOT" in e.sentinel_path][0]
        self.assertGreaterEqual(_try_evict(entry, dry_run=True), 100)
        self.assertIn(self.H1, self._stored())


class MarkInStoreTest(unittest.TestCase):
    """final_sync marks a tarball the write store has, so prune may drop the local copy."""

    def _sync(self, write_store, private=None, taken=None):
        from bits.build import run as build
        wd = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, wd, True)
        h = "ab" + "c" * 38
        d = os.path.join(wd, "TARS", ARCH, "store", h[:2], h)
        os.makedirs(d)
        spec = {"package": "A", "version": "1", "revision": "1", "hash": h, "requires": [],
                "full_requires": [], "full_runtime_requires": []}
        if private is not None:                      # a build that may not be redistributed
            spec["redistributable"] = "none"
        args = Namespace(workDir=wd, architecture=ARCH, manifest=None, aggressiveCleanup=False,
                         storeIntegrity=False)
        helper = MagicMock(write_store=write_store)
        helper.stores_restricted.return_value = bool(private)
        helper.upload_symlinks_and_tarball.return_value = taken
        with patch.object(build, "create_dist_links"), patch.object(build, "package_info"), \
             patch("bits.cleanup.touch_sentinel"):
            build.final_sync(spec, {"A": spec}, args, helper)
        if private is False:
            helper.upload_symlinks_and_tarball.assert_not_called()
            return None
        helper.upload_symlinks_and_tarball.assert_called_once()
        return os.path.exists(os.path.join(d, ".in-store"))

    def test_a_nightly_package_is_uploaded_to_expire(self):
        from bits.build import run as build
        wd = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, wd, True)
        templates = {"nightly_packages": ["ROOT"], "nightly_expire_days": 8}
        for pkg, days in (("ROOT", 8), ("zlib", None)):
            spec = {"package": pkg, "version": "1", "revision": "1", "hash": "ab" + "c" * 38,
                    "requires": [], "full_requires": [], "full_runtime_requires": []}
            args = Namespace(workDir=wd, architecture=ARCH, manifest=None, aggressiveCleanup=False,
                             storeIntegrity=False, cvmfsTemplates=templates)
            helper = MagicMock(write_store="")
            with patch.object(build, "create_dist_links"), patch.object(build, "package_info"), \
                 patch("bits.cleanup.touch_sentinel"):
                build.final_sync(spec, {pkg: spec}, args, helper)
            self.assertEqual(helper.upload_symlinks_and_tarball.call_args[0][0].get("store_expire_days"), days)

    def test_the_sentinel_stands_beside_the_install_tree(self):
        # A shared family package's sentinel: share/externals/A/1-1, not <build arch>/A/1-1.
        # NEGATIVE CONTROL: pass args.architecture and no family and this fails.
        from bits.build import run as build
        wd = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, wd, True)
        spec = {"package": "A", "version": "1", "revision": "1", "hash": "ab" + "c" * 38,
                "requires": [], "full_requires": [], "full_runtime_requires": [],
                "architecture": "share", "pkg_family": "externals"}
        args = Namespace(workDir=wd, architecture=ARCH, manifest=None, aggressiveCleanup=False,
                         storeIntegrity=False)
        with patch.object(build, "create_dist_links"), patch.object(build, "package_info"), \
             patch("bits.cleanup.touch_sentinel") as touch:
            build.final_sync(spec, {"A": spec}, args, MagicMock(write_store=""))
        touch.assert_called_once_with(wd, "share", "A", "1-1", record_size=True,
                                      family="externals")

    def test_one_not_to_be_redistributed(self):
        self.assertIsNone(self._sync("b3://store", private=False))     # never to a store anyone may read
        self.assertTrue(self._sync("bits-store+https://h/store", private=True))
        # bits-store did not take it (no capability or binding): kept, never marked as stored
        self.assertFalse(self._sync("bits-store+https://h/store", private=True, taken=False))

    def test_with_a_write_store(self):
        self.assertTrue(self._sync("b3://store"))

    def test_without_one(self):
        self.assertFalse(self._sync(""))


class PublishRecordRefreshTest(unittest.TestCase):
    """mark_published_from reads the publish record fetched now, not a copy a
    previous run left in MANIFESTS/retention."""

    def test_the_record_is_fetched_afresh(self):
        import json
        from bits.cleanup import mark_published_from, published_marker_path
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        old = os.path.join(work, "MANIFESTS", "retention")
        os.makedirs(old)
        with open(os.path.join(old, "cvmfs-status.json"), "w") as fh:
            json.dump({"packages": []}, fh)
        rec = {"packages": [{"package": "zlib", "version": "1.3", "platform": "x86_64-el9",
                             "pkg_id": "zlib-1.3-2-x86_64-el9"}]}

        def fake(source, destDir, work_dir, dest_filename=None):
            with open(os.path.join(destDir, dest_filename), "w") as fh:
                json.dump(rec, fh)
            return True
        with patch("bits.build.download.download_urllib2", side_effect=fake):
            mark_published_from(work, "https://cvmfs.example/cvmfs-status.json")
        self.assertTrue(os.path.exists(published_marker_path(work, "x86_64-el9", "zlib", "1.3-2")))


class PublishRecordArchitectureTest(unittest.TestCase):
    """A marker is keyed by the build's architecture, which the record names, not
    by the console platform (x86_64-el9 for x86_64-el9-gcc14-opt)."""

    def test_markers_by_architecture(self):
        # NEGATIVE CONTROL: key by "platform" and the first marker is under x86_64-el9.
        import json
        from bits.cleanup import mark_published_from, published_marker_path
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        arch = "x86_64-el9-gcc14-opt"
        rec = os.path.join(work, "cvmfs-status.json")
        with open(rec, "w") as fh:
            json.dump({"packages": [
                {"package": "zlib", "version": "", "platform": "x86_64-el9",
                 "pkg_id": "zlib-1.3-2-" + arch, "architecture": arch, "version_dir": "1.3-2"},
                {"package": "..", "version_dir": "x", "architecture": arch}]}, fh)
        with self.assertLogs("bits", level="WARNING"):
            mark_published_from(work, rec)
        self.assertTrue(os.path.exists(published_marker_path(work, arch, "zlib", "1.3-2")))
        self.assertEqual(os.listdir(os.path.join(work, ".published")), [arch])
        self.assertEqual(os.listdir(os.path.join(work, ".published", arch)), ["zlib"])


class FamilySentinelTest(unittest.TestCase):
    """A sentinel stands beside its install tree: a family's, a shared one."""

    def test_found_sized_and_evicted_with_its_tree(self):
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        for arch, family, pkg in (("share", "", "data"), (ARCH, "externals", "foo"), (ARCH, "", "bar")):
            tree = os.path.join(work, arch, *([family] if family else []), pkg, "1-1")
            os.makedirs(tree)
            with open(os.path.join(tree, "f"), "w") as fh:
                fh.write("x" * 5000)
            _used(work, arch, pkg, "1-1", record_size=True, family=family)
        got = {e.pkg_dir: e for e in _list_all_sentinels(work)}
        foo = os.path.join(work, ARCH, "externals", "foo", "1-1")
        self.assertEqual(sorted(got), sorted([os.path.join(work, "share", "data", "1-1"), foo,
                                              os.path.join(work, ARCH, "bar", "1-1")]))
        self.assertGreater(got[foo].size_bytes, 0)                    # sized, not 0
        self.assertGreater(_try_evict(got[foo], dry_run=False), 0)
        self.assertFalse(os.path.exists(foo))
        self.assertFalse(os.path.exists(os.path.join(work, ".packages", ARCH, "externals")))
        self.assertTrue(os.path.exists(sentinel_path(work, ARCH, "bar", "1-1")))

    def test_an_old_sentinel_at_a_bridge_link_frees_nothing(self):
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        tree = os.path.join(work, "own-abc", "GCC", "15-1")   # the own-hash tree, in use
        os.makedirs(tree)
        with open(os.path.join(tree, "f"), "w") as fh:
            fh.write("x" * 5000)
        os.makedirs(os.path.join(work, ARCH, "GCC"))
        os.symlink(tree, os.path.join(work, ARCH, "GCC", "15-1"))   # the build arch's bridge
        h = "ab" * 20
        with open(os.path.join(tree, ".build-hash"), "w") as fh:
            fh.write(h)
        stored = os.path.join(work, "TARS", "own-abc", "store", h[:2], h)
        os.makedirs(stored)
        mark_in_store(work, "own-abc", h)
        _used(work, ARCH, "GCC", "15-1", record_size=True)  # as bits did before
        entry = _list_sentinels(work, ARCH)[0]
        self.assertEqual(_try_evict(entry, dry_run=False, assume_stored=True), 0)
        self.assertTrue(os.path.isfile(os.path.join(tree, "f")))
        self.assertTrue(os.path.isdir(stored))                         # its tarball stays
        self.assertFalse(os.path.exists(entry.sentinel_path))
        _used(work, ARCH, "GCC", "15-1")                      # retention drops it
        with patch("bits.store.gc._localize_manifest", return_value="m.json"), \
             patch("bits.trust.signatures.trusted_records",
                   return_value=("kid", [{"effective_architecture": ARCH}])):
            retention_sweep(Namespace(workDir=work, dryRun=False, trustManifests=["m"]), None)
        self.assertFalse(os.path.exists(entry.sentinel_path))
        self.assertTrue(os.path.isfile(os.path.join(tree, "f")))


class RetentionEmptySetTest(unittest.TestCase):
    """A verified but empty signed manifest sweeps nothing: it may be a transient one."""

    def test_an_empty_certified_set_sweeps_nothing(self):
        from bits import cleanup
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        tree = os.path.join(work, ARCH, "zlib", "1-1")
        os.makedirs(tree)
        old = time.time() - 30 * 86400
        os.utime(tree, (old, old))
        args = Namespace(workDir=work, dryRun=False, retainStore="b3://s", graceDays=1.0)
        with patch("bits.build.trusted_reuse.derive_trust_manifest_srcs",
                   return_value=["b3://s/MANIFESTS/common-manifest-%s.json" % ARCH]), \
             patch("bits.store.gc._localize_manifest", return_value="m.json"), \
             patch("bits.trust.signatures.trusted_records", return_value=("kid", [])):
            with self.assertRaisesRegex(Refused, "refusing to sweep"):   # nothing verified
                cleanup.retention_sweep(args, None)
        self.assertTrue(os.path.isdir(tree))
        shared = "b3://s/MANIFESTS/common-manifest-shared.json"       # another arch's is not
        with patch("bits.build.trusted_reuse.derive_trust_manifest_srcs",
                   return_value=["b3://s/MANIFESTS/common-manifest-%s.json" % ARCH, shared]), \
             patch("bits.store.gc._localize_manifest", side_effect=lambda s, w: s), \
             patch("bits.trust.signatures.trusted_records", side_effect=lambda p: (
                 "kid", [{"effective_architecture": "shared"}] if p == shared else [])):
            self.assertIsNone(cleanup.retention_sweep(args, None))
        self.assertTrue(os.path.isdir(tree))


class RetentionDryRunTest(unittest.TestCase):
    """bits cleanup --retain --dry-run removes nothing, sentinels and links included."""

    def test_dry_run_unlinks_nothing(self):
        from bits import cleanup
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        sentinel = os.path.join(work, ".packages", "el9", "gone", "1-1")
        os.makedirs(os.path.dirname(sentinel))
        open(sentinel, "w").close()
        os.makedirs(os.path.join(work, "BUILD"))
        link = os.path.join(work, "BUILD", "gone-latest")
        os.symlink("nowhere", link)
        os.makedirs(os.path.join(work, "el9"))
        for dry_run, kept in ((True, True), (False, False)):
            args = Namespace(workDir=work, dryRun=dry_run, trustManifests=["m.json"])
            with patch("bits.store.gc._localize_manifest", return_value="m.json"), \
                 patch("bits.trust.signatures.trusted_records",
                       return_value=("kid", [{"effective_architecture": "el9"}])):
                self.assertIsNone(cleanup.retention_sweep(args, None))
            self.assertEqual((os.path.exists(sentinel), os.path.lexists(link)), (kept, kept))

    def test_a_dry_run_writes_no_publish_marker_but_uses_it(self):
        # NEGATIVE CONTROL: write the markers in a dry run too and .published appears.
        import json
        from bits import cleanup
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        os.makedirs(os.path.join(work, "el9", "zlib", "1-1"))
        rec = os.path.join(work, "status.json")
        with open(rec, "w") as fh:
            json.dump({"packages": [{"package": "zlib", "architecture": "el9",
                                     "version_dir": "1-1"}]}, fh)
        entry = {"effective_architecture": "el9", "package": "zlib", "version": "1",
                 "revision": "1", "hash": "ab" * 20}
        args = Namespace(workDir=work, dryRun=True, trustManifests=["m.json"],
                         markPublishedFrom=rec)
        with patch("bits.store.gc._localize_manifest", return_value="m.json"), \
             patch("bits.trust.signatures.trusted_records", return_value=("kid", [entry])), \
             patch("bits.cleanup.info") as said:
            self.assertIsNone(cleanup.retention_sweep(args, None))
        self.assertFalse(os.path.exists(os.path.join(work, ".published")))
        self.assertIn(1, [c[0][4] for c in said.call_args_list
                          if c[0][0].startswith("retention: arches on disk")])   # released


class InUseTest(unittest.TestCase):
    """A build's in-use file lists what it touched while the build runs."""

    def setUp(self):
        self.work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.work, True)
        self.addCleanup(_end_build)

    def test_listed_while_held_stale_once_released(self):
        from bits.cleanup import IN_USE, _in_use
        touch_sentinel(self.work, ARCH, "zlib", "1.3-1")
        touch_sentinel(self.work, "share", "data", "1-1", family="externals")
        self.assertEqual(_in_use(self.work, prune=True),
                         {ARCH + "/zlib/1.3-1", "share/externals/data/1-1"})
        _end_build()                                    # the build exits
        self.assertEqual(_in_use(self.work), set())
        self.assertEqual(len(os.listdir(os.path.join(self.work, IN_USE))), 1)
        _in_use(self.work, prune=True)
        self.assertEqual(os.listdir(os.path.join(self.work, IN_USE)), [])

    def test_builder_threads_share_one_held_file(self):
        # NEGATIVE CONTROL: without the lock, records land in files no one holds.
        import threading
        from bits.cleanup import _in_use
        start = threading.Barrier(8)

        def touch(i):
            start.wait()
            touch_sentinel(self.work, ARCH, "p%d" % i, "1-1")
        threads = [threading.Thread(target=touch, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(_in_use(self.work, prune=True),
                         {"%s/p%d/1-1" % (ARCH, i) for i in range(8)})

    def test_the_retention_sweep_keeps_what_a_running_build_uses(self):
        # NEGATIVE CONTROL: drop the in-use keep in retention_sweep and both go.
        from bits.cleanup import retention_sweep
        h = "cd" * 20
        tree = os.path.join(self.work, ARCH, "zlib", "1-1")
        stored = os.path.join(self.work, "TARS", ARCH, "store", h[:2], h)
        for d in (tree, stored):
            os.makedirs(d)
        with open(os.path.join(tree, ".build-hash"), "w") as fh:
            fh.write(h)
        open(os.path.join(stored, "zlib-1-1.%s.tar.gz" % ARCH), "w").close()
        touch_sentinel(self.work, ARCH, "zlib", "1-1")
        old = time.time() - 30 * 86400
        for d in (tree, stored):
            os.utime(d, (old, old))
        args = Namespace(workDir=self.work, dryRun=False, trustManifests=["m"])
        certified = ("kid", [{"effective_architecture": ARCH, "package": "other"}])
        with patch("bits.store.gc._localize_manifest", return_value="m.json"), \
             patch("bits.trust.signatures.trusted_records", return_value=certified):
            self.assertIsNone(retention_sweep(args, None))
            self.assertTrue(os.path.isdir(tree) and os.path.isdir(stored))
            _end_build()                                # once it has ended, they go
            self.assertIsNone(retention_sweep(args, None))
        self.assertFalse(os.path.exists(tree) or os.path.exists(stored))


class RetentionHashTest(unittest.TestCase):
    """The retention sweep removes only <h2>/<hash> folders of a bits (SHA-1) hash."""

    def test_only_a_sha1_folder_goes(self):
        # NEGATIVE CONTROL: match 40 to 64 hex digits and the longer one goes too.
        from bits import cleanup
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        old = time.time() - 30 * 86400
        dirs = {}
        for name in ("ab" * 20, "ab" * 32):
            d = dirs[name] = os.path.join(work, "TARS", ARCH, "store", "ab", name)
            os.makedirs(d)
            open(os.path.join(d, "x.tar.gz"), "w").close()
            os.utime(d, (old, old))
        os.makedirs(os.path.join(work, ARCH))
        args = Namespace(workDir=work, dryRun=False, trustManifests=["m"])
        with patch("bits.store.gc._localize_manifest", return_value="m.json"), \
             patch("bits.trust.signatures.trusted_records",
                   return_value=("kid", [{"effective_architecture": ARCH, "package": "x"}])):
            self.assertIsNone(cleanup.retention_sweep(args, None))
        self.assertEqual({n: os.path.isdir(d) for n, d in dirs.items()},
                         {"ab" * 20: False, "ab" * 32: True})


class OnDiskArchesTest(unittest.TestCase):
    """The work dir's own folders are not architectures (TESTS: --run-tests's)."""

    def test_tests_is_not_an_architecture(self):
        with tempfile.TemporaryDirectory() as w:
            for d in ("slc9_x86-64", "TESTS", "TARS/el9", "BUILD"):
                os.makedirs(os.path.join(w, d))
            self.assertEqual(_on_disk_arches(w), {"slc9_x86-64", "el9"})


if __name__ == "__main__":
    unittest.main()
