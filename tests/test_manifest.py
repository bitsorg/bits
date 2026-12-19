# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for bits.manifest — incremental build manifest.

Coverage:
    BuildManifest.__init__      — file created, schema correct, status in_progress
    add_providers               — provider entries recorded with remote_url
    add_package                 — all three outcomes; tarball checksum captured
    complete / fail             — status transitions; fail records package + reason
    _save (atomic write)        — os.replace is called
    load classmethod            — round-trip JSON load
    latest symlink              — updated after each save
    incremental (partial build) — manifest useful even if complete() never called
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

# Ensure the repo root is on sys.path.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bits.manifest import BuildManifest, _git_remote_url


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_spec(pkg="MyPkg", version="1.0", revision="1",
               pkg_hash="abcd1234" * 5, commit_hash="deadbeef" * 5,
               sources=None):
    spec = {
        "package":     pkg,
        "version":     version,
        "revision":    revision,
        "hash":        pkg_hash,
        "commit_hash": commit_hash,
    }
    if sources is not None:
        spec["sources"] = sources
    return spec


def _write_file(path: str, content: bytes = b"fake tarball content") -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(content)
    return path


def _sha256(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def _make_manifest(tmp):
    """Return a BuildManifest initialised in *tmp*."""
    return BuildManifest(
        work_dir           = tmp,
        requested_packages = ["ROOT"],
        architecture       = "slc7_x86-64",
        defaults           = ["release"],
        config_dir         = tmp,
        config_commit      = "abc123",
    )


# ── __init__ ──────────────────────────────────────────────────────────────────

class TestManifestInit(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _load(self, m):
        m.flush()   # packages are written at most every few seconds
        with open(m.path) as fh:
            return json.load(fh)

    def test_file_created(self):
        m = _make_manifest(self.tmp)
        self.assertTrue(os.path.isfile(m.path))

    def test_schema_version(self):
        m = _make_manifest(self.tmp)
        data = self._load(m)
        self.assertEqual(data["schema_version"], BuildManifest.SCHEMA_VERSION)

    def test_status_in_progress(self):
        m = _make_manifest(self.tmp)
        data = self._load(m)
        self.assertEqual(data["status"], "in_progress")

    def test_requested_packages(self):
        m = _make_manifest(self.tmp)
        data = self._load(m)
        self.assertEqual(data["requested_packages"], ["ROOT"])

    def test_architecture(self):
        m = _make_manifest(self.tmp)
        data = self._load(m)
        self.assertEqual(data["architecture"], "slc7_x86-64")

    def test_empty_providers_and_packages(self):
        m = _make_manifest(self.tmp)
        data = self._load(m)
        self.assertEqual(data["providers"], [])
        self.assertEqual(data["packages"], [])

    def test_cvmfs_templates_recorded_only_when_given(self):
        self.assertNotIn("cvmfs_templates", self._load(_make_manifest(self.tmp)))
        tm = {"prefix": "/cvmfs/r/g", "path": "{prefix}/{pkg}/{version}/{arch}"}
        m = BuildManifest(work_dir=self.tmp, requested_packages=["ROOT"],
                          architecture="el9", defaults=["release"],
                          config_dir=self.tmp, config_commit="abc",
                          target="x", cvmfs_templates=tm)
        self.assertEqual(self._load(m)["cvmfs_templates"], tm)

    def test_start_and_jobs_recorded_for_what_this_run_built_or_unpacked(self):
        m = _make_manifest(self.tmp)
        for outcome in ("built_from_source", "from_store", "already_installed"):
            m.add_package(dict(_make_spec(pkg=outcome), _started_at=1796550000.0, _jobs=8), outcome)
        entries = {e["package"]: e for e in m.packages()}
        self.assertEqual([(entries[o].get("started_at"), entries[o].get("jobs"))
                          for o in ("built_from_source", "from_store", "already_installed")],
                         [("2026-12-06T09:40:00Z", 8), ("2026-12-06T09:40:00Z", None), (None, None)])

    def test_view_rules_recorded_only_when_set(self):
        m = _make_manifest(self.tmp)
        spec = {"package": "ROOT", "version": "6", "revision": "1", "hash": "h",
                "view": {"exclude": ["share/doc"]}}
        m.add_package(spec, "built_from_source")
        m.add_package(dict(spec, package="zlib", view=None), "built_from_source")
        pkgs = self._load(m)["packages"]
        self.assertEqual(pkgs[0]["view"], {"exclude": ["share/doc"]})
        self.assertNotIn("view", pkgs[1])

    def test_a_tarball_an_earlier_run_packed_here_is_said(self):
        m = _make_manifest(self.tmp)
        spec = {"package": "ROOT", "version": "6", "revision": "1", "hash": "h", "_packed_earlier": True}
        m.add_package(spec, "from_store")
        m.add_package(dict(spec, package="zlib", _packed_earlier=False), "from_store")
        m.add_package(dict(spec, package="xz"), "built_from_source")   # packed by this run
        self.assertEqual([p.get("packed_earlier") for p in self._load(m)["packages"]], [True, None, None])

    def test_stored_by_recorded_only_when_another_wrote_it(self):
        m = _make_manifest(self.tmp)
        spec = {"package": "ROOT", "version": "6", "revision": "1", "hash": "h",
                "store_tarball_sha256": "sha256:" + "a" * 64, "store_tarball_by": "alice"}
        m.add_package(spec, "built_from_source")
        m.add_package(dict(spec, package="zlib", store_tarball_by=None), "built_from_source")
        pkgs = self._load(m)["packages"]
        self.assertEqual((pkgs[0]["stored_by"], pkgs[0]["tarball_sha256"]), ("alice", "sha256:" + "a" * 64))
        self.assertNotIn("stored_by", pkgs[1])

    def test_references_recorded_only_when_set(self):
        m = _make_manifest(self.tmp)
        spec = {"package": "sqlite", "version": "3320300", "revision": "1", "hash": "h",
                "tag": "v1", "references": ["cpe:2.3:a:sqlite:sqlite:3.32.3:*:*:*:*:*:*:*",
                                            "pkg:generic/%(name)s@%(tag)s", "nonsense",
                                            "pkg:generic/%(name)s@%(tag)s"]}
        m.add_package(spec, "built_from_source")
        m.add_package(dict(spec, package="zlib", references=None), "built_from_source")
        pkgs = self._load(m)["packages"]
        self.assertEqual(pkgs[0]["references"], ["cpe:2.3:a:sqlite:sqlite:3.32.3:*:*:*:*:*:*:*",
                                                 "pkg:generic/sqlite@v1"])
        self.assertNotIn("references", pkgs[1])

    def test_pip_source_recorded_only_when_set(self):
        m = _make_manifest(self.tmp)
        src = {"file": "six-1.17.0-py2.py3-none-any.whl", "sha256": "ab" * 32, "url": "https://h/six.whl"}
        spec = {"package": "six", "version": "1.17.0", "revision": "1", "hash": "h", "pip_source": src}
        m.add_package(spec, "built_from_source")
        m.add_package(dict(spec, package="zlib", pip_source=None), "built_from_source")
        pkgs = self._load(m)["packages"]
        self.assertEqual(pkgs[0]["pip_source"], src)
        self.assertNotIn("pip_source", pkgs[1])

    def test_a_pip_recipe_is_named_by_its_pypi_purl(self):
        m = _make_manifest(self.tmp)
        body = "package: dm_tree\n---\n. $(bits-include PythonPipRecipe)\nPYPI_NAME=\"dm-tree\"\n"
        spec = {"package": "dm_tree", "version": "0.1.9", "revision": "1", "hash": "h", "recipe": body}
        m.add_package(spec, "built_from_source")
        m.add_package(dict(spec, package="Jinja2", hash="j",
                           recipe="---\n. $(bits-include PythonPipRecipe)\n"), "built_from_source")
        m.add_package(dict(spec, package="own", hash="o",
                           references=["pkg:pypi/other@1"]), "built_from_source")
        m.add_package(dict(spec, package="cmake", hash="c",
                           recipe="---\n. $(bits-include CMakeRecipe)\n"), "built_from_source")
        pkgs = {p["package"]: p for p in self._load(m)["packages"]}
        self.assertEqual(pkgs["dm_tree"]["references"], ["pkg:pypi/dm-tree@0.1.9"])
        self.assertEqual(pkgs["Jinja2"]["references"], ["pkg:pypi/jinja2@0.1.9"])
        self.assertEqual(pkgs["own"]["references"], ["pkg:pypi/other@1"])   # the recipe's wins
        self.assertNotIn("references", pkgs["cmake"])

    def test_cpes_are_completed_escaped_or_dropped(self):
        m = _make_manifest(self.tmp)
        spec = {"package": "torch", "version": "2.1.0+cpu", "revision": "1", "hash": "h",
                "references": ["cpe:2.3:a:linuxfoundation:pytorch:%(version)s",
                               "cpe:2.3:a:x:y:1:*:*:*:*:*:*:*:*:extra", "cpe:2.3:a",
                               "pkg:generic/torch@%(version)s"]}
        m.add_package(spec, "built_from_source")
        self.assertEqual(self._load(m)["packages"][0]["references"],
                         ["cpe:2.3:a:linuxfoundation:pytorch:2.1.0\\+cpu:*:*:*:*:*:*:*",
                          "pkg:generic/torch@2.1.0%2Bcpu"])

    def test_a_cpe_version_loses_a_leading_v(self):
        m = _make_manifest(self.tmp)
        spec = {"package": "ROOT", "version": "v6.40.02", "revision": "1", "hash": "h",
                "references": ["cpe:2.3:a:cern:root:%(version)s", "pkg:generic/root@%(version)s"]}
        m.add_package(spec, "built_from_source")
        self.assertEqual(self._load(m)["packages"][0]["references"],
                         ["cpe:2.3:a:cern:root:6.40.02:*:*:*:*:*:*:*", "pkg:generic/root@v6.40.02"])

    def test_only_a_live_pip_include_names_a_pypi_package(self):
        m = _make_manifest(self.tmp)
        spec = {"package": "xgboost", "version": "2.0", "revision": "1", "hash": "h",
                "recipe": "---\n# . $(bits-include PythonPipRecipe)\n. $(bits-include CMakeRecipe)\n"}
        m.add_package(spec, "built_from_source")
        m.add_package(dict(spec, package="zope_interface", hash="z",
                           recipe="---\n. $(bits-include PythonPipRecipe)\n"
                                  "PYPI_NAME=zope.interface  # the pip name\n"), "built_from_source")
        pkgs = {p["package"]: p for p in self._load(m)["packages"]}
        self.assertNotIn("references", pkgs["xgboost"])
        self.assertEqual(pkgs["zope_interface"]["references"], ["pkg:pypi/zope.interface@2.0"])

    def test_path_in_work_dir(self):
        m = _make_manifest(self.tmp)
        self.assertTrue(m.path.startswith(self.tmp))
        self.assertIn("bits-manifest-", os.path.basename(m.path))

    def test_filename_contains_target(self):
        """The manifest filename must embed the build target name."""
        m = BuildManifest(
            work_dir=self.tmp,
            requested_packages=["ROOT"],
            architecture="slc7_x86-64",
            defaults=["release"],
            config_dir=self.tmp,
            config_commit="abc123",
            target="ROOT",
        )
        self.assertIn("ROOT", os.path.basename(m.path))

    def test_filename_without_target(self):
        """When no target is given the filename is still valid (no double-dash)."""
        m = BuildManifest(
            work_dir=self.tmp,
            requested_packages=["ROOT"],
            architecture="slc7_x86-64",
            defaults=["release"],
            config_dir=self.tmp,
            config_commit="abc123",
            target="",
        )
        basename = os.path.basename(m.path)
        self.assertTrue(basename.startswith("bits-manifest-"))
        # No double-dash should appear (e.g. "bits-manifest--20260411...")
        self.assertNotIn("--", basename)

    def test_filename_target_sanitised(self):
        """Characters unsafe for filenames are replaced with underscores."""
        m = BuildManifest(
            work_dir=self.tmp,
            requested_packages=["pkg/bad name!"],
            architecture="slc7_x86-64",
            defaults=["release"],
            config_dir=self.tmp,
            config_commit="abc123",
            target="pkg/bad name!",
        )
        basename = os.path.basename(m.path)
        self.assertNotIn("/", basename)
        self.assertNotIn(" ", basename)
        self.assertNotIn("!", basename)
        self.assertIn("pkg_bad_name_", basename)

    def test_latest_symlink_created(self):
        m = _make_manifest(self.tmp)
        latest = os.path.join(m.manifest_dir, BuildManifest._LATEST_SYMLINK)
        self.assertTrue(os.path.islink(latest))
        self.assertEqual(os.readlink(latest), os.path.basename(m.path))

    def test_atomic_write_used(self):
        real_replace = os.replace
        with patch("bits.manifest.os.replace") as mock_replace:
            mock_replace.side_effect = real_replace
            _make_manifest(self.tmp)
            self.assertTrue(mock_replace.called)


# ── add_providers ─────────────────────────────────────────────────────────────

class TestAddProviders(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _load(self, m):
        m.flush()   # packages are written at most every few seconds
        with open(m.path) as fh:
            return json.load(fh)

    def test_empty_providers_dict_is_noop(self):
        m = _make_manifest(self.tmp)
        m.add_providers({})
        data = self._load(m)
        self.assertEqual(data["providers"], [])

    def test_provider_recorded(self):
        m = _make_manifest(self.tmp)
        checkout = os.path.join(self.tmp, "prov1")
        os.makedirs(checkout, exist_ok=True)
        with patch("bits.manifest._git_remote_url", return_value="https://example.com/repo"):
            m.add_providers({checkout: ("my-provider", "deadbeef" * 5)})
        data = self._load(m)
        self.assertEqual(len(data["providers"]), 1)
        p = data["providers"][0]
        self.assertEqual(p["name"], "my-provider")
        self.assertEqual(p["commit"], "deadbeef" * 5)
        self.assertEqual(p["remote_url"], "https://example.com/repo")

    def test_multiple_providers_recorded(self):
        m = _make_manifest(self.tmp)
        dirs = {}
        for i in range(3):
            d = os.path.join(self.tmp, "prov%d" % i)
            os.makedirs(d, exist_ok=True)
            dirs[d] = ("provider-%d" % i, "aa%02d" % i * 20)
        with patch("bits.manifest._git_remote_url", return_value=None):
            m.add_providers(dirs)
        data = self._load(m)
        self.assertEqual(len(data["providers"]), 3)

    def test_remote_url_none_on_failure(self):
        m = _make_manifest(self.tmp)
        checkout = os.path.join(self.tmp, "prov_norepo")
        os.makedirs(checkout, exist_ok=True)
        # No git repo → _git_remote_url should return None.
        m.add_providers({checkout: ("norepo", "0" * 40)})
        data = self._load(m)
        self.assertIsNone(data["providers"][0]["remote_url"])


# ── add_package ───────────────────────────────────────────────────────────────

class TestAddPackage(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.spec = _make_spec()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _load(self, m):
        m.flush()   # packages are written at most every few seconds
        with open(m.path) as fh:
            return json.load(fh)

    def test_already_installed(self):
        m = _make_manifest(self.tmp)
        m.add_package(self.spec, "already_installed")
        data = self._load(m)
        self.assertEqual(len(data["packages"]), 1)
        pkg = data["packages"][0]
        self.assertEqual(pkg["outcome"], "already_installed")
        self.assertEqual(pkg["package"], "MyPkg")
        self.assertIsNone(pkg["tarball"])
        self.assertIsNone(pkg["tarball_sha256"])

    def test_from_store_without_tarball(self):
        m = _make_manifest(self.tmp)
        m.add_package(self.spec, "from_store")
        data = self._load(m)
        pkg = data["packages"][0]
        self.assertEqual(pkg["outcome"], "from_store")
        self.assertIsNone(pkg["tarball_sha256"])

    def test_from_store_with_tarball(self):
        content = b"store tarball bytes"
        tar_path = os.path.join(self.tmp, "MyPkg-1.0-1.slc7_x86-64.tar.gz")
        _write_file(tar_path, content)
        m = _make_manifest(self.tmp)
        m.add_package(self.spec, "from_store", tar_path)
        data = self._load(m)
        pkg = data["packages"][0]
        self.assertEqual(pkg["tarball"], "MyPkg-1.0-1.slc7_x86-64.tar.gz")
        self.assertEqual(pkg["tarball_sha256"], _sha256(content))

    def test_built_from_source(self):
        content = b"fresh build bytes"
        tar_path = os.path.join(self.tmp, "MyPkg-1.0-1.slc7_x86-64.tar.gz")
        _write_file(tar_path, content)
        m = _make_manifest(self.tmp)
        m.add_package(self.spec, "built_from_source", tar_path)
        data = self._load(m)
        pkg = data["packages"][0]
        self.assertEqual(pkg["outcome"], "built_from_source")
        self.assertEqual(pkg["tarball_sha256"], _sha256(content))

    def test_built_by_set_only_for_built_from_source(self):
        # built_by identifies the host that compiled a hash; it is only
        # meaningful when the package was built here.
        m = _make_manifest(self.tmp)
        m.add_package(_make_spec(), "built_from_source")
        m.add_package(_make_spec(), "from_store")
        m.add_package(_make_spec(), "already_installed")
        pkgs = self._load(m)["packages"]
        by_outcome = {p["outcome"]: p for p in pkgs}
        self.assertIn("@", by_outcome["built_from_source"]["built_by"])
        self.assertIsNone(by_outcome["from_store"]["built_by"])
        self.assertIsNone(by_outcome["already_installed"]["built_by"])

    def test_patches_and_variables_recorded(self):
        # v3: patches (name + recorded checksum) and resolved variables.
        spec = _make_spec()
        spec["patches"] = ["fix-a.patch", "fix-b.patch"]
        spec["patch_checksums"] = {"fix-a.patch": "sha256:aaa"}  # b has no checksum
        spec["variables"] = {"foo": "bar", "ver": "1.2"}
        m = _make_manifest(self.tmp)
        m.add_package(spec, "built_from_source")
        pkg = self._load(m)["packages"][0]
        self.assertEqual(pkg["patches"], [
            {"name": "fix-a.patch", "checksum": "sha256:aaa"},
            {"name": "fix-b.patch", "checksum": None},
        ])
        self.assertEqual(pkg["variables"], {"foo": "bar", "ver": "1.2"})

    def test_a_patch_with_an_inline_checksum_is_recorded_by_its_file_name(self):
        # NEGATIVE CONTROL: with the entry taken whole, the name is
        # "fix.patch,sha256:<hex>" and the checksum null.
        spec = _make_spec()
        spec["patches"] = ["fix.patch,sha256:" + "a" * 64, "other.patch,md5:" + "b" * 32]
        spec["patch_checksums"] = {"other.patch": "sha256:" + "c" * 64}   # the store's wins
        m = _make_manifest(self.tmp)
        m.add_package(spec, "built_from_source")
        self.assertEqual(self._load(m)["packages"][0]["patches"], [
            {"name": "fix.patch", "checksum": "sha256:" + "a" * 64},
            {"name": "other.patch", "checksum": "sha256:" + "c" * 64},
        ])

    def test_patches_and_variables_default_empty(self):
        # A package with no patches/variables gets empty list / empty dict.
        m = _make_manifest(self.tmp)
        m.add_package(self.spec, "already_installed")
        pkg = self._load(m)["packages"][0]
        self.assertEqual(pkg["patches"], [])
        self.assertEqual(pkg["variables"], {})

    def test_schema_version_is_4(self):
        m = _make_manifest(self.tmp)
        self.assertEqual(self._load(m)["schema_version"], 4)

    def test_system_dependencies_and_untracked_recorded(self):
        # The build drops system-provided packages from the specs' requires;
        # the manifest gets them back from set_system_packages.
        m = _make_manifest(self.tmp)
        m.set_system_packages({"zlib", "OpenSSL"}, {"ROOT": (["zlib"], ["OpenSSL"])},
                              {"zlib": {"version": "1.2.11", "references": []},
                               "OpenSSL": {"version": "", "references": []},
                               "perf": {"version": "", "references": [], "sbom": "tool"}})
        spec = dict(self.spec, package="ROOT", runtime_requires=["Python"],
                    untracked_requires=["xrootd"], build_requires=["CMake"], sbom="Tool")
        m.add_package(spec, "already_installed")
        data = self._load(m)
        self.assertEqual(data["system_packages"], ["OpenSSL", "zlib"])
        self.assertEqual(data["system_package_info"],          # a host tool kept, version or not
                         {"zlib": {"version": "1.2.11", "references": []},
                          "perf": {"version": "", "references": [], "sbom": "tool"}})
        self.assertEqual(data["packages"][0]["sbom"], "tool")
        pkg = data["packages"][0]
        self.assertEqual(pkg["requires"], ["Python", "xrootd", "zlib"])
        self.assertEqual(pkg["build_requires"], ["CMake", "OpenSSL"])

    def test_dependency_edges_recorded(self):
        m = _make_manifest(self.tmp)
        spec = dict(self.spec, runtime_requires=["zlib", "defaults-release", "zlib", "Python"],
                    build_requires=["CMake"], source="https://github.com/root-project/root",
                    tag="v6-36-02")
        m.add_package(spec, "already_installed")
        pkg = self._load(m)["packages"][0]
        self.assertEqual(pkg["requires"], ["zlib", "Python"])
        self.assertEqual(pkg["build_requires"], ["CMake"])
        self.assertEqual((pkg["source"], pkg["tag"]),
                         ("https://github.com/root-project/root", "v6-36-02"))
        m.add_package(dict(_make_spec(pkg="Tok"), source="https://gitlab-ci-token:s3cr3t@gitlab.cern.ch/a/b.git"),
                      "already_installed")
        self.assertEqual(self._load(m)["packages"][1]["source"], "https://gitlab.cern.ch/a/b.git")
        m.add_package(dict(_make_spec(pkg="Leaf"), source=None, tag=None), "already_installed")
        leaf = self._load(m)["packages"][2]
        self.assertEqual((leaf["requires"], leaf["build_requires"], leaf["source"], leaf["tag"]),
                         ([], [], "", ""))

    def test_multiple_packages_recorded(self):
        m = _make_manifest(self.tmp)
        for i in range(5):
            m.add_package(_make_spec(pkg="Pkg%d" % i), "already_installed")
        data = self._load(m)
        self.assertEqual(len(data["packages"]), 5)
        names = [p["package"] for p in data["packages"]]
        self.assertEqual(names, ["Pkg%d" % i for i in range(5)])

    def test_packages_are_written_at_most_every_few_seconds(self):
        """The whole manifest is written each time: not for every package (quadratic)."""
        from unittest import mock
        import bits.manifest as manifest_mod
        clock = [1000.0]
        with mock.patch.object(manifest_mod.time, "monotonic", lambda: clock[0]):
            m = _make_manifest(self.tmp)
            for i in range(3):
                m.add_package(_make_spec(pkg="Pkg%d" % i), "already_installed")
            with open(m._path) as fh:
                self.assertEqual(len(json.load(fh)["packages"]), 0)   # within seconds of the last write
            clock[0] += BuildManifest._SAVE_EVERY
            m.add_package(_make_spec(pkg="Pkg3"), "already_installed")
            with open(m._path) as fh:
                self.assertEqual(len(json.load(fh)["packages"]), 4)   # all, once due
            m.add_package(_make_spec(pkg="Pkg4"), "already_installed")
            self.assertEqual(len(self._load(m)["packages"]), 5)       # flush() writes the rest

    def test_missing_tarball_path_gives_null_sha256(self):
        m = _make_manifest(self.tmp)
        m.add_package(self.spec, "from_store", "/nonexistent/path.tar.gz")
        data = self._load(m)
        self.assertIsNone(data["packages"][0]["tarball_sha256"])


    def test_a_tarball_the_reuse_gate_checked_is_not_read_again(self):
        from unittest import mock
        tar = os.path.join(self.tmp, "p.tar.gz")
        with open(tar, "wb") as f:
            f.write(b"bytes")
        m = _make_manifest(self.tmp)
        from bits.utilities import _file_id
        spec = dict(_make_spec(pkg="Reused"), _checked_tarball=(_file_id(tar), "sha256:cc"))
        with mock.patch("bits.checksum.checksum_file", side_effect=AssertionError):
            m.add_package(spec, "from_store", tar)
        other = os.path.join(self.tmp, "q.tar.gz")             # another file: hashed
        with open(other, "wb") as f:
            f.write(b"bytes")
        m.add_package(dict(spec, package="Other"), "from_store", other)
        with open(tar, "ab") as f:                            # changed since the check: hashed
            f.write(b"more")
        m.add_package(dict(spec, package="Changed"), "from_store", tar)
        got = [p["tarball_sha256"] for p in self._load(m)["packages"]]
        self.assertEqual(got[0], "sha256:cc")
        self.assertNotEqual(got[1], "sha256:cc")
        self.assertNotEqual(got[2], "sha256:cc")

    def test_sidecar_trusted_only_for_a_tarball_built_here(self):
        """The packing sidecar spares re-reading a tarball this build packed;
        one taken from a store is hashed from its own bytes."""
        import hashlib
        tar = os.path.join(self.tmp, "p.tar.gz")
        with open(tar, "wb") as f:
            f.write(b"bytes")
        real = "sha256:" + hashlib.sha256(b"bytes").hexdigest()
        side = "sha256:" + "ab" * 32
        with open(tar + ".sha256", "w") as f:
            f.write("%s 5\n" % side)
        m = _make_manifest(self.tmp)
        m.add_package(_make_spec(pkg="Built"), "built_from_source", tar)
        m.add_package(_make_spec(pkg="Reused"), "from_store", tar)
        got = [p["tarball_sha256"] for p in self._load(m)["packages"]]
        self.assertEqual(got, [side, real])


# ── complete / fail ───────────────────────────────────────────────────────────

class TestLifecycle(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _load(self, m):
        m.flush()   # packages are written at most every few seconds
        with open(m.path) as fh:
            return json.load(fh)

    def test_complete_sets_status(self):
        m = _make_manifest(self.tmp)
        m.complete()
        data = self._load(m)
        self.assertEqual(data["status"], "complete")

    def test_a_build_stopped_by_an_error_is_failed(self):
        # NEGATIVE CONTROL: do nothing in stopped() and the status stays in_progress.
        for exc, status in ((SystemExit(0), "in_progress"), (SystemExit(None), "in_progress"),
                            (SystemExit(1), "failed"), (KeyboardInterrupt(), "failed"),
                            (RuntimeError("boom"), "failed")):
            with self.subTest(exc=exc):
                m = _make_manifest(tempfile.mkdtemp(dir=self.tmp))
                m.stopped(exc)
                with open(m.path) as fh:
                    self.assertEqual(json.load(fh)["status"], status)
        m = _make_manifest(tempfile.mkdtemp(dir=self.tmp))
        m.stopped(SystemExit(2))
        with open(m.path) as fh:
            self.assertEqual(json.load(fh)["failure_reason"], "stopped (exit 2)")
        m = _make_manifest(tempfile.mkdtemp(dir=self.tmp))
        m.fail("zlib@1", "its build script failed")
        m.stopped(SystemExit(1))                      # the package failure is kept
        with open(m.path) as fh:
            d = json.load(fh)
        self.assertEqual((d["failed_package"], d["failure_reason"]),
                         ("zlib@1", "its build script failed"))
        m = _make_manifest(tempfile.mkdtemp(dir=self.tmp))
        m.complete()
        m.fail(reason="signing failed")               # after the build: still complete
        with open(m.path) as fh:
            self.assertEqual(json.load(fh)["status"], "complete")

    def test_fail_sets_status(self):
        m = _make_manifest(self.tmp)
        m.fail("BadPkg", "build script exited 1")
        data = self._load(m)
        self.assertEqual(data["status"], "failed")

    def test_fail_records_package_name(self):
        m = _make_manifest(self.tmp)
        m.fail("BadPkg")
        data = self._load(m)
        self.assertEqual(data["failed_package"], "BadPkg")

    def test_fail_records_reason(self):
        m = _make_manifest(self.tmp)
        m.fail("BadPkg", "build script exited 1")
        data = self._load(m)
        self.assertEqual(data["failure_reason"], "build script exited 1")

    def test_fail_without_package_name(self):
        m = _make_manifest(self.tmp)
        m.fail()
        data = self._load(m)
        self.assertEqual(data["status"], "failed")
        self.assertNotIn("failed_package", data)

    def test_partial_build_readable(self):
        """Manifest should be readable and useful even without complete()."""
        m = _make_manifest(self.tmp)
        m.add_package(_make_spec("PkgA"), "from_store")
        # Do NOT call complete() — simulate a crash mid-build.
        data = self._load(m)
        self.assertEqual(data["status"], "in_progress")
        self.assertEqual(len(data["packages"]), 1)

    def test_updated_at_advances(self):
        m = _make_manifest(self.tmp)
        data_before = self._load(m)
        m.add_package(_make_spec(), "already_installed")
        data_after = self._load(m)
        # updated_at should be >= created_at (may be equal in fast tests).
        self.assertGreaterEqual(data_after["updated_at"], data_before["created_at"])


# ── load classmethod ──────────────────────────────────────────────────────────

class TestLoad(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_round_trip(self):
        m = _make_manifest(self.tmp)
        m.add_package(_make_spec("ZLib"), "from_store")
        m.complete()
        loaded = BuildManifest.load(m.path)
        self.assertEqual(loaded["status"], "complete")
        self.assertEqual(loaded["requested_packages"], ["ROOT"])
        self.assertEqual(loaded["packages"][0]["package"], "ZLib")

    def test_load_returns_dict(self):
        m = _make_manifest(self.tmp)
        result = BuildManifest.load(m.path)
        self.assertIsInstance(result, dict)


# ── latest symlink ────────────────────────────────────────────────────────────

class TestLatestSymlink(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_latest_points_to_manifest(self):
        m = _make_manifest(self.tmp)
        latest = os.path.join(m.manifest_dir, BuildManifest._LATEST_SYMLINK)
        target = os.readlink(latest)
        self.assertEqual(target, os.path.basename(m.path))

    def test_latest_updated_after_add_package(self):
        m = _make_manifest(self.tmp)
        m.add_package(_make_spec(), "already_installed")
        m.flush()
        latest = os.path.join(m.manifest_dir, BuildManifest._LATEST_SYMLINK)
        self.assertTrue(os.path.islink(latest))
        # Reading via the symlink must work and match the real manifest.
        with open(latest) as fh:
            loaded = json.load(fh)
        self.assertEqual(len(loaded["packages"]), 1)

    def test_two_manifests_latest_points_to_second(self):
        """If two BuildManifest objects are created in the same dir (rare but
        possible in tests), the symlink should point to the most recently
        written one."""
        _make_manifest(self.tmp)
        import time; time.sleep(0.01)  # ensure distinct timestamps
        m2 = _make_manifest(self.tmp)
        latest = os.path.join(m2.manifest_dir, BuildManifest._LATEST_SYMLINK)
        self.assertEqual(os.readlink(latest), os.path.basename(m2.path))


    def test_two_builds_in_one_second_keep_their_own_files(self):
        # NEGATIVE CONTROL: name the file by the timestamp alone and m1's is overwritten.
        from datetime import datetime, timezone
        fixed = datetime(2026, 1, 1, tzinfo=timezone.utc)

        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed
        with patch("bits.manifest.datetime", _Clock):
            m1, m2 = _make_manifest(self.tmp), _make_manifest(self.tmp)
        self.assertNotEqual(m1.path, m2.path)
        m1.add_package(_make_spec(pkg="A"), "already_installed")
        m1.flush()
        m2.flush()
        with open(m1.path) as fh:
            self.assertEqual([p["package"] for p in json.load(fh)["packages"]], ["A"])


# ── _git_remote_url ───────────────────────────────────────────────────────────

class TestGitRemoteUrl(unittest.TestCase):

    def test_returns_none_for_non_git_dir(self):
        with tempfile.TemporaryDirectory() as td:
            url = _git_remote_url(td)
            self.assertIsNone(url)

    def test_returns_url_for_git_repo(self):
        """Create a minimal git repo with a remote and verify URL retrieval."""
        with tempfile.TemporaryDirectory() as td:
            subprocess.run(["git", "init"], cwd=td, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(
                ["git", "remote", "add", "origin", "https://example.com/test.git"],
                cwd=td, check=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            url = _git_remote_url(td)
            self.assertEqual(url, "https://example.com/test.git")

    def test_a_slow_git_gives_none(self):
        slow = subprocess.TimeoutExpired("git", 10)
        with patch("bits.manifest.subprocess.run", side_effect=slow):
            self.assertIsNone(_git_remote_url("."))

    def test_an_unexpected_error_is_not_hidden(self):
        with patch("bits.manifest.subprocess.run", side_effect=RuntimeError("bug")):
            with self.assertRaises(RuntimeError):
                _git_remote_url(".")


# ── source_checksums ──────────────────────────────────────────────────────────

class TestSourceChecksums(unittest.TestCase):
    """Verify that source archive checksums are embedded in PackageEntry."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _load(self, m):
        m.flush()   # packages are written at most every few seconds
        with open(m.path) as fh:
            return json.load(fh)

    def test_no_sources_gives_empty_list(self):
        """A spec without a sources field must produce an empty source_checksums list."""
        m = _make_manifest(self.tmp)
        m.add_package(_make_spec(), "built_from_source")
        pkg = self._load(m)["packages"][0]
        self.assertEqual(pkg["source_checksums"], [])

    def test_source_with_checksum_recorded(self):
        """A sources entry with a declared checksum is split correctly."""
        spec = _make_spec(sources=[
            "https://example.com/libfoo-1.2.tar.gz,sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        ])
        m = _make_manifest(self.tmp)
        m.add_package(spec, "built_from_source")
        pkg = self._load(m)["packages"][0]
        self.assertEqual(len(pkg["source_checksums"]), 1)
        entry = pkg["source_checksums"][0]
        self.assertEqual(entry["url"], "https://example.com/libfoo-1.2.tar.gz")
        self.assertEqual(
            entry["checksum"],
            "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        )

    def test_source_without_checksum_gives_null(self):
        """A sources entry with no declared checksum must record checksum=null."""
        spec = _make_spec(sources=["https://example.com/libbar-3.1.tar.xz"])
        m = _make_manifest(self.tmp)
        m.add_package(spec, "built_from_source")
        pkg = self._load(m)["packages"][0]
        entry = pkg["source_checksums"][0]
        self.assertEqual(entry["url"], "https://example.com/libbar-3.1.tar.xz")
        self.assertIsNone(entry["checksum"])

    def test_multiple_sources_all_recorded(self):
        """All entries in the sources list are captured in order."""
        spec = _make_spec(sources=[
            "https://example.com/main-1.0.tar.gz,sha256:aaaa" + "0" * 60,
            "https://example.com/extra.tar.gz",
            "fix-build.patch,sha256:bbbb" + "0" * 60,
        ])
        m = _make_manifest(self.tmp)
        m.add_package(spec, "built_from_source")
        pkg = self._load(m)["packages"][0]
        sc = pkg["source_checksums"]
        self.assertEqual(len(sc), 3)
        self.assertIsNotNone(sc[0]["checksum"])
        self.assertIsNone(sc[1]["checksum"])
        self.assertIsNotNone(sc[2]["checksum"])

    def test_url_with_comma_in_query_string(self):
        """A URL containing a comma but no checksum suffix must not be mangled."""
        url = "https://example.com/download?a=1,2&b=3"
        spec = _make_spec(sources=[url])
        m = _make_manifest(self.tmp)
        m.add_package(spec, "built_from_source")
        pkg = self._load(m)["packages"][0]
        entry = pkg["source_checksums"][0]
        self.assertEqual(entry["url"], url)
        self.assertIsNone(entry["checksum"])

    def test_schema_version_current(self):
        """Schema version reflects the latest additions (v4: dependency edges)."""
        m = _make_manifest(self.tmp)
        data = self._load(m)
        self.assertEqual(data["schema_version"], 4)


if __name__ == "__main__":
    unittest.main()
