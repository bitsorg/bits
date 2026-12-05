# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The temporary name bits_helpers is the package bits itself, not a copy.

Other repositories and most of these tests still import bits_helpers. They
keep working only while both names give the same module objects. This file
goes when the alias does."""

import sys
import unittest
from unittest import mock

import os

import bits

# The alias is in the checkout root, beside tests/: found there even when the
# tests run against an installed copy. Skipped only once it has been removed.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if not os.path.isdir(os.path.join(_ROOT, "bits_helpers")):
  raise unittest.SkipTest("the bits_helpers alias has been removed")
if _ROOT not in sys.path:
  sys.path.append(_ROOT)
import bits_helpers  # noqa: E402


class TestAlias(unittest.TestCase):
  def test_both_names_are_one_package(self):
    self.assertIs(bits_helpers, bits)
    self.assertIs(sys.modules["bits_helpers"], bits)

  def test_a_module_is_the_same_under_both_names(self):
    from bits_helpers import errors as old_errors
    import bits_helpers.paths as old_paths
    import bits.errors
    import bits.paths
    self.assertIs(old_errors, bits.errors)
    self.assertIs(old_paths, bits.paths)
    self.assertEqual(bits.errors.__name__, "bits.errors")
    self.assertEqual(bits.paths.__spec__.name, "bits.paths")      # not the alias's
    self.assertIs(old_errors.BitsError, bits.errors.BitsError)

  def test_a_sub_package_is_the_same_under_both_names(self):
    from bits_helpers.overlay import lcg as old_lcg
    import bits.overlay.lcg
    self.assertIs(old_lcg, bits.overlay.lcg)

  def test_a_patch_through_the_old_name_reaches_the_code(self):
    import bits.paths
    with mock.patch("bits_helpers.paths.bits_dir", return_value="/patched"):
      self.assertEqual(bits.paths.bits_dir(), "/patched")
    self.assertNotEqual(bits.paths.bits_dir(), "/patched")

  def test_a_module_that_does_not_exist_is_still_an_import_error(self):
    with self.assertRaises(ImportError):
      import bits_helpers.no_such_module  # noqa: F401


if __name__ == "__main__":
  unittest.main()
