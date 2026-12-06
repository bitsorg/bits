# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Every file the bits package needs at run time is installed with it."""

import ast
from fnmatch import fnmatch
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class PackageDataTest(unittest.TestCase):
    def test_non_python_files_are_package_data(self):
        with open(os.path.join(ROOT, "pyproject.toml")) as f:
            m = re.search(r"^bits = (\[.*\])$", f.read(), re.M)
        patterns = ast.literal_eval(m.group(1))
        top = os.path.join(ROOT, "src", "bits")
        missing = []
        for directory, dirs, files in os.walk(top):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for name in files:
                rel = os.path.relpath(os.path.join(directory, name), top)
                if not rel.endswith((".py", ".pyc")) and not any(fnmatch(rel, p) for p in patterns):
                    missing.append(rel)
        self.assertEqual(missing, [], "not in pyproject.toml's package-data")

    def test_the_scripts_bits_runs_are_installed_with_it(self):
        with open(os.path.join(ROOT, "pyproject.toml")) as f:
            m = re.search(r"^script-files = (\[.*\])$", f.read(), re.M)
        installed = ast.literal_eval(m.group(1))
        with open(os.path.join(ROOT, "bits")) as f:
            run = {name for name in re.findall(r'"\$BITSDIR/(\w+)"', f.read())
                   if os.path.isfile(os.path.join(ROOT, name))}
        self.assertIn("bitsStore", run)
        self.assertEqual(sorted(run - set(installed)), [], "not in pyproject.toml's script-files")


if __name__ == "__main__":
    unittest.main()
