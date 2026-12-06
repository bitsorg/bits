# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""What bits writes straight to stdout or stderr is on a reviewed list.

A message (a warning, an error, progress) goes through bits.log, so it
has a level and one format. A direct write is a command's result, its dialogue
with the user, or a tool's output passed on: each one counted here was read."""

import ast
import glob
import os
import tokenize
import unittest

import bits

# print() and sys.stdout.write() per file: results and dialogue.
STDOUT = {
  "args.py": 1, "build/checksums.py": 4, "build/scheduling/scheduler.py": 1,
  "build/workarea.py": 1, "checksum.py": 1, "cli.py": 5, "commands/brew.py": 1,
  "commands/checksums.py": 4, "commands/doctor/command.py": 16, "commands/sbom.py": 1,
  "commands/stats.py": 4, "commands/status.py": 8, "commands/trace.py": 3, "commands/use.py": 8,
  "commands/verify.py": 20, "commands/view.py": 1, "cvmfs/catalog.py": 1,
  "cvmfs/inspection.py": 18, "cvmfs/path.py": 1, "cvmfs/preload.py": 4, "cvmfs/publish.py": 4,
  "cvmfs/stage_cmd.py": 3, "overlay/lcg.py": 1, "site.py": 1, "store/login.py": 7,
  "store/upload_cmd.py": 2, "templating_plugin.py": 1, "trust/sign_console.py": 11,
}
# print(file=sys.stderr) and sys.stderr.write() per file: the logger itself, the
# entry points whose stderr a parent process reads, and tool output passed on.
# overlay/ was not counted before the package had sub-packages: its `lcg-view:`
# lines are messages and should use the logger.
STDERR = {
  "commands/rpm.py": 2, "commands/use.py": 1, "cvmfs/catalog.py": 3, "cvmfs/publish.py": 1,
  "cvmfs/stage_cmd.py": 18, "errors.py": 1, "log.py": 6, "overlay/__init__.py": 1,
  "overlay/lcg.py": 10, "store/upload_cmd.py": 3,
}


def _std(node):
  """"stdout" or "stderr" when *node* is sys.stdout or sys.stderr, else None."""
  if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
     and node.value.id == "sys" and node.attr in ("stdout", "stderr"):
    return node.attr
  return None


def direct_writes(path):
  """(to stdout, to stderr): the print() and sys.std*.write() calls in *path*."""
  with tokenize.open(path) as fh:
    tree = ast.parse(fh.read(), filename=path)
  count = {"stdout": 0, "stderr": 0}
  for node in ast.walk(tree):
    if not isinstance(node, ast.Call):
      continue
    f = node.func
    if isinstance(f, ast.Name) and f.id == "print":
      files = [k.value for k in node.keywords if k.arg == "file"]
      target = _std(files[0]) if files else "stdout"
    elif isinstance(f, ast.Attribute) and f.attr == "write":
      target = _std(f.value)
    else:
      target = None
    if target:
      count[target] += 1
  return count["stdout"], count["stderr"]


def package_files():
  """Every module of the package, in its sub-packages too."""
  top = os.path.dirname(bits.__file__)
  return sorted(glob.glob(os.path.join(top, "**", "*.py"), recursive=True))


def name_of(path):
  """A module's path inside the package, as the tables name it: store/sync.py."""
  return os.path.relpath(path, os.path.dirname(bits.__file__)).replace(os.sep, "/")


class TestDirectOutput(unittest.TestCase):
  def test_every_direct_write_is_reviewed(self):
    out, err = {}, {}
    for path in package_files():
      o, e = direct_writes(path)
      if o:
        out[name_of(path)] = o
      if e:
        err[name_of(path)] = e
    why = ("the direct writes to %s are not the reviewed ones. A new message: use "
           "bits.log (warning, error, info). A command's result, or one removed: "
           "update %s in this file.")
    self.assertEqual(out, STDOUT, why % ("stdout", "STDOUT"))
    self.assertEqual(err, STDERR, why % ("stderr", "STDERR"))

  def test_the_count_sees_each_way_of_writing(self):
    import tempfile
    source = ("import sys\nprint('a')\nprint('b', file=sys.stderr)\nprint('c', file=sys.stdout)\n"
              "sys.stdout.write('d')\nsys.stderr.write('e')\nprint('f', file=open('x', 'w'))\n"
              "log.info('g')\n")
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
      fh.write(source)
    self.addCleanup(os.unlink, fh.name)
    self.assertEqual(direct_writes(fh.name), (3, 2))


if __name__ == "__main__":
  unittest.main()
