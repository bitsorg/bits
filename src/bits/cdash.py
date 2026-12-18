# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Submit a bits build to CDash (``bits build --cdash URL``), as lcgcmake's
``ctest_submit(PARTS Build Notes Upload Test)`` does: one build error per failed package
with its log excerpt, the failed packages' logs as uploaded files, the build manifest
as a note, and one test per package the manifest has built or taken from the store,
and per package failed, with its status and time. Off unless asked for; a failed
submission is only a warning."""

import base64
import calendar
import hashlib
import os
import platform
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape, quoteattr

from bits import __version__
from bits.build.reuse_report import OUTCOMES, summarize
from bits.log import info, warning

ATTEMPTS = 3
RETRY_DELAY = 5       # seconds between attempts
TIMEOUT = 30         # seconds per request
TIME_BUDGET = 120    # seconds for the whole submission: a CDash outage cannot hold bits
LOG_BYTES = 16 << 20    # what is uploaded of a failed package's log, from its end
UPLOAD_TOTAL = 64 << 20  # cap on the combined uploaded logs, so many failures do not OOM

_lock = threading.Lock()
_failures = []       # (package, version, log path or None, excerpt, started, ended, jobs)


def note_failure(package, version, log_path, excerpt, started=None, jobs=None):
  """Record a failed package for the end-of-run submission: *started* is when its build
  started (its spec's), *jobs* its $JOBS."""
  ended = time.time()
  with _lock:
    _failures.append((package, version, log_path, excerpt or "", started or ended, ended, jobs))


def _failure_text(excerpt, log):
  return ((excerpt + "\n" if excerpt else "")
          + ("See also\n  %s\n" % log if log else "No log: the build stopped before its recipe started.\n"))


def _text(s):
  """*s* as XML text: no terminal colours nor characters XML 1.0 forbids."""
  s = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", s)
  return escape(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]", "", s))


def _date(t):
  return time.strftime("%b %d %H:%M UTC", time.gmtime(t))


def _log_name(package, version):
  return "%s-%s-build.log" % (package, version)


def _site_open(site, build_name, stamp, full=False):
  attrs = [("BuildName", build_name), ("BuildStamp", stamp), ("Name", site),
           ("Generator", "bits-%s" % (__version__ or "unknown"))]
  if full:
    attrs += [("OSName", platform.system()), ("Hostname", socket.gethostname()),
              ("OSRelease", platform.release()), ("OSVersion", platform.version()),
              ("OSPlatform", platform.machine())]
  return ('<?xml version="1.0" encoding="UTF-8"?>\n<Site %s>\n'
          % " ".join("%s=%s" % (k, quoteattr(v)) for k, v in attrs))


def build_xml(site, build_name, stamp, command, started, ended, failures, stop_reason=None):
  """Build.xml: an error per failed package, or one saying why bits stopped."""
  errors = [("BUILD FAILED: %s@%s" % (p, v), _failure_text(excerpt, log))
            for p, v, log, excerpt, *_ in failures]
  if stop_reason:
    errors.append((stop_reason, ""))
  out = [_site_open(site, build_name, stamp, full=True), "\t<Build>\n",
         "\t\t<StartDateTime>%s</StartDateTime>\n" % _date(started),
         "\t\t<StartBuildTime>%d</StartBuildTime>\n" % started,
         "\t\t<BuildCommand>%s</BuildCommand>\n" % _text(command)]
  for n, (text, post) in enumerate(errors, 1):
    out.append("\t\t<Error>\n\t\t\t<BuildLogLine>%d</BuildLogLine>\n\t\t\t<Text>%s</Text>\n"
               "\t\t\t<PreContext></PreContext>\n\t\t\t<PostContext>%s</PostContext>\n"
               "\t\t\t<RepeatCount>0</RepeatCount>\n\t\t</Error>\n" % (n, _text(text), _text(post)))
  out += ["\t\t<EndDateTime>%s</EndDateTime>\n" % _date(ended),
          "\t\t<EndBuildTime>%d</EndBuildTime>\n" % ended,
          "\t\t<ElapsedMinutes>%.1f</ElapsedMinutes>\n" % ((ended - started) / 60.0),
          "\t</Build>\n</Site>\n"]
  return "".join(out).encode("utf-8")


def _measurement(name, kind, value):
  return ('\t\t\t\t<NamedMeasurement type="%s" name=%s><Value>%s</Value></NamedMeasurement>\n'
          % (kind, quoteattr(name), _text(str(value))))


def _epoch(iso):
  try:
    return calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ"))
  except (TypeError, ValueError):
    return None


def results(entries, failures):
  """The tests: each package of the manifest *entries* built or taken from the store,
  as the end-of-run reuse summary groups them, labelled with its outcome, and each
  package of *failures*. Each is (package, version, status, started, ended, label,
  output, jobs)."""
  groups = summarize(entries)
  out = []
  for outcome in ("built_from_source", "from_store"):
    for e in groups.get(outcome) or ():
      ended = _epoch(e.get("completed_at")) or 0
      started = _epoch(e.get("started_at")) or ended
      output = dict(OUTCOMES)[outcome] + (": %s" % e["rebuilt_because"]
                                          if e.get("rebuilt_because") else "")
      out.append((e.get("package", "?"), e.get("version", ""), "passed", started, ended,
                  outcome, output, e.get("jobs")))
  for p, v, log, excerpt, started, ended, jobs in failures:
    out.append((p, v, "failed", started, ended, None, _failure_text(excerpt, log), jobs))
  return out


def test_xml(site, build_name, stamp, results, started, ended):
  """Test.xml: a test per package of *results*, named after it (with @version when
  a package is there twice), passed or failed, with its time and output."""
  results = sorted(results, key=lambda r: r[3])
  twice = {r[0] for r in results if sum(1 for o in results if o[0] == r[0]) > 1}
  names = [p + ("@" + v if p in twice else "") for p, v, *_ in results]
  out = [_site_open(site, build_name, stamp), "\t<Testing>\n",
         "\t\t<StartDateTime>%s</StartDateTime>\n" % _date(started),
         "\t\t<StartTestTime>%d</StartTestTime>\n" % started, "\t\t<TestList>\n"]
  out += ["\t\t\t<Test>./%s</Test>\n" % _text(n) for n in names]
  out.append("\t\t</TestList>\n")
  for name, (p, v, status, t0, t1, label, output, jobs) in zip(names, results):
    out += ["\t\t<Test Status=%s>\n" % quoteattr(status),
            "\t\t\t<Name>%s</Name>\n\t\t\t<Path>.</Path>\n" % _text(name),
            "\t\t\t<FullName>./%s</FullName>\n" % _text(name),
            "\t\t\t<FullCommandLine></FullCommandLine>\n\t\t\t<Results>\n",
            _measurement("Execution Time", "numeric/double", "%.0f" % max(0, t1 - t0)),
            _measurement("Completion Status", "text/string",
                         "Completed" if status == "passed" else "Failed"),
            _measurement("Start Time", "text/string", _date(t0)),
            _measurement("Version", "text/string", v)]
    if jobs:
      out.append(_measurement("Processors", "numeric/double", jobs))
    out += ["\t\t\t\t<Measurement>\n\t\t\t\t\t<Value>%s</Value>\n\t\t\t\t</Measurement>\n"
            % _text(output), "\t\t\t</Results>\n"]
    if label:
      out.append("\t\t\t<Labels>\n\t\t\t\t<Label>%s</Label>\n\t\t\t</Labels>\n" % _text(label))
    out.append("\t\t</Test>\n")
  out += ["\t\t<EndDateTime>%s</EndDateTime>\n" % _date(ended),
          "\t\t<EndTestTime>%d</EndTestTime>\n" % ended,
          "\t\t<ElapsedMinutes>%.1f</ElapsedMinutes>\n" % ((ended - started) / 60.0),
          "\t</Testing>\n</Site>\n"]
  return "".join(out).encode("utf-8")


def notes_xml(site, build_name, stamp, notes, now):
  """Notes.xml: each (name, text) of *notes*."""
  out = [_site_open(site, build_name, stamp), "\t<Notes>\n"]
  for name, text in notes:
    out.append("\t\t<Note Name=%s>\n\t\t\t<Time>%d</Time>\n\t\t\t<DateTime>%s</DateTime>\n"
               "\t\t\t<Text>%s</Text>\n\t\t</Note>\n" % (quoteattr(name), now, _date(now), _text(text)))
  out.append("\t</Notes>\n</Site>\n")
  return "".join(out).encode("utf-8")


def upload_xml(site, build_name, stamp, files, now):
  """Upload.xml: each (name, bytes) of *files*, base64."""
  out = [_site_open(site, build_name, stamp), "\t<Upload>\n\t\t<Time>%d</Time>\n" % now]
  for name, data in files:
    out.append('\t\t<File filename=%s>\n\t\t\t<Content encoding="base64">%s</Content>\n\t\t</File>\n'
               % (quoteattr(name), base64.b64encode(data).decode("ascii")))
  out.append("\t</Upload>\n</Site>\n")
  return "".join(out).encode("utf-8")


def done_xml(now):
  return ('<?xml version="1.0" encoding="UTF-8"?>\n<Done>\n\t<buildId></buildId>\n'
          "\t<time>%d</time>\n</Done>\n" % now).encode("utf-8")


def _log_end(path):
  """The last LOG_BYTES of the file at *path*."""
  with open(path, "rb") as f:
    f.seek(max(0, f.seek(0, os.SEEK_END) - LOG_BYTES))
    return f.read()


def _redact(url):
  """*url* without its query, so a token in submit.php?... stays out of the logs.
  Never raises and never falls back to the raw URL: this runs inside a log call on
  the build's never-fail path, and the query is exactly what must not leak."""
  try:
    p = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, "", ""))
  except Exception:  # pylint: disable=broad-except
    return "the CDash URL"


