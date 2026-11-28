# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Certification core: turn a set of build manifests into a signed common manifest.

This is the forge-agnostic heart of the group-signed trusted-reuse model.
Given the per-build BOM manifests
that ``bits publish`` uploads (MANIFESTS/<build_id>/<host>-<UTC>.json), it:

  1. merges them into one *common manifest* — the trust unit — deduped by content
     hash; when two builds disagree on a hash's tarball_sha256 the store object
     settles it, and if it matches neither the merge is refused (fail-closed);
  2. validates every hash against the actual store (the object exists and its
     bytes hash to the recorded tarball_sha256), via an injected ``probe`` so the
     core stays testable and forge/-store-agnostic;
  3. signs the merged manifest with the release Ed25519 key (bits_helpers.trust),
     producing exactly what a client's ``trust.trusted_index()`` consumes.

A CI job (GitLab first, GitHub later) is a thin wrapper: it verifies MR approvals,
then calls :func:`certify`. Certification here is deliberately store-verified, so
a signature can never outrun what is actually in the bucket.
"""

import glob
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from bits_helpers import trust
from bits_helpers.log import debug, warning

SCHEMA_VERSION = 1
COMMON_MANIFEST_KIND = "common-manifest"

# Reuse-relevant fields carried per package into the common manifest. hash +
# tarball_sha256 are what trusted_index() keys on; group drives the consumer
# trust policy (own-group + common); the rest aid GC/monitoring.
_PKG_FIELDS = ("package", "version", "revision", "effective_architecture",
               # pkg_family is carried so an install layout
               # (<arch>/<family>/<package>/<version>-<revision>) can be
               # reconstructed from the signed manifest alone, without fetching
               # the per-build BOMs.
               "pkg_family",
               # Compliance metadata: license feeds the per-release NOTICE /
               # attribution file; redistributable: false (e.g. QGRAF, the
               # Oracle client) marks packages that stay in the private store
               # for build reuse but must never be laid into a public CVMFS
               # tree. Carried so any consumer of the signed manifest can
               # enforce the exclusion without the per-build BOMs.
               "license", "redistributable",
               "hash", "tarball", "tarball_sha256", "group",
               # Provenance carried through for store lifecycle management: the
               # build timestamp and the builder host of the object. Combined
               # with the bits fingerprint injected from the manifest level
               # (bits_version / bits_dist_hash), these let `bits store` prune by
               # "built with bits version/dist < X" or "built before <date>"
               # rather than only by S3 upload time (LastModified).
               "completed_at", "built_by")


class CertifyError(Exception):
    """Certification cannot proceed (e.g. store validation failed)."""


class CertifyConflict(CertifyError):
    """Two builds disagree on the tarball_sha256 for one content hash."""


def now_iso() -> str:
    """Now, in UTC, as ISO 8601 to the second (…Z)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm_sha(value) -> str:
    """Normalise 'sha256:HEX' / 'HEX' to a bare lowercase hex string."""
    s = str(value or "").strip().lower()
    return s.split(":", 1)[1] if ":" in s else s


def _directory_group(source, path):
    """The group of the manifest *path* found under *source*: the directory below the
    first ``manifests`` from *source*'s parent down (``manifests/<group>/...``), else None."""
    if os.path.isdir(source):
        base = os.path.normpath(source)
        parts = base.split(os.sep)[-2:] + os.path.relpath(path, base).split(os.sep)
    elif os.path.normpath(path).split(os.sep).count("manifests") > 1:
        return None   # a single file: which one is ambiguous
    else:
        parts = os.path.normpath(path).split(os.sep)[-3:]
    at = [i for i, c in enumerate(parts[:-2]) if c == "manifests"]
    return parts[at[0] + 1] if at else None


def load_build_manifests(source) -> list:
    """Return a list of build-manifest dicts from *source*.

    *source* may be a directory (every ``*.json`` under it, recursively, minus
    ``*.sig``), a single file path, or a list of paths and/or already-loaded
    dicts. Unreadable/!JSON files are skipped with a warning, never fatal.
    """
    items = source if isinstance(source, (list, tuple)) else [source]
    out = []
    for it in items:
        if isinstance(it, dict):
            out.append(it)
            continue
        if isinstance(it, str) and os.path.isdir(it):
            paths = sorted(p for p in glob.glob(os.path.join(it, "**", "*.json"),
                                                recursive=True)
                           if not p.endswith(".sig"))
        else:
            paths = [it]
        for p in paths:
            try:
                with open(p) as fh:
                    man = json.load(fh)
            except Exception as exc:
                warning("certify: skipping unreadable manifest %s (%s)", p, exc)
                continue
            # In a manifests repo the group is the directory:
            # manifests/<group>/<build_id>.json. Record it so merge tags entries
            # by their directory rather than defaulting untagged ones to 'common'.
            if isinstance(man, dict):
                man.pop("_source_group", None)   # the file's own say: none
                group = _directory_group(it, p)
                if group:
                    man["_source_group"] = group
            out.append(man)
    return out


