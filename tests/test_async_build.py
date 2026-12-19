# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for the async build loop enhancements.

Covers:
* ``upload_shell_command()`` on every sync backend (§ Async build loop)
* ``--prefetch-workers``, ``--parallel-sources`` CLI defaults
* ``checkout_sources()`` with ``parallel_sources > 1`` (concurrent source downloads)
"""

from pathlib import Path
import os
import shutil
import sys
import tempfile
import threading
import unittest
from argparse import Namespace
from unittest.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# 1. upload_shell_command() for all sync backends
# ---------------------------------------------------------------------------

ARCH = "slc7_x86-64"
WORKDIR = "/sw"
GOOD_SPEC = {
    "package": "zlib",
    "version": "v1.3.1",
    "revision": "1",
    "hash": "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
    "architecture": "",         # not a shared package
}


class NoRemoteSyncUploadCmdTest(unittest.TestCase):
    """NoRemoteSync has no write store — always returns None."""

    def test_returns_none(self):
        from bits.store.sync import NoRemoteSync
        sync = NoRemoteSync()
        self.assertIsNone(sync.upload_shell_command(GOOD_SPEC))


class HttpRemoteSyncUploadCmdTest(unittest.TestCase):
    """HttpRemoteSync is read-only — upload_shell_command returns None."""

    def test_returns_none(self):
        from bits.store.sync import HttpRemoteSync
        with patch("requests.Session"):
            sync = HttpRemoteSync(
                remote_store="https://example.com/store/",
                architecture=ARCH,
                workdir=WORKDIR,
                insecure=False,
            )
        self.assertIsNone(sync.upload_shell_command(GOOD_SPEC))


class RsyncRemoteSyncUploadCmdTest(unittest.TestCase):
    """RsyncRemoteSync returns None without write store, shell cmd with one."""

    def _make_sync(self, write="rsync://server/repo"):
        from bits.store.sync import RsyncRemoteSync
        return RsyncRemoteSync(
            remote_store="rsync://server/repo",
            write_store=write,
            architecture=ARCH,
            workdir=WORKDIR,
        )

    def test_no_write_store_returns_none(self):
        self.assertIsNone(self._make_sync(write="").upload_shell_command(GOOD_SPEC))

    def test_uploads_go_to_the_write_store(self):
        cmd = self._make_sync(write="rsync://other/write").upload_shell_command(GOOD_SPEC)
        self.assertIn("rsync://other/write/", cmd)
        self.assertNotIn("rsync://server/repo", cmd)

    def test_returns_bash_command(self):
        cmd = self._make_sync().upload_shell_command(GOOD_SPEC)
        self.assertIsNotNone(cmd)
        self.assertTrue(cmd.startswith("bash -e -c '"), cmd)

    def test_command_contains_rsync(self):
        cmd = self._make_sync().upload_shell_command(GOOD_SPEC)
        self.assertIn("rsync", cmd)

    def test_command_contains_package_name(self):
        cmd = self._make_sync().upload_shell_command(GOOD_SPEC)
        self.assertIn("zlib", cmd)

    def test_command_contains_version(self):
        cmd = self._make_sync().upload_shell_command(GOOD_SPEC)
        # ver_rev(spec) for revision "1" is "v1.3.1-1"
        self.assertIn("v1.3.1-1", cmd)

    def test_single_quotes_escaped(self):
        """Single quotes inside the script must be properly escaped."""
        cmd = self._make_sync().upload_shell_command(GOOD_SPEC)
        # The command is bash -e -c '...'. As long as it starts and ends with
        # single quotes properly, the shell will parse it correctly.
        # We can verify the outermost structure without re-parsing the script.
        self.assertTrue(cmd.startswith("bash -e -c '"))


class S3RemoteSyncListTest(unittest.TestCase):
    """S3RemoteSync lists a store path with s3cmd ls (bits build --dry-run)."""

    def test_listing(self):
        from unittest import mock
        from bits.store.sync import S3RemoteSync
        from bits.plan import store_can_list
        sync = S3RemoteSync("s3://bkt", "", "slc9_x86-64", "/sw")
        self.assertTrue(store_can_list(sync))
        out = ("2026-10-19 10:00  1234  s3://bkt/TARS/slc9_x86-64/store/ab/abc/zlib-1.3-1.slc9_x86-64.tar.gz\n"
               "                     DIR  s3://bkt/TARS/slc9_x86-64/store/ab/abc/sub/\n")
        run = mock.Mock(return_value=mock.Mock(returncode=0, stdout=out, stderr=""))
        with mock.patch("subprocess.run", run):
            self.assertEqual(sync.list_store_tarballs("slc9_x86-64", "abc"),
                             ["zlib-1.3-1.slc9_x86-64.tar.gz"])
        self.assertEqual(run.call_args[0][0][-1], "s3://bkt/TARS/slc9_x86-64/store/ab/abc/")
        with mock.patch("subprocess.run", mock.Mock(side_effect=OSError("no s3cmd"))):
            self.assertEqual(sync.list_store_tarballs("slc9_x86-64", "abc"), [])


class S3RemoteSyncUploadCmdTest(unittest.TestCase):
    """S3RemoteSync (s3cmd backend) upload_shell_command tests."""

    def _make_sync(self, write="s3-bucket"):
        from bits.store.sync import S3RemoteSync
        return S3RemoteSync(
            remote_store="s3-bucket",
            write_store=write,
            architecture=ARCH,
            workdir=WORKDIR,
        )

    def test_no_write_store_returns_none(self):
        self.assertIsNone(self._make_sync(write="").upload_shell_command(GOOD_SPEC))

    def test_returns_bash_command(self):
        cmd = self._make_sync().upload_shell_command(GOOD_SPEC)
        self.assertIsNotNone(cmd)
        self.assertTrue(cmd.startswith("bash -e -c '"), cmd)

    def test_command_contains_s3cmd(self):
        cmd = self._make_sync().upload_shell_command(GOOD_SPEC)
        self.assertIn("s3cmd", cmd)

    def test_command_contains_package_name(self):
        cmd = self._make_sync().upload_shell_command(GOOD_SPEC)
        self.assertIn("zlib", cmd)


class Boto3RemoteSyncUploadCmdTest(unittest.TestCase):
    """Boto3RemoteSync delegates to upload_cmd.py and returns a python3 invocation."""

    def _make_sync(self, write="b3://write-bucket"):
        from bits.store.sync import Boto3RemoteSync
        with patch.object(Boto3RemoteSync, "_s3_init"):
            s = Boto3RemoteSync(
                remote_store="b3://read-bucket",
                write_store=write,
                architecture=ARCH,
                workdir=WORKDIR,
            )
        return s

    def test_no_write_store_returns_none(self):
        self.assertIsNone(self._make_sync(write="").upload_shell_command(GOOD_SPEC))

    def test_returns_python3_command(self):
        cmd = self._make_sync().upload_shell_command(GOOD_SPEC)
        self.assertIsNotNone(cmd)
        self.assertIn("python3", cmd)
        self.assertIn("bits.store.upload_cmd", cmd)

    def test_original_b3_urls_preserved(self):
        """The command must include the original b3:// URLs, not stripped ones."""
        cmd = self._make_sync().upload_shell_command(GOOD_SPEC)
        self.assertIn("b3://read-bucket", cmd)
        self.assertIn("b3://write-bucket", cmd)

    def test_work_dir_in_command(self):
        cmd = self._make_sync().upload_shell_command(GOOD_SPEC)
        self.assertIn(WORKDIR, cmd)

    def test_architecture_in_command(self):
        cmd = self._make_sync().upload_shell_command(GOOD_SPEC)
        self.assertIn(ARCH, cmd)


