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


class TestResolveSchedulingOptions(unittest.TestCase):
  def test_both_are_on_unless_said_otherwise(self):
    for system, want in (({}, True), ({"build_unleash_final": False,
                                       "build_critical_path_schedule": "off"}, False),
                         ({"build_unleash_final": "yes",
                           "build_critical_path_schedule": "1"}, True)):
      args = Namespace(unleashFinal=None, criticalPathSchedule=None)
      build.resolve_scheduling_options(args, {"system": system})
      self.assertEqual((args.unleashFinal, args.criticalPathSchedule), (want, want), system)

  def test_the_command_line_wins(self):
    args = Namespace(unleashFinal=False, criticalPathSchedule=False)
    build.resolve_scheduling_options(args, {"system": {"build_unleash_final": True}})
    self.assertEqual((args.unleashFinal, args.criticalPathSchedule), (False, False))


class TestResolveReusePolicy(unittest.TestCase):
  def policy(self, system=None, suffix=None, **given):
    args = Namespace(**dict(dict(reusePolicy=None, writeStore="", symlinkPackagesFrom=None,
                                 symlinkPolicy="strict"), **given))
    build.resolve_reuse_policy(args, {"system": system or {}}, suffix)
    return args.reusePolicy

  def test_the_order_of_who_decides(self):
    self.assertEqual(self.policy(), "strict")
    self.assertEqual(self.policy({"reuse_policy": " Relaxed "}), "relaxed")
    self.assertEqual(self.policy({"reuse_policy": "relaxed"}, suffix="strict"), "strict")
    self.assertEqual(self.policy({"reuse_policy": "strict"}, reusePolicy="relaxed"), "relaxed")
    self.assertEqual(self.policy({"reuse_policy": "anything"}), "strict")

  def test_two_given_that_disagree_stop_the_build(self):
    with mock.patch("bits_helpers.log.error"), self.assertRaises(SystemExit):
      self.policy(suffix="strict", reusePolicy="relaxed")
    self.assertEqual(self.policy(suffix="relaxed", reusePolicy="relaxed"), "relaxed")

  def test_a_relaxed_policy_is_never_published(self):
    with mock.patch("bits_helpers.log.error"), self.assertRaises(SystemExit):
      self.policy(reusePolicy="relaxed", writeStore="b3://w")
    with mock.patch("bits_helpers.log.error"), self.assertRaises(SystemExit):
      self.policy(writeStore="b3://w", symlinkPackagesFrom="/x", symlinkPolicy="relaxed")
    self.assertEqual(self.policy(writeStore="b3://w", symlinkPolicy="relaxed"), "strict")


class TestResolveResourceOptions(unittest.TestCase):
  def resolve(self, system=None, **given):
    args = Namespace(**dict(dict(oversubscribe=None), **given))
    with mock.patch.object(build, "warning") as warned:
      build.resolve_resource_options(args, {"system": system or {}})
    return args, warned

  def test_oversubscription(self):
    self.assertEqual(self.resolve()[0].oversubscribe, 1.0)
    self.assertEqual(self.resolve({"build_oversubscribe": "1.5"})[0].oversubscribe, 1.5)
    self.assertEqual(self.resolve({"build_oversubscribe": "x"})[0].oversubscribe, 1.0)
    self.assertEqual(self.resolve({"build_oversubscribe": 3}, oversubscribe=2.0)[0].oversubscribe, 2.0)

  def test_memory_assumed_per_job(self):
    self.assertEqual(self.resolve()[0].memPerJobDefault, 2048)
    self.assertEqual(self.resolve({"mem_per_job_default": "1 GiB"})[0].memPerJobDefault, 1024)
    for off in (0, "off", "none", ""):
      self.assertEqual(self.resolve({"mem_per_job_default": off})[0].memPerJobDefault, 0, off)
    args, warned = self.resolve({"mem_per_job_default": "a lot"})
    self.assertEqual(args.memPerJobDefault, 2048)
    warned.assert_called_once()


