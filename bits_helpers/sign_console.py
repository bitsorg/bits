# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Sign a manifest via the bits-console (cross-device, human-approved).

Submits the manifest to the console backend, shows a QR/URL to approve on a
phone with a passkey, polls for the signature, and writes the .sig envelope.
The CLI is a thin requester — all authorization and signing happen server-side.
"""

import argparse
import hashlib
import http.client
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from bits_helpers import trust
from bits_helpers.errors import BitsError, Refused
from bits_helpers.log import warning

_TIMEOUT = 30
# TLS context for backend calls. None = the system default (verifies). Set by each
# sign, pre-approval and login call for its own --cafile / --insecure (_set_tls).
_CTX = None


def _urlopen(req_or_url):
    """Open a request and parse JSON, turning a backend 4xx/5xx into a clean
    message (the FastAPI ``detail``) instead of a urllib traceback."""
    try:
        with urllib.request.urlopen(req_or_url, timeout=_TIMEOUT, context=_CTX) as fh:
            return json.load(fh)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = (json.load(e) or {}).get("detail", "")
        except Exception:
            # Not the backend's JSON error body: report the HTTP reason instead.
            pass
        raise BitsError("signing backend error (HTTP %s): %s" % (e.code, detail or e.reason))


def _post(url, data, ctype="application/octet-stream"):
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": ctype})
    return _urlopen(req)


def _print_qr(url):
    try:
        import qrcode
    except ImportError:
        print("(no QR code: the Python module qrcode is not installed — pip install qrcode)")
    else:
        try:
            qr = qrcode.QRCode(border=1)
            qr.add_data(url)
            qr.make()
            qr.print_ascii(invert=True)
        except Exception:
            pass   # the URL below is always printed
    print("\nApprove on your phone: %s\n" % url)


def sign_via_console(backend, manifest_path, sig_path=None, timeout=300,
                     cafile=None, insecure=False):
    """Submit *manifest_path* to *backend*, wait for a human passkey approval, and
    write the signature envelope to *sig_path* (default: <manifest>.sig). The approve
    URL/QR is built from *backend* + /approve — the backend serves the approve page
    on its own origin, so the approver needs no login. *cafile*/*insecure* control
    TLS verification when the backend's CA is not in this host's default trust store."""
    _set_tls(cafile, insecure)
    base = backend.rstrip("/")
    with open(manifest_path, "rb") as fh:
        body = fh.read()
    local_digest = hashlib.sha256(body).hexdigest()
    resp = _post(base + "/sign/cli/request", body)
    # Cross-check the digest the backend reports against our own bytes.
    if resp.get("digest") != local_digest:
        raise Refused("backend digest %s != local %s" % (resp.get("digest"), local_digest))
    print("digest %s   groups: %s"
          % (local_digest, ", ".join(resp.get("groups", []))))
    # Build the approve URL ourselves from the backend we connected to; the approve
    # page is served there at /approve. Nothing origin-related comes from the server.
    approve_url = base + "/approve?approve=" + urllib.parse.quote(resp["request_id"])
    _print_qr(approve_url)
    if resp.get("code"):                # an older console asks for none
        print("Type this code on the approve page:  %s" % resp["code"])
    print("Waiting for approval (Ctrl-C to cancel) ...", flush=True)
    deadline = time.time() + timeout
    while time.time() < deadline:
        code, res = _json_call(base + "/sign/cli/%s/result" % resp["request_id"])
        if code == 0 or code >= 500:   # unreachable, or a 5xx from the proxy: ask again
            time.sleep(2)
            continue
        if code == 404:
            raise BitsError("the signing request expired or is unknown to %s" % base)
        if code != 200:
            raise BitsError("signing backend error (HTTP %s): %s"
                            % (code, res.get("detail") or "no detail"))
        status = res.get("status")
        if status == "signed":
            env = res["envelope"]
            # Do NOT trust the backend blindly: verify the envelope over OUR bytes
            # against the shipped trust anchor before writing it.
            kid = trust.verify_bytes(body, env, trust.load_trusted_keys())
            if not kid:
                raise Refused("signature does not verify against the trust anchor")
            out = sig_path or (manifest_path + ".sig")
            with open(out, "w") as fh:
                json.dump(env, fh)
            print("signed by %s (key %s) -> %s" % (res.get("signed_by"), kid, out))
            return out
        if status in ("denied", "refused"):
            raise Refused("approval was %s" % status)
        time.sleep(2)
    raise BitsError("timed out waiting for approval")


def _tls_context(cafile, insecure):
    """The TLS context for *cafile*/*insecure*: None is the system default (verifies)."""
    if insecure:
        warning("TLS verification disabled (--insecure).")
        return ssl._create_unverified_context()
    return ssl.create_default_context(cafile=cafile) if cafile else None


def _set_tls(cafile, insecure):
    """Set the module's TLS context for this call's settings, verifying by default
    (an earlier caller's --insecure does not carry over)."""
    global _CTX
    _CTX = _tls_context(cafile, insecure)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect comes back as its 3xx status, not followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _json_call(url, obj=None, bearer=None, ctx=False):
    """GET, or POST JSON when *obj* is given; return (http_status, dict body).
    Errors come back as a status for the caller to judge (409 is an expected
    answer); an unreachable backend is status 0. A non-JSON or non-object body
    is an empty dict. *bearer*: a token to authenticate with. *ctx*: the TLS
    context (default: the module's, see _set_tls)."""
    ctx = _CTX if ctx is False else ctx
    data = json.dumps(obj).encode() if obj is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET",
                                 headers=headers)
    try:
        if bearer:
            # urllib would carry the Authorization header to wherever a redirect
            # points (another host, plain http): a token is sent to *url* only.
            opener = urllib.request.build_opener(_NoRedirect,
                                                 urllib.request.HTTPSHandler(context=ctx))
            fh = opener.open(req, timeout=_TIMEOUT)
        else:
            fh = urllib.request.urlopen(req, timeout=_TIMEOUT, context=ctx)
        with fh:
            code, raw = fh.status, fh.read()
    except urllib.error.HTTPError as e:
        code, raw = e.code, e.read()
    except (urllib.error.URLError, OSError, http.client.HTTPException):
        return 0, {}
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    return code, body if isinstance(body, dict) else {}


