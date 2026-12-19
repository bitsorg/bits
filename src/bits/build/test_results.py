# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The results of the packages' tests (bits build --run-tests): read what
bits-recipe-tools' TestRecipe left in <work dir>/TESTS/<pkg>, sum up its JUnit
file and write summary.json there (in a summary of the run, only for a
package built); then one summary of the run, TESTS/summary.json, for CI. A
package's results are also kept in the store, by its hash (store_result), and
taken from there for one the run did not test (take_stored).
Never raises: a summary is not worth failing a build for."""

import io
import json
import os
import secrets
import shutil
import tarfile
import threading
import xml.etree.ElementTree as ET
import zlib

from bits.errors import BitsError
from bits.log import banner, warning

MAX_NAMES = 50
KEPT = ("result.json", "junit.xml", "test.log")   # what TestRecipe writes
MAX_KEPT = 4 << 20                                 # of each, its end: the store's copy is public
MAX_MEMBERS = 8                                    # in a kept tar: a few more than kept is not a build's
# What a read of a broken kept object raises (take_stored): it is then none.
READ_ERRORS = (OSError, EOFError, zlib.error, tarfile.TarError, AttributeError, TypeError, ValueError,
               RecursionError, MemoryError, OverflowError)


def tested(args, package):
  """Whether *package*'s tests run in this build: --run-tests, and --test-packages
  (when given) names it."""
  wanted = getattr(args, "testPackages", None)
  return bool(getattr(args, "runTests", False)) and (not wanted or package in wanted)


def unknown_test_packages(args, specs):
  """The --test-packages names that are no package of this build: tested, none would
  run and the summary would say passed."""
  return sorted(set(getattr(args, "testPackages", None) or ()) - set(specs))


def store_key(arch, pkg_hash):
  """Where a package's results are kept: beside the manifests, as pip pins are, not
  in its store folder (bits-store keeps one object there; tools glob it)."""
  return "MANIFESTS/tests/%s/%s/%s.tar.gz" % (arch, pkg_hash[:2], pkg_hash)


def write_file(path, text):
  """*text* as file *path*, put in place by a rename: a link a recipe left there (TESTS/<pkg>
  is its own) is replaced, never followed; OSError when its directory is itself a link."""
  if os.path.islink(os.path.dirname(path)):
    raise OSError("%s is a link: nothing written through it" % os.path.dirname(path))
  tmp = os.path.join(os.path.dirname(path), ".tmp-" + secrets.token_hex(8))
  fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)   # O_EXCL: never through a link
  try:
    with os.fdopen(fd, "w") as fh:
      fh.write(text)
    os.replace(tmp, path)
    tmp = None
  finally:
    if tmp:
      try:
        os.remove(tmp)
      except OSError:
        pass


def summarize(test_dir, run_id):
  """{state, rc, tests, failed, skipped, failed_tests}; state is passed,
  failed, no_tests, or not_run (no result from this run: the package was
  not rebuilt, or its recipe does not use bits-recipe-tools)."""
  s = {"state": "not_run", "rc": None, "tests": 0, "failed": 0, "skipped": 0, "failed_tests": []}
  try:
    with open(os.path.join(test_dir, "result.json")) as fh:
      result = json.load(fh)
  except (OSError, ValueError, RecursionError):
    return s
  if not isinstance(result, dict) or result.get("run") != run_id:
    return s
  try:
    s["rc"] = int(result.get("rc", 1))
  except (TypeError, ValueError, OverflowError):            # 1e400 is valid JSON
    s["rc"] = 1                                            # not an exit code: not a pass
  junit = os.path.join(test_dir, "junit.xml")
  if os.path.isfile(junit):
    try:
      root = ET.parse(junit).getroot()
      for suite in [root] if root.tag == "testsuite" else root.iter("testsuite"):
        s["tests"] += int(suite.get("tests", 0))
        s["failed"] += int(suite.get("failures", 0)) + int(suite.get("errors", 0))
        s["skipped"] += int(suite.get("skipped", suite.get("disabled", 0)) or 0)
      # A test whose executable is missing is status="notrun" with a <skipped>
      # child, and ctest counts it in the suite's skipped rather than its
      # failures -- while its own exit code calls it a failure. Follow the exit
      # code, or a suite that never ran reads as rc=8 with nothing failing.
      notrun = [c.get("name", "?") for c in root.iter("testcase")
                if (c.get("status") or "").lower() == "notrun"]
      s["failed"] += len(notrun)
      s["skipped"] = max(0, s["skipped"] - len(notrun))
      s["failed_tests"] = ([c.get("name", "?") for c in root.iter("testcase")
                            if c.find("failure") is not None or c.find("error") is not None]
                           + notrun)[:MAX_NAMES]
    except (ET.ParseError, ValueError) as exc:
      warning("cannot read %s: %s", junit, exc)
  s["state"] = "failed" if s["rc"] else ("passed" if s["tests"] else "no_tests")
  return s


def report_tests(work_dir, spec, run_id, quiet=False):
  package = spec["package"]
  test_dir = os.path.join(work_dir, "TESTS", package)
  try:
    s = summarize(test_dir, run_id)
    s.update(package=package, version=spec.get("version", ""), revision=spec.get("revision", ""),
             hash=spec.get("hash", ""), log=os.path.join(test_dir, "test.log"))
    if quiet:
      if s["state"] == "not_run":
        return s                       # a package not built: nothing of it to keep
    elif s["state"] == "not_run":
      banner("Tests of %s: not run (not rebuilt in this run, or its recipe does not "
             "use bits-recipe-tools)", package)
    else:
      counts = ", %d tests, %d failed, %d skipped" % (s["tests"], s["failed"], s["skipped"]) \
          if s["tests"] else ""
      banner("Tests of %s: %s%s\n  log: %s", package,
             "FAILED (exit %d)" % s["rc"] if s["state"] == "failed" else s["state"].replace("_", " "),
             counts, s["log"])
    os.makedirs(test_dir, exist_ok=True)
    try:
      write_file(os.path.join(test_dir, "summary.json"), json.dumps(s, indent=1))
    except OSError as exc:             # TESTS/<pkg> a link: not kept there, still the run's
      warning("%s: its tests' summary is not written: %s", package, exc)
    return s
  except Exception as exc:   # never fail a finished build over its test summary
    warning("could not summarise the tests of %s: %s", package, exc)
    return None


def forget_summary(work_dir):
  """Remove the run's summary of an earlier run of this job (BITS_JOB_ID), so that one
  that dies leaves none; another job's, of the same work dir, is that job's (CI reads it)."""
  path = os.path.join(work_dir, "TESTS", "summary.json")
  try:
    with open(path) as fh:
      job = json.load(fh).get("job", "")
  except (OSError, ValueError, AttributeError, RecursionError):
    job = ""
  if job and job != os.environ.get("BITS_JOB_ID", ""):
    return
  try:
    os.remove(path)
  except FileNotFoundError:
    pass
  except OSError as exc:
    warning("could not remove the summary of earlier tests: %s", exc)


def take_stored(work_dir, spec, sync, arch):
  """*spec*'s results as a build that tested it kept them (store_result), put in
  TESTS/<pkg> and summed up (reused: true); None when the store has none, or a failure."""
  data = sync.get_key(store_key(arch, spec["hash"]))
  if not data or len(data) > len(KEPT) * MAX_KEPT:         # none, or not what a build keeps
    return None
  z = zlib.decompressobj(16 + zlib.MAX_WBITS)               # gzip, unpacked no larger than a build keeps
  raw = z.decompress(data, len(KEPT) * MAX_KEPT + (64 << 10))
  if z.unconsumed_tail:
    return None
  files = {}
  with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
    for i, m in enumerate(tar):                          # tarfile keeps each member's header
      if i >= MAX_MEMBERS:
        return None
      if m.isfile() and m.name in KEPT and m.size <= MAX_KEPT:   # its files only, never a link
        files[m.name] = tar.extractfile(m).read()
  run = json.loads(files.get("result.json") or "null")    # read before anything is written
  if not (isinstance(run, dict) and isinstance(run.get("run"), str)) or run.get("rc") != 0:
    return None                                          # a failure, as older bits kept: tested again
  test_dir = os.path.join(work_dir, "TESTS", spec["package"])
  shutil.rmtree(test_dir, ignore_errors=True)
  os.makedirs(test_dir)
  for name, content in files.items():
    with open(os.path.join(test_dir, name), "wb") as fh:
      fh.write(content)
  return dict(summarize(test_dir, run["run"]), reused=True)


def _stored(work_dir, specs, got, sync, architecture):
  """*got*'s packages not tested in this run, with the results kept for their hash."""
  from concurrent.futures import ThreadPoolExecutor
  from bits.arch import effective_arch
  todo = [r for r in got if r["state"] == "not_run"]
  if not (todo and hasattr(sync, "get_key")):
    return
  down = threading.Event()                               # a store that does not answer: asked once
  def take(r):
    spec = specs[r["package"]]
    if down.is_set():
      return None
    try:
      s = take_stored(work_dir, spec, sync, effective_arch(spec, architecture))
      if s:
        s = dict(r, **s)
        write_file(os.path.join(work_dir, "TESTS", r["package"], "summary.json"), json.dumps(s, indent=1))
      return s
    except BitsError as exc:
      down.set()
      warning("the store's kept test results are not read: %s", exc)
    except READ_ERRORS as exc:
      warning("%s: its kept test results could not be read: %s", r["package"], exc)
    return None
  with ThreadPoolExecutor(8) as pool:                    # a request each: many packages
    for r, s in zip(todo, list(pool.map(take, todo))):
      if s:
        r.update(s)


