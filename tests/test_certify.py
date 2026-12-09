# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the certification core (src/bits/trust/certify.py)."""

from pathlib import Path
import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bits.commands import sign as sign_cmd
from bits.build import trusted_reuse as build_trust
from bits.trust import certify
from bits.trust import signatures as trust


def _pkg(package, h, sha, arch="slc7_x86-64", **kw):
    # Default to a REAL revision: a "localN" revision is never uploaded to the
    # shared store, so certify deliberately skips it (see _drop_local_revisions).
    e = {"package": package, "version": "1", "revision": "1",
         "effective_architecture": arch, "hash": h, "tarball_sha256": sha,
         "tarball": "%s.tar.gz" % package}
    e.update(kw)
    return e


def _manifest(build_id, pkgs):
    return {"build_id": build_id, "packages": pkgs}


class TestMerge(unittest.TestCase):

    def test_an_object_two_groups_certify_is_listed_for_each(self):
        # NEGATIVE CONTROL: dedup by (arch, hash) alone and lhcb's entry becomes aaa's.
        lhcb = dict(_manifest("b1", [_pkg("ROOT", "h1", "sha256:aa")]), _source_group="lhcb")
        aaa = dict(_manifest("b2", [_pkg("ROOT", "h1", "sha256:aa"), _pkg("fmt", "h2", "sha256:bb")]),
                   _source_group="aaa")
        pkgs = certify.merge_common_manifest([aaa, lhcb])["packages"]
        self.assertEqual([(p["hash"], p["group"]) for p in pkgs],
                         [("h1", "aaa"), ("h1", "lhcb"), ("h2", "aaa")])
        lhcb2 = dict(_manifest("b3", [_pkg("ROOT", "h1", "sha256:aa")]), _source_group="lhcb")
        pkgs = certify.merge_common_manifest([lhcb, lhcb2])["packages"]
        self.assertEqual(len(pkgs), 1)                     # within a group: once

    def test_dedup_by_hash_and_sorted(self):
        m1 = _manifest("b1", [_pkg("A", "h1", "sha256:aa"), _pkg("B", "h2", "sha256:bb")])
        m2 = _manifest("b2", [_pkg("A", "h1", "sha256:aa"), _pkg("C", "h3", "sha256:cc")])
        common = certify.merge_common_manifest([m1, m2])
        hashes = [p["hash"] for p in common["packages"]]
        self.assertEqual(hashes, ["h1", "h2", "h3"])          # deduped + sorted
        self.assertEqual(common["sources"], ["b1", "b2"])
        self.assertEqual(common["kind"], certify.COMMON_MANIFEST_KIND)

    def test_pkg_family_carried_into_common_manifest(self):
        # pkg_family travels into the signed manifest so an install layout
        # (<arch>/<family>/<package>/<version>-<revision>) can be reconstructed
        # from it alone, without fetching the per-build BOMs.
        m = _manifest("b1", [_pkg("pythia6", "h1", "sha256:aa",
                                  pkg_family="Pythia")])
        e = certify.merge_common_manifest([m])["packages"][0]
        self.assertEqual(e["pkg_family"], "Pythia")

    def test_provenance_fields_carried_into_common_manifest(self):
        # completed_at/built_by come from the package entry; bits_version/
        # bits_dist_hash are injected from the manifest level — so store
        # lifecycle tooling can prune by build date / bits fingerprint.
        m = _manifest("b1", [_pkg("A", "h1", "sha256:aa",
                                  completed_at="2026-07-12T00:00:00Z",
                                  built_by="user@host")])
        m["bits_version"] = "1.2.3"
        m["bits_dist_hash"] = "deadbeefcafe"
        e = certify.merge_common_manifest([m])["packages"][0]
        self.assertEqual(e["completed_at"], "2026-07-12T00:00:00Z")
        self.assertEqual(e["built_by"], "user@host")
        self.assertEqual(e["bits_version"], "1.2.3")
        self.assertEqual(e["bits_dist_hash"], "deadbeefcafe")

    def test_who_built_it_comes_from_the_build_that_compiled_it(self):
        # A later build that only reused the package lists it without built_by,
        # and with its own completed_at; the build that compiled it wins either way.
        reused = _manifest("b2", [_pkg("A", "h1", "sha256:aa", built_by=None,
                                       completed_at="2026-10-22T00:00:00Z")])
        built = _manifest("b1", [_pkg("A", "h1", "sha256:aa", built_by="u@host",
                                      completed_at="2026-10-20T00:00:00Z")])
        for order in ([reused, built], [built, reused]):
            e = certify.merge_common_manifest(order)["packages"][0]
            self.assertEqual((e["built_by"], e["completed_at"]), ("u@host", "2026-10-20T00:00:00Z"))

    def test_the_approval_chain_of_an_object(self):
        # Who uploaded it (when not its build), then each certification listing it.
        m1 = dict(_manifest("b1", [_pkg("A", "h1", "sha256:aa", stored_by="alice"), _pkg("B", "h2", "sha256:bb")]),
                  certified_by=["bob"], certified_at="2026-11-20T10:00:00Z")
        m2 = dict(_manifest("b2", [_pkg("A", "h1", "sha256:aa")]), certified_by=["carol", "bob"])
        m3 = _manifest("b3", [_pkg("C", "h3", "sha256:cc")])          # not certified: no chain
        p = {e["package"]: e for e in certify.merge_common_manifest([m1, m2, m3])["packages"]}
        self.assertEqual(p["A"]["approvals"], [{"as": "upload", "by": "alice"},     # without a time: first
                                               {"as": "certify", "by": "bob"}, {"as": "certify", "by": "carol"},
                                               {"as": "certify", "by": "bob", "at": "2026-11-20T10:00:00Z"}])
        self.assertEqual(p["B"]["approvals"], [{"as": "certify", "by": "bob", "at": "2026-11-20T10:00:00Z"}])
        self.assertNotIn("approvals", p["C"])
        self.assertNotIn("stored_by", p["A"])                           # carried in the chain
        # The same chain whatever the BOMs' order; a named uploader over "unknown".
        m4 = dict(_manifest("b4", [_pkg("A", "h1", "sha256:aa", stored_by="unknown")]),
                  certified_by=["dave"], certified_at="2026-11-19T10:00:00Z")
        chains = [certify.merge_common_manifest(o)["packages"][0]["approvals"]
                  for o in ([m1, m2, m4], [m4, m2, m1], [m2, m4, m1])]
        self.assertEqual(chains[0], chains[1])
        self.assertEqual(chains[0], chains[2])
        self.assertEqual([(a["as"], a["by"]) for a in chains[0]],
                         [("upload", "alice"), ("certify", "bob"), ("certify", "carol"),
                          ("certify", "dave"), ("certify", "bob")])
        alone = certify.merge_common_manifest([m4])["packages"][0]["approvals"]
        self.assertEqual(alone[0], {"as": "upload", "by": "unknown"})

    def test_conflicting_sha_same_arch_fails_closed(self):
        # Same hash + same architecture => same store path => must be same bytes.
        m1 = _manifest("b1", [_pkg("A", "h1", "sha256:aa", arch="slc7_x86-64")])
        m2 = _manifest("b2", [_pkg("A", "h1", "sha256:DIFFERENT", arch="slc7_x86-64")])
        with self.assertRaises(certify.CertifyConflict):
            certify.merge_common_manifest([m1, m2])

    def test_same_hash_different_arch_not_conflict(self):
        # A hash that does not depend on the architecture (e.g. a package taken
        # partly from the host) lands in two SEPARATE arch trees. Different bytes
        # there are two distinct objects, not a collision — keep both entries.
        m1 = _manifest("b1", [_pkg("A", "h1", "sha256:aa", arch="osx_arm64")])
        m2 = _manifest("b2", [_pkg("A", "h1", "sha256:bb", arch="x86_64-el9")])
        common = certify.merge_common_manifest([m1, m2])
        self.assertEqual(len(common["packages"]), 2)
        self.assertEqual(
            sorted(p["effective_architecture"] for p in common["packages"]),
            ["osx_arm64", "x86_64-el9"])

    def test_shared_noarch_nonreproducible_still_conflicts(self):
        # A noarch "shared" package built non-reproducibly on two platforms maps
        # to the ONE shared tree — same (arch, hash), different bytes => fatal.
        m1 = _manifest("b1", [_pkg("A", "h1", "sha256:aa", arch="shared")])
        m2 = _manifest("b2", [_pkg("A", "h1", "sha256:bb", arch="shared")])
        with self.assertRaises(certify.CertifyConflict):
            certify.merge_common_manifest([m1, m2])

    def test_same_sha_prefix_insensitive_no_conflict(self):
        # "sha256:aa" and bare "aa" describe the same bytes -> not a conflict.
        m1 = _manifest("b1", [_pkg("A", "h1", "sha256:aa")])
        m2 = _manifest("b2", [_pkg("A", "h1", "aa")])
        common = certify.merge_common_manifest([m1, m2])
        self.assertEqual(len(common["packages"]), 1)

    def test_entries_without_hash_or_sha_skipped(self):
        m = _manifest("b1", [
            _pkg("Good", "h1", "sha256:aa"),
            {"package": "NoHash", "tarball_sha256": "sha256:bb"},
            {"package": "NoSha", "hash": "h9"},
        ])
        common = certify.merge_common_manifest([m])
        self.assertEqual([p["package"] for p in common["packages"]], ["Good"])


