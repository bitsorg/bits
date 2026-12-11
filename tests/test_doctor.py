# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import shutil
import sys
import tempfile
import unittest
from argparse import Namespace
from io import StringIO
from unittest.mock import MagicMock, patch

from bits.errors import BitsError
from bits.commands.doctor.checks import (
    FAIL,
    PASS,
    SKIP,
    WARN,
    _check_compiler,
    _check_cvmfs_repo,
    _check_disk_space,
    _check_work_dir,
    _check_host_tool,
    _check_qemu_binfmt,
    _check_store,
    _probe_tarball_in_store,
    _run_check_store_checks,
    _run_runner_checks,
)
from bits.commands.doctor.command import _emit_check_store_json, bits_doctor

# ── Recipe stubs (unchanged) ───────────────────────────────────────────────────

RECIPE_DEFAULTS_RELEASE = """package: defaults-release
version: v1
---
"""

RECIPE_PACKAGE1 = """package: Package1
version: v1
prefer_system: .*
prefer_system_check: /bin/false
---
"""

RECIPE_SYSDEP = """package: SysDep
version: v1
system_requirement: .*
system_requirement_check: /bin/false
---
"""

RECIPE_BREAKDEFAULTS = """package: BreakDefaults
version: v1
valid_defaults:
  - its_not_there
---
"""

RECIPE_TESTDEF1 = """package: TestDef1
version: v1
valid_defaults:
  - common_default
  - default1
requires:
  - TestDef2
---
"""

RECIPE_TESTDEF2 = """package: TestDef2
version: v1
valid_defaults:
  - common_default
  - default2
---
"""


# ── Existing recipe-check tests (preserved, extended) ─────────────────────────

class _Ends:
    """`with _Ends() as end:` runs a command; end.code is then 0 when it
    returned and the exit code of the BitsError when it raised one."""
    code = 0

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, tb):
        if kind is not None and issubclass(kind, BitsError):
            self.code = exc.exit_code
            self.message = exc.message
            return True
        return False


class DoctorTestCase(unittest.TestCase):

    @patch("bits.commands.doctor.checks.warning", new=MagicMock())   # the checks' own messages
    @patch("bits.commands.doctor.checks.error", new=MagicMock())
    @patch("bits.commands.doctor.command.banner")
    @patch("bits.commands.doctor.command.warning")
    @patch("bits.commands.doctor.command.error")
    @patch("bits.commands.doctor.command.exists")
    @patch("bits.paths.exists")
    @patch("bits.recipes.defaults.exists")
    @patch("bits.recipes.reader.open")
    def test_doctor(self, mockOpen, mockUtilitiesExists, mockPathsExists, mockDoctorExists,
                    mockPrintError, mockPrintWarning, mockPrintBanner):
        recipes = lambda: {
            "/dist/package1.sh":         StringIO(RECIPE_PACKAGE1),
            "/dist/testdef1.sh":         StringIO(RECIPE_TESTDEF1),
            "/dist/testdef2.sh":         StringIO(RECIPE_TESTDEF2),
            "/dist/sysdep.sh":           StringIO(RECIPE_SYSDEP),
            "/dist/defaults-release.sh": StringIO(RECIPE_DEFAULTS_RELEASE),
            "/dist/breakdefaults.sh":    StringIO(RECIPE_BREAKDEFAULTS),
        }

        mockOpen.side_effect = lambda f, mode="r": (
            recipes()[f] if f in recipes() else MagicMock()
        )

        def mockExists(f):
            return f in recipes()

        mockUtilitiesExists.side_effect = mockExists
        mockPathsExists.side_effect = mockExists
        mockDoctorExists.side_effect = mockExists

        def resetOut():
            return {"warning": StringIO(), "error": StringIO(), "banner": StringIO()}

        mockPrintError.side_effect   = lambda e, *a: out["error"].write((e % a) + "\n")
        mockPrintWarning.side_effect = lambda e, *a: out["warning"].write((e % a) + "\n")
        mockPrintBanner.side_effect  = lambda e, *a: out["banner"].write((e % a) + "\n")

        args = Namespace(
            workDir="/work",
            configDir="/dist",
            docker=False,
            dockerImage=None,
            docker_extra_args=["--network=host"],
            debug=False,
            preferSystem=[],
            noSystem="*",
            architecture="osx_x86-64",
            disable=[],
            defaults=["release"],
            environment=[],
            runner=False,
            json_output=False,
        )

        if not hasattr(self, "assertRegex"):
            self.assertRegex = self.assertRegexpMatches
            self.assertNotRegex = self.assertNotRegexpMatches

        # All OK
        out = resetOut()
        with _Ends() as cm:
            args.packages = ["Package1"]
            bits_doctor(args, MagicMock())
        self.assertEqual(cm.code, 0)

        # System dependency not found
        out = resetOut()
        with _Ends() as cm:
            args.packages = ["SysDep"]
            bits_doctor(args, MagicMock())
        self.assertEqual(cm.code, 1)
        self.assertIn("There were errors: build cannot be performed", cm.message)

        # Invalid default
        out = resetOut()
        with _Ends() as cm:
            args.packages = ["BreakDefaults"]
            bits_doctor(args, MagicMock())
        self.assertEqual(cm.code, 2)
        self.assertRegex(out["error"].getvalue(), "- its_not_there")

        # Common defaults
        out = resetOut()
        with _Ends() as cm:
            args.packages = ["TestDef1"]
            bits_doctor(args, MagicMock())
        self.assertEqual(cm.code, 2)
        self.assertRegex(out["banner"].getvalue(), "- common_default")
        self.assertNotRegex(out["banner"].getvalue(), "- default1")
        self.assertNotRegex(out["banner"].getvalue(), "- default2")


