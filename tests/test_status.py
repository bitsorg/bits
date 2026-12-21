# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for src/bits/status.py — bits status command."""

import json
import os
import shutil
import tempfile
import unittest
from collections import OrderedDict
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from bits.status import (
    ALREADY_INSTALLED,
    BUILD_FROM_SOURCE,
    FROM_REMOTE_STORE,
    FROM_STORE,
    HASH_UNKNOWN,
    LOCAL_CHECKOUT,
    LOCAL_CHECKOUT_UNCHANGED,
    SYMLINK_FROM_DEPLOYMENT,
    _classify,
    _is_already_installed,
    _local_build,
    _scan_local_tars,
    _try_populate_refs,
)
from bits.commands.status import _emit_json, _emit_table
from bits.hashing import store_hashes
from bits.build.run import add_initdotsh_hash_marker, prepare_hash_inputs
from bits.build.config import BuildConfig


# ── Helpers ────────────────────────────────────────────────────────────────────

def _make_spec(pkg="mylib", version="1.0", tag="v1.0",
               is_devel=False, source="https://github.com/ex/mylib.git",
               remote_hashes=None, local_hashes=None,
               remote_revision_hash=None, local_revision_hash=None,
               devel_hash="", deps_hash=""):
    """Build a minimal spec dict for testing."""
    rh = remote_revision_hash or "aabbcc" + "0" * 34
    lh = local_revision_hash or "ddeeff" + "0" * 34
    spec = OrderedDict({
        "package":               pkg,
        "version":               version,
        "tag":                   tag,
        "source":                source,
        "recipe":                "#!/bin/bash\nmake",
        "requires":              [],
        "build_requires":        [],
        "runtime_requires":      [],
        "hash":                  rh,
        "remote_revision_hash":  rh,
        "local_revision_hash":   lh,
        "remote_hashes":         remote_hashes or [rh],
        "local_hashes":          local_hashes or [lh],
        "is_devel_pkg":          is_devel,
        "devel_hash":            devel_hash,
        "deps_hash":             deps_hash,
        "scm_refs":              {},
        "commit_hash":           "0",
        "revision":              "1",
    })
    if is_devel:
        spec["devel_hash"] = devel_hash
    return spec


def _write_build_hash(work_dir: str, arch: str, pkg: str, version: str,
                      revision: str, hash_value: str) -> str:
    """Write a .build-hash sentinel file under INSTALLROOT and return its path."""
    install_path = os.path.join(work_dir, arch, pkg, "{}-{}".format(version, revision))
    os.makedirs(install_path, exist_ok=True)
    hash_file = os.path.join(install_path, ".build-hash")
    with open(hash_file, "w") as fh:
        fh.write(hash_value)
    return hash_file


def _write_tars_symlink(work_dir: str, arch: str, pkg: str, version: str,
                        revision: str, hash_value: str) -> None:
    """Create the TARS symlink tree for a package tarball."""
    tarball_name = "{}-{}-{}.{}.tar.gz".format(pkg, version, revision, arch)
    store_dir = os.path.join(work_dir, "TARS", arch, "store",
                             hash_value[:2], hash_value)
    os.makedirs(store_dir, exist_ok=True)
    tarball_path = os.path.join(store_dir, tarball_name)
    with open(tarball_path, "wb") as fh:
        fh.write(b"fake tarball")
    symlink_dir = os.path.join(work_dir, "TARS", arch, pkg)
    os.makedirs(symlink_dir, exist_ok=True)
    symlink_path = os.path.join(symlink_dir, tarball_name)
    rel_target = os.path.join(
        "../..", arch, "store", hash_value[:2], hash_value, tarball_name
    )
    if not os.path.exists(symlink_path):
        os.symlink(rel_target, symlink_path)


# ── _try_populate_refs ─────────────────────────────────────────────────────────

