# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The site configuration: NN-<name>.yaml files, merged in name order."""

import os
import shutil
import tempfile
import unittest
import unittest.mock

from bits import site


class SiteTest(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.tmp, True)
    self.a = os.path.join(self.tmp, "a")
    os.makedirs(self.a)
    saved = site.DIRECTORY
    site.DIRECTORY = self.a
    site.reset()

    def restore():
      site.DIRECTORY = saved
      site.reset()
    self.addCleanup(restore)

  def write(self, d, name, text):
    with open(os.path.join(d, name), "w") as f:
      f.write(text)
    site.reset()

  def test_name_order_last_wins_and_mappings_merge(self):
    self.write(self.a, "00-bits.yaml", "containers: {registry: r0, tag: latest}\nstore: {read: s0}\n")
    self.write(self.a, "10-site.yaml", "containers: {registry: r1}\n")
    self.write(self.a, "20-host.yaml", "store: {read: null}\n")
    self.write(self.a, "README.md", "not read")
    self.write(self.a, "1-bad-name.yaml", "store: {read: nope}\n")
    self.assertEqual(site.get("containers.registry"), "r1")
    self.assertEqual(site.get("containers.tag"), "latest")
    self.assertIsNone(site.get("store.read"))
    self.assertEqual(site.get("store.read", "x"), "x")
    self.assertEqual(site.origin("containers.registry"), os.path.join(self.a, "10-site.yaml"))
    self.assertEqual([os.path.basename(f) for f in site.files()],
                     ["00-bits.yaml", "10-site.yaml", "20-host.yaml"])

  def test_a_broken_file_stops_bits_with_its_name(self):
    self.write(self.a, "00-x.yaml", "store: [unclosed\n")
    with self.assertRaises(SystemExit) as cm:
      site.get("store.read")
    self.assertIn("00-x.yaml", str(cm.exception))
    self.write(self.a, "00-x.yaml", "- a list\n")
    with self.assertRaises(SystemExit):
      site.get("store.read")

  def test_read_store_by_architecture_then_default(self):
    self.write(self.a, "00-x.yaml", "store:\n  read: plain\n  read_by_arch: {slc9_x86-64: alice}\n")
    self.assertEqual(site.read_store("slc9_x86-64"), "alice")
    self.assertEqual(site.read_store("x86_64-el9"), "plain")
    self.assertEqual(site.read_store("slc9_x86-64-o2"), "alice")
    self.write(self.a, "00-x.yaml", "store:\n  read: plain\n  read_by_arch: {ubuntu2404_x86-64: alice}\n")
    self.assertEqual(site.read_store("x86_64-ubuntu2404"), "plain")   # not ALICE's name


class ShippedTest(unittest.TestCase):
  def test_shipped_files_keep_the_previous_built_in_values(self):
    saved = site.DIRECTORY
    site.DIRECTORY = site.SHIPPED_DIR
    site.reset()
    self.addCleanup(setattr, site, "DIRECTORY", saved)
    self.addCleanup(site.reset)
    self.assertEqual([os.path.basename(f) for f in site.files()], ["00-bits.yaml", "10-CERN.yaml"])
    self.assertEqual(site.get("containers.registry"), "gitlab-registry.cern.ch/bits/containers")
    self.assertEqual(site.get("containers.tag"), "latest")
    self.assertEqual(site.get("store.operations"), "https://s3.cern.ch/lcgapp-bits-testing")
    self.assertEqual(site.read_store("slc9_x86-64"), "https://s3.cern.ch/swift/v1/alibuild-repo")
    self.assertEqual(site.read_store("x86_64-el9"), "https://s3.cern.ch/lcgapp-bits-testing")
    self.assertEqual(site.get("providers.url"), "https://github.com/bitsorg/bits-providers")
    self.assertEqual(site.get("sbom.namespace"), "https://bits.cern.ch/sbom")


