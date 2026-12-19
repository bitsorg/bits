# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The steps of building one package that build_one_package calls."""

import os
import shutil
import tempfile
import unittest
from argparse import Namespace
from unittest import mock

from bits.build import (
    run as build, revision as build_revision, package as build_package, reuse as build_reuse)


def a_spec(**more):
  return dict(dict(package="zlib", version="1.3", revision="1", hash="h" * 40, pkgdir="/w/a/zlib/1.3-1",
                   build_family="release", requires=["defaults-release"],
                   build_requires=["defaults-release"], runtime_requires=[],
                   full_requires={"defaults-release"}, full_runtime_requires=set(),
                   full_build_requires={"defaults-release"}, commit_hash="c0ffee", tag="v1.3",
                   recipe="echo build", cachedTarball=""), **more)


def some_args(**more):
  return Namespace(**dict(dict(architecture="arch", aggressiveCleanup=False, jobs=4, builders=1,
                               docker=False, environment=[], workDir="/w", configDir="/recipes",
                               resourceMonitoring=False, referenceSources="/w/MIRROR",
                               containerUseWorkDir=False), **more))


def a_cfg(**more):
  return mock.Mock(**dict(dict(unleash_final=True, oversubscribe=1.0, mem_per_job_default=0,
                               reuse_cvmfs_base=None, symlink_packages_from=None,
                               parallel_sources=1), **more))


class TestPackageEnvironment(unittest.TestCase):
  def env(self, spec=None, args=None, tarball="", main="ROOT", **cfg):
    spec = spec or a_spec()
    with mock.patch.object(build_package.pypi_index, "build_environment", return_value=[]):
      pairs, bits_dir, cli_names, as_dict = build_package.package_environment(
          spec, {"zlib": spec}, args or some_args(), a_cfg(**cfg), mock.Mock(write_store=""), main,
          "raw", "", tarball, "")
    return dict(pairs), pairs, bits_dir, cli_names, as_dict

  def test_in_a_container_the_helper_scripts_are_under_the_bits_mount(self):
    from bits import paths
    env, _, bits_dir, _, _ = self.env(args=some_args(docker=True))
    self.assertEqual(env["BITS_SCRIPT_DIR"], "/bits")
    self.assertEqual(env["BITS_HELPERS_DIR"],
                     "/bits/" + os.path.relpath(paths.SCRIPTS_DIR, bits_dir))

  def test_bits_dir_is_above_src_in_a_checkout_and_beside_an_installed_copy(self):
    from bits import paths
    for package_dir, expected in (("/opt/bits/src/bits", "/opt/bits"),
                                  ("/usr/lib/python3/site-packages/bits", "/usr/lib/python3/site-packages"),
                                  ("/opt/tool/helpers", "/opt/tool")):
      with mock.patch.object(paths, "PACKAGE_DIR", package_dir):
        self.assertEqual(paths.bits_dir(), expected)

  def test_the_package_and_its_dependencies(self):
    env, pairs, bits_dir, _, as_dict = self.env()
    self.assertEqual((env["PKGNAME"], env["PKGVERSION"], env["PKGREVISION"], env["PKGHASH"]),
                     ("zlib", "1.3", "1", "h" * 40))
    self.assertEqual((env["ARCHITECTURE"], env["EFFECTIVE_ARCHITECTURE"]), ("raw", "arch"))
    self.assertEqual((env["REQUIRES"], env["FULL_REQUIRES"], env["BUILD_FAMILY"]),
                     ("defaults-release", "defaults-release", "release"))
    self.assertEqual((env["SOURCE_COUNT"], env["PATCH_COUNT"], env["CACHED_TARBALL"]), ("0", "0", ""))
    self.assertEqual(env["BITS_SCRIPT_DIR"], bits_dir)
    # The helper scripts are found in the package, wherever that is.
    self.assertTrue(os.path.isfile(os.path.join(env["BITS_HELPERS_DIR"], "relocate-me.sh")))
    self.assertEqual(as_dict["PKGNAME"], "zlib")
    self.assertEqual(len(pairs), len(env))            # no name twice

  def test_sources_patches_and_hooks_are_numbered(self):
    env = self.env(a_spec(sources=["https://x/a.tar.gz,sha256:00", "https://x/b.tgz"],
                          patches=["fix.patch,sha256:11"], hook={"POST_INSTALL": "a, b"}))[0]
    self.assertEqual((env["SOURCE0"], env["SOURCE1"], env["SOURCE_COUNT"]), ("a.tar.gz", "b.tgz", "2"))
    self.assertEqual((env["PATCH0"], env["PATCH_COUNT"]), ("fix.patch", "1"))
    self.assertEqual(env["POST_INSTALL_HOOKS"], "a,b")

  def test_a_tarball_to_reuse_is_named_and_vouched_only_when_it_was_checked(self):
    self.assertEqual(self.env(tarball="/w/t.tar.gz")[0]["BITS_TARBALL_VOUCHED"], "")
    env = self.env(a_spec(_tarball_vouched=True), tarball="/w/t.tar.gz")[0]
    self.assertEqual((env["CACHED_TARBALL"], env["BITS_TARBALL_VOUCHED"]), ("/w/t.tar.gz", "1"))
    self.assertEqual(self.env(a_spec(_tarball_vouched=True))[0]["BITS_TARBALL_VOUCHED"], "")

  def test_tests_run_for_every_package_built(self):
    args = some_args(runTests=True, testRunId="7-7")
    for main in ("ROOT", "zlib"):                    # the top package or another
      env = self.env(args=args, main=main)[0]
      self.assertEqual((env["BITS_RUN_TESTS"], env["BITS_TEST_RUN_ID"]), ("1", "7-7"))
    env = self.env(args=some_args(runTests=False, testRunId="7-7"))[0]
    self.assertEqual((env["BITS_RUN_TESTS"], env["BITS_TEST_RUN_ID"]), ("", ""))

  def test_test_packages_test_only_the_packages_named(self):
    args = some_args(runTests=True, testRunId="7-7", testPackages=frozenset({"zlib"}))
    env = self.env(args=args)[0]
    self.assertEqual((env["BITS_RUN_TESTS"], env["BITS_TEST_RUN_ID"]), ("1", "7-7"))
    args = some_args(runTests=True, testRunId="7-7", testPackages=frozenset({"ROOT"}))
    env = self.env(args=args)[0]                     # zlib built, not named: no tests
    self.assertEqual((env["BITS_RUN_TESTS"], env["BITS_TEST_RUN_ID"]), ("", ""))

  def test_the_final_package_of_a_parallel_build_gets_every_job(self):
    args = some_args(builders=4, jobs=8)
    self.assertEqual(self.env(args=args)[0]["JOBS"], "2")
    self.assertEqual(self.env(args=args, main="zlib")[0]["JOBS"], "8")
    self.assertEqual(self.env(args=args, main="zlib", unleash_final=False)[0]["JOBS"], "2")

  def test_what_the_user_adds_comes_after_and_names_alone_are_kept_apart(self):
    env, pairs, _, cli_names, _ = self.env(a_spec(track_env={"T": "1"}),
                                           some_args(environment=["A=1", "FROM_BITS"]))
    self.assertEqual(env["A"], "1")
    self.assertEqual(cli_names, ["FROM_BITS"])        # a name alone: its value is not here
    self.assertNotIn("FROM_BITS", env)
    self.assertEqual(pairs[-1], ("T", "1"))


