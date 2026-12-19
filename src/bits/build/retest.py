# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""bits build --retest: after the build, each package named (not its dependencies) with
no test result, neither of this run nor kept in the store for its hash (test_results), has its
recipe run once more for its tests (build_template.sh's BITS_TEST_ONLY=1): built
into INSTALLROOT/<hash> against the installed dependencies, nothing packed,
installed or uploaded. A pass is kept as a build's; a failure is not, as it may
be the host's (the store keeps the first result for good)."""

import argparse
import json
import os
import shutil

from bits.cmd import credential_free_env, execute
from bits.errors import BitsError
from bits.log import banner, debug, info, warning
from bits.store.sync import binary_redistributable
from bits.utilities import call_ignoring_oserrors, cli_environment, is_virtual_package


def wanted(work_dir, specs, order, run_id, sync, architecture, skipped=()):
  """The packages of *order* to test again: tested neither here nor before, and with
  its dependencies here (one skipped, as the build needed it not, is not; theirs are
  installed with them)."""
  from bits.arch import effective_arch
  from bits.build.test_results import READ_ERRORS, summarize, take_stored
  out, down = [], False
  for p in order:
    spec = specs.get(p)
    if spec is None or is_virtual_package(spec) or spec.get("is_devel_pkg") or not binary_redistributable(spec):
      continue                         # never kept: they would be tested again every time
    deps = set(spec.get("requires", ())) | set(spec.get("build_requires", ()))   # what its build sources
    if "build_family" not in spec or p in skipped or deps & set(skipped):
      continue                         # not here, or a dependency not here to build it with
    if summarize(os.path.join(work_dir, "TESTS", p), run_id)["state"] != "not_run":
      continue
    if hasattr(sync, "get_key"):
      if down:
        continue                       # the store may have kept it: not built again for nothing
      try:
        if take_stored(work_dir, spec, sync, effective_arch(spec, architecture)):
          continue
      except BitsError as exc:
        down = True
        warning("the store's kept test results are not read (%s): only what it has not is tested again", exc)
        continue
      except READ_ERRORS as exc:       # a broken kept object: tested again
        debug("%s: its kept test results: %s", p, exc)
    out.append(p)
  return out


def retest(p, specs, args, cfg, sync_helper, main_package, raw_architecture, defaults_meta,
           cmake_prefix_env, work_dir):
  """Run package *p*'s recipe again for its tests, as its build would (its container or
  sandbox, its fetch cache): the exit code of its build script."""
  from bits.arch import effective_arch
  from bits.build import fetch_cache
  from bits.build.package import (make_own_paths, package_build_command, package_environment,
                                  prepare_build_script)
  one = argparse.Namespace(**vars(args))
  one.builders = 1                     # its sources checked out here, as one builder does
  spec = dict(specs[p], cachedTarball="")
  ours = dict(specs, **{p: spec})
  _cached, container_work_dir, _mode, script_dir, relocations = prepare_build_script(
      p, spec, ours, one, cfg, defaults_meta, sync_helper, work_dir, raw_architecture, "",
      cmake_prefix_env, {}, [])
  environment, bits_dir, cli_names, pkg_env = package_environment(
      spec, ours, one, cfg, sync_helper, main_package, raw_architecture, "", "", relocations)
  environment = list(environment) + [("BITS_TEST_ONLY", "1")]
  command = package_build_command(spec, ours, one, cfg, environment, pkg_env, cli_names, bits_dir,
                                  container_work_dir, script_dir)
  own = spec.get("_own_paths") or []   # --confine-work-dir
  if own:
    make_own_paths(own, os.path.abspath(args.workDir))
  cache = getattr(args, "fetchCache", "")
  if fetch_cache.enabled(spec, cache):
    fetch_cache.restore(spec, sync_helper, work_dir, cache, effective_arch(spec, args.architecture))
  env = None
  if not getattr(args, "docker", False):   # a native build: no tokens or keys, as run_build_command
    env = credential_free_env()
    env.update((n, os.environ[n]) for n in cli_environment(getattr(args, "environment", []))[1]
               if n in os.environ)
  try:
    return execute(command, printer=debug, env=env)
  finally:
    for path in own:                   # its mount points, left empty (rmdir: only those)
      call_ignoring_oserrors(os.rmdir, path)


def retest_missing(specs, order, args, cfg, sync_helper, main_package, raw_architecture,
                   defaults_meta, cmake_prefix_env, work_dir, skipped=()):
  """Test again, in *order*, the packages that have no test result (wanted). One whose
  recipe fails then has failed its tests; one that cannot be run again is said and
  left. Never fails the build."""
  from bits.arch import effective_arch
  from bits.build.test_results import mark_untested, store_result, summarize, write_file
  from bits.utilities import build_work_dir, remove_build_dirs
  if getattr(args, "onlyDeps", False):  # its help: with --only-deps, none is tested again
    return []
  todo = wanted(work_dir, specs, order, args.testRunId, sync_helper, args.architecture, skipped)
  if not todo:
    return []
  banner("Testing again %d package(s) with no test result: %s", len(todo), " ".join(todo))
  for p in todo:
    spec, test_dir = specs[p], os.path.join(work_dir, "TESTS", p)
    info("%s: testing (its recipe again, nothing installed)", p)
    try:
      err = retest(p, specs, args, cfg, sync_helper, main_package, raw_architecture, defaults_meta,
                   cmake_prefix_env, work_dir)
    except (Exception, SystemExit) as exc:  # pylint: disable=broad-except  -- the build is done: said, left
      warning("%s: could not be run again for its tests: %s", p, exc)
      continue
    log = os.path.join(build_work_dir(spec, args), "BUILD", spec["hash"], "log")
    if err:                            # it did not build again: its tests did not pass
      warning("%s: its recipe failed when run again for its tests (exit %s), log: %s", p, err, log)
      try:
        if os.path.islink(test_dir):   # its recipe's link: TESTS is bits', the result goes there
          os.unlink(test_dir)
        os.makedirs(test_dir, exist_ok=True)
        write_file(os.path.join(test_dir, "result.json"), json.dumps({"rc": int(err) or 1, "run": args.testRunId}))
      except OSError as exc:           # TESTS/<pkg> a link its recipe made: said, as never failing the build
        warning("%s: its failed tests are not recorded: %s", p, exc)
      shutil.rmtree(os.path.join(work_dir, "INSTALLROOT", spec["hash"]), ignore_errors=True)
      continue                         # its BUILD/<hash> stays, to see why
    mark_untested(work_dir, spec, args.testRunId)
    if summarize(test_dir, args.testRunId)["state"] in ("passed", "no_tests"):
      store_result(work_dir, spec, args.testRunId, sync_helper, effective_arch(spec, args.architecture))
    remove_build_dirs(spec, args, work_dir, build_work_dir(spec, args))
  return todo
