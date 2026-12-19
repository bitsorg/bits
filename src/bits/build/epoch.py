# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""BUILD_EPOCH: the version of what bits itself puts into every build.

A package's hash covers its own inputs (recipe, sources, patches, dependencies),
not the bits code that runs the build. A change to that code that can alter
what a build produces (the build environment, the generated init.sh, what
relocation bakes in, the layout of INSTALLROOT) would otherwise leave every
hash unchanged, so packages built before and after it are silently mixed.
Bumping BUILD_EPOCH rebuilds every package once. At 0 it is not hashed, so
introducing it changed no hash.

tests/test_build_epoch.py checks the files in COVERED against COVERED_SHA256:
any change to them fails it until COVERED_SHA256 is updated, in the same
commit that decides whether BUILD_EPOCH is bumped as well. A bump also changes
the golden hashes in tests/test_build.py, which that commit updates.
"""

import hashlib
import os

from bits import paths

BUILD_EPOCH = 0

# The bits files that shape what a build produces.
COVERED = (
  "build/scripts/build_template.sh",
  "build/initdotsh.py",
  "build/scripts/relativize-configs.sh",
  "build/scripts/relocate-references.sh",
  "build/reuse_symlinks.py",
  "build/scripts/relocate-me.sh",
  "build/scripts/view-list.sh",
)

# Not covered, because it changes too often for a checksum: build/run.py, which
# fills in the build script (the template parameters and buildEnvironment) and
# the container settings. A change there that alters builds bumps BUILD_EPOCH
# by review, not by this check.

# Progress markers only change console output; package contents and BUILD_EPOCH are unchanged.
# --symlink-packages-from is opt-in; leave the epoch unchanged to preserve strict reuse of
# existing deployments. The staging and post-install helpers are covered here.
# grep -r: symlinks in a package are no longer listed for relocation; existing
# tarballs stay valid, so BUILD_EPOCH is unchanged.
# init.sh: a reused package's not-needed dependencies are pre-set, then unset; only
# builds that reuse change, existing tarballs stay valid, so BUILD_EPOCH is unchanged.
# The build host on top of a package's log: the log is not packaged; BUILD_EPOCH unchanged.
# init.sh sources prerequisites first and an own_hash package's names no defaults-release;
# chmod u+w: existing tarballs stay valid, so BUILD_EPOCH is unchanged.
# --confine-work-dir: its own trees emptied, its install copied, links by the host;
# nothing changes without it and tarballs are the same, so BUILD_EPOCH is unchanged.
# The packed-here record (PACKED/) is written beside, not into, the tarball: unchanged.
# A SYMLINK_STAGE hook given as a YAML list is found; a string one as before: unchanged.
# SYMLINK_STAGE hooks run without credentials; what they make is unchanged.
# TMP/<hash> emptied before a reused tarball is unpacked: what is installed is the tarball's.
# Unused gcc lookups removed from the preamble: builds are unchanged.
# A damaged reuse-symlinks marker is staged again: the stage made is unchanged.
# relocate-me.sh reads .bits-pkginfo instead of sourcing it: relocation is unchanged.
# A reused tarball packed here or certified is not listed before it is unpacked: what is installed is unchanged.
# relocate-me.sh refuses a .bits-relocate entry through a link out of the package: relocation is unchanged.
# relocate-me.sh takes an entry's directory without forking dirname: relocation is unchanged.
# The helper scripts are found through BITS_HELPERS_DIR, the same files: builds are unchanged.
# The package is src/bits, imported as bits; unchanged.
# reuse_symlinks.py is build/reuse_symlinks.py and finds its script through paths: unchanged.
# The covered files are named from the package (build/scripts/…); two template comments: unchanged.
# initdotsh.py is named build/initdotsh.py and the name is hashed: BUILD_EPOCH unchanged.
# reuse_symlinks.py is indented by 2 spaces, nothing else: builds are unchanged.
# A comment in build_template.sh names the renamed function: builds are unchanged.
# initdotsh.py calls die_on_error (was dieOnError); the init.sh it writes is unchanged.
# An empty line above comments in initdotsh.py and reuse_symlinks.py: builds are unchanged.
# initdotsh.py names asList as_list; the init.sh it writes is unchanged.
# initdotsh.py names its parameter work_dir; the init.sh it writes is unchanged.
# relocate-me.sh skips a link listed in .bits-relocate, as publish does: tarballs are unchanged.
# build_template.sh braces ${PKGHASH} in a grep pattern (ShellCheck SC1087): the same string, unchanged.
# build_template.sh ends a BITS_TEST_ONLY=1 build (bits build --retest) after its recipe: other builds are unchanged.
COVERED_SHA256 = "850ce8ce6e72e851229684aec75a7792f09bea71206cd613a8e11fb5a7a99302"


def covered_sha256(root=None):
  """sha256 over COVERED (each name and its content), in the package directory."""
  root = root or paths.PACKAGE_DIR
  h = hashlib.sha256()
  for rel in COVERED:
    with open(os.path.join(root, rel), "rb") as fh:
      h.update(rel.encode() + b"\0" + fh.read() + b"\0")
  return h.hexdigest()
