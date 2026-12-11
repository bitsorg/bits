#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""bits doctor — system requirement checks and runner environment validation.

Without packages (and without --runner / --check-store) ``bits doctor`` checks
that this machine is set up to run bits: Python and its modules, running as
root, git, patch, compiler, the container engine (incl. rootless podman setup), disk
space and store access. Exit code 1 if any check FAILs.

In its default (recipe-check) mode ``bits doctor`` examines a package's
dependency tree and reports which packages can be satisfied by the system and
which will be built by bits.

With ``--runner`` it additionally validates the full build-runner environment:
compiler, git, patch, Docker daemon, podman/sandbox, QEMU binfmt handlers, CVMFS
mounts, disk space, and remote store reachability.

With ``--check-store`` it resolves the dependency tree, computes the expected
tarball hash for each package bits would build, and probes the remote store to
report which packages are pre-built and which will need compilation.

Exit codes (recipe-check mode)
-------------------------------
0  All system requirements satisfied; build can proceed.
1  One or more required system packages are missing, the compiler/git is absent,
   or the work directory is not a directory or cannot be written.
2  No valid defaults combination was found for the requested packages.
3  No valid defaults at all for the given package set.

Exit codes (--runner mode)
--------------------------
0  All checks PASS or WARN.
1  One or more checks FAIL.

Exit codes (--check-store mode)
--------------------------------
0  Always (the report is informational; missing tarballs are expected).
"""

import json
import os
import re
import shutil
import sys
import tempfile
from os.path import expanduser
from typing import List, Tuple

from bits.cmd import getstatusoutput
from bits.log import debug, error, success, warning
from bits.utilities import resolve_store_path, tarball_name
from bits.arch import effective_arch
import urllib.request
import urllib.error
import ssl

# ── Status constants ───────────────────────────────────────────────────────────
PASS = "PASS"
FAIL = "FAIL"
WARN = "WARN"
SKIP = "SKIP"

_COLOUR = {
    PASS: "\033[32m",   # green
    FAIL: "\033[31m",   # red
    WARN: "\033[33m",   # yellow
    SKIP: "\033[90m",   # dark grey
}
_RESET = "\033[0m"

CheckResult = Tuple[str, str, str]  # (name, status, detail)


# ── Existing helpers (unchanged) ───────────────────────────────────────────────

def prune_paths(work_dir) -> None:
  for x in ["PATH", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"]:
    if x not in os.environ:
      continue
    work_dir_escaped = re.escape("%s" % work_dir) + "[^:]*:?"
    os.environ[x] = re.sub(work_dir_escaped, "", os.environ[x])


def check_prefer_system(spec, cmd, homebrew_replacement, getstatusoutput_docker):
  if cmd == "false":
    debug("Package %s can only be managed via bits.", spec["package"])
    return (1, "")
  cmd = homebrew_replacement + cmd
  with tempfile.TemporaryDirectory(prefix="bits_prefer_check_%s_" % spec["package"]) as temp_dir:
    err, out = getstatusoutput_docker(cmd, cwd=temp_dir)
  if not err:
    success("Package %s will be picked up from the system.", spec["package"])
    for x in out.split("\n"):
      debug("%s: %s", spec["package"], x)
    return (err, "")
  warning("Package %s cannot be picked up from the system and will be built by bits.\n"
          "This is due to the fact the following script fails:\n\n%s\n\n"
          "with the following output:\n\n%s\n",
          spec["package"], cmd,
          "\n".join("%s: %s" % (spec["package"], x) for x in out.split("\n")))
  return (err, "")


def check_requirements(spec, cmd, homebrew_replacement, getstatusoutput_docker):
  if cmd == "false":
    debug("Package %s is not a system requirement.", spec["package"])
    return (0, "")
  cmd = homebrew_replacement + cmd
  with tempfile.TemporaryDirectory(prefix="bits_prefer_check_%s_" % spec["package"]) as temp_dir:
    err, out = getstatusoutput_docker(cmd, cwd=temp_dir)
  if not err:
    success("Required package %s will be picked up from the system.", spec["package"])
    debug("%s", cmd)
    for x in out.split("\n"):
      debug("%s: %s", spec["package"], x)
    return (0, "")
  error("Package %s is a system requirement and cannot be found.\n"
        "This is due to the fact that the following script fails:\n\n%s\n"
        "with the following output:\n\n%s\n%s\n",
        spec["package"], cmd,
        "\n".join("%s: %s" % (spec["package"], x) for x in out.split("\n")),
        spec.get("system_requirement_missing"))
  return (err, "")


def system_info() -> None:
  _, out = getstatusoutput("env")
  debug("Environment:\n%s", out)
  _, out = getstatusoutput("uname -a")
  debug("uname -a: %s", out)
  _, out = getstatusoutput("mount")
  debug("Mounts:\n%s", out)
  _, out = getstatusoutput("df")
  debug("Disk free:\n%s", out)
  for f in ["/etc/lsb-release", "/etc/redhat-release", "/etc/os-release"]:
    err, out = getstatusoutput("cat " + f)
    if not err:
      debug("%s:\n%s", f, out)


# ── Runner environment checks ──────────────────────────────────────────────────

# The system package of a host tool bits uses: (rpm-based, Debian-based) names.
_HOST_PACKAGES = {"git": ("git", "git"), "patch": ("patch", "patch"), "c++": ("gcc-c++", "g++")}


def install_hint(tool: str) -> str:
  """How to install the host tool *tool* (git, patch, c++) with this system's packages."""
  if sys.platform == "darwin":
    return "install the Xcode Command Line Tools: xcode-select --install"
  rpm, deb = _HOST_PACKAGES.get(tool, (tool, tool))
  sudo = "sudo " if os.geteuid() else ""
  for manager, name in (("dnf", rpm), ("yum", rpm), ("zypper", rpm), ("apt-get", deb)):
    if shutil.which(manager):
      return "install it with: %s%s install %s" % (sudo, manager, name)
  return "install %s with the system's package manager" % ("a C++ compiler" if tool == "c++" else tool)


