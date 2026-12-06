# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The revision counter reuses the plan's store listings instead of re-listing.

The plan lists the store 16 keys at a time; the counter then asked for the same
keys one at a time, one connection each (~110 ms per reused package). Three
halves of the contract are checked here: the counter consults the cache, the
plan publishes only what it listed live, and _foreseen covers the keys the
counter will ask about - a localN reuse, which the plan itself does not need.
"""

import tempfile
import unittest
from unittest.mock import patch

from bits import plan
from bits.build import revision as build_revision


class _Helper:
  """Counts listings, and reports none: the hash dir is empty remotely."""

  def __init__(self):
    self.write_store = ""
    self.calls = []

  def list_store_tarballs(self, arch, pkg_hash):
    self.calls.append((arch, pkg_hash))
    return []


def _spec():
  return {"package": "fftw", "version": "3.3.10", "is_devel_pkg": False,
          "remote_hashes": ["aa"], "local_hashes": []}


class TestCounterUsesPlanListings(unittest.TestCase):

  def setUp(self):
    # An empty work dir: no local object for the remote hash, so the lookup
    # falls through to the store exactly as a localN reuse does.
    self.work_dir = tempfile.mkdtemp()

  def _records(self, helper):
    return build_revision._store_revision_records(_spec(), "x86_64-el9", self.work_dir, helper)

  def test_one_listing_per_key_not_per_package(self):
    helper = _Helper()
    helper._planListings = {}
    for _ in range(5):
      self.assertEqual(self._records(helper), [])
    self.assertEqual(len(helper.calls), 1)        # five packages, one key
    self.assertEqual(helper._planListings, {("x86_64-el9", "aa"): []})

  def test_a_listed_key_is_not_asked_for_again(self):
    helper = _Helper()
    helper._planListings = {("x86_64-el9", "aa"): ["fftw-3.3.10-7.x86_64-el9.tar.gz"]}
    self.assertEqual(self._records(helper), [("7", "aa")])
    self.assertEqual(helper.calls, [])

  def test_without_a_plan_the_store_is_asked_every_time(self):
    helper = _Helper()                            # no plan ran: no attribute
    for _ in range(3):
      self._records(helper)
    self.assertEqual(len(helper.calls), 3)


class TestOnlyLiveListingsArePublished(unittest.TestCase):
  """self.cache is also seeded from the 60-day StoreCache; self.live is not."""

  class _Kept:
    def __init__(self, entries):
      self.entries = entries

    def get(self, arch, pkg_hash):
      return self.entries.get((arch, pkg_hash))

    def put(self, arch, pkg_hash, names):
      self.entries[(arch, pkg_hash)] = names

  def test_a_kept_entry_reaches_cache_but_not_live(self):
    key = ("x86_64-el9", "aa")
    kept = self._Kept({key: ["fftw-3.3.10-1.x86_64-el9.tar.gz"]})
    lister = plan._Listings(_Helper(), kept, {key: "sha"})
    lister.prefetch([key])
    self.assertEqual(lister.cache[key], ["fftw-3.3.10-1.x86_64-el9.tar.gz"])
    self.assertNotIn(key, lister.live)

  def test_a_live_listing_reaches_both(self):
    key = ("x86_64-el9", "bb")
    lister = plan._Listings(_Helper(), None, None)
    lister.prefetch([key])
    self.assertEqual(lister.live, {key: []})


class TestForeseenCoversTheCounter(unittest.TestCase):
  """_foreseen must list the keys the counter will ask for, not only the plan's."""

  def _keys(self, state, revision, dry_run=False):
    specs = {"fftw": dict(_spec(), hash="aa", revision=revision,
                          remote_revision_hash="aa", scm_refs={}, commit_hash="0")}
    args = type("A", (), {"defaults": ["release"], "architecture": "x86_64-el9",
                          "dryRun": dry_run})()
    with patch.object(plan, "classify", return_value=(state, "aa", revision)), \
         patch("bits.hashing.store_hashes"), \
         patch("bits.build.run.store_hook"):
      return plan._foreseen(["fftw"], specs, args, "x86_64-el9", "/nonexistent", False)

  def test_a_localn_reuse_is_foreseen(self):
    self.assertEqual(self._keys(plan.INSTALLED, "local1"), [("x86_64-el9", "aa")])

  def test_a_plain_revision_reuse_is_not(self):
    # The counter reads that revision off the local object name; no request.
    self.assertEqual(self._keys(plan.INSTALLED, "3"), [])

  def test_dry_run_does_not_foresee_for_a_counter_that_never_runs(self):
    self.assertEqual(self._keys(plan.INSTALLED, "local1", dry_run=True), [])

  def test_a_build_is_foreseen_as_before(self):
    self.assertEqual(self._keys(plan.BUILD, ""), [("x86_64-el9", "aa")])


if __name__ == "__main__":
  unittest.main()
