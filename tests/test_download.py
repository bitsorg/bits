# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""build/download.py runs no shell on names that come from a source URL: they ran on the
host, outside any sandbox, with the whole environment."""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from bits.build import download as dl
from bits.errors import BitsError


class NoShellTest(unittest.TestCase):
  def setUp(self):
    self.work = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.work)
    self.cwd = os.getcwd()
    os.chdir(self.work)                       # where a `touch` would land
    self.addCleanup(os.chdir, self.cwd)

  def test_a_source_name_runs_nothing(self):
    name = "a;touch pwned;b.tar.gz"

    def fetch(source, dest_dir, work_dir):
      with open(os.path.join(dest_dir, name), "w") as f:
        f.write("data")
    dest = os.path.join(self.work, "SOURCES", "pkg", "1", "x")
    with patch.dict(dl.DOWNLOAD_HANDLERS, {"https": fetch}):
      dl.download("https://example.org/" + name, dest, self.work)
    self.assertFalse(os.path.exists(os.path.join(self.work, "pwned")))
    with open(os.path.join(dest, name)) as f:
      self.assertEqual(f.read(), "data")


  def git_repo(self):
    import subprocess
    repo = os.path.join(self.work, "up", "repo.git")
    os.makedirs(repo)
    git = ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
    with open(os.path.join(repo, "hello.txt"), "w") as f:
      f.write("hello\n")
    subprocess.run(git + ["add", "hello.txt"], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "init"], check=True)
    subprocess.run(git + ["tag", "v1"], check=True)
    return repo

  def test_a_git_source_runs_no_part_of_its_url(self):
    import tarfile
    repo, out = self.git_repo(), os.path.join(self.work, "out")
    os.makedirs(out)
    self.assertTrue(dl.download_git("git+file://%s?obj=main/v1" % repo, out, self.work))
    with tarfile.open(os.path.join(out, "repov1.tar.gz")) as tf:
      self.assertEqual(sorted(tf.getnames()), ["repov1", "repov1/hello.txt"])
    self.assertEqual(os.listdir(os.path.join(self.work, "tmp")), [])     # the checkout is gone
    for bad in ("main/v1;touch pwned", "main/v1$(touch pwned)", "main/--help"):
      with patch("bits.build.download.warning"):
        self.assertFalse(dl.download_git("git+file://%s?obj=%s" % (repo, bad), out, self.work))
    self.assertFalse(os.path.exists(os.path.join(self.work, "pwned")))

  def test_a_git_source_writes_nowhere_but_its_download_directory(self):
    repo, out = self.git_repo(), os.path.join(self.work, "out")
    os.makedirs(out)
    for bad in ("export=../../escaped", "output=/../escaped.tar.gz", "export=/abs",
                "obj=../../up/HEAD"):
      with patch("bits.build.download.warning") as warn:
        self.assertFalse(dl.download_git("git+file://%s?obj=main/v1&%s" % (repo, bad), out, self.work), bad)
      self.assertIn("leaves the download directory", warn.call_args[0][0])
    self.assertEqual(os.listdir(out), [])
    self.assertEqual(sorted(os.listdir(self.work)), ["out", "up"])     # no temp dir was made
    self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.work), "escaped")))


  def test_the_pypi_lookup_of_a_pip_source_has_a_timeout(self):
    asked = []

    def opened(url, **kw):
      asked.append((url, kw.get("timeout")))
      raise OSError("offline")
    with patch("bits.build.download.urlopen", side_effect=opened):
      with self.assertRaises(OSError):
        dl.download_pip("pip://flask/3.1.1?output=/flask-3.1.1.tar.gz", self.work, self.work)
    self.assertEqual(asked[-1], ("https://pypi.org/pypi/flask/json", dl.URL_TIMEOUT))

  def test_a_pip_source_runs_only_pip(self):
    import subprocess
    out = os.path.join(self.work, "out")
    os.makedirs(out)
    with patch("bits.build.download.download_urllib2", return_value=False), \
         patch("bits.build.download.urlopen", side_effect=OSError("offline")), \
         patch("bits.build.download.warning") as warned:
      for opts in ("pip=touch pwned;pip", "pip=/bin/sh", "pip=/usr/bin/pipewire", "pip=bin/pip"):
        self.assertFalse(dl.download_pip("pip://flask/3.1.1?%s&pip_options=--only-binary=:all:&output=/f.tgz"
                                        % opts, out, self.work))
      self.assertEqual(warned.call_count, 4)
      open(os.path.join(out, "flask-3.1.1.tar.gz.downloading"), "w").close()   # download()'s sentinel
      seen = []

      envs = []

      def run(cmd, **kw):
        seen.append(cmd)
        env = kw.get("env") or os.environ
        envs.append(("PREPUB_API_TOKEN" in env, env.get("PIP_INDEX_URL"), env.get("HTTPS_PROXY")))
        with open(os.path.join(kw["cwd"], "Flask-3.1.1.tar.gz"), "w") as f:
          f.write("sdist")
        return subprocess.CompletedProcess(cmd, 0, b"")
      with patch("subprocess.run", side_effect=run), \
           patch.dict(os.environ, {"PREPUB_API_TOKEN": "t", "PIP_INDEX_URL": "https://u:t@pypi.site/simple",
                                   "HTTPS_PROXY": "http://u:p@proxy:3128"}):
        self.assertTrue(dl.download_pip("pip://flask/3.1.1?pip_options=--only-binary=:all:;touch+pwned"
                                       "&output=/flask-3.1.1.tar.gz", out, self.work))
    self.assertEqual(seen[0][:2], ["pip", "download"])
    self.assertEqual(seen[0][-2:], ["--", "flask==3.1.1"])
    self.assertIn("--only-binary=:all:;touch", seen[0])       # an argument, not a command
    self.assertEqual(envs, [(False, "https://u:t@pypi.site/simple", "http://u:p@proxy:3128")])
    self.assertEqual(sorted(os.listdir(out)), ["flask-3.1.1.tar.gz", "flask-3.1.1.tar.gz.downloading"])
    self.assertFalse(os.path.exists(os.path.join(self.work, "pwned")))


  def test_a_source_that_cannot_be_staged_stops_the_download(self):
    def fetch(source, dest_dir, work_dir):
      with open(os.path.join(dest_dir, "y.tar.gz"), "w") as f:
        f.write("y")
    with patch.dict(dl.DOWNLOAD_HANDLERS, {"https": fetch}), \
         patch("os.link", side_effect=OSError("cross-device")), \
         patch("shutil.copy", side_effect=OSError("No space left on device")), \
         self.assertRaisesRegex(OSError, "Could not stage source .*No space"):
      dl.download("https://example.org/y.tar.gz", os.path.join(self.work, "src"), self.work)

  def test_a_cached_source_is_hardlinked_into_sourcedir(self):
    # A hardlink, not a copy: the staged file shares the cached file's inode
    # (so no second 4 GB on disk) and looks like a plain file to a build.
    def fetch(source, dest_dir, work_dir):
      with open(os.path.join(dest_dir, "z.tar.gz"), "w") as f:
        f.write("data")
    dest = os.path.join(self.work, "SOURCES", "pkg", "1", "x")
    with patch.dict(dl.DOWNLOAD_HANDLERS, {"https": fetch}):
      real = dl.download("https://example.org/z.tar.gz", dest, self.work)
    staged = os.path.join(dest, "z.tar.gz")
    self.assertTrue(os.path.exists(staged))
    self.assertEqual(os.stat(staged).st_ino, os.stat(real).st_ino)
    self.assertGreaterEqual(os.stat(staged).st_nlink, 2)

  def test_a_copy_failing_its_checksum_is_not_kept(self):
    import hashlib
    calls = []

    def fetch(source, dest_dir, work_dir):
      calls.append(source)
      with open(os.path.join(dest_dir, "x.tar.gz"), "w") as f:
        f.write("truncated" if len(calls) == 1 else "good")
    good = "sha256:" + hashlib.sha256(b"good").hexdigest()
    with patch.dict(dl.DOWNLOAD_HANDLERS, {"https": fetch}):
      with self.assertRaises(SystemExit):
        dl.download("https://example.org/x.tar.gz", None, self.work, checksum=good, enforce_mode="enforce")
      dl.download("https://example.org/x.tar.gz", None, self.work, checksum=good, enforce_mode="enforce")
      self.assertEqual(len(calls), 2)                    # fetched anew, now right
      with self.assertRaises(SystemExit):                # no checksum declared: kept
        dl.download("https://example.org/x.tar.gz", None, self.work, checksum=None, enforce_mode="enforce")
      dl.download("https://example.org/x.tar.gz", None, self.work, checksum=good, enforce_mode="enforce")
    self.assertEqual(len(calls), 2)



class UrllibTest(unittest.TestCase):
  def setUp(self):
    self.work = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.work)

  def test_a_url_with_a_login(self):
    import io
    seen = []

    def urlopen(req, *a, **kw):
      seen.append((req.full_url, req.get_header("Authorization")))
      return io.BytesIO(b"data")
    with patch("bits.build.download.urlopen", side_effect=urlopen):
      self.assertTrue(dl.download_urllib2("https://user:pw@example.org/x.tgz", self.work, self.work))
    self.assertEqual(seen, [("https://example.org/x.tgz", "Basic dXNlcjpwdw==")])


  def test_a_body_cut_short_is_not_kept(self):
    import io
    asked = []

    class Cut(io.BytesIO):
      headers = {"Content-Length": "10"}

    def urlopen(req, *a, **kw):
      asked.append(kw.get("timeout"))
      return Cut(b"only")
    with patch("bits.build.download.urlopen", side_effect=urlopen):
      self.assertFalse(dl.download_urllib2("https://example.org/x.tgz", self.work, self.work))
    self.assertEqual(os.listdir(self.work), [])          # no file, no .tmp left
    self.assertEqual(asked, [dl.URL_TIMEOUT])


class MalformedUrlTest(unittest.TestCase):
  """A source URL bits cannot use is an error for the user: one line at the
  top of bits, and still catchable as a ValueError."""

  def test_a_source_that_is_not_a_url(self):
    work = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, work, True)
    with self.assertRaises(dl.MalformedUrl) as raised:
      dl.download("not-a-url-1.0.tar.gz", None, work)
    self.assertIsInstance(raised.exception, BitsError)
    self.assertIsInstance(raised.exception, ValueError)
    self.assertEqual(raised.exception.message,
                     "The following url is malformed: not-a-url-1.0.tar.gz.")

  def test_a_url_that_lacks_a_parameter(self):
    with self.assertRaises(dl.MalformedUrl) as raised:
      dl.parse_url("git://example.org/x?a=1", required=["obj"])
    self.assertEqual(raised.exception.message,
                     "The following parameters are missing from url "
                     "git://example.org/x?a=1: ['obj']")


if __name__ == "__main__":
  unittest.main()


class GitUrlParameters(unittest.TestCase):
  """The parameters of a git source URL (parse_url, parse_git_url)."""

  def test_a_value_may_hold_an_equals_sign_and_amp_is_an_ampersand(self):
    _, _, args = dl.parse_url("git://example.org/x?obj=a=b/t&amp;export=e")
    self.assertEqual((args["obj"], args["export"]), ("a=b/t", "e"))

  def test_a_parameter_without_its_value_is_a_malformed_url(self):
    for url in ("git://example.org/x?obj", "git://example.org/x?obj=m/t&output"):
      with self.assertRaises(dl.MalformedUrl):
        dl.parse_git_url(url)
