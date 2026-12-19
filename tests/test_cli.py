"""The dispatcher (src/bits/cli.py): which function a command runs and how it ends."""
import argparse
import os
import sys
import tempfile
import unittest
from argparse import Namespace
from unittest import mock

_hook = sys.excepthook
from bits import cli            # installs the Ctrl-C hook: not for the test run
sys.excepthook = _hook
from bits.errors import BitsError, UsageError


class DispatchTest(unittest.TestCase):
  def run_main(self, **values):
    args = Namespace(architecture="x86_64-el9", **values)
    with mock.patch.dict(os.environ):                  # build_main sets the locale variables
      return cli.build_main(args, parser="the parser")

  def test_every_command_of_the_parser_has_a_function(self):
    with mock.patch.object(sys, "argv", ["bits", "version"]):
      _, parser = cli.parse_args()
    choices = set(next(a for a in parser._actions
                       if isinstance(a, argparse._SubParsersAction)).choices)
    # main() and build_main(); test is bits build --retest (args.SHORTHANDS), listed for --help
    here = {"architecture", "version", "build", "clean", "init", "test"}
    self.assertEqual(choices, set(cli.COMMANDS) | here)
    self.assertFalse(set(cli.COMMANDS) & here)

  def test_which_function_each_command_runs(self):
    self.assertEqual({action: f.__name__ for action, f in cli.COMMANDS.items()}, {
      "brew": "bits_brew", "certify": "bits_certify", "checksums": "bits_checksums",
      "compliance": "bits_compliance", "cvmfs-path": "bits_cvmfs_path", "deps": "bits_deps",
      "doctor": "bits_doctor", "import": "bits_import", "prune": "bits_prune", "publish": "bits_publish",
      "rpm": "bits_rpm", "sbom": "bits_sbom", "sign": "bits_sign", "stats": "bits_stats",
      "status": "bits_status", "upgrade": "bits_upgrade", "verify": "bits_verify"})

  def test_a_command_that_returns_ends_with_0(self):
    ran = mock.Mock(return_value=None)
    with mock.patch.dict(cli.COMMANDS, {"stats": ran}), self.assertRaises(SystemExit) as end:
      self.run_main(action="stats")
    self.assertEqual(end.exception.code, 0)
    self.assertEqual((ran.call_args[0][0].action, ran.call_args[0][1]), ("stats", "the parser"))

  def test_a_command_that_fails_is_not_caught_here(self):
    with mock.patch.dict(cli.COMMANDS, {"stats": mock.Mock(side_effect=BitsError("no", exit_code=3))}), \
         self.assertRaises(BitsError) as failed:
      self.run_main(action="stats")
    self.assertEqual(failed.exception.exit_code, 3)

  def test_doctor_gets_no_work_dir_made_for_it(self):
    # NEGATIVE CONTROL: created for every command, bits doctor finds an empty sw/
    # that it made itself and cannot say that there was none.
    with tempfile.TemporaryDirectory() as tmp:
      ran = mock.Mock(return_value=None)
      with mock.patch.dict(cli.COMMANDS, {"doctor": ran, "stats": ran}):
        for action, made in (("doctor", False), ("stats", True)):
          work_dir = os.path.join(tmp, action, "sw")
          with self.assertRaises(SystemExit):
            self.run_main(action=action, workDir=work_dir)
          self.assertEqual(os.path.isdir(work_dir), made, action)

  def test_no_such_command_is_a_usage_error(self):
    with self.assertRaisesRegex(UsageError, "no such command: frobnicate") as failed:
      self.run_main(action="frobnicate")
    self.assertEqual(failed.exception.exit_code, 2)

  def test_a_directory_it_cannot_change_to(self):
    here = os.getcwd()
    with self.assertRaisesRegex(BitsError, "Cannot change to directory '/nonexistent/bits-dir'"):
      self.run_main(action="stats", chdir="/nonexistent/bits-dir")
    self.assertEqual(os.getcwd(), here)


class MainTest(unittest.TestCase):
  def test_an_error_raised_while_parsing_is_reported_not_a_traceback(self):
    with mock.patch.object(cli, "parse_args", side_effect=UsageError("no such defaults: x")), \
         self.assertLogs(level="ERROR") as logs, self.assertRaises(SystemExit) as end:
      cli.main()
    self.assertEqual(end.exception.code, 2)
    self.assertEqual([r.getMessage() for r in logs.records], ["no such defaults: x"])


if __name__ == "__main__":
  unittest.main()