class TestMergeStoreResolvesConflicts(unittest.TestCase):
    """A same-(arch, hash) sha256 conflict is settled by the stored object."""

    A = "slc7_x86-64"

    def _two(self):
        return [_manifest("old", [_pkg("A", "h1", "sha256:aa")]),
                _manifest("new", [_pkg("A", "h1", "sha256:bb")])]

    def test_store_matches_second_claim_keeps_it(self):
        # Store wiped and h1 rebuilt: the older BOM is stale.
        with self.assertLogs("bits", level="WARNING") as logs:
            common = certify.merge_common_manifest(
                self._two(), probe=lambda a, h, t=None: "sha256:bb")
        self.assertEqual([p["tarball_sha256"] for p in common["packages"]],
                         ["sha256:bb"])
        self.assertIn("1 stale BOM entry", "\n".join(logs.output))

    def test_store_matches_first_claim_keeps_it(self):
        # Upload race: the second node's bytes lost.
        common = certify.merge_common_manifest(
            self._two(), probe=lambda a, h, t=None: "aa")
        self.assertEqual([p["tarball_sha256"] for p in common["packages"]],
                         ["sha256:aa"])

    def test_store_matches_neither_still_fails_closed(self):
        with self.assertRaises(certify.CertifyConflict) as cm:
            certify.merge_common_manifest(
                self._two(), probe=lambda a, h, t=None: "sha256:cc")
        self.assertIn("matches none", str(cm.exception))

    def test_object_absent_is_left_to_store_validation(self):
        # Wiped store, hash not rebuilt: no claim can be confirmed, but none is
        # signed either — validation drops the absent object.
        common = certify.merge_common_manifest(
            self._two(), probe=lambda a, h, t=None: None)
        self.assertEqual(len(common["packages"]), 1)
        fatal, missing = certify.validate_against_store(common, lambda a, h, t=None: None)
        self.assertEqual((fatal, len(missing)), ([], 1))

    def test_probe_asked_with_each_entrys_tarball(self):
        seen = []

        def probe(a, h, t=None):
            seen.append((a, h, t))
            return "sha256:bb"
        m1 = _manifest("old", [_pkg("A", "h1", "sha256:aa", tarball="A-1-1.tgz")])
        m2 = _manifest("new", [_pkg("A", "h1", "sha256:bb", tarball="A-1-2.tgz")])
        common = certify.merge_common_manifest([m1, m2], probe=probe)
        self.assertEqual(common["packages"][0]["tarball"], "A-1-2.tgz")
        self.assertEqual(seen, [(self.A, "h1", "A-1-1.tgz"), (self.A, "h1", "A-1-2.tgz")])

    def test_three_boms_converge_on_stored_entry_in_any_order(self):
        # The matching claim may come last: resolution must not be pairwise.
        a, b = self._two()
        c = _manifest("newer", [_pkg("A", "h1", "sha256:cc")])
        for boms in ([a, b, c], [a, c, b], [c, a, b]):
            common = certify.merge_common_manifest(
                boms, probe=lambda a, h, t=None: "sha256:bb")
            self.assertEqual([p["tarball_sha256"] for p in common["packages"]],
                             ["sha256:bb"])

    def test_store_confirming_two_claims_is_fatal(self):
        # Two distinct objects (different tarball names) under one hash: ambiguous.
        store = {"A-1.tgz": "sha256:aa", "A-2.tgz": "sha256:bb"}
        m1 = _manifest("b1", [_pkg("A", "h1", "sha256:aa", tarball="A-1.tgz")])
        m2 = _manifest("b2", [_pkg("A", "h1", "sha256:bb", tarball="A-2.tgz")])
        with self.assertRaises(certify.CertifyConflict) as cm:
            certify.merge_common_manifest([m1, m2], probe=lambda a, h, t=None: store[t])
        self.assertIn("more than one", str(cm.exception))

    def test_agreeing_entries_never_probe(self):
        def probe(a, h, t=None):
            raise AssertionError("probe must not run without a conflict")
        m1 = _manifest("b1", [_pkg("A", "h1", "sha256:aa")])
        m2 = _manifest("b2", [_pkg("A", "h1", "aa")])
        common = certify.merge_common_manifest([m1, m2], probe=probe)
        self.assertEqual(len(common["packages"]), 1)

    def test_cached_probe_memoises(self):
        calls = []
        probe = certify._cached_probe(lambda a, h, t=None: calls.append(h) or "x")
        probe("a", "h1", "t"); probe("a", "h1", "t"); probe("a", "h2", "t")
        self.assertEqual(calls, ["h1", "h2"])
        self.assertIsNone(certify._cached_probe(None))


class TestValidateAgainstStore(unittest.TestCase):

    def _common(self):
        return certify.merge_common_manifest(
            [_manifest("b1", [_pkg("A", "h1", "sha256:aa"),
                              _pkg("B", "h2", "sha256:bb")])])

    def test_all_present_and_matching_is_clean(self):
        store = {("slc7_x86-64", "h1"): "sha256:aa", ("slc7_x86-64", "h2"): "bb"}
        fatal, missing = certify.validate_against_store(
            self._common(), lambda a, h, t=None: store.get((a, h)))
        self.assertEqual((fatal, missing), ([], []))

    def test_missing_object_is_droppable_not_fatal(self):
        store = {("slc7_x86-64", "h1"): "sha256:aa"}   # h2 absent
        fatal, missing = certify.validate_against_store(
            self._common(), lambda a, h, t=None: store.get((a, h)))
        self.assertEqual(fatal, [])                    # absence is not fatal
        self.assertEqual([p["hash"] for p in missing], ["h2"])

    def test_sha_mismatch_is_fatal(self):
        store = {("slc7_x86-64", "h1"): "sha256:aa", ("slc7_x86-64", "h2"): "sha256:WRONG"}
        fatal, missing = certify.validate_against_store(
            self._common(), lambda a, h, t=None: store.get((a, h)))
        self.assertEqual(missing, [])
        self.assertEqual(len(fatal), 1)
        self.assertIn("sha256 mismatch", fatal[0])


class TestAcceptsGroup(unittest.TestCase):
    """The pure group-policy predicate used by trusted_index."""

    def test_none_policy_trusts_everything(self):
        for g in (None, "", "lcg", "ship"):
            self.assertTrue(trust.accepts_group(g, None))

    def test_common_and_untagged_always_trusted(self):
        self.assertTrue(trust.accepts_group("common", ["lcg"]))
        self.assertTrue(trust.accepts_group(None, ["lcg"]))
        self.assertTrue(trust.accepts_group("", ["lcg"]))

    def test_own_group_trusted_foreign_rejected(self):
        self.assertTrue(trust.accepts_group("lcg", ["lcg"]))
        self.assertFalse(trust.accepts_group("ship", ["lcg"]))

    def test_empty_policy_still_trusts_base(self):
        self.assertTrue(trust.accepts_group("common", []))
        self.assertFalse(trust.accepts_group("lcg", []))


