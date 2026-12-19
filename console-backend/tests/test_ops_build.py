# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Phase 1: POST /ops/build — the backend triggers a build with its own forge token,
gated by the caller's identity + admin rights for the TARGET community."""

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from console_backend import config, main
from bearer_sessions import BearerSessions


class FakeResp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


def _configure(policy):
    # The bearer string IS the username (BearerSessions).
    main.settings = config.Settings(env={
        "GITLAB_API_URL": "https://gl/api/v4",
        "BITS_ADMINS_POLICY": policy,
        "BITS_FORGE_OPS_TOKEN": "optok",
        "BITS_FORGE_PROJECT": "42",
    })
    main.sessions = BearerSessions()


# A value each build variable may hold, as the console sends them (else "true").
GOOD = {"PACKAGE": "ROOT", "VERSION": "6.32.02", "PLATFORM": "x86_64-el9", "RUNNER_ARCH": "x86_64",
        "RUNNER_GROUP": "cern", "DEFAULTS": "release::lcg-106", "BITS_BUILD_ARGS": "--debug",
        "BITS_PRIMARY_RECIPES": "https://github.com/bitsorg/lcg.bits.git",
        "BITS_EXTRA_REPOS": "https://github.com/bitsorg/a.bits.git@main;https://gitlab.cern.ch/x/b@v1",
        "CVMFS_INSTALL_DIR": "el9-x86_64", "CERTIFY_MANIFEST": "/build/sw/MANIFESTS/m.json",
        "NIGHTLY_SUFFIX": " [nightly]", "PREPUB_URL_OVERRIDE": "https://prepub.cern.ch:8443/api",
        "PREPUB_PUBLISH_PATH": "ingest-batch", "PREPUB_PREPARE_FANOUT": "4", "BITS_REF_TAGS": "release"}
# ... and some it may not: another host, a git transport helper, a way out of the tree.
BAD = (("BITS_EXTRA_REPOS", "https://evil.example/x.git@main"),
       ("BITS_EXTRA_REPOS", "ext::sh -c id@main"), ("BITS_PRIMARY_RECIPES", "file:///etc"),
       ("PREPUB_URL_OVERRIDE", "https://x/$(id)"), ("CVMFS_INSTALL_DIR", "../../atlas"),
       ("CVMFS_INSTALL_DIR", "el9/../../x"), ("PACKAGE", "ROOT;id"), ("VERSION", "1 2"),
       ("DEFAULTS", "release;x"), ("PUBLISH_CVMFS", "yes"), ("PREPUB_PUBLISH_PATH", "elsewhere"),
       ("BITS_REF_TAGS", "release,x"),
       ("PREPUB_PREPARE_FANOUT", "0"), ("NIGHTLY_SUFFIX", "$(id)"), ("CVMFS_INSTALL_DIR", "/abs"),
       ("CVMFS_INSTALL_DIR", "-x"), ("BITS_EXTRA_REPOS", "https://github.com/a/b@-x"),
       ("BITS_EXTRA_REPOS", "https://github.com/a/b@main;;"))