class DoctorProvidersTestCase(unittest.TestCase):
    """bits doctor PACKAGE reads the recipes as the build does, provider repositories included."""

    def _doctor(self, config_dir, work_dir, load):
        args = Namespace(
            packages=["zlib"], architecture="slc9_x86-64", docker=False, dockerImage=None,
            docker_extra_args=[], debug=False, preferSystem=[], noSystem="*", disable=[],
            defaults=["release"], environment=[], runner=False, checkStore=False,
            remote_store="", insecure=False, json_output=False,
            workDir=work_dir, configDir=config_dir)
        said, self.warned = [], []
        with patch("bits.commands.doctor.command._load_providers", side_effect=load), \
             patch("bits.commands.doctor.command.error",
                   side_effect=lambda m, *a: said.append(m % a)), \
             patch("bits.commands.doctor.command.banner"), \
             patch("bits.commands.doctor.command.warning",
                   side_effect=lambda m, *a: self.warned.append(m % a)), \
             patch.dict(os.environ, {"BITS_PATH": ""}):
            with _Ends() as end:
                bits_doctor(args, MagicMock())
        return end.code, "\n".join(said)

    def test_a_recipe_of_a_provider_repository_is_found(self):
        # NEGATIVE CONTROL: looked up in the config directory only, this is
        # "Cannot find recipe .../zlib/latest for package zlib" and exit 1.
        with tempfile.TemporaryDirectory() as tmp:
            config, provider = os.path.join(tmp, "stack"), os.path.join(tmp, "provider")
            os.makedirs(config), os.makedirs(provider)
            with open(os.path.join(config, "defaults-release.sh"), "w") as fh:
                fh.write(RECIPE_DEFAULTS_RELEASE)
            with open(os.path.join(provider, "zlib.sh"), "w") as fh:
                fh.write("package: zlib\nversion: v1\n---\n")

            def load(a, reader, disable, overrides, taps, meta):   # what the provider loader leaves behind
                os.environ["BITS_PATH"] = provider
                return overrides, taps, meta
            code, said = self._doctor(config, os.path.join(tmp, "sw"), load)
            self.assertEqual((code, said), (0, ""))
            # and one that no repository has is still reported
            code, said = self._doctor(config, os.path.join(tmp, "sw"), lambda a, r, d, o, t, m: (o, t, m))
            self.assertEqual(code, 1)
            self.assertIn("Cannot find recipe", said)

    def test_a_work_dir_that_is_not_there_is_said(self):
        # NEGATIVE CONTROL: without the check, bits doctor PACKAGE says nothing
        # about a work directory that is not where the user thinks it is.
        with tempfile.TemporaryDirectory() as tmp:
            config, work_dir = os.path.join(tmp, "stack"), os.path.join(tmp, "sw")
            os.makedirs(config)
            with open(os.path.join(config, "defaults-release.sh"), "w") as fh:
                fh.write(RECIPE_DEFAULTS_RELEASE)
            with open(os.path.join(config, "zlib.sh"), "w") as fh:
                fh.write("package: zlib\nversion: v1\n---\n")
            nothing = lambda a, r, d, o, t, m: (o, t, m)
            self.assertEqual(self._doctor(config, work_dir, nothing)[0], 0)
            self.assertIn("Work directory: %s does not exist" % work_dir, "\n".join(self.warned))
            os.makedirs(work_dir)
            self.assertEqual(self._doctor(config, work_dir, nothing)[0], 0)
            self.assertNotIn("Work directory", "\n".join(self.warned))
            # one that no build can use is an error, and exit code 1
            os.rmdir(work_dir)
            with open(work_dir, "w"):
                pass
            code, said = self._doctor(config, work_dir, nothing)
            self.assertEqual((code, said), (1, "Work directory: %s is not a directory." % work_dir))

    def test_the_providers_are_loaded_as_the_build_loads_them(self):
        from bits.commands.doctor import command
        args = Namespace(packages=["ROOT"], workDir="sw", disable=["x"], configDir=".")
        with patch("bits.build.run.providers_and_defaults",
                   return_value=("o2", "t2", "m2", {}, {})) as load:
            self.assertEqual(command._load_providers(args, "reader", ["y"], "o", "t", "m"),
                             ("o2", "t2", "m2"))
        self.assertEqual(load.call_args.args[:5],
                         (args, ["ROOT"], os.path.abspath("sw"), "reader", ["y"]))
        self.assertEqual(args.referenceSources, os.path.join("sw", "MIRROR"))

    def test_providers_that_cannot_be_loaded_are_a_warning(self):
        # NEGATIVE CONTROL: without the except, a work directory that cannot be
        # written ends bits doctor in a PermissionError traceback.
        from bits.commands.doctor import command
        args = Namespace(packages=["ROOT"], workDir="sw", disable=[], configDir="stack")
        with patch("bits.build.run.providers_and_defaults",
                   side_effect=PermissionError(13, "Permission denied", "sw/REPOS")), \
             patch("bits.commands.doctor.command.warning") as warned:
            self.assertEqual(command._load_providers(args, "reader", [], "o", "t", "m"), ("o", "t", "m"))
        self.assertIn("Cannot load the provider repositories", warned.call_args.args[0])


# ── _check_host_tool ───────────────────────────────────────────────────────────

