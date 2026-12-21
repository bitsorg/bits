import argparse
import contextlib
import glob
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import bits
from bits.commands import rpm
from bits.errors import BitsError

ARCH = "x86_64-el9"


def make_package(work_dir, name, pkg_hash, deps=(), build=(), arch=ARCH):
  pkg = {"name": name, "version": "1.0", "revision": "1", "hash": pkg_hash,
         "effective_architecture": arch}
  pp = rpm.work_path(pkg)
  root = os.path.join(work_dir, pp)
  os.makedirs(os.path.join(root, "etc", "profile.d"))
  shutil.copy(os.path.join(os.path.dirname(bits.__file__), "build", "scripts", "relocate-me.sh"), root)
  files = {
    "etc/profile.d/.bits-pkginfo": 'OP=%s\nPP=${PKGPATH:-%s}\nPH=%s\nPKG_DIR="%s"\n'
                                   % (pp, pp, pkg_hash, work_dir),
    "etc/profile.d/.bits-relocate": "etc/profile.d/init.sh\npaths.txt\n",
    "etc/profile.d/init.sh": "WORK_DIR=%s\n" % work_dir + "".join(
      '. "$WORK_DIR/$BITS_ARCH_PREFIX"/%s/1.0-1/etc/profile.d/init.sh\n' % d["name"]
      for d in list(deps) + list(build)) + 'export %s_ROOT="$WORK_DIR/$BITS_ARCH_PREFIX"/%s/1.0-1\n' % (name, name),
    "paths.txt": "%s/INSTALLROOT/%s/%s/lib\n" % (work_dir, pkg_hash, pp) + "".join(
      "%s/%s/lib\n" % (work_dir, rpm.work_path(d)) for d in deps),
    ".meta.json": json.dumps({"package": pkg, "dependencies": {
      kind: {"runtime": list(deps), "build": list(build)} for kind in ("direct", "recursive")}}),
  }
  for path, text in files.items():
    with open(os.path.join(root, path), "w") as f:
      f.write(text)
  return pkg


