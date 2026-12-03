# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The mirror is not re-fetched on every build, and the decision needs no network.

A fetch runs when the mirror has not been fetched inside the window, or - window
or not - when the ref this build wants is not in the mirror yet, which is the
recipe whose version was just bumped. Callers that pass no window (the recipe
provider, init, status) keep fetching unconditionally: that is what keeps
lcg.bits fresh on every run.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from collections import OrderedDict
from unittest import mock
from unittest.mock import patch

from bits_helpers import workarea


def _git(*args, cwd):
  subprocess.run(("git",) + args, cwd=cwd, check=True,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class _Scm:
  name = "Git"

  def fetchCmd(self, remote, *refs):
    return ["fetch", "-f", remote, *refs]

  def cloneReferenceCmd(self, spec, repo, partial):
    return ["clone", "--bare", spec, repo]


class MirrorFetchWindowTest(unittest.TestCase):

  def setUp(self):
    self.tmp = tempfile.mkdtemp()
    self.addCleanup(__import__("shutil").rmtree, self.tmp, ignore_errors=True)
    # An upstream with one tag, and a bare mirror of it: the real shapes, so
    # rev-parse is answering about a genuine repository.
    self.upstream = os.path.join(self.tmp, "upstream")
    os.makedirs(self.upstream)
    _git("init", "-q", cwd=self.upstream)
    _git("-c", "user.email=a@b", "-c", "user.name=a",
         "commit", "-q", "--allow-empty", "-m", "one", cwd=self.upstream)
    _git("tag", "v1.0", cwd=self.upstream)
    self.refs = os.path.join(self.tmp, "MIRROR")
    os.makedirs(self.refs)
    self.mirror = os.path.join(self.refs, "pkg")
    _git("clone", "-q", "--bare", self.upstream, self.mirror, cwd=self.tmp)

  def _spec(self):
    return OrderedDict([("package", "pkg"), ("source", self.upstream),
                        ("is_devel_pkg", False), ("scm", _Scm())])

  def _run(self, wanted_ref, window):
    """Returns the SCM commands updateReferenceRepo ran."""
    ran = []
    def fake_logged_scm(scm, p, refs, command, directory, prompt, **kw):
      ran.append(command[0])
      return ""
    with patch.object(workarea, "logged_scm", fake_logged_scm):
      workarea.updateReferenceRepo(self.refs, "pkg", self._spec(),
                                   wanted_refs=wanted_ref, fetch_window=window)
    return ran

  def _stamp(self, ago=0):
    path = os.path.join(self.mirror, workarea.FETCH_SENTINEL)
    open(path, "a").close()
    if ago:
      now = os.path.getmtime(path)
      os.utime(path, (now - ago, now - ago))

  def test_no_sentinel_fetches(self):
    # A mirror from before this feature has no stamp: fetch, as today.
    self.assertEqual(self._run(("v1.0",), 3600), ["fetch"])

  def test_fresh_sentinel_and_cached_tag_does_not_fetch(self):
    self._stamp()
    self.assertEqual(self._run(("v1.0",), 3600), [])

  def test_stale_sentinel_fetches(self):
    self._stamp(ago=7200)
    self.assertEqual(self._run(("v1.0",), 3600), ["fetch"])

  def test_wanted_tag_absent_fetches_inside_the_window(self):
    # The bumped-recipe case: the window must not hide a tag we do not have.
    self._stamp()
    self.assertEqual(self._run(("v2.0",), 3600), ["fetch"])

  def test_a_branch_name_is_never_taken_as_cached(self):
    # _ref_in_mirror looks under refs/tags only, so a branch-tracking recipe
    # keeps fetching however fresh the stamp is.
    self._stamp()
    self.assertEqual(self._run(("master",), 3600), ["fetch"])

  def test_a_commit_in_the_mirror_counts(self):
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.upstream,
                         capture_output=True, text=True, check=True).stdout.strip()
    self._stamp()
    self.assertEqual(self._run((sha,), 3600), [])

  def test_a_ref_whose_object_is_gone_is_taken_on_trust(self):
    # Known limit, pinned deliberately: reading refs off disk cannot tell that
    # the object behind one is missing (a truncated fetch, a corrupt mirror).
    # Such a mirror is treated as current until the window lapses, where today
    # the next build repairs it. The window bounds the delay; the build itself
    # fails loudly, and --force-fetch repairs it at once.
    with open(os.path.join(self.mirror, "refs", "tags", "ghost"), "w") as fh:
      fh.write("1" * 40 + "\n")
    self._stamp()
    self.assertEqual(self._run(("ghost",), 3600), [])

  def test_a_name_that_is_also_a_branch_is_never_cached(self):
    # The build resolves refs/heads/<tag> first, so for a repo with a release
    # branch and a release tag of one name the commit is a moving branch tip.
    # Skipping there would build a stale one and change the package's hash.
    _git("branch", "rel-1", cwd=self.upstream)
    _git("tag", "rel-1-tag", cwd=self.upstream)
    _git("fetch", "-q", "origin", "+refs/heads/*:refs/heads/*",
         "+refs/tags/*:refs/tags/*", cwd=self.mirror)
    _git("tag", "-f", "rel-1", cwd=self.upstream)
    _git("fetch", "-q", "origin", "+refs/tags/*:refs/tags/*", cwd=self.mirror)
    self._stamp()
    self.assertEqual(self._run(("rel-1",), 3600), ["fetch"])
    self.assertEqual(self._run(("rel-1-tag",), 3600), [])

  def test_a_packed_ref_counts(self):
    # git packs refs behind your back; only loose files would miss these.
    _git("pack-refs", "--all", cwd=self.mirror)
    self.assertFalse(os.path.exists(os.path.join(self.mirror, "refs", "tags", "v1.0")))
    self._stamp()
    self.assertEqual(self._run(("v1.0",), 3600), [])

  def test_the_decision_runs_no_git_at_all(self):
    # The reason this is read off disk: in a --filter=tree:0 promisor mirror,
    # asking git about a missing object makes it fetch one over the network.
    self._stamp()
    with patch.object(workarea.subprocess, "run",
                      lambda *a, **k: self.fail("the decision shelled out to %r" % (a,))):
      self.assertEqual(self._run(("v1.0",), 3600), [])

  def test_a_clone_stamps_the_mirror(self):
    # Otherwise the build after the one that cloned re-fetches all of them.
    import shutil
    shutil.rmtree(self.mirror)
    ran = []
    def fake_logged_scm(scm, p, refs, command, directory, prompt, **kw):
      ran.append(command[0])
      os.makedirs(self.mirror, exist_ok=True)
      return ""
    with patch.object(workarea, "logged_scm", fake_logged_scm):
      workarea.updateReferenceRepo(self.refs, "pkg", self._spec(),
                                   wanted_refs=("v1.0",), fetch_window=3600)
    self.assertEqual(ran, ["clone"])
    self.assertTrue(os.path.exists(os.path.join(self.mirror, workarea.FETCH_SENTINEL)))

  def test_all_wanted_refs_must_be_present(self):
    self._stamp()
    self.assertEqual(self._run(("v1.0", "v2.0"), 3600), ["fetch"])
    self.assertEqual(self._run(("v1.0",), 3600), [])

  def test_a_stamp_from_the_future_is_not_fresh(self):
    self._stamp(ago=-99999)
    self.assertEqual(self._run(("v1.0",), 3600), ["fetch"])

  def test_no_window_always_fetches(self):
    # The provider / init / status path: unchanged behaviour by construction.
    self._stamp()
    self.assertEqual(self._run(("v1.0",), 0), ["fetch"])

  def test_a_fetch_stamps_the_mirror(self):
    self.assertFalse(os.path.exists(os.path.join(self.mirror, workarea.FETCH_SENTINEL)))
    self._run(("v1.0",), 3600)
    self.assertTrue(os.path.exists(os.path.join(self.mirror, workarea.FETCH_SENTINEL)))

  def test_a_failed_fetch_does_not_stamp(self):
    # Otherwise an offline run would mark the mirror current for 8 hours.
    with patch.object(workarea, "logged_scm", lambda *a, **k: None):
      workarea.updateReferenceRepo(self.refs, "pkg", self._spec(),
                                   wanted_refs=("v1.0",), fetch_window=3600)
    self.assertFalse(os.path.exists(os.path.join(self.mirror, workarea.FETCH_SENTINEL)))

  def test_env_override_disables_the_window(self):
    with patch.dict(os.environ, {"BITS_FETCH_TTL": "0"}):
      self.assertEqual(workarea.fetch_window(), 0)
    with patch.dict(os.environ, {"BITS_FETCH_TTL": "nonsense"}):
      self.assertEqual(workarea.fetch_window(), workarea.FETCH_WINDOW_SEC)



