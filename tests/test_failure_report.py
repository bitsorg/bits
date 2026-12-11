# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""run_build_command gathers a failure's report (host, xcodebuild, log excerpt) only
when the build failed: a successful package costs none of it."""

import os
import re
import shutil
import tempfile
import threading
import unittest
from argparse import Namespace
from unittest.mock import MagicMock, patch

from bits.build.run import run_build_command

SPEC = {"package": "zlib", "version": "v1.3.1", "revision": "1", "hash": "ab" * 20,
        "architecture": "", "is_devel_pkg": False, "requires": []}


class FailureReportTest(unittest.TestCase):
  def run_build(self, rc, manifest=None):
    work = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, work)
    args = Namespace(builders=2, workDir=work, debug=False, resourceMonitoring=False,
                     architecture="osx_arm64", autoCleanup=False, aggressiveCleanup=False,
                     manifest=manifest)
    sched = Namespace(buildFailures=[], errors={}, buildFailuresLock=threading.Lock(), log=MagicMock())
    with patch.dict(os.environ, {"BITS_DIST_HASH": "0123456789"}), \
         patch("bits.build.run.execute", return_value=rc), \
         patch("bits.build.failure.detect_host_arch", return_value="osx_arm64") as arch, \
         patch("bits.build.failure.getstatusoutput", return_value=(0, "Xcode 16\nBuild 1")) as xcode, \
         patch("bits.build.run.final_sync"), patch("bits.monitoring.host.note_build"):
      message = run_build_command(sched, "zlib", {"zlib": dict(SPEC)}, args, "true", None, work, work, None)
    return message, arch.call_count, xcode.call_count, sched.buildFailures

  def test_only_a_failure_is_reported(self):
    self.assertEqual(self.run_build(0), (None, 0, 0, []))
    message, arch, xcode, failures = self.run_build(2)
    plain = re.sub(r"\033\[[0-9;]*m", "", message)   # the report colours its header on a tty
    self.assertIn("BUILD FAILED: zlib@v1.3.1", plain)
    self.assertIn("XCode: Xcode 16 (Build 1)", plain)
    self.assertEqual((arch, xcode, len(failures)), (1, 1, 1))     # each gathered once


  def test_the_build_manifest_names_the_failed_package(self):
    # NEGATIVE CONTROL: do not mark the manifest and failed is never called.
    m = MagicMock()
    self.run_build(0, m)
    m.fail.assert_not_called()
    self.run_build(2, m)
    m.fail.assert_called_once_with("zlib@v1.3.1", "its build script failed")

  def test_a_failed_package_is_noted_for_cdash(self):
    # NEGATIVE CONTROL: a package that built is not noted.
    with patch("bits.cdash.note_failure") as note:
      self.run_build(0)
      note.assert_not_called()
      self.run_build(2)
    self.assertEqual(note.call_args[0][:3], ("zlib", "v1.3.1", None))   # no recipe ran: no log


if __name__ == "__main__":
  unittest.main()
