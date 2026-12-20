# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The steps of a build that bits_build calls: settling the options, and the end."""

import os
import shutil
import tempfile
import unittest
from argparse import Namespace
from unittest import mock

from bits.build import run as build, checksums as build_checksums, options as build_options
from bits.errors import BitsError


def options(**given):
  base = dict(trustManifest=None, requireSignedReuse=None, trustGroups=None, remote_store="",
              s3Endpoint=None, workDir="/w", architecture="a", architecture_own_hash="a")
  return Namespace(**dict(base, **given))


class TestSystemOption(unittest.TestCase):
  def test_the_system_section_wins_over_the_top_level(self):
    meta = {"system": {"k": "s"}, "k": "top", "only_top": 1}
    self.assertEqual(build_options.system_option(meta, "k", "d"), "s")
    self.assertEqual(build_options.system_option(meta, "only_top", "d"), 1)
    self.assertEqual(build_options.system_option(meta, "absent", "d"), "d")
    self.assertEqual(build_options.system_option({"system": None, "k": "top"}, "k", "d"), "top")

  def test_truthy(self):
    for yes in ("1", "true", "Yes", " ON ", True, 1):
      self.assertTrue(build_options.truthy(yes), yes)
    for no in (None, "", "0", "false", "off", False, 0, "2"):
      self.assertFalse(build_options.truthy(no), no)


class TestResolveTrustOptions(unittest.TestCase):
  def resolve(self, args, system=None, srcs=((), ())):
    with mock.patch.object(build_options, "stores_trust_manifest_srcs",
                           return_value=(list(srcs[0]), set(srcs[1]))) as asked, \
         mock.patch.object(build_options, "warning") as warned, mock.patch.object(build_options, "banner"):
      build_options.resolve_trust_options(args, {"system": system or {}})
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
    _, warned = self.resolve(options(requireSignedReuse=False, remote_store="https://s/x"))
    self.assertIn("SIGNED REUSE IS DISABLED", warned.call_args[0][0])
    _, warned = self.resolve(options(requireSignedReuse=False))
    warned.assert_not_called()

  def test_with_no_manifest_named_the_read_stores_are_used(self):
    args = options(remote_store="https://s/x")
    asked, _ = self.resolve(args, {"trust_manifest_prefix": "P/m"},
                            srcs=(["https://s/x/P/m-a.json", "https://s/x/P/m-shared.json"],
                                  ["https://s/x/P/m-shared.json"]))
    self.assertEqual(asked.call_args[0][:2], ("https://s/x", "P/m"))
    self.assertEqual(args.trustManifest, "https://s/x/P/m-a.json,https://s/x/P/m-shared.json")
    self.assertEqual(args._guessedTrustManifests, {"https://s/x/P/m-shared.json"})
    self.assertIs(args._trustFromStore, True)
    args = options(requireSignedReuse=False, remote_store="https://s/x")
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
      build_options.resolve_scheduling_options(args, {"system": system})
      self.assertEqual((args.unleashFinal, args.criticalPathSchedule), (want, want), system)

  def test_the_command_line_wins(self):
    args = Namespace(unleashFinal=False, criticalPathSchedule=False)
    build_options.resolve_scheduling_options(args, {"system": {"build_unleash_final": True}})
    self.assertEqual((args.unleashFinal, args.criticalPathSchedule), (False, False))


class TestResolveReusePolicy(unittest.TestCase):
  def policy(self, system=None, suffix=None, **given):
    args = Namespace(**dict(dict(reusePolicy=None, write_store="", symlinkPackagesFrom=None,
                                 symlinkPolicy="strict"), **given))
    build_options.resolve_reuse_policy(args, {"system": system or {}}, suffix)
    return args.reusePolicy

  def test_the_order_of_who_decides(self):
    self.assertEqual(self.policy(), "strict")
    self.assertEqual(self.policy({"reuse_policy": " Relaxed "}), "relaxed")
    self.assertEqual(self.policy({"reuse_policy": "relaxed"}, suffix="strict"), "strict")
    self.assertEqual(self.policy({"reuse_policy": "strict"}, reusePolicy="relaxed"), "relaxed")
    self.assertEqual(self.policy({"reuse_policy": "anything"}), "strict")

  def test_two_given_that_disagree_stop_the_build(self):
    with mock.patch("bits.log.error"), self.assertRaises(SystemExit):
      self.policy(suffix="strict", reusePolicy="relaxed")
    self.assertEqual(self.policy(suffix="relaxed", reusePolicy="relaxed"), "relaxed")

  def test_a_relaxed_policy_is_never_published(self):
    with mock.patch("bits.log.error"), self.assertRaises(SystemExit):
      self.policy(reusePolicy="relaxed", write_store="b3://w")
    with mock.patch("bits.log.error"), self.assertRaises(SystemExit):
      self.policy(write_store="b3://w", symlinkPackagesFrom="/x", symlinkPolicy="relaxed")
    self.assertEqual(self.policy(write_store="b3://w", symlinkPolicy="relaxed"), "strict")


class TestResolveResourceOptions(unittest.TestCase):
  def resolve(self, system=None, **given):
    args = Namespace(**dict(dict(oversubscribe=None), **given))
    with mock.patch.object(build_options, "warning") as warned:
      build_options.resolve_resource_options(args, {"system": system or {}})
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
    args = Namespace(**dict(dict(remote_store="", write_store="", remoteStoreExplicit=False,
                                 no_remote_store=False, normalisedStores=None), **given))
    build_options.resolve_store_options(args, {"system": system or {}})
    return args.remote_store, args.write_store

  def test_the_defaults_name_the_store_when_the_command_line_did_not(self):
    self.assertEqual(self.stores({"remote_store": "https://s/x"}), ("https://s/x", ""))
    self.assertEqual(self.stores({"remote_store": "b3://b::rw"}), ("b3://b", "b3://b"))
    self.assertEqual(self.stores({"remote_store": "b3://b::rw"}, write_store="b3://mine"),
                     ("b3://b", "b3://mine"))

  def test_a_store_given_or_refused_on_the_command_line_stands(self):
    self.assertEqual(self.stores({"remote_store": "https://s/x"}, remote_store="https://cli/y",
                                 remoteStoreExplicit=True), ("https://cli/y", ""))
    self.assertEqual(self.stores({"remote_store": "https://s/x"}, no_remote_store=True), ("", ""))

  def test_a_write_store_alone_is_read_too(self):
    self.assertEqual(self.stores(write_store="b3://w"), ("b3://w", "b3://w"))


class TestResolveRunOptions(unittest.TestCase):
  def resolve(self, system=None, **given):
    args = Namespace(**dict(dict(sandbox="off", docker=False, dryRun=True, runTests=None,
                                 sandboxNetwork=None), **given))
    build_options.resolve_run_options(args, {"system": system or {}})
    return args

  def test_tests_and_network_from_the_defaults(self):
    args = self.resolve()
    self.assertEqual((args.runTests, args.sandboxNetwork, args.fetchCache), (False, "on", ""))
    args = self.resolve({"run_tests": "yes", "sandbox_network": False})   # YAML's bare off
    self.assertEqual((args.runTests, args.sandboxNetwork), (True, "off"))
    args = self.resolve({"run_tests": "yes", "sandbox_network": "off"}, runTests=False,
                        sandboxNetwork="on")
    self.assertEqual((args.runTests, args.sandboxNetwork), (False, "on"))

  def test_retest_runs_the_tests(self):
    self.assertIs(self.resolve({"run_tests": "no"}, retest=True).runTests, True)

  def test_test_packages_turn_tests_on_for_only_those(self):
    args = self.resolve({"run_tests": "no"}, testPackages=" Gaudi, DaVinci ,")
    self.assertEqual((args.runTests, args.testPackages), (True, frozenset({"Gaudi", "DaVinci"})))
    args = self.resolve({"run_tests": "no"}, testPackages=" , ")   # names none: as not given
    self.assertEqual((args.runTests, args.testPackages), (False, None))
    self.assertIsNone(self.resolve().testPackages)
    args = self.resolve(testPackages="Gaudi")
    build_options.resolve_run_options(args, {"system": {}})       # resolved twice: the same
    self.assertEqual(args.testPackages, frozenset({"Gaudi"}))

  def test_each_run_has_its_own_test_id(self):
    self.assertRegex(self.resolve().testRunId, r"^\d+-\d+$")

  def test_a_sandbox_that_cannot_run_stops_a_real_build(self):
    with mock.patch("bits.build.sandbox.refusal_at_start", return_value="no"), \
         mock.patch("bits.log.error"), self.assertRaises(SystemExit):
      self.resolve(dryRun=False)
    with mock.patch("bits.build.sandbox.refusal_at_start", return_value="no"):
      self.resolve(dryRun=True)               # a dry run is not stopped


