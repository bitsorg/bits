# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for `bits cvmfs-path` (src/bits/cvmfs/path.py).

The handler loads a defaults profile and expands the group's publish-path
templates. Here the defaults loading is stubbed (parse_defaults/read_defaults and
the configDir existence check) so the tests exercise only the path resolution +
admin/user root selection, with no recipe checkout required.
"""

import io
import os
import sys
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bits.cvmfs import path as CP
from bits.recipes import repo_provider as RP


_META = {"system": {
    "prefix": "/cvmfs/test.cvmfs.io",
    "cvmfs_releases_template": "{prefix}/releases/{platform}/Packages/{pkg}/{tag}",
    "cvmfs_modules_template": "{prefix}/{platform}/Modules/modulefiles/{pkg}",
    "cvmfs_shared_path_template": "{prefix}/noarch/{pkg}/{tag}",
    "cvmfs_user_prefix": "{prefix}/user",
}}


class _Args:
    def __init__(self, **kw):
        self.configDir = "/does/not/matter"
        self.defaults = ["release"]
        self.architecture = "el9_x86-64"
        self.disable = []
        self.package = "GENIE"
        self.version = "R-3_06_02"
        self.platform = "x86_64-el9"
        self.installDir = "el9-x86_64"
        self.kind = "releases"
        self.admin = False
        self.login = ""
        self.__dict__.update(kw)


class _Parser:
    def error(self, msg):
        raise SystemExit(msg)


class CvmfsPathHandlerTest(unittest.TestCase):
    def setUp(self):
        # Stub the defaults loading so no recipe checkout is needed. The configDir
        # existence check now lives in repo_provider.resolve_config_dir, so the
        # "exists" stub is applied there.
        self._orig = (RP.exists, CP.parse_defaults, CP.read_defaults, CP._load_providers)
        RP.exists = lambda p: True
        CP.read_defaults = lambda *a, **k: ({}, "")
        CP.parse_defaults = lambda *a, **k: ("", {}, {}, _META)
        CP._load_providers = lambda a, r, d, o, t, meta: meta   # tested on its own below

    def tearDown(self):
        RP.exists, CP.parse_defaults, CP.read_defaults, CP._load_providers = self._orig

    def _run(self, **kw):
        buf = io.StringIO()
        with redirect_stdout(buf):
            CP.bits_cvmfs_path(_Args(**kw), _Parser())
        return buf.getvalue().strip()

    def test_admin_releases(self):
        self.assertEqual(
            self._run(admin=True),
            "/cvmfs/test.cvmfs.io/releases/x86_64-el9/Packages/GENIE/R-3_06_02")

    def test_user_releases(self):
        self.assertEqual(
            self._run(admin=False, login="alice"),
            "/cvmfs/test.cvmfs.io/user/alice/releases/x86_64-el9/Packages/GENIE/R-3_06_02")

    def test_admin_modules(self):
        self.assertEqual(
            self._run(admin=True, kind="modules"),
            "/cvmfs/test.cvmfs.io/x86_64-el9/Modules/modulefiles/GENIE")

    def test_admin_shared_ignores_platform(self):
        self.assertEqual(
            self._run(admin=True, kind="shared"),
            "/cvmfs/test.cvmfs.io/noarch/GENIE/R-3_06_02")

    def test_user_without_login_aborts(self):
        with self.assertRaises(SystemExit):
            self._run(admin=False, login="")

    def test_prefix_only_defaults(self):
        CP.parse_defaults = lambda *a, **k: ("", {}, {}, {"system": {"prefix": "/cvmfs/x.io"}})
        self.assertEqual(
            self._run(admin=True),
            "/cvmfs/x.io/x86_64-el9/Packages/GENIE/R-3_06_02")

    def test_no_prefix_aborts(self):
        CP.parse_defaults = lambda *a, **k: ("", {}, {}, {"system": {}})
        with self.assertRaises(SystemExit):
            self._run(admin=True)

    def test_release_segment_from_branch_or_none(self):
        # {release} comes from the config dir's branch; when git fails (not a
        # checkout) its error text must not leak into the path.
        CP.parse_defaults = lambda *a, **k: ("", {}, {}, {"system": {
            "prefix": "/cvmfs/g",
            "cvmfs_releases_template": "{prefix}/{release}/{pkg}/{tag}/{platform}"}})
        orig = CP.git
        try:
            CP.git = lambda *a, **k: (128, "fatal: not a git repository")
            self.assertEqual(self._run(admin=True),
                             "/cvmfs/g/GENIE/R-3_06_02/x86_64-el9")
            CP.git = lambda *a, **k: (0, "refs/heads/LCG_110")
            self.assertEqual(self._run(admin=True),
                             "/cvmfs/g/LCG_110/GENIE/R-3_06_02/x86_64-el9")
        finally:
            CP.git = orig

    def test_set_release_reaches_path(self):
        # --set release=... (as passed to the build) wins over the default main.
        CP.parse_defaults = lambda *a, **k: ("", {}, {}, {
            "variables": {"release": "main"},
            "system": {"prefix": "/cvmfs/g",
                       "cvmfs_releases_template": "{prefix}/{release}/{pkg}/{tag}/{platform}"}})
        self.assertEqual(self._run(admin=True, flavours={"release": "LCG_110"}),
                         "/cvmfs/g/LCG_110/GENIE/R-3_06_02/x86_64-el9")
        self.assertEqual(self._run(admin=True),
                         "/cvmfs/g/GENIE/R-3_06_02/x86_64-el9")

    def test_a_nightly_package_has_its_own_slot(self):
        CP.parse_defaults = lambda *a, **k: ("", {}, {}, {
            "variables": {"release": "main"},
            "system": {"prefix": "/cvmfs/g",
                       "cvmfs_packages_template": "{prefix}/{platform}/Packages/{pkg}/{tag}",
                       "nightly": {"packages": ["ROOT"],
                                   "path": "{prefix}/{platform}/Packages/{pkg}/{version}-{release}-{day}"}}})
        run = lambda **kw: self._run(admin=True, kind=None, day="Mon", flavours={"release": "dev"}, **kw)
        self.assertEqual(run(package="ROOT", version="master"),
                         "/cvmfs/g/x86_64-el9/Packages/ROOT/master-dev-Mon")
        self.assertEqual(run(), "/cvmfs/g/x86_64-el9/Packages/GENIE/R-3_06_02")
        with self.assertRaises(SystemExit):   # no release: master--Mon
            self._run(admin=True, kind=None, day="Mon", package="ROOT", version="master")
        with self.assertRaises(SystemExit):   # no day: master-dev-
            self._run(admin=True, kind=None, day="", flavours={"release": "dev"},
                      package="ROOT", version="master")

    def test_prefix_fallback_when_recipe_has_none(self):
        # Recipe declares no prefix; --prefix supplies it, templates default.
        CP.parse_defaults = lambda *a, **k: ("", {}, {}, {"system": {}})
        self.assertEqual(
            self._run(admin=True, prefix="/cvmfs/y.io/cms/releases"),
            "/cvmfs/y.io/cms/releases/x86_64-el9/Packages/GENIE/R-3_06_02")

    def test_arch_token_is_the_build_qualified_arch(self):
        CP.parse_defaults = lambda *a, **k: ("", {}, {}, {
            "_append_arch_qualifiers": ["-gcc14-opt"],
            "system": {"prefix": "/cvmfs/g",
                       "cvmfs_releases_template": "{prefix}/{pkg}/{version}/{arch}"}})
        self.assertEqual(self._run(admin=True, architecture="x86_64-el9"),
                         "/cvmfs/g/GENIE/R-3_06_02/x86_64-el9-gcc14-opt")

    def test_testbed_swaps_only_the_repository(self):
        # The testbed overlay keeps the group's layout under test.cvmfs.io.
        CP.parse_defaults = lambda *a, **k: ("", {}, {}, {"system": {
            "prefix": "/cvmfs/bits.cern.ch/lhcb/releases",
            "cvmfs_repository": "test.cvmfs.io",
            "cvmfs_releases_template": "{prefix}/{pkg}/{version}"}})
        self.assertEqual(self._run(admin=True, prefix="/cvmfs/test.cvmfs.io"),
                         "/cvmfs/test.cvmfs.io/lhcb/releases/GENIE/R-3_06_02")

    def test_defaults_variable_as_slot(self):
        CP.parse_defaults = lambda *a, **k: ("", {}, {}, {
            "variables": {"root_release": "master"},
            "system": {"prefix": "/cvmfs/g", "cvmfs_releases_template": "{prefix}/n/{day}/{root_release}/{pkg}"}})
        self.assertEqual(self._run(admin=True, day="Wed"), "/cvmfs/g/n/Wed/master/GENIE")
        self.assertEqual(self._run(admin=True, day="Wed", flavours={"root_release": "v6-36-02"}),
                         "/cvmfs/g/n/Wed/v6-36-02/GENIE")
        with self.assertRaises(SystemExit):
            self._run(admin=True, flavours={"root_release": "a/b"})

    def test_unknown_token_aborts(self):
        CP.parse_defaults = lambda *a, **k: ("", {}, {}, {"system": {
            "prefix": "/cvmfs/g", "cvmfs_releases_template": "{prefix}/{pkg}/{nope}"}})
        with self.assertRaises(SystemExit):
            self._run(admin=True)

    def test_default_kind_is_packages_when_the_group_has_one(self):
        CP.parse_defaults = lambda *a, **k: ("", {}, {}, {"system": {
            "prefix": "/cvmfs/g",
            "cvmfs_packages_template": "{prefix}/{arch}/{pkg}/{tag}",
            "cvmfs_releases_template": "{prefix}/releases/{pkg}/{version}/{platform}"}})
        self.assertEqual(self._run(admin=True, kind=None),
                         "/cvmfs/g/el9_x86-64/GENIE/R-3_06_02")
        self.assertEqual(self._run(admin=True, kind="releases"),
                         "/cvmfs/g/releases/GENIE/R-3_06_02/x86_64-el9")


class ProfilesFromProvidersTest(unittest.TestCase):
    """--defaults ship::gcc15::opt, with gcc15 and opt in a provider (stacks.bits)."""

    def setUp(self):
        import shutil
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.config = os.path.join(self.tmp, "ship.bits")
        self.provider = os.path.join(self.tmp, "stacks.bits")
        files = {
            (self.config, "defaults-release.sh"): "package: defaults-release\nversion: v1\n---\n",
            (self.config, "defaults-ship.sh"):
                "package: defaults-ship\nversion: v1\nsystem:\n  prefix: /cvmfs/x.io/ship\n"
                "  cvmfs_packages_template: '{prefix}/{arch}/Packages/{pkg}/{tag}'\n---\n",
            (self.provider, "defaults-gcc15.sh"):
                "package: defaults-gcc15\nversion: v1\nappend_arch: -gcc15\n---\n",
            (self.provider, "defaults-opt.sh"):
                "package: defaults-opt\nversion: v1\nappend_arch: -opt\n---\n"}
        for (d, name), text in files.items():
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, name), "w") as fh:
                fh.write(text)

    def _path(self, providers, *extra):
        from unittest import mock
        from bits.args import parse_args
        argv = ["bits", "cvmfs-path", "-c", self.config, "-w", os.path.join(self.tmp, "sw"),
                "-a", "x86_64-el9", "--defaults", "ship::gcc15::opt", "--admin",
                "--package", "FairShip", "--version", "v1"] + list(extra)
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.dict(os.environ, {"BITS_PATH": "", "BITS_PROVIDERS": ""}):
            args, parser = parse_args()
            with mock.patch("bits.build.run.providers_and_defaults", side_effect=providers):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    CP.bits_cvmfs_path(args, parser)
        return buf.getvalue().strip()

    def test_the_path_has_the_arch_the_build_publishes_under(self):
        # NEGATIVE CONTROL: without the providers the path was
        # /cvmfs/x.io/ship/x86_64-el9/Packages/FairShip/v1, which the build never publishes.
        provider = self.provider

        def load(args, packages, work_dir, reader, disable, overrides, taps, meta, parse):
            self.assertEqual(packages, ["FairShip"])
            os.environ["BITS_PATH"] = provider    # what the provider loader does
            err, overrides, taps, meta = parse(list(disable), reader, lambda *a: None,
                                               args.architecture, args.configDir)
            return overrides, taps, meta, {}, {}
        self.assertEqual(self._path(load),
                         "/cvmfs/x.io/ship/x86_64-el9-gcc15-opt/Packages/FairShip/v1")

    def test_a_profile_found_nowhere_stops_as_the_build_does(self):
        # NEGATIVE CONTROL: it was skipped without a word and the path had no -gcc15-opt.
        def nothing(args, packages, work_dir, reader, disable, overrides, taps, meta, parse):
            return overrides, taps, meta, {}, {}
        from unittest import mock

        def die(cond, msg):
            if cond:
                raise RuntimeError(msg)
        with mock.patch.object(CP, "die_on_error", side_effect=die), \
             self.assertRaisesRegex(RuntimeError, "^No defaults-gcc15/defaults-opt.sh found"):
            self._path(nothing)


if __name__ == "__main__":
    unittest.main()