class TestPackageBuildCommand(unittest.TestCase):
  def test_on_the_host_it_is_bash_with_the_environment_then_the_sandbox(self):
    spec = a_spec()
    with mock.patch.object(build_package, "wrap_build_command", side_effect=lambda c, *a, **k: "W " + c) as wrap, \
         mock.patch.object(build_package, "build_work_dir", return_value="/w"):
      command = build_package.package_build_command(spec, {"zlib": spec}, some_args(), a_cfg(),
                                            [("PKGNAME", "zlib"), ("X", "a b")], {"PKGNAME": "zlib"},
                                            [], "/bits", "", "/w/SPECS/arch/zlib/1.3-1")
    self.assertTrue(command.startswith("W env -- PKGNAME=zlib "), command)
    self.assertIn("'X=a b'", command)
    self.assertTrue(command.endswith("-e -x /w/SPECS/arch/zlib/1.3-1/build.sh 2>&1"), command)
    self.assertEqual(wrap.call_args[1]["pkg_env"], {"PKGNAME": "zlib"})
    self.assertEqual(wrap.call_args[1]["docker_active"], False)

  def test_in_a_container_the_script_the_recipes_and_bits_are_mounted(self):
    spec = a_spec(is_devel_pkg=False)
    args = some_args(docker=True, dockerImage="img:1", docker_extra_args=["--init"], volumes=[])
    with mock.patch.object(build_package, "wrap_build_command", side_effect=lambda c, *a, **k: c), \
         mock.patch.object(build_package, "build_work_dir", return_value="/w"):
      command = build_package.package_build_command(
          spec, {"zlib": spec}, args, a_cfg(), [("PKGNAME", "zlib")], {"PKGNAME": "zlib"},
          ["FROM_BITS"], "/bits-src", "/container/bits/sw", "/w/SPECS/arch/zlib/1.3-1")
    for part in (" run --rm ", "-v /w:/container/bits/sw ", "-v /recipes:/pkgdist.bits:ro ",
                 "-v /w/SPECS/arch/zlib/1.3-1/build.sh:/build.sh:ro ", "-v /bits-src:/bits:ro ",
                 "-e PKGNAME=zlib -e FROM_BITS ", "-e WORK_DIR_OVERRIDE=/container/bits/sw ",
                 " --init "):
      self.assertIn(part, command)
    self.assertTrue(command.endswith("img:1 bash -ex /build.sh"), command)
    self.assertNotIn("FROM_BITS=", command)           # its value never on a command line


