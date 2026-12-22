# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""What bits-console's backend (backend/) and its tests use from bits: a name gone or renamed
here breaks the console or its CI. Change the backend first, then this list."""

import importlib
import unittest

USED = {
  "bits.errors": ["Refused"],
  "bits.site": ["get"],
  "bits.build.download": ["get_url_checksum"],
  "bits.compliance.spdx_ids": ["LICENSES"],
  "bits.cvmfs.release": ["build_architecture", "get_json", "is_bom", "list_keys"],
  "bits.provenance": ["leaf_pipeline", "pipeline_prefix"],
  "bits.store.sync": ["remote_from_url", "Boto3RemoteSync", "Boto3RemoteSync._s3_init"],
  "bits.trust.certify": ["CertifyError", "PROBE_JOBS", "bom_architecture", "build_by_arch", "norm_sha",
                         "now_iso", "s3_probe",
                         "certify_by_arch", "validate_against_store", "_cached_probe", "_directory_group"],
  "bits.trust.forge": ["admin_policy_grouprefs", "approved_for_group", "gitlab_group_members",
                       "gitlab_subgroups", "is_bot", "load_admin_policy", "make_group_resolver",
                       "resolve_admin_policy"],
  "bits.trust.signatures": ["key_authorized", "load_key_policy", "load_trusted_keys", "proxy_pubkey",
                            "sign_bytes_via_proxy", "verify_bytes",
                            "sign_bytes", "key_id", "load_private_key"],
}


class ConsoleApiTest(unittest.TestCase):
  def test_the_names_the_console_backend_uses_are_there(self):
    for module, names in USED.items():
      m = importlib.import_module(module)
      for name in names:
        with self.subTest(module=module, name=name):
          obj = m
          for part in name.split("."):                   # a class's method: Class.method
            self.assertTrue(hasattr(obj, part), "%s.%s" % (module, name))
            obj = getattr(obj, part)


if __name__ == "__main__":
  unittest.main()