def report_all(work_dir, specs, packages, run_id, sync=None, architecture=""):
  """Each of *packages*' result (report_tests; one not tested here: the results kept
  for its hash, through *sync*), and the run's in TESTS/summary.json: failed when one
  failed, else passed (no tests, or not run, is not a failure)."""
  try:
    got = [r for r in (report_tests(work_dir, specs[p], run_id, quiet=True) for p in packages if p in specs) if r]
    _stored(work_dir, specs, got, sync, architecture)
    count = lambda state: sum(r["state"] == state for r in got)  # noqa: E731
    failed = [r for r in got if r["state"] == "failed"]
    banner("Tests: %d passed, %d failed, %d with no tests (%d of these as an earlier build kept them), "
           "%d not run (not rebuilt and none kept, or not using bits-recipe-tools)%s", count("passed"),
           len(failed), count("no_tests"), sum(bool(r.get("reused")) for r in got), count("not_run"),
           "".join("\n  %s FAILED (exit %d)%s, log: %s" % (r["package"], r["rc"], " (kept)" if r.get("reused") else "",
                                                          r["log"]) for r in failed))
    s = {"state": "failed" if failed else "passed", "run": run_id, "packages": got,
         "job": os.environ.get("BITS_JOB_ID", "")}   # a CI job's (several share a work dir)
    os.makedirs(os.path.join(work_dir, "TESTS"), exist_ok=True)
    write_file(os.path.join(work_dir, "TESTS", "summary.json"), json.dumps(s, indent=1))   # CI reads it whole
    return s
  except (OSError, KeyError, TypeError, ValueError) as exc:   # never fail a finished build over it
    warning("could not summarise the tests: %s", exc)
    return None


