# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Persistent WebAuthn credential store (per GitLab user).

Credentials MUST survive restarts (unlike sessions), so this is file-backed
JSON. Single-process, low write rate (enrolments are rare); a lock serialises
writes. Multi-instance would need a shared DB. Stores only public material:
credential id (base64url), COSE public key (base64url), and the sign counter.
"""

import json
import os
import shutil
import threading


class StoreError(RuntimeError):
    """The passkey file cannot be read: the backend does not start over it."""


class CredentialStore:
    def __init__(self, path=None):
        self._path = path
        self._lock = threading.Lock()
        self._data = {}
        self._load()

    def _load(self):
        # Unreadable is an error, not "no passkeys": the next enrolment would write
        # a file with one passkey over every other (B4).
        if self._path and os.path.exists(self._path):
            try:
                with open(self._path) as fh:
                    data = json.load(fh)
                if not (isinstance(data, dict) and all(isinstance(v, list) for v in data.values())):
                    raise ValueError("not {user: [credential...]}")
            except (OSError, ValueError) as e:
                raise StoreError("cannot read the passkey file %s (%s): repair it, or put "
                                 "back %s.bak" % (self._path, e, self._path))
            self._data = data

    def _save(self, backup=False):
        """Write the file whole and synced; with *backup* (an enrolment), the one it
        replaces is kept as .bak."""
        if not self._path:
            return
        tmp = self._path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self._data, fh)
            fh.flush()
            os.fsync(fh.fileno())
        if backup and os.path.exists(self._path):
            shutil.copyfile(self._path, self._path + ".bak")
        os.replace(tmp, self._path)

    def add(self, user, cred):
        with self._lock:
            creds = self._data.setdefault(user, [])
            if any(c["id"] == cred["id"] for c in creds):
                return          # idempotent: same credential id
            creds.append(cred)
            self._save(backup=True)

    def get(self, user):
        with self._lock:
            return [dict(c) for c in self._data.get(user, [])]

    def user_for(self, cred_id):
        """Reverse lookup: (user, cred) owning *cred_id*, or None. Lets the
        passkey-only approve path identify the approver from the assertion alone
        (no bearer). Low volume — a linear scan is fine."""
        if not cred_id:
            return None
        with self._lock:
            for user, creds in self._data.items():
                for c in creds:
                    if c["id"] == cred_id:
                        return user, dict(c)
        return None

    def update_sign_count(self, user, cred_id, count):
        with self._lock:
            for c in self._data.get(user, []):
                if c["id"] == cred_id:
                    c["sign_count"] = count
                    self._save()
                    return
