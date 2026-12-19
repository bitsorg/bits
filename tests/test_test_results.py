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
import time
import unittest
from unittest import mock

from bits.build.test_results import tested, unknown_test_packages, forget_summary, summarize, report_all, report_tests, mark_untested, store_key, store_result, take_stored
from bits.store.bits_store_sync import StoreWriteError

SPEC = {"package": "ROOT", "version": "master", "revision": "3", "hash": "abc"}


def write(d, rc, run="r1", junit=None):
  os.makedirs(d, exist_ok=True)
  with open(os.path.join(d, "result.json"), "w") as fh:
    json.dump({"rc": rc, "run": run}, fh)
  if junit is not None:
    with open(os.path.join(d, "junit.xml"), "w") as fh:
      fh.write(junit)


class _Serial:
  """A pool of one, in order: a test sees each request as it comes."""
  def __init__(self, n):
    pass
  def __enter__(self):
    return self
  def __exit__(self, *a):
    return False
  def map(self, f, xs):
    return [f(x) for x in xs]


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

  def test_a_link_a_recipe_left_is_replaced_not_followed(self):
    d, victim = os.path.join(self.tmp, "TESTS", "ROOT"), os.path.join(self.tmp, "victim")
    write(d, 0)
    with open(victim, "w") as fh:
      fh.write("mine")
    os.symlink(victim, os.path.join(d, "summary.json"))
    self.assertEqual(report_tests(self.tmp, SPEC, "r1")["state"], "no_tests")
    with open(victim) as fh:
      self.assertEqual(fh.read(), "mine")
    self.assertFalse(os.path.islink(os.path.join(d, "summary.json")))
    self.assertEqual(sorted(os.listdir(d)), ["result.json", "summary.json"])   # no temporary left
    shutil.rmtree(d)                                                 # TESTS/<pkg> itself a link
    elsewhere = os.path.join(self.tmp, "elsewhere")
    write(elsewhere, 0)
    os.symlink(elsewhere, d)
    self.assertEqual(report_tests(self.tmp, SPEC, "r1")["state"], "no_tests")   # still reported,
    self.assertEqual(os.listdir(elsewhere), ["result.json"])                     # nothing written through it
    store = type("S", (), {"write_store": "b3://w", "put_key": mock.Mock(return_value=True)})()
    self.assertFalse(store_result(self.tmp, SPEC, "r1", store, "el9"))
    store.put_key.assert_not_called()

  def test_broken_files_never_raise(self):
    d = os.path.join(self.tmp, "TESTS", "ROOT")
    os.makedirs(d)
    with open(os.path.join(d, "result.json"), "w") as fh:
      fh.write("{trunc")
    self.assertEqual(report_tests(self.tmp, SPEC, "r1")["state"], "not_run")
    write(d, 3, junit="<not xml")
    self.assertEqual(report_tests(self.tmp, SPEC, "r1")["state"], "failed")
    for text, state in (("[1]", "not_run"), ('"r1"', "not_run"), ('{"rc": "x", "run": "r1"}', "failed"),
                        ('{"rc": 1e400, "run": "r1"}', "failed")):
      with open(os.path.join(d, "result.json"), "w") as fh:
        fh.write(text)
      self.assertEqual(summarize(d, "r1")["state"], state, text)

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
    with mock.patch.dict(os.environ, {"BITS_JOB_ID": "4711"}):
      self.assertEqual(report_all(self.tmp, specs, ["zlib"], "r1")["job"], "4711")   # whose it is
    self.assertTrue(os.path.isfile(os.path.join(self.tmp, "TESTS", "zlib", "summary.json")))
    self.assertFalse(os.path.exists(os.path.join(self.tmp, "TESTS", "FairShip")))   # nothing kept of it
    self.assertEqual(report_all(self.tmp, specs, ["zlib", "Python", "FairShip"], "r1")["state"], "passed")
    self.assertEqual(report_all(self.tmp, specs, ["zlib", "nope"], "r1")["packages"][0]["package"], "zlib")
    other = os.path.join(self.tmp, "other.json")                     # written by a rename, never in place
    os.link(os.path.join(self.tmp, "TESTS", "summary.json"), other)
    report_all(self.tmp, specs, ["ROOT"], "r1")
    with open(other) as fh:
      self.assertEqual(json.load(fh)["state"], "passed")
    forget_summary(self.tmp)
    self.assertFalse(os.path.exists(os.path.join(self.tmp, "TESTS", "summary.json")))
    forget_summary(self.tmp)                                             # none: fine
    with mock.patch.dict(os.environ, {"BITS_JOB_ID": "4711"}):
      report_all(self.tmp, specs, ["zlib"], "r1")
    with mock.patch.dict(os.environ, {"BITS_JOB_ID": "4712"}):
      forget_summary(self.tmp)                                           # another job's: kept
    self.assertTrue(os.path.exists(os.path.join(self.tmp, "TESTS", "summary.json")))
    with mock.patch.dict(os.environ, {"BITS_JOB_ID": "4711"}):
      forget_summary(self.tmp)                                           # its own
    self.assertFalse(os.path.exists(os.path.join(self.tmp, "TESTS", "summary.json")))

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
    self.assertFalse(store_result(self.tmp, spec, "r1", store, "el9"))     # failed: tested again, not kept
    self.assertEqual(store.kept, {})
    write(d, 0, junit='<testsuite tests="1" failures="0"/>')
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

  def test_a_package_built_whose_recipe_has_no_tests_is_marked_so(self):
    d = os.path.join(self.tmp, "TESTS", "ROOT")
    write(d, 3, run="yesterday")                                  # an earlier run's: replaced
    self.assertTrue(mark_untested(self.tmp, SPEC, "r1"))
    self.assertEqual(summarize(d, "r1")["state"], "no_tests")
    self.assertFalse(mark_untested(self.tmp, SPEC, "r1"))          # it has a result of this run
    write(d, 2)                                                    # TestRecipe's: kept
    self.assertFalse(mark_untested(self.tmp, SPEC, "r1"))
    self.assertEqual(summarize(d, "r1")["state"], "failed")
    now = "%d-1" % (time.time() - 10)                              # as bits names a run
    write(d, 1, run="%d-2" % time.time())                          # a run sharing the work dir, meanwhile
    self.assertFalse(mark_untested(self.tmp, SPEC, now))
    self.assertEqual(summarize(d, now)["state"], "not_run")
    os.utime(os.path.join(d, "result.json"), (time.time() - 60,) * 2)   # one before this run: replaced
    self.assertTrue(mark_untested(self.tmp, SPEC, now))
    if os.geteuid() == 0:                                          # root writes anyway
      return
    os.chmod(os.path.join(self.tmp, "TESTS"), 0o500)              # never raises
    self.addCleanup(os.chmod, os.path.join(self.tmp, "TESTS"), 0o700)
    self.assertFalse(mark_untested(self.tmp, dict(SPEC, package="zlib"), "r1"))

  def test_a_build_keeps_the_results_of_the_packages_it_built(self):
    from types import SimpleNamespace
    from unittest import mock
    from bits.build import run as build
    sync = SimpleNamespace(write_store="", upload_symlinks_and_tarball=lambda spec: True)
    for run_tests, cached, rev, kept, marks in ((True, "", "3", 1, 1), (False, "", "3", 0, 0),
                                                (True, "/w/x.tar.gz", "3", 0, 0),
                                                (True, "", "local1", 0, 1)):    # local: marked, not stored
      spec = dict(SPEC, hash="ab" * 20, recipe="", cachedTarball=cached, revision=rev)
      args = SimpleNamespace(workDir=self.tmp, architecture="el9", storeIntegrity=False, runTests=run_tests,
                             testRunId="r1", cvmfsTemplates=None)
      with mock.patch.object(build, "create_dist_links"), mock.patch("bits.store.sync.may_upload", return_value=True), \
           mock.patch("bits.cvmfs.layout.set_store_expiry"), \
           mock.patch("bits.build.test_results.store_result") as stored, \
           mock.patch("bits.build.test_results.mark_untested") as marked:
        build.final_sync(spec, {"ROOT": spec}, args, sync)
      self.assertEqual((stored.call_count, marked.call_count), (kept, marks), (run_tests, cached, rev))
      if kept:
        self.assertEqual(stored.call_args[0][1:], (spec, "r1", sync, "el9"))

  def test_a_long_junit_file_is_kept_as_its_counts(self):
    d, kept = os.path.join(self.tmp, "TESTS", "ROOT"), {}
    write(d, 0, junit='<testsuite tests="3" failures="0" skipped="1">%s</testsuite>' % ("<testcase/>" * 100))
    store = type("S", (), {"write_store": "b3://w", "put_key": lambda self, k, data, expire_days=None:
                           kept.setdefault(k, data) is data, "get_key": lambda self, k: kept.get(k)})()
    with mock.patch("bits.build.test_results.MAX_KEPT", 500):
      self.assertTrue(store_result(self.tmp, SPEC, "r1", store, "el9"))
      s = take_stored(os.path.join(self.tmp, "here"), SPEC, store, "el9")
    self.assertEqual((s["state"], s["tests"], s["skipped"]), ("passed", 3, 1))

  def test_a_result_that_is_a_link_is_not_kept(self):
    d, real = os.path.join(self.tmp, "TESTS", "ROOT"), os.path.join(self.tmp, "real.json")
    os.makedirs(d)
    with open(real, "w") as fh:
      json.dump({"rc": 0, "run": "r1"}, fh)
    os.symlink(real, os.path.join(d, "result.json"))
    store = type("S", (), {"write_store": "b3://w", "put_key": mock.Mock(return_value=True)})()
    self.assertFalse(store_result(self.tmp, SPEC, "r1", store, "el9"))
    store.put_key.assert_not_called()

  def test_a_package_not_tested_here_takes_the_results_kept_for_its_hash(self):
    class Store:
      write_store, kept, down = "b3://w", {}, False
      def put_key(self, key, data, expire_days=None):
        self.kept.setdefault(key, data)
        return True
      def get_key(self, key):
        if self.down:
          raise StoreWriteError("no answer")
        return self.kept.get(key)
    store, here = Store(), tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, here, True)
    specs = {p: dict(SPEC, package=p, hash=h * 20) for p, h in (("zlib", "aa"), ("ROOT", "bb"), ("Python", "cc"))}
    write(os.path.join(self.tmp, "TESTS", "zlib"), 0, run="then", junit='<testsuite tests="4" failures="0"/>')
    self.assertTrue(store_result(self.tmp, specs["zlib"], "then", store, "el9"))   # a build that tested it
    write(os.path.join(self.tmp, "TESTS", "ROOT"), 5, run="then")
    self.assertFalse(store_result(self.tmp, specs["ROOT"], "then", store, "el9"))  # a failure: not kept
    buf = io.BytesIO()                                              # as an older bits kept one: not taken
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
      tar.add(os.path.join(self.tmp, "TESTS", "ROOT", "result.json"), arcname="result.json")
    store.kept[store_key("el9", "bb" * 20)] = buf.getvalue()
    s = report_all(here, specs, ["zlib", "ROOT", "Python"], "now", store, "el9")   # reused here
    self.assertEqual([(r["package"], r["state"], r.get("reused", False)) for r in s["packages"]],
                     [("zlib", "passed", True), ("ROOT", "not_run", False), ("Python", "not_run", False)])
    self.assertEqual((s["state"], s["packages"][0]["tests"]), ("passed", 4))
    with open(os.path.join(here, "TESTS", "zlib", "summary.json")) as fh:
      self.assertTrue(json.load(fh)["reused"])
    self.assertFalse(os.path.exists(os.path.join(here, "TESTS", "ROOT")))         # nothing of it written
    store.down, asked = True, []                                      # never raises: not run, asked once
    store.get_key = lambda key: asked.append(key) or Store.get_key(store, key)
    with mock.patch("bits.build.test_results.ThreadPoolExecutor", create=True), \
         mock.patch("concurrent.futures.ThreadPoolExecutor", _Serial):
      got = report_all(here, specs, ["zlib", "ROOT"], "now", store, "el9")["packages"]
    self.assertEqual(([r["state"] for r in got], len(asked)), (["not_run", "not_run"], 1))
    self.assertEqual(report_all(here, specs, ["zlib"], "now")["packages"][0]["state"], "not_run")   # no store

  def test_only_its_files_are_taken_from_a_kept_tar(self):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
      for name, data in (("result.json", b'{"rc": 0, "run": "then"}'), ("../evil", b"x"), ("x.sh", b"x")):
        info = tarfile.TarInfo(name)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
      link = tarfile.TarInfo("test.log")
      link.type, link.linkname = tarfile.SYMTYPE, "/etc/hostname"
      tar.addfile(link)
    store = type("S", (), {"get_key": lambda self, key: buf.getvalue()})()
    s = take_stored(self.tmp, dict(SPEC, hash="dd" * 20), store, "el9")
    self.assertEqual((s["state"], s["reused"]), ("no_tests", True))
    self.assertEqual(sorted(os.listdir(os.path.join(self.tmp, "TESTS", "ROOT"))), ["result.json"])
    self.assertFalse(os.path.exists(os.path.join(self.tmp, "TESTS", "evil")))

  def test_a_broken_or_too_big_kept_tar_is_not_taken(self):
    def tgz(members):
      buf = io.BytesIO()
      with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in members:
          info = tarfile.TarInfo(name)
          info.size = len(data)
          tar.addfile(info, io.BytesIO(data))
      return buf.getvalue()
    ok = tgz([("result.json", b'{"rc": 0, "run": "then"}')])
    specs = {"ROOT": dict(SPEC, hash="ee" * 20)}
    for data in (ok[:len(ok) // 2], b"not gzip", tgz([("test.log", b"x")])):   # cut, not a tar, no result
      store = type("S", (), {"get_key": lambda self, key, d=data: d})()
      self.assertEqual(report_all(self.tmp, specs, ["ROOT"], "now", store, "el9")["packages"][0]["state"],
                       "not_run")
    big = tgz([("result.json", b'{"rc": 0, "run": "then"}'), ("test.log", b"x" * (200 << 10))])
    store = type("S", (), {"get_key": lambda self, key: big})()     # small, unpacked much more than kept
    with mock.patch("bits.build.test_results.MAX_KEPT", 1 << 10):
      self.assertIsNone(take_stored(self.tmp, specs["ROOT"], store, "el9"))
    many = tgz([("result.json", b'{"rc": 0, "run": "then"}')] + [("x%d" % i, b"") for i in range(100)])
    store = type("S", (), {"get_key": lambda self, key: many})()
    self.assertIsNone(take_stored(self.tmp, specs["ROOT"], store, "el9"))     # more members than kept
    write(os.path.join(self.tmp, "TESTS", "ROOT"), 0, run="here")   # a kept result not an object: none,
    for text in (b"[]", b'{"rc": 0}', b"\xff"):                     # and nothing written over this run's
      store = type("S", (), {"get_key": lambda self, key, t=text: tgz([("result.json", t)])})()
      try:
        self.assertIsNone(take_stored(self.tmp, specs["ROOT"], store, "el9"), text)
      except ValueError:                                           # not JSON: a read error (READ_ERRORS)
        pass
      self.assertEqual(summarize(os.path.join(self.tmp, "TESTS", "ROOT"), "here")["state"], "no_tests")
    with mock.patch("bits.build.test_results.MAX_KEPT", 200):
      store = type("S", (), {"get_key": lambda self, key: tgz([("result.json", b'{"rc": 0, "run": "then"}'),
                                                               ("test.log", b"x" * 201)])})()
      self.assertEqual(take_stored(self.tmp, specs["ROOT"], store, "el9")["state"], "no_tests")
    self.assertEqual(sorted(os.listdir(os.path.join(self.tmp, "TESTS", "ROOT"))), ["result.json"])   # too big: left out


class TestOnlyBuildTest(unittest.TestCase):
  """BITS_TEST_ONLY=1 (bits build --retest): the recipe runs, nothing is packed or installed."""

  def test_it_ends_after_the_recipe(self):
    with open(os.path.join(os.path.dirname(__file__), "..", "src", "bits", "build", "scripts",
                           "build_template.sh")) as fh:
      text = fh.read()
    at = text.index('if [ "${BITS_TEST_ONLY:-}" = 1 ]; then')
    block = text[at:text.index("\nfi\n", at)]
    self.assertIn("exit 0", block)
    devel = text.index('if [ -n "$DEVEL_HASH" ] && [ "${BITS_TEST_ONLY:-}" = 1 ]; then')
    self.assertLess(devel, text.index('export INSTALLROOT="$WORK_DIR/$PKGPATH"'))   # before it installs in place
    self.assertLess(text.index("bits:stage:unpack"), at)           # after the recipe (or unpack)
    for later in ("bits:stage:relocate-config", "bits:stage:package", "bits:stage:relocate", "BITS_FETCH_CACHE\" ]"):
      self.assertLess(at, text.index(later), later)                # before any of the install


if __name__ == "__main__":
  unittest.main()


class TestNotRunCountsAsFailed(unittest.TestCase):
  """ctest reports a test whose executable is missing as status="notrun" and
  counts it among the suite's skipped, not its failures -- but exits 8 for it.
  Counting it as skipped made such a suite read as "failed (exit 8)" with no
  failed test named, which is how a suite that never ran at all looked like a
  suite that merely skipped everything."""

  def test_notrun_is_failed_and_named(self):
    d = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, d, True)
    junit = ('<testsuite tests="1" failures="0" disabled="0" skipped="1">'
             '<testcase name="t_simple_circle" status="notrun">'
             '<skipped message="Unable to find executable"/></testcase></testsuite>')
    write(d, 8, junit=junit)
    s = summarize(d, "r1")
    self.assertEqual((s["state"], s["failed"], s["skipped"]), ("failed", 1, 0))
    self.assertEqual(s["failed_tests"], ["t_simple_circle"])

  def test_a_real_skip_is_still_skipped(self):
    d = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, d, True)
    junit = ('<testsuite tests="2" failures="0" skipped="1">'
             '<testcase name="needs_data" status="skipped"><skipped message="no data"/></testcase>'
             '<testcase name="ran" status="run"/></testsuite>')
    write(d, 0, junit=junit)
    s = summarize(d, "r1")
    self.assertEqual((s["state"], s["failed"], s["skipped"]), ("passed", 0, 1))
    self.assertEqual(s["failed_tests"], [])


class TestTested(unittest.TestCase):
  def test_tests_run_for_the_packages_named_or_all(self):
    from argparse import Namespace
    self.assertTrue(tested(Namespace(runTests=True, testPackages=None), "zlib"))
    self.assertTrue(tested(Namespace(runTests=True), "zlib"))          # older args: every package
    self.assertTrue(tested(Namespace(runTests=True, testPackages=frozenset({"zlib"})), "zlib"))
    self.assertFalse(tested(Namespace(runTests=True, testPackages=frozenset({"ROOT"})), "zlib"))
    self.assertFalse(tested(Namespace(runTests=False, testPackages=frozenset({"zlib"})), "zlib"))

  def test_a_name_that_is_no_package_of_the_build_is_said(self):
    from argparse import Namespace
    specs = {"Gaudi": {}, "zlib": {}}
    self.assertEqual(unknown_test_packages(Namespace(testPackages=frozenset({"gaudi", "zlib", "x"})), specs),
                     ["gaudi", "x"])
    self.assertEqual(unknown_test_packages(Namespace(testPackages=None), specs), [])
    self.assertEqual(unknown_test_packages(Namespace(), specs), [])
