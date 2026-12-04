# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The `bits sign` command: merge build manifests into the common manifest of a
store and sign it, with the signing logic of certify.py."""

import argparse
import os

from bits_helpers.args_common import _RetiredAction
from bits_helpers.certify import (
    CertifyError, DigestFile, certify_by_arch, load_build_manifests, make_s3_probe)
from bits_helpers.log import warning


def add_sign_arguments(subparsers, ctx):
  """`bits sign` — merge build manifests into a signed common manifest (manifests CI)."""
  certify_parser = subparsers.add_parser(
      "sign",
      help="merge build manifests into a signed common manifest (run by the manifests CI)",
      description=(
          "Merge one or more published build manifests into a single common "
          "manifest, validate every content hash against the S3 store, and sign "
          "the result with the release Ed25519 key. The signed common manifest "
          "is what clients trust for binary reuse. Normally "
          "run by the manifests-repo CI after `bits certify` opened the MR."
      ),
  )
  # Options for the certify subcommand
  certify_parser.add_argument("manifests", metavar="MANIFEST", nargs="+",
                              help=("BOM JSON files or directories to merge (a manifests repository's "
                                    "manifests/). A directory is scanned recursively for *.json."))
  certify_parser.add_argument("-o", "--out", dest="out", metavar="FILE", required=True,
                              help="Path to write the merged common manifest (its .sig is written alongside).")
  certify_parser.add_argument("--key", dest="key", metavar="PEM", required=False,
                              help=("Ed25519 private key (PEM) to sign the common manifest with. "
                                    "Required unless --sign-via-proxy is given."))
  certify_parser.add_argument("--sign-via-proxy", dest="signViaProxy",
                              action="store_true", default=False,
                              help=("Sign via the security-proxy instead of a local --key. "
                                    "Endpoint from --sign-proxy-url or BITS_SIGN_PROXY_URL; "
                                    "gate token from BITS_SIGN_PROXY_TOKEN (never on the "
                                    "command line)."))
  certify_parser.add_argument("--sign-proxy-url", dest="signProxyUrl", metavar="URL",
                              default=None,
                              help=("security-proxy sign route, e.g. "
                                    "http://host:port/sign/bits. Falls back to "
                                    "BITS_SIGN_PROXY_URL."))
  certify_parser.add_argument("--sign-via-service", nargs=0, action=_RetiredAction,
                              help=argparse.SUPPRESS,
                              const="the orchestrator certifies; the service signs no more")
  for retired in ("--sign-service-url", "--build-id"):
    certify_parser.add_argument(retired, action=_RetiredAction, help=argparse.SUPPRESS,
                                const="--sign-via-service is retired")
  certify_parser.add_argument("--group", dest="group", metavar="GROUP", default=None,
                              help=("The group of entries outside manifests/<group>/ (that directory gives "
                                    "theirs; an entry naming another group is refused), so the consumer trust "
                                    "filter (--trust-groups) can scope reuse. Use 'common' for the shared base layer."))
  certify_parser.add_argument("--require-approval", dest="requireApproval", action="store_true", default=False,
                              help=("Refuse to sign unless a listed group admin approved the merge request "
                                    "(read from the forge — GitLab CI env). Defence-in-depth over CODEOWNERS."))
  certify_parser.add_argument("--admins", dest="admins", metavar="FILE", default=None,
                              help=("Admin policy file: overall admins ('@handle' or '* @handle' lines) "
                                    "plus per-group admins ('<group> @handle'). Overall admins can "
                                    "approve/override any group."))
  certify_parser.add_argument("--changed-groups", dest="changedGroups", metavar="G1,G2", default=None,
                              help=("Restrict the approval re-check to these groups (the ones changed in "
                                    "this MR; e.g. from a git diff). Default: every group present."))
  certify_parser.add_argument("--architectures", dest="architectures", metavar="A1,A2", default=None,
                              help=("Certify only these platforms: merge, store-validate and sign only "
                                    "BOMs of these effective architectures ('share' is one too), leaving "
                                    "other platforms' signed manifests untouched. A listed platform whose "
                                    "BOMs are all gone gets an EMPTY signed manifest (revocation). "
                                    "Default: every architecture present in the manifests."))
  certify_parser.add_argument("--certifier", dest="certifier", metavar="USERNAME", default=None,
                              help=("GitLab username of the certifier, as a caller that authenticated "
                                    "it gives it (the manifests CI: the merged merge request's author). "
                                    "Must be an authorised admin; recorded as certified_by. No API call: "
                                    "taken as given."))
  certify_parser.add_argument("--certifier-token", dest="certifierToken", metavar="PAT", default=None,
                              help=("A GitLab PAT that identifies the initiating admin (GET /user). When "
                                    "given (or $BITS_CERTIFIER_TOKEN), that authenticated identity must be "
                                    "an authorised admin and is recorded as certified_by, instead of "
                                    "reading MR approvals. Prefer the variable (on the command line the "
                                    "token shows in the process list)."))
  certify_parser.add_argument("--valid-days", dest="validDays", type=int, default=None, metavar="DAYS",
                              help=("Stamp an 'expires' DAYS from now into the signed manifest; consumers "
                                    "fail closed once it is past (offline anti-replay). Default: no expiry."))
  certify_parser.add_argument("--source-commit", dest="sourceCommit", metavar="SHA", default=None,
                              help="Record the certified manifests-repo commit SHA (default: $CI_COMMIT_SHA).")
  ctx.remote_store(certify_parser, dest="certifyStore",
                   help=("S3 store URL/bucket to validate hashes against. Accepts https, "
                         "b3://<bucket>, or s3://<bucket>. Default: %(default)s"))
  certify_parser.add_argument("--no-store-check", dest="noStoreCheck", action="store_true", default=False,
                              help=("Skip validating each hash against the store before signing. "
                                    "Only for offline dry merges; a real certification must verify the store."))
  certify_parser.add_argument("--digest-cache", dest="digestCache", metavar="FILE", default=None,
                              help=("Remember each store tarball's sha256 in FILE (by key, ETag and size), "
                                    "so an unchanged object is not downloaded and hashed again. Its entries "
                                    "are trusted as signed: FILE must be writable by the signer only, never "
                                    "in a CI cache other jobs restore."))
  ctx.work_dir(certify_parser,
               help="bits work directory (source of MANIFESTS when no MANIFEST is given). Default: %(default)s.")
  ctx.architecture(certify_parser,
                   help="Architecture for store-path resolution. Default: %(default)s.")
  ctx.arch_defaults(certify_parser)
  return certify_parser


def _make_approval_check(args, parser):
  """Build an ``approval_check(common) -> approvers`` gate for certify().

  Verifies, per group being certified, that an overall bits-admin or that
  group's admin approved the merge request (forge identity). *unmet* groups
  abort via *parser*. Returns the approver usernames so certify records them.
  """
  from bits_helpers import forge as _forge
  from bits_helpers.log import info
  if not getattr(args, "admins", None):
    parser.error("--require-approval needs --admins FILE (admin policy)")
  policy = _forge.load_admin_policy(args.admins)
  if not policy:
    parser.error("no admins parsed from %s" % args.admins)
  changed = [g.strip() for g in (getattr(args, "changedGroups", None) or "").split(",")
             if g.strip()]
  cert_token = getattr(args, "certifierToken", None) or os.environ.get("BITS_CERTIFIER_TOKEN")
  api_url = os.environ.get("CI_API_V4_URL") or getattr(args, "apiUrl", None)
  # A name the caller authenticated (the manifests CI: the merged MR's author).
  # Not $GITLAB_USER_LOGIN: a pipeline variable overrides it, and every pipeline has it.
  certifier = getattr(args, "certifier", None)
  grouprefs = _forge.admin_policy_grouprefs(policy)

  def _needed(common):
    present = {(p.get("group") or "common") for p in common.get("packages", [])}
    # Scope: the groups changed in this MR when known, else every group
    # present. Overall-admin authority satisfies any group.
    return (set(changed) & present) if changed else present

  def _resolved(token):
      # Expand any &group refs in the admin policy to live GitLab members;
      # literal usernames remain as a manual override.
    if not grouprefs:
      return policy
    if not (api_url and token):
      parser.error("--admins references GitLab group(s) %s but no API URL/token "
                   "is available to resolve them" % ", ".join(sorted(grouprefs)))
    return _forge.resolve_admin_policy(policy, _forge.make_group_resolver(api_url, token))

  def _check(common):
    needed = _needed(common)
    # Best: a pre-authenticated identity (GitLab already verified the PAT when
    # it created the pipeline; GITLAB_USER_LOGIN is that user). No API call.
    if certifier:
      resolved = _resolved(cert_token or os.environ.get("BITS_FORGE_TOKEN"))
      unmet = sorted(g for g in needed
                     if not _forge.approved_for_group([certifier], resolved, g))
      if unmet:
        parser.error("refusing to certify: %s is not authorised for "
                     "group(s): %s" % (certifier, ", ".join(unmet)))
      info("Certification authorised by GitLab user %s (pipeline initiator)",
           certifier)
      return [certifier]
    # Otherwise the initiator's own PAT identifies them (GET /user) — an
    # authenticated, unforgeable identity — and we require that person to be
    # an authorised admin for the group(s) being certified.
    if cert_token and api_url:
      user = _forge.gitlab_identify(api_url, cert_token)
      if not user:
        parser.error("--require-approval: could not identify the certifier "
                     "from the provided token (GET /user failed)")
      resolved = _resolved(cert_token)
      unmet = sorted(g for g in needed
                     if not _forge.approved_for_group([user], resolved, g))
      if unmet:
        parser.error("refusing to certify: %s is not authorised for "
                     "group(s): %s" % (user, ", ".join(unmet)))
      info("Certification authorised by GitLab user %s", user)
      return [user]
    # Fallback: read who approved the merge request via a read-only bot token.
    fg = _forge.forge_from_env()
    if fg is None:
      parser.error("--require-approval: no certifier token and no forge "
                   "merge-request context in the environment")
    try:
      ok, approvers, unmet = _forge.verify_group_approval(
          fg, _resolved(getattr(fg, "token", None)), needed)
    except Exception as exc:
      parser.error("could not read approvals from the forge: %s" % exc)
    if not ok:
      parser.error("refusing to certify %s: no authorised approval for "
                   "group(s) %s (approvers: %s)"
                   % (fg.context(), ", ".join(unmet),
                      ", ".join(sorted(approvers)) or "none"))
    info("Approval verified for %s by %s", fg.context(),
         ", ".join(sorted(approvers)))
    return sorted(approvers)

  return _check


def _refuse_orchestrated(store_url, work_dir, arch, parser):
  """`bits sign` signs what is then put in the store: refuse a store whose
  manifests bits-orchestrator signs (see orchestrated.py), or that cannot say
  whether it does (the manifests CI would overwrite numbered manifests)."""
  from bits_helpers import orchestrated
  try:
    marker = orchestrated.for_store(store_url, work_dir, arch)
  except orchestrated.Unknown as exc:
    parser.error("sign: cannot tell whether bits-orchestrator signs this store's "
                 "manifests: %s (the store's readers need MANIFESTS/orchestrator.json)" % exc)
  if marker:
    parser.error("sign: %s signs the manifests of %s (since %s): its certified set "
                 "changes only through it (bits certify, the decertify action)"
                 % (marker["issuer"], store_url, marker["since"]))


def doSign(args, parser):
  """CLI entrypoint for ``bits sign`` (forge-agnostic; the manifests CI wraps this)."""
  approval_check = None
  if getattr(args, "requireApproval", False):
    approval_check = _make_approval_check(args, parser)
  sources = list(getattr(args, "manifests", None) or [])
  if not sources:   # never WORKDIR/MANIFESTS: build manifests and signed ones, no BOMs
    parser.error("bits sign needs the BOMs to merge (MANIFEST...)")
  if approval_check is not None and getattr(args, "changedGroups", None) \
     and not getattr(args, "group", None):
    sources = load_build_manifests(sources)   # each must be in its group's directory
    stray = [m.get("build_id") or "?" for m in sources
             if isinstance(m, dict) and not m.get("_source_group")]
    if stray:
      parser.error("--changed-groups needs each manifest under manifests/<group>/ (or "
                   "--group): not %s" % ", ".join(stray[:5]))
  probe = digests = None
  if not getattr(args, "noStoreCheck", False):
    _refuse_orchestrated(args.certifyStore, args.workDir, args.architecture, parser)
    if getattr(args, "digestCache", None):   # trusted as signed: the signer's own file
      digests = DigestFile(args.digestCache)
    probe = make_s3_probe(args.certifyStore, args.workDir, args.architecture, cache=digests)
  valid_days = getattr(args, "validDays", None)
  if valid_days is not None and valid_days < 0:
    parser.error("--valid-days must be >= 0 (0 means no expiry)")
  source_commit = getattr(args, "sourceCommit", None) or os.environ.get("CI_COMMIT_SHA")
  only_archs = None
  if getattr(args, "architectures", None):
    only_archs = [a for a in args.architectures.split(",") if a.strip()]
  # Signer: --sign-via-proxy (the security-proxy, gate token), else --key.
  sign_proxy = None
  if getattr(args, "signViaProxy", False):
    url = getattr(args, "signProxyUrl", None) or os.environ.get("BITS_SIGN_PROXY_URL")
    token = os.environ.get("BITS_SIGN_PROXY_TOKEN")
    if not url:
      parser.error("--sign-via-proxy requires --sign-proxy-url or BITS_SIGN_PROXY_URL")
    if not token:
      parser.error("--sign-via-proxy requires the gate token in BITS_SIGN_PROXY_TOKEN")
    if getattr(args, "key", None):
      warning("certify: --key is ignored because --sign-via-proxy is set")
    sign_proxy = (url, token)
  elif not getattr(args, "key", None):
    parser.error("certify requires --key (or --sign-via-proxy)")
  try:
    outputs = certify_by_arch(sources, args.key, args.out, probe=probe,
                              default_group=getattr(args, "group", None),
                              valid_days=valid_days,
                              source_commit=source_commit,
                              approval_check=approval_check,
                              only_archs=only_archs,
                              sign_proxy=sign_proxy)
  except CertifyError as exc:
    parser.error(str(exc))
  finally:
    if digests is not None:
      digests.save()
  from bits_helpers.log import banner
  for out_path, sig_path, arch in outputs:
    banner("Certified %s manifest -> %s (signature: %s)", arch, out_path, sig_path)