class TestPrepareBuildScript(unittest.TestCase):
  def setUp(self):
    self.work = os.path.realpath(tempfile.mkdtemp())
    self.addCleanup(shutil.rmtree, self.work, True)

  def prepare(self, spec=None, **given):
    spec = spec or a_spec()
    args = some_args(**dict(dict(workDir=self.work), **given))
    self.monitored, self.checksum_phase = {}, []
    with mock.patch.object(build_package, "generate_initdotsh", return_value=": init"), \
         mock.patch.object(build_package, "create_provenance_info", return_value="{}"), \
         mock.patch.object(build_package, "checkout_sources") as self.checkout, \
         mock.patch.object(build_package, "checksum_enforcement_mode", return_value="warn"):
      return build_package.prepare_build_script("zlib", spec, {"zlib": spec}, args, a_cfg(), {},
                                        mock.Mock(), self.work, "raw", "", False,
                                        self.monitored, self.checksum_phase), spec

  def test_the_script_and_the_recipe_are_written(self):
    (tarball, container_dir, mode, script_dir, table), spec = self.prepare()
    self.assertEqual(script_dir, os.path.join(self.work, "SPECS", "arch", "zlib", "1.3-1"))
    self.assertEqual((tarball, container_dir, mode, table), ("", "", "warn", ""))
    with open(os.path.join(script_dir, "zlib.sh")) as fh:
      self.assertEqual(fh.read(), "echo build")
    with open(os.path.join(script_dir, "build.sh")) as fh:
      script = fh.read()
    self.assertIn(": init", script)
    self.assertNotIn("%(", script)                    # every placeholder of the template filled
    self.assertEqual(self.checksum_phase, [spec])
    self.assertEqual(self.monitored, {})

  def test_a_family_is_part_of_the_script_directory(self):
    script_dir = self.prepare(a_spec(pkg_family="externals"))[0][3]
    self.assertEqual(script_dir, os.path.join(self.work, "SPECS", "arch", "externals", "zlib", "1.3-1"))

  def test_sources_are_fetched_here_only_by_a_single_builder_building_from_source(self):
    self.prepare()
    self.checkout.assert_called_once()
    self.prepare(builders=2)
    self.checkout.assert_not_called()                 # the scheduler fetches them
    self.prepare(a_spec(cachedTarball=os.path.join(self.work, "t.tar.gz")))
    self.checkout.assert_not_called()                 # nothing to compile

  def test_in_a_container_the_tarball_is_named_by_its_path_there(self):
    tarball = os.path.join(self.work, "TARS", "t.tar.gz")
    got = self.prepare(a_spec(cachedTarball=tarball), docker=True)[0]
    self.assertEqual(got[:2], ("/container/bits/sw/TARS/t.tar.gz", "/container/bits/sw"))
    got = self.prepare(a_spec(cachedTarball=tarball), docker=True, containerUseWorkDir=True)[0]
    self.assertEqual(got[:2], (tarball, self.work))

  def test_monitored_builds_remember_their_script_directory(self):
    script_dir = self.prepare(resourceMonitoring=True)[0][3]
    self.assertEqual(self.monitored, {"zlib": script_dir})


class TestComputePackageHashes(unittest.TestCase):
  def hashes(self, raw_architecture, **more):
    spec = a_spec(is_devel_pkg=False, remote_hashes=["r"], local_hashes=["l"], **more)
    args = some_args(defaults=["release"])
    with mock.patch.object(build, "store_hook") as hook, mock.patch.object(build, "store_hashes") as store:
      build.compute_package_hashes("zlib", spec, {"zlib": spec}, args, raw_architecture)
    hook.assert_called_once_with("zlib", {"zlib": spec}, "release")
    return store.call_args

  def test_relocation_counts_only_on_macos_and_not_for_shared_packages(self):
    self.assertEqual(self.hashes("slc9_x86-64"), mock.call("zlib", mock.ANY, consider_relocation=False))
    self.assertEqual(self.hashes("osx_arm64").kwargs, {"consider_relocation": True})
    self.assertEqual(self.hashes("osx_arm64", architecture="share").kwargs, {"consider_relocation": False})


class TestWarnSharedWithArchDeps(unittest.TestCase):
  def warned(self, spec, **others):
    specs = dict({"defaults-release": {}}, **others)
    with mock.patch.object(build, "warning") as warning:
      build.warn_shared_with_arch_deps(spec, specs)
    return warning.call_args

  def test_a_shared_package_with_an_architecture_dependency_is_reported(self):
    shared = a_spec(architecture="share", requires=["defaults-release", "data", "gcc"])
    got = self.warned(shared, data={"architecture": "share"}, gcc={})
    self.assertEqual(got.args[1:], ("zlib", "gcc"))

  def test_nothing_is_said_otherwise(self):
    self.assertIsNone(self.warned(a_spec(requires=["defaults-release", "gcc"]), gcc={}))
    shared = a_spec(architecture="share", requires=["defaults-release", "data"])
    self.assertIsNone(self.warned(shared, data={"architecture": "share"}))


