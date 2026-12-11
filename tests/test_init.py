# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

from argparse import Namespace
import os
import os.path as path
import tempfile
import unittest
from unittest.mock import call, patch  # In Python 3, mock is built-in
from io import StringIO
from collections import OrderedDict

from bits.commands.init import (
    bits_init,
    init_config,
    parse_packages_definition,
    _explicit_rc_keys,
)


def dummy_exists(x):
  return {
      '/sw/MIRROR/aliroot': True,
  }.get(x, False)


CLONE_EVERYTHING = [
    call(["clone", "--origin", "upstream", "https://github.com/alisw/alidist",
          "-b", "master", "/alidist"]),
    call(["clone", "--origin", "upstream", "https://github.com/alisw/AliRoot",
          "--reference", "/sw/MIRROR/aliroot", "-b", "v5-08-00", "./AliRoot"]),
    call(("remote", "set-url", "--push", "upstream",
          "https://github.com/alisw/AliRoot"), directory="./AliRoot"),
]


class InitTestCase(unittest.TestCase):
    def test_is_group_checkout(self) -> None:
        from bits.commands.init import is_group_checkout
        self.assertTrue(is_group_checkout("stacks.bits"))
        self.assertTrue(is_group_checkout("stacks.bits@main"))
        self.assertFalse(is_group_checkout("zlib"))
        self.assertFalse(is_group_checkout("stacks.bits,zlib"))
        self.assertFalse(is_group_checkout(""))

    def test_packageDefinition(self) -> None:
      self.assertEqual(parse_packages_definition("AliRoot@v5-08-16,AliPhysics@v5-08-16-01"),
                       [{'ver': 'v5-08-16', 'name': 'AliRoot'},
                        {'ver': 'v5-08-16-01', 'name': 'AliPhysics'}])
      self.assertEqual(parse_packages_definition("AliRoot,AliPhysics@v5-08-16-01"),
                       [{'ver': '', 'name': 'AliRoot'},
                        {'ver': 'v5-08-16-01', 'name': 'AliPhysics'}])

    @patch.dict(os.environ, {"BITS_BRANDING": "aliBuild"})
    @patch("bits.commands.init.banner")
    @patch("bits.commands.init.git")
    @patch("bits.commands.init.path")
    def test_alibuild_init_no_package_checks_out_recipes(self, mock_path, mock_git, _banner) -> None:
        # `aliBuild init` with no PACKAGE clones the alidist recipes and exits.
        mock_path.exists.return_value = False  # configDir not present yet
        args = Namespace(pkgname="", configDir="alidist", dryRun=False,
                         dist={"repo": "alisw/alidist", "ver": "master"})
        bits_init(args)
        mock_git.assert_called_once_with(
            ["clone", "--origin", "upstream", "https://github.com/alisw/alidist",
             "-b", "master", "alidist"])

    @patch("bits.commands.init.banner")
    @patch("bits.commands.init.git")
    @patch("bits.commands.init.path")
    @patch("bits.recipes.repo_provider.resolve_registry_repo")
    def test_init_group_bits_checks_out_repo(self, mock_resolve, mock_path, mock_git, _banner) -> None:
        # `bits init alice.bits` resolves the group in the registry and clones it.
        mock_resolve.return_value = {"source": "bitsorg/alice.bits", "tag": "main"}
        mock_path.exists.return_value = False
        args = Namespace(pkgname="alice.bits", develPrefix=".", dryRun=False, workDir="sw",
                         referenceSources="sw/MIRROR")
        bits_init(args)
        dest = path.join(".", "alice.bits")
        mock_resolve.assert_called_once()
        # The registry is read in a scratch work dir, not in ./sw.
        lookup, _, work_dir = mock_resolve.call_args[0]
        self.assertNotEqual(work_dir, "sw")
        self.assertEqual(lookup.referenceSources, path.join(work_dir, "MIRROR"))
        self.assertEqual(args.referenceSources, "sw/MIRROR")
        mock_git.assert_called_once_with(
            ["clone", "--origin", "upstream",
             "https://github.com/bitsorg/alice.bits", "-b", "main", dest])

    @patch("bits.commands.init.git")
    @patch("bits.commands.init.os")
    @patch("bits.commands.init.path")
    @patch("bits.commands.init.get_package_list")
    @patch("bits.commands.init.parse_defaults")
    @patch("bits.build.run.fetch_repo_providers_iteratively")
    @patch("bits.build.run.load_always_on_providers")
    @patch("bits.recipes.repo_provider.resolve_registry_repo")
    def test_package_init_seeds_group_requires(self, mock_resolve, mock_always, mock_fetch,
                                               mock_parsedefaults, mock_getpkglist,
                                               mock_path, _mock_os, _mock_git) -> None:
        # `bits init -c alice.bits ROOT`: provider discovery is seeded with the
        # checked-out group's registry requires so a package in a required
        # provider repo (alidist.bits) can be found.
        mock_path.exists.return_value = True            # configDir exists
        mock_parsedefaults.return_value = (None, {}, {}, {})
        mock_resolve.return_value = {"requires": ["alidist.bits"]}
        mock_getpkglist.side_effect = SystemExit(0)     # stop after the provider phase
        args = Namespace(pkgname="ROOT", configDir="alice.bits",
                         bits_providers="https://example/p",
                         dist={"repo": "alisw/alidist", "ver": "master"},
                         develPrefix=".", referenceSources="/sw/MIRROR",
                         defaults=["release"], architecture="", dryRun=False,
                         workDir="sw", fetchRepos=False)
        with self.assertRaises(SystemExit):
            bits_init(args)
        seeded = mock_fetch.call_args.kwargs["packages"]
        self.assertIn("ROOT", seeded)
        self.assertIn("alidist.bits", seeded)

    @patch.dict(os.environ, {"BITS_BRANDING": ""})
    @patch("bits.commands.init.init_config")
    def test_plain_bits_init_no_package_writes_config(self, mock_cfg) -> None:
        # Plain `bits init` (not aliBuild) keeps the settings-writing behaviour.
        args = Namespace(pkgname="", configDir="alidist", dryRun=False, dist={})
        bits_init(args)
        mock_cfg.assert_called_once()

    @patch("bits.commands.init.info")
    @patch("bits.commands.init.path")
    @patch("bits.commands.init.os")
    def test_doDryRunInit(self, mock_os, mock_path,  mock_info) -> None:
      fake_dist = {"repo": "alisw/alidist", "ver": "master"}
      args = Namespace(
        develPrefix = ".",
        configDir = "/alidist",
        pkgname = "zlib,AliRoot@v5-08-00",
        referenceSources = "/sw/MIRROR",
        dist = fake_dist,
        defaults = ["release"],
        dryRun = True,
        fetchRepos = False,
        architecture = "slc7_x86-64",
        environment = {},
      )
      self.assertIsNone(bits_init(args))
      self.assertEqual(mock_info.mock_calls, [call('This will initialise local checkouts for %s\n--dry-run / -n specified. Doing nothing.', 'zlib,AliRoot')])

    @patch("bits.commands.init.banner")
    @patch("bits.commands.init.info")
    @patch("bits.commands.init.path")
    @patch("bits.paths.exists")
    @patch("bits.commands.init.os")
    @patch("bits.commands.init.git")
    @patch("bits.commands.init.update_reference_repo_spec")
    @patch("bits.recipes.reader.open")
    @patch("bits.commands.init.read_defaults")
    def test_doRealInit(self, mock_read_defaults, mock_open, mock_update_reference, mock_git, mock_os, mock_exists, mock_path,  mock_info, mock_banner) -> None:
      fake_dist = {"repo": "alisw/alidist", "ver": "master"}
      mock_open.side_effect = lambda x: {
        "/alidist/defaults-release.sh": StringIO("package: defaults-release\nversion: v1\n---"),
        "/alidist/aliroot.sh": StringIO("package: AliRoot\nversion: master\nsource: https://github.com/alisw/AliRoot\n---")
      }[x]
      mock_exists.side_effect = lambda x: {
        "/sw/MIRROR/aliroot": True,
        "/alidist/defaults-release.sh": True,
        "/alidist/aliroot.sh": True,
      }.get(x, False)
      mock_git.return_value = ""
      mock_path.exists.side_effect = dummy_exists
      mock_os.mkdir.return_value = None
      mock_path.join.side_effect = path.join
      mock_read_defaults.return_value = (OrderedDict({"package": "defaults-release", "disable": []}), "")
      args = Namespace(
        develPrefix = ".",
        configDir = "/alidist",
        pkgname = "AliRoot@v5-08-00",
        referenceSources = "/sw/MIRROR",
        dist = fake_dist,
        defaults = ["release"],
        dryRun = False,
        fetchRepos = False,
        architecture = "slc7_x86-64",
        environment = {},
      )
      from bits.recipes.packages import get_package_list
      with patch("bits.commands.init.get_package_list", wraps=get_package_list) as listing:
        bits_init(args)
      # The recipes are listed with the defaults' metadata, so generators get its variables.
      self.assertEqual(listing.call_args.kwargs["defaults_meta"]["package"], "defaults-release")
      self.assertEqual(mock_git.mock_calls, CLONE_EVERYTHING)
      mock_path.exists.assert_has_calls([call('.'), call('/sw/MIRROR'), call('/alidist'), call('./AliRoot')])

      # Force fetch repos
      mock_git.reset_mock()
      mock_path.reset_mock()
      args.fetchRepos = True
      bits_init(args)
      self.assertEqual(mock_git.mock_calls, CLONE_EVERYTHING)
      mock_path.exists.assert_has_calls([call('.'), call('/sw/MIRROR'), call('/alidist'), call('./AliRoot')])