class TestResolvePublishTemplates(unittest.TestCase):
  def templates(self, meta, branch):
    args = Namespace(day=None)
    with mock.patch.dict("os.environ", {"BITS_CVMFS_PREFIX": ""}):
      build_options.resolve_publish_templates(args, meta, branch)
    return args.cvmfsTemplates

  def test_defaults_without_a_cvmfs_layout_have_none(self):
    self.assertIsNone(self.templates({}, "main"))

  def test_the_release_is_the_recipes_branch_and_empty_on_the_main_line(self):
    meta = {"system": {"prefix": "/cvmfs/sw.example.org/x"}}
    self.assertEqual(self.templates(meta, "LCG_108")["release"], "LCG_108")
    self.assertEqual(self.templates(meta, "main")["release"], "")
    self.assertEqual(self.templates(meta, "main")["prefix"], "/cvmfs/sw.example.org/x")

  def test_a_nightly_path_is_baked_and_needs_a_release(self):
    meta = {"system": {"prefix": "/cvmfs/r/x", "day": "Mon", "variables": {},
                       "cvmfs_packages_template": "{prefix}/{arch}/Packages/{pkg}/{tag}",
                       "nightly": {"packages": ["ROOT"],
                                   "path": "{prefix}/{arch}/Packages/{pkg}/{version}-{release}-{day}"}}}
    tm = self.templates(meta, "dev")
    self.assertEqual(tm["nightly_path"], "{prefix}/{arch}/Packages/{pkg}/{version}-dev-Mon")
    self.assertEqual(tm["packages"], "{prefix}/{arch}/Packages/{pkg}/{tag}")
    with mock.patch("bits.log.error"), self.assertRaises(SystemExit):
      self.templates(meta, "main")      # master--Mon


class TestResolveReuseSource(unittest.TestCase):
  LAYOUT = {"module_path": "/cvmfs/r/Modules/modulefiles", "install_path": "/cvmfs/r/Packages"}

  def resolve(self, layout=None, env=None, **given):
    args = Namespace(**dict(dict(reuseFrom=None, reusePolicy=None, architecture="a"), **given))
    with mock.patch.dict("os.environ", {"BITS_REUSE_FROM": env or "", "BITS_CVMFS_PREFIX": ""}), \
         mock.patch.object(build_options, "warning") as warned, mock.patch("bits.log.error"), \
         mock.patch("os.path.isdir", return_value=True):
      policy = build_options.resolve_reuse_source(args, {}, layout, "a", "main")
    return args.reuseFrom, policy, warned

  def test_nothing_given_reuses_nothing(self):
    self.assertEqual(self.resolve()[:2], (None, None))

  def test_cvmfs_is_the_modules_path_of_the_layout(self):
    self.assertEqual(self.resolve(self.LAYOUT, reuseFrom="cvmfs")[:2],
                     ("/cvmfs/r/Modules/modulefiles", None))
    self.assertEqual(self.resolve(self.LAYOUT, reuseFrom="cvmfs::relaxed")[:2],
                     ("/cvmfs/r/Modules/modulefiles", "relaxed"))
    self.assertEqual(self.resolve(reuseFrom="/abs/modules::strict")[:2], ("/abs/modules", "strict"))

  def test_given_but_not_usable_stops_the_build(self):
    for bad in ("cvmfs", "relative/path"):       # no layout; not absolute
      with self.assertRaises(SystemExit):
        self.resolve(reuseFrom=bad)

  def test_the_environment_default_gives_way(self):
    self.assertEqual(self.resolve(self.LAYOUT, env="cvmfs::relaxed")[:2],
                     ("/cvmfs/r/Modules/modulefiles", "relaxed"))
    # an explicit --reuse-policy wins over the suffix of the default
    self.assertEqual(self.resolve(self.LAYOUT, env="cvmfs::relaxed", reusePolicy="strict")[:2],
                     ("/cvmfs/r/Modules/modulefiles", None))
    # recipes without a CVMFS layout: the default is skipped, with a warning
    got = self.resolve(env="cvmfs::relaxed")
    self.assertEqual(got[:2], (None, None))
    got[2].assert_called_once()
    # an empty --reuse-from turns the default off
    self.assertEqual(self.resolve(self.LAYOUT, env="cvmfs", reuseFrom="")[:2], (None, None))

  def test_the_environment_default_to_a_missing_tree_is_skipped(self):
    args = Namespace(reuseFrom=None, reusePolicy=None, architecture="a")
    with mock.patch.dict("os.environ", {"BITS_REUSE_FROM": "/not/there::relaxed"}), \
         mock.patch.object(build_options, "warning") as warned:
      policy = build_options.resolve_reuse_source(args, {}, None, "a", "main")
    self.assertEqual((args.reuseFrom, policy), (None, None))
    warned.assert_called_once()


class TestImportReuseOverlay(unittest.TestCase):
  def run_import(self, result=None, layout=None, **given):
    args = Namespace(**dict(dict(reuseFrom=None, symlinkPackagesFrom=None, architecture="a"),
                            **given))
    with mock.patch("bits.cvmfs.importer.import_trusted_release",
                    return_value=result or {}) as imported, \
         mock.patch.object(build, "warning") as warned, mock.patch.object(build, "info"), \
         mock.patch("bits.log.error"):
      build.import_reuse_overlay(args, layout, "/w")
    return args, imported, warned

  def test_nothing_to_reuse_imports_nothing(self):
    args, imported, _ = self.run_import()
    imported.assert_not_called()
    self.assertEqual((args.reuseOverlay, args.reuseBuildId, args.reuseCvmfsBase), (None,) * 3)

  def test_a_closed_release_becomes_the_overlay(self):
    result = {"build_id": "b1", "overlay_path": "/w/MODULES/b1", "written": ["x/1"]}
    args, imported, _ = self.run_import(result, {"install_path": "/cvmfs/r/Packages"},
                                        reuseFrom="/cvmfs/r/Modules/modulefiles")
    self.assertEqual(imported.call_args[0], ("/cvmfs/r/Modules/modulefiles", "/cvmfs/r/Packages",
                                             "a", "/w/MODULES"))
    self.assertEqual((args.reuseOverlay, args.reuseBuildId, args.reuseCvmfsBase),
                     ("/w/MODULES/b1", "b1", "/cvmfs/r/Packages"))

  def test_without_a_layout_the_packages_root_follows_the_modules_path(self):
    _, imported, _ = self.run_import({"build_id": None, "dangling": ["y"]},
                                     reuseFrom="/d/Modules/modulefiles")
    self.assertEqual(imported.call_args[0][1], "/d/Packages")
    with self.assertRaises(SystemExit):           # no layout and no such path: no root
      self.run_import(reuseFrom="/d/elsewhere")

  def test_a_release_that_is_not_closed_is_not_used(self):
    args, _, warned = self.run_import({"build_id": None, "dangling": ["y/2"]},
                                      {"install_path": "/p"}, reuseFrom="/m")
    self.assertEqual((args.reuseOverlay, args.reuseBuildId, args.reuseCvmfsBase), (None,) * 3)
    warned.assert_called_once()

  def test_symlink_packages_from_must_be_a_directory(self):
    with self.assertRaises(SystemExit):
      self.run_import(symlinkPackagesFrom="/not/there")


