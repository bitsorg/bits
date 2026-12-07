# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from bits import overlay


class TestOverlayDispatch(unittest.TestCase):
    def test_lcg_is_a_builtin_format(self):
        self.assertIn("lcg", overlay._builtin_formats())

    def test_no_args_rc2(self):
        self.assertEqual(overlay.main([]), 2)

    def test_unknown_format_rc2(self):
        self.assertEqual(overlay.main(["nope"]), 2)

    def test_delegates_to_format_main(self):
        with patch("bits.overlay.lcg.main", return_value=0) as m:
            rc = overlay.main(["lcg", "-a", "x"])
        self.assertEqual(rc, 0)
        m.assert_called_once_with(["-a", "x"])

    def test_progress_lines_show_while_a_format_runs_and_the_level_comes_back(self):
        import logging
        from bits.log import logger
        seen = []
        before = logger.level
        self.addCleanup(logger.setLevel, before)
        for level in (logging.NOTSET, logging.ERROR, logging.DEBUG):
            logger.setLevel(level)
            with patch("bits.overlay.lcg.main",
                       side_effect=lambda argv: seen.append(logger.level) or 0):
                self.assertEqual(overlay.main(["lcg"]), 0)
            self.assertEqual(logger.level, level)
        self.assertEqual(seen, [logging.INFO, logging.INFO, logging.DEBUG])

    def test_external_plugin_via_env(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "myfmt.py"), "w") as fh:
                fh.write("def main(argv):\n    return 41 + len(argv)\n")
            self.assertNotIn("myfmt", overlay._builtin_formats())
            with patch.dict(os.environ, {"BITS_OVERLAY_PLUGINS": d}):
                self.assertEqual(overlay.main(["myfmt", "a"]), 42)


class TestLcgCollect(unittest.TestCase):
    def _meta(self, d, name, family=""):
        os.makedirs(d)
        with open(os.path.join(d, ".meta.json"), "w") as fh:
            json.dump({"package": {"name": name, "version": "1", "pkg_family": family}}, fh)

    def test_family_packages_are_found(self):
        from bits.overlay.lcg import collect
        with tempfile.TemporaryDirectory() as wd:
            a = os.path.join(wd, "x86_64-el9-gcc14-opt")
            self._meta(os.path.join(a, "ROOT", "1-1"), "ROOT")
            self._meta(os.path.join(a, "MCGenerators", "evtgen", "1-1"), "evtgen", "MCGenerators")
            # A .meta.json inside a package's own tree is not a package,
            # even when it is not valid JSON; nor is a <pkg>/latest link.
            self._meta(os.path.join(a, "ROOT", "1-1", "etc"), "stray")
            os.makedirs(os.path.join(a, "ROOT", "1-1", "share"))
            with open(os.path.join(a, "ROOT", "1-1", "share", ".meta.json"), "w") as fh:
                fh.write("[")
            os.symlink("1-1", os.path.join(a, "ROOT", "latest"))
            records, warnings, errors = collect(wd, "x86_64-el9-gcc14-opt")
        self.assertEqual((errors, warnings), ([], []))
        self.assertEqual(sorted(records), ["ROOT", "evtgen"])
        self.assertTrue(records["evtgen"][0].endswith("MCGenerators/evtgen/1-1"))

    def test_closure_only(self):
        # Another build's packages and versions in the work dir stay out.
        from bits.overlay.lcg import closure_of, collect
        with tempfile.TemporaryDirectory() as wd:
            a = os.path.join(wd, "x86_64-el9-gcc14-opt")
            for pkg, ver in (("ROOT", "1"), ("ROOT", "2"), ("Athena", "1")):
                d = os.path.join(a, pkg, ver + "-1")
                os.makedirs(d)
                with open(os.path.join(d, ".meta.json"), "w") as fh:
                    json.dump({"package": {"name": pkg, "version": ver, "revision": "1"}}, fh)
            view = os.path.join(wd, "view.json")
            with open(view, "w") as fh:
                json.dump({"dependencies": {"recursive": {"build": [], "runtime": [
                    {"name": "ROOT", "version": "1", "revision": "1"},
                    {"name": "GCC-Toolchain", "version": "14", "revision": "1"}]}}}, fh)
            records, warnings, errors = collect(wd, "x86_64-el9-gcc14-opt", closure_of(view))
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("GCC-Toolchain 14-1", warnings[0])
        self.assertEqual(list(records), ["ROOT"])
        self.assertTrue(records["ROOT"][0].endswith("ROOT/1-1"))