def bom_architecture(man) -> "str | None":
    """Return the single effective architecture a build manifest (BOM) is for.

    A BOM is per-platform by construction: ``bits publish`` partitions a build's
    entries by ``effective_architecture`` and emits one BOM per architecture
    ("shared" — noarch — is just another architecture). This is what lets
    certification be scoped per platform instead of scanning every manifest:
    a BOM pairs with exactly one ``common-manifest-<arch>.json``.

    Returns the architecture, or None when the BOM has no certifiable entry
    (nothing carrying both ``hash`` and ``tarball_sha256``). A BOM mixing more
    than one architecture violates the invariant and raises :class:`CertifyError`
    — re-publish it with a bits that splits BOMs per architecture.
    """
    if not isinstance(man, dict):
        return None
    archs = {(e.get("effective_architecture") or "shared")
             for e in man.get("packages") or []
             if isinstance(e, dict) and e.get("hash") and e.get("tarball_sha256")}
    if not archs:
        return None
    if len(archs) > 1:
        raise CertifyError(
            "build manifest %s mixes architectures (%s): a BOM must be "
            "per-platform — re-publish with a bits version that emits one BOM "
            "per effective architecture"
            % (man.get("build_id") or "?", ", ".join(sorted(archs))))
    return archs.pop()


def _expiry_iso(valid_days):
    """ISO-8601 UTC timestamp *valid_days* from now, or None to never expire."""
    if not valid_days:
        return None
    when = datetime.now(timezone.utc) + timedelta(days=valid_days)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _cached_probe(probe):
    """Memoise *probe* per (arch, hash, tarball): the S3 probe streams the whole
    object, and conflict resolution and store validation ask about the same ones."""
    if probe is None:
        return None
    cache = {}

    def cached(arch, h, tarball=None):
        key = (arch, h, tarball)
        if key not in cache:
            cache[key] = probe(arch, h, tarball)
        return cache[key]
    cached.jobs = getattr(probe, "jobs", 1)
    return cached


def _settle_conflict(key, cands, probe, stale):
    """Pick the one entry of *cands* (``[(entry, build_id)]``, distinct sha256s for
    one (arch, hash)) that the store confirms; record the others in *stale*.
    Fail-closed: no probe, or the store confirming none or more than one of them,
    raises :class:`CertifyConflict`."""
    arch, h = key
    stored = [probe(arch, h, e.get("tarball")) for e, _b in cands] if probe is not None else []
    confirmed = [c for c, actual in zip(cands, stored)
                 if actual is not None and norm_sha(actual) == norm_sha(c[0].get("tarball_sha256"))]
    if len(confirmed) == 1:
        keep = confirmed[0]
        stale.extend((c[0].get("package", "?"), h, c[1]) for c in cands if c is not keep)
        return keep[0]
    if stored and all(actual is None for actual in stored):
        # No object the store can vouch for (wiped since, or not unambiguously
        # there): nothing to choose between. Keep one; store validation drops it
        # as absent, so none of the claims is signed.
        return cands[0][0]
    reason = ("no store check was run to settle it" if probe is None else
              "the store object matches none of them" if not confirmed else
              "the store holds more than one of them")
    raise CertifyConflict(
        "package %s (hash %s, architecture %r) has conflicting tarball_sha256 "
        "between builds %s, and %s. Remove the build manifest that is wrong from "
        "manifests/ (`bits store ls --stale-boms --manifests-dir` lists BOMs the "
        "store no longer backs) and re-certify."
        % (cands[0][0].get("package", "?"), h, arch or "shared",
           ", ".join("%r (%s)" % (b or "?", e.get("tarball_sha256")) for e, b in cands),
           reason))


def _approvals(e, man):
    """The approval chain of BOM entry *e* in manifest *man*: who uploaded the object
    when not its build (stored_by), then who certified the BOM, and when."""
    out = []
    if isinstance(e.get("stored_by"), str) and e["stored_by"]:
        out.append({"as": "upload", "by": e["stored_by"]})
    at = man.get("certified_at") if isinstance(man.get("certified_at"), str) else ""
    who = man.get("certified_by") if isinstance(man.get("certified_by"), list) else []
    out += [dict({"as": "certify", "by": u}, **({"at": at} if at else {}))
            for u in who if isinstance(u, str) and u]
    return out


def _in_order(chain):
    """*chain* without repeats, in an order its BOMs' order does not change: the
    uploads (a named one over "unknown"), then the certifications by time."""
    ups = {a["by"] for a in chain if a["as"] == "upload"}
    ups = sorted(ups - {"unknown"} or ups)
    certs = {(a.get("at", ""), a["by"]) for a in chain if a["as"] == "certify"}
    return [{"as": "upload", "by": u} for u in ups] + \
        [dict({"as": "certify", "by": u}, **({"at": at} if at else {})) for at, u in sorted(certs)]


