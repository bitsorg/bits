# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The bits script run through a symbolic link, as pipx and uv put it on PATH."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest

BITS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bits")


class SymlinkTest(unittest.TestCase):
  def test_a_link_runs_the_python_beside_the_script(self):
    d = os.path.realpath(tempfile.mkdtemp())
    self.addCleanup(shutil.rmtree, d)
    real, links = os.path.join(d, "venv", "bin"), os.path.join(d, "local", "bin")
    os.makedirs(real)
    os.makedirs(links)
    shutil.copy(BITS, real)
    with open(os.path.join(real, "python3"), "w") as f:       # the venv's python: says it ran
      f.write('#!/bin/sh\necho "ran $0 with BITS_SELF=$BITS_SELF"\n')
    os.chmod(os.path.join(real, "python3"), 0o755)
    os.symlink(os.path.join(real, "bits"), os.path.join(links, "bits"))           # as pipx
    os.symlink(os.path.join("..", "..", "venv", "bin", "bits"), os.path.join(links, "rel"))
    for link in ("bits", "rel"):
      p = subprocess.run(["bash", os.path.join(links, link), "store", "--help"], cwd=d,
                         env=dict(os.environ, HOME=d), stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, universal_newlines=True)
      ran = re.search(r"ran (\S+)/python3 with BITS_SELF=(\S+)", p.stdout)
      self.assertTrue(ran, p.stdout)
      self.assertEqual([os.path.realpath(x) for x in ran.groups()], [real, real], link)


if __name__ == "__main__":
  unittest.main()