class RpmTest(unittest.TestCase):
  def setUp(self):
    self.work_dir = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.work_dir, True)
    self.zlib = make_package(self.work_dir, "zlib", "z" * 40)
    self.hello = make_package(self.work_dir, "hello", "h" * 40, [self.zlib])
    self.root = os.path.join(self.work_dir, ARCH, "hello", "1.0-1")
    with open(os.path.join(self.root, ".meta.json")) as f:
      self.meta = json.load(f)

  def args(self, **kw):
    values = dict(package="hello", version=None, workDir=self.work_dir, architecture=ARCH,
                  rpmPrefix="/opt/bits", rpmView=None, rpmRepo=None, rpmRepoUrl=None,
                  rpmSignKey=None, rpmOutputDir=os.path.join(self.work_dir, "out"))
    values.update(kw)
    return SimpleNamespace(**values)

  def test_names_and_paths(self):
    self.assertEqual(rpm.rpm_name(self.hello), "hello-hhhhhhhhhhhh_1.0_x86_64_el9")
    self.assertEqual(rpm.rpm_path(self.hello), "hello/1.0-hhhhhhhhhhhh/x86_64-el9")
    self.assertEqual(rpm.release_path("LCG_110", self.hello), "LCG_110/hello/1.0/x86_64-el9")
    self.assertEqual(rpm.work_path(dict(self.hello, pkg_family="py", revision="")),
                     "x86_64-el9/py/hello/1.0")

  def test_stage_points_everything_at_the_rpm_paths(self):
    top = os.path.join(self.work_dir, "stage")
    rpm.stage(self.root, self.meta, "/opt/bits", top)
    dest = os.path.join(top, "root", "opt", "bits", "hello", "1.0-" + "h" * 12, ARCH)
    with open(os.path.join(dest, "paths.txt")) as f:
      self.assertEqual(f.read().split(), ["/opt/bits/hello/1.0-hhhhhhhhhhhh/x86_64-el9/lib",
                                          "/opt/bits/zlib/1.0-zzzzzzzzzzzz/x86_64-el9/lib"])
    with open(os.path.join(dest, "etc", "profile.d", "init.sh")) as f:
      init = f.read()
    self.assertIn('. "/opt/bits/zlib/1.0-zzzzzzzzzzzz/x86_64-el9"/etc/profile.d/init.sh', init)
    self.assertIn('export hello_ROOT="/opt/bits/hello/1.0-hhhhhhhhhhhh/x86_64-el9"', init)
    with open(os.path.join(self.root, "paths.txt")) as f:
      self.assertIn(self.work_dir, f.read())
    for name in ("init.sh", ".bits-pkginfo"):
      with open(os.path.join(dest, "etc", "profile.d", name)) as f:
        self.assertNotIn(self.work_dir, f.read())

  def test_a_file_left_naming_the_build_dir(self):
    with open(os.path.join(self.root, "paths.txt"), "a") as f:
      f.write("%s/BUILD/hello/config.log\n" % self.work_dir)
    with mock.patch.object(rpm, "warning") as warn:
      rpm.stage(self.root, self.meta, "/opt/bits", os.path.join(self.work_dir, "stage"))
    self.assertIn("paths.txt", warn.call_args[0])

  def test_build_only_dependencies_stay_out(self):
    cmake = make_package(self.work_dir, "cmake", "c" * 40)
    make_package(self.work_dir, "app", "a" * 40, [self.zlib], [cmake])
    root = os.path.join(self.work_dir, ARCH, "app", "1.0-1")
    meta = rpm.read_meta(root)
    self.assertEqual([d["name"] for d in rpm.dependencies(meta, "recursive")], ["zlib"])
    self.assertNotIn("cmake", rpm.spec(meta, "/opt/bits", "/stage"))
    top = os.path.join(self.work_dir, "stage")
    rpm.stage(root, meta, "/opt/bits", top)
    with open(os.path.join(top, "root", "opt", "bits", "app", "1.0-" + "a" * 12, ARCH, "etc",
                           "profile.d", "init.sh")) as f:
      init = f.read()
    self.assertNotIn("cmake", init)
    self.assertIn('. "/opt/bits/zlib/1.0-zzzzzzzzzzzz/x86_64-el9"/etc/profile.d/init.sh', init)

  def test_spec(self):
    lines = rpm.spec(self.meta, "/opt/bits", "/stage").splitlines()
    for line in ("Name: hello-hhhhhhhhhhhh_1.0_x86_64_el9", "Prefix: /opt/bits",
                 "Requires: zlib-zzzzzzzzzzzz_1.0_x86_64_el9",
                 '  rm -rf "hello/1.0-hhhhhhhhhhhh/x86_64-el9"',
                 '  rmdir -p --ignore-fail-on-non-empty "hello/1.0-hhhhhhhhhhhh" || :',
                 '"/opt/bits/hello/1.0-hhhhhhhhhhhh/x86_64-el9"'):
      self.assertIn(line, lines)

  def test_spec_without_a_license_or_description(self):
    lines = rpm.spec(self.meta, "/opt/bits", "/stage").splitlines()
    self.assertIn("License: NOASSERTION", lines)
    self.assertIn("Summary: hello-hhhhhhhhhhhh_1.0_x86_64_el9 built by bits", lines)
    self.assertFalse([l for l in lines if l.startswith("URL:")])
    self.assertEqual(lines[lines.index("%description") + 1][:7], "Source ")

  def test_spec_takes_the_recipes_license_description_and_url(self):
    meta = dict(self.meta, package=dict(self.meta["package"], license="MIT OR Apache-2.0",
                                        description="Says hello.",
                                        source="https://github.com/example/hello.git"))
    lines = rpm.spec(meta, "/opt/bits", "/stage").splitlines()
    self.assertIn("License: MIT OR Apache-2.0", lines)
    self.assertIn("Summary: Says hello.", lines)
    self.assertIn("URL: https://github.com/example/hello.git", lines)
    self.assertEqual(lines[lines.index("%description") + 1], "Says hello.")

  def test_spec_url_prefers_url_then_homepage_and_skips_a_git_url(self):
    pkg = dict(self.meta["package"], source="git@github.com:example/hello.git")
    self.assertNotIn("URL:", rpm.spec(dict(self.meta, package=pkg), "/opt/bits", "/stage"))
    pkg = dict(pkg, homepage="https://hello.example", url="https://example.org/hello")
    self.assertIn("\nURL: https://example.org/hello\n", rpm.spec(dict(self.meta, package=pkg), "/opt/bits", "/stage"))

  def test_spec_values_stay_on_one_line_and_expand_no_macro(self):
    meta = dict(self.meta, package=dict(self.meta["package"], license="GPL-2.0-only\n%install",
                                        description="100% of\n  hello"))
    lines = rpm.spec(meta, "/opt/bits", "/stage").splitlines()
    self.assertIn("License: GPL-2.0-only %%install", lines)
    self.assertIn("Summary: 100%% of hello", lines)
    self.assertEqual(lines.count("%install"), 1)

  def test_view_links_each_release_path_to_the_hashed_path(self):
    packages = [(self.root, self.meta), (None, {"package": self.zlib})]
    top = os.path.join(self.work_dir, "stage")
    rpm.stage_view("LCG_110", packages, "/opt/bits", top)
    link = os.path.join(top, "root", "opt", "bits", "LCG_110", "hello", "1.0", ARCH)
    self.assertEqual(os.readlink(link), "../../../hello/1.0-hhhhhhhhhhhh/x86_64-el9")
    text = rpm.view_spec("LCG_110", self.meta, packages, "/opt/bits", "/stage")
    self.assertRegex(text, r"\nVersion: \d{14}\n")
    lines = text.splitlines()
    for line in ("Name: bits-view-LCG_110_x86_64_el9", "Release: hhhhhhhhhhhh", "BuildArch: noarch",
                 "Prefix: /opt/bits", "Requires: hello-hhhhhhhhhhhh_1.0_x86_64_el9",
                 "Requires: zlib-zzzzzzzzzzzz_1.0_x86_64_el9", '"/opt/bits/LCG_110"'):
      self.assertIn(line, lines)

  def test_a_share_package(self):
    make_package(self.work_dir, "data", "d" * 40, arch="share")
    with mock.patch("shutil.which", return_value="/usr/bin/rpmbuild"), \
         mock.patch.object(rpm, "build", return_value="data.rpm") as build, \
         contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
      rpm.bits_rpm(self.args(package="data"), argparse.ArgumentParser())
    self.assertEqual(build.call_args[0][0], os.path.join(self.work_dir, "share", "data", "1.0-1"))

  def test_unsafe_names(self):
    for bad in ('1.0"; rm -rf /; "', "$(id)", "..", "-rf"):
      self.meta["package"]["version"] = bad
      with open(os.path.join(self.root, ".meta.json"), "w") as f:
        json.dump(self.meta, f)
      with self.assertRaisesRegex(BitsError, "hello has an unsafe version"), contextlib.redirect_stderr(io.StringIO()), \
           mock.patch("shutil.which", return_value="/usr/bin/rpmbuild"):
        rpm.bits_rpm(self.args(), argparse.ArgumentParser())

  def test_unsafe_view(self):
    with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
      rpm.bits_rpm(self.args(rpmView=".."), argparse.ArgumentParser())

  def test_a_signing_key_not_in_the_keyring(self):
    err = io.StringIO()
    with self.assertRaises(SystemExit), contextlib.redirect_stderr(err), \
         mock.patch("shutil.which", return_value="/usr/bin/tool"), \
         mock.patch.object(rpm, "fingerprints", return_value=set()):
      rpm.bits_rpm(self.args(rpmSignKey="nobody"), argparse.ArgumentParser())
    self.assertIn("no secret key nobody", err.getvalue())

  def test_a_failing_tool_is_an_error(self):
    with self.assertRaisesRegex(BitsError, "^false failed: "), contextlib.redirect_stderr(io.StringIO()):
      rpm.run(["false"])
    with self.assertRaisesRegex(BitsError, "^no-such-tool-for-bits failed: "), contextlib.redirect_stderr(io.StringIO()):
      rpm.run(["no-such-tool-for-bits"])

  def test_incomplete_meta(self):
    self.assertEqual(rpm.dependencies({"package": self.hello}, "recursive"), [])
    for text in ("{not json", "[]", '{"package": {"name": "hello"}}'):
      with open(os.path.join(self.root, ".meta.json"), "w") as f:
        f.write(text)
      self.assertIsNone(rpm.read_meta(self.root))
      with self.assertRaisesRegex(BitsError, "has no usable .meta.json"), contextlib.redirect_stderr(io.StringIO()), \
           mock.patch("shutil.which", return_value="/usr/bin/rpmbuild"):
        rpm.bits_rpm(self.args(), argparse.ArgumentParser())

  def test_two_builds_of_one_version_in_a_view(self):
    other = dict(self.hello, revision="2", hash="x" * 40)
    packages = [(self.root, self.meta), (None, {"package": other})]
    with self.assertRaisesRegex(BitsError, "two builds of hello .* in the v view"), contextlib.redirect_stderr(io.StringIO()):
      rpm.stage_view("v", packages, "/opt/bits", os.path.join(self.work_dir, "stage"))

  def test_a_dependency_not_installed_here(self):
    shutil.rmtree(os.path.join(self.work_dir, ARCH, "zlib"))
    with self.assertRaisesRegex(BitsError, "zlib .* is not installed in .*: build it here first"), contextlib.redirect_stderr(io.StringIO()), \
         mock.patch("shutil.which", return_value="/usr/bin/rpmbuild"):
      rpm.bits_rpm(self.args(), argparse.ArgumentParser())

  def test_a_dependency_from_the_store(self):
    tarball = os.path.join(self.work_dir, "zlib-1.0-1.%s.tar.gz" % ARCH)
    subprocess.run(["tar", "-czf", tarball, "-C", self.work_dir, ARCH + "/zlib"], check=True)
    shutil.rmtree(os.path.join(self.work_dir, ARCH, "zlib"))
    staged = []

    def build(root, meta, prefix, out):
      top = tempfile.mkdtemp(dir=self.work_dir)
      rpm.stage(root, meta, prefix, top)
      staged.append((root, top))
      return meta["package"]["name"] + ".rpm"
    with mock.patch("shutil.which", return_value="/usr/bin/rpmbuild"), \
         mock.patch("bits.cvmfs.publish.fetch_store_tarball", return_value=tarball) as fetch, \
         mock.patch.object(rpm, "build", side_effect=build), \
         contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
      rpm.bits_rpm(self.args(rpmRemoteStore="https://a.example/store,https://b.example/store"),
                   argparse.ArgumentParser())
    spec, stores, arch = fetch.call_args[0][:3]
    self.assertEqual(spec, {"package": "zlib", "version": "1.0", "revision": "1", "hash": "z" * 40})
    self.assertEqual(stores, ["https://a.example/store", "https://b.example/store"])
    self.assertEqual(arch, ARCH)
    (hello_root, _), (zlib_root, zlib_top) = staged
    self.assertEqual(hello_root, self.root)
    self.assertTrue(zlib_root.endswith(os.path.join(ARCH, "zlib", "1.0-1")))
    self.assertFalse(os.path.exists(zlib_root))
    self.assertFalse(os.path.exists(os.path.join(self.work_dir, ARCH, "zlib")))
    with open(os.path.join(zlib_top, "root", "opt", "bits", "zlib", "1.0-" + "z" * 12, ARCH,
                           "etc", "profile.d", "init.sh")) as f:
      self.assertIn('export zlib_ROOT="/opt/bits/zlib/1.0-zzzzzzzzzzzz/x86_64-el9"', f.read())

  def test_a_dependency_in_no_store(self):
    shutil.rmtree(os.path.join(self.work_dir, ARCH, "zlib"))
    with self.assertRaisesRegex(BitsError, r"zlib 1.0-1 is not installed in .* and no store "
                                           r"\(https://a.example/store\) has it"), \
         mock.patch("shutil.which", return_value="/usr/bin/rpmbuild"), \
         mock.patch("bits.cvmfs.publish.fetch_store_tarball", return_value=None), \
         contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
      rpm.bits_rpm(self.args(rpmRemoteStore="https://a.example/store"), argparse.ArgumentParser())

  def published_zlib(self, prefix):
    repo = os.path.join(self.work_dir, "repo")
    os.makedirs(repo)
    zlib = os.path.join(repo, "%s-1.0-1.x86_64.rpm" % rpm.rpm_name(self.zlib))
    open(zlib, "w").close()
    return repo, zlib, mock.patch.object(rpm, "prefix_of", return_value=prefix)

  def test_an_rpm_already_in_the_repository_is_not_made_again(self):
    repo, zlib, prefix_of = self.published_zlib("/opt/bits")
    with prefix_of, mock.patch("shutil.which", return_value="/usr/bin/tool"), \
         mock.patch.object(rpm, "fingerprints", return_value={"F"}), \
         mock.patch.object(rpm, "build", side_effect=lambda r, m, p, o: m["package"]["name"]) as build, \
         mock.patch.object(rpm, "run") as run, \
         mock.patch.object(rpm, "publish") as publish, \
         contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
      rpm.bits_rpm(self.args(rpmRepo=repo), argparse.ArgumentParser())
      self.assertEqual([c[0][1]["package"]["name"] for c in build.call_args_list], ["hello"])
      self.assertEqual(publish.call_args[0][:2], (["hello"], repo))
      open(os.path.join(repo, "RPM-GPG-KEY-bits"), "w").close()
      rpm.bits_rpm(self.args(rpmRepo=repo, rpmSignKey="F"), argparse.ArgumentParser())
      self.assertEqual(run.call_args[0][0][-1], "hello")
      open(os.path.join(repo, "%s-1.0-1.x86_64.rpm" % rpm.rpm_name(self.hello)), "w").close()
      build.reset_mock()
      run.reset_mock()
      rpm.bits_rpm(self.args(rpmRepo=repo, rpmSignKey="F"), argparse.ArgumentParser())
      build.assert_not_called()
      run.assert_not_called()
      self.assertEqual(publish.call_args[0][:2], ([], repo))
    self.assertTrue(os.path.exists(zlib))

  def test_an_rpm_in_the_repository_with_another_prefix_stops_it_before_building(self):
    repo, _, prefix_of = self.published_zlib("/opt/other")
    with prefix_of, mock.patch("shutil.which", return_value="/usr/bin/tool"), \
         mock.patch.object(rpm, "build") as build, \
         self.assertRaisesRegex(BitsError, "zlib-.* is already in .*, with the prefix /opt/other"), \
         contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
      rpm.bits_rpm(self.args(rpmRepo=repo), argparse.ArgumentParser())
    build.assert_not_called()

  def test_a_dependency_already_in_the_repository_is_not_fetched(self):
    shutil.rmtree(os.path.join(self.work_dir, ARCH, "zlib"))
    repo, zlib, prefix_of = self.published_zlib("/opt/bits")
    with prefix_of, mock.patch("shutil.which", return_value="/usr/bin/tool"), \
         mock.patch("bits.cvmfs.publish.fetch_store_tarball") as fetch, \
         mock.patch.object(rpm, "build", side_effect=lambda r, m, p, o: m["package"]["name"]) as build, \
         mock.patch.object(rpm, "rpmbuild", return_value="view.rpm") as view, \
         mock.patch.object(rpm, "publish") as publish, \
         contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
      rpm.bits_rpm(self.args(rpmRepo=repo, rpmRemoteStore="https://a.example/store", rpmView="v"),
                   argparse.ArgumentParser())
    fetch.assert_not_called()
    self.assertEqual([c[0][1]["package"]["name"] for c in build.call_args_list], ["hello"])
    self.assertEqual(publish.call_args[0][:2], (["hello", "view.rpm"], repo))
    self.assertIn("Requires: " + rpm.rpm_name(self.zlib), view.call_args[0][0])

  @unittest.skipUnless(shutil.which("rpmbuild"), "needs rpmbuild")
  def test_rpmbuild(self):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
      rpm.bits_rpm(self.args(), argparse.ArgumentParser())
    out = os.path.join(self.work_dir, "out")
    made = sorted(os.listdir(out))
    self.assertEqual([m.split("-")[0] for m in made], ["hello", "zlib"])
    files = subprocess.run(["rpm", "-qlp", os.path.join(out, made[0])], capture_output=True,
                           text=True, check=True).stdout.split()
    self.assertIn("/opt/bits/hello/1.0-hhhhhhhhhhhh/x86_64-el9/paths.txt", files)

  @unittest.skipUnless(shutil.which("rpmbuild"), "needs rpmbuild")
  def test_view_rpm(self):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
      rpm.bits_rpm(self.args(rpmView="dev3"), argparse.ArgumentParser())
    out = os.path.join(self.work_dir, "out")
    view, = [m for m in os.listdir(out) if m.startswith("bits-view-dev3_")]
    requires = subprocess.run(["rpm", "-qp", "--requires", os.path.join(out, view)],
                              capture_output=True, text=True, check=True).stdout.split("\n")
    self.assertIn("hello-hhhhhhhhhhhh_1.0_x86_64_el9", requires)
    self.assertIn("zlib-zzzzzzzzzzzz_1.0_x86_64_el9", requires)
    files = subprocess.run(["rpm", "-qlp", os.path.join(out, view)], capture_output=True,
                           text=True, check=True).stdout.split()
    self.assertIn("/opt/bits/dev3/hello/1.0/x86_64-el9", files)

  def test_an_unsafe_prefix_is_rejected(self):
    for bad in ('/opt"; rm -rf /', '/opt/$(touch pwned)', '/opt bits', '/opt|x'):
      err = io.StringIO()
      with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
        rpm.bits_rpm(self.args(rpmPrefix=bad), argparse.ArgumentParser())
      self.assertIn("letters, digits", err.getvalue())

  def test_repo_file(self):
    self.assertEqual(rpm.repo_file("file:///srv/rpms", False),
                     "[bits]\nname=bits\nbaseurl=file:///srv/rpms\nenabled=1\n"
                     "gpgcheck=0\nrepo_gpgcheck=0\n")
    self.assertIn("gpgkey=https://x/rpms/RPM-GPG-KEY-bits\n", rpm.repo_file("https://x/rpms", True))
    self.assertIn("gpgcheck=1\nrepo_gpgcheck=1\n", rpm.repo_file("https://x/rpms", True))

  def test_repo_url_needs_repo(self):
    with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
      rpm.bits_rpm(self.args(rpmRepoUrl="https://x/rpms"), argparse.ArgumentParser())

  def test_a_signed_repository_needs_its_key(self):
    repo = os.path.join(self.work_dir, "repo")
    os.makedirs(repo)
    open(os.path.join(repo, "RPM-GPG-KEY-bits"), "w").close()
    with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()), \
         mock.patch("shutil.which", return_value="/usr/bin/tool"):
      rpm.bits_rpm(self.args(rpmRepo=repo), argparse.ArgumentParser())

  def test_an_unsigned_repository_stays_unsigned(self):
    repo = os.path.join(self.work_dir, "repo")
    os.makedirs(repo)
    open(os.path.join(repo, "old.rpm"), "w").close()
    self.assertIn("is not signed", rpm.signing_problem(repo, "some key"))
    self.assertIsNone(rpm.signing_problem(repo, None))

  @unittest.skipUnless(shutil.which("rpmbuild") and shutil.which("createrepo_c"),
                       "needs rpmbuild and createrepo_c")
  def test_repo(self):
    repo = os.path.join(self.work_dir, "repo")
    published = []
    for url in ("http://example.org/repo", None):
      with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        rpm.bits_rpm(self.args(rpmRepo=repo, rpmRepoUrl=url), argparse.ArgumentParser())
      rpms = sorted(glob.glob(os.path.join(repo, "*.rpm")))
      published.append([(r, os.stat(r).st_mtime_ns) for r in rpms])
    self.assertTrue(os.path.exists(os.path.join(repo, "repodata", "repomd.xml")))
    self.assertEqual(len(published[1]), 2)
    self.assertEqual(published[0], published[1])
    with open(os.path.join(repo, "bits.repo")) as f:
      self.assertIn("baseurl=http://example.org/repo\n", f.read())

  @unittest.skipUnless(shutil.which("rpmbuild") and shutil.which("createrepo_c"),
                       "needs rpmbuild and createrepo_c")
  def test_a_repository_keeps_its_prefix(self):
    repo = os.path.join(self.work_dir, "repo")
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
      rpm.bits_rpm(self.args(rpmRepo=repo), argparse.ArgumentParser())
      with self.assertRaisesRegex(BitsError, "is already in .*, with the prefix /opt/bits"):
        rpm.bits_rpm(self.args(rpmRepo=repo, rpmPrefix="/opt/other"), argparse.ArgumentParser())

  @unittest.skipUnless(shutil.which("rpmbuild"), "needs rpmbuild")
  def test_default_output_dir(self):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
      rpm.bits_rpm(self.args(rpmOutputDir=None), argparse.ArgumentParser())
    out = os.path.join(self.work_dir, "RPMS", "hello-hhhhhhhhhhhh_1.0_x86_64_el9")
    self.assertEqual(len(os.listdir(out)), 2)


if __name__ == "__main__":
  unittest.main()