def _md5(body):
  """The MD5 CDash checks a part by; not for security, so allowed on a FIPS host."""
  try:
    return hashlib.md5(body, usedforsecurity=False).hexdigest()
  except TypeError:                     # Python 3.8: no usedforsecurity
    return hashlib.md5(body).hexdigest()


def put(url, site, build_name, stamp, part, body, deadline=None):
  """PUT one part (Build, Notes, …) to CDash's submit.php at *url*, as ctest does.
  Raises RuntimeError after ATTEMPTS tries, or once *deadline* (a time.monotonic()
  value) has passed, so an outage cannot hold the build past the time budget."""
  query = urllib.parse.urlencode({
    "FileName": "%s___%s___%s___XML___%s.xml" % (site, build_name, stamp, part),
    "build": build_name, "site": site, "stamp": stamp,
    "MD5": _md5(body)})
  req = urllib.request.Request(url + ("&" if "?" in url else "?") + query, data=body,
                               method="PUT", headers={"Content-Type": "text/xml"})
  why = ""
  for attempt in range(ATTEMPTS):
    remaining = None if deadline is None else deadline - time.monotonic()
    if remaining is not None and remaining <= 0:
      why = why or "the submission time budget ran out"
      break
    if attempt:
      time.sleep(min(RETRY_DELAY, remaining) if remaining is not None else RETRY_DELAY)
      remaining = None if deadline is None else deadline - time.monotonic()
      if remaining is not None and remaining <= 0:
        why = why or "the submission time budget ran out"
        break
    try:
      with urllib.request.urlopen(req, timeout=TIMEOUT if remaining is None else min(TIMEOUT, remaining)) as resp:
        reply = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
      why = "HTTP %d %s" % (exc.code, exc.reason)
      if exc.code < 500:
        break
      continue
    except (OSError, ValueError) as exc:
      why = str(exc)
      continue
    if "<status>OK</status>" in reply:
      return
    m = re.search(r"<message>(.*?)</message>", reply, re.S)
    raise RuntimeError("CDash refused %s.xml: %s" % (part, (m.group(1).strip() if m else reply[:200]) or "no reason given"))
  raise RuntimeError("could not send %s.xml: %s" % (part, why))


