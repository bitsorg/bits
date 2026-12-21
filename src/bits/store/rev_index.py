# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Revision index for the content-addressed store.

Once the S3 store keeps only hash-keyed tarballs and no version links, the
revision counter can no longer scan ``TARS/<arch>/<pkg>/`` to learn which
``(version, revision)`` labels already exist and which hash each maps to. This
module provides that ``(version -> {revision -> hash})`` map from two sources:

1. the signed **common manifest** (primary, certified) — bits already fetches it
   for signed reuse, and each entry carries ``package/version/revision/
   effective_architecture/hash``; and
2. a **rev-index of write-once markers** (supplement, for uncertified rebuilds):

       MANIFESTS/rev-index/<arch>/<pkg>/<version>-<revision>    (body = hash)

   One tiny object per revision, PUT once by the producer (HEAD-skip), never
   mutated and never a symlink — so it has neither the pointer-consistency nor
   the read-modify-write race of the old version links. Reads are scoped by a
   ``<version>-`` prefix, so the ``<version>-<revision>`` split is unambiguous
   even though versions may contain ``-``.

This module is pure (no S3, no filesystem). The S3 list/get/put and the revision
counter wiring live in sync.py / build/run.py respectively.
"""

import re
import datetime

REV_INDEX_ROOT = "MANIFESTS/rev-index"

# Revision labels are numeric, local-numeric, or a 40-character content hash.
# Keep this pattern shared with filename/cache parsing so every store path
# accepts the same revision vocabulary.
REVISION_TOKEN_PATTERN = r"(?:[0-9]+|local[0-9]+|[0-9a-fA-F]{40})"
_REVISION_RE = re.compile(REVISION_TOKEN_PATTERN)

# Anything else after the "<version>-" prefix is not a revision
# (e.g. a hyphenated *sibling* version whose own marker shares the prefix, or a
# nested sub-path), and must be rejected so the prefix LIST cannot leak entries
# from a different version into (version -> {revision -> hash}).


def fixed_label_taken(package, version, revision, recorded, this_hash):
  """The message for a fixed revision label that already names another package."""
  if not revision:                     # no_revision: the version alone is the label
    return ("%s %s already names %s in the store; this build is %s. A changed package "
            "with no_revision needs a new version." % (package, version, recorded, this_hash))
  return ("%s %s-%s already names %s in the store; this build is %s. A changed "
          "package needs a new force_revision or version."
          % (package, version, revision, recorded, this_hash))


def label_unrecorded(package, version, why):
  """The message for a no_revision build whose version the store did not record."""
  return ("%s %s: no_revision, but the store could not record which build the version "
          "names (%s); not uploaded." % (package, version, why))


def marker_prefix(arch, package, version):
  """S3 key prefix under which all revision markers for (arch, pkg, version) live.

  Ending in ``<version>-`` makes the trailing revision unambiguous on read even
  when *version* itself contains ``-`` (e.g. ``v14.2.0-alice2``).
  """
  return "{root}/{arch}/{pkg}/{ver}-".format(
      root=REV_INDEX_ROOT, arch=arch, pkg=package, ver=version)


def marker_key(arch, package, version, revision):
  """Full S3 key of the marker for one (arch, pkg, version, revision). An empty
  revision (no_revision) is the version's own key, outside its revisions' prefix:
  readers of ``<version>-<revision>`` markers never see it."""
  if str(revision) == "":
    return marker_prefix(arch, package, version)[:-1]
  return marker_prefix(arch, package, version) + str(revision)


def marker_selected(key, packages=None, versions=None):
  """Is *key* a marker (``MANIFESTS/rev-index/<arch>/<pkg>/<ver>-<rev>``, or ``<ver>``
  with no revision) of one of *packages* and *versions* (each: any, when empty)?"""
  parts = key.split("/")
  return len(parts) == 5 and (not packages or parts[3] in packages) and (
      not versions or any(parts[4] == v or parts[4].startswith(v + "-")
                          and _REVISION_RE.fullmatch(parts[4][len(v) + 1:]) for v in versions))


def stale_markers(markers, stored_names, days, now):
  """``{key: size}`` of the markers in *markers* (``(key, size, last_modified)``) that
  are older than *days* and name no stored tarball: no ``<pkg>-<ver-rev>.<arch>.tar.gz``
  in *stored_names*, the content objects' basenames. A build that claimed a revision
  and then failed; the age spares one still building."""
  cutoff = now - datetime.timedelta(days=days)
  out = {}
  for key, size, last_modified in markers:
    parts = key.split("/")              # MANIFESTS / rev-index / <arch> / <pkg> / <ver-rev>
    if len(parts) != 5 or last_modified is None or last_modified >= cutoff:
      continue
    arch, pkg, verrev = parts[2:]
    if "%s-%s.%s.tar.gz" % (pkg, verrev, arch) not in stored_names:
      out[key] = size
  return out


def revision_of(key, arch, package, version):
  """Return the revision encoded in *key*, or None if *key* is not such a marker.

  The revision is exactly the part after the ``<version>-`` prefix and must be a
  valid revision token (numeric, local-numeric, or 40-character hash). This
  rejects both nested sub-paths (which contain ``/``) and hyphenated *sibling* versions whose markers
  share the ``<version>-`` prefix (e.g. ``v14.2.0-alice2-3`` when listing
  ``v14.2.0``), so a prefix LIST never leaks another version's revisions in.
  """
  prefix = marker_prefix(arch, package, version)
  if not key.startswith(prefix):
    return None
  rev = key[len(prefix):]
  return rev if _REVISION_RE.fullmatch(rev) else None


def manifest_records(entries, package, version, arch):
  """``[(revision, hash), …]`` for (package, version, arch) from manifest entries.

  *entries* is the ``packages`` list of a loaded common manifest (dicts). Only
  entries matching the package, version and effective_architecture are kept, and
  only those carrying both a revision and a hash.

  A LIST of pairs, not a ``{revision: hash}`` map: revision -> hash is **not
  injective**. ``merge_common_manifest`` dedups by ``(arch, hash)``, so one
  certified manifest legitimately holds several entries for the same
  ``(package, version, revision)`` with DIFFERENT hashes — e.g. revision 1 built
  before and after a recipe change. Collapsing them into a map silently dropped
  all but the last, so the counter could miss the hash it was about to reuse,
  mark that revision "busy", assign a fresh revision, and then still unpack the
  old revision's tarball into the new revision's directory.
  """
  out = []
  seen = set()
  for e in entries or ():
    if not isinstance(e, dict):
      continue
    if (e.get("package") == package and e.get("version") == version
            and (e.get("effective_architecture") or "") == arch):
      rev, h = e.get("revision"), e.get("hash")
      if rev and h and (str(rev), h) not in seen:
        seen.add((str(rev), h))
        out.append((str(rev), h))
  return out


def revision_from_tarball(name, package, version, arch):
  """Return the revision encoded in a content-object file *name*, else None.

  Content objects are stored as ``TARS/<arch>/store/<h2>/<hash>/<pkg>-<ver>-<rev>.<arch>.tar.gz``,
  so the object's own NAME records which revision the uploader assigned to that
  hash. That is the authoritative ``hash -> revision`` direction.

  The rev-index markers record the opposite direction (``revision -> hash``) and
  are write-once, so they cannot represent a revision that legitimately carries
  two hashes. Only the object name can answer "what revision is *my* hash?".

  Note the uploader's HEAD-skip is keyed on the full object key — hash AND file
  name — so a hash dir can hold more than one revision label if the same content
  was ever uploaded under two. Callers must therefore pick deterministically (see
  ``build_revision._store_revision_records``, which takes the lowest).

  A revision-less name (``force_revision=""``) yields ``""``.
  """
  m = re.fullmatch(
      r"{pkg}-{ver}(?:-({revision}))?\.{arch}\.tar\.gz".format(
          pkg=re.escape(package), ver=re.escape(version),
          revision=REVISION_TOKEN_PATTERN, arch=re.escape(arch)),
      name)
  if not m:
    return None
  return m.group(1) or ""


def merge_records(manifest_recs, marker_recs):
  """Union of the manifest pairs and the marker map -> ``[(revision, hash), …]``.

  *manifest_recs* is a list of ``(revision, hash)`` pairs (see
  :func:`manifest_records`); *marker_recs* is the ``{revision: hash}`` map read
  from the rev-index markers (write-once, so one hash per revision there).

  Both are UNIONED rather than one overwriting the other: a revision may legally
  carry several hashes (a rebuild after a recipe change), and the counter must
  see every ``(revision, hash)`` pair so it can spot the one it is about to
  reuse. Manifest pairs come first (certified, preferred on equal footing);
  duplicates are dropped.
  """
  out, seen = [], set()
  for rev, h in (manifest_recs or ()):
    if (str(rev), h) not in seen:
      seen.add((str(rev), h))
      out.append((str(rev), h))
  for rev, h in (marker_recs or {}).items():
    if (str(rev), h) not in seen:
      seen.add((str(rev), h))
      out.append((str(rev), h))
  return out
