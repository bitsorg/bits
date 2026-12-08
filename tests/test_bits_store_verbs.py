# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The `gc` and `stats` verbs of bits store
(`bits store gc` / `bits store stats`). These exercise the argparse surface and
prove the verbs are recognized past the default-`ls` logic and reach the
S3-credential gate — no live S3 needed."""

import os
import subprocess
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run(args):
    """Run bits store with a deterministic no-credentials environment."""
    env = dict(os.environ)
    env["BITS_AWS_KEYS_FILE"] = os.path.join(_ROOT, "tests", "_no_such_s3keys")
    env["BITS_S3_STORE"] = "https://s3.invalid/bucket"
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        env.pop(k, None)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [os.path.join(_ROOT, "src"), env.get("PYTHONPATH")]))
    # the module, with the test's Python: python3 on PATH may lack bits' dependencies
    return subprocess.run([sys.executable, "-m", "bits.store.command"] + args,
                          capture_output=True, text=True, env=env)


class TestStoreVerbs(unittest.TestCase):
    def test_gc_help_lists_trust_manifest(self):
        r = _run(["gc", "-h"])
        self.assertEqual(r.returncode, 0)
        self.assertIn("--trust-manifest", r.stdout)

    def test_stats_help_lists_manifests(self):
        r = _run(["stats", "-h"])
        self.assertEqual(r.returncode, 0)
        self.assertIn("--manifests", r.stdout)

    def test_gc_requires_trust_manifest(self):
        r = _run(["gc"])
        self.assertEqual(r.returncode, 2)                 # argparse usage error
        self.assertIn("trust-manifest", r.stderr)

    def test_gc_recognized_and_reaches_cred_gate(self):
        # With --trust-manifest satisfied but no creds, gc must reach the S3
        # credential gate — proving it is NOT swallowed by the default `ls` verb.
        r = _run(["gc", "--trust-manifest", "/nope"])
        self.assertIn("no S3 credentials", r.stderr)

    def test_stats_recognized_and_reaches_cred_gate(self):
        r = _run(["stats"])
        self.assertIn("no S3 credentials", r.stderr)

    def test_upload_help_lists_package(self):
        r = _run(["upload", "-h"])
        self.assertEqual(r.returncode, 0)
        self.assertIn("PACKAGE", r.stdout)

    def test_upload_requires_package(self):
        r = _run(["upload"])
        self.assertEqual(r.returncode, 2)                 # argparse usage error

    def test_upload_recognized_and_reaches_cred_gate(self):
        r = _run(["upload", "zlib"])
        self.assertIn("no S3 credentials", r.stderr)


    def test_stale_boms_listed_in_help(self):
        for verb in ("ls", "rm", "verify"):
            r = _run([verb, "-h"])
            self.assertEqual(r.returncode, 0)
            self.assertIn("--stale-boms", r.stdout)
            self.assertIn("--manifests-dir", r.stdout)

    def test_manifests_dir_requires_stale_boms(self):
        r = _run(["ls", "--manifests-dir", _ROOT])
        self.assertIn("only applies with --stale-boms", r.stderr)

    def test_manifests_dir_must_exist(self):
        r = _run(["rm", "--stale-boms", "--manifests-dir", "/no/such/dir"])
        self.assertIn("is not a directory", r.stderr)


    def test_stale_boms_refuses_unsupported_selectors(self):
        r = _run(["rm", "--stale-boms", "--group", "testbed", "--older-than", "3"])
        self.assertIn("--group, --older-than", r.stderr)

    def test_deep_needs_stale_boms_on_ls(self):
        r = _run(["ls", "--deep"])
        self.assertIn("--deep only applies", r.stderr)


    def test_importing_the_module_reads_nothing(self):
        # No store is configured: main() says so, an import must not.
        code = ("import os, sys; sys.path.insert(0, %r); before = dict(os.environ); "
                "import bits.store.command as c; print(c.STORE == '' and dict(os.environ) == before)"
                % os.path.join(_ROOT, "src"))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("BITS_S3", "BITSSTORE", "AWS_"))}
        env["BITS_SITE_DIR"] = os.path.join(_ROOT, "tests")      # a directory without site files
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "True"), r.stderr)

    def test_the_keys_file_defaults_to_the_one_in_home(self):
        # configure() names the keys file as the script did: $BITS_AWS_KEYS_FILE, else the
        # site's paths.s3_keys_file, else ~/.bits/s3keys with ~ as $HOME.
        code = ("import os, sys; sys.path.insert(0, %r); from bits.store import command; "
                "command.configure(); print(os.environ['BITS_AWS_KEYS_FILE'])"
                % os.path.join(_ROOT, "src"))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("BITS_", "AWS_"))}
        env.update(HOME="/nonexistent/home", BITS_S3_STORE="https://s3.invalid/bucket",
                   BITS_SITE_DIR=os.path.join(_ROOT, "tests"))
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
        self.assertEqual(r.stdout.strip().splitlines()[-1:], ["/nonexistent/home/.bits/s3keys"], r.stderr)
        env["BITS_AWS_KEYS_FILE"] = "/given/keys"
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
        self.assertEqual(r.stdout.strip().splitlines()[-1:], ["/given/keys"], r.stderr)

    def test_verify_combines_orphans_and_stale_boms(self):
        r = _run(["verify", "--orphans", "--stale-boms"])
        self.assertIn("no S3 credentials", r.stderr)


if __name__ == "__main__":
    unittest.main()
