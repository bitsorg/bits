# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The packages' test results (bits build --run-tests): passed, failed,
no_tests or not_run, with the JUnit counts and failed names, from what
TestRecipe wrote in this run (matched by run id), and the run's summary."""
import io
import json
import os
import shutil
import tarfile
import tempfile
import unittest
from unittest import mock

from bits.build.test_results import forget_summary, summarize, report_all, report_tests, store_key, store_result
from bits.store.bits_store_sync import StoreWriteError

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

  def test_the_run_s_summary_covers_every_package(self):
    specs = {p: dict(SPEC, package=p) for p in ("zlib", "ROOT", "Python", "FairShip")}
    write(os.path.join(self.tmp, "TESTS", "zlib"), 0, junit='<testsuite tests="2" failures="0"/>')
    write(os.path.join(self.tmp, "TESTS", "ROOT"), 2)
    write(os.path.join(self.tmp, "TESTS", "Python"), 0)
    s = report_all(self.tmp, specs, ["zlib", "ROOT", "Python", "FairShip"], "r1")   # FairShip: not built
    self.assertEqual((s["state"], [(r["package"], r["state"]) for r in s["packages"]]),
                     ("failed", [("zlib", "passed"), ("ROOT", "failed"), ("Python", "no_tests"),
                                 ("FairShip", "not_run")]))
    with open(os.path.join(self.tmp, "TESTS", "summary.json")) as fh:
      self.assertEqual(json.load(fh)["state"], "failed")
    self.assertTrue(os.path.isfile(os.path.join(self.tmp, "TESTS", "zlib", "summary.json")))
    self.assertFalse(os.path.exists(os.path.join(self.tmp, "TESTS", "FairShip")))   # nothing kept of it
    self.assertEqual(report_all(self.tmp, specs, ["zlib", "Python", "FairShip"], "r1")["state"], "passed")
    self.assertEqual(report_all(self.tmp, specs, ["zlib", "nope"], "r1")["packages"][0]["package"], "zlib")
    forget_summary(self.tmp)
    self.assertFalse(os.path.exists(os.path.join(self.tmp, "TESTS", "summary.json")))
    forget_summary(self.tmp)                                             # none: fine

  def test_a_package_s_results_are_kept_by_its_hash(self):
    class Store:
      write_store, kept = "b3://w", {}
      def put_key(self, key, data, expire_days=None):
        if key in self.kept:
          return False
        self.kept[key] = data
        return True
    store, spec = Store(), dict(SPEC, hash="ab" * 20)
    d = os.path.join(self.tmp, "TESTS", "ROOT")
    self.assertFalse(store_result(self.tmp, spec, "r1", store, "el9"))     # none ran
    write(d, 1, junit='<testsuite tests="1" failures="1"/>')
    with open(os.path.join(d, "test.log"), "w") as fh:
      fh.write("boom\n")
    self.assertTrue(store_result(self.tmp, spec, "r1", store, "el9"))
    key = store_key("el9", "ab" * 20)
    self.assertEqual(key, "MANIFESTS/tests/el9/ab/%s.tar.gz" % ("ab" * 20))
    with tarfile.open(fileobj=io.BytesIO(store.kept[key])) as tar:
      self.assertEqual(sorted(tar.getnames()), ["junit.xml", "result.json", "test.log"])
    self.assertFalse(store_result(self.tmp, spec, "r1", store, "el9"))     # the first stays
    os.remove(os.path.join(d, "junit.xml"))
    os.symlink("/etc/hostname", os.path.join(d, "junit.xml"))              # a link: left out
    with mock.patch("bits.build.test_results.MAX_KEPT", 3):
      self.assertTrue(store_result(self.tmp, dict(spec, hash="12" * 20), "r1", store, "el9"))
    with tarfile.open(fileobj=io.BytesIO(store.kept[store_key("el9", "12" * 20)])) as tar:
      self.assertEqual(sorted(tar.getnames()), ["result.json", "test.log"])
      self.assertEqual(tar.extractfile("test.log").read(), b"om\n")         # its end
    with open(os.path.join(d, "result.json"), "w") as fh:
      fh.write('{"rc": "x", "run": "r1"}')
    self.assertFalse(store_result(self.tmp, dict(spec, hash="34" * 20), "r1", store, "el9"))   # never raises
    self.assertFalse(store_result(self.tmp, dict(spec, hash="cd" * 20, redistributable="none"),
                                  "r1", store, "el9"))                       # not to be shown to all
    self.assertFalse(store_result(self.tmp, dict(spec, hash="ef" * 20), "r1", object(), "el9"))  # no bits-store
    store.write_store = ""
    self.assertFalse(store_result(self.tmp, dict(spec, hash="ef" * 20), "r1", store, "el9"))     # read only
    class Down(Store):
      write_store = "b3://w"
      def put_key(self, key, data, expire_days=None):
        raise StoreWriteError("no answer")
    self.assertFalse(store_result(self.tmp, dict(spec, hash="ef" * 20), "r1", Down(), "el9"))   # never raises

  def test_a_build_keeps_the_results_of_the_packages_it_built(self):
    from types import SimpleNamespace
    from unittest import mock
    from bits.build import run as build
    sync = SimpleNamespace(write_store="", upload_symlinks_and_tarball=lambda spec: True)
    for run_tests, cached, kept in ((True, "", 1), (False, "", 0), (True, "/w/x.tar.gz", 0)):
      spec = dict(SPEC, hash="ab" * 20, recipe="", cachedTarball=cached)
      args = SimpleNamespace(workDir=self.tmp, architecture="el9", storeIntegrity=False, runTests=run_tests,
                             testRunId="r1", cvmfsTemplates=None)
      with mock.patch.object(build, "create_dist_links"), mock.patch("bits.store.sync.may_upload", return_value=True), \
           mock.patch("bits.cvmfs.layout.set_store_expiry"), \
           mock.patch("bits.build.test_results.store_result") as stored:
        build.final_sync(spec, {"ROOT": spec}, args, sync)
      self.assertEqual(stored.call_count, kept, (run_tests, cached))
      if kept:
        self.assertEqual(stored.call_args[0][1:], (spec, "r1", sync, "el9"))


if __name__ == "__main__":
  unittest.main()