def _check_host_tool(tool: str) -> Tuple[str, str]:
  """PASS if *tool* is on PATH, FAIL otherwise."""
  found = shutil.which(tool)                    # not `which`: minimal images have none
  if found:
    return PASS, found
  return FAIL, "%s not found on PATH; %s" % (tool, install_hint(tool))


def _check_compiler() -> Tuple[str, str]:
  """PASS if a C++ compiler is available."""
  for cxx in ("c++", "g++", "clang++"):
    found = shutil.which(cxx)
    if found:
      return PASS, found
  return FAIL, "no C++ compiler (c++, g++, clang++) found on PATH; %s" % install_hint("c++")


def _check_docker_daemon() -> Tuple[str, str]:
  """PASS if the container engine (docker or podman) answers."""
  from bits.container_engine import engine
  err, out = getstatusoutput(engine() + " info --format '{{.ServerVersion}}'")
  if err:   # podman (also behind `docker`) has its version elsewhere
    err, out = getstatusoutput(engine() + " info --format '{{.Version.Version}}'")
  if not err and out.strip():
    return PASS, "%s running (server version %s)" % (engine(), out.strip())
  if err:
    return FAIL, "%s info failed — not running or not installed" % engine()
  return FAIL, "%s info returned unexpected output: %s" % (engine(), out[:120])


def _check_podman() -> Tuple[str, str]:
  """WARN if podman is missing (sandbox degrades to off); PASS if working."""
  err_which, _ = getstatusoutput(["which", "podman"])
  if err_which:
    return WARN, "podman not found; --sandbox=podman (without --docker) is unavailable"
  # Confirm user namespaces work by running a trivial container.
  err_run, out_run = getstatusoutput("podman run --rm --quiet busybox true")
  if not err_run:
    return PASS, "podman functional; sandbox mode available"
  # Distinguish 'image not found' (pull needed) from permission problems.
  if "permission" in out_run.lower() or "unshare" in out_run.lower():
    return FAIL, "podman found but user namespaces appear disabled: %s" % out_run[:200]
  # Image not cached — that is fine; sandbox can still work.
  return WARN, "podman found but test container failed (image may need pulling): %s" % out_run[:120]


