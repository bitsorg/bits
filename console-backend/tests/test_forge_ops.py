# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""forge_ops.GitLabForge: what it asks GitLab and what it makes of the answers."""

import unittest
from unittest.mock import patch

from console_backend import forge_ops


class Resp:
    def __init__(self, status, payload=None, text=""):
        self.status_code, self._p, self.text = status, payload, text

    def json(self):
        if self._p is None:
            raise ValueError("no JSON")
        return self._p


def _forge():
    return forge_ops.GitLabForge("https://gl/api/v4", "tok", "42")


class ListTest(unittest.TestCase):
    @patch("console_backend.forge_ops.requests.get")
    def test_every_page_or_an_error_never_the_first_ones_only(self, get):
        pages = {1: [1, 2], 2: [3]}
        get.side_effect = lambda url, **kw: Resp(200, pages[int(url.split("page=")[1].split("&")[0])])
        self.assertEqual(_forge()._get_all("/runners", per_page=2), [1, 2, 3])
        get.side_effect = lambda url, **kw: Resp(200, [1, 2])          # always full
        with self.assertRaisesRegex(forge_ops.ForgeError, "more than 6 entries") as e:
            _forge()._get_all("/runners?tag_list=x", per_page=2, max_pages=3)
        self.assertEqual(e.exception.status, 413)                    # not "not reached": no retry
        self.assertEqual(get.call_count, 2 + 3)


if __name__ == "__main__":
    unittest.main()
