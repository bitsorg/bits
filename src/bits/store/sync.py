# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Sync backends for bits."""

import glob
import os
import os.path
import re
import sys
import threading
import time
import requests
from requests.exceptions import RequestException
from urllib.parse import quote

from bits.cmd import execute
from bits.log import debug, info, error, warning, die_on_error, ProgressPrint
from bits.utilities import resolve_store_path, resolve_links_path, symlink, tarball_name, ver_rev
from bits.arch import effective_arch
from bits.store.rev_index import REVISION_TOKEN_PATTERN
from bits import site
import posixpath
from bits.store import rev_index, source_store
from urllib.parse import unquote
import stat
import subprocess
import hashlib


# S3 endpoint of b3:// stores when neither CLI nor env gives one: the site's
# store.s3_endpoint (CERN S3 in 10-CERN.yaml, as aliBuild had it).
DEFAULT_S3_ENDPOINT = site.get("store.s3_endpoint")   # None: boto3's own default

# Default private file to read S3 credentials from when they are not in the
# environment: ~/.bits/s3keys (alongside ~/.bits/gitlab-token). Override with
# $BITS_AWS_KEYS_FILE.
DEFAULT_AWS_KEYS_FILE = site.get("paths.s3_keys_file") or "~/.bits/s3keys"

def redistributable_forms(value) -> frozenset:
  """Parse a ``redistributable:`` value into the set of distributable forms.

  One hash-excluded recipe key covers both forms of a package:

    * ``all``      — sources and binaries may be redistributed (the default);
    * ``binaries`` — only the binaries (e.g. a vendor EULA permitting runtime
                     redistribution while the sources are proprietary);
    * ``sources``  — only the sources (e.g. free source whose binary links
                     something restricted);
    * ``none``     — neither form ("no redistribution" clauses cover both the
                     source code and the executables — CPC, QGRAF, …).

  Legacy booleans are accepted: ``true`` = ``all``, ``false`` = ``none`` (old
  recipes and already-written manifests). An unrecognised value is treated as
  ``none`` — fail closed, a typo must never publish a restricted package —
  with a warning.
  """
  if value is None or value is True:
    return frozenset({"binaries", "sources"})
  if value is False:
    return frozenset()
  v = str(value).strip().lower()
  if v in ("all", "true", ""):
    return frozenset({"binaries", "sources"})
  if v == "binaries":
    return frozenset({"binaries"})
  if v == "sources":
    return frozenset({"sources"})
  if v in ("none", "false"):
    return frozenset()
  warning("unrecognised redistributable: %r — treating as 'none' (fail "
          "closed); valid values: all, binaries, sources, none", value)
  return frozenset()


def safe_link_pair(name, target):
  """Validate an UNTRUSTED (symlink name, symlink target) pair from a store.

  Every fetch_symlinks backend uses this ONE rule so no backend can lag the
  others (a store listing/manifest is remote data; a hostile or MITM'd store
  must not plant symlinks outside the links dir or point them outside the
  store tree). The NAME must be a plain basename; the TARGET, after stripping
  an optional leading ``../../`` (the store-relative prefix every legitimate
  target carries), must normalise to a path that neither climbs (``..``) nor
  is absolute.

  Returns the normalised ``../../``-prefixed target, or None to refuse.
  """
  if not name or name in (".", "..") or "/" in name or "\\" in name:
    return None
  t = str(target)
  if t.startswith("../../"):
    t = t[len("../../"):]
  t = posixpath.normpath(t)
  if t.startswith("..") or t.startswith("/") or "\\" in t:
    return None
  return "../../" + t


def binary_redistributable(spec) -> bool:
  """May this package's BINARY artifact be uploaded to the store / published?

  With the store potentially world-readable, uploading IS redistribution.
  """
  return "binaries" in redistributable_forms(spec.get("redistributable"))


def may_upload(sync_helper, spec) -> bool:
  """Whether *spec*'s build may go to *sync_helper*'s write stores: any that may be
  redistributed; the others only when every write store keeps them private."""
  return binary_redistributable(spec) or (sync_helper is not None and sync_helper.stores_restricted())


def sources_redistributable(spec) -> bool:
  """May this package's SOURCE archives be mirrored to the store?"""
  return "sources" in redistributable_forms(spec.get("redistributable"))


class SourceUploadGate:
  """Sync-helper proxy that DROPS source-archive uploads.

  Used for packages whose recipe forbids source redistribution: fetching FROM
  the store mirror stays allowed (reading is not distribution by us), but a
  freshly downloaded upstream archive must not be pushed to a store that third
  parties may read. Everything else delegates to the wrapped helper.
  """

  def __init__(self, inner):
    self._inner = inner

  def __getattr__(self, name):
    return getattr(self._inner, name)

  def upload_source(self, local_path, url_checksum, filename) -> None:
    debug("NOT archiving source %s to the remote store: the recipe forbids "
          "source redistribution (redistributable: binaries|none)", filename)

  def fetch_source_from(self, url_checksum, filename, dest_dir, source):
    # nor may a store be asked to fetch it: what it fetches it serves
    return self._inner.fetch_source_from(url_checksum, filename, dest_dir, None)


class SourceStoreSync:
  """Sync-helper proxy that asks bits-store's sources binding (source_store) for a
  source archive before the wrapped helper does. Everything else delegates."""

  def __init__(self, inner, store):
    self._inner, self._store = inner, store
    # every store asked for a source, in order, for progress lines
    self.remote_store = ",".join(str(s) for s in (store.base, getattr(inner, "remote_store", "")) if s)

  def __getattr__(self, name):
    return getattr(self._inner, name)

  def fetch_source_from(self, url_checksum, filename, dest_dir, source):
    """The store the archive came from, or what the wrapped helper returns."""
    if self._store.fetch(url_checksum, filename, dest_dir, source):
      return self._store.base
    found = self._inner.fetch_source_from(url_checksum, filename, dest_dir, source)
    return (getattr(self._inner, "remote_store", "") or True) if found is True else found


def source_sync_for(spec, sync_helper):
  """Return *sync_helper* for *spec*'s sources: behind the site's sources store,
  if there is one (source_store), and dropping source uploads and store fetches
  when *spec* forbids source redistribution; then the site's restricted sources
  store is asked first, and may fetch (it keeps them private). None passes through
  without a store."""
  store = source_store.configured()
  if store is not None:
    sync_helper = SourceStoreSync(sync_helper or NoRemoteSync(), store)
  if sources_redistributable(spec):
    return sync_helper
  if sync_helper is not None:
    sync_helper = SourceUploadGate(sync_helper)
  restricted = source_store.configured_restricted()
  if restricted is not None:
    sync_helper = SourceStoreSync(sync_helper or NoRemoteSync(), restricted)
  return sync_helper


# S3 user-metadata key holding the sha256 of an uploaded content tarball. A
# .tar.gz is not byte-reproducible, so key existence alone cannot tell us whether
# the store holds the same bytes the build manifest records; this lets the upload
# path compare cheaply (HEAD) and overwrite when they differ, keeping the store
# consistent with the manifest that `bits sign` signs.
_SHA256_META = "sha256"
S3CMD_GET_TIMEOUT = 3600   # s: a read of a stored tarball ends after this long (s3cmd info's: 120)


def writer_name(value):
  """Who uploaded a stored object, from bits-store's URL-escaped subject (metadata
  bits-by, header Bits-Object-By): printable, bounded; None when not given."""
  name = "".join(c for c in unquote(str(value or ""))[:128] if c.isprintable() and c not in "\r\n")
  return name or None


def recorded_sha256(head):
  """The sha256 recorded on a store object, from a ``head_object`` reply, or "".

  Ceph RGW returns user metadata names capitalised (``Sha256``) and boto3 keeps
  the case, so the name is matched without it.
  """
  return next((v for k, v in (head.get("Metadata") or {}).items()
               if k.lower() == _SHA256_META), "")


def _load_aws_keys_file(path, bucket=None):
  """Read S3 credentials from a private key file (default ~/.bits/s3keys).

  Accepts simple ``KEY=VALUE`` lines (optionally ``export``-prefixed and/or
  quoted) as well as AWS-credentials INI style (``aws_access_key_id = ...``);
  ``#`` comments are ignored. Every line counts for the run's settings, as it
  always did (other ``[section]`` headers are ignored), except those under a
  ``[bucket NAME]`` header: they are bucket NAME's (*bucket*). Returns a dict
  with any of: access_key, secret_key, session_token, region, endpoint,
  addressing_style (empty if the file or section is absent). Warns — but does
  not fail — when the file is group/other readable, since it holds a secret.
  """
  out = {}
  if not path or not os.path.isfile(path):
    return out
  alias = {
      "aws_access_key_id": "access_key", "access_key_id": "access_key",
      "aws_secret_access_key": "secret_key", "secret_access_key": "secret_key",
      "aws_session_token": "session_token", "session_token": "session_token",
      "aws_default_region": "region", "aws_region": "region", "region": "region",
      "bits_s3_endpoint_url": "endpoint", "s3_endpoint_url": "endpoint",
      "endpoint_url": "endpoint", "endpoint": "endpoint",
      "s3_addressing_style": "addressing_style", "addressing_style": "addressing_style",
  }
  current = None                         # the [bucket NAME] being read, if any
  try:
    if os.stat(path).st_mode & (stat.S_IRWXG | stat.S_IRWXO):
      from bits.log import warning
      warning("%s is group/other-readable but holds S3 credentials; run "
              "`chmod 600 %s`", path, path)
    with open(path) as fh:
      for line in fh:
        line = line.strip()
        if line.startswith("["):
          m = re.match(r"^\[\s*bucket\s+([^\]\s]+)\s*\]", line)
          current = m.group(1) if m else None
          continue
        if not line or line[0] == "#" or current != bucket:
          continue
        if line.startswith("export "):
          line = line[7:]
        if "=" not in line:
          continue
        k, v = line.split("=", 1)
        k = k.strip().lower()
        v = v.strip().strip('"').strip("'")
        if v and k in alias:
          out[alias[k]] = v
  except OSError:
    pass
  return out


def _keys_file():
  return os.path.expanduser(os.environ.get("BITS_AWS_KEYS_FILE") or DEFAULT_AWS_KEYS_FILE)


def bucket_endpoint(bucket):
  """The endpoint *bucket* has of its own (variable or keys-file section), or None."""
  env = "BITS_S3_%s_ENDPOINT_URL" % re.sub(r"[^A-Za-z0-9]", "_", bucket or "").upper()
  return os.environ.get(env) or _load_aws_keys_file(_keys_file(), bucket).get("endpoint")


