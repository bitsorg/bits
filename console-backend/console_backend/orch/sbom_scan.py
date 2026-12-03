# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Vulnerability scans of the published builds' SBOMs.

The worker step sends each build's sbom.cdx.json (MANIFESTS/<build_id>/) to the
sbom-scanner service (BITS_ORCH_SCANNER_URL, bits-services), which matches it with
grype and returns it with a CycloneDX `vulnerabilities` section. A build is
scanned once, again whenever the scanner's vulnerability database is newer than
the one of its last good scan, so old builds learn of new CVEs, and again when a
newer pipeline publishes the build (a re-run writes its SBOM anew).

sbom_scans keeps each build's counts by severity (findings: a vulnerability in a
package) and the last error; the `vulnerabilities` section itself is a gzip file
beside the database (sbom-scans/, rebuilt by scanning again, so not in its
backups). A failed scan keeps the last good counts. A change of a build's counts
is an event (sbom.scanned).

A good scan also indexes the SBOM: its components (sbom_packages: which builds
contain a package), what matched (sbom_findings), and how many components a
scanner can identify at all (a CPE, or a purl of an ecosystem it knows): a build
with none is not scannable, and its zero findings say nothing. The findings the
admins' triage covers (vuln_triage) are left out of the effective counts, as are
those of components not shipped with the stack (not_shipped): host tools (a
recipe's `sbom: tool`), what only they use, and system packages nothing the
release asks for uses at run time, nor those a slot's development-head claim
covers (head_fix). Each
package's licence, redistribution, runtime links and whether the release asks
for it (top) are kept for the licence analysis (sbom_licences)."""

import gzip
import hashlib
import json
import logging
import os
import re
import time

from . import db, events, vuln_triage

log = logging.getLogger("bits_orchestrator.sbom_scan")

PER_PASS = 3                       # builds scanned in one worker pass, at most
BUDGET_S = 20                      # no new scan once a pass has spent this long
RETRY_MS = 3600 * 1000             # a failed scan is tried again after this
SETTLE_MS = 10 * 60 * 1000         # a new build's SBOM follows its build index
TIMEOUT_S = (5, 60)                # connect, read: the scanner gives up at 45 s
SEVERITIES = ("critical", "high", "medium", "low", "other")
SBOM = "sbom.cdx.json"
INDEX_VERSION = 5                  # a good scan older than this indexes its build again
FINDINGS_INDEX = 2                 # the index the findings and the plans need
# purl types grype matches (pkg:generic and pkg:github it cannot)
MATCHED_PURLS = {"apk", "cargo", "cocoapods", "composer", "conan", "deb", "gem", "golang",
                 "hackage", "hex", "maven", "npm", "nuget", "pub", "pypi", "rpm", "swift"}


class Failed(Exception):
    pass


class Busy(Exception):
    """The scanner cannot take a scan now (updating its database): stop the pass."""


def _get(url):
    import requests
    r = requests.get(url, timeout=TIMEOUT_S)
    r.raise_for_status()
    return r.json()


def _post(url, body):
    import requests
    r = requests.post(url, data=body, timeout=TIMEOUT_S,
                      headers={"Content-Type": "application/json"})
    if r.status_code == 503:
        raise Busy(r.text[:200])
    if r.status_code >= 400:
        raise Failed("scanner answered %d: %s" % (r.status_code, r.text[:200]))
    return r.json()


MAX_SBOM = 32 << 20                # the sbom-scanner takes no more


class TooLarge(Exception):
    pass


def read_sbom(s3, bucket, key):
    """The object's bytes, TooLarge over MAX_SBOM: an SBOM is written by a build job."""
    stream = s3.get_object(Bucket=bucket, Key=key)["Body"]
    body = stream.read(MAX_SBOM + 1)
    if len(body) > MAX_SBOM:
        getattr(stream, "close", lambda: None)()
        raise TooLarge("%s is over %d MiB" % (key, MAX_SBOM >> 20))
    return body


def _missing(e):
    # Without ListBucket a missing key answers 403: there is nothing to read either way.
    code = str(getattr(e, "response", {}).get("Error", {}).get("Code", ""))
    return isinstance(e, KeyError) or code in ("NoSuchKey", "404", "NotFound", "AccessDenied", "403")


def _path(directory, bid):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", bid)
    if safe != bid or safe.startswith("."):
        safe = hashlib.sha256(bid.encode()).hexdigest()
    return os.path.join(directory, safe + ".vulns.json.gz")


def _write(directory, bid, vulns):
    os.makedirs(directory, exist_ok=True)
    path = _path(directory, bid)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(gzip.compress(json.dumps(vulns, sort_keys=True).encode(), mtime=0))
    os.replace(tmp, path)


def vulnerabilities(directory, bid):
    """Build *bid*'s `vulnerabilities` from its last good scan, or None."""
    if not directory:
        return None
    try:
        with open(_path(directory, bid), "rb") as f:
            return json.loads(gzip.decompress(f.read()))
    except FileNotFoundError:
        return None


def _props(c):
    """A CycloneDX component's properties as {name: value} (strings)."""
    props = c.get("properties")
    return {str(p.get("name")): str(p.get("value")) for p in props if isinstance(p, dict)
            } if isinstance(props, list) else {}


def _severity(v):
    r = (v.get("ratings") or [{}])[0]
    s = str(r.get("severity") if isinstance(r, dict) else "").lower()
    return s if s in SEVERITIES else "other"


def _list(x):
    return x if isinstance(x, list) else []


def _float(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def _licence(c):
    """A CycloneDX component's licence as one SPDX expression ('' if none)."""
    out = []
    for x in _list(c.get("licenses")):
        if isinstance(x, dict) and x.get("expression"):
            out.append(str(x["expression"]))
        elif isinstance(x, dict) and isinstance(x.get("license"), dict):
            v = x["license"].get("id") or x["license"].get("name")
            if v:
                out.append(str(v))
    return " AND ".join(out)


def _closure(deps, starts, skip=frozenset()):
    seen, todo = set(), [t for t in starts if t not in skip]
    while todo:
        ref = todo.pop()
        if ref not in seen:
            seen.add(ref)
            todo += [d for d in deps.get(ref, []) if d not in skip]
    return seen


def _shipped(comps, deps, tops):
    """(shipped, used by tools only) refs: the runtime closure of the release's
    *tops* without host tools (bits:sbom = tool), and what only through them;
    None without tops (older SBOMs)."""
    if not tops:
        return None
    tool = {str(c["bom-ref"]) for c in comps if _props(c).get("bits:sbom") == "tool"}
    shipped = _closure(deps, tops, tool)
    return shipped, _closure(deps, tops) - shipped - tool


def _not_shipped(props, ref, shipped):
    """Why a component is not shipped with the stack ('' if it is)."""
    if props.get("bits:sbom") == "tool":
        return "tool"
    if shipped is None or ref in shipped[0]:
        return ""
    if ref in shipped[1]:
        return "tool-only"
    return "build-only" if props.get("bits:provided_by") == "system" else ""


def index(doc, vulns):
    """(components, identified, sbom_packages rows, sbom_findings rows) of the
    CycloneDX document *doc* and its scan's *vulns*, without the build id."""
    packages, identified = [], 0
    comps = [c for c in _list(doc.get("components"))
             if isinstance(c, dict) and c.get("bom-ref")]
    by_name = {}                       # bits name -> bom-ref, for build_requires
    for c in comps:
        props = _props(c)
        by_name.setdefault(str(props.get("bits:package") or c.get("name") or ""), str(c["bom-ref"]))
    deps = {}
    for d in _list(doc.get("dependencies")):
        if isinstance(d, dict) and isinstance(d.get("dependsOn"), list):
            deps[str(d.get("ref"))] = [str(r) for r in d["dependsOn"]]
    meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
    root = meta.get("component") if isinstance(meta.get("component"), dict) else {}
    tops = set(deps.get(str(root.get("bom-ref")), [])) if root.get("bom-ref") else set()
    shipped = _shipped(comps, deps, tops)
    for c in comps:
        props, ref = _props(c), str(c["bom-ref"])
        purl = str(c.get("purl") or "")
        cpe = str(c.get("cpe") or props.get("syft:cpe23") or "")
        if cpe or purl.partition(":")[2].partition("/")[0] in MATCHED_PURLS:
            identified += 1
        build = [by_name[str(p.get("value"))] for p in _list(c.get("properties"))
                 if isinstance(p, dict) and p.get("name") == "bits:build_requires"
                 and str(p.get("value")) in by_name]
        on = sorted(set(deps.get(ref, []) + build) - {ref})
        version, rev = str(c.get("version") or ""), props.get("bits:revision")
        if rev and version.endswith("-" + rev):         # older SBOMs: version-revision
            version = version[:-len(rev) - 1]
        packages.append((ref, str(c.get("name") or ""), str(props.get("bits:package") or ""),
                         version, purl, cpe,
                         int(props.get("bits:provided_by") == "system"),
                         str(props.get("bits:pinned_by") or ""), json.dumps(on),
                         _licence(c), str(props.get("bits:redistributable") or ""),
                         json.dumps(sorted(set(deps.get(ref, [])) - {ref})), int(ref in tops),
                         _not_shipped(props, ref, shipped)))
    refs = {p[0] for p in packages}
    findings = {}
    for v in _list(vulns):
        if not isinstance(v, dict) or not v.get("id"):
            continue
        threat = _props(v)
        for a in _list(v.get("affects")):
            if not isinstance(a, dict) or not isinstance(a.get("ref"), str) or a["ref"] not in refs:
                continue
            fixed = sorted({str(x.get("version")) for x in _list(a.get("versions"))
                            if isinstance(x, dict) and x.get("status") == "unaffected" and x.get("version")})
            findings[(str(v["id"]), a["ref"])] = (
                _severity(v), _float(threat.get("grype:risk")), _float(threat.get("grype:epss")),
                str(threat.get("grype:kev") or ""), json.dumps(fixed))
    return len(packages), identified, packages, sorted(k + f for k, f in findings.items())


def sbom_keys(conn, bid):
    """Where a build's SBOM may be: named for one pipeline that recorded it (one whose
    build was certified, else the first: a later record may be a job's claim), then
    unprefixed (an older build, or not from CI); never another pipeline's."""
    from bits_helpers.provenance import pipeline_prefix
    pids = [r["pipeline_id"] for r in conn.execute(
        "SELECT b.pipeline_id FROM builds b WHERE b.build_id = ? AND b.pipeline_id > 0"
        " ORDER BY EXISTS (SELECT 1 FROM certify_runs c WHERE c.pipeline_id = b.pipeline_id"
        " AND c.build_id = b.build_id AND c.state = 'signed') DESC, b.recorded_ms",
        (bid,))]
    return ["MANIFESTS/%s/%s%s" % (bid, pipeline_prefix(p), SBOM) for p in pids[:1]] + [
        "MANIFESTS/%s/%s" % (bid, SBOM)]


def due(conn, db_built, now, limit=None):
    """Build ids to scan, newest first: never scanned (recorded SETTLE_MS ago:
    a running pipeline's build is recorded before its SBOM is uploaded), last good
    scan with an older database, older than the build's newest publication or not
    indexed (INDEX_VERSION), or failed more than RETRY_MS ago."""
    rows = conn.execute(
        "SELECT b.build_id, MAX(b.recorded_ms) AS seen, s.db_built, s.error, s.scanned_ms,"
        " s.index_version"
        " FROM builds b LEFT JOIN sbom_scans s ON s.build_id = b.build_id"
        " GROUP BY b.build_id ORDER BY seen DESC").fetchall()
    out, limit = [], limit or PER_PASS
    for r in rows:
        if r["scanned_ms"] is None:
            if now - (r["seen"] or 0) >= SETTLE_MS:
                out.append(r["build_id"])
        elif r["error"]:
            if now - r["scanned_ms"] > RETRY_MS:
                out.append(r["build_id"])
        elif (r["db_built"] != db_built or r["seen"] > r["scanned_ms"]
              or r["index_version"] < INDEX_VERSION):
            out.append(r["build_id"])
        if len(out) >= limit:
            break
    return out


def _failed(conn, bid, error):
    """Record a failed scan, keeping the last good one's counts."""
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO sbom_scans (build_id, scanned_ms, error) VALUES (?, ?, ?)"
            " ON CONFLICT(build_id) DO UPDATE SET scanned_ms = excluded.scanned_ms,"
            " error = excluded.error", (bid, db.now_ms(), error[:300]))


def _scanned(conn, directory, bid, sha, db_built, summary, vulns, doc):
    s = summary or {}
    n_components, n_identified, packages, findings = index(doc, vulns)
    counts = [int(s.get(k) or 0) for k in SEVERITIES]
    vsha = hashlib.sha256(json.dumps(vulns, sort_keys=True).encode()).hexdigest()
    old = conn.execute("SELECT * FROM sbom_scans WHERE build_id = ?", (bid,)).fetchone()
    if old is None or old["vulns_sha256"] != vsha or vulnerabilities(directory, bid) is None:
        _write(directory, bid, vulns)
    good = old is not None and old["db_built"]           # a good scan before this one
    before = [old[k] for k in SEVERITIES] if good else None
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO sbom_scans (build_id, sbom_sha256, db_built, scanned_ms, critical, high,"
            " medium, low, other, packages, vulnerabilities, vulns_sha256, error, components,"
            " identified, index_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'',?,?,?)"
            " ON CONFLICT(build_id) DO UPDATE SET sbom_sha256 = excluded.sbom_sha256,"
            " db_built = excluded.db_built, scanned_ms = excluded.scanned_ms,"
            " critical = excluded.critical, high = excluded.high, medium = excluded.medium,"
            " low = excluded.low, other = excluded.other, packages = excluded.packages,"
            " vulnerabilities = excluded.vulnerabilities, vulns_sha256 = excluded.vulns_sha256,"
            " error = '', components = excluded.components, identified = excluded.identified,"
            " index_version = excluded.index_version",
            (bid, sha, db_built, db.now_ms(), *counts, int(s.get("packages") or 0),
             int(s.get("vulnerabilities") or 0), vsha, n_components, n_identified, INDEX_VERSION))
        indexed = old is not None and old["index_version"] >= INDEX_VERSION
        if not (indexed and old["sbom_sha256"] == sha):      # the same SBOM: the same rows
            conn.execute("DELETE FROM sbom_packages WHERE build_id = ?", (bid,))
            conn.executemany("INSERT OR IGNORE INTO sbom_packages (build_id, ref, name, alias,"
                             " version, purl, cpe, system, pinned_by, depends_on, license,"
                             " redistributable, runtime_on, top, not_shipped)"
                             " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             [(bid, *p) for p in packages])
        if not (indexed and old["sbom_sha256"] == sha and old["vulns_sha256"] == vsha):
            conn.execute("DELETE FROM sbom_findings WHERE build_id = ?", (bid,))
            conn.executemany("INSERT INTO sbom_findings (build_id, vuln_id, ref, severity, risk,"
                             " epss, kev, fixed_in) VALUES (?,?,?,?,?,?,?,?)",
                             [(bid, *f) for f in findings])
        if counts != (before or [0] * len(SEVERITIES)):    # a first clean scan: no event
            events.append(conn, "sbom.scanned", "build:%s" % bid, events.WORKER,
                          {"build_id": bid, "db_built": db_built,
                           **dict(zip(SEVERITIES, counts)), "was": before})


def step(conn, store, url, directory, get=_get, post=_post, clock=time.monotonic):
    """Scan the builds that are due; returns how many were scanned."""
    if not url:
        return 0
    if store is None or not directory:
        raise RuntimeError("SBOM scans need the store (BITS_ORCH_STORE) and BITS_ORCH_DB")
    base = url.rstrip("/")
    status = get(base + "/v1/status")
    if status.get("updating"):
        return 0                                       # back once its database is in
    db_built = str((status.get("db") or {}).get("built") or "")
    if not db_built:
        raise RuntimeError("the sbom-scanner has no valid vulnerability database")
    s3, bucket = store
    start, n = clock(), 0
    for bid in due(conn, db_built, db.now_ms()):
        if clock() - start > BUDGET_S:
            break
        body = None
        for key in sbom_keys(conn, bid):
            try:
                body = read_sbom(s3, bucket, key)
                break
            except TooLarge as e:
                body = e
                break
            except Exception as e:        # pylint: disable=broad-except
                if not _missing(e):
                    raise
        if isinstance(body, TooLarge):
            _failed(conn, bid, str(body))
            continue
        if body is None:
            _failed(conn, bid, "no %s in the store" % SBOM)
            continue
        try:
            doc = json.loads(body)
            if not isinstance(doc, dict):
                raise ValueError("not an object")
        except (ValueError, RecursionError) as e:
            _failed(conn, bid, "%s is not JSON: %s" % (SBOM, e))
            continue
        try:
            res = post(base + "/v1/scan", body)
        except Busy:
            break                                      # nothing recorded: next pass
        except Exception as e:            # pylint: disable=broad-except
            log.warning("scan of %s: %s", bid, e)
            _failed(conn, bid, str(e))
            continue
        try:
            _scanned(conn, directory, bid, hashlib.sha256(body).hexdigest(),
                     str((res.get("db") or {}).get("built") or db_built), res.get("summary"),
                     (res.get("sbom") or {}).get("vulnerabilities") or [], doc)
        except (TypeError, ValueError, AttributeError, KeyError) as e:   # an odd SBOM
            log.warning("indexing the scan of %s: %r", bid, e)
            _failed(conn, bid, "could not index the scan: %r" % e)
            continue
        n += 1
    return n


def _in(column, values):
    return "%s IN (%s)" % (column, ",".join("?" * len(values))), sorted(values)


def heads(conn, build_ids):
    """{build id: (package, slot name, who claimed it)} of the builds fired by a slot
    that builds its package's development head (schedules.head)."""
    out, ids = {}, sorted(set(build_ids) - {""})
    for i in range(0, len(ids), 500):              # under SQLite's variable limit
        cond, vals = _in("r.build_id", ids[i:i + 500])
        for r in conn.execute("SELECT r.build_id, s.package, s.name, s.head_by FROM schedule_runs r"
                              " JOIN schedules s ON s.id = r.schedule_id"
                              " WHERE s.head = 1 AND s.deleted_ms = 0 AND " + cond + " ORDER BY r.id", vals):
            out[r["build_id"]] = (r["package"], r["name"], r["head_by"])
    return out


def is_head(heads, bid, name, alias, top, version):
    """Is the component a development head: the slot's package, a top package of
    the build, at a branch (master), not a release version?"""
    h = heads.get(bid)
    return bool(h and top and h[0].lower() in {str(n).lower() for n in (name, alias) if n}
                and not re.match(r"v?[0-9]", str(version or "")))


def head_fix(heads, bid, name, alias, top, version, fixed_in):
    """The versions fixing a finding of a development head (is_head): the head
    has those fixes. [] if not one."""
    if not is_head(heads, bid, name, alias, top, version):
        return []
    try:
        fixed = json.loads(fixed_in or "[]")
    except (TypeError, ValueError):
        return []
    return [x for x in fixed if isinstance(x, str)] if isinstance(fixed, list) else []


def head_claims(conn, bid):
    """{(vuln id lowercase, ref): why} of build *bid*'s findings head_fix covers."""
    hd = heads(conn, [bid])
    if not hd:
        return {}
    out = {}
    for f in conn.execute("SELECT f.vuln_id, f.ref, f.fixed_in, p.name, p.alias, p.top, p.version"
                          " FROM sbom_findings f"
                          " JOIN sbom_packages p ON p.build_id = f.build_id AND p.ref = f.ref"
                          " WHERE f.build_id = ?", (bid,)):
        fixed = head_fix(hd, bid, f["name"], f["alias"], f["top"], f["version"], f["fixed_in"])
        if fixed:
            out[(f["vuln_id"].lower(), f["ref"])] = (
                "built from the development head by slot %s (claimed by %s), which has the fix"
                " released in %s" % (hd[bid][1], hd[bid][2] or "an admin", ", ".join(fixed)))
    return out


def _findings(conn, community, rules):
    """Findings of the builds of *community* ({build id: its community}) as dicts,
    each with the triage rule covering it (None if none), its package, version,
    why it is not shipped ('' if it is) and whether head_fix covers it (head)."""
    if not community:
        return []
    cond, vals = _in("f.build_id", community)
    rows = conn.execute(
        "SELECT f.build_id, f.vuln_id, f.ref, f.severity, f.risk, f.fixed_in, p.name, p.alias,"
        " p.version, p.top, p.not_shipped FROM sbom_findings f"
        " JOIN sbom_packages p ON p.build_id = f.build_id AND p.ref = f.ref"
        " WHERE " + cond, vals).fetchall()
    hd = heads(conn, community)
    out = []
    for r in rows:
        d = dict(r)
        d["rule"] = rules.rule(community[d["build_id"]], d["vuln_id"], d["name"], d["version"],
                               d["alias"])
        d["head"] = bool(head_fix(hd, d["build_id"], d["name"], d["alias"], d["top"], d["version"],
                                  d["fixed_in"]))
        d["head_by"] = hd[d["build_id"]][2] if d["head"] else ""
        out.append(d)
    return out


def listing(conn, communities=None, flagged=False, limit=200, now=None):
    """The scanned builds, most severe first (*flagged*: those with open findings
    or not scannable): counts, when, against which database, the pipelines that
    published them and their package; how many components a scanner could
    identify, and the counts without the findings the triage covers (`effective`,
    once indexed), by which they are ordered, nor those of components not shipped
    (`not_shipped`: how many)."""
    q = ("SELECT s.build_id, s.db_built, s.scanned_ms, s.critical, s.high, s.medium, s.low,"
         " s.other, s.packages, s.vulnerabilities, s.error, s.components, s.identified,"
         " s.index_version, MAX(b.pipeline_id) AS pipeline_id,"
         " b.community, p.package, p.version, p.platform, b.published_at"
         " FROM sbom_scans s JOIN builds b ON b.build_id = s.build_id"
         " LEFT JOIN pipelines p ON p.id = b.pipeline_id")
    where, args = [], []
    if communities is not None:
        if not communities:
            return []
        cond, vals = _in("b.community", communities)
        where.append(cond)
        args += vals
    if flagged:
        where.append("((s.critical + s.high + s.medium + s.low + s.other) > 0"
                     " OR (s.components > 0 AND s.identified = 0))")
    if where:
        q += " WHERE " + " AND ".join(where)
    q += (" GROUP BY s.build_id ORDER BY s.critical DESC, s.high DESC, s.medium DESC,"
          " s.low DESC, s.scanned_ms DESC LIMIT ?")
    rows = [dict(r) for r in conn.execute(q, args + [int(limit)])]
    indexed = {r["build_id"] for r in rows if r["index_version"] >= FINDINGS_INDEX}
    rules = vuln_triage.Rules.load(conn, {r["community"] for r in rows}, now=now)
    effective = {b: dict.fromkeys(SEVERITIES, 0) for b in indexed}
    suppressed, not_shipped = dict.fromkeys(indexed, 0), dict.fromkeys(indexed, 0)
    for f in _findings(conn, {r["build_id"]: r["community"] for r in rows
                              if r["build_id"] in indexed}, rules):
        if f["not_shipped"]:
            not_shipped[f["build_id"]] += 1
        elif f["rule"] or f["head"]:
            suppressed[f["build_id"]] += 1
        else:
            effective[f["build_id"]][f["severity"]] += 1
    for r in rows:
        indexed_now = r.pop("index_version") >= FINDINGS_INDEX
        r["effective"] = effective.get(r["build_id"]) if indexed_now else None
        r["suppressed"] = suppressed.get(r["build_id"], 0)
        r["not_shipped"] = not_shipped.get(r["build_id"], 0)
    if flagged:
        rows = [r for r in rows if any(_open(r)) or _blind(r)]
    return sorted(rows, key=lambda r: [-n for n in _open(r)[:4]] + [-r["scanned_ms"]])


def _blind(row):
    """Is a listed scan of an SBOM none of whose components a scanner can identify?"""
    return row["effective"] is not None and row["components"] > 0 and not row["identified"]


def _open(row):
    """A listed scan's counts by severity, without what the triage covers."""
    return [(row["effective"] or row)[k] for k in SEVERITIES]


def _version_match(version):
    """SQL for a version and every version it is a prefix of up to a separator
    ("2.9" or "2.9.x": 2.9, 2.9.13, 2.9-1; not 2.90); None for no version."""
    v = re.sub(r"[.]?[x*]$", "", version.strip())
    if not v:
        return None
    esc = v.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return ("(p.version = ? OR p.version LIKE ? ESCAPE '\\' OR p.version LIKE ? ESCAPE '\\'"
            " OR p.version LIKE ? ESCAPE '\\')", [v, esc + ".%", esc + "-%", esc + "+%"])


def packages(conn, name, version="", communities=None, limit=500, now=None):
    """The indexed builds that contain the package *name* (its name in the SBOM
    or its bits name, any case), at *version* (see _version_match) if given,
    newest first: the build, its release, the component and its findings."""
    if communities is not None and not communities:
        return []
    where = ["(p.name = ? COLLATE NOCASE OR p.alias = ? COLLATE NOCASE)"]
    args = [name.strip(), name.strip()]
    match = _version_match(version)
    if match:
        where.append(match[0])
        args += match[1]
    if communities is not None:
        cond, vals = _in("b.community", communities)
        where.append(cond)
        args += vals
    rows = [dict(r) for r in conn.execute(
        "SELECT p.build_id, p.ref, p.name, p.alias, p.version AS component_version, p.purl, p.cpe,"
        " p.system, p.not_shipped, b.community, MAX(b.pipeline_id) AS pipeline_id, pl.package,"
        " pl.version, pl.platform, MAX(b.published_at) AS published_at, s.scanned_ms"
        " FROM sbom_packages p JOIN builds b ON b.build_id = p.build_id"
        " JOIN sbom_scans s ON s.build_id = p.build_id"
        " LEFT JOIN pipelines pl ON pl.id = b.pipeline_id WHERE " + " AND ".join(where) +
        " GROUP BY p.build_id, p.ref ORDER BY published_at DESC, p.build_id DESC LIMIT ?",
        args + [int(limit)])]
    rules = vuln_triage.Rules.load(conn, {r["community"] for r in rows}, now=now)
    by = {}
    for f in _findings(conn, {r["build_id"]: r["community"] for r in rows}, rules):
        by.setdefault((f["build_id"], f["ref"]), []).append(
            dict({"id": f["vuln_id"], "severity": f["severity"],
                  "suppressed": f["rule"]["id"] if f["rule"] else "head" if f["head"] else None},
                 **({"head_by": f["head_by"]} if f["head"] and not f["rule"] else {})))
    for r in rows:
        r["system"] = bool(r["system"])
        r["findings"] = sorted(by.get((r["build_id"], r["ref"]), []),
                               key=lambda f: (SEVERITIES.index(f["severity"]), f["id"]))
    return rows


def names(conn, communities=None):
    """The package names (and bits names) in the indexed builds, for completion."""
    if communities is not None and not communities:
        return []
    q = "SELECT DISTINCT p.name, p.alias FROM sbom_packages p"
    args = []
    if communities is not None:
        cond, args = _in("b.community", communities)
        q += " JOIN builds b ON b.build_id = p.build_id WHERE " + cond
    out = set()
    for r in conn.execute(q, args):
        out.update(n for n in (r["name"], r["alias"]) if n)
    return sorted(out, key=str.lower)


def affected(conn, vuln_id, communities=None, limit=500, now=None):
    """The indexed builds a vulnerability was found in, newest first: the build,
    its release, the package and version, and the triage rule covering it."""
    if communities is not None and not communities:
        return []
    where, args = ["f.vuln_id = ? COLLATE NOCASE"], [vuln_id.strip()]
    if communities is not None:
        cond, vals = _in("b.community", communities)
        where.append(cond)
        args += vals
    rows = [dict(r) for r in conn.execute(
        "SELECT f.build_id, f.vuln_id, f.ref, f.severity, f.fixed_in, p.name, p.alias, p.top,"
        " p.version AS component_version,"
        " p.system, p.not_shipped, b.community, MAX(b.pipeline_id) AS pipeline_id, pl.package,"
        " pl.version, pl.platform, MAX(b.published_at) AS published_at"
        " FROM sbom_findings f JOIN sbom_packages p ON p.build_id = f.build_id AND p.ref = f.ref"
        " JOIN builds b ON b.build_id = f.build_id LEFT JOIN pipelines pl ON pl.id = b.pipeline_id"
        " WHERE " + " AND ".join(where) +
        " GROUP BY f.build_id, f.ref ORDER BY published_at DESC, f.build_id DESC LIMIT ?",
        args + [int(limit)])]
    rules = vuln_triage.Rules.load(conn, {r["community"] for r in rows}, now=now)
    hd = heads(conn, {r["build_id"] for r in rows})
    for r in rows:
        rule = rules.rule(r["community"], r["vuln_id"], r["name"], r["component_version"],
                          r["alias"])
        head = head_fix(hd, r["build_id"], r["name"], r["alias"], r.pop("top"),
                        r["component_version"], r.pop("fixed_in"))
        r["system"] = bool(r["system"])
        r["suppressed"] = rule["id"] if rule else "head" if head else None
        r["head_by"] = hd[r["build_id"]][2] if head and not rule else ""
    return rows
