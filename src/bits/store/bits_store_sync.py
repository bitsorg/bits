# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""A package store behind bits-store: --remote-store bits-store+https://host/store.

bits-store's tarballs format answers GET or HEAD <base>/<arch>/<hash> with a redirect
to the build of that hash, its file name in Bits-Object-Name; bits never lists. The
store token (bits login, ~/.bits/token) goes with every request to bits-store, never
to the redirect; a token the store does not take reads as anyone.

As a write store it uploads through bits-store: the revision marker under the
service's /MANIFESTS, then the build, staged and promoted once (first writer wins).
A build that may not be redistributed goes to the service's /restricted, which
bits-store keeps private (for the token's community) and signs; with a token and a
key under the trust dirs' restricted/, reads try it too, and keep a build from it
only when its signature verifies over the bytes downloaded.
"""

import base64
import hashlib
import io
import json
import os
import re
import sys
import threading
import time

import requests
import urllib3

from bits.store import rev_index
from bits.arch import effective_arch
from bits.errors import BitsError
from bits.log import debug, info, warning, die_on_error, ProgressPrint
from bits.store.rev_index import REVISION_TOKEN_PATTERN
from bits.store.source_store import store_token
from bits.store.sync import RemoteSync, binary_redistributable, writer_name
from bits.utilities import resolve_store_path, tarball_name

SCHEME = "bits-store+"
RESTRICTED = "restricted"  # at the service's root: builds that may not be redistributed
RESTRICTED_DOMAIN = b"bits-restricted-build v1\n"   # what bits-store's signature covers first
_GROUP = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
TRIES = 3                  # a network failure, 5xx or 429 is tried again; a 404 never
_NAME = re.compile(r"[A-Za-z0-9._~+!@=,:-]{1,255}")   # bits-store's path rules
_REDIRECTS = (301, 302, 303, 307, 308)
_FAILED = (requests.RequestException, urllib3.exceptions.HTTPError, OSError, ValueError)
_REVISION = re.compile(REVISION_TOKEN_PATTERN)
_HASH = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
ONE_PUT = 5 << 30          # bits-store's most for one PUT; larger in parts of PART
PART = 1 << 30
BUSY_WAIT = 10             # seconds between completes while another promote runs
_UNSIGNED = "its signature does not verify"


class StoreWriteError(BitsError):
  pass


def restricted_statement(arch, pkg_hash, group, name, sha256_hex):
  """What bits-store signs for a restricted build (bits-store's restrictedStatement)."""
  return RESTRICTED_DOMAIN + json.dumps(
      {"arch": arch, "group": group, "hash": pkg_hash, "name": name, "sha256": sha256_hex},
      sort_keys=True, separators=(",", ":")).encode()


class BitsStoreSync(RemoteSync):
  def __init__(self, remote_store, architecture, workdir, insecure=False, timeout=(10, 60),
               writable=False) -> None:
    self.remote_store = remote_store
    self.base = remote_store[len(SCHEME):].rstrip("/")
    u = requests.utils.urlparse(self.base)
    self.root = "%s://%s" % (u.scheme, u.netloc)     # the service's, for its /MANIFESTS
    self.restricted = "%s/%s" % (self.root, RESTRICTED)
    self.write_store = remote_store if writable else ""
    self.architecture = architecture
    self.workdir = workdir
    self.verify = not insecure
    self.timeout = timeout
    self.token = self.write_token = store_token(self.base)   # reads may drop theirs
    die_on_error(writable and not self.write_token,
               "%s takes uploads with a store token only (bits login; over https)" % self.base)
    self._local = threading.local()      # a session per thread: the plan asks from 16
    self._lock = threading.Lock()
    self._private = {}                   # (arch, hash) -> the group whose /restricted build it is
    self._verified = {}                  # (arch, hash) -> "sha256:<hex>" of one whose signature verified
    self._writers = {}                   # (arch, hash) -> who uploaded it (Bits-Object-By)
    self._restricted_refused = False     # the token may not read /restricted: not asked again
    self._restricted_keys = None

  def probe_url(self):
    return self.base

  def _session(self):
    if getattr(self._local, "session", None) is None:
      self._local.session = requests.Session()
    return self._local.session

  def _ask(self, method, url, body=None, content=False, timeout=None, write=False):
    """bits-store's answer to *method* on *url*, tried again on failures; the token
    dropped, once said, when bits-store does not take it for a package read. A write
    (*body*, JSON) and *content* read the answer's body; *write*: a read for one."""
    for attempt in range(TRIES):
      if attempt:
        time.sleep(0.5 * 2 ** attempt)
      token = self.write_token if body is not None or write else self.token
      headers = {"Authorization": "Bearer " + token} if token else {}
      try:
        # GET for a GET-signed redirect (presigned URLs sign their method); a read
        # streamed so an answer with a body is never read
        with self._session().request(method, url, headers=headers, json=body, allow_redirects=False,
                                     stream=body is None and not content, timeout=timeout or self.timeout,
                                     verify=self.verify) as r:
          if r.status_code in (401, 403) and headers and body is None and not write and url.startswith(self.base + "/"):
            with self._lock:                 # said once, whatever thread asks first
              if self.token:
                warning("%s does not take your store token (bits login?): reading as anyone", self.base)
                self.token = None
            continue
          if r.status_code < 500 and r.status_code != 429:
            return r
          debug("%s: %s", url, r.status_code)
      except _FAILED as exc:
        debug("%s: %s", url, exc)
    return None

  def _keys(self):
    """The keys bits-store signs restricted builds with ({} without cryptography):
    none, and /restricted is neither read nor written (nothing could be reused)."""
    if self._restricted_keys is None:
      try:
        from bits.trust.signatures import load_restricted_keys
        self._restricted_keys = load_restricted_keys()
      except Exception as exc:  # pylint: disable=broad-except
        debug("restricted keys: %s", exc)
        self._restricted_keys = {}
    return self._restricted_keys

  def stores_restricted(self):
    """Uploads keep a build that may not be redistributed private (/restricted)."""
    return bool(self.write_store) and bool(self._keys())

  def stored_privately(self, arch, pkg_hash):
    """The build of *pkg_hash* was found in /restricted (its signature checked on download)."""
    return (arch, pkg_hash) in self._private

  def verified_private(self, arch, pkg_hash):
    """"sha256:<hex>" of the /restricted build downloaded with a valid signature, or None."""
    return self._verified.get((arch, pkg_hash))

  def writer_of(self, arch, pkg_hash):
    """Who uploaded the build of (arch, hash), as bits-store answered it last, or None."""
    return self._writers.get((arch, pkg_hash))

  def _find(self, method, arch, pkg_hash):
    """(file name, redirect) of the build of *pkg_hash*, or (None, None)."""
    return self._locate(method, arch, pkg_hash)[:2]

  def _locate(self, method, arch, pkg_hash, private_first=False):
    """(name, redirect, group) of the build of *pkg_hash*: the store's (group None),
    or with a token (and the keys to check them) /restricted's, after the store
    or before for one that may not be redistributed; (None, None, None) if none."""
    areas = [self.base]
    if self.token and not self._restricted_refused and self._keys():
      areas.insert(0 if private_first else 1, self.restricted)
    for base in areas:
      name, location, group = self._find_in(base, method, arch, pkg_hash)
      if name:
        if base != self.restricted:
          return name, location, None
        self._private[(arch, pkg_hash)] = group
        return name, location, group
    return None, None, None

  def _find_in(self, base, method, arch, pkg_hash, write=False):
    """(name, redirect, group) of the build under *base*; the group of /restricted's
    (where its signature was made), else ""."""
    url = "%s/%s/%s" % (base, arch, pkg_hash)
    r = self._ask(method, url, write=write)
    private = base == self.restricted
    if r is not None and r.status_code in (401, 403) and private and not write:
      with self._lock:
        if not self._restricted_refused:
          debug("%s: the store token may not read it (%d): not asked again", self.restricted, r.status_code)
          self._restricted_refused = True
    if r is None or r.status_code not in _REDIRECTS or not r.headers.get("Location"):
      debug("%s: %s", url, r.status_code if r is not None else "no answer")   # 404: not stored
      return None, None, ""
    name, group = r.headers.get("Bits-Object-Name", ""), r.headers.get("Bits-Object-Group", "")
    self._writers[(arch, pkg_hash)] = writer_name(r.headers.get("Bits-Object-By"))
    if not _NAME.fullmatch(name) or name in (".", "..") or not name.endswith("." + arch + ".tar.gz"):
      debug("%s: ignoring the unsafe or foreign name %r", url, name)   # never a path outside
      return None, None, ""
    if private and not _GROUP.fullmatch(group):
      debug("%s: no group named: not one to verify", url)
      return None, None, ""
    return name, requests.compat.urljoin(url, r.headers["Location"]), group if private else ""

  def _vouch(self, arch, pkg_hash, group, name, sha256_hex, signature):
    """Whether bits-store's *signature* ("<key id>:<base64>") of the restricted build
    verifies with a key under the trust dirs' restricted/."""
    kid, _, sig = str(signature or "").partition(":")
    pub = self._keys().get(kid)
    try:
      pub.verify(base64.b64decode(sig, validate=True),
                 restricted_statement(arch, pkg_hash, group, name, sha256_hex))
    except Exception:     # no such key, not base64, not the signature: never kept
      return False
    self._verified[(arch, pkg_hash)] = "sha256:" + sha256_hex
    return True

  def list_store_tarballs(self, arch, pkg_hash):
    """The name of the build of *pkg_hash*, as a one-item list, or []."""
    name, _ = self._find("HEAD", arch, pkg_hash)
    return [name] if name else []

  def fetch_tarball(self, spec) -> None:
    arch = effective_arch(spec, self.architecture)
    pattern = re.compile(r"^{}-{}(?:-{})?\.{}\.tar\.gz$".format(
        re.escape(spec["package"]), re.escape(spec["version"]), REVISION_TOKEN_PATTERN, re.escape(arch)))
    for pkg_hash in spec["remote_hashes"]:            # one already here is used as it is
      directory = os.path.join(self.workdir, resolve_store_path(arch, pkg_hash))
      if os.path.isdir(directory) and any(pattern.match(f) and os.path.isfile(os.path.join(directory, f))
                                          for f in os.listdir(directory)):
        debug("Previously downloaded tarball for %s with hash %s, reusing", spec["package"], pkg_hash)
        return
    for pkg_hash in spec["remote_hashes"]:
      name, location, group = self._locate("GET", arch, pkg_hash, private_first=not binary_redistributable(spec))
      if name and pattern.match(name):
        check = None if group is None else (
            lambda sha, sig, h=pkg_hash: self._vouch(arch, h, group, name, sha, sig))
        self._download(location, os.path.join(self.workdir, resolve_store_path(arch, pkg_hash)),
                       name, spec, check)
        return
    debug("Nothing fetched for %s (%s)", spec["package"], ", ".join(spec["remote_hashes"]))

  def _download(self, location, directory, name, spec, check=None):
    """The build at *location* into *directory*/*name*, whole or not at all; with
    *check(sha256 hex, signature)*, only when it says yes."""
    os.makedirs(directory, exist_ok=True)
    dest = os.path.join(directory, name)
    progress = ProgressPrint("Downloading tarball for %s@%s" % (spec["package"], spec["version"]),
                             min_interval=5.0)
    why = ""
    for attempt in range(TRIES):
      if attempt:
        time.sleep(0.5 * 2 ** attempt)
      why = self._get(location, dest, progress, check)
      if not why:
        progress.end("done")
        return
      if why.startswith("HTTP 4") or why == _UNSIGNED:
        break                                  # the redirect expired or was refused
    progress.end("failed", error=True)
    warning("%s: download failed (%s); it will be built", name, why)

  def _get(self, location, dest, progress, check=None):
    """"" once *location* is in *dest* (and *check* says yes), else why not; never a
    partial or unchecked file."""
    tmp = "%s.%d.%s.part" % (dest, os.getpid(), os.urandom(4).hex())
    try:
      with self._session().get(location, stream=True, timeout=self.timeout, verify=self.verify) as r:
        if r.status_code != 200:
          return "HTTP %d" % r.status_code
        size, want, sha = 0, r.headers.get("Content-Length"), hashlib.sha256()
        with open(tmp, "wb") as f:
          for chunk in r.raw.stream(1 << 20, decode_content=False):   # the bytes as stored
            f.write(chunk)
            sha.update(chunk)
            size += len(chunk)
            if want:
              progress("[%.0f%%] downloaded...", 100 * size / max(int(want), 1))
        if want is not None and size != int(want):
          return "%d of %s bytes" % (size, want)
        if check is not None and not check(sha.hexdigest(), r.headers.get("x-amz-meta-bits-signature")):
          return _UNSIGNED
        os.replace(tmp, dest)
        return ""
    except _FAILED as exc:
      return str(exc) or type(exc).__name__
    finally:
      if os.path.exists(tmp):
        os.unlink(tmp)

  def fetch_symlinks(self, spec) -> None:
    pass                     # a hash-only store: no dist links to read

  def read_rev_markers(self, package, version, arch):
    """{revision: hash} of the version's revision markers, from ?revisions; {} when
    there are none or bits-store does not answer."""
    if not all(_NAME.fullmatch(x) for x in (arch, package, version)):
      return {}
    url = "%s/%s?revisions" % (self.root, rev_index.marker_prefix(arch, package, version)[:-1])
    r = self._ask("GET", url, content=True)
    try:
      if r is None or r.status_code != 200:
        raise ValueError(r.status_code if r is not None else "no answer")
      return {rev: h for rev, h in r.json().items()
              if isinstance(h, str) and _REVISION.fullmatch(rev) and _HASH.fullmatch(h)}
    except (ValueError, AttributeError) as exc:
      debug("rev-index: %s: %s", url, exc)
      return {}

  def read_rev_marker(self, package, version, revision, arch):
    """The hash one marker holds (revision "": no_revision's), or None."""
    if not all(_NAME.fullmatch(x) for x in (arch, package, version)):
      return None
    try:
      got = self.get_key(rev_index.marker_key(arch, package, version, revision))
    except StoreWriteError as exc:
      debug("rev-index: %s", exc)
      return None
    h = (got or b"").decode("utf-8", "replace").strip()
    return h if _HASH.fullmatch(h) else None

  create_only = True              # what is stored stays: a write of a name taken is refused

  def get_key(self, key):
    """The object *key* (under one of bits-store's bindings: MANIFESTS/, BUILDS/) as
    bytes; None when there is none. StoreWriteError when bits-store cannot say."""
    url = "%s/%s" % (self.root, key)
    r = self._ask("GET", url)
    if r is not None and r.status_code == 404:
      return None
    if r is None or r.status_code not in _REDIRECTS or not r.headers.get("Location"):
      raise StoreWriteError("%s: %s" % (url, r.status_code if r is not None else "no answer"))
    loc = requests.compat.urljoin(url, r.headers["Location"])
    for attempt in range(TRIES):
      if attempt:
        time.sleep(0.5 * 2 ** attempt)
      try:
        with self._session().get(loc, timeout=self.timeout, verify=self.verify) as got:
          if got.status_code == 200:
            return got.content
          if got.status_code == 404:
            return None
          if got.status_code < 500 and got.status_code != 429:     # final, as _download says
            raise StoreWriteError("%s: %s from the store" % (key, got.status_code))
          debug("%s: %s", key, got.status_code)
      except _FAILED as exc:
        debug("%s: %s", key, exc)
    raise StoreWriteError("%s: the store did not answer" % url)

  def put_key(self, key, data, expire_days=None):
    """*data* as the object *key*: True when written, False when the name is taken."""
    return self._upload("%s/%s" % (self.root, key), data=data, expire_days=expire_days) is not None

  def _area(self, spec):
    """Where *spec*'s build goes: the store, or /restricted when it may not be redistributed."""
    return self.base if binary_redistributable(spec) else self.restricted

  def writestore_has_tarball(self, spec, architecture=None):
    if not self.write_store:
      return False
    arch = effective_arch(spec, architecture or self.architecture)
    return bool(self._find_in(self._area(spec), "HEAD", arch, spec["hash"], write=True)[0])

  def upload_symlinks_and_tarball(self, spec):
    """The revision marker, then the build; a build already stored is kept, and
    the sha256 of what the store holds recorded in store_tarball_sha256. False:
    a restricted build bits-store did not store (kept on this host, as before)."""
    if not self.write_store:
      return None
    arch = effective_arch(spec, self.architecture)
    name = tarball_name(spec, arch)
    if not (_NAME.fullmatch(name) and _NAME.fullmatch(spec["version"]) and _HASH.fullmatch(spec["hash"])):
      raise StoreWriteError("%s (%s): not a name bits-store takes" % (name, spec["hash"]))
    path = os.path.join(self.workdir, resolve_store_path(arch, spec["hash"]), name)
    base = self._area(spec)
    url = "%s/%s/%s" % (base, arch, spec["hash"])
    try:
      self.write_rev_marker(spec, arch)     # refused for a restricted build: kept here, as below
      sha = None if self._find_in(base, "HEAD", arch, spec["hash"], write=True)[0] else \
          self._upload(url, path, name=name, expire_days=spec.get("store_expire_days"))
    except StoreWriteError as exc:
      if base != self.restricted:
        raise

      # refused (no capability or binding), unsigned (the signer without its key), or down
      warning("%s: not stored, kept on this host (%s)", name, exc)
      return False
    spec["store_tarball_sha256"] = sha or self._stored_sha256(base, arch, spec, name)
    if not sha:                          # kept the build another wrote: whose it is
      spec["store_tarball_by"] = self._writers.get((arch, spec["hash"])) or "unknown"
      info("%s: kept the stored build, uploaded by %s", name, spec["store_tarball_by"])
    return None

  def claim_rev_marker(self, package, version, revision, arch, pkg_hash):
    if not self.write_store:
      return None
    key = rev_index.marker_key(arch, package, version, revision)
    if self._upload("%s/%s" % (self.root, key), data=pkg_hash.encode()):
      return pkg_hash                  # written once: bits-store refuses a second writer
    return self.read_rev_markers(package, version, arch).get(revision)

  def write_rev_marker(self, spec, arch):
    """This build's write-once revision marker; one taken by another hash stops a
    fixed revision label, as with the other stores."""
    rev = str(spec.get("revision") or "")
    if (not rev and not spec.get("no_revision")) or rev.startswith("local"):
      return
    key = rev_index.marker_key(arch, spec["package"], spec["version"], rev)
    recorded = None                # unwritten, the revision could be handed out again: an error
    if not self._upload("%s/%s" % (self.root, key), data=spec["hash"].encode()):
      recorded = self.read_rev_marker(spec["package"], spec["version"], rev, arch) if not rev \
          else self.read_rev_markers(spec["package"], spec["version"], arch).get(rev)
      die_on_error(not rev and not recorded,            # taken, by whom unknown: enforced
                   rev_index.label_unrecorded(spec["package"], spec["version"], "its marker unreadable"))
    fixed = (spec.get("force_revision") or spec.get("no_revision")) \
        and not spec.get("_revision_policy_hash_injected")
    die_on_error(bool(fixed and recorded) and recorded != spec["hash"],
               rev_index.fixed_label_taken(spec["package"], spec["version"], rev, recorded, spec["hash"]))

  def _upload(self, url, path=None, data=None, name=None, expire_days=None):
    """*path*'s bytes (or *data*) to *url* through bits-store: their "sha256:<hex>"
    once stored, None when the name or hash holds a file already. With *expire_days*
    the store deletes it that many days later (a nightly's)."""
    size = len(data) if data is not None else os.path.getsize(path)
    parts = size > ONE_PUT
    sha, md5, part_md5 = _checksums(path, data, PART if parts else 0)
    start = {"size": size, "sha256": sha[len("sha256:"):]}
    start.update({"part_size": PART, "part_md5": part_md5} if parts else {"md5": md5})
    if name:
      start["name"] = name
    if expire_days:
      start["expire_days"] = int(expire_days)
    r = self._ask("POST", url + "?uploads", body=start)
    if r is not None and r.status_code == 409:
      return None
    if expire_days and r is not None and r.status_code == 400:
      raise StoreWriteError("%s: HTTP 400 %s (with expire_days, from system: nightly: expire_after, "
                            "which a bits-store older than 2026-12-07 refuses)" % (url, r.text[:200]))
    answer = _json(r, 201, url)
    puts = answer.get("parts") or [answer]

    # a build's upload is shown as its download is; in parts, each part said where
    # there is no terminal for the progress (CI logs)
    progress = ProgressPrint("Uploading %s" % name, min_interval=5.0) if name else None
    each_part = parts and name and not sys.stdout.isatty()   # as ProgressPrint decides
    for i, part in enumerate(puts):
      done = i * PART if parts else 0
      shown = (lambda n: progress("[%.0f%%] uploaded...", 100 * (done + n) / max(size, 1))) if progress else None
      try:
        self._put(part, path, data, done, min(PART, size - done) if parts else size, shown)
      except BaseException:
        if progress:
          progress.end("failed", error=True)
        raise
      if each_part:
        info("%s: part %d of %d uploaded", name, i + 1, len(puts))
    if progress:
      progress.end("done")
    if parts and name:                               # after end(): never on the spinner's line
      info("%s: bits-store is storing it (%d MiB)", name, size >> 20)
    wait = 2 * (600 + (size >> 25)) + 300            # bits-store's own time for a complete
    deadline = time.monotonic() + wait
    while True:                                      # "busy": a promote of the name is running
      r = self._ask("POST", "%s?complete=%s" % (url, answer.get("id")), body={}, timeout=(10, wait))
      if r is None or r.status_code != 409 or _json(r, 409, url).get("error") != "busy" \
         or time.monotonic() > deadline:
        break
      time.sleep(BUSY_WAIT)
    if r is not None and r.status_code == 409 and _json(r, 409, url).get("error") == "exists":
      return None
    _json(r, 201, url)
    return sha

  def _put(self, part, path, data, offset, size, shown=None):
    """One presigned PUT of *size* bytes at *offset*, tried again on failures;
    *shown* is told the bytes sent so far."""
    why = ""
    for attempt in range(TRIES):
      if attempt:
        time.sleep(0.5 * 2 ** attempt)
      try:
        with (open(path, "rb") if path else io.BytesIO(data)) as f:
          with self._session().put(part["url"], data=_Slice(f, offset, size, shown), headers=part.get("headers") or {},
                                   timeout=self.timeout, verify=self.verify) as r:
            if r.status_code == 200:
              return
            why = "HTTP %d" % r.status_code
            if r.status_code < 500:
              break
      except _FAILED as exc:
        why = str(exc) or type(exc).__name__
    raise StoreWriteError("upload: %s" % why)

  def _stored_sha256(self, base, arch, spec, name):
    """The sha256 of the build bits-store holds for the hash under *base*: the one
    its writer recorded, else of its bytes."""
    stored, location, _ = self._find_in(base, "GET", arch, spec["hash"], write=True)
    if not location:
      raise StoreWriteError("%s/%s: stored, but bits-store does not return it" % (arch, spec["hash"]))
    if stored != name:
      warning("%s: the store keeps %s for hash %s", name, stored, spec["hash"])
    digest = hashlib.sha256()
    try:
      with self._session().get(location, stream=True, timeout=self.timeout, verify=self.verify) as r:
        if r.status_code != 200:
          raise StoreWriteError("%s: HTTP %d" % (stored, r.status_code))
        recorded = r.headers.get("x-amz-meta-sha256", "")
        if _SHA256.fullmatch(recorded):
          return recorded
        for chunk in r.raw.stream(1 << 20, decode_content=False):
          digest.update(chunk)
    except _FAILED as exc:
      raise StoreWriteError("%s: %s" % (stored, exc)) from exc
    return "sha256:" + digest.hexdigest()

  def upload_shell_command(self, spec):
    return None

  def fetch_source(self, url_checksum, filename, dest_dir) -> bool:
    return False             # sources: the site's sources store (store.sources)

  def upload_source(self, local_path, url_checksum, filename) -> None:
    pass


def _checksums(path, data, part):
  """("sha256:<hex>", MD5 in base64, with *part* each part's MD5 in base64) in one pass."""
  sha, md5, parts, this, left = hashlib.sha256(), hashlib.md5(), [], hashlib.md5(), part
  with (open(path, "rb") if path else io.BytesIO(data)) as f:
    for chunk in iter(lambda: f.read(min(1 << 20, left) if part else 1 << 20), b""):
      sha.update(chunk)
      md5.update(chunk)
      if part:
        this.update(chunk)
        left -= len(chunk)
        if not left:
          parts.append(base64.b64encode(this.digest()).decode())
          this, left = hashlib.md5(), part
  if part and left != part:
    parts.append(base64.b64encode(this.digest()).decode())
  return "sha256:" + sha.hexdigest(), base64.b64encode(md5.digest()).decode(), parts


def _json(r, want, url):
  """The JSON answer *r* when its status is *want*, else StoreWriteError."""
  if r is None:
    raise StoreWriteError("%s: no answer" % url)
  try:
    answer = r.json() if r.content else {}
  except ValueError:
    answer = {}
  if r.status_code != want or not isinstance(answer, dict):
    raise StoreWriteError("%s: HTTP %d %s" % (url.split("?")[0], r.status_code, answer.get("error", "")
                                               if isinstance(answer, dict) else ""))
  return answer


class _Slice:
  """*size* bytes of *f* from *offset*, read as requests streams a body; *shown*,
  if any, told the bytes read so far."""
  def __init__(self, f, offset, size, shown=None):
    f.seek(offset)
    self.f, self.left, self.size, self.shown = f, size, size, shown

  def __len__(self):
    return self.size

  def read(self, n=-1):
    n = self.left if n is None or n < 0 else min(n, self.left)
    chunk = self.f.read(n)
    self.left -= len(chunk)
    if self.shown:
      self.shown(self.size - self.left)
    return chunk