class TestResolveStoreOptions(unittest.TestCase):
  def stores(self, system=None, **given):
    args = Namespace(**dict(dict(remoteStore="", writeStore="", remoteStoreExplicit=False,
                                 no_remote_store=False, normalisedStores=None), **given))
    build.resolve_store_options(args, {"system": system or {}})
    return args.remoteStore, args.writeStore

  def test_the_defaults_name_the_store_when_the_command_line_did_not(self):
    self.assertEqual(self.stores({"remote_store": "https://s/x"}), ("https://s/x", ""))
    self.assertEqual(self.stores({"remote_store": "b3://b::rw"}), ("b3://b", "b3://b"))
    self.assertEqual(self.stores({"remote_store": "b3://b::rw"}, writeStore="b3://mine"),
                     ("b3://b", "b3://mine"))

  def test_a_store_given_or_refused_on_the_command_line_stands(self):
    self.assertEqual(self.stores({"remote_store": "https://s/x"}, remoteStore="https://cli/y",
                                 remoteStoreExplicit=True), ("https://cli/y", ""))
    self.assertEqual(self.stores({"remote_store": "https://s/x"}, no_remote_store=True), ("", ""))

  def test_a_write_store_alone_is_read_too(self):
    self.assertEqual(self.stores(writeStore="b3://w"), ("b3://w", "b3://w"))


class TestResolveRunOptions(unittest.TestCase):
  def resolve(self, system=None, **given):
    args = Namespace(**dict(dict(sandbox="off", docker=False, dryRun=True, runTests=None,
                                 sandboxNetwork=None), **given))
    build.resolve_run_options(args, {"system": system or {}})
    return args

  def test_tests_and_network_from_the_defaults(self):
    args = self.resolve()
    self.assertEqual((args.runTests, args.sandboxNetwork, args.fetchCache), (False, "on", ""))
    args = self.resolve({"run_tests": "yes", "sandbox_network": False})   # YAML's bare off
    self.assertEqual((args.runTests, args.sandboxNetwork), (True, "off"))
    args = self.resolve({"run_tests": "yes", "sandbox_network": "off"}, runTests=False,
                        sandboxNetwork="on")
    self.assertEqual((args.runTests, args.sandboxNetwork), (False, "on"))

  def test_each_run_has_its_own_test_id(self):
    self.assertRegex(self.resolve().testRunId, r"^\d+-\d+$")

  def test_a_sandbox_that_cannot_run_stops_a_real_build(self):
    with mock.patch("bits_helpers.sandbox.refusal_at_start", return_value="no"), \
         mock.patch("bits_helpers.log.error"), self.assertRaises(SystemExit):
      self.resolve(dryRun=False)
    with mock.patch("bits_helpers.sandbox.refusal_at_start", return_value="no"):
      self.resolve(dryRun=True)               # a dry run is not stopped


class TestResolvePublishTemplates(unittest.TestCase):
  def templates(self, meta, branch):
    args = Namespace(day=None)
    with mock.patch.dict("os.environ", {"BITS_CVMFS_PREFIX": ""}):
      build.resolve_publish_templates(args, meta, branch)
    return args.cvmfsTemplates

  def test_defaults_without_a_cvmfs_layout_have_none(self):
    self.assertIsNone(self.templates({}, "main"))

  def test_the_release_is_the_recipes_branch_and_empty_on_the_main_line(self):
    meta = {"system": {"prefix": "/cvmfs/sw.example.org/x"}}
    self.assertEqual(self.templates(meta, "LCG_108")["release"], "LCG_108")
    self.assertEqual(self.templates(meta, "main")["release"], "")
    self.assertEqual(self.templates(meta, "main")["prefix"], "/cvmfs/sw.example.org/x")


if __name__ == "__main__":
  unittest.main()