class TestPickRevision(unittest.TestCase):
  REMOTE, LOCAL, OTHER = "a" * 40, "b" * 40, "c" * 40

  def setUp(self):
    self.work = os.path.realpath(tempfile.mkdtemp())
    self.addCleanup(shutil.rmtree, self.work, True)

  def link(self, revision, tar_hash, dangling=False):
    name = "zlib-1.3-%s.arch.tar.gz" % revision
    store = os.path.join(self.work, "TARS", "arch", "store", tar_hash[:2], tar_hash)
    links = os.path.join(self.work, "TARS", "arch", "zlib")
    os.makedirs(store, exist_ok=True)
    os.makedirs(links, exist_ok=True)
    if not dangling:
      open(os.path.join(store, name), "w").close()
    os.symlink("../../arch/store/%s/%s/%s" % (tar_hash[:2], tar_hash, name), os.path.join(links, name))

  def pick(self, write_store="", branch="", args=None, **more):
    spec = dict(package="zlib", version="1.3", is_devel_pkg=False,
                remote_hashes=[self.REMOTE], local_hashes=[self.LOCAL],
                remote_revision_hash=self.REMOTE, local_revision_hash=self.LOCAL)
    spec.update(more)
    self.store = mock.Mock(write_store=write_store)
    with mock.patch.object(build_revision, "_revision_index_records", return_value=[]), \
         mock.patch.object(build_revision, "reserve_revision",
                           side_effect=lambda s, *a: s["revision"]) as self.reserve, \
         mock.patch.object(build_revision, "check_fixed_label") as self.fixed, \
         mock.patch.object(build_revision, "warning") as self.warning:
      prefix = build.pick_revision("zlib", spec, args or some_args(defaults=["release"]), self.work,
                                   self.store, "ROOT", branch)
    return prefix, spec

  def test_the_first_build_without_a_write_store_is_local1(self):
    prefix, spec = self.pick()
    self.assertEqual((prefix, spec["revision"], spec["hash"], spec["build_family"]),
                     ("", "local1", self.LOCAL, "release"))
    self.reserve.assert_not_called()

  def test_with_a_write_store_the_number_is_reserved_in_it(self):
    self.link("1", self.OTHER)
    _, spec = self.pick(write_store="s3://bucket")
    self.assertEqual((spec["revision"], spec["hash"]), ("2", self.REMOTE))
    self.assertEqual(self.reserve.call_args.args[1:], ("arch", self.store, {1}))

  def test_a_tarball_with_a_matching_hash_gives_its_revision(self):
    self.link("1", self.OTHER)
    self.link("3", self.REMOTE)
    installed = os.path.join(self.work, "arch", "zlib")
    os.makedirs(installed)
    _, spec = self.pick()
    self.assertEqual((spec["revision"], spec["hash"]), ("3", self.REMOTE))
    self.assertEqual([os.readlink(os.path.join(installed, n)) for n in ("latest", "latest-release")],
                     ["1.3-3", "1.3-3"])

  def test_a_local_tarball_is_reused_only_without_a_write_store(self):
    self.link("local1", self.LOCAL)
    self.assertEqual(self.pick()[1]["revision"], "local1")
    _, spec = self.pick(write_store="s3://bucket")
    self.assertEqual((spec["revision"], spec["hash"]), ("1", self.REMOTE))

  def test_taken_local_numbers_and_dangling_links_are_passed_over(self):
    self.link("local1", self.OTHER)
    self.link("5", self.REMOTE, dangling=True)        # its tarball is gone: nothing to reuse
    self.assertEqual(self.pick()[1]["revision"], "local2")

  def test_a_fixed_label_is_used_as_it_is(self):
    self.link("3", self.REMOTE)
    _, spec = self.pick(force_revision="stable")
    self.assertEqual((spec["revision"], spec["hash"]), ("stable", self.REMOTE))
    self.fixed.assert_called_once_with(spec, "arch", self.store, "")
    self.warning.assert_not_called()
    self.assertEqual(self.pick(force_revision="")[1]["revision"], "")
    self.warning.assert_called_once()                 # an empty label is allowed, with a warning

  def test_the_development_prefix_is_the_option_or_else_the_branch(self):
    args = some_args(defaults=["o2", "dbg"], develPrefix="mine")
    prefix, spec = self.pick(args=args, branch="main", is_devel_pkg=True)
    self.assertEqual((prefix, spec["build_family"]), ("mine", "mine-o2_dbg"))
    prefix, spec = self.pick(branch="main", is_devel_pkg=True)
    self.assertEqual((prefix, spec["build_family"]), ("main", "main-release"))
    prefix, spec = self.pick(branch="main")
    self.assertEqual((prefix, spec["build_family"]), ("", "main-release"))