class TestOpenStores(unittest.TestCase):
  def open(self, down, left, **given):
    from bits.store.sync import NoRemoteSync
    args = Namespace(**dict(dict(remote_store="https://s/x", write_store="", architecture="a",
                                 workDir="/w", trustManifest="https://s/x/m.json"), **given))
    helper = object()
    kept = NoRemoteSync() if left is None else helper
    with mock.patch.object(build, "remote_from_url", return_value=helper) as made, \
         mock.patch("bits.store.sync.drop_unreachable", return_value=(kept, down)), \
         mock.patch.object(build, "warning") as warned:
      got = build.open_stores(args)
    self.assertEqual(made.call_args[0][:4], ("https://s/x", "", "a", "/w"))
    return args, got is helper, warned

  def test_stores_that_answer_are_used_as_they_are(self):
    args, same, warned = self.open([], "all")
    self.assertTrue(same)
    warned.assert_not_called()
    self.assertEqual(args.remote_store, "https://s/x")

  def test_one_store_down_is_said_and_the_rest_used(self):
    args, _, warned = self.open([("https://s/y", "timed out")], "some")
    warned.assert_called_once()
    self.assertEqual((args.remote_store, args.trustManifest), ("https://s/x", "https://s/x/m.json"))

  def test_with_every_store_down_the_build_goes_on_without(self):
    args, same, _ = self.open([("https://s/x", "timed out")], None, _trustFromStore=True)
    self.assertFalse(same)
    self.assertEqual((args.remote_store, args.trustManifest), ("", None))
    # a trust manifest the user named is not from that store: it stays
    args, _, _ = self.open([("https://s/x", "timed out")], None)
    self.assertEqual((args.remote_store, args.trustManifest), ("", "https://s/x/m.json"))


class TestRunChecksumPhase(unittest.TestCase):
  def run_phase(self, mode, write, specs):
    with mock.patch.object(build_checksums, "checksum_enforcement_mode", return_value=mode), \
         mock.patch.object(build_checksums, "write_checksums_enabled", return_value=write), \
         mock.patch.object(build_checksums, "_run_post_build_checksum_phase") as phase:
      build_checksums.run_checksum_phase(Namespace(), {}, specs, "/w", "arch")
    return phase

  def test_it_runs_only_when_asked_and_with_something_to_do(self):
    self.run_phase("warn", False, [{"package": "a"}]).assert_not_called()
    self.run_phase("print", True, []).assert_not_called()
    phase = self.run_phase("print", False, [{"package": "a"}])
    self.assertEqual(phase.call_args, mock.call([{"package": "a"}], "/w", do_print=True,
                                                do_write=False, architecture="arch"))
    phase = self.run_phase("off", True, [{"package": "a"}])
    self.assertEqual(phase.call_args[1]["do_write"], True)


class TestReportBuildDone(unittest.TestCase):
  SPEC = {"package": "ROOT", "version": "v6", "revision": "1", "is_devel_pkg": False}

  def said(self, specs=None, untracked=(), raw="a", **given):
    args = Namespace(**dict(dict(onlyDeps=False, workDir="/w", architecture="a", docker=False,
                                 defaults=["release", "gcc15"]), **given))
    with mock.patch.object(build, "banner") as banner:
      build.report_build_done(args, specs if specs is not None else {"ROOT": self.SPEC},
                              "ROOT", "fam", raw, "/w", list(untracked))
    return [c[0][0] % c[0][1:] if len(c[0]) > 1 else c[0][0] for c in banner.call_args_list]

  def test_where_it_is_and_how_to_enter_it(self):
    (text,) = self.said()
    self.assertIn("Build of ROOT successfully completed", text)
    self.assertIn("/w/a/ROOT/v6-1", text)
    self.assertIn("bits enter ROOT/v6-1", text)
    self.assertIn("ROOT/latest-fam", text)

  def test_a_qualified_architecture_is_passed_to_enter(self):
    (text,) = self.said(architecture="a-gcc15", raw="a")
    self.assertIn("bits -a a-gcc15 enter ROOT/v6-1", text)
    self.assertIn("bits use --architecture a --defaults gcc15", text)

  def test_a_container_build_says_to_enter_in_a_container(self):
    self.assertIn("Built with --docker", self.said(docker=True)[0])
    self.assertNotIn("Built with --docker", self.said()[0])

  def test_only_dependencies(self):
    (text,) = self.said(onlyDeps=True)
    self.assertIn("Successfully built dependencies for package ROOT", text)

  def test_development_packages_and_untracked_files_are_named(self):
    specs = {"ROOT": dict(self.SPEC, is_devel_pkg=True)}
    texts = self.said(specs, untracked=["/src/ROOT"], develPrefix="dev")
    self.assertEqual(len(texts), 3)
    self.assertIn("/w/BUILD/ROOT-latest-dev/ROOT", texts[1])
    self.assertIn("/src/ROOT", texts[2])


class TestFinishManifest(unittest.TestCase):
  def finish(self, mon_on=True, **given):
    manifest = mock.Mock(path="/w/MANIFESTS/m.json")
    args = Namespace(**dict(dict(manifest=manifest, signManifest=None, _reusedHashes=set()),
                            **given))
    cfg = mock.Mock(reuse_beacon=None, monitor_instance=None)
    with mock.patch.object(build, "_report_reuse") as reported, \
         mock.patch.object(build, "banner"), \
         mock.patch("bits.trust.signatures.sign_manifest", return_value="/w/m.sig") as signed, \
         mock.patch("bits.monitoring.beacon.send_reuse_beacon") as beacon, \
         mock.patch("bits.provenance.compute_build_id", return_value="bid"), \
         mock.patch.dict("os.environ", {"BITS_REUSE_BEACON": given.get("_beacon", "")}):
      build.finish_manifest(args, cfg, {}, {}, "ROOT", "https://metrics", mon_on)
    return manifest, reported, signed, beacon

  def test_the_manifest_is_completed_and_the_reuse_reported(self):
    manifest, reported, signed, beacon = self.finish()
    manifest.complete.assert_called_once()
    self.assertEqual(reported.call_args[0][1:3], ("ROOT", "https://metrics"))
    signed.assert_not_called()
    beacon.assert_not_called()

  def test_metrics_go_out_only_with_monitoring_on(self):
    self.assertIsNone(self.finish(mon_on=False)[1].call_args[0][2])

  def test_it_is_signed_when_asked(self):
    self.assertEqual(self.finish(signManifest="/key")[2].call_args[0], ("/w/MANIFESTS/m.json", "/key"))

  def test_without_a_manifest_nothing_is_completed(self):
    _, reported, _, _ = self.finish(manifest=None)
    reported.assert_not_called()

  def test_the_beacon_is_sent_when_there_is_one_and_something_was_reused(self):
    beacon = self.finish(_reusedHashes={"h2", "h1"}, _beacon="https://beacon")[3]
    self.assertEqual(beacon.call_args[0], ("https://beacon", "bid", ["h1", "h2"]))
    self.finish(_reusedHashes=set(), _beacon="https://beacon")[3].assert_not_called()


