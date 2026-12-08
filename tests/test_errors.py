# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""bits.errors: the exit codes, and what report() logs."""

import importlib
import os
import pickle
import re
import shlex
import signal
import subprocess
import sys
import unittest
from unittest import mock

from bits import errors


class TestExitCodes(unittest.TestCase):
  def test_each_kind_has_its_code(self):
    self.assertEqual(errors.BitsError("m").exit_code, 1)
    self.assertEqual(errors.UsageError("m").exit_code, 2)
    self.assertEqual(errors.Unavailable("m").exit_code, 75)
    self.assertEqual(errors.Refused("m").exit_code, 1)

  def test_a_code_given_wins(self):
    self.assertEqual(errors.BitsError("m", exit_code=3).exit_code, 3)
    self.assertEqual(errors.BitsError("m").exit_code, 1)   # the class is untouched

  def test_a_code_that_is_not_a_failure_is_ignored(self):
    for code in (0, -1, 256):
      self.assertEqual(errors.Unavailable("m", exit_code=code).exit_code, 75)

  def test_only_the_message_is_positional(self):
    with self.assertRaises(TypeError):
      errors.BitsError("m", 3)

  def test_all_are_bits_errors_and_none_is_a_system_exit(self):
    for kind in (errors.UsageError, errors.Unavailable, errors.Refused):
      self.assertTrue(issubclass(kind, errors.BitsError))
    self.assertFalse(issubclass(errors.BitsError, SystemExit))

  def test_the_two_that_are_also_builtin_errors(self):
    # Handlers written for ValueError and RuntimeError keep catching these.
    for kind, builtin in ((errors.InvalidValue, ValueError), (errors.ToolFailed, RuntimeError)):
      with self.assertRaises(builtin):
        raise kind("m")
      exc = kind("m", hint="h")
      self.assertIsInstance(exc, errors.BitsError)
      self.assertEqual((str(exc), exc.message, exc.hint, exc.exit_code), ("m", "m", "h", 1))
      again = pickle.loads(pickle.dumps(kind("m")))
      self.assertEqual((type(again), again.message), (kind, "m"))
    self.assertFalse(issubclass(errors.InvalidValue, RuntimeError))
    self.assertFalse(issubclass(errors.ToolFailed, ValueError))

  def test_refused_is_not_unavailable(self):
    self.assertFalse(issubclass(errors.Refused, errors.Unavailable))
    self.assertFalse(issubclass(errors.Unavailable, errors.Refused))


class TestReport(unittest.TestCase):
  def test_message_then_hint_and_the_code(self):
    with mock.patch.object(errors, "error") as log:
      code = errors.report(errors.Unavailable("store: no answer", hint="try again later"))
    self.assertEqual(code, 75)
    self.assertEqual([c.args for c in log.call_args_list],
                     [("%s", "store: no answer"), ("%s", "try again later")])

  def test_no_hint_no_second_line(self):
    with mock.patch.object(errors, "error") as log:
      self.assertEqual(errors.report(errors.BitsError("failed")), 1)
    self.assertEqual(log.call_count, 1)

  def test_the_traceback_goes_to_debug(self):
    try:
      raise errors.BitsError("failed")
    except errors.BitsError as exc:
      with mock.patch.object(errors, "error"), mock.patch.object(errors, "debug") as dbg:
        errors.report(exc)
    self.assertIn("test_the_traceback_goes_to_debug", dbg.call_args.args[1])


class TestQuietInterrupt(unittest.TestCase):
  def _run(self, code):
    root = os.path.dirname(os.path.dirname(os.path.abspath(errors.__file__)))   # holds the package
    return subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r)\n"
                           "from bits.errors import quiet_interrupt\n"
                           "quiet_interrupt()\n%s" % (root, code)],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)

  def test_ctrl_c_prints_one_line_and_no_traceback(self):
    p = self._run("raise KeyboardInterrupt")
    self.assertEqual(p.stderr, "Interrupted by user (Ctrl-C)\n")
    self.assertEqual(p.returncode, -signal.SIGINT)

  def test_another_exception_keeps_its_traceback(self):
    p = self._run("raise RuntimeError('boom')")
    self.assertIn("Traceback", p.stderr)
    self.assertIn("RuntimeError: boom", p.stderr)

  def test_a_hook_set_before_is_still_called(self):
    with mock.patch.object(sys, "excepthook") as before:
      errors.quiet_interrupt()
      sys.excepthook(RuntimeError, RuntimeError("x"), None)
      self.assertEqual(before.call_count, 1)

  def test_every_entry_point_installs_it(self):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in ("src/bits/cli.py", "src/bits/store/command.py"):
      with open(os.path.join(root, name)) as f:
        self.assertIn("quiet_interrupt()", f.read(), name)
    with open(os.path.join(root, "bitsBuild")) as f:
      self.assertIn("from bits.cli import main", f.read())
    with open(os.path.join(root, "bits")) as f:
      text = f.read()
    one_liners = [line for line in text.splitlines() if "-c 'import os,sys" in line]
    self.assertEqual(len(one_liners), 1)                   # bitsPython, for every entry point
    self.assertIn("quiet_interrupt(); run(getattr(import_module(mod), fn))", one_liners[0])
    calls = re.findall(r"bitsPython (bits[\w.]*) (\w+)", text)
    self.assertTrue(calls)
    for module, function in calls:                         # each one names a real entry point
      self.assertTrue(callable(getattr(importlib.import_module(module), function)), (module, function))
    with open(os.path.join(root, "src/bits/store/command.py")) as f:
      self.assertIn("run(main)", f.read())


