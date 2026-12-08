# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Security review M4: the shipped key-policy.json is fail-closed — a signing key
not explicitly enrolled is denied every group (via the reserved "default": []
entry), while the enrolled bits-admin key ("*") stays authorised."""

import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bits.trust import signatures as trust
from bits.errors import Refused

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_KEYS_DIR = os.path.join(_ROOT, "src", "bits", "etc", "keys")
_ADMIN_KID = "265bf1902ea0d4d9"


class UnreadablePolicyTest(unittest.TestCase):
    """A policy file that is there but cannot be read is refused: taking it for
    "no policy" would let every trusted key certify every group."""

    def _dir(self, text):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "key-policy.json"), "w") as fh:
            fh.write(text)
        return d

    def test_truncated_file_is_refused(self):
        d = self._dir('{"abc": ["lcg"]')
        with self.assertRaises(Refused) as raised:
            trust.load_key_policy(dirs=[d])
        self.assertIn(os.path.join(d, "key-policy.json"), raised.exception.message)

    def test_file_that_is_not_an_object_is_refused(self):
        with self.assertRaises(Refused):
            trust.load_key_policy(dirs=[self._dir('["abc"]')])

    def test_file_that_cannot_be_opened_is_refused(self):
        d = self._dir('{"abc": ["lcg"]}')
        with mock.patch("builtins.open", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(Refused):
                trust.load_key_policy(dirs=[d])

    def test_groups_that_are_not_a_list_are_refused(self):
        with self.assertRaises(Refused):
            trust.load_key_policy(dirs=[self._dir('{"abc": "lcg", "default": []}')])

    def test_dangling_link_is_refused(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        os.symlink(os.path.join(d, "key-policy.json"), os.path.join(d, "loop"))
        os.symlink("loop/x", os.path.join(d, "key-policy.json"))
        with self.assertRaises(Refused):
            trust.load_key_policy(dirs=[d])

    def test_refusal_reaches_the_caller_of_a_verified_manifest(self):
        # The real path: a manifest that verifies, then the policy is read.
        d = self._dir("{")
        path = os.path.join(d, "common.json")
        with open(path, "w") as fh:
            json.dump({"expires": "2999-01-01T00:00:00Z", "packages": []}, fh)
        with open(path + ".sig", "w") as fh:
            json.dump({}, fh)
        with mock.patch.object(trust, "verify_bytes", return_value="kid"), \
             mock.patch.object(trust, "check_sequence", return_value=None):
            with self.assertRaises(Refused):
                trust.trusted_records(path, dirs=[d])

    def test_damaged_file_is_refused_beside_a_good_one(self):
        good = self._dir('{"abc": ["lcg"], "default": []}')
        with self.assertRaises(Refused):
            trust.load_key_policy(dirs=[good, self._dir("{")])

    def test_no_file_is_still_no_policy(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.assertIsNone(trust.load_key_policy(dirs=[d]))


class UnusableKeyTest(unittest.TestCase):
    """A file in a trust directory that is not a public key is skipped, and
    named in the debug log so that a failed verification can be explained."""

    def test_a_file_that_is_not_a_key_is_skipped_and_named_at_debug(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        shutil.copy(os.path.join(_KEYS_DIR, "public-key-26.0.pem"), d)
        bad = os.path.join(d, "broken.pem")
        with open(bad, "w") as fh:
            fh.write("not a key\n")
        with self.assertLogs("bits", "DEBUG") as logs:
            keys = trust.load_trusted_keys([d])
        self.assertEqual(list(keys), [_ADMIN_KID])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("%s cannot be used as a public key" % bad, logs.records[0].getMessage())


class MalformedEnvelopeTest(unittest.TestCase):
    """A signature envelope is untrusted input: a key id of the wrong type
    must not end the verification in a traceback."""

    def test_a_key_id_that_is_not_a_string_is_ignored(self):
        priv = Ed25519PrivateKey.generate()
        kid = trust.key_id(priv.public_key())
        trusted = {kid: priv.public_key()}
        envelope = dict(trust.sign_bytes(b"data", priv), key_id=["x"])
        self.assertEqual(trust.verify_bytes(b"data", envelope, trusted), kid)
        self.assertIsNone(trust.verify_bytes(b"other", envelope, trusted))


class KeyPolicyStrictTest(unittest.TestCase):
    def test_key_authorized_logic_with_strict_default(self):
        policy = {_ADMIN_KID: {"*"}, "default": set()}
        # enrolled "*" key: authorised for any group
        self.assertTrue(trust.key_authorized(_ADMIN_KID, "lcg", policy))
        self.assertTrue(trust.key_authorized(_ADMIN_KID, "common", policy))
        # unlisted key: denied every group (fail-closed via default: [])
        self.assertFalse(trust.key_authorized("deadbeefdeadbeef", "lcg", policy))
        self.assertFalse(trust.key_authorized("deadbeefdeadbeef", None, policy))

    def test_no_default_is_permissive(self):
        # Without a "default" entry an unlisted key is unrestricted (the old,
        # backward-compatible behaviour) — this is exactly what "default": []
        # closes, so the two must differ.
        policy = {_ADMIN_KID: {"*"}}
        self.assertTrue(trust.key_authorized("deadbeefdeadbeef", "lcg", policy))

    def test_shipped_policy_is_strict(self):
        policy = trust.load_key_policy(dirs=[_KEYS_DIR])
        self.assertIsNotNone(policy, "keys/key-policy.json must be present")
        self.assertIn("default", policy)
        self.assertEqual(policy["default"], set(), "shipped default must be [] (strict)")
        self.assertIn(_ADMIN_KID, policy)
        # concretely: the admin key is authorised, an unlisted key is denied.
        self.assertTrue(trust.key_authorized(_ADMIN_KID, "lcg", policy))
        self.assertFalse(trust.key_authorized("deadbeefdeadbeef", "lcg", policy))


class KeyPolicyDropDiagnosticTest(unittest.TestCase):
    """A verified signing key that key-policy.json does not authorise for an
    entry's group has its entries dropped — but with a diagnostic warning, not a
    silent no-reuse (mitigates the fail-closed silent-drop failure mode)."""

    def _manifest(self, group):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "common.json")
        with open(path, "w") as fh:
            json.dump({"expires": "2999-01-01T00:00:00Z", "packages": [
                {"group": group, "hash": "h1", "tarball_sha256": "sha256:aa"}]}, fh)
        with open(path + ".sig", "w") as fh:          # verify_bytes is patched
            json.dump({}, fh)
        return path

    def test_policy_denied_drops_and_warns(self):
        path = self._manifest("lcg")
        denying = {"deadbeefdeadbeef": {"lcg"}, "default": set()}  # signer kid not listed
        with mock.patch.object(trust, "verify_bytes", return_value="ffffffffffffffff"), \
             mock.patch.object(trust, "load_key_policy", return_value=denying), \
             mock.patch("bits.log.warning") as w:
            kid, entries = trust._verified_entries(path, None, None, None, None)
        self.assertEqual(entries, [])
        self.assertTrue(w.called, "a policy-denied verified key must be diagnosed")

    def test_authorized_key_no_warning(self):
        path = self._manifest("lcg")
        allowing = {"ffffffffffffffff": {"*"}, "default": set()}
        with mock.patch.object(trust, "verify_bytes", return_value="ffffffffffffffff"), \
             mock.patch.object(trust, "load_key_policy", return_value=allowing), \
             mock.patch("bits.log.warning") as w:
            kid, entries = trust._verified_entries(path, None, None, None, None)
        self.assertEqual(len(entries), 1)
        self.assertFalse(w.called)


class ShippedKeysTest(unittest.TestCase):
    def test_the_shipped_keys_are_the_package_s_not_a_neighbour_s(self):
        # Installed, bits_dir() is site-packages: a keys/ there may be anyone's.
        from bits.paths import PACKAGE_DIR, bits_dir
        dirs = trust.default_trust_dirs()
        self.assertEqual(dirs[0], os.path.join(os.path.realpath(PACKAGE_DIR), "etc", "keys"))
        self.assertNotIn(os.path.abspath(os.path.join(bits_dir(), "keys")), dirs)
        self.assertIn("265bf1902ea0d4d9", trust.load_trusted_keys(dirs[:1]))
        self.assertIsNotNone(trust.load_key_policy(dirs[:1]))
        self.assertIn("512d56da4163ae97", trust.load_restricted_keys(dirs[:1]))

if __name__ == "__main__":
    unittest.main()