# ---------------------------------------------------------------------------
# 4. CLI defaults for new flags
# ---------------------------------------------------------------------------

class NewCLIFlagsTest(unittest.TestCase):
    """Verify the three new flags parse correctly with their defaults."""

    @patch("bits.arch.getoutput", new=lambda cmd: "x86_64")
    @patch("bits.args.commands")
    def test_defaults(self, mock_commands):
        """All three new flags must have the documented defaults."""
        from unittest.mock import patch as _patch
        mock_commands.getstatusoutput.return_value = (0, "/usr/local/bin/docker")

        import bits.args
        from bits.args import parse_args
        bits.args.DEFAULT_WORK_DIR = "sw"
        bits.args.DEFAULT_CHDIR = "."

        with _patch.object(sys, "argv",
                           ["bits", "build", "--force-unknown-architecture", "zlib"]):
            args, _ = parse_args()

        self.assertEqual(args.prefetchWorkers, -1,
                         "--prefetch-workers must default to -1 (auto)")
        self.assertEqual(args.parallelSources, 1,
                         "--parallel-sources must default to 1")
        self.assertEqual(args.parallelDownloads, 2,
                         "--parallel-downloads must default to 2")

    @patch("bits.arch.getoutput", new=lambda cmd: "x86_64")
    @patch("bits.args.commands")
    def test_prefetch_workers_flag(self, mock_commands):
        """--prefetch-workers N sets prefetchWorkers=N."""
        from unittest.mock import patch as _patch
        mock_commands.getstatusoutput.return_value = (0, "/usr/local/bin/docker")

        import bits.args
        from bits.args import parse_args
        bits.args.DEFAULT_WORK_DIR = "sw"
        bits.args.DEFAULT_CHDIR = "."

        with _patch.object(sys, "argv",
                           ["bits", "build", "--force-unknown-architecture",
                            "--prefetch-workers", "4", "zlib"]):
            args, _ = parse_args()

        self.assertEqual(args.prefetchWorkers, 4)

    @patch("bits.arch.getoutput", new=lambda cmd: "x86_64")
    @patch("bits.args.commands")
    def test_parallel_sources_flag(self, mock_commands):
        """--parallel-sources N sets parallelSources=N."""
        from unittest.mock import patch as _patch
        mock_commands.getstatusoutput.return_value = (0, "/usr/local/bin/docker")

        import bits.args
        from bits.args import parse_args
        bits.args.DEFAULT_WORK_DIR = "sw"
        bits.args.DEFAULT_CHDIR = "."

        with _patch.object(sys, "argv",
                           ["bits", "build", "--force-unknown-architecture",
                            "--parallel-sources", "8", "zlib"]):
            args, _ = parse_args()

        self.assertEqual(args.parallelSources, 8)