def s3_settings(bucket):
  """The S3 connection of *bucket*: ``BITS_S3_<BUCKET>_<NAME>`` variables (the
  bucket's name upper-cased, other characters as ``_``) or its ``[bucket NAME]``
  section of the keys file, else the run's (resolve_and_export_s3_config).
  The access key, secret and token are taken together from one source."""
  env = "BITS_S3_%s_" % re.sub(r"[^A-Za-z0-9]", "_", bucket or "").upper()
  section = _load_aws_keys_file(_keys_file(), bucket) if bucket else {}
  own = lambda name, key: os.environ.get(env + name) or section.get(key)
  creds = None
  for source in ((os.environ.get(env + "ACCESS_KEY_ID"), os.environ.get(env + "SECRET_ACCESS_KEY"),
                  os.environ.get(env + "SESSION_TOKEN")),
                 (section.get("access_key"), section.get("secret_key"), section.get("session_token"))):
    if source[0]:
      creds = source
      break
  creds = creds or (os.environ.get("AWS_ACCESS_KEY_ID"), os.environ.get("AWS_SECRET_ACCESS_KEY"),
                    os.environ.get("AWS_SESSION_TOKEN"))
  return {"endpoint": own("ENDPOINT_URL", "endpoint") or os.environ.get("S3_ENDPOINT_URL")
          or DEFAULT_S3_ENDPOINT,
          "access_key": creds[0], "secret_key": creds[1], "session_token": creds[2],
          "region": own("REGION", "region") or os.environ.get("AWS_DEFAULT_REGION")
          or os.environ.get("AWS_REGION"),
          "addressing_style": own("ADDRESSING_STYLE", "addressing_style")
          or os.environ.get("S3_ADDRESSING_STYLE")}


def s3_client(settings, anonymous=False, **config):
  """A boto3 S3 client for one bucket's *settings* (s3_settings). *config* are
  botocore Config options (timeouts, pool size); *anonymous* signs nothing.
  A signed client without credentials raises KeyError("credentials")."""
  import boto3
  from botocore.config import Config
  if settings["addressing_style"]:
    config["s3"] = {"addressing_style": settings["addressing_style"]}
  kwargs = {"endpoint_url": settings["endpoint"]}
  if anonymous:
    from botocore import UNSIGNED
    config["signature_version"] = UNSIGNED
  elif not (settings["access_key"] and settings["secret_key"]):
    raise KeyError("credentials")
  else:
    kwargs.update(aws_access_key_id=settings["access_key"],
                  aws_secret_access_key=settings["secret_key"])

    # Temporary (STS) credentials, e.g. from the keys file, carry a session token.
    if settings["session_token"]:
      kwargs["aws_session_token"] = settings["session_token"]
  if settings["region"]:
    kwargs["region_name"] = settings["region"]
  try:
    # No checksum the server did not ask for: some S3 servers reject them.
    kwargs["config"] = Config(request_checksum_calculation="WHEN_REQUIRED",
                              response_checksum_validation="WHEN_REQUIRED", **config)
  except TypeError:
    kwargs["config"] = Config(**config)     # boto3 before 1.36 has no such options
  return boto3.client("s3", **kwargs)


def resolve_and_export_s3_config(endpoint=None, access_key=None, secret_key=None,
                                 region=None, addressing_style=None):
  """Resolve the S3 connection settings and export them to the environment.

  Precedence for every setting (highest first):
    1. an explicit value (a --s3-* command-line flag);
    2. BITS_<NAME> -- the per-host override, typically set in the gitlab-runner
       `environment`. It exists because GitLab makes a CI/CD variable win over a
       same-named runner `environment` entry, so a runner cannot override the
       common config unless bits looks at a distinct name first;
    3. <NAME> -- the common value, typically a GitLab CI/CD variable;
    4. the built-in default.
  The resolved values are written back into os.environ under their canonical
  names so that the boto3 client (Boto3RemoteSync) and the
  `bits.store.upload_cmd` subprocess all see the same
  connection without threading secrets through the command line.

  Backward compatible: with no --s3-* flags and no env vars, the endpoint
  is the site's (CERN S3 at CERN) and credentials come from AWS_ACCESS_KEY_ID /
  AWS_SECRET_ACCESS_KEY exactly as before (aliBuild behaviour).
  """
  # Fallback credential source, below flags and env: a private ~/.bits/s3keys file
  # (override path with $BITS_AWS_KEYS_FILE). Flags and env (CI) still win.
  _file = _load_aws_keys_file(_keys_file())

  def _pick(*names):
    for n in names:
      v = os.environ.get(n)
      if v:
        return v
    return None

  endpoint = (endpoint
              or _pick("BITS_S3_ENDPOINT_URL",
                       "S3_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL")
              or _file.get("endpoint")
              or DEFAULT_S3_ENDPOINT)
  if endpoint:
    os.environ["S3_ENDPOINT_URL"] = endpoint

  access_key = access_key or _pick("BITS_AWS_ACCESS_KEY_ID", "AWS_ACCESS_KEY_ID") or _file.get("access_key")
  if access_key:
    os.environ["AWS_ACCESS_KEY_ID"] = access_key
  secret_key = secret_key or _pick("BITS_AWS_SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY") or _file.get("secret_key")
  if secret_key:
    os.environ["AWS_SECRET_ACCESS_KEY"] = secret_key
  session_token = _pick("BITS_AWS_SESSION_TOKEN", "AWS_SESSION_TOKEN") or _file.get("session_token")
  if session_token:
    os.environ["AWS_SESSION_TOKEN"] = session_token

  region = (region or _pick("BITS_AWS_DEFAULT_REGION", "AWS_DEFAULT_REGION", "AWS_REGION")
            or _file.get("region"))
  if region:
    os.environ["AWS_DEFAULT_REGION"] = region
  addressing_style = addressing_style or _pick("BITS_S3_ADDRESSING_STYLE", "S3_ADDRESSING_STYLE")
  if addressing_style:
    os.environ["S3_ADDRESSING_STYLE"] = addressing_style
  return {"endpoint": endpoint, "region": region, "addressing_style": addressing_style}


def normalise_store_url(url):
  """CERN S3 path-style ``https://s3.cern.ch/<bucket>[/path]`` -> the swift form.

  bits lists http(s) stores through the swift API; the S3 path-style address
  cannot be listed that way, so every package would look absent.
  """
  m = re.match(r"^(https?://s3\.cern\.ch)(?::443)?/(?!swift/)([^/?#]+(?:/[^?#]*)?)$",
               str(url or ""), re.I)
  return "%s/swift/v1/%s" % m.groups() if m else url


def store_urls(value):
  """The stores of a --remote-store / --write-store value: comma-separated, in order."""
  return [normalise_store_url(u.strip()) for u in str(value or "").split(",") if u.strip()]


def remote_from_url(read_url, write_url, architecture, work_dir, insecure=False,
                    s3_endpoint=None, s3_access_key=None, s3_secret_key=None,
                    s3_region=None, s3_addressing_style=None):
  """Parse remote store URLs and return the correct RemoteSync instance for them.
  Each may list several stores, comma-separated: reads try them in order, uploads
  go to every write store (MultiRemoteSync)."""
  reads, writes = store_urls(read_url), store_urls(write_url)

  # A write store alone is also the read store (as with ::rw); otherwise it would
  # fall through to NoRemoteSync below and nothing would be uploaded.
  die_on_error(any(w.startswith("cvmfs://") for w in writes),
             "Cannot use a cvmfs:// store as a --write-store: CVMFS is read-only.")
  reads = reads or list(writes)

  # For S3-backed stores, resolve + export the connection config before any S3
  # backend is built, so boto3 and the upload subprocess share one
  # endpoint/credentials. No-op for non-S3 stores (rsync/cvmfs/https).
  if any(u.startswith(("s3://", "b3://")) for u in reads + writes):
    resolve_and_export_s3_config(s3_endpoint, s3_access_key, s3_secret_key,
                                 s3_region, s3_addressing_style)
  read_url = reads[0] if reads else ""
  write_url = writes[0] if writes else ""

  # Several stores, a read-only reader (http) with a writer, or two different
  # b3:// or bits-store+ stores, or one with another kind: one helper per store.
  if len(reads) > 1 or len(writes) > 1 or (write_url and (read_url.startswith("http") or (
      read_url.startswith(("b3://", "bits-store+")) or write_url.startswith("bits-store+")) and read_url != write_url)) \
      or (write_url and _store_kind(read_url) != _store_kind(write_url)):
    readers = [_reader_from_url(u, architecture, work_dir, insecure) for u in reads]
    writers = [_writer_from_url(w, architecture, work_dir, insecure) for w in writes]
    if len(readers) == 1 and len(writers) == 1:
      return DualRemoteSync(readers[0], writers[0])
    return MultiRemoteSync(readers, writers)
  if read_url.startswith("http"):
    return HttpRemoteSync(read_url, architecture, work_dir, insecure)
  if read_url.startswith("bits-store+"):
    from bits.store.bits_store_sync import BitsStoreSync
    return BitsStoreSync(read_url, architecture, work_dir, insecure, writable=bool(write_url))
  if read_url.startswith("s3://"):
    return S3RemoteSync(read_url, write_url, architecture, work_dir)
  if read_url.startswith("b3://"):
    return Boto3RemoteSync(read_url, write_url, architecture, work_dir)
  _no_cvmfs_read(read_url)
  if read_url:
    return RsyncRemoteSync(read_url, write_url, architecture, work_dir)
  return NoRemoteSync()


def _store_kind(url):
  """Which backend serves *url*: its scheme, rsync for a plain path or host:path."""
  return next((k for k in ("http", "bits-store+", "s3://", "b3://") if url.startswith(k)), "rsync")


def _no_cvmfs_read(url):
  die_on_error(url.startswith("cvmfs://"),
             "--remote-store cvmfs:// is no longer supported. --remote-store "
             "is the tarball store (s3://, b3://, rsync:, http). To reuse "
             "components already deployed on CVMFS, use "
             "--reuse-from <modules-path>|cvmfs instead.")


def _reader_from_url(url, architecture, work_dir, insecure):
  """A read-only helper for one store of a MultiRemoteSync."""
  if url.startswith("http"):
    return HttpRemoteSync(url, architecture, work_dir, insecure)
  if url.startswith("bits-store+"):
    from bits.store.bits_store_sync import BitsStoreSync
    return BitsStoreSync(url, architecture, work_dir, insecure)
  if url.startswith("s3://"):
    return S3RemoteSync(url, "", architecture, work_dir)
  if url.startswith("b3://"):
    return Boto3RemoteSync(url, "", architecture, work_dir)
  _no_cvmfs_read(url)
  return RsyncRemoteSync(url, "", architecture, work_dir)


def _writer_from_url(write_url, architecture, work_dir, insecure=False):
  """Build a write helper for *write_url*, for the DualRemoteSync case.

  Constructed with read == write == write_url so the helper's skip/exists checks
  consult the write store itself; only its upload_* methods are ever called.
  """
  if write_url.startswith("bits-store+"):
    from bits.store.bits_store_sync import BitsStoreSync
    return BitsStoreSync(write_url, architecture, work_dir, insecure, writable=True)
  if write_url.startswith("s3://"):
    return S3RemoteSync(write_url, write_url, architecture, work_dir)
  if write_url.startswith("b3://"):
    return Boto3RemoteSync(write_url, write_url, architecture, work_dir)
  if write_url.startswith("cvmfs://"):
    die_on_error(True, "Cannot use a cvmfs:// store as a --write-store: CVMFS is read-only.")
  return RsyncRemoteSync(write_url, write_url, architecture, work_dir)