class TestCertifyEndToEnd(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        # Real Ed25519 keypair: private for signing, public in a trust dir.
        priv = Ed25519PrivateKey.generate()
        self.key_pem = os.path.join(self.tmp, "signing.pem")
        with open(self.key_pem, "wb") as fh:
            fh.write(priv.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()))
        self.trust_dir = os.path.join(self.tmp, "keys")
        os.makedirs(self.trust_dir)
        with open(os.path.join(self.trust_dir, "pub.pem"), "wb") as fh:
            fh.write(priv.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo))
        # These tests exercise sign/verify, not per-key policy. The shipped
        # keys/key-policy.json is strict ("default": []), so declare this
        # harness's own key trusted for every group ("default": ["*"] overrides
        # the shipped strict default, most-specific-last).
        with open(os.path.join(self.trust_dir, "key-policy.json"), "w") as fh:
            fh.write('{"default": ["*"]}\n')
        self._old_env = os.environ.get("BITS_TRUST_KEYS")
        os.environ["BITS_TRUST_KEYS"] = self.trust_dir

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("BITS_TRUST_KEYS", None)
        else:
            os.environ["BITS_TRUST_KEYS"] = self._old_env
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_certify_produces_manifest_trusted_index_accepts(self):
        m = _manifest("b1", [_pkg("A", "h1", "sha256:aa"), _pkg("B", "h2", "sha256:bb")])
        store = {("slc7_x86-64", "h1"): "sha256:aa", ("slc7_x86-64", "h2"): "sha256:bb"}
        out = os.path.join(self.tmp, "out", "common.json")
        out_path, sig_path = certify.certify(
            [m], self.key_pem, out, probe=lambda a, h, t=None: store.get((a, h)))
        self.assertTrue(os.path.isfile(out_path) and os.path.isfile(sig_path))
        # The client-side trust gate must accept it and expose the reuse index.
        kid, index = trust.trusted_index(out_path)
        self.assertIsNotNone(kid)
        self.assertEqual(index, {"h1": "sha256:aa", "h2": "sha256:bb"})

    def test_certify_drops_missing_and_signs_the_rest(self):
        # B's object is gone from the store (wiped/GC'd). certify must NOT fail
        # the whole group — it drops B and still signs A (graceful drift handling).
        m = _manifest("b1", [_pkg("A", "h1", "sha256:aa"), _pkg("B", "h2", "sha256:bb")])
        store = {("slc7_x86-64", "h1"): "sha256:aa"}      # h2 absent
        out = os.path.join(self.tmp, "out", "common.json")
        out_path, _ = certify.certify(
            [m], self.key_pem, out, probe=lambda a, h, t=None: store.get((a, h)))
        kid, index = trust.trusted_index(out_path)
        self.assertIsNotNone(kid)
        self.assertEqual(index, {"h1": "sha256:aa"})       # B dropped, A signed

    def test_certify_resolves_stale_bom_and_probes_once(self):
        # A BOM from before a store wipe plus the rebuild's BOM: certify signs
        # the stored bytes, and the conflict + validation share one probe call.
        calls = []

        def probe(a, h, t=None):
            calls.append(h)
            return "sha256:bb"
        boms = [_manifest("old", [_pkg("A", "h1", "sha256:aa")]),
                _manifest("new", [_pkg("A", "h1", "sha256:bb")])]
        out = os.path.join(self.tmp, "out", "common.json")
        out_path, _ = certify.certify(boms, self.key_pem, out, probe=probe)
        _kid, index = trust.trusted_index(out_path)
        self.assertEqual(index, {"h1": "sha256:bb"})
        self.assertEqual(calls, ["h1"])

    def test_local_revision_neither_shadows_nor_conflicts(self):
        # A laptop BOM's localN entry for the same hash must not hide the CI
        # entry (it used to win the dedup and then be dropped with it), nor be
        # probed in a conflict.
        probed = []

        def probe(a, h, t=None):
            probed.append(t)
            return "sha256:aa"
        local = _manifest("laptop", [_pkg("A", "h1", "sha256:zz", revision="local1",
                                          tarball="A-local1.tgz")])
        ci = _manifest("ci", [_pkg("A", "h1", "sha256:aa")])
        out = os.path.join(self.tmp, "out", "common.json")
        out_path, _ = certify.certify([local, ci], self.key_pem, out, probe=probe)
        _kid, index = trust.trusted_index(out_path)
        self.assertEqual(index, {"h1": "sha256:aa"})
        self.assertNotIn("A-local1.tgz", probed)
        self.assertEqual(local["packages"][0]["revision"], "local1")  # input untouched

    def test_certify_drops_conflict_whose_objects_are_gone(self):
        # Two stale BOMs from before a wipe disagree on h1; the store has neither
        # object any more. certify signs the rest instead of failing.
        boms = [_manifest("old1", [_pkg("A", "h1", "sha256:aa"), _pkg("B", "h2", "sha256:bb")]),
                _manifest("old2", [_pkg("A", "h1", "sha256:cc")])]
        store = {("slc7_x86-64", "h2"): "sha256:bb"}
        out = os.path.join(self.tmp, "out", "common.json")
        out_path, _ = certify.certify(boms, self.key_pem, out,
                                      probe=lambda a, h, t=None: store.get((a, h)))
        _kid, index = trust.trusted_index(out_path)
        self.assertEqual(index, {"h2": "sha256:bb"})

    def test_certify_skips_local_revisions(self):
        # localN revisions are only assigned when there is no write store, so the
        # tarball was never uploaded: they must never be probed or certified.
        probed = []

        def probe(a, h, t=None):
            probed.append(h)
            return "sha256:aa"

        m = _manifest("b1", [_pkg("A", "h1", "sha256:aa"),                    # revision 1
                             _pkg("L", "h2", "sha256:bb", revision="local1")])
        out = os.path.join(self.tmp, "out", "common.json")
        out_path, _ = certify.certify([m], self.key_pem, out, probe=probe)
        kid, index = trust.trusted_index(out_path)
        self.assertIsNotNone(kid)
        self.assertEqual(index, {"h1": "sha256:aa"})   # only the real revision
        self.assertEqual(probed, ["h1"])               # local one never probed

    def test_certify_still_fatal_on_sha_mismatch(self):
        # A tampered/corrupt object (bytes != manifest claim) must stay fatal.
        m = _manifest("b1", [_pkg("A", "h1", "sha256:aa")])
        store = {("slc7_x86-64", "h1"): "sha256:TAMPERED"}
        out = os.path.join(self.tmp, "out", "common.json")
        with self.assertRaises(certify.CertifyError):
            certify.certify([m], self.key_pem, out,
                            probe=lambda a, h, t=None: store.get((a, h)))

    def test_certified_by_recorded_in_signed_manifest(self):
        m = _manifest("b1", [_pkg("A", "h1", "sha256:aa")])
        out = os.path.join(self.tmp, "out", "common.json")
        certify.certify([m], self.key_pem, out, probe=lambda a, h, t=None: "sha256:aa",
                        approval_check=lambda common: ["alice", "bob"])
        doc = json.loads(Path(out).read_text())
        self.assertEqual(doc["certified_by"], ["alice", "bob"])
        self.assertIn("certified_at", doc)
        kid, _ = trust.trusted_index(out)          # signature still valid
        self.assertIsNotNone(kid)

    def _identity_args(self, admins_text, out, **over):
        admins = os.path.join(self.tmp, "ADMINS")
        with open(admins, "w") as fh:
            fh.write(admins_text)
        base = dict(manifests=[_manifest("b1", [_pkg("A", "h1", "sha256:aa")])],
                    out=out, key=self.key_pem, certifyStore="", noStoreCheck=True,
                    workDir=self.tmp, architecture="slc7_x86-64", group=None,
                    requireApproval=True, admins=admins, validDays=None,
                    sourceCommit=None, changedGroups=None,
                    certifierToken="pat", apiUrl="https://gl/api/v4")
        base.update(over)
        return SimpleNamespace(**base)

    def test_identity_token_records_authenticated_certifier(self):
        from bits.trust import forge
        out = os.path.join(self.tmp, "out", "common.json")
        args = self._identity_args("@alice\n", out)            # alice = overall admin

        class _P:
            def error(self, m):
                raise RuntimeError(m)

        with patch.object(forge, "gitlab_identify", return_value="alice"):
            sign_cmd.bits_sign(args, _P())
        per_arch = certify._arch_stem(out, "slc7_x86-64")
        self.assertEqual(json.loads(Path(per_arch).read_text())["certified_by"], ["alice"])

    def test_identity_token_rejects_unauthorised_user(self):
        from bits.trust import forge
        out = os.path.join(self.tmp, "out", "common.json")
        args = self._identity_args("lcg @bob\n", out)          # only lcg admin bob

        class _P(Exception):
            pass

        class _Parser:
            def error(self, m):
                raise _P(m)

        with patch.object(forge, "gitlab_identify", return_value="alice"):
            with self.assertRaises(_P):
                sign_cmd.bits_sign(args, _Parser())
        self.assertFalse(os.path.exists(out))

    def test_certifier_username_recorded_without_api(self):
        # A name the caller authenticated (--certifier) is taken as given;
        # no forge call is made. alice is an overall admin.
        admins = os.path.join(self.tmp, "ADMINS")
        with open(admins, "w") as fh:
            fh.write("@alice\n")
        out = os.path.join(self.tmp, "out", "common.json")
        args = SimpleNamespace(
            manifests=[_manifest("b1", [_pkg("A", "h1", "sha256:aa")])],
            out=out, key=self.key_pem, certifyStore="", noStoreCheck=True,
            workDir=self.tmp, architecture="slc7_x86-64", group=None,
            requireApproval=True, admins=admins, validDays=None, sourceCommit=None,
            changedGroups=None, certifier="alice", certifierToken=None, apiUrl=None)

        class _P:
            def error(self, m):
                raise RuntimeError(m)

        sign_cmd.bits_sign(args, _P())
        per_arch = certify._arch_stem(out, "slc7_x86-64")
        self.assertEqual(json.loads(Path(per_arch).read_text())["certified_by"], ["alice"])

    def test_gitlab_user_login_is_no_certifier(self):
        # Every pipeline has it and a pipeline variable overrides it: the forge decides.
        # NEGATIVE CONTROL: default --certifier to $GITLAB_USER_LOGIN and alice signs.
        from bits.trust import forge
        admins = os.path.join(self.tmp, "ADMINS")
        with open(admins, "w") as fh:
            fh.write("@alice\n")
        out = os.path.join(self.tmp, "out", "common.json")
        args = SimpleNamespace(
            manifests=[_manifest("b1", [_pkg("A", "h1", "sha256:aa")])],
            out=out, key=self.key_pem, certifyStore="", noStoreCheck=True,
            workDir=self.tmp, architecture="slc7_x86-64", group=None,
            requireApproval=True, admins=admins, validDays=None, sourceCommit=None,
            changedGroups=None, certifier=None, certifierToken=None, apiUrl=None)

        class _Err(Exception):
            pass

        class _P:
            def error(self, m):
                raise _Err(m)

        with patch.dict(os.environ, {"GITLAB_USER_LOGIN": "alice"}), \
             patch.dict(os.environ, {"BITS_CERTIFIER_TOKEN": ""}), \
             patch.object(forge, "forge_from_env", return_value=None):
            with self.assertRaisesRegex(_Err, "no forge"):
                sign_cmd.bits_sign(args, _P())
        self.assertFalse(os.path.exists(out))

    def test_certifier_username_rejected_when_not_admin(self):
        admins = os.path.join(self.tmp, "ADMINS")
        with open(admins, "w") as fh:
            fh.write("lcg @bob\n")            # only lcg admin bob; no overall
        out = os.path.join(self.tmp, "out", "common.json")
        args = SimpleNamespace(
            manifests=[_manifest("b1", [_pkg("A", "h1", "sha256:aa")])],
            out=out, key=self.key_pem, certifyStore="", noStoreCheck=True,
            workDir=self.tmp, architecture="slc7_x86-64", group=None,
            requireApproval=True, admins=admins, validDays=None, sourceCommit=None,
            changedGroups=None, certifier="alice", certifierToken=None, apiUrl=None)

        class _Err(Exception):
            pass

        class _P:
            def error(self, m):
                raise _Err(m)

        with self.assertRaises(_Err):
            sign_cmd.bits_sign(args, _P())
        self.assertFalse(os.path.exists(out))

    def test_approval_check_failure_aborts_before_signing(self):
        def _deny(common):
            raise certify.CertifyError("not approved")
        out = os.path.join(self.tmp, "out", "common.json")
        with self.assertRaises(certify.CertifyError):
            certify.certify([_manifest("b1", [_pkg("A", "h1", "sha256:aa")])],
                            self.key_pem, out, probe=lambda a, h, t=None: "sha256:aa",
                            approval_check=_deny)
        self.assertFalse(os.path.exists(out))

    def test_certify_drops_all_missing_and_signs_empty(self):
        # A fully-absent store (e.g. freshly wiped): rather than failing the whole
        # certification, certify drops every unbacked entry and signs a
        # well-formed EMPTY manifest. The trusted index is simply empty and
        # self-heals as builds repopulate the store — graceful corner-case
        # handling, not a hard error. (A sha256 MISMATCH stays fatal; see
        # test_certify_still_fatal_on_sha_mismatch.)
        m = _manifest("b1", [_pkg("A", "h1", "sha256:aa")])
        out = os.path.join(self.tmp, "out", "common.json")
        out_path, _ = certify.certify(
            [m], self.key_pem, out, probe=lambda a, h, t=None: None)
        kid, index = trust.trusted_index(out_path)
        self.assertIsNotNone(kid)
        self.assertEqual(index, {})             # nothing vouched, but validly signed

    def test_tampering_breaks_signature(self):
        m = _manifest("b1", [_pkg("A", "h1", "sha256:aa")])
        store = {("slc7_x86-64", "h1"): "sha256:aa"}
        out = os.path.join(self.tmp, "out", "common.json")
        out_path, _ = certify.certify([m], self.key_pem, out,
                                      probe=lambda a, h, t=None: store.get((a, h)))
        data = json.loads(Path(out_path).read_text())
        data["packages"][0]["tarball_sha256"] = "sha256:evil"
        with open(out_path, "w") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
        kid, index = trust.trusted_index(out_path)   # fail-closed
        self.assertIsNone(kid)
        self.assertEqual(index, {})

    def test_group_filter_scopes_reuse_index(self):
        # A merged manifest spanning groups: base (untagged), lcg, ship.
        pkgs = [_pkg("Base", "hbase", "sha256:00"),                 # untagged -> base
                _pkg("Lcg", "hlcg", "sha256:aa", group="lcg"),
                _pkg("Ship", "hship", "sha256:bb", group="ship")]
        store = {("slc7_x86-64", "hbase"): "sha256:00",
                 ("slc7_x86-64", "hlcg"): "sha256:aa",
                 ("slc7_x86-64", "hship"): "sha256:bb"}
        out = os.path.join(self.tmp, "out", "common.json")
        certify.certify([_manifest("b1", pkgs)], self.key_pem, out,
                        probe=lambda a, h, t=None: store.get((a, h)))
        # No policy -> everything trusted.
        _, all_idx = trust.trusted_index(out)
        self.assertEqual(set(all_idx), {"hbase", "hlcg", "hship"})
        # lcg policy -> base + lcg, ship dropped.
        _, lcg_idx = trust.trusted_index(out, accept_groups=["lcg"])
        self.assertEqual(set(lcg_idx), {"hbase", "hlcg"})

    def test_the_bytes_verified_are_the_bytes_trusted(self):
        # Another build replacing the local copy between the signature check and
        # the parse must not get its (unverified) bytes trusted.
        pkgs = [_pkg("Base", "hbase", "sha256:00")]
        store = {("slc7_x86-64", "hbase"): "sha256:00"}
        out = os.path.join(self.tmp, "out", "common.json")
        certify.certify([_manifest("b1", pkgs)], self.key_pem, out,
                        probe=lambda a, h, t=None: store.get((a, h)))
        tampered = json.loads(Path(out).read_text())
        tampered["packages"][0]["hash"] = "hevil"
        real = trust.verify_bytes

        def verify_then_swap(*a, **k):
            kid = real(*a, **k)
            with open(out, "w") as fh:
                json.dump(tampered, fh)
            return kid
        with patch.object(trust, "verify_bytes", side_effect=verify_then_swap):
            _, idx = trust.trusted_index(out)
        self.assertEqual(set(idx), {"hbase"})

    def test_build_trusted_reuse_index_honours_trust_groups(self):
        # End-to-end through the consumer gate: --trust-groups lcg parsed and
        # applied to the verified signed manifest.
        from bits.build import run as build
        pkgs = [_pkg("Base", "hbase", "sha256:00"),
                _pkg("Lcg", "hlcg", "sha256:aa", group="lcg"),
                _pkg("Ship", "hship", "sha256:bb", group="ship")]
        store = {("slc7_x86-64", "hbase"): "sha256:00",
                 ("slc7_x86-64", "hlcg"): "sha256:aa",
                 ("slc7_x86-64", "hship"): "sha256:bb"}
        out = os.path.join(self.tmp, "out", "common.json")
        certify.certify([_manifest("b1", pkgs)], self.key_pem, out,
                        probe=lambda a, h, t=None: store.get((a, h)))
        args = SimpleNamespace(trustManifest=out, trustGroups="lcg",
                               requireSignedReuse=True)
        idx = build.trusted_reuse_index(args, self.tmp)
        self.assertEqual(set(idx), {("slc7_x86-64", "hbase"),
                                    ("slc7_x86-64", "hlcg")})   # ship filtered out

    def test_the_same_hash_under_two_architectures_keeps_both(self):
        # A hash does not include the architecture: the same one certified for
        # two architectures is two tarballs, each with its own sha256, and
        # reuse checks each against its own (not whichever manifest came last).
        from bits.build import run as build
        store = {("el9-opt", "h"): "sha256:11", ("el9", "h"): "sha256:22"}
        srcs = []
        for arch in ("el9-opt", "el9"):           # the bare one read last
            out = os.path.join(self.tmp, "out", "common-%s.json" % arch)
            certify.certify([_manifest("b-" + arch, [_pkg("A", "h", store[(arch, "h")],
                                                          arch=arch)])],
                            self.key_pem, out, probe=lambda a, h, t=None: store.get((a, h)))
            srcs.append(out)
        args = SimpleNamespace(trustManifest=",".join(srcs), trustGroups=None,
                               requireSignedReuse=True)
        self.assertEqual(build.trusted_reuse_index(args, self.tmp), store)

    def test_one_object_certified_with_two_sha256_is_not_trusted(self):
        from unittest import mock
        from bits.build import run as build
        parts = {"m1": ("k", {("a", "h"): "sha256:11", ("a", "g"): "sha256:33"}),
                 "m2": ("k", {("a", "h"): "sha256:22"}),
                 "m3": ("k", {("a", "h"): "sha256:11"})}
        with mock.patch("bits.build.trusted_reuse._load_trusted_index",
                        side_effect=lambda src, *a: parts[src]), \
             mock.patch("bits.build.trusted_reuse.warning") as warn:
            args = SimpleNamespace(trustManifest="m1,m2,m3", trustGroups=None)
            self.assertEqual(build.trusted_reuse_index(args, self.tmp),
                             {("a", "g"): "sha256:33"})
            self.assertIn("two sha256", warn.call_args[0][0])

    def test_build_trusted_reuse_index_missing_manifest_degrades(self):
        # Default-on safety: an unreachable/absent signed manifest (e.g. an
        # uncertified store) must degrade to an empty index (rebuild), NOT crash.
        from bits.build import run as build
        args = SimpleNamespace(
            trustManifest="https://s3.invalid/lcgapp/MANIFESTS/common-manifest.json",
            trustGroups=None, requireSignedReuse=True)
        idx = build.trusted_reuse_index(args, self.tmp)
        self.assertEqual(idx, {})

    def test_no_manifest_at_all_stops_a_write_through_bits_store(self):
        # No signed manifest readable: through bits-store the binding is likely wrong and
        # the revision markers out of reach too; a write store of another kind only warns
        from unittest import mock
        from bits.build import run as build
        url = "https://bits.example.org:8444/MANIFESTS/common-manifest-x86_64-el9.json"
        bs = "bits-store+https://bits.example.org:8444/store"
        for write, absent, stops in ((bs, True, True), (bs, False, True),     # 404, or e.g. 403
                                     ("b3://bucket", True, False), ("", True, False)):
            with mock.patch("bits.build.trusted_reuse._load_trusted_index", return_value=(None, {})), \
                 mock.patch("bits.build.trusted_reuse._url_not_found", return_value=absent), \
                 mock.patch("bits.build.trusted_reuse._orchestrator_marker", return_value=None), \
                 mock.patch("bits.build.trusted_reuse.warning"):
                args = SimpleNamespace(trustManifest=url, trustGroups=None, write_store=write,
                                       _guessedTrustManifests={url})
                if stops:
                    with self.assertRaises(SystemExit):
                        build.trusted_reuse_index(args, self.tmp)
                else:
                    self.assertEqual(build.trusted_reuse_index(args, self.tmp), {})
        found = lambda src: (("kid", {("a", "h"): "sha"}) if src == url else (None, {}))
        with mock.patch("bits.build.trusted_reuse._load_trusted_index", side_effect=lambda src, *a: found(src)), \
             mock.patch("bits.build.trusted_reuse._url_not_found", return_value=True), \
             mock.patch("bits.build.trusted_reuse.warning"):
            shared = url.replace("x86_64-el9", "shared")          # one found: no stop
            args = SimpleNamespace(trustManifest=url + "," + shared, trustGroups=None,
                                   write_store="bits-store+https://bits.example.org:8444/store",
                                   _guessedTrustManifests={url, shared})
            self.assertEqual(build.trusted_reuse_index(args, self.tmp), {("a", "h"): "sha"})

    def test_a_new_architecture_of_an_orchestrated_store_goes_on(self):
        # None of its manifests exists, and the store's /MANIFESTS holds the orchestrator's
        # marker: the binding is right, nothing is certified for it yet. A manifest there
        # that does not verify, or a store without the marker, still stops.
        from unittest import mock
        from bits.build import run as build
        url = "https://bits.example.org:8444/MANIFESTS/common-manifest-x86_64-ubuntu2404.json"
        bs = "bits-store+https://bits.example.org:8444/store"
        marked = {"issuer": "bits-orchestrator/site", "since": "2026-10-19"}
        for absent, marker, stops in ((True, marked, False), (False, marked, True), (True, None, True)):
            with mock.patch("bits.build.trusted_reuse._load_trusted_index", return_value=(None, {})), \
                 mock.patch("bits.build.trusted_reuse._url_not_found", return_value=absent), \
                 mock.patch("bits.build.trusted_reuse._orchestrator_marker", return_value=marker), \
                 mock.patch("bits.build.trusted_reuse.warning") as warned:
                args = SimpleNamespace(trustManifest=url, trustGroups=None, write_store=bs,
                                       _guessedTrustManifests={url})
                if stops:
                    with self.assertRaises(SystemExit):
                        build.trusted_reuse_index(args, self.tmp)
                else:
                    self.assertEqual(build.trusted_reuse_index(args, self.tmp), {})
                    said = " ".join(str(c.args) for c in warned.call_args_list)
                    self.assertIn("bits-orchestrator/site, since 2026-10-19", said)
        # its own manifest absent, the shared one there but not verifying: still stops
        shared = url.replace("x86_64-ubuntu2404", "shared")
        with mock.patch("bits.build.trusted_reuse._load_trusted_index", return_value=(None, {})), \
             mock.patch("bits.build.trusted_reuse._url_not_found", side_effect=lambda u: u == url), \
             mock.patch("bits.build.trusted_reuse._orchestrator_marker", return_value=marked), \
             mock.patch("bits.build.trusted_reuse.warning"):
            args = SimpleNamespace(trustManifest=url + "," + shared, trustGroups=None,
                                   write_store=bs, _guessedTrustManifests={url, shared})
            with self.assertRaises(SystemExit):
                build.trusted_reuse_index(args, self.tmp)

    def test_the_orchestrator_marker_is_read_through_the_store(self):
        from unittest import mock
        from bits.trust import orchestrated
        with mock.patch("bits.trust.orchestrated.for_store", return_value={"issuer": "o"}) as fs:
            self.assertEqual(build_trust._orchestrator_marker("bits-store+https://s/store::rw", self.tmp),
                             {"issuer": "o"})
            fs.assert_called_once_with("bits-store+https://s/store::rw", self.tmp)
        with mock.patch("bits.trust.orchestrated.for_store", return_value=None):
            self.assertIsNone(build_trust._orchestrator_marker("bits-store+https://s/store", self.tmp))
        with mock.patch("bits.trust.orchestrated.for_store", side_effect=orchestrated.Unknown("x")):
            self.assertIsNone(build_trust._orchestrator_marker("bits-store+https://s/store", self.tmp))

    def test_guessed_absent_manifest_is_not_warned(self):
        # A manifest name guessed by derive_trust_manifest_srcs that does not exist
        # (e.g. no -shared manifest in the store) is skipped quietly; an absent
        # manifest the user named still warns.
        from unittest import mock
        from bits.build import run as build
        url = "https://s3.cern.ch/swift/v1/b/MANIFESTS/common-manifest-shared.json"
        arch_url = url.replace("-shared", "-x86_64-el9")
        found = lambda src: (("kid", {("a", "h"): "sha"}) if src == arch_url else (None, {}))
        with mock.patch("bits.build.trusted_reuse._load_trusted_index",
                        side_effect=lambda src, *a: found(src)), \
             mock.patch("bits.build.trusted_reuse._url_not_found", return_value=True), \
             mock.patch("bits.build.trusted_reuse.warning") as warn:
            args = SimpleNamespace(trustManifest=arch_url + "," + url, trustGroups=None,
                                   _guessedTrustManifests={arch_url, url})
            self.assertEqual(build.trusted_reuse_index(args, self.tmp), {("a", "h"): "sha"})
            warn.assert_not_called()
            # All guessed manifests absent: one clear warning.
            args = SimpleNamespace(trustManifest=url, trustGroups=None,
                                   _guessedTrustManifests={url})
            build.trusted_reuse_index(args, self.tmp)
            self.assertIn("no signed manifest found", warn.call_args[0][0])
            warn.reset_mock()
            # Named by the user (not guessed): still warns per manifest.
            args = SimpleNamespace(trustManifest=url, trustGroups=None)
            build.trusted_reuse_index(args, self.tmp)
            self.assertIn("could not verify", warn.call_args[0][0])
        with mock.patch("bits.build.trusted_reuse._load_trusted_index", return_value=(None, {})), \
             mock.patch("bits.build.trusted_reuse._url_not_found", return_value=False), \
             mock.patch("bits.build.trusted_reuse.warning") as warn:
            # Guessed but not a 404 (timeout, 403, bad signature): still warns.
            args = SimpleNamespace(trustManifest=url, trustGroups=None,
                                   _guessedTrustManifests={url})
            build.trusted_reuse_index(args, self.tmp)
            self.assertIn("could not verify", warn.call_args[0][0])

    def test_build_trusted_reuse_index_missing_local_file_degrades(self):
        from bits.build import run as build
        args = SimpleNamespace(
            trustManifest=os.path.join(self.tmp, "does-not-exist.json"),
            trustGroups=None, requireSignedReuse=True)
        idx = build.trusted_reuse_index(args, self.tmp)
        self.assertEqual(idx, {})

    def test_certify_by_arch_partitions_and_signs_each(self):
        # Two build arches + a shared (noarch) package -> three signed files,
        # partitioned by effective_architecture; 'shared' is just another arch.
        pkgs = [_pkg("A", "h1", "sha256:aa", arch="slc7_x86-64"),
                _pkg("B", "h2", "sha256:bb", arch="osx_arm64"),
                _pkg("Data", "h3", "sha256:cc", arch="shared")]
        store = {("slc7_x86-64", "h1"): "sha256:aa",
                 ("osx_arm64", "h2"): "sha256:bb",
                 ("shared", "h3"): "sha256:cc"}
        out = os.path.join(self.tmp, "out", "common-manifest.json")
        outputs = certify.certify_by_arch(
            [_manifest("b1", pkgs)], self.key_pem, out,
            probe=lambda a, h, t=None: store.get((a, h)))
        got = {arch: (op, sp) for op, sp, arch in outputs}
        self.assertEqual(set(got), {"slc7_x86-64", "osx_arm64", "shared"})
        # Each file is named <stem>-<arch>.json, independently verifiable, and
        # contains only its own arch's entries.
        expect = {"slc7_x86-64": {"h1": "sha256:aa"},
                  "osx_arm64": {"h2": "sha256:bb"},
                  "shared": {"h3": "sha256:cc"}}
        for arch, (op, sp) in got.items():
            self.assertEqual(op, os.path.join(self.tmp, "out",
                                              "common-manifest-%s.json" % arch))
            self.assertTrue(os.path.isfile(op) and os.path.isfile(sp))
            kid, index = trust.trusted_index(op)
            self.assertIsNotNone(kid)
            self.assertEqual(index, expect[arch])
        # No monolithic common-manifest.json is written.
        self.assertFalse(os.path.isfile(out))

    def test_bom_architecture_single_mixed_and_empty(self):
        # A BOM is per-platform: one arch per file ('shared' counts as an arch).
        self.assertEqual(
            certify.bom_architecture(_manifest("b1", [
                _pkg("A", "h1", "sha256:aa", arch="x86_64-el9"),
                _pkg("B", "h2", "sha256:bb", arch="x86_64-el9")])),
            "x86_64-el9")
        # No certifiable entry (nothing with hash+sha) -> None, not an error.
        self.assertIsNone(certify.bom_architecture(_manifest("b2", [])))
        # Mixing architectures violates the invariant.
        with self.assertRaises(certify.CertifyError):
            certify.bom_architecture(_manifest("b3", [
                _pkg("A", "h1", "sha256:aa", arch="x86_64-el9"),
                _pkg("B", "h2", "sha256:bb", arch="x86_64-el10")]))

    def test_certify_scoped_to_platform(self):
        # only_archs limits merge, store validation and signing to the named
        # platforms: the other platform's BOM is never merged, its store objects
        # never probed, and no file is written for it — so a broken (or merely
        # unchanged) platform cannot block, slow down, or be touched by this run.
        el9 = _manifest("b-el9", [_pkg("A", "h1", "sha256:aa", arch="x86_64-el9")])
        el10 = _manifest("b-el10", [_pkg("A", "h1", "sha256:BAD-WOULD-FAIL",
                                         arch="x86_64-el10")])
        probed = []
        def probe(a, h, t=None):
            probed.append(a)
            return {("x86_64-el9", "h1"): "sha256:aa"}.get((a, h))
        out = os.path.join(self.tmp, "out", "common-manifest.json")
        outputs = certify.certify_by_arch([el9, el10], self.key_pem, out,
                                          probe=probe,
                                          only_archs=["x86_64-el9"])
        self.assertEqual([arch for _o, _s, arch in outputs], ["x86_64-el9"])
        self.assertEqual(set(probed), {"x86_64-el9"})
        self.assertFalse(os.path.isfile(os.path.join(
            self.tmp, "out", "common-manifest-x86_64-el10.json")))

    def test_certify_scoped_deleted_platform_emits_empty_revocation(self):
        # A scoped platform whose BOMs are all gone still gets an EMPTY signed
        # manifest: deleting a platform's BOMs from the manifests repo revokes
        # its entries for consumers.
        out = os.path.join(self.tmp, "out", "common-manifest.json")
        outputs = certify.certify_by_arch([], self.key_pem, out,
                                          probe=lambda a, h, t=None: None,
                                          only_archs=["x86_64-el9"])
        (op, sp, arch), = outputs
        self.assertEqual(arch, "x86_64-el9")
        kid, index = trust.trusted_index(op)
        self.assertIsNotNone(kid)                  # well-formed and signed
        self.assertEqual(index, {})                # ...but trusts nothing

    def test_consumer_merges_arch_and_shared(self):
        # A build node fetches its own arch file + shared and merges the indexes.
        from bits.build import run as build
        pkgs = [_pkg("A", "h1", "sha256:aa", arch="slc7_x86-64"),
                _pkg("B", "h2", "sha256:bb", arch="osx_arm64"),
                _pkg("Data", "h3", "sha256:cc", arch="shared")]
        store = {("slc7_x86-64", "h1"): "sha256:aa",
                 ("osx_arm64", "h2"): "sha256:bb",
                 ("shared", "h3"): "sha256:cc"}
        out = os.path.join(self.tmp, "out", "common-manifest.json")
        certify.certify_by_arch([_manifest("b1", pkgs)], self.key_pem, out,
                                probe=lambda a, h, t=None: store.get((a, h)))
        base = os.path.join(self.tmp, "out", "common-manifest")
        args = SimpleNamespace(
            trustManifest="%s-slc7_x86-64.json,%s-shared.json" % (base, base),
            trustGroups=None, requireSignedReuse=True)
        idx = build.trusted_reuse_index(args, self.tmp)
        # own arch + shared, but NOT the other arch (osx h2).
        self.assertEqual(idx, {("slc7_x86-64", "h1"): "sha256:aa", ("shared", "h3"): "sha256:cc"})

    def test_freshness_fields_and_expiry_enforced(self):
        import datetime
        out = os.path.join(self.tmp, "out", "common.json")
        certify.certify([_manifest("b1", [_pkg("A", "h1", "sha256:aa")])],
                        self.key_pem, out, probe=lambda a, h, t=None: "sha256:aa",
                        valid_days=30, source_commit="cafe1234")
        doc = json.loads(Path(out).read_text())
        self.assertEqual(doc["source_commit"], "cafe1234")
        self.assertIn("expires", doc)
        # Fresh now -> trusted.
        kid, index = trust.trusted_index(out)
        self.assertIsNotNone(kid)
        self.assertEqual(set(index), {"h1"})
        # A moment past expiry -> fail closed, even though the signature is valid.
        future = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=31)
        kid2, index2 = trust.trusted_index(out, now=future)
        self.assertIsNone(kid2)
        self.assertEqual(index2, {})

    def test_no_expiry_by_default_never_expires(self):
        out = os.path.join(self.tmp, "out", "common.json")
        certify.certify([_manifest("b1", [_pkg("A", "h1", "sha256:aa")])],
                        self.key_pem, out, probe=lambda a, h, t=None: "sha256:aa")
        self.assertNotIn("expires", json.loads(Path(out).read_text()))
        import datetime
        far = datetime.datetime(2999, 1, 1, tzinfo=datetime.timezone.utc)
        kid, index = trust.trusted_index(out, now=far)   # still trusted
        self.assertIsNotNone(kid)

    def test_certify_group_stamps_untagged_entries(self):
        out = os.path.join(self.tmp, "out", "common.json")
        certify.certify([_manifest("b1", [_pkg("A", "h1", "sha256:aa")])],
                        self.key_pem, out, probe=lambda a, h, t=None: "sha256:aa",
                        default_group="lcg")
        entry = json.loads(Path(out).read_text())["packages"][0]
        self.assertEqual(entry["group"], "lcg")
        # Consumer in a different group won't trust it (not base).
        _, ship_idx = trust.trusted_index(out, accept_groups=["ship"])
        self.assertEqual(ship_idx, {})

    def test_doSign_needs_the_boms(self):
        # WORKDIR/MANIFESTS holds build manifests and fetched signed manifests, never
        # BOMs: signing it re-signed those. NEGATIVE CONTROL: restore the default.
        man_root = os.path.join(self.tmp, "sw", "MANIFESTS", "trust")
        os.makedirs(man_root)
        with open(os.path.join(man_root, "common-manifest-slc7_x86-64.json"), "w") as fh:
            json.dump(_manifest("b1", [_pkg("A", "h1", "sha256:aa")]), fh)
        out = os.path.join(self.tmp, "out", "common.json")

        class _Parser:
            def error(self, msg):
                raise SystemExit(msg)

        args = SimpleNamespace(manifests=[], out=out, key=self.key_pem,
                               certifyStore="", noStoreCheck=True,
                               workDir=os.path.join(self.tmp, "sw"),
                               architecture="slc7_x86-64")
        with self.assertRaisesRegex(SystemExit, "needs the BOMs"):
            sign_cmd.bits_sign(args, _Parser())
        self.assertFalse(os.path.exists(os.path.dirname(out)))