class TestStatusSymlinkSelection(unittest.TestCase):
    def test_selection_matches_build_policy_and_reports_source(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            deployment = os.path.join(tmpdir, "deployment")
            work = os.path.join(tmpdir, "work")
            source = os.path.join(deployment, "arch", "external", "mylib", "1.0-1")
            os.makedirs(os.path.join(source, "etc", "profile.d"))
            with open(os.path.join(source, "etc", "profile.d", "init.sh"), "w") as fh:
                fh.write("# deployed init\n")
            with open(os.path.join(source, ".build-hash"), "w") as fh:
                fh.write("aabbcc" + "0" * 34 + "\n")
            spec = _make_spec()
            spec["pkg_family"] = "external"
            cfg = BuildConfig.from_args(SimpleNamespace(
                symlinkPackagesFrom=deployment, symlinkPolicy="strict"))
            self.assertEqual(_classify(spec, work, "arch", symlink_cfg=cfg),
                             SYMLINK_FROM_DEPLOYMENT)
            self.assertEqual(spec["symlink_source"], source)
            with patch("sys.stdout", new_callable=StringIO) as stdout:
                _emit_json([dict(package="mylib", version="1.0", hash=spec["hash"],
                                 state=SYMLINK_FROM_DEPLOYMENT, source=source)], "arch")
            self.assertEqual(json.loads(stdout.getvalue())["packages"][0]["source"], source)

            local = os.path.join(work, "arch", "external", "mylib", "1.0-1")
            os.makedirs(os.path.join(local, "etc", "profile.d"))
            with open(os.path.join(local, "etc", "profile.d", "init.sh"), "w") as fh:
                fh.write("# installed init\n")
            with open(os.path.join(local, ".build-hash"), "w") as fh:
                fh.write("aabbcc" + "0" * 34 + "\n")
            installed_spec = _make_spec()
            installed_spec["pkg_family"] = "external"
            self.assertEqual(_classify(installed_spec, work, "arch", symlink_cfg=cfg),
                             ALREADY_INSTALLED)
            shutil.rmtree(local)

            with open(os.path.join(source, ".build-hash"), "w") as fh:
                fh.write("different\n")
            mismatched = _make_spec()
            mismatched["pkg_family"] = "external"
            self.assertEqual(_classify(mismatched, work, "arch", symlink_cfg=cfg),
                             BUILD_FROM_SOURCE)
            relaxed = BuildConfig.from_args(SimpleNamespace(
                symlinkPackagesFrom=deployment, symlinkPolicy="relaxed"))
            relaxed_spec = _make_spec()
            relaxed_spec["pkg_family"] = "external"
            self.assertEqual(_classify(relaxed_spec, work, "arch", symlink_cfg=relaxed),
                             SYMLINK_FROM_DEPLOYMENT)
            self.assertEqual(relaxed_spec["hash"], "different")
            excluded = BuildConfig.from_args(SimpleNamespace(
                symlinkPackagesFrom=deployment, symlinkPolicy="relaxed",
                buildLocal="mylib"))
            excluded_spec = _make_spec()
            excluded_spec["pkg_family"] = "external"
            self.assertEqual(_classify(excluded_spec, work, "arch", symlink_cfg=excluded),
                             BUILD_FROM_SOURCE)


# ── _try_populate_refs ─────────────────────────────────────────────────────────

class TestTryPopulateRefs(unittest.TestCase):
    def test_no_mirror_sets_empty_refs(self):
        spec = _make_spec()
        with tempfile.TemporaryDirectory() as tmpdir:
            _try_populate_refs(spec, tmpdir, "mylib")
        self.assertEqual(spec["scm_refs"], {})

    def test_existing_mirror_populated_via_git(self):
        """When a mirror exists, refs are read from it via list_refs_cmd."""
        spec = _make_spec()
        fake_refs = {"refs/heads/main": "abc123", "refs/tags/v1.0": "def456"}
        scm_mock = MagicMock()
        scm_mock.exec.return_value = (0, "abc123 refs/heads/main\ndef456 refs/tags/v1.0\n")
        scm_mock.list_refs_cmd.return_value = ["git", "ls-remote", "."]
        scm_mock.parse_refs.return_value = fake_refs
        spec["scm"] = scm_mock
        with tempfile.TemporaryDirectory() as tmpdir:
            mirror = os.path.join(tmpdir, "mylib")
            os.makedirs(mirror)
            _try_populate_refs(spec, tmpdir, "mylib")
        self.assertEqual(spec["scm_refs"], fake_refs)

    def test_git_failure_falls_back_to_empty(self):
        """If the git command fails, scm_refs stays empty (no crash)."""
        spec = _make_spec()
        scm_mock = MagicMock()
        scm_mock.exec.side_effect = RuntimeError("git exploded")
        scm_mock.list_refs_cmd.return_value = ["git", "ls-remote", "."]
        spec["scm"] = scm_mock
        with tempfile.TemporaryDirectory() as tmpdir:
            mirror = os.path.join(tmpdir, "mylib")
            os.makedirs(mirror)
            _try_populate_refs(spec, tmpdir, "mylib")
        self.assertEqual(spec.get("scm_refs"), {})


# ── prepare_hash_inputs (shared with build) ───────────────────────────────────

class TestPrepareHashInputs(unittest.TestCase):
    """The hash inputs status resolves, with build's own function."""

    def _prepare(self, spec, specs=None, default_vars=None):
        spec.setdefault("scm_refs", {})
        prepare_hash_inputs(spec, specs or {spec["package"]: spec}, ["release"],
                            default_vars or {}, "/recipes")

    def test_branch_ref_resolved(self):
        spec = _make_spec(tag="main")
        spec["scm_refs"] = {"refs/heads/main": "deadbeef"}
        self._prepare(spec)
        self.assertEqual(spec["commit_hash"], "deadbeef")

    def test_tag_falls_back_to_tag_string(self):
        spec = _make_spec(tag="v1.0")
        self._prepare(spec)
        self.assertEqual(spec["commit_hash"], "v1.0")

    # One commit under three names: a branch, a lightweight tag and an annotated one
    # (whose refs/tags/<name> is the tag object, its commit under <name>^{}).
    _REFS = {"refs/heads/LCG_110": "c0" * 20, "refs/tags/LCG_110d": "c0" * 20,
             "refs/tags/LCG_110e": "f6" * 20, "refs/tags/LCG_110e^{}": "c0" * 20}

    def _provider_and_view(self, name, provider=True):
        pool = _make_spec(pkg="lcg.bits", version="1", tag=name)
        pool["scm_refs"] = dict(self._REFS)
        if provider:
            pool["provides_repository"] = True
        view = _make_spec(pkg="lcg-view", version="LCG_110d", tag="LCG_110d")
        del view["source"]
        view["requires"] = ["lcg.bits"]
        specs = {"lcg.bits": pool, "lcg-view": view}
        for p in ("lcg.bits", "lcg-view"):
            for k in ("remote_revision_hash", "local_revision_hash", "hash"):
                specs[p].pop(k, None)
            self._prepare(specs[p], specs)
            store_hashes(p, specs, consider_relocation=False)
            specs[p]["hash"] = specs[p]["remote_revision_hash"]
        return pool, view

    def test_provider_is_its_commit_under_a_branch_or_a_tag(self):
        """A release's tag gives what requires the provider the hashes of the branch."""
        by_branch = self._provider_and_view("LCG_110")
        self.assertEqual(by_branch[0]["commit_hash"], "c0" * 20)
        for name in ("LCG_110d", "LCG_110e"):
            pool, view = self._provider_and_view(name)
            self.assertEqual(pool["commit_hash"], "c0" * 20, name)
            self.assertEqual(view["hash"], by_branch[1]["hash"], name)

        # and it is the commit that is hashed: another one gives another hash
        moved = dict(self._REFS, **{"refs/heads/LCG_110": "d1" * 20})
        with patch.object(TestPrepareHashInputs, "_REFS", moved):
            self.assertNotEqual(self._provider_and_view("LCG_110")[1]["hash"], by_branch[1]["hash"])

    def test_provider_named_by_a_branch_and_a_tag_is_the_tag_s(self):
        """As repo_provider checks it out (tags first): the hash is of what is built."""
        both = dict(self._REFS, **{"refs/tags/LCG_110": "e7" * 20, "refs/tags/LCG_110^{}": "a9" * 20})
        with patch.object(TestPrepareHashInputs, "_REFS", both):
            self.assertEqual(self._provider_and_view("LCG_110")[0]["commit_hash"], "a9" * 20)

    def test_provider_named_by_a_commit_keeps_it(self):
        with patch("bits.build.run.warning") as warn:
            self.assertEqual(self._provider_and_view("ab" * 20)[0]["commit_hash"], "ab" * 20)
            self.assertEqual(self._provider_and_view("LCG_110d")[0]["commit_hash"], "c0" * 20)
        warn.assert_not_called()

    def test_provider_whose_name_is_not_among_the_refs_warns(self):
        """Refs not listed (offline, a stale mirror): hashed by name, and said so."""
        for refs in ({}, self._REFS):
            with patch.object(TestPrepareHashInputs, "_REFS", refs), \
                 patch("bits.build.run.warning") as warn:
                self.assertEqual(self._provider_and_view("LCG_112")[0]["commit_hash"], "LCG_112")
            warn.assert_called_once()
            self.assertIn("not among the refs", warn.call_args[0][0])

    def test_package_built_from_a_tag_keeps_the_tag_name(self):
        """Only providers: every other package's hash has its tag's name in it."""
        for name in ("LCG_110d", "LCG_110e"):
            self.assertEqual(self._provider_and_view(name, provider=False)[0]["commit_hash"], name)
        self.assertNotEqual(self._provider_and_view("LCG_110d", provider=False)[1]["hash"],
                            self._provider_and_view("LCG_110", provider=False)[1]["hash"])

    def test_no_source_sets_zero(self):
        spec = _make_spec()
        del spec["source"]
        self._prepare(spec)
        self.assertEqual(spec["commit_hash"], "0")

    def test_tarball_sources_use_tag_as_commit_hash(self):
        """Tarball-only recipes hash like build, which uses the tag."""
        spec = _make_spec(tag="1.0")
        del spec["source"]
        spec["sources"] = ["https://example.org/source-1.0.tar.gz"]
        self._prepare(spec)
        self.assertEqual(spec["commit_hash"], "1.0")

    def test_hash_inputs_expand_recipe_variables_like_build(self):
        spec = _make_spec(tag="%(gmpVersion)s")
        del spec["source"]
        spec["variables"] = OrderedDict(gmpVersion="6.3.0")
        spec["sources"] = ["https://example.org/gmp-%(gmpVersion)s.tar.gz"]
        spec["patches"] = ["gmp-%(gmpVersion)s.patch"]
        spec["recipe"] = "build %(gmpVersion)s"
        self._prepare(spec)
        self.assertEqual(spec["tag"], "6.3.0")
        self.assertEqual(spec["commit_hash"], "6.3.0")
        self.assertEqual(spec["sources"], ["https://example.org/gmp-6.3.0.tar.gz"])
        self.assertEqual(spec["patches"], ["gmp-6.3.0.patch"])
        self.assertEqual(spec["recipe"], "build 6.3.0")

    def test_date_tag_expanded(self):
        spec = _make_spec(tag="v%(year)s-1")
        self._prepare(spec)
        self.assertNotIn("%(year)s", spec["tag"])

    def test_python_version_variables(self):
        """A package requiring Python gets build's python_* variables."""
        spec = _make_spec(pkg="pyext")
        spec["requires"] = ["Python"]
        spec["recipe"] = "pip install --prefix lib/python%(python_major_minor)s"
        python = _make_spec(pkg="Python", version="v3.12.4")
        self._prepare(spec, specs={"pyext": spec, "Python": python})
        self.assertEqual(spec["variables"]["python_major_minor_str"], "312")
        self.assertEqual(spec["recipe"], "pip install --prefix lib/python3.12")

    def test_python_gets_its_own_version_variables(self):
        python = _make_spec(pkg="Python", version="3.12.4")
        python["recipe"] = "ln -s python%(python_major_minor)s python3"
        self._prepare(python)
        self.assertEqual(python["variables"]["python_major_minor"], "3.12")
        self.assertEqual(python["recipe"], "ln -s python3.12 python3")

    def test_python_own_recipe_stays_soft(self):
        # A shell % and an unknown %(x)s are left as they were (same hash).
        python = _make_spec(pkg="Python", version="3.12.4")
        python["recipe"] = "echo %(release)s %(other)s; X=${V%.*}; printf '%%s' x"
        self._prepare(python, default_vars={"release": "r1"})
        self.assertEqual(python["recipe"], "echo r1 %(other)s; X=${V%.*}; printf '%%s' x")

    def test_non_string_variables(self):
        spec = _make_spec()
        spec["variables"] = OrderedDict(jobs=4, ver=3.10)
        spec["recipe"] = "make -j%(jobs)s V=%(ver)s"
        with self.assertLogs(level="WARNING") as logs:
            self._prepare(spec)
        self.assertEqual(spec["recipe"], "make -j4 V=3.1")
        self.assertIn("quote it", "\n".join(logs.output))   # 3.10 read as 3.1

    def test_defaults_expand_recipe_makes_body_strict(self):
        # Without it, profile variables are applied softly: unknown ones stay.
        spec = _make_spec()
        spec["recipe"] = "echo %(known)s %(unknown)s"
        self._prepare(spec, default_vars={"known": "k"})
        self.assertEqual(spec["recipe"], "echo k %(unknown)s")
        spec = _make_spec()
        spec["recipe"] = "echo %(known)s %(unknown)s"
        spec.setdefault("scm_refs", {})
        with self.assertRaises(SystemExit):
            prepare_hash_inputs(spec, {"mylib": spec}, ["release"], {"known": "k"},
                                "/recipes", default_expand_recipe=True)

    def test_a_recipe_variable_can_name_a_defaults_variable(self):
        # The defaults' variables are known where the recipe's own are expanded.
        spec = _make_spec()
        spec["variables"] = {"flavour_dir": "x-%(known)s"}
        self._prepare(spec, default_vars={"known": "k"})
        self.assertEqual(spec["variables"]["flavour_dir"], "x-k")

    def test_devel_package_tag_before_version(self):
        """The devel callback runs before the version is resolved."""
        spec = _make_spec(version="%(tag)s", tag="v1.0", is_devel=True)

        def devel(s):
            s["tag"] = "my-branch"
            s["commit_hash"] = "0"
        spec["scm_refs"] = {}
        prepare_hash_inputs(spec, {"mylib": spec}, ["release"], {}, "/recipes",
                            devel=devel)
        self.assertEqual(spec["version"], "my-branch")
        self.assertEqual(spec["commit_hash"], "0")


# ── _is_already_installed ──────────────────────────────────────────────────────

class TestIsAlreadyInstalled(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.arch = "slc9_x86-64"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_matching_hash_returns_true(self):
        spec = _make_spec(pkg="zlib", version="1.2.13", remote_revision_hash="aabb" + "0" * 36)
        spec["hash"] = spec["remote_revision_hash"]
        spec["revision"] = "1"
        _write_build_hash(self.tmp, self.arch, "zlib", "1.2.13", "1", spec["hash"])
        self.assertTrue(_is_already_installed(spec, self.tmp, self.arch))

    def test_mismatched_hash_returns_false(self):
        spec = _make_spec(pkg="zlib", version="1.2.13", remote_revision_hash="aabb" + "0" * 36)
        spec["hash"] = spec["remote_revision_hash"]
        spec["revision"] = "1"
        _write_build_hash(self.tmp, self.arch, "zlib", "1.2.13", "1", "differenthash")
        self.assertFalse(_is_already_installed(spec, self.tmp, self.arch))

    def test_no_hash_file_returns_false(self):
        spec = _make_spec(pkg="boost", version="1.83.0", remote_revision_hash="ccdd" + "0" * 36)
        spec["hash"] = spec["remote_revision_hash"]
        spec["revision"] = "1"
        self.assertFalse(_is_already_installed(spec, self.tmp, self.arch))

    def test_cvmfs_symlink_returns_true(self):
        """A symlink that resolves to an existing directory → CVMFS, always installed."""
        spec = _make_spec(pkg="root", version="6.32.0", remote_revision_hash="eeff" + "0" * 36)
        spec["hash"] = spec["remote_revision_hash"]
        spec["revision"] = "1"
        real_dir = os.path.join(self.tmp, "cvmfs_real", "root")
        os.makedirs(real_dir)
        install_parent = os.path.join(self.tmp, self.arch, "root")
        os.makedirs(install_parent, exist_ok=True)
        link_path = os.path.join(install_parent, "6.32.0-1")
        os.symlink(real_dir, link_path)
        self.assertTrue(_is_already_installed(spec, self.tmp, self.arch))


# ── _scan_local_tars ──────────────────────────────────────────────────────────

class TestScanLocalTars(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.arch = "slc9_x86-64"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_matching_remote_hash_returns_true(self):
        rh = "aabbccddeeff" + "0" * 28
        spec = _make_spec(pkg="mylib", version="1.0",
                          remote_revision_hash=rh, remote_hashes=[rh])
        spec["hash"] = rh
        spec["revision"] = "1"
        _write_tars_symlink(self.tmp, self.arch, "mylib", "1.0", "1", rh)
        self.assertTrue(_scan_local_tars(spec, self.tmp, self.arch))

    def test_no_tarball_returns_false(self):
        rh = "aabbccddeeff" + "0" * 28
        spec = _make_spec(pkg="mylib", version="1.0",
                          remote_revision_hash=rh, remote_hashes=[rh])
        spec["hash"] = rh
        spec["revision"] = "1"
        self.assertFalse(_scan_local_tars(spec, self.tmp, self.arch))

    def test_wrong_hash_returns_false(self):
        rh_good = "aabbccddeeff" + "0" * 28
        rh_bad  = "112233445566" + "0" * 28
        spec = _make_spec(pkg="mylib", version="1.0",
                          remote_revision_hash=rh_good, remote_hashes=[rh_good])
        spec["hash"] = rh_good
        spec["revision"] = "1"
        _write_tars_symlink(self.tmp, self.arch, "mylib", "1.0", "1", rh_bad)
        self.assertFalse(_scan_local_tars(spec, self.tmp, self.arch))

    def test_local_hash_matches_local_symlink(self):
        rh = "aabbccddeeff" + "0" * 28
        lh = "ddeeff112233" + "0" * 28
        spec = _make_spec(pkg="mylib", version="1.0",
                          remote_revision_hash=rh, local_revision_hash=lh,
                          remote_hashes=[rh], local_hashes=[lh])
        spec["hash"] = lh
        spec["revision"] = "local1"
        # Write a "local" revision tarball
        tarball_name = "mylib-1.0-local1.{}.tar.gz".format(self.arch)
        store_dir = os.path.join(self.tmp, "TARS", self.arch, "store", lh[:2], lh)
        os.makedirs(store_dir, exist_ok=True)
        with open(os.path.join(store_dir, tarball_name), "wb") as fh:
            fh.write(b"data")
        symlink_dir = os.path.join(self.tmp, "TARS", self.arch, "mylib")
        os.makedirs(symlink_dir, exist_ok=True)
        rel = os.path.join("../..", self.arch, "store", lh[:2], lh, tarball_name)
        os.symlink(rel, os.path.join(symlink_dir, tarball_name))
        self.assertTrue(_scan_local_tars(spec, self.tmp, self.arch))

    def test_dangling_symlink_ignored(self):
        rh = "aabbccddeeff" + "0" * 28
        spec = _make_spec(pkg="mylib", version="1.0",
                          remote_revision_hash=rh, remote_hashes=[rh])
        spec["hash"] = rh
        spec["revision"] = "1"
        # Create the symlink dir but no real tarball file
        symlink_dir = os.path.join(self.tmp, "TARS", self.arch, "mylib")
        os.makedirs(symlink_dir, exist_ok=True)
        tarball_name = "mylib-1.0-1.{}.tar.gz".format(self.arch)
        rel = os.path.join("../..", self.arch, "store", rh[:2], rh, tarball_name)
        os.symlink(rel, os.path.join(symlink_dir, tarball_name))
        # Symlink points nowhere (no actual tarball created)
        self.assertFalse(_scan_local_tars(spec, self.tmp, self.arch))


# ── _local_build ──────────────────────────────────────────────────────────────

class TestLocalBuild(unittest.TestCase):
    RH = "aabbccddeeff" + "0" * 28
    LH = "ddeeff112233" + "0" * 28

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.arch = "slc9_x86-64"
        self.spec = _make_spec(pkg="mylib", version="1.0",
                               remote_revision_hash=self.RH, local_revision_hash=self.LH)

    def test_local_build_of_the_local_hash(self):
        _write_tars_symlink(self.tmp, self.arch, "mylib", "1.0", "local1", self.LH)
        self.assertEqual(_local_build(self.spec, self.tmp, self.arch), ("local1", self.LH))

    def test_nothing_built(self):
        self.assertIsNone(_local_build(self.spec, self.tmp, self.arch))

    def test_local_build_of_another_hash(self):
        _write_tars_symlink(self.tmp, self.arch, "mylib", "1.0", "local1", "99" * 20)
        self.assertIsNone(_local_build(self.spec, self.tmp, self.arch))

    def test_remote_build_is_preferred(self):
        _write_tars_symlink(self.tmp, self.arch, "mylib", "1.0", "local1", self.LH)
        _write_tars_symlink(self.tmp, self.arch, "mylib", "1.0", "1", self.RH)
        self.assertIsNone(_local_build(self.spec, self.tmp, self.arch))

    def test_later_local_revision_of_the_same_hash(self):
        _write_tars_symlink(self.tmp, self.arch, "mylib", "1.0", "local1", "99" * 20)
        _write_tars_symlink(self.tmp, self.arch, "mylib", "1.0", "local2", self.LH)
        self.assertEqual(_local_build(self.spec, self.tmp, self.arch), ("local2", self.LH))


# ── _classify ─────────────────────────────────────────────────────────────────

class TestClassify(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.arch = "slc9_x86-64"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _spec(self, **kwargs):
        return _make_spec(**kwargs)

    def test_already_installed(self):
        rh = "aabb" + "0" * 36
        spec = self._spec(pkg="zlib", version="1.2.13",
                          remote_revision_hash=rh, remote_hashes=[rh])
        spec["hash"] = rh
        spec["revision"] = "1"
        _write_build_hash(self.tmp, self.arch, "zlib", "1.2.13", "1", rh)
        self.assertEqual(_classify(spec, self.tmp, self.arch), ALREADY_INSTALLED)

    def test_from_store(self):
        rh = "ccdd" + "0" * 36
        spec = self._spec(pkg="boost", version="1.83.0",
                          remote_revision_hash=rh, remote_hashes=[rh])
        spec["hash"] = rh
        spec["revision"] = "1"
        _write_tars_symlink(self.tmp, self.arch, "boost", "1.83.0", "1", rh)
        self.assertEqual(_classify(spec, self.tmp, self.arch), FROM_STORE)

    def test_build_from_source(self):
        rh = "eeff" + "0" * 36
        spec = self._spec(pkg="ROOT", version="6.32.06",
                          remote_revision_hash=rh, remote_hashes=[rh])
        spec["hash"] = rh
        spec["revision"] = "1"
        self.assertEqual(_classify(spec, self.tmp, self.arch), BUILD_FROM_SOURCE)

    def test_hash_policy_fallback_does_not_change_virtual_package_hash(self):
        rh = "aabb" + "0" * 36
        lh = "ccdd" + "0" * 36
        spec = self._spec(pkg="recipe-loader", source="",
                          remote_revision_hash=rh, local_revision_hash=lh,
                          remote_hashes=[rh], local_hashes=[lh])
        spec.update(provides_repository=True, _revision_policy_hash_injected=True,
                    force_revision=rh, hash=rh, revision=rh)
        self.assertEqual(_classify(spec, self.tmp, self.arch), BUILD_FROM_SOURCE)
        self.assertEqual(spec["hash"], rh)
        self.assertEqual(spec["revision"], rh)

    def test_local_checkout_will_rebuild(self):
        spec = self._spec(pkg="MyAnalysis", version="dev", is_devel=True,
                          devel_hash="newhash", deps_hash="")
        spec["hash"] = "anything"
        spec["revision"] = "1"
        # old_devel_hash = "0" (no file) → mismatch → LOCAL_CHECKOUT
        self.assertEqual(_classify(spec, self.tmp, self.arch), LOCAL_CHECKOUT)

    def test_local_checkout_unchanged(self):
        rh = "ffgg" + "0" * 36
        spec = self._spec(pkg="O2Physics", version="dev", is_devel=True,
                          devel_hash="stable", deps_hash="")
        spec["hash"] = rh
        spec["revision"] = "1"
        # Write the sentinel file with matching combined hash
        sentinel_dir = os.path.join(self.tmp, "BUILD", rh, "O2Physics")
        os.makedirs(sentinel_dir, exist_ok=True)
        with open(os.path.join(sentinel_dir, ".build_succeeded"), "w") as fh:
            fh.write("stable")   # devel_hash + deps_hash
        self.assertEqual(_classify(spec, self.tmp, self.arch), LOCAL_CHECKOUT_UNCHANGED)

    def test_already_installed_takes_priority_over_from_store(self):
        """If both installed and tarball exist, already_installed wins."""
        rh = "aabb" + "0" * 36
        spec = self._spec(pkg="cmake", version="3.27.0",
                          remote_revision_hash=rh, remote_hashes=[rh])
        spec["hash"] = rh
        spec["revision"] = "1"
        _write_build_hash(self.tmp, self.arch, "cmake", "3.27.0", "1", rh)
        _write_tars_symlink(self.tmp, self.arch, "cmake", "3.27.0", "1", rh)
        self.assertEqual(_classify(spec, self.tmp, self.arch), ALREADY_INSTALLED)

    def test_remote_store_detection(self):
        """With a sync_helper mock that returns a tarball, state is from_remote_store."""
        rh = "9900" + "0" * 36
        spec = self._spec(pkg="geant4", version="11.2.0",
                          remote_revision_hash=rh, remote_hashes=[rh])
        spec["hash"] = rh
        spec["revision"] = "1"
        # Create a fake tarball in the TARS store path after fetch_tarball is called
        def fake_fetch(s):
            tar_dir = os.path.join(
                self.tmp, "TARS", self.arch, "store", rh[:2], rh
            )
            os.makedirs(tar_dir, exist_ok=True)
            with open(os.path.join(tar_dir, "geant4-11.2.0-1.{}.tar.gz".format(self.arch)), "wb") as f:
                f.write(b"data")
        from bits.store.sync import RemoteSync

        class _NoListing(RemoteSync):   # a store that cannot list: fetch fallback
            fetch_tarball = staticmethod(fake_fetch)
        result = _classify(spec, self.tmp, self.arch, sync_helper=_NoListing())
        self.assertEqual(result, FROM_REMOTE_STORE)

    def test_remote_store_listing_no_download(self):
        """A store that can list is probed by listing; nothing is downloaded."""
        rh = "9900" + "0" * 36
        spec = self._spec(pkg="geant4", version="11.2.0",
                          remote_revision_hash=rh, remote_hashes=[rh])
        from bits.store.sync import RemoteSync

        class _Listing(RemoteSync):
            names = []
            def list_store_tarballs(self, arch, pkg_hash):
                return self.names
            def fetch_tarball(self, spec):
                raise AssertionError("must not download")
        store = _Listing()
        store.names = ["geant4-11.2.0-3.{}.tar.gz".format(self.arch)]
        self.assertEqual(_classify(spec, self.tmp, self.arch, sync_helper=store),
                         FROM_REMOTE_STORE)
        store.names = []
        self.assertEqual(_classify(spec, self.tmp, self.arch, sync_helper=store),
                         BUILD_FROM_SOURCE)


# ── Output formatters ──────────────────────────────────────────────────────────

class TestEmitJson(unittest.TestCase):
    def _rows(self):
        return [
            {"package": "zlib", "version": "1.2.13", "hash": "aabbcc",
             "state": ALREADY_INSTALLED, "state_label": "already installed"},
            {"package": "boost", "version": "1.83.0", "hash": "ddeeff",
             "state": FROM_STORE, "state_label": "from store (local tarball)"},
            {"package": "ROOT", "version": "6.32.06", "hash": "112233",
             "state": BUILD_FROM_SOURCE, "state_label": "build from source"},
        ]

    def test_json_structure(self):
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            _emit_json(self._rows(), "slc9_x86-64")
            data = json.loads(mock_out.getvalue())
        self.assertEqual(data["architecture"], "slc9_x86-64")
        self.assertEqual(len(data["packages"]), 3)
        self.assertEqual(data["packages"][0]["package"], "zlib")
        self.assertEqual(data["packages"][0]["state"], ALREADY_INSTALLED)
        self.assertEqual(data["packages"][2]["state"], BUILD_FROM_SOURCE)

    def test_all_fields_present(self):
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            _emit_json(self._rows(), "slc9_x86-64")
            data = json.loads(mock_out.getvalue())
        for pkg in data["packages"]:
            for field in ("package", "version", "hash", "state"):
                self.assertIn(field, pkg)


class TestEmitTable(unittest.TestCase):
    def _rows(self):
        return [
            {"package": "zlib", "version": "1.2.13", "hash": "aabbcc",
             "state": ALREADY_INSTALLED, "state_label": "already installed"},
            {"package": "ROOT", "version": "6.32.06", "hash": "112233",
             "state": BUILD_FROM_SOURCE, "state_label": "build from source"},
            {"package": "MyPkg", "version": "dev (dev)", "hash": "",
             "state": LOCAL_CHECKOUT, "state_label": "local checkout   (will rebuild)"},
        ]

    def test_table_contains_package_names(self):
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            _emit_table(self._rows(), "slc9_x86-64")
            output = mock_out.getvalue()
        self.assertIn("zlib", output)
        self.assertIn("ROOT", output)
        self.assertIn("MyPkg", output)

    def test_table_contains_states(self):
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            _emit_table(self._rows(), "slc9_x86-64")
            output = mock_out.getvalue()
        self.assertIn("already installed", output)
        self.assertIn("build from source", output)

    def test_empty_rows_handled(self):
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            _emit_table([], "slc9_x86-64")
            output = mock_out.getvalue()
        self.assertIn("No packages", output)

    def test_summary_line_present(self):
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            _emit_table(self._rows(), "slc9_x86-64")
            output = mock_out.getvalue()
        self.assertIn("Summary:", output)

    def test_architecture_in_header(self):
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            _emit_table(self._rows(), "slc9_x86-64")
            output = mock_out.getvalue()
        self.assertIn("slc9_x86-64", output)


# ── bits_status integration ───────────────────────────────────────────────────────

class TestDoStatus(unittest.TestCase):
    """Integration-level tests for bits_status using a minimal fake recipe repo."""

    def setUp(self):
        p = patch.dict(os.environ)       # what bits sets in os.environ ends with the test
        p.start()
        self.addCleanup(p.stop)
        self.tmp = tempfile.mkdtemp()
        self.arch = "slc9_x86-64"
        self.work_dir = os.path.join(self.tmp, "sw")
        os.makedirs(self.work_dir)
        # Create the recipes dir so bits_status's configDir existence guard passes
        # in tests that mock get_package_list rather than populating real recipes.
        os.makedirs(os.path.join(self.tmp, "recipes"), exist_ok=True)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_args(self, pkgname, json_output=False, check_store=False,
                   force_tracked=True, no_devel=None, disable=None,
                   force_rebuild=None, fetch_repos=False, write_store=""):
        import argparse
        args = argparse.Namespace(
            pkgname        = pkgname,
            defaults       = ["release"],
            architecture   = self.arch,
            workDir        = self.work_dir,
            configDir      = os.path.join(self.tmp, "recipes"),
            chdir          = ".",
            referenceSources = os.path.join(self.work_dir, "MIRROR"),
            noDevel        = no_devel or [],
            forceTracked   = force_tracked,
            disable        = disable or [],
            force_rebuild  = force_rebuild or [],
            fetchRepos     = fetch_repos,
            remote_store    = "",
            write_store     = write_store,
            no_remote_store = False,
            checkStore     = check_store,
            json_output    = json_output,
        )
        return args

    def _make_recipe_dir(self, pkg, version="1.0", tag=None, requires=None):
        """Write a minimal .sh recipe for *pkg* into the fake recipe repo."""
        config_dir = os.path.join(self.tmp, "recipes")
        bits_dir = os.path.join(config_dir, "common.bits")
        os.makedirs(bits_dir, exist_ok=True)
        tag = tag or "v{}".format(version)
        deps_yaml = ""
        if requires:
            deps_yaml = "\nrequires:\n" + "".join(
                "  - {}\n".format(r) for r in requires
            )
        recipe_text = (
            "package: {pkg}\n"
            "version: \"{version}\"\n"
            "source: https://github.com/example/{pkg}.git\n"
            "tag: {tag}\n"
            "{deps}"
            "---\n"
            "make -j${{JOBS:-1}}\n"
        ).format(pkg=pkg, version=version, tag=tag, deps=deps_yaml)
        recipe_file = os.path.join(bits_dir, "{}.sh".format(pkg))
        with open(recipe_file, "w") as fh:
            fh.write(recipe_text)
        # Write a minimal defaults-release.sh
        defaults_file = os.path.join(bits_dir, "defaults-release.sh")
        if not os.path.exists(defaults_file):
            with open(defaults_file, "w") as fh:
                fh.write("package: defaults-release\nversion: \"1\"\n---\n")
        return config_dir

    def test_defaults_release_hash_matches_build_hash(self):
        """Status must hash defaults-release like build's defaults reader."""
        self._check_defaults_release_hash(legacy=False)

    def test_defaults_legacy_initdotsh_matches_build_hash(self):
        """A defaults file selecting the legacy init.sh (alidist) drops the marker
        in status too, as build's apply_defaults_legacy_initdotsh does."""
        self._check_defaults_release_hash(legacy=True)

    def test_defaults_expand_recipe_passed_as_build_does(self):
        # Status hashes with the defaults' expand_recipe, as build does.
        import argparse
        import bits.commands.status as status_mod
        spec = _make_spec(pkg="defaults-release", version="1", tag="1")
        del spec["source"]
        spec.update({"recipe": "", "pkg_family": "", "commit_hash": "0", "scm_refs": {},
                     "env": OrderedDict()})
        meta = {"env": OrderedDict(), "variables": {}, "expand_recipe": True}

        def get_packages(*args, **kwargs):
            kwargs["specs"]["defaults-release"] = spec
            return [], ["defaults-release"], set(), None

        calls = []
        args = self._make_args(["defaults-release"], json_output=True)
        with patch("bits.status.read_defaults", return_value=(meta, "")), \
             patch("bits.status.parse_defaults",
                   return_value=(None, {"defaults-release": {}}, {}, meta)), \
             patch("bits.status.get_package_list", side_effect=get_packages), \
             patch("bits.commands.status.topological_sort", return_value=["defaults-release"]), \
             patch("bits.status.compute_combined_arch", return_value=self.arch), \
             patch("bits.status.prune_paths"), \
             patch("bits.recipes.repo_provider.resolve_config_dir"), \
             patch("bits.recipes.repo_provider.load_always_on_providers", return_value={}), \
             patch("bits.recipes.repo_provider.fetch_repo_providers_iteratively", return_value={}), \
             patch("bits.build.run.store_hook"), \
             patch("bits.build.run.prepare_hash_inputs",
                   side_effect=lambda *a, **k: calls.append(k)), \
             patch("bits.hashing.store_hashes"), \
             patch("sys.stdout", new_callable=StringIO):
            parser = argparse.ArgumentParser()
            parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
            try:
                status_mod.bits_status(args, parser)
            except Exception:
                pass            # only the hash inputs matter here
        self.assertTrue(calls)
        self.assertIs(calls[0].get("default_expand_recipe"), True)

    def _check_defaults_release_hash(self, legacy):
        from copy import deepcopy
        import argparse
        import bits.commands.status as status_mod

        base_env = OrderedDict([
            ("CXXSTD", "20"),
            ("DCMAKE_BUILD_TYPE", "Release"),
        ])
        defaults_meta = {"env": base_env.copy(), "variables": {}}
        if legacy:
            defaults_meta["system"] = {"legacy_initdotsh": True}
        status_spec = OrderedDict({
            "package": "defaults-release",
            "version": "vCMS",
            "tag": "vCMS",
            "recipe": "",
            "pkg_family": "",
            "revision_policy": "hash",
            "commit_hash": "0",
            "scm_refs": {},
            "is_devel_pkg": False,
            "requires": [],
            "build_requires": [],
            "runtime_requires": [],
            "env": OrderedDict(),
        })

        def parse_defaults(disable, reader, *args):
            meta, _body = reader()
            return None, {"defaults-release": {"env": meta["env"]}}, {}, meta

        def get_packages(*args, **kwargs):
            status_spec["env"] = kwargs["overrides"]["defaults-release"]["env"]
            kwargs["specs"]["defaults-release"] = status_spec
            return [], ["defaults-release"], set(), None

        args = self._make_args(["defaults-release"], json_output=True)
        with patch("bits.status.read_defaults",
                   return_value=(deepcopy(defaults_meta), "")), \
             patch("bits.status.parse_defaults", side_effect=parse_defaults), \
             patch("bits.status.get_package_list", side_effect=get_packages), \
             patch("bits.commands.status.topological_sort",
                   return_value=["defaults-release"]), \
             patch("bits.status.compute_combined_arch", return_value=self.arch), \
             patch("bits.status.prune_paths"), \
             patch("bits.recipes.repo_provider.resolve_config_dir"), \
             patch("bits.recipes.repo_provider.load_always_on_providers", return_value={}), \
             patch("bits.recipes.repo_provider.fetch_repo_providers_iteratively",
                   return_value={}), \
             patch("bits.build.run.store_hook"), \
             patch.dict(os.environ), \
             patch("sys.stdout", new_callable=StringIO) as out:
            os.environ.pop("BITS_LEGACY_INITDOTSH", None)
            parser = argparse.ArgumentParser()
            parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
            status_mod.bits_status(args, parser)
            status_hash = json.loads(out.getvalue())["packages"][0]["hash"]

        # Build uses this helper in its defaults reader before creating the
        # defaults-release package spec. Hash that build-side spec independently
        # and require status to report the same identity.
        build_meta = {"env": base_env.copy()}
        add_initdotsh_hash_marker(build_meta, enabled=not legacy)
        build_spec = OrderedDict({
            "package": "defaults-release",
            "version": "vCMS",
            "tag": "vCMS",
            "recipe": "",
            "pkg_family": "",
            "revision_policy": "hash",
            "commit_hash": "0",
            "scm_refs": {},
            "is_devel_pkg": False,
            "requires": [],
            "env": build_meta["env"],
        })
        store_hashes("defaults-release", {"defaults-release": build_spec}, False)

        self.assertEqual(status_hash, build_spec["remote_revision_hash"])

    @patch("bits.status.get_package_list")
    @patch("bits.status.parse_defaults")
    @patch("bits.status.read_defaults")
    @patch("bits.hashing.store_hashes")
    @patch("bits.build.run.store_hook")
    def test_build_from_source_reported(self, mock_hook, mock_store_hashes,
                                        mock_read_defaults, mock_parse_defaults,
                                        mock_get_package_list):
        """A package with no installed hash and no tarball → build_from_source."""
        rh = "aabbcc" + "0" * 34
        mock_parse_defaults.return_value = (None, {}, {}, {})
        mock_read_defaults.return_value = None

        spec = _make_spec(pkg="mylib", version="1.0",
                          remote_revision_hash=rh, remote_hashes=[rh])
        mock_get_package_list.return_value = ([], ["mylib"], set(), None)

        import bits.commands.status as status_mod
        # Inject spec into the specs dict passed to get_package_list
        def fake_get_pkg_list(*args, **kwargs):
            kwargs["specs"]["mylib"] = spec
            return ([], ["mylib"], set(), None)
        mock_get_package_list.side_effect = fake_get_pkg_list

        def fake_store_hashes(p, specs, consider_relocation):
            specs[p]["remote_revision_hash"] = rh
            specs[p]["local_revision_hash"]  = "local" + rh
            specs[p]["remote_hashes"] = [rh]
            specs[p]["local_hashes"]  = ["local" + rh]
            specs[p]["deps_hash"] = ""

        mock_store_hashes.side_effect = fake_store_hashes

        args = self._make_args(["mylib"], json_output=True)
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            with patch("bits.commands.status.topological_sort", return_value=["mylib"]):
                with patch("bits.status.compute_combined_arch", return_value=self.arch):
                    with patch("bits.status.prune_paths"):
                        import argparse
                        parser = argparse.ArgumentParser()
                        parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
                        status_mod.bits_status(args, parser)
            data = json.loads(mock_out.getvalue())
        self.assertEqual(data["packages"][0]["state"], BUILD_FROM_SOURCE)

    def test_dependency_built_locally_hashes_what_needs_it(self):
        """Without a write store the build names its builds localN and hashes the
        packages that need one with its local hash; status must do the same."""
        import argparse
        import hashlib
        import bits.commands.status as status_mod

        def h(*parts):
            return hashlib.sha1("/".join(parts).encode()).hexdigest()

        dep = _make_spec(pkg="dep", version="1.0")
        top = _make_spec(pkg="top", version="2.0")
        top["requires"] = ["dep"]

        def fake_get_pkg_list(*args, **kwargs):
            kwargs["specs"].update({"dep": dep, "top": top})
            return ([], ["dep", "top"], set(), None)

        def fake_store_hashes(p, specs, consider_relocation):
            spec = specs[p]
            seed = "".join(specs[d]["hash"] for d in spec["requires"])
            spec["remote_revision_hash"] = h(p, seed, "remote")
            spec["local_revision_hash"] = h(p, seed, "local")
            spec["remote_hashes"] = [spec["remote_revision_hash"]]
            spec["local_hashes"] = [spec["local_revision_hash"]]
            spec["deps_hash"] = ""

        dep_local = h("dep", "", "local")
        top_local = h("top", dep_local, "local")
        for pkg, version, built in (("dep", "1.0", dep_local), ("top", "2.0", top_local)):
            _write_tars_symlink(self.work_dir, self.arch, pkg, version, "local1", built)
            _write_build_hash(self.work_dir, self.arch, pkg, version, "local1", built)

        args = self._make_args(["top"], json_output=True)
        with patch("bits.status.get_package_list", side_effect=fake_get_pkg_list), \
             patch("bits.status.parse_defaults", return_value=(None, {}, {}, {})), \
             patch("bits.status.read_defaults", return_value=None), \
             patch("bits.hashing.store_hashes", side_effect=fake_store_hashes), \
             patch("bits.build.run.store_hook"), \
             patch("bits.commands.status.topological_sort", return_value=["dep", "top"]), \
             patch("bits.status.compute_combined_arch", return_value=self.arch), \
             patch("bits.status.prune_paths"), \
             patch("sys.stdout", new_callable=StringIO) as out:
            parser = argparse.ArgumentParser()
            parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
            status_mod.bits_status(args, parser)
        rows = {r["package"]: r for r in json.loads(out.getvalue())["packages"]}
        self.assertEqual(rows["dep"]["state"], ALREADY_INSTALLED)
        self.assertEqual(rows["top"]["state"], ALREADY_INSTALLED)
        self.assertEqual(rows["top"]["hash"], top_local)

    def test_write_store_keeps_hash_policy_on_remote_hash(self):
        """A writable store means a missing hash-policy package keeps remote identity."""
        self.assertEqual(self._hash_policy_status(write_store="b3://bits-write"), self.RH)

    def test_no_store_hash_policy_uses_local_hash(self):
        """Without a writable store, a package to build gets its local hash."""
        self.assertEqual(self._hash_policy_status(), self.LH)

    def test_write_store_from_defaults(self):
        """A writable store named in the defaults (system: remote_store: …::rw)
        counts as for build."""
        meta = {"system": {"remote_store": "b3://bits-write::rw"}}
        self.assertEqual(self._hash_policy_status(defaults_meta=meta), self.RH)

    def test_cli_store_wins_over_defaults(self):
        """A read-only store from the command line wins over the defaults' ::rw."""
        meta = {"system": {"remote_store": "b3://bits-write::rw"}}
        self.assertEqual(
            self._hash_policy_status(defaults_meta=meta, remote_store="b3://bits-read"),
            self.LH)

    def test_no_remote_store_ignores_defaults_store(self):
        meta = {"system": {"remote_store": "b3://bits-write::rw"}}
        self.assertEqual(
            self._hash_policy_status(defaults_meta=meta, no_remote_store=True), self.LH)

    def test_check_store_reads_the_site_store(self):
        """--check-store without a store given looks in the site's read store, as build reads."""
        self.assertEqual(self._checked_store(), "https://site.example/store")

    def test_check_store_prefers_a_store_given(self):
        """A store on the command line, or named by the defaults, wins over the site's."""
        self.assertEqual(self._checked_store(remote_store="b3://cli"), "b3://cli")
        meta = {"system": {"remote_store": "b3://from-defaults"}}
        self.assertEqual(self._checked_store(defaults_meta=meta), "b3://from-defaults")

    def test_no_remote_store_skips_the_site_store(self):
        self.assertIsNone(self._checked_store(no_remote_store=True))

    def _checked_store(self, remote_store="", defaults_meta=None, no_remote_store=False):
        """The store URL bits status --check-store opens (None: none)."""
        spec = _make_spec(pkg="mylib", version="1.0", remote_revision_hash=self.RH,
                          remote_hashes=[self.RH])

        def fake_get_pkg_list(*args, **kwargs):
            kwargs["specs"]["mylib"] = spec
            return ([], ["mylib"], set(), None)

        def fake_store_hashes(p, specs, consider_relocation):
            specs[p].update(remote_revision_hash=self.RH, local_revision_hash=self.LH,
                            remote_hashes=[self.RH], local_hashes=[self.LH], deps_hash="")

        opened = []

        def fake_remote(url, *args):
            opened.append(url)
            return MagicMock(fetch_tarball=MagicMock(return_value=None))

        args = self._make_args(["mylib"], json_output=True, check_store=True)
        args.remote_store = remote_store
        args.no_remote_store = no_remote_store
        import argparse
        import bits.commands.status as status_mod
        parser = argparse.ArgumentParser()
        parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
        with patch("bits.status.get_package_list", side_effect=fake_get_pkg_list), \
             patch("bits.status.parse_defaults",
                   return_value=(None, {}, {}, defaults_meta or {})), \
             patch("bits.status.read_defaults", return_value=None), \
             patch("bits.hashing.store_hashes", side_effect=fake_store_hashes), \
             patch("bits.build.run.store_hook"), \
             patch("bits.commands.status.topological_sort", return_value=["mylib"]), \
             patch("bits.status.compute_combined_arch", return_value=self.arch), \
             patch("bits.status.prune_paths"), \
             patch("bits.site.get", side_effect=lambda key: {
                 "store.read": "https://site.example/store"}.get(key)), \
             patch("bits.store.sync.remote_from_url", side_effect=fake_remote), \
             patch.dict(os.environ), \
             patch("sys.stdout", new_callable=StringIO):
            for v in ("BITS_REMOTE_STORE", "REMOTE_STORE", "BITS_WRITE_STORE", "WRITE_STORE"):
                os.environ.pop(v, None)
            status_mod.bits_status(args, parser)
        return opened[0] if opened else None

    def test_a_forced_revision_names_the_install_dir_as_the_build_does(self):
        """A package with force_revision (the hash policy's label, or a defaults override)
        is installed as <version>-<forced>: status looks there, not under -1."""
        import argparse
        import bits.commands.status as status_mod
        from bits.status import _pkg_install_path_local
        rh = self.RH
        spec = _make_spec(pkg="mylib", version="1.0")

        def fake_get_pkg_list(*args, **kwargs):
            kwargs["specs"]["mylib"] = spec
            return ([], ["mylib"], set(), None)

        def fake_store_hashes(p, specs, consider_relocation):
            specs[p].update(remote_revision_hash=rh, local_revision_hash=self.LH, remote_hashes=[rh],
                            local_hashes=[self.LH], force_revision="cms1", deps_hash="")
        d = _pkg_install_path_local(self.work_dir, self.arch, {"package": "mylib", "version": "1.0",
                                                               "revision": "cms1", "pkg_family": ""})
        os.makedirs(d)
        with open(os.path.join(d, ".build-hash"), "w") as f:
            f.write(rh + "\n")
        args = self._make_args(["mylib"], json_output=True)
        parser = argparse.ArgumentParser()
        parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
        with patch("bits.status.get_package_list", side_effect=fake_get_pkg_list), \
             patch("bits.status.parse_defaults", return_value=(None, {}, {}, {})), \
             patch("bits.status.read_defaults", return_value=None), \
             patch("bits.hashing.store_hashes", side_effect=fake_store_hashes), \
             patch("bits.build.run.store_hook"), \
             patch("bits.commands.status.topological_sort", return_value=["mylib"]), \
             patch("bits.status.compute_combined_arch", return_value=self.arch), \
             patch("bits.status.prune_paths"), \
             patch.dict(os.environ), \
             patch("sys.stdout", new_callable=StringIO) as out:
            for v in ("BITS_REMOTE_STORE", "REMOTE_STORE", "BITS_WRITE_STORE", "WRITE_STORE"):
                os.environ.pop(v, None)
            status_mod.bits_status(args, parser)
        self.assertEqual(json.loads(out.getvalue())["packages"][0]["state"], "already_installed")

    ORDER_193 = ["gcc-prerequisites", "gcc", "zlib"]

    def _status_193(self, write_store="", json_output=True):
        """bits status --json of issue #193's three packages, hashed for real."""
        import argparse
        import bits.commands.status as status_mod
        def spec(name, deps=(), build=()):
            s = _make_spec(pkg=name, version="1.0", tag="v1.0")
            for k in ("hash", "remote_revision_hash", "local_revision_hash", "remote_hashes", "local_hashes"):
                s.pop(k, None)
            s.update(revision_policy="hash", requires=list(deps) + list(build), build_requires=list(build),
                     runtime_requires=list(deps), scm_refs={}, commit_hash="0", pkg_family="")
            return s
        specs = {"gcc-prerequisites": spec("gcc-prerequisites"), "gcc": spec("gcc", build=["gcc-prerequisites"]),
                 "zlib": spec("zlib", deps=["gcc"])}

        def fake_get_pkg_list(*args, **kwargs):
            kwargs["specs"].update(specs)
            return ([], list(self.ORDER_193), set(), None)
        args = self._make_args(["zlib"], json_output=json_output, write_store=write_store)
        parser = argparse.ArgumentParser()
        parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
        with patch("bits.status.get_package_list", side_effect=fake_get_pkg_list), \
             patch("bits.status.parse_defaults", return_value=(None, {}, {}, {})), \
             patch("bits.status.read_defaults", return_value=None), \
             patch("bits.build.run.store_hook"), \
             patch("bits.commands.status.topological_sort", return_value=list(self.ORDER_193)), \
             patch("bits.status.compute_combined_arch", return_value=self.arch), \
             patch("bits.status.prune_paths"), \
             patch.dict(os.environ), \
             patch("sys.stdout", new_callable=StringIO) as out:
            for v in ("BITS_REMOTE_STORE", "REMOTE_STORE", "BITS_WRITE_STORE", "WRITE_STORE"):
                os.environ.pop(v, None)
            status_mod.bits_status(args, parser)
        if not json_output:
            return out.getvalue()
        return {r["package"]: r for r in json.loads(out.getvalue())["packages"]}

    def _as_build_plans_it(self, make, order, install=None, legacy=False):
        """[(package, state, hash)] from bits status and from bits build's plan
        (plan.decide) of the same specs, hash inputs taken as they are, *install*
        ({package: hash}) installed with the hash policy's label."""
        import argparse
        import copy
        from types import SimpleNamespace
        import bits.commands.status as status_mod
        from bits import plan
        from bits.status import _pkg_install_path_local
        from bits.store.sync import NoRemoteSync
        for p, h in (install or {}).items():
            d = _pkg_install_path_local(self.work_dir, self.arch, {"package": p, "version": "1.0",
                                                                   "revision": h, "pkg_family": ""})
            os.makedirs(d)
            with open(os.path.join(d, ".build-hash"), "w") as f:
                f.write(h + "\n")
        specs = make()
        planned = copy.deepcopy(specs)
        args = self._make_args([order[-1]], json_output=True)
        parser = argparse.ArgumentParser()
        parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
        with patch("bits.status.get_package_list",
                   side_effect=lambda *a, **k: (k["specs"].update(specs), ([], list(order), set(), None))[1]), \
             patch("bits.status.parse_defaults", return_value=(None, {}, {}, {})), \
             patch("bits.status.read_defaults", return_value=None), \
             patch("bits.build.run.store_hook"), patch("bits.build.run.prepare_hash_inputs"), \
             patch("bits.commands.status.topological_sort", return_value=list(order)), \
             patch("bits.status.compute_combined_arch", return_value=self.arch), \
             patch("bits.status.prune_paths"), \
             patch.dict(os.environ), \
             patch("sys.stdout", new_callable=StringIO) as out:
            for v in ("BITS_REMOTE_STORE", "REMOTE_STORE", "BITS_WRITE_STORE", "WRITE_STORE"):
                os.environ.pop(v, None)
            os.environ["BITS_LEGACY_INITDOTSH"] = "1" if legacy else ""
            status_mod.bits_status(args, parser)
        shown = {r["package"]: (r["state"], r["hash"]) for r in json.loads(out.getvalue())["packages"]}
        cfg = SimpleNamespace(require_signed_reuse=False, reuse_overlay=None, symlink_packages_from=None,
                              fetch_build_requires=False)
        with patch("bits.build.run.store_hook"), patch.object(plan, "print_plan"):
            _, states, need = plan.decide(order, planned, SimpleNamespace(
                defaults=["release"], architecture=self.arch, initdotshFromModules=not legacy),
                self.work_dir, NoRemoteSync(), self.arch, cfg, lambda: None, targets=[order[-1]])
        word = {plan.INSTALLED: "already_installed", plan.BUILD: "build_from_source"}
        planned_rows = {p: ("not_needed" if p not in need and states[p] != plan.INSTALLED else word[states[p]],
                            planned[p]["hash"]) for p in order}
        return shown, planned_rows

    def _chain(self, build_only=True):
        def spec(name, deps=(), build=()):
            s = _make_spec(pkg=name, version="1.0", tag="v1.0")
            for k in ("hash", "remote_revision_hash", "local_revision_hash", "remote_hashes", "local_hashes"):
                s.pop(k, None)
            s.update(revision_policy="hash", requires=list(deps) + list(build), build_requires=list(build),
                     runtime_requires=list(deps), scm_refs={}, commit_hash="0", pkg_family="")
            return s
        dep = (lambda d: {"build": [d]}) if build_only else (lambda d: {"deps": [d]})
        return lambda: {"gcc-prerequisites": spec("gcc-prerequisites"),
                        "gcc": spec("gcc", **dep("gcc-prerequisites")), "zlib": spec("zlib", deps=["gcc"])}

    def test_status_says_what_the_build_plans(self):
        """bits status and bits build --dry-run agree, states and hashes: issue #193's
        case, a chain built whole (planned again from scratch), and legacy init.sh."""
        order = ["gcc-prerequisites", "gcc", "zlib"]
        self.assertEqual(*self._as_build_plans_it(self._chain(build_only=False), order))   # all built
        gcc = {}                                                            # gcc under its remote hash
        from bits.hashing import store_hashes
        sp = self._chain()()
        for p in order:
            store_hashes(p, sp, consider_relocation=False)
            sp[p]["hash"] = sp[p]["remote_revision_hash"]
        gcc["gcc"] = sp["gcc"]["remote_revision_hash"]
        shown, planned = self._as_build_plans_it(self._chain(), order, install=gcc)
        self.assertEqual(shown, planned)
        self.assertEqual(shown["gcc"][0], "already_installed")
        self.tearDown(); self.setUp()
        shown, planned = self._as_build_plans_it(self._chain(), order, install=gcc, legacy=True)
        self.assertEqual(shown, planned)                                   # legacy: gp needed, built
        self.assertEqual(shown["gcc-prerequisites"][0], "build_from_source")

    def test_a_reused_package_s_missing_build_requires_are_not_needed_not_built(self):
        """Issue #193, as bits build plans it: with the hash policy and no store, an
        installed gcc is reused though gcc-prerequisites is not here."""
        from bits.status import _pkg_install_path_local
        gcc = self._status_193(write_store="b3://bucket/x")["gcc"]["hash"]   # nothing falls back: its remote hash
        d = _pkg_install_path_local(self.work_dir, self.arch, {"package": "gcc", "version": "1.0",
                                                               "force_revision": gcc, "revision": gcc,
                                                               "pkg_family": ""})
        os.makedirs(d)
        with open(os.path.join(d, ".build-hash"), "w") as f:
            f.write(gcc + "\n")
        got = self._status_193()
        self.assertEqual({p: got[p]["state"] for p in self.ORDER_193},
                         {"gcc-prerequisites": "not_needed", "gcc": "already_installed",
                          "zlib": "build_from_source"})
        self.assertEqual(got["gcc"]["hash"], gcc)
        table = self._status_193(json_output=False)               # and the table says why
        self.assertIn("not needed  (build-only, for reused gcc)", table)
        self.assertIn("1 not needed", table)

    RH = "aabbcc" + "0" * 34
    LH = "ddeeff" + "0" * 34

    def _hash_policy_status(self, write_store="", remote_store="", defaults_meta=None,
                            no_remote_store=False):
        """The hash status reports for a hash-policy package not built anywhere."""
        rh, lh = self.RH, self.LH
        spec = _make_spec(pkg="mylib", version="1.0",
                          remote_revision_hash=rh, local_revision_hash=lh,
                          remote_hashes=[rh], local_hashes=[lh])
        spec["revision_policy"] = "hash"

        def fake_get_pkg_list(*args, **kwargs):
            kwargs["specs"]["mylib"] = spec
            return ([], ["mylib"], set(), None)

        def fake_store_hashes(p, specs, consider_relocation):
            package = specs[p]
            package["remote_revision_hash"] = rh
            package["local_revision_hash"] = lh
            package["remote_hashes"] = [rh]
            package["local_hashes"] = [lh]
            package["force_revision"] = rh
            package["_revision_policy_hash_injected"] = True
            package["deps_hash"] = ""

        args = self._make_args(["mylib"], json_output=True, write_store=write_store)
        args.remote_store = remote_store
        args.no_remote_store = no_remote_store
        import argparse
        import bits.commands.status as status_mod
        parser = argparse.ArgumentParser()
        parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
        with patch("bits.status.get_package_list", side_effect=fake_get_pkg_list), \
             patch("bits.status.parse_defaults",
                   return_value=(None, {}, {}, defaults_meta or {})), \
             patch("bits.status.read_defaults", return_value=None), \
             patch("bits.hashing.store_hashes", side_effect=fake_store_hashes), \
             patch("bits.build.run.store_hook"), \
             patch("bits.commands.status.topological_sort", return_value=["mylib"]), \
             patch("bits.status.compute_combined_arch", return_value=self.arch), \
             patch("bits.status.prune_paths"), \
             patch.dict(os.environ), \
             patch("sys.stdout", new_callable=StringIO) as mock_out:
            for v in ("BITS_REMOTE_STORE", "REMOTE_STORE", "BITS_WRITE_STORE", "WRITE_STORE"):
                os.environ.pop(v, None)
            status_mod.bits_status(args, parser)
            package = json.loads(mock_out.getvalue())["packages"][0]
        self.assertEqual(package["state"], BUILD_FROM_SOURCE)
        return package["hash"]

    @patch("bits.status.get_package_list")
    @patch("bits.status.parse_defaults")
    @patch("bits.status.read_defaults")
    @patch("bits.hashing.store_hashes")
    @patch("bits.build.run.store_hook")
    def test_already_installed_reported(self, mock_hook, mock_store_hashes,
                                        mock_read_defaults, mock_parse_defaults,
                                        mock_get_package_list):
        """A package with matching .build-hash → already_installed."""
        rh = "ccddee" + "0" * 34
        mock_parse_defaults.return_value = (None, {}, {}, {})
        mock_read_defaults.return_value = None

        spec = _make_spec(pkg="zlib", version="1.2.13",
                          remote_revision_hash=rh, remote_hashes=[rh])

        def fake_get_pkg_list(*args, **kwargs):
            kwargs["specs"]["zlib"] = spec
            return ([], ["zlib"], set(), None)
        mock_get_package_list.side_effect = fake_get_pkg_list

        def fake_store_hashes(p, specs, consider_relocation):
            specs[p]["remote_revision_hash"] = rh
            specs[p]["local_revision_hash"]  = "local" + rh
            specs[p]["remote_hashes"] = [rh]
            specs[p]["local_hashes"]  = ["local" + rh]
            specs[p]["hash"] = rh
            specs[p]["deps_hash"] = ""

        mock_store_hashes.side_effect = fake_store_hashes

        # Write a matching .build-hash file
        _write_build_hash(self.work_dir, self.arch, "zlib", "1.2.13", "1", rh)

        args = self._make_args(["zlib"], json_output=True)
        import bits.commands.status as status_mod
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            with patch("bits.commands.status.topological_sort", return_value=["zlib"]):
                with patch("bits.status.compute_combined_arch", return_value=self.arch):
                    with patch("bits.status.prune_paths"):
                        import argparse
                        parser = argparse.ArgumentParser()
                        parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
                        status_mod.bits_status(args, parser)
            data = json.loads(mock_out.getvalue())
        self.assertEqual(data["packages"][0]["state"], ALREADY_INSTALLED)

    @patch("bits.status.get_package_list")
    @patch("bits.status.parse_defaults")
    @patch("bits.status.read_defaults")
    @patch("bits.hashing.store_hashes")
    @patch("bits.build.run.store_hook")
    def test_docker_checks_and_fingerprint_as_in_build(self, mock_hook, mock_store_hashes,
                                                       mock_read_defaults, mock_parse_defaults,
                                                       mock_get_package_list):
        """--docker: system checks run in the container; own_hash folds its fingerprint."""
        rh = "abcdef" + "0" * 34
        mock_parse_defaults.return_value = (None, {}, {}, {})
        mock_read_defaults.return_value = None
        spec = _make_spec(pkg="GCC-Toolchain", version="v15", remote_revision_hash=rh,
                          remote_hashes=[rh])
        spec["own_hash"] = True
        ran, seen = [], {}

        class FakeRunner:
            def __init__(self, image, *a, **kw):
                seen["image"] = image
            def __enter__(self):
                def run(cmd, cwd=None):
                    ran.append(cmd)
                    return (0, "fp123\n") if "container-fingerprint" in cmd else (1, "")
                return run
            def __exit__(self, *exc):
                return False

        def fake_get_pkg_list(*args, **kwargs):
            seen["noSystem"] = kwargs["no_system"]
            seen["check"] = kwargs["perform_prefer_check"](spec, "rpm -q zlib")
            kwargs["specs"]["GCC-Toolchain"] = spec
            return ([], ["GCC-Toolchain"], set(), None)
        mock_get_package_list.side_effect = fake_get_pkg_list

        def fake_store_hashes(p, specs, consider_relocation):
            seen.update(fp=specs[p].get("container_fingerprint"),
                        arch=specs[p].get("_own_hash_arch"))
            specs[p].update(remote_revision_hash=rh, local_revision_hash="l" + rh,
                            remote_hashes=[rh], local_hashes=["l" + rh], deps_hash="")
        mock_store_hashes.side_effect = fake_store_hashes

        import bits.commands.status as status_mod
        args = self._make_args(["GCC-Toolchain"], json_output=True)
        args.docker, args.dockerImage, args.docker_extra_args = True, "img:1", []
        with patch("sys.stdout", new_callable=StringIO), \
             patch("bits.status.DockerRunner", FakeRunner), \
             patch("bits.commands.status.topological_sort", return_value=["GCC-Toolchain"]), \
             patch("bits.status.compute_combined_arch", return_value=self.arch), \
             patch("bits.status.compute_own_hash_arch", return_value="neutral-arch"), \
             patch("bits.status.prune_paths"):
            import argparse
            parser = argparse.ArgumentParser()
            parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
            status_mod.bits_status(args, parser)
        self.assertEqual(seen["image"], "img:1")
        self.assertIsNone(seen["noSystem"])
        self.assertEqual(seen["check"], (1, ""))
        self.assertIn("rpm -q zlib", ran)
        self.assertEqual((seen["fp"], seen["arch"]), ("fp123", "neutral-arch"))

    def test_system_checks_run_on_the_host_as_in_build(self):
        """Without --docker the checks run on this host, as bits build without --docker."""
        seen = self._system_check_status()
        self.assertIsNone(seen["image"])
        self.assertEqual((seen["noSystem"], seen["preferSystem"]), (None, False))
        self.assertEqual(seen["check"], (1, ""))
        self.assertIn("rpm -q zlib", seen["ran"])

    def test_no_system_and_prefer_system_as_in_build(self):
        self.assertEqual(self._system_check_status(noSystem="*")["noSystem"], "*")
        self.assertTrue(self._system_check_status(preferSystem=True)["preferSystem"])

    def test_upgrade_runs_no_system_checks(self):
        """resolve_specs without host_checks (bits upgrade) checks nothing: all built."""
        from bits.status import resolve_specs
        seen = self._system_check_status(resolve=resolve_specs)
        self.assertEqual((seen["noSystem"], seen["check"], seen["ran"]), ("*", (0, ""), []))

    def test_table_leaves_out_defaults(self):
        """The table, like bits build --dry-run, leaves out defaults-*; --json keeps it."""
        out = self._system_check_status(json_output=False)["out"]
        self.assertNotIn("defaults-release", out)
        self.assertIn("zlib", out)
        out = self._system_check_status()["out"]
        self.assertIn("defaults-release", out)

    def _system_check_status(self, resolve=None, json_output=True, **options):
        """What get_package_list was given, and what ran, for bits status zlib."""
        rh = "abcdef" + "0" * 34
        ran, seen = [], {"ran": []}
        specs = {"zlib": _make_spec(pkg="zlib", version="1.3", remote_revision_hash=rh,
                                    remote_hashes=[rh]),
                 "defaults-release": _make_spec(pkg="defaults-release", version="v1",
                                                remote_revision_hash=rh, remote_hashes=[rh])}

        class FakeRunner:
            def __init__(self, image, *a, **kw):
                seen["image"] = image
            def __enter__(self):
                def run(cmd, cwd=None):
                    if "container-fingerprint" not in cmd:
                        ran.append(cmd)
                    return (1, "")
                return run
            def __exit__(self, *exc):
                return False

        def fake_get_pkg_list(*args, **kwargs):
            seen["noSystem"] = kwargs["no_system"]
            seen["preferSystem"] = kwargs["prefer_system"]
            seen["check"] = kwargs["perform_prefer_check"](specs["zlib"], "rpm -q zlib")
            kwargs["specs"].update(specs)
            return ([], list(specs), set(), None)

        def fake_store_hashes(p, specs, consider_relocation):
            specs[p].update(remote_revision_hash=rh, local_revision_hash="l" + rh,
                            remote_hashes=[rh], local_hashes=["l" + rh], deps_hash="")

        import argparse
        import bits.commands.status as status_mod
        args = self._make_args(["zlib"], json_output=json_output)
        args.docker, args.dockerImage, args.docker_extra_args = False, None, []
        for k, v in options.items():
            setattr(args, k, v)
        parser = argparse.ArgumentParser()
        parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
        with patch("sys.stdout", new_callable=StringIO) as mock_out, \
             patch("bits.status.DockerRunner", FakeRunner), \
             patch("bits.status.get_package_list", side_effect=fake_get_pkg_list), \
             patch("bits.status.parse_defaults", return_value=(None, {}, {}, {})), \
             patch("bits.status.read_defaults", return_value=None), \
             patch("bits.hashing.store_hashes", side_effect=fake_store_hashes), \
             patch("bits.build.run.store_hook"), \
             patch("bits.commands.status.topological_sort",
                   return_value=["defaults-release", "zlib"]), \
             patch("bits.status.compute_combined_arch", return_value=self.arch), \
             patch("bits.status.compute_own_hash_arch", return_value=self.arch), \
             patch("bits.status.prune_paths"):
            if resolve:
                resolve(args, parser)
            else:
                status_mod.bits_status(args, parser)
            seen["out"] = mock_out.getvalue()
        seen["ran"] = ran
        return seen

    @patch("bits.status.get_package_list")
    @patch("bits.status.parse_defaults")
    @patch("bits.status.read_defaults")
    @patch("bits.hashing.store_hashes")
    @patch("bits.build.run.store_hook")
    def test_tarball_sources_win_over_git_as_in_build(self, mock_hook, mock_store_hashes,
                                                       mock_read_defaults, mock_parse_defaults,
                                                       mock_get_package_list):
        """source: and sources: → tar mode, as bits build: no git source, no tag."""
        rh = "abcdef" + "0" * 34
        mock_parse_defaults.return_value = (None, {}, {}, {})
        mock_read_defaults.return_value = None
        spec = _make_spec(pkg="syscalc", version="1.1.7", tag="v1.1.7",
                          source="https://github.com/syscalc/syscalc",
                          remote_revision_hash=rh, remote_hashes=[rh])
        spec["sources"] = ["https://example.org/sysCalc-1.1.7.tar.gz"]

        def fake_get_pkg_list(*args, **kwargs):
            kwargs["specs"]["syscalc"] = spec
            return ([], ["syscalc"], set(), None)
        mock_get_package_list.side_effect = fake_get_pkg_list
        seen = {}

        def fake_store_hashes(p, specs, consider_relocation):
            seen.update(source="source" in specs[p], tag=specs[p].get("tag"))
            specs[p].update(remote_revision_hash=rh, local_revision_hash="l" + rh,
                            remote_hashes=[rh], local_hashes=["l" + rh], deps_hash="")
        mock_store_hashes.side_effect = fake_store_hashes

        import bits.commands.status as status_mod
        args = self._make_args(["syscalc"], json_output=True)
        with patch("sys.stdout", new_callable=StringIO), \
             patch("bits.commands.status.topological_sort", return_value=["syscalc"]), \
             patch("bits.status.compute_combined_arch", return_value=self.arch), \
             patch("bits.status.prune_paths"), \
             patch("bits.commands.status._fetch_refs_with_clone") as clone, \
             patch("bits.commands.status._try_populate_refs") as refs:
            import argparse
            parser = argparse.ArgumentParser()
            parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
            status_mod.bits_status(args, parser)
        self.assertEqual(seen["source"], False)
        self.assertNotEqual(seen["tag"], "v1.1.7")
        clone.assert_not_called()
        refs.assert_not_called()

    @patch("bits.status.get_package_list")
    @patch("bits.status.parse_defaults")
    @patch("bits.status.read_defaults")
    @patch("bits.hashing.store_hashes")
    @patch("bits.build.run.store_hook")
    def test_json_output_structure(self, mock_hook, mock_store_hashes,
                                   mock_read_defaults, mock_parse_defaults,
                                   mock_get_package_list):
        """JSON output has architecture + packages array with required fields."""
        rh = "ffeedd" + "0" * 34
        mock_parse_defaults.return_value = (None, {}, {}, {})
        mock_read_defaults.return_value = None
        spec = _make_spec(pkg="cmake", version="3.27.0",
                          remote_revision_hash=rh, remote_hashes=[rh])

        def fake_get_pkg_list(*args, **kwargs):
            kwargs["specs"]["cmake"] = spec
            return ([], ["cmake"], set(), None)
        mock_get_package_list.side_effect = fake_get_pkg_list

        def fake_store_hashes(p, specs, consider_relocation):
            specs[p]["remote_revision_hash"] = rh
            specs[p]["local_revision_hash"]  = "local" + rh
            specs[p]["remote_hashes"] = [rh]
            specs[p]["local_hashes"]  = ["local" + rh]
            specs[p]["deps_hash"] = ""

        mock_store_hashes.side_effect = fake_store_hashes

        import bits.commands.status as status_mod
        args = self._make_args(["cmake"], json_output=True)
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            with patch("bits.commands.status.topological_sort", return_value=["cmake"]):
                with patch("bits.status.compute_combined_arch", return_value=self.arch):
                    with patch("bits.status.prune_paths"):
                        import argparse
                        parser = argparse.ArgumentParser()
                        parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
                        status_mod.bits_status(args, parser)
            data = json.loads(mock_out.getvalue())
        self.assertIn("architecture", data)
        self.assertIn("packages", data)
        pkg = data["packages"][0]
        for field in ("package", "version", "hash", "state"):
            self.assertIn(field, pkg)

    @patch("bits.status.get_package_list")
    @patch("bits.status.parse_defaults")
    @patch("bits.status.read_defaults")
    @patch("bits.hashing.store_hashes")
    @patch("bits.build.run.store_hook")
    def test_hash_unknown_on_storeHashes_failure(self, mock_hook, mock_store_hashes,
                                                  mock_read_defaults, mock_parse_defaults,
                                                  mock_get_package_list):
        """If store_hashes raises, the package is reported as hash_unknown."""
        mock_parse_defaults.return_value = (None, {}, {}, {})
        mock_read_defaults.return_value = None
        spec = _make_spec(pkg="brokenlib", version="0.1")

        def fake_get_pkg_list(*args, **kwargs):
            kwargs["specs"]["brokenlib"] = spec
            return ([], ["brokenlib"], set(), None)
        mock_get_package_list.side_effect = fake_get_pkg_list
        mock_store_hashes.side_effect = RuntimeError("cannot compute hash")

        import bits.commands.status as status_mod
        args = self._make_args(["brokenlib"], json_output=True)
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            with patch("bits.commands.status.topological_sort", return_value=["brokenlib"]):
                with patch("bits.status.compute_combined_arch", return_value=self.arch):
                    with patch("bits.status.prune_paths"):
                        with patch("bits.commands.status.warning"):
                            import argparse
                            parser = argparse.ArgumentParser()
                            parser.error = lambda msg: (_ for _ in ()).throw(SystemExit(msg))
                            status_mod.bits_status(args, parser)
            data = json.loads(mock_out.getvalue())
        self.assertEqual(data["packages"][0]["state"], HASH_UNKNOWN)



class TestDefaultsVariablesAsBuild(unittest.TestCase):
    """status resolves the defaults' variables with build's code: same hashes."""

    def test_set_and_release(self):
        from types import SimpleNamespace
        from bits.build.run import resolve_defaults_variables
        args = SimpleNamespace(flavours={"release": "LCG_110", "foo": "1"},
                               architecture="slc9_x86-64", defaults=["release"])
        meta = {"variables": {"release": "main"}, "env": None}
        resolve_defaults_variables(meta, args, "")
        self.assertEqual(meta["variables"]["release"], "LCG_110")
        self.assertEqual(dict(meta["env"]), {"release": "LCG_110", "foo": "1"})
        # Without --set, the recipe branch names the release.
        meta = {"variables": {"release": "main"}}
        resolve_defaults_variables(meta, SimpleNamespace(
            flavours={}, architecture="slc9_x86-64", defaults=["release"]), "LCG_110-patches")
        self.assertEqual(meta["variables"]["release"], "LCG_110")


if __name__ == "__main__":
    unittest.main()
