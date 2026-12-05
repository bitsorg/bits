# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Temporary alias: the package is `bits` (src/bits) since the reorganisation.

`bits_helpers` and every `bits_helpers.x` are the modules of `bits` themselves,
not copies, so imports and mock.patch targets written for the old name keep
working. Removed when the other repositories import `bits`."""

import importlib
import importlib.abc
import importlib.util
import os
import sys

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if os.path.isdir(os.path.join(_SRC, "bits")) and _SRC not in sys.path:
  sys.path.insert(0, _SRC)

import bits  # noqa: E402  (after the path is set)


class _Alias(importlib.abc.MetaPathFinder, importlib.abc.Loader):
  """Resolves bits_helpers[.x] to the module bits[.x]."""

  def find_spec(self, name, path=None, target=None):
    if name == __name__ or name.startswith(__name__ + "."):
      return importlib.util.spec_from_loader(name, self)
    return None

  def create_module(self, spec):
    module = importlib.import_module("bits" + spec.name[len(__name__):])
    self._spec = module.__spec__
    return module

  def exec_module(self, module):
    # Already executed under its real name, and it keeps its own spec.
    module.__spec__ = self._spec


sys.meta_path.insert(0, _Alias())
sys.modules[__name__] = bits
