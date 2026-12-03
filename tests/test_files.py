# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""bits_helpers.files.write_atomic."""

import os
import shutil
import stat
import tempfile
import threading
import unittest
from unittest import mock

from bits_helpers.files import safe_relpath, write_atomic


class TestWriteAtomic(unittest.TestCase):
  def setUp(self):
    self.dir = tempfile.mkdtemp()
    self.path = os.path.join(self.dir, "state.json")
    self.addCleanup(shutil.rmtree, self.dir, True)

  def _mode(self, path):
    return stat.S_IMODE(os.stat(path).st_mode)

  def test_text_and_bytes(self):
    write_atomic(self.path, "one\n")
    with open(self.path) as fh:
      self.assertEqual(fh.read(), "one\n")
    write_atomic(self.path, b"\x00two")
    with open(self.path, "rb") as fh:
      self.assertEqual(fh.read(), b"\x00two")

  def test_nothing_else_is_left_in_the_directory(self):
    write_atomic(self.path, "x")
    self.assertEqual(os.listdir(self.dir), ["state.json"])

  def test_default_mode_is_what_open_gives(self):
    plain = os.path.join(self.dir, "plain")
    with open(plain, "w"):
      pass
    write_atomic(self.path, "x")
    self.assertEqual(self._mode(self.path), self._mode(plain))

  def test_a_mode_given_is_set(self):
    write_atomic(self.path, "x", mode=0o600)
    self.assertEqual(self._mode(self.path), 0o600)
    write_atomic(self.path, "x", mode=0o755)
    self.assertEqual(self._mode(self.path), 0o755)

  def test_a_name_as_long_as_the_filesystem_allows(self):
    path = os.path.join(self.dir, "n" * 250)
    write_atomic(path, "x")
    self.assertEqual(os.listdir(self.dir), ["n" * 250])

  def test_setuid_survives_the_write(self):
    write_atomic(self.path, "x" * 10000, mode=0o4755)
    self.assertEqual(self._mode(self.path), 0o4755)

  def test_with_a_mode_the_file_is_never_wider_than_private(self):
    created = []
    real = os.open
    def spy(path, flags, mode=0o777, **kw):
      created.append(mode)
      return real(path, flags, mode, **kw)
    with mock.patch("os.open", side_effect=spy):
      write_atomic(self.path, "secret", mode=0o640)
    self.assertEqual(created, [0o600])
    self.assertEqual(self._mode(self.path), 0o640)

  def test_bytes_like_data_is_written_as_bytes(self):
    write_atomic(self.path, bytearray(b"ab"))
    with open(self.path, "rb") as fh:
      self.assertEqual(fh.read(), b"ab")

  def test_data_that_cannot_be_written_leaves_no_temporary(self):
    with self.assertRaises(TypeError):
      write_atomic(self.path, 42)
    self.assertEqual(os.listdir(self.dir), [])

  def test_a_failed_write_keeps_the_old_file_and_no_temporary(self):
    write_atomic(self.path, "old")
    with mock.patch("os.replace", side_effect=OSError("disk full")):
      with self.assertRaises(OSError):
        write_atomic(self.path, "new")
    with open(self.path) as fh:
      self.assertEqual(fh.read(), "old")
    self.assertEqual(os.listdir(self.dir), ["state.json"])

  def test_writers_at_once_leave_one_whole_file(self):
    texts = [("%d" % i) * 200000 for i in range(8)]
    errors = []
    def write(text):
      try:
        for _ in range(20):
          write_atomic(self.path, text)
      except Exception as exc:   # a thread's exception would otherwise be lost
        errors.append(exc)
    threads = [threading.Thread(target=write, args=(t,)) for t in texts]
    for t in threads:
      t.start()
    for t in threads:
      t.join()
    self.assertEqual(errors, [])
    with open(self.path) as fh:
      self.assertIn(fh.read(), texts)
    self.assertEqual(os.listdir(self.dir), ["state.json"])

  def test_a_bare_file_name_is_written_in_the_current_directory(self):
    here = os.getcwd()
    os.chdir(self.dir)
    try:
      write_atomic("bare", "x")
    finally:
      os.chdir(here)
    self.assertTrue(os.path.isfile(os.path.join(self.dir, "bare")))


class TestSafeRelpath(unittest.TestCase):
  def test_paths_that_stay_inside(self):
    for good in ("a", "a/b.c", "bin/a..b", "..a/b", "a/./b", "a//b", "a/", ".hidden", "lib/x y",
                 "a\\b"):
      self.assertTrue(safe_relpath(good), good)

  def test_paths_that_do_not(self):
    for bad in ("", None, "/", "/abs/x", "..", "../x", "a/../../x", "a/..", "a/\x00/b",
                "\\abs", "a\\..\\b", "..\\x", 5, b"a", ["a"], {"a": 1}):
      self.assertFalse(safe_relpath(bad), repr(bad))


if __name__ == "__main__":
  unittest.main()
