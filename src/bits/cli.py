# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The bits command line: parse the arguments and run the sub-command.

``bitsBuild`` calls ``main()``.
"""
# Standard library
import atexit
import logging
import os
import sys
import time
import traceback


def _missing_module(exc):
  """Exit with how to install bits' Python requirements: a module missing here
  stops every sub-command, doctor too, before it can say so itself."""
  mod = (exc.name or "").split(".")[0]
  pip = {"yaml": "pyyaml"}.get(mod, mod)
  from bits.paths import bits_dir
  from bits.install_hint import pip_install_hint
  req = os.path.join(bits_dir(), "requirements.txt")
  try:                                        # a checkout
    with open(req) as f:
      wanted, args = f.read().split(), ["-r", req]
  except OSError:                             # installed: its requirements are its metadata
    wanted = _installed_requirements()
    args = wanted or [pip]                    # all of them: one run says what is missing
  if pip not in wanted:                       # not one of ours: as before
    raise exc
  sys.exit("bits: Python module '%s' is missing for %s; %s. Then run: bits doctor"
           % (mod, sys.executable or "python3", pip_install_hint(args)))


def _installed_requirements():
  """The names of the installed bits' requirements (pyyaml, requests, ...); [] if not known."""
  import re
  from importlib import metadata
  from bits.install_hint import DIST
  try:
    names = metadata.requires(DIST) or ()
  except metadata.PackageNotFoundError:
    return []
  return [re.split(r"[ ;<>=!~\[]", r, maxsplit=1)[0].lower() for r in names
          if "extra" not in r.partition(";")[2]]      # not the docs' and tests' extras


# Internal
try:
  from bits.errors import BitsError, UsageError, quiet_interrupt, report as report_error
  quiet_interrupt()   # early: covers the imports and the parsing below
  from bits import __version__, _VERSION_INFO, cdash
  from bits.version import version_line
  from bits.args import parse_args
  from bits.commands.brew import bits_brew
  from bits.build.run import bits_build
  from bits.commands.certify import bits_certify
  from bits.commands.checksums import bits_checksums
  from bits.commands.clean import bits_clean
  from bits.compliance.audit import bits_compliance
  from bits.cvmfs.import_cmd import bits_import
  from bits.cvmfs.path import bits_cvmfs_path
  from bits.commands.deps import bits_deps
  from bits.commands.doctor.command import bits_doctor
  from bits.commands.init import bits_init, is_group_checkout
  from bits.commands.prune import bits_prune
  from bits.commands.publish import bits_publish
  from bits.commands.rpm import bits_rpm
  from bits.commands.sbom import bits_sbom
  from bits.commands.sign import bits_sign
  from bits.commands.stats import bits_stats
  from bits.commands.status import bits_status
  from bits.commands.upgrade import bits_upgrade
  from bits.commands.verify import bits_verify
  from bits.log import debug, error, info, logger, warning
  from bits.arch import detect_host_arch
except ModuleNotFoundError as _exc:
  _missing_module(_exc)


# What each sub-command runs, called as f(args, parser): it returns when it is
# done and raises BitsError when it failed. build, clean and init are in build_main.
COMMANDS = {
  "brew": bits_brew, "certify": bits_certify, "checksums": bits_checksums, "compliance": bits_compliance,
  "cvmfs-path": bits_cvmfs_path, "deps": bits_deps, "doctor": bits_doctor, "import": bits_import,
  "prune": bits_prune, "publish": bits_publish, "rpm": bits_rpm, "sbom": bits_sbom, "sign": bits_sign,
  "stats": bits_stats, "status": bits_status, "upgrade": bits_upgrade, "verify": bits_verify,
}


def build_main(args, parser):
  """Dispatch the requested sub-command after applying environment overrides.

  Called once argument parsing is complete.  Sets locale/environment variables
  that affect downstream shell commands, then calls the command's function and
  exits 0 when it returns; a failed command raises BitsError.
  """
  if not hasattr(args, "architecture"):
    args.architecture = detect_host_arch()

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
      raise BitsError("Cannot change to directory %r: %s" % (args.chdir, e)) from e

  if args.action in ("version", None):
    print("{line} [{arch}]".format(
      line=version_line(_VERSION_INFO), arch=args.architecture or "unknown"))
    sys.exit(0)

  # The work directory (-w, $BITS_WORK_DIR), created once a command runs, in the
  # directory it runs in (-C): not for --help, which exits while parsing, nor for
  # `bits init <group>.bits`, whose work dir belongs inside the checkout, nor for
  # `bits doctor`, which says when there is none.
  if getattr(args, "workDir", None) and args.action != "doctor" and not (
      args.action == "init" and is_group_checkout(getattr(args, "pkgname", ""))):
    try:
      os.makedirs(args.workDir, exist_ok=True)
    except OSError as e:
      warning("Cannot create directory %s: %s", args.workDir, e)

  if args.action == "clean":
    bits_clean(work_dir=args.workDir, architecture=args.architecture,
            aggressive_cleanup=args.aggressiveCleanup, dry_run=args.dryRun)
  elif args.action == "init":
    bits_init(args)
  elif args.action == "build":
    started = time.time()
    try:
      bits_build(args, parser)
    except BaseException as exc:
      if getattr(args, "manifest", None) is not None:
        args.manifest.stopped(exc)   # an error or Ctrl-C does not leave it "in_progress"
      cdash.submit(args, started, exc)
      raise
    cdash.submit(args, started)
  elif args.action in COMMANDS:
    COMMANDS[args.action](args, parser)
  else:
    raise UsageError("bits: no such command: %s" % args.action)
  sys.exit(0)


def main():
  """Run bits with the arguments of the command line, and exit."""
  try:
    args, parser = parse_args()
  except BitsError as e:      # reported like a command's; all else as before the try below
    sys.exit(report_error(e))

  logger.setLevel(logging.DEBUG if args.debug else logging.INFO)

  os.environ["BITS_VERSION"] = __version__ or ""


  if args.action == "architecture":
    arch = detect_host_arch()
    print(arch if arch else "<unknown>")
    sys.exit(0)

  # Analytics are currently disabled globally; the opt-in prompt below is
  # preserved in case it is re-enabled in the future.
  os.environ["BITS_NO_ANALYTICS"] = "1"

  try:
    # The profiler is activated by passing --profile on the command line.
    # cProfile and friends are imported here to keep startup fast in the
    # common (non-profiling) case.
    use_profiler = "--profile" in sys.argv
    if use_profiler:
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

    build_main(args, parser)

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
  except Exception:
    traceback.print_exc()
    sys.exit(1)
