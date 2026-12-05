# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
# The tests see bits' own site configuration only, not this machine's.
# tox (unittest discover) does the same through BITS_SITE_DIR in tox.ini.
import os
import sys

# pytest in a checkout: the package is under src/ and need not be installed.
# PYTHONPATH too, for the tests that start another Python.
_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
sys.path.insert(0, _SRC)
os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [_SRC, os.environ.get("PYTHONPATH")]))

os.environ["BITS_SITE_ISOLATED"] = "1"
# bits' own site.d, also when the tests run against an installed copy.
os.environ["BITS_SITE_DIR"] = os.path.join(os.path.dirname(_SRC), "site.d")
# ... and no git mirror or sources store: CERN's (store.git, store.sources) are never
# asked from the tests.
os.environ["BITS_GIT_MIRROR"] = ""
os.environ["BITS_SOURCE_STORE"] = ""
os.environ["BITS_SOURCE_STORE_RESTRICTED"] = ""
os.environ["BITS_CRATES_REGISTRY"] = ""
os.environ.pop("BITS_CONTAINER_ENGINE", None)   # docker, unless a test chooses
