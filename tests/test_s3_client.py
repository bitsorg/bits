# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""sync.s3_client: the one place that makes a boto3 client from a bucket's settings."""

import os
import unittest
from unittest.mock import patch

from bits.store import sync

try:
  import boto3                                   # noqa: F401
  import botocore.config
except ImportError:
  boto3 = None

SETTINGS = {"endpoint": "https://s3.example", "access_key": "k", "secret_key": "s",
            "session_token": None, "region": None, "addressing_style": None}


@unittest.skipIf(boto3 is None, "boto3 is not installed")
class S3ClientTest(unittest.TestCase):
  def client(self, anonymous=False, config=None, **changes):
    with patch("boto3.client") as made:
      sync.s3_client(dict(SETTINGS, **changes), anonymous=anonymous, **(config or {}))
    (service,), kwargs = made.call_args
    self.assertEqual(service, "s3")
    return kwargs

  def test_the_endpoint_and_the_keys_and_nothing_that_is_unset(self):
    kw = self.client()
    self.assertEqual((kw["endpoint_url"], kw["aws_access_key_id"], kw["aws_secret_access_key"]),
                     ("https://s3.example", "k", "s"))
    self.assertNotIn("aws_session_token", kw)
    self.assertNotIn("region_name", kw)
    self.assertIsNone(kw["config"].s3)

  def test_the_token_the_region_and_the_addressing_style_when_set(self):
    kw = self.client(session_token="t", region="eu", addressing_style="path")
    self.assertEqual((kw["aws_session_token"], kw["region_name"]), ("t", "eu"))
    self.assertEqual(kw["config"].s3, {"addressing_style": "path"})

  def test_the_caller_s_options_reach_the_config(self):
    cfg = self.client(config={"connect_timeout": 10, "max_pool_connections": 100})["config"]
    self.assertEqual((cfg.connect_timeout, cfg.max_pool_connections), (10, 100))

  def test_no_checksum_the_server_did_not_ask_for(self):
    try:
      botocore.config.Config(request_checksum_calculation="WHEN_REQUIRED")
    except TypeError:
      self.skipTest("this boto3 has no checksum options")
    cfg = self.client()["config"]
    self.assertEqual((cfg.request_checksum_calculation, cfg.response_checksum_validation),
                     ("WHEN_REQUIRED", "WHEN_REQUIRED"))

  def test_a_boto3_without_the_checksum_options_still_gets_the_rest(self):
    real = botocore.config.Config

    def old(**kwargs):
      if "request_checksum_calculation" in kwargs:
        raise TypeError("unexpected keyword")
      return real(**kwargs)
    with patch("botocore.config.Config", side_effect=old) as config:
      cfg = self.client(config={"read_timeout": 7}, addressing_style="path")["config"]
    self.assertEqual(config.call_count, 2)       # refused once, then made without them
    self.assertEqual((cfg.read_timeout, cfg.s3), (7, {"addressing_style": "path"}))

  def test_a_signed_client_needs_both_keys(self):
    for missing in ("access_key", "secret_key"):
      with self.assertRaises(KeyError):
        self.client(**{missing: None})

  def test_an_anonymous_client_signs_nothing_and_sends_no_key(self):
    from botocore import UNSIGNED
    kw = self.client(anonymous=True, region="eu")
    self.assertIs(kw["config"].signature_version, UNSIGNED)
    self.assertNotIn("aws_access_key_id", kw)
    self.assertEqual(kw["region_name"], "eu")


@unittest.skipIf(boto3 is None, "boto3 is not installed")
class CallersTest(unittest.TestCase):
  """The store backend, bits doctor and bits compliance each add only their own options."""

  def made(self, call, env):
    env = dict({"S3_ENDPOINT_URL": "https://s3.example", "BITS_SITE_ISOLATED": "1"}, **env)
    with patch.dict(os.environ, env, clear=True), \
         patch("bits.store.sync._load_aws_keys_file", return_value={}), \
         patch("boto3.client") as made:
      call()
    return made.call_args.kwargs

  KEYS = {"AWS_ACCESS_KEY_ID": "k", "AWS_SECRET_ACCESS_KEY": "s", "AWS_DEFAULT_REGION": "eu"}

  def test_the_backend_has_a_large_pool(self):
    kw = self.made(lambda: sync.Boto3RemoteSync("b3://bkt", "", "arch", "/sw"), self.KEYS)
    self.assertEqual(kw["config"].max_pool_connections, 100)
    self.assertEqual(kw["region_name"], "eu")

  def test_doctor_gives_up_soon_short_timeouts_and_a_single_retry(self):
    from bits.commands.doctor import setup
    kw = self.made(lambda: setup.check_s3_store("b3://bkt", object(), "read store"), self.KEYS)
    cfg = kw["config"]
    self.assertEqual((cfg.connect_timeout, cfg.read_timeout, cfg.retries), (10, 10, {"max_attempts": 1}))

  def test_compliance_signs_with_keys_in_path_style_and_the_bucket_s_region(self):
    from bits.compliance import audit
    kw = self.made(lambda: audit._s3_client("b3://bkt"), self.KEYS)
    self.assertEqual((kw["aws_access_key_id"], kw["region_name"]), ("k", "eu"))
    self.assertEqual(kw["config"].s3, {"addressing_style": "path"})
    self.assertIsNone(kw["config"].signature_version)

  def test_compliance_without_keys_audits_anonymously(self):
    from botocore import UNSIGNED
    from bits.compliance import audit
    with patch.object(audit, "info"):
      kw = self.made(lambda: audit._s3_client("b3://bkt"), {})
    self.assertIs(kw["config"].signature_version, UNSIGNED)
    self.assertNotIn("aws_access_key_id", kw)


if __name__ == "__main__":
  unittest.main()