class TestLcgEntriesAndAdd(unittest.TestCase):
    """--entries writes what a recipe needs at publish time; --add lists one more package."""
    ARCH = "x86_64-el9-gcc14-opt"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.wd = tmp.name
        self._meta(os.path.join(self.wd, self.ARCH, "ROOT", "6.36-2"),
                   {"name": "ROOT", "version": "6.36", "revision": "2", "hash": "abc"},
                   cvmfs_templates={"package": "{prefix}/{pkg}/{tag}"})
        self._meta(os.path.join(self.wd, self.ARCH, "MCGenerators", "evtgen", "2.2"),
                   {"name": "evtgen", "version": "2.2", "pkg_family": "MCGenerators",
                    "effective_architecture": "x86_64-el9-gcc14"})
        self.gcc = os.path.join(self.wd, "x86_64-el9", "GCC-Toolchain", "14-1")
        self._meta(self.gcc, {"name": "GCC-Toolchain", "version": "14", "revision": "1"})
        self.out = os.path.join(self.wd, "out")
        self.entries = os.path.join(self.out, "etc", "lcg-view", "entries.json")

    def _meta(self, d, package, **more):
        os.makedirs(d)
        with open(os.path.join(d, ".meta.json"), "w") as fh:
            json.dump(dict({"package": package}, **more), fh)

    def run_lcg(self, *extra):
        from bits.overlay.lcg import main
        with patch("builtins.print"):
            return main(["-a", self.ARCH, "-w", self.wd, "--platform", self.ARCH,
                         "--version-number", "110", "--out", self.out] + list(extra))

    def manifest(self):
        with open(os.path.join(self.out, "LCG_110", "LCG_externals_%s.txt" % self.ARCH)) as fh:
            return fh.read().splitlines()

    def test_no_entries_file_unless_asked(self):
        self.assertEqual(self.run_lcg(), 0)
        self.assertFalse(os.path.exists(self.entries))

    def test_entries_have_each_package_s_line_identity_and_templates(self):
        self.assertEqual(self.run_lcg("--entries", self.entries), 0)
        with open(self.entries) as fh:
            entries = json.load(fh)
        self.assertEqual([e["name"] for e in entries], ["ROOT", "evtgen"])
        root, evtgen = entries
        self.assertEqual(sorted(e["line"] for e in entries), self.manifest())
        self.assertEqual((root["pkg"], root["version"], root["revision"], root["tag"]),
                         ("ROOT", "6.36", "2", "6.36-2"))
        self.assertEqual((root["family"], root["arch"]), ("", self.ARCH))
        self.assertEqual(root["templates"], {"package": "{prefix}/{pkg}/{tag}"})
        # No revision: the tag is the version; the family and the package's own arch.
        self.assertEqual((evtgen["revision"], evtgen["tag"]), ("", "2.2"))
        self.assertEqual((evtgen["family"], evtgen["arch"], evtgen["templates"]),
                         ("MCGenerators", "x86_64-el9-gcc14", {}))

    def test_add_lists_a_package_the_scan_does_not_cover(self):
        self.assertEqual(self.run_lcg("--add", "GCC-Toolchain=" + self.gcc,
                                      "--entries", self.entries), 0)
        line = "GCC-Toolchain;;14;%s;" % self.gcc
        self.assertIn(line, self.manifest())
        with open(self.entries) as fh:
            entries = {e["name"]: e for e in json.load(fh)}
        self.assertEqual(sorted(entries), ["GCC-Toolchain", "ROOT", "evtgen"])
        self.assertEqual((entries["GCC-Toolchain"]["line"], entries["GCC-Toolchain"]["tag"]),
                         (line, "14-1"))

    def test_a_bad_add_writes_nothing_and_says_why(self):
        for arg, rc in (("GCC-Toolchain", 2), ("=x", 2), ("GCC-Toolchain=", 2),
                        ("GCC-Toolchain=" + self.wd, 1)):
            with self.assertLogs("bits", "ERROR") as logs:
                self.assertEqual(self.run_lcg("--add", arg, "--entries", self.entries), rc, arg)
            self.assertIn("lcg-view", logs.output[0])
            self.assertFalse(os.path.exists(self.out), arg)
        for n, package in enumerate(({"version": "1"}, ["not", "a", "mapping"])):
            d = os.path.join(self.wd, "bad%d" % n)
            self._meta(d, package)
            with self.assertLogs("bits", "ERROR") as logs:
                self.assertEqual(self.run_lcg("--add", "X=" + d), 1)
            self.assertIn("no package name/version", logs.output[0])

    def test_add_replaces_a_scanned_package_of_that_name(self):
        self.assertEqual(self.run_lcg("--add", "ROOT=" + self.gcc), 0)
        self.assertEqual([l for l in self.manifest() if l.startswith("ROOT;")],
                         ["ROOT;;14;%s;" % self.gcc])


