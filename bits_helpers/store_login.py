# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""bits login: a console session for this terminal and, for a group, its store
token, approved with a passkey.

Asks bits-console, shows the approve link (QR) and the code to type there, waits,
and writes the session to ~/.bits/console-session (what bits sends to the console)
and the store token to ~/.bits/token (bits-store docs/TOKEN.md). Both are collected
with a poll secret only this process knows: the approve link alone gives out nothing.
"""

import argparse
import datetime
import getpass
import json
import os
import socket
import tempfile
import time
import urllib.parse

from bits_helpers import sign_console
from bits_helpers.errors import BitsError, Refused
from bits_helpers.log import warning

from bits_helpers import orchestrated
from bits_helpers.source_store import TOKEN_FILE


def login(console, group, token_file=TOKEN_FILE, timeout=600, cafile=None, insecure=False,
          session_file=None):
    """Log this terminal in to *console* (and get *group*'s store token, given a group),
    writing *session_file* (and *token_file*). Returns the user; raises on refusal,
    expiry or timeout."""
    base = console.rstrip("/")
    sign_console._check_console_url(base, insecure, secret=True)
    sign_console._set_tls(cafile, insecure)
    # Handed out once: make sure they can be written before asking.
    session_file = session_file or orchestrated.SESSION_FILE
    files = {"session": (session_file, _open_token_file(session_file))}
    if group:
        files["token"] = (token_file, _open_token_file(token_file))
    try:
        return _login(base, group, files, timeout)
    finally:
        for _path, (_fd, tmp) in files.values():
            if os.path.exists(tmp):
                os.unlink(tmp)


def _write(files, key, text):
    path, (fd, tmp) = files[key]
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except OSError as exc:
        raise BitsError("cannot write %s: %s" % (path, exc))
    return path


def _until(exp):
    return datetime.datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M") \
        if isinstance(exp, int) else "?"


def _login(base, group, files, timeout):
    try:
        user = getpass.getuser()
    except Exception:
        # getpass raises different errors on different Python versions.
        user = ""
    code, resp = sign_console._json_call(base + "/store/cli/request", dict(
        {"host": socket.gethostname().split(".")[0], "user": user}, **({"group": group} if group else {})))
    rid, poll = resp.get("request_id"), resp.get("poll")
    if code != 200 or not (isinstance(rid, str) and rid and isinstance(poll, str) and poll):
        raise BitsError("login request to %s failed (HTTP %s): %s"
                        % (base, code or "unreachable", resp.get("detail", "")))
    print("bits-console login" + (" and store token for group %s" % group if group else ""))
    print("Type this code on the approve page:  %s" % resp.get("code", "?"))
    sign_console._print_qr(base + "/approve?store=" + urllib.parse.quote(rid))
    print("Waiting for approval (Ctrl-C to cancel) ...", flush=True)
    deadline = time.monotonic() + timeout
    while True:
        code, res = sign_console._json_call(
            base + "/store/cli/%s/result" % urllib.parse.quote(rid), {"poll": poll})
        status = res.get("status") if code == 200 else None
        if status == "approved" and (isinstance(res.get("token"), str) or not group):
            if group:
                path = _write(files, "token", res["token"] + "\n")
                print("Store token for %s, as %s until %s -> %s"
                      % (group, res.get("user"), _until(res.get("expires")), path))
            if isinstance(res.get("session"), str):
                path = _write(files, "session", json.dumps({
                    "console": base, "session": res["session"], "user": res.get("user"),
                    "expires": res.get("session_expires")}) + "\n")
                print("Logged in to %s as %s until %s -> %s"
                      % (base, res.get("user"), _until(res.get("session_expires")), path))
            elif not group:
                raise BitsError("%s gave no console session (an older bits-console?)" % base)
            return res.get("user") or ""
        if status == "refused":
            raise Refused("the login was refused (see the approve page)")
        if status == "delivered":
            raise BitsError("the login was already collected (an answer was lost?): run bits login again")
        if code == 404:
            raise BitsError("the login request expired or is unknown")
        if 400 <= code < 500:
            raise BitsError("login polling failed (HTTP %s): %s" % (code, res.get("detail", "")))
        # pending / approving / transient errors: keep waiting; an approval being
        # verified gets a short grace past the deadline.
        if time.monotonic() >= deadline + (60 if status == "approving" else 0):
            raise BitsError("timed out waiting for approval")
        time.sleep(2)


def logout(session_file=None, cafile=None, insecure=False):
    """End this terminal's console session: remove *session_file* and revoke the
    session on the console it came from. False when there was none."""
    path = session_file or orchestrated.SESSION_FILE
    try:
        with open(path) as fh:
            d = json.load(fh)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        d = None                          # unreadable: removed all the same
    base = str(d.get("console") or "").rstrip("/") if isinstance(d, dict) else ""
    live = orchestrated.console_session(base, path) if base else None
    try:
        os.unlink(path)
    except OSError as exc:
        raise BitsError("cannot remove %s: %s" % (path, exc))
    why = None if base else "%s named no console" % path
    if live:
        try:
            sign_console._check_console_url(base, insecure, secret=True)
            sign_console._set_tls(cafile, insecure)
            code, _ = sign_console._json_call(base + "/auth/logout", {}, bearer=live)
            why = None if code == 200 else "%s did not confirm it (HTTP %s)" % (
                base, code or "unreachable")
        except Refused as exc:            # not https: the session is not sent
            why = str(exc)
    if why:
        warning("%s: the session ends when it expires", why)
    print("Logged out" + (" of %s" % base if base else ""))
    return True


def _open_token_file(path):
    """(fd, name) of a new file beside *path*, mode 0600 (mkstemp), to be
    renamed over *path* once the token is written: never readable by others."""
    d = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        if os.path.isdir(path):
            raise IsADirectoryError("is a directory")
        return tempfile.mkstemp(prefix=".token-", dir=d)
    except OSError as exc:
        raise BitsError("cannot write %s: %s" % (path, exc))


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="bits login",
        description=("Log this terminal in to bits-console (~/.bits/console-session) and, "
                     "with --group, get the group's bits-store token (~/.bits/token, its "
                     "admins), approved with a passkey on bits-console."))
    ap.add_argument("--group", default=None,
                    help="the group (community) whose store token to get, e.g. lcg")
    ap.add_argument("--console", default=None,
                    help=("bits-console URL (default: $BITS_CONSOLE_URL, then the site's "
                          "console.backend_url)"))
    ap.add_argument("--token-file", default=TOKEN_FILE, help="where to write it (default: %(default)s)")
    ap.add_argument("--timeout", type=int, default=600, help="seconds to wait for approval")
    ap.add_argument("--console-cafile", default=None,
                    help="CA bundle for the console when it is not in this host's trust store")
    ap.add_argument("--console-insecure", action="store_true",
                    help="skip TLS verification (trusted testbed only; never plain http)")
    a = ap.parse_args(argv)
    console = orchestrated.console_url(a.console)
    if not console:
        ap.error("no bits-console URL: give --console or set $BITS_CONSOLE_URL")
    login(console, a.group, a.token_file, a.timeout, a.console_cafile, a.console_insecure)
    return 0


def logout_main(argv=None):
    ap = argparse.ArgumentParser(
        prog="bits logout",
        description="End this terminal's bits-console session (~/.bits/console-session) "
                    "on the console and here. A store token (~/.bits/token) is kept.")
    ap.add_argument("--console-cafile", default=None,
                    help="CA bundle for the console when it is not in this host's trust store")
    ap.add_argument("--console-insecure", action="store_true",
                    help="skip TLS verification (trusted testbed only; never plain http)")
    a = ap.parse_args(argv)
    if not logout(None, a.console_cafile, a.console_insecure):
        print("Not logged in")
    return 0


if __name__ == "__main__":
    from bits_helpers.errors import run
    run(main)