class TestLocateRecipes(unittest.TestCase):
  def setUp(self):
    self.dir = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.dir, True)

  def branch(self, answer):
    with mock.patch.object(build, "git", return_value=answer):
      return build.locate_recipes(Namespace(configDir=self.dir), "/w")

  def test_the_branch_and_its_stream(self):
    self.assertEqual(self.branch((0, "refs/heads/LCG_108-patches")), ("LCG_108-patches", "LCG_108"))
    self.assertEqual(self.branch((0, "refs/heads/main")), ("main", ""))

  def test_no_branch_is_not_gits_error_text(self):
    self.assertEqual(self.branch((1, "fatal: ref HEAD is not a symbolic ref")), ("", ""))

  def test_without_recipes_the_build_stops(self):
    args = Namespace(configDir=os.path.join(self.dir, "absent"))
    with mock.patch("bits.recipes.repo_provider.bootstrap_default_config", return_value=None), \
         mock.patch("bits.recipes.repo_provider.cwd_is_recipe_dir", return_value=False), \
         mock.patch("bits.log.error"), self.assertRaises(SystemExit):
      build.locate_recipes(args, "/w")

  def test_recipes_fetched_for_the_community_are_used(self):
    args = Namespace(configDir=os.path.join(self.dir, "absent"))
    with mock.patch("bits.recipes.repo_provider.bootstrap_default_config", return_value=self.dir), \
         mock.patch("bits.recipes.repo_provider.cwd_is_recipe_dir", return_value=False), \
         mock.patch.object(build, "git", return_value=(0, "refs/heads/main")):
      build.locate_recipes(args, "/w")
    self.assertEqual(args.configDir, self.dir)


class TestResolveArchitecture(unittest.TestCase):
  def test_the_architecture_as_given_is_returned(self):
    args = Namespace(architecture="x86_64-el9", defaults=["release"])
    with mock.patch.object(build, "compute_combined_arch", return_value="x86_64-el9-gcc15-opt"), \
         mock.patch.object(build, "compute_own_hash_arch", return_value="x86_64-el9-gcc15"):
      raw = build.resolve_architecture(args, {})
    self.assertEqual((raw, args.architecture, args.architecture_own_hash),
                     ("x86_64-el9", "x86_64-el9-gcc15-opt", "x86_64-el9-gcc15"))

  def test_plain_defaults_leave_it_as_it_is(self):
    args = Namespace(architecture="x86_64-el9", defaults=["release"])
    self.assertEqual(build.resolve_architecture(args, {}), "x86_64-el9")
    self.assertEqual((args.architecture, args.architecture_own_hash), ("x86_64-el9",) * 2)

  def test_an_architecture_that_cannot_be_a_directory_name_stops_the_build(self):
    with mock.patch("bits.log.error"), self.assertRaises(SystemExit):
      build.resolve_architecture(Namespace(architecture="../x", defaults=["release"]), {})


class TestIdentifyRecipes(unittest.TestCase):
  def setUp(self):
    self.dir = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.dir, True)

  def identify(self, scm, sl_on_path=None):
    args = Namespace(configDir=self.dir, architecture="a", jobs=1)
    with mock.patch.object(build, "Git", return_value=scm), \
         mock.patch.object(build, "Sapling", return_value=mock.Mock(
             **{"checked_out_commit_name.return_value": "sapling-commit"})), \
         mock.patch.object(build, "install_wrapper_script") as wrapper, \
         mock.patch("shutil.which", return_value=sl_on_path), \
         mock.patch.dict("os.environ", {}, clear=False), mock.patch("bits.log.error"):
      sapling = build.identify_recipes(args, "/w")
      return sapling, os.environ["BITS_DIST_HASH"], wrapper

  def test_the_commit_is_recorded_and_the_git_wrapper_installed(self):
    git = mock.Mock(**{"checked_out_commit_name.return_value": "0123abc"})
    sapling, commit, wrapper = self.identify(git)
    self.assertEqual((sapling, commit), (False, "0123abc"))
    wrapper.assert_called_once_with("git", "/w")

  def test_a_sapling_checkout_is_read_with_sapling_when_it_is_installed(self):
    os.mkdir(os.path.join(self.dir, ".sl"))
    git = mock.Mock(**{"checked_out_commit_name.return_value": "git-commit"})
    self.assertEqual(self.identify(git, "/usr/bin/sl")[:2], (True, "sapling-commit"))
    self.assertEqual(self.identify(git)[:2], (True, "git-commit"))     # sl not installed

  def test_a_directory_that_is_no_checkout_stops_the_build(self):
    git = mock.Mock(**{"checked_out_commit_name.side_effect": build.SCMError("no repository")})
    with self.assertRaises(SystemExit):
      self.identify(git)


class TestPrepareEnvironment(unittest.TestCase):
  def env(self, brewfile=False, **given):
    args = Namespace(**dict(dict(docker=False, configDir="/recipes", environment=[], dryRun=False,
                                 architecture="x86_64-el9"), **given))
    cfg = mock.Mock(brew=given.get("_brew", False))
    with mock.patch("subprocess.call", return_value=0) as bundle, \
         mock.patch("os.path.isfile", return_value=brewfile), mock.patch.object(build, "info"):
      return build.prepare_environment(args, cfg, "/w"), bundle

  def test_the_recipes_directory_and_what_the_user_adds(self):
    self.assertEqual(self.env()[0], {"BITS_CONFIG_DIR": "/recipes"})
    self.assertEqual(self.env(docker=True, environment=["A=1", "B=x=y"])[0],
                     {"BITS_CONFIG_DIR": "/pkgdist.bits", "A": "1", "B": "x=y"})

  def test_brew_is_switched_on_for_the_checks(self):
    env, bundle = self.env(_brew=True)
    self.assertEqual(env["BITS_BREW"], "1")
    bundle.assert_not_called()                     # not macOS

  def test_a_kept_brewfile_is_installed_first_on_macos(self):
    _, bundle = self.env(True, _brew=True, architecture="osx_arm64")
    self.assertEqual(bundle.call_args[0][0][:3], ["brew", "bundle", "--file"])
    self.env(True, _brew=True, architecture="osx_arm64", dryRun=True)[1].assert_not_called()
    self.env(False, _brew=True, architecture="osx_arm64")[1].assert_not_called()


class TestStartManifest(unittest.TestCase):
  def test_it_is_started_with_the_providers_and_flushed_at_exit(self):
    args = Namespace(architecture="a", defaults=["release"], configDir="/recipes",
                     cvmfsTemplates={"prefix": "/cvmfs/x"})
    with mock.patch("bits.manifest.BuildManifest") as made, \
         mock.patch("atexit.register") as at_exit, \
         mock.patch.dict("os.environ", {"BITS_DIST_HASH": "abc"}):
      build.start_manifest(args, ["zlib", "ROOT"], ["/p1"], "/w")
    self.assertIs(args.manifest, made.return_value)
    told = made.call_args[1]
    self.assertEqual((told["work_dir"], told["target"], told["config_commit"], told["architecture"],
                      told["cvmfs_templates"]),
                     ("/w", "ROOT", "abc", "a", {"prefix": "/cvmfs/x"}))
    args.manifest.add_providers.assert_called_once_with(["/p1"])
    at_exit.assert_called_once_with(build._flush_manifest, args.manifest)

  def test_a_dry_run_leaves_the_manifests_as_they_are(self):
    # NEGATIVE CONTROL: started under --dry-run, MANIFESTS/ gets an empty manifest that
    # stays "in_progress", and bits-manifest-latest.json is moved to it.
    import os
    import tempfile
    with tempfile.TemporaryDirectory() as work:
      args = Namespace(architecture="a", defaults=["release"], configDir="/recipes",
                       cvmfsTemplates=None, dryRun=True)
      build.start_manifest(args, ["ROOT"], {}, work)
      self.assertEqual(os.listdir(work), [])
      self.assertFalse(hasattr(args, "manifest"))


