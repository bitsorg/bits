# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Where bits ends the process, and where it catches every error, is on a
reviewed list.

A library function raises a BitsError and only an entry point ends the program.
A handler catches the error it expects. Each exit and each broad handler that
is counted here was read; the comments on the two tables say what they hold.
An exit or an exception imported under another name is not seen."""

import ast
import glob
import os
import tempfile
import tokenize
import unittest

import bits

# sys.exit(), os._exit(), exit(), quit() and `raise SystemExit` per file: the
# entry points (cli, errors, upload_cmd), die_on_error (log), and the exits that
# the other files keep on purpose.
EXITS = {
  "cli.py": 8, "container_engine.py": 1, "errors.py": 2, "log.py": 1, "overlay/__init__.py": 1,
  "overlay/lcg.py": 1, "publish.py": 3, "recipes/defaults.py": 2, "site.py": 3,
  "store/command.py": 16, "store/sync.py": 2, "store/upload_cmd.py": 3,
}
# Handlers that catch Exception, BaseException or everything, per file. Each
# logs, keeps, converts or re-raises the error, or says why it is broad.
BROAD = {
  "arch.py": 2, "args.py": 5, "build/checksums.py": 1, "build/download.py": 3,
  "build/failure.py": 3, "build/fetch_cache.py": 3, "build/pip_pins.py": 2, "build/retest.py": 1, "build/reuse.py": 4,
  "build/reuse_symlinks.py": 3, "build/revision.py": 2, "build/run.py": 18, "build/sandbox.py": 1,
  "build/scheduling/memory.py": 5, "build/scheduling/nice_ladder.py": 3,
  "build/scheduling/scheduler.py": 3, "build/stats.py": 1, "build/test_results.py": 1,
  "build/trusted_reuse.py": 5, "build/workarea.py": 4, "cdash.py": 2, "cleanup.py": 2, "cli.py": 2,
  "cmd.py": 1, "commands/checksums.py": 1, "commands/deps.py": 1, "commands/doctor/checks.py": 3,
  "commands/doctor/setup.py": 1, "commands/init.py": 1, "commands/sign.py": 1,
  "commands/status.py": 4, "commands/upgrade.py": 2, "commands/verify.py": 1,
  "commands/view_publish.py": 1, "compliance/audit.py": 7, "compliance/notice.py": 3,
  "cvmfs/catalog.py": 2, "cvmfs/import_cmd.py": 1, "cvmfs/inspection.py": 1,
  "cvmfs/preload.py": 3, "cvmfs/publish.py": 9, "cvmfs/release.py": 3, "cvmfs/stage.py": 5,
  "cvmfs/stage_cmd.py": 4, "files.py": 1, "manifest.py": 5, "monitoring/beacon.py": 2,
  "monitoring/commit_status.py": 2, "monitoring/host.py": 10, "overlay/__init__.py": 1,
  "plan.py": 3, "publish.py": 10, "recipes/packages.py": 1, "recipes/reader.py": 3,
  "recipes/repo_provider.py": 5, "status.py": 2, "store/bits_store_sync.py": 3,
  "store/checksum_store.py": 1, "store/command.py": 13, "store/gc.py": 1, "store/login.py": 1,
  "store/stale_boms.py": 2, "store/stats.py": 4, "store/sync.py": 15, "store/upload_cmd.py": 1,
  "trust/certify.py": 4, "trust/forge.py": 3, "trust/orchestrated.py": 4,
  "trust/sign_console.py": 3, "trust/signatures.py": 5, "utilities.py": 1, "version.py": 1,
}


def exits_and_broad_handlers(path):
  """(ways out of the process, handlers that catch everything) in *path*."""
  with tokenize.open(path) as fh:
    tree = ast.parse(fh.read(), filename=path)
  exits = broad = 0
  for node in ast.walk(tree):
    if isinstance(node, ast.Call):
      f = node.func
      if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
        exits += (f.value.id, f.attr) in (("sys", "exit"), ("os", "_exit"))
      elif isinstance(f, ast.Name):
        exits += f.id in ("exit", "quit")
    elif isinstance(node, ast.Raise) and node.exc is not None:
      raised = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
      exits += isinstance(raised, ast.Name) and raised.id == "SystemExit"
    elif isinstance(node, ast.ExceptHandler):
      caught = node.type.elts if isinstance(node.type, ast.Tuple) else [node.type]
      broad += any(c is None or (isinstance(c, ast.Name) and c.id in ("Exception", "BaseException"))
                   for c in caught)
  return exits, broad


def package_files():
  """Every module of the package, in its sub-packages too."""
  top = os.path.dirname(bits.__file__)
  return sorted(glob.glob(os.path.join(top, "**", "*.py"), recursive=True))


def name_of(path):
  """A module's path inside the package, as the tables name it: store/sync.py."""
  return os.path.relpath(path, os.path.dirname(bits.__file__)).replace(os.sep, "/")


class TestExitsAndHandlers(unittest.TestCase):
  def test_every_exit_and_broad_handler_is_reviewed(self):
    exits, broad = {}, {}
    for path in package_files():
      e, b = exits_and_broad_handlers(path)
      if e:
        exits[name_of(path)] = e
      if b:
        broad[name_of(path)] = b
    self.assertEqual(exits, EXITS,
                     "the ways out of the process are not the reviewed ones. A failure: raise "
                     "a bits.errors.BitsError and let the entry point end bits. One "
                     "removed, or a new entry point: update EXITS in this file.")
    self.assertEqual(broad, BROAD,
                     "the handlers that catch everything are not the reviewed ones. Catch the "
                     "error you expect. One removed, or one that must be broad and says why: "
                     "update BROAD in this file.")

  def test_the_count_sees_each_form(self):
    source = ("import os, sys\n"
              "def f():\n"
              "  sys.exit(1)\n"
              "  os._exit(2)\n"
              "  exit()\n"
              "  raise SystemExit(3)\n"
              "  quit()\n"
              "  raise SystemExit\n"
              "def g():\n"
              "  try: f()\n"
              "  except Exception: pass\n"
              "  try: f()\n"
              "  except (OSError, BaseException) as exc: raise\n"
              "  try: f()\n"
              "  except: pass\n"
              "  try: f()\n"
              "  except (OSError, ValueError): pass\n"
              "  parser.exit(2)\n"
              "  raise SystemError('not an exit')\n")
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
      fh.write(source)
    self.addCleanup(os.unlink, fh.name)
    self.assertEqual(exits_and_broad_handlers(fh.name), (6, 3))


if __name__ == "__main__":
  unittest.main()
