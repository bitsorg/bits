# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Cached, authenticated read-through proxy for the GitHub REST reads the console
does when browsing packages (repo trees, tags, branches, blob metadata, repo meta,
two commits compared).

The browser hits these UNAUTHENTICATED — 60 req/hr per user IP — and runs out,
which is what makes package browsing fail on busy days. Here one shared read-only
token (5000/hr) plus a short TTL cache with ETag revalidation serves every user
from a single upstream fetch, so no one burns their own limit. A 304 from GitHub
does not count against the rate limit, so keeping the cache warm is ~free.

PUBLIC DATA ONLY. The token MUST be a public-read token (a no-scope classic token
is enough): this proxy is unauthenticated to callers, so a token that could read
private repos would expose them. The route is locked to GET of the handful of
read SHAPES the console uses under /repos/<owner>/<repo>/... — never an open proxy,
never a write, never a redirect off GitHub. Owners are arbitrary by design (recipe
providers resolve to any GitHub owner), so the optional owner allowlist only
narrows further; it is not the primary gate — the path-shape allowlist is.
"""

import logging
import re
import threading
import time
import urllib.parse

import requests

_GITHUB = "https://api.github.com"
_log = logging.getLogger("console_backend.catalog")

# The exact read shapes the console fetches (query already stripped before match):
#   /repos/{o}/{r}                 repo meta
#   /repos/{o}/{r}/git/trees/...   recursive tree
#   /repos/{o}/{r}/git/blobs/...   recipe file blob
#   /repos/{o}/{r}/tags            tags
#   /repos/{o}/{r}/branches        branches
#   /repos/{o}/{r}/compare/A...B   two commits, by their ids: how far apart they are
_SHAPES = re.compile(r"^/repos/[^/]+/[^/]+(?:|/git/trees/.+|/git/blobs/.+|/tags|/branches"
                     r"|/compare/[0-9a-f]{7,40}\.\.\.[0-9a-f]{7,40})$")

# Every segment as GitHub names it: no "%" (requests decodes it, then urllib3 drops
# "%2e%2e" segments: CG1), no empty, "." or ".." segment, which would move the path.
_SEGMENT = re.compile(r"[A-Za-z0-9._~:@+-]+")


# The query parameters the console sends, and their values: anything else would be
# another cache entry and another call to GitHub for the same answer.
_QUERY = {"recursive": re.compile(r"1"), "per_page": re.compile(r"[1-9][0-9]?|100")}


def query(raw):
  """The query of a read in one spelling ("" for none); None when *raw* holds a
  parameter or a value the console does not send, or one twice."""
  pairs = urllib.parse.parse_qsl(raw, keep_blank_values=True)
  names = [k for k, _v in pairs]
  if len(set(names)) != len(names) or any(
          k not in _QUERY or not _QUERY[k].fullmatch(v) for k, v in pairs):
    return None
  return urllib.parse.urlencode(sorted(pairs))


class CatalogCache:
  def __init__(self, token="", owners=(), ttl=300, timeout=10,
               max_entries=2048, max_bytes=32 * 1024 * 1024, github=None,
               max_total_bytes=256 * 1024 * 1024):
    # github: () -> (api_url, Authorization value or ""), e.g. through the
    # credentials proxy (credproxy.github); else straight, with *token*.
    self._github = github or (lambda: (_GITHUB, "Bearer " + token if token else ""))
    self._owners = {o.lower() for o in owners}
    self._ttl = int(ttl)
    self._timeout = timeout
    self._max = max_entries
    self._max_bytes = max_bytes
    self._max_total, self._total = max_total_bytes, 0     # all the bodies kept, together
    self._lock = threading.Lock()
    self._store = {}   # full-path(+query) -> {etag, body(bytes), ctype, ts}
    if not github and not token:
      _log.warning("catalog proxy has no GitHub token: upstream reads are "
                   "unauthenticated (shared 60/hr). Set BITS_GITHUB_TOKEN "
                   "(public-read) to raise the limit to 5000/hr.")

  def allowed(self, path):
    """`path` is the path portion (query stripped). Locked to the console's read
    shapes; rejects traversal; then, if an owner allowlist is set, the owner too."""
    if not _SHAPES.match(path) or not all(
            _SEGMENT.fullmatch(seg) and seg not in (".", "..") for seg in path.split("/")[1:]):
      return False
    owner = path.split("/")[2].lower()
    return (not self._owners) or (owner in self._owners)

  def _headers(self, etag=None, authorization=""):
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if authorization:
      h["Authorization"] = authorization
    if etag:
      h["If-None-Match"] = etag
    return h

  def _read_capped(self, r):
    """Stream the body but stop past the cap so a huge/abusive response can't
    blow up memory. Returns bytes, or None if it exceeds max_bytes."""
    total, chunks = 0, []
    for ch in r.iter_content(65536):
      total += len(ch)
      if total > self._max_bytes:
        return None
      chunks.append(ch)
    return b"".join(chunks)

  def fetch(self, full):
    """full = path + optional '?query'. Returns (status, body_bytes, content_type).
    Serves fresh-from-cache within TTL (refreshing recency); else conditionally
    revalidates; serves stale on any upstream error or rate-limit so browsing
    never hard-fails. Never follows redirects; caps the body size."""
    now = time.time()
    with self._lock:
      ent = self._store.get(full)
      if ent and now - ent["ts"] < self._ttl:
        ent["ts"] = now                       # LRU: recency on hit
        return 200, ent["body"], ent["ctype"]
    try:
      api, authorization = self._github()
      r = requests.get(api + full, headers=self._headers(ent.get("etag") if ent else None, authorization),
                       timeout=self._timeout, allow_redirects=False, stream=True)
    except OSError:  # a network error, or the credentials proxy is down
      if ent:
        return 200, ent["body"], ent["ctype"]   # stale on network error
      return 502, b'{"message":"catalog: GitHub cannot be reached now"}', "application/json"
    try:
      code = r.status_code
      if code == 304 and ent:
        with self._lock:
          ent["ts"] = now                      # revalidated: free refresh
        return 200, ent["body"], ent["ctype"]
      body = self._read_capped(r)
      if body is None:                             # oversized upstream body
        if ent:
          return 200, ent["body"], ent["ctype"]
        return 502, b'{"message":"catalog: upstream response too large"}', "application/json"
      ctype = r.headers.get("Content-Type", "application/json")
      if code == 200:
        entry = {"etag": r.headers.get("ETag"), "body": body, "ctype": ctype, "ts": now}
        with self._lock:
          self._total += len(body) - len(self._store.pop(full, {"body": b""})["body"])
          # The oldest go, until this one fits in the number and in the bytes kept.
          while self._store and (len(self._store) >= self._max or self._total > self._max_total):
            oldest = min(self._store, key=lambda k: self._store[k]["ts"])
            self._total -= len(self._store.pop(oldest)["body"])
          self._store[full] = entry
        return 200, body, ctype
      if ent:
        return 200, ent["body"], ent["ctype"]    # stale on 403/5xx/rate-limit
      return code, body, ctype
    finally:
      r.close()