def merge_common_manifest(manifests, default_group=None, valid_days=None,
                          source_commit=None, probe=None) -> dict:
    """Merge build manifests into one common manifest, deduped by content hash.

    Only packages carrying both a ``hash`` and a ``tarball_sha256`` can be
    certified for reuse; others are skipped. Two entries sharing a hash must
    agree on ``tarball_sha256`` — a mismatch means one of them is wrong about
    what those bytes are, so we refuse (fail-closed) rather than sign ambiguity.

    With a store *probe* (see :func:`validate_against_store`) a mismatch is
    settled by the store: every distinct claim is checked, and when exactly one
    matches the stored object it is kept and the others are dropped as stale.
    That happens when a BOM outlives the object it describes (the store was
    wiped and the same hash rebuilt) or when two nodes raced to upload the same
    missing object. When the store holds none of the objects the conflict is moot
    (store validation drops the entry as absent); the store holding different
    bytes, or confirming several claims, stays fatal — independent of the order
    of the BOMs.

    Every entry gets its manifest's group: the directory's (``manifests/<group>/``),
    else *default_group*; an entry naming another is refused (CertifyError).
    """
    # The store is content-addressed *per architecture*: a package's tarball
    # lives at TARS/<effective_architecture>/store/<hash>/... So the identity of
    # a stored object is (effective_architecture, hash), NOT the hash alone. Two
    # builds that share a hash but differ in effective_architecture are two
    # distinct objects in two distinct trees and must NOT be treated as a
    # conflict — that includes the common case where the package's hash does not
    # depend on the architecture (e.g. a package taken partly from the host, or
    # the same recipe/deps on two platforms). We therefore key dedup and conflict
    # detection on (effective_architecture, hash). Within a single tree the
    # mapping hash -> bytes must stay 1:1, so a genuine same-arch/same-hash but
    # different-sha collision (including a noarch "shared" package packaged
    # non-reproducibly on two platforms into the one shared tree) is still fatal.
    # (arch, hash) -> {sha256: {group: (entry, build_id)}}: one entry per group (a group's
    # certification never takes over another's), first seen wins within a group.
    by_key = {}
    sources = []
    for man in manifests:
        if not isinstance(man, dict):
            continue
        bid = man.get("build_id")
        if bid and bid not in sources:
            sources.append(bid)
        # The group is the manifest's directory's (manifests/<group>/), else the run's
        # --group: an entry naming another is refused (it would choose its approvers).
        man_group = man.get("_source_group") or default_group
        for e in man.get("packages") or []:
            if not isinstance(e, dict):
                continue
            h = e.get("hash")
            sha = e.get("tarball_sha256")
            if not h or not sha:
                continue
            arch = e.get("effective_architecture") or ""
            entry = {k: e[k] for k in _PKG_FIELDS if k in e}
            if man_group and entry.get("group") not in (None, "", man_group):
                raise CertifyError("%s: %s@%s names group %s, but the manifest is %s's"
                                   % (bid or "a build manifest", e.get("package"),
                                      e.get("version"), entry["group"], man_group))
            if man_group:
                entry["group"] = man_group
            # Stamp the bits fingerprint of the build that produced this object.
            # These live at the manifest level (one bits version per build), so
            # copy them onto the per-package entry — the common manifest merges
            # many builds, and each object must carry its own provenance for
            # store lifecycle tooling to prune by bits version/date.
            for _fld in ("bits_version", "bits_dist_hash"):
                if man.get(_fld) and _fld not in entry:
                    entry[_fld] = man[_fld]
            chain = _approvals(e, man)
            if chain:
                entry["approvals"] = _in_order(chain)
            slot = by_key.setdefault((arch, h), {}).setdefault(norm_sha(sha), {})
            have = slot.setdefault(entry.get("group") or "", (entry, bid))[0]
            if have is not entry and chain:    # the same object in another certified BOM
                have["approvals"] = _in_order(have.get("approvals", []) + chain)
            if entry.get("built_by") and not have.get("built_by"):
                # Who compiled it and when: the build that did, not one that reused it.
                have.update({k: entry[k] for k in ("built_by", "completed_at", "bits_version",
                                                   "bits_dist_hash") if entry.get(k)})
    stale = []                # (package, hash, build_id) claims the store refuted
    packages = []
    for key in sorted(by_key):
        by_sha = by_key[key]
        cands = [next(iter(groups.values())) for groups in by_sha.values()]
        entry = cands[0][0] if len(cands) == 1 else _settle_conflict(key, cands, probe, stale)
        kept = by_sha[norm_sha(entry.get("tarball_sha256"))]
        packages.extend(kept[g][0] for g in sorted(kept))
    if stale:
        # One summary line: after a store wipe this can be every package of a build.
        warning("certify: %d stale BOM entr%s — the store holds different bytes "
                "for the same hash; kept the entry matching the stored object. "
                "First few: %s%s. `bits store ls --stale-boms --manifests-dir "
                "<bits-manifests checkout>` lists BOMs to prune.",
                len(stale), "y" if len(stale) == 1 else "ies",
                ", ".join("%s %s (%s)" % (p, h[:12], b or "?") for p, h, b in stale[:5]),
                " …" if len(stale) > 5 else "")
        for p, h, b in stale:
            debug("certify: stale BOM entry %s %s from build %s", p, h, b or "?")
    common = {
        "schema_version": SCHEMA_VERSION,
        "kind": COMMON_MANIFEST_KIND,
        "created_at": now_iso(),
        "sources": sources,
        "packages": packages,
    }
    # Offline freshness (P5): source_commit ties the signature to a point in the
    # manifests-repo history (anti-rollback, git-native); expires bounds how long
    # a signed manifest is trusted so a stale one can't be replayed forever.
    if source_commit:
        common["source_commit"] = source_commit
    expires = _expiry_iso(valid_days)
    if expires:
        common["expires"] = expires
    return common


