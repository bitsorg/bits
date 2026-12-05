# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""What `bits publish` and `bits certify` share: publishing a build from its manifest
to the stores (tarballs, the BOM and the files of a release), finding a package's
install tree, and the store URL they all take. The commands themselves are in
publish_cmd.py and certify_cmd.py."""

import os
import re
import sys
from os.path import abspath, basename, exists, join

from bits_helpers.errors import BitsError, Refused
from bits_helpers.log import debug, error, info, warning, banner
from bits_helpers.utilities import resolve_store_path

_NO_STORE = ("no store: give --remote-store, set $BITS_S3_STORE, or store.operations "
             "in a site configuration file")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _find_installroot(work_dir, architecture, package, version=None):
    """Return the path to the installed package tree.

    Prefers the ``latest`` symlink when *version* is not given.  When
    *version* is supplied the function looks for an exact match first, then
    falls back to any directory whose name starts with *version*.

    Raises ``BitsError`` when nothing is found, ``Refused`` for a name that leaves it.
    """
    base = join(abspath(work_dir), architecture)
    # FIX: normalise the joined path and verify it stays inside `base`.
    # A package name like '../../etc' would otherwise make pkg_base point
    # outside the work directory, allowing arbitrary directory traversal.
    pkg_base = os.path.normpath(join(base, package))
    if not pkg_base.startswith(base + os.sep):
        raise Refused("Package name %r escapes the work directory — path traversal rejected"
                      % package)
    if not exists(pkg_base):
        raise BitsError("No installation found for %s under %s" % (package, base))

    if version:
        # Exact match first, then prefix match.
        for entry in sorted(os.listdir(pkg_base)):
            if entry == version or entry.startswith(version + "-"):
                candidate = join(pkg_base, entry)
                if os.path.isdir(candidate):
                    return candidate
        raise BitsError("Version %s of %s not found under %s" % (version, package, pkg_base))

    latest = join(pkg_base, "latest")
    if os.path.islink(latest):
        resolved = os.path.join(pkg_base, os.readlink(latest))
        if exists(resolved):
            return resolved

    # Fall back to the lexicographically last directory.
    entries = sorted(
        e for e in os.listdir(pkg_base) if os.path.isdir(join(pkg_base, e))
    )
    if not entries:
        raise BitsError("No installed version of %s found under %s" % (package, pkg_base))
    return join(pkg_base, entries[-1])


def _load_manifest_spec(work_dir, package, version):
    """Newest build-manifest entry for *package* (optionally pinned to *version*)."""
    import glob as _glob
    import json as _json
    pats = [join(work_dir, "MANIFESTS", "bits-manifest-*.json"),
            join(work_dir, "bits-manifest-*.json")]
    files = sorted({f for p in pats for f in _glob.glob(p) if not f.endswith("latest.json")},
                   key=os.path.getmtime, reverse=True)
    for f in files:
        try:
            with open(f) as _fh:
                data = _json.load(_fh)
        except (OSError, ValueError) as exc:
            debug("publish: build manifest %s cannot be read: %s", f, exc)
            continue
        for e in data.get("packages", []):
            if e.get("package") != package:
                continue
            if version and e.get("version") not in (version, version.split("-")[0]):
                continue
            return e
    return None


def _publish_s3(package, version, architecture, work_dir, write_store, parser, dry_run=False):
    """Upload an already-built package's tarball to the S3 write store for reuse."""
    from bits_helpers.sync import remote_from_url, binary_redistributable
    e = _load_manifest_spec(work_dir, package, version)
    if not e or not e.get("hash"):
        parser.error("no built manifest entry for %s%s in %s — build it first"
                     % (package, (" " + version) if version else "", work_dir))
    # redistributable: sources|none (QGRAF, CPC, vendor EULAs …): the binary must
    # not land in a potentially world-readable store — uploading IS redistribution.
    # Skip it, matching the build-time and bulk-publish upload gates (fail closed).
    if not binary_redistributable(e):
        banner("NOT uploading %s to the S3 store: its recipe declares "
               "redistributable: %s (the licence forbids public binary "
               "redistribution). Build it locally where it is needed.",
               package, e.get("redistributable"))
        return
    spec = {"package": e["package"], "version": e.get("version"),
            "revision": e.get("revision"), "hash": e["hash"]}
    arch = e.get("effective_architecture") or architecture
    write_store = _normalize_s3_store(write_store)   # https://host/bucket -> b3://bucket
    if dry_run:
        banner("[dry-run] would publish %s-%s (%s) to %s"
               % (spec["package"], spec.get("version"), spec["hash"][:12], write_store))
        return
    banner("Publishing %s-%s to S3 store %s" % (spec["package"], spec.get("version"), write_store))
    writer = remote_from_url(write_store, write_store, arch, work_dir)
    writer.upload_symlinks_and_tarball(spec)
    info("Uploaded %s (%s) to the S3 store.", spec["package"], spec["hash"][:12])


