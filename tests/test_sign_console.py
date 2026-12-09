# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the cross-device console signing client (bits.trust.sign_console)."""

from pathlib import Path
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from bits.trust import sign_console
from bits.errors import BitsError, Refused


class TestSignConsole(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.mp = os.path.join(self.dir, "m.json")
        with open(self.mp, "wb") as fh:
            fh.write(b'{"packages":[{"package":"A","group":"lcg"}]}')
        self.digest = hashlib.sha256(Path(self.mp).read_bytes()).hexdigest()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _req(self):
        # The backend no longer returns approve_url; the CLI builds it itself.
        return {"request_id": "r1", "digest": self.digest, "groups": ["lcg"], "code": "K7Q2MX"}

    def test_shows_the_code_and_stops_when_refused(self):
        # Three wrong codes on the page end the request: the terminal stops waiting.
        results = iter([(200, {"status": "pending"}), (200, {"status": "refused"})])
        with patch.object(sign_console, "_post", lambda url, data, ctype="": self._req()), \
             patch.object(sign_console, "_json_call", lambda url, *a, **k: next(results)), \
             patch.object(sign_console.time, "sleep", lambda s: None), \
             patch("sys.stdout", new_callable=io.StringIO) as out:
            with self.assertRaisesRegex(Refused, "approval was refused"):
                sign_console.sign_via_console("http://x", self.mp, timeout=10)
        self.assertIn("Type this code on the approve page:  K7Q2MX", out.getvalue())

    def test_flow_verifies_and_writes_sig(self):
        results = iter([
            {"status": "pending"},
            {"status": "signed", "envelope": {"alg": "ed25519", "key_id": "k", "sig": "s"},
             "signed_by": "alice", "groups": ["lcg"]}])
        with patch.object(sign_console, "_post", lambda url, data, ctype="": self._req()), \
             patch.object(sign_console, "_json_call", lambda url, *a, **k: (200, next(results))), \
             patch.object(sign_console.trust, "load_trusted_keys", lambda: {}), \
             patch.object(sign_console.trust, "verify_bytes", lambda b, e, t: "kid1234"), \
             patch.object(sign_console.time, "sleep", lambda s: None):
            out = sign_console.sign_via_console("http://x", self.mp, timeout=10)
        self.assertEqual(json.loads(Path(out).read_text())["key_id"], "k")

    def test_a_failed_write_leaves_the_old_signature(self):
        Path(self.mp + ".sig").write_text("old")
        signed = {"status": "signed", "envelope": {"alg": "ed25519", "key_id": "k", "sig": "s"},
                  "signed_by": "alice", "groups": ["lcg"]}
        with patch.object(sign_console, "_post", lambda url, data, ctype="": self._req()), \
             patch.object(sign_console, "_json_call", lambda url, *a, **k: (200, signed)), \
             patch.object(sign_console.trust, "load_trusted_keys", lambda: {}), \
             patch.object(sign_console.trust, "verify_bytes", lambda b, e, t: "kid1234"), \
             patch("os.replace", side_effect=OSError("disk full")), \
             patch("sys.stdout", new_callable=io.StringIO):
            with self.assertRaises(OSError):
                sign_console.sign_via_console("http://x", self.mp, timeout=10)
        self.assertEqual(Path(self.mp + ".sig").read_text(), "old")

    def test_a_transient_error_keeps_waiting_another_stops(self):
        signed = {"status": "signed", "envelope": {"alg": "ed25519", "key_id": "k", "sig": "s"},
                  "signed_by": "alice"}
        for answers, ok in (([(502, {}), (0, {}), (200, {"status": "pending"}), (200, signed)], True),
                            ([(403, {"detail": "no"})], False)):
            results = iter(answers)
            with patch.object(sign_console, "_post", lambda url, data, ctype="": self._req()), \
                 patch.object(sign_console, "_json_call", lambda url, *a, **k: next(results)), \
                 patch.object(sign_console.trust, "load_trusted_keys", lambda: {}), \
                 patch.object(sign_console.trust, "verify_bytes", lambda b, e, t: "kid"), \
                 patch.object(sign_console.time, "sleep", lambda s: None):
                if ok:
                    self.assertTrue(sign_console.sign_via_console("http://x", self.mp, timeout=10))
                else:
                    with self.assertRaisesRegex(BitsError, "HTTP 403"):
                        sign_console.sign_via_console("http://x", self.mp, timeout=10)

    def test_builds_approve_url_from_console(self):
        captured = {}
        results = iter([{"status": "signed",
                         "envelope": {"alg": "ed25519", "key_id": "k", "sig": "s"},
                         "signed_by": "a", "groups": ["lcg"]}])
        with patch.object(sign_console, "_post", lambda url, data, ctype="": self._req()), \
             patch.object(sign_console, "_json_call", lambda url, *a, **k: (200, next(results))), \
             patch.object(sign_console, "_print_qr", lambda u: captured.__setitem__("u", u)), \
             patch.object(sign_console.trust, "load_trusted_keys", lambda: {}), \
             patch.object(sign_console.trust, "verify_bytes", lambda b, e, t: "kid"), \
             patch.object(sign_console.time, "sleep", lambda s: None):
            sign_console.sign_via_console("https://bits.cern.ch/", self.mp, timeout=10)
        self.assertEqual(captured["u"], "https://bits.cern.ch/approve?approve=r1")

    def test_unverifiable_signature_rejected(self):
        with patch.object(sign_console, "_post", lambda url, data, ctype="": self._req()), \
             patch.object(sign_console, "_json_call", lambda url, *a, **k:
                          (200, {"status": "signed", "envelope": {}, "signed_by": "a"})), \
             patch.object(sign_console.trust, "load_trusted_keys", lambda: {}), \
             patch.object(sign_console.trust, "verify_bytes", lambda b, e, t: None), \
             patch.object(sign_console.time, "sleep", lambda s: None):
            with self.assertRaisesRegex(Refused, "does not verify against the trust anchor"):
                sign_console.sign_via_console("http://x", self.mp, timeout=10)

    def test_digest_mismatch_aborts(self):
        bad = dict(self._req(), digest="deadbeef")
        with patch.object(sign_console, "_post", lambda url, data, ctype="": bad):
            with self.assertRaisesRegex(Refused, "backend digest deadbeef != local"):
                sign_console.sign_via_console("http://x", self.mp, timeout=10)



class TestPreapproveViaConsole(unittest.TestCase):
    BOMS = [{"build_id": "rel-0123456789ab", "effective_architecture": "a", "packages": []}]

    @staticmethod
    def _call(post, res):
        # POSTs go to *post*; GETs (polls) take the next (code, body) — a bare dict is a 200.
        def call(url, obj=None):
            if obj is not None:
                return post(url, obj)
            r = next(res)
            return r if isinstance(r, tuple) else (200, r)
        return call

    def _run(self, post, results):
        shown = {}
        res = iter(results)
        with patch.object(sign_console, "_json_call", self._call(post, res)), \
             patch.object(sign_console, "_print_qr", lambda u: shown.__setitem__("url", u)), \
             patch.object(sign_console.time, "sleep", lambda s: None):
            out = sign_console.preapprove_via_console("https://bits.cern.ch/", "rel-0123456789ab",
                                                      ["lcg"], self.BOMS, timeout=10)
        return out, shown

    def test_waits_for_approval_and_builds_link(self):
        sent = {}
        def post(url, obj):
            sent.update(url=url, obj=obj)
            return 200, {"request_id": "r1", "code": "K7Q2MX", "groups": ["lcg"], "packages": 3}
        out, shown = self._run(post, [{"status": "pending"},
                                      {"status": "approved", "approved_by": "alice"}])
        self.assertEqual(out, "alice")
        self.assertEqual(shown["url"], "https://bits.cern.ch/approve?preapprove=r1")
        self.assertEqual(sent["url"], "https://bits.cern.ch/preapprove/cli/request")
        self.assertEqual((sent["obj"]["build_id"], sent["obj"]["groups"], sent["obj"]["boms"]),
                         ("rel-0123456789ab", ["lcg"], self.BOMS))

    def test_already_preapproved_continues(self):
        out, shown = self._run(lambda u, o: (409, {"detail": "already"}), [])
        self.assertEqual((out, shown), ("", {}))

    def test_refused_and_errors_exit(self):
        ok = lambda u, o: (200, {"request_id": "r1", "code": "C"})
        with self.assertRaisesRegex(Refused, "pre-approval was refused"):
            self._run(ok, [{"status": "refused"}])
        with self.assertRaises(BitsError):
            self._run(lambda u, o: (400, {"detail": "bad"}), [])
        with self.assertRaises(BitsError):                  # timeout
            with patch.object(sign_console.time, "monotonic", side_effect=[0, 0, 100]):
                self._run(ok, [{"status": "pending"}] * 5)
        with self.assertRaises(BitsError):                  # expired request
            self._run(ok, [(404, {})])

    def test_transient_errors_keep_polling(self):
        ok = lambda u, o: (200, {"request_id": "r1", "code": "C"})
        out, _ = self._run(ok, [(502, {}), (0, {}), {"status": "approving"},
                                {"status": "approved", "approved_by": "bob"}])
        self.assertEqual(out, "bob")

    def test_refuses_plain_http_console(self):
        with self.assertRaisesRegex(Refused, "refusing a non-https bits-console URL"):
            sign_console.preapprove_via_console("http://bits.example", "b-0123456789ab",
                                                ["lcg"], self.BOMS)
        sign_console._check_console_url("http://localhost:8080", False)   # local is fine
        sign_console._check_console_url("http://tb:8080", True)           # explicit override
        with self.assertRaisesRegex(Refused, "a token goes over it"):
            sign_console._check_console_url("http://tb:8080", True, secret=True)
        sign_console._check_console_url("https://tb:8080", True, secret=True)
        sign_console._check_console_url("http://localhost:8080", True, secret=True)

    def test_a_token_never_goes_over_plain_http(self):
        from bits.trust import orchestrated
        from bits.store import login as store_login
        with self.assertRaisesRegex(orchestrated.RequestError, "a token goes over it"):
            orchestrated.Console("http://tb:8080", "tok", insecure=True).groups()
        for local in ("http://[::1]:8080", "http://LOCALHOST"):
            sign_console._check_console_url(local, False, secret=True)
        for far in ("http://localhost.evil.com", "http://localhost@evil.com", "http://127.0.0.1.nip.io"):
            with self.assertRaisesRegex(Refused, "a token goes over it"):
                sign_console._check_console_url(far, True, secret=True)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with self.assertRaisesRegex(Refused, "a token goes over it"):
            store_login.login("http://tb:8080", "lcg", token_file=os.path.join(d, "t"), insecure=True)
        self.assertEqual(os.listdir(d), [])


class TestTlsSetting(unittest.TestCase):
    def test_skipping_verification_is_said(self):
        with self.assertLogs("bits", "WARNING") as warned:
            sign_console._tls_context(None, True)
        self.assertEqual([r.getMessage() for r in warned.records],
                         ["TLS verification disabled (--insecure)."])

    def test_insecure_does_not_carry_over(self):
        import ssl
        from unittest import mock
        self.addCleanup(setattr, sign_console, "_CTX", sign_console._CTX)
        with mock.patch("sys.stderr"):
            sign_console._set_tls(None, True)
        self.assertEqual(sign_console._CTX.verify_mode, ssl.CERT_NONE)
        sign_console._set_tls(None, False)                    # a later call that verifies
        self.assertIsNone(sign_console._CTX)

    def test_a_console_keeps_its_own(self):
        import ssl
        from unittest import mock
        from bits.trust import orchestrated
        seen = []
        self.addCleanup(setattr, sign_console, "_CTX", sign_console._CTX)
        with mock.patch("sys.stderr"):
            console = orchestrated.Console("https://c.example", "tok", insecure=True)
        sign_console._set_tls(None, False)
        with mock.patch.object(sign_console, "_json_call",
                               side_effect=lambda url, obj, bearer=None, ctx=False:
                               seen.append(ctx) or (200, {})):
            with mock.patch("sys.stderr"):
                console.groups()
            self.assertIsNone(sign_console._CTX)              # the process's left as it was
            sign_console._set_tls(None, False)                # another caller in between
            console.groups()
        self.assertEqual([getattr(c, "verify_mode", None) for c in seen], [ssl.CERT_NONE] * 2)


class TestPrintQr(unittest.TestCase):
    def test_says_why_there_is_no_qr_code(self):
        with patch.dict("sys.modules", {"qrcode": None}), \
             patch("sys.stdout", new_callable=io.StringIO) as out:
            sign_console._print_qr("https://bits.example/approve?approve=r1")
        self.assertIn("module qrcode is not installed", out.getvalue())
        self.assertIn("Approve on your phone: https://bits.example/approve?approve=r1", out.getvalue())


if __name__ == "__main__":
    unittest.main()
