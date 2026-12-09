# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Manifest signing and verification for trusted binary reuse.

A build manifest (bits-manifest-latest.json) lists every package's content hash
and tarball_sha256. Signing it turns the store into a *trusted* source: a client
reuses a remote tarball only when its hash is in a signature-verified manifest
and its sha256 matches (see docs/REFERENCE.md, "Artifact resolution order").

Scheme (shared with the cvmfs-bits publish side): Ed25519, keys in PEM. The
signature is a small JSON envelope carrying the algorithm and a key id so several
public keys can be trusted at once (rotation) without changing the client.

Trust anchor: Ed25519 *public* keys shipped with bits (the package's ``etc/keys/``)
plus any dirs in $BITS_TRUST_KEYS. The private signing key
never ships; it stays with the release/CI or a bits-console-authorised user.
"""

import base64
import glob
import hashlib
import json
import os
import urllib.error
import urllib.request

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey, Ed25519PublicKey)

from bits.errors import InvalidValue, Refused, ToolFailed
from bits.files import write_atomic
from bits.log import debug
from bits.paths import ETC_DIR
import datetime

_ALG = "ed25519"


def _pub_bytes(pub: Ed25519PublicKey) -> bytes:
  return pub.public_bytes(serialization.Encoding.Raw,
                          serialization.PublicFormat.Raw)


def key_id(pub: Ed25519PublicKey) -> str:
  """Short, stable id for a public key: sha256 of its raw bytes, 16 hex chars."""
  return hashlib.sha256(_pub_bytes(pub)).hexdigest()[:16]


def load_private_key(pem_path: str) -> Ed25519PrivateKey:
  # The release SIGNING key: warn when it is group/other-accessible, same as
  # ~/.bits/s3keys — a leaked signing key lets anyone certify arbitrary
  # artifacts for the whole community.
  try:
    import stat as _stat
    if os.stat(pem_path).st_mode & (_stat.S_IRWXG | _stat.S_IRWXO):
      from bits.log import warning
      warning("%s is group/other-accessible but holds the release SIGNING key; "
              "run `chmod 600 %s`", pem_path, pem_path)
  except OSError:
    pass
  with open(pem_path, "rb") as fh:
    pem = fh.read()
  try:
    key = serialization.load_pem_private_key(pem, password=None)
  except (ValueError, TypeError) as exc:
    # Not PEM, or protected by a passphrase: the library's text says which.
    raise InvalidValue("%s is not a private key bits can use: %s" % (pem_path, exc))
  if not isinstance(key, Ed25519PrivateKey):
    raise InvalidValue("%s is not an Ed25519 private key" % pem_path)
  return key


def load_public_key(data) -> Ed25519PublicKey:
  """Load a public key from PEM bytes/str or a file path."""
  if isinstance(data, str) and os.path.isfile(data):
    with open(data, "rb") as fh:
      data = fh.read()
  if isinstance(data, str):
    data = data.encode()
  key = serialization.load_pem_public_key(data)
  if not isinstance(key, Ed25519PublicKey):
    raise ValueError("not an Ed25519 public key")
  return key


def default_trust_dirs() -> list:
  """Directories searched for trusted public keys, most-specific last."""
  dirs = [os.path.join(ETC_DIR, "keys")]
  env = os.environ.get("BITS_TRUST_KEYS", "")
  dirs += [d for d in env.split(os.pathsep) if d]
  dirs.append(os.path.expanduser("~/.config/bits/keys"))
  return [os.path.abspath(d) for d in dirs]


def load_trusted_keys(dirs=None) -> dict:
  """Return {key_id: Ed25519PublicKey} for every *.pem/*.pub under *dirs*."""
  trusted = {}
  for d in (dirs if dirs is not None else default_trust_dirs()):
    if not os.path.isdir(d):
      continue
    for path in sorted(glob.glob(os.path.join(d, "*.pem"))
                       + glob.glob(os.path.join(d, "*.pub"))):
      try:
        pub = load_public_key(path)
      except Exception as exc:
        # Not a usable key, so what it signed will not verify. Logged at debug
        # level because this runs once for every manifest.
        debug("trust: %s cannot be used as a public key: %s", path, exc)
        continue
      trusted[key_id(pub)] = pub
  return trusted


def load_restricted_keys(dirs=None) -> dict:
  """{key_id: pub} that sign bits-store's restricted builds: the keys under each
  trust dir's restricted/, never taken for manifests (nor theirs for these)."""
  return load_trusted_keys([os.path.join(d, "restricted")
                            for d in (dirs if dirs is not None else default_trust_dirs())])


def sign_bytes(data: bytes, priv: Ed25519PrivateKey) -> dict:
  """Detached signature envelope over *data*."""
  sig = priv.sign(data)
  return {"alg": _ALG,
          "key_id": key_id(priv.public_key()),
          "sig": base64.b64encode(sig).decode("ascii")}


def verify_bytes(data: bytes, envelope: dict, trusted: dict):
  """Verify *envelope* over *data* against *trusted* {key_id: pub}.

  Returns the signing key_id on success, or None. Tries the enveloped key_id
  first, then every trusted key (so an unlabelled/rotated signature still
  verifies as long as some trusted key made it).
  """
  if not isinstance(envelope, dict) or envelope.get("alg") != _ALG:
    return None
  try:
    sig = base64.b64decode(envelope["sig"])
  except Exception:
    # The envelope is untrusted input: a signature that cannot be decoded is
    # simply not verified.
    return None
  kid = envelope.get("key_id")
  candidates = []
  if isinstance(kid, str) and kid in trusted:
    candidates.append((kid, trusted[kid]))
  candidates += [(k, v) for k, v in trusted.items() if k != kid]
  for k, pub in candidates:
    try:
      pub.verify(sig, data)
      return k
    except InvalidSignature:
      continue
  return None


def sign_manifest(manifest_path: str, key_pem_path: str, sig_path=None) -> str:
  """Sign a manifest file; write the envelope to *sig_path* (default: +'.sig')."""
  priv = load_private_key(key_pem_path)
  with open(manifest_path, "rb") as fh:
    data = fh.read()
  envelope = sign_bytes(data, priv)
  sig_path = sig_path or (manifest_path + ".sig")
  with open(sig_path, "w") as fh:
    json.dump(envelope, fh)
  return sig_path


def verify_manifest(manifest_path: str, sig_path=None, dirs=None):
  """Verify a manifest against its .sig and the trust anchor.

  Returns the signing key_id, or None if the signature is missing/untrusted.
  """
  sig_path = sig_path or (manifest_path + ".sig")
  if not os.path.isfile(sig_path):
    return None
  try:
    with open(sig_path) as fh:
      envelope = json.load(fh)
    with open(manifest_path, "rb") as fh:
      data = fh.read()
  except Exception:
    # Both files are untrusted input: whatever is wrong with them, not verified.
    return None
  return verify_bytes(data, envelope, load_trusted_keys(dirs))


# ---- Signing via the security-proxy (M1) --------------------------------
# The proxy holds the Ed25519 seed in memory and signs opaque bytes over its
# /sign route; the producer never holds the key. Its response keyid is the full
# sha256(pubkey) hex, so we truncate to our 16-char key_id. Ed25519 is
# deterministic, so a proxy signature equals a local one byte-for-byte.

_PROXY_TIMEOUT = 30


class _NoRedirect(urllib.request.HTTPRedirectHandler):
  # A signing proxy must never redirect; treat a 3xx as an error rather than a
  # hop that could downgrade POST->GET or resend the bearer token to another host.
  def redirect_request(self, *args, **kwargs):
    return None


_PROXY_OPENER = urllib.request.build_opener(_NoRedirect)


def _bearer(token):
  if not token or not isinstance(token, str):
    raise InvalidValue("sign proxy gate token is empty")
  return "Bearer " + token


def _proxy_json(req, url):
  """Open *req*, returning parsed JSON. Every failure — transport, HTTP status,
  redirect, non-JSON body — becomes a ToolFailed naming *url* (never the token)."""
  try:
    with _PROXY_OPENER.open(req, timeout=_PROXY_TIMEOUT) as fh:
      return json.load(fh)
  except urllib.error.HTTPError as e:
    raise ToolFailed("sign proxy %s failed: HTTP %s %s"
                     % (url, e.code, e.reason))
  except urllib.error.URLError as e:
    raise ToolFailed("sign proxy %s unreachable: %s" % (url, e.reason))
  except ValueError:  # includes json.JSONDecodeError
    raise ToolFailed("sign proxy %s returned a non-JSON body" % url)


def sign_bytes_via_proxy(data: bytes, url: str, token: str) -> dict:
  """Envelope over *data*, signed by the security-proxy sign route at *url*.

  Same shape as :func:`sign_bytes`; the proxy's full-length keyid is truncated
  to our 16-char key_id. Raises ToolFailed on any transport/HTTP/shape error.
  """
  req = urllib.request.Request(
      url, data=data, method="POST",
      headers={"Authorization": _bearer(token),
               "Content-Type": "application/octet-stream"})
  resp = _proxy_json(req, url)
  try:
    keyid, sig = str(resp["keyid"]), resp["sig"]
  except (TypeError, KeyError):
    raise ToolFailed("sign proxy %s returned an unexpected response" % url)
  return {"alg": _ALG, "key_id": keyid[:16], "sig": sig}


def proxy_pubkey(url: str, token: str):
  """Return ``(key_id, Ed25519PublicKey)`` from the sign route's ``/pubkey``."""
  u = url.rstrip("/") + "/pubkey"
  req = urllib.request.Request(u, headers={"Authorization": _bearer(token)})
  resp = _proxy_json(req, u)
  try:
    pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(resp["publicKey"]))
  except (TypeError, KeyError, ValueError):
    raise ToolFailed("sign proxy %s returned an invalid public key" % u)
  return key_id(pub), pub


def sign_manifest_via_proxy(manifest_path: str, url: str, token: str,
                            sig_path=None) -> str:
  """Like :func:`sign_manifest`, but sign via the security-proxy at *url*."""
  with open(manifest_path, "rb") as fh:
    data = fh.read()
  envelope = sign_bytes_via_proxy(data, url, token)
  sig_path = sig_path or (manifest_path + ".sig")
  with open(sig_path, "w") as fh:
    json.dump(envelope, fh)
  return sig_path


def load_key_policy(dirs=None):
  """Return the key->groups signing policy, or None if no policy is configured.

  Looks for ``key-policy.json`` in the trust dirs (most-specific last wins per
  key). The file maps ``key_id -> [groups]``; the group ``"*"`` grants a key
  authority over every group (the overall bits-admin key). When *no* policy file
  exists anywhere, returns None and callers impose no per-key restriction
  (backward compatible). A file that exists but cannot be read raises Refused.
  Example::

      {"265bf1902ea0d4d9": ["*"], "ab12…": ["lcg", "common"]}
  """
  policy = None
  for d in (dirs if dirs is not None else default_trust_dirs()):
    path = os.path.join(d, "key-policy.json")

    # A policy that is there but cannot be understood is refused: skipping it
    # would lift the restrictions it holds, without a word.
    try:
      with open(path) as fh:
        data = json.load(fh)
    except (FileNotFoundError, NotADirectoryError):
      continue
    except (OSError, ValueError, RecursionError) as exc:
      raise Refused("key policy %s cannot be read: %s"
                    % (path, getattr(exc, "strerror", None) or exc))
    if not isinstance(data, dict):
      raise Refused("key policy %s is not a JSON object" % path)
    policy = policy or {}
    for kid, groups in data.items():
      if not isinstance(groups, (list, tuple)):
        raise Refused("key policy %s: the groups of %s are not a list" % (path, kid))
      policy[str(kid)] = {str(g) for g in groups}
  return policy


def key_authorized(key_id, group, policy) -> bool:
  """Whether *key_id* may certify an entry of *group* under *policy*.

  *policy* None (no policy file) -> unrestricted. A key listed in the policy is
  restricted to its groups (``"*"`` = every group; an empty list = none; an
  untagged entry counts as ``common``). A key NOT listed falls back to the
  reserved ``"default"`` entry if present, else is unrestricted — so adding a
  policy only restricts the keys you explicitly enrol. Set ``"default": []`` to
  make an enrolled policy strict (deny any unlisted key).
  """
  if policy is None:
    return True
  allowed = policy.get(str(key_id))
  if allowed is None:
    allowed = policy.get("default")
  if allowed is None:
    return True
  if "*" in allowed:
    return True
  return (str(group) if group else "common") in allowed


def accepts_group(entry_group, accept_groups) -> bool:
  """Group-policy predicate for one common-manifest entry.

  *accept_groups* is the caller's trust policy (the groups it opts into, e.g. its
  own group). The base/``common`` layer is always trusted, and an untagged entry
  is treated as base — so legacy single-group manifests keep working. Passing
  ``accept_groups=None`` disables filtering entirely (trust every entry).
  """
  if accept_groups is None:
    return True
  accept = {str(g) for g in accept_groups} | {"common"}
  return (str(entry_group) if entry_group else "common") in accept


def is_expired(manifest_data, now=None) -> bool:
  """True if the manifest carries an ``expires`` timestamp that is in the past.

  Backward-compatible: a manifest without ``expires`` never expires. An
  unparseable ``expires`` is treated as expired (fail-closed).
  """
  raw = (manifest_data or {}).get("expires") if isinstance(manifest_data, dict) else None
  if not raw:
    return False
  now = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
  try:
    exp = datetime.datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=datetime.timezone.utc)
  except (ValueError, TypeError):
    return True
  return now > exp


def _sequence_state_path():
  return (os.environ.get("BITS_TRUST_SEQUENCE_STATE")
          or os.path.join(os.path.expanduser("~"), ".bits", "trust-sequence.json"))


def check_sequence(data, raw, kid, state_path=None):
  """Anti-rollback: None if the manifest may be trusted, else why not.

  A numbered manifest (``sequence``) belongs to its issuer's numbering for its
  architecture (``issuer``, else the signing key), under the key that signed it:
  one key cannot use up another's issuer. This node remembers the
  highest number it verified in each (``~/.bits/trust-sequence.json``, or
  BITS_TRUST_SEQUENCE_STATE, on the build user's persistent home): a lower one
  is an older manifest put back, the same one with other bytes a second
  manifest under one number. Once a key has signed numbered manifests for an
  architecture, an unnumbered one from that key is older than them and refused.
  Other unnumbered manifests are bounded by ``expires`` alone. A node that
  remembers nothing (new, or its file lost) accepts the first it verifies.
  """
  if not isinstance(data, dict):
    return None
  arch = data.get("architecture") or ""
  numbered = "sequence" in data
  seq = data.get("sequence")
  if numbered and (not isinstance(seq, int) or isinstance(seq, bool) or seq < 1):
    return "its sequence %r is not a positive integer" % (seq,)
  issuer = data.get("issuer")
  issuer = issuer if isinstance(issuer, str) and issuer else kid
  key = "%s by %s %s" % (issuer, kid, arch)
  legacy = "%s %s" % (issuer, arch)     # before the key was part of it: carried over once
  marker = "numbered-by %s %s" % (kid, arch)
  digest = hashlib.sha256(raw).hexdigest()
  path = state_path or _sequence_state_path()
  if not numbered and not os.path.exists(path):
    return None
  try:
    import fcntl
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path + ".lock", "a") as lock:
      fcntl.flock(lock, fcntl.LOCK_EX)
      try:
        with open(path) as fh:
          state = json.load(fh)
        if not isinstance(state, dict):
          raise ValueError("not an object")
      except FileNotFoundError:
        state = {}
      except ValueError as exc:
        from bits.log import warning
        warning("trust: %s is unreadable (%s); starting it again", path, exc)
        state = {}
      if not numbered:
        return ("this key has signed numbered %s manifests, so an unnumbered one is older"
                % (arch or "unnamed") if state.get(marker) else None)
      seen = state.get(key, state.get(legacy))
      seen = seen if isinstance(seen, dict) else None
      if seen and not isinstance(seen.get("sequence"), int):
        seen = None                                   # a damaged entry: start it again
      if seen:
        if seq < seen["sequence"]:
          return ("its sequence %d is older than the %d this node has seen: an older"
                  " manifest put back" % (seq, seen["sequence"]))
        if seq == seen.get("sequence"):
          return (None if digest == seen.get("sha256") else
                  "another manifest with the same sequence %d was seen before" % seq)
      state[key] = {"sequence": seq, "sha256": digest}
      state[marker] = True
      write_atomic(path, json.dumps(state, indent=1, sort_keys=True))
  except OSError as exc:
    from bits.log import warning
    warning("trust: cannot record the manifest sequence in %s (%s); a rollback is not"
            " detected", path, exc)
  return None


def trusted_index(manifest_path: str, sig_path=None, dirs=None, accept_groups=None,
                  now=None):
  """Verify a signed manifest and return its trusted reuse index.

  Returns ``(key_id, {content_hash: tarball_sha256})`` on success, or
  ``(None, {})`` when the signature is missing or untrusted. This is the
  authoritative index for trusted reuse: a remote tarball is reused only when
  its content hash is a key here AND the downloaded tarball's sha256 matches
  the value (fail-closed).

  *accept_groups* applies the group trust policy (see :func:`accepts_group`):
  ``None`` (default) trusts every signed entry; a set/list keeps only entries in
  those groups plus the always-trusted ``common`` base. A manifest whose
  ``expires`` has passed is rejected wholesale (fail-closed, offline anti-replay).
  """
  kid, entries = _verified_entries(manifest_path, sig_path, dirs,
                                   accept_groups, now)
  if not kid:
    return None, {}
  index = {}
  for e in entries:
    h, sha = e.get("hash"), e.get("tarball_sha256")
    if h and sha:
      index[h] = sha
  return kid, index


def trusted_object_index(manifest_path, sig_path=None, dirs=None, accept_groups=None,
                         now=None):
  """Like :func:`trusted_index`, keyed by the stored object's identity:
  ``(key_id, {(effective_architecture, hash): tarball_sha256})``.

  A package hash does not include the architecture, so the same hash is
  certified under several architectures (one tarball each, stored under
  TARS/<arch>/store/<hash>/), each with its own sha256. Reuse checks a tarball
  against the entry of its own architecture; an entry without one matches none.
  """
  kid, entries = _verified_entries(manifest_path, sig_path, dirs,
                                   accept_groups, now)
  if not kid:
    return None, {}
  index, unplaced = {}, 0
  for e in entries:
    arch, h, sha = e.get("effective_architecture"), e.get("hash"), e.get("tarball_sha256")
    if arch and h and sha:
      index[(arch, h)] = sha
    elif h and sha:
      unplaced += 1
  if unplaced:
    from bits.log import warning
    warning("trust: %d entr(y/ies) of %s name no architecture and vouch for "
            "nothing.", unplaced, os.path.basename(manifest_path))
  return kid, index


_NO_EXPIRY_WARNED = set()


def _verified_entries(manifest_path, sig_path, dirs, accept_groups, now):
  """Verify a signed manifest and return ``(key_id, [accepted package entries])``.

  Shared gate for :func:`trusted_index` and :func:`trusted_records`: the
  signature must verify, the manifest must not be expired, and each returned
  entry has passed the group-acceptance and per-key group-binding policy.
  Returns ``(None, [])`` on any verification failure (fail-closed).
  """
  # The bytes are read once: the ones verified are the ones parsed, even if
  # another build replaces the local copy meanwhile.
  sig_path = sig_path or (manifest_path + ".sig")
  try:
    with open(sig_path) as fh:
      envelope = json.load(fh)
    with open(manifest_path, "rb") as fh:
      raw = fh.read()
  except Exception:
    # Both files are untrusted input: whatever is wrong with them, not verified.
    return None, []
  kid = verify_bytes(raw, envelope, load_trusted_keys(dirs))
  if not kid:
    return None, []
  try:
    data = json.loads(raw)
  except Exception:
    # A signed manifest that is not JSON certifies nothing.
    return None, []
  if not isinstance(data, dict):         # nor one that is JSON, but not a manifest
    return None, []
  if is_expired(data, now):
    return None, []
  if not data.get("expires") and manifest_path not in _NO_EXPIRY_WARNED:
    _NO_EXPIRY_WARNED.add(manifest_path)       # once per run: a node without a sequence takes any copy
    from bits.log import warning
    warning("trust: %s never expires: where no sequence is remembered (a fresh home, see "
            "BITS_TRUST_SEQUENCE_STATE) an older signed copy put back is accepted. "
            "Sign it with a validity period (bits certify --valid-days).",
            os.path.basename(manifest_path))
  rolled_back = check_sequence(data, raw, kid)
  if rolled_back:
    from bits.log import warning
    warning("trust: %s refused: %s", os.path.basename(manifest_path), rolled_back)
    return None, []

  # Per-key group binding: a signing key vouches only for the groups it is
  # authorised for (policy file opt-in; absent = no restriction).
  policy = load_key_policy(dirs)
  entries, denied = [], {}
  packages = data.get("packages")
  for e in packages if isinstance(packages, list) else []:
    if not isinstance(e, dict) or not isinstance(e.get("group"), (str, type(None))):
      continue
    if not accepts_group(e.get("group"), accept_groups):
      continue
    if key_authorized(kid, e.get("group"), policy):
      entries.append(e)
    else:
      # Signature verified and the group is accepted, but key-policy denies this
      # key for this group — the entry is dropped. Diagnose it so a missing
      # key-policy.json enrolment is not a silent no-reuse (fail-closed default).
      denied[e.get("group") or "common"] = denied.get(e.get("group") or "common", 0) + 1
  if denied:
    from bits.log import warning
    warning("trust: signing key %s verified but is not authorised by "
            "key-policy.json for group(s) %s — %d entr(y/ies) dropped. If this is "
            "unexpected, enrol the key in a trust dir's key-policy.json (bits' own: etc/keys/ in its package).",
            kid[:16], ", ".join(sorted(denied)), sum(denied.values()))
  return kid, entries


def trusted_records(manifest_path, sig_path=None, dirs=None, accept_groups=None,
                    now=None):
  """Like :func:`trusted_index`, but return ``(key_id, [package entries])``.

  Same verification gate, but the full accepted package entries are returned
  (each carrying ``package/version/revision/effective_architecture/hash``) so
  callers can rebuild the revision index rather than only the
  ``{hash: tarball_sha256}`` reuse map. ``(None, [])`` on failure.
  """
  kid, entries = _verified_entries(manifest_path, sig_path, dirs,
                                   accept_groups, now)
  return (kid, entries) if kid else (None, [])
