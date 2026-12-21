# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

import hashlib
import io
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from bits.store import sync

ARCH = "x86_64-el9-gcc14-opt"
SPEC = {"package": "ROOT", "version": "master", "revision": "1", "hash": "8cb0b6727188028aefb69f4b79d0345a82185808"}
KEY = "TARS/%s/store/8c/%s/ROOT-master-1.%s.tar.gz" % (ARCH, SPEC["hash"], ARCH)


def info_reply(meta_line, returncode=0):
  out = ("s3://bkt/%s (object):\n   File size: 3\n   MD5 sum:   x\n%s" % (KEY, meta_line))
  return subprocess.CompletedProcess([], returncode, stdout=out, stderr="")


class S3cmdStoredSha256Test(unittest.TestCase):

  def setUp(self):
    self.work = tempfile.mkdtemp()
    self.helper = sync.S3RemoteSync("s3://bkt", "s3://bkt", ARCH, self.work)

  def local_tarball(self, data):
    path = os.path.join(self.work, KEY)
    os.makedirs(os.path.dirname(path))
    with open(path, "wb") as fh:
      fh.write(data)
    return "sha256:" + hashlib.sha256(data).hexdigest()

  def recorded(self, run):
    self.runs = []

    def call(cmd, *a, **k):
      self.runs.append(cmd)
      return run(cmd, *a, **k)
    return call if run else None

  def upload(self, run=None, popen=None):
    spec = dict(SPEC)
    with mock.patch.object(sync, "execute", return_value=0) as execute, \
         mock.patch.object(sync.subprocess, "run", side_effect=self.recorded(run)) as run_mock, \
         mock.patch.object(sync.subprocess, "Popen", side_effect=popen), \
         mock.patch.object(sync, "warning") as self.warned:
      self.helper.upload_symlinks_and_tarball(spec)
    return spec, execute, run_mock

  def test_kept_object_records_the_stores_sha256(self):
    self.local_tarball(b"new")
    spec, _, run = self.upload(run=lambda *a, **k: info_reply("   x-amz-meta-sha256: sha256:" + "a" * 64))
    self.assertEqual(spec["store_tarball_sha256"], "sha256:" + "a" * 64)
    self.warned.assert_not_called()
    self.assertEqual(run.call_args[0][0][-2:], ["info", "s3://bkt/" + KEY])

  def test_metadata_name_is_matched_without_case(self):
    spec, _, _ = self.upload(run=lambda *a, **k: info_reply("   X-Amz-Meta-Sha256: sha256:" + "b" * 64))
    self.assertEqual(spec["store_tarball_sha256"], "sha256:" + "b" * 64)

  def test_fresh_upload_records_what_was_stored(self):
    local = self.local_tarball(b"same")
    spec, _, _ = self.upload(run=lambda *a, **k: info_reply("   x-amz-meta-sha256: " + local))
    self.assertEqual(spec["store_tarball_sha256"], local)

  def test_object_without_metadata_is_hashed(self):
    proc = mock.MagicMock()
    proc.__enter__.return_value = proc
    proc.stdout = io.BytesIO(b"stored bytes")
    proc.returncode = 0
    calls = []
    spec, _, _ = self.upload(run=lambda *a, **k: info_reply(""),
                             popen=lambda cmd, **k: calls.append(cmd) or proc)
    sha = "sha256:" + hashlib.sha256(b"stored bytes").hexdigest()
    self.assertEqual(spec["store_tarball_sha256"], sha)
    self.assertEqual(calls[0][-4:], ["get", "--no-progress", "s3://bkt/" + KEY, "-"])
    modify = self.runs[-1]                  # recorded on the object: one request next time
    self.assertEqual(modify[-4:], ["modify", "--disable-multipart", "--add-header=x-amz-meta-sha256:" + sha,
                                   "s3://bkt/" + KEY])

  def test_a_failed_stamp_still_records_the_sha256(self):
    proc = mock.MagicMock()
    proc.__enter__.return_value = proc
    proc.stdout = io.BytesIO(b"stored bytes")
    proc.returncode = 0
    replies = iter([info_reply(""), subprocess.CompletedProcess([], 1, stdout="", stderr="too large")])
    spec, _, _ = self.upload(run=lambda *a, **k: next(replies), popen=lambda cmd, **k: proc)
    self.assertEqual(spec["store_tarball_sha256"], "sha256:" + hashlib.sha256(b"stored bytes").hexdigest())
    self.assertEqual([c[6] for c in self.runs], ["info", "modify"])   # it was tried
    self.warned.assert_not_called()

  def test_unreadable_store_leaves_the_manifest_to_the_local_tarball(self):
    spec, _, _ = self.upload(run=lambda *a, **k: subprocess.CompletedProcess([], 1, stdout="", stderr="403"))
    self.assertNotIn("store_tarball_sha256", spec)
    self.assertIn("could not read the stored tarball's sha256", self.warned.call_args[0][0])
    self.assertEqual(self.warned.call_args[0][1], KEY)

  def test_failed_get_records_nothing(self):
    proc = mock.MagicMock()
    proc.__enter__.return_value = proc
    proc.stdout = io.BytesIO(b"partial")
    proc.returncode = 1
    spec, _, _ = self.upload(run=lambda *a, **k: info_reply(""), popen=lambda cmd, **k: proc)
    self.assertNotIn("store_tarball_sha256", spec)

  def test_stalled_get_ends(self):
    popen = subprocess.Popen                 # a real process that never answers
    start = time.monotonic()
    with mock.patch.object(sync, "S3CMD_GET_TIMEOUT", 0.2):
      spec, _, _ = self.upload(run=lambda *a, **k: info_reply(""),
                               popen=lambda cmd, **k: popen(["sleep", "30"], **k))
    self.assertLess(time.monotonic() - start, 10)
    self.assertNotIn("store_tarball_sha256", spec)
    self.warned.assert_called_once()

  def test_s3cmd_missing_records_nothing(self):
    def run(*a, **k):
      raise FileNotFoundError("s3cmd")
    spec, _, _ = self.upload(run=run)
    self.assertNotIn("store_tarball_sha256", spec)

  def test_no_write_store_does_nothing(self):
    helper = sync.S3RemoteSync("s3://bkt", "", ARCH, self.work)
    spec = dict(SPEC)
    with mock.patch.object(sync, "execute") as execute, mock.patch.object(sync.subprocess, "run") as run:
      helper.upload_symlinks_and_tarball(spec)
    execute.assert_not_called()
    run.assert_not_called()
    self.assertNotIn("store_tarball_sha256", spec)

  def test_uploads_to_the_write_store(self):
    helper = sync.S3RemoteSync("s3://readbkt", "s3://writebkt", ARCH, self.work)
    script = helper._upload_script(dict(SPEC))
    self.assertIn("s3://writebkt/", script)
    self.assertNotIn("readbkt", script)


if __name__ == "__main__":
  unittest.main()
