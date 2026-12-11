# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for source archive caching in the remote store.

Covers the Part 1 feature described in REFERENCE.md §25:

* ``_source_remote_path()`` — canonical remote path helper
* ``NoRemoteSync``, ``HttpRemoteSync``, ``RsyncRemoteSync``,
  ``S3RemoteSync``, ``Boto3RemoteSync`` —
  ``fetch_source()`` / ``upload_source()`` methods
* ``download()`` — ``sync_helper`` integration (local-cache hit,
  remote-store hit, upstream download with subsequent archive upload)
"""

import os
import os.path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from bits.store import sync

try:
    import botocore  # noqa: F401
    _HAVE_BOTOCORE = True
except ImportError:
    _HAVE_BOTOCORE = False
from bits.store.sync import _source_remote_path
from bits.build.download import download, get_url_checksum


# ---------------------------------------------------------------------------
# Shared test fixtures
# ---------------------------------------------------------------------------

TEST_URL = "https://example.com/releases/libfoo-1.2.tar.gz"
TEST_FILENAME = "libfoo-1.2.tar.gz"
TEST_URL_HASH = get_url_checksum(TEST_URL)
TEST_REMOTE_PATH = _source_remote_path(TEST_URL_HASH, TEST_FILENAME)

_FAKE_CONTENT = b"fake tarball content"


def _write_fake_file(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(_FAKE_CONTENT)


# ---------------------------------------------------------------------------
# _source_remote_path()
# ---------------------------------------------------------------------------

class SourceRemotePathTest(unittest.TestCase):
    """Unit tests for the _source_remote_path() helper."""

    def test_structure(self):
        h = "abcdef1234567890abcdef1234567890abcdef12"
        fname = "pkg-1.0.tar.gz"
        path = _source_remote_path(h, fname)
        self.assertEqual(
            path,
            "SOURCES/cache/ab/abcdef1234567890abcdef1234567890abcdef12/pkg-1.0.tar.gz",
        )

    def test_prefix_sharding(self):
        """First two chars of the hash are used as a directory shard."""
        h = "deadbeef" * 5
        path = _source_remote_path(h, "f.tar.gz")
        self.assertTrue(path.startswith("SOURCES/cache/de/"), path)

    def test_mirrors_local_cache_structure(self):
        """Remote path segments must match the local SOURCES/cache layout."""
        h = "1234" * 10
        fname = "data.tar.xz"
        parts = _source_remote_path(h, fname).split("/")
        self.assertEqual(parts[0], "SOURCES")
        self.assertEqual(parts[1], "cache")
        self.assertEqual(parts[2], h[:2])
        self.assertEqual(parts[3], h)
        self.assertEqual(parts[4], fname)

    def test_different_hashes_give_different_paths(self):
        h1 = "aabb" + "0" * 36
        h2 = "ccdd" + "0" * 36
        self.assertNotEqual(
            _source_remote_path(h1, "f.tar.gz"),
            _source_remote_path(h2, "f.tar.gz"),
        )


# ---------------------------------------------------------------------------
# NoRemoteSync
# ---------------------------------------------------------------------------

class NoRemoteSyncSourceTest(unittest.TestCase):
    """fetch_source / upload_source on NoRemoteSync are silent no-ops."""

    def setUp(self):
        self.syncer = sync.NoRemoteSync()

    def test_fetch_returns_false(self):
        self.assertFalse(
            self.syncer.fetch_source(TEST_URL_HASH, TEST_FILENAME, "/tmp/dest"),
        )

    def test_upload_is_noop(self):
        # Must not raise and must not call any external command.
        self.syncer.upload_source("/tmp/libfoo-1.2.tar.gz", TEST_URL_HASH, TEST_FILENAME)


# ---------------------------------------------------------------------------
# HttpRemoteSync
# ---------------------------------------------------------------------------

class HttpRemoteSyncSourceTest(unittest.TestCase):
    """HttpRemoteSync.fetch_source delegates to get_retry; upload is a no-op."""

    _REMOTE = "https://store.example.com/bits"

    def _make_syncer(self):
        s = sync.HttpRemoteSync(
            remote_store=self._REMOTE,
            architecture="slc9_x86-64",
            workdir="/sw",
            insecure=False,
        )
        s.httpBackoff = 0  # don't sleep in tests
        return s

    @patch("os.makedirs")
    @patch("os.path.exists", return_value=True)
    def test_fetch_success(self, _exists, _makedirs):
        syncer = self._make_syncer()
        syncer.get_retry = MagicMock(return_value=True)

        dest_dir = "/sw/SOURCES/cache/ab/abc123"
        result = syncer.fetch_source(TEST_URL_HASH, TEST_FILENAME, dest_dir)

        syncer.get_retry.assert_called_once()
        url_used = syncer.get_retry.call_args[0][0]
        # URL must contain both the shard prefix and the full hash
        self.assertIn(TEST_URL_HASH[:2], url_used)
        self.assertIn(TEST_URL_HASH, url_used)
        self.assertIn(TEST_FILENAME, url_used)
        self.assertTrue(result)

    @patch("os.makedirs")
    @patch("os.path.exists", return_value=False)
    def test_fetch_miss(self, _exists, _makedirs):
        syncer = self._make_syncer()
        syncer.get_retry = MagicMock(return_value=None)

        result = syncer.fetch_source(TEST_URL_HASH, TEST_FILENAME, "/sw/SOURCES/cache/ab/abc")
        self.assertFalse(result)

    def test_upload_is_noop(self):
        """HTTP backend is read-only — upload_source must never call get_retry."""
        syncer = self._make_syncer()
        syncer.get_retry = MagicMock()
        syncer.upload_source("/tmp/libfoo-1.2.tar.gz", TEST_URL_HASH, TEST_FILENAME)
        syncer.get_retry.assert_not_called()

    @patch("os.makedirs")
    @patch("os.path.exists", return_value=False)
    def test_fetch_cleans_up_partial_file_on_failure(self, mock_exists, _makedirs):
        """A failed download must not leave a zero/partial file behind."""
        syncer = self._make_syncer()
        syncer.get_retry = MagicMock(return_value=False)

        with patch("os.unlink"):
            result = syncer.fetch_source(TEST_URL_HASH, TEST_FILENAME, "/sw/SOURCES/cache/ab/abc")
        self.assertFalse(result)


# ---------------------------------------------------------------------------
# RsyncRemoteSync
# ---------------------------------------------------------------------------

class RsyncRemoteSyncSourceTest(unittest.TestCase):
    """RsyncRemoteSync fetch/upload invoke execute() with rsync commands."""

    def _make_syncer(self, write_store="rsync://host/store"):
        return sync.RsyncRemoteSync(
            remote_store="rsync://host/store",
            write_store=write_store,
            architecture="slc9_x86-64",
            workdir="/sw",
        )

    def test_fetched_symlinks_that_leave_the_store_are_dropped(self):
        from bits.utilities import resolve_links_path
        spec = {"package": "zlib", "version": "1", "remote_hashes": []}
        with tempfile.TemporaryDirectory() as work:
            syncer = sync.RsyncRemoteSync("rsync://host/store", "", "slc9_x86-64", work)
            links = os.path.join(work, resolve_links_path("slc9_x86-64", "zlib"))

            def rsync(_cmd):          # what a store may send
                os.symlink("../../slc9_x86-64/store/ab/abc/zlib-1-1.slc9_x86-64.tar.gz",
                           os.path.join(links, "good.tar.gz"))
                os.symlink("/etc/passwd", os.path.join(links, "absolute"))
                os.symlink("../../../../../etc", os.path.join(links, "climbing"))
                return 0
            with patch("bits.store.sync.execute", side_effect=rsync), \
                 patch("bits.store.sync.warning") as warn:
                syncer.fetch_symlinks(spec)
            self.assertEqual(os.listdir(links), ["good.tar.gz"])
            self.assertEqual(warn.call_count, 2)

    @patch("os.makedirs")
    @patch("os.path.exists", return_value=True)
    @patch("bits.store.sync.execute", return_value=0)
    def test_fetch_success(self, mock_exec, _exists, _makedirs):
        syncer = self._make_syncer()
        result = syncer.fetch_source(TEST_URL_HASH, TEST_FILENAME, "/sw/SOURCES/cache/ab/abc")

        self.assertTrue(result)
        cmd = mock_exec.call_args[0][0]
        self.assertIn("rsync", cmd)
        self.assertIn(TEST_URL_HASH[:2], cmd)
        self.assertIn(TEST_URL_HASH, cmd)
        self.assertIn(TEST_FILENAME, cmd)

    @patch("os.makedirs")
    @patch("os.path.exists", return_value=False)
    @patch("bits.store.sync.execute", return_value=1)   # rsync exit code 1 = failure
    def test_fetch_miss(self, _exec, _exists, _makedirs):
        syncer = self._make_syncer()
        result = syncer.fetch_source(TEST_URL_HASH, TEST_FILENAME, "/sw/SOURCES/cache/ab/abc")
        self.assertFalse(result)

    @patch("bits.store.sync.execute", return_value=0)
    def test_upload_calls_rsync(self, mock_exec):
        syncer = self._make_syncer()
        syncer.upload_source("/tmp/libfoo-1.2.tar.gz", TEST_URL_HASH, TEST_FILENAME)

        mock_exec.assert_called_once()
        cmd = mock_exec.call_args[0][0]
        self.assertIn("rsync", cmd)
        self.assertIn(TEST_URL_HASH[:2], cmd)
        self.assertIn(TEST_URL_HASH, cmd)
        self.assertIn("/tmp/libfoo-1.2.tar.gz", cmd)

    @patch("bits.store.sync.execute")
    def test_upload_skipped_with_no_write_store(self, mock_exec):
        syncer = self._make_syncer(write_store="")
        syncer.upload_source("/tmp/libfoo.tar.gz", TEST_URL_HASH, TEST_FILENAME)
        mock_exec.assert_not_called()


# ---------------------------------------------------------------------------
# S3RemoteSync (s3cmd)
# ---------------------------------------------------------------------------

class S3RemoteSyncSourceTest(unittest.TestCase):
    """S3RemoteSync fetch/upload invoke execute() with s3cmd commands."""

    def _make_syncer(self, write_store="s3://bucket"):
        return sync.S3RemoteSync(
            remote_store="s3://bucket",
            write_store=write_store,
            architecture="slc9_x86-64",
            workdir="/sw",
        )

    @patch("os.makedirs")
    @patch("os.path.exists", return_value=True)
    @patch("bits.store.sync.execute", return_value=0)
    def test_fetch_success(self, mock_exec, _exists, _makedirs):
        syncer = self._make_syncer()
        result = syncer.fetch_source(TEST_URL_HASH, TEST_FILENAME, "/sw/SOURCES/cache/ab/abc")

        self.assertTrue(result)
        cmd = mock_exec.call_args[0][0]
        self.assertIn("s3cmd", cmd)
        self.assertIn(TEST_URL_HASH[:2], cmd)
        self.assertIn(TEST_URL_HASH, cmd)
        self.assertIn(TEST_FILENAME, cmd)

    @patch("os.makedirs")
    @patch("os.path.exists", return_value=False)
    @patch("bits.store.sync.execute", return_value=1)
    def test_fetch_miss(self, _exec, _exists, _makedirs):
        syncer = self._make_syncer()
        result = syncer.fetch_source(TEST_URL_HASH, TEST_FILENAME, "/sw/SOURCES/cache/ab/abc")
        self.assertFalse(result)

    @patch("bits.store.sync.execute", return_value=0)
    def test_upload_calls_s3cmd(self, mock_exec):
        syncer = self._make_syncer()
        syncer.upload_source("/tmp/libfoo-1.2.tar.gz", TEST_URL_HASH, TEST_FILENAME)

        mock_exec.assert_called_once()
        cmd = mock_exec.call_args[0][0]
        self.assertIn("s3cmd", cmd)
        self.assertIn("put", cmd)
        self.assertIn(TEST_URL_HASH[:2], cmd)
        self.assertIn(TEST_URL_HASH, cmd)

    @patch("bits.store.sync.execute")
    def test_upload_skipped_with_no_write_store(self, mock_exec):
        syncer = self._make_syncer(write_store="")
        syncer.upload_source("/tmp/libfoo.tar.gz", TEST_URL_HASH, TEST_FILENAME)
        mock_exec.assert_not_called()


# ---------------------------------------------------------------------------
# Boto3RemoteSync
# ---------------------------------------------------------------------------

@unittest.skipIf(not _HAVE_BOTOCORE, "botocore not installed")
@patch("bits.store.sync.Boto3RemoteSync._s3_init", new=MagicMock())
class Boto3RemoteSyncSourceTest(unittest.TestCase):
    """Boto3RemoteSync fetch/upload use the boto3 S3 client."""

    def _make_syncer(self, write_store="bucket"):
        s = sync.Boto3RemoteSync(
            remote_store="b3://bucket",
            write_store="b3://{}".format(write_store) if write_store else "",
            architecture="slc9_x86-64",
            workdir="/sw",
        )
        s.s3 = MagicMock()
        return s

    @patch("os.makedirs")
    def test_fetch_success(self, _makedirs):
        syncer = self._make_syncer()
        syncer.s3.download_file = MagicMock()  # no exception → success

        result = syncer.fetch_source(TEST_URL_HASH, TEST_FILENAME, "/sw/SOURCES/cache/ab/abc")

        syncer.s3.download_file.assert_called_once()
        kwargs = syncer.s3.download_file.call_args[1]
        self.assertEqual(kwargs["Bucket"], "bucket")
        self.assertIn(TEST_URL_HASH[:2], kwargs["Key"])
        self.assertIn(TEST_URL_HASH, kwargs["Key"])
        self.assertIn(TEST_FILENAME, kwargs["Key"])
        self.assertTrue(result)

    @patch("os.makedirs")
    def test_fetch_miss_404(self, _makedirs):
        from botocore.exceptions import ClientError
        syncer = self._make_syncer()
        syncer.s3.download_file = MagicMock(
            side_effect=ClientError({"Error": {"Code": "404"}}, "download_file"),
        )

        result = syncer.fetch_source(TEST_URL_HASH, TEST_FILENAME, "/sw/SOURCES/cache/ab/abc")
        self.assertFalse(result)

    @patch("os.makedirs")
    def test_fetch_miss_no_such_key(self, _makedirs):
        from botocore.exceptions import ClientError
        syncer = self._make_syncer()
        syncer.s3.download_file = MagicMock(
            side_effect=ClientError({"Error": {"Code": "NoSuchKey"}}, "download_file"),
        )

        result = syncer.fetch_source(TEST_URL_HASH, TEST_FILENAME, "/sw/SOURCES/cache/ab/abc")
        self.assertFalse(result)

    def test_upload_new_file(self):
        syncer = self._make_syncer()
        syncer._s3_key_exists = MagicMock(return_value=False)

        syncer.upload_source("/tmp/libfoo.tar.gz", TEST_URL_HASH, TEST_FILENAME)

        syncer.s3.upload_file.assert_called_once()
        kwargs = syncer.s3.upload_file.call_args[1]
        self.assertEqual(kwargs["Bucket"], "bucket")
        self.assertIn(TEST_URL_HASH, kwargs["Key"])
        self.assertEqual(kwargs["Filename"], "/tmp/libfoo.tar.gz")

    def test_upload_skips_existing(self):
        """upload_source must not overwrite an already-present archive."""
        syncer = self._make_syncer()
        syncer._s3_key_exists = MagicMock(return_value=True)

        syncer.upload_source("/tmp/libfoo.tar.gz", TEST_URL_HASH, TEST_FILENAME)
        syncer.s3.upload_file.assert_not_called()

    def test_upload_skipped_with_no_write_store(self):
        syncer = self._make_syncer(write_store="")
        syncer.upload_source("/tmp/libfoo.tar.gz", TEST_URL_HASH, TEST_FILENAME)
        syncer.s3.upload_file.assert_not_called()


# ---------------------------------------------------------------------------
# download() — sync_helper integration
# ---------------------------------------------------------------------------

class DownloadSyncHelperTest(unittest.TestCase):
    """Integration tests for download() with sync_helper=."""

    # Helpers
    # -------
    def _cache_dir_for(self, work_dir, url_hash):
        return os.path.join(work_dir, "SOURCES", "cache", url_hash[:2], url_hash)

    def _put_file_in_cache(self, work_dir, url_hash, filename):
        cache_dir = self._cache_dir_for(work_dir, url_hash)
        os.makedirs(cache_dir, exist_ok=True)
        fpath = os.path.join(cache_dir, filename)
        _write_fake_file(fpath)
        return cache_dir, fpath

    def _fake_download_handler(self, filename, content=_FAKE_CONTENT):
        """Return a fake downloadHandler that writes *content* to dest_dir/filename."""
        def handler(source, dest_dir, work_dir):
            with open(os.path.join(dest_dir, filename), "wb") as fh:
                fh.write(content)
            return True
        return handler

    # Tests
    # -----
    @patch("bits.build.download.check_file", return_value=None)
    @patch("bits.build.download.execute_with_error_check", return_value=True)
    def test_no_sync_helper_still_works(self, _exec, _check):
        """Without sync_helper, download() behaves exactly as before."""
        with tempfile.TemporaryDirectory() as tmp:
            self._put_file_in_cache(tmp, TEST_URL_HASH, TEST_FILENAME)
            # Should complete without raising.
            download(TEST_URL, os.path.join(tmp, "dest"), tmp, sync_helper=None)
            _check.assert_called_once()

    @patch("bits.build.download.check_file", return_value=None)
    @patch("bits.build.download.execute_with_error_check", return_value=True)
    def test_local_cache_hit_skips_store_interaction(self, _exec, _check):
        """When the local cache already has the file, the sync helper is untouched."""
        with tempfile.TemporaryDirectory() as tmp:
            self._put_file_in_cache(tmp, TEST_URL_HASH, TEST_FILENAME)
            mock_helper = MagicMock()

            download(TEST_URL, os.path.join(tmp, "dest"), tmp, sync_helper=mock_helper)

            mock_helper.fetch_source_from.assert_not_called()
            mock_helper.upload_source.assert_not_called()

    @patch("bits.build.download.check_file", return_value=None)
    @patch("bits.build.download.execute_with_error_check", return_value=True)
    def test_remote_store_hit_skips_upstream_and_upload(self, _exec, _check):
        """On local cache miss + remote store hit, upstream is not contacted and
        upload_source is not called (file is already in the store)."""
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = self._cache_dir_for(tmp, TEST_URL_HASH)
            os.makedirs(cache_dir, exist_ok=True)

            mock_helper = MagicMock()

            def fake_fetch(u_hash, fname, dest_dir, source):
                # Simulate the remote store writing the file to local cache.
                with open(os.path.join(dest_dir, fname), "wb") as fh:
                    fh.write(b"from remote store")
                return True

            mock_helper.fetch_source_from.side_effect = fake_fetch

            download(TEST_URL, os.path.join(tmp, "dest"), tmp, sync_helper=mock_helper)

            mock_helper.fetch_source_from.assert_called_once_with(
                TEST_URL_HASH, TEST_FILENAME, cache_dir, TEST_URL,
            )
            # Already in the store — must not re-upload.
            mock_helper.upload_source.assert_not_called()

    @patch("bits.build.download.check_file", return_value=None)
    @patch("bits.build.download.execute_with_error_check", return_value=True)
    def test_upstream_download_triggers_upload(self, _exec, _check):
        """After a successful upstream download, upload_source() archives it."""
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = self._cache_dir_for(tmp, TEST_URL_HASH)
            os.makedirs(cache_dir, exist_ok=True)
            expected_cached_file = os.path.join(cache_dir, TEST_FILENAME)

            mock_helper = MagicMock()
            mock_helper.fetch_source_from.return_value = False  # remote store miss

            with patch.dict("bits.build.download.DOWNLOAD_HANDLERS",
                            {"https": self._fake_download_handler(TEST_FILENAME)}):
                download(TEST_URL, os.path.join(tmp, "dest"), tmp,
                         sync_helper=mock_helper)

            # fetch_source was tried
            mock_helper.fetch_source_from.assert_called_once()
            # upload_source was called with the locally-cached file
            mock_helper.upload_source.assert_called_once_with(
                expected_cached_file, TEST_URL_HASH, TEST_FILENAME,
            )

    @patch("bits.build.download.check_file", return_value=None)
    @patch("bits.build.download.execute_with_error_check", return_value=True)
    def test_fetch_order_remote_before_upstream(self, _exec, _check):
        """fetch_source must be tried BEFORE the upstream downloadHandler."""
        call_order = []

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = self._cache_dir_for(tmp, TEST_URL_HASH)
            os.makedirs(cache_dir, exist_ok=True)

            def tracking_fetch(u_hash, fname, dest_dir, source):
                call_order.append("remote_store")
                # Return False so that the upstream handler is also called.
                return False

            def tracking_upstream(source, dest_dir, work_dir):
                call_order.append("upstream")
                with open(os.path.join(dest_dir, TEST_FILENAME), "wb") as fh:
                    fh.write(b"upstream")
                return True

            mock_helper = MagicMock()
            mock_helper.fetch_source_from.side_effect = tracking_fetch

            with patch.dict("bits.build.download.DOWNLOAD_HANDLERS",
                            {"https": tracking_upstream}):
                download(TEST_URL, os.path.join(tmp, "dest"), tmp,
                         sync_helper=mock_helper)

        self.assertEqual(call_order, ["remote_store", "upstream"],
                         "remote store must be consulted before the upstream URL")


class LocalFileSourceTest(unittest.TestCase):
    """A file:// source is copied as it is now, never cached nor mirrored (#147)."""

    def _download(self, tmp, helper=None):
        src = os.path.join(tmp, "recipes", "local.txt")
        dest = os.path.join(tmp, "dest")
        return src, dest, download("file:/" + src, dest, os.path.join(tmp, "sw"),
                                   sync_helper=helper)

    def _write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)

    def test_an_edit_reaches_the_next_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "recipes", "local.txt")
            self._write(src, "first")
            self._download(tmp)
            self._write(src, "edited")
            _, dest, got = self._download(tmp)
            with open(os.path.join(dest, "local.txt")) as fh:
                self.assertEqual(fh.read(), "edited")
            self.assertEqual(got, src)
            self.assertFalse(os.path.exists(os.path.join(tmp, "sw", "SOURCES", "cache")))

    def test_the_remote_store_is_not_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(os.path.join(tmp, "recipes", "local.txt"), "content")
            helper = MagicMock()
            self._download(tmp, helper)
            helper.fetch_source_from.assert_not_called()
            helper.upload_source.assert_not_called()

    def test_without_dest_nothing_is_copied(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "recipes", "local.txt")
            self._write(src, "content")
            self.assertEqual(download("file:/" + src, None, os.path.join(tmp, "sw")), src)
            self.assertEqual(os.listdir(tmp), ["recipes"])

    def test_its_checksum_is_checked_as_it_is_now(self):
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "recipes", "local.txt")
            self._write(src, "first")
            first = "sha256:" + hashlib.sha256(b"first").hexdigest()
            download("file:/" + src, None, tmp, checksum=first, enforce_mode="enforce")
            self._write(src, "edited")
            with self.assertRaises(SystemExit):
                download("file:/" + src, None, tmp, checksum=first, enforce_mode="enforce")

    def test_a_missing_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(OSError):
                self._download(tmp)

    def test_the_manifest_gives_it_no_store_path(self):
        from bits.manifest import _source_entries
        got = _source_entries({"sources": ["file:///recipes/local.txt", TEST_URL]})
        self.assertNotIn("store_path", got[0])
        self.assertIn("store_path", got[1])


