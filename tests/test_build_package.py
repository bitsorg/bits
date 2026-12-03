# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The steps of building one package that build_one_package calls."""

import os
import shutil
import tempfile
import unittest
from argparse import Namespace
from unittest import mock

from bits_helpers import build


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
    with mock.patch.object(build.pypi_index, "build_environment", return_value=[]):
      pairs, bits_dir, cli_names, as_dict = build.package_environment(
          spec, {"zlib": spec}, args or some_args(), a_cfg(**cfg), mock.Mock(writeStore=""), main,
          "raw", "", tarball, "")
    return dict(pairs), pairs, bits_dir, cli_names, as_dict

  def test_the_package_and_its_dependencies(self):
    env, pairs, bits_dir, _, as_dict = self.env()
    self.assertEqual((env["PKGNAME"], env["PKGVERSION"], env["PKGREVISION"], env["PKGHASH"]),
                     ("zlib", "1.3", "1", "h" * 40))
    self.assertEqual((env["ARCHITECTURE"], env["EFFECTIVE_ARCHITECTURE"]), ("raw", "arch"))
    self.assertEqual((env["REQUIRES"], env["FULL_REQUIRES"], env["BUILD_FAMILY"]),
                     ("defaults-release", "defaults-release", "release"))
    self.assertEqual((env["SOURCE_COUNT"], env["PATCH_COUNT"], env["CACHED_TARBALL"]), ("0", "0", ""))
    self.assertEqual(env["BITS_SCRIPT_DIR"], bits_dir)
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

  def test_tests_run_for_the_top_package_only(self):
    args = some_args(runTests=True, testRunId="7-7")
    self.assertEqual(self.env(args=args)[0]["BITS_RUN_TESTS"], "")
    env = self.env(args=args, main="zlib")[0]
    self.assertEqual((env["BITS_RUN_TESTS"], env["BITS_TEST_RUN_ID"]), ("1", "7-7"))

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
    with mock.patch.object(build, "wrap_build_command", side_effect=lambda c, *a, **k: "W " + c) as wrap, \
         mock.patch.object(build, "build_work_dir", return_value="/w"):
      command = build.package_build_command(spec, {"zlib": spec}, some_args(), a_cfg(),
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
    with mock.patch.object(build, "wrap_build_command", side_effect=lambda c, *a, **k: c), \
         mock.patch.object(build, "build_work_dir", return_value="/w"):
      command = build.package_build_command(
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
    with mock.patch.object(build, "generate_initdotsh", return_value=": init"), \
         mock.patch.object(build, "create_provenance_info", return_value="{}"), \
         mock.patch.object(build, "checkout_sources") as self.checkout, \
         mock.patch.object(build, "checksum_enforcement_mode", return_value="warn"):
      return build.prepare_build_script("zlib", spec, {"zlib": spec}, args, a_cfg(), {},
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


if __name__ == "__main__":
  unittest.main()