class TestSchedulePackageBuild(unittest.TestCase):
  def schedule(self, builders, tarball="", targets=None):
    spec = a_spec(full_requires=["defaults-release", "gcc"])
    self.targets = ["gcc"] if targets is None else targets
    self.scheduler = mock.Mock()
    with mock.patch.object(build, "run_build_command") as self.run:
      build.schedule_package_build("zlib", spec, {"zlib": spec}, some_args(builders=builders), a_cfg(),
                                   self.scheduler, mock.Mock(), "/w", "raw", self.targets,
                                   "command", tarball, "/w/SPECS", "warn")

  def test_one_builder_builds_at_once(self):
    self.schedule(1)
    self.assertEqual(self.run.call_args.args[1], "zlib")
    self.scheduler.parallel.assert_not_called()
    self.assertEqual(self.targets, ["gcc", "zlib"])

  def test_more_builders_queue_the_download_and_then_the_build(self):
    self.schedule(2)
    self.run.assert_not_called()
    fetch, queued = self.scheduler.parallel.call_args_list
    self.assertEqual(fetch.args[:3], ("fetch:zlib", [], "download"))
    self.assertEqual(queued.args[:4], ("build:zlib", ["build:gcc", "fetch:zlib"], "build", self.run))

  def test_a_package_from_a_tarball_has_no_download_and_waits_only_for_what_is_built_here(self):
    self.schedule(2, tarball="/w/TARS/t.tar.gz", targets=[])
    self.scheduler.parallel.assert_called_once()
    self.assertEqual(self.scheduler.parallel.call_args.args[:2], ("build:zlib", []))


class Settled(unittest.TestCase):
  """The steps that can settle a package: they return true and build_one_package stops."""
  HASH, LOCAL = "a" * 40, "b" * 40

  def setUp(self):
    self.work = os.path.realpath(tempfile.mkdtemp())
    self.addCleanup(shutil.rmtree, self.work, True)
    self.args = some_args(workDir=self.work, autoCleanup=False)
    self.store = mock.Mock(write_store="")

  def spec(self, **more):
    return a_spec(**dict(dict(hash=self.HASH, is_devel_pkg=False), **more))

  def installed(self, spec, build_hash=None):
    path = build_reuse._pkg_install_path(self.work, "arch", spec)
    os.makedirs(path)
    if build_hash:
      with open(os.path.join(path, ".build-hash"), "w") as fh:
        fh.write(build_hash)
    return path


class TestReuseFromSymlinks(Settled):
  LINKED = dict(revision="7", hash="c" * 40, install_base="/dep/arch", source="/dep/arch/zlib/1.3-7")

  def reuse(self, linked, existing=None, stage=None):
    spec = self.spec()
    with mock.patch("bits.build.reuse_symlinks.select_symlink_package", return_value=linked), \
         mock.patch("bits.build.reuse_symlinks.matching_local_install", return_value=existing), \
         mock.patch("bits.build.reuse_symlinks.stage_reused_package", side_effect=stage,
                    return_value="/w/arch/zlib/1.3-7") as self.stage, \
         mock.patch("bits.build.reuse_symlinks.stage_hook_scripts", return_value=[]), \
         mock.patch.object(build_reuse, "die_on_error") as self.die:
      return build_reuse.reuse_from_symlinks("zlib", spec, a_cfg(symlink_policy="strict"), self.args, self.work), spec

  def test_a_package_not_in_the_deployment_goes_on(self):
    settled, spec = self.reuse(None)
    self.assertFalse(settled)
    self.assertEqual(spec["revision"], "1")

  def test_one_installed_from_the_deployment_is_settled_without_staging(self):
    settled, spec = self.reuse(self.LINKED, existing="/w/arch/zlib/1.3-7")
    self.assertIs(settled, True)
    self.assertEqual((spec["revision"], spec["hash"], spec["cachedTarball"]), ("7", "c" * 40, ""))
    self.stage.assert_not_called()
    self.assertNotIn("reuse_symlinked", spec)

  def test_one_in_the_deployment_is_linked_and_settled(self):
    settled, spec = self.reuse(self.LINKED)
    self.assertIs(settled, True)
    self.assertEqual((spec["revision"], spec["reuse_symlinked"], spec["symlink_source"], spec["symlink_policy"]),
                     ("7", True, "/dep/arch/zlib/1.3-7", "strict"))

  def test_a_link_that_cannot_be_made_stops_the_build(self):
    settled, _ = self.reuse(self.LINKED, stage=OSError("read-only"))
    self.die.assert_called_once()
    self.assertIn("Cannot symlink package zlib: read-only", self.die.call_args.args[1])
    self.assertFalse(settled)


