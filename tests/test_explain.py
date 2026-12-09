# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""bits status --why: what went into a hash, and why it differs from an earlier build."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from collections import OrderedDict
from unittest import mock

from bits.explain import compare, explain, find_reference, format_text, recipe_commits
from bits.hashing import store_hashes


def _spec(name, recipe="make", requires=(), **extra):
  spec = {"package": name, "version": "1.0", "recipe": recipe, "requires": list(requires),
          "commit_hash": "v1.0", "tag": "v1.0", "scm_refs": {}, "is_devel_pkg": False,
          "env": OrderedDict()}
  spec.update(extra)
  return spec


def _hash(specs, *names):
  for name in names:
    store_hashes(name, specs, consider_relocation=False)
    specs[name]["hash"] = specs[name]["remote_revision_hash"]


def _install(root, spec, revision="1", bits_inputs=True, deps=()):
  """An earlier build of *spec* in ROOT/arch/NAME/VERSION-REVISION, its .meta.json as
  bits writes it (without hash_inputs for a bits of before them)."""
  d = os.path.join(root, "arch", spec["package"], "%s-%s" % (spec["version"], revision))
  os.makedirs(d)
  info = lambda s, r="1": {"name": s["package"], "version": s["version"], "revision": r,
                           "hash": s["hash"], "tag": s.get("tag"), "source": s.get("source")}
  meta = {"bits_version": "0.8.0", "build_epoch": 0, "package": info(spec, revision),
          "dependencies": {"direct": {"build": [info(s) for s in deps], "runtime": []},
                           "recursive": {"build": [info(s) for s in deps], "runtime": []}}}
  if bits_inputs:
    meta["hash_inputs"] = spec["hash_inputs"]
  with open(os.path.join(d, ".meta.json"), "w") as fh:
    json.dump(meta, fh)
  return d, meta


class HashInputsTest(unittest.TestCase):
  def test_store_hashes_records_each_input(self):
    specs = {"zlib": _spec("zlib"), "ROOT": _spec("ROOT", "# build\ncmake\n", ["zlib"])}
    _hash(specs, "zlib", "ROOT")
    got = specs["ROOT"]["hash_inputs"]
    self.assertEqual(got["version"], "1.0")
    self.assertEqual(got["commit"], "v1.0")
    self.assertEqual(got["build_epoch"], 0)
    self.assertEqual(got["requires"], {"zlib": specs["zlib"]["hash"]})
    # The recipe as hashed: a comment changes nothing.
    other = {"zlib": dict(specs["zlib"]), "ROOT": _spec("ROOT", "cmake\n", ["zlib"])}
    _hash(other, "ROOT")
    self.assertEqual(other["ROOT"]["hash_inputs"]["recipe"], got["recipe"])

  def test_a_patch_is_recorded_by_name(self):
    pkgdir = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, pkgdir)
    os.makedirs(os.path.join(pkgdir, "patches"))
    with open(os.path.join(pkgdir, "patches", "fix.patch"), "w") as fh:
      fh.write("--- a\n+++ b\n")
    specs = {"a": _spec("a", patches=["fix.patch"], pkgdir=pkgdir)}
    _hash(specs, "a")
    self.assertEqual(list(specs["a"]["hash_inputs"]["patches"]), ["fix.patch"])


class CompareTest(unittest.TestCase):
  def setUp(self):
    self.root = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.root)

  def _before_after(self, bits_inputs=True, **change):
    """hepmc3 and ROOT installed, then hepmc3 changed by *change*."""
    old = {"hepmc3": _spec("hepmc3"), "ROOT": _spec("ROOT", requires=["hepmc3"])}
    _hash(old, "hepmc3", "ROOT")
    _install(self.root, old["hepmc3"], bits_inputs=bits_inputs)
    _install(self.root, old["ROOT"], bits_inputs=bits_inputs, deps=[old["hepmc3"]])
    new = {"hepmc3": _spec("hepmc3", **change), "ROOT": _spec("ROOT", requires=["hepmc3"])}
    _hash(new, "hepmc3", "ROOT")
    return new

  def _find(self, spec, want):
    return find_reference(spec, [self.root], "arch", want)

  def test_a_changed_recipe_is_named_under_the_dependency_it_changed(self):
    specs = self._before_after(recipe="make install")
    tree = explain("ROOT", specs, self._find)
    self.assertEqual(tree["reasons"], ["dependency hepmc3 changed"])
    self.assertEqual(tree["dependencies"][0]["package"], "hepmc3")
    self.assertEqual(tree["dependencies"][0]["reasons"], ["recipe changed"])
    text = "\n".join(format_text(tree))
    self.assertIn("ROOT 1.0: hash %s, not " % specs["ROOT"]["hash"][:10], text)
    self.assertIn("\n  hepmc3 1.0: hash", text)
    self.assertIn("    - recipe changed", text)

  def test_values_short_enough_are_shown(self):
    specs = self._before_after(version="2.0", commit_hash="v2.0", tag="v2.0")
    hepmc3 = explain("ROOT", specs, self._find)["dependencies"][0]
    self.assertEqual(hepmc3["reasons"], ["source commit: v1.0 → v2.0", "version: 1.0 → 2.0"])

  def test_an_earlier_build_by_an_older_bits_compares_versions_and_dependencies(self):
    specs = self._before_after(bits_inputs=False, recipe="make install")
    tree = explain("ROOT", specs, self._find)
    self.assertEqual(tree["reasons"], ["dependency hepmc3 changed"])
    reason = tree["dependencies"][0]["reasons"][0]
    self.assertTrue(reason.startswith("its own inputs (recipe, sources, patches or environment)"),
                    reason)

  def test_the_same_hash_is_reused(self):
    specs = self._before_after()
    tree = explain("ROOT", specs, self._find)
    self.assertTrue(tree["reused"])
    self.assertIn("the same as", format_text(tree)[0])

  def test_no_earlier_build(self):
    specs = {"a": _spec("a")}
    _hash(specs, "a")
    self.assertEqual(explain("a", specs, self._find)["reasons"],
                     ["no earlier build of it was found"])

  def test_a_dependency_is_added(self):
    old = {"a": _spec("a")}
    _hash(old, "a")
    _, meta = _install(self.root, old["a"])
    new = {"zlib": _spec("zlib"), "a": _spec("a", requires=["zlib"])}
    _hash(new, "zlib", "a")
    self.assertEqual(compare(new["a"], meta), (["dependency zlib added"], [], False))