class TestIsExpired(unittest.TestCase):
    """trust.is_expired: backward-compatible, fail-closed on garbage."""

    def _now(self, y):
        import datetime
        return datetime.datetime(y, 6, 1, tzinfo=datetime.timezone.utc)

    def test_absent_expires_never_expires(self):
        self.assertFalse(trust.is_expired({}, now=self._now(2999)))
        self.assertFalse(trust.is_expired({"packages": []}, now=self._now(2999)))

    def test_future_expiry_not_expired(self):
        self.assertFalse(trust.is_expired({"expires": "2100-01-01T00:00:00Z"},
                                          now=self._now(2026)))

    def test_past_expiry_expired(self):
        self.assertTrue(trust.is_expired({"expires": "2020-01-01T00:00:00Z"},
                                         now=self._now(2026)))

    def test_unparseable_expiry_is_fail_closed(self):
        self.assertTrue(trust.is_expired({"expires": "not-a-date"}))


class TestCertifyApprovalGate(unittest.TestCase):
    """bits_sign --require-approval refuses to sign without group-admin approval."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.admins = os.path.join(self.tmp, "ADMINS")
        with open(self.admins, "w") as fh:
            fh.write("@alice\n")
        self.out = os.path.join(self.tmp, "common.json")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _args(self):
        return SimpleNamespace(
            manifests=[_manifest("b1", [_pkg("A", "h1", "sha256:aa")])],
            out=self.out, key="unused.pem", certifyStore="", noStoreCheck=True,
            workDir=self.tmp, architecture="slc7_x86-64", group=None,
            requireApproval=True, admins=self.admins)

    class _Parser:
        class _Err(Exception):
            pass

        def error(self, msg):
            raise self._Err(msg)

    def test_refuses_without_admin_approval(self):
        from bits.trust import forge
        with patch.object(forge, "forge_from_env",
                          return_value=forge.StaticForge(["eve"], "proj MR !1")):
            with self.assertRaises(self._Parser._Err):
                sign_cmd.bits_sign(self._args(), self._Parser())
        self.assertFalse(os.path.exists(self.out))   # never signed

    def test_refuses_when_no_forge_context(self):
        from bits.trust import forge
        with patch.object(forge, "forge_from_env", return_value=None):
            with self.assertRaises(self._Parser._Err):
                sign_cmd.bits_sign(self._args(), self._Parser())

    def test_proceeds_past_gate_when_admin_approved(self):
        # Approval passes; certify then fails on the (bogus) key — proving the
        # gate was cleared and signing was attempted.
        from bits.trust import forge
        with patch.object(forge, "forge_from_env",
                          return_value=forge.StaticForge(["alice"], "proj MR !1")):
            with self.assertRaises(Exception) as ctx:
                sign_cmd.bits_sign(self._args(), self._Parser())
        self.assertNotIsInstance(ctx.exception, self._Parser._Err)  # not the gate

    def test_negative_valid_days_rejected_before_signing(self):
        args = SimpleNamespace(
            manifests=[_manifest("b1", [_pkg("A", "h1", "sha256:aa")])],
            out=self.out, key="unused.pem", certifyStore="", noStoreCheck=True,
            workDir=self.tmp, architecture="slc7_x86-64", group=None,
            requireApproval=False, admins=None, validDays=-1, sourceCommit=None)
        with self.assertRaises(self._Parser._Err):
            sign_cmd.bits_sign(args, self._Parser())
        self.assertFalse(os.path.exists(self.out))


class TestGroupFromPath(unittest.TestCase):
    """certify infers a per-entry group from the manifests/<group>/ directory."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, group, name, manifest):
        d = os.path.join(self.tmp, "manifests", group)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name), "w") as fh:
            json.dump(manifest, fh)

    def test_group_inferred_and_applied(self):
        self._write("lcg", "b.json", _manifest("b-lcg", [_pkg("L", "hl", "sha256:l")]))
        self._write("common", "b.json", _manifest("b-c", [_pkg("C", "hc", "sha256:c")]))
        mans = certify.load_build_manifests(os.path.join(self.tmp, "manifests"))
        self.assertEqual({m.get("_source_group") for m in mans}, {"lcg", "common"})
        common = certify.merge_common_manifest(mans)
        tags = {p["hash"]: p.get("group") for p in common["packages"]}
        self.assertEqual(tags, {"hl": "lcg", "hc": "common"})

    def test_an_entry_naming_another_group_is_refused(self):
        # It would choose its approvers: under manifests/lhcb/, "common" needs none of lhcb's.
        self._write("lcg", "b.json",
                    _manifest("b", [_pkg("X", "hx", "sha256:x", group="special")]))
        with self.assertRaisesRegex(certify.CertifyError, "names group special"):
            certify.merge_common_manifest(
                certify.load_build_manifests(os.path.join(self.tmp, "manifests")))
        with self.assertRaisesRegex(certify.CertifyError, "names group special"):
            certify.merge_common_manifest(
                [_manifest("b", [_pkg("X", "hx", "sha256:x", group="special")])], "lcg")
        same = certify.merge_common_manifest(
            [_manifest("b", [_pkg("X", "hx", "sha256:x", group="lcg")])], "lcg")
        self.assertEqual(same["packages"][0]["group"], "lcg")

    def test_the_group_of_a_deeper_file_is_its_directory_under_manifests(self):
        d = os.path.join(self.tmp, "manifests", "lhcb", "sub")
        os.makedirs(d)
        with open(os.path.join(d, "b.json"), "w") as fh:
            json.dump(_manifest("b", [_pkg("X", "hx", "sha256:x", group="common")]), fh)
        with self.assertRaisesRegex(certify.CertifyError, "names group common"):
            certify.merge_common_manifest(
                certify.load_build_manifests(os.path.join(self.tmp, "manifests")))

    def test_the_group_is_found_below_the_source_only(self):
        for rel, source, want in ((("manifests", "lhcb", "manifests", "common", "x.json"), "manifests", "lhcb"),
                                  (("manifests", "lhcb", "x.json"), "", "lhcb"),
                                  (("manifests", "x.json"), "manifests", None),
                                  (("manifests", "sw", "MANIFESTS", "x.json"), "manifests/sw/MANIFESTS", None),
                                  (("manifests", "lhcb", "y.json"), "manifests/lhcb", "lhcb")):
            os.makedirs(os.path.join(self.tmp, *rel[:-1]), exist_ok=True)
            with self.subTest(rel=rel, source=source):
                self.assertEqual(certify._directory_group(os.path.join(self.tmp, source),
                                                          os.path.join(self.tmp, *rel)), want)
        lone = os.path.join(self.tmp, "manifests", "lcg", "f.json")
        self.assertEqual(certify._directory_group(lone, lone), "lcg")   # a single file
        for f in (("lcg", "sub", "f.json"), ("lhcb", "manifests", "common", "f.json")):
            f = os.path.join(self.tmp, "manifests", *f)
            self.assertIsNone(certify._directory_group(f, f))

    def test_changed_groups_needs_every_manifest_in_a_group(self):
        flat = os.path.join(self.tmp, "flat.json")
        with open(flat, "w") as fh:
            json.dump(_manifest("b-flat", [_pkg("X", "hx", "sha256:x", group="common")]), fh)

        class Parser:
            def error(self, msg):
                raise SystemExit(msg)
        args = SimpleNamespace(requireApproval=True, manifests=[flat], changedGroups="lhcb", group=None)
        with patch.object(sign_cmd, "_make_approval_check", return_value=lambda c: []), \
             self.assertRaisesRegex(SystemExit, "needs each manifest under manifests/<group>/.*b-flat"):
            sign_cmd.bits_sign(args, Parser())

    def test_a_file_does_not_name_its_own_directory(self):
        self._write("lcg", "b.json", dict(_manifest("b", [_pkg("X", "hx", "sha256:x")]),
                                          _source_group="common"))
        common = certify.merge_common_manifest(
            certify.load_build_manifests(os.path.join(self.tmp, "manifests")))
        self.assertEqual(common["packages"][0]["group"], "lcg")


