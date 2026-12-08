# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""How bits says to install a missing Python module, by how bits was installed."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from bits import cli
from bits.install_hint import pip_install_hint


class PipInstallHintTest(unittest.TestCase):
  def hint(self, prefix, base=None, euid=1000, files=(), args=("boto3",), no_user_site=0):
    exists = lambda p: any(p.endswith(f) for f in files)
    python = SimpleNamespace(prefix=prefix, base_prefix=base or prefix, executable=prefix + "/bin/python3",
                             flags=SimpleNamespace(no_user_site=no_user_site))
    with patch("bits.install_hint.sys", python), \
         patch("bits.install_hint.os.geteuid", return_value=euid), \
         patch("bits.install_hint.os.path.isfile", side_effect=exists), \
         patch("bits.install_hint.os.path.isdir", side_effect=exists):
      return pip_install_hint(list(args))

  def test_by_how_bits_was_installed(self):
    self.assertIn("pipx reinstall build-bits", self.hint("/h/pipx/venvs/build-bits", "/usr", files=["pipx_metadata.json"]))
    self.assertIn("uv tool upgrade --reinstall build-bits", self.hint("/h/tools/build-bits", "/usr", files=["uv-receipt.toml"]))
    venv = self.hint("/h/bits/.venv", "/usr")                     # a checkout's venv: no --user
    self.assertIn("/h/bits/.venv/bin/python3 -m pip install boto3", venv)
    self.assertNotIn("--user", venv)
    self.assertNotIn("--user", self.hint("/opt/conda/envs/x", files=["conda-meta"]))
    self.assertIn("-m pip install -r /b/requirements.txt", self.hint("/v", "/usr", args=("-r", "/b/requirements.txt")))

  def test_a_system_python(self):
    managed = self.hint("/usr", files=["EXTERNALLY-MANAGED"], args=("qrcode",))   # PEP 668: pip refuses
    self.assertIn("apt install python3-qrcode", managed)
    self.assertIn("pipx install build-bits", managed)
    self.assertNotIn("pip install --user", managed)
    self.assertIn("/usr/bin/python3 -m pip install --user boto3", self.hint("/usr"))
    self.assertNotIn("--user", self.hint("/usr", no_user_site=1))
    self.assertIn("not sudo", self.hint("/usr", euid=0))


class MissingModuleTest(unittest.TestCase):
  """A module bits needs at startup is missing: say how to install it, also when installed."""

  def missing(self, name, requirements=None, installed=()):
    d = tempfile.mkdtemp()
    self.addCleanup(lambda: __import__("shutil").rmtree(d))
    if requirements is not None:
      with open(os.path.join(d, "requirements.txt"), "w") as f:
        f.write(requirements)
    with patch("bits.paths.bits_dir", return_value=d), \
         patch("importlib.metadata.requires", return_value=list(installed)), \
         patch("bits.install_hint.sys.prefix", "/v"), patch("bits.install_hint.sys.base_prefix", "/usr"):
      try:
        cli._missing_module(ModuleNotFoundError("No module named %r" % name, name=name))
      except SystemExit as exc:
        return str(exc)

  def test_a_checkout_names_its_requirements_file(self):
    msg = self.missing("yaml", requirements="requests\npyyaml\n")
    self.assertIn("Python module 'yaml' is missing", msg)
    self.assertIn("-m pip install -r ", msg)

  def test_an_installed_bits_reads_its_metadata(self):
    msg = self.missing("yaml", installed=["pyyaml", "requests>=2", "qrcode ; extra == 'x'"])
    self.assertIn("-m pip install pyyaml requests.", msg)       # not an extra's

  def test_another_module_is_not_ours(self):
    with self.assertRaises(ModuleNotFoundError):
      self.missing("numpy", installed=["pyyaml"])


if __name__ == "__main__":
  unittest.main()
