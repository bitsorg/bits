# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

import unittest
from unittest import mock

from bits.recipes import defaults
from bits.recipes.defaults import merge_dicts

class DeepMergeTest(unittest.TestCase):
    # Test overwriting existing top-level keys from dict1 with top-level keys from dict2.
    # Test adding new top level keys from dict2.
    def test_flat_merge(self):
        d1 = ({"a": 1, "b": 2})
        d2 = ({"b": 3, "c": 4})
        result = merge_dicts(d1, d2)
        self.assertEqual(result, {"a": 1, "b": 3, "c": 4})

    # Test nested merge of dicts within dicts
    def test_nested_merge(self):
        d1 = {
            "a": 1,
            "b": {"x": 1, "y": 2},
        }
        d2 = {
            "b": {"y": 3, "z": 4},
            "c": 5,
        }
        result = merge_dicts(d1, d2)
        expected = {"a": 1, "b": {"x": 1, "y": 3, "z": 4}, "c": 5}
        self.assertEqual(result, expected)

    # Test merging of lists
    def test_list_merge(self):
        d1 = {"disabled": ["pkg1", "pkg2"]}
        d2 = {"disabled": ["pkg3"]}
        result = merge_dicts(d1, d2)
        self.assertEqual(result, {"disabled": ["pkg1", "pkg2", "pkg3"]})

    # Test non-recursive overwrite on type mismatch between dict and non-dict
    def test_overwrite_non_dict(self):
        d1 = {"a": {"nested": 1}}
        d2 = {"a": 42}
        result = merge_dicts(d1, d2)
        self.assertEqual(result, {"a": 42})

    # Test merging of non-overlapping dictionaries
    def test_new_key_added(self):
        d1 = {"a": 1}
        d2 = {"b": 2}
        result = merge_dicts(d1, d2)
        self.assertEqual(result, {"a": 1, "b": 2})

    # Test merging of empty dictionaries
    def test_empty_dicts(self):
        d1 = {}
        d2 = {}
        result = merge_dicts(d1, d2)
        self.assertEqual(result, {})

    # Test merging a non-empty first with empty second dict
    def test_merge_with_empty_second(self):
        d1 = {"a": 1}
        d2 = {}
        result = merge_dicts(d1, d2)
        self.assertEqual(result, {"a": 1})

    # Test merging a empty first with non-empty second dict
    def test_merge_with_empty_first(self):
        d1 = {}
        d2 = {"b": 2}
        result = merge_dicts(d1, d2)
        self.assertEqual(result, {"b": 2})

    # Test type mismatch between list and non-list
    def test_list_non_list_conflict(self):
        """When one side is list and the other is not, prefer dict2."""
        d1 = {"disabled": ["pkg1", "pkg2"]}
        d2 = {"disabled": "notalist"}
        result = merge_dicts(d1, d2)
        self.assertEqual(result, {"disabled": "notalist"})


class ReadDefaultsExemptTest(unittest.TestCase):
    """read_defaults collects structural (valid_defaults_exempt) chain layers."""

    def _read(self, chain, metas):
        from unittest.mock import patch
        from bits.recipes.defaults import read_defaults
        with patch("bits.recipes.defaults.resolve_defaults_filename",
                   side_effect=lambda name, cfg, fail_on_error=False: name), \
             patch("bits.recipes.defaults.exists", return_value=True), \
             patch("bits.recipes.defaults.get_recipe_reader", side_effect=lambda p: p), \
             patch("bits.recipes.defaults.parse_recipe",
                   side_effect=lambda reader: (None, dict(metas[reader]), "")):
            return read_defaults("/cfg", chain, lambda m: None, "x86_64-el8")

    def test_collects_marker_and_strips_it(self):
        metas = {
            "release": {"package": "defaults-release"},
            "alidist": {"package": "defaults-alidist", "valid_defaults_exempt": True},
            "o2":      {"package": "defaults-o2"},
        }
        meta, _ = self._read(["release", "alidist", "o2"], metas)
        # release (auto base) + alidist (marker); o2 is a flavor, not exempt.
        self.assertEqual(meta.get("_valid_defaults_exempt"), ["alidist", "release"])
        # The marker must not leak into the merged metadata.
        self.assertNotIn("valid_defaults_exempt", meta)

    def test_release_always_exempt(self):
        metas = {"release": {"package": "defaults-release"}}
        meta, _ = self._read(["release"], metas)
        self.assertEqual(meta.get("_valid_defaults_exempt"), ["release"])


