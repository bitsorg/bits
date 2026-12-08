# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

# Standard library
import glob
import os
import os.path as path
import shutil
from os.path import basename, dirname

# Internal
from bits import log
from bits.arch import SHARED_ARCH
from bits.commands.shared_options import add_dry_run_help
from bits.errors import BitsError


def decide_clean(work_dir, architecture, aggressive_cleanup):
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
  symlinks_build = [os.readlink(x) for x in glob.glob("%s/BUILD/*-latest*" % work_dir)]

  # $WORK_DIR/TMP should always be cleaned up. This does not happen only
  # in the case we run out of space while unpacking. INSTALLROOT is similar,
  # though it is not cleaned up automatically in case of build errors.
  # $WORK_DIR/<architecture>/store can be cleaned up as well, because
  # we do not need the actual tarballs after they have been built.
  to_delete = ["%s/TMP" % work_dir, "%s/INSTALLROOT" % work_dir]
  if aggressive_cleanup:
    to_delete += ["{}/TARS/{}/store".format(work_dir, architecture),
                 "{}/TARS/{}/store".format(work_dir, SHARED_ARCH),
                 "{}/TARS/shared/store".format(work_dir),  # legacy pre-rename
                 "%s/SOURCES" % (work_dir)]
  all_build_stuff = glob.glob("%s/BUILD/*" % work_dir)
  to_delete += [x for x in all_build_stuff
               if not path.islink(x) and basename(x) not in symlinks_build]

  # Packages may be installed directly under <arch>/<pkg>/ (legacy layout)
  # or under <arch>/<family>/<pkg>/ (grouped layout).  We use a two-level
  # wildcard so that both layouts are discovered by a single glob pair.
  # Architecture-independent packages live under SHARED_ARCH/ with the same
  # two-level structure (<pkg>/ or <family>/<pkg>/); the literal "shared/" globs
  # below also sweep installs made before the shared->share sentinel rename.
  install_glob1 = "{}/{}/*/".format(work_dir, architecture)          # arch, legacy
  install_glob2 = "{}/{}/*/*/".format(work_dir, architecture)        # arch, grouped
  install_glob3 = "{}/{}/*/".format(work_dir, SHARED_ARCH)           # noarch, legacy
  install_glob4 = "{}/{}/*/*/".format(work_dir, SHARED_ARCH)         # noarch, grouped
  install_glob5 = "{}/shared/*/".format(work_dir)                    # noarch, pre-rename
  install_glob6 = "{}/shared/*/*/".format(work_dir)                  # noarch, pre-rename grouped
  all_install_globs = (install_glob1, install_glob2, install_glob3, install_glob4,
                     install_glob5, install_glob6)
  installed_packages = {dirname(x)
                       for pat in all_install_globs
                       for x in glob.glob(pat)}
  symlinks_install = []
  for x in installed_packages:
    symlinks_install += [path.realpath(y) for y in glob.glob(x + "/latest*")]
  to_delete += [x
               for pat in (g + "*" for g in all_install_globs)
               for x in glob.glob(pat)
               if not path.islink(x) and path.realpath(x) not in symlinks_install]
  to_delete = [x for x in to_delete if path.exists(x)]
  return to_delete


def bits_clean(work_dir, architecture, aggressive_cleanup, dry_run):
  """Delete what `bits clean` finds; BitsError if a directory could not be."""
  to_delete = decide_clean(work_dir, architecture, aggressive_cleanup)
  if not to_delete:
    log.info("Nothing to delete.")
    return

  log.banner("This %s delete the following directories:\n%s",
             "would" if dry_run else "will", "\n".join(to_delete))
  if dry_run:
    log.info("--dry-run / -n specified. Doing nothing.")
    return

  failed = 0
  for directory in to_delete:
    try:
      shutil.rmtree(directory)
    except OSError as exc:
      failed += 1
      log.error("Unable to delete %s:", directory, exc_info=exc)
  if failed:
    raise BitsError("clean: %d of %d directories could not be deleted" % (failed, len(to_delete)))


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
