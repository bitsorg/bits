# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Signed reuse: where the signed manifests of a store are, loading and verifying
them, and the index of the tarballs they vouch for."""

import json
import os
import urllib.parse

from bits import site
from bits.errors import Refused
from bits.log import debug, die_on_error, warning
from bits.store.sync import store_urls
import urllib.request
import urllib.error


def _localize_manifest(src, work_dir):
  """Return a local filesystem path for a manifest *src*.

  A local path is returned unchanged; a URL is fetched afresh (with its detached
  ``.sig``) into ``MANIFESTS/trust``, once per build, so the trust-index and
  trust-records loaders verify the same copy. A failed fetch raises: the
  callers then reuse nothing from that manifest (never an older cached copy).
  """
  from bits.build.download import fetch_signed_manifest
  return fetch_signed_manifest(src, os.path.join(work_dir, "MANIFESTS", "trust"), work_dir)


_TRUST_IMPORT_WARNED = False


def _try_import_trust():
  """Return the ``bits.trust.signatures`` module, or ``None`` if it can't be imported.

  ``trust`` hard-depends on the optional ``cryptography`` package. When it (or any
  other import dependency) is absent, signed-reuse verification is simply
  unavailable: every caller here fails CLOSED (no reuse -> rebuild) rather than
  letting an ``ImportError`` abort the build. Warns once so the operator knows to
  install ``cryptography`` to re-enable signed reuse.
  """
  global _TRUST_IMPORT_WARNED
  try:
    from bits.trust import signatures as trust
    return trust
  except Exception as exc:  # ImportError (cryptography missing) or anything else
    if not _TRUST_IMPORT_WARNED:
      warning("Signed-reuse support is unavailable (%s). Install the "
              "'cryptography' package in the bits environment to enable "
              "--require-signed-reuse; until then remote tarballs are not "
              "verified and will be rebuilt instead of reused.", exc)
      _TRUST_IMPORT_WARNED = True
    return None


def _load_trusted_index(src, work_dir, accept_groups, fetched=None):
  """Verify one signed manifest (local path or URL) -> (key_id, {(arch, hash): sha256}).

  Returns ``(None, {})`` on any failure (missing/unreachable/untrusted, or the
  signing library not installed), so a caller can degrade to a rebuild rather
  than crash — fail-closed. *fetched* (a set) gets *src* once it is read.
  """
  trust = _try_import_trust()
  if trust is None:
    return None, {}
  try:
    local = _localize_manifest(src, work_dir)
    if fetched is not None:
      fetched.add(src)
    return trust.trusted_object_index(local, accept_groups=accept_groups)
  except Refused:
    # A broken trust setup, not a missing manifest: it must stop the build.
    raise
  except Exception as exc:
    # Not there (404): the caller warns, unless the name was only guessed.
    say = debug if isinstance(exc, FileNotFoundError) else warning
    say("--require-signed-reuse: could not fetch/verify %s (%s); those "
        "entries will not be reused.", src, exc)
    return None, {}


def trusted_reuse_index(args, work_dir):
  """The index of load_trusted_reuse_index for this run's --trust-manifest and
  --trust-groups, loaded once and kept on *args*."""
  cached = getattr(args, "_trustedReuseIndex", None)
  if cached is not None:
    return cached
  raw = getattr(args, "trustManifest", None)
  sources = [s.strip() for s in str(raw or "").split(",") if s.strip()]
  raw_groups = getattr(args, "trustGroups", None)
  accept_groups = ([g.strip() for g in raw_groups.split(",") if g.strip()]
                   if raw_groups else None)
  args._trustedReuseIndex = load_trusted_reuse_index(
      sources, work_dir, accept_groups, getattr(args, "_guessedTrustManifests", None),
      getattr(args, "write_store", ""))[0]
  return args._trustedReuseIndex


def load_trusted_reuse_index(sources, work_dir, accept_groups=None, guessed=None, write_store=""):
  """Return the verified {(effective_architecture, hash): tarball_sha256} index
  for --require-signed-reuse, with the sources that verified and those that did not.

  *sources* may name several signed manifests, one per architecture plus
  ``common-manifest-shared.json``; this merges their indexes.
  Each is signature-verified independently. A hash alone is not unique (it does
  not include the architecture), the stored object (architecture, hash) is.
  An empty map means nothing is attested, so every remote reuse fails closed.
  *guessed*: the sources whose names were guessed and may not exist.
  """
  index = {}
  if not sources:
    warning("--require-signed-reuse set without --trust-manifest; "
            "no remote tarball will be reused.")
  guessed = guessed or set()
  absent, unverified, verified, fetched = [], [], [], set()
  conflicts = set()
  for src in sources:
    kid, part = _load_trusted_index(src, work_dir, accept_groups, fetched)
    if not kid and src in guessed and _url_not_found(src):
      # A guessed name (e.g. the -shared manifest) that the store simply lacks.
      debug("--require-signed-reuse: no manifest at %s (name guessed); skipped", src)
      absent.append(src)
      continue
    if not kid:
      warning("--require-signed-reuse: could not verify signed manifest %s; "
              "its tarballs will not be reused.", src)
      if src in fetched or src not in guessed:    # a guess is there only once read
        unverified.append(src)
      continue
    verified.append(src)
    for key, sha in part.items():
      if key in conflicts:
        continue
      if key in index and index[key] != sha:
        # Two verified manifests disagree about one stored object: the store is
        # inconsistent somewhere, so neither is trusted for it.
        warning("--require-signed-reuse: %s@%s is certified with two sha256 (%s, %s); "
                "it will not be reused.", key[1], key[0], index[key], sha)
        conflicts.add(key)
        del index[key]
        continue
      index[key] = sha
    debug("Trusted reuse index from %s (signed by %s): %d entries%s",
          src, kid, len(part),
          "" if accept_groups is None else " (groups: %s + common)" % ",".join(accept_groups))
  if sources and len(absent) == len(sources):
    warning("--require-signed-reuse: no signed manifest found in the store (%s); "
            "no remote tarball will be reused.", ", ".join(absent))

  # Through bits-store, no manifest at all may be a /MANIFESTS binding pointing elsewhere:
  # its revision markers would be missed too. One that holds the orchestrator's marker is
  # right, and the architecture new: nothing certified for it yet.
  through = [w for w in store_urls(write_store) if w.startswith("bits-store+")]
  marker = (sources and len(absent) == len(sources) and through
            and _orchestrator_marker(through[0], work_dir))
  if marker:
    from bits.trust import orchestrated
    warning("--require-signed-reuse: nothing is certified for this architecture yet (its first "
            "build?): nothing will be reused. The store's /MANIFESTS holds the marker of %s, "
            "so the build goes on: check that is this store's orchestrator.",
            orchestrated.describe(marker))
    through = []
  die_on_error(sources and not verified and through,
             "Stopping: the build writes through bits-store, but no signed manifest could be "
             "read (%s), so nothing would be reused and the store's revision markers may be "
             "out of reach too (check the store's /MANIFESTS binding, the trust manifests "
             "and the warnings above). If the store has no signed manifest yet, build with "
             "--no-require-signed-reuse." % ", ".join(sources))
  return index, verified, unverified


def _orchestrator_marker(store_url, work_dir):
  """The MANIFESTS/orchestrator.json the bits-store at *store_url* serves (its /MANIFESTS
  binding is one an orchestrator certifies in); None when none, or unsure."""
  from bits.trust import orchestrated
  try:
    return orchestrated.for_store(store_url, work_dir)
  except orchestrated.Unknown as exc:
    debug("--require-signed-reuse: %s", exc)
    return None


def _url_not_found(url):
  """True only if *url* is an http(s) URL answering 404 (not on other errors)."""
  if not str(url).startswith(("http://", "https://")):
    return False
  try:
    urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=10).close()
  except urllib.error.HTTPError as exc:
    return exc.code == 404
  except Exception as exc:  # pylint: disable=broad-except
    debug("%s could not be asked: %s", url, exc)
    return False
  return False


def trusted_reuse_records(args, work_dir):
  """Verified common-manifest package entries — the primary rev-index source.

  Once the S3 store keeps only hash-keyed tarballs (no version links),
  the revision counter derives its ``(version, revision, hash)`` history from the
  signed common manifest instead of scanning ``TARS/<arch>/<pkg>/``. This returns
  the accepted package entries of every configured --trust-manifest (same sources
  and group policy as :func:`trusted_reuse_index`), each carrying
  ``package/version/revision/effective_architecture/hash``. Memoised on *args*;
  empty when signed reuse is off, in which case the counter falls back to the
  rev-index markers (and, until Phase 2d, the local version links).
  """
  cached = getattr(args, "_trustedReuseRecords", None)
  if cached is not None:
    return cached
  trust = _try_import_trust()
  if trust is None:
    args._trustedReuseRecords = []      # cache the miss: don't retry per package
    return []
  raw = getattr(args, "trustManifest", None)
  sources = [s.strip() for s in str(raw or "").split(",") if s.strip()]
  raw_groups = getattr(args, "trustGroups", None)
  accept_groups = ([g.strip() for g in raw_groups.split(",") if g.strip()]
                   if raw_groups else None)
  records = []
  for src in sources:
    try:
      kid, entries = trust.trusted_records(
        _localize_manifest(src, work_dir), accept_groups=accept_groups)
      if kid:
        records.extend(entries)
    except Refused:
      raise
    except Exception as exc:
      debug("rev-index: could not load records from %s (%s)", src, exc)
  args._trustedReuseRecords = records
  return records


def _store_container_root(store, endpoint=None):
  """Anonymous http(s) container root for a read store, or None if unsupported.

  http(s) stores host manifests directly beneath them; ``b3://``/``s3://`` map to
  the bucket's anonymous swift read URL (manifests are fetched over http).
  Non-swift S3 should pass an explicit --trust-manifest.
  """
  store = str(store or "")
  if store.startswith(("http://", "https://")):
    return store.rstrip("/")
  if store.startswith("bits-store+"):          # the service's root: its /MANIFESTS binding
    u = urllib.parse.urlsplit(store[len("bits-store+"):])
    return "%s://%s" % (u.scheme, u.netloc) if u.scheme in ("http", "https") and u.netloc else None
  if store.startswith(("b3://", "s3://")):
    bucket = store.split("://", 1)[1].split("/", 1)[0].split("::", 1)[0]
    if bucket:
      ep = str(endpoint or site.get("store.s3_endpoint") or "").rstrip("/")
      if not ep:
        return None
      return "%s/swift/v1/%s" % (ep, bucket)
  return None


def trust_manifest_srcs(store, prefixes, endpoint, work_dir, arch):
  """``(sources, guessed)``: the signed manifests a build trusts.

  *prefixes* is one prefix or several, comma-separated, in order of preference
  (e.g. ``STAGING/common-manifest,MANIFESTS/common-manifest``): for each
  architecture's manifest, the first prefix that has one is used, so a later
  prefix only fills in the architectures the earlier ones lack. The one used is
  not checked here: an expired or unverifiable one is not replaced by a later
  prefix's. Prefer the manifests actually in the store (arch-independent
  hashes) over names guessed from our own arch; *guessed* is the set of guessed
  names (they may not exist). With guesses only (no listing found any), every
  prefix's guesses are kept, so their indexes are merged, not preferred.
  """
  order = [p.strip().lstrip("/") for p in str(prefixes or "").split(",") if p.strip()] \
      or ["MANIFESTS/common-manifest"]
  listed = [(p, _list_store_manifest_srcs(store, p, endpoint, work_dir)) for p in order]
  if not any(found for _p, found in listed):
    # The store cannot be listed (or holds none): every prefix's guessed names,
    # all kept, since a guess that does not exist is skipped later.
    guessed = [s for p in order for s in derive_trust_manifest_srcs(store, p, arch, endpoint)]
    return guessed, set(guessed)
  chosen = {}
  for prefix, found in listed:
    leaf = os.path.basename(prefix)
    for src in found:
      name = os.path.basename(src)                 # <leaf>-<arch>.json
      chosen.setdefault(name[len(leaf):] if name.startswith(leaf) else name, src)
  return sorted(chosen.values()), set()


def stores_trust_manifest_srcs(stores, prefix, s3_endpoint, work_dir, arches):
  """``(sources, guessed)``: the signed manifests of every read store in *stores* (a
  b3:// one at its own endpoint), as :func:`trust_manifest_srcs` finds them."""
  # Endpoint precedence matches the S3 client: --s3-endpoint > env > CERN S3.
  ep = (s3_endpoint or os.environ.get("BITS_S3_ENDPOINT_URL") or os.environ.get("S3_ENDPOINT_URL")
        or os.environ.get("AWS_ENDPOINT_URL_S3") or os.environ.get("AWS_ENDPOINT_URL"))
  from bits.store.sync import store_urls, bucket_endpoint
  srcs, guessed = [], set()
  for store in store_urls(stores):
    sep = (bucket_endpoint(store[5:].split("/", 1)[0]) if store.startswith("b3://") else None) or ep
    s, g = trust_manifest_srcs(store, prefix, sep, work_dir, arches)
    srcs += [x for x in s if x not in srcs]
    guessed |= g
  return srcs, guessed


def trust_arches(args):
  """The architectures a build's packages are stored under, whose signed manifests a
  store that cannot be listed (bits-store) is asked for by name: its own and its
  toolchain's (build-type neutral, compute_own_hash_arch)."""
  return [str(getattr(args, a, "") or "") for a in ("architecture", "architecture_own_hash")]


def derive_trust_manifest_srcs(store, prefix, arch, endpoint=None):
  """Construct the signed common-manifest URLs for *arch* + the shared one.

  Fallback for stores that cannot be listed (see _list_store_manifest_srcs):
  own-arch first, then the always-shared one; [] if the store form is
  unsupported. ``endpoint`` defaults to CERN S3. *arch* may be several
  architectures (the build's and its toolchain's, see compute_own_hash_arch).
  """
  prefix = str(prefix or "MANIFESTS/common-manifest").lstrip("/")
  root = _store_container_root(store, endpoint)
  if not root:
    return []
  base = root + "/" + prefix
  arches = [arch] if isinstance(arch, str) else list(arch or ())
  srcs = ["%s-%s.json" % (base, a) for a in dict.fromkeys(a for a in arches if a)]
  srcs.append("%s-shared.json" % base)
  return srcs


def _list_store_manifest_srcs(store, prefix, endpoint, work_dir):
  """Every signed common-manifest present in the store (swift JSON listing).

  A build's packages are stored under more than its own architecture name (an
  own-hash toolchain under the arch without the build type, ``share`` packages
  under ``share``), so every manifest under the prefix is loaded; each entry
  still vouches only for its own (architecture, hash), and each manifest is
  signature + group verified downstream. [] on any failure -> the caller falls
  back to derive_trust_manifest_srcs.
  """
  prefix = str(prefix or "MANIFESTS/common-manifest").lstrip("/")
  root = _store_container_root(store, endpoint)
  if not root or not work_dir:
    return []
  try:
    from urllib.parse import quote
    from bits.build.download import download_urllib2
    dest = os.path.join(work_dir, "MANIFESTS", "trust")
    os.makedirs(dest, exist_ok=True)

    # Fresh name each call: download_urllib2 keeps a pre-existing file, so a fixed
    # name could read a stale listing; unique name always fetches anew.
    name = "_manifest_list.%d.%s.json" % (os.getpid(), os.urandom(4).hex())
    listing = os.path.join(dest, name)
    if not download_urllib2("%s/?prefix=%s&format=json" % (root, quote(prefix)),
                           dest, work_dir, dest_filename=name):
      debug("could not list manifests at %s; using name construction", root)
      return []
    try:
      with open(listing) as fh:
        objs = json.load(fh)
    finally:
      try:
        os.remove(listing)
      except OSError:
        pass
    names = sorted(o.get("name", "") for o in objs if isinstance(o, dict))
    return ["%s/%s" % (root, n) for n in names
            if n.endswith(".json") and n.startswith(prefix)]
  except Exception as exc:
    debug("store manifest listing failed (%s); using name construction", exc)
    return []