class TestReuseFromOverlay(Settled):
  def reuse(self, module="zlib/1.3-7", spec=None, **cfg):
    spec = spec or self.spec(remote_revision_hash="r" * 40)
    cfg = a_cfg(**dict(dict(reuse_overlay="/overlay", build_local=None, reuse_policy="strict"), **cfg))
    with mock.patch("bits.cvmfs.importer.overlay_reuse_module", return_value=module) as self.asked:
      return build_reuse.reuse_from_overlay(spec, cfg, self.args, self.work), spec

  def test_a_module_of_the_overlay_settles_the_package(self):
    settled, spec = self.reuse()
    self.assertIs(settled, True)
    self.assertEqual((spec["reuse_module_id"], spec["revision"], spec["hash"], spec["cachedTarball"]),
                     ("zlib/1.3-7", "7", "r" * 40, ""))
    self.assertEqual(self.asked.call_args.kwargs, {"want_hash": "r" * 40, "want_version": "1.3"})

  def test_relaxed_reuse_asks_for_any_hash(self):
    self.assertIs(self.reuse(reuse_policy="relaxed")[0], True)
    self.assertIsNone(self.asked.call_args.kwargs["want_hash"])

  def test_no_module_no_overlay_goes_on(self):
    self.assertFalse(self.reuse(module=None)[0])
    self.assertFalse(self.reuse(reuse_overlay=None)[0])
    self.asked.assert_not_called()

  def test_what_is_never_taken_from_the_overlay(self):
    for spec, cfg in ((self.spec(remote_revision_hash="r", is_devel_pkg=True), {}),
                      (self.spec(remote_revision_hash="r", package="defaults-release"), {}),
                      (self.spec(remote_revision_hash="r"), {"build_local": "gcc,zlib"}),
                      (self.spec(), {})):                       # strict, and no hash to ask for
      self.assertFalse(self.reuse(spec=spec, **cfg)[0])
      self.asked.assert_not_called()


class TestDevelopmentPackage(Settled):
  def test_only_a_development_build_is_linked_as_latest(self):
    build_dir = os.path.join(self.work, "BUILD")
    os.makedirs(build_dir)
    spec = self.spec()
    build.link_devel_builds(spec, self.args, self.work, self.work, "mine")
    self.assertEqual((spec["old_devel_hash"], os.listdir(build_dir)), ("0", []))
    spec = self.spec(is_devel_pkg=True)
    os.makedirs(os.path.join(build_dir, self.HASH, "zlib"))
    with open(os.path.join(build_dir, self.HASH, "zlib", ".build_succeeded"), "w") as fh:
      fh.write("done\n")
    build.link_devel_builds(spec, self.args, self.work, self.work, "mine")
    self.assertEqual(spec["old_devel_hash"], "done")
    self.assertEqual([os.readlink(os.path.join(build_dir, n)) for n in ("zlib-latest", "zlib-latest-mine")],
                     [self.HASH, self.HASH])

  def test_unchanged_only_with_the_same_hashes_and_its_install_directory(self):
    spec = self.spec(is_devel_pkg=True, devel_hash="d", deps_hash="e", old_devel_hash="de")
    self.assertFalse(build.devel_package_unchanged(spec, self.args, self.work))   # nothing installed
    self.installed(spec)
    self.assertIs(build.devel_package_unchanged(spec, self.args, self.work), True)
    spec["old_devel_hash"] = "other"
    self.assertFalse(build.devel_package_unchanged(spec, self.args, self.work))
    spec.update(is_devel_pkg=False, old_devel_hash="de")
    self.assertFalse(build.devel_package_unchanged(spec, self.args, self.work))


class TestInstalled(Settled):
  def test_installed_with_the_selected_hash(self):
    spec = self.spec()
    path = self.installed(spec, self.HASH)
    self.assertIs(build_reuse.handle_already_installed(spec, self.args, self.work, self.work, self.store, path), True)
    self.assertIs(build_reuse.use_installed_or_clear(spec, self.args, self.work, self.work, self.store), True)
    self.assertTrue(os.path.isdir(path))

  def test_a_nightly_package_uploaded_from_here_expires(self):
    spec = self.spec()
    path = self.installed(spec, self.HASH)
    self.args.cvmfsTemplates = {"nightly_packages": [spec["package"]], "nightly_expire_days": 8}
    store = mock.Mock(write_store="bits-store+https://s/store", writestore_has_tarball=mock.Mock(return_value=False))
    tar = os.path.join(self.work, build_reuse.resolve_store_path("arch", self.HASH),
                       build_reuse.tarball_name(spec, "arch"))
    os.makedirs(os.path.dirname(tar))
    open(tar, "w").close()
    with mock.patch("bits.store.sync.may_upload", return_value=True), \
         mock.patch.object(build_reuse, "effective_arch", return_value="arch"):
      build_reuse.handle_already_installed(spec, self.args, self.work, self.work, store, path)
    self.assertEqual(store.upload_symlinks_and_tarball.call_args[0][0].get("store_expire_days"), 8)

  def test_another_hash_is_not_it_and_is_removed(self):
    spec = self.spec()
    path = self.installed(spec, "f" * 40)
    self.assertIs(build_reuse.handle_already_installed(spec, self.args, self.work, self.work, self.store, path), False)
    self.assertTrue(os.path.isdir(path))
    self.assertFalse(build_reuse.use_installed_or_clear(spec, self.args, self.work, self.work, self.store))
    self.assertFalse(os.path.exists(path))

  def test_a_development_package_is_never_taken_as_installed(self):
    spec = self.spec(is_devel_pkg=True)
    path = self.installed(spec, self.HASH)
    self.assertIs(build_reuse.handle_already_installed(spec, self.args, self.work, self.work, self.store, path), False)


