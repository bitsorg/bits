import fcntl
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from os.path import abspath, dirname, join, relpath

from bits.errors import BitsError
from bits.log import banner, warning

SAFE = re.compile(r"^[A-Za-z0-9_+][A-Za-z0-9._+-]*$")


def run(cmd, **kw):
  try:
    return subprocess.run(cmd, check=True, **kw)
  except (OSError, subprocess.CalledProcessError) as e:
    sys.stderr.write(getattr(e, "stderr", None) or "")    # output: the tool's own
    raise BitsError("%s failed: %s" % (cmd[0], e)) from e


def check_safe(pkg):
  for k in ("pkg_family", "name", "version", "revision", "hash", "effective_architecture"):
    if pkg.get(k) and not SAFE.match(str(pkg[k])):
      raise BitsError("%s has an unsafe %s: %r" % (pkg.get("name"), k, pkg[k]))


def clean(text):
  return re.sub(r"[^A-Za-z0-9._+]", "_", text) or "0"


def version_dir(pkg):
  return pkg["version"] + ("-" + pkg["revision"] if pkg.get("revision") else "")


def work_path(pkg):
  parts = [pkg["effective_architecture"], pkg.get("pkg_family"), pkg["name"], version_dir(pkg)]
  return "/".join(p for p in parts if p)


def rpm_path(pkg):
  parts = [pkg.get("pkg_family"), pkg["name"], "%s-%s" % (pkg["version"], pkg["hash"][:12]),
           pkg["effective_architecture"]]
  return "/".join(p for p in parts if p)


def release_path(view, pkg):
  parts = [view, pkg.get("pkg_family"), pkg["name"], pkg["version"], pkg["effective_architecture"]]
  return "/".join(p for p in parts if p)


def rpm_name(pkg):
  return "%s-%s_%s_%s" % (clean(pkg["name"]), pkg["hash"][:12], clean(pkg["version"]),
                          clean(pkg["effective_architecture"]))


def read_meta(root):
  try:
    with open(join(root, ".meta.json")) as f:
      meta = json.load(f)
  except (OSError, ValueError):
    return None
  pkg = meta.get("package") if isinstance(meta, dict) else None
  needed = ("name", "version", "hash", "effective_architecture")
  return meta if isinstance(pkg, dict) and all(pkg.get(k) for k in needed) else None


def dependencies(meta, kind):
  deps = ((meta.get("dependencies") or {}).get(kind) or {}).get("runtime") or []
  return list({d["hash"]: d for d in deps if d.get("name") and d.get("hash")}.values())


def stage(root, meta, prefix, top):
  from bits.cvmfs.publish import _pkginfo, relocate_dependencies

  pkg = meta["package"]
  pkgs = [pkg] + dependencies(meta, "recursive")
  dest = join(top, "root" + prefix, rpm_path(pkg))
  shutil.copytree(root, dest, symlinks=True)

  work_dir = _pkginfo(root)[0]
  targets = {"%s/%s" % (work_dir, work_path(p)): "%s/%s" % (prefix, rpm_path(p)) for p in pkgs}
  targets["%s/INSTALLROOT/%s/%s" % (work_dir, pkg["hash"], work_path(pkg))] = "%s/%s" % (
    prefix, rpm_path(pkg))
  leftover = relocate_dependencies(dest, targets)
  if leftover:
    warning("%s %s: %s still name %s", pkg["name"], version_dir(pkg), ", ".join(leftover),
            work_dir)

  init = join(dest, "etc", "profile.d", "init.sh")
  with open(init) as f:
    text = f.read()
  for p in pkgs:
    old = "/".join(work_path(p).split("/")[1:])
    new = '"%s/%s"' % (prefix, rpm_path(p))
    text = re.sub(r'"\$WORK_DIR/[^"]*"/%s(?![\w.+~-])' % re.escape(old), lambda _: new, text)
  text = re.sub(r'^.*"\$WORK_DIR/[^"]*"/\S*/etc/profile\.d/init\.sh.*\n', "", text, flags=re.M)
  with open(init, "w") as f:
    f.write(text)
  for name in ("init.sh", ".bits-pkginfo"):
    path = join(dest, "etc", "profile.d", name)
    if work_dir and os.path.isfile(path):
      with open(path) as f:
        text = f.read().replace(work_dir, prefix)
      with open(path, "w") as f:
        f.write(text)


def stage_view(view, packages, prefix, top):
  base = join(top, "root" + prefix)
  for _, m in packages:
    link = join(base, release_path(view, m["package"]))
    if os.path.lexists(link):
      raise BitsError("two builds of %s %s in the %s view"
                      % (m["package"]["name"], m["package"]["version"], view))
    os.makedirs(dirname(link), exist_ok=True)
    os.symlink(relpath(join(base, rpm_path(m["package"])), dirname(link)), link)