class TestAnnounceBuild(unittest.TestCase):
  def said(self, meta=None, **given):
    args = Namespace(**dict(dict(docker=False, dockerImage=None, configDir="/recipes"), **given))
    with mock.patch.object(build, "banner") as banner, \
         mock.patch.dict("os.environ", {"BITS_DIST_HASH": "0123456789abcdef", "BITS_PATH": "/p"}):
      build.announce_build(args, meta or {})
    return "\n".join(c[0][0] % c[0][1:] for c in banner.call_args_list)

  def test_host_release_tool_and_recipes(self):
    text = self.said()
    for part in ("Build host: ", "Release: <not set>", "bits build tool: ", "(dist@0123456789)",
                 "Configured directory:\n/recipes", "following order \n/p"):
      self.assertIn(part, text)
    self.assertNotIn("Building in container", text)

  def test_the_release_and_the_container_are_named(self):
    text = self.said({"variables": {"release": "LCG_108"}}, docker=True, dockerImage="img:1")
    self.assertIn("Release: LCG_108", text)
    self.assertIn("Building in container:\nimg:1", text)


class TestStartHostMonitor(unittest.TestCase):
  def start(self, system=None, env_url="", fails=False, **cfg):
    cfg = mock.Mock(**dict(dict(monitor=None, monitor_url=None, monitor_instance=None,
                                monitor_interval=None, monitor_disk_interval=None), **cfg))
    with mock.patch("bits.monitoring.host.start_monitor",
                    side_effect=RuntimeError("no") if fails else None) as started, \
         mock.patch("atexit.register"), mock.patch.object(build, "info"), \
         mock.patch.object(build, "warning") as warned, \
         mock.patch.dict("os.environ", {"METRICS_URL": env_url}):
      got = build.start_host_monitor(Namespace(workDir="/w"), cfg, {"system": system or {}})
    return got, started, warned

  def test_off_without_a_url(self):
    got, started, warned = self.start()
    self.assertEqual(got, (None, False))
    started.assert_not_called()
    warned.assert_not_called()

  def test_a_configured_url_turns_it_on(self):
    got, started, _ = self.start(env_url="https://m")
    self.assertEqual(got, ("https://m", True))
    self.assertEqual(started.call_args[1]["url"], "https://m")
    self.assertEqual((started.call_args[1]["interval"], started.call_args[1]["disk_interval"]),
                     (15.0, 60.0))

  def test_the_defaults_or_the_command_line_can_turn_it_off(self):
    self.assertEqual(self.start({"monitor": "off"}, env_url="https://m")[0], ("https://m", False))
    self.assertEqual(self.start(env_url="https://m", monitor=False)[0], ("https://m", False))

  def test_asked_for_without_a_url_is_said(self):
    got, started, warned = self.start(monitor=True)
    self.assertEqual(got, (None, True))
    started.assert_not_called()
    warned.assert_called_once()

  def test_a_monitor_that_does_not_start_never_stops_the_build(self):
    got, _, warned = self.start(env_url="https://m", fails=True)
    self.assertEqual(got, ("https://m", True))
    warned.assert_called_once()


class TestMakeScheduler(unittest.TestCase):
  def make(self, order=("a", "b"), **given):
    args = Namespace(**dict(dict(builders=2, resources=None, resourceMonitoring=False,
                                 architecture="a"), **given))
    cfg = mock.Mock(auto_resources=False, parallel_downloads=0, critical_path_schedule=True)
    with mock.patch("bits.build.scheduling.scheduler.Scheduler") as made, \
         mock.patch("bits.build.scheduling.nice_ladder.NiceLadder") as ladder, \
         mock.patch("bits.build.scheduling.nice_ladder.ReniceWatchdog") as watchdog, \
         mock.patch.object(build, "info"):
      return build.make_scheduler(args, cfg, list(order), "/w"), made, ladder, watchdog

  def test_one_builder_or_nothing_to_build_needs_none(self):
    self.assertIsNone(self.make(builders=1)[0])
    self.assertIsNone(self.make(order=())[0])

  def test_several_builders_get_one(self):
    scheduler, made, ladder, _ = self.make(builders=3)
    self.assertIs(scheduler, made.return_value)
    self.assertEqual(made.call_args[0][0], 3)
    self.assertEqual((made.call_args[1]["parallel_downloads"], made.call_args[1]["critical_path"]),
                     (1, True))
    self.assertEqual((scheduler.buildFailures, scheduler.nice_ladder, scheduler.renice_watchdog),
                     ([], None, None))
    ladder.assert_not_called()

  def test_build_nice_adds_the_ladder_and_its_watchdog(self):
    scheduler, _, ladder, watchdog = self.make(buildNice=True)
    self.assertIs(scheduler.nice_ladder, ladder.return_value)
    self.assertEqual(ladder.call_args, mock.call(2, step=5))
    self.assertIs(scheduler.renice_watchdog, watchdog.return_value.start.return_value)
    self.assertIsNone(self.make(buildNice=True, buildNiceBoostAfter=0)[0].renice_watchdog)


class TestStartPrefetch(unittest.TestCase):
  def start(self, workers, wanted=(("a", True), ("b", False)), helper=None, **given):
    args = Namespace(**dict(dict(builders=8, architecture="arch"), **given))
    cfg = mock.Mock(prefetch_workers=workers)
    specs = {"a": {"package": "a"}, "b": {"package": "b"}}
    with mock.patch.object(build, "remove_stale_sentinels") as swept, \
         mock.patch.object(build, "prefetch_wanted", return_value=list(wanted)), \
         mock.patch("concurrent.futures.ThreadPoolExecutor") as pool:
      got = build.start_prefetch(args, cfg, specs, ["a", "b"], {}, helper or object(), "/w", "raw")
    swept.assert_called_once_with("/w")
    return got, pool

  def test_off_or_nothing_wanted_or_no_store_starts_nothing(self):
    from bits.store.sync import NoRemoteSync
    for got, pool in (self.start(0), self.start(2, wanted=()), self.start(2, helper=NoRemoteSync())):
      self.assertEqual(got, (None, []))
      pool.assert_not_called()

  def test_each_wanted_package_is_submitted(self):
    (executor, futures), pool = self.start(2)
    self.assertIs(executor, pool.return_value)
    self.assertEqual(pool.call_args[1]["max_workers"], 2)
    self.assertEqual(len(futures), 2)
    first = executor.submit.call_args_list[0]
    self.assertEqual((first[0][0], first[0][1], first[0][3:], first[1]),
                     (build._prefetch_package, {"package": "a"}, ("/w", "arch", "raw"),
                      {"sources": True}))

  def test_by_default_the_workers_follow_the_builders_up_to_four(self):
    self.assertEqual(self.start(-1)[1].call_args[1]["max_workers"], 4)
    self.assertEqual(self.start(-1, builders=2)[1].call_args[1]["max_workers"], 2)


class TestComputeFullRequires(unittest.TestCase):
  def test_the_sets_follow_the_dependencies(self):
    def spec(requires=(), runtime=(), build=()):
      return {"requires": list(requires), "runtime_requires": list(runtime),
              "build_requires": list(build)}
    specs = {"e": spec(), "x": spec(), "c": spec(),
             "d": spec(["e"], ["e"]),                       # a build tool with a runtime dep
             "b": spec(["c"], ["c"], ["x"]),
             "a": spec(["b"], ["b"], ["d", "c"])}
    build.compute_full_requires(specs, ["e", "x", "c", "d", "b", "a"])
    a = specs["a"]
    self.assertEqual(a["full_requires"], {"b", "c"})
    self.assertEqual(a["full_runtime_requires"], {"b", "c"})
    # d and what d needs; x, the build dep of the runtime dep b; not c, needed at run time
    self.assertEqual(a["full_build_requires"], {"d", "e", "x"})
    self.assertEqual(specs["e"]["full_requires"], set())