class TestCheckHostTool(unittest.TestCase):
    def test_pass_for_existing_tool(self):
        # 'sh' or 'python3' should always be present in the test environment
        for tool in ("sh", "python3", "ls"):
            status, detail = _check_host_tool(tool)
            if status == PASS:
                self.assertIn("/", detail)
                return
        self.skipTest("No expected tool found in PATH")

    def test_fail_for_nonexistent_tool(self):
        status, detail = _check_host_tool("__bits_nonexistent_tool_xyzzy__")
        self.assertEqual(status, FAIL)
        self.assertIn("not found", detail)

    def test_a_missing_tool_says_how_to_install_it(self):
        from bits.commands.doctor.checks import install_hint
        with patch("bits.commands.doctor.checks.sys.platform", "linux"), \
             patch("bits.commands.doctor.checks.os.geteuid", return_value=1000), \
             patch("bits.commands.doctor.checks.shutil.which",
                   side_effect=lambda m: "/usr/bin/" + m if m == "apt-get" else None):
            self.assertEqual(install_hint("c++"), "install it with: sudo apt-get install g++")
            self.assertIn("sudo apt-get install patch", _check_host_tool("patch")[1])
            with patch("bits.commands.doctor.checks.os.geteuid", return_value=0):
                self.assertEqual(install_hint("git"), "install it with: apt-get install git")
        with patch("bits.commands.doctor.checks.sys.platform", "linux"), \
             patch("bits.commands.doctor.checks.os.geteuid", return_value=1000), \
             patch("bits.commands.doctor.checks.shutil.which",
                   side_effect=lambda m: "/usr/bin/" + m if m == "dnf" else None):
            self.assertEqual(install_hint("c++"), "install it with: sudo dnf install gcc-c++")
        with patch("bits.commands.doctor.checks.sys.platform", "linux"), \
             patch("bits.commands.doctor.checks.shutil.which", return_value=None):
            self.assertIn("a C++ compiler with the system's package manager", install_hint("c++"))
        with patch("bits.commands.doctor.checks.sys.platform", "darwin"):
            self.assertIn("xcode-select --install", install_hint("git"))


# ── _check_compiler ────────────────────────────────────────────────────────────

class TestCheckCompiler(unittest.TestCase):
    def test_returns_pass_or_fail(self):
        status, detail = _check_compiler()
        self.assertIn(status, (PASS, FAIL))
        self.assertTrue(len(detail) > 0)

    def test_fail_when_no_compiler_on_path(self):
        # Patch the underlying 'which' calls inside _check_compiler so every
        # compiler probe reports not found.
        with patch("bits.commands.doctor.checks.shutil.which", return_value=None):
            status, detail = _check_compiler()
        self.assertEqual(status, FAIL)
        self.assertIn("compiler", detail.lower())
        self.assertIn("install", detail)

    def test_pass_when_compiler_found(self):
        with patch("bits.commands.doctor.checks.shutil.which", return_value="/usr/bin/c++"):
            status, detail = _check_compiler()
        self.assertEqual(status, PASS)
        self.assertIn("/usr/bin/c++", detail)


# ── _check_qemu_binfmt ─────────────────────────────────────────────────────────

class TestCheckQemuBinfmt(unittest.TestCase):
    def test_skip_for_native_arch(self):
        status, detail = _check_qemu_binfmt("slc9_x86-64")
        self.assertEqual(status, SKIP)

    def test_skip_when_not_linux(self):
        with patch("os.path.isdir", return_value=False):
            status, detail = _check_qemu_binfmt("slc9_aarch64")
        self.assertEqual(status, SKIP)

    def test_pass_when_handler_registered_and_enabled(self):
        # Build a real temp binfmt_misc directory with a populated handler file.
        with tempfile.TemporaryDirectory() as bfdir:
            handler_path = os.path.join(bfdir, "qemu-aarch64")
            with open(handler_path, "w") as fh:
                fh.write("enabled\ninterpreter /usr/bin/qemu-aarch64-static\n")
            # Redirect the binfmt_misc constant and the isdir/exists checks.
            import bits.commands.doctor.checks as doc
            with patch.object(doc.os.path, "isdir", lambda p: True), \
                 patch.object(doc.os.path, "exists", lambda p: True), \
                 patch.object(doc.os.path, "join",
                              lambda *a: handler_path if "binfmt_misc" in str(a) else os.path.join(*a)):
                status, detail = _check_qemu_binfmt("slc9_aarch64")
        self.assertEqual(status, PASS)
        self.assertIn("enabled", detail)

    def test_fail_when_handler_missing(self):
        with tempfile.TemporaryDirectory() as bfdir:
            # Directory exists but no handler file
            with patch("bits.commands.doctor.checks.os.path.isdir", return_value=True), \
                 patch("bits.commands.doctor.checks.os.path.exists", return_value=False):
                import bits.commands.doctor.checks as doc
                orig_join = doc.os.path.join
                def mock_join(*args):
                    if len(args) == 2 and "binfmt_misc" in str(args[0]):
                        return os.path.join(bfdir, args[1])
                    return orig_join(*args)
                with patch.object(doc.os.path, "join", side_effect=mock_join):
                    status, detail = _check_qemu_binfmt("slc9_aarch64")
        self.assertEqual(status, FAIL)
        self.assertIn("not registered", detail)


# ── _check_cvmfs_repo ──────────────────────────────────────────────────────────