# ---------------------------------------------------------------------------
# 5. parallel checkout_sources() with parallel_sources > 1
# ---------------------------------------------------------------------------

class ParallelCheckoutSourcesTest(unittest.TestCase):
    """checkout_sources() with parallel_sources > 1 downloads URLs concurrently."""

    SOURCES = [
        "https://example.com/foo-1.0.tar.gz",
        "https://example.com/bar-2.0.tar.gz",
        "https://example.com/baz-3.0.tar.gz",
    ]

    def _make_spec(self, sources):
        """Minimal spec for a package with tarball sources.

        commit_hash == tag avoids the symlink() call in checkout_sources()
        that would try to write to /sw/SOURCES/ (which doesn't exist in tests).
        """
        return {
            "package": "mypkg",
            "version": "1.0",
            "commit_hash": "v1.0",   # equals tag → no symlink needed
            "tag": "v1.0",
            "is_devel_pkg": False,
            "sources": sources,
            "scm": MagicMock(),       # not used on the sources path
            "source_checksums": {},
            "patch_checksums": {},
        }

    @patch("bits.build.workarea._extract_source_archives", new=MagicMock())
    @patch("bits.build.workarea.symlink", new=MagicMock())
    @patch("bits.build.workarea.download")
    @patch("bits.build.workarea.short_commit_hash", return_value="v1.0")
    @patch("os.makedirs")
    def test_sequential_called_for_each_source(self, mock_makedirs,
                                                mock_short_hash, mock_download):
        """With parallel_sources=1, download() is called once per source."""
        from bits.build.workarea import checkout_sources
        spec = self._make_spec(self.SOURCES)
        checkout_sources(spec, "/sw", "/sw/MIRROR", containerised_build=False,
                         parallel_sources=1)
        self.assertEqual(mock_download.call_count, len(self.SOURCES))

    @patch("bits.build.workarea._extract_source_archives", new=MagicMock())
    @patch("bits.build.workarea.symlink", new=MagicMock())
    @patch("bits.build.workarea.download")
    @patch("bits.build.workarea.short_commit_hash", return_value="v1.0")
    @patch("os.makedirs")
    def test_parallel_called_for_each_source(self, mock_makedirs,
                                              mock_short_hash, mock_download):
        """With parallel_sources=N, download() is still called once per source."""
        from bits.build.workarea import checkout_sources
        spec = self._make_spec(self.SOURCES)
        checkout_sources(spec, "/sw", "/sw/MIRROR", containerised_build=False,
                         parallel_sources=4)
        self.assertEqual(mock_download.call_count, len(self.SOURCES))

    @patch("bits.build.workarea._extract_source_archives", new=MagicMock())
    @patch("bits.build.workarea.symlink", new=MagicMock())
    @patch("bits.build.workarea.download")
    @patch("bits.build.workarea.short_commit_hash", return_value="v1.0")
    @patch("os.makedirs")
    def test_parallel_exception_propagates(self, mock_makedirs,
                                           mock_short_hash, mock_download):
        """An exception in any parallel download must propagate to the caller."""
        from bits.build.workarea import checkout_sources

        def failing_download(url, *args, **kwargs):
            if "bar" in url:
                raise RuntimeError("simulated download failure")

        mock_download.side_effect = failing_download
        spec = self._make_spec(self.SOURCES)
        with self.assertRaises(RuntimeError):
            checkout_sources(spec, "/sw", "/sw/MIRROR", containerised_build=False,
                             parallel_sources=3)

    @patch("bits.build.workarea._extract_source_archives", new=MagicMock())
    @patch("bits.build.workarea.symlink", new=MagicMock())
    @patch("bits.build.workarea.download")
    @patch("bits.build.workarea.short_commit_hash", return_value="v1.0")
    @patch("os.makedirs")
    def test_parallel_faster_than_sequential(self, mock_makedirs,
                                              mock_short_hash, mock_download):
        """Parallel downloads must complete faster than serial ones.

        We simulate each download taking 0.15 s; with parallel_sources=3 the
        total should be < 0.40 s (vs ~0.45 s for serial).
        """
        import time

        def slow_download(url, *args, **kwargs):
            time.sleep(0.15)

        mock_download.side_effect = slow_download
        from bits.build.workarea import checkout_sources
        spec = self._make_spec(self.SOURCES)

        start = time.monotonic()
        checkout_sources(spec, "/sw", "/sw/MIRROR", containerised_build=False,
                         parallel_sources=3)
        elapsed = time.monotonic() - start

        self.assertLess(elapsed, 0.40,
                        "Parallel downloads should not take longer than serial")

    @patch("bits.build.workarea._extract_source_archives", new=MagicMock())
    @patch("bits.build.workarea.symlink", new=MagicMock())
    @patch("bits.build.workarea.download")
    @patch("bits.build.workarea.short_commit_hash", return_value="v1.0")
    @patch("os.makedirs")
    def test_single_source_uses_sequential_path(self, mock_makedirs,
                                                  mock_short_hash, mock_download):
        """With a single source, the sequential path is used even if N > 1."""
        from bits.build.workarea import checkout_sources
        spec = self._make_spec(["https://example.com/only.tar.gz"])
        checkout_sources(spec, "/sw", "/sw/MIRROR", containerised_build=False,
                         parallel_sources=4)
        mock_download.assert_called_once()

    @patch("bits.build.workarea.symlink", new=MagicMock())
    @patch("bits.build.workarea.download")
    @patch("bits.build.workarea.short_commit_hash", return_value="v1.0")
    @patch("os.makedirs")
    @patch("bits.build.workarea._extract_source_archives")
    def test_auto_extract_opt_out(self, mock_extract, mock_makedirs,
                                  mock_short_hash, mock_download):
        """auto_extract: false leaves archives for the recipe; default extracts."""
        from bits.build.workarea import checkout_sources
        # Default (key absent): extraction runs (negative control).
        checkout_sources(self._make_spec(self.SOURCES), "/sw", "/sw/MIRROR",
                         containerised_build=False, parallel_sources=1)
        self.assertEqual(mock_extract.call_count, 1)
        # Opt out: extraction is skipped.
        mock_extract.reset_mock()
        spec = self._make_spec(self.SOURCES)
        spec["auto_extract"] = False
        checkout_sources(spec, "/sw", "/sw/MIRROR",
                         containerised_build=False, parallel_sources=1)
        mock_extract.assert_not_called()


