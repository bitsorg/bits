# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""A refusal from the trust code (a key policy that cannot be read) stops the
build and the retention sweep; a manifest that is merely missing or unverified
still only means "reuse nothing"."""

import shutil
import tempfile
import unittest
from argparse import Namespace
from unittest.mock import patch

from bits import cleanup
from bits.build import trusted_reuse as build_trust
from bits.errors import Refused

REFUSED = Refused("key policy /x/key-policy.json cannot be read: bad")


class RefusedTrustTest(unittest.TestCase):
  def setUp(self):
    self.work = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.work, True)
    for target in ("bits.build.trusted_reuse._localize_manifest",
                   "bits.store.gc._localize_manifest"):
      p = patch(target, return_value="m.json")
      p.start()
      self.addCleanup(p.stop)

  def _args(self):
    return Namespace(trustManifest="m", trustGroups=None, workDir=self.work,
                     dryRun=True, trustManifests=["m"])

  def test_reuse_index_stops(self):
    with patch("bits.trust.signatures.trusted_object_index", side_effect=REFUSED):
      with self.assertRaises(Refused):
        build_trust._load_trusted_index("m", self.work, None)

  def test_reuse_index_still_degrades_on_other_errors(self):
    with patch("bits.trust.signatures.trusted_object_index", side_effect=OSError("gone")):
      self.assertEqual(build_trust._load_trusted_index("m", self.work, None), (None, {}))

  def test_reuse_records_stop(self):
    with patch("bits.trust.signatures.trusted_records", side_effect=REFUSED):
      with self.assertRaises(Refused):
        build_trust.trusted_reuse_records(self._args(), self.work)

  def test_reuse_records_still_degrade_on_other_errors(self):
    with patch("bits.trust.signatures.trusted_records", side_effect=OSError("gone")):
      self.assertEqual(build_trust.trusted_reuse_records(self._args(), self.work), [])

  def test_retention_sweep_stops_on_the_policy(self):
    with patch("bits.trust.signatures.trusted_records", side_effect=REFUSED):
      with self.assertRaises(Refused) as raised:
        cleanup.retention_sweep(self._args(), None)
    # The sweep has a refusal of its own ("no verified set"): the text tells them apart.
    self.assertIn("key policy", raised.exception.message)


if __name__ == "__main__":
  unittest.main()
