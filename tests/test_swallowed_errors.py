# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Errors that a lookup swallows on purpose are named in the debug log, so
that "nothing found" can be told from "could not look"."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from bits import manifest, publish, view
from bits.commands import view as view_cmd, view_publish as view_publish_cmd
from bits.monitoring import host as monitor
from bits.build.scheduling import nice_ladder
from bits.store import stale_boms
from bits.build import trusted_reuse as build_trust, sandbox, workarea
from bits.cvmfs import importer as cvmfs_import, publish as cvmfs_publish
from bits.trust import forge, orchestrated


class SwallowedErrorsTest(unittest.TestCase):
  def setUp(self):
    self.work = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.work, True)

  def _logged(self, call, expected):
    """Run *call* and return its result; a debug line must hold *expected*."""
    with self.assertLogs("bits", "DEBUG") as logs:
      result = call()
    self.assertTrue(any(expected in r.getMessage() for r in logs.records), logs.output)
    return result

  def test_gitlab_identify(self):
    with patch("requests.get", side_effect=OSError("no route")):
      self.assertIsNone(self._logged(lambda: forge.gitlab_identify("https://g/api", "t"),
                                     "GET /user failed: no route"))

  def test_gitlab_group_resolver(self):
    with patch.object(forge, "gitlab_group_members", side_effect=RuntimeError("GitLab 500")):
      resolver = forge.make_group_resolver("https://g/api", "t")
      self.assertIsNone(self._logged(lambda: resolver("sft/admins"),
                                     "members of group sft/admins could not be listed"))

  def test_stale_bom_listing(self):
    s3 = MagicMock()
    s3.list_objects_v2.side_effect = OSError("timed out")
    self.assertIsNone(self._logged(lambda: stale_boms._absent(s3, "b", "TARS/x/"),
                                   "listing TARS/x/ failed: timed out"))

  def test_unreadable_build_manifest(self):
    path = os.path.join(self.work, "bits-manifest-1.json")
    with open(path, "w") as fh:
      fh.write("{")
    self._logged(lambda: publish._load_manifest_spec(self.work, "zlib", None),
                 "%s cannot be read" % path)

  def test_unreadable_package_metadata(self):
    pkg = os.path.join(self.work, "arch", "zlib", "1.3-1")
    os.makedirs(pkg)
    with open(os.path.join(pkg, ".meta.json"), "w") as fh:
      json.dump(["not", "an", "object"], fh)
    ids = self._logged(lambda: view_publish_cmd._build_ids_in_area(self.work, "arch"),
                       "%s/.meta.json cannot be read" % pkg)
    self.assertEqual(ids, set())

  def test_source_without_a_store_path(self):
    spec = {"sources": ["https://example.org/zlib-1.3.tar.gz"]}
    with patch("bits.build.download.get_url_checksum", side_effect=RuntimeError("bug")):
      entries = self._logged(lambda: manifest._source_entries(spec),
                             "no store path for https://example.org/zlib-1.3.tar.gz")
    self.assertNotIn("store_path", entries[0])

  def test_view_metadata_that_is_not_an_object_is_skipped(self):
    with open(os.path.join(self.work, ".meta.json"), "w") as fh:
      json.dump(["not", "an", "object"], fh)
    self.assertEqual(view.layout_views_dir([self.work]), view.layout_views_dir([]))

  def test_view_does_not_hide_an_unexpected_error(self):
    with open(os.path.join(self.work, ".meta.json"), "w") as fh:
      fh.write("{}")
    with patch("bits.view.json.load", side_effect=RuntimeError("bug")):
      with self.assertRaises(RuntimeError):
        view.layout_views_dir([self.work])
      with self.assertRaises(RuntimeError):
        view.collect_build_id_roots(self.work, "b1")

  def test_modulecmd_does_not_hide_an_unexpected_error(self):
    garbled = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
    with patch("subprocess.run", side_effect=garbled):
      self.assertIsNone(cvmfs_import.harvest_display("zlib/1.3", "/m"))
    with patch("subprocess.run", side_effect=RuntimeError("bug")):
      with self.assertRaises(RuntimeError):
        cvmfs_import.harvest_display("zlib/1.3", "/m")

  def test_store_probes_that_cannot_ask(self):
    s3 = MagicMock()
    s3.list_objects_v2.side_effect = OSError("timed out")
    self.assertFalse(self._logged(lambda: orchestrated._not_listed(s3, "bucket"),
                                  "bucket bucket could not be listed: timed out"))
    with patch("urllib.request.urlopen", side_effect=OSError("no route")):
      self.assertFalse(self._logged(lambda: build_trust._url_not_found("https://s/m.json"),
                                    "https://s/m.json could not be asked: no route"))
    session = MagicMock()
    session.get.side_effect = OSError("refused")
    self.assertEqual(self._logged(lambda: cvmfs_publish._prepub_health(session, "https://p"),
                                  "prepub https://p did not answer its health check: refused"), {})

  def test_tool_probes_do_not_hide_an_unexpected_error(self):
    slow = subprocess.TimeoutExpired("tool", 5)
    with patch("shutil.which", return_value="/usr/bin/podman"):
      with patch("subprocess.run", side_effect=slow):
        self.assertFalse(sandbox.podman_available())
        self.assertEqual(nice_ladder._run_docker_exec(["docker", "exec"]), (1, "", ""))
      with patch("subprocess.run", side_effect=RuntimeError("bug")):
        with self.assertRaises(RuntimeError):
          sandbox.podman_available()
        with self.assertRaises(RuntimeError):
          nice_ladder._run_docker_exec(["docker", "exec"])

  def test_file_readers_do_not_hide_an_unexpected_error(self):
    path = os.path.join(self.work, ".meta.json")
    with open(path, "w") as fh:
      json.dump(["not", "an", "object"], fh)
    self.assertIsNone(view_cmd.closure_build_id([self.work]))
    self.assertEqual(cvmfs_import.AliasMap.load(path).to_bits("ROOT"), "ROOT")
    with patch("json.load", side_effect=RuntimeError("bug")):
      with self.assertRaises(RuntimeError):
        view_cmd.closure_build_id([self.work])
      with self.assertRaises(RuntimeError):
        cvmfs_import.AliasMap.load(path)

  def test_is_writeable_does_not_hide_an_unexpected_error(self):
    self.assertTrue(workarea.is_writeable(self.work))
    self.assertFalse(workarea.is_writeable(os.path.join(self.work, "missing")))
    with patch("tempfile.NamedTemporaryFile", side_effect=RuntimeError("bug")):
      with self.assertRaises(RuntimeError):
        workarea.is_writeable(self.work)

  def test_monitor_numbers_that_do_not_parse_give_none(self):
    self.assertIsNone(monitor.BuildMonitor._pct("n/a"))
    self.assertIsNone(monitor.BuildMonitor._bytes("1e999GiB"))
    self.assertIsNone(monitor.BuildMonitor._bytes("lots"))
    self.assertEqual(monitor.BuildMonitor._bytes("2KiB"), 2048)


if __name__ == "__main__":
  unittest.main()
