# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

from argparse import Namespace
import glob
import os
import os.path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
# Assuming you are using the mock library to ... mock things
from unittest.mock import call, patch, MagicMock, DEFAULT
from io import StringIO
from collections import OrderedDict

from bits.utilities import resolve_tag, resolve_store_path
from bits.recipes.reader import parse_recipe
from bits.build.run import (bits_build, build_one_package, _BuildLoopCtx, enter_target,
                                latest_alias_note)
from bits import plan
from bits.hashing import store_hashes
from bits.build.initdotsh import generate_initdotsh

# Determine architecture based on platform
def get_test_architecture():
    if sys.platform == 'darwin':
        machine = platform.machine()
        if machine == 'arm64':
            return 'osx_arm64'
        else:
            return 'osx_x86-64'
    else:
        return 'slc7_x86-64'

TEST_ARCHITECTURE = os.environ.get('ARCHITECTURE', get_test_architecture())


TEST_DEFAULT_RELEASE = """\
package: defaults-release
version: v1
---
: this line should trigger a warning
"""
TEST_DEFAULT_RELEASE_BUILD_HASH = "27ce49698e818e8efb56b6eff6dd785e503df341"

TEST_ZLIB_RECIPE = """\
package: zlib
version: v1.3.1
source: https://github.com/madler/zlib
tag: master
---
./configure
make
make install
"""
TEST_ZLIB_GIT_REFS = "8822efa61f2a385e0bc83ca5819d608111b2168a\trefs/heads/master"
TEST_ZLIB_BUILD_HASH = "4d6a75f214dc7931a2a7d5ba82ea0568e652cd84"

TEST_ROOT_RECIPE = """\
package: ROOT
version: v6-08-30
source: https://github.com/root-mirror/root
tag: v6-08-00-patches
requires:
  - zlib
env:
  ROOT_TEST_1: "root test 1"
  ROOT_TEST_2: "root test 2"
  ROOT_TEST_3: "root test 3"
  ROOT_TEST_4: "root test 4"
  ROOT_TEST_5: "root test 5"
  ROOT_TEST_6: "root test 6"
prepend_path:
  PREPEND_ROOT_1: "prepend root 1"
  PREPEND_ROOT_2: "prepend root 2"
  PREPEND_ROOT_3: "prepend root 3"
  PREPEND_ROOT_4: "prepend root 4"
  PREPEND_ROOT_5: "prepend root 5"
  PREPEND_ROOT_6: "prepend root 6"
append_path:
  APPEND_ROOT_1: "append root 1"
  APPEND_ROOT_2: "append root 2"
  APPEND_ROOT_3: "append root 3"
  APPEND_ROOT_4: "append root 4"
  APPEND_ROOT_5: "append root 5"
  APPEND_ROOT_6: "append root 6"
---
./configure
make
make install
"""
TEST_ROOT_GIT_REFS = """\
87b87c4322d2a3fad315c919cb2e2dd73f2154dc\trefs/heads/master
f7b336611753f1f4aaa94222b0d620748ae230c0\trefs/heads/v6-08-00-patches
f7b336611753f1f4aaa94222b0d620748ae230c0\trefs/tags/test-tag"""
TEST_ROOT_BUILD_HASH = ("1f3c771080f71b6c0d2e3d7a285698a20035da12")


TEST_EXTRA_RECIPE = """\
package: Extra
version: v1
tag: v1
source: file:///dev/null
requires:
  - ROOT
---
"""
TEST_EXTRA_GIT_REFS = """\
f000\trefs/heads/master
ba22\trefs/tags/v1
ba22\trefs/tags/v2
baad\trefs/tags/v3"""
TEST_EXTRA_BUILD_HASH = ("6e7bc4976abf77b558cf7faf575ec51670f8d0e5")


GIT_CLONE_REF_ZLIB_ARGS = ("clone", "--bare", "https://github.com/madler/zlib",
                           "/sw/MIRROR/zlib", "--filter=blob:none"), ".", False
GIT_CLONE_SRC_ZLIB_ARGS = ("clone", "-n", "https://github.com/madler/zlib",
                           "/sw/SOURCES/zlib/v1.3.1/8822efa61f",
                           "--dissociate", "--reference", "/sw/MIRROR/zlib", "--filter=blob:none"), ".", False
GIT_SET_URL_ZLIB_ARGS = ("remote", "set-url", "--push", "origin", "https://github.com/madler/zlib"), \
    "/sw/SOURCES/zlib/v1.3.1/8822efa61f", False
GIT_CHECKOUT_ZLIB_ARGS = ("checkout", "-f", "master"), \
    "/sw/SOURCES/zlib/v1.3.1/8822efa61f", False

GIT_FETCH_REF_ROOT_ARGS = ("fetch", "-f", "--prune", "--filter=blob:none", "https://github.com/root-mirror/root", "+refs/tags/*:refs/tags/*",
                           "+refs/heads/*:refs/heads/*"), "/sw/MIRROR/root", False
GIT_CLONE_SRC_ROOT_ARGS = ("clone", "-n", "https://github.com/root-mirror/root",
                           "/sw/SOURCES/ROOT/v6-08-30/f7b3366117",
                           "--dissociate", "--reference", "/sw/MIRROR/root", "--filter=blob:none"), ".", False
GIT_SET_URL_ROOT_ARGS = ("remote", "set-url", "--push", "origin", "https://github.com/root-mirror/root"), \
    "/sw/SOURCES/ROOT/v6-08-30/f7b3366117", False
GIT_CHECKOUT_ROOT_ARGS = ("checkout", "-f", "v6-08-00-patches"), \
    "/sw/SOURCES/ROOT/v6-08-30/f7b3366117", False


def dummy_git(args, directory=".", check=True, prompt=True):
    return {
        (("symbolic-ref", "-q", "HEAD"), "/bits", False): (0, "master"),
        (("rev-parse", "HEAD"), "/alidist", True): "6cec7b7b3769826219dfa85e5daa6de6522229a0",
        (("ls-remote", "--heads", "--tags", "/sw/MIRROR/root"), ".", False): (0, TEST_ROOT_GIT_REFS),
        (("ls-remote", "--heads", "--tags", "/sw/MIRROR/zlib"), ".", False): (0, TEST_ZLIB_GIT_REFS),
        GIT_CLONE_REF_ZLIB_ARGS: (0, ""),
        GIT_CLONE_SRC_ZLIB_ARGS: (0, ""),
        GIT_SET_URL_ZLIB_ARGS: (0, ""),
        GIT_CHECKOUT_ZLIB_ARGS: (0, ""),
        GIT_FETCH_REF_ROOT_ARGS: (0, ""),
        GIT_CLONE_SRC_ROOT_ARGS: (0, ""),
        GIT_SET_URL_ROOT_ARGS: (0, ""),
        GIT_CHECKOUT_ROOT_ARGS: (0, ""),
    }[(tuple(args), directory, check)]


TIMES_ASKED = {}


_REAL_OPEN = open        # captured before any @patch replaces module opens


def _mock_write_cm():
    """Return a MagicMock usable as a write-mode context manager."""
    cm = MagicMock()
    cm.__enter__ = MagicMock(return_value=StringIO())
    cm.__exit__ = MagicMock(return_value=False)
    return cm


def dummy_open(x, mode="r", encoding=None, errors=None):
    if x.endswith("/fetch-log.txt") and mode == "w":
        return _mock_write_cm()
    if x.endswith("/bits/build/scripts/build_template.sh"):
        # Actually open the real build_template.sh. (Returning mock.DEFAULT
        # from a side_effect does NOT call the real function — it returns the
        # mock's return_value, so cmd_raw used to be a MagicMock that the old
        # un-entered write mock silently absorbed.)
        return _REAL_OPEN(x, mode)

    # Write-mode guard: absorb any write to paths under the mock work directory
    # (/sw/…) or to ledger/manifest files so that store-integrity or manifest
    # code that fires during the test does not attempt real filesystem access.
    if mode in ("w", "a", "wb", "ab"):
        if x.startswith("/sw/") or "STORE_CHECKSUMS" in x or "bits-manifest" in x:
            return _mock_write_cm()

    if mode == "r":
        try:
            threshold, result = {
                "/sw/BUILD/%s/defaults-release/.build_succeeded" % TEST_DEFAULT_RELEASE_BUILD_HASH: (0, StringIO("0")),
                "/sw/BUILD/%s/zlib/.build_succeeded" % TEST_ZLIB_BUILD_HASH: (0, StringIO("0")),
                "/sw/BUILD/%s/ROOT/.build_succeeded" % TEST_ROOT_BUILD_HASH: (0, StringIO("0")),
                f"/sw/{TEST_ARCHITECTURE}/defaults-release/v1-1/.build-hash": (1, StringIO(TEST_DEFAULT_RELEASE_BUILD_HASH)),
                f"/sw/{TEST_ARCHITECTURE}/zlib/v1.3.1-local1/.build-hash": (1, StringIO(TEST_ZLIB_BUILD_HASH)),
                f"/sw/{TEST_ARCHITECTURE}/ROOT/v6-08-30-local1/.build-hash": (1, StringIO(TEST_ROOT_BUILD_HASH))
            }[x]
        except KeyError:
            # Store-integrity ledger reads: return an empty file so that
            # verify_tarball_checksum treats the entry as absent (no ledger).
            if "STORE_CHECKSUMS" in x:
                raise OSError
            return DEFAULT
        if threshold > TIMES_ASKED.get(x, 0):
            result = None
        TIMES_ASKED[x] = TIMES_ASKED.get(x, 0) + 1
        if not result:
            raise OSError
        return result
    return DEFAULT