# bits sign's store checks at once (its boto3 client pools 100 connections).
PROBE_JOBS = 8


def validate_against_store(common, probe):
    """Check every package in *common* against the real store.

    *probe* is ``probe(effective_architecture, hash, tarball) -> 'sha256:HEX' |
    HEX | None`` returning the digest computed from the *actual* stored object
    named by *tarball* (None if it is absent or ambiguous).

    Returns ``(fatal, missing)``:

    - *fatal* — human-readable sha256-mismatch problems: the object exists but
      its bytes differ from the manifest's claim. Never sign such a manifest.
    - *missing* — the package dicts whose store object is absent. They cannot be
      vouched for, but a missing object is not the manifest lying about existing
      bytes, so the caller may DROP them and sign the rest (graceful handling of
      a store that has been GC'd, wiped, partially uploaded, or migrated).

    ``([], [])`` means the manifest is fully backed by the store and safe to sign.
    """
    from concurrent.futures import ThreadPoolExecutor
    fatal, missing = [], []
    pkgs = list(common.get("packages") or [])
    def ask(p):
        return probe(p.get("effective_architecture") or "", p.get("hash"), p.get("tarball"))
    # As many at once as the probe allows (.jobs); else here, in this thread: a probe
    # with an sqlite cache must stay in it. The first error is raised, as one by one.
    jobs = getattr(probe, "jobs", 1)
    if jobs > 1:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            actuals = list(pool.map(ask, pkgs))
    else:
        actuals = [ask(p) for p in pkgs]
    for p, actual in zip(pkgs, actuals):
        h = p.get("hash")
        claimed = norm_sha(p.get("tarball_sha256"))
        if actual is None:
            # The store has no object for this hash. We cannot vouch for it, but
            # its ABSENCE is not the manifest lying about existing bytes — a
            # store can legitimately lose objects (GC, cleanup/wipe, a partial
            # upload, a layout migration). So this is DROPPABLE, not fatal: the
            # caller removes the entry and signs the rest.
            missing.append(p)
        elif norm_sha(actual) != claimed:
            # The object exists but its bytes differ from what the manifest
            # claims. This IS the manifest lying about the store — corruption or
            # tampering — and must never be signed. Fatal.
            fatal.append(
                "sha256 mismatch for %s %s: manifest=%s store=%s"
                % (p.get("package", "?"), h, claimed, norm_sha(actual)))
    return fatal, missing


class _LocalSigner:
    """Sign with a local Ed25519 PEM key (the default)."""

    def __init__(self, key_pem_path):
        self._path = key_pem_path

    def key_id(self):
        return trust.key_id(trust.load_private_key(self._path).public_key())

    def sign_manifest(self, manifest_path, sig_path):
        return trust.sign_manifest(manifest_path, self._path, sig_path)


class _ProxySigner:
    """Sign via the security-proxy sign route — no local private key (M1)."""

    def __init__(self, url, token):
        self._url, self._token = url, token

    def key_id(self):
        return trust.proxy_pubkey(self._url, self._token)[0]

    def sign_manifest(self, manifest_path, sig_path):
        return trust.sign_manifest_via_proxy(manifest_path, self._url,
                                             self._token, sig_path)


class _ServiceSigner:
    """Sign via the console-backend signing SERVICE (M1). No local key and no proxy
    gate token in CI: the job authenticates with its GitLab CI ID token (OIDC), and
    the build's human passkey PRE-APPROVAL gates the signature. The returned envelope
    is verified over our bytes against the shipped trust anchor before it is written."""

    def __init__(self, url, build_id, ci_token, cafile=None, insecure=False, certifier=None):
        self._url = url.rstrip("/")
        self._build_id = str(build_id)
        self._token = ci_token
        # The merge-request author: the service binds a CLI pre-approval to it.
        self._certifier = certifier or ""
        # TLS to the service. The returned signature is verified against the shipped
        # anchor regardless, so TLS only protects the short-lived OIDC token in
        # transit: cafile trusts a private CA (e.g. the CERN CA); insecure skips
        # verification (testbed only, on a trusted network).
        if insecure:
            self._ctx = ssl._create_unverified_context()
            print("WARNING: signing-service TLS verification disabled (insecure).", file=sys.stderr)
        elif cafile:
            self._ctx = ssl.create_default_context(cafile=cafile)
        else:
            self._ctx = None

    def _call(self, path, data=None):
        req = urllib.request.Request(
            self._url + path, data=data, method=("POST" if data is not None else "GET"),
            headers={"Authorization": "Bearer " + self._token})
        if data is not None:
            req.add_header("Content-Type", "application/octet-stream")
        try:
            with self._open(req) as fh:
                return json.load(fh)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = (json.load(e) or {}).get("detail", "")
            except Exception:
                pass
            raise CertifyError("signing service error (HTTP %s): %s" % (e.code, detail or e.reason))
        except urllib.error.URLError as e:
            raise CertifyError("signing service unreachable: %s" % e.reason)

    def _open(self, req):
        from bits_helpers.sign_console import _NoRedirect
        # Not followed: urllib would carry the CI ID token to wherever a redirect points.
        opener = urllib.request.build_opener(_NoRedirect,
                                             urllib.request.HTTPSHandler(context=self._ctx))
        return opener.open(req, timeout=60)

    def key_id(self):
        return self._call("/trust/pubkey")["key_id"]

    def sign_manifest(self, manifest_path, sig_path):
        with open(manifest_path, "rb") as fh:
            body = fh.read()
        query = urllib.parse.urlencode({"build_id": self._build_id, "certifier": self._certifier}
                                       if self._certifier else {"build_id": self._build_id})
        resp = self._call("/sign/preapproved?" + query, data=body)
        env = resp["envelope"]
        # Don't trust the service blindly: verify the returned signature over OUR
        # bytes against the shipped anchor before writing it.
        if not trust.verify_bytes(body, env, trust.load_trusted_keys()):
            raise CertifyError("service signature does not verify against the trust anchor")
        with open(sig_path, "w") as fh:
            json.dump(env, fh)
        return sig_path


