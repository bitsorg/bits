# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

import argparse
from bits.utilities import normalise_multiple_options
from bits.recipes.defaults import read_defaults
from bits.arch import (detect_host_arch, arch_distro_token, arch_machine_token,
                               detect_arch_components,
                               apply_arch_template, qualified_arch)
from bits.build.workarea import cleanup_git_log
from bits import site
from bits.commands.shared_options import BUILDERS_AUTO, _WarnAliasAction

import re
import os
import platform
import shlex

import subprocess as commands
from os.path import abspath, dirname, basename
import sys
import json
import os as _os

# Default workdir: the environment, else the site configuration (paths.work_dir).
DEFAULT_WORK_DIR = (os.environ.get("BITS_WORK_DIR") or os.environ.get("ALICE_WORK_DIR")
                    or site.get("paths.work_dir") or "sw")


def _host_online_cpus():
  """Return the kernel's online-CPU range string for use with --cpuset-cpus.

  Reads /sys/devices/system/cpu/online (e.g. "0-7" or "0-3,5-7"), which
  reflects the actual hardware CPU set regardless of any cgroup CPU quota
  that may be in effect for the calling process.  Falls back to
  ``os.cpu_count()`` on platforms where sysfs is unavailable (macOS, WSL1).

  This value is injected as ``--cpuset-cpus`` into every Docker build
  container so that ``make -j`` and similar tools always see the
  full host core count rather than a potentially narrower cgroup quota
  inherited from the GitLab runner process.

  Callers can suppress the automatic injection by including their own
  ``--cpuset-cpus`` flag in ``--docker-extra-args``.
  """
  try:
    with open("/sys/devices/system/cpu/online") as f:
      return f.read().strip()
  except OSError:
    return "0-%d" % ((os.cpu_count() or 1) - 1)


def _is_rootless_podman():
  """True when the container engine is podman (or `docker` is podman-docker), run
  by a non-root user."""
  from bits.container_engine import engine
  if platform.system() != "Linux" or os.geteuid() == 0:
    return False
  if engine() == "podman":
    return True
  try:
    out = commands.run(["docker", "--version"], capture_output=True,
                       text=True, timeout=30).stdout
  except Exception:  # pylint: disable=broad-except
    # docker cannot be asked for its version, so it is not taken for podman.
    return False
  return isinstance(out, str) and "podman" in out.lower()


def _rootless_podman_controllers():
  """cgroup controllers a rootless podman container may use.

  Rootless podman can only apply limits for the controllers systemd delegates
  to the user (EL9 default: cpu memory pids, no cpuset); an undelegated one makes
  crun refuse to start. Returns that set, or None if unknown (nothing filtered).
  """
  uid = os.getuid()
  try:
    with open("/sys/fs/cgroup/user.slice/user-%d.slice/user@%d.service/"
              "cgroup.controllers" % (uid, uid)) as f:
      return set(f.read().split())
  except OSError:
    # cgroup v2 but no systemd user manager (su, ssh without lingering): podman
    # falls back to cgroupfs and rejects every limit. cgroup v1: it ignores them.
    return set() if os.path.exists("/sys/fs/cgroup/cgroup.controllers") else None