def _check_qemu_binfmt(arch: str) -> Tuple[str, str]:
  """Check whether a QEMU binfmt handler is registered for *arch*.

  *arch* is a bits architecture string such as ``slc9_aarch64``.  We derive
  the QEMU interpreter name from it (e.g. ``qemu-aarch64``) and look for a
  matching entry under ``/proc/sys/fs/binfmt_misc/``.
  """
  _bits_to_qemu = {
      "aarch64": "qemu-aarch64",
      "arm64":   "qemu-aarch64",
      "ppc64le": "qemu-ppc64le",
      "s390x":   "qemu-s390x",
      "riscv64": "qemu-riscv64",
  }
  # Derive the QEMU interpreter name from the bits arch string.
  qemu_name = None
  for key, val in _bits_to_qemu.items():
    if key in arch:
      qemu_name = val
      break

  if qemu_name is None:
    return SKIP, "no QEMU handler needed for %s (native or unsupported)" % arch

  binfmt_dir = "/proc/sys/fs/binfmt_misc"
  if not os.path.isdir(binfmt_dir):
    return SKIP, "/proc/sys/fs/binfmt_misc not present (not Linux or not mounted)"

  handler_path = os.path.join(binfmt_dir, qemu_name)
  if os.path.exists(handler_path):
    try:
      with open(handler_path) as fh:
        content = fh.read()
      if "enabled" in content:
        return PASS, "%s binfmt handler registered and enabled" % qemu_name
      return WARN, "%s binfmt handler registered but disabled" % qemu_name
    except OSError:
      pass
  return FAIL, (
      "%s binfmt handler not registered — cross-compilation for %s will not work.\n"
      "  Register with: docker run --rm --privileged multiarch/qemu-user-static --reset -p yes" % (qemu_name, arch)
  )


def _check_macos_clt() -> Tuple[str, str]:
  """macOS: verify the Xcode Command Line Tools (clang + SDK) actually work.

  SKIP on non-Darwin.  On Darwin, ``xcode-select -p`` must resolve to an
  installed developer dir AND a trivial C program must compile with ``cc``
  (catches a broken/partial install or a missing SDK).
  """
  if sys.platform != "darwin":
    return SKIP, "not macOS"
  err_xs, out_xs = getstatusoutput("xcode-select -p")
  if err_xs:
    return FAIL, ("Xcode Command Line Tools not installed.\n"
                  "  Install with: xcode-select --install")
  # Confirm clang/SDK can actually build something.
  err_cc, out_cc = getstatusoutput(
      "printf 'int main(void){return 0;}\\n' | cc -xc - -o /dev/null")
  if err_cc:
    return FAIL, ("Xcode Command Line Tools present (%s) but cc cannot "
                  "compile — SDK may be missing or broken:\n  %s\n"
                  "  Try: xcode-select --install" % (out_xs.strip(), out_cc[:200]))
  return PASS, "Xcode Command Line Tools functional (%s)" % out_xs.strip()


def _check_xquartz() -> Tuple[str, str]:
  """macOS: WARN if XQuartz headers/libs are absent under /opt/X11.

  SKIP on non-Darwin.  X11/GL-dependent packages build against XQuartz on
  macOS; ROOT uses the native Cocoa backend and does not need it, so a
  missing XQuartz is a warning rather than a failure.
  """
  if sys.platform != "darwin":
    return SKIP, "not macOS"
  if os.path.isdir("/opt/X11/include"):
    return PASS, "XQuartz present (/opt/X11)"
  return WARN, ("XQuartz not found under /opt/X11 — X11/GL packages will fail "
                "to build (ROOT's Cocoa backend is unaffected).\n"
                "  Install with: brew install --cask xquartz")


def _find_brewfile(args) -> str:
  """Return the first existing Brewfile path among conventional locations."""
  candidates = []
  cfg = getattr(args, "configDir", "") or ""
  # `bits brew` / `bits build --brew` write <work-dir>/<arch>/Brewfile; check it
  # first, then the hand-kept locations next to the recipes.
  arch = getattr(args, "architecture", "") or ""
  if arch:
    from bits.brew import default_brewfile_path
    candidates.append(default_brewfile_path(getattr(args, "workDir", "") or "sw", arch))
  for base in (cfg, ".", os.path.join(cfg, "..", "stacks.bits")):
    candidates.append(os.path.join(base, "macos", "Brewfile"))
    candidates.append(os.path.join(base, "Brewfile"))
  for path in candidates:
    if os.path.isfile(path):
      return path
  return ""