def store_unreachable(sync_helper, insecure=False, timeout=5, tries=2):
  """Why the store *sync_helper* reads from cannot be reached, or "" when it
  answers (any HTTP status, a TLS error or a slow answer included) or cannot be
  checked this way. Bounded: *tries* connection attempts of *timeout* seconds."""
  url = sync_helper.probe_url()
  if not url:
    return ""
  why = ""
  for attempt in range(tries):
    if attempt:
      time.sleep(2)
    try:
      requests.head(url, timeout=(timeout, 60), verify=not insecure, allow_redirects=False)
      return ""
    except (requests.exceptions.SSLError, requests.exceptions.ReadTimeout):
      return ""                          # something answered
    except requests.RequestException as exc:
      why = type(exc).__name__
  return why

def tarball_name_regex(spec, arch):
  """A content tarball's object name: <pkg>-<version>[-<revision>].<arch>.tar.gz; a
  fixed label (force_revision: "dev") is taken as it is."""
  revs = [REVISION_TOKEN_PATTERN] + [re.escape(r) for r in (spec.get("revision"), spec.get("force_revision"))
                                     if isinstance(r, str) and r]
  return re.compile(r"^{}-{}(?:-(?:{}))?\.{}\.tar\.gz$".format(
    re.escape(spec["package"]), re.escape(spec["version"]), "|".join(revs), re.escape(arch)))


class RemoteSync:
  """Base for remote-store backends. Supplies documented no-op defaults for the
  optional STORE-METADATA queries (rev-index markers and content-object
  listings), so a caller may invoke them on ANY backend without hasattr/getattr
  reflection — a backend that records no such metadata simply reports 'nothing'.
  Concrete fetch/upload behaviour is defined by each subclass (NoRemoteSync
  implements it as no-ops)."""

  def read_rev_markers(self, *args, **kwargs):
    """{revision: hash} rev-index markers recorded in the store, or {}."""
    return {}

  def read_rev_marker(self, package, version, revision, arch):
    """The hash one rev-index marker holds (with *revision* "": no_revision's), or None."""
    return None

  def probe_url(self):
    """An http(s) URL that answers when the read store is reachable, or None."""
    return None

  def fetch_source_from(self, url_checksum, filename, dest_dir, source):
    """fetch_source, knowing the archive's *source* URL (None: not to be told).
    True, or the name of the store that had it, when fetched."""
    return self.fetch_source(url_checksum, filename, dest_dir)

  def list_store_tarballs(self, *args, **kwargs):
    """Store tarball object names for an (architecture, hash), or []."""
    return []

  def stores_restricted(self):
    """Whether uploads keep a build that may not be redistributed private."""
    return False

  def stored_privately(self, arch, pkg_hash):
    """Whether the build of (arch, hash) was found where it is kept private."""
    return False

  def verified_private(self, arch, pkg_hash):
    """"sha256:<hex>" of a private build whose store signature verified on download, or None."""
    return None

  def writer_of(self, arch, pkg_hash):
    """Who uploaded the stored build of (arch, hash), as the store says, or None."""
    return None

  def claim_rev_marker(self, package, version, revision, arch, pkg_hash):
    """Write the revision marker for *pkg_hash* unless one exists; the hash the marker
    then holds, or None when this store keeps none or it cannot be read."""
    return None

  def writestore_has_tarball(self, spec, architecture=None):
    """True iff *spec*'s content tarball already exists in the WRITE store.

    Checked with a HEAD of the write-store object itself — never the manifest or
    the read store (those can report present when the write store was wiped).
    Default False (no write store, or not queryable): the caller then attempts
    the upload, whose own idempotent HEAD-skip is the backstop."""
    return False


class MultiRemoteSync(RemoteSync):
  """Read packages from several stores in order, upload to every write store.

  Each writer checks its own store for the content object before uploading,
  including when the tarball was recalled from a different read store.
  """

  def __init__(self, readers, writers) -> None:
    self.readers, self.writers = list(readers), list(writers)
    first = (self.readers or self.writers or [None])[0]
    self.architecture = getattr(first, "architecture", None)
    self.workdir = getattr(first, "workdir", None)

  @property
  def remote_store(self):
    return ",".join(str(getattr(r, "remote_store", "") or "") for r in self.readers)

  # build/run.py both reads and writes syncHelper.write_store (the development-package
  # path sets it to "" to disable uploads), so proxy it onto every writer.
  @property
  def write_store(self):
    return ",".join(str(w.write_store) for w in self.writers if getattr(w, "write_store", ""))

  @write_store.setter
  def write_store(self, value):
    for w in self.writers:
      w.write_store = value

  def probe_url(self):
    return self.readers[0].probe_url() if len(self.readers) == 1 else None

  # ── reads: every reader in order, until there is a local copy ────────────
  def _have_tarball(self, spec):
    arch = effective_arch(spec, self.architecture)
    return any(os.path.isfile(t) for h in spec.get("remote_hashes", ()) for t in glob.glob(
        os.path.join(self.workdir, resolve_store_path(arch, h), "%s-*.tar.gz" % spec["package"])))

  def fetch_tarball(self, spec):
    for r in self.readers:
      if self._have_tarball(spec):
        return
      try:
        r.fetch_tarball(spec)
      except Exception as exc:   # pylint: disable=broad-except
        warning("Store %s: could not fetch %s (%s); trying the next store",
                getattr(r, "remote_store", r), spec.get("package"), exc)

  def fetch_symlinks(self, spec):
    # The first store last: some backends replace the local links, so its win.
    for r in reversed(self.readers):
      try:
        r.fetch_symlinks(spec)
      except Exception as exc:   # pylint: disable=broad-except
        debug("Store %s: links of %s not fetched (%s)", getattr(r, "remote_store", r),
              spec.get("package"), exc)

  def fetch_source(self, *args, **kwargs):
    """The name of the reader that had the archive (truthy), or True/False — the
    base fetch_source is annotated -> bool; callers only test truthiness."""
    for r in self.readers:
      try:
        if r.fetch_source(*args, **kwargs):
          return getattr(r, "remote_store", "") or True    # which store had it
      except Exception as exc:   # pylint: disable=broad-except
        debug("Store %s: source not fetched (%s)", getattr(r, "remote_store", r), exc)
    return False

  def read_rev_markers(self, *args, **kwargs):
    """The markers of every store, an earlier store's winning: a revision
    number any of them uses is never handed out again."""
    merged = {}
    for helper in self.readers + self.writers:
      try:
        for rev, h in (helper.read_rev_markers(*args, **kwargs) or {}).items():
          merged.setdefault(rev, h)
      except Exception as exc:   # best-effort supplement; try the other stores
        debug("rev-metadata query failed on %s (%s)", getattr(helper, "remote_store", helper), exc)
    return merged

  def read_rev_marker(self, package, version, revision, arch):
    for helper in self.readers + self.writers:     # an earlier store's winning, as above
      try:
        found = helper.read_rev_marker(package, version, revision, arch)
      except Exception as exc:   # pylint: disable=broad-except
        debug("rev-index: read failed on %s (%s)", getattr(helper, "remote_store", helper), exc)
        found = None
      if found:
        return found
    return None

  def list_store_tarballs(self, *args, **kwargs):
    # The read stores only: what the build can fetch.
    for helper in self.readers:
      try:
        found = helper.list_store_tarballs(*args, **kwargs)
      except Exception as exc:   # best-effort; try the other stores
        debug("store listing failed on %s (%s)", getattr(helper, "remote_store", helper), exc)
        found = None
      if found:
        return found
    return []

  def stores_restricted(self):
    return bool(self.writers) and all(w.stores_restricted() for w in self.writers)

  def stored_privately(self, arch, pkg_hash):
    return any(r.stored_privately(arch, pkg_hash) for r in self.readers)

  def verified_private(self, arch, pkg_hash):
    return next((v for v in (r.verified_private(arch, pkg_hash) for r in self.readers) if v), None)

  def writer_of(self, arch, pkg_hash):
    return next((v for v in (r.writer_of(arch, pkg_hash) for r in self.readers + self.writers) if v), None)

  def claim_rev_marker(self, package, version, revision, arch, pkg_hash):
    # In every write store: one whose marker names another hash takes the number.
    held = [w.claim_rev_marker(package, version, revision, arch, pkg_hash) for w in self.writers]
    others = [h for h in held if h is not None and h != pkg_hash]
    if others:
      return others[0]
    return pkg_hash if any(h is not None for h in held) else None

  def writestore_has_tarball(self, spec, architecture=None):
    # Existence in EVERY write store — the readers are irrelevant to uploading.
    return bool(self.writers) and all(w.writestore_has_tarball(spec, architecture)
                                      for w in self.writers)

  # ── writes: every writer ────────────────────────────────────────────────────
  def upload_symlinks_and_tarball(self, spec):
    first, kept = None, None
    for w in self.writers:                 # the manifest describes the first store's object
      if w.upload_symlinks_and_tarball(spec) is False:
        kept = False                       # a store did not take it: not all have it
      sha = spec.get("store_tarball_sha256")
      if first is None:
        first = sha
      elif sha != first:
        warning("%s: the write stores hold different tarballs for hash %s (%s, %s); "
                "the build manifest records the first store's", spec.get("package"),
                spec.get("hash"), first, sha)
    if first is not None:
      spec["store_tarball_sha256"] = first
    return kept

  def upload_shell_command(self, spec):
    commands = [c for c in (w.upload_shell_command(spec) for w in self.writers) if c]
    return " && ".join(commands) or None

  def upload_source(self, *args, **kwargs):
    for w in self.writers:
      w.upload_source(*args, **kwargs)


class DualRemoteSync(MultiRemoteSync):
  """One read store and one write store (a MultiRemoteSync of one each)."""

  def __init__(self, reader, writer) -> None:
    super().__init__([reader], [writer])

  @property
  def reader(self):
    return self.readers[0]

  @property
  def writer(self):
    return self.writers[0]


def drop_unreachable(sync_helper, insecure=False):
  """(*sync_helper* without the read stores that cannot be reached, [(url, why)]).
  Only for read-only helpers: with a write store nothing is dropped."""
  if getattr(sync_helper, "write_store", ""):
    return sync_helper, []
  readers = sync_helper.readers if isinstance(sync_helper, MultiRemoteSync) else [sync_helper]
  down = [(r, store_unreachable(r, insecure)) for r in readers]
  dropped = [(getattr(r, "remote_store", ""), why) for r, why in down if why]
  if not dropped:
    return sync_helper, []
  kept = [r for r, why in down if not why]
  if not kept:
    return NoRemoteSync(), dropped
  return (kept[0] if len(kept) == 1 else MultiRemoteSync(kept, [])), dropped


def _source_remote_path(url_checksum, filename):
  """Return the remote-store path for a cached source archive.

  The path mirrors the local ``SOURCES/cache/`` structure so that a plain
  rsync or S3 sync of the ``SOURCES/cache/`` subtree is sufficient to
  populate (or restore) the remote archive.

  Example::

      SOURCES/cache/ab/abcd1234.../libfoo-1.2.tar.gz
  """
  return "SOURCES/cache/{}/{}/{}".format(url_checksum[:2], url_checksum, filename)