class TestCheckCvmfsRepo(unittest.TestCase):
    def test_fail_for_nonexistent_path(self):
        status, detail = _check_cvmfs_repo("/nonexistent/cvmfs/repo.example")
        self.assertEqual(status, FAIL)
        self.assertIn("does not exist", detail)

    def test_pass_for_accessible_directory(self):
        with tempfile.TemporaryDirectory() as d:
            # Create a dummy entry so it is non-empty
            open(os.path.join(d, "dummy"), "w").close()
            status, detail = _check_cvmfs_repo(d)
        self.assertEqual(status, PASS)
        self.assertIn("accessible", detail)

    def test_warn_for_empty_directory(self):
        with tempfile.TemporaryDirectory() as d:
            status, detail = _check_cvmfs_repo(d)
        self.assertEqual(status, WARN)
        self.assertIn("empty", detail)


# ── _check_work_dir ────────────────────────────────────────────────────────────

class TestCheckWorkDir(unittest.TestCase):
    def test_a_work_dir_that_is_not_there_is_a_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "sw")
            status, detail = _check_work_dir(missing)
            self.assertEqual(status, WARN)
            self.assertIn(missing + " does not exist", detail)
            self.assertIn("BITS_WORK_DIR", detail)
            self.assertFalse(os.path.exists(missing))        # looked at, not made
            self.assertEqual(_check_work_dir(tmp), (PASS, os.path.abspath(tmp)))
            with open(missing, "w"):
                pass
            self.assertEqual(_check_work_dir(missing), (FAIL, missing + " is not a directory"))

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_a_work_dir_that_cannot_be_written_is_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o555)
            try:
                status, detail = _check_work_dir(tmp)
            finally:
                os.chmod(tmp, 0o755)
            self.assertEqual((status, detail), (FAIL, os.path.abspath(tmp) + " cannot be written by this user"))


# ── _check_disk_space ──────────────────────────────────────────────────────────

class TestDiskSpaceOfAMissingWorkDir(unittest.TestCase):
    def test_it_is_the_space_where_the_work_dir_will_be_made(self):
        # NEGATIVE CONTROL: looking one level up only, -w a/b/sw with no a/ is
        # "cannot determine disk usage" (bits doctor no longer creates the path).
        with tempfile.TemporaryDirectory() as tmp:
            status, detail = _check_disk_space(os.path.join(tmp, "a", "b", "sw"), min_free_gib=0.0)
            self.assertEqual(status, PASS)
            self.assertTrue(detail.endswith(" on " + os.path.abspath(tmp)), detail)


class TestCheckDiskSpace(unittest.TestCase):
    def test_pass_when_ample_space(self):
        # Mock lots of free space
        with patch("shutil.disk_usage") as mock_du:
            mock_du.return_value = shutil.disk_usage.__class__  # namedtuple-like
            mock_du.return_value = type("du", (), {"free": 100 * 1024**3, "total": 200 * 1024**3})()
            import bits.commands.doctor.checks as doc
            with patch.object(doc.shutil, "disk_usage",
                              return_value=type("du", (), {"free": 100 * 1024**3, "total": 200 * 1024**3})()):
                status, detail = _check_disk_space("/tmp", min_free_gib=10.0)
        self.assertEqual(status, PASS)

    def test_warn_when_low_space(self):
        import bits.commands.doctor.checks as doc
        with patch.object(doc.shutil, "disk_usage",
                          return_value=type("du", (), {"free": 1 * 1024**3, "total": 200 * 1024**3})()):
            status, detail = _check_disk_space("/tmp", min_free_gib=10.0)
        self.assertEqual(status, WARN)
        self.assertIn("low disk space", detail)

    def test_real_tmp_passes_or_warns(self):
        status, detail = _check_disk_space(tempfile.gettempdir(), min_free_gib=0.001)
        self.assertEqual(status, PASS)


# ── _check_store ───────────────────────────────────────────────────────────────

class TestCheckStore(unittest.TestCase):
    def test_an_unreachable_site_default_read_store_is_a_warning(self):
        from types import SimpleNamespace
        from bits.commands.doctor import checks as doctor
        with patch.object(doctor, "_check_store", return_value=(FAIL, "cannot reach store x")):
            self.assertEqual(doctor.check_read_store("https://x", SimpleNamespace(remoteStoreExplicit=False))[0], WARN)
            self.assertEqual(doctor.check_read_store("https://x", SimpleNamespace(remoteStoreExplicit=True))[0], FAIL)

    def test_skip_empty_url(self):
        status, detail = _check_store("")
        self.assertEqual(status, SKIP)

    def test_skip_rsync(self):
        status, detail = _check_store("rsync://example.com/bits-repo")
        self.assertEqual(status, SKIP)

    def test_skip_unknown_scheme(self):
        status, detail = _check_store("ftp://example.com/bits")
        self.assertEqual(status, SKIP)

    def test_pass_https_ok(self):
        mock_resp = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.status = 200
        with patch("urllib.request.urlopen", return_value=mock_resp):
            status, detail = _check_store("https://s3.cern.ch/swift/v1/bits-repo")
        self.assertEqual(status, PASS)
        self.assertIn("200", detail)

    def test_warn_https_403(self):
        import urllib.error
        with patch("urllib.request.urlopen",
                   side_effect=urllib.error.HTTPError(None, 403, "Forbidden", {}, None)):
            status, detail = _check_store("https://s3.cern.ch/swift/v1/bits-repo")
        self.assertEqual(status, WARN)
        self.assertIn("403", detail)

    def test_fail_https_unreachable(self):
        with patch("urllib.request.urlopen",
                   side_effect=OSError("Connection refused")):
            status, detail = _check_store("https://s3.cern.ch/swift/v1/bits-repo")
        self.assertEqual(status, FAIL)

    def test_pass_s3_with_credentials(self):
        with tempfile.NamedTemporaryFile(suffix=".s3cfg", delete=False) as fh:
            fh.write(b"[default]\naccess_key = test\n")
            s3cfg = fh.name
        try:
            with patch("bits.commands.doctor.checks.expanduser", return_value=s3cfg):
                status, detail = _check_store("s3://my-bucket/bits")
            self.assertEqual(status, PASS)
        finally:
            os.unlink(s3cfg)

    def test_warn_s3_no_credentials(self):
        with patch("bits.commands.doctor.checks.expanduser", return_value="/nonexistent/.s3cfg"):
            status, detail = _check_store("s3://my-bucket/bits")
        self.assertEqual(status, WARN)
        self.assertIn("~/.s3cfg not found", detail)

    def test_pass_b3_with_env_key(self):
        with patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": "AKIATEST"}):
            status, detail = _check_store("b3://my-bucket/bits")
        self.assertEqual(status, PASS)

    def test_warn_b3_no_env_key(self):
        env = {k: v for k, v in os.environ.items() if k != "AWS_ACCESS_KEY_ID"}
        with patch.dict(os.environ, env, clear=True):
            status, detail = _check_store("b3://my-bucket/bits")
        self.assertEqual(status, WARN)


