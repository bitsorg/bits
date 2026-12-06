# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Every place bits runs a command either passes env= or is on a reviewed list.

Recipe and package code must get cmd.credential_free_env(); bits' own tools
(git, tar, rsync, ...) keep the caller's environment and are listed here."""

import ast
import glob
import os
import tokenize
import unittest

import bits

RUNNERS = {"run", "Popen", "call", "check_call", "check_output", "getoutput",
           "getstatusoutput", "execute"}
OS_RUNNERS = {"system", "popen"}

# Commands run without env=, per file: each one was read and is bits' own tool.
REVIEWED = {
  "arch.py": 1, "args.py": 2, "build/download.py": 3, "build/failure.py": 1,
  "build/pypi_index.py": 1, "build/reuse_symlinks.py": 1, "build/run.py": 3,
  "build/sandbox.py": 2, "build/scheduling/memory.py": 2, "build/scheduling/nice_ladder.py": 1,
  "build/workarea.py": 2, "commands/deps.py": 3, "commands/doctor/checks.py": 15,
  "commands/doctor/command.py": 2, "commands/doctor/setup.py": 1, "commands/rpm.py": 3,
  "commands/upgrade.py": 1, "commands/verify.py": 1, "cvmfs/catalog.py": 1, "cvmfs/preload.py": 1,
  "cvmfs/publish.py": 9, "cvmfs/stage_cmd.py": 1, "manifest.py": 1, "monitoring/host.py": 2,
  "recipes/reader.py": 1, "scm/git.py": 2, "scm/sl.py": 2, "store/sync.py": 11, "version.py": 1,
}


def commands_without_env(path):
  """How many calls in *path* run a command without an explicit env=."""
  with tokenize.open(path) as fh:
    tree = ast.parse(fh.read(), filename=path)
  modules, names = set(), set()
  for node in ast.walk(tree):
    if isinstance(node, ast.Import):
      modules.update(a.asname or a.name for a in node.names if a.name == "subprocess")
    elif isinstance(node, ast.ImportFrom) and node.module == "bits":
      modules.update(a.asname or a.name for a in node.names if a.name == "cmd")
    elif isinstance(node, ast.ImportFrom) and node.module in ("subprocess", "bits.cmd"):
      names.update(a.asname or a.name for a in node.names if a.name in RUNNERS)
  count = 0
  for node in ast.walk(tree):
    if not isinstance(node, ast.Call) or any(k.arg == "env" for k in node.keywords):
      continue
    f = node.func
    if isinstance(f, ast.Name):
      count += f.id in names
    elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
      count += (f.value.id in modules and f.attr in RUNNERS) or (
          f.value.id == "os" and (f.attr in OS_RUNNERS or f.attr.startswith(("exec", "spawn"))))
  return count


def package_files():
  """Every module of the package, in its sub-packages too."""
  top = os.path.dirname(bits.__file__)
  return sorted(glob.glob(os.path.join(top, "**", "*.py"), recursive=True))


def name_of(path):
  """A module's path inside the package, as the tables name it: store/sync.py."""
  return os.path.relpath(path, os.path.dirname(bits.__file__)).replace(os.sep, "/")


class TestCommandEnvironment(unittest.TestCase):
  def test_every_command_without_env_is_reviewed(self):
    found = {}
    for path in package_files():
      name = name_of(path)
      count = 0 if name == "cmd.py" else commands_without_env(path)   # cmd.py's take env= from the caller
      if count:
        found[name] = count
    self.assertEqual(found, REVIEWED, "the commands run without env= are not the reviewed ones. "
                     "A new one that runs recipe or package code: pass env=credential_free_env(). "
                     "bits' own tool, or one removed: update REVIEWED here.")

  def test_the_count_sees_each_way_of_running_a_command(self):
    import tempfile
    source = ("import os, subprocess\nimport subprocess as sp\n"
              "from subprocess import Popen\nfrom bits.cmd import execute as ex\n"
              "from bits import cmd\ncmd.getstatusoutput('a')\n"
              "subprocess.run(['a'])\nsp.check_output(['a'])\nPopen(['a'])\nex('a')\n"
              "os.system('a')\nos.execvp('a', ['a'])\n"
              "subprocess.run(['a'], env={})\nex('a', env={})\nrun(['a'])\nos.path.join('a')\n")
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
      fh.write(source)
    self.addCleanup(os.unlink, fh.name)
    self.assertEqual(commands_without_env(fh.name), 7)


if __name__ == "__main__":
  unittest.main()