def _check_brewfile(args) -> Tuple[str, str]:
  """macOS: verify the generated Brewfile's formulae are installed.

  SKIP on non-Darwin or when no Brewfile is found.  Runs `brew bundle check`
  so the report mirrors what `bits build --brew` (or a fresh-Mac onboarding
  `brew bundle`) would need.  Missing Homebrew is a WARN, not a FAIL — a stack
  may not use any Homebrew-sourced packages.
  """
  if sys.platform != "darwin":
    return SKIP, "not macOS"
  brewfile = _find_brewfile(args)
  if not brewfile:
    return SKIP, "no Brewfile found"
  if getstatusoutput("command -v brew")[0]:
    return WARN, ("Homebrew not installed but a Brewfile is present (%s).\n"
                  "  Install Homebrew (https://brew.sh), then: "
                  "brew bundle --file %s" % (brewfile, brewfile))
  err, out = getstatusoutput("brew bundle check --file %s" % brewfile)
  if err:
    return WARN, ("Brewfile not fully satisfied (%s):\n  %s\n"
                  "  Install the missing formulae with: brew bundle --file %s\n"
                  "  or build with --brew to install on demand."
                  % (brewfile, out.strip()[:300], brewfile))
  return PASS, "Brewfile satisfied (%s)" % brewfile


def _check_cvmfs_repo(repo_path: str) -> Tuple[str, str]:
  """PASS if *repo_path* exists and contains at least one entry."""
  if not os.path.isdir(repo_path):
    return FAIL, "directory does not exist: %s" % repo_path
  try:
    entries = os.listdir(repo_path)
  except PermissionError as exc:
    return FAIL, "cannot list %s: %s" % (repo_path, exc)
  if entries:
    return PASS, "%s accessible (%d entries)" % (repo_path, len(entries))
  return WARN, "%s is mounted but appears empty" % repo_path


def _check_work_dir(work_dir: str) -> Tuple[str, str]:
  """WARN when *work_dir* is not there, FAIL when it is not a directory or cannot be
  written. It is not created for bits doctor (with PACKAGE, loading the provider
  repositories then makes it)."""
  path = os.path.abspath(work_dir)
  if not os.path.exists(path):
    return WARN, ("%s does not exist: a build creates it. If your builds are in another "
                  "directory, name it with -w or BITS_WORK_DIR" % path)
  if not os.path.isdir(path):
    return FAIL, "%s is not a directory" % path
  if not os.access(path, os.W_OK | os.X_OK):
    return FAIL, "%s cannot be written by this user" % path
  return PASS, path


def _check_disk_space(work_dir: str, min_free_gib: float = 10.0) -> Tuple[str, str]:
  """WARN if free space in *work_dir* is below *min_free_gib* GiB."""
  try:
    # A work directory that is not there yet: the space where it will be made.
    target = os.path.abspath(work_dir)
    while not os.path.isdir(target) and target != os.path.dirname(target):
      target = os.path.dirname(target)
    usage = shutil.disk_usage(target)
    free_gib  = usage.free  / (1024 ** 3)
    total_gib = usage.total / (1024 ** 3)
    detail = "%.1f GiB free of %.1f GiB on %s" % (free_gib, total_gib, target)
    if free_gib >= min_free_gib:
      return PASS, detail
    return WARN, "low disk space — %s (minimum recommended: %.0f GiB)" % (detail, min_free_gib)
  except Exception as exc:
    return WARN, "cannot determine disk usage for %s: %s" % (work_dir, exc)


def check_read_store(url: str, args) -> Tuple[str, str]:
  """_check_store of a read store; a site default that cannot be reached is a
  WARN: a build without --remote-store then goes on without it."""
  status, detail = _check_store(url, getattr(args, "insecure", False))
  if status == FAIL and url and not getattr(args, "remoteStoreExplicit", True):
    return WARN, detail + " (the site's default read store; builds go on without it)"
  return status, detail


