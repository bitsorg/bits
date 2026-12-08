# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for per-RELEASE NOTICE / source-offer generation (src/bits/compliance/notice.py).

Complements tests/test_notice.py, which covers the per-PACKAGE NOTICE the build
script writes into each $INSTALLROOT.
"""

import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock

from bits.compliance import notice


def _e(pkg, lic, version="1", redistributable=None, sources=None, commit=None):
    e = {"package": pkg, "version": version, "license": lic}
    if redistributable is not None:
        e["redistributable"] = redistributable
    if sources:
        e["source_checksums"] = [{"url": u, "store_path": p} for u, p in sources]
    if commit:
        e["commit_hash"] = commit
    return e


ENTRIES = [
    _e("ROOT", "LGPL-2.1-or-later",
       sources=[("https://x/root.tar.gz", "SOURCES/cache/ab/abcd/root.tar.gz")]),
    _e("cfitsio", "CFITSIO"),
    _e("zlib", "Zlib"),
    _e("qgraf", "all-rights-reserved", redistributable="none"),
    _e("runtimeonly", "LicenseRef-Vendor", redistributable="binaries"),
    _e("gitpkg", "GPL-3.0-only", commit="deadbeef"),
    _e("defaults-release", ""),                       # pseudo-package: ignored
]


class ReleaseNoticeTestCase(unittest.TestCase):

    def test_notice_contents(self):
        txt = notice.generate_notice(ENTRIES, "release-x")
        # Attribution appears because cfitsio is present; Geant4's does not.
        self.assertIn("NASA/HEASARC", txt)
        self.assertNotIn("Geant4 Collaboration", txt)
        # Distributed packages listed with their SPDX ids.
        self.assertIn("ROOT", txt)
        self.assertIn("LGPL-2.1-or-later", txt)
        self.assertIn("runtimeonly", txt)             # binaries are distributed
        # Excluded section names the licence-forbidden package…
        self.assertIn("qgraf", txt)
        self.assertIn("Not included in this distribution", txt)
        # …and pseudo-packages never appear.
        self.assertNotIn("defaults-release", txt)

    def test_source_offer_copyleft_only(self):
        txt = notice.generate_source_offer(ENTRIES, "b3://bkt", "release-x")
        # Copyleft with an archived source: the store path is the offer.
        self.assertIn("SOURCES/cache/ab/abcd/root.tar.gz", txt)
        # Copyleft from git: the commit is the corresponding source.
        self.assertIn("deadbeef", txt)
        # Permissive and excluded packages are not offered.
        self.assertNotIn("zlib", txt)
        self.assertNotIn("qgraf", txt)
        self.assertIn("until at least", txt)

    def test_an_archive_the_store_lacks_is_not_offered(self):
        # NEGATIVE CONTROL: ignore *archived* and the path is offered as available.
        path = "SOURCES/cache/ab/abcd/root.tar.gz"
        with self.assertLogs("bits", level="WARNING") as logs:
            txt = notice.generate_source_offer(ENTRIES, "b3://bkt", "r", archived=lambda p: False)
        self.assertIn("%s  (not archived" % path, txt)
        self.assertIn(path, "\n".join(logs.output))
        for unknown_or_there in (lambda p: None, lambda p: True):
            txt = notice.generate_source_offer(ENTRIES, "b3://bkt", "r", archived=unknown_or_there)
            self.assertIn("  %s\n" % path, txt)

    def test_the_publish_asks_an_s3_store_only(self):
        from types import SimpleNamespace
        from bits.publish import _archived

        class _Err(Exception):
            def __init__(self, code):
                self.response = {"Error": {"Code": code}}

        def store(code):
            s3 = MagicMock()
            s3.head_object.side_effect = _Err(code) if code else None
            return SimpleNamespace(s3=s3, write_store="bkt")
        self.assertTrue(_archived(store(None))("k"))
        self.assertIs(_archived(store("404"))("k"), False)
        self.assertIsNone(_archived(store("403"))("k"))              # cannot tell
        self.assertIsNone(_archived(SimpleNamespace(create_only=True, s3=MagicMock())))

    def test_upload_and_write_best_effort(self):
        s3 = MagicMock()
        self.assertTrue(notice.upload_release_compliance(s3, "bkt", "b1", ENTRIES))
        keys = [c.kwargs["Key"] for c in s3.put_object.call_args_list]
        self.assertEqual(keys, ["MANIFESTS/b1/NOTICE",
                                "MANIFESTS/b1/LICENSE-SOURCE-OFFER.txt"])
        s3.put_object.side_effect = RuntimeError("boom")
        self.assertFalse(notice.upload_release_compliance(s3, "bkt", "b1", ENTRIES))

        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.assertTrue(notice.write_release_compliance(d, ENTRIES, "b1"))
        self.assertTrue(os.path.isfile(os.path.join(d, "NOTICE")))
        self.assertTrue(os.path.isfile(os.path.join(d, "LICENSE-SOURCE-OFFER.txt")))

    def test_through_a_put_with_the_pipelines_prefix(self):
        got = {}
        put = lambda k, b: got.setdefault(k, b) is b              # False when there already
        self.assertTrue(notice.upload_release_compliance(None, "bkt", "b1", ENTRIES, put=put, prefix="p7-"))
        self.assertEqual(sorted(got), ["MANIFESTS/b1/p7-LICENSE-SOURCE-OFFER.txt", "MANIFESTS/b1/p7-NOTICE"])
        self.assertTrue(notice.upload_release_compliance(None, "bkt", "b1", ENTRIES, put=put, prefix="p7-"))

    def test_sboms_ride_along_with_the_manifest(self):
        man = {"schema_version": 4, "packages": ENTRIES}
        s3 = MagicMock()
        self.assertTrue(notice.upload_release_compliance(s3, "bkt", "b1", ENTRIES, manifest=man))
        keys = [c.kwargs["Key"] for c in s3.put_object.call_args_list]
        self.assertEqual(keys, ["MANIFESTS/b1/NOTICE", "MANIFESTS/b1/LICENSE-SOURCE-OFFER.txt",
                                "MANIFESTS/b1/sbom.cdx.json", "MANIFESTS/b1/sbom.spdx.json"])
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.assertTrue(notice.write_release_compliance(d, ENTRIES, "b1", manifest=man))
        self.assertEqual(sorted(os.listdir(d)), ["LICENSE-SOURCE-OFFER.txt", "NOTICE",
                                                 "sbom.cdx.json", "sbom.spdx.json"])
        # An SBOM failure never costs the NOTICE.
        from unittest import mock
        with mock.patch("bits.compliance.sbom.render", side_effect=RuntimeError("x")):
            files = [n for n, _ in notice._release_files(ENTRIES, "b1", manifest=man)]
        self.assertEqual(files, ["NOTICE", "LICENSE-SOURCE-OFFER.txt"])


if __name__ == "__main__":
    unittest.main()