class NoRemoteSync(RemoteSync):
  """Helper class which does not do anything to sync"""
  def fetch_symlinks(self, spec) -> None:
    pass
  def fetch_tarball(self, spec) -> None:
    pass
  def upload_symlinks_and_tarball(self, spec) -> None:
    pass
  def upload_shell_command(self, spec):
    """Return None: no remote store, nothing to upload."""
    return None
  def fetch_source(self, url_checksum, filename, dest_dir) -> bool:
    return False
  def upload_source(self, local_path, url_checksum, filename) -> None:
    pass

class PartialDownloadError(Exception):
  def __init__(self, downloaded, size) -> None:
    self.downloaded = downloaded
    self.size = size
  def __str__(self):
    return "only %d out of %d bytes downloaded" % (self.downloaded, self.size)


class HttpRemoteSync(RemoteSync):
  def __init__(self, remote_store, architecture, workdir, insecure) -> None:
    self.remote_store = remote_store
    self.write_store = ""
    self.architecture = architecture
    self.workdir = workdir
    self.insecure = insecure
    self.httpTimeoutSec = 15
    self.httpConnRetries = 4
    self.httpBackoff = 0.4

  def probe_url(self):
    return self.remote_store

  def _not_answered(self, what):
    """Say once per run that this store did not answer (for *what* first)."""
    if getattr(self, "_said_not_answered", False):
      debug("%s did not answer for %s", self.remote_store, what)
      return
    self._said_not_answered = True
    warning("%s did not answer (first for %s): what it holds is built or fetched from "
            "upstream instead while it does not", self.remote_store, what)

  def get_retry(self, url, dest=None, return_result=False, log=True, session=None, progress=debug,
               failed=None):
    """The answer for *url*, or None when it is absent (404) or the store did not
    answer: then *url* is appended to the list *failed*, if given."""
    get = session.get if session is not None else requests.get
    url = quote(url, safe=":/")

    # Its own temporary file: two processes (or threads) fetching one file must not share one.
    tmp = "%s.%d.%d.tmp" % (dest, os.getpid(), threading.get_ident()) if dest else None
    for i in range(0, self.httpConnRetries):
      if i > 0:
        pause_sec = self.httpBackoff * (2 ** (i - 1))
        debug("GET %s failed: retrying in %.2f", url, pause_sec)
        time.sleep(pause_sec)

        # If the download has failed, enable debug output, even if it was
        # disabled before. We disable debug output for e.g. symlink downloads
        # to make sure the output log isn't overwhelmed. If the download
        # failed, we want to know about it, though. Note that bits has to
        # be called with --debug for this to take effect.
        log = True
      try:
        if log:
          debug("GET %s: processing (attempt %d/%d)", url, i+1, self.httpConnRetries)
        if dest or return_result:
          # Destination specified -- file (dest) or buffer (return_result).
          # Use requests in stream mode
          resp = get(url, stream=True, verify=not self.insecure, timeout=self.httpTimeoutSec)

          # Never write an error body as if it were the file: a missing object
          # (404/NoSuchKey) or any HTTP error must not be saved as the archive.
          if resp.status_code == 404:
            return None
          resp.raise_for_status()
          size = int(resp.headers.get("content-length", "-1"))
          downloaded = 0
          report_time = time.time()
          result = []

          try:
            dest_fp = open(tmp, "wb") if dest else None
            for chunk in filter(bool, resp.iter_content(chunk_size=32768)):
              if dest_fp:
                dest_fp.write(chunk)
              if return_result:
                result.append(chunk)
              downloaded += len(chunk)
              if log and size != -1:
                now = time.time()
                if downloaded == size:
                  progress("[100%%] Download complete")
                elif now - report_time > 1:
                  progress("[%.0f%%] downloaded...", 100 * downloaded / size)
                  report_time = now
          finally:
            if dest_fp:
              dest_fp.close()

          if size not in (downloaded, -1):
            raise PartialDownloadError(downloaded, size)
          if dest:
            os.rename(tmp, dest)  # we should not have errors here
          return b''.join(result) if return_result else True
        else:
          # For CERN S3 we need to construct the JSON ourself...
          s3_request = re.match("https://s3.cern.ch/swift/v1[/]+([^/]*)/(.*)$", url)
          if s3_request:
            [bucket, prefix] = s3_request.groups()
            url = "https://s3.cern.ch/swift/v1/{}/?prefix={}".format(bucket, prefix.lstrip("/"))
            resp = get(url, verify=not self.insecure, timeout=self.httpTimeoutSec)
            if resp.status_code == 404:
              # No need to retry any further
              return None
            resp.raise_for_status()
            return [{"name": os.path.basename(x), "type": "file"}
                    for x in resp.text.split()]
          else:
            # No destination specified: JSON request
            resp = get(url, verify=not self.insecure, timeout=self.httpTimeoutSec)
            if resp.status_code == 404:
              # No need to retry any further
              return None
            resp.raise_for_status()
            return resp.json()
      except (RequestException,ValueError,PartialDownloadError) as e:
        if i == self.httpConnRetries-1:
          error("GET %s failed: %s", url, e)
        if dest:
          try:
            os.unlink(tmp)
          except OSError:
            # The partial download was never created, or is already gone.
            pass
    if failed is not None:
      failed.append(url)
    return None

  def list_store_tarballs(self, arch, pkg_hash):
    """Basenames of the content objects stored under *pkg_hash*.

    The object name carries ``<pkg>-<version>-<revision>``, i.e. the authoritative
    ``hash -> revision`` mapping. Best-effort: [] on any error.

    The listing is untrusted remote JSON, so take only string ``name`` fields off
    dicts and reduce each to its basename. (The caller matches every name against
    an anchored regex before it can become a path component, but this must not be
    the only line of defence, and must not raise on a malformed listing.)
    """
    try:
      listing = self.get_retry("{}/{}/".format(
          self.remote_store, resolve_store_path(arch, pkg_hash)), log=False)
    except Exception as exc:
      debug("store listing failed for %s/%s (%s)", arch, pkg_hash, exc)
      return []
    if not isinstance(listing, (list, tuple)):
      return []
    return [os.path.basename(x["name"]) for x in listing
            if isinstance(x, dict) and isinstance(x.get("name"), str)]

  def fetch_tarball(self, spec) -> None:
    arch = effective_arch(spec, self.architecture)

    # Check for any existing tarballs we can use instead of fetching new ones.
    for pkg_hash in spec["remote_hashes"]:
      try:
        have_tarballs = os.listdir(os.path.join(
          self.workdir, resolve_store_path(arch, pkg_hash)))
      except OSError:  # store path not readable
        continue
      for tarball in have_tarballs:
        # The revision group is optional for force_revision="" and accepts the
        # shared numeric, local-numeric, and content-hash token forms.
        if re.match(r"^{package}-{version}(?:-{revision})?\.{arch}\.tar\.gz$".format(
            package=re.escape(spec["package"]),
            version=re.escape(spec["version"]),
            revision=REVISION_TOKEN_PATTERN,
            arch=re.escape(arch),
        ), os.path.basename(tarball)):
          tarball_full = os.path.join(self.workdir, resolve_store_path(arch, pkg_hash), tarball)
          if not os.path.isfile(tarball_full):
            warning("Dangling symlink in tarball store (ignoring): %s", tarball_full)
            continue
          debug("Previously downloaded tarball for %s with hash %s, reusing",
                spec["package"], pkg_hash)
          return

    with requests.Session() as session:
      debug("Updating remote store for package %s; trying hashes %s",
            spec["package"], ", ".join(spec["remote_hashes"]))
      store_path = use_tarball = None
      wanted = tarball_name_regex(spec, arch)
      unanswered = []

      # Find the first tarball that matches any possible hash and fetch it.
      for pkg_hash in spec["remote_hashes"]:
        store_path = resolve_store_path(arch, pkg_hash)
        tarballs = self.get_retry("{}/{}/".format(self.remote_store, store_path),
                                 session=session, failed=unanswered)
        if tarballs:
          # The listing is UNTRUSTED remote JSON and this name becomes a local
          # write path below: reduce to a basename and refuse anything that
          # still looks like a traversal — "name": "../../..." from a hostile
          # or man-in-the-middled store must never escape the store directory.
          # The first object named as this package's tarball: another may be listed first.
          _name = next((os.path.basename(t["name"]) for t in tarballs if isinstance(t, dict)
                        and isinstance(t.get("name"), str)
                        and wanted.match(os.path.basename(t["name"]))), None)
          if _name is None:
            continue
          if "\\" in _name:
            warning("ignoring store object with unsafe name %r under %s", _name, store_path)
            continue
          use_tarball = _name
          break

      if store_path is None or use_tarball is None:
        if unanswered:    # not "absent": a store outage would otherwise rebuild unremarked
          self._not_answered("the tarball of " + spec["package"])
        debug("Nothing fetched for %s (%s)", spec["package"],
              ", ".join(spec["remote_hashes"]))
        return

      os.makedirs(os.path.join(self.workdir, store_path), exist_ok=True)

      dest_path = os.path.join(self.workdir, store_path, use_tarball)
      if not os.path.isfile(dest_path):   # do not download twice
        progress = ProgressPrint("Downloading tarball for %s@%s" %
                                 (spec["package"], spec["version"]), min_interval=5.0)
        progress("[0%%] Starting download of %s", use_tarball)  # initialise progress bar
        failed = []
        self.get_retry("/".join((self.remote_store, store_path, use_tarball)),
                      dest_path, session=session, progress=progress, failed=failed)
        progress.end("done")
        if failed:
          self._not_answered(use_tarball)

  def fetch_symlinks(self, spec) -> None:
    links_path = resolve_links_path(effective_arch(spec, self.architecture), spec["package"])
    os.makedirs(os.path.join(self.workdir, links_path), exist_ok=True)

    # If we already have a symlink we can use, don't update the list. This
    # speeds up rebuilds significantly.
    if any(f"/{pkg_hash[:2]}/{pkg_hash}/" in target
           for target in (os.readlink(os.path.join(self.workdir, links_path, link))
                          for link in os.listdir(os.path.join(self.workdir, links_path)))
           for pkg_hash in spec["remote_hashes"]):
      debug("Found symlink for %s@%s, not updating", spec["package"], spec["version"])
      return

    with requests.Session() as session:
      # Fetch manifest file with initial symlinks. This file is updated
      # regularly; we use it to avoid many small network requests.
      # The .manifest index is an optional optimisation that bits' upload paths
      # don't generate, so a missing one (get_retry -> None) is normal: fall back
      # to the per-symlink listing below.
      manifest = self.get_retry("{}/{}.manifest".format(self.remote_store, links_path),
                               return_result=True, session=session) or b""
      symlinks = {
        linkname.decode("utf-8"): target.decode("utf-8")
        for linkname, sep, target in (line.partition(b"\t")
                                      for line in manifest.splitlines())
        if sep and linkname and target
      }

      # Now add any remaining symlinks that aren't in the manifest yet. There
      # should always be relatively few of these, as the separate network
      # requests are a bit expensive.
      # A failed listing (None) means nothing to add, as an empty one.
      for link in self.get_retry("{}/{}/".format(self.remote_store, links_path),
                                session=session) or []:
        linkname = link.get("name") if isinstance(link, dict) else None
        if not isinstance(linkname, str):
          continue
        if linkname in symlinks:
          # This symlink is already present in the manifest.
          continue
        if os.path.islink(os.path.join(self.workdir, links_path, linkname)):
          # We have this symlink locally. With local revisions, we won't produce
          # revisions that will conflict with remote revisions unless we upload
          # them anyway, so there's no need to redownload.
          continue

        # This symlink isn't in the manifest yet, and we don't have it locally,
        # so download it individually.
        target = self.get_retry("/".join((self.remote_store, links_path, linkname)),
                               return_result=True, log=False, session=session)
        if target:
          symlinks[linkname] = target.decode("utf-8").rstrip("\r\n")
    for linkname, target in symlinks.items():
      # Both fields are UNTRUSTED remote data (manifest lines / listing JSON):
      # same validation as every other backend.
      safe = safe_link_pair(linkname, target.lstrip("./"))
      if safe is None:
        warning("ignoring store symlink with unsafe name/target %r -> %r "
                "under %s", linkname, target, links_path)
        continue
      symlink(safe, os.path.join(self.workdir, links_path, linkname))

  def upload_symlinks_and_tarball(self, spec) -> None:
    pass

  def upload_shell_command(self, spec):
    """Return None: HTTP backend is read-only."""
    return None

  def fetch_source(self, url_checksum, filename, dest_dir) -> bool:
    """Try to fetch a source archive from the HTTP remote store.

    Returns True if the file was successfully retrieved, False otherwise.
    """
    remote_path = _source_remote_path(url_checksum, filename)
    dest = os.path.join(dest_dir, filename)
    os.makedirs(dest_dir, exist_ok=True)
    unanswered = []
    result = self.get_retry("{}/{}".format(self.remote_store, remote_path),
                           dest=dest, log=False, failed=unanswered)
    if unanswered:
      self._not_answered(filename)
    if not result and os.path.exists(dest):
      # get_retry returned None/False but may have left a partial file.
      try:
        os.unlink(dest)
      except OSError:
        pass
    return bool(result) and os.path.exists(dest)

  def upload_source(self, local_path, url_checksum, filename) -> None:
    pass  # HTTP backend is read-only; uploads must use rsync/S3/boto3