def _newest_manifest_file(work_dir):
    """Path to the newest build manifest (bits-manifest-*.json), or None."""
    import glob as _glob
    pats = [join(work_dir, "MANIFESTS", "bits-manifest-*.json"),
            join(work_dir, "bits-manifest-*.json")]
    files = sorted({f for p in pats for f in _glob.glob(p) if not f.endswith("latest.json")},
                   key=os.path.getmtime, reverse=True)
    return files[0] if files else None


def _normalize_s3_store(url):
    """Return a write-store URL the boto3 backend understands, deriving the S3
    endpoint from an https URL when needed.

      https://<host>/[swift/v1/]<bucket>[/...]  -> b3://<bucket> (+ endpoint, path-style)
      b3://<bucket> / s3://<bucket> / rsync:...  -> passthrough
    """
    if "," in (url or ""):
        error("this command works on one store, not a list: %s", url)
        sys.exit(1)
    if (url or "").startswith("bits-store+"):
        error("this command works on the bucket with its own keys (b3://<bucket>), "
              "not through bits-store: %s", url)
        sys.exit(1)
    if url.startswith(("b3://", "s3://", "rsync:", "cvmfs://")):
        return url
    m = re.match(r"^https?://([^/]+)/(?:swift/v1/)?([^/?#]+)", url)
    if not m:
        return url
    host, bucket = m.group(1), m.group(2)
    # This bucket's endpoint (sync.s3_settings), so stores on other hosts keep theirs.
    key = "BITS_S3_%s_" % re.sub(r"[^A-Za-z0-9]", "_", bucket).upper()
    os.environ.setdefault(key + "ENDPOINT_URL", "https://%s" % host)
    os.environ.setdefault(key + "ADDRESSING_STYLE", "path")  # CERN RGW path-style
    return "b3://%s" % bucket


def _run_leaf():
    """A per-run, per-host filename so concurrent publishes never overwrite.

    ``<shorthost>-<UTC>-<rand>.json``. The random suffix makes it collision-proof
    even for two publishes on the same host within the same second; combined with
    the deterministic build_id folder, concurrent publishes land side by side.
    """
    import socket
    import datetime
    import binascii
    host = re.sub(r"[^A-Za-z0-9._-]", "_", socket.gethostname().split(".")[0]) or "host"
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    rnd = binascii.hexlify(os.urandom(4)).decode()
    return "%s-%s-%s.json" % (host, ts, rnd)


# The build-manifest fields a BOM entry carries (plus tarball and its sha256).
_BOM_FIELDS = ("package", "version", "revision", "effective_architecture",
               "hash", "commit_hash", "pkg_family", "built_by", "completed_at",
               "license", "redistributable", "view", "requires")

# How many packages are checked/uploaded at once (BITS_PUBLISH_JOBS). Each is a
# few S3 round trips (rev-index marker, HEAD of the content object), so a
# serial pass over a whole stack spends minutes waiting on the network.
_PUBLISH_JOBS = 8


def _publish_jobs():
    try:
        return max(1, min(64, int(os.environ.get("BITS_PUBLISH_JOBS") or _PUBLISH_JOBS)))
    except ValueError:
        return _PUBLISH_JOBS