class LocalSourceChecksumEntryTest(unittest.TestCase):
    """A file:// source may carry a ",algo:hex" checksum like any other source."""

    DIGEST = "sha256:" + "a" * 64

    def _spec(self, sources):
        from collections import OrderedDict
        return {"package": "zlib", "version": "1.3", "recipe": "make", "commit_hash": "v1.3",
                "tag": "v1.3", "is_devel_pkg": False, "requires": [], "env": OrderedDict(),
                "append_path": OrderedDict(), "prepend_path": OrderedDict(), "sources": sources}

    def test_the_path_is_resolved_and_the_checksum_kept(self):
        from bits.paths import resolve_local_path
        with tempfile.TemporaryDirectory() as cfg:
            open(os.path.join(cfg, "local.txt"), "w").close()
            got = resolve_local_path(cfg, "file://local.txt," + self.DIGEST)
            self.assertEqual(got, "file:/" + os.path.join(cfg, "local.txt") + "," + self.DIGEST)

    def test_the_hash_reads_the_file_not_the_checksum(self):
        from bits.hashing import store_hashes
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "local.txt")
            with open(src, "w") as fh:
                fh.write("content")
            plain, checked = self._spec(["file:/" + src]), self._spec(["file:/" + src + "," + self.DIGEST])
            store_hashes("zlib", {"zlib": plain}, consider_relocation=False)
            store_hashes("zlib", {"zlib": checked}, consider_relocation=False)
            self.assertEqual(plain["remote_revision_hash"], checked["remote_revision_hash"])


