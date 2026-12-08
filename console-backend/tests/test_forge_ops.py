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
        self.assertEqual(get.call_count, 2 + 4)
        pages = {1: [1, 2], 2: [3, 4], 3: [5, 6]}                     # exactly the most: whole
        get.side_effect = lambda url, **kw: Resp(200, pages.get(int(url.split("page=")[1].split("&")[0]), []))
        self.assertEqual(_forge()._get_all("/runners", per_page=2, max_pages=3), [1, 2, 3, 4, 5, 6])



class WriteTest(unittest.TestCase):
    def test_one_rule_for_every_write(self):
        f = _forge()
        for call, target in ((lambda: f._post("/pipeline", {}), "post"),
                             (lambda: f._send("POST", "/pipelines/1/retry"), "request"),
                             (lambda: f._json("PUT", "/variables/X", {}), "request"),
                             (lambda: f.put_generic_file("p", "1", "n", b"x"), "put")):
            with patch("console_backend.forge_ops.requests." + target) as req:
                req.return_value = Resp(400, {"message": {"base": ["no"]}})
                with self.assertRaises(forge_ops.ForgeError) as e:
                    call()
                self.assertEqual((e.exception.status, e.exception.message), (400, "{'base': ['no']}"))
                req.return_value = Resp(502, None, "<html>" + "x" * 500)
                with self.assertRaises(forge_ops.ForgeError) as e:
                    call()
                self.assertEqual((e.exception.status, len(e.exception.message)), (502, 200))
                req.return_value = Resp(201, None)
                self.assertIn(call(), ({}, None))

    def test_a_route_says_gitlabs_reason_only_for_a_refused_request(self):
        from console_backend import main
        with self.assertLogs("console_backend.main", "WARNING"):
            self.assertEqual(main._forge_failed(forge_ops.ForgeError(400, "cannot retry")).detail,
                             "GitLab 400: cannot retry")
            self.assertEqual(main._forge_failed(forge_ops.ForgeError(503, "upstream gl-int-7 down")).detail,
                             "GitLab 503")
            self.assertEqual(main._forge_failed(forge_ops.ForgeError(0, "ConnectTimeout gl:443")).detail,
                             "GitLab not reached")


if __name__ == "__main__":
    unittest.main()
