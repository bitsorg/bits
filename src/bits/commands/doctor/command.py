# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The `bits doctor` command: run the checks of checks.py and setup.py on this machine, on a
store or on a package, and print what they found."""

import json
import logging
import os
import sys
from os.path import abspath, exists, expanduser
from typing import List

from bits.commands.shared_options import (
    _WarnAliasAction, _add_container_engine, _add_s3_connection_opts)
from bits.cmd import DockerRunner, getstatusoutput
from bits.recipes.defaults import (
    incompatible_flavor_defaults, parse_defaults, read_defaults_with_variables, validate_defaults)
from bits.errors import BitsError
from bits.commands.doctor.checks import (
    CheckResult, FAIL, PASS, SKIP, WARN, _COLOUR, _RESET, _check_work_dir,
    _run_check_store_checks, _run_runner_checks, check_prefer_system, check_requirements,
    prune_paths, system_info)
from bits.log import banner, error, info, logger, warning
from bits.recipes.packages import get_package_list
from bits.paths import check_for_filename, get_config_paths


def add_doctor_arguments(subparsers, ctx):
  """`bits doctor` — verify the status of your system."""
  doctor_parser = subparsers.add_parser("doctor", help="verify status of your system",
                                        description="Verify the status of your system.")

  # Options for the doctor subcommand
  doctor_parser.add_argument("packages", metavar="PACKAGE", nargs="*", default=[],
                             help=("Check whether all system requirements of %(metavar)s are satisfied. "
                                   "May be specified multiple times. Without packages (and "
                                   "without --runner), checks that this machine is set up to run "
                                   "bits: Python modules, container engine, stores."))
  ctx.architecture(doctor_parser,
                   help=("Resolve requirements as if on the specified architecture. When used with "
                         "--docker, use a Docker image for the specified architecture. Default is "
                         "the current system architecture, which is '%(default)s'."))
  ctx.defaults(doctor_parser,
               help="Use defaults from CONFIGDIR/defaults-%(metavar)s.sh.")
  doctor_parser.add_argument("--disable", dest="disable", default=[], metavar="PACKAGE", action="append",
                             help=("Assume we're not building %(metavar)s and all its (unique) dependencies. "
                                   "You can specify this option multiple times or separate multiple arguments "
                                   "with commas."))
  doctor_parser.add_argument("-e", dest="environment", action="append", default=[],
                            help="KEY=VALUE binding to add to the build environment. May be specified multiple times.")

  doctor_system = doctor_parser.add_mutually_exclusive_group()
  doctor_system.add_argument("--prefer-system", "--always-prefer-system", dest="preferSystem",
                             nargs=0, const=True, default=False, action=_WarnAliasAction,
                             help="Always use system packages when compatible.")
  doctor_system.add_argument("--no-system", dest="noSystem", nargs="?", const="*", default=None, metavar="PACKAGES",
                             help="Never use system packages for the provided, command separated, PACKAGES, even if compatible.")

  doctor_docker = doctor_parser.add_argument_group(title="Use a Docker container", description="""\
  If you're planning to build inside a Docker container, e.g. using bits
  build's --docker option, it may be useful to resolve dependencies inside that
  container as well, as which system packages are picked up may differ.
  """)
  _add_container_engine(doctor_docker)
  doctor_docker.add_argument("--docker", dest="docker", action="store_true",
                             help="Check for available system packages inside a Docker container.")
  doctor_docker.add_argument("--docker-image", dest="dockerImage", metavar="IMAGE", default=None,
                             help=("The Docker image to use. Implies --docker. By default, an image "
                                   "is chosen based on the current or selected architecture."))
  doctor_docker.add_argument("--docker-extra-args", metavar="ARGLIST", default="",
                             help=("Command-line arguments to pass to 'docker run'. "
                                   "Passed through verbatim -- separate multiple arguments "
                                   "with spaces, and make sure quoting is correct! Implies --docker."))

  doctor_remote = doctor_parser.add_argument_group(title="Re-use prebuilt tarballs", description="""\
  Reusing prebuilt tarballs saves compilation time, as common packages need not
  be rebuilt from scratch. rsync://, https://, b3:// and s3:// remote stores
  are recognised. Some of these require credentials: s3:// remotes require an
  ~/.s3cfg; b3:// remotes require AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY
  environment variables. Without --remote-store, the site configuration's
  store.read_by_arch / store.read (at CERN: ALICE's public alibuild-repo for its
  architectures, else lcgapp-bits-testing) or the community's system: remote_store
  is used.
  """)
  doctor_remote.add_argument("--no-remote-store", action="store_true",
                            help="Disable the use of the remote store, even if it is enabled by default.")
  doctor_remote.add_argument("--remote-store", dest="remote_store", metavar="STORE", default="", help="""\
  Where to find prebuilt tarballs to reuse. See above for available remote stores.
  End with ::rw if you want to upload (in that case, ::rw is stripped and --write-store
  is set to the same value). May be set to a default store on some
  architectures; use --no-remote-store to disable it in that case.
  """)
  doctor_remote.add_argument("--write-store", dest="write_store", metavar="STORE", default="",
                            help=("Where to upload newly built packages. Same syntax as --remote-store, "
                                  "except ::rw is not recognised."))
  doctor_remote.add_argument("--insecure", dest="insecure", action="store_true",
                            help="Don't validate TLS certificates when connecting to an https:// remote store.")
  _add_s3_connection_opts(doctor_remote)

  doctor_dirs = doctor_parser.add_argument_group(title="Customise bits directories")
  ctx.chdir(doctor_dirs,
            help=("Change to the specified directory before doing anything. "
                  "Alternatively, set BITS_CHDIR. Default '%(default)s'."))
  ctx.work_dir(doctor_dirs,
               help=("The toplevel directory under which builds should be done and build results "
                     "should be installed. Default '%(default)s'."))
  ctx.config_dir(doctor_dirs,
                 help="The directory containing build recipes. Default '%(default)s'.")
  ctx.search_path(doctor_dirs)

  # Mode flags — apply to --runner, --check-store, and future modes
  doctor_parser.add_argument(
      "--json", dest="json_output", action="store_true", default=False,
      help="Emit a machine-readable JSON report.  "
           "Applies to setup (no packages), --runner and --check-store modes.",
  )
  doctor_parser.add_argument(
      "--check-store", dest="checkStore", action="store_true", default=False,
      help=(
          "After resolving the dependency tree, probe the remote store to report "
          "which packages have a pre-built tarball and which will need compilation.  "
          "Requires --remote-store (or a default store for the architecture).  "
          "Makes one HTTP HEAD request per package.  "
          "For branch builds, re-run with 'bits status --check-store' "
          "for exact hashes."
      ),
  )

  doctor_runner = doctor_parser.add_argument_group(
      title="Runner environment validation (--runner mode)",
      description=(
          "When --runner is given, bits doctor validates the full build-runner "
          "environment — compiler, git, Docker daemon, podman/sandbox, QEMU binfmt "
          "handlers, CVMFS mounts, disk space, and remote-store reachability — "
          "instead of checking package system requirements.  "
          "The PACKAGE positional argument is optional in this mode."
      ),
  )
  doctor_runner.add_argument(
      "--runner", dest="runner", action="store_true", default=False,
      help="Validate the full build-runner environment.  "
           "May be combined with --json for machine-readable output.",
  )
  doctor_runner.add_argument(
      "--cvmfs-repos", dest="cvmfsRepos", metavar="PATH", action="append", default=[],
      help=("CVMFS repository path to check (e.g. /cvmfs/alice.cern.ch).  "
            "May be specified multiple times.  "
            "Can also be set as $BITS_CVMFS_REPOS (comma-separated)."),
  )
  doctor_runner.add_argument(
      "--min-disk", dest="minDisk", type=float, default=10.0, metavar="GIB",
      help="Minimum free disk space in GiB expected in --work-dir.  "
           "A lower value triggers a WARN, not a FAIL.  Default: %(default)s.",
  )
  doctor_runner.add_argument(
      "--prepub-url", dest="prepubUrl", default=None, metavar="URL",
      help=("When set, probe GET <URL>/api/v1/health to verify that the "
            "cvmfs-prepub service is reachable and healthy.  "
            "Required only for communities that use the cvmfs-prepub "
            "direct-upload path (--prepub-url on bits publish).  "
            "Example: https://prepub.example.org:8080"),
  )
  return doctor_parser


def _colour(status: str, text: str) -> str:
  if not sys.stdout.isatty():
    return text
  return _COLOUR.get(status, "") + text + _RESET


def _emit_check_store_text(checks: List[CheckResult], arch: str,
                            store_url: str) -> None:
  from bits.log import banner as _banner
  _banner("bits doctor --check-store  —  architecture: %s", arch)
  print("  Store: %s\n" % store_url)
  print("  %-36s %-6s  %s" % ("package", "status", "detail"))
  print("  " + "-" * 78)
  for name, status, detail in checks:
    first_line, *rest = detail.split("\n")
    label = _colour(status, "%-6s" % status)
    print("  %-36s %s  %s" % (name[:36], label, first_line))
    for extra in rest:
      if extra.strip():
        print("  %-36s         %s" % ("", extra))
  print()
  n_pass = sum(1 for _, s, _ in checks if s == PASS)
  n_fail = sum(1 for _, s, _ in checks if s == FAIL)
  n_skip = sum(1 for _, s, _ in checks if s == SKIP)
  n_shown = len(checks) - n_skip
  print("  %d of %d package(s) available in store; %d will build from source." % (
      n_pass, n_shown, n_fail))


def _emit_check_store_json(checks: List[CheckResult], arch: str,
                            store_url: str) -> None:
  report = {
      "mode":         "check-store",
      "architecture": arch,
      "store":        store_url,
      "packages": [
          {"package": name, "status": status, "detail": detail}
          for name, status, detail in checks
          if name != "(note)"
      ],
      "summary": {
          PASS: sum(1 for n, s, _ in checks if s == PASS and n != "(note)"),
          FAIL: sum(1 for n, s, _ in checks if s == FAIL and n != "(note)"),
          WARN: sum(1 for n, s, _ in checks if s == WARN and n != "(note)"),
          SKIP: sum(1 for n, s, _ in checks if s == SKIP and n != "(note)"),
      },
      "notes": [d for n, _, d in checks if n == "(note)"],
  }
  print(json.dumps(report, indent=2))


def _emit_runner_text(checks: List[CheckResult], arch: str,
                      title: str = "bits doctor --runner") -> None:
  from bits.log import banner as _banner
  _banner("%s  —  architecture: %s", title, arch)
  print()
  print("  %-32s %-6s  %s" % ("check", "status", "detail"))
  print("  " + "-" * 76)
  for name, status, detail in checks:
    first_line, *rest = detail.split("\n")
    label = _colour(status, "%-6s" % status)
    print("  %-32s %s  %s" % (name[:32], label, first_line))
    for extra in rest:
      if extra.strip():
        print("  %-32s         %s" % ("", extra))
  print()
  summary = {PASS: 0, FAIL: 0, WARN: 0, SKIP: 0}
  for _, st, _ in checks:
    summary[st] = summary.get(st, 0) + 1
  total = sum(summary.values())
  print("  Summary: %s PASS  %s FAIL  %s WARN  %s SKIP  (of %d total)" % (
      _colour(PASS, str(summary[PASS])),
      _colour(FAIL, str(summary[FAIL])),
      _colour(WARN, str(summary[WARN])),
      _colour(SKIP, str(summary[SKIP])),
      total,
  ))


def _emit_runner_json(checks: List[CheckResult], arch: str, exit_code: int,
                      mode: str = "runner") -> None:
  report = {
      "mode":         mode,
      "architecture": arch,
      "checks": [
          {"name": name, "status": status, "detail": detail}
          for name, status, detail in checks
      ],
      "summary": {
          PASS: sum(1 for _, s, _ in checks if s == PASS),
          FAIL: sum(1 for _, s, _ in checks if s == FAIL),
          WARN: sum(1 for _, s, _ in checks if s == WARN),
          SKIP: sum(1 for _, s, _ in checks if s == SKIP),
      },
      "exit_code": exit_code,
  }
  print(json.dumps(report, indent=2))


def _load_providers(args, defaults_reader, cli_disable, overrides, taps, defaults_meta):
  """The provider repositories and the defaults they hold, loaded with the build's
  own loader: in a stack such as stacks.bits the packages' recipes are in one
  (lcg.bits). Returns (overrides, taps, defaults_meta)."""
  from bits.build.run import providers_and_defaults   # heavy: only the recipe checks need it
  if not getattr(args, "referenceSources", None):     # doctor has no --reference-sources
    args.referenceSources = os.path.join(args.workDir, "MIRROR")
  try:
    overrides, taps, defaults_meta, _, _ = providers_and_defaults(
      args, list(args.packages), abspath(args.workDir), defaults_reader, cli_disable,
      overrides, taps, defaults_meta, parse=parse_defaults)
  except OSError as exc:   # e.g. a work directory that cannot be written
    warning("Cannot load the provider repositories (%s): reading the recipes of %s only.",
            exc, args.configDir)
  return overrides, taps, defaults_meta


def bits_doctor(args, parser):
  """`bits doctor`. Raises BitsError when a check failed; for recipes its exit
  code is 1 (system packages, the work directory), 2 (defaults do not fit) or 3 (no
  valid defaults)."""
    # ── --runner mode: full environment checklist ────────────────────────────
  if getattr(args, "runner", False):
    arch = getattr(args, "architecture", "")
    checks = _run_runner_checks(args)
    n_fail = sum(1 for _, s, _ in checks if s == FAIL)
    exit_code = 1 if n_fail else 0
    if getattr(args, "json_output", False):
      _emit_runner_json(checks, arch, exit_code)
    else:
      _emit_runner_text(checks, arch)
    if exit_code:
      raise BitsError("doctor: %d check(s) failed" % n_fail)
    return

  # ── No packages: check that this machine is set up to run bits ───────────
  if not args.packages and not getattr(args, "checkStore", False):
    from bits.commands.doctor.setup import run_setup_checks
    arch = getattr(args, "architecture", "")
    checks = run_setup_checks(args)
    n_fail = sum(1 for _, s, _ in checks if s == FAIL)
    exit_code = 1 if n_fail else 0
    if getattr(args, "json_output", False):
      _emit_runner_json(checks, arch, exit_code, mode="setup")
    else:
      _emit_runner_text(checks, arch, title="bits doctor (setup)")
    if exit_code:
      raise BitsError("doctor: %d check(s) failed" % n_fail)
    return

  # ── Standard recipe-check mode ───────────────────────────────────────────
  if not exists(args.configDir):
    parser.error("Wrong path to alidist specified: %s" % args.configDir)

  prune_paths(abspath(args.workDir))

  if exists(expanduser("~/.rootlogon.C")):
    warning("You have a ~/.rootlogon.C — this might interfere with your "
            "environment in hidden ways.\nPlease review it and make sure "
            "you are not force-loading any library.")

  # ── Prerequisite URL: a community can customise it via $BITS_PREREQUISITES_URL.
  _prereq_url  = os.environ.get("BITS_PREREQUISITES_URL") or \
                 "https://alice-doc.github.io/alice-analysis-tutorial/building/"
  _prereq_hint = "Please consult the prerequisites guide:\n  %s" % _prereq_url

  _config_dir_abs = os.path.abspath(args.configDir)
  _docker_volumes = ["%s:/alidist.bits:ro" % _config_dir_abs] if args.docker else []
  extra_env = {"BITS_CONFIG_DIR": "/alidist.bits" if args.docker else _config_dir_abs}
  extra_env.update(dict([e.partition("=")[::2] for e in args.environment]))

  exitcode = 0

  work_dir_status, work_dir_detail = _check_work_dir(args.workDir)
  if work_dir_status == FAIL:
    error("Work directory: %s.", work_dir_detail)
    exitcode = 1
  elif work_dir_status == WARN:
    warning("Work directory: %s.", work_dir_detail)

  # ── Single DockerRunner keeps the container alive for all checks ─────────
  with DockerRunner(args.dockerImage, args.docker_extra_args,
                    extra_env=extra_env, extra_volumes=_docker_volumes) as getstatusoutput_docker:

      # Compiler check (inside the runner so Docker-based checks work too)
    err_cxx, out_cxx = getstatusoutput_docker("type c++")
    if err_cxx:
      exitcode = 1
      warning("Unable to find system compiler.\n%s\n%s", out_cxx, _prereq_hint)

    # git check (always on the host)
    err_git, out_git = getstatusoutput("type git")
    if err_git:
      exitcode = 1
      error("Unable to find git.\n%s\n%s", out_git, _prereq_hint)

    # Homebrew shim (macOS)
    homebrew_replacement = ""
    err_brew, _ = getstatusoutput("which brew")
    if err_brew:
      homebrew_replacement = "brew() { true; }; "

    logger.setLevel(logging.BANNER)
    if args.debug:
      logger.setLevel(logging.DEBUG)

    system_info()

    specs = {}
    defaults_reader = lambda: read_defaults_with_variables(
      args.configDir, args.defaults, parser.error, args.architecture, getattr(args, "flavours", None))
    cli_disable = list(args.disable)   # parse_defaults adds those of the defaults
    (err_def, overrides, taps, _defaults_meta) = parse_defaults(args.disable, defaults_reader, info)
    if err_def:
      raise BitsError(str(err_def))

    overrides, taps, _defaults_meta = _load_providers(
      args, defaults_reader, cli_disable, overrides, taps, _defaults_meta)

    packages = []
    for p in args.packages:
      searched = [check_for_filename(taps, p.lower(), d) for d in get_config_paths(args.configDir)]
      if not any(exists(f) for f in searched):
        error("Cannot find recipe %s for package %s.", searched[0], p)
        exitcode = 1
        continue
      packages.append(p)

    def perform_validate_defaults(spec):
      (ok, msg, valid) = validate_defaults(spec, args.defaults)
      if not ok:
        error("%s", msg)
      return (ok, msg, valid)

    from_system, own, failed, valid_defaults = \
        get_package_list(packages                = packages,
                       specs                   = specs,
                       config_dir               = args.configDir,
                       prefer_system            = args.preferSystem,
                       no_system                = args.noSystem,
                       architecture            = args.architecture,
                       disable                 = args.disable,
                       defaults                = args.defaults,
                       perform_prefer_check      = lambda pkg, cmd: check_prefer_system(pkg, cmd, homebrew_replacement, getstatusoutput_docker),
                       perform_requirement_check = lambda pkg, cmd: check_requirements(pkg, cmd, homebrew_replacement, getstatusoutput_docker),
                       perform_validate_defaults = perform_validate_defaults,
                       overrides               = overrides,
                       taps                    = taps,
                       log                     = info,
                       defaults_meta           = _defaults_meta)

  always_built = {x for x in specs} - from_system - own - failed

  # ── --check-store mode: probe remote store for each package bits would build ─
  if getattr(args, "checkStore", False):
    store_url = (getattr(args, "remote_store", "") or "").rstrip("/")
    store_checks = _run_check_store_checks(args, specs, own, always_built)
    if getattr(args, "json_output", False):
      _emit_check_store_json(store_checks, args.architecture, store_url)
    else:
      _emit_check_store_text(store_checks, args.architecture, store_url)
    return

  # ── Standard recipe-check output ────────────────────────────────────────────
  if always_built:
    banner("The following packages will be built by bits because\n"
           " usage of a system version of it is not allowed or supported, by policy:\n\n- %s",
           " \n- ".join(sorted(always_built)))
  if from_system:
    banner("The following packages will be picked up from the system:\n\n- %s\n\n"
           "If this is not what you want, you have to uninstall / unload them.",
           "\n- ".join(sorted(from_system)))
  if own:
    banner("The following packages will be built by bits because they couldn't be picked up from the system:\n\n"
           "- %s\n\n"
           "This is not a real issue, but it might take longer the first time you invoke bits.\n"
           "Look at the error messages above to get hints on what packages you need to install separately.",
           "\n- ".join(sorted(own)))
  if failed:
    banner("The following packages are system dependencies and could not be found:\n\n- %s\n\n"
           "Look at the error messages above to get hints on what packages you need to install separately.",
           "\n- ".join(sorted(failed)))
    exitcode = 1
  _bad_defaults, _missing_flavor = incompatible_flavor_defaults(valid_defaults, args.defaults, _defaults_meta)
  if _bad_defaults or _missing_flavor:
    banner("The list of packages cannot be built with the defaults you have specified.\n"
           "List of valid defaults:\n\n- %s\n\n"
           "Use the `--defaults' switch to specify one of them.",
           "\n- ".join(valid_defaults))
    exitcode = 2
  if valid_defaults is None:
    banner("No valid defaults combination was found for the given list of packages, check your recipes!")
    exitcode = 3
  if exitcode:
    raise BitsError("There were errors: build cannot be performed if they are not resolved. "
                    "Check the messages above.", exit_code=exitcode)