def _make_signer(key_pem_path, sign_proxy, sign_service=None):
    """The signer for this run: the console-backend service signer when
    *sign_service* is a ``(url, build_id, ci_token)`` triple; else a proxy signer
    when *sign_proxy* is a ``(url, token)`` pair; else a local-key signer."""
    if sign_service:
        if not (isinstance(sign_service, (tuple, list)) and 3 <= len(sign_service) <= 6):
            raise ValueError("sign_service must be (url, build_id, ci_token[, cafile, insecure, certifier])")
        return _ServiceSigner(*sign_service)
    if sign_proxy:
        if not (isinstance(sign_proxy, (tuple, list)) and len(sign_proxy) == 2):
            raise ValueError("sign_proxy must be a (url, token) pair")
        url, token = sign_proxy
        return _ProxySigner(url, token)
    if not key_pem_path:
        raise ValueError("no signer configured: pass a key, sign_proxy, or sign_service")
    return _LocalSigner(key_pem_path)


def certify(manifests, key_pem_path, out_path, probe=None, sig_path=None,
            default_group=None, valid_days=None, source_commit=None,
            approval_check=None, sign_proxy=None, sign_service=None) -> tuple:
    """Merge → (approve) → (store-validate) → sign. Returns ``(out_path, sig_path)``.

    Raises :class:`CertifyConflict` on a hash/sha256 conflict and
    :class:`CertifyError` if store validation finds any problem. When *probe* is
    None the store-validation step is skipped (use only when the caller has
    already validated, e.g. a dry merge). *default_group* is the group of entries outside ``manifests/<group>/``;
    *valid_days*/*source_commit* stamp the offline-freshness fields (P5).
    *approval_check(common) -> approvers* gates on group-admin approval and, when
    it returns approver usernames, they are recorded as ``certified_by`` so the
    identity that authorised the certification travels with the signature.
    """
    signer = _make_signer(key_pem_path, sign_proxy, sign_service)
    common = _prepare_common(manifests, signer.key_id, probe, default_group,
                             valid_days, source_commit, approval_check)
    out_abs, sig_path = _write_signed(common, signer, out_path, sig_path)
    debug("certify: signed common manifest %s (%d pkgs) -> %s",
          out_abs, len(common["packages"]), sig_path)
    return out_abs, sig_path


def _drop_local_revisions(manifests) -> list:
    """Return *manifests* without their ``local*``-revision packages.

    Done before the merge, so a local entry can neither shadow a real one in the
    dedup nor take part in (or be probed for) a conflict. The input dicts are
    not modified.

    bits assigns a ``localN`` revision exactly when there is no write store, and
    ``doFinalSync`` never uploads such a tarball. A local-revision package is
    therefore, by construction, NOT in the shared store and can never be
    certified — it is not drift, it is a category error. Filtering here (before
    the store probe) keeps laptop/no-write-store BOMs from turning every
    certification into hundreds of "absent from store" warnings, and keeps
    unreusable entries out of the signed manifest.
    """
    def _local(p):
        return isinstance(p, dict) and str(p.get("revision") or "").startswith("local")
    out, local = [], []
    for man in manifests:
        pkgs = man.get("packages") if isinstance(man, dict) else None
        if not pkgs or not any(_local(p) for p in pkgs):
            out.append(man)
            continue
        local.extend(p for p in pkgs if _local(p))
        out.append(dict(man, packages=[p for p in pkgs if not _local(p)]))
    if not local:
        return out
    warning("certify: skipping %d local-revision package(s) — a 'localN' revision "
            "is only assigned when there is no write store, so the tarball was "
            "never uploaded and can never be certified. First few: %s%s",
            len(local),
            ", ".join("%s@%s-%s" % (p.get("package", "?"), p.get("version", "?"),
                                    p.get("revision")) for p in local[:5]),
            " …" if len(local) > 5 else "")
    for p in local:
        debug("certify: skipping local revision: %s@%s-%s (%s)",
              p.get("package", "?"), p.get("version", "?"), p.get("revision"),
              p.get("effective_architecture") or "shared")
    return out


