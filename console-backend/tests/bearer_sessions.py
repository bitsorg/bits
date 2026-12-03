# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests: every bearer is a backend session of the user it names (the backend takes
sessions only); a session put for real is served as it is."""

from console_backend import session


class BearerSessions(session.SessionStore):
    def get(self, token):
        return super().get(token) or (
            {"user": token, "groups": [], "via": None} if token else None)
