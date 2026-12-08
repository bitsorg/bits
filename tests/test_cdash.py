# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""bits build --cdash: the parts sent to CDash's submit.php as ctest sends them
(Build, Notes, Upload, Done), only when asked for, and never failing the build."""

import base64
import hashlib
import http.server
import os
import shutil
import tempfile
import threading
import unittest
import urllib.parse
import xml.etree.ElementTree as ET
from argparse import Namespace
from unittest.mock import patch

from bits import cdash


class _CDash(http.server.BaseHTTPRequestHandler):
  reply = b"<cdash><status>OK</status><message></message></cdash>"

  def do_PUT(self):
    body = self.rfile.read(int(self.headers["Content-Length"]))
    self.server.puts.append((urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query), body))
    self.send_response(200)
    self.end_headers()
    self.wfile.write(self.server.reply)

  def log_message(self, *a):
    pass


class CDashTest(unittest.TestCase):
  def setUp(self):
    cdash._failures.clear()
    self.addCleanup(cdash._failures.clear)
    self.server = http.server.HTTPServer(("127.0.0.1", 0), _CDash)
    self.server.puts, self.server.reply = [], _CDash.reply
    threading.Thread(target=self.server.serve_forever, daemon=True).start()
    self.addCleanup(self.server.server_close)
    self.addCleanup(self.server.shutdown)
    self.work = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.work)

  def args(self, **kw):
    a = dict(cdash="http://127.0.0.1:%d/submit.php?project=Bits" % self.server.server_port,
             cdashGroup="Experimental", cdashBuildName=None, pkgname=["ROOT"],
             defaults=["release"], architecture="slc9_x86-64", dryRun=False, manifest=None)
    a.update(kw)
    return Namespace(**a)

  def parts(self):
    return {q["FileName"][0].rsplit("___", 1)[1]: (q, body) for q, body in self.server.puts}

  def test_a_failed_package_is_an_error_with_its_log_uploaded(self):
    log = os.path.join(self.work, "log")
    data = b"x" * 100 + b"\n\x1b[31mfoo.c:3: error: bad\x1b[0m\n"
    with open(log, "wb") as f:
      f.write(data)
    manifest = os.path.join(self.work, "manifest.json")
    with open(manifest, "w") as f:
      f.write('{"status": "failed"}')
    cdash.note_failure("ROOT", "6.32.0", log, "\x1b[31mfoo.c:3: error: bad <x>\x1b[0m")
    with patch.object(cdash, "LOG_BYTES", 30), patch.object(cdash.socket, "gethostname", return_value="node1"):
      cdash.submit(self.args(manifest=Namespace(path=manifest)), 1796550000, SystemExit(1))
    self.assertEqual([q["FileName"][0].rsplit("___", 1)[1] for q, _ in self.server.puts],
                     ["Build.xml", "Notes.xml", "Upload.xml", "Done.xml"])
    q, body = self.parts()["Build.xml"]
    self.assertEqual(q["FileName"], ["node1___ROOT-release-slc9_x86-64___20261206-0940-Experimental___XML___Build.xml"])
    self.assertEqual((q["build"], q["site"], q["stamp"]),
                     (["ROOT-release-slc9_x86-64"], ["node1"], ["20261206-0940-Experimental"]))
    self.assertEqual(q["MD5"], [hashlib.md5(body).hexdigest()])
    errors = ET.fromstring(body).findall("Build/Error")
    self.assertEqual([e.findtext("Text") for e in errors], ["BUILD FAILED: ROOT@6.32.0"])
    self.assertEqual(errors[0].findtext("PostContext"), "foo.c:3: error: bad <x>\nSee also\n  %s\n" % log)
    note = ET.fromstring(self.parts()["Notes.xml"][1]).find("Notes/Note")
    self.assertEqual((note.get("Name"), note.findtext("Text")), (manifest, '{"status": "failed"}'))
    up = ET.fromstring(self.parts()["Upload.xml"][1]).find("Upload/File")
    self.assertEqual(up.get("filename"), "ROOT-6.32.0-build.log")
    self.assertEqual(base64.b64decode(up.findtext("Content")), data[-30:])   # its end only

  def test_a_run_stopped_before_any_package_failed_says_why(self):
    cdash.submit(self.args(cdashBuildName="nightly", cdashGroup="dev4"), 1796550000, ValueError("bad recipe"))
    q, body = self.parts()["Build.xml"]
    self.assertEqual((q["build"], q["stamp"]), (["nightly"], ["20261206-0940-dev4"]))
    self.assertEqual([e.findtext("Text") for e in ET.fromstring(body).findall("Build/Error")],
                     ["bits build stopped: ValueError: bad recipe"])
    self.assertNotIn("Upload.xml", self.parts())

  def test_a_successful_build_has_no_errors(self):
    cdash.submit(self.args(), 1796550000)
    self.assertEqual(ET.fromstring(self.parts()["Build.xml"][1]).findall("Build/Error"), [])
    self.assertIn("Done.xml", self.parts())

  def test_nothing_is_sent_unless_asked_for(self):
    # NEGATIVE CONTROL: the same run with --cdash sends its parts.
    for args, error in ((self.args(cdash=None), None), (self.args(dryRun=True), None),
                        (self.args(), KeyboardInterrupt()), (self.args(), SystemExit(0))):
      cdash.submit(args, 1796550000, error)
    self.assertEqual(self.server.puts, [])
    cdash.submit(self.args(), 1796550000)
    self.assertNotEqual(self.server.puts, [])

  def test_a_refused_submission_is_only_a_warning(self):
    self.server.reply = b"<cdash><status>ERROR</status><message>Project does not exist</message></cdash>"
    with patch.object(cdash, "warning") as warning:
      cdash.submit(self.args(), 1796550000)
    self.assertIn("Project does not exist", str(warning.call_args))
    self.assertEqual(len(self.server.puts), 1)      # stops at the first refused part

  def test_a_stop_after_a_package_failure_keeps_both(self):
    # A real error that stops bits after a package failed is not lost.
    cdash.note_failure("ROOT", "6.32.0", None, "boom")
    cdash.submit(self.args(), 1796550000, ValueError("disk full"))
    texts = [e.findtext("Text") for e in ET.fromstring(self.parts()["Build.xml"][1]).findall("Build/Error")]
    self.assertEqual(texts, ["BUILD FAILED: ROOT@6.32.0", "bits build stopped: ValueError: disk full"])

  def test_a_plain_failure_exit_adds_no_extra_error(self):
    # SystemExit(1) is just the failure's exit code, not a second reason.
    cdash.note_failure("ROOT", "6.32.0", None, "boom")
    cdash.submit(self.args(), 1796550000, SystemExit(1))
    texts = [e.findtext("Text") for e in ET.fromstring(self.parts()["Build.xml"][1]).findall("Build/Error")]
    self.assertEqual(texts, ["BUILD FAILED: ROOT@6.32.0"])

  def test_the_total_upload_is_capped(self):
    for i, n in enumerate((40, 40)):
      p = os.path.join(self.work, "log%d" % i)
      with open(p, "wb") as fh:
        fh.write(b"y" * n)
      cdash.note_failure("pkg%d" % i, "1.0", p, "e")
    with patch.object(cdash, "UPLOAD_TOTAL", 50), patch.object(cdash, "warning") as warning:
      cdash.submit(self.args(), 1796550000, SystemExit(1))
    files = ET.fromstring(self.parts()["Upload.xml"][1]).findall("Upload/File")
    self.assertEqual([f.get("filename") for f in files], ["pkg0-1.0-build.log"])  # the second is over the cap
    self.assertIn("not uploaded", str(warning.call_args))

  def test_the_warning_hides_the_url_query(self):
    self.server.reply = b"<cdash><status>ERROR</status><message>no</message></cdash>"
    url = "http://127.0.0.1:%d/submit.php?project=Bits&token=SECRET" % self.server.server_port
    with patch.object(cdash, "warning") as warning:
      cdash.submit(self.args(cdash=url), 1796550000)
    self.assertNotIn("SECRET", str(warning.call_args))
    self.assertNotIn("token", str(warning.call_args))


if __name__ == "__main__":
  unittest.main()
