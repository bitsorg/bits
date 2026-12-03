# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""utilities.tarball_name: the names bits has always given its tarballs."""

import unittest

from bits_helpers.utilities import tarball_name


class TestTarballName(unittest.TestCase):
  def test_the_names_as_they_are_today(self):
    table = [
      ({"package": "zlib", "version": "v1.3.1", "revision": "1"}, "slc9_x86-64",
       "zlib-v1.3.1-1.slc9_x86-64.tar.gz"),
      ({"package": "ROOT", "version": "v6-36-04", "revision": "local2"}, "x86_64-el9",
       "ROOT-v6-36-04-local2.x86_64-el9.tar.gz"),
      # a forced empty revision, or none at all: no suffix
      ({"package": "cmssw", "version": "CMSSW_13_0_0", "revision": ""}, "el9_amd64_gcc13",
       "cmssw-CMSSW_13_0_0.el9_amd64_gcc13.tar.gz"),
      ({"package": "data", "version": "2026"}, "shared", "data-2026.shared.tar.gz"),
      # the architecture is the caller's: a shared package is named by its effective one
      ({"package": "geant4-data", "version": "11.3", "revision": "3", "architecture": "shared"},
       "shared", "geant4-data-11.3-3.shared.tar.gz"),
    ]
    for spec, arch, name in table:
      self.assertEqual(tarball_name(spec, arch), name)


if __name__ == "__main__":
  unittest.main()