def tag_value(value):
  return " ".join(str(value).split()).replace("%", "%%")


def home_url(pkg):
  for url in (pkg.get("url"), pkg.get("homepage"), pkg.get("source")):
    if isinstance(url, str) and url.startswith(("https://", "http://")):
      return tag_value(url)
  return None


def spec(meta, prefix, root):
  pkg = meta["package"]
  path = rpm_path(pkg)
  description = tag_value(pkg.get("description") or "")
  url = home_url(pkg)
  lines = [
    "%define debug_package %{nil}",
    "%define __os_install_post %{nil}",
    "%define __arch_install_post %{nil}",
    "%define _build_id_links none",
    "Name: " + rpm_name(pkg),
    "Version: " + clean(pkg["version"]),
    "Release: " + clean(pkg["revision"]),
    "Summary: " + (description or "%s built by bits" % rpm_name(pkg)),
    "License: " + (tag_value(pkg.get("license") or "") or "NOASSERTION"),
    "Prefix: " + prefix,
    "AutoReqProv: no",
  ]
  if url:
    lines.append("URL: " + url)
  if pkg["effective_architecture"] == "share":
    lines.append("BuildArch: noarch")
  lines += ["Requires: " + rpm_name(d) for d in dependencies(meta, "direct")]
  lines.append("%description")
  if description:
    lines.append(description.rstrip(".") + ".")
  lines += [
    "Source %s/%s/etc/profile.d/init.sh to use it." % (prefix, path),
    "%install",
    "mkdir -p %{buildroot}",
    'cp -a "%s/." %%{buildroot}' % root,
    "%post",
    'if [ "$RPM_INSTALL_PREFIX" != "%s" ]; then' % prefix,
    '  cd "$RPM_INSTALL_PREFIX/%s" && xargs -r -d "\\n" sed -i "s|%s/|$RPM_INSTALL_PREFIX/|g"'
    ' < etc/profile.d/.bits-relocate' % (path, prefix),
    "fi",
    "%postun",
    'if [ "$1" = 0 ] && cd "${RPM_INSTALL_PREFIX:-%s}"; then' % prefix,
    '  rm -rf "%s"' % path,
    '  rmdir -p --ignore-fail-on-non-empty "%s" || :' % dirname(path),
    "fi",
    "%files",
    "%defattr(-,root,root,-)",
    '"%s/%s"' % (prefix, path),
  ]
  return "\n".join(lines) + "\n"


def view_spec(view, meta, packages, prefix, root):
  pkg = meta["package"]
  lines = [
    "Name: bits-view-%s_%s" % (clean(view), clean(pkg["effective_architecture"])),
    "Version: " + time.strftime("%Y%m%d%H%M%S"),
    "Release: " + pkg["hash"][:12],
    "Summary: the %s view, built by bits" % clean(view),
    "License: NOASSERTION",
    "BuildArch: noarch",
    "Prefix: " + prefix,
  ]
  lines += ["Requires: " + rpm_name(m["package"]) for _, m in packages]
  lines += [
    "%description",
    "Every package of the %s view, linked from %s/%s." % (clean(view), prefix, view),
    "%install",
    "mkdir -p %{buildroot}",
    'cp -a "%s/." %%{buildroot}' % root,
    "%files",
    "%defattr(-,root,root,-)",
    '"%s/%s"' % (prefix, view),
  ]
  return "\n".join(lines) + "\n"


def rpmbuild(text, top, out):
  spec_file = join(top, "package.spec")
  with open(spec_file, "w") as f:
    f.write(text)
  run(["rpmbuild", "--quiet", "-bb", "--define", "_topdir " + top, spec_file])
  made = glob.glob(join(top, "RPMS", "*", "*.rpm"))
  if len(made) != 1:
    raise BitsError("rpmbuild made %d RPMs instead of 1" % len(made))
  return shutil.move(made[0], join(out, os.path.basename(made[0])))


def fetch(dep, stores, into):
  from bits.cvmfs.publish import fetch_store_tarball

  spec = {"package": dep["name"], "version": dep["version"], "revision": dep.get("revision"),
          "hash": dep["hash"]}
  banner("Fetching %s %s from %s", dep["name"], version_dir(dep), ", ".join(stores))
  tarball = fetch_store_tarball(spec, stores, dep["effective_architecture"], join(into, "store"))
  if not tarball:
    return None, None
  unpacked = join(into, "unpacked")
  os.makedirs(unpacked, exist_ok=True)
  run(["tar", "-xzf", tarball, "-C", unpacked])
  os.remove(tarball)
  root = join(unpacked, work_path(dep))
  return root, read_meta(root)


def build(root, meta, prefix, out):
  banner("Making the RPM of %s %s", meta["package"]["name"], version_dir(meta["package"]))
  with tempfile.TemporaryDirectory(prefix="bits-rpm-") as top:
    stage(root, meta, prefix, top)
    return rpmbuild(spec(meta, prefix, join(top, "root")), top, out)


