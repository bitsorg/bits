# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""bits cvmfs-publish publishes the tarball the manifest certifies: the work dir's
when its sha256 is the manifest's tarball_sha256, else that object fetched from the
store (the build packed its own copy of a hash the store already held), else nothing;
and nothing without a recorded sha256."""

import io
import json
import os
import shutil
import tarfile
import tempfile
import unittest
from unittest import mock

import bits.cvmfs.publish as cp
from bits import paths
from bits.checksum import checksum_file
from bits.errors import BitsError, Refused

H = "ab" * 20
NAME = "GCC-14-1.tc.tar.gz"


def make_tar(path, marker):
  os.makedirs(os.path.dirname(path), exist_ok=True)
  with tarfile.open(path, "w:gz") as tf:
    for name, data in (("tc/GCC/14-1/.meta.json", b"{}"), ("tc/GCC/14-1/which", marker)):
      info = tarfile.TarInfo(name)
      info.size = len(data)
      tf.addfile(info, io.BytesIO(data))
  return path


class CertifiedTest(unittest.TestCase):
  def setUp(self):
    self.t = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.t, True)
    self.local = make_tar(os.path.join(self.t, "TARS", NAME), b"local repack")
    self.stored = make_tar(os.path.join(self.t, "store-copy", NAME), b"certified")
    self.markers = mock.patch.object(cp, "_orchestrated", lambda *a: False)   # no store asked
    self.markers.start()
    self.addCleanup(self.markers.stop)

  def spec(self, sha):
    s = {"package": "GCC", "version": "14", "revision": "1", "hash": H,
         "effective_architecture": "tc"}
    if sha:
      s["tarball_sha256"] = sha
    return s

  def store(self, copies):
    """Stores by URL: a tarball to hand out, None for nothing, an exception to raise."""
    self.asked = []

    def remote_from_url(url, write, arch, work_dir):
      self.asked.append((url, arch))
      copy = copies[url]

      def fetch_tarball(fspec):
        if isinstance(copy, BaseException):
          raise copy
        if copy:
          d = os.path.join(work_dir, "TARS", "tc", "store", H[:2], H)
          os.makedirs(d)
          shutil.copy(copy, os.path.join(d, "GCC-14-2.tc.tar.gz"))   # any revision name
      return mock.Mock(fetch_tarball=fetch_tarball)
    return mock.patch("bits.store.sync.remote_from_url", remote_from_url)

  def certified(self, sha, store="b3://bucket::rw"):
    return cp.certified_tarball(self.spec(sha), {"store": store, "arch": "el9"}, self.local,
                                os.path.join(self.t, "fetch"))

  def test_the_local_one_when_it_is_certified(self):
    self.assertEqual(self.certified(checksum_file(self.local)), self.local)

  def test_the_stores_when_the_local_one_is_another_packing(self):
    with self.store({"b3://bucket": self.stored}):
      got = self.certified(checksum_file(self.stored))
    self.assertEqual(checksum_file(got), checksum_file(self.stored))
    self.assertEqual(self.asked, [("b3://bucket", "tc")])

  def test_the_stores_are_tried_in_order(self):
    stores = {"https://a": None, "b3://b": SystemExit("unreachable"), "b3://c": self.local,
              "b3://d": self.stored, "b3://e": self.stored}
    with self.store(stores):
      got = self.certified(checksum_file(self.stored), store="https://a,b3://b,b3://c,b3://d::rw,b3://e")
    self.assertEqual(checksum_file(got), checksum_file(self.stored))
    self.assertEqual([u for u, _ in self.asked], ["https://a", "b3://b", "b3://c", "b3://d"])

  def test_nothing_when_neither_is(self):
    for copy in (self.local, None, RuntimeError("down")):
      with self.store({"b3://bucket": copy}), self.assertRaises(cp.NotCertified) as e:
        self.certified(checksum_file(self.stored))
      self.assertEqual(e.exception.reason, "no_store")
    with self.assertRaisesRegex(Refused, r"no store \(none given\)"):
      self.certified(checksum_file(self.stored), store="")

  def test_refused_when_nothing_records_its_sha256(self):
    with self.assertRaisesRegex(Refused, "not published") as e:
      self.certified(None)
    self.assertEqual(e.exception.reason, "no_sha256")

  def test_an_installed_package_records_its_tarball(self):
    from bits.build.run import _record_package
    tar = make_tar(os.path.join(self.t, "TARS", "tc", "store", H[:2], H, NAME), b"x")
    args = mock.Mock(architecture="tc")
    _record_package(args, self.spec(None), "already_installed", self.t)
    self.assertEqual(args.manifest.add_package.call_args[0][2], tar)
    _record_package(args, dict(self.spec(None), revision="2"), "already_installed", self.t)
    self.assertIsNone(args.manifest.add_package.call_args[0][2])   # none of that name

  def test_without_a_checksum_the_object_named_for_the_revision(self):
    with self.store({"https://a": self.stored}):       # stores it as GCC-14-2
      self.assertIsNone(cp.fetch_store_tarball(self.spec(None), ["https://a"], "tc",
                                               os.path.join(self.t, "f1")))
      spec = dict(self.spec(None), revision="2")
      got = cp.fetch_store_tarball(spec, ["https://a"], "tc", os.path.join(self.t, "f2"))
    self.assertEqual(os.path.basename(got), "GCC-14-2.tc.tar.gz")

  def test_unpack_refuses_climbing_or_absolute_members(self):
    for bad in ("../evil", "/abs/evil", "tc/../../evil"):
      tar = os.path.join(self.t, "bad.tar.gz")
      with tarfile.open(tar, "w:gz") as tf:
        info = tarfile.TarInfo(bad)
        tf.addfile(info, io.BytesIO(b""))
      dest = tempfile.mkdtemp(dir=self.t)
      with self.assertRaisesRegex(Refused, "climbing"):
        cp.unpack_package(tar, dest, "bad")
      self.assertEqual(os.listdir(dest), [])
    self.assertTrue(cp.unpack_package(self.stored, tempfile.mkdtemp(dir=self.t), "ok")
                    .endswith(os.path.join("tc", "GCC", "14-1")))

  def signed(self, sha, signed, store="b3://bucket"):
    ctx = {"store": store, "arch": "el9", "signed": {("tc", H): signed}}
    return cp.certified_tarball(self.spec(sha), ctx, self.local, os.path.join(self.t, "fetch"))

  def test_the_signed_manifest_wins_over_the_build_manifest(self):
    with self.store({"b3://bucket": self.stored}), self.assertLogs("bits", "WARNING") as warned:
      got = self.signed(checksum_file(self.local), checksum_file(self.stored))
    self.assertEqual(checksum_file(got), checksum_file(self.stored))   # not the local one
    self.assertIn("the build manifest names another tarball", warned.records[0].getMessage())

  def test_a_signed_entry_checks_an_old_manifest_too(self):
    self.assertEqual(self.signed(None, checksum_file(self.local)), self.local)
    with self.store({"b3://bucket": None}), self.assertRaisesRegex(Refused, "no store"):
      self.signed(None, checksum_file(self.stored))

  def test_the_signed_manifests_are_the_stores_by_default(self):
    seen = {}

    def srcs(store, prefix, endpoint, work_dir, arches):
      seen.setdefault("stores", []).append((store, prefix, endpoint or None))
      return ["https://s/%s-tc.json" % prefix], set()

    def index(sources, work_dir, guessed=None):
      seen["trust"] = ",".join(sources)
      return {("tc", H): "sha256:x"}, list(sources), []
    with mock.patch("bits.build.trusted_reuse.trust_manifest_srcs", srcs), \
         mock.patch("bits.build.trusted_reuse.load_trusted_reuse_index", index):
      no_ep = {k: "" for k in ("BITS_S3_ENDPOINT_URL", "S3_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3",
                               "AWS_ENDPOINT_URL")}   # what another test's S3 setup exported
      with mock.patch.dict(os.environ, dict(no_ep, BITS_S3_B_ENDPOINT_URL="https://s3.b")):
        self.assertEqual(cp.signed_index("bits-store+https://s/store::rw,b3://b", self.t, ["tc"],
                                         prefix="STAGING/m"), {("tc", H): "sha256:x"})
      self.assertEqual(cp.signed_index("", self.t, ["tc"], "https://a/m.json, /m2.json"),
                       {("tc", H): "sha256:x"})
    self.assertEqual(seen["stores"], [("bits-store+https://s/store", "STAGING/m", None),
                                      ("b3://b", "STAGING/m", "https://s3.b")])   # every store
    self.assertEqual(seen["trust"], "https://a/m.json,/m2.json")
    self.assertEqual(cp.signed_index("", self.t, ["tc"]), {})            # nothing to ask

  def test_signed_manifests_there_but_none_verifying_stop_the_publish(self):
    loads = {"https://a/m-tc.json": (None, {}), "https://a/m-shared.json": (None, {}),
             "https://a/ok.json": ("kid", {("tc", H): "sha256:x"})}
    readable = {"https://a/m-tc.json", "https://a/ok.json"}         # m-shared: 403, or no network

    def load(src, work_dir, groups, fetched):
      if src in readable:
        fetched.add(src)
      return loads[src]
    with mock.patch("bits.build.trusted_reuse._load_trusted_index", load), \
         mock.patch("bits.build.trusted_reuse._url_not_found", lambda src: False), \
         mock.patch("bits.build.trusted_reuse.warning"):
      srcs = lambda *names: ",".join("https://a/%s.json" % n for n in names)
      with self.assertRaisesRegex(Refused, r"\(https://a/m-tc.json\) but none verifies"):
        cp.signed_index("", self.t, ["tc"], srcs("m-tc"))
      got = cp.signed_index("", self.t, ["tc"], srcs("m-tc", "ok"))
      self.assertEqual((got, got.unverified), ({("tc", H): "sha256:x"}, {"https://a/m-tc.json": None}))
      for names in (["m-shared"], ["m-tc"]):                          # guessed names
        guessed = ["https://a/%s.json" % n for n in names]
        with mock.patch("bits.build.trusted_reuse.stores_trust_manifest_srcs", lambda *a: (guessed, set(guessed))):
          if names == ["m-shared"]:
            self.assertEqual(cp.signed_index("b3://b", self.t, ["tc"]), {})   # not read: not there
          else:
            with self.assertRaisesRegex(Refused, "none verifies"):        # read, did not verify
              cp.signed_index("b3://b", self.t, ["tc"])

  def test_no_fallback_when_its_architectures_manifest_does_not_verify(self):
    spec = self.spec(checksum_file(self.local))
    for bad, refused in (("tc", True), (None, True), ("el8", False)):
      index = cp.SignedIndex({("tc", "other"): "sha256:x"})
      index.unverified = {"https://a/m.json": bad}
      ctx = {"store": "", "arch": "el9", "signed": index}
      with mock.patch("sys.stderr"):
        if refused:
          with self.assertRaisesRegex(Refused, "does not verify") as e:
            cp.certified_tarball(spec, ctx, self.local, self.t)
          self.assertEqual(e.exception.reason, "unverified")
        else:
          self.assertEqual(cp.certified_tarball(spec, ctx, self.local, self.t), self.local)
    index[("tc", H)] = checksum_file(self.local)                      # a signed entry: published
    index.unverified = {"https://a/m.json": "tc"}
    self.assertEqual(cp.certified_tarball(spec, {"store": "", "arch": "el9", "signed": index},
                                          self.local, self.t), self.local)

  def test_which_architecture_an_unverified_manifest_is_for(self):
    urls = ["https://s/M/common-manifest-%s.json" % a for a in ("ok", "tc", "shared")] + ["https://s/M/x.json"]
    load = lambda src, *a: ("kid", {}) if "-ok." in src else (None, {})
    with mock.patch("bits.build.trusted_reuse._load_trusted_index", load), \
         mock.patch("bits.build.trusted_reuse.warning"):
      with mock.patch("bits.build.trusted_reuse.stores_trust_manifest_srcs", lambda *a: (urls, set())):
        got = cp.signed_index("b3://b", self.t, ["tc"], prefix="M/common-manifest")
      self.assertEqual(got.unverified, {urls[1]: "tc", urls[2]: None, urls[3]: None})
      got = cp.signed_index("", self.t, ["tc"], ",".join(urls[:2]))          # given by name
      self.assertEqual(got.unverified, {urls[1]: None})

  def test_which_architectures_have_a_verified_manifest_and_whether_they_should(self):
    urls = ["https://s/M/common-manifest-%s.json" % a for a in ("tc", "shared", "el8")]
    load = lambda src, *a: (None, {}) if "-el8." in src else ("kid", {})
    asked = []
    marker = lambda url, work_dir, arch: asked.append(url) or {"issuer": "o"}
    self.markers.stop()
    with mock.patch("bits.build.trusted_reuse._load_trusted_index", load), \
         mock.patch("bits.build.trusted_reuse.warning"), \
         mock.patch("bits.trust.orchestrated.for_store", marker), \
         mock.patch("bits.build.trusted_reuse.stores_trust_manifest_srcs", lambda *a: (urls, set())):
      got = cp.signed_index("b3://b", self.t, ["share", "tc"], prefix="M/common-manifest")
      self.assertEqual((got.covered, got.orchestrated, asked), ({"tc", "shared", "share"}, False, []))
      got = cp.signed_index("b3://b,b3://c", self.t, ["el8", "tc"], prefix="M/common-manifest")
      self.assertEqual((got.orchestrated, asked), (True, ["b3://b"]))
      self.assertEqual((got.missing("el8"), got.missing("tc")), (True, False))
      got = cp.signed_index("", self.t, ["el8"], ",".join(urls[:1]))          # given by name
      self.assertFalse(got.missing("el8"))
    from bits.trust import orchestrated

    def unknown(url, *a):
      raise orchestrated.Unknown("no")
    with mock.patch("bits.trust.orchestrated.for_store", unknown), mock.patch("sys.stderr"):
      self.assertTrue(cp._orchestrated("b3://b", self.t, "tc"))             # taken as having it
    self.markers.start()

  def test_an_orchestrated_store_without_the_architectures_manifest_takes_only_this_builds(self):
    # R6: a removed manifest is not "nothing certified yet" where the orchestrator certifies.
    # NEGATIVE CONTROL: drop the manifest_missing refusal and from_store is published.
    sha = checksum_file(self.local)
    index = cp.SignedIndex()
    index.covered, index.orchestrated = {"el8"}, True
    for outcome, kw, refused in (("from_store", {}, True), ("already_installed", {}, True),
                                 ("built_from_source", {"packed_earlier": True}, True),
                                 ("built_from_source", {}, False), ("from_store", {"dated": True}, False)):
      spec = dict(self.spec(sha), outcome=outcome, **{k: v for k, v in kw.items() if k != "dated"})
      ctx = {"store": "", "arch": "el9", "signed": index, "dated": kw.get("dated", False)}
      with mock.patch("sys.stderr"):
        if not refused:
          self.assertEqual(cp.certified_tarball(spec, ctx, self.local, self.t), self.local, outcome)
          continue
        with self.assertRaisesRegex(Refused, "no signed manifest in a store the orchestrator") as e:
          cp.certified_tarball(spec, ctx, self.local, self.t)
        self.assertEqual(e.exception.reason, "manifest_missing")
    spec = dict(self.spec(sha), outcome="from_store")
    index.covered.add("tc")                                             # its own is there
    with mock.patch("sys.stderr"):
      self.assertEqual(cp.certified_tarball(spec, {"store": "", "arch": "el9", "signed": index},
                                            self.local, self.t), self.local)
      index.covered, index.orchestrated = set(), False                   # no marker: as before
      self.assertEqual(cp.certified_tarball(spec, {"store": "", "arch": "el9", "signed": index},
                                            self.local, self.t), self.local)

  def test_the_final_destination_takes_an_installed_package_only_signed(self):
    sha = checksum_file(self.local)
    ctx = lambda signed, **kw: dict(kw, store="", arch="el9", signed=cp.SignedIndex(signed))
    for outcome in ("already_installed", "built_from_source", "from_store"):
      spec = dict(self.spec(sha), outcome=outcome)
      with mock.patch("sys.stderr"):
        self.assertEqual(cp.certified_tarball(spec, ctx({}), self.local, self.t), self.local)
        self.assertEqual(cp.certified_tarball(spec, ctx({("tc", H): sha}, require_signed_installed=True),
                                              self.local, self.t), self.local)
        if outcome != "already_installed":
          self.assertEqual(cp.certified_tarball(spec, ctx({}, require_signed_installed=True),
                                                self.local, self.t), self.local)
          continue
        with self.assertRaisesRegex(Refused, "earlier build on this host") as e:
          cp.certified_tarball(spec, ctx({}, require_signed_installed=True), self.local, self.t)
        self.assertEqual(e.exception.reason, "installed_unsigned")
    with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
      cp.main(["--require-signed-installed", "--trust-manifest", "none", "--manifest", "m", "--repo", "r"])
    packed = dict(self.spec(sha), outcome="from_store", packed_earlier=True)   # its tarball, not tree
    self.assertTrue(cp._installed_unsigned(packed, ctx({}, require_signed_installed=True)))

  def test_the_final_destination_refuses_it_all_before_sending_anything(self):
    pkgs = [dict(self.spec(None), package=p, outcome=o)
            for p, o in (("A", "built_from_source"), ("B", "already_installed"), ("C", "already_installed"))]
    for p in ("A", "B"):                                                # C: no tarball (an overlay's)
      make_tar(cp.tar_path(dict(pkgs[0], package=p), os.path.join(self.t, "TARS"), "tc"), b"x")
    sent = []
    for day, refused in ((None, True), ("Mon", False)):
      m = os.path.join(self.t, "m.json")
      with open(m, "w") as fh:
        json.dump({"packages": pkgs, "cvmfs_templates": {"path": "/p/{pkg}", "day": day}}, fh)
      argv = ["--manifest", m, "--repo", "r", "--arch", "tc", "--store", "b3://b",
              "--require-signed-installed", "--tars-root", os.path.join(self.t, "TARS")]
      with mock.patch.object(cp, "signed_index", lambda *a: cp.SignedIndex()), \
           mock.patch.object(cp, "publish_one", lambda spec, ctx: sent.append(spec["package"]) or []), \
           mock.patch("sys.stderr"):
        if refused:
          with self.assertRaisesRegex(Refused, r"\] B@14: installed or packed") as e:
            cp.main(argv)
          self.assertEqual(sent, [])                                     # not A either
          self.assertEqual(e.exception.exit_code, 4)                     # the CI waits on this one
        else:
          self.assertEqual(cp.main(argv), 0)                             # a nightly's dated path
          self.assertEqual(sent, ["A", "B", "C"])

  def test_a_package_published_on_its_build_manifest_alone_says_so(self):
    for ctx, why in (({"signed": {}}, "no signed manifest certifies it yet"), ({}, "--trust-manifest none")):
      with mock.patch("sys.stderr") as err:
        got = cp.certified_tarball(self.spec(checksum_file(self.local)), dict(ctx, store="", arch="el9"),
                                   self.local, os.path.join(self.t, "fetch"))
      self.assertEqual(got, self.local)
      said = "".join(str(c) for c in err.write.call_args_list)
      self.assertIn("build manifest's tarball_sha256 alone", said)
      self.assertIn(why, said)
    with mock.patch("sys.stderr") as err:
      self.signed(checksum_file(self.local), checksum_file(self.local))
    self.assertNotIn("alone", "".join(str(c) for c in err.write.call_args_list))
    with self.store({"b3://bucket": None}), mock.patch("sys.stderr") as err, \
         self.assertRaises(cp.NotCertified):
      self.certified(checksum_file(self.stored))
    self.assertNotIn("alone", "".join(str(c) for c in err.write.call_args_list))   # not published

  def test_the_package_root_is_the_packages_own(self):
    def tree(*dirs):
      d = tempfile.mkdtemp(dir=self.t)
      for x in dirs:
        os.makedirs(os.path.join(d, x))
        open(os.path.join(d, x, ".meta.json"), "w").close()
      return d
    d = tree("tc/Aaa/1-1", "tc/GCC/14-1", "tc/GCC/14-1/share/bundled/0")
    self.assertEqual(cp._locate_pkgroot(d, "GCC", "14-1"), os.path.join(d, "tc/GCC/14-1"))
    with self.assertRaisesRegex(BitsError, "several"):        # not the walk's first
      cp._locate_pkgroot(d)
    d = tree("tc/GCC/14-1", "tc/GCC/14-1/share/bundled/0")
    self.assertEqual(cp._locate_pkgroot(d), os.path.join(d, "tc/GCC/14-1"))   # shallowest
    with self.assertRaisesRegex(BitsError, "none"):
      cp._locate_pkgroot(tree())

  def test_a_relocation_script_from_an_old_bits_is_refused(self):
    script = os.path.join(self.t, "relocate-me.sh")
    with open(script, "w") as f:
      f.write(". ${THISDIR}/etc/profile.d/.bits-pkginfo\n")
    target = "/cvmfs/r/lcg/GCC/14"
    with self.assertRaisesRegex(Refused, "GCC@14: .*older than 2026-07-11"):
      cp.refuse_old_relocation(script, "GCC@14", target)
    with open(os.path.join(paths.SCRIPTS_DIR, "relocate-me.sh")) as f:
      current = f.read()
    with open(script, "w") as f:
      f.write(current)
    os.makedirs(os.path.join(self.t, "etc", "profile.d"))
    with open(os.path.join(self.t, "etc", "profile.d", ".bits-pkginfo"), "w") as f:
      f.write('PKG_DIR="/cvmfs/r/lcg"\n')                  # a --cvmfs-prefix build
    cp.refuse_old_relocation(script, "GCC@14", target)        # this bits' own: fine
    with open(script, "w") as f:                              # as between the two dates
      f.write(current.replace("|${PKG_DIR}|g;s|${PKG_DIR}|$INSTALL_BASE|g",
                              "|$INSTALL_BASE|g;s|${PKG_DIR}|$INSTALL_BASE|g"))
    with self.assertRaisesRegex(Refused, "older than 2026-10-09"):
      cp.refuse_old_relocation(script, "GCC@14", target)
    cp.refuse_old_relocation(script, "GCC@14", "/cvmfs/other/GCC/14")   # not in its target

  def test_publish_one_reports_an_old_tarball_as_its_failure(self):
    old = os.path.join(self.t, "old")
    os.makedirs(os.path.join(old, "tc", "GCC", "14-1"))
    for name, text in ((".meta.json", "{}"), ("relocate-me.sh", "true\n")):
      with open(os.path.join(old, "tc", "GCC", "14-1", name), "w") as f:
        f.write(text)
    with tarfile.open(self.local, "w:gz") as tf:
      tf.add(old, ".")
    tm = {"prefix": "/cvmfs/r/g", "path": "{prefix}/{pkg}/{version}/{arch}"}
    ctx = {"repo": "r", "tars_root": self.t, "arch": "el9", "tmpl_prefix": "", "templates": tm,
           "prefix_fallback": "/cvmfs/r", "tmp_dir": self.t, "submit": True}
    with mock.patch.object(cp, "tar_path", lambda s, r, a: self.local), \
         mock.patch.object(cp, "published_state", lambda c, p: {"exists": False}), \
         mock.patch.object(cp, "_publish_tar") as sent, \
         self.assertRaisesRegex(Refused, "older than 2026-07-11"):
      cp.publish_one(self.spec(checksum_file(self.local)), ctx)
    sent.assert_not_called()

  @unittest.skipUnless(cp.gnu_tar(), "publish packs with GNU tar --hard-dereference (not bsdtar)")
  def test_publish_one_publishes_the_certified_tree(self):
    tm = {"prefix": "/cvmfs/r/g", "path": "{prefix}/{pkg}/{version}/{arch}"}
    ctx = {"repo": "r", "tars_root": self.t, "arch": "el9", "tmpl_prefix": "", "templates": tm,
           "prefix_fallback": "/cvmfs/r", "tmp_dir": self.t, "submit": True, "store": "b3://b"}
    published = []

    def publish_tar(c, p, tar, *a, **k):
      with tarfile.open(tar) as tf:
        published.append(tf.extractfile("./which").read())
        published.append(tf.extractfile("./.build-hash").read())
      return "J"
    with self.store({"b3://b": self.stored}), \
         mock.patch.object(cp, "tar_path", lambda s, r, a: self.local), \
         mock.patch.object(cp, "published_state", lambda c, p: {"exists": False}), \
         mock.patch.object(cp, "_publish_tar", publish_tar):
      cp.publish_one(self.spec(checksum_file(self.stored)), ctx)
    self.assertEqual(published, [b"certified", (H + "\n").encode()])
    left = sorted(f for f in os.listdir(self.t) if not f.endswith(".tar"))   # _publish_tar's own
    self.assertEqual(left, ["TARS", "store-copy"])                            # nothing else left
    with self.store({"b3://b": None}), \
         mock.patch.object(cp, "tar_path", lambda s, r, a: self.local), \
         mock.patch.object(cp, "published_state", lambda c, p: {"exists": False}), \
         self.assertRaisesRegex(Refused, "no store"):
      cp.publish_one(self.spec(checksum_file(self.stored)), ctx)
    self.assertEqual(sorted(f for f in os.listdir(self.t) if not f.endswith(".tar")),
                     ["TARS", "store-copy"])                                # refused: none left


if __name__ == "__main__":
  unittest.main()
