# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""bits status --why: what went into a hash, and why it differs from an earlier build."""

import os
import shutil
import tempfile
import unittest
from collections import OrderedDict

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


if __name__ == "__main__":
  unittest.main()