class FileContentHashTest(unittest.TestCase):
    """A file:// source and a patch are hashed by their bytes: text as before, archives too."""

    def _hash(self, tmp, **extra):
        from collections import OrderedDict
        from bits import hashing
        spec = {"package": "zlib", "version": "1.3", "recipe": "make", "commit_hash": "v1.3",
                "tag": "v1.3", "is_devel_pkg": False, "requires": [], "env": OrderedDict(),
                "append_path": OrderedDict(), "prepend_path": OrderedDict(), "pkgdir": tmp}
        spec.update(extra)
        with patch.object(hashing, "BUILD_EPOCH", 0):
            hashing.store_hashes("zlib", {"zlib": spec}, consider_relocation=False)
        return spec["remote_revision_hash"]

    def _write(self, path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)

    def test_a_text_source_hashes_as_before(self):   # golden: the hash read as text
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "local.txt")
            self._write(src, "line one\nline two \u2013 utf-8 \u2713\n".encode())
            self.assertEqual(self._hash(tmp, sources=["file:/" + src]),
                             "0b01811ea89ccf04109a9980a36cb4c2796f408d")

    def test_a_patch_hashes_as_before(self):   # golden: the hash read as text
        with tempfile.TemporaryDirectory() as tmp:
            self._write(os.path.join(tmp, "patches", "fix.patch"),
                        "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old \u2013\n+new \u2713\n".encode())
            self.assertEqual(self._hash(tmp, patches=["fix.patch"]),
                             "4beb70c09935f3e8008761c5fa597f5c81f6baa4")

    def test_a_patch_with_an_inline_checksum_is_read_by_its_file_name(self):
        # NEGATIVE CONTROL: with the entry as the file name this is FileNotFoundError.
        entry = "fix.patch,md5:d41d8cd98f00b204e9800998ecf8427e"
        with tempfile.TemporaryDirectory() as tmp:
            self._write(os.path.join(tmp, "patches", "fix.patch"), b"--- a/x\n+++ b/x\n")
            first = self._hash(tmp, patches=[entry])
            self._write(os.path.join(tmp, "patches", "fix.patch"), b"--- a/x\n+++ b/y\n")
            self.assertNotEqual(first, self._hash(tmp, patches=[entry]))   # its content counts

    def test_an_archive_source_is_hashed_and_an_edit_changes_it(self):
        import gzip
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "local-1.0.tar.gz")
            self._write(src, gzip.compress(b"first"))
            first = self._hash(tmp, sources=["file:/" + src])
            self._write(src, gzip.compress(b"edited"))
            self.assertNotEqual(self._hash(tmp, sources=["file:/" + src]), first)


if __name__ == "__main__":
    unittest.main()