class CloneTagTest(unittest.TestCase):
    """bits init PACKAGE clones the tag bits build would build (#179)."""

    def _cloned(self, recipe, variables=None, pkgname="Python"):
        """The `-b` value of the source clone for *recipe*."""
        files = {"/r/defaults-release.sh": "package: defaults-release\nversion: v1\n---",
                 "/r/python.sh": recipe}
        meta = OrderedDict({"package": "defaults-release", "disable": []})
        if variables:
            meta["variables"] = variables
        args = Namespace(develPrefix=".", configDir="/r", pkgname=pkgname,
                         referenceSources="/sw/MIRROR", dist={"repo": "x/y", "ver": ""},
                         defaults=["release"], dryRun=False, fetchRepos=False,
                         architecture="x86_64-el9", environment={})
        with patch("bits.commands.init.path") as mock_path, \
             patch("bits.paths.exists", side_effect=lambda x: x in files), \
             patch("bits.commands.init.os"), \
             patch("bits.commands.init.git", return_value="") as mock_git, \
             patch("bits.commands.init.update_reference_repo_spec"), \
             patch("bits.recipes.reader.open", side_effect=lambda x: StringIO(files[x])), \
             patch("bits.commands.init.read_defaults", return_value=(meta, "")), \
             patch("bits.commands.init.banner"), patch("bits.commands.init.warning"):
            mock_path.exists.side_effect = lambda x: x == "/r"
            mock_path.join.side_effect = path.join
            bits_init(args)
        clone = mock_git.mock_calls[0].args[0]
        return clone[clone.index("-b") + 1]

    RECIPE = "package: Python\nversion: %s\ntag: %s\nsource: https://example.org/cpython\n---"

    def test_the_version_in_the_tag_is_expanded(self):
        self.assertEqual(self._cloned(self.RECIPE % ("3.13.1", '"v%(version)s"')), "v3.13.1")

    def test_a_variable_of_the_defaults_in_the_tag(self):
        self.assertEqual(self._cloned(self.RECIPE % ("v1", '"%(release)s"'),
                                      variables={"release": "LCG_110"}), "LCG_110")

    def test_a_plain_tag_and_no_tag(self):
        self.assertEqual(self._cloned(self.RECIPE % ("v1", "v5-08-00")), "v5-08-00")
        self.assertEqual(self._cloned("package: Python\nversion: master\n"
                                      "source: https://example.org/cpython\n---"), "master")

    def test_a_version_given_wins(self):
        self.assertEqual(self._cloned(self.RECIPE % ("3.13.1", '"v%(version)s"'),
                                      pkgname="Python@mine"), "mine")