def _stop_reason(error):
  if isinstance(error, SystemExit):
    return "bits build stopped (exit %s)" % error.code
  return "bits build stopped: %s%s" % (type(error).__name__, ": %s" % error if str(error) else "")


def submit(args, started, error=None):
  """Submit this run to CDash when --cdash was given: on success, a failure, or an
  error that stopped bits (*error*). Never raises."""
  url = getattr(args, "cdash", None)
  if (not url or getattr(args, "dryRun", False) or isinstance(error, KeyboardInterrupt)
      or (isinstance(error, SystemExit) and error.code in (0, None))):
    return
  try:
    packages = list(getattr(args, "pkgname", None) or [])
    defaults = list(getattr(args, "defaults", None) or [])
    arch = getattr(args, "architecture", "") or ""
    build_name = getattr(args, "cdashBuildName", None) or "-".join(
      x for x in ("+".join(packages), "_".join(defaults), arch) if x)
    site = socket.gethostname()
    group = getattr(args, "cdashGroup", None) or "Experimental"
    stamp = time.strftime("%Y%m%d-%H%M", time.gmtime(started)) + "-" + group
    command = " ".join(["bits build", "--defaults", "::".join(defaults), "-a", arch] + packages)
    ended = time.time()
    with _lock:
      failures = list(_failures)
    if error is None:
      stop = None
    elif isinstance(error, SystemExit):
      # The normal exit on a package failure is not a separate reason; a stop
      # before any package failed still needs saying.
      stop = None if failures else _stop_reason(error)
    else:
      stop = _stop_reason(error)   # a real exception: keep it even when packages also failed
    parts = [("Build", build_xml(site, build_name, stamp, command, started, ended, failures, stop))]
    manifest = getattr(args, "manifest", None)
    if manifest is not None and os.path.isfile(manifest.path):
      with open(manifest.path, encoding="utf-8", errors="replace") as f:
        parts.append(("Notes", notes_xml(site, build_name, stamp, [(manifest.path, f.read())], ended)))
    files, total, omitted = [], 0, 0
    for p, v, log, *_ in failures:
      if not log:
        continue
      try:
        data = _log_end(log)
      except OSError as exc:
        warning("CDash: not uploading the log of %s: %s", p, exc)
        continue
      if total + len(data) > UPLOAD_TOTAL:
        omitted += 1
        continue
      total += len(data)
      files.append((_log_name(p, v), data))
    if omitted:
      warning("CDash: %d failed package log(s) not uploaded (over the %d MiB total cap)",
              omitted, UPLOAD_TOTAL >> 20)
    if files:
      parts.append(("Upload", upload_xml(site, build_name, stamp, files, ended)))
    tests = results(manifest.packages() if manifest is not None else (), failures)
    if tests:
      parts.append(("Test", test_xml(site, build_name, stamp, tests, started, ended)))
    parts.append(("Done", done_xml(ended)))
    deadline = time.monotonic() + TIME_BUDGET
    for part, body in parts:
      put(url, site, build_name, stamp, part, body, deadline=deadline)
    info("CDash: submitted build %s (site %s, group %s) to %s", build_name, site, group, _redact(url))
  except Exception as exc:  # pylint: disable=broad-except  # a report never fails the build
    warning("CDash: could not submit the build to %s: %s", _redact(url), exc)