class TestLcgInfo(unittest.TestCase):
    """lcg.info: what the stack holds, where, and the commits that built it."""
    ARCH = "x86_64-el9-gcc14-opt"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.wd = tmp.name
        self.root = os.path.join(self.wd, self.ARCH, "ROOT", "6.36-2")
        self.boost = os.path.join(self.wd, self.ARCH, "Boost", "1.89-1")
        self._meta(self.root, {"name": "ROOT", "version": "6.36", "revision": "2", "hash": "abc"},
                   [{"name": "Boost", "version": "1.89"}])
        self._meta(self.boost, {"name": "Boost", "version": "1.89", "revision": "1", "hash": "def"})
        self.out = os.path.join(self.wd, "out")
        self.info = os.path.join(self.out, "LCG_110", "lcg_%s.info" % self.ARCH)
        self.manifest = {
            "bits_version": "c0dc820", "config_commit": "5ac5", "architecture": self.ARCH,
            "providers": [{"name": "lcg.bits", "commit": "01b6d4a", "checkout_dir": "/x",
                           "remote_url": "https://gitlab.cern.ch/sft/lcg.bits.git"}],
            "packages": [
                {"package": "ROOT", "hash": "abc", "outcome": "built_from_source",
                 "completed_at": "2026-12-06T23:41:07Z"},
                {"package": "Boost", "hash": "old", "outcome": "built_from_source",
                 "completed_at": "2026-11-01T10:00:00Z"}]}

    def _meta(self, d, package, deps=None):
        os.makedirs(d)
        with open(os.path.join(d, ".meta.json"), "w") as fh:
            json.dump({"package": package, "bits_version": "c0dc820",
                       "dependencies": {"direct": {"runtime": deps or []}}}, fh)

    def _write_manifest(self, path=None):
        path = path or os.path.join(self.wd, "MANIFESTS", "bits-manifest-latest.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump(self.manifest, fh)
        return path

    def run_lcg(self, *extra):
        from bits.overlay.lcg import main
        with patch("builtins.print"):
            return main(["-a", self.ARCH, "-w", self.wd, "--platform", self.ARCH,
                         "--version-number", "110", "--out", self.out, "--lcginfo"]
                        + list(extra))

    def read_info(self, path=None):
        with open(path or self.info) as fh:
            return json.load(fh)

    def test_info_lists_every_package_and_the_commits_that_built_them(self):
        self._write_manifest()
        self.assertEqual(self.run_lcg(), 0)
        info = self.read_info()
        self.assertEqual((info["release"], info["platform"], info["architecture"]),
                         ("LCG_110", self.ARCH, self.ARCH))
        self.assertEqual((info["bits_version"], info["config_commit"]), ("c0dc820", "5ac5"))
        self.assertEqual(info["providers"], [
            {"name": "lcg.bits", "commit": "01b6d4a",
             "remote_url": "https://gitlab.cern.ch/sft/lcg.bits.git"}])
        self.assertTrue(info["created_at"])
        boost, root = info["packages"]
        self.assertEqual(root, {
            "name": "ROOT", "version": "6.36", "revision": "2", "hash": "abc",
            "dir": self.root, "deps": ["Boost-1.89"], "bits_version": "c0dc820",
            "outcome": "built_from_source", "completed_at": "2026-12-06T23:41:07Z"})
        # The manifest has another build of Boost: its date is not this one's.
        self.assertEqual((boost["name"], boost["dir"], boost["hash"]), ("Boost", self.boost, "def"))
        self.assertNotIn("completed_at", boost)

    def test_info_has_the_same_packages_as_the_externals_file(self):
        self._write_manifest()
        self.assertEqual(self.run_lcg(), 0)
        with open(os.path.join(self.out, "LCG_110", "LCG_externals_%s.txt" % self.ARCH)) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(["%s;%s;%s;%s" % (p["name"], p["hash"], p["version"], p["dir"])
                          for p in self.read_info()["packages"]],
                         [l.rsplit(";", 1)[0] for l in lines])

    def test_manifest_option_picks_the_build_manifest(self):
        path = self._write_manifest(os.path.join(self.wd, "elsewhere.json"))
        self.assertEqual(self.run_lcg("--manifest", path), 0)
        self.assertEqual(self.read_info()["providers"][0]["commit"], "01b6d4a")

    def test_without_a_manifest_the_commits_are_missing_and_it_says_so(self):
        with self.assertLogs("bits", "WARNING") as logs:
            self.assertEqual(self.run_lcg(), 0)
        self.assertIn("no build manifest", " ".join(logs.output))
        info = self.read_info()
        self.assertEqual((info["config_commit"], info["providers"]), (None, []))
        self.assertEqual([p["name"] for p in info["packages"]], ["Boost", "ROOT"])

    def test_a_manifest_of_another_architecture_is_not_used(self):
        self.manifest["architecture"] = "aarch64-el9-gcc14-opt"
        self._write_manifest()
        with self.assertLogs("bits", "WARNING") as logs:
            self.assertEqual(self.run_lcg(), 0)
        self.assertIn("aarch64-el9-gcc14-opt", " ".join(logs.output))
        self.assertEqual(self.read_info()["providers"], [])

    def test_a_missing_manifest_option_writes_nothing(self):
        with self.assertLogs("bits", "ERROR"):
            self.assertEqual(self.run_lcg("--manifest", os.path.join(self.wd, "no.json")), 1)
        self.assertFalse(os.path.exists(self.out))

    def test_build_view_puts_lcg_info_next_to_setup_sh(self):
        self._write_manifest()
        view = os.path.join(self.out, "view")
        self.assertEqual(self.run_lcg("--build-view", view), 0)
        self.assertTrue(os.path.isfile(os.path.join(view, "setup.sh")))
        self.assertEqual(self.read_info(os.path.join(view, "lcg.info")), self.read_info())

    def test_without_lcginfo_writes_no_info_file(self):
        # A plain overlay (no --lcginfo) writes the externals file only — no
        # lcg.info in the tree, and the build manifest is not read.
        from bits.overlay.lcg import main
        self._write_manifest()
        with patch("builtins.print"):
            rc = main(["-a", self.ARCH, "-w", self.wd, "--platform", self.ARCH,
                       "--version-number", "110", "--out", self.out])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.isfile(os.path.join(
            self.out, "LCG_110", "LCG_externals_%s.txt" % self.ARCH)))
        self.assertFalse(os.path.exists(self.info))


if __name__ == "__main__":
    unittest.main()