def repo_file(url, signed):
  lines = ["[bits]", "name=bits", "baseurl=" + url, "enabled=1",
           "gpgcheck=%d" % signed, "repo_gpgcheck=%d" % signed]
  if signed:
    lines.append("gpgkey=%s/RPM-GPG-KEY-bits" % url)
  return "\n".join(lines) + "\n"


def fingerprints(*args):
  out = subprocess.run(["gpg", "--batch", "--with-colons"] + list(args), capture_output=True,
                       text=True).stdout
  return {line.split(":")[9] for line in out.splitlines() if line.startswith("fpr:")}


def signing_problem(repo, key):
  key_file = join(repo, "RPM-GPG-KEY-bits")
  if os.path.exists(key_file):
    if not key or fingerprints("--list-keys", key) != fingerprints("--show-keys", key_file):
      return "%s is signed: use --sign with the key in %s" % (repo, key_file)
  elif key and glob.glob(join(repo, "*.rpm")):
    return "%s is not signed: publish to it without --sign" % repo


def published_url(repo):
  try:
    with open(join(repo, "bits.repo")) as f:
      return re.search(r"^baseurl=(.*)$", f.read(), re.M).group(1)
  except (OSError, AttributeError):
    return None


def prefix_of(path):
  return subprocess.run(["rpm", "-qp", "--qf", "%{PREFIXES}", path], capture_output=True,
                        text=True).stdout


def already_published(repo, packages, prefix):
  found = {}
  for pkg in packages:
    there = glob.glob(join(repo, "%s-%s-%s.*.rpm" % (rpm_name(pkg), clean(pkg["version"]),
                                                      clean(pkg["revision"]))))
    if there and prefix_of(there[0]) != prefix:
      raise BitsError("%s is already in %s, with the prefix %s"
                      % (os.path.basename(there[0]), repo, prefix_of(there[0])))
    if there:
      found[pkg["hash"]] = there[0]
  for there in found.values():
    banner("%s is already in %s: not making it again", os.path.basename(there), repo)
  return found