def dummy_execute(x, **kwds):
    s = " ".join(x) if isinstance(x, list) else x
    if re.match(".*ln -sfn.*TARS", s):
        return 0
    return {
        f"/bin/bash -e -x /sw/SPECS/{TEST_ARCHITECTURE}/defaults-release/v1-1/build.sh 2>&1": 0,
        f'/bin/bash -e -x /sw/SPECS/{TEST_ARCHITECTURE}/zlib/v1.3.1-local1/build.sh 2>&1': 0,
        f'/bin/bash -e -x /sw/SPECS/{TEST_ARCHITECTURE}/ROOT/v6-08-30-local1/build.sh 2>&1': 0,
    }[s]


def dummy_glob(pattern):
    return {
        "*": ["zlib"],
        # Stale-sentinel cleanup scans these two depth-bounded globs; no stale
        # .downloading sentinels in this fixture.
        "/sw/SOURCES/cache/*/*/*.downloading": [],
        "/sw/TARS/*/store/*/*.downloading": [],
        f"/sw/TARS/{TEST_ARCHITECTURE}/store/{TEST_DEFAULT_RELEASE_BUILD_HASH[:2]}/{TEST_DEFAULT_RELEASE_BUILD_HASH}/*gz": [],
        f"/sw/TARS/{TEST_ARCHITECTURE}/store/{TEST_ZLIB_BUILD_HASH[:2]}/{TEST_ZLIB_BUILD_HASH}/*gz": [],
        f"/sw/TARS/{TEST_ARCHITECTURE}/store/{TEST_ROOT_BUILD_HASH[:2]}/{TEST_ROOT_BUILD_HASH}/*gz": [],
        f"/sw/TARS/{TEST_ARCHITECTURE}/defaults-release/defaults-release-v1-1.{TEST_ARCHITECTURE}.tar.gz":
        [f"../../{TEST_ARCHITECTURE}/store/{TEST_DEFAULT_RELEASE_BUILD_HASH[:2]}/{TEST_DEFAULT_RELEASE_BUILD_HASH}/defaults-release-v1-1.{TEST_ARCHITECTURE}.tar.gz"],
    }[pattern]


def dummy_readlink(x):
    return {
        f"/sw/TARS/{TEST_ARCHITECTURE}/defaults-release/defaults-release-v1-1.{TEST_ARCHITECTURE}.tar.gz":
        f"../../{TEST_ARCHITECTURE}/store/{TEST_DEFAULT_RELEASE_BUILD_HASH[:2]}/{TEST_DEFAULT_RELEASE_BUILD_HASH}/defaults-release-v1-1.{TEST_ARCHITECTURE}.tar.gz"
    }[x]


# Paths that os.path.isfile() should report as existing in the mock world.
# These correspond to the symlink entries in dummy_readlink that have valid
# (non-dangling) targets — i.e., every key in the dummy_readlink dict.
_MOCK_EXISTING_FILES = frozenset({
    f"/sw/TARS/{TEST_ARCHITECTURE}/defaults-release/defaults-release-v1-1.{TEST_ARCHITECTURE}.tar.gz",
})

# Save a reference to the real os.path.isfile *before* any test patch
# replaces it.  dummy_isfile must not call os.path.isfile (which becomes
# the mock during the test) or it will recurse infinitely.
_real_isfile = os.path.isfile

def dummy_isfile(x):
    """Mock for os.path.isfile that returns True for paths known to the mock
    world (the symlinks in dummy_readlink whose targets "exist"), and falls
    back to the real os.path.isfile for everything else.  This is needed so
    that the dangling-symlink guard added to the revision-scan loop in
    build/run.py does not treat mock symlinks as dangling."""
    if x in _MOCK_EXISTING_FILES:
        return True
    return _real_isfile(x)


def dummy_exists(x):
    # Convert Path objects to strings for comparison
    path_str = str(x) if hasattr(x, '__fspath__') else x
    if path_str.endswith("src/bits/.git"):
        return False
    # Return False for any sapling-related paths
    if ".sl" in path_str or path_str.endswith("/sl"):
        return False
    known = {
        "/alidist": True,
        "/alidist/.git": True,
        "/sw": True,
        "/sw/SPECS": False,
        "/sw/MIRROR/root": True,
        "/sw/MIRROR/root/.git": True,
        "/sw/MIRROR/zlib": False,
    }
    if path_str in known:
        return known[path_str]
    # In a clean build the per-package source checkout has no pre-existing
    # ".git" (so the clone-guard must not fire) and there is no in-progress
    # download ".downloading" sentinel (so the prefetch wait returns at once).
    # The broad DEFAULT (truthy) fallback would otherwise report both as
    # present and make those guards misbehave.
    if path_str.endswith(".git") or path_str.endswith(".downloading"):
        return False
    return DEFAULT


# A few errors we should handle, together with the expected result
@patch("bits.scm.git.clone_speedup_options",
       new=MagicMock(return_value=["--filter=blob:none"]))
