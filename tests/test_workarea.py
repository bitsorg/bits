# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

from os import getcwd
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch, MagicMock  # In Python 3, mock is built-in
from collections import OrderedDict

from bits_helpers.workarea import updateReferenceRepoSpec, _apply_patches, _extract_source_archives
from bits_helpers.git import Git


class ExtractSourceArchivesTest(unittest.TestCase):
    """A corrupt/wrong-format source archive must fail cleanly (SystemExit via
    dieOnError), not crash the whole run with a CalledProcessError traceback."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_corrupt_tarball_fails_cleanly(self):
        # A file named like a tarball but containing non-archive bytes (e.g. a
        # 404 HTML page saved as the tarball).
        bogus = os.path.join(self.tmp, "pkg-1.0.tar.gz")
        with open(bogus, "w") as fh:
            fh.write("<html>404 Not Found</html>\n")
        with self.assertRaises(SystemExit):
            _extract_source_archives(self.tmp)

    def test_an_unchanged_archive_is_not_read_again(self):
        import io, json, tarfile
        tgz = os.path.join(self.tmp, "pkg-1.0.tar.gz")
        with tarfile.open(tgz, "w:gz") as tf:
            info = tarfile.TarInfo("pkg-1.0/README")
            info.size = 2
            tf.addfile(info, io.BytesIO(b"hi"))
        _extract_source_archives(self.tmp)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "README")))
        with patch("bits_helpers.workarea._archive_prefix_depth") as depth:
            _extract_source_archives(self.tmp)
        depth.assert_not_called()
        sentinel = os.path.join(self.tmp, ".bits_extracted")
        with open(sentinel) as f:
            older = {k: v for k, v in json.load(f).items() if k != "stats"}
        with open(sentinel, "w") as f:                     # as an older bits wrote it
            json.dump(older, f)
        _extract_source_archives(self.tmp)                 # read once, recorded
        with patch("bits_helpers.workarea._archive_prefix_depth") as depth:
            _extract_source_archives(self.tmp)
        depth.assert_not_called()
        os.utime(tgz, ns=(1, 1))                           # another file now
        with patch("bits_helpers.workarea._archive_prefix_depth", return_value=1) as depth:
            _extract_source_archives(self.tmp)
        depth.assert_called_once()


MOCK_SPEC = OrderedDict((
    ("package", "AliRoot"),
    ("source", "https://github.com/alisw/AliRoot"),
    ("scm", Git()),
    ("is_devel_pkg", False),
))


@patch("bits_helpers.workarea.debug", new=MagicMock())
@patch("bits_helpers.git.clone_speedup_options",
       new=MagicMock(return_value=["--filter=blob:none"]))
class WorkareaTestCase(unittest.TestCase):

    @patch("os.path.exists")
    @patch("os.makedirs")
    @patch("bits_helpers.git")
    @patch("bits_helpers.workarea.is_writeable", new=MagicMock(return_value=False))
    def test_reference_sources_reused(self, mock_git, mock_makedirs, mock_exists):
        """Check mirrors are reused when pre-existing, but not writable.

        In this case, make sure nothing is fetched, even when requested.
        """
        mock_exists.return_value = True
        spec = MOCK_SPEC.copy()
        updateReferenceRepoSpec(referenceSources="sw/MIRROR", p="AliRoot",
                                spec=spec, fetch=True)
        mock_exists.assert_any_call("%s/sw/MIRROR/aliroot" % getcwd())
        mock_makedirs.assert_called_with("%s/sw/MIRROR" % getcwd(), exist_ok=True)
        mock_git.assert_not_called()
        self.assertEqual(spec.get("reference"), "%s/sw/MIRROR/aliroot" % getcwd())

    @patch("os.path.exists")
    @patch("os.makedirs")
    @patch("codecs.open")
    @patch("bits_helpers.git.git")
    @patch("bits_helpers.workarea.is_writeable", new=MagicMock(return_value=True))
    def test_reference_sources_updated(self, mock_git, mock_open, mock_makedirs, mock_exists):
        """Check mirrors are updated when possible and git output is logged."""
        mock_exists.return_value = True
        mock_git.return_value = 0, "sentinel output"
        mock_open.return_value = MagicMock(
            __enter__=lambda *args, **kw: MagicMock(
                write=lambda output: self.assertEqual(output, "sentinel output")))
        spec = MOCK_SPEC.copy()
        updateReferenceRepoSpec(referenceSources="sw/MIRROR", p="AliRoot",
                                spec=spec, fetch=True)
        mock_exists.assert_any_call("%s/sw/MIRROR/aliroot" % getcwd())
        mock_exists.assert_has_calls([])
        mock_makedirs.assert_called_with("%s/sw/MIRROR" % getcwd(), exist_ok=True)
        mock_git.assert_called_once_with([
            "fetch", "-f", "--prune", "--filter=blob:none", spec["source"], "+refs/tags/*:refs/tags/*", "+refs/heads/*:refs/heads/*",
        ], directory="%s/sw/MIRROR/aliroot" % getcwd(), check=False, prompt=True)
        self.assertEqual(spec.get("reference"), "%s/sw/MIRROR/aliroot" % getcwd())

    @patch("os.path.exists")
    @patch("os.makedirs")
    @patch("codecs.open")
    @patch("bits_helpers.git.git")
    @patch("bits_helpers.workarea.is_writeable", new=MagicMock(return_value=True))
    def test_reference_sources_fetch_fails(self, mock_git, mock_open, mock_makedirs, mock_exists):
        """An existing mirror that cannot be fetched (offline) is used as it is."""
        mock_exists.return_value = True
        mock_git.return_value = 128, "fatal: unable to access"
        spec = MOCK_SPEC.copy()
        with self.assertLogs(level="WARNING") as logs:
            updateReferenceRepoSpec(referenceSources="sw/MIRROR", p="AliRoot",
                                    spec=spec, fetch=True)
        self.assertEqual(spec.get("reference"), "%s/sw/MIRROR/aliroot" % getcwd())
        self.assertIn("using the commits its mirror already has", "\n".join(logs.output))

    @patch("os.path.exists")
    @patch("os.makedirs")
    @patch("codecs.open")
    @patch("bits_helpers.git.git")
    @patch("bits_helpers.workarea.is_writeable", new=MagicMock(return_value=True))
    def test_reference_sources_updated_custom_refspec(self, mock_git, mock_open, mock_makedirs, mock_exists):
        """Check mirrors are updated with custom refspec when provided."""
        mock_exists.return_value = True
        mock_git.return_value = 0, "sentinel output"
        mock_open.return_value = MagicMock(
            __enter__=lambda *args, **kw: MagicMock(
                write=lambda output: self.assertEqual(output, "sentinel output")))
        spec = MOCK_SPEC.copy()
        spec["ref_match_rule"] = ["+refs/heads/master:refs/heads/master"]
        updateReferenceRepoSpec(referenceSources="sw/MIRROR", p="AliRoot",
                                spec=spec, fetch=True)
        mock_exists.assert_any_call("%s/sw/MIRROR/aliroot" % getcwd())
        mock_makedirs.assert_called_with("%s/sw/MIRROR" % getcwd(), exist_ok=True)
        mock_git.assert_called_once_with([
            "fetch", "-f", "--prune", "--filter=blob:none", spec["source"], "+refs/heads/master:refs/heads/master",
        ], directory="%s/sw/MIRROR/aliroot" % getcwd(), check=False, prompt=True)
        self.assertEqual(spec.get("reference"), "%s/sw/MIRROR/aliroot" % getcwd())

    @patch("os.path.exists")
    @patch("os.makedirs")
    @patch("bits_helpers.git")
    @patch("bits_helpers.workarea.is_writeable", new=MagicMock(return_value=False))
    def test_reference_sources_not_writable(self, mock_git, mock_makedirs, mock_exists):
        """Check nothing is fetched when mirror directory isn't writable."""
        mock_exists.side_effect = lambda path: not path.endswith("/aliroot")
        spec = MOCK_SPEC.copy()
        updateReferenceRepoSpec(referenceSources="sw/MIRROR", p="AliRoot",
                                spec=spec, fetch=True)
        mock_exists.assert_any_call("%s/sw/MIRROR/aliroot" % getcwd())
        mock_makedirs.assert_called_with("%s/sw/MIRROR" % getcwd(), exist_ok=True)
        mock_git.assert_not_called()
        self.assertNotIn("reference", spec,
                         "should delete spec['reference'], as no mirror exists")

    @patch("os.path.exists")
    @patch("os.makedirs")
    @patch("bits_helpers.git.git")
    @patch("bits_helpers.workarea.is_writeable", new=MagicMock(return_value=True))
    def test_reference_sources_created(self, mock_git, mock_makedirs, mock_exists):
        """Check the mirror directory is created when possible."""
        mock_git.return_value = 0, ""
        mock_exists.side_effect = lambda path: not path.endswith("/aliroot")
        spec = MOCK_SPEC.copy()
        updateReferenceRepoSpec(referenceSources="sw/MIRROR", p="AliRoot",
                                spec=spec, fetch=True)
        mock_exists.assert_any_call("%s/sw/MIRROR/aliroot" % getcwd())
        mock_makedirs.assert_called_with("%s/sw/MIRROR" % getcwd(), exist_ok=True)
        mock_git.assert_called_once_with([
            "clone", "--bare", spec["source"],
            "%s/sw/MIRROR/aliroot" % getcwd(), "--filter=blob:none",
        ], directory=".", check=False, prompt=True)
        self.assertEqual(spec.get("reference"), "%s/sw/MIRROR/aliroot" % getcwd())

    @patch("os.path.exists")
    @patch("os.makedirs")
    @patch("shutil.rmtree")
    @patch("bits_helpers.git.git")
    @patch("bits_helpers.workarea.is_writeable", new=MagicMock(return_value=True))
    def test_reference_repo_corrupt_reclone(self, mock_git, mock_rmtree,
                                            mock_makedirs, mock_exists):
        """A present-but-corrupt mirror (dir exists, no HEAD/objects — an
        interrupted clone) is wiped and re-cloned instead of failing the build."""
        mock_git.return_value = 0, ""
        # The mirror dir exists, but the bare-repo markers do not.
        mock_exists.side_effect = lambda p: not (p.endswith("/HEAD") or p.endswith("/objects"))
        spec = MOCK_SPEC.copy()
        updateReferenceRepoSpec(referenceSources="sw/MIRROR", p="AliRoot",
                                spec=spec, fetch=True)
        mock_rmtree.assert_called_once_with("%s/sw/MIRROR/aliroot" % getcwd(),
                                            ignore_errors=True)
        mock_git.assert_called_once_with([
            "clone", "--bare", spec["source"],
            "%s/sw/MIRROR/aliroot" % getcwd(), "--filter=blob:none",
        ], directory=".", check=False, prompt=True)
        self.assertEqual(spec.get("reference"), "%s/sw/MIRROR/aliroot" % getcwd())