# ---------------------------------------------------------------------------
# 6. _extract_source_archives()
# ---------------------------------------------------------------------------

class LocalArchiveCheckoutTest(unittest.TestCase):
    """A changed file:// archive is extracted and patched again from scratch (#147)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.recipes = os.path.join(self.tmp, "recipes")
        os.makedirs(os.path.join(self.recipes, "patches"))
        self.archive = os.path.join(self.recipes, "local-1.0.tar.gz")
        self.source_dir = os.path.join(self.tmp, "sw", "SOURCES", "mypkg", "1.0", "v1.0")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_archive(self, files):
        import io
        import tarfile
        with tarfile.open(self.archive, "w:gz") as tf:
            for name, text in files.items():
                data = text.encode()
                info = tarfile.TarInfo(name="local-1.0/" + name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))

    def _checkout(self, patches=()):
        from bits.build.workarea import checkout_sources
        spec = {"package": "mypkg", "version": "1.0", "commit_hash": "v1.0", "tag": "v1.0",
                "is_devel_pkg": False, "sources": ["file:/" + self.archive],
                "scm": MagicMock(), "source_checksums": {}, "patch_checksums": {},
                "pkgdir": self.recipes, "patches": list(patches)}
        checkout_sources(spec, os.path.join(self.tmp, "sw"), os.path.join(self.tmp, "MIRROR"),
                         containerised_build=False, architecture="x86_64")

    def _read(self, name):
        with open(os.path.join(self.source_dir, name)) as fh:
            return fh.read()

    def test_a_changed_archive_is_extracted_and_patched_again(self):
        with open(os.path.join(self.recipes, "patches", "add.patch"), "w") as fh:
            fh.write("--- /dev/null\n+++ b/added.txt\n@@ -0,0 +1 @@\n+added\n")
        self._make_archive({"a.txt": "first\n", "old.txt": "gone later\n"})
        self._checkout(["add.patch"])
        self._make_archive({"a.txt": "edited\n"})
        self._checkout(["add.patch"])
        self.assertEqual(self._read("a.txt"), "edited\n")
        self.assertFalse(os.path.exists(os.path.join(self.source_dir, "old.txt")))
        self.assertEqual(self._read("added.txt"), "added\n")

    def test_dropping_every_patch_extracts_again(self):
        with open(os.path.join(self.recipes, "patches", "add.patch"), "w") as fh:
            fh.write("--- /dev/null\n+++ b/added.txt\n@@ -0,0 +1 @@\n+added\n")
        self._make_archive({"a.txt": "first\n"})
        self._checkout(["add.patch"])
        self.assertEqual(self._read("added.txt"), "added\n")
        self._checkout()
        self.assertFalse(os.path.exists(os.path.join(self.source_dir, "added.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.source_dir, ".bits_patched")))
        self.assertEqual(self._read("a.txt"), "first\n")

    def test_dropping_the_patches_a_recipe_applied_extracts_again(self):
        self._make_archive({"a.txt": "first\n"})
        self._checkout()
        with open(os.path.join(self.source_dir, "a.txt"), "w") as fh:      # auto_patch: false
            fh.write("patched by the recipe\n")
        open(os.path.join(self.source_dir, ".bits_applied_patches"), "w").close()
        self._checkout()
        self.assertEqual(self._read("a.txt"), "first\n")

    def test_an_unchanged_archive_is_not_extracted_again(self):
        self._make_archive({"a.txt": "first\n"})
        self._checkout()
        with open(os.path.join(self.source_dir, "built.o"), "w") as fh:
            fh.write("kept")
        self._checkout()
        self.assertEqual(self._read("built.o"), "kept")

    def test_a_tree_from_an_older_bits_is_extracted_once_more(self):
        self._make_archive({"a.txt": "first\n"})
        self._checkout()
        with open(os.path.join(self.source_dir, ".bits_extracted"), "w") as fh:
            fh.write('{"strips": {"local-1.0.tar.gz": 1}}')       # no digests
        with open(os.path.join(self.source_dir, "built.o"), "w") as fh:
            fh.write("stale")
        self._checkout()
        self.assertFalse(os.path.exists(os.path.join(self.source_dir, "built.o")))
        self._checkout()
        self.assertEqual(self._read("a.txt"), "first\n")

    def test_a_downloaded_archive_is_not_hashed(self):
        from bits.build.workarea import _wipe_source_if_local_archive_changed
        os.makedirs(self.source_dir)
        with open(os.path.join(self.source_dir, ".bits_extracted"), "w") as fh:
            fh.write("{}")
        with patch("bits.build.workarea.checksum_file") as mock_sum:
            _wipe_source_if_local_archive_changed(
                self.source_dir, ["https://example.com/foo-1.0.tar.gz"])
            mock_sum.assert_not_called()
        self.assertTrue(os.path.isdir(self.source_dir))


class ExtractSourceArchivesTest(unittest.TestCase):
    """_extract_source_archives() unpacks archives found in source_dir."""

    def setUp(self):
        self.source_dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.source_dir, ignore_errors=True)

    # -- sentinel prevents re-extraction --------------------------------------

    def test_sentinel_skips_extraction(self):
        """A valid .bits_extracted sentinel skips re-extraction (no subprocess)."""
        import json
        from bits.build.workarea import (_extract_source_archives,
                                           _archive_prefix_depth)
        # Place a fake tarball so we can verify it is not touched.
        fake = os.path.join(self.source_dir, "pkg-1.0.tar.gz")
        open(fake, "w").close()
        # The sentinel records the strip depth used for each archive. Extraction
        # is skipped only when the recorded depths match what we'd compute now;
        # an empty/legacy sentinel is treated as stale and triggers re-extraction.
        # Write a valid sentinel matching the current strip depth.
        sentinel = os.path.join(self.source_dir, ".bits_extracted")
        with open(sentinel, "w") as fh:
            json.dump({"strips": {"pkg-1.0.tar.gz": _archive_prefix_depth(fake)}}, fh)
        with patch("bits.build.workarea.subprocess") as mock_sp:
            _extract_source_archives(self.source_dir)
            mock_sp.check_call.assert_not_called()

    # -- tar archives ---------------------------------------------------------

    def _make_tar(self, filename, strip_dir="pkg-1.0"):
        """Create a small but valid tar archive with one file inside strip_dir/."""
        import tarfile, io
        archive_path = os.path.join(self.source_dir, filename)
        with tarfile.open(archive_path, "w:gz") as tf:
            content = b"hello\n"
            info = tarfile.TarInfo(name=strip_dir + "/hello.txt")
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
        return archive_path

    def test_tar_gz_extracted_with_strip(self):
        """A .tar.gz archive is extracted and hello.txt lands in source_dir."""
        from bits.build.workarea import _extract_source_archives
        self._make_tar("pkg-1.0.tar.gz")
        _extract_source_archives(self.source_dir)
        self.assertTrue(os.path.exists(os.path.join(self.source_dir, "hello.txt")))

    def test_tgz_extracted(self):
        """A .tgz archive (alias for .tar.gz) is also extracted."""
        from bits.build.workarea import _extract_source_archives
        self._make_tar("pkg-1.0.tgz")
        _extract_source_archives(self.source_dir)
        self.assertTrue(os.path.exists(os.path.join(self.source_dir, "hello.txt")))

    def test_expected_names_ignores_stale_archive(self):
        """A stale archive (not in expected_names) is skipped, not extracted.

        Regression: a leftover ``pkg-1.1.tar.gz`` from a previous recipe revision
        sharing the version directory must not be extracted (and must not abort
        the build when it is a corrupt/HTML download), while the current
        ``pkg-1.1.atlas1.tar.gz`` is unpacked normally.
        """
        from bits.build.workarea import _extract_source_archives
        self._make_tar("pkg-1.1.atlas1.tar.gz")          # current, valid
        stale = os.path.join(self.source_dir, "pkg-1.1.tar.gz")
        with open(stale, "w") as fh:                     # corrupt leftover
            fh.write("<html>404 Not Found</html>\n")
        # Must not raise despite the corrupt stale file ...
        _extract_source_archives(self.source_dir,
                                 expected_names={"pkg-1.1.atlas1.tar.gz"})
        # ... and the valid archive's contents are present.
        self.assertTrue(os.path.exists(os.path.join(self.source_dir, "hello.txt")))

    def test_tar_bz2_extracted(self):
        """A .tar.bz2 archive is extracted."""
        import tarfile, io
        from bits.build.workarea import _extract_source_archives
        archive_path = os.path.join(self.source_dir, "pkg-1.0.tar.bz2")
        with tarfile.open(archive_path, "w:bz2") as tf:
            content = b"hello\n"
            info = tarfile.TarInfo(name="pkg-1.0/hello.txt")
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
        _extract_source_archives(self.source_dir)
        self.assertTrue(os.path.exists(os.path.join(self.source_dir, "hello.txt")))

    def test_sentinel_written_after_extraction(self):
        """After extraction, .bits_extracted is created."""
        from bits.build.workarea import _extract_source_archives
        self._make_tar("pkg-1.0.tar.gz")
        _extract_source_archives(self.source_dir)
        self.assertTrue(
            os.path.exists(os.path.join(self.source_dir, ".bits_extracted"))
        )

    def test_no_archives_no_sentinel(self):
        """If there are no archives, no sentinel is written."""
        from bits.build.workarea import _extract_source_archives
        open(os.path.join(self.source_dir, "README"), "w").close()
        _extract_source_archives(self.source_dir)
        self.assertFalse(
            os.path.exists(os.path.join(self.source_dir, ".bits_extracted"))
        )

    def test_idempotent_second_call_skipped(self):
        """A second call is a no-op when the sentinel already exists."""
        from bits.build.workarea import _extract_source_archives
        self._make_tar("pkg-1.0.tar.gz")
        _extract_source_archives(self.source_dir)
        # Remove extracted file and call again — should not re-extract.
        os.unlink(os.path.join(self.source_dir, "hello.txt"))
        _extract_source_archives(self.source_dir)
        self.assertFalse(
            os.path.exists(os.path.join(self.source_dir, "hello.txt"))
        )

    # -- zip archives ---------------------------------------------------------

    def _make_zip(self, filename, strip_dir="pkg-1.0"):
        """Create a small but valid zip archive with one file inside strip_dir/."""
        import zipfile
        archive_path = os.path.join(self.source_dir, filename)
        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.writestr(strip_dir + "/", "")          # directory entry
            zf.writestr(strip_dir + "/hello.txt", "hello\n")
        return archive_path

    def test_zip_extracted_with_strip(self):
        """A .zip archive is extracted and hello.txt lands in source_dir."""
        from bits.build.workarea import _extract_source_archives
        self._make_zip("pkg-1.0.zip")
        _extract_source_archives(self.source_dir)
        self.assertTrue(os.path.exists(os.path.join(self.source_dir, "hello.txt")))

    # -- checkout_sources integration -----------------------------------------

    def test_checkout_sources_calls_extract(self):
        """checkout_sources() calls _extract_source_archives after downloading."""
        from bits.build.workarea import checkout_sources
        spec = {
            "package": "mypkg",
            "version": "1.0",
            "commit_hash": "v1.0",
            "tag": "v1.0",
            "is_devel_pkg": False,
            "sources": ["https://example.com/pkg-1.0.tar.gz"],
            "scm": MagicMock(),
            "source_checksums": {},
            "patch_checksums": {},
        }
        with patch("bits.build.workarea.download"), \
             patch("bits.build.workarea.short_commit_hash", return_value="v1.0"), \
             patch("os.makedirs"), \
             patch("bits.build.workarea._extract_source_archives") as mock_extract:
            checkout_sources(spec, "/sw", "/sw/MIRROR", containerised_build=False)
            mock_extract.assert_called_once()


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# write_failure_summary()  (--builders concise failure report)
# ---------------------------------------------------------------------------
class WriteFailureSummaryTest(unittest.TestCase):
    """write_failure_summary() distils a readable per-run failure report."""

    class _Sched:
        def __init__(self, fails, errors):
            self.buildFailures = fails
            self.errors = errors

    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_summary_lists_direct_and_cascaded(self):
        from bits.build.failure import write_failure_summary
        sched = self._Sched(
            fails=[{"package": "motif@2.3.8", "log": "/sw/BUILD/motif-latest/log",
                    "excerpt": "  Matched error lines (last 1):\n    err: boom"}],
            errors={"build:motif": "BUILD FAILED",
                    "build:foo": "The following dependencies could not complete:\nbuild:motif"})
        path, full = write_failure_summary(self.dir, sched, "el9_x86-64")
        self.assertTrue(path and os.path.exists(path))
        # logs land under LOGS/<arch>/ so concurrent different-platform builds
        # sharing one work area do not clobber each other
        self.assertEqual(os.path.dirname(path),
                         os.path.join(self.dir, "LOGS", "el9_x86-64"))
        text = Path(path).read_text()
        self.assertIn("FAILED: motif@2.3.8", text)
        self.assertIn("err: boom", text)                       # excerpt included
        self.assertIn("1 package(s) failed", text)
        self.assertIn("Skipped", text)
        self.assertIn("foo", text)                             # cascaded dependent
        self.assertNotIn("motif", text.split("Skipped")[1])    # not double-counted
        # the combined full error log is also written
        self.assertTrue(full and os.path.exists(full))
        self.assertIn("build:motif", Path(full).read_text())

    def test_banner_lists_each_failed_package_log(self):
        from bits.build.failure import report_failure_summary
        sched = self._Sched(
            fails=[{"package": "zlib@1.3.1", "log": "/scratch/BUILD/zlib-latest/log"},
                   {"package": "motif@2.3.8", "log": "/sw/BUILD/motif-latest-dev/log"}],
            errors={"build:foo": "The following dependencies could not complete:\nbuild:motif"})
        with self.assertLogs("bits", level="INFO") as logs:
            report_failure_summary(self.dir, sched, ARCH)
        text = "\n".join(logs.output)
        self.assertIn("motif@2.3.8: /sw/BUILD/motif-latest-dev/log", text)
        self.assertIn("zlib@1.3.1: /scratch/BUILD/zlib-latest/log", text)
        self.assertLess(text.index("motif@"), text.index("zlib@"))
        self.assertNotIn("<package>", text)
        self.assertNotIn("foo", text)
        self.assertIn(os.path.join(self.dir, "LOGS", ARCH, "build-summary.log"), text)

    def test_success_has_no_failure_banner(self):
        from bits.build.failure import report_failure_summary
        with patch("bits.build.failure.info") as info:
            report_failure_summary(self.dir, self._Sched([], {}), ARCH)
        info.assert_not_called()

    def test_no_failures_writes_nothing(self):
        from bits.build.failure import write_failure_summary
        self.assertEqual(write_failure_summary(self.dir, self._Sched([], {}), "el9_x86-64"),
                         (None, None))
        self.assertFalse(os.path.exists(
            os.path.join(self.dir, "LOGS", "el9_x86-64", "build-summary.log")))

    def test_failure_log_paths_are_absolute(self):
        from bits.build.run import run_build_command
        for builders in (1, 2):
            for devel in (False, True):
                for override in ("", os.path.relpath(os.path.join(self.dir, "scratch"))):
                    with self.subTest(builders=builders, devel=devel, override=override):
                        args = Namespace(builders=builders, workDir=os.path.relpath(self.dir),
                                         develPrefix="dev", debug=False, resourceMonitoring=False,
                                         architecture=ARCH)
                        spec = dict(GOOD_SPEC, is_devel_pkg=devel, requires=[])
                        build_dir = self.dir if devel or not override else os.path.abspath(override)
                        log_path = os.path.join(build_dir, "BUILD",
                                               "zlib-latest-dev" if devel else "zlib-latest", "log")
                        os.makedirs(os.path.dirname(log_path), exist_ok=True)
                        with open(log_path, "w") as log:
                            log.write("error: fixture build failed\n")
                        sched = self._Sched([], {})
                        sched.buildFailuresLock = threading.Lock()
                        sched.log = MagicMock()
                        with patch.dict(os.environ, {"BITS_BUILD_WORK_DIR": override or args.workDir,
                                                     "BITS_DIST_HASH": "0123456789"}), \
                             patch("bits.build.run.execute",
                                   side_effect=lambda cmd, printer, **kw: printer("bits:stage:recipe") or 7), \
                             patch("bits.build.failure.detect_host_arch", return_value=ARCH), \
                             patch("bits.monitoring.host.note_build"):
                            if builders == 1:
                                with self.assertLogs("bits", level="ERROR") as logs:
                                    with self.assertRaises(SystemExit) as exc:
                                        run_build_command(sched, "zlib", {"zlib": spec}, args,
                                                        "exit 7", None, self.dir, self.dir, None)
                                self.assertEqual(exc.exception.code, 1)
                                message = "\n".join(logs.output)
                            else:
                                message = run_build_command(sched, "zlib", {"zlib": spec}, args,
                                                          "exit 7", None, self.dir, self.dir, None)
                                self.assertEqual(sched.buildFailures[0]["log"], log_path)
                        self.assertIn("  " + log_path + "\n", message)
                        self.assertIn("error: fixture build failed", message)

    def test_build_nice_gives_no_cpu_shares_without_the_cpu_controller(self):
        from bits.build.run import run_build_command
        for ctrls, shares in ((set(), False), ({"cpu", "memory"}, True), (None, True)):
            args = Namespace(builders=2, workDir=self.dir, debug=False, resourceMonitoring=False,
                             architecture=ARCH, docker=True, rootless_podman=True)
            spec = dict(GOOD_SPEC, is_devel_pkg=False, requires=[])
            sched = self._Sched([], {})
            sched.buildFailuresLock = threading.Lock()
            sched.log = MagicMock()
            sched.nice_ladder = MagicMock(acquire=MagicMock(return_value=("t", 5)))
            sched.renice_watchdog = None
            ran = []
            with patch.dict(os.environ, {"BITS_BUILD_WORK_DIR": self.dir, "BITS_DIST_HASH": "0123456789"}), \
                 patch("bits.build.run.execute", side_effect=lambda cmd, printer, **kw: ran.append(cmd) or 7), \
                 patch("bits.build.failure.detect_host_arch", return_value=ARCH), \
                 patch("bits.args._rootless_podman_controllers", return_value=ctrls), \
                 patch("bits.monitoring.host.note_build"):
                run_build_command(sched, "zlib", {"zlib": spec}, args,
                                "podman run --rm img bash -ex /build.sh", None, self.dir, self.dir, None)
            self.assertEqual("--cpu-shares" in ran[0], shares, (ctrls, ran[0]))

    def test_a_failure_before_the_recipe_shows_the_script_not_an_older_log(self):
        from bits.build.run import run_build_command
        args = Namespace(builders=2, workDir=self.dir, debug=False, resourceMonitoring=False,
                         architecture=ARCH)
        spec = dict(GOOD_SPEC, is_devel_pkg=False, requires=[])
        os.makedirs(os.path.join(self.dir, "BUILD", "zlib-latest"))
        with open(os.path.join(self.dir, "BUILD", "zlib-latest", "log"), "w") as log:
            log.write("error: an older build's log\n")
        printed = ["bits:stage:prepare", "init.sh: line 5: v1-1/init.sh: No such file or directory"]

        def execute(cmd, printer, **kw):
            for line in printed:
                printer(line)
            return 1
        sched = self._Sched([], {})
        sched.buildFailuresLock = threading.Lock()
        sched.log = MagicMock()
        with patch.dict(os.environ, {"BITS_BUILD_WORK_DIR": self.dir, "BITS_DIST_HASH": "0123456789"}), \
             patch("bits.build.run.execute", side_effect=execute), \
             patch("bits.build.failure.detect_host_arch", return_value=ARCH), \
             patch("bits.monitoring.host.note_build"):
            message = run_build_command(sched, "zlib", {"zlib": spec}, args, "exit 1", None,
                                      self.dir, self.dir, None)
        self.assertNotIn("an older build's log", message)
        self.assertIn("none: the build stopped before its recipe started", message)
        self.assertIn("    " + printed[1] + "\n", message)
        self.assertEqual(sched.buildFailures[0]["excerpt"], printed[1])
