# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Architecture domain: platform detection, arch templates/tokens, and the
architecture-derived variables. Split out of utilities.py; pure logic plus the
distro/platform probes used by detect_host_arch. No other bits module imports
from here except utilities (one-way), so this stays a leaf."""

import os
import platform
import re

from bits.cmd import getoutput

SHARED_ARCH = "share"
"""Sentinel value used in all paths for architecture-independent packages.

When a recipe sets ``architecture: share``, bits substitutes this string for
the real build architecture in every path component (install dir, tarball name,
TARS store, SPECS dir, ``$PKGPATH``).  The result is that the package is
installed under ``sw/share/<pkg>/<version>-<revision>/`` and its tarball is
stored under ``TARS/share/store/…``, making it reusable by any architecture
without rebuilding.

Recipes that do **not** define ``architecture: share`` are completely unaffected
— ``effective_arch()`` returns the real build architecture for them.
"""
# Mapping from bits architecture substrings to Docker --platform values.
# Matched by substring so that compound strings like "slc9_aarch64" or
# "ubuntu2204_x86-64" resolve correctly.
_BITS_ARCH_TO_DOCKER_PLATFORM = {
    "x86-64":  "linux/amd64",
    "x86_64":  "linux/amd64",
    "aarch64": "linux/arm64",
    "arm64":   "linux/arm64",
    "ppc64le": "linux/ppc64le",
    "s390x":   "linux/s390x",
    "riscv64": "linux/riscv64",
}


def docker_platform_for_arch(bits_arch: str):
  """Return the Docker ``--platform`` value for a bits architecture string.

  Examples::

      docker_platform_for_arch("slc9_aarch64")  -> "linux/arm64"
      docker_platform_for_arch("slc9_x86-64")   -> "linux/amd64"
      docker_platform_for_arch("osx_arm64")      -> "linux/arm64"
      docker_platform_for_arch("unknown")        -> None

  Returns ``None`` when the architecture substring is not recognised, which
  lets callers decide whether to fall back to the Docker daemon default.
  """
  for key, plat in _BITS_ARCH_TO_DOCKER_PLATFORM.items():
    if key in bits_arch:
      return plat
  return None


def effective_arch(spec: dict, build_arch: str) -> str:
  """Return the architecture string to use in paths and tarball names.

  If the recipe declares ``architecture: share`` the function returns
  :data:`SHARED_ARCH` (``"share"``), so that the package is installed in a
  location that every build platform can read.

  For all other recipes (including those that omit the field entirely) the
  function returns *build_arch* unchanged, preserving full backward
  compatibility.
  """
  if spec.get("architecture") == SHARED_ARCH:
    return SHARED_ARCH

  # own_hash packages (the toolchain) carry a build-type-neutral arch on the spec
  # (set once at build setup), so one compiler build is shared across -opt/-dbg/…
  # instead of forking the store per build type. See compute_own_hash_arch.
  if spec.get("_own_hash_arch"):
    return spec["_own_hash_arch"]
  return build_arch


def compute_combined_arch(defaults_meta: dict, defaults_list: list, raw_arch: str) -> str:
  """Return the effective architecture string for install paths.

  **Per-default ``append_arch`` (new mechanism)**

  When one or more loaded defaults files set ``append_arch: <value>``, only
  those explicit values are appended to *raw_arch*, regardless of the
  ``qualify_arch`` flag::

      # defaults-gcc13.sh has append_arch: -gcc13
      # defaults-release.sh has no append_arch
      # result for --default release::gcc13:
      compute_combined_arch({"_append_arch_qualifiers": ["-gcc13"]},
                            ["release", "gcc13"], "slc7_x86-64")
      # → "slc7_x86-64-gcc13"

  This lets recipe authors opt individual defaults files into architecture
  qualification while keeping the others transparent.  The values from
  ``append_arch`` are appended **verbatim**, in the same order as the defaults
  chain (``--default a::b::c``); no separator is assumed.  Each value must
  carry its own separator if one is wanted (and may also be glued on with
  none)::

      append_arch: -gcc15-dbg # -> "<raw>-gcc15-dbg"
      append_arch: _gcc15     # -> "<raw>_gcc15"
      append_arch: dbg        # -> "<raw>dbg"      (no separator, glued on)

  **Legacy ``qualify_arch`` (backward-compatible fallback)**

  When no defaults file uses ``append_arch``, the old behaviour applies: if
  any loaded defaults file sets ``qualify_arch: true``, the install directory
  is qualified with every non-``release`` default name joined by ``-``::

      <raw_arch>-<d1>-<d2>-...

  When ``qualify_arch`` is absent or false and no ``append_arch`` values were
  collected, *raw_arch* is returned unchanged.

  Examples::

      compute_combined_arch({}, ["release"], "slc7_x86-64")
      # → "slc7_x86-64"  (neither mechanism active)

      compute_combined_arch({"qualify_arch": True}, ["dev", "gcc13"], "slc7_x86-64")
      # → "slc7_x86-64-dev-gcc13"  (legacy qualify_arch)

      compute_combined_arch({"qualify_arch": True}, ["release"], "slc7_x86-64")
      # → "slc7_x86-64"  (legacy, release-only → no suffix)

      compute_combined_arch({"_append_arch_qualifiers": ["-gcc13"]},
                            ["release", "gcc13"], "slc7_x86-64")
      # → "slc7_x86-64-gcc13"  (per-default append_arch, separator in value)
  """
  # --- New mechanism: per-default append_arch values -------------------------
  per_default = defaults_meta.get("_append_arch_qualifiers")
  if per_default:
    # Append each value verbatim: the separator (if any) lives in the value, so
    # callers can join with "-", "_", or nothing at all.
    return raw_arch + "".join(q for q in per_default if q)

  # --- Legacy mechanism: global qualify_arch flag ----------------------------
  if not defaults_meta.get("qualify_arch", False):
    return raw_arch
  qualifiers = [d for d in defaults_list if d != "release"]
  if not qualifiers:
    return raw_arch
  return raw_arch + "-" + "-".join(qualifiers)


def qualified_arch(platform: str, defaults, archs) -> "str | None":
  """Of *archs* (install trees), the one *platform* builds into with *defaults*
  (a list or "a::b"): *platform* itself when it is one, else the tree that is
  *platform* plus ``-<name>`` qualifiers all named in the chain (``opt`` implied
  when the chain names no build type); the most qualifiers wins. None when none
  matches or the best ones tie."""
  archs = set(archs)
  if platform in archs:
    return platform
  names = [n for n in (defaults.split("::") if isinstance(defaults, str) else defaults) if n]
  if not set(names) & {"opt", "dbg"}:
    names.append("opt")
  names.sort(key=len, reverse=True)            # o2-dataflow before o2
  best, top, tie = None, -1, False
  for a in sorted(archs):
    rest, n = a[len(platform):], 0
    if not a.startswith(platform + "-"):
      continue
    while rest:
      q = next((q for q in names if rest == "-" + q or rest.startswith("-" + q + "-")), None)
      if q is None:
        break
      rest, n = rest[len(q) + 1:], n + 1
    if rest:
      continue
    if n > top:
      best, top, tie = a, n, False
    elif n == top:
      tie = True
  return None if tie else best


def compute_own_hash_arch(defaults_meta: dict, defaults_list: list, raw_arch: str) -> str:
  """Store/deploy architecture for ``own_hash`` packages: the combined arch with the
  append_arch qualifiers a defaults profile marked ``own_hash_neutral`` removed.

  ``own_hash`` already makes a package's IDENTITY invariant to the community /
  build-type defaults (it drops the merged ``defaults-release`` from the hash and
  folds the container fingerprint). This makes its STORE/DEPLOY namespace match that
  invariance: a build-type qualifier such as ``-opt``/``-dbg`` (marked
  ``own_hash_neutral: true`` in ``defaults-opt.sh``/``defaults-dbg.sh``) is dropped,
  so one compiler build serves every build type instead of one per type. Compiler
  qualifiers (``-gcc15``, ``-clang``) are NOT marked, so they are kept and
  gcc15/gcc16/clang stay distinct. Falls back to :func:`compute_combined_arch` when
  the per-default append_arch mechanism is not active (the legacy ``qualify_arch``
  path has no build-type concept).
  """
  per_default = defaults_meta.get("_append_arch_qualifiers")
  if per_default:
    drop = set(defaults_meta.get("_own_hash_drop_qualifiers") or ())
    return raw_arch + "".join(q for q in per_default if q and q not in drop)
  return compute_combined_arch(defaults_meta, defaults_list, raw_arch)


# Built-in layouts, used when no `architecture:` template is set in the defaults
# (keys: see arch_components): the platform name the CI and the images use
# (x86_64-el9), or aliBuild's (slc9_x86-64) with BITS_LEGACY_ARCH=1 and on macOS.
DEFAULT_ARCH_TEMPLATE = "%(_machine)s-%(os)s"
LEGACY_ARCH_TEMPLATE = "%(os)s_%(machine)s"


def legacy_arch():
  """True when aliBuild's architecture names are wanted (BITS_LEGACY_ARCH=1,
  which the aliBuild wrapper sets)."""
  return os.environ.get("BITS_LEGACY_ARCH", "").strip().lower() in ("1", "true", "yes", "on")


def arch_components(has_os_release, os_release_lines, platform_tuple, platform_system, platform_processor,
                    legacy=None):
  """Return the substitution dict from which the architecture string is built.

  Keys:
    os        -- distro+version token, e.g. "ubuntu2510", "el9" (or "osx"); the
                 RHEL family is "slc9" when *legacy* (default: legacy_arch())
    machine   -- bits-canonical dashed CPU form, e.g. "x86-64" (or "arm64")
    _machine  -- uname/underscore CPU form, e.g. "x86_64"

  detect_arch() assembles the default layout via DEFAULT_ARCH_TEMPLATE; a
  defaults file may instead supply its own `architecture:` template referencing
  these keys (e.g. "%(os)s_%(_machine)s" for ubuntu2510_x86_64, or
  "%(_machine)s-%(os)s" for x86_64-ubuntu2510).
  """
  if platform_system == "Darwin":
    processor = platform_processor
    if not processor:
      processor = "x86-64" if platform.machine() == "x86_64" else "arm64"
    os_token = "osx"
  else:
    distribution, version, flavour = platform_tuple
    distribution = distribution.lower()

    # If platform.dist does not return something sensible,
    # let's try with /etc/os-release
    if distribution not in ["ubuntu", "red hat enterprise linux", "redhat", "centos", "almalinux", "rocky linux"] and has_os_release:
      for x in os_release_lines:
        key, is_prop, val = x.partition("=")
        if not is_prop:
          continue
        val = val.strip("\n \"")
        if key == "ID":
          distribution = val.lower()
        if key == "VERSION_ID":
          version = val

    if distribution == "ubuntu":
      major, _, minor = version.partition(".")
      version = major + minor
    elif distribution == "debian":
      # http://askubuntu.com/questions/445487/which-ubuntu-version-is-equivalent-to-debian-squeeze
      debian_ubuntu = {"7": "1204", "8": "1404", "9": "1604", "10": "1804", "11": "2004"}
      if version in debian_ubuntu:
        distribution = "ubuntu"
        version = debian_ubuntu[version]
    elif distribution in ["redhat", "red hat enterprise linux", "centos", "almalinux", "rocky linux"]:
      distribution = "slc" if (legacy_arch() if legacy is None else legacy) else "el"

    processor = platform_processor
    if not processor:
      # Sometimes platform.processor returns an empty string
      processor = getoutput(("uname", "-m")).strip()

    os_token = "{distro}{version}".format(distro=distribution, version=version.split(".")[0])

  return {
    "os": os_token,
    "machine": processor.replace("_", "-"),
    "_machine": processor.replace("-", "_"),
  }


def apply_arch_template(template, components):
  """Render an architecture *template* (``%(os)s``/``%(machine)s``/...) against
  *components*.  A literal string with no placeholders is returned unchanged."""
  try:
    return template % components
  except (KeyError, ValueError) as exc:
    raise ValueError("invalid architecture template %r: %s" % (template, exc))


def detect_arch(has_os_release, os_release_lines, platform_tuple, platform_system, platform_processor,
                 legacy=None):
  legacy = legacy_arch() if legacy is None else legacy
  c = arch_components(has_os_release, os_release_lines, platform_tuple, platform_system,
                      platform_processor, legacy)
  return apply_arch_template(
    LEGACY_ARCH_TEMPLATE if legacy or c["os"] == "osx" else DEFAULT_ARCH_TEMPLATE, c)


# ── architecture token matching (order- and separator-independent) ──────────
# Used so that custom layouts (ubuntu2510_x86_64, x86_64-ubuntu2510, ...) are
# recognised without --force-unknown-architecture, and so docker-image / S3
# lookups match by content rather than by string position.
_ARCH_DISTRO_RE = re.compile(
  r"(slc[0-9]+|ubuntu[0-9]*|ubt[0-9]*|osx|fedora[0-9]*|alma(?:linux)?[0-9]*"
  r"|centos[0-9]*|rocky[0-9]*|rhel[0-9]*|el[0-9]+|debian[0-9]*)")
_ARCH_MACHINE_RE = re.compile(r"(x86[-_]64|aarch64|arm64|ppc64le|ppc64)")


def arch_distro_token(architecture):
  """Return the distro token (e.g. 'ubuntu2510') found anywhere in *architecture*."""
  m = _ARCH_DISTRO_RE.search(architecture or "")
  return m.group(0) if m else None


def arch_machine_token(architecture):
  """Return the CPU token (e.g. 'x86-64'/'x86_64') found anywhere in *architecture*."""
  m = _ARCH_MACHINE_RE.search(architecture or "")
  return m.group(0) if m else None


def normalise_arch_key(architecture):
  """(distro, dashed-machine) key for order/separator-independent comparison."""
  mac = arch_machine_token(architecture)
  return (arch_distro_token(architecture), mac.replace("_", "-") if mac else None)


def _platform_tuple():
  """(name, version, codename) of the Linux distribution: what the deprecated
  distro.linux_distribution() returned (only name and version are used)."""
  import distro
  return (distro.name(), distro.version(), distro.codename())


# Try to guess a good platform. This does not try to cover all the
# possibly compatible linux distributions, but tries to get right the
# common one, obvious one. If you use a Unknownbuntu which is compatible
# with Ubuntu 15.10 you will still have to give an explicit platform
# string.
#
# FIXME: we should have a fallback for lsb_release, since platform.dist
# is going away.
def detect_host_arch():
  try:
    with open("/etc/os-release") as osr:
      os_release_lines = osr.readlines()
    has_os_release = True
  except OSError:
    os_release_lines = []
    has_os_release = False
  if platform.system() == "Darwin":
    if platform.machine() == "x86_64":
      return "osx_x86-64"
    else:
      return "osx_arm64"
  try:
    platform_tuple = _platform_tuple()
    platform_system = platform.system()
    platform_processor = platform.processor()
    if not platform_processor or " " in platform_processor:
      platform_processor = platform.machine()
    return detect_arch(has_os_release, os_release_lines, platform_tuple, platform_system, platform_processor)
  except Exception:
    # An unknown platform must still give an architecture string.
    return detect_arch(has_os_release, os_release_lines, ["unknown", "", ""], "", "")


def detect_arch_components():
  """Like detect_host_arch(), but returns the {os, machine, _machine} substitution
  dict (see arch_components) so a defaults `architecture:` template can be
  rendered against the locally detected platform."""
  try:
    with open("/etc/os-release") as osr:
      os_release_lines = osr.readlines()
    has_os_release = True
  except OSError:
    os_release_lines = []
    has_os_release = False
  if platform.system() == "Darwin":
    machine = "x86-64" if platform.machine() == "x86_64" else platform.machine()
    return {"os": "osx", "machine": machine.replace("_", "-"), "_machine": machine.replace("-", "_")}
  try:
    platform_processor = platform.processor()
    if not platform_processor or " " in platform_processor:
      platform_processor = platform.machine()
    return arch_components(has_os_release, os_release_lines, _platform_tuple(),
                           platform.system(), platform_processor)
  except Exception:
    # An unknown platform must still give its components.
    return arch_components(has_os_release, os_release_lines, ["unknown", "", ""], "", "")
def predefined_arch_vars(architecture):
  """Predefined, architecture-derived boolean variables (truthy ones only).

  These let a recipe or a defaults ``variables:`` gate test the platform with
  the same ``(?NAME)`` spelling used for flavours, e.g. a package requirement
  ``pkg:(?osx)`` or a variable gated ``when: "(?openloops) && (?!osx)"``. Only
  the *true* members are returned (an unset variable is already falsy via
  :func:`_var_truthy`, so ``(?osx)`` is correctly false off macOS). On
  ``osx_arm64`` this is ``{'osx': 'true', 'arm64': 'true', 'aarch64': 'true'}``.
  """
  a = str(architecture or "")
  is_osx = a.startswith("osx")
  is_arm = ("arm64" in a) or ("aarch64" in a)
  is_x86 = ("x86-64" in a) or ("x86_64" in a)
  cand = {"osx": is_osx, "linux": not is_osx,
          "arm64": is_arm, "aarch64": is_arm, "x86_64": is_x86}
  return {k: "true" for k, v in cand.items() if v}
