# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""What recipe repositories may import from bits: bits_helpers.utilities.

The package is `bits`, in src/. This name is kept for the generators of recipe
repositories (cms.bits), which run with this directory's parent on PYTHONPATH."""

import os
import sys

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if os.path.isdir(os.path.join(_SRC, "bits")) and _SRC not in sys.path:
  sys.path.insert(0, _SRC)