@patch("bits_helpers.workarea.debug", new=MagicMock())
class ApplyPatchesTest(unittest.TestCase):
    """Tests for _apply_patches() — automatic patch application in checkout_sources."""

    def setUp(self):
        self.source_dir = tempfile.mkdtemp()
        # Place dummy patch files in the source dir (as bits does via shutil.copyfile)
        for name in ("fix-a.patch", "fix-b.patch"):
            open(os.path.join(self.source_dir, name), "w").close()

    def tearDown(self):
        shutil.rmtree(self.source_dir, ignore_errors=True)

    def _spec(self, patches=None, auto_patch=None):
        """Build a minimal spec dict."""
        s = OrderedDict()
        if patches is not None:
            s["patches"] = patches
        if auto_patch is not None:
            s["auto_patch"] = auto_patch
        return s

    # ------------------------------------------------------------------
    # No-op cases
    # ------------------------------------------------------------------

    @staticmethod
    def _patch_cmd(call_obj):
        """Return the command list (first positional arg) of a subprocess.run call."""
        return call_obj[0][0]

    @patch("subprocess.run")
    def test_no_patches_key_is_noop(self, mock_run):
        """spec without 'patches' key must not invoke patch(1) at all."""
        _apply_patches(self._spec(), self.source_dir)
        mock_run.assert_not_called()

    @patch("subprocess.run")
    def test_empty_patches_list_is_noop(self, mock_run):
        """spec with patches:[] must not invoke patch(1) at all."""
        _apply_patches(self._spec(patches=[]), self.source_dir)
        mock_run.assert_not_called()

    @patch("bits_helpers.workarea.shutil.which", return_value=None)
    @patch("subprocess.run", side_effect=FileNotFoundError(2, "No such file or directory: 'patch'"))
    def test_no_patch_program_says_so(self, mock_run, mock_which):
        with patch("bits_helpers.workarea.dieOnError", side_effect=SystemExit(1)) as die:
            with self.assertRaises(SystemExit):
                _apply_patches(self._spec(patches=["fix-a.patch"]), self.source_dir)
        self.assertIn("patch(1) is not installed on this host", die.call_args[0][1])
        self.assertIn("fix-a.patch", die.call_args[0][1])

    @patch("bits_helpers.workarea.shutil.which", return_value="/usr/bin/patch")
    @patch("subprocess.run", side_effect=FileNotFoundError(2, "No such file or directory: 'x'"))
    def test_another_missing_file_is_not_blamed_on_patch(self, mock_run, mock_which):
        with self.assertRaises(FileNotFoundError):
            _apply_patches(self._spec(patches=["fix-a.patch"]), self.source_dir)

    @patch("subprocess.run")
    def test_sentinel_skips_reapplication(self, mock_run):
        """If .bits_patched already exists, patches must not be reapplied."""
        open(os.path.join(self.source_dir, ".bits_patched"), "w").close()
        _apply_patches(self._spec(patches=["fix-a.patch"]), self.source_dir)
        mock_run.assert_not_called()

    @patch("subprocess.run")
    def test_auto_patch_false_skips_application(self, mock_run):
        """auto_patch=False must not invoke patch(1) (recipe applies its own)."""
        _apply_patches(self._spec(patches=["fix-a.patch", "fix-b.patch"], auto_patch=False),
                       self.source_dir)
        mock_run.assert_not_called()

    @patch("subprocess.run")
    def test_auto_patch_false_writes_no_sentinel(self, mock_run):
        """When auto-patching is off, the .bits_patched sentinel must NOT be written
        (the recipe owns idempotency)."""
        _apply_patches(self._spec(patches=["fix-a.patch"], auto_patch=False), self.source_dir)
        self.assertFalse(os.path.exists(os.path.join(self.source_dir, ".bits_patched")))

    @patch("subprocess.run")
    def test_auto_patch_true_default_still_applies(self, mock_run):
        """auto_patch=True (and the absent-key default) must apply patches as before."""
        _apply_patches(self._spec(patches=["fix-a.patch"], auto_patch=True), self.source_dir)
        mock_run.assert_called_once()

    # ------------------------------------------------------------------
    # Happy-path: correct invocations and sentinel creation
    # ------------------------------------------------------------------

    @patch("subprocess.run")
    def test_single_patch_invocation(self, mock_run):
        """A single patch must be applied with patch -p1 --batch --input <path> in source_dir."""
        _apply_patches(self._spec(patches=["fix-a.patch"]), self.source_dir)
        expected_patch_path = os.path.join(self.source_dir, "fix-a.patch")
        mock_run.assert_called_once()
        self.assertEqual(self._patch_cmd(mock_run.call_args),
                         ["patch", "-p1", "--batch", "--input", expected_patch_path])
        self.assertEqual(mock_run.call_args[1].get("cwd"), self.source_dir)

    @patch("subprocess.run")
    def test_multiple_patches_applied_in_order(self, mock_run):
        """Multiple patches must be applied in declaration order."""
        _apply_patches(
            self._spec(patches=["fix-a.patch", "fix-b.patch"]),
            self.source_dir,
        )
        expected_a = os.path.join(self.source_dir, "fix-a.patch")
        expected_b = os.path.join(self.source_dir, "fix-b.patch")
        self.assertEqual(mock_run.call_count, 2)
        self.assertEqual(self._patch_cmd(mock_run.call_args_list[0]),
                         ["patch", "-p1", "--batch", "--input", expected_a])
        self.assertEqual(self._patch_cmd(mock_run.call_args_list[1]),
                         ["patch", "-p1", "--batch", "--input", expected_b])
        self.assertEqual(mock_run.call_args_list[0][1].get("cwd"), self.source_dir)
        self.assertEqual(mock_run.call_args_list[1][1].get("cwd"), self.source_dir)

    @patch("subprocess.run")
    def test_sentinel_written_on_success(self, mock_run):
        """After successful application .bits_patched sentinel must be created."""
        sentinel = os.path.join(self.source_dir, ".bits_patched")
        self.assertFalse(os.path.exists(sentinel))
        _apply_patches(self._spec(patches=["fix-a.patch"]), self.source_dir)
        self.assertTrue(os.path.exists(sentinel),
                        ".bits_patched sentinel must exist after successful patch application")

    @patch("subprocess.run")
    def test_inline_checksum_suffix_stripped(self, mock_run):
        """Patch entries may carry a ',algo:digest' suffix; only the filename is used."""
        _apply_patches(
            self._spec(patches=["fix-a.patch,sha256:deadbeef"]),
            self.source_dir,
        )
        expected_path = os.path.join(self.source_dir, "fix-a.patch")
        mock_run.assert_called_once()
        self.assertEqual(self._patch_cmd(mock_run.call_args),
                         ["patch", "-p1", "--batch", "--input", expected_path])
        self.assertEqual(mock_run.call_args[1].get("cwd"), self.source_dir)

    @patch("subprocess.run")
    def test_patch_strip_uses_declared_level(self, mock_run):
        """A patch whose recipe declared strip=0 (spec['patch_strip']) must be
        applied with patch -p0, not the -p1 default."""
        spec = self._spec(patches=["fix-a.patch"])
        spec["patch_strip"] = {"fix-a.patch": 0}
        _apply_patches(spec, self.source_dir)
        expected = os.path.join(self.source_dir, "fix-a.patch")
        mock_run.assert_called_once()
        self.assertEqual(self._patch_cmd(mock_run.call_args),
                         ["patch", "-p0", "--batch", "--input", expected])

    def test_patchset_fingerprint_follows_the_strip_level(self):
        """A tree patched at another strip level is not reused: a declared level
        changes the fingerprint, the -p1 default (implicit or explicit) does not."""
        from bits_helpers.workarea import _patchset_fingerprint
        fp = lambda strip: _patchset_fingerprint(dict(self._spec(patches=["fix-a.patch"]),
                                                      patch_strip=strip), self.source_dir)
        self.assertEqual(fp({}), fp({"fix-a.patch": 1}))
        self.assertNotEqual(fp({}), fp({"fix-a.patch": 0}))
        self.assertEqual(fp({"fix-b.patch": 0}), fp({}))   # another patch's level

    @patch("subprocess.run")
    def test_patch_strip_absent_defaults_to_p1(self, mock_run):
        """Without a declared strip, application stays at the -p1 default."""
        _apply_patches(self._spec(patches=["fix-a.patch"]), self.source_dir)
        self.assertEqual(self._patch_cmd(mock_run.call_args)[:2], ["patch", "-p1"])

    # ------------------------------------------------------------------
    # Failure path: no sentinel on error
    # ------------------------------------------------------------------

    @patch("bits_helpers.workarea.dieOnError")
    @patch("subprocess.run",
           side_effect=subprocess.CalledProcessError(1, "patch"))
    def test_patch_failure_calls_dieOnError(self, mock_run, mock_die):
        """A failing patch(1) call must invoke dieOnError with a descriptive message."""
        _apply_patches(self._spec(patches=["fix-a.patch"]), self.source_dir)
        mock_die.assert_called_once()
        args = mock_die.call_args[0]
        self.assertTrue(args[0], "dieOnError must be called with truthy error flag")
        self.assertIn("fix-a.patch", args[1], "error message must name the failing patch file")

    @patch("bits_helpers.workarea.dieOnError")
    @patch("subprocess.run",
           side_effect=subprocess.CalledProcessError(1, "patch"))
    def test_no_sentinel_on_failure(self, mock_run, mock_die):
        """If patch(1) fails, .bits_patched must NOT be created."""
        sentinel = os.path.join(self.source_dir, ".bits_patched")
        _apply_patches(self._spec(patches=["fix-a.patch"]), self.source_dir)
        self.assertFalse(os.path.exists(sentinel),
                         ".bits_patched must not exist after a failed patch application")