class TestDigestFile(unittest.TestCase):
    """bits sign --digest-cache: a store object is hashed once (by key, ETag and size)."""

    def test_only_new_objects_are_hashed_across_runs(self):
        import io
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        key = "TARS/el9/store/h1/h1abc/p-1-1.el9.tar.gz"
        objects, gets = {key: b"bytes"}, []

        class S3:
            def head_object(self, Bucket, Key):
                return {"ETag": '"e-%d"' % len(objects[Key]), "ContentLength": len(objects[Key])}

            def get_object(self, Bucket, Key):
                gets.append(Key)
                return {"Body": io.BytesIO(objects[Key])}
        for run, want in ((1, 1), (2, 1)):                   # a second run: from the file
            cache = certify.DigestFile(os.path.join(tmp, "digests.json"))
            got = certify.s3_probe(S3(), "b", "el9", cache=cache)("el9", "h1abc", "p-1-1.el9.tar.gz")
            cache.save()
            self.assertEqual((run, len(gets)), (run, want))
        objects[key] = b"other bytes"                        # changed: hashed again
        cache = certify.DigestFile(os.path.join(tmp, "digests.json"))
        self.assertNotEqual(certify.s3_probe(S3(), "b", "el9", cache=cache)(
            "el9", "h1abc", "p-1-1.el9.tar.gz"), got)
        self.assertEqual(len(gets), 2)
        with open(cache.path, "w") as fh:                    # an unreadable file: hashed
            fh.write("{")
        self.assertEqual(certify.DigestFile(cache.path).entries, {})
        cache.put("k", '"e"', 5, "sha256:aa")
        self.assertEqual(cache.get("k", '"e"', 5), "sha256:aa")
        self.assertIsNone(cache.get("k", '"f"', 5))           # another ETag
        self.assertIsNone(cache.get("k", '"e"', 6))           # another size

    def test_off_unless_asked(self):
        seen = {}
        args = SimpleNamespace(manifests=["/nonexistent.json"], certifyStore="b3://b", workDir="sw",
                               architecture="el9", key="k.pem", out="x")
        with patch.object(sign_cmd, "_refuse_orchestrated"), \
             patch.object(sign_cmd, "make_s3_probe", side_effect=lambda *a, cache=None:
                          seen.setdefault("cache", cache)), \
             patch.object(sign_cmd, "certify_by_arch", return_value=[]):
            sign_cmd.bits_sign(args, None)
        self.assertIsNone(seen["cache"])

    def test_asked_it_is_used_and_saved_when_the_run_fails(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "digests.json")
        args = SimpleNamespace(manifests=["/nonexistent.json"], certifyStore="b3://b", workDir="sw",
                               architecture="el9", key="k.pem", out="x", digestCache=path)

        def fail(*a, **k):
            k["probe"].cache.put("key", '"e"', 1, "sha256:aa")
            raise certify.CertifyError("store validation failed")

        class Parser:
            def error(self, msg):
                raise SystemExit(msg)
        with patch.object(sign_cmd, "_refuse_orchestrated"), \
             patch.object(sign_cmd, "make_s3_probe",
                          side_effect=lambda *a, cache=None: SimpleNamespace(cache=cache)), \
             patch.object(sign_cmd, "certify_by_arch", side_effect=fail), \
             self.assertRaises(SystemExit):
            sign_cmd.bits_sign(args, Parser())
        self.assertEqual(certify.DigestFile(path).get("key", '"e"', 1), "sha256:aa")


