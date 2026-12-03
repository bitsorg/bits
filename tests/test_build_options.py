# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The functions that settle a build's options before anything is built."""

import unittest
from argparse import Namespace
from unittest import mock

from bits_helpers import build


def options(**given):
  base = dict(trustManifest=None, requireSignedReuse=None, trustGroups=None, remoteStore="",
              s3Endpoint=None, workDir="/w", architecture="a", architecture_own_hash="a")
  return Namespace(**dict(base, **given))


class TestSystemOption(unittest.TestCase):
  def test_the_system_section_wins_over_the_top_level(self):
    meta = {"system": {"k": "s"}, "k": "top", "only_top": 1}
    self.assertEqual(build.system_option(meta, "k", "d"), "s")
    self.assertEqual(build.system_option(meta, "only_top", "d"), 1)
    self.assertEqual(build.system_option(meta, "absent", "d"), "d")
    self.assertEqual(build.system_option({"system": None, "k": "top"}, "k", "d"), "top")

  def test_truthy(self):
    for yes in ("1", "true", "Yes", " ON ", True, 1):
      self.assertTrue(build.truthy(yes), yes)
    for no in (None, "", "0", "false", "off", False, 0, "2"):
      self.assertFalse(build.truthy(no), no)


class TestResolveTrustOptions(unittest.TestCase):
  def resolve(self, args, system=None, srcs=((), ())):
    with mock.patch.object(build, "stores_trust_manifest_srcs",
                           return_value=(list(srcs[0]), set(srcs[1]))) as asked, \
         mock.patch.object(build, "warning") as warned, mock.patch.object(build, "banner"):
      build.resolve_trust_options(args, {"system": system or {}})
    return asked, warned

  def test_signed_reuse_is_on_unless_said_otherwise(self):
    args = options()
    self.resolve(args)
    self.assertIs(args.requireSignedReuse, True)
    args = options()
    self.resolve(args, {"require_signed_reuse": "false"})
    self.assertIs(args.requireSignedReuse, False)

  def test_the_command_line_wins_over_the_defaults(self):
    args = options(requireSignedReuse=False, trustManifest="/cli.json", trustGroups="cli")
    self.resolve(args, {"require_signed_reuse": True, "trust_manifest": "/sys.json",
                        "trust_groups": "sys"})
    self.assertEqual((args.requireSignedReuse, args.trustManifest, args.trustGroups),
                     (False, "/cli.json", "cli"))

  def test_the_defaults_fill_what_the_command_line_left_open(self):
    args = options()
    asked, _ = self.resolve(args, {"trust_manifest": " /sys.json ", "trust_groups": " g1,g2 "})
    self.assertEqual((args.trustManifest, args.trustGroups), ("/sys.json", "g1,g2"))
    asked.assert_not_called()                      # a manifest is named: the store is not asked

  def test_switching_it_off_with_a_read_store_is_said(self):
    _, warned = self.resolve(options(requireSignedReuse=False, remoteStore="https://s/x"))
    self.assertIn("SIGNED REUSE IS DISABLED", warned.call_args[0][0])
    _, warned = self.resolve(options(requireSignedReuse=False))
    warned.assert_not_called()

  def test_with_no_manifest_named_the_read_stores_are_used(self):
    args = options(remoteStore="https://s/x")
    asked, _ = self.resolve(args, {"trust_manifest_prefix": "P/m"},
                            srcs=(["https://s/x/P/m-a.json", "https://s/x/P/m-shared.json"],
                                  ["https://s/x/P/m-shared.json"]))
    self.assertEqual(asked.call_args[0][:2], ("https://s/x", "P/m"))
    self.assertEqual(args.trustManifest, "https://s/x/P/m-a.json,https://s/x/P/m-shared.json")
    self.assertEqual(args._guessedTrustManifests, {"https://s/x/P/m-shared.json"})
    self.assertIs(args._trustFromStore, True)
    args = options(requireSignedReuse=False, remoteStore="https://s/x")
    asked, _ = self.resolve(args)                  # off: nothing is looked for
    asked.assert_not_called()
    self.assertIsNone(args.trustManifest)


if __name__ == "__main__":
  unittest.main()