def _docker_memory_args():
  """Return the ``--memory``/``--memory-swap`` flags for the build container.

  Hard memory cap so that no single build can OOM the HOST: the kernel then
  OOM-kills inside the container's cgroup only, and host services (runner,
  sshd, monitoring) survive. The cap is host total minus a reserve of
  max(4 GiB, 10%). ``--memory-swap`` is set to the same value so a capped
  build cannot thrash host swap instead. Inside the container,
  available_memory_mib() reads the cgroup limit, so $JOBS self-throttles to
  fit rather than hitting the cap (see build/scheduling/memory.py).

  Returns [] (no cap) when: not Linux (docker on macOS runs in a VM that
  already bounds memory), BITS_DOCKER_MEMORY=off/0/false/no, the host total
  cannot be read, or the host is smaller than the reserve.
  BITS_DOCKER_MEMORY=<size> (docker syntax, e.g. 48g) overrides the computed
  cap. Callers skip the injection entirely when the user already passed any
  ``--memory*`` in --docker-extra-args.
  """
  if platform.system() != "Linux":
    return []
  bdm = os.environ.get("BITS_DOCKER_MEMORY", "").strip()
  if bdm.lower() in ("off", "0", "false", "no"):
    return []
  mem_flag = bdm
  if not mem_flag:
    try:
      with open("/proc/meminfo") as fh:
        total_kib = next((int(l.split()[1]) for l in fh
                          if l.startswith("MemTotal:")), 0)
      total_mib = total_kib // 1024
      reserve = max(4096, total_mib // 10)
      if total_mib > reserve:
        mem_flag = "%dm" % (total_mib - reserve)
    except Exception:  # pylint: disable=broad-except
      pass  # detection failed → no cap (previous behaviour)
  if not mem_flag:
    return []
  return ["--memory=" + mem_flag, "--memory-swap=" + mem_flag]

# cd to this directory before start
DEFAULT_CHDIR = os.environ.get("BITS_CHDIR") or "."

# Store of the store-operating actions (certify, compliance, gc, store-stats,
# publish): --remote-store > $BITS_S3_STORE > the site's store.operations.
DEFAULT_S3_STORE = os.environ.get("BITS_S3_STORE") or site.get("store.operations") or ""


def _parse_provider_policy(value: str) -> dict:
  """Parse a ``provider_policy`` string into a ``{provider_name: position}`` dict.

  The format is a comma-separated list of ``name:position`` pairs where
  *position* is either ``"prepend"`` or ``"append"``::

      bits-providers:prepend, myorg-recipes:append

  Provider names are lower-cased for consistent lookup.  Malformed entries
  and unrecognised position values are skipped with a warning printed to
  stderr.  Returns an empty dict for an empty or missing *value*.

  This is the sole parsing point for the ``--provider-policy`` CLI flag so
  that all inputs share identical validation logic.
  """
  from bits.log import warning as log_warning
  result = {}
  if not value:
    return result
  for token in value.split(","):
    token = token.strip()
    if not token:
      continue
    name, sep, pos = token.partition(":")
    name = name.strip().lower()
    pos  = pos.strip().lower()
    if not name or not sep:
      log_warning(
        "provider_policy: ignoring malformed entry %r — expected name:position",
        token,
      )
      continue
    if pos not in ("prepend", "append"):
      log_warning(
        "provider_policy: ignoring entry %r — position must be 'prepend' or 'append'",
        token,
      )
      continue
    result[name] = pos
  return result


# Deprecated command aliases: old name -> replacement tokens. Single source of
# truth, so retiring one is deleting a row (aliases never appear in --help). Each
# prints a one-line deprecation warning and forwards to the new name.
DEPRECATED_ALIASES = {
    "cleanup": ["prune"],
}


# Commands that are another's with options: name -> its tokens (listed in --help).
SHORTHANDS = {
    "test": ["build", "--retest"],
}


def _apply_shorthands(rest):
  """Rewrite a leading shorthand subcommand in *rest* to its tokens (as aliases are)."""
  for i, tok in enumerate(rest):
    if tok in SHORTHANDS:
      return rest[:i] + SHORTHANDS[tok] + rest[i + 1:]
    if not tok.startswith("-"):
      break
  return rest


def _apply_deprecated_aliases(rest):
  """Rewrite a leading deprecated subcommand alias in *rest* to its replacement
  tokens, warning once. Only the subcommand slot (the first non-flag token) is
  considered, so an option value that happens to equal an old name is left alone."""
  for i, tok in enumerate(rest):
    if tok in DEPRECATED_ALIASES:
      new = DEPRECATED_ALIASES[tok]
      from bits.log import warning
      warning("'bits %s' is deprecated; use 'bits %s'", tok, " ".join(new))
      return rest[:i] + new + rest[i + 1:]
    if not tok.startswith("-"):
      break   # first non-flag token is the subcommand; not an alias
  return rest


class _ArgCtx:
  """Shared argument adders for the per-command registrars.

  Bundles the one value (detectedArch) the adders need beyond the module-level
  constants, so every command gets the same flag string, dest, metavar and
  default by construction (no per-action drift). Help stays per-action (passed
  in). config-dir also takes a per-action default because `bits init` places
  recipes under DEVELPREFIX, not BITS_REPO_DIR.
  """
  def __init__(self, detected_arch):
    self.detectedArch = detected_arch

  def architecture(self, p, help):
    p.add_argument("-a", "--architecture", dest="architecture", metavar="ARCH",
                   default=self.detectedArch, help=help)

  def work_dir(self, p, help):
    p.add_argument("-w", "--work-dir", dest="workDir", metavar="WORKDIR",
                   default=DEFAULT_WORK_DIR, help=help)

  def config_dir(self, p, help, default=None):
    p.add_argument("-c", "--config-dir", "--config", dest="configDir",
                   metavar="CONFIGDIR",
                   default=os.environ.get("BITS_REPO_DIR", ".") if default is None else default,
                   help=help)

  def chdir(self, p, help):
    p.add_argument("-C", "--chdir", dest="chdir", metavar="DIR",
                   default=DEFAULT_CHDIR, help=help)

  def arch_defaults(self, p):
    p.add_argument("--defaults", dest="archDefaults", metavar="DEFAULTS", default=None,
                   help=("With a platform as -a (e.g. x86_64-el9), the defaults it was built "
                         "with (e.g. gcc14::opt): the work dir's tree for them."))

  def defaults(self, p, help):
    p.add_argument("--defaults", dest="defaults", metavar="DEFAULT", default="release",
                   help=help)

  def search_path(self, p, help=("Comma-separated recipe sub-repos to search besides "
                                 "CONFIGDIR (relative NAME -> <config-dir>/NAME.bits, "
                                 "absolute used as-is). Seeds BITS_PATH; an explicit "
                                 "$BITS_PATH wins.")):
    p.add_argument("--search-path", dest="searchPath", metavar="NAMES", default=None,
                   help=help)

  def remote_store(self, p, dest, help, default=DEFAULT_S3_STORE):
    # Canonical --remote-store with --store kept as a deprecated alias (warns).
    p.add_argument("--remote-store", "--store", dest=dest, metavar="URL",
                   default=default, action=_WarnAliasAction, help=help)


def add_architecture_arguments(subparsers, ctx):
  """`bits architecture` — display the detected architecture (no options)."""
  return subparsers.add_parser("architecture", help="display detected architecture",
                               description="Display the detected architecture.")


def add_version_arguments(subparsers, ctx):
  """`bits version` — display the version and architecture (no options)."""
  return subparsers.add_parser("version", help="display the bits version",
                               description="Display the bits version (tag, commit and "
                                           "date) and the architecture. Same as --version.")


def parse_args():
  detected_arch = detect_host_arch()

  # Each command's options are defined next to the command. Imported here, when
  # the parser is built: args.py itself does not depend on the command modules.
  from bits.commands.brew import add_brew_arguments
  from bits.build.options import add_build_arguments
  from bits.commands.certify import add_certify_arguments
  from bits.commands.checksums import add_checksums_arguments
  from bits.commands.clean import add_clean_arguments
  from bits.compliance.audit import add_compliance_arguments
  from bits.cvmfs.import_cmd import add_import_arguments
  from bits.cvmfs.path import add_cvmfs_path_arguments
  from bits.commands.deps import add_deps_arguments
  from bits.commands.doctor.command import add_doctor_arguments
  from bits.commands.init import add_init_arguments
  from bits.commands.prune import add_prune_arguments
  from bits.commands.publish import add_publish_arguments
  from bits.commands.rpm import add_rpm_arguments
  from bits.commands.sbom import add_sbom_arguments
  from bits.commands.sign import add_sign_arguments
  from bits.commands.stats import add_stats_arguments
  from bits.commands.status import add_status_arguments
  from bits.commands.upgrade import add_upgrade_arguments
  from bits.commands.verify import add_verify_arguments

  # Per-command argument registration lives in the add_*_arguments() functions;
  # `ctx` carries the shared cross-cutting adders (architecture, work_dir, …).
  ctx = _ArgCtx(detected_arch)

  # The command people type (bitsBuild is run through it).
  _prog = "aliBuild" if os.environ.get("BITS_BRANDING", "").strip().lower() == "alibuild" else "bits"
  parser = argparse.ArgumentParser(prog=_prog, epilog="""\
  Each command lists its options with --help. Documentation:
  https://github.com/bitsorg/bits/tree/main/docs
  """)

  from bits import _VERSION_INFO
  from bits.version import version_line
  class _PrintVersion(argparse.Action):   # argparse's "version" re-wraps the line
    def __call__(self, parser, namespace, values, option_string=None):
      print(version_line(_VERSION_INFO))
      parser.exit()
  parser.add_argument("--version", action=_PrintVersion, nargs=0, dest="show_version",
                      default=argparse.SUPPRESS,
                      help="Show the bits version (tag, commit and date) and exit.")
  parser.add_argument("-d", "--debug", dest="debug", action="store_true", help="Enable debug log output")
  parser.add_argument("-n", "--dry-run", dest="dryRun", action="store_true",
                      help="Print what would happen, without actually doing it.")

  subparsers = parser.add_subparsers(dest="action")
  add_architecture_arguments(subparsers, ctx)
  build_parser = add_build_arguments(subparsers, ctx)
  clean_parser = add_clean_arguments(subparsers, ctx)
  cleanup_parser = add_prune_arguments(subparsers, ctx)
  deps_parser = add_deps_arguments(subparsers, ctx)
  doctor_parser = add_doctor_arguments(subparsers, ctx)
  add_brew_arguments(subparsers, ctx)
  init_parser = add_init_arguments(subparsers, ctx)
  add_version_arguments(subparsers, ctx)
  add_publish_arguments(subparsers, ctx)
  add_rpm_arguments(subparsers, ctx)
  add_certify_arguments(subparsers, ctx)
  add_sign_arguments(subparsers, ctx)
  subparsers.add_parser("test", help="test packages: bits build --retest (--run-tests implied), "
                        "with bits build's options", add_help=False)   # never parsed: SHORTHANDS

  # `gc` and `store-stats` moved into the `store` group: they are now
  # `bits store gc` / `bits store stats`, handled by bits.store.command.
  add_compliance_arguments(subparsers, ctx)
  status_parser = add_status_arguments(subparsers, ctx)
  verify_parser = add_verify_arguments(subparsers, ctx)
  add_sbom_arguments(subparsers, ctx)
  add_checksums_arguments(subparsers, ctx)
  add_upgrade_arguments(subparsers, ctx)
  add_stats_arguments(subparsers, ctx)

  add_import_arguments(subparsers, ctx)

  # gc / store-stats options moved to bits.store.command
  # (`bits store gc` / `bits store stats`).

  add_cvmfs_path_arguments(subparsers, ctx)

  # $BITS_COMMUNITY (the aliBuild wrapper exports it; $BITS_ORGANISATION, its
  # former name, still works) selects the registry/provider "home" so build/etc.
  # — not just init — pick it up. An explicit --community still wins via normal
  # argparse precedence. Injected as a default on the actions that consume it.
  _org_env = os.environ.get("BITS_COMMUNITY") or os.environ.get("BITS_ORGANISATION")
  if _org_env:
    _org_parsers = [build_parser, clean_parser, cleanup_parser, deps_parser,
                    doctor_parser, init_parser, verify_parser, status_parser]
    for _sp in _org_parsers:
      _sp.set_defaults(organisation=_org_env)
    for _sp in subparsers.choices.values():
      if _sp not in _org_parsers and any(_a.dest == "organisation" for _a in _sp._actions):
        _sp.set_defaults(organisation=_org_env)

  # BITS_PATH is seeded by --search-path (applied after parsing) or an explicit
  # $BITS_PATH; the explicit env var always wins.
  _explicit_bits_path = bool(os.environ.get("BITS_PATH"))

  # Make sure old option ordering behavior is actually still working
  prog = sys.argv[0]
  rest = _apply_shorthands(_apply_deprecated_aliases(sys.argv[1:]))

  # A bare --parallel/--builders (no following integer) means "auto": insert the
  # count so the nargs='?' optional never swallows the PACKAGE positional (argparse
  # would otherwise read 'ROOT' in `build --parallel ROOT` as the worker count).
  _norm = []
  for _i, _tok in enumerate(rest):
    _norm.append(_tok)
    if _tok in ("--parallel", "--builders"):
      _nxt = rest[_i + 1] if _i + 1 < len(rest) else None
      if _nxt is None or not _nxt.lstrip("+-").isdigit():
        _norm.append(str(BUILDERS_AUTO))
  rest = _norm

  # Subcommands that define their OWN --dry-run/-n: hoisting the flag before
  # the subcommand would let the parent parser consume it, and the subparser's
  # default (False) would then overwrite it — silently turning a dry run into
  # a real one, which for `compliance --enforce` means real deletions.
  # Identify the SUBCOMMAND as the first token that names one (scanning in
  # order): a mere option VALUE that happens to equal 'gc'/'cleanup' (a
  # package named gc, --disable gc, a path segment) appears after the real
  # subcommand and must not flip this guard — matching on set(rest) did.
  # It is also the one token moved first (a value before it naming a subcommand fails).
  _sub_at = next((i for i, x in enumerate(rest) if x in subparsers.choices), None)
  _subcommand = rest[_sub_at] if _sub_at is not None else None
  _own_dry_run = _subcommand in ("prune", "compliance")
  def option_order(item):
    # --debug/-d must come before any subcommand so the parent parser sees them.
    # --dry-run/-n is also a top-level flag (for build), BUT some subparsers
    # have their own (see _own_dry_run above).
    i, x = item
    if x in ["--debug", "-d"]:
      return 0
    if x in ["-n", "--dry-run"]:
      return 3 if _own_dry_run else 0   # their own -n goes after them
    if i == _sub_at and x in ["build", "init", "clean", "doctor", "deps"]:
      return 1   # the subcommand only: `--disable clean` keeps its value
    return 2
  rest = [x for _i, x in sorted(enumerate(rest), key=option_order)]
  sys.argv = [prog] + rest
  if "upgrade" in sys.argv[1:4]:        # its plan.csv may follow the options: put it first
    k = sys.argv.index("upgrade") + 1
    tail = sys.argv[k:]
    first = [i for i, t in enumerate(tail)
             if t.lower().endswith(".csv") and (i == 0 or tail[i - 1] != "--plan")]
    sys.argv[k:] = [tail[i] for i in first] + [t for i, t in enumerate(tail) if i not in first]

  # For "bits init" config mode: record which flags were explicit on the CLI so
  # that init_config() can write only the settings the user actually specified.
  # We scan argv AFTER the sort so the subcommand is reliably at index 1.
  _init_explicit_flags: set = set()
  _argv_tail = sys.argv[2:]   # everything after the subcommand name
  for _tok in _argv_tail:
    if _tok.startswith("--"):
      # normalise: "--remote-store" → "remote_store", "--work-dir=sw" → "work_dir"
      _init_explicit_flags.add(_tok.lstrip("-").split("=")[0].replace("-", "_"))
    elif _tok.startswith("-") and len(_tok) == 2:
      # short flags: -w, -a, -C, -z
      _init_explicit_flags.add(_tok[1:])

  parsed = parser.parse_args()

  # bits init PACKAGE follows the bits use profile, as bits build does (#179).
  # Decided here, once PACKAGE is known: without one init writes the profile,
  # and a recipe repository (stacks.bits) is checked out whatever it says.
  if parsed.action == "init" and getattr(parsed, "pkgname", ""):
    from bits.commands import use as bits_use
    from bits.commands.init import is_group_checkout
    saved = [] if is_group_checkout(parsed.pkgname) else bits_use.init_args()
    if saved:
      at = sys.argv.index("init") + 1
      sys.argv[at:at] = saved              # before the user's own, which win
      bits_use.announce(len(saved))
      parsed = parser.parse_args()
  from bits.log import warn_secret_option
  for dest, option, env in (("s3SecretKey", "--s3-secret-key", "AWS_SECRET_ACCESS_KEY"),
                            ("prepubToken", "--prepub-token", "PREPUB_API_TOKEN"),
                            ("certifierToken", "--certifier-token", "BITS_CERTIFIER_TOKEN")):
    if getattr(parsed, dest, None):   # only the command line sets these
      warn_secret_option(option, env)
  args = finalise_args(parsed, parser)

  # --search-path (CLI) seeds BITS_PATH, but never over an explicit $BITS_PATH
  # the user set in the environment.
  _sp = getattr(args, "searchPath", None)
  if _sp and not _explicit_bits_path:
    os.environ["BITS_PATH"] = str(_sp).strip()
  args._init_explicit = _init_explicit_flags
  return (args, parser)


def match_valid_arch(architecture):
  # Recognise an architecture by content rather than by a fixed string layout,
  # so custom `architecture:` templates (ubuntu2510_x86_64, x86_64-ubuntu2510,
  # ...) build without --force-unknown-architecture. We still enforce the same
  # distro/CPU *combinations* the old regex did (e.g. osx pairs only with
  # x86-64/arm64, not ppc64), just independently of order and of the
  # x86-64/x86_64 separator.
  distro = arch_distro_token(architecture)
  machine = arch_machine_token(architecture)
  if not distro or not machine:
    return False
  machine = machine.replace("_", "-")           # canonical dashed form
  family = re.match(r"[a-z]+", distro).group(0)  # strip trailing version digits
  if family == "slc":
    return machine in ("x86-64", "ppc64", "ppc64le", "aarch64")
  if family == "osx":
    return machine in ("x86-64", "arm64")
  if family in ("ubuntu", "ubt", "fedora"):
    return machine in ("x86-64", "arm64", "aarch64")   # Linux on ARM is detected as aarch64

  # Other recognised distros (alma, centos, rocky, rhel, el, debian): accept the
  # common server CPUs.
  return machine in ("x86-64", "arm64", "aarch64", "ppc64", "ppc64le")


def _tree_architecture(args):
  """The work dir's tree that args.architecture (a platform) builds into with
  args.archDefaults, else args.architecture unchanged (with a warning)."""
  wd = os.path.join(os.path.expanduser(getattr(args, "chdir", None) or "."),
                    os.path.expanduser(getattr(args, "workDir", None) or DEFAULT_WORK_DIR))
  try:
    trees = [d for d in os.listdir(wd) if os.path.isdir(os.path.join(wd, d))]
  except OSError:
    trees = []
  arch = qualified_arch(args.architecture, args.archDefaults, trees)
  if arch is None and any(t.startswith(args.architecture + "-") for t in trees):
    from bits.log import warning
    warning("--defaults %s: no single tree of %s in %s; using %s", args.archDefaults,
            args.architecture, wd, args.architecture)
  return arch or args.architecture


def _architecture_given_on_cmdline(argv):
  """True iff -a/--architecture was passed explicitly (so a defaults
  `architecture:` template must be ignored).

  Must recognise the same forms argparse accepts, including any unambiguous
  abbreviation of ``--architecture`` (``--arch``, ``--archi``, …): only
  ``--architecture`` starts with ``--arch``, so any such prefix is unambiguous.
  Missing this let a caller passing ``--arch VALUE`` have its architecture
  silently overwritten by the defaults `architecture:` template.
  """
  for tok in argv:
    opt = tok.split("=", 1)[0]
    if opt == "-a" or (opt.startswith("--arch") and "--architecture".startswith(opt)):
      return True

    # bundled short form: -aVALUE (but not a long option)
    if len(tok) > 2 and tok[0] == "-" and tok[1] == "a" and not tok.startswith("--"):
      return True
  return False


def _defaults_architecture_template(args):
  """Return the `architecture:` template string from the merged defaults chain,
  or None. Read defensively: a malformed/unreadable defaults set must not break
  argument parsing (the build flow re-reads and reports defaults errors)."""
  try:
    meta, _ = read_defaults(args.configDir, args.defaults,
                           lambda *a, **k: None, args.architecture)
    val = meta.get("architecture")
    return val if isinstance(val, str) and val.strip() else None
  except (Exception, SystemExit):
    # read_defaults exits on a malformed defaults set or cvmfs.yaml; bits_build
    # re-reads them and reports it.
    return None

ARCHITECTURE_TABLE = """\
On Linux (what bits detects; the aliBuild wrapper detects the names in brackets):
   RHEL / Alma / Rocky 8, 9, 10: x86_64-el8, x86_64-el9, x86_64-el10  (slc8_x86-64, slc9_x86-64)
   RHEL / Alma / Rocky 9, ARM: aarch64-el9  (slc9_aarch64)
   Ubuntu 22.04, 24.04, 26.04: x86_64-ubuntu2204, x86_64-ubuntu2404, x86_64-ubuntu2604
                               (ubuntu2204_x86-64, ...)
   Fedora 34: x86_64-fedora34  (fedora34_x86-64)

On Mac, 1-2 latest supported OSX versions:
   Intel: osx_x86-64
   Apple Silicon: osx_arm64
"""

def _defaults_docker(args, key):
  """A container setting (docker_registry, docker_tag) of the merged defaults
  chain, under system: or, the old spelling, top-level; else None.

  Read defensively: a malformed/unreadable defaults set must not break arg parsing.
  """
  try:
    meta, _ = read_defaults(args.configDir, args.defaults,
                           lambda *a, **k: None, args.architecture)
    sysd = meta.get("system", {}) or {}
    val = sysd.get(key, meta.get(key))
    return val.strip() if isinstance(val, str) and val.strip() else None
  except (Exception, SystemExit):
    # read_defaults calls sys.exit(1) on a malformed defaults file; don't let this
    # peek abort arg parsing — bits_build re-reads defaults and reports it properly.
    return None


def _parse_flavours(raw):
  """Parse repeated/comma-separated --flavour values into an ordered dict.

  NAME -> "true"; NAME=VALUE -> "VALUE"; !NAME -> "false". Whitespace is
  trimmed; empty tokens are ignored; later entries win on a repeated name.
  """
  result = {}
  for chunk in (raw or []):
    for tok in str(chunk).split(","):
      tok = tok.strip()
      if not tok:
        continue
      if tok.startswith("!"):
        name, value = tok[1:].strip(), "false"
      elif "=" in tok:
        name, _, value = tok.partition("=")
        name, value = name.strip(), value.strip()
      else:
        name, value = tok, "true"
      if name:
        result[name] = value
  return result


def _with_release_base(defaults):
  """Ensure "release" is the base of the defaults chain.

  ``--defaults`` defaults to ``"release"``, so ``release`` is the conceptual
  base of every build. Selecting another profile (e.g. ``--defaults dev4``)
  should *overlay* it on top of release — i.e. behave like ``release::dev4`` —
  rather than replacing it, so stack-wide globals (compiler flags, sandbox
  policy, MACOSX_DEPLOYMENT_TARGET, …) can live once in ``defaults-release``.

  ``release`` is prepended only when not already present anywhere in the chain
  (an explicit ``release::x`` or ``x::release`` is respected as written).
  ``read_defaults`` silently skips a missing ``defaults-release`` file, so stacks
  that do not ship one are unaffected.
  """
  defaults = list(defaults)
  if "release" not in defaults:
    defaults = ["release"] + defaults
  return defaults


def _finalise_docker(args, parser):
  """The container options of build, doctor and status: --docker implied by
  an image or extra args, the docker run arguments, the image and the platform."""
  if args.dockerImage or args.docker_extra_args:
    args.docker = True
  from bits.container_engine import choose
  choose(getattr(args, "containerEngine", None))

  args.docker_extra_args = shlex.split(args.docker_extra_args)
  if not any(a in ("--network", "--net") or a.startswith(("--network=", "--net="))
             for a in args.docker_extra_args):   # one given here is the one used
    args.docker_extra_args.append("--network=host")

  # Pin the build container to the full set of online host CPUs so that
  # make -j sees the real core count rather than the cgroup
  # quota inherited from the GitLab runner process.
  # /sys/devices/system/cpu/online gives the kernel-reported online CPU
  # list (e.g. "0-7") which reflects actual hardware, not the caller's
  # cgroup CPU quota.  Only inject if the user hasn't already specified
  # --cpuset-cpus in --docker-extra-args.
  # Rootless podman can only apply limits whose cgroup controller is delegated
  # to the user; skip the others rather than fail to start the container.
  # (build/run.py also runs such containers with --userns=keep-id, not --user.)
  args.rootless_podman = bool(args.docker) and _is_rootless_podman()
  _ctrls = _rootless_podman_controllers() if args.rootless_podman else None

  # Podman labels containers for SELinux (docker-ce does not), which blocks
  # the bind-mounted home-dir workdir/configdir; :z relabelling is too slow on
  # SOURCES and impossible on /cvmfs, so turn labelling off instead.
  if args.rootless_podman and not any(a.startswith("--security-opt")
                                      for a in args.docker_extra_args):
    args.docker_extra_args.append("--security-opt=label=disable")
  _skipped = []
  if not any(a.startswith("--cpuset-cpus") for a in args.docker_extra_args):
    if _ctrls is None or "cpuset" in _ctrls:
      args.docker_extra_args.append("--cpuset-cpus=" + _host_online_cpus())
    else:
      _skipped.append("cpuset")

  # Hard memory cap on the build container so that no single build can OOM
  # the HOST (see _docker_memory_args). Skipped when the user passes any
  # --memory* themselves.
  if not any(a.startswith("--memory") for a in args.docker_extra_args):
    if _ctrls is None or "memory" in _ctrls:
      args.docker_extra_args.extend(_docker_memory_args())
    else:
      _skipped.append("memory")
  if _skipped:
    from bits.log import warning
    warning("rootless podman: cgroup controller(s) %s not available to this user, "
            "so the build container is not limited by them. To enable (root): put "
            "'[Service]' and 'Delegate=cpu cpuset io memory pids' in "
            "/etc/systemd/system/user@.service.d/delegate.conf, run "
            "'systemctl daemon-reload', then log in again.",
            ", ".join(_skipped))

  if args.docker and args.architecture.startswith("osx"):
    parser.error("cannot use `-a %s` and --docker" % args.architecture)

  from bits.container_engine import engine
  if args.docker and commands.getstatusoutput("which %s" % engine())[0]:
    parser.error("cannot use --docker as %s executable is not found" % engine())

  # If specified, used the docker image requested, otherwise, if running
  # in docker the docker image is given by the first part of the
  # architecture we want to build for.
  if args.docker and not args.dockerImage:
    # The image from the architecture: <registry>/<machine>-<distro>[-cuda]:<tag>,
    # each from the environment, the defaults' system: or the site configuration;
    # BITS_LEGACY_REGISTRY (the aliBuild wrapper) or no registry: legacy_image.
    # Only the base OS and the -cuda axis pick the image; the compiler axes
    # (-gccNN/-clang) and build type (-opt/-dbg) are resolved inside the
    # container by the entrypoint shim, so they do not change it.
    distro_token = arch_distro_token(args.architecture) or args.architecture.split("_")[0]
    _legacy = os.environ.get("BITS_LEGACY_REGISTRY", "").strip().lower() in ("1", "true", "yes", "on")
    _registry = None if _legacy else (
      os.environ.get("BITS_DOCKER_REGISTRY", "").strip()
      or _defaults_docker(args, "docker_registry")
      or site.get("containers.registry"))
    _machine = (arch_machine_token(args.architecture) or "").replace("-", "_")
    if _registry and _machine and distro_token:
      _name = "%s-%s" % (_machine, distro_token)
      if re.search(r"(^|-)cuda(-|$)", args.architecture):
        _name += "-cuda"
      _tag = (os.environ.get("BITS_DOCKER_TAG", "").strip()
              or _defaults_docker(args, "docker_tag") or site.get("containers.tag") or "latest")
      args.dockerImage = "%s/%s:%s" % (str(_registry).rstrip("/"), _name, _tag)
    elif site.get("containers.legacy_image"):
      args.dockerImage = str(site.get("containers.legacy_image")).replace("{distro}", distro_token)
    else:
      parser.error("--docker: no image for %s; give --docker-image, or set containers.registry "
                   "in a site configuration file" % args.architecture)

  # ── --docker-platform / cross-compilation ─────────────────────────────────
  # Derive the Docker --platform value from --architecture when the user has
  # not set it explicitly.  If the target architecture matches the host we
  # leave it as None (no --platform flag → daemon uses native image variant,
  # zero overhead).  If they differ we inject the matching platform string so
  # that Docker pulls the correct image variant and QEMU transparently
  # emulates the target ISA inside the builder container.
  #
  # The special sentinel value "native" lets users opt out of automatic
  # injection even when cross-compiling (useful on native ARM runners that
  # happen to run an x86-64 bits client, or for testing).
  if args.docker:
    if getattr(args, "dockerPlatform", None) == "native":
      args.dockerPlatform = None
    elif not getattr(args, "dockerPlatform", None):
      from bits.arch import docker_platform_for_arch, detect_host_arch
      target_plat = docker_platform_for_arch(args.architecture)
      host_plat   = docker_platform_for_arch(detect_host_arch())
      if target_plat and target_plat != host_plat:
        args.dockerPlatform = target_plat
      else:
        args.dockerPlatform = None

  # --sandbox-image implies --sandbox=podman. Promote from the mode-unset
  # states ("off" is the default, "auto" the legacy default); an explicit
  # "podman"/"sandbox-exec" is left as chosen.
  if getattr(args, "sandboxImage", None) and getattr(args, "sandbox", None) in (None, "off", "auto"):
    args.sandbox = "podman"


def _providers_from_site(args):
  """args.bits_providers and args.provider_policy, as the general finalisation sets them."""
  _alibuild = os.environ.get("BITS_BRANDING", "").strip().lower() == "alibuild"
  args.bits_providers = (
    os.environ.get("BITS_PROVIDERS")
    or ("" if _alibuild else site.get("providers.url") or ""))
  if args.bits_providers:
    os.environ.setdefault("BITS_PROVIDERS", args.bits_providers)
  args.provider_policy = _parse_provider_policy(
    getattr(args, "providerPolicy", None) or "")


def finalise_args(args, parser):
  # --defaults beside a platform -a, for commands that work on an install tree
  # (clean, prune, import, publish, certify, sign, rpm): the tree it builds into.
  if getattr(args, "archDefaults", None) and _architecture_given_on_cmdline(sys.argv):
    args.architecture = _tree_architecture(args)

  # Nothing to finalise for version, architecture, or verify
  # if args.action in ["version", "analytics", "architecture"]:
  if args.action in ["version", "architecture", "verify", "stats", "sbom", "checksums", "upgrade"]:
    return args

  # Minimal finalisation for cvmfs-path: the defaults and the providers are loaded
  # (no package/version resolution), so normalise the defaults + disable lists
  # into the shapes parse_defaults expects and set the providers as status does.
  if args.action == "cvmfs-path":
    if hasattr(args, "defaults"):
      args.defaults = _with_release_base(args.defaults.split("::"))
    args.disable = normalise_multiple_options(args.disable)
    args.flavours = _parse_flavours(getattr(args, "flavours", None))
    _providers_from_site(args)   # its profiles may come from a provider (stacks.bits)
    return args

  # Minimal finalisation for status: normalise lists and expand referenceSources.
  if args.action == "status":
    if hasattr(args, "defaults"):
      args.defaults = _with_release_base(args.defaults.split("::"))
    args.noDevel       = normalise_multiple_options(args.noDevel)
    args.disable       = normalise_multiple_options(args.disable)
    args.force_rebuild = normalise_multiple_options(args.force_rebuild)
    args.flavours      = _parse_flavours(getattr(args, "flavours", None))
    args.referenceSources = args.referenceSources.replace("%(workDir)s", args.workDir)

    # Repository-provider configuration, mirroring the general path below:
    # `bits status` reports what `bits build` WOULD do, so it must resolve
    # recipes through the same provider repositories — without this it
    # reported provider-supplied packages as missing/hash_unknown.
    _providers_from_site(args)
    _finalise_docker(args, parser)
    return args

  # compliance group mode rides the general finalisation: it needs the
  # defaults split, the disable normalisation and — crucially — the
  # BITS_PROVIDERS / provider_policy resolution below for repo discovery.
  if hasattr(args, "defaults"):
    args.defaults = _with_release_base(args.defaults.split("::"))

  # Resolve --flavour into an ordered {name: value} dict (see _parse_flavours).
  if hasattr(args, "flavours"):
    args.flavours = _parse_flavours(args.flavours)

  # --build-local: comma/space-separated → list (relaxed-reuse opt-out).
  if hasattr(args, "buildLocal"):
    args.buildLocal = [p for p in (args.buildLocal or "").replace(",", " ").split() if p]

  # ── BITS_PROVIDERS ───────────────────────────────────────────────────────
  # Resolve ``bits_providers``.  Precedence: $BITS_PROVIDERS (explicit override,
  # also settable via 'bits init --providers') then a built-in default. The
  # resolved value is stored on ``args`` and written back to the environment so
  # child processes inherit it. Under the aliBuild wrapper (BITS_BRANDING=aliBuild)
  # the built-in default is off (classic aliBuild uses a local alidist checkout);
  # native `bits` defaults to the provider path.
  _alibuild_mode = os.environ.get("BITS_BRANDING", "").strip().lower() == "alibuild"
  _providers_default = "" if _alibuild_mode else site.get("providers.url") or ""
  args.bits_providers = os.environ.get("BITS_PROVIDERS") or _providers_default
  if args.bits_providers:
    os.environ.setdefault("BITS_PROVIDERS", args.bits_providers)

  # ── provider_policy ──────────────────────────────────────────────────────
  # Effective provider-position policy from the --provider-policy flag, parsed
  # into {name: "prepend"|"append"} for build/run.py to pass to the provider loader.
  args.provider_policy = _parse_provider_policy(getattr(args, "providerPolicy", None) or "")

  # ── from-manifest (build replay) ─────────────────────────────────────────
  # When --from-manifest is given, the manifest's ``requested_packages`` list
  # is used as the package list so the user does not have to repeat it on the
  # command line.  An explicitly provided PACKAGE argument takes precedence
  # (allows overriding a specific package while reusing the rest of the
  # manifest's configuration).
  from_manifest = getattr(args, "fromManifest", None)
  if from_manifest and args.action == "build":
    if not _os.path.isfile(from_manifest):
      parser.error("--from-manifest: file not found: %s" % from_manifest)
    try:
      with open(from_manifest) as _fh:
        _manifest_data = json.load(_fh)
    except (ValueError, OSError) as _exc:
      parser.error("--from-manifest: cannot read manifest: %s" % _exc)
    if not isinstance(_manifest_data, dict):
      parser.error("--from-manifest: %s is not a build manifest (not a JSON object)" % from_manifest)

    # If no packages were given on the command line, fill them in from the
    # manifest so the user can just say: bits build --from-manifest FILE
    if not getattr(args, "pkgname", None):
      _req = _manifest_data.get("requested_packages")
      args.pkgname = [p for p in _req if isinstance(p, str)] if isinstance(_req, list) else []
      if not args.pkgname:
        parser.error("--from-manifest: manifest has no 'requested_packages'")

    # Keep the loaded manifest on args (currently only requested_packages is used).
    args.fromManifestData = _manifest_data

  # PACKAGE is optional for argparse so that --from-manifest can name the packages.
  if args.action == "build" and not getattr(args, "pkgname", None):
    parser.error("the following arguments are required: PACKAGE (or --from-manifest FILE)")

  # ── architecture template (defaults-release.sh) ──────────────────────────
  # Precedence: an explicit --architecture wins and any template is ignored.
  # Otherwise, if a defaults file in the chain defines `architecture:` -- a
  # literal string or a %(os)s / %(machine)s / %(_machine)s template -- the
  # architecture is recomputed from it against the locally detected platform.
  # With neither, the auto-detected string already in args.architecture stands.
  # Not for clean: it reads no defaults file (no -c); its --defaults is archDefaults.
  if args.action == "build" and getattr(args, "architecture", None) \
     and hasattr(args, "defaults") and not _architecture_given_on_cmdline(sys.argv):
    tmpl = _defaults_architecture_template(args)
    if tmpl:
      try:
        args.architecture = apply_arch_template(tmpl, detect_arch_components())
      except ValueError as exc:
        parser.error(str(exc))

  # --architecture can be specified in both clean and build.
  if args.action in ["build", "clean"] and not args.architecture:
    parser.error("Cannot determine architecture. Please pass it explicitly.\n\n"
                 + ARCHITECTURE_TABLE)

  if args.action == "build" and not args.forceUnknownArch and not match_valid_arch(args.architecture):
    parser.error("Unknown / unsupported architecture: {architecture}.\n\n{table}"
                 "Alternatively, you can use the `--force-unknown-architecture' option."
                 .format(table=ARCHITECTURE_TABLE, architecture=args.architecture))

  if "noDevel" in args:
    args.noDevel = normalise_multiple_options(args.noDevel)
  if "disable" in args:
    args.disable = normalise_multiple_options(args.disable)
  if "force_rebuild" in args:
    args.force_rebuild = normalise_multiple_options(args.force_rebuild)

  if args.action in ["build", "init"]:
    args.referenceSources = args.referenceSources.replace("%(workDir)s", args.workDir)

    # Do this cleanup as early as possible to avoid false positives due to
    # stale git logs from previous invocations.
    cleanup_git_log(args.referenceSources)

  if args.action in ("build", "doctor"):
    _finalise_docker(args, parser)

  if "annotate" in args:
    for comment_assignment in args.annotate:
      if "=" not in comment_assignment:
        parser.error("--annotate takes arguments of the form PACKAGE=COMMENT")
    args.annotate = {
      package: comment
      for package, _, comment
      in (assignment.partition("=") for assignment in args.annotate)
    }


  if args.action in ("build", "doctor"):

    # Store URL from the environment when not set on the CLI. Precedence:
    # CLI > BITS_REMOTE_STORE (runner env) > REMOTE_STORE (CI common) >
    # built-in default. --no-remote-store below still clears it.
    if not args.remote_store:
      args.remote_store = os.environ.get("BITS_REMOTE_STORE") or os.environ.get("REMOTE_STORE") or ""
    if not args.write_store:
      args.write_store = os.environ.get("BITS_WRITE_STORE") or os.environ.get("WRITE_STORE") or ""

    # Explicit = came from CLI/env. If so it wins over a defaults
    # `system: remote_store:` (applied later in build/run.py, where defaults load);
    # otherwise system.remote_store overrides the built-in arch default below.
    args.remoteStoreExplicit = bool(args.remote_store)

    # Without one given, the site's read store for the architecture. Unlike
    # aliBuild, activating a store does NOT force --no-system (reuse is
    # content-hash addressed); use --no-system for a self-contained build.
    if args.no_remote_store:
      args.remote_store = ""
    elif not args.remote_store and not args.preferSystem:
      # store.read is the default only when no write store is given (a write
      # store alone is also the read store) and not for aliBuild.
      args.remote_store = site.read_store(args.architecture, fallback=not (
          args.write_store or _alibuild_mode))

    if args.remote_store.endswith("::rw") and args.write_store:
      parser.error("cannot specify ::rw and --write-store at the same time")
    if "::rw" in args.write_store:
      parser.error("::rw belongs to --remote-store, not --write-store")
    if "::rw" in args.remote_store and "," in args.remote_store:
      parser.error("::rw takes one store; give several write stores with --write-store")

    if args.remote_store.endswith("::rw"):
      args.remote_store = args.remote_store[0:-4]
      args.write_store = args.remote_store

    # CERN S3 path-style store URLs cannot be listed; use the swift form.
    # (Logging is not set up yet: build/run.py reports the rewrite.)
    from bits.store.sync import normalise_store_url
    args.normalisedStores = []
    for _attr in ("remote_store", "write_store"):
      _urls = [u.strip() for u in getattr(args, _attr).split(",") if u.strip()]
      args.normalisedStores += [(u, normalise_store_url(u)) for u in _urls
                                if normalise_store_url(u) != u]
      setattr(args, _attr, ",".join(normalise_store_url(u) for u in _urls))

  if args.action in ["build", "init"]:
    if "develPrefix" in args and args.develPrefix is None:
      if "chdir" in args:
        args.develPrefix = basename(abspath(args.chdir))
      else:
        args.develPrefix = basename(dirname(abspath(args.configDir)))
    if getattr(args, "docker", False):
      args.develPrefix = "{}-{}".format(args.develPrefix, args.architecture) if "develPrefix" in args else args.architecture

  if args.action == "init":
    args.configDir = args.configDir % {"prefix": args.develPrefix + "/"}
  elif args.action == "build":
    # Resource monitoring defaults ON in parallel mode (--builders > 1) and OFF
    # for serial builds, unless the user passed --resource-monitoring /
    # --no-resource-monitoring explicitly (in which case it is True/False here).
    if args.resourceMonitoring is None:
      args.resourceMonitoring = getattr(args, "builders", 1) > 1
    if args.resourceMonitoring:
      try:
        import psutil  # noqa: F401  # availability probe: imported for its ImportError side effect, not used by name
      except Exception as exc:
        args.resourceMonitoring = False
        from bits.log import debug, warning
        warning("Unable to use psutil. Disabling resource monitoring")
        debug("psutil: %s", exc)
    pass
  elif args.action == "clean":
    pass
  else:
    pass
  return args