class TestProbeBinding(unittest.TestCase):
    """validate_against_store must ask the probe for the manifest's named tarball."""

    def test_probe_receives_tarball_name(self):
        seen = []

        def probe(a, h, t=None):
            seen.append(t)
            return "sha256:aa"

        common = certify.merge_common_manifest(
            [_manifest("b1", [_pkg("A", "h1", "sha256:aa")])])
        self.assertEqual(certify.validate_against_store(common, probe), ([], []))
        self.assertEqual(seen, ["A.tar.gz"])



class TestProbesConcurrently(unittest.TestCase):
    """The store checks run at once, the results in the manifest's order."""

    def test_concurrent_and_in_order(self):
        # NEGATIVE CONTROL: ignore probe.jobs and the second peak is 1.
        import threading
        import time as _t
        lock, live, peak = threading.Lock(), [0], [0]

        def probe(arch, h, tarball=None):
            with lock:
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            _t.sleep(0.05)
            with lock:
                live[0] -= 1
            return None if h == "h3" else "sha256:" + h
        common = {"packages": [_pkg("P%d" % i, "h%d" % i, "sha256:h%d" % i) for i in range(10)]}
        common["packages"][5]["tarball_sha256"] = "sha256:other"
        fatal, missing = certify.validate_against_store(common, probe)
        self.assertEqual(peak[0], 1)                  # a probe that says nothing: one by one
        probe.jobs = 8
        fatal, missing = certify.validate_against_store(common, certify._cached_probe(probe))
        self.assertGreater(peak[0], 1)
        self.assertEqual([p["hash"] for p in missing], ["h3"])
        self.assertEqual(len(fatal), 1)
        self.assertIn("h5", fatal[0])

    def test_a_store_error_is_raised(self):
        def probe(arch, h, tarball=None):
            if h == "h2":
                raise certify.CertifyError("store check failed")
            return "sha256:" + h
        common = {"packages": [_pkg("P%d" % i, "h%d" % i, "sha256:h%d" % i) for i in range(4)]}
        with self.assertRaises(certify.CertifyError):
            certify.validate_against_store(common, probe)

