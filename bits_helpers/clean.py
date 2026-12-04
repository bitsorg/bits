# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

# Standard library
import glob
import os
import os.path as path
import shutil
from os.path import basename, dirname

# Internal
from bits_helpers import log
from bits_helpers.arch import SHARED_ARCH
from bits_helpers.args_common import add_dry_run_help
from bits_helpers.errors import BitsError


def decideClean(workDir, architecture, aggressiveCleanup):
  """Decide what to delete, without actually doing it.

  To clean up obsolete build directories:
  - Find all the symlinks in "BUILD"
  - Find all the directories in "BUILD"
  - Schedule a directory for deletion if it does not have a symlink

  Installed packages are deleted from the final installation directory
  according to the above scheme as well.

  The temporary directory and temporary install roots are always cleaned up.

  In aggressive mode, the following are also cleaned up:

  - Tarballs (but not their symlinks), since these are expected to either be
    unpacked in the installation directory, available from the remote store
    for download, or not needed any more if their installation directory is
    gone.
  - Git checkouts for specific tags, since we expect to be able to rebuild
    those easily from the mirror directory.

  In the case of installed packages and tarballs, only those for the given
  architecture are considered for deletion.
  """
  symlinksBuild = [os.readlink(x) for x in glob.glob("%s/BUILD/*-latest*" % workDir)]
  # $WORK_DIR/TMP should always be cleaned up. This does not happen only
  # in the case we run out of space while unpacking. INSTALLROOT is similar,
  # though it is not cleaned up automatically in case of build errors.
  # $WORK_DIR/<architecture>/store can be cleaned up as well, because
  # we do not need the actual tarballs after they have been built.
  toDelete = ["%s/TMP" % workDir, "%s/INSTALLROOT" % workDir]
  if aggressiveCleanup:
    toDelete += ["{}/TARS/{}/store".format(workDir, architecture),
                 "{}/TARS/{}/store".format(workDir, SHARED_ARCH),
                 "{}/TARS/shared/store".format(workDir),  # legacy pre-rename
                 "%s/SOURCES" % (workDir)]
  allBuildStuff = glob.glob("%s/BUILD/*" % workDir)
  toDelete += [x for x in allBuildStuff
               if not path.islink(x) and basename(x) not in symlinksBuild]
  # Packages may be installed directly under <arch>/<pkg>/ (legacy layout)
  # or under <arch>/<family>/<pkg>/ (grouped layout).  We use a two-level
  # wildcard so that both layouts are discovered by a single glob pair.
  # Architecture-independent packages live under SHARED_ARCH/ with the same
  # two-level structure (<pkg>/ or <family>/<pkg>/); the literal "shared/" globs
  # below also sweep installs made before the shared->share sentinel rename.
  installGlob1 = "{}/{}/*/".format(workDir, architecture)          # arch, legacy
  installGlob2 = "{}/{}/*/*/".format(workDir, architecture)        # arch, grouped
  installGlob3 = "{}/{}/*/".format(workDir, SHARED_ARCH)           # noarch, legacy
  installGlob4 = "{}/{}/*/*/".format(workDir, SHARED_ARCH)         # noarch, grouped
  installGlob5 = "{}/shared/*/".format(workDir)                    # noarch, pre-rename
  installGlob6 = "{}/shared/*/*/".format(workDir)                  # noarch, pre-rename grouped
  allInstallGlobs = (installGlob1, installGlob2, installGlob3, installGlob4,
                     installGlob5, installGlob6)
  installedPackages = {dirname(x)
                       for pat in allInstallGlobs
                       for x in glob.glob(pat)}
  symlinksInstall = []
  for x in installedPackages:
    symlinksInstall += [path.realpath(y) for y in glob.glob(x + "/latest*")]
  toDelete += [x
               for pat in (g + "*" for g in allInstallGlobs)
               for x in glob.glob(pat)
               if not path.islink(x) and path.realpath(x) not in symlinksInstall]
  toDelete = [x for x in toDelete if path.exists(x)]
  return toDelete


def doClean(workDir, architecture, aggressiveCleanup, dryRun):
  """Delete what `bits clean` finds; BitsError if a directory could not be."""
  toDelete = decideClean(workDir, architecture, aggressiveCleanup)
  if not toDelete:
    log.info("Nothing to delete.")
    return

  log.banner("This %s delete the following directories:\n%s",
             "would" if dryRun else "will", "\n".join(toDelete))
  if dryRun:
    log.info("--dry-run / -n specified. Doing nothing.")
    return

  failed = 0
  for directory in toDelete:
    try:
      shutil.rmtree(directory)
    except OSError as exc:
      failed += 1
      log.error("Unable to delete %s:", directory, exc_info=exc)
  if failed:
    raise BitsError("clean: %d of %d directories could not be deleted" % (failed, len(toDelete)))


def add_clean_arguments(subparsers, ctx):
  """`bits clean` — clean up the build area."""
  clean_parser = subparsers.add_parser("clean", help="clean up build area",
                                       description="Clean up the build area.")
  # Options for clean subcommand
  add_dry_run_help(clean_parser, "List what would be deleted, without deleting it.")
  ctx.architecture(clean_parser,
                   help=("Clean up build results for this architecture. Default is the current system "
                         "architecture, which is '%(default)s'."))
  ctx.arch_defaults(clean_parser)
  clean_parser.add_argument("--aggressive-cleanup", dest="aggressiveCleanup", action="store_true",
                            help="Delete as much build data as possible when cleaning up.")
  clean_dirs = clean_parser.add_argument_group(title="Customise bits directories")
  ctx.chdir(clean_dirs,
            help=("Change to the specified directory before cleaning up. "
                  "Alternatively, set BITS_CHDIR. Default '%(default)s'."))
  ctx.work_dir(clean_dirs,
               help="The toplevel directory used in previous builds. Default '%(default)s'.")
  return clean_parser
