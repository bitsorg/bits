# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""``bits doctor`` without packages: is this machine set up to run bits?

Checks the Python bits runs with and its modules, running as root, git, patch and a
compiler, the container engine (docker, or podman and its rootless setup), disk
space and the configured stores. Each check is PASS/WARN/FAIL/SKIP with a
one-line fix; any FAIL makes the exit code 1.
"""
import getpass
import importlib.util
import os
import re
import shutil
import subprocess
import sys

from bits.commands.doctor.checks import (
  PASS, FAIL, WARN, SKIP, _check_compiler, check_read_store,
  _check_disk_space, _check_host_tool, _check_store, _check_work_dir, install_hint)
from bits import site
from bits.install_hint import pip_install_hint

# (import name, pip name). yaml/requests/jinja2 are imported at startup, so bits
# cannot even reach doctor without them; listed for completeness.
_MODULES = [("yaml", "pyyaml"), ("requests", "requests"), ("distro", "distro"),
            ("jinja2", "jinja2")]
_SIGNING_MODULES = [("cryptography", "cryptography")]   # signed reuse; optional
_B3_MODULES = [("boto3", "boto3"), ("botocore", "botocore")]  # b3:// stores only

# `stat -f -c %T` names of file systems rootless podman storage cannot live on.
_NETWORK_FS = ("nfs", "afs", "cifs", "smb2", "ceph", "fuse", "fuseblk", "lustre", "gpfs")


def _run(cmd, timeout=30, stdout_only=False):
  """(returncode, output) of *cmd*; (127, message) if it cannot run."""
  try:
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout if stdout_only else p.stdout + p.stderr).strip()
  except (OSError, subprocess.SubprocessError) as exc:
    return 127, str(exc)


def check_python():
  v = "%d.%d.%d" % sys.version_info[:3]
  if sys.version_info < (3, 8):
    return FAIL, "%s is Python %s; bits needs 3.8 or newer" % (sys.executable, v)
  return PASS, "%s (Python %s)" % (sys.executable, v)


def check_modules(modules, missing_status):
  missing = [pip for mod, pip in modules if importlib.util.find_spec(mod) is None]
  if not missing:
    return PASS, "all present: %s" % ", ".join(mod for mod, _ in modules)
  return missing_status, "missing for %s: %s; %s" % (
      sys.executable, ", ".join(missing), pip_install_hint(missing))


def check_qrcode():
  """qrcode draws the QR code of bits login and approvals; without it they show the link."""
  if importlib.util.find_spec("qrcode") is not None:
    return PASS, "present: qrcode"
  return WARN, ("missing for %s: qrcode (optional: the link works without it); %s"
                % (sys.executable, pip_install_hint(["qrcode"])))


def check_site():
  """The site configuration files in effect, and where the main values come from."""
  found = site.files()
  if not found:
    return WARN, "no site configuration files in %s" % (site.directory() or "any site.d")
  keys = ("store.read", "store.operations", "store.s3_endpoint", "store.sources", "containers.registry",
          "containers.tag", "providers.url")
  values = ["%s=%s [%s]" % (k, site.get(k), os.path.basename(site.origin(k) or "?"))
            for k in keys if site.get(k) is not None]
  return PASS, "%s; %s" % (", ".join(found), "; ".join(values) or "no values")


def check_compiler():
  """A C++ compiler: needed to build on this machine, not in a container (--docker)."""
  status, detail = _check_compiler()
  if status == FAIL:
    return WARN, detail + " (needed to build on this machine, not with --docker)"
  return status, detail


def _modulecmd_candidates():
  """Where the launcher looks for modulecmd, in its order: bits' own runtime,
  PATH, beside envml (Environment Modules >= 4), Homebrew's."""
  pkg = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # .../bits
  bits_dir = os.path.dirname(pkg)                     # installed: the package is beside bits
  if os.path.basename(bits_dir) == "src":
    bits_dir = os.path.dirname(bits_dir)              # a checkout: src/bits
  yield os.path.join(bits_dir, "runtime", "bin", "modulecmd")
  yield shutil.which("modulecmd")
  envml = shutil.which("envml")
  if envml:
    yield os.path.join(os.path.dirname(envml), "..", "libexec", "modulecmd-compat")
  if shutil.which("brew"):                            # slow: only when nothing else is found
    try:
      p = subprocess.run(["brew", "--prefix", "modules"], capture_output=True, text=True, timeout=30)
      if p.returncode == 0 and p.stdout.strip():
        yield os.path.join(p.stdout.strip(), "libexec", "modulecmd-compat")
    except (OSError, subprocess.TimeoutExpired):
      pass