class CloneCommitTest(unittest.TestCase):
    """A tag that is a commit id is cloned and then checked out (#179): real git, no network."""

    def setUp(self):
        import subprocess
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.src = os.path.join(self.tmp, "upstream")
        run = lambda *a: subprocess.run(("git", "-C", self.src) + a, check=True,
                                        capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "init", "-q", "-b", "main", self.src], check=True)
        for name in ("one", "two"):
            run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", name)
        self.first, self.head = run("rev-parse", "HEAD~1"), run("rev-parse", "HEAD")
        run("tag", "20261106", self.first)          # a tag that could be the start of an id
        subprocess.run(["git", "clone", "-q", "--bare", self.src,
                        os.path.join(self.tmp, "MIRROR", "pkg")], check=True)
        self.recipes = os.path.join(self.tmp, "r.bits")
        os.mkdir(self.recipes)
        with open(os.path.join(self.recipes, "defaults-release.sh"), "w") as fh:
            fh.write("package: defaults-release\nversion: v1\n---\n")

    def _checked_out(self, tag, pkgname="Pkg"):
        import subprocess
        with open(os.path.join(self.recipes, "pkg.sh"), "w") as fh:
            fh.write('package: Pkg\nversion: v1\ntag: "%s"\nsource: %s\n---\n' % (tag, self.src))
        dev = tempfile.mkdtemp(dir=self.tmp)
        args = Namespace(pkgname=pkgname, configDir=self.recipes, dist={"repo": "x/y", "ver": ""},
                         develPrefix=dev, referenceSources=os.path.join(self.tmp, "MIRROR"),
                         defaults=["release"], architecture="x86_64-el9", dryRun=False,
                         fetchRepos=False)
        with patch("bits.commands.init.update_reference_repo_spec"), \
             patch("bits.commands.init.warning"), patch("bits.commands.init.banner"):
            bits_init(args)
        return subprocess.run(["git", "-C", os.path.join(dev, "Pkg"), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()

    def test_a_full_and_a_short_commit_id(self):
        self.assertEqual(self._checked_out(self.first), self.first)
        self.assertEqual(self._checked_out(self.first[:10]), self.first)

    def test_a_commit_id_given_after_the_package(self):
        self.assertEqual(self._checked_out("main", pkgname="Pkg@" + self.first), self.first)

    def test_a_name_that_is_neither_leaves_no_checkout(self):
        from bits.scm import SCMError
        with self.assertRaises(SCMError):
            self._checked_out("0123456789abcdef")
        self.assertEqual([d for d in os.listdir(self.tmp) if d.startswith("tmp")
                          and os.listdir(os.path.join(self.tmp, d))], [])

    def test_a_tag_of_digits_and_a_branch_are_cloned_as_before(self):
        self.assertEqual(self._checked_out("20261106"), self.first)
        self.assertEqual(self._checked_out("main"), self.head)


class ProvidersAsBuildTest(unittest.TestCase):
    """bits init PACKAGE loads the providers at the branches bits build would (#179)."""

    DEFAULTS = ("package: defaults-release\nversion: v1\n"
                "variables:\n  release:\n    value: main\n    export: false\n"
                "  lcg_branch:\n    value: \"%(release)s\"\n    export: false\n"
                "requires:\n  - lcg.bits\n"
                "overrides:\n  lcg.bits:\n    tag: \"%(lcg_branch)s\"\n---\n")

    def _fetched(self, branch, **more):
        """What provider discovery was given, for recipes checked out on *branch*."""
        import subprocess
        tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, tmp, True)
        recipes = os.path.join(tmp, "stacks.bits")
        os.mkdir(recipes)
        with open(os.path.join(recipes, "defaults-release.sh"), "w") as fh:
            fh.write(self.DEFAULTS)
        subprocess.run(["git", "init", "-q", "-b", branch, recipes], check=True)
        args = Namespace(pkgname="Python", configDir=recipes, bits_providers="https://example/p",
                         dist={"repo": "x/y", "ver": ""}, develPrefix=tmp,
                         referenceSources=os.path.join(tmp, "sw", "MIRROR"),
                         workDir=os.path.join(tmp, "sw"), defaults=["release"],
                         architecture="x86_64-el9", dryRun=False, fetchRepos=False, **more)
        with patch("bits.build.run.fetch_repo_providers_iteratively", return_value={}) as fetch, \
             patch("bits.build.run.load_always_on_providers", return_value={}), \
             patch("bits.recipes.repo_provider.resolve_registry_repo", return_value=None), \
             patch("bits.commands.init.get_package_list", side_effect=SystemExit(0)), \
             patch("bits.commands.init.warning"):
            with self.assertRaises(SystemExit):
                bits_init(args)
        return fetch.call_args.kwargs

    def test_the_overrides_and_the_recipes_branch_reach_discovery(self):
        got = self._fetched("LCG_110")
        self.assertEqual(got["overrides"]["lcg.bits"]["tag"], "%(lcg_branch)s")
        self.assertEqual(got["default_vars"]["release"], "LCG_110")
        self.assertIn("lcg.bits", got["packages"])

    def test_set_names_the_release(self):
        """--set release=X, as for bits build, wins over the recipes' branch."""
        got = self._fetched("main", flavours={"release": "LCG_110c"})
        self.assertEqual(got["default_vars"]["release"], "LCG_110c")

    def test_init_takes_set(self):
        import sys
        from bits.args import parse_args
        with patch.object(sys, "argv", ["bits", "init", "--set", "release=LCG_110c",
                                        "--set", "lcg_branch=dev", "Python"]), \
             patch("bits.args.cleanup_git_log"):
            args, _ = parse_args()
        self.assertEqual(args.flavours, {"release": "LCG_110c", "lcg_branch": "dev"})

    def test_on_the_trunk_the_release_is_main(self):
        self.assertEqual(self._fetched("main")["default_vars"]["release"], "main")


class RecipesFallbackTest(unittest.TestCase):
    """Cloning the --dist repository because -c has no recipes is said aloud (#179)."""

    def _warnings(self, branding):
        args = Namespace(develPrefix=".", configDir="/typo.bits", pkgname="Python",
                         referenceSources="/sw/MIRROR", dist={"repo": "alisw/alidist", "ver": ""},
                         defaults=["release"], dryRun=False, fetchRepos=False,
                         architecture="x86_64-el9")
        with patch.dict(os.environ, {"BITS_BRANDING": branding}), \
             patch("bits.commands.init.path") as mock_path, \
             patch("bits.commands.init.os.mkdir"), patch("bits.commands.init.os.makedirs"), \
             patch("bits.commands.init.git", side_effect=SystemExit(0)), \
             patch("bits.commands.init.warning") as warn:
            mock_path.exists.return_value = False
            with self.assertRaises(SystemExit):
                bits_init(args)
        return [c.args[0] % c.args[1:] for c in warn.mock_calls]

    def test_bits_says_what_it_clones_instead(self):
        (said,) = self._warnings("")
        self.assertIn("no recipes at /typo.bits: cloning alisw/alidist there", said)

    def test_alibuild_is_as_before(self):
        self.assertEqual(self._warnings("aliBuild"), [])


class ProfileTest(unittest.TestCase):
    """bits init PACKAGE follows the bits use profile; the other forms do not (#179)."""

    SAVED = ["--defaults", "gcc14::opt", "-c", "stacks.bits", "--set", "release=LCG_110"]

    def _parsed(self, *argv):
        import sys
        from bits.args import parse_args
        with patch.object(sys, "argv", ["bits", "init"] + list(argv)), \
             patch("bits.commands.use.init_args", return_value=list(self.SAVED)), \
             patch("bits.commands.use.announce") as announce, \
             patch("bits.args.cleanup_git_log"):
            args, _ = parse_args()
        return args, announce.called

    def test_a_package_takes_the_profile(self):
        args, told = self._parsed("Python")
        self.assertEqual((args.configDir, args.flavours, args.defaults[-2:]),
                         ("stacks.bits", {"release": "LCG_110"}, ["gcc14", "opt"]))
        self.assertTrue(told)

    def test_the_command_line_wins(self):
        args, _ = self._parsed("-c", "mine.bits", "--set", "release=LCG_111", "Python")
        self.assertEqual((args.configDir, args.flavours),
                         ("mine.bits", {"release": "LCG_111"}))

    def test_saving_the_profile_and_a_recipe_repository_do_not(self):
        for argv in (["--defaults", "gcc15"], [], ["stacks.bits"]):
            args, told = self._parsed(*argv)
            self.assertNotEqual(args.configDir, "stacks.bits", argv)
            self.assertFalse(told, argv)
            self.assertNotIn("config_dir", _explicit_rc_keys(args._init_explicit), argv)


def _cfg_args(**kwargs):
    """Build a minimal Namespace for init_config tests."""
    defaults = dict(
        pkgname="",
        dryRun=False,
        providers=None,
        initRemoteStore=None,
        initWriteStore=None,
        organisation=None,
        workDir="sw",
        architecture="slc9_x86-64",
        defaults=["release"],
        configDir="alidist",
        referenceSources="sw/MIRROR",
        _init_explicit=set(),
    )
    defaults.update(kwargs)
    return Namespace(**defaults)


class InitFailureTest(unittest.TestCase):
    """What stops `bits init` is a BitsError with its reason."""

    def test_a_group_the_registry_does_not_have(self):
        from bits.errors import BitsError
        args = Namespace(pkgname="nosuch.bits", dryRun=False, develPrefix=".")
        with patch("bits.recipes.repo_provider.resolve_registry_repo", return_value=None), \
             self.assertRaisesRegex(BitsError, "cannot resolve nosuch.bits in the provider registry"):
            bits_init(args)

    def test_a_directory_that_cannot_be_made(self):
        from bits.errors import BitsError
        with tempfile.TemporaryDirectory() as d:
            blocker = os.path.join(d, "file")
            open(blocker, "w").close()
            args = Namespace(pkgname="zlib", dryRun=False, dist={"repo": "a/b", "ver": "m"},
                             develPrefix=os.path.join(blocker, "sub"), referenceSources=d)
            with self.assertRaises(BitsError) as failed:
                bits_init(args)
            self.assertIn(blocker, failed.exception.message)


class ExplicitRcKeysTest(unittest.TestCase):
    """Unit tests for the _explicit_rc_keys() helper."""

    def test_long_flag_remote_store(self):
        keys = _explicit_rc_keys({"remote_store"})
        self.assertIn("remote_store", keys)

    def test_long_flag_write_store(self):
        keys = _explicit_rc_keys({"write_store"})
        self.assertIn("write_store", keys)

    def test_long_flag_providers(self):
        keys = _explicit_rc_keys({"providers"})
        self.assertIn("providers", keys)

    def test_short_flag_work_dir(self):
        keys = _explicit_rc_keys({"w"})
        self.assertIn("work_dir", keys)

    def test_short_flag_architecture(self):
        keys = _explicit_rc_keys({"a"})
        self.assertIn("architecture", keys)

    def test_short_flag_config_dir(self):
        keys = _explicit_rc_keys({"c"})
        self.assertIn("config_dir", keys)

    def test_unknown_flag_ignored(self):
        keys = _explicit_rc_keys({"foo_bar", "x"})
        self.assertEqual(keys, set())

    def test_multiple_flags(self):
        keys = _explicit_rc_keys({"remote_store", "write_store", "organisation"})
        self.assertGreaterEqual(keys, {"remote_store", "write_store", "organisation"})


class ConfigModeDispatchTest(unittest.TestCase):
    """bits_init() dispatches to init_config when no PACKAGE is given."""

    @patch("bits.commands.init.init_config")
    def test_no_package_calls_config(self, mock_cfg):
        """bits_init with empty pkgname must delegate to init_config."""
        args = _cfg_args(pkgname="", _init_explicit=set())
        bits_init(args)
        mock_cfg.assert_called_once_with(args)

    @patch("bits.commands.init.init_config")
    def test_with_package_does_not_call_config(self, mock_cfg):
        """bits_init with a PACKAGE name must NOT call init_config."""
        # We patch everything that the clone path needs so it doesn't blow up.
        args = _cfg_args(
            pkgname="AliRoot",
            dist={"repo": "alisw/alidist", "ver": "master"},
            dryRun=True,
        )
        bits_init(args)
        mock_cfg.assert_not_called()


class ConfigModeWriteTest(unittest.TestCase):
    """init_config() records a bits use (.bitsuse) profile."""

    def setUp(self):
        from bits.commands import use as bits_use
        self._bu = bits_use
        self._cwd0 = os.getcwd()
        self._tmpdir = tempfile.mkdtemp()
        self._home = tempfile.mkdtemp()
        os.chdir(self._tmpdir)
        self._patch = patch.object(bits_use, "HOME_STORE",
                                   os.path.join(self._home, "use"))
        self._patch.start()

    def tearDown(self):
        import shutil
        self._patch.stop()
        os.chdir(self._cwd0)
        shutil.rmtree(self._tmpdir, ignore_errors=True)
        shutil.rmtree(self._home, ignore_errors=True)

    def _profile(self):
        return self._bu.read_all(self._bu._read_path())

    def test_remote_store_goes_to_build(self):
        init_config(_cfg_args(initRemoteStore="https://store.example.com",
                               _init_explicit={"remote_store"}))
        self.assertEqual(self._profile().get("build"),
                         ["--remote-store", "https://store.example.com"])

    def test_write_store_goes_to_build(self):
        init_config(_cfg_args(initWriteStore="b3://mybucket/store",
                               _init_explicit={"write_store"}))
        self.assertEqual(self._profile().get("build"),
                         ["--write-store", "b3://mybucket/store"])

    def test_architecture_goes_to_common(self):
        init_config(_cfg_args(architecture="slc9_x86-64", _init_explicit={"a"}))
        self.assertEqual(self._profile().get("common"),
                         ["--architecture", "slc9_x86-64"])

    def test_work_dir_goes_to_build(self):
        init_config(_cfg_args(workDir="/opt/sw", _init_explicit={"w"}))
        self.assertEqual(self._profile().get("build"), ["--work-dir", "/opt/sw"])

    def test_defaults_go_to_common_joined_with_double_colon(self):
        init_config(_cfg_args(defaults=["release", "myproject"],
                               _init_explicit={"defaults"}))
        self.assertEqual(self._profile().get("common"),
                         ["--defaults", "release::myproject"])

    def test_only_explicit_keys_saved(self):
        init_config(_cfg_args(initRemoteStore="https://store.example.com",
                               workDir="/opt/sw",
                               _init_explicit={"remote_store"}))
        build = self._profile().get("build", [])
        self.assertIn("--remote-store", build)
        self.assertNotIn("--work-dir", build)

    def test_common_and_build_together(self):
        init_config(_cfg_args(architecture="slc9_x86-64",
                               initRemoteStore="https://store.example.com",
                               _init_explicit={"a", "remote_store"}))
        prof = self._profile()
        self.assertEqual(prof.get("common"), ["--architecture", "slc9_x86-64"])
        self.assertEqual(prof.get("build"),
                         ["--remote-store", "https://store.example.com"])

    def test_common_keeps_the_other_of_architecture_and_defaults(self):
        init_config(_cfg_args(architecture="x86_64-el9", _init_explicit={"a"}))
        init_config(_cfg_args(defaults=["release", "gcc14", "opt"], _init_explicit={"defaults"}))
        self.assertEqual(self._profile().get("common"),
                         ["--architecture", "x86_64-el9", "--defaults", "release::gcc14::opt"])
        init_config(_cfg_args(architecture="aarch64-el9", _init_explicit={"a"}))
        self.assertEqual(self._profile().get("common"),
                         ["--defaults", "release::gcc14::opt", "--architecture", "aarch64-el9"])

    def test_organisation_is_env_only_not_saved(self):
        init_config(_cfg_args(organisation="MYORG", _init_explicit={"organisation"}))
        self.assertEqual(self._profile(), {})

    def test_providers_is_env_only_not_saved(self):
        init_config(_cfg_args(providers="https://x/bits-providers",
                               _init_explicit={"providers"}))
        self.assertEqual(self._profile(), {})

    def test_dry_run_writes_nothing(self):
        init_config(_cfg_args(initRemoteStore="https://x", dryRun=True,
                               _init_explicit={"remote_store"}))
        self.assertIsNone(self._bu._read_path())


if __name__ == '__main__':
    unittest.main()
