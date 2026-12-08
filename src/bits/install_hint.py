# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""How to install Python packages for the Python bits runs with, as fits how bits was
installed: pipx, uv tool, a virtual or conda environment, a Python the system owns, or
pip --user. Standard library only: it is used when bits' own requirements are missing."""

import os
import shlex
import sys
import sysconfig

DIST = "build-bits"   # bits on PyPI


def pip_install_hint(args):
  """What to run so that this Python has the pip requirements *args* (["boto3"],
  ["-r", "requirements.txt"]), or what to do when pip may not install there."""
  name = os.path.basename(sys.prefix)              # the tool's name, as installed
  if os.path.isfile(os.path.join(sys.prefix, "pipx_metadata.json")):
    return "reinstall bits with its requirements: pipx reinstall %s" % name
  if os.path.isfile(os.path.join(sys.prefix, "uv-receipt.toml")):
    return "reinstall bits with its requirements: uv tool upgrade --reinstall %s" % name
  py = shlex.quote(sys.executable or "python3")
  pkgs = " ".join(shlex.quote(a) for a in args)
  if sys.prefix != sys.base_prefix or os.path.isdir(os.path.join(sys.prefix, "conda-meta")):
    return "install with: %s -m pip install %s" % (py, pkgs)
  if os.path.isfile(os.path.join(sysconfig.get_path("stdlib"), "EXTERNALLY-MANAGED")):
    what = "packages of bits' requirements" if args[0] == "-r" else "packages of %s" % pkgs
    if len(args) == 1:
      what = "package of %s (e.g. apt install python3-%s)" % (pkgs, args[0].replace("pyyaml", "yaml"))
    return ("%s is managed by the system, where pip may not install: install the system's %s, "
            "or install bits with pipx install %s or in a virtual environment (README, "
            "Installation)" % (py, what, DIST))
  if os.geteuid() == 0:
    return ("run bits as your own user (not sudo) and install there with: "
            "python3 -m pip install --user %s" % pkgs)
  if sys.flags.no_user_site:                       # -s: the user's site-packages are not read
    return "install with: %s -m pip install %s" % (py, pkgs)
  return ("install with: %s -m pip install --user %s (no pip: install python3-pip with "
          "the system's package manager)" % (py, pkgs))
