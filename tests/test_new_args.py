# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Regression tests for newly added CLI arguments.

Covers:
  - bits cleanup subparser: defaults and explicit values
  - bits build --cvmfs-prefix: refused (removed)
  - bits publish --no-relocate: refused (removed)
  - Backward compatibility: omitting new flags leaves existing defaults unchanged
"""
import os
import sys
import types
import unittest
from unittest.mock import patch

from bits.args import parse_args, _parse_flavours
from bits.recipes.matchers import filter_by_architecture_defaults

# Shared architecture that passes validation checks.
_ARCH = "slc7_x86-64"


def _parse(argv):
    """Parse *argv* (list of strings, without the program name) and return args."""
    sys.argv = ["bits"] + argv
    args, _ = parse_args()
    return args


def _parse_with_docker(argv):
    """Like _parse() but pretends docker is installed (for --docker tests)."""
    sys.argv = ["bits"] + argv
    # subprocess.getstatusoutput("which docker") returns (0, path) when docker
    # is found.  We mock it so tests pass even on machines without docker.
    with patch("bits.args.commands.getstatusoutput", return_value=(0, "/usr/bin/docker")), \
         patch("bits.args._is_rootless_podman", return_value=False):
        args, _ = parse_args()
    return args


class TestShorthandTest(unittest.TestCase):
    """bits test is bits build --retest, which implies --run-tests."""

    def test_test_is_build_with_retest(self):
        args = _parse(["test", "zlib", "--defaults", "release"])
        self.assertEqual((args.action, args.pkgname, args.retest), ("build", ["zlib"], True))   # tests: implied
        self.assertFalse(_parse(["build", "zlib"]).retest)
        self.assertEqual(_parse(["build", "test"]).pkgname, ["test"])   # a package named test
        args = _parse(["-c", "dist", "-w", "sw", "test", "zlib"])          # options before it
        self.assertEqual((args.action, args.pkgname, args.retest), ("build", ["zlib"], True))
        args = _parse(["-d", "test", "zlib"])                             # a global option before it
        self.assertEqual((args.action, args.debug, args.retest), ("build", True, True))


class CleanupSubparserTest(unittest.TestCase):
    """bits prune subparser is registered (renamed from cleanup) with correct defaults."""

    def test_action_is_prune(self):
        args = _parse(["prune"])
        self.assertEqual(args.action, "prune")

    def test_cleanup_alias_forwards_to_prune(self):
        # 'cleanup' is a deprecated alias that warns and forwards to 'prune'.
        with self.assertLogs("bits", "WARNING") as warned:
            args = _parse(["cleanup"])
        self.assertEqual(args.action, "prune")
        self.assertEqual(warned.records[0].getMessage(),
                         "'bits cleanup' is deprecated; use 'bits prune'")

    def test_defaults(self):
        args = _parse(["prune"])
        self.assertEqual(args.maxAgeDays, 7.0)
        self.assertIsNone(args.minFreeGb)
        self.assertFalse(args.diskPressureOnly)
        self.assertFalse(args.dryRun)
        self.assertEqual(args.workDir, "sw")

    def test_max_age(self):
        args = _parse(["cleanup", "--max-age", "14"])
        self.assertEqual(args.maxAgeDays, 14.0)

    def test_min_free(self):
        args = _parse(["cleanup", "--min-free", "100"])
        self.assertEqual(args.minFreeGb, 100.0)

    def test_disk_pressure_only(self):
        args = _parse(["cleanup", "--disk-pressure-only"])
        self.assertTrue(args.diskPressureOnly)

    def test_dry_run_short(self):
        args = _parse(["cleanup", "-n"])
        self.assertTrue(args.dryRun)

    def test_dry_run_long(self):
        args = _parse(["cleanup", "--dry-run"])
        self.assertTrue(args.dryRun)

    def test_work_dir_override(self):
        args = _parse(["cleanup", "--work-dir", "/data/alice/sw"])
        self.assertEqual(args.workDir, "/data/alice/sw")

    def test_architecture_override(self):
        args = _parse(["cleanup", "--architecture", _ARCH])
        self.assertEqual(args.architecture, _ARCH)

    def test_combined_flags(self):
        args = _parse([
            "cleanup",
            "--max-age", "3",
            "--min-free", "75",
            "--dry-run",
            "--work-dir", "/data/lhcb/sw",
        ])
        self.assertEqual(args.maxAgeDays, 3.0)
        self.assertEqual(args.minFreeGb, 75.0)
        self.assertTrue(args.dryRun)
        self.assertEqual(args.workDir, "/data/lhcb/sw")


class PercentAndManifestShapeTest(unittest.TestCase):
    """A % in a path, or a manifest that is not an object: an answer, not a traceback."""

    def test_percent_in_reference_sources(self):
        # NEGATIVE CONTROL: format it with % again and this is a ValueError.
        args = _parse(["build", "--force-unknown-architecture", "-a", _ARCH,
                       "--reference-sources", "/data/100%/MIRROR", "ROOT"])
        self.assertEqual(args.referenceSources, "/data/100%/MIRROR")
        args = _parse(["build", "--force-unknown-architecture", "-a", _ARCH, "ROOT"])
        self.assertEqual(args.referenceSources, "sw/MIRROR")

    def test_from_manifest_that_is_a_list(self):
        import json, tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(["ROOT"], fh)
        self.addCleanup(os.unlink, fh.name)
        import contextlib, io
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
            _parse(["build", "--force-unknown-architecture", "-a", _ARCH,
                    "--from-manifest", fh.name, "ROOT"])
        self.assertIn("not a build manifest", err.getvalue())

    def _manifest(self, data):
        import json, tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(data, fh)
        self.addCleanup(os.unlink, fh.name)
        return fh.name

    def test_from_manifest_names_the_packages(self):
        # NEGATIVE CONTROL: with PACKAGE required by argparse (nargs="+") this is
        # "the following arguments are required: PACKAGE" before the manifest is read.
        base = ["build", "--force-unknown-architecture", "-a", _ARCH]
        name = self._manifest({"requested_packages": ["ROOT", "Geant4"]})
        self.assertEqual(_parse(base + ["--from-manifest", name]).pkgname, ["ROOT", "Geant4"])
        # a PACKAGE given replaces the manifest's
        self.assertEqual(_parse(base + ["--from-manifest", name, "zlib"]).pkgname, ["zlib"])

    def test_build_without_a_package_is_refused(self):
        import contextlib, io
        err = io.StringIO()
        with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(err):
            _parse(["build", "--force-unknown-architecture", "-a", _ARCH])
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("required: PACKAGE", err.getvalue())
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
            _parse(["build", "--force-unknown-architecture", "-a", _ARCH,
                    "--from-manifest", self._manifest({"requested_packages": []})])
        self.assertIn("no 'requested_packages'", err.getvalue())


class BuildCvmfsPrefixRemovedTest(unittest.TestCase):
    """bits build --cvmfs-prefix is gone; system: cvmfs_prefix (the CVMFS layout) is not."""

    def test_cvmfs_prefix_is_refused(self):
        with self.assertRaises(SystemExit):
            _parse(["build", "--force-unknown-architecture", "-a", _ARCH,
                    "--cvmfs-prefix", "/cvmfs/sft.cern.ch/lcg/releases", "ROOT"])

    def test_docker_build_without_it(self):
        args = _parse_with_docker(["build", "--force-unknown-architecture",
                                   "-a", _ARCH,
                                   "--docker-image", "registry.cern.ch/alisw/el9-builder",
                                   "ROOT"])
        self.assertFalse(hasattr(args, "cvmfsPrefix"))
        self.assertTrue(args.docker)

class OptionsThatDidNothingRemovedTest(unittest.TestCase):
    """bits deps --docker/-e and bits brew --defaults were accepted and ignored."""

    def test_they_are_refused(self):
        # NEGATIVE CONTROL: they parsed, and the checks still ran on this host.
        import contextlib, io
        for argv in (["deps", "--docker", "ROOT"], ["deps", "-e", "A=1", "ROOT"],
                     ["deps", "--docker-image", "img", "ROOT"], ["brew", "--defaults", "o2"]):
            err = io.StringIO()
            with self.subTest(argv=argv), self.assertRaises(SystemExit), \
                 contextlib.redirect_stderr(err):
                _parse(argv + ["-a", _ARCH])
            self.assertIn("unrecognized arguments", err.getvalue())

    def test_what_they_take_still_parses(self):
        self.assertEqual(_parse(["deps", "-a", _ARCH, "--defaults", "o2", "ROOT"]).package, "ROOT")
        self.assertEqual(_parse(["brew", "-a", _ARCH, "-o", "-"]).output, "-")


class PublishNoRelocateRemovedTest(unittest.TestCase):
    """bits publish --no-relocate is gone: a --cvmfs-prefix build is relocated too."""

    def test_no_relocate_is_refused(self):
        with self.assertRaises(SystemExit):
            _parse(["publish", "ROOT",
                    "--cvmfs-target", "/cvmfs/sft.cern.ch/lcg/releases/ROOT/6.32.0",
                    "--prepub-url", "https://prepub.example.org",
                    "-a", _ARCH, "--no-relocate"])

    def test_existing_publish_args(self):
        args = _parse(["publish", "ROOT", "6.32.0-1",
                       "--cvmfs-target", "/cvmfs/sft.cern.ch/lcg/releases/ROOT/6.32.0",
                       "--prepub-url", "https://prepub.example.org",
                       "-a", _ARCH,
                       "--scratch-dir", "/tmp/bits-scratch"])
        self.assertEqual(args.workDir, "sw")
        self.assertEqual(args.scratchDir, "/tmp/bits-scratch")


class AutoResourcesFlagTest(unittest.TestCase):
    """--auto-resources opts in to the measurement-driven --builders scheduler."""

    def test_off_by_default(self):
        args = _parse(["build", "-a", _ARCH, "--builders", "8", "LCG"])
        self.assertFalse(getattr(args, "autoResources", False))

    def test_enabled_with_flag(self):
        args = _parse(["build", "-a", _ARCH, "--builders", "8",
                       "--auto-resources", "LCG"])
        self.assertTrue(args.autoResources)

    def test_independent_of_explicit_resource_flags(self):
        # --resources keeps its own default (None) and is unaffected.
        args = _parse(["build", "-a", _ARCH, "--builders", "8", "LCG"])
        self.assertIsNone(args.resources)

    # finalise_args downgrades resourceMonitoring to False when psutil is not
    # importable, so the "enabled" cases stub psutil into sys.modules to stay
    # deterministic on hosts that don't have it installed.
    def test_resource_monitoring_on_by_default_parallel(self):
        # --builders > 1 enables per-package resource monitoring by default.
        with patch.dict(sys.modules, {"psutil": types.ModuleType("psutil")}):
            args = _parse(["build", "-a", _ARCH, "--builders", "8", "LCG"])
        self.assertTrue(args.resourceMonitoring)

    def test_without_psutil_monitoring_is_off_and_said(self):
        with patch.dict(sys.modules, {"psutil": None}), \
             self.assertLogs("bits", "WARNING") as warned:        # psutil None: its import fails
            args = _parse(["build", "-a", _ARCH, "--builders", "8", "LCG"])
        self.assertFalse(args.resourceMonitoring)
        self.assertEqual([r.getMessage() for r in warned.records],
                         ["Unable to use psutil. Disabling resource monitoring"])

    def test_resource_monitoring_off_by_default_serial(self):
        # Serial builds (--builders 1, the default) leave monitoring off.
        args = _parse(["build", "-a", _ARCH, "LCG"])
        self.assertFalse(args.resourceMonitoring)

    def test_resource_monitoring_explicit_opt_out(self):
        # --no-resource-monitoring disables it even in parallel mode.
        args = _parse(["build", "-a", _ARCH, "--builders", "8",
                       "--no-resource-monitoring", "LCG"])
        self.assertFalse(args.resourceMonitoring)

    def test_resource_monitoring_explicit_opt_in_serial(self):
        # --resource-monitoring forces it on even for a serial build.
        with patch.dict(sys.modules, {"psutil": types.ModuleType("psutil")}):
            args = _parse(["build", "-a", _ARCH, "--resource-monitoring", "LCG"])
        self.assertTrue(args.resourceMonitoring)

    def test_resource_monitoring_downgraded_without_psutil(self):
        # Without psutil, even an explicit request is downgraded to False.
        with patch.dict(sys.modules, {"psutil": None}):
            args = _parse(["build", "-a", _ARCH, "--resource-monitoring", "LCG"])
        self.assertFalse(args.resourceMonitoring)


class FlavourFlagTest(unittest.TestCase):
    """--flavour parsing and how flavours gate (?NAME) conditional requires."""

    def test_parse_forms(self):
        # bare -> true, !name -> false, name=value -> value
        self.assertEqual(_parse_flavours(["cuda", "!debug", "onnx=cpu"]),
                         {"cuda": "true", "debug": "false", "onnx": "cpu"})

    def test_parse_comma_and_precedence(self):
        # comma-separated within one token; later entry wins on a repeated name
        self.assertEqual(_parse_flavours(["cuda,onnx=cpu", "onnx=gpu"]),
                         {"cuda": "true", "onnx": "gpu"})

    def test_parse_trims_and_skips_empty(self):
        self.assertEqual(_parse_flavours([" cuda , ", "a = b", ""]),
                         {"cuda": "true", "a": "b"})

    def test_cli_end_to_end(self):
        args = _parse(["build", "-a", _ARCH, "--flavour", "cuda",
                       "--flavour", "onnx=cpu,debug=off", "key4hep"])
        self.assertEqual(args.flavours, {"cuda": "true", "onnx": "cpu", "debug": "off"})

    def test_default_empty(self):
        args = _parse(["build", "-a", _ARCH, "key4hep"])
        self.assertEqual(args.flavours, {})

    def test_flavour_gates_conditional_require(self):
        # A flavour in the vars dict activates "(?cuda)"; absent/falsey excludes it.
        reqs = ["ROOT", "cudnn:(?cuda)"]
        on = list(filter_by_architecture_defaults(_ARCH, ["dev"], reqs, _parse_flavours(["cuda"])))
        self.assertIn("cudnn", on)
        off = list(filter_by_architecture_defaults(_ARCH, ["dev"], reqs, _parse_flavours(["!cuda"])))
        self.assertNotIn("cudnn", off)
        none = list(filter_by_architecture_defaults(_ARCH, ["dev"], reqs, {}))
        self.assertNotIn("cudnn", none)


class BackwardCompatBuildTest(unittest.TestCase):
    """Existing build argument combinations are completely unaffected."""

    def test_plain_build(self):
        args = _parse(["build", "--force-unknown-architecture", "-a", _ARCH, "ROOT"])
        self.assertIsNone(getattr(args, "cvmfsPrefix", None))
        self.assertFalse(args.docker)
        self.assertFalse(args.containerUseWorkDir)

    def test_docker_build(self):
        args = _parse_with_docker(["build", "-a", _ARCH,
                                   "--docker", "ROOT"])
        self.assertTrue(args.docker)
        self.assertIsNone(getattr(args, "cvmfsPrefix", None))

    def test_container_use_workdir(self):
        args = _parse_with_docker(["build", "-a", _ARCH,
                                   "--docker", "--container-use-workdir", "ROOT"])
        self.assertTrue(args.containerUseWorkDir)
        self.assertIsNone(getattr(args, "cvmfsPrefix", None))


class RemoteStoreUnificationTest(unittest.TestCase):
    """--remote-store is the canonical store flag; --store is a deprecated alias."""

    def test_remote_store_sets_dest(self):
        args = _parse(["publish", "--remote-store", "b3://mybucket"])
        self.assertEqual(args.publishStore, "b3://mybucket")

    def test_store_alias_sets_dest(self):
        args = _parse(["publish", "--store", "b3://mybucket"])
        self.assertEqual(args.publishStore, "b3://mybucket")

    def test_store_alias_warns(self):
        with patch("bits.log.warning") as w:
            _parse(["publish", "--store", "b3://x"])
        self.assertTrue(w.called)

    def test_cern_s3_path_style_store_normalised(self):
        args = _parse(["build", "zlib", "-a", _ARCH,
                       "--remote-store", "https://s3.cern.ch/bkt::rw"])
        self.assertEqual(args.remote_store, "https://s3.cern.ch/swift/v1/bkt")
        self.assertEqual(args.write_store, "https://s3.cern.ch/swift/v1/bkt")
        args = _parse(["doctor", "--remote-store", "https://s3.cern.ch/bkt"])
        self.assertEqual(args.remote_store, "https://s3.cern.ch/swift/v1/bkt")

    def test_remote_store_does_not_warn(self):
        with patch("bits.log.warning") as w:
            _parse(["publish", "--remote-store", "b3://x"])
        self.assertFalse(w.called)

    def test_default_is_default_s3_store(self):
        from bits.args import DEFAULT_S3_STORE
        args = _parse(["publish"])
        self.assertEqual(args.publishStore, DEFAULT_S3_STORE)

    def test_cleanup_store_default_stays_none(self):
        args = _parse(["cleanup"])
        self.assertIsNone(args.retainStore)

    def test_cleanup_remote_store_sets_dest(self):
        args = _parse(["cleanup", "--remote-store", "b3://b"])
        self.assertEqual(args.retainStore, "b3://b")


class PublishToRemovalTest(unittest.TestCase):
    """`bits publish` is CVMFS-only; `--to` and `--write-store` are
    gone (the S3-store write moved to `bits store upload`)."""

    def test_to_flag_rejected(self):
        with self.assertRaises(SystemExit):
            _parse(["publish", "--to", "s3"])

    def test_write_store_flag_rejected(self):
        with self.assertRaises(SystemExit):
            _parse(["publish", "--write-store", "b3://x"])

    def test_bare_publish_still_parses(self):
        # The bulk-manifest community path (`bits publish` / --from-manifest) stays.
        args = _parse(["publish"])
        self.assertFalse(hasattr(args, "publishTo"))


class BuildersParallelTest(unittest.TestCase):
    """--parallel/--builders: no flag => serial (1), bare => 4, explicit => N."""

    def test_no_flag_serial(self):
        args = _parse(["build", "-a", _ARCH, "ROOT"])
        self.assertEqual(args.builders, 1)

    def test_parallel_bare_before_package(self):
        args = _parse(["build", "-a", _ARCH, "--parallel", "ROOT"])
        self.assertEqual(args.builders, 4)
        self.assertEqual(args.pkgname, ["ROOT"])

    def test_parallel_bare_after_package(self):
        args = _parse(["build", "-a", _ARCH, "ROOT", "--parallel"])
        self.assertEqual(args.builders, 4)

    def test_parallel_with_number(self):
        args = _parse(["build", "-a", _ARCH, "--parallel", "8", "ROOT"])
        self.assertEqual(args.builders, 8)
        self.assertEqual(args.pkgname, ["ROOT"])

    def test_builders_alias_with_number(self):
        args = _parse(["build", "-a", _ARCH, "--builders", "2", "ROOT"])
        self.assertEqual(args.builders, 2)

    def test_builders_bare(self):
        args = _parse(["build", "-a", _ARCH, "ROOT", "--builders"])
        self.assertEqual(args.builders, 4)

    def test_parallel_bare_two_packages(self):
        args = _parse(["build", "-a", _ARCH, "--parallel", "ROOT", "GEANT4"])
        self.assertEqual(args.builders, 4)
        self.assertEqual(args.pkgname, ["ROOT", "GEANT4"])


class RenameAliasesTest(unittest.TestCase):
    """Canonical flag names with deprecated aliases that still work and warn."""

    def test_prefer_system_canonical(self):
        args = _parse(["build", "-a", _ARCH, "--prefer-system", "ROOT"])
        self.assertTrue(args.preferSystem)

    def test_prefer_system_canonical_silent(self):
        with patch("bits.log.warning") as w:
            _parse(["build", "-a", _ARCH, "--prefer-system", "ROOT"])
        self.assertFalse(w.called)

    def test_always_prefer_system_alias_warns(self):
        with patch("bits.log.warning") as w:
            args = _parse(["build", "-a", _ARCH, "--always-prefer-system", "ROOT"])
        self.assertTrue(args.preferSystem)
        self.assertTrue(w.called)

    def test_force_overwrite_canonical(self):
        args = _parse(["import", "--force-overwrite"])
        self.assertTrue(args.importForce)

    def test_force_alias_warns(self):
        with patch("bits.log.warning") as w:
            args = _parse(["import", "--force"])
        self.assertTrue(args.importForce)
        self.assertTrue(w.called)

    def test_release_view_canonical(self):
        args = _parse(["publish", "--release-view", "lcg",
                       "--cvmfs-target", "/cvmfs/x", "-a", _ARCH])
        self.assertEqual(args.publishView, "lcg")

    def test_view_alias_warns(self):
        with patch("bits.log.warning") as w:
            args = _parse(["publish", "--view", "lcg",
                           "--cvmfs-target", "/cvmfs/x", "-a", _ARCH])
        self.assertEqual(args.publishView, "lcg")
        self.assertTrue(w.called)

    def test_version_takes_no_architecture(self):
        with self.assertRaises(SystemExit):
            _parse(["version", "-a", _ARCH])

    def test_version_parses_plain(self):
        args = _parse(["version"])
        self.assertEqual(args.action, "version")


class SearchPathTest(unittest.TestCase):
    """--search-path seeds BITS_PATH; explicit $BITS_PATH wins."""

    def setUp(self):
        self._saved = os.environ.pop("BITS_PATH", None)

    def tearDown(self):
        os.environ.pop("BITS_PATH", None)
        if self._saved is not None:
            os.environ["BITS_PATH"] = self._saved

    def test_seeds_bits_path(self):
        _parse(["build", "-a", _ARCH, "--search-path", "lcg", "ROOT"])
        self.assertEqual(os.environ.get("BITS_PATH"), "lcg")

    def test_comma_separated(self):
        _parse(["build", "-a", _ARCH, "--search-path", "lcg,foo", "ROOT"])
        self.assertEqual(os.environ.get("BITS_PATH"), "lcg,foo")

    def test_no_flag_leaves_unset(self):
        _parse(["build", "-a", _ARCH, "ROOT"])
        self.assertIsNone(os.environ.get("BITS_PATH"))

    def test_explicit_env_wins(self):
        os.environ["BITS_PATH"] = "envwins"
        _parse(["build", "-a", _ARCH, "--search-path", "lcg", "ROOT"])
        self.assertEqual(os.environ.get("BITS_PATH"), "envwins")

    def test_dest_recorded_on_deps(self):
        args = _parse(["deps", "-a", _ARCH, "--search-path", "bar", "ROOT"])
        self.assertEqual(args.searchPath, "bar")

if __name__ == "__main__":
    unittest.main()