class TestKnownFailures(unittest.TestCase):
  """The library's own failure classes are BitsErrors, built as before."""

  def _classes(self):
    from bits import scm
    from bits.recipes import reader as recipe
    from bits.store import source_upload
    from bits.cvmfs import release as cvmfs_release
    from bits.trust import certify, orchestrated
    from bits.store import bits_store_sync
    return (bits_store_sync.StoreWriteError, certify.CertifyError, certify.CertifyConflict,
            cvmfs_release.ReleaseError, orchestrated.RequestError, recipe.SpecError,
            scm.SCMError, source_upload.SourceUploadError)

  def test_one_message_as_before(self):
    for kind in self._classes():
      exc = kind("what failed")
      self.assertIsInstance(exc, errors.BitsError, kind.__name__)
      self.assertEqual((str(exc), exc.args, exc.exit_code), ("what failed", ("what failed",), 1))
      self.assertEqual(str(pickle.loads(pickle.dumps(exc))), "what failed")

  def test_one_escaping_bitsBuild_is_a_line_not_a_traceback(self):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = ("import sys, runpy; sys.path.insert(0, %r)\n"
              "import bits.commands.deps as deps\n"
              "from bits.scm import SCMError\n"
              "def fail(args, parser): raise SCMError('Error 128 from git ls-remote X: not found')\n"
              "deps.bits_deps = fail\n"
              "sys.argv = [%r, 'deps', 'zlib']\n"
              "runpy.run_path(sys.argv[0], run_name='__main__')\n"
              % (root, os.path.join(root, "bitsBuild")))
    p = subprocess.run([sys.executable, "-c", script], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True)
    self.assertEqual(p.returncode, 1)
    self.assertNotIn("Traceback", p.stderr)
    self.assertIn("Error 128 from git ls-remote X: not found", p.stderr)

  def test_an_entry_point_ends_with_what_main_returns(self):
    for returned, code in ((None, 0), (0, 0), (3, 3)):
      with self.assertRaises(SystemExit) as end:
        errors.run(lambda: returned)
      self.assertEqual(end.exception.code or 0, code)

  def test_an_entry_point_reports_a_BitsError(self):
    def main():
      raise errors.Unavailable("the store does not answer", hint="try again")
    with self.assertLogs(level="ERROR") as logs, self.assertRaises(SystemExit) as end:
      errors.run(main)
    self.assertEqual(end.exception.code, 75)
    self.assertEqual([r.getMessage() for r in logs.records],
                     ["the store does not answer", "try again"])

  def test_an_entry_point_leaves_other_exceptions_alone(self):
    def main():
      raise ValueError("a bug")
    with self.assertRaises(ValueError):
      errors.run(main)

  def test_one_escaping_the_catalog_listing_is_a_line_not_a_traceback(self):
    # The python one-liner of the `bits` script, run as for a CVMFS tree listing with a failing main.
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "bits")) as f:
      (line,) = [l for l in f if "-c 'import os,sys" in l]
    one_liner = line.split(" -c '", 1)[1].rsplit("'", 1)[0]
    script = ("import bits.cvmfs.catalog as catalog\n"
              "from bits.errors import Refused\n"
              "def fail(): raise Refused('not a catalog I may read')\n"
              "catalog.main = fail\n" + one_liner + "\n")
    p = subprocess.run([sys.executable, "-c", script, "bits.cvmfs.catalog", "main", "/cvmfs/x"], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True)
    self.assertEqual((p.returncode, p.stderr), (1, "ERROR: not a catalog I may read\n"))

  def test_a_failed_command_ends_with_its_message_and_1(self):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = subprocess.run([sys.executable, os.path.join(root, "bitsBuild"), "import"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    self.assertEqual(p.returncode, 1)
    self.assertIn("import: provide --manifest", p.stderr)
    self.assertNotIn("exited with status", p.stderr)

  def test_a_missing_requirement_says_how_to_install_it(self):
    root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    script = ("import sys, runpy; sys.path.insert(0, %r)\n"
              "class NoYaml:\n"
              "  def find_spec(self, name, path=None, target=None):\n"
              "    if name == 'yaml': raise ModuleNotFoundError('No module named yaml', name=name)\n"
              "sys.meta_path.insert(0, NoYaml())\n"
              "sys.argv = [%r, 'version']\n"
              "runpy.run_path(sys.argv[0], run_name='__main__')\n"
              % (root, os.path.join(root, "bitsBuild")))
    p = subprocess.run([sys.executable, "-c", script], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True)
    self.assertEqual(p.returncode, 1)
    self.assertNotIn("Traceback", p.stderr)
    self.assertIn("pip install", p.stderr)
    self.assertIn("-r %s" % shlex.quote(os.path.join(root, "requirements.txt")), p.stderr)


if __name__ == "__main__":
  unittest.main()