class FindReferenceTest(unittest.TestCase):
  def setUp(self):
    self.root = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.root)

  def _meta(self, path, version, hash_):
    os.makedirs(path)
    with open(os.path.join(path, ".meta.json"), "w") as fh:
      json.dump({"package": {"name": "a", "version": version, "hash": hash_}}, fh)

  def test_cvmfs_layout_without_the_architecture(self):
    self._meta(os.path.join(self.root, "a", "1.0-1"), "1.0", "h1")
    d, meta = find_reference({"package": "a", "version": "1.0"}, [self.root], "arch")
    self.assertEqual(d, os.path.join(self.root, "a", "1.0-1"))

  def test_the_build_a_dependent_used_comes_first(self):
    self._meta(os.path.join(self.root, "arch", "a", "1.0-1"), "1.0", "h1")
    self._meta(os.path.join(self.root, "arch", "a", "1.0-2"), "1.0", "h2")
    spec = {"package": "a", "version": "1.0"}
    self.assertEqual(find_reference(spec, [self.root], "arch", {"hash": "h1"})[1]["package"]["hash"], "h1")
    self.assertEqual(find_reference(spec, [self.root], "arch", {"hash": "h2"})[1]["package"]["hash"], "h2")

  def test_the_same_version_comes_first(self):
    self._meta(os.path.join(self.root, "arch", "a", "0.9-1"), "0.9", "h0")
    self._meta(os.path.join(self.root, "arch", "a", "1.0-1"), "1.0", "h1")
    self.assertEqual(find_reference({"package": "a", "version": "1.0"}, [self.root], "arch")[1]
                     ["package"]["hash"], "h1")


class StatusWhyTest(unittest.TestCase):
  """`bits status --why`: the packages asked for, against --against then the work dir."""

  def test_against_one_package_directory_and_its_tree(self):
    root, work = tempfile.mkdtemp(), tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, root)
    self.addCleanup(shutil.rmtree, work)
    old = {"hepmc3": _spec("hepmc3"), "ROOT": _spec("ROOT", requires=["hepmc3"])}
    _hash(old, "hepmc3", "ROOT")
    _install(root, old["hepmc3"])
    pkg, _ = _install(root, old["ROOT"], deps=[old["hepmc3"]])
    new = {"hepmc3": _spec("hepmc3", recipe="make install"), "ROOT": _spec("ROOT", requires=["hepmc3"])}
    _hash(new, "hepmc3", "ROOT")
    from argparse import Namespace
    from bits.explain import why
    args = Namespace(pkgname=["ROOT", "absent"], against=[pkg], workDir=work, architecture="arch")
    trees = why(args, new)
    self.assertEqual([t["reference"] for t in trees], [pkg])
    self.assertEqual(trees[0]["dependencies"][0]["reasons"], ["recipe changed"])

  def test_the_json_report_has_why_only_when_asked(self):
    from bits.commands.status import _emit_json
    rows = [{"package": "a", "version": "1", "hash": "h", "state": "build_from_source"}]
    for why, keys in ((None, ["architecture", "packages"]), ([], ["architecture", "packages", "why"])):
      with mock.patch("builtins.print") as out:
        _emit_json(rows, "arch", why)
      self.assertEqual(list(json.loads(out.call_args[0][0])), keys)


@unittest.skipUnless(shutil.which("git"), "needs git")
class RecipeCommitsTest(unittest.TestCase):
  def test_the_commits_to_the_recipe_since_the_earlier_build(self):
    repo = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, repo)

    def git(*args):
      return subprocess.run(("git", "-c", "user.name=t", "-c", "user.email=t@t") + args, cwd=repo,
                            check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    for name, msg in (("hepmc3.sh", "hepmc3: first"), ("zlib.sh", "zlib: other"),
                      ("hepmc3.sh", "hepmc3: install to sitearch")):
      with open(os.path.join(repo, name), "a") as fh:
        fh.write(msg + "\n")
      git("add", name)
      git("commit", "-q", "-m", msg)
      if msg == "hepmc3: first":
        first = git("rev-parse", "--short", "HEAD")
    got = recipe_commits({"package": "HepMC3", "pkgdir": repo}, {"recipe_source": "lcg.bits@" + first})
    self.assertEqual([c.split(" ", 1)[1] for c in got], ["hepmc3: install to sitearch"])
    # A recipe directory that is not a checkout is recorded with no commit.
    with mock.patch("bits.scm.git.git") as no_git:
      self.assertIsNone(recipe_commits({"package": "HepMC3", "pkgdir": repo, "recipe_provider": "x"},
                                       {"recipe_source": "dist"}))
    no_git.assert_not_called()


if __name__ == "__main__":
  unittest.main()
