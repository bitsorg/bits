# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

import os
import shutil
import tempfile

import unittest

import yaml
from bits.recipes.defaults import merge_dicts
from bits.recipes.reader import yaml_load

class TestYamlLoadIncludes(unittest.TestCase):

    def setUp(self):
        # Sets up temporary directories
        self.tmpdir = tempfile.TemporaryDirectory()
        self.dir = self.tmpdir.name

    def tearDown(self):
        # Removes temporary directories
        self.tmpdir.cleanup()

    def _write(self, name, content):
        # Helper to write test files in the temp directory
        path = os.path.join(self.dir, name)
        with open(path, "w") as f:
            f.write(content)
        return path

    def test_basic_include(self):
        # Include one YAML file inside a defaults file
        self._write("included.yaml", """
            b: 2
            """)
        main = r"""
            a: 1
            overrides: !include included.yaml
            """

        with open(os.path.join(self.dir, "main.yaml"), "w") as f:
            f.write(main)

        with open(os.path.join(self.dir, "main.yaml")) as f:
            data = yaml_load(f)

        self.assertEqual(data["a"], 1)
        self.assertEqual(data["overrides"]["b"], 2)

    def test_nested_includes(self):
        # Include a yaml file that itself includes another yaml file in a defaults file
        self._write("deep.yaml", """
            x: 42
            """)
        self._write("inner.yaml", r"""
            nested: !include deep.yaml
            """)
        main = self._write("main.yaml", r"""
            root: !include inner.yaml
            """)

        with open(main) as f:
            data = yaml_load(f)

        self.assertEqual(data["root"]["nested"]["x"], 42)

    def test_missing_include_raises(self):
        # A missing !include file must raise a yaml.YAMLError (ConstructorError)
        # with the filename in the message, rather than a raw FileNotFoundError.
        import yaml
        main = self._write("main.yaml", """
            missing: !include nofile.yaml
            """)

        with self.assertRaises(yaml.YAMLError) as ctx:
            with open(main) as f:
                yaml_load(f)
        self.assertIn("nofile.yaml", str(ctx.exception))

    def test_relative_path_resolution(self):
        # !include paths should be resolved relative to the parent file.
        subdir = os.path.join(self.dir, "sub")
        os.makedirs(subdir)
        included = os.path.join(subdir, "child.yaml")
        with open(included, "w") as f:
            f.write("v: 99")
        main = os.path.join(self.dir, "main.yaml")
        with open(main, "w") as f:
            f.write("child: !include sub/child.yaml")

        with open(main) as f:
            data = yaml_load(f)

        self.assertEqual(data["child"]["v"], 99)

    def test_order_preservation(self):
        self._write("included.yaml", r"""
            x: 1
            y: 2
            """)
        main = self._write("main.yaml", r"""
            !include included.yaml
            """)

        with open(main) as f:
            data = yaml_load(f)

        keys = list(data.keys())
        self.assertEqual(keys, ["x", "y"])

        def test_merge_defaults_with_package_overrides(self):
        # Simulate a "base defaults" YAML structure
            base_defaults = {
                "packages": {
                    "ROOT": {
                        "tag": "v6-30-04",
                        "source": "https://github.com/root-project/root.git",
                        "requires": ["Python", "zlib"],
                    },
                    "AliRoot": {
                        "tag": "v5-09-60",
                        "source": "https://github.com/alisw/AliRoot.git",
                        "requires": ["ROOT"],
                    },
                },
                "disable": ["MySQL"],
                "architecture": "slc9_x86-64",
            }

        # Simulate an "override defaults" YAML
            override_defaults = {
                "packages": {
                   "ROOT": {
                        # overrides the tag and adds an extra dependency
                        "tag": "v6-32-02",
                        "requires": ["Python", "zlib", "OpenSSL"],
                   },
                   "AliRoot": {
                        # same tag, but overrides the source
                        "source": "https://mirror.example.com/AliRoot.git",
                   },
                   "AliPhysics": {
                        # completely new package
                        "tag": "v5-09-60a",
                        "source": "https://github.com/alisw/AliPhysics.git",
                        "requires": ["AliRoot"],
                   },
                },
                "disable": ["Boost"],
            }

            merged = merge_dicts(base_defaults, override_defaults)

            # Expected result: overrides applied, lists extended, new packages added
            expected = {
                "packages": {
                    "ROOT": {
                        "tag": "v6-32-02",
                        "source": "https://github.com/root-project/root.git",
                        "requires": ["Python", "zlib", "OpenSSL"],
                    },
                    "AliRoot": {
                        "tag": "v5-09-60",
                        "source": "https://mirror.example.com/AliRoot.git",
                        "requires": ["ROOT"],
                    },
                    "AliPhysics": {
                        "tag": "v5-09-60a",
                        "source": "https://github.com/alisw/AliPhysics.git",
                        "requires": ["AliRoot"],
                    },
                },
                "disable": ["MySQL", "Boost"],
                "architecture": "slc9_x86-64",
            }

            self.assertEqual(merged, expected)
            self.assertIn("AliPhysics", merged["packages"])
            self.assertEqual(merged["packages"]["ROOT"]["tag"], "v6-32-02")
            self.assertIn("Boost", merged["disable"])


class IncludeStaysInItsDirectory(unittest.TestCase):
    """A header's !include reads only under its root (yaml_load, parse_recipe)."""

    def setUp(self):
        self.top = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.top, True)
        self.repo = os.path.join(self.top, "repo")
        os.makedirs(os.path.join(self.repo, "recipes"))
        for path, text in (("secret.txt", "s3cr3t"), ("repo/data.txt", "data")):
            with open(os.path.join(self.top, path), "w") as f:
                f.write(text)

    def test_a_path_out_of_the_root_is_refused(self):
        secret = os.path.join(self.top, "secret.txt")
        os.symlink(secret, os.path.join(self.repo, "link.txt"))
        for path in ("../secret.txt", secret, "link.txt"):
            with self.assertRaises(yaml.YAMLError) as ctx:
                yaml_load("k: !include %s" % path, root=self.repo)
            self.assertIn("is outside", str(ctx.exception))
        self.assertEqual(yaml_load("k: !include data.txt", root=self.repo)["k"], "data")

    def test_a_recipe_includes_from_its_repository_wherever_bits_runs(self):
        from bits.recipes.reader import FileReader, parse_recipe
        recipe = os.path.join(self.repo, "recipes", "pkg.sh")
        for header, ok in (("data.txt", True), ("../secret.txt", False)):
            with open(recipe, "w") as f:
                f.write("package: pkg\nversion: v1\nnote: !include %s\n---\n" % header)
            err, spec, _ = parse_recipe(FileReader(recipe, self.repo))
            self.assertEqual((spec or {}).get("note") if ok else bool(err), "data" if ok else True)

    def test_a_file_that_includes_itself_is_an_error_not_a_crash(self):
        loop = os.path.join(self.repo, "loop.yaml")
        with open(loop, "w") as f:
            f.write("again: !include loop.yaml\n")
        with self.assertRaises(yaml.YAMLError) as ctx:
            yaml_load("k: !include loop.yaml", root=self.repo)
        self.assertIn("nesting too deep", str(ctx.exception))
