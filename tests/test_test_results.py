# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The top package's test result (bits build --run-tests): passed, failed,
no_tests or not_run, with the JUnit counts and failed names, from what
TestRecipe wrote in this run (matched by run id)."""
import json
import os
import shutil
import tempfile
import unittest

from bits.build.test_results import summarize, report_tests

SPEC = {"package": "ROOT", "version": "master", "revision": "3", "hash": "abc"}


def write(d, rc, run="r1", junit=None):
  os.makedirs(d, exist_ok=True)
  with open(os.path.join(d, "result.json"), "w") as fh:
    json.dump({"rc": rc, "run": run}, fh)
  if junit is not None:
    with open(os.path.join(d, "junit.xml"), "w") as fh:
      fh.write(junit)


class TestResults(unittest.TestCase):

  def setUp(self):
    self.tmp = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.tmp, True)

  def test_failed_with_counts_and_names(self):
    d = os.path.join(self.tmp, "TESTS", "ROOT")
    write(d, 8, junit='<testsuites><testsuite tests="5" failures="1" errors="1" skipped="1">'
                      '<testcase name="a"><failure/></testcase><testcase name="b"/>'
                      '<testcase name="c"><error/></testcase></testsuite></testsuites>')
    s = report_tests(self.tmp, SPEC, "r1")
    self.assertEqual((s["state"], s["rc"], s["tests"], s["failed"], s["skipped"]), ("failed", 8, 5, 2, 1))
    self.assertEqual((s["failed_tests"], s["hash"]), (["a", "c"], "abc"))
    with open(os.path.join(d, "summary.json")) as fh:
      self.assertEqual(json.load(fh)["state"], "failed")

  def test_passed_and_no_tests(self):
    write(os.path.join(self.tmp, "p"), 0, junit='<testsuite tests="3" failures="0"/>')
    self.assertEqual(summarize(os.path.join(self.tmp, "p"), "r1")["state"], "passed")
    write(os.path.join(self.tmp, "n"), 0)
    self.assertEqual(summarize(os.path.join(self.tmp, "n"), "r1")["state"], "no_tests")

  def test_other_run_or_missing_is_not_run_and_still_written(self):
    d = os.path.join(self.tmp, "TESTS", "ROOT")
    write(d, 0, run="yesterday")
    self.assertEqual(report_tests(self.tmp, SPEC, "r1")["state"], "not_run")
    with open(os.path.join(d, "summary.json")) as fh:
      self.assertEqual(json.load(fh)["state"], "not_run")
    self.assertEqual(summarize(os.path.join(self.tmp, "none"), "r1")["state"], "not_run")

  def test_broken_files_never_raise(self):
    d = os.path.join(self.tmp, "TESTS", "ROOT")
    os.makedirs(d)
    with open(os.path.join(d, "result.json"), "w") as fh:
      fh.write("{trunc")
    self.assertEqual(report_tests(self.tmp, SPEC, "r1")["state"], "not_run")
    write(d, 3, junit="<not xml")
    self.assertEqual(report_tests(self.tmp, SPEC, "r1")["state"], "failed")


if __name__ == "__main__":
  unittest.main()
