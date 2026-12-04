# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Pieces the options of several commands share: the S3 connection and container
engine options, the actions for retired and renamed options, and the dry-run line."""

import argparse


def _add_s3_connection_opts(group):
  """Add the S3 connection options to an argparse group (build and doctor).

  These configure the connection for b3:// remote/write stores, so tarballs can
  be archived to and reused from a non-CERN bucket (AWS S3, MinIO, Ceph RGW, …).
  Each option overrides the matching environment variable, which in turn may be
  set as a GitLab CI/CD variable or in the gitlab-runner `environment`; if
  neither is given the aliBuild-compatible defaults apply (CERN S3, credentials
  from AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY). Precedence: flag > env var >
  default. All default to None so that, unless used, behaviour is unchanged.
  """
  group.add_argument("--s3-endpoint", dest="s3Endpoint", metavar="URL", default=None,
                     help=("S3 endpoint URL for b3:// stores (e.g. "
                           "https://s3.amazonaws.com or http://minio.local:9000). "
                           "Overrides $S3_ENDPOINT_URL / $AWS_ENDPOINT_URL_S3. "
                           "Default: the site configuration's store.s3_endpoint (CERN: https://s3.cern.ch)."))
  group.add_argument("--s3-access-key", dest="s3AccessKey", metavar="KEY", default=None,
                     help=("S3 access key id. Overrides $AWS_ACCESS_KEY_ID. Prefer the "
                           "env var (a CI/CD variable or gitlab-runner `environment` entry) "
                           "so the secret is not visible in the process list."))
  group.add_argument("--s3-secret-key", dest="s3SecretKey", metavar="KEY", default=None,
                     help=("S3 secret access key. Overrides $AWS_SECRET_ACCESS_KEY. "
                           "Prefer the env var over this flag for the same reason."))
  group.add_argument("--s3-region", dest="s3Region", metavar="REGION", default=None,
                     help=("S3 region name (required by some non-CERN providers). "
                           "Overrides $AWS_DEFAULT_REGION."))
  group.add_argument("--s3-addressing-style", dest="s3AddressingStyle",
                     choices=["auto", "path", "virtual"], default=None,
                     help=("S3 addressing style for b3:// stores. Self-hosted S3 such "
                           "as MinIO usually needs 'path'. Overrides $S3_ADDRESSING_STYLE; "
                           "default lets boto3 choose."))


# Worker count assumed when --parallel/--builders is given with no number.
BUILDERS_AUTO = 4


class _RetiredAction(argparse.Action):
  """An option kept only so saved command lines still parse: warned about, ignored.
  *const* says why it is retired."""
  def __call__(self, parser, namespace, values, option_string=None):
    from bits_helpers.log import warning
    warning("%s is retired and ignored: %s.", option_string, self.const)


class _WarnAliasAction(argparse.Action):
  """Store the value (or const, for a nargs=0 flag); warn when a deprecated
  spelling is used. The canonical spelling is the first option string."""
  def __call__(self, parser, namespace, values, option_string=None):
    if option_string and option_string != self.option_strings[0]:
      from bits_helpers.log import warning
      warning("%s is deprecated; use %s.", option_string, self.option_strings[0])
    setattr(namespace, self.dest, self.const if self.nargs == 0 else values)


def add_dry_run_help(p, what):
  """List the global -n/--dry-run in a subcommand's --help. SUPPRESS keeps the
  value the top-level parser already set (the flag is hoisted before the verb)."""
  p.add_argument("-n", "--dry-run", dest="dryRun", action="store_true",
                 default=argparse.SUPPRESS, help=what)


def _add_container_engine(group):
  group.add_argument("--container-engine", dest="containerEngine", choices=("docker", "podman"),
                     default=None,
                     help=("The engine containers run with (default: $BITS_CONTAINER_ENGINE, "
                           "else docker). podman runs them rootless: no root daemon."))