def _check_store(url: str, insecure: bool = False) -> Tuple[str, str]:
  """Check remote-store reachability.

  * ``https://`` → HTTP HEAD request.
  * ``s3://``    → check ``~/.s3cfg`` presence.
  * ``b3://``    → check ``AWS_ACCESS_KEY_ID`` env var.
  * ``rsync://`` → SKIP (network check not practical without credentials).
  * empty        → SKIP.
  """
  if not url:
    return SKIP, "no remote store configured"

  if url.startswith("https://") or url.startswith("http://"):
    ctx = None
    if insecure:
      ctx = ssl.create_default_context()
      ctx.check_hostname = False
      ctx.verify_mode = ssl.CERT_NONE
    try:
      req = urllib.request.Request(url, method="HEAD")
      with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
        return PASS, "HTTP %d  %s" % (resp.status, url)
    except urllib.error.HTTPError as exc:
      # 403/404 on HEAD is common for object-store buckets — they are
      # reachable but the root URL may require auth.  Treat as WARN.
      if exc.code in (403, 404):
        return WARN, "HTTP %d (store reachable but root listing denied): %s" % (exc.code, url)
      return FAIL, "HTTP %d: %s" % (exc.code, url)
    except Exception as exc:
      return FAIL, "cannot reach store %s: %s" % (url, exc)

  if url.startswith("s3://"):
    s3cfg = expanduser("~/.s3cfg")
    if os.path.isfile(s3cfg):
      return PASS, "~/.s3cfg present for s3:// store %s" % url
    return WARN, "s3:// store configured but ~/.s3cfg not found: %s" % url

  if url.startswith("b3://"):
    from bits.store.sync import s3_settings
    if s3_settings(url[5:].split("/", 1)[0])["access_key"]:
      return PASS, "S3 credentials set for b3:// store %s" % url
    return WARN, "b3:// store configured but no S3 credentials for it: %s" % url

  if url.startswith("rsync://"):
    return SKIP, "rsync:// store connectivity check not supported; assumed reachable: %s" % url

  return SKIP, "unrecognised store scheme; skipping connectivity check: %s" % url


# ── Store tarball probe (--check-store mode) ───────────────────────────────────

def _probe_in_stores(spec: dict, arch: str, store_urls: str,
                     insecure: bool = False) -> Tuple[str, str]:
  """_probe_tarball_in_store over every store of a comma-separated list, in
  order: the first that has the tarball, else the first store's answer."""
  from bits.store.sync import store_urls as _split
  urls = _split(store_urls) or [""]
  results = [(url, _probe_tarball_in_store(spec, arch, url, insecure)) for url in urls]
  for url, (status, detail) in results:
    if status == PASS:
      return status, detail + ("  in %s" % url if len(urls) > 1 else "")
  return results[0][1]


def _probe_tarball_in_store(spec: dict, arch: str, store_url: str,
                             insecure: bool = False) -> Tuple[str, str]:
  """Probe whether a pre-built tarball for *spec* is available in the remote store.

  Supports:
  * ``https://`` / ``http://`` — HTTP HEAD request for the tarball path.
  * Local directory path starting with ``/``  — ``os.path.isfile`` check.
  * Everything else (rsync://, s3://, b3://) — SKIP (credentials needed).

  Returns ``(status, detail)``.
  """
  remote_hashes = spec.get("remote_hashes") or []
  if not remote_hashes:
    return WARN, "hash not computed for %s (commit ref unknown; see 'bits status --check-store')" % spec["package"]

  pkg_arch = effective_arch(spec, arch)
  pkg      = spec["package"]
  tarball  = tarball_name(spec, pkg_arch)

  for h in remote_hashes:
    store_path = "%s/%s" % (resolve_store_path(pkg_arch, h), tarball)

    if store_url.startswith("http"):
      url = "%s/%s" % (store_url.rstrip("/"), store_path)
      ctx = None
      if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
      try:
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
          if resp.status < 400:
            return PASS, "available: %s  (hash %s)" % (tarball, h[:16])
      except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):
          continue   # not found at this hash — try next
        return WARN, "HTTP %d probing store for %s: %s" % (exc.code, pkg, url[:80])
      except Exception as exc:
        return WARN, "store probe failed for %s: %s" % (pkg, exc)

    elif store_url.startswith("/"):
      full_path = os.path.join(store_url, store_path)
      if os.path.isfile(full_path):
        return PASS, "available: %s  (hash %s)" % (tarball, h[:16])

    else:
      return SKIP, "store scheme not probeable without credentials — %s" % store_url[:60]

  return FAIL, "not in store — will build from source: %s" % tarball