def _bom_documents(published, manifest_doc, architecture, build_id):
    """``(packages, [(effective_arch, BOM)])`` for the *published* ``(entry,
    store tarball)`` pairs: the minimal BOM entries, and one BOM per architecture."""
    import getpass, socket, datetime
    from bits_helpers.checksum import checksum_file
    # completed_at is kept per package so every hash carries "when built".
    # license/redistributable are the compliance metadata: the BOM (and
    # the signed manifest merged from it) must know what may be laid
    # into a public CVMFS tree and what attribution a NOTICE file needs.
    # view/requires: what a release made later from this BOM alone (bits
    # cvmfs release) needs: the view rules and the dependency order.
    packages = []
    for e, tar in published:
        m = {k: e[k] for k in _BOM_FIELDS if k in e}
        m["tarball"] = e.get("tarball") or basename(tar)
        m["tarball_sha256"] = e.get("tarball_sha256") or checksum_file(tar)
        packages.append(m)
    try:
        _user = getpass.getuser()
    except Exception:
        # getpass raises different errors on different Python versions.
        _user = "unknown"
    # A BOM is per-platform: partition the entries by their effective
    # architecture ("shared" — noarch — is just another platform) and
    # emit one BOM per architecture, with the architecture in the file
    # name. This is the invariant that lets certification be scoped per
    # platform (a BOM pairs with exactly one common-manifest-<arch>) —
    # bits_helpers.certify.bom_architecture() refuses mixed BOMs.
    by_arch = {}
    for m in packages:
        by_arch.setdefault(m.get("effective_architecture") or "shared", []).append(m)
    provenance = {
        "build_id": build_id,
        "published_by": "%s@%s" % (_user, socket.gethostname().split(".")[0]),
        "published_at": datetime.datetime.now(datetime.timezone.utc)
                            .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "architecture": architecture,
    }
    # The CI pipeline that produced this build — the id the console's passkey
    # pre-approval is keyed on. The certify job reads it from this BOM to
    # consume that pre-approval when it signs. Absent for a local publish.
    # FUTURE(build_id-unification 2026-09-20): source_pipeline_id is CI-only
    # (empty off-CI), so CLI/external BOMs are not pre-approvable by it. Unify
    # the pre-approval anchor on the deterministic manifest build_id. KEEP this
    # until that lands. Doc: signing-authz-unified-model-2026-09-20.
    pipeline_id = os.environ.get("CI_PIPELINE_ID", "").strip()
    if pipeline_id:
        provenance["source_pipeline_id"] = pipeline_id
    # The build's CVMFS layout (release name, package paths) and what it
    # was asked to build: a release is made from these later, from the
    # BOM alone, without the build's work directory.
    for fld in ("cvmfs_templates", "requested_packages"):
        if manifest_doc.get(fld):
            provenance[fld] = manifest_doc[fld]
    return packages, [(arch, dict(provenance, effective_architecture=arch, packages=by_arch[arch]))
                      for arch in sorted(by_arch)]


def _object_writer(w):
    """Whether writer *w* can write the store's MANIFESTS/ and BUILDS/ objects: S3
    with its keys, or bits-store (create-only)."""
    return w is not None and bool(getattr(w, "writeStore", None)) and (
        getattr(w, "create_only", False) or getattr(w, "s3", None) is not None)


def _get_object(w, key):
    """The object *key* of *w*'s store as bytes (None or an error when absent)."""
    if getattr(w, "create_only", False):
        return w.get_key(key)
    return w.s3.get_object(Bucket=w.writeStore, Key=key)["Body"].read()


def _put_object(w, key, data):
    """*data* as *key* in *w*'s store: True; False when bits-store holds the name."""
    if getattr(w, "create_only", False):
        return w.put_key(key, data)
    w.s3.put_object(Bucket=w.writeStore, Key=key, Body=data)
    return True