class TestOpsBuild(unittest.TestCase):
    def setUp(self):
        # alice admins 'testbed'; carol is overall (bits-)admin via '*'.
        _configure("testbed @alice\n* @carol")
        self.client = TestClient(main.app, follow_redirects=False)

    def _post(self, user, community="testbed", extra=None):
        body = {"community": community, "ref": "main",
                "variables": [{"key": "COMMUNITY", "value": community}]}
        if extra:
            body.update(extra)
        headers = {"Authorization": "Bearer %s" % user} if user else {}
        return self.client.post("/ops/build", headers=headers, json=body)

    # ---- authorization matrix ------------------------------------------------
    def test_unauthenticated_401(self):
        self.assertEqual(self._post(None).status_code, 401)

    @patch("console_backend.forge_ops.requests.post")
    def test_group_admin_of_target_allowed(self, post):
        post.return_value = FakeResp(201, {"id": 777, "web_url": "u", "status": "created"})
        r = self._post("alice", community="testbed")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["id"], 777)
        # actuated with the backend's token, on the configured project
        self.assertIn("/projects/42/pipeline", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["headers"].get("PRIVATE-TOKEN"), "optok")

    def test_group_admin_of_other_community_denied(self):
        # alice admins testbed, NOT alice-community — per-community scoping
        self.assertEqual(self._post("alice", community="alice").status_code, 403)

    def test_plain_user_denied(self):
        self.assertEqual(self._post("bob", community="testbed").status_code, 403)

    @patch("console_backend.forge_ops.requests.post")
    def test_bits_admin_any_community(self, post):
        post.return_value = FakeResp(201, {"id": 9, "web_url": "u", "status": "created"})
        self.assertEqual(self._post("carol", community="testbed").status_code, 200)
        self.assertEqual(self._post("carol", community="cms").status_code, 200)

    # ---- input + wiring ------------------------------------------------------
    def test_bad_payload_400(self):
        r = self.client.post("/ops/build", headers={"Authorization": "Bearer alice"},
                             json={"ref": "main"})   # missing community
        self.assertEqual(r.status_code, 400)

    def test_bad_ref_400(self):
        self.assertEqual(self._post("alice", extra={"ref": "bad ref;rm"}).status_code, 400)

    def test_community_variable_mismatch_400(self):
        # alice admins testbed; authorize as testbed but try to build as alice via
        # the COMMUNITY variable → refused before anything is triggered.
        r = self._post("alice", community="testbed",
                       extra={"variables": [{"key": "COMMUNITY", "value": "alice"}]})
        self.assertEqual(r.status_code, 400)

    def test_missing_community_variable_400(self):
        # No COMMUNITY variable at all → refused (can't be left unscoped).
        r = self._post("alice", community="testbed", extra={"variables": []})
        self.assertEqual(r.status_code, 400)

    def test_disallowed_ref_400(self):
        # Valid charset but not an allowed build ref (only 'main' by default).
        r = self._post("alice", extra={"ref": "feature/x"})
        self.assertEqual(r.status_code, 400)

    @patch("console_backend.forge_ops.requests.post")
    def test_matching_community_variable_ok(self, post):
        post.return_value = FakeResp(201, {"id": 5, "web_url": "u", "status": "created"})
        r = self._post("alice", community="testbed",
                       extra={"variables": [{"key": "COMMUNITY", "value": "Testbed"}]})
        self.assertEqual(r.status_code, 200)   # case-insensitive match

    @patch("console_backend.forge_ops.requests.post")
    def test_only_the_builds_variables(self, post):
        post.return_value = FakeResp(201, {"id": 5, "web_url": "u", "status": "created"})
        ok = [{"key": k, "value": GOOD.get(k, "true")}
              for k in sorted(main.BUILD_VARIABLES - {"COMMUNITY", "BITS_RUNNER_TAG"})]
        ok += [{"key": "COMMUNITY", "value": "testbed"}, {"key": "BITS_RUNNER_TAG", "value": "bits-host-mac01"},
               {"key": "BITS_CERTIFIER", "value": "mallory"},
               {"key": "PUBLISH_CVMFS", "value": "true", "variable_type": "env_var"}]
        r = self._post("alice", extra={"variables": ok})
        self.assertEqual(r.status_code, 200, r.text)
        sent = post.call_args.kwargs["json"]["variables"]
        self.assertEqual([v["value"] for v in sent if v["key"] == "BITS_CERTIFIER"], ["alice"])
        for bad, says in (({"key": "PREPUB_URL", "value": "https://evil"}, "PREPUB_URL"),
                          ({"key": "BITS_REPO", "value": "https://evil/bits.git"}, "BITS_REPO"),
                          ({"key": "BITS_ORCH_URL", "value": "https://evil"}, "BITS_ORCH_URL"),
                          ({"key": "package", "value": "ROOT"}, "package"),          # names are exact
                          ({"key": "VERSION", "value": "1", "variable_type": "file"}, "VERSION"),
                          ({"key": "VERSION", "value": 1}, "VERSION"),
                          ({"key": "VERSION", "value": "1", "protected": True}, "VERSION"),
                          ("VERSION=1", "?"),
                          ({"key": ["VERSION"], "value": "1"}, "VERSION"),
                          ({"key": "BITS_RUNNER_TAG", "value": "shared-docker"}, "BITS_RUNNER_TAG"),
                          ({"key": "BITS_BUILD_ARGS", "value": "--debug --remote-store s3://x"}, "--remote-store"),
                          ({"key": "CERTIFY_MANIFEST", "value": "/x/MANIFESTS/m.json"}, "re-publish"),
                          *(({"key": k, "value": v}, k) for k, v in BAD)):
            r = self._post("alice", extra={"variables": [{"key": "COMMUNITY", "value": "testbed"}, bad]})
            self.assertEqual(r.status_code, 400, bad)
            self.assertIn(says, r.json()["detail"], bad)
        self.assertEqual(post.call_count, 1)
        r = self._post("alice", extra={"variables": [{"key": "COMMUNITY", "value": "testbed"},
                                                     {"key": "GIT_THROUGH_STORE", "value": "true"},
                                                     {"key": "BITS_STRATUM0_URL", "value": "http://evil"}]})
        self.assertEqual(r.status_code, 200, r.text)                    # an older build's: dropped
        sent = [v["key"] for v in post.call_args.kwargs["json"]["variables"]]
        self.assertNotIn("GIT_THROUGH_STORE", sent)
        self.assertNotIn("BITS_STRATUM0_URL", sent)
        empty = [{"key": k, "value": ""} for k in GOOD if k not in ("BITS_BUILD_ARGS", "CERTIFY_MANIFEST")]
        r = self._post("alice", extra={"variables": [{"key": "COMMUNITY", "value": "testbed"}] + empty})
        self.assertEqual(r.status_code, 200, r.text)                    # empty: unset

    def test_503_when_forge_unconfigured(self):
        main.settings = config.Settings(env={"GITLAB_API_URL": "https://gl/api/v4",
                                             "BITS_ADMINS_POLICY": "testbed @alice"})
        main.sessions = BearerSessions()
        self.assertEqual(self._post("alice").status_code, 503)

    @patch("console_backend.forge_ops.requests.post")
    def test_forge_error_502(self, post):
        post.return_value = FakeResp(403, {"message": "insufficient scope"})
        self.assertEqual(self._post("alice").status_code, 502)


if __name__ == "__main__":
    unittest.main()