@mock.patch("bits_helpers.arch.getoutput", new=lambda cmd: "x86_64")
@mock.patch("bits_helpers.args._host_online_cpus", return_value="0-3")
@mock.patch("bits_helpers.args._docker_memory_args", return_value=[])
@mock.patch("bits_helpers.args._is_rootless_podman", return_value=False)
class ForceFetchTest(unittest.TestCase):
  """--force-fetch is the escape hatch for a tag that moved upstream."""

  def _parse(self, *argv):
    from bits_helpers.args import doParseArgs
    with mock.patch.object(sys, "argv", ["bits", *argv, "--architecture", "slc7_x86-64"]):
      return doParseArgs()[0]

  def test_sets_the_flag(self, *_):
    self.assertTrue(self._parse("build", "zlib", "--force-fetch").forceFetch)

  def test_does_not_eat_the_package_argument(self, *_):
    # nargs="?" used to swallow it, leaving the build with no package.
    args = self._parse("build", "--force-fetch", "zlib")
    self.assertTrue(args.forceFetch)
    self.assertEqual(args.pkgname, ["zlib"])

  def test_absent_by_default(self, *_):
    self.assertFalse(self._parse("build", "zlib").forceFetch)

  def test_u_and_force_fetch_are_compatible(self, *_):
    # -u is the default and means the same thing; refusing the pair would stop
    # any CI script that passes -u from using the escape hatch.
    self.assertTrue(self._parse("build", "zlib", "-u", "--force-fetch").forceFetch)

  def test_u_and_no_fetch_repos_still_accepted(self, *_):
    # Accepted before this change; a wrapper may append --no-fetch-repos to a
    # base command that already has -u.
    self.assertFalse(self._parse("build", "zlib", "-u", "--no-fetch-repos").fetchRepos)

  def test_conflicts_with_no_fetch_repos(self, *_):
    # Opposite instructions about the same mirrors: argparse must refuse.
    with self.assertRaises(SystemExit):
      self._parse("build", "zlib", "--no-fetch-repos", "--force-fetch")


