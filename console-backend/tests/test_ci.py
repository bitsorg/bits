# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""B4 tests: GitLab CI ID token verification.

A real RSA-signed JWT is verified against the test public key (JWKS fetch is
bypassed by passing the key), so signature/issuer/audience/expiry are exercised
for real.
"""

import time
import unittest

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from console_backend import ci_auth, config

_ISS = "https://gitlab.example"
_AUD = "bits-console"


def _settings():
    return config.Settings(env={
        "BITS_OIDC_ISSUER": _ISS,
        "BITS_OIDC_CI_AUDIENCE": _AUD,
        "BITS_OIDC_JWKS_URL": "http://unused-in-tests",
    })


def _rsa():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token(priv, *, iss=_ISS, aud=_AUD, project="proj/manifests", ref="main",
           exp_delta=300):
    now = int(time.time())
    claims = {"iss": iss, "aud": aud, "sub": "job_1", "iat": now,
              "exp": now + exp_delta, "project_path": project, "ref": ref}
    return jwt.encode(claims, priv, algorithm="RS256")


class TestVerify(unittest.TestCase):
    def setUp(self):
        self.priv = _rsa()
        self.pub = self.priv.public_key()
        self.s = _settings()

    def test_valid_token(self):
        claims = ci_auth.verify_ci_token(_token(self.priv), self.s, signing_key=self.pub)
        self.assertEqual(claims["project_path"], "proj/manifests")

    def test_wrong_audience_rejected(self):
        with self.assertRaises(Exception):
            ci_auth.verify_ci_token(_token(self.priv, aud="someone-else"), self.s,
                                    signing_key=self.pub)

    def test_wrong_issuer_rejected(self):
        with self.assertRaises(Exception):
            ci_auth.verify_ci_token(_token(self.priv, iss="https://evil"), self.s,
                                    signing_key=self.pub)

    def test_expired_rejected(self):
        with self.assertRaises(Exception):
            ci_auth.verify_ci_token(_token(self.priv, exp_delta=-10), self.s,
                                    signing_key=self.pub)

    def test_wrong_key_rejected(self):
        with self.assertRaises(Exception):
            ci_auth.verify_ci_token(_token(self.priv), self.s,
                                    signing_key=_rsa().public_key())


if __name__ == "__main__":
    unittest.main()
