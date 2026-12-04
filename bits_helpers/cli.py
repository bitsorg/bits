# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The bits command line: parse the arguments and run the sub-command.

``bitsBuild`` calls ``main()``.
"""
# Standard library
import atexit
import logging
import os
import shlex
import sys
import traceback
from os.path import exists, expanduser


def _missing_module(exc):
  """Exit with how to install bits' Python requirements: a module missing here
  stops every sub-command, doctor too, before it can say so itself."""
  mod = (exc.name or "").split(".")[0]
  req = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))),
                     "requirements.txt")
  try:
    with open(req) as f:
      wanted = f.read().split()
  except OSError:
    wanted = []
  if {"yaml": "pyyaml"}.get(mod, mod) not in wanted:   # not one of ours: as before
    raise exc
  py = shlex.quote(sys.executable or "python3")
  user = "" if sys.prefix != sys.base_prefix or sys.flags.no_user_site else " --user"
  sys.exit("bits: Python module '%s' is missing for %s. As the user that runs bits, "
           "install its requirements with:\n  %s -m pip install%s -r %s\n"
           "(no pip: install python3-pip with the system's package manager), then run: bits doctor"
           % (mod, py, py, user, shlex.quote(req)))


# Internal
try:
  from bits_helpers.errors import BitsError, quiet_interrupt, report as report_error
  quiet_interrupt()   # early: covers the imports and the parsing below
  from bits_helpers import __version__, _VERSION_INFO
  from bits_helpers.version import version_line
  from bits_helpers.args import doParseArgs
  from bits_helpers.build import doBuild
  from bits_helpers.clean import doClean
  from bits_helpers.prune_cmd import doCleanup
  from bits_helpers.deps_cmd import doDeps
  from bits_helpers.brew_cmd import doBrew
  from bits_helpers.cvmfs_import_cmd import doImport
  from bits_helpers.doctor_cmd import doDoctor
  from bits_helpers.init import doInit, is_group_checkout
  from bits_helpers.publish_cmd import doPublish
  from bits_helpers.verify import doVerify
  from bits_helpers.status_cmd import doStatus
  from bits_helpers.stats import doStats
  from bits_helpers.log import debug, error, info, logger, warning
  from bits_helpers.arch import detectArch
except ModuleNotFoundError as _exc:
  _missing_module(_exc)


def doMain(args, parser):
  """Dispatch the requested sub-command after applying environment overrides.

  Called once argument parsing is complete.  Sets locale/environment variables
  that affect downstream shell commands, then delegates to the appropriate
  ``do*`` function.
  """
  if not hasattr(args, "architecture"):
    args.architecture = detectArch()

  # Force a predictable locale and clear variables that can interfere with
  # shell command output parsing (e.g. localised error messages, BASH_ENV
  # sourcing a non-errexit-safe bashrc at NERSC).
  os.environ.update({
    "LANG":             "C",
    "LANGUAGE":         "C",
    "LC_ALL":           "C",
    "LC_COLLATE":       "C",
    "LC_CTYPE":         "C",
    "LC_MESSAGES":      "C",
    "LC_MONETARY":      "C",
    "LC_NUMERIC":       "C",
    "LC_TIME":          "C",
    "GREP_OPTIONS":     "",
    "BASH_ENV":         "",
    "BITS_ARCHITECTURE": args.architecture,
  })

  # Move to the specified working directory before doing anything else.
  if hasattr(args, "chdir"):
    try:
      os.chdir(os.path.expanduser(args.chdir))
      debug("Current working directory is %s", os.getcwd())
    except OSError as e:
      error("Cannot change to directory %r: %s", args.chdir, e)
      sys.exit(1)

  if args.action in ("version", None):
    print("{line} [{arch}]".format(
      line=version_line(_VERSION_INFO), arch=args.architecture or "unknown"))
    sys.exit(0)

  # The work directory (-w, $BITS_WORK_DIR), created once a command runs, in the
  # directory it runs in (-C): not for --help, which exits while parsing, nor for
  # `bits init <group>.bits`, whose work dir belongs inside the checkout.
  if getattr(args, "workDir", None) and not (
      args.action == "init" and is_group_checkout(getattr(args, "pkgname", ""))):
    try:
      os.makedirs(args.workDir, exist_ok=True)
    except OSError as e:
      warning("Cannot create directory %s: %s", args.workDir, e)

  if args.action == "doctor":
    doDoctor(args, parser)

  if args.action == "deps":
    sys.exit(0 if doDeps(args, parser) else 1)

  if args.action == "brew":
    sys.exit(0 if doBrew(args, parser) else 1)

  if args.action == "import":
    sys.exit(0 if doImport(args, parser) else 1)

  if args.action == "clean":
    doClean(workDir=args.workDir, architecture=args.architecture,
            aggressiveCleanup=args.aggressiveCleanup, dryRun=args.dryRun)
    sys.exit(0)

  if args.action == "prune":
    doCleanup(args, parser)
    sys.exit(0)

  if args.action == "init":
    doInit(args)
    sys.exit(0)

  if args.action == "build":
    try:
      doBuild(args, parser)
    except BaseException as exc:
      if getattr(args, "manifest", None) is not None:
        args.manifest.stopped(exc)   # an error or Ctrl-C does not leave it "in_progress"
      raise
    sys.exit(0)

  if args.action == "publish":
    _rc = doPublish(args, parser)        # --release-view returns a bool; package path returns None
    sys.exit(0 if _rc is None or _rc else 1)

  if args.action == "rpm":
    from bits_helpers.rpm import doRpm
    doRpm(args, parser)
    sys.exit(0)

  if args.action == "certify":
    from bits_helpers.certify_cmd import doCertify
    doCertify(args, parser)
    sys.exit(0)

  if args.action == "sign":
    from bits_helpers.sign_cmd import doSign
    doSign(args, parser)
    sys.exit(0)

  if args.action == "compliance":
    from bits_helpers.compliance import doCompliance
    sys.exit(doCompliance(args, parser))

  if args.action == "verify":
    doVerify(args, parser)
    # doVerify calls sys.exit() internally, but be explicit
    sys.exit(0)

  if args.action == "checksums":
    from bits_helpers.checksums_cmd import doChecksums
    sys.exit(doChecksums(args, parser))

  if args.action == "upgrade":
    from bits_helpers.upgrade_cmd import doUpgrade
    doUpgrade(args, parser)

  if args.action == "sbom":
    from bits_helpers.sbom_cmd import doSbom
    sys.exit(doSbom(args, parser))

  if args.action == "status":
    doStatus(args, parser)
    sys.exit(0)

  if args.action == "cvmfs-path":
    from bits_helpers.cvmfs_path import doCvmfsPath
    sys.exit(0 if doCvmfsPath(args, parser) else 1)

  if args.action == "stats":
    doStats(args, parser)
    sys.exit(0)


def main():
  """Run bits with the arguments of the command line, and exit."""
  args, parser = doParseArgs()

  logger.setLevel(logging.DEBUG if args.debug else logging.INFO)

  os.environ["BITS_VERSION"] = __version__ or ""


  if args.action == "architecture":
    arch = detectArch()
    print(arch if arch else "<unknown>")
    sys.exit(0)

  # Analytics are currently disabled globally; the opt-in prompt below is
  # preserved in case it is re-enabled in the future.
  os.environ["BITS_NO_ANALYTICS"] = "1"

  try:
    # The profiler is activated by passing --profile on the command line.
    # cProfile and friends are imported here to keep startup fast in the
    # common (non-profiling) case.
    useProfiler = "--profile" in sys.argv
    if useProfiler:
      import cProfile
      import pstats
      from io import StringIO
      print("profiler started")
      pr = cProfile.Profile()
      pr.enable()
      def profiler():
        pr.disable()
        print("profiler stopped")
        s = StringIO()
        ps = pstats.Stats(pr, stream=s).sort_stats("time")
        ps.print_stats()
        print(s.getvalue())
      atexit.register(profiler)

    doMain(args, parser)

  except BitsError as e:
    sys.exit(report_error(e))
  except KeyboardInterrupt:
    info("Interrupted by user (Ctrl-C)")
    sys.exit(130)
  except SystemExit as e:
    # SystemExit is NOT an Exception, so a bare sys.exit() deep in the setup path
    # (a malformed defaults / recipe file is the classic trigger) would otherwise
    # leave the user with a non-zero exit and *no* explanation. Make sure every
    # non-zero exit that wasn't already explained points at the likely cause.
    #   - a string code means sys.exit("msg") already printed the message
    #   - code 2 is argparse parser.error, which prints usage itself
    if not isinstance(e.code, str) and e.code not in (None, 0, 2):
      error("bits exited with status %s. If the cause is not clear above, re-run "
            "with --debug for the failing step (a malformed defaults or recipe "
            "file is a common cause).", e.code)
    raise
  except Exception as e:
    traceback.print_exc()
    sys.exit(1)