class RsyncRemoteSync(RemoteSync):
  """Helper class to sync package build directory using RSync."""

  def __init__(self, remote_store, write_store, architecture, workdir) -> None:
    self.remote_store = re.sub("^ssh://", "", remote_store)
    self.write_store = re.sub("^ssh://", "", write_store)
    self.architecture = architecture
    self.workdir = workdir

  def fetch_tarball(self, spec) -> None:
    arch = effective_arch(spec, self.architecture)
    info("Downloading tarball for %s@%s, if available", spec["package"], spec["version"])
    debug("Updating remote store for package %s with hashes %s", spec["package"],
          ", ".join(spec["remote_hashes"]))
    err = execute("""\
    for storePath in {storePaths}; do
      # Only get the first matching tarball. If there are multiple with the
      # same hash, we only need one and they should be interchangeable.
      if tars=$(rsync -s --list-only "{remote_store}/$storePath/{pkg}-{ver}-*.{arch}.tar.gz" 2>/dev/null) &&
         # Strip away the metadata in rsync's file listing, leaving only the first filename.
         tar=$(echo "$tars" | sed -rn '1s#[- a-z0-9,/]* [0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}} ##p') &&
         mkdir -p "{workDir}/$storePath" &&
         # If we already have a file with the same name, assume it's up to date
         # with the remote. In reality, we'll have unpacked, relocated and
         # repacked the tarball from the remote, so the file differs, but
         # there's no point in downloading the one from the remote again.
         rsync -vW --ignore-existing "{remote_store}/$storePath/$tar" "{workDir}/$storePath/"
      then
        break
      fi
    done
    """.format(pkg=spec["package"], ver=spec["version"], arch=arch,
               remote_store=self.remote_store,
               workDir=self.workdir,
               storePaths=" ".join(resolve_store_path(arch, pkg_hash)
                                   for pkg_hash in spec["remote_hashes"])))
    die_on_error(err, "Unable to fetch tarball from specified store.")

  def fetch_symlinks(self, spec) -> None:
    links_path = resolve_links_path(effective_arch(spec, self.architecture), spec["package"])
    os.makedirs(os.path.join(self.workdir, links_path), exist_ok=True)
    err = execute("rsync -rlvW --delete {remote_store}/{links_path}/ {workdir}/{links_path}/".format(
      remote_store=self.remote_store,
      links_path=links_path,
      workdir=self.workdir,
    ))
    die_on_error(err, "Unable to fetch symlinks from specified store.")
    # rsync copied the store's links as they are: drop any that safe_link_pair refuses.
    links_dir = os.path.join(self.workdir, links_path)
    for name in os.listdir(links_dir):
      link = os.path.join(links_dir, name)
      try:
        target = os.readlink(link)
        if safe_link_pair(name, target) is None:
          warning("ignoring store symlink with unsafe target %r -> %r under %s",
                  name, target, links_path)
          os.unlink(link)
      except OSError:          # not a link, or gone: another build fetched meanwhile
        pass

  def _upload_script(self, spec) -> str:
    """Return the formatted rsync shell script for uploading *spec*'s artifacts."""
    arch = effective_arch(spec, self.architecture)
    return """\
set -e
cd {workdir}
tarball={package}-{ver_rev}.{eff_arch}.tar.gz
rsync -avR --ignore-existing "{links_path}/$tarball" {remote}/
for link_dir in dist dist-direct dist-runtime; do
  rsync -avR --ignore-existing "TARS/{build_arch}/$link_dir/{package}/{package}-{ver_rev}/" {remote}/
done
rsync -avR --ignore-existing "{store_path}/$tarball" {remote}/
""".format(
      workdir=self.workdir,
      remote=self.write_store,
      store_path=resolve_store_path(arch, spec["hash"]),
      links_path=resolve_links_path(arch, spec["package"]),
      eff_arch=arch,
      build_arch=self.architecture,
      package=spec["package"],
      ver_rev=ver_rev(spec),
    )

  def upload_symlinks_and_tarball(self, spec) -> None:
    if not self.write_store:
      return

    # ver_rev(spec) is used here instead of "{version}-{revision}" because the
    # tarball filename and the dist-symlink directory name must match what was
    # written to disk by build_template.sh.  When force_revision is set to ""
    # via defaults-*.sh the revision suffix is absent entirely, so the tarball
    # is named "<pkg>-<version>.<arch>.tar.gz".  The content-addressed store
    # path (under TARS/<arch>/store/<h2>/<hash>/) is unaffected — that path
    # always uses the package hash, not the version-revision label.
    die_on_error(execute(self._upload_script(spec)), "Unable to upload tarball.")

  def upload_shell_command(self, spec):
    """Return an inline shell command that uploads *spec*'s tarball and symlinks.

    Returns None when no write store is configured.
    """
    if not self.write_store:
      return None

    # Emit the script as a single shell -c '...' invocation.
    script = self._upload_script(spec).replace("'", "'\\''")
    return "bash -e -c '{}'".format(script)

  def fetch_source(self, url_checksum, filename, dest_dir) -> bool:
    """Try to fetch a source archive from the rsync remote store.

    Returns True if the file was successfully retrieved, False otherwise.
    """
    remote_path = _source_remote_path(url_checksum, filename)
    os.makedirs(dest_dir, exist_ok=True)
    err = execute('rsync -vW "{remote}/{path}" "{dest}/" 2>/dev/null'.format(
      remote=self.remote_store,
      path=remote_path,
      dest=dest_dir,
    ))
    return not err and os.path.exists(os.path.join(dest_dir, filename))

  def upload_source(self, local_path, url_checksum, filename) -> None:
    """Upload a source archive to the rsync write store."""
    if not self.write_store:
      return
    remote_dir = "SOURCES/cache/{}/{}".format(url_checksum[:2], url_checksum)
    err = execute('rsync -avW --ignore-existing "{src}" "{remote}/{path}/"'.format(
      src=local_path,
      remote=self.write_store,
      path=remote_dir,
    ))
    die_on_error(err, "Unable to upload source archive to store.")