class TestFindReusableTarball(Settled):
  def find(self, spec, fallback=False, **cfg):
    self.cfg = a_cfg(**dict(dict(store_integrity=False), **cfg))
    with mock.patch.object(build_reuse, "fetch_cached_tarball", return_value={"on disk"}) as self.fetch, \
         mock.patch.object(build_reuse, "gate_tarball_by_signature") as self.gate, \
         mock.patch.object(build_reuse, "fall_back_to_local_hash", return_value=fallback) as self.fallback, \
         mock.patch("bits.store.integrity.verify_tarball_checksum") as self.integrity:
      return build_reuse.find_reusable_tarball(spec, self.args, self.cfg, self.work, self.store, self.work, None)

  def test_fetch_then_gate_then_fall_back(self):
    spec = self.spec()
    self.assertFalse(self.find(spec))
    tar_dir = os.path.join(self.work, "TARS", "arch", "store", "aa", self.HASH)
    self.fetch.assert_called_once_with(spec, self.args, self.store, tar_dir, None)
    self.gate.assert_called_once_with(spec, self.args, self.cfg, self.work, self.store, tar_dir, {"on disk"})
    self.integrity.assert_not_called()
    self.assertIs(self.find(spec, fallback=True), True)   # installed with its local hash

  def test_development_and_virtual_packages_have_no_tarball(self):
    for spec in (self.spec(is_devel_pkg=True, cachedTarball="old"),
                 self.spec(package="defaults-release", cachedTarball="old")):
      self.assertFalse(self.find(spec))
      self.assertEqual(spec["cachedTarball"], "")
      self.fetch.assert_not_called()
      self.fallback.assert_not_called()

  def test_the_integrity_ledger_is_asked_only_when_it_is_on(self):
    spec = self.spec()
    self.fetch_sets = lambda s, *a: s.update(cachedTarball="/t.tar.gz") or set()
    with mock.patch.object(build_reuse, "fetch_cached_tarball", side_effect=self.fetch_sets), \
         mock.patch.object(build_reuse, "gate_tarball_by_signature"), \
         mock.patch.object(build_reuse, "fall_back_to_local_hash", return_value=False), \
         mock.patch("bits.store.integrity.verify_tarball_checksum") as integrity:
      build_reuse.find_reusable_tarball(spec, self.args, a_cfg(store_integrity=False), self.work, self.store, self.work, None)
      integrity.assert_not_called()
      build_reuse.find_reusable_tarball(spec, self.args, a_cfg(store_integrity=True), self.work, self.store, self.work, None)
      integrity.assert_called_once_with(spec, self.work, "arch", "/t.tar.gz")


class TestFetchCachedTarball(Settled):
  def fetch(self, spec, here=()):
    tar_dir = os.path.join(self.work, "TARS", "arch", "store", "aa", self.HASH)
    os.makedirs(tar_dir)
    for name in here:
      open(os.path.join(tar_dir, name), "w").close()
    self.store.fetch_tarball.side_effect = lambda s: open(os.path.join(tar_dir, "new.tar.gz"), "w").close()
    with mock.patch.object(build_reuse, "_select_cached_tarball", side_effect=lambda t, *a: sorted(t)[0] if t else ""):
      return build_reuse.fetch_cached_tarball(spec, self.args, self.store, tar_dir, None), tar_dir

  def test_the_store_is_asked_and_what_was_here_before_is_returned(self):
    spec = self.spec()
    before, tar_dir = self.fetch(spec)
    self.assertEqual((before, spec["cachedTarball"]), (set(), os.path.join(tar_dir, "new.tar.gz")))

  def test_a_store_tarball_refused_in_this_run_is_not_fetched_again(self):
    spec = self.spec(store_tarball_refused=True)
    before, tar_dir = self.fetch(spec, here=["mine.tar.gz"])
    self.store.fetch_tarball.assert_not_called()
    self.assertEqual((before, spec["cachedTarball"]),
                     ({os.path.join(tar_dir, "mine.tar.gz")}, os.path.join(tar_dir, "mine.tar.gz")))


