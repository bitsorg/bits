# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""F4: certify's _ServiceSigner — sign via the console-backend service (CI OIDC +
the build's pre-approval), no key in CI. HTTP is mocked; the returned envelope is
verified over our bytes against the trust anchor before it is written."""

from pathlib import Path
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from bits_helpers import certify


class TestServiceSigner(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.mf = os.path.join(self.d, "m.json")
        with open(self.mf, "w") as fh:
            fh.write('{"x":1}')
        self.sig = self.mf + ".sig"

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _resp(self, obj):
        return io.BytesIO(json.dumps(obj).encode())

    def test_make_signer_prefers_service(self):
        s = certify._make_signer("ignored.pem", ("u", "t"), ("https://x", "42", "tok"))
        self.assertEqual(type(s).__name__, "_ServiceSigner")

    def test_sign_verifies_and_writes_envelope(self):
        env = {"alg": "ed25519", "key_id": "k1", "sig": "s"}
        calls = []
        def fake(req, timeout=None, context=None):
            calls.append(req.full_url)
            self.assertEqual(req.headers.get("Authorization"), "Bearer tok")
            return self._resp({"envelope": env, "preapproved_by": "alice"})
        with patch.object(certify._ServiceSigner, "_open", lambda self, req: fake(req)), \
             patch.object(certify.trust, "load_trusted_keys", lambda: {}), \
             patch.object(certify.trust, "verify_bytes", lambda b, e, t: "k1"):
            s = certify._ServiceSigner("https://bits.cern.ch", "42", "tok")
            out = s.sign_manifest(self.mf, self.sig)
        self.assertEqual(out, self.sig)
        self.assertEqual(json.loads(Path(self.sig).read_text()), env)
        self.assertIn("/sign/preapproved?build_id=42", calls[0])

    def test_sign_passes_certifier(self):
        calls = []
        def fake(req, timeout=None, context=None):
            calls.append(req.full_url)
            return self._resp({"envelope": {"sig": "s"}})
        with patch.object(certify._ServiceSigner, "_open", lambda self, req: fake(req)), \
             patch.object(certify.trust, "load_trusted_keys", lambda: {}), \
             patch.object(certify.trust, "verify_bytes", lambda b, e, t: "k1"):
            s = certify._make_signer(None, None, ("https://x", "rel-0123456789ab", "t", None, False, "alice"))
            s.sign_manifest(self.mf, self.sig)
        self.assertIn("/sign/preapproved?build_id=rel-0123456789ab&certifier=alice", calls[0])

    def test_sign_rejects_unverifiable_envelope(self):
        with patch.object(certify._ServiceSigner, "_open",
                          lambda self_, req: self._resp({"envelope": {"sig": "bad"}})), \
             patch.object(certify.trust, "load_trusted_keys", lambda: {}), \
             patch.object(certify.trust, "verify_bytes", lambda b, e, t: None):
            s = certify._ServiceSigner("https://x", "1", "t")
            with self.assertRaises(certify.CertifyError):
                s.sign_manifest(self.mf, self.sig)
        self.assertFalse(os.path.exists(self.sig))   # nothing written on failure

    def test_key_id_from_trust_pubkey(self):
        with patch.object(certify._ServiceSigner, "_open",
                          lambda self_, req: self._resp({"key_id": "kid9"})):
            s = certify._ServiceSigner("https://x", "1", "t")
            self.assertEqual(s.key_id(), "kid9")


class TestServiceSignerRedirect(unittest.TestCase):
    """A redirect is an error: the CI ID token is never sent where it points."""

    def test_the_token_does_not_follow_a_redirect(self):
        # NEGATIVE CONTROL: open with urlopen and the other server gets the token.
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        seen = []

        class Elsewhere(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"key_id": "x"}')

            def log_message(self, *a):
                pass
        other = ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)

        class Service(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:%d/trust/pubkey"
                                 % other.server_address[1])
                self.end_headers()

            def log_message(self, *a):
                pass
        svc = ThreadingHTTPServer(("127.0.0.1", 0), Service)
        for srv in (other, svc):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
        s = certify._ServiceSigner("http://127.0.0.1:%d" % svc.server_address[1], "1", "secret")
        with self.assertRaisesRegex(certify.CertifyError, "302"):
            s.key_id()
        self.assertEqual(seen, [])


if __name__ == "__main__":
    unittest.main()