class S3RemoteSync(RemoteSync):
  """Sync package build directory from and to S3 using s3cmd.

  s3cmd must be installed separately in order for this to work.
  """

  def __init__(self, remote_store, write_store, architecture, workdir) -> None:
    self.remote_store = re.sub("^s3://", "", remote_store)
    self.write_store = re.sub("^s3://", "", write_store)
    self.architecture = architecture
    self.workdir = workdir

  def fetch_tarball(self, spec) -> None:
    arch = effective_arch(spec, self.architecture)
    info("Downloading tarball for %s@%s, if available", spec["package"], spec["version"])
    debug("Updating remote store for package %s with hashes %s",
          spec["package"], ", ".join(spec["remote_hashes"]))
    err = execute("""\
    for storePath in {storePaths}; do
      # For the first store path that contains tarballs, fetch them, and skip
      # any possible later tarballs (we only need one).
      if [ -n "$(s3cmd ls -s -v --host s3.cern.ch --host-bucket {b}.s3.cern.ch \
                       "s3://{b}/$storePath/")" ]; then
        s3cmd --no-check-md5 sync -s -v --host s3.cern.ch --host-bucket {b}.s3.cern.ch \
              "s3://{b}/$storePath/" "{workDir}/$storePath/" 2>&1 || :
        break
      fi
    done
    """.format(
      workDir=self.workdir,
      b=self.remote_store,
      storePaths=" ".join(resolve_store_path(arch, pkg_hash)
                          for pkg_hash in spec["remote_hashes"]),
    ))
    die_on_error(err, "Unable to fetch tarball from specified store.")

  def list_store_tarballs(self, arch, pkg_hash):
    """Basenames of the content objects stored under *pkg_hash* (s3cmd ls), so
    bits build --dry-run and bits status see the store. Best-effort: [] on any error."""
    url = "s3://%s/%s/" % (self.remote_store.rstrip("/"), resolve_store_path(arch, pkg_hash))
    try:
      out = subprocess.run(["s3cmd", "ls", "-s", "--host", "s3.cern.ch", "--host-bucket",
                            "%s.s3.cern.ch" % self.remote_store, url],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
      debug("store listing failed for %s (%s)", url, exc)
      return []
    if out.returncode:
      debug("store listing failed for %s: %s", url, out.stderr.strip())
      return []
    keys = (l.split(None, 3)[-1] for l in out.stdout.splitlines() if l.strip())
    return [os.path.basename(k) for k in keys if k.startswith(url) and not k.endswith("/")]

  def fetch_symlinks(self, spec) -> None:
    err = execute("""\
    mkdir -p "{workDir}/{linksPath}"
    find "{workDir}/{linksPath}" -type l -delete
    curl -sL "https://s3.cern.ch/swift/v1/{b}/{linksPath}.manifest" |
      while IFS='\t' read -r symlink target; do
        # Both fields are UNTRUSTED remote data. The link NAME must be a plain
        # basename (a '/' or '..' would plant the link outside linksPath), and
        # the TARGET, after stripping ONE optional ../../ prefix, must not
        # climb ('..' as any component) or be absolute — '../../../x' style
        # targets still climb after the strip and are refused.
        case "$symlink" in ''|*/*|..|.) continue ;; esac
        t="${{target#../../}}"
        case "$t" in ..|../*|*/../*|*/..|/*) continue ;; esac
        ln -sf "../../$t" "{workDir}/{linksPath}/$symlink" || true
      done
    for x in $(curl -sL "https://s3.cern.ch/swift/v1/{b}/?prefix={linksPath}/"); do
      # Skip already existing symlinks -- these were from the manifest.
      # (We delete leftover symlinks from previous runs above.)
      [ -L "{workDir}/{linksPath}/$(basename "$x")" ] && continue
      # The target is UNTRUSTED remote data: force it under ../../ and refuse
      # anything that keeps climbing (arbitrary-symlink write otherwise).
      t="$(curl -sL "https://s3.cern.ch/swift/v1/{b}/$x" | sed -r 's,^(\\.\\./\\.\\./)?,../../,')"
      case "${{t#../../}}" in ..|../*|*/../*|*/..|/*) continue ;; esac
      ln -sf "$t" "{workDir}/{linksPath}/$(basename "$x")" || true
    done
    """.format(
      b=self.remote_store,
      linksPath=resolve_links_path(effective_arch(spec, self.architecture), spec["package"]),
      workDir=self.workdir,
    ))
    die_on_error(err, "Unable to fetch symlinks from specified store.")

  def _upload_script(self, spec) -> str:
    arch = effective_arch(spec, self.architecture)
    return """\
    set -e
    put () {{
      s3cmd put -s -v --host s3.cern.ch --host-bucket {bucket}.s3.cern.ch "$@" 2>&1
    }}
    tarball={package}-{ver_rev}.{eff_arch}.tar.gz
    cd {workdir}

    # First, upload "main" symlink, to reserve this revision number, in case
    # the below steps fail.
    readlink "{links_path}/$tarball" | sed 's|^\\.\\./\\.\\./||' |
      put - "s3://{bucket}/{links_path}/$tarball"

    # Then, upload dist symlink trees -- these must be in place before the main
    # tarball.
    find TARS/{build_arch}/{{dist,dist-direct,dist-runtime}}/{package}/{package}-{ver_rev}/ \
         -type l | while read -r link; do
      hashedurl=$(readlink "$link" | sed 's|.*/\\.\\./TARS|TARS|')
      echo "$hashedurl" |
        put --skip-existing -q -P \\
            --add-header="x-amz-website-redirect-location:\
https://s3.cern.ch/swift/v1/{bucket}/$hashedurl" \\
            - "s3://{bucket}/$link" 2>&1
    done

    # Finally, upload the tarball — but if an object already exists at the
    # designated path, KEEP IT and never overwrite. A .tar.gz is not
    # byte-reproducible, so the same content hash re-packed later is a different
    # file; overwriting would churn the store and invalidate the checksum every
    # previously-certified manifest recorded for that object. Fresh uploads carry
    # the same "sha256:<hex>" metadata as the boto3 backend, so either backend
    # (and `bits sign`) can read the stored digest cheaply.
    if s3cmd info -s --host s3.cern.ch --host-bucket {bucket}.s3.cern.ch \\
         "s3://{bucket}/{store_path}/$tarball" >/dev/null 2>&1; then
      echo "$tarball already in the store — keeping the stored object"
    else
      if command -v sha256sum >/dev/null 2>&1; then
        sha="sha256:$(sha256sum "{store_path}/$tarball" | cut -d' ' -f1)"
      else
        sha="sha256:$(shasum -a 256 "{store_path}/$tarball" | cut -d' ' -f1)"
      fi
      put --add-header="x-amz-meta-sha256:$sha" \\
          "{store_path}/$tarball" s3://{bucket}/{store_path}/
    fi
    """.format(
      workdir=self.workdir,
      bucket=self.write_store,
      store_path=resolve_store_path(arch, spec["hash"]),
      links_path=resolve_links_path(arch, spec["package"]),
      eff_arch=arch,
      build_arch=self.architecture,
      package=spec["package"],
      ver_rev=ver_rev(spec),
    )

  def upload_symlinks_and_tarball(self, spec) -> None:
    if not self.write_store:
      return

    # ver_rev(spec) is used here (not "{version}-{revision}") for the same
    # reason as in RsyncRemoteSync: the tarball filename and dist-symlink
    # directory must match what build_template.sh wrote to disk.  If
    # force_revision was set to "" the label has no revision suffix at all.
    die_on_error(execute(self._upload_script(spec)), "Unable to upload tarball.")
    arch = effective_arch(spec, self.architecture)
    tarball = tarball_name(spec, arch)
    tar_path = os.path.join(resolve_store_path(arch, spec["hash"]), tarball)
    stored = self._stored_sha256(tar_path)
    if not stored:      # a later fetch checking the manifest fails if the store keeps another
      warning("%s: could not read the stored tarball's sha256 (--debug says why); the build "
              "manifest records this build's", tar_path)
      return
    local_file = os.path.join(self.workdir, tar_path)
    if os.path.isfile(local_file):
      from bits.checksum import tarball_checksum
      if tarball_checksum(local_file) != stored:
        info("%s: the store keeps another tarball of this hash; recording the store's %s",
             tarball, stored)
    spec["store_tarball_sha256"] = stored

  def _s3cmd(self, *args):
    return ["s3cmd", "-s", "--host", "s3.cern.ch", "--host-bucket",
            "%s.s3.cern.ch" % self.write_store] + list(args)

  def _stored_sha256(self, key):
    url = "s3://%s/%s" % (self.write_store, key)
    try:
      out = subprocess.run(self._s3cmd("info", url), capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
      debug("%s: s3cmd info failed (%s)", url, exc)
      return None
    if out.returncode:
      debug("%s: s3cmd info failed: %s", url, out.stderr.strip())
      return None
    for line in out.stdout.splitlines():
      name, _, value = line.strip().partition(":")
      if name.strip().lower() == "x-amz-meta-" + _SHA256_META and value.strip().startswith("sha256:"):
        return value.strip()
    digest = hashlib.sha256()
    try:
      with subprocess.Popen(self._s3cmd("get", "--no-progress", url, "-"),
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        timer = threading.Timer(S3CMD_GET_TIMEOUT, proc.kill)   # killed: its exit code fails it below
        timer.start()
        try:
          for chunk in iter(lambda: proc.stdout.read(1 << 20), b""):
            digest.update(chunk)
        finally:
          timer.cancel()
    except (OSError, subprocess.SubprocessError) as exc:
      debug("%s: s3cmd get failed (%s)", url, exc)
      return None
    if proc.returncode:
      debug("%s: s3cmd get failed with exit code %d", url, proc.returncode)
      return None
    sha = "sha256:" + digest.hexdigest()
    self._stamp_sha256(url, sha)
    return sha

  def _stamp_sha256(self, url, sha):
    """Record *sha* on the stored object, so the next build reads it in one request
    (as the boto3 backend does). Best-effort: a copy onto itself, in one request (a
    multipart copy cut short would leave its parts behind), so refused above 5 GB."""
    try:
      out = subprocess.run(self._s3cmd("modify", "--disable-multipart",
                                       "--add-header=x-amz-meta-%s:%s" % (_SHA256_META, sha), url),
                           capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
      debug("%s: could not record its sha256 (%s)", url, exc)
      return
    if out.returncode:
      debug("%s: could not record its sha256: %s", url, out.stderr.strip())

  def upload_shell_command(self, spec) -> "str | None":
    """Return an inline shell command that uploads this package's artifacts.

    Returns None if there is no writable store configured.
    """
    if not self.write_store:
      return None
    script = self._upload_script(spec)
    escaped = script.replace("'", "'\\''")
    return "bash -e -c '{script}'".format(script=escaped)

  def fetch_source(self, url_checksum, filename, dest_dir) -> bool:
    """Try to fetch a source archive from the S3 (s3cmd) remote store.

    Returns True if the file was successfully retrieved, False otherwise.
    """
    remote_path = _source_remote_path(url_checksum, filename)
    dest = os.path.join(dest_dir, filename)
    os.makedirs(dest_dir, exist_ok=True)
    err = execute("""\
    s3cmd get -s --no-check-md5 --host s3.cern.ch --host-bucket {b}.s3.cern.ch \
          "s3://{b}/{path}" "{dest}" 2>/dev/null
    """.format(b=self.remote_store, path=remote_path, dest=dest))
    return not err and os.path.exists(dest)

  def upload_source(self, local_path, url_checksum, filename) -> None:
    """Upload a source archive to the S3 (s3cmd) write store."""
    if not self.write_store:
      return
    remote_path = _source_remote_path(url_checksum, filename)
    err = execute("""\
    s3cmd put -s -v --host s3.cern.ch --host-bucket {b}.s3.cern.ch \
          --skip-existing "{src}" "s3://{b}/{path}" 2>&1
    """.format(b=self.write_store, src=local_path, path=remote_path))
    die_on_error(err, "Unable to upload source archive to store.")


class Boto3RemoteSync(RemoteSync):
  """Sync package build directory from and to S3 using boto3.

  As boto3 doesn't support Python 2, this class can only be used under Python
  3. boto3 is only imported at __init__ time, so if this class is never
  instantiated, boto3 doesn't have to be installed.

  This class has the advantage over S3RemoteSync that it uses the same
  connection to S3 every time, while s3cmd must establish a new connection each
  time.
  """

  def __init__(self, remote_store, write_store, architecture, workdir) -> None:
    self._remote_url = remote_store   # original URL (with b3:// prefix) for upload_shell_command
    self._write_url = write_store     # original URL (with b3:// prefix) for upload_shell_command
    self.remote_store, self._read_prefix = self._bucket_prefix(remote_store)
    self.write_store, self._write_prefix = self._bucket_prefix(write_store)
    self.architecture = architecture
    self.workdir = workdir
    self._writers = {}               # key -> who uploaded it (bits-store's bits-by)
    self._s3_init()

  # A b3:// URL may carry a key prefix: b3://<bucket>/<channel> stores objects
  # under <channel>/. The intended layout (issue #155) reads from the bucket
  # root (--remote-store b3://<bucket>) and writes to a channel
  # (--write-store b3://<bucket>/<channel>) to stay within a bucket-count quota;
  # so a revision marker written under the write prefix is deliberately not seen
  # by a read of the root, where the canonical history lives.
  @staticmethod
  def _bucket_prefix(url):
    bucket, _, prefix = re.sub("^b3://", "", url).partition("/")
    return bucket, prefix.strip("/")

  def _read_key(self, key):
    return self._read_prefix + "/" + key if self._read_prefix else key

  def _write_key(self, key):
    return self._write_prefix + "/" + key if self._write_prefix else key

  def probe_url(self):
    return s3_settings(self.remote_store or self.write_store)["endpoint"] or None

  def _s3_init(self) -> None:
    # This is a separate method so that we can patch it out for unit tests.
    # Import boto3 here, so that if we don't use this remote store, we don't
    # have to install it in the first place.
    try:
      import boto3   # noqa: F401
    except ImportError:
      error("boto3 must be installed to use %s", Boto3RemoteSync)
      sys.exit(1)

    # This bucket's connection (s3_settings: its own, else the run's that
    # resolve_and_export_s3_config set).
    bucket = self.remote_store or self.write_store
    settings = s3_settings(bucket)
    try:
      # A pool for bits publish's concurrent package checks (BITS_PUBLISH_JOBS, 8)
      # and the up to 10 transfer threads of each upload, without pool-full warnings.
      self.s3 = s3_client(settings, max_pool_connections=100)
    except KeyError:
      key = re.sub(r"[^A-Za-z0-9]", "_", bucket).upper()
      error("no S3 credentials for bucket %s: set BITS_S3_%s_ACCESS_KEY_ID and "
            "BITS_S3_%s_SECRET_ACCESS_KEY (or a [%s] section in the keys file) for it, "
            "or AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY (via a CI/CD variable, the "
            "gitlab-runner `environment`, or --s3-access-key / --s3-secret-key) for all",
            bucket, key, key, bucket)
      sys.exit(1)

  def _s3_listdir(self, dirname):
    """List keys of items under dirname in the read bucket."""
    pages = self.s3.get_paginator("list_objects_v2") \
                   .paginate(Bucket=self.remote_store, Delimiter="/",
                             Prefix=self._read_key(dirname.rstrip("/") + "/"))
    offset = len(self._read_prefix) + 1 if self._read_prefix else 0
    return (item["Key"][offset:] for pg in pages for item in pg.get("Contents", ()))

  def _s3_key_exists(self, key):
    """Return whether the given key exists in the write bucket already."""
    from botocore.exceptions import ClientError
    try:
      self.s3.head_object(Bucket=self.write_store, Key=self._write_key(key))
    except ClientError as err:
      if err.response["Error"]["Code"] == "404":
        return False
      raise
    return True

  def writestore_has_tarball(self, spec, architecture=None):
    """HEAD the content object in the WRITE bucket (not the manifest/read store)."""
    if not self.write_store:
      return False
    arch = effective_arch(spec, architecture or self.architecture)
    tarball = tarball_name(spec, arch)
    tar_path = os.path.join(resolve_store_path(arch, spec["hash"]), tarball)
    return self._s3_key_exists(tar_path)

  def _s3_remote_tarball_sha256(self, key):
    """Return ``'sha256:HEX'`` for the store object at *key*, or None if absent.

    The store object — not the local tarball — is the reference: a ``.tar.gz``
    is not byte-reproducible (mtimes, gzip header, member order), so a later
    build re-packing the same content hash produces different bytes. The stored
    object may therefore legitimately differ from what this build packed, and
    the build manifest must record the STORE's checksum so that every manifest
    converges on the stable store and `bits sign` can verify it.

    Prefers the checksum recorded in the object's ``x-amz-meta-sha256`` at
    upload time (one HEAD). A legacy object without it is streamed and hashed
    once, and the result is stamped onto the object with a metadata-only
    self-copy (best-effort) so the next caller is back to a single HEAD.
    """
    from botocore.exceptions import ClientError
    try:
      head = self.s3.head_object(Bucket=self.write_store, Key=self._write_key(key))
    except ClientError as err:
      if err.response["Error"]["Code"] == "404":
        return None
      raise
    self._writers[key] = writer_name(next((v for k, v in (head.get("Metadata") or {}).items()
                                           if k.lower() == "bits-by"), None))   # RGW: Bits-By
    sha = recorded_sha256(head)
    if sha:
      return sha
    digest = hashlib.sha256()
    try:
      body = self.s3.get_object(Bucket=self.write_store, Key=self._write_key(key))["Body"]
    except ClientError as err:
      if err.response["Error"]["Code"] in ("404", "NoSuchKey"):
        warning("%s: the store lists it but cannot return its data; replacing it "
                "with the local tarball", key)
        return None
      raise
    try:
      for chunk in iter(lambda: body.read(1 << 20), b""):
        digest.update(chunk)
    finally:
      body.close()              # release the pooled connection on error too
    sha = "sha256:" + digest.hexdigest()
    try:
      # The managed copy, server-side: CopyObject is refused above 5 GB, and an
      # object that cannot be stamped is re-hashed on every publish.
      # REPLACE sets all of it: keep what the object had (bits-by, its type).
      meta = {k: v for k, v in (head.get("Metadata") or {}).items() if k.lower() != _SHA256_META}
      extra = {"Metadata": dict(meta, **{_SHA256_META: sha}), "MetadataDirective": "REPLACE"}
      if head.get("ContentType"):
        extra["ContentType"] = head["ContentType"]
      self.s3.copy({"Bucket": self.write_store, "Key": self._write_key(key)},
                   self.write_store, self._write_key(key), ExtraArgs=extra)
    except Exception as exc:  # pylint: disable=broad-except
      debug("could not stamp sha256 metadata on %s: %s", key, exc)
    return sha

  def _s3_readable(self, key):
    """Whether the store returns *key*'s data: its last byte, by a ranged GET.

    Ceph RGW has listed and HEADed objects whose data was gone (NoSuchKey on
    GET); such an object is replaced rather than kept.
    """
    from botocore.exceptions import ClientError
    try:
      self.s3.get_object(Bucket=self.write_store, Key=self._write_key(key),
                         Range="bytes=-1")["Body"].close()
    except ClientError as err:
      if err.response["Error"]["Code"] in ("404", "NoSuchKey"):
        return False
      raise
    return True

  def write_rev_marker(self, spec):
    """Record this build's revision in the rev-index.

    A write-once marker ``MANIFESTS/rev-index/<arch>/<pkg>/<version>-<revision>``
    whose body is the package hash. Best-effort and idempotent (HEAD-skip), so
    concurrent builds — which each write their OWN key — never race. No-op without
    a write store, or for a missing/empty or ``local`` revision (local revisions
    are never shared with the remote store); an empty one with ``no_revision`` is
    the version's own marker, written once.
    """
    if not self.write_store:
      return
    rev = str(spec.get("revision", "") or "")
    if (not rev and not spec.get("no_revision")) or rev.startswith("local"):
      return
    arch = effective_arch(spec, self.architecture)
    key = rev_index.marker_key(arch, spec["package"], spec["version"], rev)
    recorded = None
    try:
      if not rev:            # no_revision: written once (If-None-Match), two builds cannot both
        recorded = self.claim_rev_marker(spec["package"], spec["version"], "", arch, spec["hash"])
      elif self._s3_key_exists(key):
        recorded = self.s3.get_object(Bucket=self.write_store,
                                      Key=self._write_key(key))["Body"] \
                       .read().decode("utf-8", "replace").strip()
      else:
        self.s3.put_object(Bucket=self.write_store, Key=self._write_key(key),
                           Body=spec["hash"].encode("utf-8"))
    except Exception as exc:  # pylint: disable=broad-except
      die_on_error(not rev, rev_index.label_unrecorded(spec["package"], spec["version"], exc))
      debug("rev-index: could not write marker %s (%s)", key, exc)
    die_on_error(not rev and not recorded,              # no_revision: enforced, not best-effort
                 rev_index.label_unrecorded(spec["package"], spec["version"], "no marker read back"))

    # A fixed label (#146), or no_revision's version, that already names another
    # package is not uploaded.
    fixed = (spec.get("force_revision") or spec.get("no_revision")) \
        and not spec.get("_revision_policy_hash_injected")
    die_on_error(bool(fixed and recorded) and recorded != spec["hash"],
               rev_index.fixed_label_taken(spec["package"], spec["version"], rev,
                                           recorded, spec["hash"]))

  def claim_rev_marker(self, package, version, revision, arch, pkg_hash):
    if not self.write_store:
      return None
    key = rev_index.marker_key(arch, package, version, revision)
    existed = self._s3_key_exists(key)
    if not existed:
      from botocore.exceptions import ClientError, ParamValidationError
      put = dict(Bucket=self.write_store, Key=self._write_key(key),
                 Body=pkg_hash.encode("utf-8"))
      try:                     # write-once (If-None-Match) where the store has it
        self.s3.put_object(IfNoneMatch="*", **put)
      except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in ("PreconditionFailed", "412",
                                                              "ConditionalRequestConflict"):
          self.s3.put_object(**put)
      except ParamValidationError:     # a botocore without it
        self.s3.put_object(**put)

    # Read back: without write-once, of two builds writing at once the last one wins.
    got = self.s3.get_object(Bucket=self.write_store, Key=self._write_key(key))
    holder = got["Body"].read().decode("utf-8", "replace").strip()
    if existed and holder == pkg_hash:   # ours, from a build that failed: fresh again for
      self._refresh_claim(key, pkg_hash, got.get("ETag"))   # --stale-rev-markers (its age)
    return holder

  def _refresh_claim(self, key, pkg_hash, etag):
    """Write *key* again, only if it is still the object read (If-Match), where the
    store has conditional writes."""
    from botocore.exceptions import ClientError, ParamValidationError
    put = dict(Bucket=self.write_store, Key=self._write_key(key),
               Body=pkg_hash.encode("utf-8"))
    try:
      try:
        self.s3.put_object(IfMatch=etag, **put) if etag else self.s3.put_object(**put)
      except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("PreconditionFailed", "412"):
          return                                   # another's now: left alone
        if exc.response.get("Error", {}).get("Code") not in ("NotImplemented", "501"):
          raise
        self.s3.put_object(**put)
      except ParamValidationError:                 # a botocore without If-Match
        self.s3.put_object(**put)
    except Exception as exc:  # pylint: disable=broad-except
      warning("rev-index: could not refresh the claim %s (%s): `bits store rm "
              "--stale-rev-markers` may take it while this build runs", key, exc)

  def read_rev_marker(self, package, version, revision, arch):
    key = rev_index.marker_key(arch, package, version, revision)
    try:
      return self.s3.get_object(Bucket=self.remote_store, Key=self._read_key(key))["Body"] \
                 .read().decode("utf-8", "replace").strip() or None
    except Exception as exc:  # pylint: disable=broad-except   # absent, or unreadable
      debug("rev-index: get failed for %s (%s)", key, exc)
      return None

  def read_rev_markers(self, package, version, arch):
    """Return ``{revision: hash}`` from the rev-index markers for (arch, pkg,
    version) in the read store.

    Best-effort: returns {} on any error, because the common manifest is the
    primary revision source and the markers only supplement uncertified rebuilds.
    """
    prefix = rev_index.marker_prefix(arch, package, version)
    out = {}
    try:
      pages = self.s3.get_paginator("list_objects_v2") \
                     .paginate(Bucket=self.remote_store, Prefix=self._read_key(prefix))
      offset = len(self._read_prefix) + 1 if self._read_prefix else 0
      keys = [item["Key"][offset:] for pg in pages for item in pg.get("Contents", ())]
    except Exception as exc:
      debug("rev-index: list failed for %s (%s)", prefix, exc)
      return out
    def body(key):
      try:
        return self.s3.get_object(Bucket=self.remote_store, Key=self._read_key(key))["Body"] \
                   .read().decode("utf-8", "replace").strip()
      except Exception as exc:  # pylint: disable=broad-except
        debug("rev-index: get failed for %s (%s)", key, exc)
        return ""
    revs = {key: rev for key in keys for rev in [rev_index.revision_of(key, arch, package, version)]
            if rev}
    from concurrent.futures import ThreadPoolExecutor   # one GET each: not one after another
    with ThreadPoolExecutor(max_workers=min(8, len(revs) or 1)) as pool:
      for key, h in zip(revs, pool.map(body, revs)):
        if h:
          out[revs[key]] = h
    return out

  def list_store_tarballs(self, arch, pkg_hash):
    """Basenames of the content objects stored under *pkg_hash*.

    The object name carries ``<pkg>-<version>-<revision>``, i.e. the authoritative
    ``hash -> revision`` mapping. Best-effort: [] on any error.
    """
    try:
      return [os.path.basename(k)
              for k in self._s3_listdir(resolve_store_path(arch, pkg_hash))]
    except Exception as exc:
      debug("store listing failed for %s/%s (%s)", arch, pkg_hash, exc)
      return []

  def fetch_tarball(self, spec) -> None:
    arch = effective_arch(spec, self.architecture)
    debug("Updating remote store for package %s with hashes %s", spec["package"],
          ", ".join(spec["remote_hashes"]))

    # If we already have a tarball with any equivalent hash, don't check S3.
    for pkg_hash in spec["remote_hashes"]:
      store_path = resolve_store_path(arch, pkg_hash)

      # Use os.path.isfile() to skip dangling symlinks that glob would otherwise return.
      if any(os.path.isfile(t) for t in glob.glob(
          os.path.join(self.workdir, store_path, "%s-*.tar.gz" % spec["package"]))):
        debug("Reusing existing tarball for %s@%s", spec["package"], pkg_hash)
        return

    for pkg_hash in spec["remote_hashes"]:
      store_path = resolve_store_path(arch, pkg_hash)

      # We don't already have a tarball with the hash that we need, so download
      # the first existing one from the remote, if possible. (Downloading more
      # than one is a waste of time as they should be equivalent and we only
      # ever use one anyway.)
      for tarball in self._s3_listdir(store_path):
        if not tarball_name_regex(spec, arch).match(os.path.basename(tarball)):
          continue                      # another object under the hash: not the tarball
        debug("Fetching tarball %s", tarball)
        progress = ProgressPrint("Downloading tarball for %s@%s" %
                                 (spec["package"], spec["version"]), min_interval=5.0)
        progress("[0%%] Starting download of %s", tarball)   # initialise progress bar

        # Create containing directory locally. (exist_ok= is python3-specific.)
        os.makedirs(os.path.join(self.workdir, store_path), exist_ok=True)
        meta = self.s3.head_object(Bucket=self.remote_store, Key=self._read_key(tarball))
        total_size = int(meta.get("ContentLength", 0))
        self.s3.download_file(
          Bucket=self.remote_store, Key=self._read_key(tarball),
          Filename=os.path.join(self.workdir, store_path, os.path.basename(tarball)),
          Callback=lambda num_bytes: progress("[%d/%d] bytes transferred", num_bytes, total_size),
        )
        progress.end("done")
        return

    debug("Remote has no tarballs for %s with hashes %s", spec["package"],
          ", ".join(spec["remote_hashes"]))

  def fetch_symlinks(self, spec) -> None:
    from botocore.exceptions import ClientError
    links_path = resolve_links_path(effective_arch(spec, self.architecture), spec["package"])
    os.makedirs(os.path.join(self.workdir, links_path), exist_ok=True)

    # Local version links are kept, as by the HTTP backend: a hash-only store lists
    # none, and the revision scan that follows needs this work dir's own.
    # Fetch symlink manifest and create local symlinks to match.
    debug("Fetching symlink manifest")
    n_symlinks = 0
    try:
      manifest = self.s3.get_object(Bucket=self.remote_store,
                                    Key=self._read_key(links_path + ".manifest"))
    except ClientError as exc:
      debug("Could not fetch manifest: %s", exc)
    else:
      for line in manifest["Body"].iter_lines():
        link_name, has_sep, target = line.rstrip(b"\n").partition(b"\t")
        if not has_sep:
          debug("Ignoring malformed line in manifest: %r", line)
          continue

        # Both fields are UNTRUSTED remote data: one shared rule for every
        # backend (see safe_link_pair) — a '/'-or-'..' NAME would plant the
        # link outside links_path, a climbing TARGET would point it outside
        # the store tree (including the '../../../x' form that a naive
        # substring check misses).
        name = os.fsdecode(link_name)
        safe = safe_link_pair(name, os.fsdecode(target))
        if safe is None:
          warning("ignoring symlink with unsafe name/target %r -> %r in "
                  "%s.manifest", name, os.fsdecode(target), links_path)
          continue
        link_path = os.path.join(self.workdir, links_path, name)
        symlink(safe, link_path)
        n_symlinks += 1
      debug("Got %d entries in manifest", n_symlinks)

    # Create remote symlinks that aren't in the manifest yet.
    debug("Looking for symlinks not in manifest")
    links_root = os.path.realpath(os.path.join(self.workdir, links_path))
    for link_key in self._s3_listdir(links_path):
      # link_key is an UNTRUSTED S3 key (keys may contain '..'): the resolved
      # link path must stay inside links_path or we'd plant a symlink at an
      # arbitrary location. os.sep suffix so a sibling 'links_path-evil'
      # cannot pass the prefix test.
      link_path = os.path.join(self.workdir, link_key)
      parent = os.path.realpath(os.path.dirname(link_path))
      if not (parent == links_root or parent.startswith(links_root + os.sep)):
        warning("ignoring store symlink with unsafe key %r", link_key)
        continue
      if os.path.islink(link_path):
        continue
      debug("Fetching leftover symlink %s", link_key)
      resp = self.s3.get_object(Bucket=self.remote_store, Key=self._read_key(link_key))
      target = os.fsdecode(resp["Body"].read()).rstrip("\n")
      safe = safe_link_pair(os.path.basename(link_path), target)
      if safe is None:
        warning("ignoring store symlink %r with unsafe target %r",
                link_key, target)
        continue
      symlink(safe, link_path)

  def upload_symlinks_and_tarball(self, spec) -> None:
    if not self.write_store:
      return

    # Record this build's revision in the rev-index. Done first and
    # unconditionally (idempotent HEAD-skip) so the marker is written even when
    # the content tarball already exists and the upload below short-circuits —
    # the revision counter reads these markers once the version links are gone.
    self.write_rev_marker(spec)

    arch = effective_arch(spec, self.architecture)

    # Hash-only store: the store keeps ONLY the content-addressed
    # tarball. No version-link or dist-symlink objects are written any more — the
    # local version/dist layout is reconstructed on the node from the graph
    # (the build's create_version_link / create_dist_links) and the revision history
    # comes from the signed common manifest + the rev-index marker written above.
    # This removes the whole class of pointer-consistency bugs (one-sided state,
    # dist "Conflicts detected", orphan links) outright: an object either exists
    # at its hash or it does not.
    tarball = tarball_name(spec, arch)
    tar_path = os.path.join(resolve_store_path(arch, spec["hash"]), tarball)

    # Content-addressed dedup: if an object already exists at the designated
    # path, KEEP IT and never overwrite. A .tar.gz is not byte-reproducible, so
    # the same content hash re-packed later is a different file — expected and
    # benign. Overwriting would churn the store and invalidate the checksum every
    # previously-certified manifest recorded for that object. Instead the STORE
    # is authoritative: record its actual sha256 on the spec, so the manifest
    # this build writes describes the stored bytes and manifests from different
    # builds converge on the one stable object `bits sign` verifies.
    local_file = os.path.join(self.workdir, tar_path)
    remote_sha = self._s3_remote_tarball_sha256(tar_path)
    if remote_sha is not None:
      if self._s3_readable(tar_path):
        spec["store_tarball_sha256"] = remote_sha
        spec["store_tarball_by"] = self._writers.get(tar_path) or "unknown"
        info("%s: kept the stored object, uploaded by %s", tarball, spec["store_tarball_by"])
        return
      warning("%s: the store lists it but cannot return its data; replacing it with "
              "the local tarball. BOMs recording %s need certifying again.",
              tar_path, remote_sha)

    debug("Uploading content tarball for %s %s-%s (%s) to S3",
          spec["package"], spec["version"], spec["revision"], spec["hash"])
    from bits.checksum import tarball_checksum
    sha = tarball_checksum(local_file)
    self.s3.upload_file(Bucket=self.write_store, Key=self._write_key(tar_path),
                        Filename=local_file,
                        ExtraArgs={"Metadata": {_SHA256_META: sha}})

    # Another build of this hash may have stored its own meanwhile (both saw none):
    # the manifest records what the store holds, as for an object kept above.
    try:
      stored = self._s3_remote_tarball_sha256(tar_path)
    except Exception as exc:  # pylint: disable=broad-except
      debug("%s: could not read back the stored checksum (%s)", tar_path, exc)
      stored = None
    if stored and stored != sha:
      warning("%s: another build stored it meanwhile; recording the store's %s", tarball, stored)
      sha = stored
      spec["store_tarball_by"] = self._writers.get(tar_path) or "unknown"
    spec["store_tarball_sha256"] = sha

  def fetch_source(self, url_checksum, filename, dest_dir) -> bool:
    """Try to fetch a source archive from the boto3/S3 remote store.

    Returns True if the file was successfully retrieved, False otherwise.
    """
    from botocore.exceptions import ClientError
    remote_key = _source_remote_path(url_checksum, filename)
    dest = os.path.join(dest_dir, filename)
    os.makedirs(dest_dir, exist_ok=True)
    try:
      self.s3.download_file(Bucket=self.remote_store,
                            Key=self._read_key(remote_key), Filename=dest)
    except ClientError as exc:
      code = exc.response["Error"]["Code"]
      if code in ("404", "NoSuchKey"):
        debug("Source archive %s not found in remote store", filename)
        return False
      raise
    return True

  def upload_source(self, local_path, url_checksum, filename) -> None:
    """Upload a source archive to the boto3/S3 write store."""
    if not self.write_store:
      return
    remote_key = _source_remote_path(url_checksum, filename)
    if self._s3_key_exists(remote_key):
      debug("Source archive %s already in remote store, skipping upload", filename)
      return
    debug("Uploading source archive %s to S3 (%s)", filename, remote_key)
    self.s3.upload_file(Bucket=self.write_store, Key=self._write_key(remote_key),
                        Filename=local_path)

  def upload_shell_command(self, spec) -> "str | None":
    """Return a shell command that uploads this package's artifacts via upload_cmd.py.

    Returns None if there is no writable store configured.
    The actual upload logic lives in src/bits/store/upload_cmd.py, which reads
    PKGNAME/PKGVERSION/PKGREVISION/PKGHASH from the environment and accepts
    the store URLs as CLI arguments.
    """
    if not self.write_store:
      return None
    return (
      "python3 -m bits.store.upload_cmd"
      " --remote-store {remote}"
      " --write-store {write}"
      " --work-dir {workdir}"
      " --architecture {arch}"
    ).format(
      remote=self._remote_url,
      write=self._write_url,
      workdir=self.workdir,
      arch=self.architecture,
    )