class TestGateTarballBySignature(Settled):
  TARBALL = "/w/TARS/arch/store/aa/t.tar.gz"

  def gate(self, signed=True, packed=False, index=None, sha="good", on_disk=()):
    spec = self.spec(cachedTarball=self.TARBALL)
    self.store.verified_private.return_value = None
    with mock.patch.object(build_reuse.packed_ledger, "packed_here", return_value=packed), \
         mock.patch.object(build_reuse.packed_ledger, "quarantine", return_value="/aside") as self.aside, \
         mock.patch.object(build_reuse, "trusted_reuse_index", return_value=index or {}), \
         mock.patch.object(build_reuse, "compute_checksum_file", return_value=sha), \
         mock.patch.object(build_reuse, "_file_id", return_value="id"), \
         mock.patch.object(build_reuse, "warning"), mock.patch.object(build_reuse, "info"), \
         mock.patch.object(build_reuse, "_select_cached_tarball", return_value=""):
      build_reuse.gate_tarball_by_signature(spec, self.args, a_cfg(require_signed_reuse=signed), self.work,
                                      self.store, os.path.dirname(self.TARBALL), set(on_disk))
    return spec

  def test_without_signed_reuse_the_tarball_stays(self):
    spec = self.gate(signed=False, packed=True)
    self.assertEqual((spec["cachedTarball"], spec["_packed_earlier"]), (self.TARBALL, True))
    self.assertNotIn("_tarball_vouched", spec)

  def test_packed_here_needs_no_manifest(self):
    spec = self.gate(packed=True)
    self.assertEqual((spec["cachedTarball"], spec["_tarball_vouched"]), (self.TARBALL, True))

  def test_a_manifest_with_its_checksum_vouches_for_it(self):
    spec = self.gate(index={("arch", self.HASH): "good"})
    self.assertEqual((spec["cachedTarball"], spec["_tarball_vouched"], spec["_checked_tarball"]),
                     (self.TARBALL, True, ("id", "good")))
    self.aside.assert_not_called()

  def test_another_checksum_or_no_entry_sets_it_aside(self):
    for index, note in (({("arch", self.HASH): "other"}, "store tarball differs from the certified one"),
                        ({("arch", "e" * 40): "good"}, "store tarball not certified")):
      spec = self.gate(index=index)
      self.assertEqual((spec["cachedTarball"], spec["reuse_note"], spec["store_tarball_refused"]), ("", note, True))
      self.aside.assert_called_once_with(self.work, self.TARBALL)
      self.assertNotIn("_tarball_vouched", spec)

  def test_one_that_was_here_before_the_fetch_is_asked_from_the_store_once(self):
    spec = self.gate(index={("arch", "e" * 40): "good"}, on_disk=[self.TARBALL])
    self.store.fetch_tarball.assert_called_once_with(spec)
    self.assertNotIn("store_tarball_refused", spec)


class TestFallBackToLocalHash(Settled):
  def fall_back(self, spec, installed=False):
    with mock.patch.object(build_reuse, "create_version_link"), \
         mock.patch.object(build_reuse, "handle_already_installed", return_value=installed) as self.handled:
      return build_reuse.fall_back_to_local_hash(spec, self.args, self.work, self.work, self.store)

  def policy_spec(self):
    return self.spec(_revision_policy_hash_injected=True, local_revision_hash=self.LOCAL)

  def test_nothing_changes_without_the_policy_or_with_a_tarball(self):
    for spec in (self.spec(), dict(self.policy_spec(), cachedTarball="/t.tar.gz")):
      self.assertFalse(self.fall_back(spec))
      self.assertEqual(spec["hash"], self.HASH)
      self.handled.assert_not_called()

  def test_installed_with_the_local_hash_settles_the_package(self):
    spec = self.policy_spec()
    self.assertIs(self.fall_back(spec, installed=True), True)
    self.assertEqual((spec["hash"], spec["revision"]), (self.LOCAL, self.LOCAL))

  def test_otherwise_its_install_directory_is_cleared_and_it_is_built(self):
    spec = self.policy_spec()
    path = self.installed(dict(spec, revision=self.LOCAL), "old")
    self.assertFalse(self.fall_back(spec))
    self.assertEqual(self.handled.call_args.args[-1], path)
    self.assertFalse(os.path.exists(path))


class TestRequeueSkippedDependencies(Settled):
  def requeue(self, planned, tarball="", skipped=("cmake",)):
    spec = self.spec(cachedTarball=tarball, remote_hashes=["r"])
    self.specs = {"zlib": spec, "cmake": dict(hash="h", revision="1", not_needed=True, package="cmake")}
    self.ctx = Namespace(skipped=set(skipped), planned={"zlib": planned}, full_order=["cmake", "gcc", "zlib"],
                         build_order=["ROOT"])
    with mock.patch.object(build_reuse._plan, "needed", return_value={"cmake", "zlib"}), \
         mock.patch("bits.store.cache.StoreCache") as self.cache, \
         mock.patch("bits.store.cache.store_id", return_value="s"), \
         mock.patch.object(build_reuse, "warning"):
      return build_reuse.requeue_skipped_dependencies("zlib", spec, self.specs, self.args, self.work, self.store, self.ctx)

  def test_what_the_plan_skipped_comes_back_before_the_package(self):
    self.assertIs(self.requeue(build_reuse._plan.REMOTE), True)
    self.assertEqual((self.ctx.build_order, self.ctx.skipped), (["cmake", "zlib", "ROOT"], set()))
    self.assertEqual(self.specs["cmake"], {"package": "cmake"})
    self.cache.return_value.forget.assert_called_once_with("arch", ["r"])   # asked for again next time

  def test_nothing_comes_back_for_a_package_that_is_reused_or_was_to_be_built(self):
    for planned, tarball, skipped in ((build_reuse._plan.REMOTE, "/t.tar.gz", ("cmake",)),
                                      (build_reuse._plan.BUILD, "", ("cmake",)),
                                      (build_reuse._plan.LOCAL_TARBALL, "", ())):
      self.assertFalse(self.requeue(planned, tarball, skipped))
      self.assertEqual(self.ctx.build_order, ["ROOT"])
      self.cache.return_value.forget.assert_not_called()


if __name__ == "__main__":
  unittest.main()
