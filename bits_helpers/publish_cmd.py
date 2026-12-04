# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The `bits publish` command: relocate a built package and hand it to cvmfs-prepub,
or publish a build from its manifest, or a release view.

Pipeline on the build host
---------------------------
1. Locate the package's immutable INSTALLROOT under *workDir*.
2. Unpack its tarball (the one the manifests certify) into a working copy.
3. Run the tarball's ``relocate-me.sh`` in the copy, rewriting the package's
   own paths to the final CVMFS target path.
4. Package the relocated tree as a tar and POST it to the cvmfs-prepub REST
   API (``--prepub-url``), which ingests it into CVMFS; poll until published.
5. Remove the working copy from the scratch directory.

The original INSTALLROOT under *workDir* is never modified.
"""

import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from os.path import abspath, basename, exists, join

from bits_helpers.arch import detectArch
from bits_helpers.args_common import _WarnAliasAction, add_dry_run_help
from bits_helpers.errors import BitsError
from bits_helpers.log import banner, debug, info
from bits_helpers.publish import (
    _NO_STORE, _find_installroot, _load_manifest_spec, _publish_from_manifest)
from bits_helpers.utilities import resolve_store_path


def add_publish_arguments(subparsers, ctx):
  """`bits publish` — copy, relocate, and hand a built package to cvmfs-prepub."""
  publish_parser = subparsers.add_parser(
      "publish",
      help="copy, relocate, and hand a built package to cvmfs-prepub",
      description=(
          "Copies the immutable installation from WORKDIR, relocates it to the "
          "final CVMFS target path, and submits the result to the cvmfs-prepub "
          "service (--prepub-url) for ingestion into CVMFS."
      ),
  )
  # Options for the publish command
  add_dry_run_help(publish_parser, "Show what would be published, without submitting anything.")
  publish_parser.add_argument("package", metavar="PACKAGE", nargs="?", default=None,
                              help="Name of the package to publish. With --release-view, optional: names "
                                   "the release's top package to pick its build_id when the build area "
                                   "holds more than one.")
  publish_parser.add_argument("version", metavar="VERSION", nargs="?", default=None,
                              help="Version (and optional revision) to publish. Defaults to the latest build.")
  publish_parser.add_argument("--release-view", "--view", dest="publishView", metavar="NAME",
                              default=None, action=_WarnAliasAction,
                              help="Instead of a package, publish the merged VIEW for a release to "
                                   "<cvmfs-target>/Views/NAME-<build_id>/<arch>/. The build_id is read "
                                   "from the packages' .meta.json, not given here.")
  publish_parser.add_argument("--cvmfs-target", dest="cvmfsTarget", required=False, metavar="PATH",
                              help="Absolute path the package will occupy on CVMFS (e.g. /cvmfs/sft.cern.ch/lcg/releases/absl/20230802.1/x86_64-el9). With --release-view, the CVMFS root the Views/ tree lives under.")
  publish_parser.add_argument("--module-target", dest="moduleTarget", metavar="PATH", default=None,
                              help="CVMFS path of the separate modules tree. When given (prepub path), "
                                   "the package's etc/modulefiles are tar'd and published as an "
                                   "independent job here, since modulefiles live in a different tree "
                                   "(module_dir) from the payload.")
  ctx.work_dir(publish_parser,
               help="bits work directory containing the installed packages. Default: %(default)s.")
  ctx.architecture(publish_parser,
                   help="Target architecture. Default: %(default)s.")
  ctx.arch_defaults(publish_parser)
  publish_parser.add_argument("--scratch-dir", dest="scratchDir", default=None, metavar="DIR",
                              help="Directory for the temporary CVMFS working copy. Defaults to the work dir's TMP/.")
  # `bits publish PACKAGE` is CVMFS-only. The single-package S3-store
  # write moved to `bits store upload`; the bulk `--from-manifest` S3 upload below
  # is unchanged. `--to`/`--write-store` were removed with the single-package s3 path.
  publish_parser.add_argument("--manifest", "--from-manifest", dest="fromManifest", nargs="?",
                              const="latest", default=None, metavar="MANIFEST",
                              help=("Bulk-upload every package in a build manifest to the S3 store. "
                                    "This is the default when no PACKAGE is given, so bare "
                                    "'bits publish' uploads the latest manifest. Optionally give a "
                                    "manifest file path; 'latest' (default) uses the newest under "
                                    "WORKDIR/MANIFESTS. Use --store to pick the target."))
  ctx.remote_store(publish_parser, dest="publishStore",
                   help=("S3 store URL/bucket for --from-manifest, and where PACKAGE's "
                         "tarball is fetched from when the work dir has none. Accepts an https URL "
                         "(https://<host>/<bucket>), b3://<bucket>, or s3://<bucket>; "
                         "several, comma-separated, each get the build. Default: %(default)s"))

  # cvmfs-prepub direct-upload path (replaces the spool + bits-ingest + bits-publisher flow).
  _prepub = publish_parser.add_argument_group(
      "cvmfs-prepub direct upload",
      "Upload the package directly to a running cvmfs-prepub service over HTTPS.  "
      "Requires cvmfs-prepub ≥ 0.1.0.",
  )
  _prepub.add_argument("--prepub-url", dest="prepubUrl", default=None, metavar="URL",
                       help=("Base URL of the cvmfs-prepub API (no trailing slash), e.g. "
                             "https://prepub.example.org:8080.  Required for CVMFS publish."))
  _prepub.add_argument("--prepub-token", dest="prepubToken", default=None, metavar="TOKEN",
                       help=("Bearer token for the cvmfs-prepub API.  If omitted the value of the "
                             "PREPUB_API_TOKEN environment variable is used; prefer it (on the "
                             "command line the token shows in the process list)."))
  _prepub.add_argument("--prepub-repo", dest="prepubRepo", default=None, metavar="REPO",
                       help=("CVMFS repository name to pass to the API, e.g. software.cern.ch.  "
                             "Derived automatically from --cvmfs-target when not specified."))
  _prepub.add_argument("--prepub-path", dest="prepubPath", default=None, metavar="SUBPATH",
                       help=("Lease sub-path relative to the repository root, e.g. atlas/24.0 "
                             "(no leading slash).  Derived automatically from --cvmfs-target "
                             "when not specified."))
  _prepub.add_argument("--prepub-webhook", dest="prepubWebhook", default=None, metavar="URL",
                       help="Optional webhook URL that cvmfs-prepub POSTs to on job completion.")
  _prepub.add_argument("--prepub-poll-interval", dest="prepubPollInterval", type=int,
                       default=10, metavar="SEC",
                       help="Seconds between status polls while waiting for the job.  Default: 10.")
  _prepub.add_argument("--prepub-timeout", dest="prepubTimeout", type=int,
                       default=1800, metavar="SEC",
                       help="Total seconds to wait for the job to reach a terminal state.  Default: 1800.")
  _prepub.add_argument("--prepub-no-verify-tls", dest="prepubNoVerifyTls", action="store_true",
                       default=False,
                       help="Disable TLS certificate verification (self-signed certs / dev mode only).")
  _prepub.add_argument("--prepub-bearer-auth", dest="prepubBearerAuth", action="store_true",
                       default=False,
                       help=("Send the token as 'Authorization: Bearer' instead of signing the "
                             "request. Only for a cvmfs-prepub running auth_mode=bearer; the "
                             "secret then travels on every request, so anyone who observes one "
                             "holds publish rights until it is rotated. By default each request "
                             "carries a per-request HMAC and the secret never leaves this host."))
  return publish_parser


def _pkg_id(package, version_dir, architecture):
  """Return a filesystem-safe identifier for this package instance.

  Format: ``<pkg>-<ver_rev>-<arch>`` with slashes replaced by underscores.

  All three components have '/' replaced so that the resulting ID is always a
  single path segment — it can never traverse out of a directory when used as
  a path component (e.g. the prepub tar's per-package subpath).
  """
  # Replace '/' in package just as we do for architecture and version_dir.
  # Without this, a package name like '../../etc' would produce a pkg_id that
  # traverses out of its directory when used as a path component.
  pkg_tag  = package.replace("/", "_")
  arch_tag = architecture.replace("/", "_").replace("-", "_")
  ver_tag  = version_dir.replace("/", "_")
  return f"{pkg_tag}-{ver_tag}-{arch_tag}"


def _recorded_sha256(work_dir, package, pkg_hash):
  """The tarball_sha256 the newest build manifest records for *package* of *pkg_hash*."""
  import glob as _glob
  import json as _json
  def mtime(f):
    try:
      return os.path.getmtime(f)
    except OSError:
      return 0
  files = [f for d in (join(work_dir, "MANIFESTS"), work_dir)
           for f in _glob.glob(join(d, "bits-manifest-*.json")) if not f.endswith("latest.json")]
  for f in sorted(files, key=mtime, reverse=True):
    try:
      with open(f) as fh:
        packages = [e for e in (_json.load(fh).get("packages") or []) if isinstance(e, dict)]
    except (OSError, ValueError, AttributeError, TypeError):
      continue
    for e in packages:
      if e.get("package") == package and e.get("hash") == pkg_hash and e.get("tarball_sha256"):
        return e["tarball_sha256"]
  return None


def _package_tarball(args, work_dir, installroot, package, version_dir, fetch_dir, fetch=True):
  """The tarball of the installed build that the manifests certify (see
  cvmfs_publish.certified_tarball): the work dir's (TARS/<arch>/store/<h2>/<hash>), else
  fetched from the stores (--remote-store); without *fetch*, the work dir's or None."""
  arch = os.path.relpath(installroot, work_dir).split(os.sep)[0]
  try:
    with open(join(installroot, ".build-hash")) as f:
      pkg_hash = f.read().strip()
  except OSError:
    pkg_hash = ""
  if not re.match(r"^[0-9a-f]{6,}$", pkg_hash):
    raise BitsError("%s has no build hash (.build-hash): cannot find its tarball" % installroot)
  package = basename(package)                 # a family's (externals/foo): foo
  name = "%s-%s.%s.tar.gz" % (package, version_dir, arch)
  local = join(work_dir, resolve_store_path(arch, pkg_hash), name)
  if not fetch:
    return local if os.path.isfile(local) else None
  from bits_helpers.args import DEFAULT_S3_STORE
  from bits_helpers import cvmfs_publish
  from bits_helpers.sync import store_urls
  stores = [u.split("::")[0] for u in
            store_urls(getattr(args, "publishStore", None) or DEFAULT_S3_STORE)]
  version, _, revision = version_dir.rpartition("-")
  spec = {"package": package, "version": version or version_dir,
          "revision": revision if version else "", "hash": pkg_hash,
          "effective_architecture": arch,
          "tarball_sha256": _recorded_sha256(work_dir, package, pkg_hash)}
  ctx = {"arch": arch, "store": ",".join(stores),
         "signed": cvmfs_publish.signed_index(",".join(stores), work_dir, [arch])}
  if os.path.isfile(local):
    return cvmfs_publish.certified_tarball(spec, ctx, local, fetch_dir)
  try:
    return cvmfs_publish.certified_tarball(spec, ctx, None, fetch_dir)
  except cvmfs_publish.NotCertified as exc:
    if exc.reason != "no_store":
      raise
    raise BitsError("%s. Give the --remote-store that has it, or rebuild it without "
                    "--aggressive-cleanup." % exc) from None


def doPublish(args, parser):
  """Orchestrate the build-host publishing pipeline.

  cvmfs-prepub path (``--prepub-url``, required for CVMFS publish):
      Relocate the package, package the tree as a tar, POST it to the
      cvmfs-prepub REST API, and poll until the job reaches ``published``.

  View mode (``--release-view NAME``):
      Publishes the merged release view rather than a package; delegated to
      :func:`bits_helpers.view_publish_cmd.doPublishView`.

  Returns nothing; raises BitsError when the package or view was not published.
  """
  if getattr(args, "publishView", None):
    from bits_helpers.view_publish_cmd import doPublishView
    doPublishView(args, parser)
    return

  # Bulk S3 upload of a whole build manifest. This is the DEFAULT when no
  # PACKAGE is given; --from-manifest [PATH] selects a specific manifest,
  # otherwise the newest under WORKDIR/MANIFESTS is used.
  _fm = getattr(args, "fromManifest", None)
  if _fm is None and not getattr(args, "package", None):
    _fm = "latest"
  if _fm is not None:
    architecture = getattr(args, "architecture", None) or detectArch()
    from bits_helpers.args import DEFAULT_S3_STORE
    from bits_helpers.sync import store_urls
    stores = store_urls(getattr(args, "publishStore", None) or DEFAULT_S3_STORE)
    if not stores:
      parser.error(_NO_STORE)
    for url in stores:                     # every write store gets the build
      _publish_from_manifest(architecture, abspath(args.workDir), url, parser,
                             manifest=_fm, dry_run=getattr(args, "dryRun", False))
    return

  if not getattr(args, "package", None):
    parser.error("publish: PACKAGE is required (or use --release-view NAME to publish a release view).")

  architecture = getattr(args, "architecture", None) or detectArch()
  work_dir     = abspath(args.workDir)
  package      = args.package
  version      = getattr(args, "version", None)
  cvmfs_target = args.cvmfsTarget
  scratch_dir  = getattr(args, "scratchDir", None)

  prepub_url          = getattr(args, "prepubUrl", None)
  prepub_token        = getattr(args, "prepubToken", None)
  prepub_repo         = getattr(args, "prepubRepo", None)
  prepub_path         = getattr(args, "prepubPath", None)
  prepub_webhook      = getattr(args, "prepubWebhook", None)
  prepub_poll_interval = getattr(args, "prepubPollInterval", 10)
  prepub_timeout      = getattr(args, "prepubTimeout", 1800)
  prepub_no_verify_tls = getattr(args, "prepubNoVerifyTls", False)
  prepub_bearer_auth   = getattr(args, "prepubBearerAuth", False)

  # Single-package publish is CVMFS-only via the cvmfs-prepub service. The
  # S3-store write is a separate command now: `bits store upload PACKAGE`.
  if not cvmfs_target:
    parser.error("publish PACKAGE publishes to CVMFS and requires --cvmfs-target; "
                 "to upload a package to the S3 store use `bits store upload`.")
  if not prepub_url:
    parser.error("publishing to CVMFS requires --prepub-url.")

  # ------------------------------------------------------------------
  # 0. Redistribution policy gate
  # ------------------------------------------------------------------
  # A recipe may restrict redistribution (`redistributable: sources|none`,
  # hash-excluded metadata — e.g. QGRAF, the Oracle client): such a package
  # must never be laid into a public CVMFS tree — CVMFS is worldwide,
  # read-only, unauthenticated redistribution of binaries. This is the
  # enforcement point for the flag. Skipping (rather than failing) keeps
  # whole-stack publish loops running: the desired end state IS this package
  # being absent from CVMFS. Legacy boolean values parse as all/none.
  from bits_helpers.sync import redistributable_forms
  _entry = _load_manifest_spec(work_dir, package, version)
  if _entry is not None and "redistributable" in _entry and \
     "binaries" not in redistributable_forms(_entry.get("redistributable")):
    banner("NOT publishing %s to CVMFS: its recipe declares "
           "redistributable: %s (the licence forbids public binary "
           "redistribution). Users must obtain it upstream.",
           package, _entry.get("redistributable"))
    return

  # ------------------------------------------------------------------
  # 1. Locate immutable INSTALLROOT
  # ------------------------------------------------------------------
  banner(f"Publishing {package} to CVMFS")
  installroot = _find_installroot(work_dir, architecture, package, version)
  version_dir  = basename(installroot)
  pkg_id       = _pkg_id(package, version_dir, architecture)

  info("installroot : %s", installroot)
  info("pkg_id      : %s", pkg_id)
  info("cvmfs target: %s", cvmfs_target)
  info("prepub url  : %s", prepub_url)

  if getattr(args, "dryRun", False):    # what it would do: nothing fetched, unpacked or sent
    tar_gz = _package_tarball(args, work_dir, installroot, package, version_dir, None,
                              fetch=False)
    banner("[dry-run] would publish %s to %s from %s, relocated there", pkg_id, cvmfs_target,
           tar_gz or "its tarball, fetched from the stores (--remote-store)")
    if getattr(args, "moduleTarget", None):
      info("[dry-run] and its modulefiles to %s", args.moduleTarget)
    return

  # ------------------------------------------------------------------
  # 2. The working copy (INSTALLROOT is never touched). Relocated: the package's
  #    tarball, which holds the build's own paths for relocate-me.sh to map (the
  #    installed tree is already relocated to the work dir).
  # ------------------------------------------------------------------
  if scratch_dir:
    os.makedirs(scratch_dir, exist_ok=True)
    unpack_dir = join(scratch_dir, pkg_id)
    if exists(unpack_dir):
      shutil.rmtree(unpack_dir)
    os.makedirs(unpack_dir)
  else:
    # Under the work dir, not the system temp dir (often small): removed below.
    os.makedirs(join(work_dir, "TMP"), exist_ok=True)
    unpack_dir = tempfile.mkdtemp(prefix="bits-cvmfs-", dir=join(work_dir, "TMP"))

  try:   # the working copy goes, whatever stops the publish
    from bits_helpers import cvmfs_publish
    # ------------------------------------------------------------------
    # 3. Relocate the tarball's tree to the target, as cvmfs-publish does:
    #    its own script, run from the unpack dir; the content goes to the
    #    target itself, without the arch/pkg/ver levels (STRIP_PP).
    # ------------------------------------------------------------------
    tar_gz = _package_tarball(args, work_dir, installroot, package, version_dir,
                              join(unpack_dir, "store"))
    info("tarball     : %s", tar_gz)
    tree = join(unpack_dir, "tree")
    os.makedirs(tree)
    copy_dir = cvmfs_publish.unpack_package(tar_gz, tree, pkg_id, package, version_dir)
    info("working copy: %s", copy_dir)
    # written at install, not packed: strict symlink reuse reads it on CVMFS
    shutil.copy2(join(installroot, ".build-hash"), join(copy_dir, ".build-hash"))
    relocate_script = join(copy_dir, "relocate-me.sh")
    if not exists(relocate_script):
      raise BitsError("relocate-me.sh not found in %s's tarball — was it built with bits?"
                      % pkg_id)
    cvmfs_publish.refuse_old_relocation(relocate_script, pkg_id, cvmfs_target)
    info("Relocating to %s …", cvmfs_target)
    from bits_helpers.cmd import credential_free_env
    # the package's own script: none of the job's credentials (PREPUB_API_TOKEN)
    env = {**credential_free_env(), "INSTALL_BASE": cvmfs_target,
           "WORK_DIR": tree, "BITS_RELOCATE_STRIP_PP": "1"}
    before = cvmfs_publish._files_under(tree)
    result = subprocess.run(
        ["bash", "-e", os.path.relpath(relocate_script, tree)],
        cwd=tree,
        env=env,
        check=False,
    )
    if result.returncode != 0:
      # the exit status as the shell reports it: a signal's -N is 256-N
      raise BitsError("relocate-me.sh failed (exit %d)" % result.returncode,
                      exit_code=result.returncode % 256)
    for dp, _dn, fns in os.walk(copy_dir):
      for f in fns:
        if f.endswith(".unrelocated"):
          os.remove(join(dp, f))
    leaked = cvmfs_publish._writes_outside_pkgroot(before, cvmfs_publish._files_under(tree),
                                                   copy_dir)
    if leaked:
      raise BitsError("post-relocate.sh wrote outside the package, so not published: %s"
                      % " ".join(os.path.relpath(f, tree) for f in leaked))

    # ------------------------------------------------------------------
    # 4. cvmfs-prepub path — each independent directory tree is
    #     tar'd and submitted to *its own* CVMFS path.  The package payload
    #     and the modulefiles live in different trees (install_dir vs
    #     module_dir), so a single tar would land the modulefiles inside the
    #     package tree; they are submitted as a separate job to --module-target.
    # ------------------------------------------------------------------
    from bits_helpers.prepub import resolve_token

    prepub_cfg = _PrepubConfig(
        url=prepub_url, token=resolve_token(prepub_token),
        webhook=prepub_webhook, no_verify_tls=prepub_no_verify_tls,
        bearer_auth=prepub_bearer_auth,
        poll_interval=prepub_poll_interval, timeout=prepub_timeout,
    )

    # Package payload tree.
    repo, subpath = _resolve_repo_subpath(prepub_repo, prepub_path, cvmfs_target, parser)
    debug("prepub repo=%s  path=%s", repo, subpath)

    # Modulefiles tree: published to module_dir when --module-target is given.
    module_target = getattr(args, "moduleTarget", None)
    module_dir = join(copy_dir, "etc", "modulefiles")
    publish_modules = bool(module_target) and os.path.isdir(module_dir) and os.listdir(module_dir)

    _publish_tree(copy_dir, repo, subpath, prepub_cfg, "package %s" % pkg_id,
                  tmp_dir=unpack_dir)
    if publish_modules:
      mrepo, msub = _resolve_repo_subpath(None, None, module_target, parser)
      _publish_tree(module_dir, mrepo, msub, prepub_cfg,
                    "modulefiles for %s" % pkg_id, tmp_dir=unpack_dir)
    elif module_target:
      info("No modulefiles under %s; nothing to publish to module tree.", module_dir)
  finally:
    info("Cleaning up working copy …")
    shutil.rmtree(unpack_dir, ignore_errors=True)


class _PrepubConfig:
  """The cvmfs-prepub connection settings shared by every per-tree submission."""

  def __init__(self, url, token, webhook, no_verify_tls, poll_interval, timeout,
               bearer_auth=False):
    self.url = url
    self.token = token
    self.webhook = webhook
    self.no_verify_tls = no_verify_tls
    self.poll_interval = poll_interval
    self.timeout = timeout
    # False (the default) signs each request; True sends the legacy bearer
    # for a server still running auth_mode=bearer.
    self.bearer_auth = bearer_auth


def _resolve_repo_subpath(prepub_repo, prepub_path, cvmfs_target, parser):
  """Return ``(repo, subpath)`` for a CVMFS target, from explicit
  ``--prepub-repo/--prepub-path`` or derived from the target path."""
  from bits_helpers.prepub import _cvmfs_repo_and_path
  if prepub_repo and prepub_path:
    return prepub_repo, prepub_path.strip("/")
  if prepub_repo or prepub_path:
    parser.error("--prepub-repo and --prepub-path must both be supplied when "
                 "either is given; omit both to derive them from the target.")
  try:
    return _cvmfs_repo_and_path(cvmfs_target)
  except ValueError as exc:
    parser.error(str(exc))


def _publish_tree(tree_dir, repo, subpath, cfg, what, tmp_dir=None):
  """Tar *tree_dir* and submit it to ``<repo>/<subpath>`` via cvmfs-prepub,
  polling to completion. This is the single per-tree primitive: the package
  payload, the modulefiles tree and a release view are each published with it,
  to their own independent CVMFS path."""
  from bits_helpers.prepub import poll_job, submit_job
  tar_fd, tar_path = tempfile.mkstemp(prefix="bits-prepub-", suffix=".tar.gz", dir=tmp_dir)
  os.close(tar_fd)
  try:
    info("Packaging %s as tar → %s/%s …", what, repo, subpath)
    with tarfile.open(tar_path, "w:gz") as tf:
      tf.add(tree_dir, arcname=".")
    job_id = submit_job(prepub_url=cfg.url, token=cfg.token, repo=repo,
                        path=subpath, tar_path=tar_path, webhook_url=cfg.webhook,
                        no_verify_tls=cfg.no_verify_tls,
                        bearer_auth=cfg.bearer_auth)
    poll_job(prepub_url=cfg.url, token=cfg.token, job_id=job_id,
             poll_interval=cfg.poll_interval, timeout=cfg.timeout,
             no_verify_tls=cfg.no_verify_tls,
             bearer_auth=cfg.bearer_auth)
  finally:
    try:
      os.unlink(tar_path)
    except OSError:
      pass