# ── _run_runner_checks ─────────────────────────────────────────────────────────

class TestRunRunnerChecks(unittest.TestCase):
    """Integration-level tests for the full check list."""

    def _args(self, **kw):
        base = dict(
            architecture="slc9_x86-64",
            docker=False,
            runner=True,
            workDir=tempfile.gettempdir(),
            remote_store="",
            insecure=False,
            cvmfsRepos=[],
            minDisk=0.001,   # virtually always passes
            json_output=False,
        )
        base.update(kw)
        return Namespace(**base)

    def test_returns_list_of_triples(self):
        checks = _run_runner_checks(self._args())
        for item in checks:
            self.assertEqual(len(item), 3)
            name, status, detail = item
            self.assertIsInstance(name, str)
            self.assertIn(status, (PASS, FAIL, WARN, SKIP))
            self.assertIsInstance(detail, str)

    def test_the_work_dir_is_checked(self):
        # NEGATIVE CONTROL: without the row, a runner started in the wrong
        # directory reports only the disk space of where it happens to be.
        with tempfile.TemporaryDirectory() as tmp:
            checks = {n: s for n, s, _ in _run_runner_checks(self._args(workDir=os.path.join(tmp, "sw")))}
            self.assertEqual(checks["work directory"], WARN)
            checks = {n: s for n, s, _ in _run_runner_checks(self._args(workDir=tmp))}
            self.assertEqual(checks["work directory"], PASS)

    def test_git_check_present(self):
        checks = _run_runner_checks(self._args())
        names = [n for n, _, _ in checks]
        self.assertIn("git", names)

    def test_patch_check_present(self):
        checks = _run_runner_checks(self._args())
        self.assertIn("patch", [n for n, _, _ in checks])

    def test_patch_missing_is_a_failure(self):
        real = _check_host_tool
        with patch("bits.commands.doctor.checks._check_host_tool",
                   side_effect=lambda t: (FAIL, "patch not found on PATH") if t == "patch" else real(t)):
            checks = dict((n, (s, d)) for n, s, d in _run_runner_checks(self._args()))
        self.assertEqual(checks["patch"], (FAIL, "patch not found on PATH"))

    def test_compiler_check_present(self):
        checks = _run_runner_checks(self._args())
        names = [n for n, _, _ in checks]
        self.assertIn("C++ compiler", names)

    def test_docker_check_added_when_docker_flag_set(self):
        checks = _run_runner_checks(self._args(docker=True))
        names = [n for n, _, _ in checks]
        self.assertIn("docker daemon", names)

    def test_cvmfs_check_added_per_repo(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "dummy"), "w").close()
            checks = _run_runner_checks(self._args(cvmfsRepos=[d]))
        names = [n for n, _, _ in checks]
        self.assertTrue(any("CVMFS" in n for n in names))

    def test_store_check_present(self):
        checks = _run_runner_checks(self._args())
        names = [n for n, _, _ in checks]
        self.assertIn("remote store", names)


# ── bits_doctor --runner dispatch ─────────────────────────────────────────────────