def _archived(w):
    """Whether *w*'s S3 store has a key: True, False, or None (cannot tell; bits-store
    keeps sources apart)."""
    if getattr(w, "create_only", False) or getattr(w, "s3", None) is None:
        return None

    def has(key):
        try:
            w.s3.head_object(Bucket=w.writeStore, Key=key)
            return True
        except Exception as exc:          # pylint: disable=broad-except
            code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
            return False if code in ("404", "NoSuchKey", "NotFound") else None
    return has


def _pipeline():
    """This CI pipeline's id, and the prefix of what it names beside BOMs (pipeline_prefix)."""
    from bits_helpers.provenance import pipeline_prefix
    pid = os.environ.get("CI_PIPELINE_ID", "").strip()
    return (pid, pipeline_prefix(int(pid))) if pid.isdigit() and int(pid) > 0 else ("", "")


# Who and when: the only BOM fields a reused BOM may differ in.
_BOM_RUN_FIELDS = ("published_by", "published_at")


def _published_bom(writers, build_id, published, manifest_doc, architecture):
    """The BOMs this CI pipeline already published for this build, as
    ``[(arch, bom_dict)]``, or None to publish afresh.

    The publish job's BOM step and `bits certify` in the same job publish the
    same manifest; the second finds the first's BOMs through the pipeline's build
    index (BUILDS/by-pipeline/<pipeline>/<build_id>.json) instead of checking every
    package and uploading the BOMs again. Only the store's sha256 of each tarball
    is taken from them: the documents are made again from the local manifest
    exactly as a publish makes them, and must equal the stored ones but for who
    published them and when. Anything else in the bucket is never certified.
    """
    import json as _json
    pid = _pipeline()[0]
    w = next(iter(writers.values()), None)
    if not (pid and build_id and _object_writer(w)):
        return None

    def _get(key):
        return _json.loads(_get_object(w, key))
    try:
        index = _get("BUILDS/by-pipeline/%s/%s.json" % (pid, build_id))
        keys = index.get("keys") or []
        if index.get("build_id") != build_id or not keys:
            return None
        stored = []
        for key in keys:
            if not str(key).startswith("MANIFESTS/%s/" % build_id):
                return None
            stored.append(_get(key))
        sha = {}
        for doc in stored:
            for p in doc.get("packages") or []:
                if not (isinstance(p, dict) and p.get("hash") and p.get("tarball_sha256")):
                    return None
                sha.setdefault(p["hash"], p["tarball_sha256"])
        if set(sha) != {e.get("hash") for e, _tar in published}:
            raise ValueError("other packages")
        _pkgs, mine = _bom_documents([(dict(e, tarball_sha256=sha[e["hash"]]), tar)
                                      for e, tar in published],
                                     manifest_doc, architecture, build_id)

        def _same(a, b):
            return ({k: v for k, v in a.items() if k not in _BOM_RUN_FIELDS}
                    == {k: v for k, v in b.items() if k not in _BOM_RUN_FIELDS})
        if len(stored) != len(mine) or not all(
                isinstance(d, dict) and _same(d, m) for d, (_a, m) in zip(stored, mine)):
            raise ValueError("not this publish's")
    except Exception as exc:  # pylint: disable=broad-except
        debug("pipeline %s: no BOM to reuse for %s (%s); publishing afresh", pid, build_id, exc)
        return None
    return [(a, d) for (a, _m), d in zip(mine, stored)]


