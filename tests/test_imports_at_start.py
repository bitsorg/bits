# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""What starting bits must not load: the store's client libraries are loaded on use."""

import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ImportsAtStartTest(unittest.TestCase):
  def test_the_command_line_loads_without_boto3(self):
    code = ("import sys; sys.path.insert(0, %r); import bits.cli; "
            "print(sorted(m for m in ('boto3', 'botocore') if m in sys.modules))"
            % os.path.join(ROOT, "src"))
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    self.assertEqual(out.returncode, 0, out.stderr)
    self.assertEqual(out.stdout.strip(), "[]")


if __name__ == "__main__":
  unittest.main()