def _prepare_common(manifests, key_id, probe, default_group, valid_days,
                    source_commit, approval_check) -> dict:
    """Merge → (approve) → (store-validate) → key-policy check. Returns the
    validated common-manifest dict (with certified_by/at stamped), ready to
    write. Raises :class:`CertifyConflict`/:class:`CertifyError` on any problem.

    *key_id* is a callable giving the signing key's id, for the key-policy
    check; None skips that check (a computation that signs nothing).
    """
    probe = _cached_probe(probe)
    manifests = _drop_local_revisions(load_build_manifests(manifests))
    common = merge_common_manifest(manifests, default_group,
                                   valid_days=valid_days, source_commit=source_commit,
                                   probe=probe)
    certified_by = None
    if approval_check is not None:
        certified_by = approval_check(common)
    if probe is not None:
        fatal, missing = validate_against_store(common, probe)
        if missing:
            # Graceful handling of store/manifest drift (e.g. a wiped or GC'd
            # store): a package whose object is gone cannot be certified, so drop
            # it and sign the rest rather than failing the WHOLE group. Reported as
            # ONE summary (a drifted group can be hundreds of packages), with the
            # per-package detail at debug level. Never fatal.
            drop = {id(p) for p in missing}
            warning("certify: %d package(s) are not in the store — dropping them "
                    "from the signed manifest (they are not reusable) and certifying "
                    "the remaining %d. First few: %s%s",
                    len(missing), len(common["packages"]) - len(missing),
                    ", ".join("%s@%s" % (p.get("package", "?"), p.get("version", "?"))
                              for p in missing[:5]),
                    " …" if len(missing) > 5 else "")
            for p in missing:
                debug("certify: not in store: %s@%s (hash %s, %s)",
                      p.get("package", "?"), p.get("version", "?"), p.get("hash"),
                      p.get("effective_architecture") or "shared")
            common["packages"] = [p for p in common["packages"] if id(p) not in drop]
        if fatal:
            # A byte-level lie about the store — corruption/tampering. Fail closed.
            raise CertifyError("store validation failed:\n  " + "\n  ".join(fatal))
    # Producer-side per-key group binding: refuse to sign groups this key is not
    # authorised for, so an unauthorised signature is never even produced.
    policy = trust.load_key_policy() if key_id is not None else None
    if policy is not None:
        kid = key_id()
        bad = sorted({(p.get("group") or "common") for p in common["packages"]
                      if not trust.key_authorized(kid, p.get("group"), policy)})
        if bad:
            raise CertifyError(
                "signing key %s is not authorised to certify group(s): %s"
                % (kid, ", ".join(bad)))
    if certified_by:
        common["certified_by"] = sorted(set(certified_by))
        common["certified_at"] = now_iso()
    return common


def _write_signed(common, signer, out_path, sig_path=None) -> tuple:
    """Atomically write *common* as JSON and sign it. A failed signing must never
    leave an *unsigned* manifest at *out_path*: sign the temp file, then move both
    into place. Returns ``(out_path, sig_path)``.
    """
    out_abs = os.path.abspath(out_path)
    os.makedirs(os.path.dirname(out_abs), exist_ok=True)
    sig_path = sig_path or (out_abs + ".sig")
    tmp = out_abs + ".tmp"
    tmp_sig = tmp + ".sig"
    try:
        with open(tmp, "w") as fh:
            json.dump(common, fh, indent=1, sort_keys=True)
        signer.sign_manifest(tmp, tmp_sig)
        os.replace(tmp, out_abs)
        os.replace(tmp_sig, sig_path)
    except BaseException:
        for stale in (tmp, tmp_sig):
            try:
                os.remove(stale)
            except OSError:
                pass
        raise
    return out_abs, sig_path


def _arch_stem(out_path, arch) -> str:
    """``.../common-manifest.json`` + ``slc7_x86-64`` -> ``.../common-manifest-slc7_x86-64.json``."""
    stem, ext = os.path.splitext(out_path)
    return "%s-%s%s" % (stem, arch, ext or ".json")


def certify_by_arch(manifests, key_pem_path, out_path, probe=None,
                    default_group=None, valid_days=None, source_commit=None,
                    approval_check=None, only_archs=None, sign_proxy=None,
                    sign_service=None) -> list:
    """Certify per platform and emit one signed manifest per architecture.

    Certification is scoped by platform: object identity in the store is
    ``(effective_architecture, hash)``, so entries from different architectures
    can never conflict and there is nothing cross-arch to validate. Each BOM is
    per-platform (see :func:`bom_architecture`) and pairs with exactly one
    ``common-manifest-<arch>.json``; ``"shared"`` (noarch) is just another
    architecture.

    *only_archs* — an iterable of architecture strings — limits the run to those
    platforms: only their BOMs are merged and store-validated, only their files
    are written/signed, and other platforms' previously signed manifests are
    untouched (a CI run for a changed platform neither re-validates nor blocks —
    nor is blocked by — the others). An arch in *only_archs* whose BOMs are all
    gone still gets an EMPTY signed manifest, so deleting a platform's BOMs
    revokes its entries. With *only_archs* None, every architecture present is
    certified (full re-derivation).

    Within the scoped set a sha256 mismatch still fails the whole run
    (fail-closed); a package merely absent from the store is dropped, not fatal —
    see ``_prepare_common``. Returns ``[(out_path, sig_path, arch), ...]``
    sorted by arch.
    """
    signer = _make_signer(key_pem_path, sign_proxy, sign_service)
    outputs = []
    for arch, sub in build_by_arch(manifests, probe=probe, default_group=default_group,
                                   valid_days=valid_days, source_commit=source_commit,
                                   approval_check=approval_check, only_archs=only_archs,
                                   key_id=signer.key_id):
        op, sp = _write_signed(sub, signer, _arch_stem(out_path, arch))
        debug("certify: signed %s manifest %s (%d pkgs)", arch, op, len(sub["packages"]))
        outputs.append((op, sp, arch))
    return outputs


