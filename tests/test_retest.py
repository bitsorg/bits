# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""bits build --retest: which packages have their recipe run again for their tests."""
import argparse
import json
import os
import shutil
import tempfile
import unittest
import unittest.mock

from bits.build.retest import retest_missing, wanted
from bits.store.bits_store_sync import StoreWriteError


def spec(p, **more):
  return dict({"package": p, "version": "1", "revision": "1", "hash": p[0] * 40, "build_family": "",
               "full_requires": []}, **more)


class WantedTest(unittest.TestCase):

  def setUp(self):
    self.w = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.w, True)

  def test_those_with_no_result_of_this_run_nor_kept(self):
    specs = {s["package"]: s for s in (
      spec("defaults-release"), spec("dev", is_devel_pkg=True), spec("lic", redistributable="none"),
      spec("here"), spec("kept"), spec("none"), spec("local", revision="local1"),
      spec("skipped"), spec("on-skipped", build_requires=["skipped"]),
      spec("above", requires=["on-skipped"], full_requires=["on-skipped", "skipped"]))}
    os.makedirs(os.path.join(self.w, "TESTS", "here"))
    with open(os.path.join(self.w, "TESTS", "here", "result.json"), "w") as fh:
      json.dump({"rc": 0, "run": "r1"}, fh)                          # tested in this run
    store = type("S", (), {"get_key": lambda self, key: None})()
    order = list(specs)
    with unittest.mock.patch("bits.build.test_results.take_stored",
                             side_effect=lambda w, s, sync, arch: {"state": "passed"} if s["package"] == "kept" else None):
      self.assertEqual(wanted(self.w, specs, order, "r1", store, "el9", {"skipped"}), ["none", "local", "above"])
      self.assertEqual(wanted(self.w, specs, order, "r1", object(), "el9", {"skipped"}),
                       ["kept", "none", "local", "above"])                               # no store: all
      self.assertEqual(wanted(self.w, specs, order, "r1", object(), "el9"),
                       ["kept", "none", "local", "skipped", "on-skipped", "above"])
    del specs["none"]["build_family"]                                                    # never reached the build
    asked = []
    with unittest.mock.patch("bits.build.test_results.take_stored",
                             side_effect=lambda *a: asked.append(a) or (_ for _ in ()).throw(StoreWriteError("down"))):
      self.assertEqual(wanted(self.w, specs, order, "r1", store, "el9"), [])            # down: nothing more
    self.assertEqual(len(asked), 1)


class RetestMissingTest(unittest.TestCase):

  def test_a_pass_is_kept_a_failure_said_not_kept_the_build_never_fails(self):
    w = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, w, True)
    specs = {p: spec(p, is_devel_pkg=False) for p in ("ok", "bad", "broken", "linked")}
    args = argparse.Namespace(testRunId="r1", architecture="el9", workDir=w, autoCleanup=True)
    def run(p, *a):
      if p == "broken":
        raise SystemExit(1)                                         # die_on_error, e.g. its sources
      os.makedirs(os.path.join(w, "TESTS", p), exist_ok=True)
      if p == "bad":                                                # a link its recipe left
        os.symlink(os.path.join(w, "victim"), os.path.join(w, "TESTS", p, "result.json"))
      if p == "linked":                                             # TESTS/<pkg> itself a link
        os.rmdir(os.path.join(w, "TESTS", p))
        os.makedirs(os.path.join(w, "away"))
        os.symlink(os.path.join(w, "away"), os.path.join(w, "TESTS", p))
      if p == "ok":
        with open(os.path.join(w, "TESTS", p, "result.json"), "w") as fh:
          json.dump({"rc": 0, "run": "r1"}, fh)
      return 0 if p == "ok" else 2
    with unittest.mock.patch("bits.build.retest.wanted", return_value=["ok", "bad", "broken", "linked"]), \
         unittest.mock.patch("bits.build.retest.retest", side_effect=run), \
         unittest.mock.patch("bits.build.test_results.store_result") as stored:
      self.assertEqual(retest_missing(specs, list(specs), args, None, None, "ok", "el9", {}, "", w),
                       ["ok", "bad", "broken", "linked"])
    self.assertEqual([c[0][1]["package"] for c in stored.call_args_list], ["ok"])   # only the pass
    with open(os.path.join(w, "TESTS", "bad", "result.json")) as fh:
      self.assertEqual(json.load(fh), {"rc": 2, "run": "r1"})                        # a failed test here
    self.assertFalse(os.path.exists(os.path.join(w, "victim")))                      # replaced, not followed
    self.assertEqual(os.listdir(os.path.join(w, "away")), [])                       # nothing through a link,
    with open(os.path.join(w, "TESTS", "linked", "result.json")) as fh:           # its failure recorded
      self.assertEqual(json.load(fh), {"rc": 2, "run": "r1"})
    self.assertFalse(os.path.exists(os.path.join(w, "TESTS", "broken")))           # said, left
    args.onlyDeps = True                                            # the packages named are not built
    with unittest.mock.patch("bits.build.retest.wanted", return_value=["ok"]), \
         unittest.mock.patch("bits.build.retest.retest") as again:
      self.assertEqual(retest_missing(specs, list(specs), args, None, None, "ok", "el9", {}, "", w), [])
    again.assert_not_called()


if __name__ == "__main__":
  unittest.main()