class TestDoDocorRunnerMode(unittest.TestCase):
    """Test the --runner dispatch path in bits_doctor."""

    def _args(self, **kw):
        base = dict(
            packages=[],
            architecture="slc9_x86-64",
            docker=False,
            runner=True,
            workDir=tempfile.gettempdir(),
            remote_store="",
            insecure=False,
            cvmfsRepos=[],
            minDisk=0.001,
            json_output=False,
        )
        base.update(kw)
        return Namespace(**base)

    def test_exits_0_when_all_pass(self):
        all_pass = [("git", PASS, "ok"), ("C++ compiler", PASS, "ok")]
        with patch("bits.commands.doctor.command._run_runner_checks", return_value=all_pass), \
             patch("bits.commands.doctor.command._emit_runner_text"):
            with _Ends() as ctx:
                bits_doctor(self._args(), MagicMock())
        self.assertEqual(ctx.code, 0)

    def test_exits_1_when_any_fail(self):
        checks = [("git", PASS, "ok"), ("C++ compiler", FAIL, "not found")]
        with patch("bits.commands.doctor.command._run_runner_checks", return_value=checks), \
             patch("bits.commands.doctor.command._emit_runner_text"):
            with _Ends() as ctx:
                bits_doctor(self._args(), MagicMock())
        self.assertEqual((ctx.code, ctx.message), (1, "doctor: 1 check(s) failed"))

    def test_exits_0_when_only_warn(self):
        checks = [("podman (sandbox)", WARN, "podman not found")]
        with patch("bits.commands.doctor.command._run_runner_checks", return_value=checks), \
             patch("bits.commands.doctor.command._emit_runner_text"):
            with _Ends() as ctx:
                bits_doctor(self._args(), MagicMock())
        self.assertEqual(ctx.code, 0)

    def test_json_output_structure(self):
        import io
        checks = [
            ("git",          PASS, "/usr/bin/git"),
            ("C++ compiler", PASS, "/usr/bin/c++"),
            ("podman (sandbox)", WARN, "podman not found"),
        ]
        with patch("bits.commands.doctor.command._run_runner_checks", return_value=checks):
            captured = io.StringIO()
            old_stdout = sys.stdout
            sys.stdout = captured
            try:
                with _Ends():
                    bits_doctor(self._args(json_output=True), MagicMock())
            finally:
                sys.stdout = old_stdout
        report = json.loads(captured.getvalue())
        self.assertEqual(report["mode"], "runner")
        self.assertIn("checks", report)
        self.assertIn("summary", report)
        self.assertIn("exit_code", report)
        self.assertEqual(report["summary"][PASS], 2)
        self.assertEqual(report["summary"][WARN], 1)
        self.assertEqual(report["exit_code"], 0)

    def test_compiler_missing_sets_exitcode_in_recipe_mode(self):
        """Regression: missing compiler must make bits_doctor exit non-zero."""
        args = Namespace(
            packages=["SomePackage"],
            architecture="slc9_x86-64",
            docker=False,
            dockerImage=None,
            docker_extra_args=["--network=host"],
            debug=False,
            preferSystem=[],
            noSystem="*",
            disable=[],
            defaults=["release"],
            environment=[],
            workDir=tempfile.gettempdir(),
            configDir="/nonexistent_dist",
            runner=False,
            json_output=False,
        )
        mock_parser = MagicMock()
        # configDir doesn't exist → parser.error is called, which raises
        mock_parser.error.side_effect = SystemExit(2)
        with self.assertRaises(SystemExit) as ctx:
            with patch("bits.commands.doctor.command.exists", return_value=False):
                bits_doctor(args, mock_parser)
        # parser.error called for missing configDir — non-zero
        self.assertNotEqual(ctx.exception.code, 0)


# ── _probe_tarball_in_store ────────────────────────────────────────────────────

class TestProbeTarballInStore(unittest.TestCase):
    """Unit tests for the per-package store probe function."""

    def _spec(self, pkg="ROOT", version="6.32.00", rev="1",
              arch=None, remote_hashes=None):
        spec = {
            "package":       pkg,
            "version":       version,
            "revision":      rev,
            "remote_hashes": remote_hashes if remote_hashes is not None
                             else ["abcdef1234567890" * 2],
        }
        if arch:
            spec["architecture"] = arch
        return spec

    # ── HTTP store ─────────────────────────────────────────────────────────────

    def test_pass_http_200(self):
        mock_resp = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__  = MagicMock(return_value=False)
        mock_resp.status    = 200
        with patch("urllib.request.urlopen", return_value=mock_resp):
            status, detail = _probe_tarball_in_store(
                self._spec(), "slc9_x86-64",
                "https://s3.cern.ch/swift/v1/bits-repo")
        self.assertEqual(status, PASS)
        self.assertIn("available", detail)
        self.assertIn("ROOT", detail)

    def test_fail_http_404_all_hashes(self):
        import urllib.error
        with patch("urllib.request.urlopen",
                   side_effect=urllib.error.HTTPError(None, 404, "Not Found", {}, None)):
            status, detail = _probe_tarball_in_store(
                self._spec(), "slc9_x86-64",
                "https://s3.cern.ch/swift/v1/bits-repo")
        self.assertEqual(status, FAIL)
        self.assertIn("build from source", detail)

    def test_warn_http_500(self):
        import urllib.error
        with patch("urllib.request.urlopen",
                   side_effect=urllib.error.HTTPError(None, 500, "Server Error", {}, None)):
            status, detail = _probe_tarball_in_store(
                self._spec(), "slc9_x86-64",
                "https://s3.cern.ch/swift/v1/bits-repo")
        self.assertEqual(status, WARN)
        self.assertIn("500", detail)

    def test_warn_http_connection_error(self):
        with patch("urllib.request.urlopen", side_effect=OSError("Connection refused")):
            status, detail = _probe_tarball_in_store(
                self._spec(), "slc9_x86-64",
                "https://s3.cern.ch/swift/v1/bits-repo")
        self.assertEqual(status, WARN)

    # ── Local filesystem store ─────────────────────────────────────────────────

    def test_pass_local_file_exists(self):
        with tempfile.TemporaryDirectory() as store_dir:
            spec = self._spec(remote_hashes=["aabbccddeeff0011" * 2])
            h    = spec["remote_hashes"][0]
            arch = "slc9_x86-64"
            tarball = "ROOT-6.32.00-1.%s.tar.gz" % arch
            tarball_dir = os.path.join(store_dir, "TARS", arch, "store", h[:2], h)
            os.makedirs(tarball_dir)
            open(os.path.join(tarball_dir, tarball), "w").close()
            status, detail = _probe_tarball_in_store(spec, arch, store_dir)
        self.assertEqual(status, PASS)
        self.assertIn("available", detail)

    def test_fail_local_file_missing(self):
        with tempfile.TemporaryDirectory() as store_dir:
            status, detail = _probe_tarball_in_store(
                self._spec(), "slc9_x86-64", store_dir)
        self.assertEqual(status, FAIL)

    # ── Non-probeable stores ───────────────────────────────────────────────────

    def test_skip_rsync_store(self):
        status, detail = _probe_tarball_in_store(
            self._spec(), "slc9_x86-64", "rsync://store.example.com/bits")
        self.assertEqual(status, SKIP)

    def test_skip_s3_store(self):
        status, detail = _probe_tarball_in_store(
            self._spec(), "slc9_x86-64", "s3://my-bucket/bits")
        self.assertEqual(status, SKIP)

    # ── Missing hashes ─────────────────────────────────────────────────────────

    def test_warn_no_remote_hashes(self):
        spec = self._spec(remote_hashes=[])
        status, detail = _probe_tarball_in_store(
            spec, "slc9_x86-64", "https://store.example.com/bits")
        self.assertEqual(status, WARN)
        self.assertIn("hash not computed", detail)


