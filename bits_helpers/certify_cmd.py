# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The `bits certify` command: make a build trusted. It uploads what the store
lacks of the build and asks for its passkey approval."""

import argparse
from os.path import abspath

from bits_helpers.arch import detectArch
from bits_helpers.args_common import _RetiredAction
from bits_helpers.log import banner, info, warning
from bits_helpers.publish import _NO_STORE, _publish_from_manifest


def add_certify_arguments(subparsers, ctx):
  """`bits certify` — make the latest (or a given) build trusted."""
  p = subparsers.add_parser(
      "certify",
      help="make a build trusted: upload, approve with a passkey; bits-orchestrator certifies it",
      description=(
          "Make a build trusted for binary reuse. Uploads whatever is still missing "
          "from the store (~/.bits/s3keys) and asks bits-console for a passkey approval "
          "of this build (QR code + a code to compare, approved on your phone). The "
          "store's bits-orchestrator then certifies it. Group and console URL default "
          "from the defaults' `system:` block, so a configured community just runs "
          "`bits certify`."
      ),
  )
  p.add_argument("--manifest", "--from-manifest", dest="fromManifest", nargs="?",
                 const="latest", default="latest", metavar="MANIFEST",
                 help="Build manifest to certify: a file path, or 'latest' (default, newest under WORKDIR/MANIFESTS).")
  p.add_argument("--group", dest="certifyGroup", metavar="GROUP", default=None,
                 help="Group to certify for (manifests/<group>/). Default: `system: certify_group:`.")
  for retired in ("--manifests-remote", "--ref", "--gitlab-token", "--certifier"):
    p.add_argument(retired, action=_RetiredAction, help=argparse.SUPPRESS,
                   const="bits-orchestrator certifies, the merge request is retired")
  p.add_argument("--approval", dest="approval", choices=("passkey", "none"), default="passkey",
                 help=("passkey (default): wait for a passkey approval via bits-console. "
                       "none: only publish — for a build approved elsewhere (a console build)."))
  p.add_argument("--console", dest="console", metavar="URL", default=None,
                 help=("bits-console URL for the approval (default: $BITS_CONSOLE_URL, `system: console_url:`, "
                       "then the site's console.backend_url)."))
  p.add_argument("--console-cafile", dest="consoleCafile", metavar="PEM", default=None,
                 help="CA bundle for the console when it is not in this host's trust store (e.g. the CERN CA).")
  p.add_argument("--console-insecure", dest="consoleInsecure", action="store_true", default=False,
                 help="Allow http:// / skip TLS verification to the console (trusted testbed only).")
  ctx.remote_store(p, dest="publishStore",
                   help="S3 store the build is uploaded to / checked in; several, comma-"
                        "separated, each get it, the first is certified. Default: %(default)s")
  ctx.work_dir(p, help="Work directory holding MANIFESTS/ and the build. Default: %(default)s")
  ctx.architecture(p, help="Architecture of the build. Default: detected")
  ctx.arch_defaults(p)
  return p


def _preapprove_build(args, parser, build_id, bom, system):
  """Passkey pre-approval of this build via bits-console: all that certifies it
  (bits-orchestrator certifies a pre-approved build, see orchestrated.py).
  *bom* is the list of (arch, bom_dict) just published; the approval binds their
  packages. Exits if it is refused or times out."""
  from bits_helpers import orchestrated
  from bits_helpers.sign_console import preapprove_via_console
  if not args.certifyGroup:
    parser.error("certify: needs a group (--group or `system: certify_group:`) before "
                 "asking for an approval")
  console = orchestrated.console_url(getattr(args, "console", None), system)
  if not console:
    parser.error("certify: the passkey approval needs the bits-console URL — --console, "
                 "$BITS_CONSOLE_URL, `system: console_url:` or a site configuration's "
                 "console.backend_url (or --approval none)")
  preapprove_via_console(console, build_id, [args.certifyGroup], [d for _a, d in bom],
                         cafile=getattr(args, "consoleCafile", None),
                         insecure=getattr(args, "consoleInsecure", False))


def _bom_shas(bom):
  """{(arch, hash): tarball sha256} of a published build's BOMs."""
  return {(arch, p.get("hash")): p.get("tarball_sha256")
          for arch, doc in bom or () for p in doc.get("packages", ())}


def _orchestrator_marker(store_url, work_dir, architecture):
  """The store's orchestrator marker (see orchestrated.py), or None when the store
  has none or cannot say."""
  from bits_helpers import orchestrated
  try:
    return orchestrated.for_store(store_url, work_dir, architecture)
  except orchestrated.Unknown as exc:
    warning("certify: %s", exc)
    return None


def doCertify(args, parser):
  """`bits certify`: make a build trusted — upload what is missing and get a passkey
  approval via bits-console (unless --approval none); bits-orchestrator, which owns
  the store's certified set, then certifies it. (The merge-request path is retired.)"""
  from bits_helpers import orchestrated
  from bits_helpers.args import DEFAULT_S3_STORE
  dry = getattr(args, "dryRun", False)
  passkey = getattr(args, "approval", "passkey") == "passkey"
  architecture = getattr(args, "architecture", None) or detectArch()
  from bits_helpers.sync import store_urls
  stores = store_urls(getattr(args, "publishStore", None) or DEFAULT_S3_STORE)
  if not stores:
    parser.error(_NO_STORE)
  # Several stores: published to each, certified once, from the first (whose
  # orchestrator marker says who certifies), as the build manifest records it.
  marker = _orchestrator_marker(stores[0], abspath(args.workDir), architecture)
  if not marker:          # refused before anything is uploaded (read-only: a dry run too)
    parser.error("certify: %s has no bits-orchestrator marker, or it could not be read "
                 "(the merge request is retired): certifying needs bits-orchestrator. "
                 "Where none certifies, its key holder signs with `bits sign`" % stores[0])
  res, ref = None, None
  for url in stores:
    got = _publish_from_manifest(architecture, abspath(args.workDir), url, parser,
                                 manifest=getattr(args, "fromManifest", None) or "latest",
                                 dry_run=dry, reuse_pipeline_bom=True)
    if res is None:
      res, ref = got, url                # the first store with a BOM is certified
    elif got:
      first, other = _bom_shas(res[1]), _bom_shas(got[1])
      differ = sorted("%s@%s" % (k[1], k[0]) for k in first
                      if k in other and other[k] != first[k])
      if differ:
        warning("certify: %s holds other tarballs than %s for %s; only %s's are "
                "certified (signed reuse rejects the others)",
                url, ref, ", ".join(differ), ref)
  if dry:
    info("[dry-run] would then %sleave the build to %s",
         "ask bits-console for a passkey approval and " if passkey else "",
         orchestrated.describe(marker))
    return
  if not res:
    parser.error("certify: no build manifest (BOM) was published, so there is nothing to certify")
  build_id, bom, system = res
  system = system or {}
  # CLI > defaults `system:` for the certification target.
  args.certifyGroup = getattr(args, "certifyGroup", None) or system.get("certify_group")
  if passkey:
    _preapprove_build(args, parser, build_id, bom, system)
    banner("Build %s is pre-approved: %s certifies it into %s",
           build_id, orchestrated.describe(marker), marker["manifests"])
  else:
    banner("Build %s is published: %s certifies it once it is pre-approved",
           build_id, orchestrated.describe(marker))