class TestKeyPolicySemantics(unittest.TestCase):
    """trust.key_authorized: listed keys restricted, unlisted governed by default."""

    def test_no_policy_is_unrestricted(self):
        self.assertTrue(trust.key_authorized("anykey", "ship", None))

    def test_listed_key_restricted_star_is_all(self):
        p = {"k1": {"lcg"}, "k2": {"*"}}
        self.assertTrue(trust.key_authorized("k1", "lcg", p))
        self.assertFalse(trust.key_authorized("k1", "ship", p))
        self.assertTrue(trust.key_authorized("k2", "ship", p))

    def test_unlisted_key_unrestricted_without_default(self):
        self.assertTrue(trust.key_authorized("unknown", "ship", {"k1": {"lcg"}}))

    def test_default_empty_makes_strict(self):
        p = {"k1": {"lcg"}, "default": set()}
        self.assertFalse(trust.key_authorized("unknown", "ship", p))
        self.assertTrue(trust.key_authorized("k1", "lcg", p))

    def test_empty_list_for_key_denies_all(self):
        self.assertFalse(trust.key_authorized("k1", "lcg", {"k1": set()}))


class TestKeyGroupBinding(unittest.TestCase):
    """A signing key certifies only the groups its key-policy authorises."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        priv = Ed25519PrivateKey.generate()
        self.key_pem = os.path.join(self.tmp, "signing.pem")
        with open(self.key_pem, "wb") as fh:
            fh.write(priv.private_bytes(serialization.Encoding.PEM,
                                        serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()))
        self.kid = trust.key_id(priv.public_key())
        self.trust_dir = os.path.join(self.tmp, "keys")
        os.makedirs(self.trust_dir)
        with open(os.path.join(self.trust_dir, "pub.pem"), "wb") as fh:
            fh.write(priv.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo))
        self._policy_path = os.path.join(self.trust_dir, "key-policy.json")
        self._set_policy(["lcg"])                     # authorised for lcg only
        self._old = os.environ.get("BITS_TRUST_KEYS")
        os.environ["BITS_TRUST_KEYS"] = self.trust_dir

    def _set_policy(self, groups):
        with open(self._policy_path, "w") as fh:
            json.dump({self.kid: groups}, fh)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("BITS_TRUST_KEYS", None)
        else:
            os.environ["BITS_TRUST_KEYS"] = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _sign_raw(self, entries):
        """Sign a hand-built common manifest, bypassing certify's producer check."""
        out = os.path.join(self.tmp, "common.json")
        with open(out, "w") as fh:
            json.dump({"schema_version": 1, "kind": "common-manifest",
                       "packages": entries}, fh)
        trust.sign_manifest(out, self.key_pem)
        return out

    def test_a_failed_signing_leaves_the_old_signature(self):
        out = self._sign_raw([])
        before = Path(out + ".sig").read_text()
        with patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                trust.sign_manifest(out, self.key_pem)
        self.assertEqual(Path(out + ".sig").read_text(), before)

    def test_producer_refuses_unauthorised_group(self):
        out = os.path.join(self.tmp, "o.json")
        with self.assertRaises(certify.CertifyError):
            certify.certify([_manifest("b", [_pkg("A", "h1", "sha256:aa", group="ship")])],
                            self.key_pem, out, probe=lambda a, h, t=None: "sha256:aa")

    def test_producer_allows_authorised_group(self):
        out = os.path.join(self.tmp, "o.json")
        certify.certify([_manifest("b", [_pkg("A", "h1", "sha256:aa", group="lcg")])],
                        self.key_pem, out, probe=lambda a, h, t=None: "sha256:aa")
        _, index = trust.trusted_index(out)
        self.assertEqual(set(index), {"h1"})

    def test_consumer_drops_entries_key_not_authorised_for(self):
        out = self._sign_raw([
            {"hash": "h1", "tarball_sha256": "sha256:aa", "group": "lcg"},
            {"hash": "h2", "tarball_sha256": "sha256:bb", "group": "ship"},
            {"hash": "h3", "tarball_sha256": "sha256:cc"},          # untagged -> common
        ])
        _, index = trust.trusted_index(out)   # even with no group filter
        self.assertEqual(set(index), {"h1"})  # ship + common dropped by key policy

    def test_overall_star_key_certifies_any_group(self):
        self._set_policy(["*"])
        out = self._sign_raw([
            {"hash": "h1", "tarball_sha256": "sha256:aa", "group": "lcg"},
            {"hash": "h2", "tarball_sha256": "sha256:bb", "group": "ship"},
        ])
        _, index = trust.trusted_index(out)
        self.assertEqual(set(index), {"h1", "h2"})


if __name__ == "__main__":
    unittest.main()