def find_modulecmd():
  """modulecmd as the launcher finds it, or None."""
  return next((f for f in _modulecmd_candidates()
               if f and os.path.isfile(f) and os.access(f, os.X_OK)), None)


def check_environment_modules():
  """modulecmd: the module commands (enter, load, setenv, ...) need it; a build and q do not."""
  found = find_modulecmd()
  if found:
    return PASS, os.path.normpath(found)
  return WARN, ("Environment Modules (modulecmd) not found: the module commands (bits enter, "
                "load, setenv, ...) need it, a build and bits q do not; %s"
                % install_hint("modulecmd"))


def check_root():
  if os.geteuid() != 0:
    return PASS, "running as %s" % getpass.getuser()
  return WARN, ("running as root: packages installed with pip --user are not "
                "visible, and files in the work dir end up owned by root. Run "
                "bits as your own user (no sudo).")


def _has_subids(path, user, uid):
  try:
    with open(path) as f:
      return any(line.split(":", 1)[0] in (user, str(uid)) for line in f)
  except OSError:
    return False


def check_container_engine():
  """Checks for the container engine (docker, podman behind it, or podman)."""
  from bits.args import _is_rootless_podman, _rootless_podman_controllers
  from bits.container_engine import engine as container_engine
  cmd = container_engine()
  if not shutil.which(cmd):
    return [("container engine", SKIP, "%s not found (only needed for --docker builds)" % cmd)]
  _, version = _run([cmd, "--version"], stdout_only=True)   # not podman-docker's banner
  podman = cmd == "podman" or "podman" in version.lower()
  engine = "podman" if podman else "docker"
  checks = []
  rc, out = _run([cmd, "info"], timeout=60)
  if rc:
    checks.append(("container engine", WARN, "%s does not respond (needed for --docker "
                   "builds): %s" % (engine, out.splitlines()[-1] if out else "no output")))
  else:
    checks.append(("container engine", PASS, version.splitlines()[0] if version else engine))
  rootless = podman and _is_rootless_podman()
  if rootless:
    user, uid = getpass.getuser(), os.getuid()
    ctrls = _rootless_podman_controllers()
    if ctrls is None:
      checks.append(("podman resource limits", SKIP, "cgroup controllers not readable"))
    else:
      missing = [c for c in ("cpuset", "memory") if c not in ctrls]
      if not ctrls:
        checks.append(("podman resource limits", WARN,
                       "no systemd user session for %s (su, or ssh without lingering): "
                       "podman cannot apply any limit, bits builds without them. Log in "
                       "directly, or run 'loginctl enable-linger %s'." % (user, user)))
      elif missing:
        checks.append(("podman resource limits", WARN,
                       "controller(s) %s not delegated to %s: bits builds without those "
                       "limits. To enable (root): put '[Service]' and 'Delegate=cpu cpuset "
                       "io memory pids' in /etc/systemd/system/user@.service.d/"
                       "delegate.conf, run 'systemctl daemon-reload', log in again."
                       % (", ".join(missing), user)))
      else:
        checks.append(("podman resource limits", PASS, "cpuset and memory delegated"))
    no_ids = [f for f in ("/etc/subuid", "/etc/subgid") if not _has_subids(f, user, uid)]
    if no_ids and shutil.which("getsubids"):
      no_ids = [f for f in no_ids
                if _run(["getsubids"] + (["-g"] if f.endswith("gid") else []) + [user])[0]]
    if no_ids:
      checks.append(("podman subordinate ids", FAIL,
                     "no range for %s in %s: rootless podman cannot unpack images. "
                     "Ask an admin, e.g.: usermod --add-subuids 100000-165535 "
                     "--add-subgids 100000-165535 %s" % (user, " and ".join(no_ids), user)))
    else:
      checks.append(("podman subordinate ids", PASS, "%s has subuid/subgid ranges" % user))
    rc, root = _run(["podman", "info", "--format", "{{.Store.GraphRoot}}"], stdout_only=True)
    if rc or not root:
      checks.append(("podman storage", WARN, "podman info failed (storage on AFS/NFS is a "
                     "common cause): %s" % (root.splitlines()[-1] if root else "no output")))
    else:
      rc, fstype = _run(["stat", "-f", "-c", "%T", root], stdout_only=True)
      if fstype in _NETWORK_FS:
        checks.append(("podman storage", FAIL,
                       "%s is on %s, which rootless podman cannot use: set graphroot "
                       "to a local disk in ~/.config/containers/storage.conf" % (root, fstype)))
      elif rc or not fstype or fstype.startswith("UNKNOWN"):
        checks.append(("podman storage", WARN, "%s: file system type unknown (%s); it must "
                       "be a local disk" % (root, fstype or "stat failed")))
      else:
        checks.append(("podman storage", PASS, "%s (%s)" % (root, fstype)))
  if shutil.which("getenforce"):
    _, mode = _run(["getenforce"])
    if mode.strip() == "Enforcing" and rootless:
      checks.append(("SELinux", PASS, "Enforcing; bits turns off SELinux labels for its "
                     "podman containers"))
    else:
      checks.append(("SELinux", PASS, mode.strip() or "unknown"))
  return checks