def _publish_from_manifest(architecture, work_dir, store_url, parser, manifest=None, dry_run=False,
                           reuse_pipeline_bom=False):
    """Bulk-upload every built package in a manifest to the S3 store.

    *manifest* is a manifest file path, or 'latest'/None to use the newest under
    WORKDIR/MANIFESTS. With *dry_run*, list what would be uploaded and touch no
    network (no credentials needed). With *reuse_pipeline_bom* (`bits certify`),
    the BOMs this CI pipeline's publish step already wrote for the same packages
    are returned instead of publishing again.
    """
    import json as _json
    from bits_helpers.sync import remote_from_url
    if manifest and manifest != "latest":
        man = os.path.abspath(os.path.expanduser(manifest))
        if not os.path.isfile(man):
            parser.error("manifest file not found: %s" % man)
    else:
        man = _newest_manifest_file(work_dir)
        if not man:
            parser.error("no build manifest under %s — build something first, "
                         "or pass a path to --from-manifest" % work_dir)
    try:
        with open(man) as _fh:
            manifest_doc = _json.load(_fh)
        entries = manifest_doc.get("packages", [])
    except Exception as exc:
        parser.error("could not read manifest %s: %s" % (man, exc))
    # The build's own architecture, not the publishing host's: it is what the
    # BOMs record and the fallback for entries without an effective one.
    architecture = manifest_doc.get("architecture") or architecture
    if not entries:
        parser.error("no packages listed in manifest %s" % man)
    # bits-store as it is (the job's token); else the bucket with its own keys
    write_store = store_url if str(store_url).startswith("bits-store+") else _normalize_s3_store(store_url)
    from bits_helpers.checksum import checksum_file
    import glob as _glob

    from bits_helpers.utilities import tarball_name

    def _store_tarball(arch, entry):
        """The local store tarball for *entry*, chosen by NAME — not by glob order.

        A hash directory can legitimately hold more than one tarball: the upload
        HEAD-skip is keyed on hash AND file name, so a hash that was once uploaded
        under two revision labels keeps both (see build.py). Returning glob()[0]
        therefore picked an arbitrary one, while sync.py uploads the object named
        from ver_rev(spec) — so the BOM could record the checksum of one file while
        the store received the other. That is a manifest/store sha256 mismatch
        produced by a single, consistent build, and `bits sign` rejects it
        (fail-closed: it cannot tell that apart from tampering). Two publishes of
        the same build could even disagree with each other, since glob order is not
        guaranteed.

        Select the exact name the upload will send. If it is missing, fall back to
        a SORTED pick so at least two runs agree, and say so.
        """
        h = entry.get("hash") or ""
        sdir = os.path.join(work_dir, resolve_store_path(arch, h))
        if not os.path.isdir(sdir):
            return None
        spec = {"package":  entry.get("package", ""),
                "version":  entry.get("version"),
                "revision": entry.get("revision")}
        want = tarball_name(spec, arch)
        path = os.path.join(sdir, want)
        if os.path.isfile(path):
            others = sorted(os.path.basename(t)
                            for t in _glob.glob(os.path.join(sdir, "*.tar.gz"))
                            if os.path.basename(t) != want)
            if others:
                debug("%s %s: hash dir also holds %s; publishing %s (the name the "
                      "upload writes)", spec["package"], h[:12], ", ".join(others), want)
            return path
        tars = sorted(_glob.glob(os.path.join(sdir, "*.tar.gz")))
        if tars:
            warning("  %s %s: no tarball named %s — falling back to %s. The BOM will "
                    "record that file's checksum, so verify it matches the store.",
                    spec["package"], h[:12], want, os.path.basename(tars[0]))
        return tars[0] if tars else None

    banner("%s from %s to %s",
           "[dry-run] would publish" if dry_run else "Publishing", basename(man), write_store)
    writers = {}
    done = set()
    published = []      # (entry, store-tarball-path) actually/would-be uploaded
    jobs = []           # (n, entry, arch, tarball, spec) to check/upload
    n = ok = 0
    for e in entries:
        h = e.get("hash")
        pkg = e.get("package", "")
        if not h or h in done:
            continue
        done.add(h)
        # defaults-* are config pseudo-packages: not reusable artifacts, and their
        # content/metadata can leak environment specifics. Never publish them.
        if pkg.startswith("defaults"):
            debug("skip config package %s", pkg)
            continue
        # redistributable: sources|none — the binary must not be uploaded to
        # the (possibly world-readable) store, and consequently never enters
        # the BOM either: what is not in the store cannot be certified or
        # reused. Parsed with the gates' own parser, so legacy booleans in old
        # manifests keep working (false == none).
        from bits_helpers.sync import redistributable_forms
        if "redistributable" in e and \
           "binaries" not in redistributable_forms(e.get("redistributable")):
            info("  skip %s — redistributable: %s (licence forbids binary "
                 "redistribution)", pkg, e.get("redistributable"))
            continue
        arch = e.get("effective_architecture") or architecture
        tar = _store_tarball(arch, e)
        # Only packages with a content-addressed store tarball can be uploaded.
        if not tar:
            warning("  skip %s %s — no local store tarball", pkg, h[:12])
            continue
        n += 1
        if dry_run:
            info("  [%d] %s %s %s", n, pkg, h[:12], basename(tar))
            ok += 1
            published.append((e, tar))
            continue
        if arch not in writers:
            writers[arch] = remote_from_url(write_store, write_store, arch, work_dir)
        jobs.append((n, e, arch, tar, {"package": pkg, "version": e.get("version"),
                                       "revision": e.get("revision"), "hash": h}))

    if jobs and reuse_pipeline_bom:
        from bits_helpers.provenance import build_id_from_manifest
        _bid = build_id_from_manifest(manifest_doc)
        _reused = _published_bom(writers, _bid, [(j[1], j[3]) for j in jobs],
                                 manifest_doc, architecture)
        if _reused is not None:
            banner("Using the BOM this pipeline already published for %s (%d package(s))",
                   _bid, len(jobs))
            return _bid, _reused, _system_from_manifest(manifest_doc)

    def _upload(job):
        _n, _e, _arch, _tar, _spec = job
        writers[_arch].upload_symlinks_and_tarball(_spec)

    # Independent per-package store checks/uploads, a few at a time; the BOM is
    # still assembled in manifest order, so it does not depend on which finished
    # first.
    from concurrent.futures import ThreadPoolExecutor, as_completed
    done_ok = {}
    failed = []                            # the packages named in the final error
    if jobs:
        pool = ThreadPoolExecutor(max_workers=min(_publish_jobs(), len(jobs)))
        futures = {}
        try:
            futures.update({pool.submit(_upload, j): j for j in jobs})
            for fut in as_completed(futures):
                _n, _e, _arch, _tar, _spec = futures[fut]
                try:
                    fut.result()
                except Exception as exc:  # pylint: disable=broad-except
                    error("  FAILED %s (%s): %s", _spec["package"], _spec["hash"][:12], exc)
                    failed.append(_spec["package"])
                    continue
                # The upload path records the sha256 of the object actually in
                # the store (kept-as-found or freshly uploaded). It overrides
                # whatever the build manifest recorded: the store object is
                # authoritative, and the build's locally-packed bytes may
                # legitimately differ (.tar.gz is not byte-reproducible). The BOM
                # below must describe the stored bytes or `bits sign` rejects it.
                if _spec.get("store_tarball_sha256"):
                    _e = dict(_e, tarball_sha256=_spec["store_tarball_sha256"])
                done_ok[_n] = (_e, _tar)
                info("  [%d/%d] %s %s", len(done_ok), len(jobs), _spec["package"],
                     _spec["hash"][:12])
        except BaseException:
            # Ctrl-C, or a writer giving up (SystemExit): stop at once, not after
            # the rest of the queue.
            for f in futures:
                f.cancel()                    # (cancel_futures needs Python 3.9)
            pool.shutdown(wait=False)
            raise
        pool.shutdown(wait=True)
    ok += len(done_ok)
    published.extend(done_ok[k] for k in sorted(done_ok))

    # Upload a MINIMAL BOM manifest under MANIFESTS/ (trust-relevant fields only;
    # drop variables/patches/source_checksums, which bloat it and can leak config)
    # so a CI job can fetch and sign it. Fill tarball/tarball_sha256 from the
    # uploaded store tarball when the build manifest did not record them.
    # Only emit the BOM when every candidate uploaded: a partial publish must not
    # produce a manifest that certification would treat as a complete build.
    build_id = bom = None
    if not dry_run and ok == n:
        w = next(iter(writers.values()), None)
        if _object_writer(w):
            from bits_helpers.provenance import build_id_from_manifest
            import tempfile as _tf
            # Canonical, deterministic build_id (same id the build itself used):
            # <label>-<digest> over the full package set. Two hosts building the
            # same release agree on it, so it names the release in the bucket.
            build_id = build_id_from_manifest(manifest_doc) or "unknown"
            _pipeline_id, _pre = _pipeline()
            leaf = _pre + _run_leaf()          # a pipeline's files are named for it
            packages, docs = _bom_documents(published, manifest_doc, architecture, build_id)
            bom = []                    # [(effective_arch, bom_dict), ...]
            # bits-store keeps what it has: a retry of this pipeline takes the BOMs its
            # record names, if they describe this build; it cannot write others.
            _create_only = getattr(w, "create_only", False)
            if _create_only and _pipeline_id:
                _index = "BUILDS/by-pipeline/%s/%s.json" % (_pipeline_id, build_id)
                try:
                    _recorded = _get_object(w, _index) is not None
                except Exception as exc:  # pylint: disable=broad-except
                    raise BitsError("cannot read %s through %s (the job's store token?): %s"
                                    % (_index, write_store, exc)) from exc
                if _recorded:
                    _kept = _published_bom(writers, build_id, published, manifest_doc, architecture)
                    if _kept is None:
                        raise Refused(
                            "pipeline %s recorded build %s with BOMs that are not this build's, "
                            "or could not be read (%s): bits-store keeps them, so this publish "
                            "stops" % (_pipeline_id, build_id, _index))
                    banner("Using the BOM this pipeline already published for %s", build_id)
                    return build_id, _kept, _system_from_manifest(manifest_doc)
            _stem = leaf[:-len(".json")]
            # One temp dir for ALL per-arch BOMs, removed when done (the
            # previous mkdtemp-per-arch was never cleaned up and leaked one
            # directory per architecture per publish). A BOM upload failure is
            # a PUBLISH failure: continuing would leave S3 with a partial arch
            # set and open a certification MR for a mismatched subset.
            _bomdir = _tf.mkdtemp(prefix="bits-bom-")
            _bom_failed = None
            try:
                for _arch, doc in docs:
                    arch_leaf = "%s.%s.json" % (_stem, _arch)
                    tmp = os.path.join(_bomdir, arch_leaf)
                    with open(tmp, "w") as fh:
                        _json.dump(doc, fh, indent=1)
                    # Folder per release (identify the build) + unique leaf per
                    # run (concurrent publishes never clobber each other).
                    key = "MANIFESTS/%s/%s" % (build_id, arch_leaf)
                    try:
                        if not _create_only:
                            w.s3.upload_file(tmp, w.writeStore, key)
                        else:
                            with open(tmp, "rb") as _fh:
                                if not w.put_key(key, _fh.read()):
                                    raise RuntimeError("%s is there already" % key)
                        info("Manifest (minimal BOM, %d pkgs, %s, build_id=%s) -> %s/%s",
                             len(doc["packages"]), _arch, build_id, w.writeStore, key)
                        bom.append((_arch, doc))
                    except Exception as exc:
                        error("manifest upload failed for %s: %s", _arch, exc)
                        _bom_failed = _arch
                        break
            finally:
                import shutil as _shutil
                _shutil.rmtree(_bomdir, ignore_errors=True)
            if _bom_failed is not None:
                raise BitsError("BOM upload failed for architecture %s — aborting the "
                                "publish (no certification MR will be opened; already-"
                                "uploaded BOMs of this run remain and are harmless: "
                                "certification is scoped per architecture and a re-run "
                                "supersedes them)" % _bom_failed)
            # NOTICE + LICENSE-SOURCE-OFFER.txt (+ SBOMs) next to the release's BOMs:
            # attribution and the GPL source offer are discharged mechanically
            # from the FULL manifest entries (which carry license,
            # redistributable and the source archives' store paths).
            # Best-effort — a compliance-file failure never fails a publish.
            # The SBOMs describe the stored objects: their sha256 is the one the
            # BOM (and so the signed manifest) records, not the local build's.
            # They list what was published plus, marked, what the licence keeps
            # out; a package skipped for having no tarball is not in the release.
            from bits_helpers.sync import redistributable_forms as _forms
            _stored = {m["hash"]: m.get("tarball_sha256") for m in packages if m.get("hash")}
            _sbom_manifest = dict(manifest_doc, build_id=build_id, packages=[
                dict(x, tarball_sha256=_stored[x["hash"]]) if x.get("hash") in _stored else x
                for x in entries if isinstance(x, dict) and (
                    x.get("hash") in _stored
                    or "binaries" not in _forms(x.get("redistributable", "all")))])
            from bits_helpers.notice import upload_release_compliance
            _compliance = upload_release_compliance(getattr(w, "s3", None), w.writeStore,
                                                    build_id, entries,
                                                    store_url=store_url, manifest=_sbom_manifest,
                                                    put=(lambda k, b: _put_object(w, k, b)),
                                                    prefix=_pre, archived=_archived(w))
            # Found again by the pipeline that made it: bits cvmfs release --pipeline.
            # One file per build (a pipeline may build several platforms), outside
            # MANIFESTS/ so the tools that read every BOM there do not see it.
            if _pipeline_id:
                _index = "BUILDS/by-pipeline/%s/%s.json" % (_pipeline_id, build_id)
                try:
                    if not _put_object(w, _index, _json.dumps({
                            "build_id": build_id,
                            "compliance_files": bool(_compliance),   # NOTICE, source offer
                            "keys": ["MANIFESTS/%s/%s.%s.json" % (build_id, _stem, _a)
                                     for _a, _d in bom]}, indent=1).encode()):
                        # another publish of this pipeline recorded it first: take its BOMs
                        bom = _published_bom(writers, build_id, published, manifest_doc, architecture)
                        if bom is None:
                            error("pipeline %s recorded build %s first, with BOMs that are not "
                                  "this build's or could not be read (%s)", _pipeline_id, build_id, _index)
                            # sys.exit, not a BitsError: the handler below would turn
                            # that into a warning and the publish would pass.
                            sys.exit(1)
                except Exception as exc:
                    warning("could not record %s (bits cvmfs release --pipeline "
                            "will not find this build): %s", _index, exc)

    banner("%s %d package(s) to %s",
           "[dry-run] would publish" if dry_run else "Published", ok, write_store)
    if not dry_run and n and ok != n:
        names = sorted(failed, key=str.lower)
        more = " and %d more" % (len(names) - 5) if len(names) > 5 else ""
        raise BitsError("publish: %d of %d package(s) not uploaded to %s: %s%s"
                        % (n - ok, n, write_store, ", ".join(names[:5]) or "?", more),
                        hint="This run wrote no BOM manifest: a partial publish is "
                             "not a build that can be certified.")
    if dry_run or not bom:
        return None
    return build_id, bom, _system_from_manifest(manifest_doc)


def _system_from_manifest(manifest_doc):
    """Return the defaults ``system:`` block for this build (non-hashed policy).

    Prefer a ``system`` snapshot recorded in the manifest; else load it live from
    the build's ``config_dir`` + ``defaults`` (works on the build host without a
    rebuild). Returns {} when unavailable. Used to default publish/certify knobs
    (certify_group, console_url) from the community's defaults.
    """
    if isinstance(manifest_doc.get("system"), dict):
        return manifest_doc["system"]
    cfg = manifest_doc.get("config_dir")
    defs = manifest_doc.get("defaults") or []
    if not cfg or not os.path.isdir(cfg):
        return {}
    try:
        from bits_helpers.defaults import readDefaults
        meta, _ = readDefaults(cfg, defs, lambda _m: None, None)
        sysd = meta.get("system")
        return sysd if isinstance(sysd, dict) else {}
    except Exception as exc:
        debug("publish: the defaults in %s could not be read: %s", cfg, exc)
        return {}


# ---------------------------------------------------------------------------
# Main publish entry point
# ---------------------------------------------------------------------------