def _check_console_url(base, insecure, secret=False):
    """The channel must be https (or a local backend). *insecure* allows plain http
    for a testbed, but not when a *secret* (a token) is sent or comes back."""
    host = urllib.parse.urlsplit(base).hostname or ""
    if base.startswith("https://") or host in ("localhost", "127.0.0.1", "::1"):
        return
    if secret:
        raise Refused("refusing a non-https bits-console URL %s: a token goes over it "
                      "(skipping verification only skips the certificate check)" % base)
    if not insecure:
        raise Refused("refusing a non-https bits-console URL %s (use https, or "
                      "--console-insecure on a trusted testbed network)" % base)


def preapprove_via_console(backend, build_id, groups, boms, timeout=600,
                           cafile=None, insecure=False):
    """Ask *backend* to pre-approve *build_id* (its per-arch *boms*, as published)
    for *groups*; show the approve link as a QR code plus the code to type there, and
    wait for a human passkey approval on another device. Returns the approver, or
    "" when the build was already pre-approved. Raises Refused on refusal, BitsError on a timeout."""
    import getpass
    import socket
    base = backend.rstrip("/")
    _check_console_url(base, insecure)
    _set_tls(cafile, insecure)
    try:
        user = getpass.getuser()
    except Exception:
        # getpass raises different errors on different Python versions.
        user = ""
    code, resp = _json_call(base + "/preapprove/cli/request", {
        "build_id": build_id, "groups": list(groups), "boms": list(boms),
        "host": socket.gethostname().split(".")[0], "user": user})
    if code == 409:
        print("build %s is already pre-approved — continuing (the certification CI "
              "still checks the packages and the MR author)" % build_id)
        return ""
    rid = resp.get("request_id")
    if code != 200 or not isinstance(rid, str) or not rid:
        raise BitsError("pre-approval request to %s failed (HTTP %s): %s"
                        % (base, code or "unreachable", resp.get("detail", "")))
    print("Pre-approval for build %s (%s): %s package(s)"
          % (build_id, ", ".join(groups), resp.get("packages", "?")))
    print("Type this code on the approve page:  %s" % resp.get("code", "?"))
    _print_qr(base + "/approve?preapprove=" + urllib.parse.quote(rid))
    print("Waiting for approval (Ctrl-C to cancel) ...", flush=True)
    deadline = time.monotonic() + timeout
    while True:
        code, res = _json_call(base + "/preapprove/cli/%s/result" % urllib.parse.quote(rid))
        status = res.get("status") if code == 200 else None
        if status == "approved":
            print("pre-approved by %s" % res.get("approved_by"))
            return res.get("approved_by") or ""
        if status == "refused":
            raise Refused("pre-approval was refused (see the approve page)")
        if code == 404:
            raise BitsError("the pre-approval request expired or is unknown")
        if 400 <= code < 500:
            raise BitsError("pre-approval polling failed (HTTP %s): %s" % (code, res.get("detail", "")))
        # pending / approving / transient errors: keep waiting; an approval already
        # being verified gets a short grace past the deadline.
        now = time.monotonic()
        if now >= deadline + (60 if status == "approving" else 0):
            raise BitsError("timed out waiting for pre-approval")
        time.sleep(2)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Sign a manifest via bits-console (human passkey approval).")
    ap.add_argument("manifest", help="the common-manifest JSON to sign")
    ap.add_argument("--console", required=True,
                    help="signing backend URL (e.g. https://bits.cern.ch); the "
                         "approve page is served there at /approve")
    ap.add_argument("-o", "--sig", default=None,
                    help="output .sig path (default: <manifest>.sig)")
    ap.add_argument("--timeout", type=int, default=300, help="seconds to wait")
    ap.add_argument("--cafile", default=None,
                    help="CA bundle to verify the backend cert (e.g. the CERN CA "
                         "chain) when it is not in this host's default trust store")
    ap.add_argument("--insecure", action="store_true",
                    help="skip TLS verification (testing only, on a trusted network)")
    a = ap.parse_args(argv)
    sign_via_console(a.console, a.manifest, a.sig, a.timeout, a.cafile, a.insecure)


if __name__ == "__main__":
    from bits_helpers.errors import run
    run(main)