def publish(rpms, repo, url, key):
  banner("Publishing %d RPMs to %s", len(rpms), repo)
  os.makedirs(repo, exist_ok=True)
  with open(join(repo, ".lock"), "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    update(rpms, repo, url, key)


def update(rpms, repo, url, key):
  for r in rpms:
    there = join(repo, os.path.basename(r))
    if os.path.exists(there) and prefix_of(there) != prefix_of(r):
      raise BitsError("%s is already in %s, with the prefix %s"
                      % (os.path.basename(r), repo, prefix_of(there)))
  for r in rpms:
    there = join(repo, os.path.basename(r))
    if not os.path.exists(there):
      shutil.copy(r, there + ".part")
      os.replace(there + ".part", there)
  run(["createrepo_c", "-q", "--update", repo])
  if key:
    gpg = ["gpg", "--batch", "--yes", "--armor", "--local-user", key]
    run(gpg + ["--detach-sign", join(repo, "repodata", "repomd.xml")])
    run(gpg + ["--output", join(repo, "RPM-GPG-KEY-bits"), "--export", key])
  text = repo_file(url or published_url(repo) or "file://" + repo, bool(key))
  with open(join(repo, "bits.repo"), "w") as f:
    f.write(text)


def bits_rpm(args, parser):
  from bits.publish import _find_installroot
  from bits.store.sync import store_urls

  prefix = args.rpmPrefix.rstrip("/")
  if not os.path.isabs(prefix):
    parser.error("--prefix must be an absolute path")
  if not re.match(r"^(/[A-Za-z0-9._+-]+)+$", prefix):
    parser.error("--prefix must contain only letters, digits and ._+- in its path components")
  if args.rpmView and not SAFE.match(args.rpmView):
    parser.error("--view must be a name of letters, digits and ._+-, not starting with . or -")
  if args.rpmRepoUrl and not args.rpmRepo:
    parser.error("--repo-url needs --repo")
  needs = ["rpmbuild"] + ["createrepo_c"] * bool(args.rpmRepo) + ["rpmsign", "gpg"] * bool(
    args.rpmSignKey)
  missing = [n for n in needs if not shutil.which(n)]
  if missing:
    raise BitsError("bits rpm needs %s: dnf install rpm-build rpm-sign createrepo_c gnupg2"
                    % " ".join(missing))
  if args.rpmSignKey and not fingerprints("--list-secret-keys", args.rpmSignKey):
    parser.error("there is no secret key %s in your GPG keyring" % args.rpmSignKey)
  if args.rpmRepo:
    problem = signing_problem(abspath(args.rpmRepo), args.rpmSignKey)
    if problem:
      parser.error(problem)

  work_dir = abspath(args.workDir)
  arch = args.architecture
  if not os.path.isdir(join(work_dir, arch, args.package)) and \
     os.path.isdir(join(work_dir, "share", args.package)):
    arch = "share"
  root = _find_installroot(work_dir, arch, args.package, args.version)
  meta = read_meta(root)
  if not meta:
    raise BitsError("%s has no usable .meta.json" % root)
  for p in [meta["package"]] + dependencies(meta, "recursive"):
    check_safe(p)
  stores = store_urls(getattr(args, "rpmRemoteStore", ""))
  repo = args.rpmRepo and abspath(args.rpmRepo)
  published = already_published(repo, [meta["package"]] + dependencies(meta, "recursive"),
                                prefix) if repo else {}
  out = abspath(args.rpmOutputDir or join(work_dir, "RPMS", rpm_name(meta["package"])))
  with tempfile.TemporaryDirectory(prefix="bits-rpm-fetch-") as fetched:
    packages = [(root, meta)]
    for dep in dependencies(meta, "recursive"):
      if dep["hash"] in published:
        packages.append((None, {"package": dep}))
        continue
      dep_root = join(work_dir, work_path(dep))
      dep_meta = read_meta(dep_root)
      if stores and (not dep_meta or dep_meta["package"]["hash"] != dep["hash"]):
        dep_root, dep_meta = fetch(dep, stores, fetched)
      if not dep_meta or dep_meta["package"]["hash"] != dep["hash"]:
        raise BitsError("%s %s is not installed in %s%s: build it here first"
                        % (dep["name"], version_dir(dep), work_dir,
                           " and no store (%s) has it" % ", ".join(stores) if stores else ""))
      check_safe(dep_meta["package"])
      packages.append((dep_root, dep_meta))

    os.makedirs(out, exist_ok=True)
    rpms = [build(r, m, prefix, out) for r, m in packages if m["package"]["hash"] not in published]
  if args.rpmView:
    banner("Making the RPM of the %s view", args.rpmView)
    with tempfile.TemporaryDirectory(prefix="bits-rpm-") as top:
      stage_view(args.rpmView, packages, prefix, top)
      rpms.append(rpmbuild(view_spec(args.rpmView, meta, packages, prefix, join(top, "root")),
                           top, out))
  if args.rpmSignKey and rpms:
    signed = run(["rpmsign", "--define", "_gpg_name " + args.rpmSignKey, "--addsign"] + rpms,
                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

    # output: what rpmsign said
    sys.stderr.write("".join(l for l in signed.stderr.splitlines(True) if "GPG_TTY" not in l))
  if repo:
    publish(rpms, repo, args.rpmRepoUrl, args.rpmSignKey)
    banner("Repository in %s. To use it: cp %s/bits.repo /etc/yum.repos.d/", repo, repo)
  else:
    banner("RPMs in %s. To install them: dnf install %s/*.rpm", out, out)


def add_rpm_arguments(subparsers, ctx):
  rpm_parser = subparsers.add_parser("rpm", help="make RPMs of built packages")
  rpm_parser.add_argument("package", metavar="PACKAGE")
  rpm_parser.add_argument("version", metavar="VERSION", nargs="?", default=None)
  ctx.work_dir(rpm_parser, help="Default: %(default)s.")
  ctx.architecture(rpm_parser, help="Default: %(default)s.")
  ctx.arch_defaults(rpm_parser)
  rpm_parser.add_argument("--prefix", dest="rpmPrefix", metavar="PATH", default="/opt/bits",
                          help="Default: %(default)s.")
  rpm_parser.add_argument("-o", "--output-dir", dest="rpmOutputDir", metavar="DIR",
                          help="Default: WORKDIR/RPMS/<package RPM name>.")
  rpm_parser.add_argument("--view", dest="rpmView", metavar="NAME",
                          help="Also make bits-view-NAME_<arch>, which requires them all and links "
                               "PREFIX/NAME/<pkg>/<version>/<arch> to each.")
  rpm_parser.add_argument("--repo", dest="rpmRepo", metavar="DIR",
                          help="Also publish them to the yum repository in DIR, with DIR/bits.repo. "
                               "Those already there are not made again.")
  rpm_parser.add_argument("--repo-url", dest="rpmRepoUrl", metavar="URL",
                          help="Where users reach DIR, for bits.repo. Default: file://DIR.")
  rpm_parser.add_argument("--sign", dest="rpmSignKey", metavar="KEY",
                          help="Sign the RPMs, and the repository, with this GPG key.")
  ctx.remote_store(rpm_parser, dest="rpmRemoteStore", default="",
                   help="Fetch the dependencies not installed in WORKDIR from these stores "
                        "(comma-separated, tried in order), as bits build reads them.")
  return rpm_parser
