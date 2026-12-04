# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The `bits brew` command: write, or check, the Brewfile of the recipes in use."""

import glob
import os
import sys

from bits_helpers.brew import (
    collect_homebrew, default_brewfile_path, render_brewfile, write_brewfile)
from bits_helpers.errors import BitsError
from bits_helpers.log import info


def add_brew_arguments(subparsers, ctx):
  """`bits brew` — generate a Homebrew Brewfile from recipes (macOS)."""
  brew_parser = subparsers.add_parser("brew", help="generate a Homebrew Brewfile from recipes (macOS)",
                                      description="Scan recipes for Homebrew-sourced system packages "
                                                  "(homebrew_formula:) and write a Brewfile listing the "
                                                  "formulae the stack expects. Run 'brew bundle' against "
                                                  "it to install them, or build with --brew to install on "
                                                  "demand.")
  # Options for the brew subcommand
  ctx.architecture(brew_parser,
                   help=("Generate the Brewfile for the specified architecture. Only recipes whose "
                         "prefer_system matches this architecture are included. Default '%(default)s'."))
  ctx.defaults(brew_parser,
               help="Use defaults from CONFIGDIR/defaults-%(metavar)s.sh.")
  brew_parser.add_argument("-o", "--output", dest="output", metavar="FILE", default=None,
                           help=("Write the Brewfile to %(metavar)s. Use '-' for stdout. "
                                 "Default: <WORKDIR>/<arch>/Brewfile (a local per-arch build "
                                 "artifact, not committed next to the recipes)."))
  brew_parser.add_argument("--check", dest="check", action="store_true", default=False,
                           help=("Do not write; exit non-zero if FILE is missing or differs from what "
                                 "would be generated now. Use it to detect a stale local Brewfile "
                                 "before building."))
  ctx.config_dir(brew_parser,
                 help="The directory containing build recipes. Default '%(default)s'.")
  ctx.work_dir(brew_parser,
               help="Build work area; the Brewfile is written to <WORKDIR>/<arch>/Brewfile "
                    "and providers cloned under <WORKDIR>/REPOS are scanned. Default '%(default)s'.")
  ctx.chdir(brew_parser,
            help=("Change to the specified directory before doing anything. "
                  "Alternatively, set BITS_CHDIR. Default '%(default)s'."))
  return brew_parser


def _standalone_scan_dirs(configDir, work_dir):
  """Directories `bits brew` scans standalone: configDir + cloned providers.

  Provider repositories cloned by a previous build live under
  ``<work-dir>/REPOS``; including them makes a standalone ``bits brew`` closure-
  aware on a multi-repo provider stack without re-running provider discovery.
  Before the first build there are none, so only configDir is scanned.
  """
  dirs = [configDir]
  repos = os.path.join(os.path.abspath(work_dir), "REPOS")
  dirs.extend(sorted(path for path in glob.glob(os.path.join(repos, "*", "*"))
                     if os.path.isdir(path) and not os.path.islink(path)))
  return dirs


def doBrew(args, parser):
  """Entry point for `bits brew`. Raises BitsError when --check finds the
  Brewfile missing or out of date."""
  if not str(args.architecture).startswith("osx"):
    info("brew: architecture %s is not macOS; the Brewfile will list only "
         "recipes whose prefer_system matches it (usually none).", args.architecture)

  if not os.path.isdir(args.configDir):
    parser.error("config directory not found: %s" % args.configDir)

  # The Brewfile is a local, per-arch build artifact: default it into the work
  # area at <work-dir>/<arch>/Brewfile, not next to the recipes.
  if args.output is None:
    args.output = default_brewfile_path(args.workDir, args.architecture)

  scan_dirs = _standalone_scan_dirs(args.configDir, args.workDir)
  formulae, taps = collect_homebrew(scan_dirs, args.architecture)
  content = render_brewfile(formulae, taps, args.architecture)

  if args.check:
    # Compare the existing file against what would be generated now.
    if args.output == "-":
      parser.error("--check needs a real --output file, not stdout")
    try:
      with open(args.output) as fh:
        current = fh.read()
    except OSError:
      raise BitsError("brew: %s is missing; run 'bits brew -o %s' to create it."
                      % (args.output, args.output)) from None
    if current != content:
      raise BitsError("brew: %s is out of date; regenerate with 'bits brew -o %s'."
                      % (args.output, args.output))
    info("brew: %s is up to date (%d formulae).", args.output, len(formulae))
    return

  if args.output == "-":
    sys.stdout.write(content)
  else:
    write_brewfile(args.output, formulae, taps, args.architecture)
    info("brew: wrote %d formulae%s to %s", len(formulae),
         (" and %d taps" % len(taps)) if taps else "", args.output)