class TestRecordBrewfile(unittest.TestCase):
  def record(self, architecture="osx_arm64", existed=False, brew=False, formulae=("f",),
             dry=False):
    args = Namespace(architecture=architecture, configDir="/recipes", dryRun=dry)
    with mock.patch("bits.brew.collect_homebrew", return_value=(list(formulae), [])), \
         mock.patch("bits.brew.default_brewfile_path", return_value="/w/a/Brewfile"), \
         mock.patch("bits.brew.write_brewfile") as written, \
         mock.patch("os.path.isfile", return_value=existed), \
         mock.patch.object(build, "info"), mock.patch.object(build, "banner"):
      build.record_brewfile(args, mock.Mock(brew=brew), ["/p"], "/w")
    return written

  def test_only_on_macos(self):
    self.record(architecture="x86_64-el9").assert_not_called()

  def test_the_first_time_the_build_stops_with_status_2(self):
    with self.assertRaises(BitsError) as stopped:
      self.record()
    self.assertEqual(stopped.exception.exit_code, 2)
    self.assertIn("the Homebrew packages are not installed", stopped.exception.message)

  def test_it_goes_on_when_there_is_nothing_to_install_or_it_is_handled(self):
    for case in (dict(existed=True), dict(brew=True), dict(formulae=()), dict(dry=True)):
      self.assertEqual(self.record(**case).call_args[0][0], "/w/a/Brewfile", case)


class TestPlanWhatToBuild(unittest.TestCase):
  def plan(self, decided=None, fails=False):
    specs = {"a": {"package": "a", "version": "1", "revision": "1"},
             "b": {"package": "b", "version": "2", "revision": "1"}}
    args = Namespace(architecture="arch", onlyDeps=False)
    with mock.patch.object(build._plan, "decide", side_effect=RuntimeError("no store") if fails
                           else None, return_value=decided) as decide, \
         mock.patch.object(build._plan, "adopt") as adopt, \
         mock.patch("bits.cleanup.touch_sentinel") as touched, \
         mock.patch("bits.monitoring.commit_status.set_total") as total, \
         mock.patch.object(build, "warning") as warned:
      got = build.plan_what_to_build(args, mock.Mock(), specs, ["a", "b"], object(), "/w", "raw",
                                     {"targets": ["b"]})
    return got, decide, adopt, touched, total, warned

  def test_what_is_not_needed_leaves_the_order(self):
    states = {"a": build._plan.INSTALLED, "b": "build"}
    got, decide, adopt, touched, total, _ = self.plan((None, states, {"b"}))
    self.assertEqual(got, (["b"], ["a", "b"], {"a"}, states))
    self.assertEqual(decide.call_args[1]["targets"], ["b"])
    self.assertEqual(adopt.call_args[0][2], {"a"})
    # the installed package that is skipped is marked as used, for bits cleanup
    self.assertEqual(touched.call_args[0], ("/w", "arch", "a", "1-1"))
    total.assert_called_once_with(1)

  def test_when_no_plan_can_be_made_everything_stays(self):
    got, _, _, touched, total, warned = self.plan(fails=True)
    self.assertEqual(got, (["a", "b"], ["a", "b"], set(), {}))
    warned.assert_called_once()
    touched.assert_not_called()
    total.assert_called_once_with(2)


class TestResolvePackages(unittest.TestCase):
  def resolve(self, listed=((), (), (), []), fingerprint=(0, "fp1\n"), **given):
    args = Namespace(**dict(dict(dockerImage=None, docker_extra_args=[], docker=False,
                                 configDir="/recipes", preferSystem=None, noSystem=None,
                                 disable=[], force_rebuild=[], defaults=["release"],
                                 pkgname=["ROOT"]), **given))
    runner = mock.MagicMock()
    in_container = runner.return_value.__enter__.return_value
    in_container.return_value = fingerprint
    with mock.patch.object(build, "DockerRunner", runner), \
         mock.patch.object(build, "get_package_list", return_value=listed) as asked, \
         mock.patch("bits.log.error"):
      got = build.resolve_packages(args, ["ROOT"], {}, "raw", {}, {}, ["/p"], {}, {"E": "1"})
    return got, args, asked, runner

  def test_what_the_list_says_is_handed_on(self):
    got, args, asked, runner = self.resolve((["zlib"], ["ROOT"], [], []))
    self.assertEqual(got[:2], (["zlib"], ["ROOT"]))
    self.assertEqual(got[2:], (set(), {}))
    told = asked.call_args[1]
    self.assertEqual((told["architecture"], told["provider_dirs"], told["packages"]),
                     ("raw", ["/p"], ["ROOT"]))
    self.assertIs(told["satisfied_requirements"], got[2])     # filled in by the list
    self.assertEqual(runner.call_args[1]["extra_env"], {"E": "1"})
    self.assertEqual(args.container_fingerprint, "fp1")

  def test_no_fingerprint_outside_a_bits_container(self):
    self.assertEqual(self.resolve(fingerprint=(0, ""))[1].container_fingerprint, "")
    self.assertEqual(self.resolve(fingerprint=(1, "x"))[1].container_fingerprint, "")

  def test_a_missing_system_requirement_stops_the_build(self):
    with self.assertRaises(SystemExit):
      self.resolve(([], [], ["yacc-like"], []))

  def test_defaults_that_do_not_fit_stop_the_build(self):
    with mock.patch.object(build, "incompatible_flavor_defaults", return_value=(["o2"], False)), \
         self.assertRaises(SystemExit):
      self.resolve()


class TestPrepareSpecs(unittest.TestCase):
  def spec(self, **more):
    return dict(dict(package="p", requires=["a", "off"], build_requires=["off", "b"],
                     runtime_requires=["a"]), **more)

  def prepare(self, specs, system=(), satisfied=(), info=None, meta=None, auto_patch=True,
              **given):
    args = Namespace(**dict(dict(disable=["off"], docker=False, architecture="arch-opt",
                                 architecture_own_hash="arch", container_fingerprint="",
                                 manifest=mock.Mock()), **given))
    with mock.patch.object(build, "banner") as banner, mock.patch("bits.log.error"):
      build.prepare_specs(args, mock.Mock(auto_patch=auto_patch), meta or {}, specs,
                          list(system), ["p"], set(satisfied), info or {})
    return args, banner

  def test_disabled_packages_leave_every_requires(self):
    specs = {"p": self.spec()}
    self.prepare(specs)
    self.assertEqual((specs["p"]["requires"], specs["p"]["build_requires"],
                      specs["p"]["runtime_requires"]), (["a"], ["b"], ["a"]))

  def test_auto_patch_needs_everyone_to_agree(self):
    for want, case in ((True, {}), (False, dict(auto_patch=False)),
                       (False, dict(meta={"auto_patch": False}))):
      specs = {"p": self.spec()}
      self.prepare(specs, **case)
      self.assertIs(specs["p"]["auto_patch"], want, case)
    specs = {"p": self.spec(auto_patch=False)}       # the recipe's own choice
    self.prepare(specs)
    self.assertIs(specs["p"]["auto_patch"], False)

  def test_auto_extract_off_in_the_recipe_or_the_defaults(self):
    for want, case, own in ((True, {}, {}), (False, dict(meta={"auto_extract": False}), {}),
                            (False, {}, dict(auto_extract=False))):
      specs = {"p": self.spec(**own)}
      self.prepare(specs, **case)
      self.assertIs(specs["p"]["auto_extract"], want, (case, own))

  def test_a_switch_neither_true_nor_false_stops_the_build(self):
    for flag in ("auto_patch", "auto_extract"):
      for value in (None, "false", "no", 0):
        for case, own in ((dict(meta={flag: value}), {}), ({}, {flag: value})):
          said = []
          def die(cond, msg):
            if cond:
              said.append(msg)
              raise SystemExit(1)
          with mock.patch.object(build, "die_on_error", side_effect=die):
            with self.assertRaises(SystemExit, msg=(flag, value, case, own)):
              self.prepare({"p": self.spec(**own)}, **case)
          self.assertIn(flag, said[0])

  def test_the_manifest_keeps_the_system_packages_and_their_edges(self):
    specs = {"p": self.spec(unfiltered_requires={"runtime": ["zlib", "a"], "build": ["bison"]})}
    args, banner = self.prepare(specs, system=["zlib"], satisfied=["bison"],
                                info={"bison": {"version": "3"}, "other": {}})
    self.assertEqual(args.manifest.set_system_packages.call_args[0],
                     ({"zlib", "bison"}, {"p": (["zlib"], ["bison"])}, {"bison": {"version": "3"}}))
    self.assertEqual(banner.call_count, 2)           # from the system; built instead

  def test_own_hash_packages_get_the_fingerprint_and_their_architecture(self):
    specs = {"p": self.spec(own_hash=True), "q": self.spec(package="q")}
    self.prepare(specs, docker=True, container_fingerprint="fp1")
    self.assertEqual((specs["p"]["container_fingerprint"], specs["p"]["_own_hash_arch"]),
                     ("fp1", "arch"))
    self.assertNotIn("container_fingerprint", specs["q"])

  def test_a_container_build_without_a_fingerprint_stops(self):
    with self.assertRaises(SystemExit):
      self.prepare({"p": self.spec(own_hash=True)}, docker=True)
    self.prepare({"p": self.spec(own_hash=True)})    # not in a container: none is right