class CascadeTest(unittest.TestCase):
  """One directory is read: the first of the variable, the user's, the host's, bits' own."""

  def setUp(self):
    self.tmp = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.tmp, True)
    self.dirs = {n: os.path.join(self.tmp, n) for n in ("var", "user", "host")}
    saved = site.DIRECTORY, site.USER_DIR, site.SYSTEM_DIR
    site.DIRECTORY, site.USER_DIR, site.SYSTEM_DIR = None, self.dirs["user"], self.dirs["host"]

    def restore():
      site.DIRECTORY, site.USER_DIR, site.SYSTEM_DIR = saved
      site.reset()
    self.addCleanup(restore)
    env = unittest.mock.patch.dict(os.environ, {"BITS_SITE_ISOLATED": ""})
    env.start()
    self.addCleanup(env.stop)
    os.environ.pop("BITS_SITE_DIR", None)
    # bits' own, as its package ships it.
    self.shipped = os.path.join(self.tmp, "etc", "site.d")
    os.makedirs(self.shipped)
    tree = unittest.mock.patch.object(site, "SHIPPED_DIR", self.shipped)
    tree.start()
    self.addCleanup(tree.stop)

  def make(self, name, text="store: {read: %s}\n"):
    os.makedirs(self.dirs[name])
    with open(os.path.join(self.dirs[name], "50-x.yaml"), "w") as f:
      f.write(text % name)
    site.reset()

  def test_bits_own_when_there_is_no_other(self):
    self.assertEqual(site.directory(), self.shipped)

  def test_the_host_s_replaces_bits_own_and_nothing_of_it_is_read(self):
    self.make("host")
    self.assertEqual(site.directory(), self.dirs["host"])
    self.assertEqual(site.get("store.read"), "host")
    self.assertIsNone(site.get("providers.url"))      # bits' own 00-bits.yaml is not merged in

  def test_the_user_s_comes_before_the_host_s(self):
    self.make("host")
    self.make("user")
    self.assertEqual(site.get("store.read"), "user")

  def test_the_variable_comes_first_and_a_missing_directory_stops_bits(self):
    self.make("user")
    os.environ["BITS_SITE_DIR"] = self.dirs["var"]
    site.reset()
    with self.assertRaises(SystemExit) as cm:
      site.files()
    self.assertIn(self.dirs["var"], str(cm.exception))
    self.make("var")
    self.assertEqual(site.get("store.read"), "var")
    os.environ["BITS_SITE_DIR"] = ""            # empty is not set
    self.assertEqual(site.directory(), self.dirs["user"])

  def test_a_user_directory_that_does_not_expand_is_not_read(self):
    site.USER_DIR = "~/.bits/site.d"
    rel = os.path.join(self.tmp, "~", ".bits", "site.d")
    os.makedirs(rel)
    self.addCleanup(os.chdir, os.getcwd())
    os.chdir(self.tmp)                         # ./~/.bits/site.d is there
    with unittest.mock.patch.object(site, "expanduser", side_effect=lambda p: p):
      self.assertEqual(site.directory(), self.shipped)

  def test_isolated_skips_the_user_s_and_the_host_s_not_the_variable(self):
    self.make("user")
    self.make("host")
    os.environ["BITS_SITE_ISOLATED"] = "1"
    self.assertEqual(site.directory(), self.shipped)
    self.make("var")
    os.environ["BITS_SITE_DIR"] = self.dirs["var"]
    self.assertEqual(site.directory(), self.dirs["var"])

  def test_a_package_without_its_site_d_reads_none_not_a_neighbour_s(self):
    os.rmdir(self.shipped)
    neighbour = os.path.join(self.tmp, "site.d")      # beside the package: site-packages, installed
    os.makedirs(neighbour)
    open(os.path.join(self.tmp, "bits"), "w").close()
    with unittest.mock.patch("bits.paths.bits_dir", return_value=self.tmp), \
         unittest.mock.patch.object(site, "bits_dir", return_value=self.tmp, create=True):
      self.assertIsNone(site.directory())
      self.assertEqual(site.files(), [])


class PackageTest(unittest.TestCase):
  def test_bits_finds_the_site_d_of_its_package(self):
    from bits.paths import PACKAGE_DIR
    with unittest.mock.patch.dict(os.environ, {"BITS_SITE_ISOLATED": "1", "BITS_SITE_DIR": ""}):
      self.assertEqual(site.directory(), os.path.join(PACKAGE_DIR, "etc", "site.d"))
      self.assertTrue(os.path.isfile(os.path.join(site.directory(), "00-bits.yaml")))


if __name__ == "__main__":
  unittest.main()