def _run_check_store_checks(args, specs: dict, own: set,
                             always_built: set) -> List[CheckResult]:
  """Probe the remote store for each package bits would build.

  Populates ``commit_hash`` (best-effort: tag string for tagged releases,
  "0" for branch builds, as doctor does not fetch) then calls ``store_hashes``
  in topological order before probing each target package.

  Returns ``[(name, status, detail), ...]``.
  """
  # Lazy import — bits.build.run is heavy (jinja2, analytics, slow init).
  from bits.hashing import store_hashes

  store_url = (getattr(args, "remote_store", "") or "").rstrip("/")
  arch      = getattr(args, "architecture", "")
  insecure  = getattr(args, "insecure", False)

  if not store_url:
    return [("remote store", SKIP,
             "no --remote-store configured; cannot check store availability")]

  # Populate commit_hash for each spec that lacks one.
  # For tagged releases this is exact; for branch builds it is approximate
  # (use 'bits status --check-store', which fetches, for accurate hashes).
  hash_approx = False
  for pkg, spec in specs.items():
    if "commit_hash" not in spec:
      tag = spec.get("tag", "")
      if tag:
        spec["commit_hash"] = tag
      else:
        spec["commit_hash"] = "0"
        hash_approx = True

  # Compute all hashes in topological order (specs is insertion-ordered,
  # dependencies before dependents, as returned by get_package_list).
  for pkg in list(specs.keys()):
    try:
      store_hashes(pkg, specs, consider_relocation=False)
    except Exception:
      pass  # leave spec without remote_hashes; probe will WARN

  targets: List[CheckResult] = []
  for pkg in specs:  # topological order — preserves readability in output
    if pkg not in own and pkg not in always_built:
      continue
    spec   = specs[pkg]
    status, detail = _probe_in_stores(spec, arch, store_url, insecure)
    targets.append((pkg, status, detail))

  if not targets:
    return [("(nothing to build)", SKIP,
             "all packages satisfied from the system — nothing to look up in the store")]

  if hash_approx:
    targets.insert(0, (
        "(note)", WARN,
        "Some commit hashes are approximate (branch builds; doctor does "
        "not fetch). Re-run 'bits status --check-store' "
        "for exact results.",
    ))

  return targets


# ── check-store output emitters ────────────────────────────────────────────────


# ── Runner check orchestration ─────────────────────────────────────────────────


def _check_prepub_health(url: str, insecure: bool = False) -> Tuple[str, str]:
  """Probe ``GET <url>/api/v1/health`` and verify the response contains ``"status":"ok"``.

  A PASS means cvmfs-prepub is reachable and healthy.
  A WARN means the endpoint was reachable but returned an unexpected status.
  A FAIL means the endpoint was not reachable (connection refused, DNS, etc.).
  """

  health_url = url.rstrip("/") + "/api/v1/health"
  ctx = None
  if insecure:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode    = ssl.CERT_NONE

  try:
    req  = urllib.request.Request(health_url, method="GET")
    resp = urllib.request.urlopen(req, context=ctx, timeout=10)
    body = resp.read().decode("utf-8", errors="replace")
    try:
      data = json.loads(body)
    except ValueError:
      return WARN, "health endpoint reachable but returned non-JSON: %s" % body[:120]
    status = data.get("status", "")
    if status == "ok":
      version = data.get("version", "")
      return PASS, "healthy%s  (%s)" % (("  v" + version) if version else "", health_url)
    return WARN, "health endpoint returned status=%r (expected 'ok')  (%s)" % (status, health_url)
  except urllib.error.URLError as exc:
    return FAIL, "cannot reach %s: %s" % (health_url, exc.reason)
  except Exception as exc:
    return FAIL, "error checking %s: %s" % (health_url, exc)