class InDirectory(unittest.TestCase):
  """Tests that run in a temporary current directory."""
  def setUp(self):
    self.dir = os.path.realpath(tempfile.mkdtemp())
    self.addCleanup(shutil.rmtree, self.dir, True)
    here = os.getcwd()
    os.chdir(self.dir)
    self.addCleanup(os.chdir, here)


class TestFindDevelPackages(InDirectory):
  def find(self, order, **given):
    args = Namespace(**dict(dict(forceTracked=False, noDevel=[]), **given))
    with mock.patch("bits.log.error"):
      return build.find_devel_packages(args, order)

  def test_a_checkout_named_like_a_package_makes_it_a_development_package(self):
    os.mkdir("ROOT")
    os.mkdir("unrelated")
    self.assertEqual(self.find(["zlib", "ROOT"]), {"ROOT"})
    self.assertEqual(self.find(["zlib", "ROOT"], noDevel=["ROOT"]), set())
    self.assertEqual(self.find(["zlib", "ROOT"], forceTracked=True), set())

  def test_a_directory_with_the_wrong_case_stops_the_build(self):
    os.mkdir("gcc-toolchain")
    with self.assertRaises(SystemExit), mock.patch("bits.log.error") as error:
      build.find_devel_packages(Namespace(forceTracked=False, noDevel=[]), ["zlib", "GCC-Toolchain"])
    self.assertIn("rename gcc-toolchain (the package is GCC-Toolchain)", error.call_args[0][1])


class TestAnnounceBuildOrder(unittest.TestCase):
  SPECS = {"zlib": {"package": "zlib", "version": "1.3", "tag": "v%(version)s",
                    "recipe_source": "lcg.bits@abc"},
           "ROOT": {"package": "ROOT", "version": "6", "tag": "v6"}}

  def said(self, order=("zlib", "ROOT"), devel=(), **given):
    args = Namespace(**dict(dict(onlyDeps=False, plugin="legacy", defaults=["release"]), **given))
    with mock.patch.object(build, "banner") as banner:
      build.announce_build_order(args, self.SPECS, list(order), set(devel))
    return [c[0][0] % c[0][1:] for c in banner.call_args_list]

  def test_the_legacy_build_prints_its_own_plan(self):
    self.assertEqual(self.said(), [])
    self.assertEqual(self.said(order=()), [])

  def test_a_plugin_build_lists_each_package_with_its_source(self):
    (text,) = self.said(plugin="other", devel=["ROOT"])[:1]
    self.assertIn("zlib/v1.3  [lcg.bits@abc]", text)        # the tag's template is expanded
    self.assertIn("ROOT/v6    [development package]", text)

  def test_a_single_package_has_no_dependencies_to_build(self):
    self.assertEqual(self.said(order=["ROOT"]), ["No dependencies of package ROOT to build."])

  def test_development_packages_are_named(self):
    texts = self.said(devel=["ROOT"])
    self.assertEqual(len(texts), 1)
    self.assertIn("packages in development mode (ROOT)", texts[0])


class TestWarnUntrackedDependencies(unittest.TestCase):
  def warn(self, specs):
    with mock.patch.object(build, "banner") as banner, \
         mock.patch.object(build, "check_untracked_labels") as checked:
      build.warn_untracked_dependencies(specs)
    return banner, checked

  def test_only_those_that_are_part_of_the_build_are_named(self):
    banner, checked = self.warn({"a": {"untracked_requires": ["b", "elsewhere"]}, "b": {}})
    self.assertEqual(banner.call_args[0][1], "b")
    self.assertEqual(checked.call_args[0][1], ["b"])

  def test_without_any_nothing_is_said(self):
    banner, checked = self.warn({"a": {}, "b": {"untracked_requires": ["elsewhere"]}})
    banner.assert_not_called()
    checked.assert_not_called()


class TestSetSources(InDirectory):
  def test_development_packages_build_from_their_checkout(self):
    os.makedirs(os.path.join("refs", "zlib"))
    specs = {"ROOT": {"source": "https://example.org/root.git"}, "zlib": {"source": "https://z"}}
    args = Namespace(referenceSources="refs")
    with mock.patch.object(build, "_source_mode", return_value="git"), \
         mock.patch.object(build, "_pip_build", return_value=None), \
         mock.patch.object(build, "_apply_source_mode") as mode, \
         mock.patch.object(build, "_apply_pip_build") as pip:
      build.set_sources(args, {}, specs, {"ROOT"})
    self.assertEqual((specs["ROOT"]["is_devel_pkg"], specs["ROOT"]["source"]),
                     (True, os.path.join(self.dir, "ROOT")))
    self.assertEqual((specs["zlib"]["is_devel_pkg"], specs["zlib"]["source"]), (False, "https://z"))
    mode.assert_called_once_with(specs["zlib"], "git")      # not for the development package
    self.assertEqual(pip.call_count, 2)
    self.assertIsInstance(specs["zlib"]["scm"], build.Git)
    self.assertEqual(specs["zlib"]["reference"], os.path.join(self.dir, "refs", "zlib"))
    self.assertNotIn("reference", specs["ROOT"])