def build_by_arch(manifests, probe=None, default_group=None, valid_days=None,
                  source_commit=None, approval_check=None, only_archs=None,
                  key_id=None) -> list:
    """The per-architecture common manifests :func:`certify_by_arch` signs,
    computed without signing or writing anything: ``[(arch, manifest), ...]``
    sorted by arch. *key_id* (a callable giving the signer's key id) enables the
    key-policy check; None skips it. The orchestrator uses this to compute what
    a certification would sign and compare it with what was signed.
    """
    loaded = load_build_manifests(manifests)
    only = None
    if only_archs is not None:
        only = {a.strip() for a in only_archs if a and a.strip()}
        kept = []
        for man in loaded:
            arch = bom_architecture(man)   # also enforces the one-arch invariant
            if arch in only:
                kept.append(man)
        debug("certify: scoped to %s — %d of %d manifest(s) kept",
              ", ".join(sorted(only)), len(kept), len(loaded))
        loaded = kept
    common = _prepare_common(loaded, key_id, probe, default_group,
                             valid_days, source_commit, approval_check)
    buckets = {}
    for p in common["packages"]:
        buckets.setdefault(p.get("effective_architecture") or "shared", []).append(p)
    # Every scoped arch gets a file even when its packages are gone: an empty
    # signed manifest is the revocation of that platform's entries.
    if only is not None:
        for arch in only:
            buckets.setdefault(arch, [])
    # Always emit at least the shared file so consumers/GC have a well-formed,
    # signed artifact to read even when a certification is (transiently) empty.
    if not buckets:
        buckets = {"shared": []}
    out = []
    for arch in sorted(buckets):
        sub = dict(common)
        sub["architecture"] = arch
        sub["packages"] = buckets[arch]
        out.append((arch, sub))
    return out


class DigestFile:
    """The cache of :func:`s3_probe` in a file: {key: [etag, size, sha256]} of the store
    objects hashed before. S3 sets the ETag: the same key, ETag and size are taken to be the same bytes."""

    def __init__(self, path):
        self.path, self.changed = path, False
        try:
            with open(path) as fh:
                self.entries = {k: v for k, v in json.load(fh).items()
                                if isinstance(v, list) and len(v) == 3}
        except (OSError, ValueError, AttributeError):
            self.entries = {}

    def get(self, key, etag, size):
        e = self.entries.get(key)
        return e[2] if e and e[0] == etag and e[1] == size else None

    def put(self, key, etag, size, sha256):
        self.entries[key], self.changed = [etag, size, sha256], True

    def save(self):
        if not self.changed:
            return
        import tempfile
        try:
            d = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=d, prefix=".digests-")
            try:
                with os.fdopen(fd, "w") as fh:
                    json.dump(self.entries, fh)
                os.replace(tmp, self.path)
            except BaseException:
                os.unlink(tmp)
                raise
        except OSError as exc:
            warning("certify: digest cache %s not saved: %s", self.path, exc)


def make_s3_probe(store_url, work_dir, default_arch, cache=None):
    """Build a ``probe(effective_architecture, hash)`` backed by the S3 store.

    Streams the content-addressed store object and returns its ``sha256:HEX``
    digest (computed from the *actual* bytes, so certification cannot be tricked
    by a manifest that lies about a tarball), or None when the object is absent.
    """
    from bits_helpers.publish import _normalize_s3_store
    from bits_helpers.sync import remote_from_url

    store = _normalize_s3_store(store_url)
    writer = remote_from_url(store, store, default_arch, work_dir)
    bucket = getattr(writer, "remoteStore", None) or getattr(writer, "writeStore", None)
    probe = s3_probe(writer.s3, bucket, default_arch, cache=cache)
    probe.jobs = PROBE_JOBS   # a boto3 client and DigestFile may be shared by threads
    return probe