def _run_runner_checks(args) -> List[CheckResult]:
  """Run all environment checks and return a list of (name, status, detail)."""
  checks: List[CheckResult] = []

  # ── Basic tools ─────────────────────────────────────────────────────────
  git_status, git_detail = _check_host_tool("git")
  checks.append(("git", git_status, git_detail))

  # bits applies a recipe's patches itself, on the host, also for --docker builds.
  patch_status, patch_detail = _check_host_tool("patch")
  checks.append(("patch", patch_status, patch_detail))

  cxx_status, cxx_detail = _check_compiler()
  checks.append(("C++ compiler", cxx_status, cxx_detail))

  # ── Docker daemon ────────────────────────────────────────────────────────
  if getattr(args, "docker", False) or getattr(args, "runner", False):
    docker_status, docker_detail = _check_docker_daemon()
    checks.append(("docker daemon", docker_status, docker_detail))

    # ── QEMU binfmt for cross-compilation ────────────────────────────
    arch = getattr(args, "architecture", "")
    if arch:
      qemu_status, qemu_detail = _check_qemu_binfmt(arch)
      checks.append(("QEMU binfmt (%s)" % arch, qemu_status, qemu_detail))

  # ── Podman / sandbox ─────────────────────────────────────────────────────
  podman_status, podman_detail = _check_podman()
  checks.append(("podman (sandbox)", podman_status, podman_detail))

  # ── macOS developer toolchain (SKIP elsewhere) ───────────────────────────
  clt_status, clt_detail = _check_macos_clt()
  if clt_status != SKIP:
    checks.append(("Xcode Command Line Tools", clt_status, clt_detail))

  xq_status, xq_detail = _check_xquartz()
  if xq_status != SKIP:
    checks.append(("XQuartz (X11/GL)", xq_status, xq_detail))

  brewfile_status, brewfile_detail = _check_brewfile(args)
  if brewfile_status != SKIP:
    checks.append(("Homebrew Brewfile", brewfile_status, brewfile_detail))

  # ── CVMFS repos ──────────────────────────────────────────────────────────
  cvmfs_repos = list(getattr(args, "cvmfsRepos", None) or [])
  if not cvmfs_repos:
    # Fall back to $BITS_CVMFS_REPOS (comma-separated paths).
    rc_repos = os.environ.get("BITS_CVMFS_REPOS", "")
    if rc_repos:
      cvmfs_repos = [r.strip() for r in rc_repos.split(",") if r.strip()]
  for repo_path in cvmfs_repos:
    cvmfs_status, cvmfs_detail = _check_cvmfs_repo(repo_path)
    checks.append(("CVMFS %s" % repo_path, cvmfs_status, cvmfs_detail))

  # ── Disk space ───────────────────────────────────────────────────────────
  min_disk = float(getattr(args, "minDisk", None) or 10.0)
  work_dir = getattr(args, "workDir", "sw") or "sw"
  checks.append(("work directory", *_check_work_dir(work_dir)))
  disk_status, disk_detail = _check_disk_space(work_dir, min_disk)
  checks.append(("disk space (%s)" % work_dir, disk_status, disk_detail))

  # ── Remote store ─────────────────────────────────────────────────────────
  from bits.store.sync import store_urls
  insecure   = getattr(args, "insecure", False)
  reads = store_urls(getattr(args, "remote_store", ""))
  writes = [w for w in store_urls(getattr(args, "write_store", "")) if w not in reads]
  for url, label in [(u, "remote store") for u in reads or [""]] + \
                    [(u, "write store") for u in writes]:
    store_status, store_detail = (check_read_store(url.rstrip("/"), args) if label == "remote store"
                                  else _check_store(url.rstrip("/"), insecure))
    checks.append((label + (" " + url if len(reads) + len(writes) > 1 else ""),
                   store_status, store_detail))

  # ── cvmfs-prepub service (optional) ──────────────────────────────────────
  prepub_url = (getattr(args, "prepubUrl", "") or "").rstrip("/")
  if prepub_url:
    prepub_status, prepub_detail = _check_prepub_health(prepub_url, insecure)
    checks.append(("cvmfs-prepub service", prepub_status, prepub_detail))

  return checks


# ── Output emitters ────────────────────────────────────────────────────────────


# ── Main entry point ───────────────────────────────────────────────────────────