class TestResolveHashInputs(unittest.TestCase):
  def spec(self, devel, **more):
    scm = mock.Mock(**{"checked_out_commit_name.return_value": "c0ffee\n",
                       "branch_or_ref.return_value": "feature/x"})
    return dict(dict(source="/src", scm_refs={}, is_devel_pkg=devel, scm=scm), **more)

  def resolve(self, specs, order, **given):
    def hash_inputs(spec, *args, devel=None, **kw):
      if spec["is_devel_pkg"]:
        devel(spec)
    args = Namespace(**dict(dict(defaults=["release"], configDir="/recipes"), **given))
    with mock.patch.object(build, "prepare_hash_inputs", side_effect=hash_inputs) as prepared, \
         mock.patch.object(build, "hash_local_changes", return_value=("+local", ["/src/a"])), \
         mock.patch("bits.log.error"):
      return build.resolve_hash_inputs(args, {}, specs, order, "main", ""), prepared

  def test_nothing_to_build(self):
    self.assertEqual(self.resolve({}, [])[0], ([], [], ""))

  def test_a_development_package_takes_its_inputs_from_the_checkout(self):
    specs = {"a": self.spec(True), "b": self.spec(False)}
    (untracked, targets, branch), prepared = self.resolve(specs, ["b", "a"])
    self.assertEqual((untracked, targets, branch), (["/src/a"], [], "feature-x"))
    self.assertEqual((specs["a"]["commit_hash"], specs["a"]["devel_hash"], specs["a"]["tag"]),
                     ("0", "c0ffee+local", "feature-x"))
    self.assertEqual(prepared.call_count, 2)
    self.assertEqual(prepared.call_args[1]["devel_version"], None)

  def test_the_branch_returned_is_the_last_packages(self):
    specs = {"a": self.spec(True), "b": self.spec(False)}
    self.assertEqual(self.resolve(specs, ["a", "b"])[0][2], "")

  def test_devel_prefix_names_the_tag_and_the_version(self):
    specs = {"a": self.spec(True)}
    _, prepared = self.resolve(specs, ["a"], develPrefix="mine")
    self.assertEqual(specs["a"]["tag"], "mine")
    self.assertEqual(prepared.call_args[1]["devel_version"], "mine")

  def test_a_checkout_for_a_package_without_source_stops_the_build(self):
    specs = {"a": {"is_devel_pkg": True}}
    with self.assertRaises(SystemExit):
      self.resolve(specs, ["a"])


class TestLoadDefaults(unittest.TestCase):
  def load(self, meta=None, parse_error=None, **given):
    meta = meta if meta is not None else {}
    args = Namespace(**dict(dict(disable=["cli"], architecture="a", configDir="/recipes",
                                 defaults=["release", "gcc15"], initdotshFromModules=None),
                            **given))
    parser = mock.Mock()
    with mock.patch.object(build, "parse_defaults",
                           return_value=(parse_error, {"o": 1}, {"t": 1}, meta)) as parsed, \
         mock.patch.object(build, "providers_and_defaults",
                           return_value=({"o": 2}, {"t": 2}, meta, ["/p"], ["/p"])) as provided, \
         mock.patch.object(build, "announce_providers") as announced, \
         mock.patch.object(build, "get_config_paths", return_value=["/recipes"]), \
         mock.patch.object(build, "info"), mock.patch("bits.log.error"):
      got = build.load_defaults(args, parser, ["ROOT"], "/w", "main")
    return got, parsed, provided, announced, args, parser

  def test_what_the_second_read_gives_is_returned(self):
    got, parsed, provided, announced, _, _ = self.load()
    self.assertEqual(got, ({"o": 2}, {"t": 2}, {}, ["/p"], False))
    # the providers are told what the command line disabled, before the first read added to it
    self.assertEqual(provided.call_args[0][4], ["cli"])
    self.assertEqual(provided.call_args[0][5:7], ({"o": 1}, {"t": 1}))
    announced.assert_called_once_with(["/p"])

  def test_the_reader_resolves_variables_and_marks_the_init_mode(self):
    _, parsed, _, _, args, parser = self.load()
    reader = parsed.call_args[0][1]
    with mock.patch.object(build, "read_defaults", return_value=({"m": 1}, "body")) as read, \
         mock.patch.object(build, "resolve_defaults_variables") as resolved, \
         mock.patch.object(build, "add_initdotsh_hash_marker") as marked:
      self.assertEqual(reader(), ({"m": 1}, "body"))
    self.assertEqual(read.call_args[0], ("/recipes", ["release", "gcc15"], parser.error, "a"))
    resolved.assert_called_once_with({"m": 1}, args, "main")
    marked.assert_called_once()

  def test_defaults_that_cannot_be_read_stop_the_build(self):
    with self.assertRaises(SystemExit):
      self.load(parse_error="bad defaults")

  def test_a_defaults_name_with_no_file_anywhere_stops_the_build(self):
    with self.assertRaises(SystemExit):
      self.load({"_missing_defaults": ["gcc15"]})
    self.load({"_missing_defaults": ["release"]})      # injected, and optional

  def test_dependency_roots_on_cmake_prefix_path_when_the_defaults_say_so(self):
    self.assertIs(self.load({"env": {"BITS_LEGACY_CMAKE_PREFIX_PATH": " On "}})[0][4], True)
    self.assertIs(self.load({"env": {"BITS_LEGACY_CMAKE_PREFIX_PATH": "0"}})[0][4], False)


class TestRunScheduledBuilds(unittest.TestCase):
  def run_builds(self, broken=(), errors=None, run_fails=False, monitored=None, tuning=None):
    scheduler = mock.Mock(errors=errors or {}, brokenJobs=list(broken))
    if run_fails:
      scheduler.run.side_effect = RuntimeError("scheduler died")
    self.watchdog = scheduler.renice_watchdog
    args = Namespace(resourceMonitoring=bool(monitored), builders=4, jobs=8, architecture="a")
    with mock.patch.object(build, "report_failure_summary") as summary, \
         mock.patch("bits.build.stats.tuning_report", return_value=tuning) as report, \
         mock.patch("bits.build.stats.aggregate_and_write") as written, \
         mock.patch("bits.build.stats.default_stats_path", return_value="/w/stats.json"), \
         mock.patch.object(build, "info") as info, mock.patch.object(build, "banner") as banner, \
         mock.patch("bits.log.error"):
      self.stopped = False
      try:
        build.run_scheduled_builds(args, mock.Mock(oversubscribe=1.0), scheduler,
                                   monitored or {}, "/w")
      except SystemExit:
        self.stopped = True
    return scheduler, summary, report, written, info, banner

  def test_a_clean_run(self):
    scheduler, summary, report, written, _, banner = self.run_builds()
    scheduler.run.assert_called_once()
    self.watchdog.stop.assert_called_once()
    summary.assert_called_once_with("/w", scheduler, "a")
    report.assert_not_called()                       # nothing was monitored
    banner.assert_not_called()
    self.assertFalse(self.stopped)

  def test_a_failed_build_stops_after_the_summary(self):
    summary = self.run_builds(broken=["ROOT"], errors={"build:ROOT": "exit 1"})[1]
    self.assertTrue(self.stopped)
    summary.assert_called_once()

  def test_what_did_not_complete_is_listed(self):
    info = self.run_builds(errors={"build:ROOT": "exit 1"})[4]
    self.assertIn("build:ROOT", info.call_args[0][0])

  def test_the_watchdog_is_stopped_even_when_the_scheduler_dies(self):
    with self.assertRaises(RuntimeError):
      self.run_builds(run_fails=True)
    self.watchdog.stop.assert_called_once()

  def test_monitored_builds_refresh_the_statistics_and_may_give_a_hint(self):
    tuning = {"headroom": True, "recommendation": "try --builders 6"}
    _, _, report, written, _, banner = self.run_builds(monitored={"ROOT": "/d"}, tuning=tuning)
    self.assertEqual(report.call_args[0][2:], (4, 8, 1.0))
    self.assertEqual(written.call_args[1], {"tuning": tuning, "arch": "a"})
    self.assertEqual(banner.call_args[0][1:], ("/w/stats.json", "try --builders 6"))

  def test_no_hint_after_a_failed_run(self):
    tuning = {"headroom": True, "recommendation": "try --builders 6"}
    banner = self.run_builds(broken=["ROOT"], monitored={"ROOT": "/d"}, tuning=tuning)[5]
    self.assertTrue(self.stopped)
    banner.assert_not_called()


if __name__ == "__main__":
  unittest.main()