def _run_start(run_id):
  """When run *run_id* ("<seconds>-<pid>", as bits makes it) started, or None."""
  try:
    return int(run_id.split("-", 1)[0])
  except (AttributeError, ValueError):
    return None


def mark_untested(work_dir, spec, run_id):
  """A package built with tests whose recipe left no result of this run (it does
  not use bits-recipe-tools' TestRecipe): it has none, as a result of this run, so
  it is kept as such and not tested again for nothing. True when marked."""
  test_dir = os.path.join(work_dir, "TESTS", spec["package"])
  result, start = os.path.join(test_dir, "result.json"), _run_start(run_id)
  try:
    if summarize(test_dir, run_id)["state"] != "not_run":
      return False
    if start is not None and os.path.exists(result) and os.path.getmtime(result) >= start:
      return False                                       # another run's of the same work dir, meanwhile
    shutil.rmtree(test_dir, ignore_errors=True)          # an earlier run's, if any
    os.makedirs(test_dir)
    with open(os.path.join(test_dir, "result.json"), "w") as fh:
      json.dump({"rc": 0, "run": run_id, "tests": "none"}, fh)
    return True
  except OSError as exc:
    warning("%s: not recorded as having no tests: %s", spec["package"], exc)
    return False


def store_result(work_dir, spec, run_id, sync, arch):
  """This run's results of *spec*'s tests, as a tar in a bits-store (store_key): True
  when stored; False when none ran or they failed (tested again next time), the store
  keeps none (not a bits-store, or read only), has them already (the first stays), or
  the package may not be shown to all (MANIFESTS can be read by anyone)."""
  from bits.store.sync import binary_redistributable
  if not (getattr(sync, "write_store", "") and hasattr(sync, "put_key")) or not binary_redistributable(spec):
    return False
  test_dir = os.path.join(work_dir, "TESTS", spec["package"])
  buf = io.BytesIO()
  try:
    s = summarize(test_dir, run_id)
    if s["state"] not in ("passed", "no_tests"):
      return False
    if os.path.islink(test_dir) or os.path.islink(os.path.join(test_dir, "result.json")):
      return False                                         # a link: nothing of it to keep
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
      for name in KEPT:
        path = os.path.join(test_dir, name)
        if os.path.isfile(path) and not os.path.islink(path):   # a file, never a link
          with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - MAX_KEPT))   # a long log: its end
            data = fh.read()
          if name == "junit.xml" and os.path.getsize(path) > MAX_KEPT:   # its end is no XML: its counts
            data = ('<testsuite tests="%d" failures="%d" errors="0" skipped="%d"/>\n'
                    % (s["tests"], s["failed"], s["skipped"])).encode()
          info = tarfile.TarInfo(name)
          info.size = len(data)
          tar.addfile(info, io.BytesIO(data))
    return bool(sync.put_key(store_key(arch, spec["hash"]), buf.getvalue(),
                             expire_days=spec.get("store_expire_days")))   # a nightly's go with it
  except (OSError, tarfile.TarError, BitsError, AttributeError, TypeError, ValueError) as exc:   # an aid only
    warning("%s: its test results are not kept in the store: %s", spec["package"], exc)
    return False