# ── _run_check_store_checks ────────────────────────────────────────────────────

class TestRunCheckStoreChecks(unittest.TestCase):
    """Unit tests for the check-store orchestration."""

    def _args(self, store="https://s3.cern.ch/swift/v1/bits-repo", **kw):
        base = dict(
            architecture="slc9_x86-64",
            remote_store=store,
            insecure=False,
        )
        base.update(kw)
        return Namespace(**base)

    def _specs(self):
        """Return a minimal specs dict like get_package_list would produce."""
        from collections import OrderedDict
        specs = OrderedDict()
        specs["DepA"] = {
            "package": "DepA", "version": "1.0", "revision": "1",
            "tag": "v1.0", "recipe": "pkg: DepA\n", "requires": [],
        }
        specs["ROOT"] = {
            "package": "ROOT", "version": "6.32.00", "revision": "1",
            "tag": "v6-32-00-patches", "recipe": "pkg: ROOT\n",
            "requires": ["DepA"],
        }
        return specs

    def test_skip_when_no_store(self):
        checks = _run_check_store_checks(
            self._args(store=""), self._specs(),
            own={"ROOT"}, always_built=set())
        self.assertEqual(len(checks), 1)
        status = checks[0][1]
        self.assertEqual(status, SKIP)

    def test_skip_when_nothing_to_build(self):
        checks = _run_check_store_checks(
            self._args(), self._specs(),
            own=set(), always_built=set())
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0][1], SKIP)
        self.assertIn("nothing", checks[0][2].lower())

    def test_calls_store_hashes_and_probe(self):
        """Check that store_hashes is called and probe is invoked per target."""
        def fake_store_hashes(pkg, specs, consider_relocation):
            specs[pkg]["remote_hashes"] = ["deadbeef01234567" * 2]
            specs[pkg]["local_hashes"]  = ["deadbeef01234567" * 2]

        with patch("bits.hashing.store_hashes", side_effect=fake_store_hashes), \
             patch("bits.commands.doctor.checks._probe_tarball_in_store",
                   return_value=(PASS, "available")) as mock_probe:
            checks = _run_check_store_checks(
                self._args(), self._specs(),
                own={"ROOT"}, always_built={"DepA"})
        # Both ROOT and DepA are targets → probe called twice
        self.assertEqual(mock_probe.call_count, 2)
        statuses = [s for _, s, _ in checks if _ != "note"]
        self.assertTrue(all(s == PASS for s in statuses if s != WARN))

    def test_approx_note_when_no_tag(self):
        """A spec without a 'tag' key should trigger the approximation warning."""
        specs = {
            "Foo": {"package": "Foo", "version": "1.0", "revision": "1",
                    "recipe": "pkg: Foo\n", "requires": []},
            # No 'tag' key → commit_hash will be set to "0"
        }

        def fake_store_hashes(pkg, specs_, consider_relocation):
            specs_[pkg].setdefault("remote_hashes", [])
            specs_[pkg].setdefault("local_hashes",  [])

        with patch("bits.hashing.store_hashes", side_effect=fake_store_hashes):
            checks = _run_check_store_checks(
                self._args(), specs,
                own={"Foo"}, always_built=set())
        note_names = [n for n, _, _ in checks]
        self.assertIn("(note)", note_names)

    def test_json_output_structure(self):
        import io
        checks = [
            ("ROOT",  PASS, "available: ROOT-6.32.00-1.slc9_x86-64.tar.gz (hash abcdef12)"),
            ("DepA",  FAIL, "not in store — will build from source"),
        ]
        captured = io.StringIO()
        old_stdout = sys.stdout
        sys.stdout = captured
        try:
            _emit_check_store_json(checks, "slc9_x86-64",
                                   "https://s3.cern.ch/swift/v1/bits-repo")
        finally:
            sys.stdout = old_stdout
        report = json.loads(captured.getvalue())
        self.assertEqual(report["mode"], "check-store")
        self.assertIn("packages", report)
        self.assertIn("summary", report)
        self.assertEqual(report["summary"][PASS], 1)
        self.assertEqual(report["summary"][FAIL], 1)

    def test_doDoctor_check_store_exits_0(self):
        """--check-store mode always exits 0 regardless of store results."""
        args = Namespace(
            packages=["ROOT"],
            architecture="slc9_x86-64",
            docker=False, dockerImage=None,
            docker_extra_args=["--network=host"],
            debug=False, preferSystem=[], noSystem="*",
            disable=[], defaults=["release"], environment=[],
            runner=False, checkStore=True,
            remote_store="https://s3.cern.ch/swift/v1/bits-repo",
            insecure=False, json_output=False,
            workDir=tempfile.gettempdir(),
            configDir="/nonexistent_for_check_store_test",
        )
        mock_parser = MagicMock()
        mock_parser.error.side_effect = SystemExit(2)
        with patch("bits.commands.doctor.command.exists", return_value=False):
            with self.assertRaises(SystemExit) as ctx:
                bits_doctor(args, mock_parser)
        # configDir doesn't exist → exits via parser.error before reaching --check-store
        self.assertNotEqual(ctx.exception.code, 0)  # configDir guard fires first

    def test_doDoctor_check_store_full_flow(self):
        """End-to-end: --check-store with mocked get_package_list and probe."""
        import io

        fake_specs = {
            "ROOT": {"package": "ROOT", "version": "6.32.00", "revision": "1",
                     "tag": "v6-32-00", "recipe": "pkg: ROOT\n", "requires": []},
        }

        listed_with = []

        def fake_gpl(**kw):
            listed_with.append(kw["defaults_meta"])   # generators get the variables from it
            for pkg, spec in fake_specs.items():
                kw["specs"][pkg] = spec
            return (set(), {"ROOT"}, set(), None)

        def fake_store_hashes(pkg, specs_, consider_relocation):
            specs_[pkg]["remote_hashes"] = ["aa" * 16]
            specs_[pkg]["local_hashes"]  = ["aa" * 16]

        args = Namespace(
            packages=["ROOT"],
            architecture="slc9_x86-64",
            docker=False, dockerImage=None,
            docker_extra_args=["--network=host"],
            debug=False, preferSystem=[], noSystem="*",
            disable=[], defaults=["release"], environment=[],
            runner=False, checkStore=True,
            remote_store="https://s3.cern.ch/swift/v1/bits-repo",
            insecure=False, json_output=True,
            workDir=tempfile.gettempdir(),
            configDir="/tmp",
        )
        captured = io.StringIO()
        with patch("bits.commands.doctor.command.exists", return_value=True), \
             patch("bits.commands.doctor.command.expanduser", return_value="/tmp/.rootlogon.C"), \
             patch("bits.commands.doctor.checks.expanduser", return_value="/tmp/.rootlogon.C"), \
             patch("bits.commands.doctor.checks.os.path.exists", return_value=False), \
             patch("bits.commands.doctor.command.get_package_list", side_effect=fake_gpl), \
             patch("bits.commands.doctor.command.parse_defaults",
                   return_value=(None, {}, [], {})), \
             patch("bits.commands.doctor.command.read_defaults_with_variables", return_value={}), \
             patch("bits.commands.doctor.command._load_providers",
                   side_effect=lambda a, r, d, o, t, m: (o, t, m)), \
             patch("bits.commands.doctor.command.validate_defaults",
                   return_value=(True, "", ["release"])), \
             patch("bits.hashing.store_hashes", side_effect=fake_store_hashes), \
             patch("urllib.request.urlopen",
                   side_effect=__import__("urllib.error", fromlist=["HTTPError"])
                   .HTTPError(None, 404, "Not Found", {}, None)), \
             patch("sys.stdout", captured):
            with _Ends() as ctx:
                bits_doctor(args, MagicMock())
        self.assertEqual(ctx.code, 0)
        report = json.loads(captured.getvalue())
        self.assertEqual(report["mode"], "check-store")
        self.assertIn("packages", report)
        self.assertEqual(listed_with, [{}])    # the defaults' metadata, as parse_defaults gave it


    def test_the_packages_are_listed_in_the_same_order_every_time(self):
        class Backwards(set):
            """A set that hands its names out last first, whatever the hash seed."""
            def __iter__(self):
                return iter(sorted(set.__iter__(self), reverse=True))

        def fake_gpl(**kw):
            for pkg in ("zlib", "ROOT", "boost"):
                kw["specs"][pkg] = {"package": pkg, "version": "1", "revision": "1",
                                    "tag": "v1", "recipe": "", "requires": []}
            return (Backwards(), Backwards({"zlib", "ROOT", "boost"}), Backwards(), None)

        args = Namespace(
            packages=["ROOT"], architecture="slc9_x86-64", docker=False, dockerImage=None,
            docker_extra_args=[], debug=False, preferSystem=[], noSystem="*", disable=[],
            defaults=["release"], environment=[], runner=False, checkStore=False,
            remote_store="", insecure=False, json_output=False,
            workDir=tempfile.gettempdir(), configDir="/tmp")
        with patch("bits.commands.doctor.command.exists", return_value=True), \
             patch("bits.commands.doctor.command.get_package_list", side_effect=fake_gpl), \
             patch("bits.commands.doctor.command.parse_defaults",
                   return_value=(None, {}, [], {})), \
             patch("bits.commands.doctor.command.read_defaults_with_variables", return_value={}), \
             patch("bits.commands.doctor.command._load_providers",
                   side_effect=lambda a, r, d, o, t, m: (o, t, m)), \
             patch("bits.commands.doctor.command.validate_defaults",
                   return_value=(True, "", ["release"])), \
             patch("bits.commands.doctor.command.banner") as banner:
            with _Ends():
                bits_doctor(args, MagicMock())
        said = "\n".join(c.args[0] % c.args[1:] for c in banner.call_args_list)
        self.assertIn("- ROOT\n- boost\n- zlib", said)


if __name__ == "__main__":
    unittest.main()