def check_s3cmd_store(url):
  """s3:// stores are accessed with s3cmd and ~/.s3cfg."""
  if not shutil.which("s3cmd"):
    return FAIL, "%s: s3cmd not found (s3:// stores use s3cmd; b3:// uses boto3)" % url
  if not os.path.isfile(os.path.expanduser("~/.s3cfg")):
    return FAIL, "%s: ~/.s3cfg not found (run 's3cmd --configure')" % url
  return PASS, "%s: s3cmd and ~/.s3cfg present" % url


def check_s3_store(url, args, label):
  """Credentials and bucket access for a b3:// (boto3) store."""
  from bits.store.sync import resolve_and_export_s3_config, s3_client, s3_settings
  resolve_and_export_s3_config(getattr(args, "s3Endpoint", None),
                               getattr(args, "s3AccessKey", None),
                               getattr(args, "s3SecretKey", None),
                               getattr(args, "s3Region", None),
                               getattr(args, "s3AddressingStyle", None))
  bucket = url[len("b3://"):].split("/", 1)[0]
  settings = s3_settings(bucket)
  if not (settings["access_key"] and settings["secret_key"]):
    key = "BITS_S3_%s_" % re.sub(r"[^A-Za-z0-9]", "_", bucket).upper()
    return FAIL, ("%s: no S3 credentials. Set %sACCESS_KEY_ID and %sSECRET_ACCESS_KEY "
                  "(or a [%s] section in ~/.bits/s3keys) for this bucket, or "
                  "AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, --s3-access-key/"
                  "--s3-secret-key or ~/.bits/s3keys for all" % (url, key, key, bucket))
  if importlib.util.find_spec("boto3") is None:
    return FAIL, "%s: boto3 missing; %s" % (url, pip_install_hint(["boto3"]))
  try:
    # Short timeouts and a single retry: this is a check, not a transfer.
    s3_client(settings, connect_timeout=10, read_timeout=10,
              retries={"max_attempts": 1}).head_bucket(Bucket=bucket)
  except Exception as exc:   # botocore ClientError, endpoint or network errors
    return FAIL, "%s: bucket not accessible with these credentials (%s)" % (url, exc)
  return PASS, "%s: credentials found, bucket accessible (%s)" % (url, label)


def run_setup_checks(args):
  from bits.store.sync import store_urls
  reads = [u.rstrip("/") for u in store_urls(getattr(args, "remote_store", ""))]
  writes = [u.rstrip("/") for u in store_urls(getattr(args, "write_store", ""))]
  b3 = any(u.startswith("b3://") for u in reads + writes)
  checks = [
    ("python", *check_python()),
    ("python modules", *check_modules(_MODULES, FAIL)),
    ("python modules (signing)", *check_modules(_SIGNING_MODULES, WARN)),
    ("python modules (b3:// store)", *check_modules(_B3_MODULES, FAIL if b3 else WARN)),
    ("python modules (login QR code)", *check_qrcode()),
    ("site configuration", *check_site()),
    ("user", *check_root()),
    ("git", *_check_host_tool("git")),
    ("patch", *_check_host_tool("patch")),          # bits patches sources on the host, also for --docker
    ("C++ compiler", *check_compiler()),
    ("Environment Modules", *check_environment_modules()),
  ]
  checks += check_container_engine()
  work_dir = getattr(args, "workDir", "sw") or "sw"
  checks.append(("work directory", *_check_work_dir(work_dir)))
  checks.append(("disk space (%s)" % work_dir,
                 *_check_disk_space(work_dir, float(getattr(args, "minDisk", None) or 10.0))))
  stores = [(u, "read store") for u in reads] + \
           [(u, "write store") for u in writes if u not in reads]
  for url, label in stores:
    label = label + (" " + url if len(stores) > 1 else "")
    if url.startswith("b3://"):
      checks.append((label, *check_s3_store(url, args, label)))
    elif url.startswith("s3://"):
      checks.append((label, *check_s3cmd_store(url)))
    elif label.startswith("read store"):
      checks.append((label, *check_read_store(url, args)))
    else:
      checks.append((label, *_check_store(url, getattr(args, "insecure", False))))
  if not stores:
    checks.append(("stores", SKIP, "no --remote-store / --write-store configured"))
  return checks
