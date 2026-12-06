# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""bits_helpers, in the checkout root: what recipe repositories may import.

cms.bits runs its generators with PYTHONPATH=<the directory of bitsBuild> and
imports yamlLoad and yamlDump from bits_helpers.utilities. Only that is kept."""

import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(code):
  """Run *code* as cms.bits does: a new Python with only the checkout root on its path."""
  env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
  env["PYTHONPATH"] = ROOT
  return subprocess.run([sys.executable, "-c", code], env=env, cwd=os.path.dirname(ROOT),
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)


class BitsHelpersTest(unittest.TestCase):
  def test_a_generator_reads_and_writes_a_recipe_header(self):
    done = run("from bits_helpers.utilities import yamlLoad, yamlDump\n"
               "spec = yamlLoad('package: zlib\\nversion: \"1.3\"\\nrequires:\\n  - GCC\\n')\n"
               "print(spec['package'], spec['version'], spec['requires'])\n"
               "print(yamlLoad(yamlDump(spec)) == spec)\n")
    self.assertEqual(done.returncode, 0, done.stderr)
    self.assertEqual(done.stdout.splitlines(), ["zlib 1.3 ['GCC']", "True"])

  def test_they_are_the_functions_of_bits(self):
    done = run("import bits_helpers.utilities as old, bits.utilities as new\n"
               "print(old.yamlLoad is new.yaml_load, old.yamlDump is new.yaml_dump, sorted(old.__all__))\n")
    self.assertEqual(done.returncode, 0, done.stderr)
    self.assertEqual(done.stdout.strip(), "True True ['yamlDump', 'yamlLoad']")

  def test_no_other_module_of_bits_has_this_name(self):
    for name in ("trust", "overlay.lcg", "store.sync", "errors", "paths"):
      done = run("import bits_helpers.%s\n" % name)
      self.assertNotEqual(done.returncode, 0, name)
      self.assertIn("No module named 'bits_helpers.%s'" % name.split(".")[0], done.stderr, name)


if __name__ == "__main__":
  unittest.main()
