"""The dispatcher (bits_helpers/cli.py): which function a command runs and how it ends."""
import argparse
import os
import sys
import unittest
from argparse import Namespace
from unittest import mock

_hook = sys.excepthook
from bits_helpers import cli            # installs the Ctrl-C hook: not for the test run
sys.excepthook = _hook
from bits_helpers.errors import BitsError, UsageError


class DispatchTest(unittest.TestCase):
  def run_main(self, **values):
    args = Namespace(architecture="x86_64-el9", **values)
    with mock.patch.dict(os.environ):                  # doMain sets the locale variables
      return cli.doMain(args, parser="the parser")

  def test_every_command_of_the_parser_has_a_function(self):
    with mock.patch.object(sys, "argv", ["bits", "version"]):
      _, parser = cli.doParseArgs()
    choices = set(next(a for a in parser._actions
                       if isinstance(a, argparse._SubParsersAction)).choices)
    here = {"architecture", "version", "build", "clean", "init"}     # main() and doMain()
    self.assertEqual(choices, set(cli.COMMANDS) | here)
    self.assertFalse(set(cli.COMMANDS) & here)

  def test_which_function_each_command_runs(self):
    self.assertEqual({action: f.__name__ for action, f in cli.COMMANDS.items()}, {
      "brew": "doBrew", "certify": "doCertify", "checksums": "doChecksums",
      "compliance": "doCompliance", "cvmfs-path": "doCvmfsPath", "deps": "doDeps",
      "doctor": "doDoctor", "import": "doImport", "prune": "doCleanup", "publish": "doPublish",
      "rpm": "doRpm", "sbom": "doSbom", "sign": "doSign", "stats": "doStats",
      "status": "doStatus", "upgrade": "doUpgrade", "verify": "doVerify"})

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
    with mock.patch.object(cli, "doParseArgs", side_effect=UsageError("no such defaults: x")), \
         self.assertLogs(level="ERROR") as logs, self.assertRaises(SystemExit) as end:
      cli.main()
    self.assertEqual(end.exception.code, 2)
    self.assertEqual([r.getMessage() for r in logs.records], ["no such defaults: x"])


if __name__ == "__main__":
  unittest.main()