@unittest.skipUnless(shutil.which("git") and shutil.which("patch"), "needs git and patch")
@patch("bits_helpers.workarea.debug", new=MagicMock())
class GitSourcePatchTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "upstream")
        self.work_dir = os.path.join(self.tmp, "sw")
        self.pkgdir = os.path.join(self.tmp, "recipes")
        os.makedirs(self.repo)
        os.makedirs(os.path.join(self.pkgdir, "patches"))
        with open(os.path.join(self.repo, "hello.txt"), "w") as fh:
            fh.write("hello\n")
        git = ["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        subprocess.run(git + ["add", "hello.txt"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "init"], check=True)
        subprocess.run(git + ["tag", "v1.0"], check=True)
        with open(os.path.join(self.pkgdir, "patches", "hello.patch"), "w") as fh:
            fh.write("--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-hello\n+hello patched\n")
        with open(os.path.join(self.pkgdir, "patches", "new.patch"), "w") as fh:
            fh.write("--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+new\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _checkout(self, patches=("hello.patch",)):
        from bits_helpers.workarea import checkout_sources
        from bits_helpers.utilities import short_commit_hash
        spec = OrderedDict((
            ("package", "mylib"),
            ("version", "1.0"),
            ("source", self.repo),
            ("tag", "v1.0"),
            ("commit_hash", "v1.0"),
            ("scm", Git()),
            ("is_devel_pkg", False),
            ("pkgdir", self.pkgdir),
            ("patches", list(patches)),
        ))
        checkout_sources(spec, self.work_dir, None, False)
        return os.path.join(self.work_dir, "SOURCES", "mylib", "1.0", short_commit_hash(spec))

    def _read(self, source_dir, name):
        with open(os.path.join(source_dir, name)) as fh:
            return fh.read()

    def test_fresh_clone_is_patched(self):
        """First build: the patch is applied after the clone."""
        self.assertEqual(self._read(self._checkout(), "hello.txt"), "hello patched\n",
                         "patch was not applied after cloning")

    def test_existing_checkout_is_patched_again(self):
        """Rebuild: the reused checkout is reset and patched again."""
        self._checkout()
        self.assertEqual(self._read(self._checkout(), "hello.txt"), "hello patched\n",
                         "reused checkout was built without its patch")

    def test_a_file_a_patch_creates_stays_on_every_build(self):
        """A file added by a patch is there on every build, not only the first."""
        for build in range(1, 4):
            self.assertEqual(self._read(self._checkout(["new.patch"]), "new.txt"), "new\n",
                             "new.txt missing on build %d" % build)

    def test_a_file_from_a_dropped_patch_is_removed(self):
        """Dropping a patch from the recipe also removes the file it added."""
        self._checkout(["hello.patch", "new.patch"])
        source_dir = self._checkout(["hello.patch"])
        self.assertFalse(os.path.exists(os.path.join(source_dir, "new.txt")),
                         "new.txt from the dropped patch is still there")

    def test_a_package_without_patches_gets_a_clean_tree(self):
        """No patches: leftovers from the last build are still removed."""
        source_dir = self._checkout(())
        with open(os.path.join(source_dir, "leftover.txt"), "w") as fh:
            fh.write("from the last build\n")
        self._checkout(())
        self.assertFalse(os.path.exists(os.path.join(source_dir, "leftover.txt")),
                         "leftover.txt survived the rebuild")
        self.assertEqual(self._read(source_dir, "hello.txt"), "hello\n",
                         "the source itself was changed")

    def test_an_ignored_file_is_removed(self):
        """Files matched by .gitignore (e.g. generated ones) are removed too."""
        source_dir = self._checkout()
        with open(os.path.join(source_dir, ".git", "info", "exclude"), "a") as fh:
            fh.write("*.gen\n")
        with open(os.path.join(source_dir, "configure.gen"), "w") as fh:
            fh.write("generated\n")
        self._checkout()
        self.assertFalse(os.path.exists(os.path.join(source_dir, "configure.gen")),
                         "ignored file survived the rebuild (clean without -x?)")

    def test_a_nested_git_repository_is_kept(self):
        """A nested repository, like a submodule, is left alone."""
        source_dir = self._checkout()
        sub = os.path.join(source_dir, "sub")
        subprocess.run(["git", "init", "-q", sub], check=True)
        with open(os.path.join(sub, "file.txt"), "w") as fh:
            fh.write("submodule\n")
        self._checkout()
        self.assertTrue(os.path.exists(os.path.join(sub, "file.txt")),
                        "nested repository was deleted (clean with -ff?)")
        self.assertEqual(self._read(sub, "file.txt"), "submodule\n")


class SourceCheckoutValidityTest(unittest.TestCase):
    """_is_valid_source_checkout: a git source dir with no .git is not usable."""

    def test_validity(self):
        from bits_helpers.workarea import _is_valid_source_checkout
        d = tempfile.mkdtemp()
        try:
            # git scm, dir with no .git (recipe removed it / interrupted clone)
            self.assertFalse(_is_valid_source_checkout(d, Git()))
            # git scm, dir with a .git → valid
            os.makedirs(os.path.join(d, ".git"))
            self.assertTrue(_is_valid_source_checkout(d, Git()))
            # non-git SCM → assumed valid (never re-cloned by this check)
            class _Sapling:
                name = "Sapling"
            self.assertTrue(_is_valid_source_checkout(d + "/absent", _Sapling()))
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
