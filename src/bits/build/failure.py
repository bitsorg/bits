# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""What bits says when a package fails to build: the excerpt of the log, the
summary file in the build directory and the report on the terminal."""

import os
import re
import socket
import sys
from os.path import abspath, join
from shlex import quote

from bits import __version__, cdash
from bits.arch import detect_host_arch, effective_arch
from bits.cmd import getstatusoutput
from bits.log import die_on_error, info, warning
from bits.utilities import _devel_suffix, _pkg_install_path, build_work_dir


# High-signal patterns that usually pinpoint the proximate cause of a build
# failure. Used to surface a short excerpt in the failure message so users do
# not have to open and grep the full (often huge) log by hand.
_ERROR_PATTERNS = re.compile(
    r"(?i)("
    r"error:|"                        # gcc/clang "error:" and "CMake Error:"
    r"fatal error:|"                  # missing headers etc.
    r"configure: error:|"             # autotools
    r"CMake Error|"                   # cmake (non-colon form)
    r"undefined reference|"           # link errors
    r"collect2: error|"               # linker driver
    r"ld: (error|cannot|symbol)|"     # linker (avoid matching e.g. "build:")
    r"No such file or directory|"
    r"command not found|"
    r"Permission denied|"
    r"Traceback \(most recent call last\)|"
    r"ModuleNotFoundError|ImportError:|"
    r"\*\*\* \[.*\] Error [0-9]|"      # make: *** [target] Error N
    r"make(\[[0-9]+\])?: \*\*\*|"      # make: *** / make[1]: ***
    r"recipe for target|"
    r"Could NOT find|"                # cmake find_package failure reason
    r"missing: |"                     # cmake "(missing: VAR ...)" detail
    r"Configuring incomplete|"        # cmake configure summary
    r"^(?-i:FAILED): |"               # ninja: the target that failed
    r"error\[E[0-9]+\]|"              # rustc
    r"Segmentation fault|"
    r"No space left on device|"
    r"Assertion .* failed|"           # C assert()
    r"^-- \w+ hash of$|"              # cmake: a download's checksum, then its path,
    r"does not match expected value"  # and the expected and actual values
    r")"
)

# The lines that start a CMake message whose indented lines are kept with them.
_MESSAGE_START = re.compile(r"CMake Error|^-- \w+ hash of$|does not match expected value")


LOG_TAIL_BYTES = 16 << 20   # what a failure's report reads of a build log, at most
CMAKE_MESSAGE_LINES = 5     # lines of a CMake Error's message kept in the excerpt, at most


def _log_tail(log_path, max_bytes=None):
  """The last lines of *log_path* (with their newlines), from its last *max_bytes*
  (LOG_TAIL_BYTES) at most: a log can be gigabytes. OSError when it cannot be read."""
  max_bytes = max_bytes or LOG_TAIL_BYTES
  with open(log_path, "rb") as f:
    size = f.seek(0, os.SEEK_END)
    f.seek(max(0, size - max_bytes - 1))   # and the byte before the cut
    data = f.read()
  if size > max_bytes:   # drop the first line, unless the cut fell at its start
    data = data[1:] if data[:1] == b"\n" else data.partition(b"\n")[2]
  text = data.decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")
  return [ln for ln in re.split(r"(?<=\n)", text) if ln]


def _extract_error_excerpt(log_path, max_match=15, tail=12, scan_limit=20000):
  """Return a short, high-signal excerpt from a build log to speed up triage.

  Collects the last `max_match` lines matching known error patterns (scanning
  only the final `scan_limit` lines, since the proximate cause is near the end),
  each `CMake Error` with the first indented lines of its message, plus the final
  `tail` lines (the actual failure point). Best-effort only: returns "" if the
  log is missing/empty/unreadable and never raises.
  """
  try:
    lines = _log_tail(log_path)
  except OSError:
    return ""
  if not lines:
    return ""
  window = lines[-scan_limit:]
  matched = {}                     # each line once, where it last appears: retries repeat them
  message_left = 0
  for ln in window:
    s = ln.rstrip("\n")
    message_line = message_left > 0 and s[:1] in (" ", "\t") and bool(s.strip())
    if _ERROR_PATTERNS.search(ln) or message_line:
      matched.pop(s, None)
      matched[s] = None
    message_left = message_left - 1 if message_line else (CMAKE_MESSAGE_LINES if _MESSAGE_START.search(s) else 0)
  matched = list(matched)[-max_match:]
  tail_lines = [ln.rstrip("\n") for ln in lines[-tail:]]
  out = []
  if matched:
    out.append("  Matched error lines (last %d):" % len(matched))
    out.extend("    " + m for m in matched)
  if tail_lines:
    out.append("  Last %d lines of log:" % len(tail_lines))
    out.extend("    " + t for t in tail_lines)
  return "\n".join(out)


def _after_recipe(output, log_path, limit=8):
  """The error lines bits' build script printed after the recipe's log ended:
  the failure when the recipe itself succeeded (a missing rsync)."""
  try:
    last = [ln.rstrip("\n") for ln in _log_tail(log_path) if ln.strip()][-1:]
  except OSError:
    return []                              # no recipe log to start after
  output = list(output)
  start = max((i + 1 for i, ln in enumerate(output) if [ln] == last), default=None)
  if start is None:
    return []
  return _script_failure(output[start:], limit)


def _script_failure(lines, limit=8):
  """The error lines among the build script's output *lines*, else the step
  bits was in and the last lines it printed there."""
  errs = [ln for ln in lines if not ln.startswith("+")
          and (_ERROR_PATTERNS.search(ln) or re.search(r": line \d+: ", ln))]
  if errs:
    return errs[-limit:]
  stage = next((ln[len("bits:stage:"):] for ln in reversed(lines) if ln.startswith("bits:stage:")), "")
  plain = [ln for ln in lines if ln.strip() and not ln.startswith(("+", "bits:stage:"))][-limit:]
  return (["(in bits' %s step)" % stage] if stage and plain else []) + plain


def write_failure_summary(work_dir, scheduler, arch):
  """Write a concise per-run failure summary for a --builders build.

  Logs are written under ``<work_dir>/LOGS/<arch>/`` so that concurrent builds
  of *different* platforms sharing one work area do not clobber each other.

  The full per-package error messages collected by the scheduler are verbose
  (log paths, environment, next-steps, ...), so a whole-stack failure produces
  an unreadable wall of text.  This distils, into
  ``<work_dir>/LOGS/<arch>/build-summary.log``:
    * each package that *directly* failed to build, with its log path and the
      proximate error excerpt (the matched error lines);
    * the count of packages skipped only because a dependency failed.
  Also writes the full, verbose per-action errors to
  ``<work_dir>/LOGS/<arch>/build-errors-full.log`` so there is a single combined log to
  consult (the concise summary points at the individual per-package logs).

  Returns ``(summary_path, full_path)`` (either element may be None), or
  ``(None, None)`` if there were no failures.
  """
  fails = getattr(scheduler, "buildFailures", None) or []
  errors = getattr(scheduler, "errors", {}) or {}
  direct_names = {f["package"].split("@", 1)[0] for f in fails}
  cascaded = []
  for action, msg in errors.items():
    if "could not complete" in str(msg):
      pkg = str(action).split(":", 1)[-1]
      if pkg not in direct_names:
        cascaded.append(pkg)
  if not fails and not cascaded:
    return (None, None)
  _ansi = re.compile(r"\033\[[0-9;]*m")

  # Per-architecture log directory: one shared work area may be used to build
  # different effective platforms, and these run-level logs are not otherwise
  # arch-scoped, so write them under LOGS/<arch>/ to avoid cross-platform
  # clobbering. Fall back to the work-dir root if the directory can't be made.
  log_dir = os.path.join(abspath(work_dir), "LOGS", arch or "")
  try:
    os.makedirs(log_dir, exist_ok=True)
  except OSError as exc:
    warning("Could not create log dir %s (%s); writing logs to %s instead",
            log_dir, exc, work_dir)
    log_dir = abspath(work_dir)
  full_path = os.path.join(log_dir, "build-errors-full.log")
  try:
    with open(full_path, "w") as fh:
      for action, msg in errors.items():
        fh.write("* %s\n%s\n\n" % (action, _ansi.sub("", str(msg))))
  except OSError as exc:
    warning("Could not write full error log %s: %s", full_path, exc)
    full_path = None
  path = os.path.join(log_dir, "build-summary.log")
  try:
    with open(path, "w") as fh:
      fh.write("BUILD FAILURE SUMMARY\n=====================\n\n")
      fh.write("%d package(s) failed to build; %d skipped because a dependency failed.\n\n"
               % (len(fails), len(cascaded)))
      if fails:
        fh.write("Failed to build:\n")
        for f in sorted(fails, key=lambda x: x["package"].lower()):
          fh.write("  - %s\n" % f["package"])
        fh.write("\n")
      for f in sorted(fails, key=lambda x: x["package"].lower()):
        fh.write("-" * 72 + "\n")
        fh.write("FAILED: %s\n" % f["package"])
        fh.write("  log: %s\n" % f.get("log", "?"))
        if f.get("install_root"):
          fh.write("  install root: %s\n" % f["install_root"])
        if f.get("excerpt"):
          fh.write("\n")
          for line in f["excerpt"].splitlines():
            fh.write("  " + line + "\n")
        fh.write("\n")
      if cascaded:
        fh.write("-" * 72 + "\n")
        fh.write("Skipped (a dependency failed to build), %d package(s):\n  %s\n"
                 % (len(cascaded), ", ".join(sorted(cascaded))))
  except OSError as exc:
    warning("Could not write failure summary %s: %s", path, exc)
    return (None, full_path)
  return (path, full_path)


def report_failure_summary(work_dir, scheduler, arch):
  """Write failure reports and print the log paths for each failed package."""
  summary_path, full_path = write_failure_summary(work_dir, scheduler, arch)
  fails = getattr(scheduler, "buildFailures", None) or []
  if not (summary_path or full_path or fails):
    return
  info("=" * 70)
  info("Build finished with errors. Where to look:")
  if summary_path:
    info("  Summary (start here):   %s", summary_path)
  if full_path:
    info("  Full error log:         %s", full_path)
  if fails:
    info("  Failed package build logs:")
    for failure in sorted(fails, key=lambda x: x["package"].lower()):
      info("    %s: %s", failure["package"], failure["log"])
  info("=" * 70)


def failure_os_lines(args, detected_arch):
  """The OS lines of a failure report: a --docker build names host and container."""
  image = getattr(args, "docker", False) and getattr(args, "dockerImage", None)
  if image:
    return ["Host OS: %s" % detected_arch, "Container: %s" % image]
  return ["OS: %s" % detected_arch]


def report_build_failure(scheduler, spec, specs, args, build_command, err, output, recipe_ran):
  """The message of a failed build, with its log, directories and an excerpt: returned
  (and noted for the end-of-run summary) with --builders > 1, else the run stops."""
  # We do not use the override for devel packages, because we
  # want to avoid having to rebuild things when the /tmp gets cleaned.
  build_workdir = build_work_dir(spec, args)

  # Determine paths
  dev_suffix = _devel_suffix(spec, args)
  log_path = abspath(join(build_workdir, "BUILD", f"{spec['package']}-latest{dev_suffix}", "log"))
  log_is_current = recipe_ran
  build_dir = f"{build_workdir}/BUILD/{spec['package']}-latest{dev_suffix}/{spec['package']}"

  # Staging install prefix ($INSTALLROOT in the recipe): where the package's
  # files are installed before being tarred. Useful for inspecting a partial
  # install after a failure.
  try:
    install_root = _pkg_install_path(
      join(build_workdir, "INSTALLROOT", spec["hash"]),
      effective_arch(spec, args.architecture), spec)
  except Exception:  # pylint: disable=broad-except
    # The path only helps the report, which stands without it.
    install_root = None

  # Relative paths for the build and install directories when they are under the
  # working directory; else, and always for the log, absolute (../../home/... helps no one).
  def _rel(p):
    try:
      r = os.path.relpath(p, os.getcwd())
    except (ValueError, OSError):
      return p
    return p if r == ".." or r.startswith(".." + os.sep) else r
  build_dir = _rel(build_dir)
  if install_root:
    install_root = _rel(install_root)

  # Color codes for error message (if TTY)
  bold = "\033[1m" if sys.stderr.isatty() else ""
  red = "\033[31m" if sys.stderr.isatty() else ""
  reset = "\033[0m" if sys.stderr.isatty() else ""

  # Build the error message
  devel_note = " (development package)" if spec["is_devel_pkg"] else ""
  build_err_msg = f"{red}{bold}BUILD FAILED:{reset} {spec['package']}@{spec['version']}{devel_note}\n"
  build_err_msg += "=" * 70 + "\n\n"

  build_err_msg += f"{bold}Build Host:{reset}\n"
  build_err_msg += f"  {socket.gethostname()} (the paths below are on it)\n\n"

  build_err_msg += f"{bold}Log File:{reset}\n"
  build_err_msg += (f"  {log_path}\n\n" if log_is_current
                  else "  none: the build stopped before its recipe started\n\n")

  build_err_msg += f"{bold}Build Directory:{reset}\n"
  build_err_msg += f"  {build_dir}\n"

  if install_root:
    build_err_msg += f"{bold}Install Root:{reset}\n"
    build_err_msg += f"  {install_root}\n"

  # Surface the proximate error so the user does not have to open the full log.
  excerpt = ""
  if err and not log_is_current:
    before = _script_failure(output)
    excerpt = "\n".join(before)
    if before:
      build_err_msg += f"\n{bold}Before the recipe, bits' build script printed:{reset}\n"
      build_err_msg += "".join("    %s\n" % ln for ln in before)
  elif err:
    excerpt = _extract_error_excerpt(log_path) or ""
    if excerpt:
      build_err_msg += f"\n{bold}Error excerpt:{reset}\n"
      build_err_msg += excerpt + "\n"
    after = _after_recipe(output, log_path)
    if after:
      build_err_msg += f"\n{bold}After the recipe, bits' build script printed:{reset}\n"
      build_err_msg += "".join("    %s\n" % ln for ln in after)
  if err:
    from bits.build.sandbox import failure_hint
    hint = failure_hint(build_command)
    if hint:
      build_err_msg += f"\n{bold}Sandbox:{reset}\n  {hint}\n"

  updatable_pkgs = [dep for dep in spec["requires"] if specs[dep]["is_devel_pkg"]]
  if spec["is_devel_pkg"]:
    updatable_pkgs.append(spec["package"])

  # Gather build info for the error message
  try:
    detected_arch = detect_host_arch()

    # Only show safe arguments (no tokens/secrets) in CLI-usable format
    safe_args = {
      "pkgname", "defaults", "architecture", "forceUnknownArch",
      "develPrefix", "jobs", "noSystem", "noDevel", "forceTracked", "plugin",
      "disable", "annotate", "onlyDeps", "docker"
    }

    cli_args = []
    for k, v in vars(args).items():
      if not v or k not in safe_args:
        continue

      # Format based on type for CLI usage
      if isinstance(v, bool):
        if v:  # Only show if True
          cli_args.append(f"--{k}")
      elif isinstance(v, list):
        if v:  # Only show non-empty lists
          # For lists, use multiple --flag=val entries; deduplicate while
          # preserving first-seen order (duplicates can arise from the
          # prefer_system / system_requirement resolution loop).
          seen = set()
          for item in v:
            if item not in seen:
              seen.add(item)
              cli_args.append(f"--{k}={quote(str(item))}")
      else:
        # Quote if needed
        cli_args.append(f"--{k}={quote(str(v))}")

    args_str = " ".join(cli_args)

    build_err_msg += f"\n{bold}Environment:{reset}\n"
    build_err_msg += "".join(f"  {line}\n" for line in failure_os_lines(args, detected_arch))
    build_err_msg += f"  bits: {__version__ or 'unknown'} (bits@{os.environ['BITS_DIST_HASH'][:10]})\n"

    if detected_arch.startswith("osx"):
      xcode_info = getstatusoutput("xcodebuild -version")[1]

      # Combine XCode version lines into one
      xcode_lines = xcode_info.strip().split('\n')
      if len(xcode_lines) >= 2:
        xcode_str = f"{xcode_lines[0]} ({xcode_lines[1]})"
      else:
        xcode_str = xcode_lines[0] if xcode_lines else "Unknown"
      build_err_msg += f"  XCode: {xcode_str}\n"

    build_err_msg += f"  Arguments: {args_str}\n"

  except Exception as exc:
    warning("Failed to gather build info", exc_info=exc)

  # Add note about development packages if applicable
  if updatable_pkgs:
    build_err_msg += f"\n{bold}Development Packages:{reset}\n"
    build_err_msg += "  Development sources are not updated automatically.\n"
    build_err_msg += "  This may be due to outdated sources. To update:\n"
    build_err_msg += "".join(f"\n    ( cd {dp} && git pull --rebase )" for dp in updatable_pkgs)
    build_err_msg += "\n"

  # Add Next Steps section
  build_err_msg += f"\n{bold}Next Steps:{reset}\n"
  if log_is_current:
    build_err_msg += f"  • View error log:          cat {log_path}\n"
  if not args.debug:
    build_err_msg += f"  • Rebuild with debug:      bits build {spec['package']} --debug\n"
  build_err_msg += f"  • Please upload the full log to CERNBox/Dropbox if you intend to request support.\n"

  if getattr(args, "manifest", None) is not None:
    args.manifest.fail("%s@%s" % (spec["package"], spec["version"]), "its build script failed")
  cdash.note_failure(spec["package"], spec["version"], log_path if log_is_current else None, excerpt,
                     spec.get("_started_at"), spec.get("_jobs"))
  if args.builders > 1:
    # Record a concise entry for the end-of-run failure summary (write_failure_summary).
    fails = getattr(scheduler, "buildFailures", None)
    if fails is not None:
      try:
        with scheduler.buildFailuresLock:
          fails.append({"package": "%s@%s" % (spec["package"], spec["version"]),
                        "log": log_path if log_is_current else "none (stopped before the recipe)",
                        "install_root": install_root,
                        "excerpt": excerpt})
      except Exception:  # pylint: disable=broad-except
        pass
    return build_err_msg.strip()
  die_on_error(err, build_err_msg.strip())