def _s3_absent(exc):
    """Whether an S3 error says the object is not there (rather than failing)."""
    resp = getattr(exc, "response", None) or {}
    code = str((resp.get("Error") or {}).get("Code", ""))
    status = (resp.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return code in ("404", "NoSuchKey", "NotFound") or status == 404


def s3_probe(s3, bucket, default_arch, cache=None):
    """The probe of :func:`make_s3_probe` over an S3 client and bucket.

    *cache* (optional) remembers digests across runs: ``cache.get(key, etag,
    size) -> digest | None`` and ``cache.put(key, etag, size, digest)``. Store
    objects are immutable, so an object whose key, ETag and size are unchanged
    has the bytes it had; only new objects are streamed and hashed.
    """
    import hashlib
    from bits_helpers.utilities import resolve_store_path

    def probe(arch, h, tarball=None):
        prefix = resolve_store_path(arch or default_arch, h) + "/"
        key = etag = size = None
        # Prefer the exact object the manifest names, so we validate *those* bytes
        # and never hash a different tarball that happens to share the hash dir.
        if tarball:
            cand = prefix + tarball
            try:
                head = s3.head_object(Bucket=bucket, Key=cand)
                key, etag, size = cand, head.get("ETag"), head.get("ContentLength")
            except Exception as exc:
                # Only "not there" means absent. Any other error (a timeout, a
                # 5xx, throttling) must not drop the package from the signed
                # manifest as if it were gone: fail the run instead.
                if not _s3_absent(exc):
                    raise CertifyError("store check failed for %s: %s" % (cand, exc))
                key = None
        if key is None:
            try:
                listing = s3.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents", [])
            except Exception as exc:
                raise CertifyError("store list failed for %s: %s" % (prefix, exc))
            tars = [o for o in listing if o["Key"].endswith(".tar.gz")]
            # Only fall back when there is exactly one tarball: an ambiguous dir
            # must not be validated against an arbitrarily-chosen object.
            if len(tars) != 1:
                if tarball:
                    # Detail only: _prepare_common reports one summary for all the
                    # packages it drops, so this must not be a per-package warning.
                    debug("certify: named tarball %s absent under %s (found %d .tar.gz)",
                          tarball, prefix, len(tars))
                return None
            key, etag, size = tars[0]["Key"], tars[0].get("ETag"), tars[0].get("Size")
        if cache is not None and etag and size is not None:
            known = cache.get(key, etag, size)
            if known:
                return known
        digest = hashlib.sha256()
        body = s3.get_object(Bucket=bucket, Key=key)["Body"]
        try:
            for chunk in iter(lambda: body.read(1 << 20), b""):
                digest.update(chunk)
        finally:
            body.close()          # release the pooled connection on error too
        out = "sha256:" + digest.hexdigest()
        if cache is not None and etag and size is not None:
            cache.put(key, etag, size, out)
        return out

    return probe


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
    # Signer, in order of preference:
    #   --sign-via-service : the console-backend signing SERVICE (M1). No key and no
    #       gate token in CI — the CI ID token (OIDC) authenticates and the build's
    #       human pre-approval gates the signature. Tokens come from the environment.
    #   --sign-via-proxy   : the security-proxy directly (gate token, no human gate).
    #   --key              : a local private key (legacy).
    sign_proxy = None
    sign_service = None
    if getattr(args, "signViaService", False):
        url = getattr(args, "signServiceUrl", None) or os.environ.get("BITS_SIGN_SERVICE_URL")
        token = os.environ.get("BITS_SIGN_SERVICE_TOKEN")
        build_id = getattr(args, "buildId", None) or os.environ.get("BITS_BUILD_ID")
        if not url:
            parser.error("--sign-via-service requires --sign-service-url or BITS_SIGN_SERVICE_URL")
        from bits_helpers.sign_console import _check_console_url
        try:
            _check_console_url(url, False, secret=True)   # the CI ID token is sent as a bearer
        except SystemExit as exc:
            parser.error("--sign-via-service: %s" % exc)
        if not token:
            parser.error("--sign-via-service requires the CI ID token in BITS_SIGN_SERVICE_TOKEN")
        if not build_id:
            parser.error("--sign-via-service requires --build-id (the pre-approved build's pipeline id)")
        if getattr(args, "key", None):
            warning("certify: --key is ignored because --sign-via-service is set")
        # TLS to the service: trust a private CA (BITS_SIGN_SERVICE_CAFILE) or skip
        # verification (BITS_SIGN_SERVICE_INSECURE=1, testbed only). The returned
        # signature is verified against the shipped anchor regardless.
        cafile = os.environ.get("BITS_SIGN_SERVICE_CAFILE") or None
        insecure = os.environ.get("BITS_SIGN_SERVICE_INSECURE", "") == "1"
        sign_service = (url, build_id, token, cafile, insecure,
                        getattr(args, "certifier", None) or os.environ.get("GITLAB_USER_LOGIN"))
    elif getattr(args, "signViaProxy", False):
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
        parser.error("certify requires --key (or --sign-via-proxy / --sign-via-service)")
    try:
        outputs = certify_by_arch(sources, args.key, args.out, probe=probe,
                                  default_group=getattr(args, "group", None),
                                  valid_days=valid_days,
                                  source_commit=source_commit,
                                  approval_check=approval_check,
                                  only_archs=only_archs,
                                  sign_proxy=sign_proxy, sign_service=sign_service)
    except CertifyError as exc:
        parser.error(str(exc))
    finally:
        if digests is not None:
            digests.save()
    from bits_helpers.log import banner
    for out_path, sig_path, arch in outputs:
        banner("Certified %s manifest -> %s (signature: %s)", arch, out_path, sig_path)