class WantedRefsTest(unittest.TestCase):
  """Which refs the skip decision must find, derived from the recipe."""

  def _refs(self, spec):
    from bits_helpers.build import wanted_refs
    return wanted_refs(spec)

  def test_a_templated_tag_is_substituted(self):
    self.assertEqual(self._refs({"version": "1.2.3", "tag": "v%(version)s"}), ("v1.2.3",))

  def test_no_tag_falls_back_to_the_version(self):
    # prepare_hash_inputs defaults spec["tag"] to spec["version"] later on.
    self.assertEqual(self._refs({"version": "1.2.3"}), ("1.2.3",))

  def test_consumer_hash_as_tag_is_required_too(self):
    # hashing dies when it is not a tag of the source, so a mirror without it
    # must be fetched rather than taken as current.
    self.assertEqual(
        self._refs({"version": "0.0.39", "tag": "v0.0.39",
                    "consumer_hash_as": {"version": "0.0.38", "tag": "v0.0.38"}}),
        ("v0.0.39", "v0.0.38"))

  def test_version_from_yields_nothing(self):
    # apply_version_from rewrites version: before the tag is resolved, so the
    # version visible here is not the one the tag will be built from.
    self.assertEqual(self._refs({"version": "1.0", "tag": "v%(version)s",
                                 "version_from": "somevar"}), ())

  def test_an_unresolvable_keyword_yields_nothing(self):
    self.assertEqual(self._refs({"version": "1.0", "tag": "%(year)s%(month)s"}), ())
    self.assertEqual(self._refs({"version": "1.0", "tag": "%(release)s"}), ())


class ForceFetchSelectionTest(unittest.TestCase):
  """--force-fetch is all-or-nothing; scope comes from the package argument."""

  def test_off_by_default(self):
    from bits_helpers.build import force_fetch
    self.assertFalse(force_fetch(type("A", (), {})(), "ROOT"))
    self.assertFalse(force_fetch(type("A", (), {"forceFetch": False})(), "ROOT"))

  def test_on_forces_every_mirror(self):
    from bits_helpers.build import force_fetch
    args = type("A", (), {"forceFetch": True})()
    self.assertTrue(force_fetch(args, "ROOT"))
    self.assertTrue(force_fetch(args, "anything-at-all"))


if __name__ == "__main__":
  unittest.main()