class ReadDefaultsMissingTest(unittest.TestCase):
    """read_defaults records defaults with no file and where the others came from."""

    def test_missing_and_dirs(self):
        import os
        import tempfile
        from bits.recipes.defaults import read_defaults
        cfg = tempfile.mkdtemp()
        with open(os.path.join(cfg, "defaults-o2.sh"), "w") as fh:
            fh.write("package: defaults-o2\nversion: v1\n---\n")
        meta, _ = read_defaults(cfg, ["release", "alice", "o2"], lambda m: None, "x86_64-el9")
        self.assertEqual(meta.get("_missing_defaults"), ["release", "alice"])
        self.assertEqual(meta.get("_defaults_dirs"), {"o2": os.path.abspath(cfg)})

    def test_a_defaults_file_without_its_separator_is_said(self):
        import os
        import shutil
        import tempfile
        from bits.recipes.defaults import read_defaults
        cfg, said = tempfile.mkdtemp(), []
        self.addCleanup(shutil.rmtree, cfg, True)
        with open(os.path.join(cfg, "defaults-o2.sh"), "w") as fh:
            fh.write("package: defaults-o2\nversion: v1\n")           # no ---
        with self.assertRaises(SystemExit):
            read_defaults(cfg, ["o2"], said.append, "x86_64-el9")
        self.assertIn("no '---' front-matter terminator line", said[0])


class ShadowedDefaultsRepoTest(unittest.TestCase):
    """A recipe taken from an earlier repo while a defaults-providing repo later
    in the search order has its own version is reported."""

    def test_group_recipe_hidden_by_earlier_repo(self):
        import os
        import tempfile
        from bits.recipes.packages import shadowed_defaults_repo
        root = tempfile.mkdtemp()
        lcg, ship = os.path.join(root, "lcg.bits"), os.path.join(root, "ship.bits")
        for d in (lcg, ship):
            os.makedirs(d)
            open(os.path.join(d, "genie.sh"), "w").close()
        open(os.path.join(lcg, "root.sh"), "w").close()
        search = [os.path.join(root, "cfg"), lcg, ship]
        dirs = {ship: ["defaults-ship"]}
        self.assertEqual(shadowed_defaults_repo("genie", lcg, search, dirs), ship)
        self.assertIsNone(shadowed_defaults_repo("root", lcg, search, dirs))      # not in ship
        self.assertIsNone(shadowed_defaults_repo("genie", ship, search, dirs))    # ship won
        # ship first: nothing later hides anything
        self.assertIsNone(shadowed_defaults_repo("genie", ship, [search[0], ship, lcg], dirs))


class ReadDefaultsWithVariablesTest(unittest.TestCase):
  def _read(self, meta, flavours=None):
    with mock.patch.object(defaults, "read_defaults", return_value=(meta, "body")):
      return defaults.read_defaults_with_variables("/c", ["release"], print, "el9_x86-64", flavours)

  def test_variables_are_resolved_with_the_architecture_variables(self):
    meta, body = self._read({"variables": {"a": "1"}})
    self.assertEqual((dict(meta["variables"]), body),
                     ({"linux": "true", "x86_64": "true", "a": "1"}, "body"))

  def test_flavours_are_added_and_win(self):
    meta, _ = self._read({"variables": {"a": "1"}}, {"a": "2", "new": "3"})
    self.assertEqual((meta["variables"]["a"], meta["variables"]["new"]), ("2", "3"))

  def test_defaults_without_variables_still_get_the_architecture_ones(self):
    meta, _ = self._read({})
    self.assertEqual(dict(meta["variables"]), {"linux": "true", "x86_64": "true"})
