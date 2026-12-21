"""Hash revision labels reuse the existing forced-revision path."""

import os
import tempfile
import unittest
from unittest.mock import patch

from bits.build.run import create_version_link, store_hashes
from bits.store.sync import RsyncRemoteSync
from bits.store.sync import HttpRemoteSync
from bits.recipes.packages import get_package_list
from bits.utilities import resolve_store_path, ver_rev
from bits.store.rev_index import marker_key, revision_from_tarball, revision_of
from bits.status import _scan_local_tars


class RevisionPolicyTest(unittest.TestCase):
    def specs(self, defaults=None, force=None, overrides=None):
        recipes = {
            "app": "package: app\nversion: '1'\n" + (force or "") + "---\necho build\n",
            "defaults-release": "package: defaults-release\nversion: '1'\n---\n",
        }
        specs = {}
        with patch("bits.recipes.packages.resolve_filename",
                   side_effect=lambda taps, pkg, cfg, gen: (pkg, "/recipes")), \
             patch("bits.recipes.packages.get_recipe_reader",
                   side_effect=lambda path, *a, **kw: lambda: recipes[path]), \
             patch("bits.recipes.packages.get_generated_packages", return_value={"/recipes": {}}), \
             patch("bits.recipes.packages.load_for_spec", return_value={}):
            get_package_list(
                packages=["app"], specs=specs, config_dir="/recipes",
                prefer_system=False, no_system="*", architecture="slc9_x86-64",
                disable=[], defaults=["release"],
                perform_prefer_check=lambda *a: (1, ""),
                perform_requirement_check=lambda *a: (0, ""),
                perform_validate_defaults=lambda *a: (True, "", None),
                overrides=overrides or {}, taps={}, log=lambda *a: None,
                defaults_meta=defaults or {},
            )
        for name in ("defaults-release", "app"):
            specs[name].update(commit_hash="0", is_devel_pkg=False)
            store_hashes(name, specs, consider_relocation=False)
            specs[name]["hash"] = specs[name]["remote_revision_hash"]
        return specs

    def test_hash_policy_preserves_identity_and_uses_each_packages_hash(self):
        normal = self.specs()
        hashed = self.specs({"revision_policy": "hash"})
        for name, spec in hashed.items():
            self.assertNotIn("force_revision", normal[name])
            self.assertEqual(spec["remote_revision_hash"], normal[name]["remote_revision_hash"])
            self.assertEqual(spec["force_revision"], spec["remote_revision_hash"])
            if name != "defaults-release":   # #121: its local hash is its remote hash
                self.assertNotEqual(spec["force_revision"], spec["local_revision_hash"])
            spec["revision"] = spec["force_revision"]
            self.assertEqual(ver_rev(spec), "1-" + spec["hash"])
            store_hashes(name, hashed, consider_relocation=False)
            self.assertEqual(spec["force_revision"], spec["hash"])
        self.assertNotEqual(hashed["app"]["force_revision"],
                            hashed["defaults-release"]["force_revision"])

    def test_explicit_revisions_keep_precedence(self):
        for value in ("", "rc1"):
            with self.subTest(value=value):
                spec = self.specs({"revision_policy": "hash"},
                                  force='force_revision: "' + value + '"\n')["app"]
                self.assertEqual(spec["force_revision"], value)
                spec = self.specs({"revision_policy": "hash"},
                                  overrides={"app": {"force_revision": value}})["app"]
                self.assertEqual(spec["force_revision"], value)
                spec = self.specs({"revision_policy": "hash", "force_revision": value})["app"]
                self.assertEqual(spec["force_revision"], value)

    def test_no_revision_is_force_revision_empty_with_the_same_hash(self):   # issue #154
        before = self.specs(force='force_revision: ""\n')["app"]
        spec = self.specs(force="no_revision: true\n")["app"]
        self.assertEqual((spec["force_revision"], spec["no_revision"]), ("", True))
        self.assertEqual(spec["remote_revision_hash"], before["remote_revision_hash"])   # nothing rebuilt
        off = self.specs(force="no_revision: false\n")["app"]
        self.assertNotIn("force_revision", off)
        self.assertEqual(off["remote_revision_hash"], self.specs()["app"]["remote_revision_hash"])
        spec = self.specs({"revision_policy": "hash"}, overrides={"app": {"no_revision": True}})["app"]
        self.assertEqual(spec["force_revision"], "")                       # not the hash label
        for bad in ('no_revision: "yes"\n', "no_revision: true\nforce_revision: rc1\n"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                self.specs(force=bad)
        spec = self.specs(force='no_revision: true\nforce_revision: ""\n')["app"]   # consistent
        self.assertEqual(spec["force_revision"], "")

    def test_null_global_revision_allows_hash_policy(self):
        spec = self.specs({"revision_policy": "hash", "force_revision": None})["app"]
        self.assertEqual(spec["force_revision"], spec["hash"])

    def test_hash_revision_layout_matches_upload(self):
        spec = self.specs({"revision_policy": "hash"})["app"]
        spec["revision"] = spec["force_revision"]
        arch = "slc9_x86-64"
        filename = "app-1-{}.{}.tar.gz".format(spec["hash"], arch)
        with tempfile.TemporaryDirectory() as workdir:
            create_version_link(spec, arch, workdir)
            link = os.path.join(workdir, "TARS", arch, "app", filename)
            self.assertEqual(os.readlink(link), "../../{}/store/{}/{}/{}".format(
                arch, spec["hash"][:2], spec["hash"], filename))
            sync = RsyncRemoteSync("remote", "remote", arch, workdir)
            command = sync.upload_shell_command(spec)
            self.assertIn(filename, command)
            self.assertIn("store/{}/{}".format(spec["hash"][:2], spec["hash"]), command)

    def test_hash_revision_round_trips_through_marker_and_local_caches(self):
        spec = self.specs({"revision_policy": "hash"})["app"]
        spec["revision"] = spec["force_revision"]
        arch = "slc9_x86-64"
        filename = "app-1-{}.{}.tar.gz".format(spec["hash"], arch)
        marker = marker_key(arch, "app", "1", spec["revision"])
        self.assertEqual(revision_from_tarball(filename, "app", "1", arch),
                         spec["revision"])
        self.assertEqual(revision_of(marker, arch, "app", "1"),
                         spec["revision"])

        with tempfile.TemporaryDirectory() as workdir:
            create_version_link(spec, arch, workdir)
            store_dir = os.path.join(workdir, resolve_store_path(arch, spec["hash"]))
            os.makedirs(store_dir)
            open(os.path.join(store_dir, filename), "wb").close()
            spec["remote_hashes"] = [spec["hash"]]
            spec["local_hashes"] = []
            self.assertTrue(_scan_local_tars(spec, workdir, arch))

            # The HTTP backend's early local-cache path must recognize the
            # uploaded content-object basename and avoid a remote request.
            sync = HttpRemoteSync("https://example.invalid", arch, workdir, False)
            with patch("bits.store.sync.requests.get",
                       side_effect=AssertionError("unexpected network fetch")):
                sync.fetch_tarball(spec)


class RevisionPolicyReviewTest(unittest.TestCase):
    """Follow-ups from the review of revision_policy: hash."""

    ARCH = "slc9_x86-64"
    HASH = "ab" + "c0" * 19   # a hex label that starts with letters lstrip("local") ate

    def test_pick_revision_accepts_a_hash_label(self):
        from bits.plan import pick_revision
        spec = {"package": "app", "version": "1"}
        names = ["app-1-%s.%s.tar.gz" % (self.HASH, self.ARCH)]
        self.assertEqual(pick_revision(names, spec, self.ARCH, forced=self.HASH), self.HASH)
        names += ["app-1-2.%s.tar.gz" % self.ARCH, "app-1-10.%s.tar.gz" % self.ARCH]
        self.assertEqual(pick_revision(names, spec, self.ARCH), "2")
        self.assertEqual(pick_revision(["app-1-local3.%s.tar.gz" % self.ARCH,
                                        "app-1-local12.%s.tar.gz" % self.ARCH],
                                       spec, self.ARCH, local=True), "local3")

    def test_devel_package_keeps_counter_revisions(self):
        from bits.hashing import _apply_revision_policy
        spec = {"revision_policy": "hash", "remote_revision_hash": self.HASH,
                "is_devel_pkg": True}
        _apply_revision_policy(spec)
        self.assertNotIn("force_revision", spec)
        spec["is_devel_pkg"] = False
        _apply_revision_policy(spec)
        self.assertEqual(spec["force_revision"], self.HASH)

    def test_build_hash_fallback_waits_until_remote_reuse_misses(self):
        from bits.hashing import apply_local_hash_fallback
        spec = {"_revision_policy_hash_injected": True,
                "remote_revision_hash": self.HASH,
                "local_revision_hash": "de" + "ad" * 19,
                "force_revision": self.HASH, "revision": self.HASH,
                "hash": self.HASH}
        self.assertFalse(apply_local_hash_fallback(spec, False, reusable=True))
        self.assertEqual(spec["hash"], self.HASH)
        self.assertEqual(spec["force_revision"], self.HASH)

        self.assertTrue(apply_local_hash_fallback(spec, False, reusable=False))
        self.assertEqual(spec["hash"], spec["local_revision_hash"])
        self.assertEqual(spec["force_revision"], spec["local_revision_hash"])
        self.assertFalse(apply_local_hash_fallback(spec, True, reusable=False))

    def test_plan_reuses_remote_hash_before_local_build_fallback(self):
        from bits.plan import REMOTE, classify
        spec = {"package": "app", "version": "1", "revision_policy": "hash",
                "_revision_policy_hash_injected": True,
                "force_revision": self.HASH, "remote_revision_hash": self.HASH,
                "local_revision_hash": "de" + "ad" * 19,
                "remote_hashes": [self.HASH], "local_hashes": [],
                "hash": self.HASH, "requires": []}

        class ReadOnlyStore:
            write_store = ""

            @staticmethod
            def list_store_tarballs(arch, pkg_hash):
                return ["app-1-{}.{}.tar.gz".format(pkg_hash, arch)]

        with tempfile.TemporaryDirectory() as work_dir:
            state, pkg_hash, revision = classify(
                spec, self.ARCH, work_dir, ReadOnlyStore(),
                can_list=True, write_store=False, trusted=None)
            self.assertEqual((state, pkg_hash, revision),
                             (REMOTE, self.HASH, self.HASH))

    def test_status_uses_local_hash_after_remote_lookup_misses(self):
        from bits.status import BUILD_FROM_SOURCE, _classify
        spec = {"package": "app", "version": "1", "revision_policy": "hash",
                "_revision_policy_hash_injected": True,
                "force_revision": self.HASH, "remote_revision_hash": self.HASH,
                "local_revision_hash": "de" + "ad" * 19,
                "remote_hashes": [self.HASH], "local_hashes": [],
                "hash": self.HASH, "revision": self.HASH}
        with tempfile.TemporaryDirectory() as work_dir:
            state = _classify(spec, work_dir, self.ARCH, sync_helper=None,
                              write_store=False)
        self.assertEqual(state, BUILD_FROM_SOURCE)
        self.assertEqual(spec["hash"], spec["local_revision_hash"])
        self.assertEqual(spec["revision"], spec["local_revision_hash"])

    def test_untracked_label_warns_and_never_stops(self):   # #140
        from bits.build import run as build
        specs = {"u": {}, "h": {"revision_policy": "hash"},
                 "ok": {"revision_policy": "hash", "force_revision": ""}}
        with patch.object(build, "warning") as warn, \
             patch.object(build, "die_on_error",
                          side_effect=lambda cond, msg: (_ for _ in ()).throw(SystemExit(msg)) if cond else None):
            build.check_untracked_labels(specs, ["u", "h", "ok"])
        self.assertEqual([c.args[1] for c in warn.call_args_list], ["u", "h"])

    def test_untracked_dependency_is_named_by_its_build_time_revision(self):   # #140
        import subprocess
        from bits.build.initdotsh import generate_initdotsh
        specs = {"libfoo": {"package": "libfoo", "version": "2.3", "revision": "1"},
                 "app": {"package": "app", "version": "1", "revision": "1",
                         "requires": ["libfoo"], "untracked_requires": ["libfoo"]}}
        with tempfile.TemporaryDirectory() as work_dir:
            script = generate_initdotsh("app", specs, self.ARCH, work_dir=work_dir)
            self.assertIn('[ -n "${LIBFOO_REVISION}" ] || . "$WORK_DIR/$BITS_ARCH_PREFIX"'
                          '/libfoo/2.3-1/etc/profile.d/init.sh', script)
            old = os.path.join(work_dir, self.ARCH, "libfoo", "2.3-1", "etc", "profile.d")
            os.makedirs(old)
            with open(os.path.join(old, "init.sh"), "w") as fh:
                fh.write("echo old-libfoo\n")
            base = {k: v for k, v in os.environ.items()
                    if k not in ("WORK_DIR", "BITS_ARCH_PREFIX", "LIBFOO_REVISION")}
            run = lambda env: subprocess.run(["bash", "-c", script], capture_output=True,
                                             text=True, env=dict(base, **env)).stdout
            self.assertIn("old-libfoo", run({}))                       # set up on its own
            self.assertNotIn("old-libfoo", run({"LIBFOO_REVISION": "2"}))  # new one first

    def test_fixed_label_of_another_package_stops_the_build(self):   # #146
        from unittest.mock import MagicMock
        from bits.build.revision import check_fixed_label
        def spec(**extra):
            return dict({"package": "fftw", "version": "3.3.10", "revision": "dev",
                         "remote_revision_hash": "new", "remote_hashes": ["new"]}, **extra)
        helper = MagicMock()
        helper.read_rev_markers.return_value = {"dev": "old"}
        with self.assertRaises(SystemExit):
            check_fixed_label(spec(), self.ARCH, helper, "b3://store")
        helper.read_rev_markers.return_value = {"dev": "new"}
        check_fixed_label(spec(), self.ARCH, helper, "b3://store")      # this package: reuse
        helper.read_rev_markers.reset_mock()
        check_fixed_label(spec(), self.ARCH, helper, "")                # no write store
        check_fixed_label(spec(revision=""), self.ARCH, helper, "b3://store")
        check_fixed_label(spec(_revision_policy_hash_injected=True), self.ARCH, helper, "b3://store")
        helper.read_rev_markers.assert_not_called()
        helper.read_rev_marker.assert_not_called()      # force_revision "" alone: no marker read

    def test_no_revision_of_another_package_stops_the_build(self):   # issue #154
        from unittest.mock import MagicMock
        from bits.build.revision import check_fixed_label
        spec = {"package": "fftw", "version": "3.3.10", "revision": "", "no_revision": True,
                "remote_revision_hash": "new", "remote_hashes": ["new"]}
        helper = MagicMock()
        helper.read_rev_marker.return_value = "old"
        with self.assertRaises(SystemExit):
            check_fixed_label(spec, self.ARCH, helper, "b3://store")
        helper.read_rev_marker.assert_called_with("fftw", "3.3.10", "", self.ARCH)
        helper.read_rev_marker.return_value = "new"
        check_fixed_label(spec, self.ARCH, helper, "b3://store")        # this package: reuse
        helper.read_rev_marker.return_value = None
        check_fixed_label(spec, self.ARCH, helper, "b3://store")        # not claimed yet
        helper.read_rev_marker.reset_mock()
        check_fixed_label(spec, self.ARCH, helper, "")                  # no write store
        helper.read_rev_marker.assert_not_called()

    def test_build_link_scan_parses_hash_labels(self):
        import re
        from bits.build.revision import tarball_link_regex, tarball_target_regex
        spec = {"package": "app", "version": "1"}
        for rev in (self.HASH, "3", "local2", None):
            name = "app-1%s.%s.tar.gz" % ("-" + rev if rev else "", self.ARCH)
            with self.subTest(rev=rev):
                self.assertTrue(tarball_link_regex(spec, self.ARCH).fullmatch(name))
                target = "../../%s/store/ab/%s/%s" % (self.ARCH, "ab" * 20, name)
                self.assertEqual(re.match(tarball_target_regex(spec, self.ARCH), target).groups(),
                                 ("ab" * 20, rev))
        self.assertIsNone(tarball_link_regex(spec, self.ARCH).fullmatch(
            "app-1-v2.%s.tar.gz" % self.ARCH))   # a sibling version, not a revision
        # characters a regex reads otherwise: the link and its target parse alike
        spec = {"package": "tauola++", "version": "1.1.8+cms(2)"}
        name = "tauola++-1.1.8+cms(2)-3.%s.tar.gz" % self.ARCH
        self.assertTrue(tarball_link_regex(spec, self.ARCH).fullmatch(name))
        target = "../../%s/store/ab/%s/%s" % (self.ARCH, "ab" * 20, name)
        self.assertEqual(re.match(tarball_target_regex(spec, self.ARCH), target).groups(),
                         ("ab" * 20, "3"))
        self.assertIsNone(re.match(tarball_target_regex({"package": "app", "version": "1.0"}, self.ARCH),
                                   target.replace("tauola++-1.1.8+cms(2)", "app-1x0")))
