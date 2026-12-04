# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""bits compliance — audit recipe licence metadata and the binary store.

Summarises the licence-compliance state in one command:

  * RECIPES — scan a recipe directory's YAML front-matter: how many carry a
    ``license:``, which are missing it, which still use unverified custom ids
    (``LicenseRef-*``), and which declare ``redistributable: false`` (the CVMFS
    exclusion list — see compliance.md in the workspace / docs).

  * STORE — probe whether the S3 store is anonymously readable (a "no
    redistribution" licence covers BOTH source and binaries, so a restricted
    object in a world-readable bucket is public redistribution regardless of
    any CVMFS gate), then walk the per-build BOMs under ``MANIFESTS/`` and the
    signed ``common-manifest-*`` files and report every stored / certified
    package whose CURRENT recipe flags it ``redistributable: false``.

Exit status: 0 = no issues, 1 = issues found (missing licences or restricted
packages exposed), so the command can gate CI. Read-only: audits, never fixes.
"""

import json
import os
import re
import urllib.request

from bits_helpers.errors import BitsError
from bits_helpers.log import banner, debug, error, info, warning
from bits_helpers.paths import recipe_files
from bits_helpers import site
import argparse
from bits_helpers.args_common import _RetiredAction

# Front-matter keys read from each recipe. Values may be quoted (the header
# auto-quoting writes them back quoted); strip one level of quotes.
_KEY_RE = re.compile(
    r"^(package|license|redistributable|provides_repository):[ \t]*(.*?)[ \t]*$",
    re.M)


def _recipe_meta(path):
    """Return {package, license, redistributable} parsed from a recipe header.

    Only the YAML front-matter (up to the first column-0 ``---``) is scanned,
    so a ``license:`` in the shell body can never shadow the metadata. Regex
    (not YAML) on purpose: the audit must not crash on the one recipe with an
    exotic header, and these three keys are single-line scalars by convention.
    """
    header = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.rstrip("\n") == "---":
                break
            header.append(line)
    meta = {}
    for key, val in _KEY_RE.findall("".join(header)):
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        meta.setdefault(key, val)
    return meta


def scan_recipes(recipes_dir):
    """Scan *recipes_dir* for ``*.sh`` recipes; return the audit dict.

    ``restricted`` lists packages whose BINARIES may not be redistributed
    (``redistributable: sources|none`` — the store/CVMFS exclusion list);
    ``restricted_sources`` those whose SOURCE archives may not
    (``binaries|none``). One enum key covers both forms.
    """
    from bits_helpers.sync import redistributable_forms
    out = {"total": 0, "missing_license": [], "licenseref": [],
           "noassertion": [], "restricted": [], "restricted_sources": [],
           "by_package": {}}
    for path in recipe_files(recipes_dir, include_defaults=True, strict=True):
        name = os.path.relpath(path, recipes_dir)
        meta = _recipe_meta(path)
        pkg = meta.get("package")
        if not pkg:
            continue                      # not a recipe (helper script)
        out["total"] += 1
        lic = meta.get("license", "")
        out["by_package"][pkg.lower()] = {"license": lic, "recipe": name}
        # defaults-* are config pseudo-packages and repository providers are
        # meta-recipes pointing at a recipe repo: never published, licence-free.
        if not lic and not pkg.startswith("defaults") \
           and not meta.get("provides_repository"):
            out["missing_license"].append(name)
        if lic.startswith("LicenseRef-"):
            out["licenseref"].append("%s (%s)" % (name, lic))
        if lic == "NOASSERTION":
            out["noassertion"].append(name)
        if "redistributable" in meta:
            forms = redistributable_forms(meta["redistributable"])
            if "binaries" not in forms:
                out["restricted"].append(pkg)
                out["by_package"][pkg.lower()]["restricted"] = True
            if "sources" not in forms:
                out["restricted_sources"].append(pkg)
    return out


def resolve_group_specs(args, parser):
    """Resolve the dependency closure of ``args.packages`` for a group.

    Follows the exact repository-discovery path of ``bits build`` (and
    ``bits deps``): the primary config dir, the defaults profile, always-on
    providers (bits-providers) and repository providers discovered iteratively
    along the dependency walk. Returns ``(specs, system_pkgs, config_paths)``
    where *specs* maps every package in the closure to its resolved spec —
    conditional requires (``pkg:(?var)`` / arch gates) already evaluated for
    the selected --defaults/--architecture.
    """
    from bits_helpers.cmd import credential_free_env, getstatusoutput
    from bits_helpers.repo_provider import (
        fetch_repo_providers_iteratively, load_always_on_providers)
    from bits_helpers.defaults import parseDefaults, readDefaults, validateDefaults
    from bits_helpers.packages import getPackageList
    from bits_helpers.paths import getConfigPaths
    from bits_helpers.matchers import resolve_variables

    config_dir = os.path.abspath(args.configDir)

    def defaultsReader():
        meta, body = readDefaults(config_dir, args.defaults, parser.error,
                                  args.architecture)
        meta["variables"] = resolve_variables(meta.get("variables"), {},
                                              args.architecture, args.defaults)
        return meta, body

    err, overrides, taps, defaultsMeta = parseDefaults(args.disable,
                                                       defaultsReader, debug)
    if err:
        parser.error(err)

    work_dir = getattr(args, "workDir", None) or os.environ.get(
        "BITS_WORK_DIR", "sw")
    prov = dict(
        config_dir        = config_dir,
        work_dir          = work_dir,
        reference_sources = getattr(args, "referenceSources", None)
                            or os.path.join(work_dir, "MIRROR"),
        fetch_repos       = getattr(args, "fetchRepos", True),
        taps              = taps,
        provider_policy   = getattr(args, "provider_policy", {}) or {},
    )
    always_on = load_always_on_providers(
        bits_providers=getattr(args, "bits_providers", None),
        overrides=overrides, defaults=args.defaults,
        default_vars=defaultsMeta.get("variables"), **prov)
    provider_dirs = fetch_repo_providers_iteratively(
        packages     = list(args.packages)
                       + list(defaultsMeta.get("requires", []))
                       + list(defaultsMeta.get("build_requires", [])),
        overrides    = overrides,
        defaults     = args.defaults,
        default_vars = defaultsMeta.get("variables"),
        **prov)
    provider_dirs.update(always_on)

    def performCheck(pkg, cmd):
        return getstatusoutput(cmd, env=credential_free_env())   # recipe code: no tokens

    specs = {}
    system_pkgs, _own, failed, _valid = getPackageList(
        packages                = list(args.packages),
        specs                   = specs,
        configDir               = config_dir,
        preferSystem            = False,
        noSystem                = None,
        architecture            = args.architecture,
        disable                 = args.disable,
        defaults                = args.defaults,
        performPreferCheck      = performCheck,
        performRequirementCheck = performCheck,
        performValidateDefaults = lambda spec: validateDefaults(spec, args.defaults),
        overrides               = overrides,
        taps                    = taps,
        log                     = debug,
        provider_dirs           = provider_dirs,
        defaults_meta           = defaultsMeta)
    if failed:
        warning("compliance: could not resolve: %s", ", ".join(sorted(failed)))
    return specs, system_pkgs, getConfigPaths(config_dir)


def scan_specs(specs):
    """Audit a resolved dependency closure — same classification as
    ``scan_recipes``, but over discovery-resolved specs, so the result covers
    exactly the packages of the selected group (conditionals evaluated,
    first-repo-wins already applied)."""
    from bits_helpers.sync import redistributable_forms
    out = {"total": 0, "missing_license": [], "licenseref": [],
           "noassertion": [], "restricted": [], "restricted_sources": [],
           "by_package": {}}
    for pkg in sorted(specs):
        spec = specs[pkg]
        name = "%s.sh" % pkg.lower()
        out["total"] += 1
        lic = str(spec.get("license") or "")
        out["by_package"][pkg.lower()] = {"license": lic, "recipe": name}
        # defaults-* are config pseudo-packages; repository providers are
        # meta-recipes pointing at a recipe repo — neither is published.
        if not lic and not pkg.startswith("defaults") \
           and not spec.get("provides_repository"):
            out["missing_license"].append(name)
        if lic.startswith("LicenseRef-"):
            out["licenseref"].append("%s (%s)" % (name, lic))
        if lic == "NOASSERTION":
            out["noassertion"].append(name)
        if "redistributable" in spec:
            forms = redistributable_forms(spec.get("redistributable"))
            if "binaries" not in forms:
                out["restricted"].append(pkg)
                out["by_package"][pkg.lower()]["restricted"] = True
            if "sources" not in forms:
                out["restricted_sources"].append(pkg)
    return out


def _anonymous_store_access(endpoint, bucket):
    """True when the bucket answers an UNAUTHENTICATED listing request."""
    url = "%s/%s/?max-keys=1" % ((endpoint or "https://s3.amazonaws.com").rstrip("/"), bucket)   # boto3's default
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            return resp.status == 200 and b"ListBucketResult" in resp.read(4096)
    except Exception as exc:              # pylint: disable=broad-except
        debug("compliance: anonymous probe failed (%s) — treating as private", exc)
        return False


def _s3_client(store_url):
    """Return ``(s3, bucket, endpoint)`` for *store_url*.

    Uses the standard credential chain (env / ~/.bits/s3keys) when available;
    with NO credentials it degrades to an UNSIGNED client — an audit must be
    runnable from anywhere, and anonymous access working at all is itself one
    of the findings (it means the bucket is world-readable).
    """
    import boto3
    from botocore import UNSIGNED
    from botocore.client import Config
    from bits_helpers.publish import _normalize_s3_store
    from bits_helpers.sync import resolve_and_export_s3_config, s3_settings
    store = _normalize_s3_store(store_url)
    bucket = store.split("://", 1)[-1].strip("/")
    resolve_and_export_s3_config()
    settings = s3_settings(bucket)          # this bucket's, else the run's
    endpoint = settings["endpoint"] or os.environ.get(
        "BITS_S3_ENDPOINT_URL") or site.get("store.s3_endpoint")
    style = settings["addressing_style"] or "path"
    keys = {}
    if settings["access_key"] and settings["secret_key"]:
        cfg = Config(s3={"addressing_style": style})
        keys = {"aws_access_key_id": settings["access_key"],
                "aws_secret_access_key": settings["secret_key"]}
        if settings["session_token"]:
            keys["aws_session_token"] = settings["session_token"]
    else:
        info("no S3 credentials found — auditing anonymously")
        cfg = Config(signature_version=UNSIGNED, s3={"addressing_style": style})
    return boto3.client("s3", endpoint_url=endpoint, config=cfg, **keys), bucket, endpoint


def _json_objects(s3, bucket, keys, what):
    """(key, parsed JSON or None) for *keys*, in order: 8 fetched at a time, in
    windows of 64 (not every document held at once)."""
    from concurrent.futures import ThreadPoolExecutor

    def load(key):
        try:
            return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
        except Exception as exc:          # pylint: disable=broad-except
            warning("%s: unreadable manifest %s (%s)", what, key, exc)
            return None
    with ThreadPoolExecutor(max_workers=8) as pool:
        for i in range(0, len(keys), 64):
            yield from zip(keys[i:i + 64], pool.map(load, keys[i:i + 64]))


def audit_store(store_url, restricted, work_dir):
    """Walk the store's manifests; return the store-side findings dict.

    *restricted* is a set of lower-cased package names whose CURRENT recipe
    says ``redistributable: false`` — the recipes are the source of truth, the
    store is what is audited against them.
    """
    s3, bucket, endpoint = _s3_client(store_url)

    found = {"bucket": bucket, "public": _anonymous_store_access(endpoint, bucket),
             "boms": 0, "signed": 0, "stored": [], "certified": []}

    paginator = s3.get_paginator("list_objects_v2")
    keys = []
    for page in paginator.paginate(Bucket=bucket, Prefix="MANIFESTS/"):
        keys += [o["Key"] for o in page.get("Contents", []) or []]

    wanted = [k for k in keys if k.endswith(".json") and "/rev-index/" not in k]
    for key, doc in _json_objects(s3, bucket, wanted, "compliance"):
        signed = key.split("/")[-1].startswith("common-manifest")
        if not isinstance(doc, dict):
            continue
        found["signed" if signed else "boms"] += 1
        for e in doc.get("packages") or []:
            pkg = str(e.get("package", ""))
            if pkg.lower() not in restricted:
                continue
            hit = "%s %s-%s %s" % (pkg, e.get("version", "?"),
                                   e.get("revision", "?"),
                                   e.get("effective_architecture", "?"))
            bucket_list = found["certified" if signed else "stored"]
            if hit not in bucket_list:
                bucket_list.append(hit)
    return found


def _recipe_source_prefixes(recipes_dir, rec, restricted):
    """SOURCES/cache/ prefixes for the restricted packages' source archives.

    Resolves each restricted recipe's ``source:``/``sources:`` URLs (best-effort
    ``%(version)s``/``%(tag)s`` substitution — the audit reports what it cannot
    resolve rather than guessing) to the store's checksum-addressed
    ``SOURCES/cache/<h2>/<url_md5>/`` prefix. Returns ``(prefixes, unresolved)``.
    """
    from bits_helpers.download import getUrlChecksum
    url_re = re.compile(r"^(source|version|tag|package):[ \t]*(.*?)[ \t]*$", re.M)
    prefixes, unresolved = [], []
    for pkg in sorted(restricted):
        name = rec["by_package"].get(pkg, {}).get("recipe")
        if not name:
            continue
        header = []
        with open(os.path.join(recipes_dir, name), encoding="utf-8",
                  errors="replace") as fh:
            for line in fh:
                if line.rstrip("\n") == "---":
                    break
                header.append(line)
        text = "".join(header)
        meta = dict((k, v.strip().strip("\"'")) for k, v in url_re.findall(text))
        urls = []
        m = re.search(r"^sources:\n((?:[ \t]+-[ \t]+.*\n)+)", text, re.M)
        if m:
            urls += [ln.strip().lstrip("-").strip().strip("\"'")
                     for ln in m.group(1).splitlines()]
        if meta.get("source"):
            urls.append(meta["source"])
        from bits_helpers.checksum import parse_entry
        # %(name)s in a source URL is the package name at build time
        # (build.py uses spec["package"]); resolve it too so restricted packages
        # whose URLs template the name (qgraf, kkmcee, starlight, …) are cleaned.
        pkgname = meta.get("package") or (name[:-3] if name.endswith(".sh") else name)
        for url in urls:
            url, _cs = parse_entry(url)       # strip a ',algo:hex' checksum suffix
            for key, val in (("version", meta.get("version") or ""),
                             ("tag", meta.get("tag") or meta.get("version") or ""),
                             ("name", pkgname)):
                url = url.replace("%%(%s)s" % key, val)
            if "%(" in url:
                unresolved.append("%s: %s" % (name, url))
                continue
            if url.startswith(("git://", "git+")) or url.endswith(".git"):
                continue                       # git sources are not archived here
            h = getUrlChecksum(url)
            prefixes.append(("SOURCES/cache/%s/%s/" % (h[:2], h), name))
    return prefixes, unresolved


def _decertify_packages(console, groups, packages, dry_run):
    """Ask bits-orchestrator to take *packages* (names) out of the certified BOMs
    of *groups* (those the caller administers): each BOM is replaced by itself
    without them (removal only), and the manifests are re-signed. Returns the
    number of requests that did not succeed."""
    from bits_helpers import orchestrated
    if dry_run:
        for name in sorted(packages):
            info("  [dry-run] would ask the orchestrator to decertify %s in %s", name,
                 ", ".join(groups) or "the groups you administer")
        return 0
    failed = 0
    for name in sorted(packages):
        for group in groups:
            try:
                action = console.settle(console.decertify_package(
                    group, name, "compliance: not redistributable"))
            except orchestrated.RequestError as exc:
                error("  decertify %s in %s: %s", name, group, exc)
                failed += 1
                continue
            ok, words = console.outcome(action)
            (info if ok else error)("  decertify %s in %s: action %s %s",
                                    name, group, action.get("id"), words)
            failed += 0 if ok else 1
    return failed


SIG_WAIT_TRIES, SIG_WAIT_S = 5, 2.0   # a manifest changed since the check: its .sig may follow


def _resign_without(s3, bucket, keys, restricted, key_pem, dry_run, check=False, checked=None):
    """Sign each signed manifest in *keys* that lists a *restricted* package again
    without it, once it verifies; only entries its signer could certify stay. 1 on a failure.
    A certification writing between our manifest and our .sig leaves the two unmatched:
    the manifest does not verify (fails closed) until it is signed again.
    *check*: the dry run's checks only, said only when one fails (before anything is deleted).
    *checked*: {key: sha256} the check fills in and the signing reads: a manifest changed
    in between (a certification meanwhile) is waited for while it does not verify."""
    import hashlib
    import shutil
    import tempfile
    import time
    from bits_helpers import certify, trust
    signer = certify._LocalSigner(key_pem)
    kid, trusted, policy, rc = signer.key_id(), trust.load_trusted_keys(), trust.load_key_policy(), 0
    tmp = tempfile.mkdtemp(prefix="bits-enforce-")
    try:
        for key in sorted(keys):
            changed = False
            try:
                for attempt in range(SIG_WAIT_TRIES + 1):
                    data = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
                    doc = json.loads(data)
                    pkgs = [e for e in doc.get("packages") or [] if isinstance(e, dict)]
                    if not any(str(e.get("package", "")).lower() in restricted for e in pkgs):
                        break
                    sha = hashlib.sha256(data).hexdigest()
                    if check and checked is not None:
                        checked[key] = sha
                    changed = changed or (not check and checked is not None
                                          and checked.get(key) not in (None, sha))
                    try:
                        envelope = json.loads(s3.get_object(Bucket=bucket, Key=key + ".sig")["Body"].read())
                    except Exception as exc:          # pylint: disable=broad-except
                        from bits_helpers.orchestrated import _absent
                        if not _absent(exc):
                            raise                     # the store, not a .sig not up yet
                        envelope = None
                    signed_by = trust.verify_bytes(data, envelope, trusted)
                    if signed_by or not changed or attempt == SIG_WAIT_TRIES:
                        break
                    time.sleep(SIG_WAIT_S)
                if not any(str(e.get("package", "")).lower() in restricted for e in pkgs):
                    continue
                if not signed_by:
                    raise ValueError("it does not verify against the trusted keys%s" % (
                        " (it changed since the check: a certification meanwhile; run"
                        " --enforce again, the removals are done)" if changed else ""))
                if "sequence" in doc:
                    raise ValueError("bits-orchestrator numbered it; only it may sign it again")
                kept = [e for e in pkgs if str(e.get("package", "")).lower() not in restricted
                        and trust.key_authorized(signed_by, e.get("group"), policy)]
                bad = sorted({e.get("group") or "common" for e in kept
                              if not trust.key_authorized(kid, e.get("group"), policy)})
                if bad:
                    raise ValueError("the key may not sign group(s) " + ", ".join(bad))
                if dry_run or check:
                    if not check:
                        info("  would sign %s again without %d entr(y/ies)", key, len(pkgs) - len(kept))
                    continue
                doc["packages"] = kept
                op, sp = certify._write_signed(doc, signer, os.path.join(tmp, os.path.basename(key)))
                s3.upload_file(op, bucket, key)
                s3.upload_file(sp, bucket, key + ".sig")
                info("  signed %s again without %d entr(y/ies)", key, len(pkgs) - len(kept))
            except Exception as exc:      # pylint: disable=broad-except
                error("enforce: %s not signed again: %s", key, exc)
                rc = 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return rc


def enforce_store(store_url, rec, recipes_dir, key_pem=None, dry_run=False,
                  work_dir="sw", console=None):
    """Remove non-compliant packages from the store and its manifests.

    The admin action behind ``bits compliance --enforce``:

      1. delete every store object of a restricted package (all files under its
         ``TARS/<arch>/store/<h2>/<hash>/`` prefix) and its rev-index markers;
      2. rewrite the per-build BOMs without the offending entries (a BOM left
         empty is deleted);
      3. delete the restricted packages' ``SOURCES/cache/`` archives resolved
         from their recipes;
      4. with *key_pem* (checked before 1), sign each signed manifest that lists
         a restricted package again without it, once it verifies: only entries its
         signer could certify stay, nothing is added; one bits-orchestrator
         numbered is refused. Every manifest is checked so before 1: one that
         cannot be signed again stops the enforcement with nothing removed.
         Between a manifest's upload and its .sig's, it does not verify (a
         consumer reuses nothing from it, fail-closed). Without a key the next CI certification
         self-heals (missing objects are dropped), but the signed manifests
         are stale until then.

    In a store whose certified set bits-orchestrator owns (orchestrated.py), 4 is
    a decertify-package request instead, for each restricted package found in a
    BOM or a signed manifest, in each group the caller administers: the set's
    BOMs lose those entries only. It is made through *console* (an
    ``orchestrated.Console``; not needed for a dry run), and *key_pem* is
    refused: the orchestrator alone signs those manifests.

    With *dry_run* every action is printed and nothing is touched. Returns the
    number of issues remaining (0 = store clean after enforcement).
    """
    from bits_helpers import orchestrated
    restricted = {p.lower() for p in rec["restricted"]}
    restricted_src = {p.lower() for p in rec["restricted_sources"]}
    s3, bucket, _endpoint = _s3_client(store_url)
    from bits_helpers.sync import s3_settings
    if not dry_run and not (s3_settings(bucket)["access_key"]
                            and s3_settings(bucket)["secret_key"]):
        error("--enforce needs S3 write credentials (a dry run does not)")
        return 1
    # Before touching anything: who signs this store's manifests.
    try:
        marker = orchestrated.read(s3, bucket)
    except orchestrated.Unknown as exc:
        error("--enforce: %s (it says whether bits-orchestrator signs the manifests)", exc)
        return 1
    if marker and key_pem:
        error("--enforce: %s signs this store's manifests; drop --key, and the restricted "
              "packages are decertified instead", orchestrated.describe(marker))
        return 1
    if key_pem and not marker:
        from bits_helpers import trust
        try:   # before anything is removed
            trust.load_private_key(key_pem)
        except Exception as exc:          # pylint: disable=broad-except
            error("--enforce: cannot use --key %s: %s", key_pem, exc)
            return 1
    if marker and console is None and not dry_run:
        error("--enforce: %s certifies this store: decertifying the restricted packages needs "
              "the bits-console URL (--console, $BITS_CONSOLE_URL, the site's console.backend_url) "
              "and a login to it (bits login)",
              orchestrated.describe(marker))
        return 1
    groups = []
    if marker and not dry_run:
        try:
            console.check()
            groups = console.groups()
        except orchestrated.RequestError as exc:
            error("--enforce: %s", exc)
            return 1
        if not groups:
            error("--enforce: you administer no group of %s's certified set, so nothing "
                  "could be decertified: an admin of its groups must enforce",
                  marker["issuer"])
            return 1
    act = "[dry-run] would" if dry_run else "will"

    def _delete_prefix(prefix, why):
        n = 0
        paginator = s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for o in page.get("Contents", []) or []:
                info("  %s delete %s (%s)", act, o["Key"], why)
                if not dry_run:
                    s3.delete_object(Bucket=bucket, Key=o["Key"])
                n += 1
        return n

    def _holds(prefix, e):
        """Whether the build folder *prefix* holds tarballs of BOM entry *e*'s package and
        version only (a BOM may say anything: foo's entry naming foo-bar's hash)."""
        names = [o["Key"].rsplit("/", 1)[-1]
                 for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
                 for o in page.get("Contents", []) or []]
        pkg = str(e.get("package"))
        own = re.compile(r"%s-%s(-[^/]+)?\.%s\.tar\.gz" % (
            re.escape(pkg), re.escape(str(e.get("version"))),
            re.escape(str(e.get("effective_architecture") or ""))))
        # A version may hold "-": foo's "bar-1.0" names foo-bar's tarball; refuse those.
        longer = [p + "-" for p in known if p.startswith(pkg.lower() + "-")]
        return all(own.fullmatch(n) and not n.lower().startswith(tuple(longer)) for n in names)

    from bits_helpers.utilities import resolve_store_path
    banner("Enforcing licence compliance on %s%s", bucket,
           " (dry run)" if dry_run else "")

    # 1+2 — walk the BOMs, delete offending objects, rewrite the BOMs.
    paginator = s3.get_paginator("list_objects_v2")
    keys = [o["Key"] for page in paginator.paginate(Bucket=bucket,
                                                    Prefix="MANIFESTS/")
            for o in page.get("Contents", []) or []]
    affected_archs, removed, repo_prune = set(), 0, []
    # the ones consumers read
    signed_keys = [k for k in keys if k.count("/") == 1 and k.endswith(".json")
                   and k.split("/")[-1].startswith("common-manifest")]
    checked = {}
    if key_pem and _resign_without(s3, bucket, signed_keys, restricted, key_pem, False, check=True,
                                   checked=checked):
        error("--enforce: nothing %s, as a signed manifest above could not be signed again",
              "would be removed" if dry_run else "removed")
        return 1
    found = set()                                  # restricted packages present
    # Every package name first (the recipes', the BOMs', the rev-index's); only the BOMs
    # with a restricted entry are kept for the loop below.
    known, boms = set(rec.get("by_package", {})), {}
    known |= {k.split("/")[3].lower() for k in keys
              if k.startswith("MANIFESTS/rev-index/") and k.count("/") >= 4}
    bom_keys = [k for k in keys if k.endswith(".json") and "/rev-index/" not in k
                and not k.split("/")[-1].startswith("common-manifest")]
    for key, doc in _json_objects(s3, bucket, bom_keys, "enforce"):
        if doc is None:
            continue
        names = {str(e.get("package", "")).lower() for e in
                 (doc.get("packages") or [] if isinstance(doc, dict) else []) if isinstance(e, dict)}
        known |= names
        if names & restricted:
            boms[key] = doc
    for key in keys:
        leaf = key.split("/")[-1]
        if marker and leaf.startswith("common-manifest") and leaf.endswith(".json"):
            # What the set still certifies, even where the BOM copies are gone.
            try:
                signed = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
                found |= {str(e.get("package")) for e in signed.get("packages") or []
                          if isinstance(e, dict)
                          and str(e.get("package", "")).lower() in restricted}
            except Exception as exc:      # pylint: disable=broad-except
                warning("enforce: unreadable signed manifest %s (%s)", key, exc)
            continue
        doc = boms.get(key)
        if not isinstance(doc, dict):
            continue
        pkgs = doc.get("packages") or []
        offending = [e for e in pkgs
                     if str(e.get("package", "")).lower() in restricted]
        if not offending:
            continue
        for e in offending:
            arch = e.get("effective_architecture") or ""
            affected_archs.add(arch)
            found.add(str(e.get("package")))
            folder = resolve_store_path(arch, e.get("hash", "")) + "/"
            if not _holds(folder, e):
                warning("enforce: %s says %s is in %s, which holds other builds: kept",
                        key, e.get("package"), folder)
                continue
            removed += _delete_prefix(folder, "%s — redistributable: false" % e.get("package"))
            removed += _delete_prefix(
                "MANIFESTS/rev-index/%s/%s/" % (arch, e.get("package")),
                "rev-index marker")
        kept = [e for e in pkgs if e not in offending]
        repo_prune.append(leaf)
        if kept:
            doc["packages"] = kept
            info("  %s rewrite %s (%d -> %d packages)", act, key,
                 len(pkgs), len(kept))
            if not dry_run:
                s3.put_object(Bucket=bucket, Key=key,
                              Body=json.dumps(doc, indent=1).encode())
        else:
            info("  %s delete %s (no packages left)", act, key)
            if not dry_run:
                s3.delete_object(Bucket=bucket, Key=key)

    # 3 — source archives, for the SOURCE-restricted set (redistributable:
    # binaries|none), resolved from the recipes themselves.
    prefixes, unresolved = _recipe_source_prefixes(recipes_dir, rec, restricted_src)
    for prefix, why in prefixes:
        removed += _delete_prefix(prefix, "source archive of %s" % why)
    for u in unresolved:
        warning("enforce: could not resolve a source URL, clean up manually: %s", u)

    info("Enforcement: %d object(s) %s removed, %d build manifest(s) affected, "
         "architectures: %s", removed, "would be" if dry_run else "",
         len(repo_prune), ", ".join(sorted(affected_archs)) or "none")
    if repo_prune and not marker:
        warning("Certification re-derives from the bits-manifests git repo — "
                "prune the matching BOM file(s) there too: %s",
                ", ".join(sorted(repo_prune)))

    # 4 — take the packages out of the orchestrator's set, or out of each signed
    # manifest, signed again: never a re-certification of the BOMs, unapproved ones too.
    if marker:
        # One spelling per package: the set matches names case-insensitively.
        names = {n.lower(): n for n in sorted(found, reverse=True)}
        if names and _decertify_packages(console, groups, set(names.values()), dry_run):
            error("Restricted objects were removed, but not every package was "
                  "decertified; re-run this command (deletions are idempotent)")
            return 1
    elif key_pem:
        return _resign_without(s3, bucket, signed_keys, restricted, key_pem, dry_run,
                               checked=checked)
    elif affected_archs and not dry_run:
        warning("no --key given: the signed manifests for %s still reference "
                "the removed objects until the next certification (which drops "
                "them as missing). Re-run with --key to re-sign now.",
                ", ".join(sorted(affected_archs)))
    return 0


def _console(args):
    """The bits-console the decertify requests of --enforce go to, or None
    without a URL or a login (bits login; needed only where the orchestrator owns
    the set; enforce_store says so then)."""
    from bits_helpers import orchestrated
    url = orchestrated.console_url(getattr(args, "console", None))
    token = orchestrated.console_session(url) if url else None
    if not (url and token):
        return None
    return orchestrated.Console(url, token, cafile=getattr(args, "consoleCafile", None),
                                insecure=getattr(args, "consoleInsecure", False))


def doCompliance(args, parser):
    """CLI entrypoint for ``bits compliance``. Raises BitsError when issues are
    found or left; with --enforce its exit code is how many are left (at most 255)."""
    roots = list(getattr(args, "packages", []) or [])
    if roots:
        # Group mode: follow the build's repository-discovery path and audit
        # exactly the resolved dependency closure of the given roots.
        if getattr(args, "recipesDir", None):
            parser.error("--recipes scans a single directory; drop it when "
                         "giving PACKAGE roots (group mode discovers the "
                         "repositories itself)")
        specs, system_pkgs, config_paths = resolve_group_specs(args, parser)
        recipes_dir = os.path.abspath(args.configDir)
        banner("Compliance audit: %s (defaults: %s, architecture: %s)",
               " ".join(roots), "::".join(args.defaults), args.architecture)
        for d in config_paths:
            info("  repository: %s", d)
        rec = scan_specs(specs)
        info("Packages in closure ...... %d", rec["total"])
        if system_pkgs:
            info("  system-provided ......... %d (taken from the host, not "
                 "distributed)", len(system_pkgs))
    else:
        recipes_dir = os.path.abspath(getattr(args, "recipesDir", None) or ".")
        if not recipe_files(recipes_dir, include_defaults=True):
            parser.error("no recipes (*.sh) found in %s — point --recipes at a "
                         "recipe repository (e.g. a lcg.bits checkout), or give "
                         "PACKAGE roots for a group-wide audit" % recipes_dir)
        banner("Compliance audit: %s", recipes_dir)
        rec = scan_recipes(recipes_dir)
        info("Recipes scanned .......... %d", rec["total"])
    info("  binaries restricted ..... %d (redistributable: sources|none — the "
         "CVMFS/store exclusion list)", len(rec["restricted"]))
    info("  sources restricted ...... %d (redistributable: binaries|none — "
         "never mirrored to SOURCES/)", len(rec["restricted_sources"]))
    debug("  exclusion list: %s", ", ".join(sorted(rec["restricted"])))
    info("  LicenseRef-* ............ %d (custom ids — verify against the "
         "compliance ruling)", len(rec["licenseref"]))
    info("  NOASSERTION ............. %d (system shims)", len(rec["noassertion"]))

    issues = []
    if rec["missing_license"]:
        issues.append("%d recipe(s) missing a license: field: %s"
                      % (len(rec["missing_license"]),
                         ", ".join(rec["missing_license"])))

    if getattr(args, "enforce", False):
        if getattr(args, "noStoreCheck", False):
            parser.error("--enforce audits and cleans the store; it cannot be "
                         "combined with --no-store-check")
        from bits_helpers.sync import store_urls
        left = 0
        for url in store_urls(args.complianceStore):      # each store in turn
            left += enforce_store(url, rec, recipes_dir,
                                  key_pem=getattr(args, "enforceKey", None),
                                  dry_run=getattr(args, "dryRun", False),
                                  work_dir=os.path.abspath(args.workDir),
                                  console=_console(args)) or 0
        if left:
            raise BitsError("compliance --enforce: %d issue(s) left, see above" % left,
                            exit_code=min(left, 255))
        if issues:
            raise BitsError("compliance: " + "; ".join(issues))
        return

    if not getattr(args, "noStoreCheck", False):
        restricted = {p.lower() for p in rec["restricted"]}
        from bits_helpers.sync import store_urls
        for store in store_urls(args.complianceStore):    # each store in turn
            try:
                st = audit_store(store, restricted,
                                 os.path.abspath(args.workDir))
            except Exception as exc:          # pylint: disable=broad-except
                issues.append("store audit of %s failed: %s (use --no-store-check to audit "
                              "recipes only)" % (store, exc))
                continue
            info("Store %s: %d build manifest(s), %d signed manifest(s)",
                 st["bucket"], st["boms"], st["signed"])
            info("  anonymous access ........ %s",
                 "WORLD-READABLE (unauthenticated listing succeeds)"
                 if st["public"] else "no (authenticated only)")
            if st["stored"]:
                sev = ("PUBLICLY EXPOSED (bucket is world-readable — this is "
                       "redistribution)" if st["public"] else
                       "present (private store: reuse only, do not publish)")
                line = "%d restricted package build(s) in store %s — %s:\n    %s" % (
                    len(st["stored"]), st["bucket"], sev, "\n    ".join(sorted(st["stored"])))
                if st["public"]:
                    issues.append(line)
                else:
                    info("  %s", line)
            if st["certified"]:
                issues.append(
                    "%d restricted package(s) in SIGNED manifests of %s (certified for "
                    "reuse — review): %s"
                    % (len(st["certified"]), st["bucket"], "; ".join(sorted(st["certified"]))))

    if issues:
        banner("Compliance issues: %d", len(issues))
        for i, msg in enumerate(issues, 1):
            error("[%d] %s", i, msg)
        raise BitsError("compliance: %d issue(s) found" % len(issues))
    banner("Compliance: no issues found")


def add_compliance_arguments(subparsers, ctx):
  """`bits compliance` — audit recipe licence metadata and the binary store."""
  compliance_parser = subparsers.add_parser(
      "compliance",
      help="audit recipe licence metadata and the binary store",
      description=(
          "Summarise licence-compliance status: scan recipes for "
          "license:/redistributable: metadata (missing licences, unverified "
          "LicenseRef-* ids, the list of packages kept off CVMFS by redistributable:), "
          "probe whether the S3 store answers unauthenticated requests, and "
          "report every stored or certified package whose current recipe "
          "forbids redistribution. With PACKAGE roots (e.g. 'bits compliance "
          "externals generators'), the audit follows the same repository-"
          "discovery path as bits build (config dir, defaults profile, "
          "repository providers) and covers exactly the resolved dependency "
          "closure of those roots for the selected group; without roots it "
          "scans one recipe directory (--recipes, default CWD). Read-only. "
          "Exit 0 = clean, 1 = issues found, so it can gate CI."
      ),
  )
  # Options for the compliance subcommand
  compliance_parser.add_argument("packages", metavar="PACKAGE", nargs="*", default=[],
                                 help=("Audit the dependency closure of %(metavar)s (group mode): recipe "
                                       "repositories are discovered exactly as bits build does — config dir, "
                                       "defaults profile, repository providers — and only the resolved closure "
                                       "is audited. Typically the group's meta-package(s), e.g. 'externals "
                                       "generators'. Without %(metavar)s, one recipe directory is scanned "
                                       "(--recipes, default the current directory)."))
  ctx.config_dir(compliance_parser,
                 help="The directory containing build recipes (group mode). Default '%(default)s'.")
  ctx.search_path(compliance_parser)
  ctx.architecture(compliance_parser,
                   help=("Resolve the closure as if on %(metavar)s (group mode). Default is the "
                         "current system architecture, '%(default)s'."))
  ctx.defaults(compliance_parser,
               help="Use defaults from CONFIGDIR/defaults-%(metavar)s.sh (group mode).")
  compliance_parser.add_argument("--disable", dest="disable", default=[], metavar="PACKAGE", action="append",
                                 help=("Assume we're not building %(metavar)s and all its (unique) dependencies "
                                       "(group mode). Repeat or comma-separate."))
  compliance_parser.add_argument("--recipes", dest="recipesDir", metavar="DIR", default=None,
                                 help=("Recipe repository to audit (a directory of *.sh recipes, "
                                       "e.g. an lcg.bits checkout). Default: the current directory."))
  ctx.remote_store(compliance_parser, dest="complianceStore",
                   help=("S3 store to audit against the recipe flags. Accepts https, "
                         "b3://<bucket>, or s3://<bucket>. Default: %(default)s"))
  compliance_parser.add_argument("--no-store-check", dest="noStoreCheck", action="store_true", default=False,
                                 help="Audit the recipes only; skip the store walk and the public-access probe.")
  ctx.work_dir(compliance_parser,
               help="bits work directory (scratch for the store client). Default: %(default)s.")
  compliance_parser.add_argument("--enforce", dest="enforce", action="store_true", default=False,
                                 help=("ADMIN: remove non-compliant packages from the store — delete their "
                                       "TARS objects, rev-index markers and SOURCES archives, rewrite the "
                                       "per-build BOMs without them, and (with --key) sign the signed manifests "
                                       "again without them; in a store whose certified set bits-orchestrator owns, "
                                       "ask it to take the packages out of the set's BOMs instead (--console, "
                                       "a GitLab token). Requires S3 write credentials. Combine with --dry-run "
                                       "to preview every action first."))
  compliance_parser.add_argument("--dry-run", dest="dryRun", action="store_true", default=False,
                                 help="With --enforce: print every deletion/rewrite without touching anything.")
  compliance_parser.add_argument("--key", dest="enforceKey", metavar="PEM", default=None,
                                 help=("With --enforce: Ed25519 release key to sign each signed manifest that "
                                       "lists a restricted package again without it (nothing is added). "
                                       "Without it the next "
                                       "CI certification heals them (removed objects are dropped as missing). "
                                       "Refused for a store whose manifests bits-orchestrator signs."))
  compliance_parser.add_argument("--console", dest="console", metavar="URL", default=None,
                                 help=("With --enforce, in a store bits-orchestrator certifies: the bits-console "
                                       "to request the decertify actions from (default: $BITS_CONSOLE_URL, then the "
                                       "site's console.backend_url)."))
  compliance_parser.add_argument("--console-cafile", dest="consoleCafile", metavar="PEM", default=None,
                                 help="CA bundle for the console when it is not in this host's trust store.")
  compliance_parser.add_argument("--console-insecure", dest="consoleInsecure", action="store_true",
                                 default=False,
                                 help=("Skip TLS verification to the console (trusted testbed only); never "
                                       "plain http, as the requests carry a token."))
  compliance_parser.add_argument("--gitlab-token", action=_RetiredAction, help=argparse.SUPPRESS,
                                 const="the console takes a bits login session: run bits login")
  return compliance_parser