@patch("bits.build.package.BASH", new="/bin/bash")
class BuildTestCase(unittest.TestCase):
    def setUp(self):
        p = patch.dict(os.environ)       # what bits sets in os.environ ends with the test
        p.start()
        self.addCleanup(p.stop)
        super().setUp()

    @patch("requests.Session.get", new=MagicMock())
    @patch("bits.build.package.pypi_index.build_environment", new=MagicMock(return_value=[]))  # no network
    @patch("bits.store.sync.execute", new=dummy_execute)
    @patch("bits.scm.git.git")
    @patch("bits.build.run.exists", new=MagicMock(side_effect=dummy_exists))
    @patch("bits.paths.exists", new=MagicMock(side_effect=dummy_exists))
    @patch("os.path.exists", new=MagicMock(side_effect=dummy_exists))
    @patch("os.path.isfile", new=MagicMock(side_effect=dummy_isfile))
    @patch("bits.build.run.die_on_error", new=MagicMock())
    @patch("bits.build.failure.die_on_error", new=MagicMock())
    @patch("bits.build.trusted_reuse.debug", new=MagicMock())
    @patch("bits.build.options.die_on_error", new=MagicMock())
    @patch("bits.build.options.debug", new=MagicMock())
    @patch("bits.build.options.banner", new=MagicMock())
    @patch("bits.recipes.packages.die_on_error", new=MagicMock())
    @patch("bits.recipes.defaults.die_on_error", new=MagicMock())
    @patch("bits.recipes.packages.warning")
    @patch("bits.build.run.read_defaults",
           new=MagicMock(return_value=(OrderedDict({"package": "defaults-release", "disable": []}), "")))
    @patch("shutil.rmtree", new=MagicMock(return_value=None))
    @patch("os.makedirs", new=MagicMock(return_value=None))
    @patch("bits.build.run.makedirs", new=MagicMock(return_value=None))
    @patch("bits.build.package.makedirs", new=MagicMock(return_value=None))
    @patch("bits.build.run.symlink", new=MagicMock(return_value=None))
    @patch("bits.build.workarea.symlink", new=MagicMock(return_value=None))
    @patch("bits.recipes.reader.open", new=lambda x: {
        "/alidist/root.sh": StringIO(TEST_ROOT_RECIPE),
        "/alidist/zlib.sh": StringIO(TEST_ZLIB_RECIPE),
        "/alidist/defaults-release.sh": StringIO(TEST_DEFAULT_RELEASE)
    }[x])
    @patch("bits.store.sync.open", new=MagicMock(side_effect=dummy_open))
    @patch("bits.build.run.open", new=MagicMock(side_effect=dummy_open))
    @patch("bits.build.package.open", new=MagicMock(side_effect=dummy_open))
    @patch("bits.utilities.open", new=MagicMock(side_effect=dummy_open), create=True)
    @patch("bits.utilities.die_on_error", new=MagicMock())
    @patch("codecs.open", new=MagicMock(side_effect=dummy_open))
    @patch("bits.build.run.shutil", new=MagicMock())
    # On macOS bits_build records <workDir>/<arch>/Brewfile (/sw is not writable on
    # the runner) and stops when Homebrew formulae are not yet installed.
    @patch("bits.brew.collect_homebrew", new=MagicMock(return_value=([], [])))
    @patch("bits.brew.write_brewfile", new=MagicMock(return_value=""))
    @patch("os.listdir")
    @patch("bits.build.run.glob", new=dummy_glob)
    @patch("bits.build.reuse.glob", new=dummy_glob)
    @patch("bits.build.reuse.shutil", new=MagicMock())
    @patch("bits.build.reuse.symlink", new=MagicMock(return_value=None))
    @patch("bits.build.reuse.debug", new=MagicMock())
    @patch("bits.build.reuse.die_on_error", new=MagicMock())
    @patch("bits.build.revision.readlink", new=dummy_readlink)
    @patch("bits.utilities.readlink", new=dummy_readlink)
    @patch("bits.build.revision.symlink", new=MagicMock(return_value=None))
    @patch("bits.build.revision.debug", new=MagicMock())
    @patch("bits.build.revision.makedirs", new=MagicMock(return_value=None))
    @patch("bits.build.run.banner", new=MagicMock(return_value=None))
    @patch("bits.build.run.debug")
    @patch("bits.build.workarea.is_writeable", new=MagicMock(return_value=True))
    @patch("bits.build.run.basename", new=MagicMock(return_value="aliBuild"))
    @patch("bits.build.package.basename", new=MagicMock(return_value="aliBuild"))
    @patch("bits.build.package.die_on_error", new=MagicMock())
    @patch("bits.build.run.install_wrapper_script", new=MagicMock())
    # Mock out the build manifest so it does not try to write real files into
    # the mock work directory (/sw/).  The manifest's _save() calls builtins
    # open() and os.replace() which are not intercepted by the bits.build.run
    # open mock, so we replace the whole class with a MagicMock.
    @patch("bits.manifest.BuildManifest", new=MagicMock())
    # Absorb os.replace and os.symlink in the manifest module so that even if
    # BuildManifest is somehow constructed it cannot touch the real filesystem.
    @patch("bits.manifest.os.replace", new=MagicMock())
    @patch("bits.manifest.os.symlink", new=MagicMock())
    def test_coverDoBuild(self, mock_debug, mock_listdir, mock_warning, mock_git_git) -> None:
        mock_git_git.side_effect = dummy_git
        mock_debug.side_effect = lambda *args: None
        mock_warning.side_effect = lambda *args: None
        mock_listdir.side_effect = lambda directory: {
            f"/sw/TARS/{TEST_ARCHITECTURE}/defaults-release": [f"defaults-release-v1-1.{TEST_ARCHITECTURE}.tar.gz"],
            f"/sw/TARS/{TEST_ARCHITECTURE}/zlib": [],
            f"/sw/TARS/{TEST_ARCHITECTURE}/ROOT": [],
        }.get(directory, DEFAULT)
        os.environ["BITS_NO_ANALYTICS"] = "1"

        mock_parser = MagicMock()
        args = Namespace(
            remote_store="",
            write_store="",
            referenceSources="/sw/MIRROR",
            docker=False,
            dockerImage=None,
            docker_extra_args=["--network=host"],
            containerWorkDir=False,
            architecture=TEST_ARCHITECTURE,
            workDir="/sw",
            pkgname=["root"],
            configDir="/alidist",
            disable=[],
            force_rebuild=[],
            defaults=["release"],
            jobs=2,
            annotate={},
            preferSystem=[],
            noSystem=None,
            debug=True,
            dryRun=False,
            # This fixture pins the legacy (pre-modules) build hashes, so run in
            # legacy mode; the from-modules default is hash-tested separately.
            initdotshFromModules=False,
            aggressiveCleanup=False,
            environment=[],
            autoCleanup=False,
            noDevel=[],
            onlyDeps=False,
            fetchRepos=False,
            forceTracked=False,
            plugin="legacy",
            builders=1,
            resources=None,
            resourceMonitoring=False,
            # Explicitly disable features whose mocking would require additional
            # filesystem or network setup.
            storeIntegrity=False,   # no ledger reads/writes
            provider_policy={},     # no provider position overrides
        )

        def mkcall(args):
            cmd, directory, check = args
            return call(list(cmd), directory=directory, check=check, prompt=False)

        common_calls = [
            call(("rev-parse", "HEAD"), args.configDir),
            mkcall(GIT_CLONE_REF_ZLIB_ARGS),
            call(["ls-remote", "--heads", "--tags", args.referenceSources + "/zlib"],
                 directory=".", check=False, prompt=False),
            call(["ls-remote", "--heads", "--tags", args.referenceSources + "/root"],
                 directory=".", check=False, prompt=False),
        ]

        mock_git_git.reset_mock()
        mock_debug.reset_mock()
        mock_warning.reset_mock()
        bits_build(args, mock_parser)
        mock_warning.assert_called_with("%s.sh contains a recipe, which will be ignored", "defaults-release")
        mock_debug.assert_called_with("Everything done")
        # After this run, .build-hash files will be simulated to exist
        # already, so sw/SOURCES repos must only be checked out on this run.
        mock_git_git.assert_has_calls(common_calls + [
            mkcall(GIT_CLONE_SRC_ZLIB_ARGS),
            mkcall(GIT_SET_URL_ZLIB_ARGS),
            mkcall(GIT_CHECKOUT_ZLIB_ARGS),
            mkcall(GIT_CLONE_SRC_ROOT_ARGS),
            mkcall(GIT_SET_URL_ROOT_ARGS),
            mkcall(GIT_CHECKOUT_ROOT_ARGS),
        ], any_order=True)
        self.assertEqual(mock_git_git.call_count, len(common_calls) + 6)

        # Force fetching repos
        mock_git_git.reset_mock()
        mock_debug.reset_mock()
        mock_warning.reset_mock()
        args.fetchRepos = True
        bits_build(args, mock_parser)
        mock_warning.assert_called_with("%s.sh contains a recipe, which will be ignored", "defaults-release")
        mock_debug.assert_called_with("Everything done")
        # assert_any_call, not assert_called_with: the revision counter's gap-fill
        # (_store_revision_records) legitimately lists the content-object hash dir
        # afterwards, so the version-link scan is no longer the LAST listdir call.
        mock_listdir.assert_any_call(f"/sw/TARS/{TEST_ARCHITECTURE}/ROOT")
        # We can't compare directly against the list of calls here as they
        # might happen in any order.
        mock_git_git.assert_has_calls(common_calls + [
            mkcall(GIT_FETCH_REF_ROOT_ARGS),
        ], any_order=True)
        self.assertEqual(mock_git_git.call_count, len(common_calls) + 1)

    def setup_spec(self, script):
        """Parse the alidist recipe in SCRIPT and return its spec."""
        err, spec, recipe = parse_recipe(lambda: script)
        self.assertIsNone(err)
        spec["recipe"] = "" if spec["package"].startswith("defaults-") else recipe.strip("\n")
        spec.setdefault("tag", spec["version"])
        spec["tag"] = resolve_tag(spec)
        return spec

    def test_hashing(self) -> None:
        """Check that the hashes assigned to packages remain constant."""
        default = self.setup_spec(TEST_DEFAULT_RELEASE)
        zlib = self.setup_spec(TEST_ZLIB_RECIPE)
        root = self.setup_spec(TEST_ROOT_RECIPE)
        extra = self.setup_spec(TEST_EXTRA_RECIPE)
        default["commit_hash"] = "0"
        for spec, refs in ((zlib, TEST_ZLIB_GIT_REFS),
                           (root, TEST_ROOT_GIT_REFS),
                           (extra, TEST_EXTRA_GIT_REFS)):
            spec.setdefault("requires", []).append(default["package"])
            spec["scm_refs"] = {ref: hash for hash, _, ref in (
                line.partition("\t") for line in refs.splitlines()
            )}
            try:
                spec["commit_hash"] = spec["scm_refs"]["refs/tags/" + spec["tag"]]
            except KeyError:
                spec["commit_hash"] = spec["scm_refs"]["refs/heads/" + spec["tag"]]
        specs = {pkg["package"]: pkg for pkg in (default, zlib, root, extra)}
        for spec in specs.values():
            spec["is_devel_pkg"] = False

        store_hashes("defaults-release", specs, consider_relocation=False)
        default["hash"] = default["remote_revision_hash"]
        self.assertEqual(default["hash"], TEST_DEFAULT_RELEASE_BUILD_HASH)
        self.assertEqual(default["remote_hashes"], [TEST_DEFAULT_RELEASE_BUILD_HASH])

        store_hashes("zlib", specs, consider_relocation=False)
        zlib["hash"] = zlib["local_revision_hash"]
        self.assertEqual(zlib["hash"], TEST_ZLIB_BUILD_HASH)
        self.assertEqual(zlib["local_hashes"], [TEST_ZLIB_BUILD_HASH])

        store_hashes("ROOT", specs, consider_relocation=False)
        root["hash"] = root["local_revision_hash"]
        self.assertEqual(root["hash"], TEST_ROOT_BUILD_HASH)
        # Equivalent "commit hashes": "f7b336611753f1f4aaa94222b0d620748ae230c0"
        # (head of v6-08-00-patches and commit of test-tag), and "test-tag".
        self.assertEqual(len(root["local_hashes"]), 2)
        self.assertEqual(root["local_hashes"][0], TEST_ROOT_BUILD_HASH)

        store_hashes("Extra", specs, consider_relocation=False)
        extra["hash"] = extra["local_revision_hash"]
        self.assertEqual(extra["hash"], TEST_EXTRA_BUILD_HASH)
        # Equivalent "commit hashes": "v1", "v2", "ba22".
        self.assertEqual(len(extra["local_hashes"]), 3)
        self.assertEqual(len(extra["remote_hashes"]), 3)
        self.assertEqual(extra["local_hashes"][0], TEST_EXTRA_BUILD_HASH)

    def test_untracked_requires_does_not_affect_consumer_hash(self) -> None:
        """A dependency under untracked_requires is linked (stays in `requires`)
        but excluded from the consumer's identity hash, so editing it does not
        invalidate the consumer. deps_hash still reflects it (incremental signal).
        """
        def consumer_hashes(untracked, dep_hash):
            # Fresh specs each call (store_hashes memoises onto the spec).
            specs = {
                "D": {"package": "D", "hash": dep_hash},
                "E": {"package": "E", "hash": "eeee"},
                "C": {"package": "C", "recipe": "", "version": "1",
                      "commit_hash": "0", "is_devel_pkg": False,
                      "requires": ["D", "E"],
                      "untracked_requires": ["D"] if untracked else []},
            }
            store_hashes("C", specs, consider_relocation=False)
            return specs["C"]["remote_revision_hash"], specs["C"]["deps_hash"]

        # Tracked: changing D's hash changes the consumer's identity hash.
        h_aaaa, _ = consumer_hashes(untracked=False, dep_hash="aaaa")
        h_bbbb, _ = consumer_hashes(untracked=False, dep_hash="bbbb")
        self.assertNotEqual(h_aaaa, h_bbbb)

        # Untracked: D's hash change leaves the consumer's identity UNCHANGED …
        u_aaaa, udh_aaaa = consumer_hashes(untracked=True, dep_hash="aaaa")
        u_bbbb, udh_bbbb = consumer_hashes(untracked=True, dep_hash="bbbb")
        self.assertEqual(u_aaaa, u_bbbb)
        # … while deps_hash still differs, so a devel build rebuilds incrementally.
        self.assertNotEqual(udh_aaaa, udh_bbbb)
        # Marking D untracked is itself a distinct (but stable) identity.
        self.assertNotEqual(h_aaaa, u_aaaa)

    def test_initdotsh_from_modules_is_a_hashed_input(self) -> None:
        """--initdotsh-from-modules must fold into the hash so the mode change is
        reproducible (a distinct identity), while leaving off-state hashes
        byte-identical to today (the aliBuild simple case).

        The flag is published through the defaults-release env
        (BITS_INITDOTSH_FROM_MODULES=1), which every package depends on — so a
        change to it flows into every package's hash. This guards that wiring.
        """
        def _default_hash(mode_on):
            d = self.setup_spec(TEST_DEFAULT_RELEASE)
            d["commit_hash"] = "0"
            d["is_devel_pkg"] = False
            if mode_on:
                d.setdefault("env", OrderedDict())["BITS_INITDOTSH_FROM_MODULES"] = "1"
            specs = {d["package"]: d}
            store_hashes("defaults-release", specs, consider_relocation=False)
            return d["remote_revision_hash"]

        # Off: byte-identical to the pinned golden hash (no rebuild for anyone).
        self.assertEqual(_default_hash(False), TEST_DEFAULT_RELEASE_BUILD_HASH)
        # On: a distinct identity (separate artifact tree), and deterministic.
        on = _default_hash(True)
        self.assertNotEqual(on, TEST_DEFAULT_RELEASE_BUILD_HASH)
        self.assertEqual(on, _default_hash(True))

    def test_initdotsh(self) -> None:
        """Sanity-check the generated init.sh for a few variables."""
        specs = {
            # Add some attributes that are normally set by bits_build(), but
            # required by generate_initdotsh().
            spec["package"]: dict(spec, revision="1", commit_hash="424242", hash="010101")
            for spec in map(self.setup_spec, (
                    TEST_DEFAULT_RELEASE,
                    TEST_ZLIB_RECIPE,
                    TEST_ROOT_RECIPE,
                    TEST_EXTRA_RECIPE,
            ))
        }

        setup_initdotsh = generate_initdotsh("ROOT", specs, "slc7_x86-64", post_build=False)
        complete_initdotsh = generate_initdotsh("ROOT", specs, "slc7_x86-64", post_build=True)

        # We only generate init.sh for ROOT, so Extra should not appear at all.
        self.assertNotIn("Extra", setup_initdotsh)
        self.assertNotIn("Extra", complete_initdotsh)

        # Dependencies must be loaded both for this build and for subsequent ones.
        self.assertIn('. "$WORK_DIR/$BITS_ARCH_PREFIX"/zlib/v1.3.1-1/etc/profile.d/init.sh', setup_initdotsh)
        self.assertIn('. "$WORK_DIR/$BITS_ARCH_PREFIX"/zlib/v1.3.1-1/etc/profile.d/init.sh', complete_initdotsh)

        # ROOT-specific variables must not be set during ROOT's build yet...
        self.assertNotIn("export ROOT_VERSION=", setup_initdotsh)
        self.assertNotIn("export ROOT_TEST_1=", setup_initdotsh)
        self.assertNotIn("export APPEND_ROOT_1=", setup_initdotsh)
        self.assertNotIn("export PREPEND_ROOT_1=", setup_initdotsh)

        # ...but they must be set once ROOT's build has completed.
        self.assertIn("export ROOT_VERSION=v6-08-30", complete_initdotsh)
        self.assertIn('export ROOT_TEST_1="root test 1"', complete_initdotsh)
        self.assertIn("export APPEND_ROOT_1=", complete_initdotsh)
        self.assertIn("export PREPEND_ROOT_1=", complete_initdotsh)

        # A not-needed dependency (issue #141: build-only, of a reused package)
        # is not installed, so it is not sourced.
        specs["zlib"]["not_needed"] = True
        self.assertNotIn("/zlib/", generate_initdotsh("ROOT", specs, "slc7_x86-64", post_build=True))

    def test_initdotsh_from_modules(self) -> None:
        """--initdotsh-from-modules adds the modulefile-equivalent dev env
        (<PKG>_INCLUDE_DIR, PYTHONPATH site-packages) to the package's own
        post-build section, guarded on existence, and changes nothing when off."""
        specs = {
            spec["package"]: dict(spec, revision="1", commit_hash="424242", hash="010101")
            for spec in map(self.setup_spec, (
                    TEST_DEFAULT_RELEASE, TEST_ZLIB_RECIPE,
                    TEST_ROOT_RECIPE, TEST_EXTRA_RECIPE))
        }

        # Off-state must be byte-identical to the unflagged generator.
        base = generate_initdotsh("ROOT", specs, "slc7_x86-64", post_build=True)
        off = generate_initdotsh("ROOT", specs, "slc7_x86-64", post_build=True,
                                 from_modules=False)
        self.assertEqual(base, off)
        self.assertNotIn("_INCLUDE_DIR", off)
        self.assertNotIn("CMAKE_PREFIX_PATH", off)   # legacy: owned by CMakeRecipe

        on = generate_initdotsh("ROOT", specs, "slc7_x86-64", post_build=True,
                                from_modules=True)
        # Guarded include dir + site-packages glob, keyed off the package root.
        self.assertIn('export ROOT_INCLUDE_DIR="${ROOT_ROOT}/include"', on)
        # CMAKE_PREFIX_PATH as a ':'-separated env var (CMake reads it natively).
        self.assertIn('export CMAKE_PREFIX_PATH="${ROOT_ROOT}', on)
        self.assertIn('${ROOT_ROOT}"/lib/python*/site-packages', on)
        self.assertIn("PYTHONPATH=", on)
        # Guarded so it is a no-op when the dir is absent.
        self.assertIn('[ ! -d "${ROOT_ROOT}/include" ]', on)
        # The setup (pre-build, deps-only) pass adds nothing self-referential.
        setup_on = generate_initdotsh("ROOT", specs, "slc7_x86-64", post_build=False,
                                      from_modules=True)
        self.assertNotIn("ROOT_INCLUDE_DIR", setup_on)

    def test_initdotsh_from_modules_shared_dependency(self) -> None:
        """A shared (architecture: share) dependency must be sourced from the
        literal `$WORK_DIR/share` tree, never `$BITS_ARCH_PREFIX`, including in
        --initdotsh-from-modules mode; and a shared package's own _ROOT (and the
        from-modules INCLUDE_DIR keyed off it) must use that same literal tree."""
        base = {"revision": "1", "hash": "h", "commit_hash": "c"}
        specs = {
            "App":       dict(base, package="App", version="1.0",
                              requires=["libshared", "libarch"]),
            "libshared": dict(base, package="libshared", version="2.3",
                              architecture="share", requires=[]),
            "libarch":   dict(base, package="libarch", version="4.5", requires=[]),
        }

        out = generate_initdotsh("App", specs, "slc7_x86-64",
                                 post_build=True, from_modules=True)
        # Shared dep: literal `share/` tree, NOT the relocatable arch variable.
        self.assertIn('. "$WORK_DIR/share"/libshared/2.3-1/etc/profile.d/init.sh', out)
        self.assertNotIn('$BITS_ARCH_PREFIX"/libshared', out)
        # Arch-specific dep: still the relocatable arch variable, as before.
        self.assertIn('. "$WORK_DIR/$BITS_ARCH_PREFIX"/libarch/4.5-1/etc/profile.d/init.sh', out)

        # A shared package's own _ROOT, and the from-modules include dir keyed off
        # it, use the literal tree — never $BITS_ARCH_PREFIX.
        shared = generate_initdotsh("libshared", specs, "slc7_x86-64",
                                    post_build=True, from_modules=True)
        self.assertIn('export LIBSHARED_ROOT="$WORK_DIR/share"/libshared/2.3-1', shared)
        self.assertIn('export LIBSHARED_INCLUDE_DIR="${LIBSHARED_ROOT}/include"', shared)
        self.assertNotIn('$BITS_ARCH_PREFIX"/libshared', shared)

    def test_initdotsh_reuse_modules(self) -> None:
        """A dependency satisfied from a reused CVMFS release is set up via its
        overlay modulefile (module use/load); a locally-built dependency keeps its
        init.sh sourcing — so a plain/legacy package can consume a module-reused
        dep. Dormant (byte-identical) when no reuse_modulepath is passed."""
        base = {"revision": "1", "hash": "h", "commit_hash": "c"}
        specs = {
            "App":   dict(base, package="App", version="1.0",
                          requires=["CMake", "Boost"]),
            "CMake": dict(base, package="CMake", version="3.30.6", requires=[]),
            "Boost": dict(base, package="Boost", version="1.90.0", requires=[]),
        }
        # Baseline: no reuse base -> both deps sourced from the local tree.
        baseline = generate_initdotsh("App", specs, "slc7_x86-64", post_build=False)
        self.assertNotIn("/cvmfs", baseline)
        self.assertIn('"$WORK_DIR/$BITS_ARCH_PREFIX"/CMake/3.30.6-1/etc/profile.d/init.sh',
                      baseline)

        # Mark CMake reused-from-CVMFS; Boost stays locally built.
        specs["CMake"]["reuse_module_id"] = "CMake/3.30.6-1"
        out = generate_initdotsh("App", specs, "slc7_x86-64", post_build=False,
                                 reuse_cvmfs_base="/cvmfs/x/Packages")
        # CMake sourced from its DEPLOYED init.sh on CVMFS, under a WORK_DIR
        # override. BITS_ARCH_PREFIX="." (non-null) survives the deployed init.sh's
        # `:=` default, which "" would not.
        self.assertIn('WORK_DIR="/cvmfs/x/Packages"; BITS_ARCH_PREFIX="."', out)
        self.assertIn('. "/cvmfs/x/Packages/CMake/3.30.6-1/etc/profile.d/init.sh"', out)
        # ...and NOT from the local tree; Boost (built) still is.
        self.assertNotIn('"$WORK_DIR/$BITS_ARCH_PREFIX"/CMake/3.30.6-1/etc/profile.d/init.sh',
                         out)
        self.assertIn('"$WORK_DIR/$BITS_ARCH_PREFIX"/Boost/1.90.0-1/etc/profile.d/init.sh',
                      out)

        # A reused dep's pkg-config .pc is re-staged with a corrected prefix (a
        # deployed .pc can bake a wrong prefix=). The staging loop covers the
        # REUSED dep (CMake) via its <PKG>_ROOT, not the locally-built Boost.
        self.assertIn('reuse-pkgconfig', out)
        self.assertIn('"${CMAKE_ROOT:-}"', out)
        self.assertNotIn('"${BOOST_ROOT:-}"', out)
        self.assertIn('export PKG_CONFIG_PATH="$_bits_rpc', out)

        # Dormant safety: marker set but no reuse base -> identical to baseline.
        dormant = generate_initdotsh("App", specs, "slc7_x86-64", post_build=False)
        self.assertEqual(dormant, baseline)
        self.assertNotIn('reuse-pkgconfig', baseline)

    def test_initdotsh_reuse_orders_prereq_before_reused(self) -> None:
        """A local prerequisite of a reused dep must be sourced BEFORE it: the
        reused dep's deployed init.sh transitively sources that prereq (guarded on
        its _REVISION) and would look on CVMFS, where a local-only build is absent.
        Emitting in topological order sets the prereq's _REVISION first so the
        guard skips the CVMFS re-source."""
        base = {"revision": "1", "hash": "h", "commit_hash": "c"}
        specs = {
            "App":   dict(base, package="App", version="1.0",
                          requires=["CMake", "Tools"]),
            # CMake (reused) declares Tools as a dependency, so its deployed
            # init.sh sources Tools; Tools itself is built locally.
            "CMake": dict(base, package="CMake", version="3.30.6",
                          requires=["Tools"]),
            "Tools": dict(base, package="Tools", version="0.0.32", requires=[]),
        }
        specs["CMake"]["reuse_module_id"] = "CMake/3.30.6-1"
        out = generate_initdotsh("App", specs, "slc7_x86-64", post_build=False,
                                 reuse_cvmfs_base="/cvmfs/x/Packages")
        tools_line = '"$WORK_DIR/$BITS_ARCH_PREFIX"/Tools/0.0.32-1/etc/profile.d/init.sh'
        cmake_line = '. "/cvmfs/x/Packages/CMake/3.30.6-1/etc/profile.d/init.sh"'
        self.assertIn(tools_line, out)
        self.assertIn(cmake_line, out)
        self.assertLess(out.index(tools_line), out.index(cmake_line),
                        "local prerequisite Tools must be sourced before reused CMake")

    def test_initdotsh_reuse_skips_not_needed_in_deployed_init(self) -> None:
        base = {"revision": "1", "hash": "h", "commit_hash": "c"}
        specs = {
            "App":   dict(base, package="App", version="1.0", requires=["Python", "Tools"]),
            "Python": dict(base, package="Python", version="3.13.11", requires=["Tools"]),
            "Tools": dict(base, package="Tools", version="0.0.32", requires=[],
                          not_needed=True),
        }
        specs["Python"]["reuse_module_id"] = "Python/3.13.11-1"
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        init = os.path.join(tmp, "Python/3.13.11-1/etc/profile.d/init.sh")
        os.makedirs(os.path.dirname(init))
        with open(init, "w") as fh:
            fh.write('[ -n "${TOOLS_REVISION}" ] || . "$WORK_DIR/$BITS_ARCH_PREFIX"'
                     '/Tools/0.0.32-1/etc/profile.d/init.sh\n'
                     'export PYTHON_REVISION=1\n')
        out = generate_initdotsh("App", specs, "slc7_x86-64", post_build=False,
                                 reuse_cvmfs_base=tmp)
        res = subprocess.run(["bash", "-ec", out + '\necho "python=$PYTHON_REVISION tools=${TOOLS_REVISION-unset}"'],
                             capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
        self.assertEqual((res.returncode, res.stdout.strip()), (0, "python=1 tools=unset"), res.stderr)

    def test_initdotsh_reuse_not_needed_only_of_its_own_deps(self) -> None:
        base = {"revision": "1", "hash": "h", "commit_hash": "c"}
        specs = {
            "App":   dict(base, package="App", version="1.0", requires=["Python"]),
            "Python": dict(base, package="Python", version="3.13.11", requires=["Tools"],
                           reuse_module_id="Python/3.13.11-1"),
            "Tools": dict(base, package="Tools", version="0.0.32", requires=[], not_needed=True),
            "Other": dict(base, package="Other", version="1", requires=[], not_needed=True),
        }
        out = generate_initdotsh("App", specs, "slc7_x86-64", post_build=True,
                                 reuse_cvmfs_base="/cvmfs/x")
        self.assertIn("TOOLS_REVISION=not-needed", out)
        self.assertNotIn("OTHER_REVISION", out)

    def test_initdotsh_reuse_not_needed_kept_across_a_local_dep(self) -> None:
        base = {"revision": "1", "hash": "h", "commit_hash": "c"}
        specs = {
            "App":   dict(base, package="App", version="1.0",
                          requires=["Lib", "Python", "Tools", "Zlib"]),
            "Python": dict(base, package="Python", version="3.13.11", requires=["Lib", "Tools"]),
            "Lib":   dict(base, package="Lib", version="1.0", requires=["Tools", "Zlib"]),
            "Zlib":  dict(base, package="Zlib", version="1.3", requires=[]),
            "Tools": dict(base, package="Tools", version="0.0.32", requires=[],
                          not_needed=True),
        }
        specs["Python"]["reuse_module_id"] = "Python/3.13.11-1"
        specs["Zlib"]["reuse_module_id"] = "Zlib/1.3-1"
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        cvmfs, local = os.path.join(tmp, "cvmfs"), os.path.join(tmp, "sw")
        for path, text in (
                ("cvmfs/Python/3.13.11-1", '[ -n "${TOOLS_REVISION}" ] || . "$WORK_DIR/$BITS_ARCH_PREFIX"'
                                           '/Tools/0.0.32-1/etc/profile.d/init.sh\n'
                                           'export PYTHON_REVISION=1\n'),
                ("cvmfs/Zlib/1.3-1", 'export ZLIB_REVISION=1\n'),
                ("sw/slc7_x86-64/Lib/1.0-1",
                 generate_initdotsh("Lib", specs, "slc7_x86-64", work_dir=local,
                                    post_build=True, reuse_cvmfs_base=cvmfs))):
            init = os.path.join(tmp, path, "etc/profile.d/init.sh")
            os.makedirs(os.path.dirname(init))
            with open(init, "w") as fh:
                fh.write(text)
        out = generate_initdotsh("App", specs, "slc7_x86-64", work_dir=local,
                                 post_build=False, reuse_cvmfs_base=cvmfs)
        res = subprocess.run(["bash", "-ec", out + '\necho "python=$PYTHON_REVISION lib=$LIB_REVISION tools=${TOOLS_REVISION-unset}"'],
                             capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
        self.assertEqual((res.returncode, res.stdout.strip()),
                         (0, "python=1 lib=1 tools=unset"), res.stderr)


class InitdotshDependencyOrderTest(unittest.TestCase):
    """A shared toolchain's init.sh may name an older defaults-release: the
    consumer sources defaults-release first, so the toolchain's line is skipped."""

    def _specs(self):
        def s(name, version, requires=(), **kw):
            return dict(package=name, version=version, revision="2", hash=name + "h",
                        commit_hash="c", requires=list(requires), **kw)
        return {"defaults-release": s("defaults-release", "v1"),
                "GCC-Toolchain": s("GCC-Toolchain", "v14", ["defaults-release"], own_hash=True),
                "CMake": s("CMake", "3.30", ["GCC-Toolchain", "defaults-release"]),
                "ninja": s("ninja", "1.11", ["GCC-Toolchain", "CMake", "defaults-release"])}

    def test_prerequisites_first_and_runs_with_a_stale_toolchain(self):
        specs = self._specs()
        out = generate_initdotsh("ninja", specs, "el9", work_dir="/sw", post_build=False)
        sourced = [l.split("/")[-5] for l in out.splitlines() if "profile.d/init.sh" in l]
        self.assertEqual(sourced, ["defaults-release", "GCC-Toolchain", "CMake"])
        with tempfile.TemporaryDirectory() as tmp:
            for pkg, text in (("defaults-release/v1-2", "export DEFAULTS_RELEASE_REVISION=2\n"),
                              ("GCC-Toolchain/v14-2", '[ -n "${DEFAULTS_RELEASE_REVISION}" ] || '
                               '. "$WORK_DIR/$BITS_ARCH_PREFIX"/defaults-release/v1-1/etc/profile.d/init.sh\n'),
                              ("CMake/3.30-2", "export CMAKE_REVISION=2\n")):
                init = os.path.join(tmp, "el9", pkg, "etc/profile.d/init.sh")
                os.makedirs(os.path.dirname(init))
                with open(init, "w") as fh:
                    fh.write(text)
            res = subprocess.run(["bash", "-ec", out + "\necho ok"], capture_output=True, text=True,
                                 env={"PATH": os.environ["PATH"], "WORK_DIR": tmp})
            self.assertEqual((res.returncode, res.stdout.strip()), (0, "ok"), res.stderr)

    def test_own_hash_installed_initdotsh_names_no_defaults_release(self):
        specs = self._specs()
        installed = generate_initdotsh("GCC-Toolchain", specs, "el9", post_build=True)
        self.assertNotIn("defaults-release", installed)
        self.assertIn("defaults-release", generate_initdotsh("GCC-Toolchain", specs, "el9"))
        self.assertIn("defaults-release", generate_initdotsh("CMake", specs, "el9", post_build=True))


class AfterRecipeTest(unittest.TestCase):
    def test_the_error_after_a_successful_recipe_is_shown(self):
        from bits.build.failure import _after_recipe
        with tempfile.NamedTemporaryFile("w", suffix=".log") as log:
            log.write("+ make\nbuilt\n")
            log.flush()
            out = ["make: error: an earlier, harmless one", "+ make", "built", "+ rsync -aH a b",
                   "build.sh: line 534: rsync: command not found", "+ grep error: x",
                   "bits: done building"]
            self.assertEqual(_after_recipe(out, log.name),
                             ["build.sh: line 534: rsync: command not found"])
            self.assertEqual(_after_recipe(["+ make", "built", "+ exit 2"], log.name), [])
            self.assertEqual(_after_recipe(out, log.name + ".missing"), [])
            # No error line: the step and its last lines.
            quiet = ["+ make", "built", "bits:stage:package", "+ tar c x", "tar: x: Cannot stat", "+ exit 2"]
            self.assertEqual(_after_recipe(quiet, log.name), ["(in bits' package step)", "tar: x: Cannot stat"])

    def test_only_the_end_of_a_large_log_is_read(self):
        from bits.build import failure as build_failure
        with tempfile.NamedTemporaryFile("wb", suffix=".log") as log:
            log.write(b"x" * 5000 + b" cut\r\n" + b"filler\n" * 400
                      + b"error: the cause\r\nmake: *** [all] Error 2\n")
            log.flush()
            with patch.object(build_failure, "LOG_TAIL_BYTES", 1000):
                with patch("builtins.open", wraps=open) as opened:
                    excerpt = build_failure._extract_error_excerpt(log.name)
                    lines = build_failure._log_tail(log.name)
                    self.assertEqual(build_failure._after_recipe(["make: *** [all] Error 2", "+ rsync",
                                                                  "rsync: not found"], log.name),
                                     ["rsync: not found"])
            self.assertIn("    error: the cause", excerpt)
            self.assertIn("    make: *** [all] Error 2", excerpt)
            self.assertTrue(lines[0] == "filler\n" and lines[-1] == "make: *** [all] Error 2\n")
            self.assertLessEqual(sum(len(ln) for ln in lines), 1000)    # its end only
            self.assertTrue(all(call.args[1] == "rb" for call in opened.call_args_list))

    def test_a_cmake_error_keeps_its_message(self):
        from bits.build.failure import _extract_error_excerpt
        with tempfile.NamedTemporaryFile("w", suffix=".log") as log:
            log.write("-- Found Python3\n"
                      "  an indented line before any error\n"
                      "CMake Error at cmake/modules/SearchInstalledSoftware.cmake:1149 (message):\n"
                      "  Without builtin_jsroot option http and webgui components are not working\n"
                      "  (second line of the message)\n"
                      "Call Stack (most recent call first):\n"
                      "  CMakeLists.txt:313 (include)\n"
                      "\n"
                      "-- Configuring incomplete, errors occurred!\n")
            log.flush()
            excerpt = _extract_error_excerpt(log.name).splitlines()
        matched = excerpt[:excerpt.index("  Last 9 lines of log:")]
        self.assertEqual(matched, [
            "  Matched error lines (last 4):",
            "    CMake Error at cmake/modules/SearchInstalledSoftware.cmake:1149 (message):",
            "      Without builtin_jsroot option http and webgui components are not working",
            "      (second line of the message)",
            "    -- Configuring incomplete, errors occurred!"])

    def test_a_long_cmake_message_keeps_the_error_line(self):
        from bits.build.failure import CMAKE_MESSAGE_LINES, _extract_error_excerpt
        with tempfile.NamedTemporaryFile("w", suffix=".log") as log:
            log.write("CMake Error at a.cmake:9 (message):\n"
                      + "".join("  reason %d\n" % i for i in range(40)) + "\n")
            log.flush()
            excerpt = _extract_error_excerpt(log.name).splitlines()
        matched = excerpt[:excerpt.index("  Last 12 lines of log:")]
        self.assertEqual(matched[1], "    CMake Error at a.cmake:9 (message):")
        self.assertEqual(matched[2:], ["      reason %d" % i for i in range(CMAKE_MESSAGE_LINES)])

    def test_a_download_with_the_wrong_sha256_names_it_once(self):
        from bits.build.failure import _extract_error_excerpt
        attempt = ("-- SHA256 hash of\n    /b/src/RenderCore.tar.gz\n"
                   "  does not match expected value\n"
                   "    expected: 'a09b'\n      actual: '45c9'\n"
                   "-- Hash mismatch, removing...\n")
        with tempfile.NamedTemporaryFile("w", suffix=".log") as log:
            log.write(attempt * 3 + "CMake Error at download-RENDERCORE.cmake:163 (message):\n"
                      "  Each download failed!\n\n" + "[  6%] Built target X\n" * 12)
            log.flush()
            excerpt = _extract_error_excerpt(log.name).splitlines()
        matched = excerpt[:excerpt.index("  Last 12 lines of log:")]
        self.assertEqual(matched, [
            "  Matched error lines (last 7):",
            "    -- SHA256 hash of",
            "        /b/src/RenderCore.tar.gz",
            "      does not match expected value",
            "        expected: 'a09b'",
            "          actual: '45c9'",
            "    CMake Error at download-RENDERCORE.cmake:163 (message):",
            "      Each download failed!"])

    def test_a_line_repeated_at_the_end_is_shown_there(self):
        from bits.build.failure import _extract_error_excerpt
        with tempfile.NamedTemporaryFile("w", suffix=".log") as log:
            log.write("make: *** [Makefile:10: all] Error 2\n"                 # an earlier, ignored one
                      + "".join("a%d.c:1: error: e%d\n" % (i, i) for i in range(16))
                      + "make: *** [Makefile:10: all] Error 2\n" + "x\n" * 12)
            log.flush()
            excerpt = _extract_error_excerpt(log.name).splitlines()
        matched = excerpt[:excerpt.index("  Last 12 lines of log:")]
        self.assertEqual(matched[-1], "    make: *** [Makefile:10: all] Error 2")
        self.assertEqual(len(matched), 16)

    def test_errors_without_an_error_colon_are_matched(self):
        from bits.build.failure import _ERROR_PATTERNS
        for line in ["FAILED: src/foo.o",
                     "Segmentation fault (core dumped)",
                     "error[E0425]: cannot find value `x` in this scope",
                     "tar: x: Cannot write: No space left on device",
                     "python3: foo.c:12: main: Assertion `x > 0' failed."]:
            self.assertTrue(_ERROR_PATTERNS.search(line), line)
        for line in ["-- Performing Test HAVE_FOO - Failed",
                     "[12/900] Building CXX object src/failed_jobs.cc.o",
                     "100% tests passed, 0 tests failed out of 12"]:
            self.assertFalse(_ERROR_PATTERNS.search(line), line)

    def test_a_cut_at_a_line_start_keeps_that_line(self):
        from bits.build.failure import _log_tail
        with tempfile.NamedTemporaryFile("wb", suffix=".log") as log:
            log.write(b"first\nsecond\nthird\n")
            log.flush()
            self.assertEqual(_log_tail(log.name, 13), ["second\n", "third\n"])   # at a line start
            self.assertEqual(_log_tail(log.name, 12), ["third\n"])                # in a line
            self.assertEqual(_log_tail(log.name, 18), ["second\n", "third\n"])   # 1 byte cut
            self.assertEqual(_log_tail(log.name, 19), ["first\n", "second\n", "third\n"])

    def test_a_failure_before_the_recipe_shows_its_own_lines(self):
        from bits.build.failure import _script_failure
        out = ["bits:stage:prepare",
               "/sw/GCC/etc/profile.d/init.sh: line 5: /sw/defaults-release/v1-1/etc/profile.d/init.sh: "
               "No such file or directory", "bits: done building"]
        self.assertEqual(_script_failure(out), [out[1]])
        self.assertEqual(_script_failure(["bits:stage:prepare", "stopped"]),
                         ["(in bits' prepare step)", "stopped"])

class HashPolicyBuildFallbackTest(unittest.TestCase):
    """Exercise the remote-first hash-policy decision in build_one_package."""

    remote_hash = "a" * 40
    local_hash = "b" * 40

    class StopAtBuildScript(Exception):
        pass

    private_sha = None                        # what the store's signature vouches for, if any

    def _run_package(self, work_dir, *, remote_tarball=False, prepare=None):
        arch = TEST_ARCHITECTURE
        remote_hash = self.remote_hash
        spec = {
            "package": "hash-policy-test", "version": "1.0",
            "revision_policy": "hash", "is_devel_pkg": False,
            "remote_revision_hash": self.remote_hash,
            "local_revision_hash": self.local_hash,
            "remote_hashes": [self.remote_hash],
            "local_hashes": [self.local_hash],
            "requires": [], "build_requires": [], "runtime_requires": [],
        }

        private_sha = getattr(self, "private_sha", None)

        class ReadOnlyStore:
            write_store = ""

            def fetch_symlinks(self, _spec):
                pass

            def verified_private(self, a, h):
                return private_sha if (a, h) == (arch, remote_hash) else None

            def writer_of(self, a, h):
                return "alice" if (a, h) == (arch, remote_hash) else None

            def fetch_tarball(self, _spec):
                if remote_tarball:
                    directory = os.path.join(
                        work_dir, resolve_store_path(arch, remote_hash))
                    os.makedirs(directory, exist_ok=True)
                    path = os.path.join(
                        directory,
                        "hash-policy-test-1.0-{}.{}.tar.gz".format(remote_hash, arch))
                    with _REAL_OPEN(path, "wb") as stream:
                        stream.write(b"remote")

        sync = ReadOnlyStore()
        args = Namespace(
            architecture=arch, defaults=["release"], workDir=work_dir,
            autoCleanup=False, aggressiveCleanup=False, docker=False,
            builders=2, referenceSources="", manifest=None,
        )
        cfg = Namespace(
            reuse_overlay=None, build_local=[], reuse_policy="strict",
            store_integrity=False, require_signed_reuse=False,
            parallel_sources=1,
        )
        ctx = _BuildLoopCtx(
            args=args, cfg=cfg, specs={spec["package"]: spec},
            work_dir=work_dir, sync_helper=sync, scheduler=None,
            main_package=spec["package"], raw_architecture=arch,
            devel_package_branch="", defaults_meta={}, build_targets="",
            packages=[], prefetch_executor=None, cmake_prefix_env=False,
            specs_for_checksum_phase=[], monitored_dirs={},
        )
        if prepare:
            ctx = prepare(ctx)

        real_open = _REAL_OPEN

        def stop_at_script(path, *open_args, **open_kwargs):
            if os.path.basename(os.fspath(path)) == "build_template.sh":
                raise self.StopAtBuildScript()
            return real_open(path, *open_args, **open_kwargs)

        def read_hash(path):
            try:
                with real_open(path) as stream:
                    return stream.read().strip("\n")
            except OSError:
                return "0"

        with patch("bits.build.run.store_hook"), \
             patch("bits.build.run.log_current_package"), \
             patch("bits.build.run.read_hash_file", side_effect=read_hash), \
             patch("bits.build.reuse.read_hash_file", side_effect=read_hash), \
             patch("bits.build.package.open", side_effect=stop_at_script, create=True):
            try:
                result = build_one_package(spec["package"], ctx)
            except self.StopAtBuildScript as stopped:
                result = stopped
        return result, spec

    def test_read_only_miss_uses_local_label_and_next_run_skips_build(self):
        with tempfile.TemporaryDirectory() as work_dir:
            result, spec = self._run_package(work_dir)
            self.assertIsInstance(result, self.StopAtBuildScript)
            self.assertEqual(self.local_hash, spec["hash"])
            self.assertEqual(self.local_hash, spec["revision"])
            spec_hash = spec["hash"]
            install_dir = os.path.join(
                work_dir, TEST_ARCHITECTURE, "hash-policy-test",
                "1.0-" + spec_hash)
            os.makedirs(install_dir, exist_ok=True)
            with _REAL_OPEN(os.path.join(install_dir, ".build-hash"), "w") as stream:
                stream.write(spec_hash)

            result, spec = self._run_package(work_dir)
            self.assertIsNone(result)
            self.assertEqual(self.local_hash, spec["hash"])
            self.assertEqual(self.local_hash, spec["revision"])

    def test_remote_match_is_preferred_to_existing_local_install(self):
        with tempfile.TemporaryDirectory() as work_dir:
            local_install = os.path.join(
                work_dir, TEST_ARCHITECTURE, "hash-policy-test",
                "1.0-" + self.local_hash)
            os.makedirs(local_install, exist_ok=True)
            with _REAL_OPEN(os.path.join(local_install, ".build-hash"), "w") as stream:
                stream.write(self.local_hash)

            result, spec = self._run_package(work_dir, remote_tarball=True)

            self.assertIsInstance(result, self.StopAtBuildScript)
            self.assertEqual(self.remote_hash, spec["hash"])
            self.assertEqual(self.remote_hash, spec["revision"])
            self.assertTrue(spec["cachedTarball"].endswith(
                "hash-policy-test-1.0-{}.{}.tar.gz".format(
                    self.remote_hash, TEST_ARCHITECTURE)))



class PlannedReuseBuiltAfterAllTest(unittest.TestCase):
    """Issue #141: a package planned as reused whose remote tarball the signed
    manifest does not vouch for gets the build-only dependencies the plan
    skipped back first, and its remote tarball stays gated on the next pass."""

    remote_hash = HashPolicyBuildFallbackTest.remote_hash
    local_hash = HashPolicyBuildFallbackTest.local_hash
    StopAtBuildScript = HashPolicyBuildFallbackTest.StopAtBuildScript
    _run_package = HashPolicyBuildFallbackTest._run_package

    def _run(self, work_dir, skipped, order, refused=False, planned=plan.REMOTE):
        def prepare(ctx):
            app = ctx.specs["hash-policy-test"]
            if refused:                           # what the pass before decided
                app["store_tarball_refused"] = True
                fetch = ctx.sync_helper.fetch_tarball

                def counted(spec):
                    self.fetched += 1
                    fetch(spec)
                ctx.sync_helper.fetch_tarball = counted
            ctx.specs["cmake"] = {"package": "cmake", "is_devel_pkg": False, "requires": [],
                                  "hash": "c" * 40, "revision": "1", "not_needed": True}
            app["requires"] = app["build_requires"] = ["cmake"]
            ctx.cfg.require_signed_reuse = True
            ctx.planned = {"hash-policy-test": planned, "cmake": plan.REMOTE}
            ctx.skipped, ctx.build_order = skipped, order
            ctx.full_order = ["cmake", "hash-policy-test"]
            self.ctx = ctx
            return ctx
        with patch("bits.build.reuse.trusted_reuse_index",
                   return_value={("other-arch", "0" * 40): "sha256:0"}):   # read, not it
            return self._run_package(work_dir, remote_tarball=True, prepare=prepare)

    def test_skipped_dependencies_come_back_first(self):
        with tempfile.TemporaryDirectory() as work_dir:
            order = []
            result, spec = self._run(work_dir, {"cmake"}, order)
            self.assertIsNone(result)
            self.assertEqual(order, ["cmake", "hash-policy-test"])
            self.assertEqual(self.ctx.skipped, set())
            self.assertEqual(set(self.ctx.specs["cmake"]), {"package", "is_devel_pkg", "requires"})
            self.assertTrue(spec["store_tarball_refused"])
            quarantined = os.path.join(work_dir, "QUARANTINE", resolve_store_path(TEST_ARCHITECTURE,
                                                                                  self.remote_hash))
            self.assertEqual(len(os.listdir(quarantined)), 1)     # kept aside, not left to reuse
            # The next pass (the same spec): it is built, the store not asked again.
            self.fetched = 0
            result, spec = self._run(work_dir, set(), [], refused=True)
            self.assertIsInstance(result, self.StopAtBuildScript)
            self.assertEqual((spec["cachedTarball"], self.fetched), ("", 0))

    def test_without_skipped_dependencies_it_is_built_at_once(self):
        for skipped, planned in ((set(), plan.REMOTE), ({"cmake"}, plan.BUILD)):
            with self.subTest(planned=planned), tempfile.TemporaryDirectory() as work_dir:
                order = []
                result, spec = self._run(work_dir, skipped, order, planned=planned)
                self.assertIsInstance(result, self.StopAtBuildScript)
                self.assertEqual((order, spec["cachedTarball"]), ([], ""))


class InstallDirGuardTest(unittest.TestCase):
    """An install dir that is not the package's own (a version of "..") is never removed."""

    _run_package = HashPolicyBuildFallbackTest._run_package
    StopAtBuildScript = HashPolicyBuildFallbackTest.StopAtBuildScript
    remote_hash = HashPolicyBuildFallbackTest.remote_hash
    local_hash = HashPolicyBuildFallbackTest.local_hash

    def test_an_architecture_or_path_out_of_place_is_refused(self):
        from bits.build.run import check_architecture
        from bits.utilities import own_install_dir
        for arch in ("x86_64-el9/..", "..", "a..b", "", "x86_64 el9", "/abs"):
            with self.subTest(arch=arch), self.assertRaises(SystemExit):
                check_architecture(arch)
        for arch in ("slc7_x86-64", "x86_64-el10-gcc15-opt", "osx_arm64", "share", "el9.5_x86-64"):
            check_architecture(arch)
        for path in ("/w/el9/../PACKED/TARS", "/w/el9/x/.", "/elsewhere/el9/x/1"):
            with self.subTest(path=path), self.assertRaises(SystemExit):
                own_install_dir("/w", path)
        own_install_dir("/w", "/w/el9/cms/x/1-1")

    def test_refused_before_anything_is_removed(self):
        def prepare(ctx):
            spec = ctx.specs["hash-policy-test"]
            spec["version"], spec["force_revision"] = "..", ""
            return ctx
        with tempfile.TemporaryDirectory() as work_dir:
            other = os.path.join(work_dir, TEST_ARCHITECTURE, "other", "1-1")
            os.makedirs(other)
            with self.assertRaises(SystemExit):
                self._run_package(work_dir, prepare=prepare)
            self.assertTrue(os.path.isdir(other))


class PackedHereTest(unittest.TestCase):
    """The signed-reuse gate exempts only a tarball a build here packed, as it was packed:
    not one merely on disk before the fetch (an interrupted run's download, a refused
    one, one fetched with the gate off or by another bits process)."""

    remote_hash = HashPolicyBuildFallbackTest.remote_hash
    local_hash = HashPolicyBuildFallbackTest.local_hash
    StopAtBuildScript = HashPolicyBuildFallbackTest.StopAtBuildScript
    _run_package = HashPolicyBuildFallbackTest._run_package

    index = {("other-arch", "0" * 40): "sha256:0"}   # a signed manifest was read, without this package

    def _run(self, work_dir, store=False):
        def prepare(ctx):
            ctx.cfg.require_signed_reuse = True
            fetch = ctx.sync_helper.fetch_tarball

            def keeps_a_file_on_disk(spec):          # as the store backends do
                self.fetches += 1
                if not glob.glob(os.path.join(work_dir, resolve_store_path(
                        TEST_ARCHITECTURE, self.remote_hash), "*gz")):
                    fetch(spec)
            ctx.sync_helper.fetch_tarball = keeps_a_file_on_disk
            return ctx
        self.fetches = 0
        with patch("bits.build.reuse.trusted_reuse_index", return_value=self.index):
            return self._run_package(work_dir, prepare=prepare, remote_tarball=store)[1]

    def _tarball(self, work_dir, data=b"on disk"):
        directory = os.path.join(work_dir, resolve_store_path(TEST_ARCHITECTURE, self.remote_hash))
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "hash-policy-test-1.0-%s.%s.tar.gz" % (self.remote_hash,
                                                                               TEST_ARCHITECTURE))
        with _REAL_OPEN(path, "wb") as stream:
            stream.write(data)
        return path

    def test_a_tarball_already_on_disk_is_gated(self):
        with tempfile.TemporaryDirectory() as work_dir:
            path = self._tarball(work_dir)
            spec = self._run(work_dir)
            self.assertEqual((spec["cachedTarball"], os.path.exists(path)), ("", False))

    def test_one_on_disk_refused_is_asked_of_the_store_once(self):
        import hashlib
        self.private_sha = "sha256:" + hashlib.sha256(b"remote").hexdigest()   # the store's copy
        with tempfile.TemporaryDirectory() as work_dir:
            path = self._tarball(work_dir)                     # an older, unrecorded copy
            spec = self._run(work_dir, store=True)
            self.assertEqual((spec["cachedTarball"], self.fetches), (path, 2))
            with _REAL_OPEN(path, "rb") as stream:
                self.assertEqual(stream.read(), b"remote")
            self.assertNotIn("store_tarball_refused", spec)
            from bits.utilities import _file_id
            self.assertEqual(spec["_checked_tarball"], (_file_id(path), self.private_sha))
            self.private_sha = None                            # not vouched for: built
            self._tarball(work_dir)
            spec = self._run(work_dir, store=True)
            self.assertEqual((spec["cachedTarball"], self.fetches, spec["store_tarball_refused"]),
                             ("", 2, True))
            self.assertNotIn("_tarball_vouched", spec)
            self.assertNotIn("_checked_tarball", spec)

    def test_without_a_manifest_read_it_is_not_reused_but_left(self):
        with tempfile.TemporaryDirectory() as work_dir:
            path = self._tarball(work_dir)
            self.index = {}                                    # offline, or none loadable
            spec = self._run(work_dir)
            self.assertEqual(spec["cachedTarball"], "")
            self.assertTrue(os.path.exists(path))
            self.assertNotIn("store_tarball_refused", spec)

    def test_a_tarball_that_cannot_be_moved_aside_is_not_reused(self):
        with tempfile.TemporaryDirectory() as work_dir:
            path = self._tarball(work_dir)
            with patch("bits.store.packed_ledger.quarantine", side_effect=OSError("EXDEV")), \
                 self.assertLogs("bits", "WARNING"):
                spec = self._run(work_dir)
            self.assertEqual((spec["cachedTarball"], spec["store_tarball_refused"]), ("", True))
            self.assertTrue(os.path.exists(path))

    def test_one_packed_here_is_reused_unless_changed_since(self):
        from test_packed_ledger import record
        with tempfile.TemporaryDirectory() as work_dir:
            path = self._tarball(work_dir)
            record(work_dir, path)
            spec = self._run(work_dir)
            self.assertEqual((spec["cachedTarball"], spec.get("_tarball_vouched")), (path, True))
            self.assertTrue(spec["_packed_earlier"])            # the manifest says it is not this run's
            self._tarball(work_dir, b"replaced")
            self.assertEqual(self._run(work_dir)["cachedTarball"], "")


class PrivateReuseTest(unittest.TestCase):
    """A restricted build bits-store's signature vouches for (checked on download)
    passes signed reuse without a signed manifest; bytes other than vouched do not."""

    remote_hash = HashPolicyBuildFallbackTest.remote_hash
    local_hash = HashPolicyBuildFallbackTest.local_hash
    StopAtBuildScript = HashPolicyBuildFallbackTest.StopAtBuildScript
    _run_package = HashPolicyBuildFallbackTest._run_package

    def _run(self, sha):
        self.private_sha = sha

        def prepare(ctx):
            ctx.cfg.require_signed_reuse = True
            return ctx
        with tempfile.TemporaryDirectory() as work_dir, \
             patch("bits.build.reuse.trusted_reuse_index", return_value={}):
            return self._run_package(work_dir, remote_tarball=True, prepare=prepare)[1]

    def test_vouched_by_its_signature(self):
        import hashlib
        good = "sha256:" + hashlib.sha256(b"remote").hexdigest()
        spec = self._run(good)
        self.assertTrue(spec["cachedTarball"])
        self.assertTrue(spec["_tarball_vouched"])               # its listing is not read again
        self.assertFalse(spec["_packed_earlier"])               # fetched, not an earlier run's here
        self.assertEqual(spec["store_tarball_by"], "alice")                       # whose upload
        spec = self._run("sha256:" + "0" * 64)
        self.assertEqual((spec["cachedTarball"], spec.get("store_tarball_by")), ("", None))  # other bytes
        self.assertEqual(self._run(None)["cachedTarball"], "")                  # not vouched


class EnterTargetTest(unittest.TestCase):
    def test_built_version(self):
        spec = {"package": "Athena", "version": "25.0.71", "revision": "1"}
        self.assertEqual(enter_target("Athena", spec, "release_atlas_gcc15_dbg"),
                         "Athena/25.0.71-1")

    def test_no_spec_falls_back_to_latest(self):
        self.assertEqual(enter_target("Athena", None, "release_atlas_gcc15_dbg"),
                         "Athena/latest-release_atlas_gcc15_dbg")

    def test_the_latest_alias_is_mentioned_with_the_version(self):
        spec = {"package": "Athena", "version": "25.0.71", "revision": "1"}
        self.assertIn("Athena/latest-release_atlas_gcc15_dbg enters the newest build",
                      latest_alias_note("Athena", spec, "release_atlas_gcc15_dbg"))
        self.assertEqual(latest_alias_note("Athena", None, "release_atlas_gcc15_dbg"), "")
        self.assertEqual(latest_alias_note("Athena", spec, ""), "")      # no family: no alias


if __name__ == '__main__':
    unittest.main()
