# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""What one package is built with: its environment, the command that runs its
build script, and the script itself."""

import json
import os
import re
import socket
from os import makedirs
from os.path import abspath, basename, dirname, join, realpath, relpath
from shlex import quote

from bits import __version__, paths
from bits.build import crates_registry, fetch_cache, pip_pins, pypi_index
from bits.arch import effective_arch
from bits.build.checksums import _download_time_mode
from bits.checksum import (
    enforcement_mode as checksum_enforcement_mode, parse_entry as parse_checksum_entry)
from bits.cmd import BASH
from bits.container_engine import engine as container_engine
from bits.build.initdotsh import generate_initdotsh
from bits.log import die_on_error
from bits.manifest import pip_recipe
from bits.build.scheduling.memory import effective_jobs
from bits.build.sandbox import container_without_network, without_network, wrap_build_command
from bits.build.test_results import tested
from bits.utilities import (
    _pkg_install_path, build_work_dir, call_ignoring_oserrors, cli_environment, hook_names,
    short_commit_hash, ver_rev)
from bits.build.workarea import checkout_sources


def write_all(fn, txt) -> None:
  with open(fn, "w") as f:
    f.write(txt)


# Copyleft licenses carry a corresponding-source obligation when their binaries
# are redistributed, so a package under one of these gets a NOTICE that points at
# the exact source it was built from. Base id matched for "<id> WITH <exception>".
_COPYLEFT_LICENSES = frozenset({
    "GPL-2.0-only", "GPL-2.0-or-later", "GPL-3.0-only", "GPL-3.0-or-later",
    "LGPL-2.1-only", "LGPL-2.1-or-later", "LGPL-3.0-only", "LGPL-3.0-or-later",
    "AGPL-3.0-only", "AGPL-3.0-or-later", "MPL-2.0", "EPL-2.0", "CDDL-1.0",
})


def _is_copyleft(license_id):
  lic = (license_id or "").strip()
  return lic in _COPYLEFT_LICENSES or lic.split(" WITH ")[0].strip() in _COPYLEFT_LICENSES


def _notice_text(spec):
  """The per-package NOTICE body, or "" when none is warranted.

  Written "when necessary": a package gets a NOTICE only if it declares an
  ``acknowledgment`` (a permissive license that requires attribution) or its
  license is copyleft (source-provision obligation). Otherwise upstream's own
  LICENSE/COPYING files in the tree already suffice and no NOTICE is added.
  """
  lic = (spec.get("license") or "").strip()
  ack = (spec.get("acknowledgment") or spec.get("acknowledgement") or "").strip()
  copyleft = _is_copyleft(lic)
  if not ack and not copyleft:
    return ""
  lines = [("%s %s" % (spec.get("package", ""), spec.get("version", ""))).strip()]
  if lic:
    lines.append("License: %s" % lic)
  if ack:
    lines += ["", ack]
  if copyleft:
    lines += ["", "This component is copyleft-licensed. The corresponding source "
                  "for the exact version built is available at:"]
    listed = False
    try:
      from bits.checksum import parse_entry
    except ImportError:
      parse_entry = None
    for s in spec.get("sources") or []:
      if isinstance(s, str):
        url = parse_entry(s)[0] if parse_entry else s
        if url:
          lines.append("  %s" % url)
          listed = True
    if spec.get("source") and spec.get("tag"):
      lines.append("  git: %s @ %s" % (spec["source"], spec["tag"]))
      listed = True
    if not listed:
      lines.append("  (see the source: field of this package's recipe)")
  return "\n".join(lines).rstrip() + "\n"


def _notice_block(spec):
  """Shell that writes ``$INSTALLROOT/NOTICE``, or "" when no NOTICE is needed.

  A quoted here-doc (``<<\\TERM``) so the body is emitted verbatim with no shell
  expansion (safe for arbitrary URLs/text); the fixed terminator is defused if it
  ever appears in the body.
  """
  text = _notice_text(spec)
  if not text:
    return ""
  term = "BITS_NOTICE_EOF"
  body = text.replace(term, term + "_")
  return 'cat > "$INSTALLROOT/NOTICE" <<\\%s\n%s%s\n' % (term, body, term)


def create_provenance_info(package, specs, args):
  """Return a metadata record for storage in the package's install directory."""

  def spec_info(spec):
    return {
      "name": spec["package"],
      "pkg_family": spec.get("pkg_family", ""),
      # Where the package really lives: "share" for noarch recipes, the neutral
      # toolchain arch for own_hash packages, else the build arch (same name as
      # in the manifests). The top-level "architecture" stays the build arch.
      "effective_architecture": effective_arch(spec, args.architecture),
      "tag": spec.get("tag"),
      "source": spec.get("source"),
      "version": spec["version"],
      "revision": spec["revision"],
      "hash": spec["hash"],
    }

  def dependency_list(key):
    deps = specs[package].get(key, ())

    # Recursive closures are sets. Stabilize serialization without changing
    # execution order or the declaration order of direct dependencies.
    if key in ("full_build_requires", "full_runtime_requires"):
      deps = sorted(deps)
    return [spec_info(specs[dep]) for dep in deps]

  # Additive provenance: build_id / abi_tag / reuse_policy + a repro
  # block. Never enters the package hash and never alters behaviour (the simple
  # aliBuild case is unaffected); all reads are defensive so a minimal build
  # still produces a record. Stage 0: reuse_policy is always "strict" and
  # provenance "pure" (relaxed reuse, which sets "loose", lands in a later stage).
  from bits.provenance import (
    compute_build_id, compute_abi_tag, recipe_tools_ref,
  )

  # Contagious provenance: a build is "loose" when its closure decoupled a
  # dependency via untracked_requires — this package, or one below it, was hashed
  # as if that dependency never changed, so its identity no longer certifies its
  # full input closure. (Relaxed --reuse-from builds are kept non-publishable by
  # the reuse-policy publish guard, so they never reach a published record.)
  def _closure_untracked():
    if specs[package].get("untracked_requires"):
      return True
    for _key in ("full_build_requires", "full_runtime_requires"):
      for _dep in specs[package].get(_key, ()):
        _ds = specs.get(_dep)
        if isinstance(_ds, dict) and _ds.get("untracked_requires"):
          return True
    return False
  _untracked = list(specs[package].get("untracked_requires", ()))
  if specs[package].get("own_hash"):
    # own_hash deliberately excludes the merged defaults-release from the identity
    # hash, so the record must NOT claim to certify the full closure.
    # Record it honestly and list the excluded dep. Distinct from "loose" (a user
    # decoupling a linked dep) and NOT contagious: consumers fold the package's
    # stable hash and certify their own closure. Recorded only; spec not mutated.
    if "defaults-release" not in _untracked:
      _untracked = _untracked + ["defaults-release"]
    _provenance = "own_hash"
  else:
    _provenance = "loose" if _closure_untracked() else "pure"
  if (getattr(args, "symlinkPackagesFrom", None)
      and getattr(args, "symlinkPolicy", "strict") == "relaxed"):
    _provenance = "loose"
  from bits.deps import deps_graph
  from bits.build.epoch import BUILD_EPOCH

  record = {
    "comment": args.annotate.get(package),
    "bits_version": __version__,
    "build_epoch": BUILD_EPOCH,
    "dist": {
      "commit": os.environ["BITS_DIST_HASH"],
    },
    "architecture": args.architecture,
    "effective_architecture": effective_arch(specs[package], args.architecture),
    "defaults": args.defaults,
    "build_id": compute_build_id(specs, args),
    "abi_tag": compute_abi_tag(args),
    # The resolved CVMFS layout (install/module/views dirs), so publish and the
    # view client read the three tree paths from here, not by reloading defaults.
    # None when the profile declares no layout (additive; never hashed).
    "cvmfs_layout": getattr(args, "cvmfsLayout", None),
    # The group's CVMFS path templates (system.cvmfs_path_template / _modules_ /
    # _shared_), so the publish pipeline resolves the final path from the group's
    # own declaration instead of re-defining it. None when undeclared (additive;
    # never hashed — declared under system:, which is not part of any pkg hash).
    "cvmfs_templates": getattr(args, "cvmfsTemplates", None),
    "reuse_policy": getattr(args, "reusePolicy", "strict") or "strict",
    "symlink_policy": getattr(args, "symlinkPolicy", "strict"),
    "provenance": _provenance,
    # Dependencies this package linked but excluded from its identity hash.
    "untracked_requires": _untracked,
    "repro": {
      "dist_commit": os.environ.get("BITS_DIST_HASH"),
      "recipe_tools": recipe_tools_ref(specs),
      "defaults": args.defaults,
    },
    "package": dict(spec_info(specs[package]),
                    **{k: specs[package][k] for k in ("license", "description", "url", "homepage")
                       if isinstance(specs[package].get(k), str) and specs[package][k].strip()}),
    # What went into the hash, and where the recipe came from: for `bits status --why`.
    "hash_inputs": specs[package].get("hash_inputs"),
    "recipe_source": specs[package].get("recipe_source"),
    "dependencies": {
      "direct": {
        "build": dependency_list("build_requires"),
        "runtime": dependency_list("runtime_requires"),
      },
      "recursive": {  # includes direct deps and deps' deps
        "build": dependency_list("full_build_requires"),
        "runtime": dependency_list("full_runtime_requires"),
      },
    },
    "dependency_graph": deps_graph(specs, package, runtime_only=True),
  }

  # A reused package keeps this run's record, and who built it: its tarball's own.
  if specs[package].get("cachedTarball"):
    from bits.provenance import tarball_meta
    member = os.path.relpath(_pkg_install_path("", effective_arch(specs[package], args.architecture),
                                               specs[package])) + "/.meta.json"
    origin = tarball_meta(specs[package]["cachedTarball"], member)
    if origin is not None:
      record["origin"] = origin
  return json.dumps(record)


def container_mounts(work_dir, container_work_dir, ro_sources, config_dir, script_dir, bits_dir,
                     own=None):
  """The volumes of a build's container: its work dir read-write (the build writes
  there), the rest read-only: the recipes, its build.sh and bits itself, which the
  host runs again for the next build. With *own* (--confine-work-dir) the work dir
  is read-only too, but for those paths of it: the package's own."""
  rw = "".join("-v %s:%s " % (quote(p), quote(container_work_dir + "/" + os.path.relpath(p, work_dir)))
               for p in own or ())
  return ("-v %s:%s%s %s-v %s:/pkgdist.bits:ro -v %s:/build.sh:ro -v %s:/bits:ro %s"
          % (quote(work_dir), container_work_dir, ":ro" if own is not None else "", ro_sources,
             quote(config_dir), quote(script_dir + "/build.sh"), quote(bits_dir), rw))


def own_paths(env, work_dir):
  """The package's own paths in the work dir (sandbox.package_own_paths)."""
  from bits.build.sandbox import package_own_paths
  return package_own_paths(env, work_dir, work_dir)


def make_own_paths(paths, work_dir):
  """Make the package's own paths just before its container mounts them; one reached
  through a symlink stops the build (a build may have made it, to have it mounted)."""
  real = realpath(work_dir)
  for p in paths:
    die_on_error(os.path.normpath(p) != p or not p.startswith(join(work_dir, "")),
               "%s is not a plain path in the work dir: a confined build mounts only "
               "its own directories" % p)
    die_on_error(realpath(p) != join(real, os.path.relpath(p, work_dir)),
               "%s is reached through a symlink: a confined build mounts only the work "
               "dir's own directories; check what put the link there" % p)
  for p in paths:                    # none made unless all are its own
    makedirs(p, exist_ok=True)


def shell_env(env, option=""):
  """*env*'s (name, value) pairs as shell words, each quoted whole after *option*:
  a recipe's hook name is part of a name, and the command runs in the host's shell."""
  return " ".join(option + quote("%s=%s" % (name, value)) for name, value in env)


def hook_params_exports(package, params):
  """build.sh's exports of a recipe's hook_params, each value quoted: taken as written."""
  bad = [k for k in params if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k))]
  die_on_error(bad, "%s: hook_params %s: not a shell variable name" % (package, ", ".join(map(repr, bad))))
  return "\n  ".join("export %s=%s" % (k, quote(str(v))) for k, v in params.items())


def hooks_env(hooks):
  """The <TYPE>_HOOKS variables of a recipe's hook: {type: "a,b"}, run_hooks splits on commas."""
  return [(name + "_HOOKS", ",".join(hook_names(value))) for name, value in hooks.items()]


def host_dirs_read_only(work_dir, container_work_dir, reference_sources):
  """Read-only overlays of what the host uses in the work dir after a build: its git
  repositories (the mirrors, REPOS/, a CI job's recipe clones in jobs/), where it
  writes LOGS/ and MANIFESTS/. Made first, so a build cannot make them itself."""
  made = ["REPOS", "LOGS", "MANIFESTS"] + ([abspath(reference_sources)] if reference_sources else [])
  out = ""
  for d in dict.fromkeys([os.path.join(work_dir, m) for m in made] + [os.path.join(work_dir, "jobs")]):
    rel = os.path.relpath(d, work_dir)
    if rel == "." or rel.startswith(".."):
      continue                                   # a mirror elsewhere: /mirror, read-only
    die_on_error(os.path.islink(d), "%s is a symlink: a build may have made it; remove it" % d)
    if not d.endswith("/jobs"):
      call_ignoring_oserrors(os.makedirs, d, exist_ok=True)
    if os.path.isdir(d):
      out += "-v %s:%s:ro " % (quote(d), quote(container_work_dir + "/" + rel))
  return out


def package_environment(spec, specs, args, cfg, sync_helper, main_package, raw_architecture,
                        devel_prefix, cached_tarball, _reuse_relocations_file):
  """The environment build.sh runs in for *spec*: its identity, dependencies, sources
  and patches, hooks, the pip index and pin, --environment and its tracked variables.
  Returns it as (name, value) pairs, the bits directory, the --environment names given
  without a value (taken from bits' own environment), and the string values as a dict."""
  # Define the environment so that it can be passed up to the
  # actual build script
  bits_dir = paths.bits_dir()
  spec["_jobs"] = effective_jobs(
    args.jobs, spec,
    builders=(1 if (cfg.unleash_final
                    and args.builders > 1
                    and spec["package"] == main_package)
              else args.builders),
    oversubscribe=cfg.oversubscribe,
    default_mem_per_job=cfg.mem_per_job_default)
  build_environment = [
    ("BITS_REUSE_RELOCATIONS_FILE", _reuse_relocations_file),
    ("ARCHITECTURE", raw_architecture),
    ("EFFECTIVE_ARCHITECTURE", effective_arch(spec, args.architecture)),
    ("BUILD_REQUIRES", " ".join(spec["build_requires"])),
    ("CACHED_TARBALL", cached_tarball),
    ("BITS_TARBALL_VOUCHED", "1" if cached_tarball and spec.get("_tarball_vouched") else ""),
    ("CAN_DELETE", args.aggressiveCleanup and "1" or ""),
    # Whether a write store will need this package's tarball for upload. Under
    # --aggressive-cleanup the build script otherwise skips creating the tarball
    # (to save space), but final_sync still needs it to upload — so keep it when
    # a write store is configured. The space is reclaimed after upload below.
    ("BITS_HAS_WRITE_STORE", "1" if getattr(sync_helper, "write_store", "") else ""),
    ("COMMIT_HASH", short_commit_hash(spec)),
    # The machine the build runs on (a container's hostname is not it): on top of the log.
    ("BITS_BUILD_HOST", socket.gethostname()),
    ("DEPS_HASH", spec.get("deps_hash", "")),
    ("DEVEL_HASH", spec.get("devel_hash", "")),
    ("DEVEL_PREFIX", devel_prefix),
    ("BUILD_FAMILY", spec["build_family"]),
    ("GIT_COMMITTER_NAME", "unknown"),
    ("GIT_COMMITTER_EMAIL", "unknown"),
    ("INCREMENTAL_BUILD_HASH", spec.get("incremental_hash", "0")),
    # The final (top-level) package builds alone once its dependencies finish,
    # so give it the full -j instead of the per-builder share (builders=1).
    # main_package is buildOrder[-1] (in --only-deps it is popped off and never
    # built, so nothing matches and nothing is unleashed). No-op for
    # --builders == 1, keeping the common path byte-identical.
    ("JOBS", str(spec["_jobs"])),
    # bits-recipe-tools run UnitTest() of every package built (TestRecipe).
    ("BITS_RUN_TESTS", "1" if tested(args, spec["package"]) else ""),
    ("BITS_TEST_RUN_ID", getattr(args, "testRunId", "") if tested(args, spec["package"]) else ""),
    ("PKGFAMILY", spec.get("pkg_family", "")),
    ("PKGHASH", spec["hash"]),
    ("PKGNAME", spec["package"]),
    ("PKGDIR", spec["pkgdir"]),
    ("PKGREVISION", spec["revision"]),
    ("PKGVERSION", spec["version"]),
    ("BITS_MODULE_VIEW", "1" if spec.get("view") else ""),
    ("RELOCATE_PATHS", " ".join(spec.get("relocate_paths", []))),
    ("REQUIRES", " ".join(spec["requires"])),
    ("RUNTIME_REQUIRES", " ".join(spec["runtime_requires"])),
    ("FULL_RUNTIME_REQUIRES", " ".join(spec["full_runtime_requires"])),
    ("FULL_BUILD_REQUIRES", " ".join(spec["full_build_requires"])),
    ("FULL_REQUIRES", " ".join(spec["full_requires"])),
    ("BITS_PREFER_SYSTEM_KEY", spec.get("key", "")),
    ("BITS_SCRIPT_DIR", "/bits" if args.docker else bits_dir),
    # The package's helper scripts; in a container bits is mounted at /bits.
    ("BITS_HELPERS_DIR", join("/bits", relpath(paths.SCRIPTS_DIR, bits_dir))
                         if args.docker else paths.SCRIPTS_DIR),
    # In legacy mode (aliBuild/alidist) recipes patch their source in place;
    # build_template.sh makes a private writable copy so the shared read-only
    # SOURCES tree is never mutated. Empty (off) for modern out-of-tree builds.
    ("BITS_PRIVATE_SOURCE", "1" if not getattr(args, "initdotshFromModules", True) else ""),
    # fetch_cache: true (issue #129), relative to WORK_DIR; empty when off.
    ("BITS_FETCH_CACHE", fetch_cache.relative_dir(spec, effective_arch(spec, args.architecture))
     if fetch_cache.enabled(spec, getattr(args, "fetchCache", "")) else ""),
  ]
  if getattr(args, "confineWorkDir", False) and args.docker:
    build_environment.append(("BITS_CONFINE_WORK_DIR", "1"))   # build_template.sh: its own paths only
  if "sources" in spec:
    for idx, src in enumerate(spec["sources"]):
      url, _ = parse_checksum_entry(src)   # strip any ,algo:digest suffix
      build_environment.append(("SOURCE%s" % idx, basename(url)))
    build_environment.append(("SOURCE_COUNT", str(len(spec["sources"]))))
  else:
    build_environment.append(("SOURCE_COUNT", "0"))
  if "patches" in spec:
    for idx, src in enumerate(spec["patches"]):
      patch_name, _ = parse_checksum_entry(src)  # strip any ,algo:digest suffix
      build_environment.append(("PATCH%s" % idx, basename(patch_name)))
    build_environment.append(("PATCH_COUNT", str(len(spec["patches"]))))
  else:
    build_environment.append(("PATCH_COUNT", "0"))

  # Add resolved hooks as environment variables (POST_INSTALL -> POST_INSTALL_HOOKS)
  build_environment.extend(hooks_env(spec.get("hook", {})))

  # pip's index: the site's bits-store /pypi when it answers (before -e, which wins)
  build_environment += pypi_index.build_environment(bool(getattr(args, "docker", False)),
                                                   getattr(args, "dockerImage", None))
  if spec.get("pip_build"):
    build_environment.append(("BITS_PIP_BUILD", spec["pip_build"]))   # PythonPipRecipe reads it
  if pip_recipe(spec.get("recipe")) and not cached_tarball:   # the file the first build installed (pip_pins)
    _pin_key = pip_pins.key(spec, specs, effective_arch(spec, args.architecture))
    spec["pip_pin"] = pip_pins.read(sync_helper, _pin_key)
    if spec["pip_pin"]:
      build_environment.append(("BITS_PIP_PIN", "%(file)s %(sha256)s" % spec["pip_pin"]))

  # Add the extra environment as passed from the command line.
  _cli_env, _cli_names = cli_environment(args.environment)
  build_environment += _cli_env

  # Add the computed track_env environment
  build_environment += [(key, value) for key, value in spec.get("track_env", {}).items()]


  # What the macOS sandbox lets this package's build write is derived from it.
  _pkg_env = {k: v for k, v in build_environment if isinstance(v, str)}
  return build_environment, bits_dir, _cli_names, _pkg_env


def package_build_command(spec, specs, args, cfg, build_environment, _pkg_env, _cli_names,
                          bits_dir, container_work_dir, script_dir):
  """The command that runs build.sh for *spec* with its environment: inside the build
  container with --docker, else with bash on the host; then wrapped in the sandbox the
  build asks for."""
  # In case the --docker options is passed, we setup a docker container which
  # will perform the actual build. Otherwise build as usual using bash.
  if args.docker:
    _docker_platform = getattr(args, "dockerPlatform", None)

    # Tripwire: mount the shared SOURCES tree read-only so a recipe that mutates
    # its source in place (in-tree patching, codegen, in-tree downloads) fails
    # loudly with EROFS instead of silently poisoning the reused tree for the
    # next build/arch — or a build of the same package from a DIFFERENT recipe
    # repo, since SOURCES is keyed by name+version+commit, not by hash. Modern
    # bits recipes build out-of-tree so they never hit it. Legacy
    # (aliBuild/alidist) recipes patch in place, so bits hands them a private
    # writable copy of the source (BITS_PRIVATE_SOURCE below / build_template.sh)
    # and the shared tree stays read-only for them too. Disable the tripwire
    # with BITS_READONLY_SOURCES=0. It overlays the read-write workdir mount and
    # the more-specific :ro mount wins. No chmod of the host tree.
    _src_dir = os.path.join(abspath(args.workDir), "SOURCES")
    _ro_enabled = os.environ.get("BITS_READONLY_SOURCES", "1").strip().lower() \
                  not in ("0", "false", "no", "off", "")
    _ro_sources = ("-v %s:%s/SOURCES:ro " % (quote(_src_dir), container_work_dir)
                   if _ro_enabled and os.path.isdir(_src_dir)
                   else "")

    # What the host uses later (its git repositories, LOGS/, MANIFESTS/): read-only
    # too, or a recipe's hook, config or symlink there acts on the host.
    _ro_sources += host_dirs_read_only(abspath(args.workDir), container_work_dir,
                                       getattr(args, "referenceSources", None))

    # Run as the host uid so files in the mounted workdir stay the user's. Rootless
    # podman cannot setresuid to the host uid (unmapped in its user namespace);
    # --userns=keep-id maps it and runs as it.
    # --user $(id -u):$(id -g) runs as the host uid, which usually has no
    # passwd entry inside the image, so $HOME is unset and expands to "" — any
    # recipe that writes under ~/ then targets the filesystem root and fails
    # (e.g. gflags' CMake package registry -> //.cmake, IJulia's kernelspec ->
    # /.local). Point HOME at the container-local /tmp (world-writable, and per
    # container so concurrent builds never collide). HOME is not a hash input,
    # so this changes no package hash.
    # Same passwd-entry problem for SHELL: bash fills it in from the login shell
    # of whatever account happens to own the host uid inside the image, which on
    # EL is typically a system account with /sbin/nologin — every recipe running
    # `$SHELL -c ...` then dies with "This account is currently not available".
    # Pin it to bash. Not a hash input either.
    # Stamp the container with the CI job id so a cancel can force-remove only
    # THIS job's containers (a runner that kills just the shell — e.g. the
    # gitlab-runner 19.1.x regression — otherwise orphans the container and the
    # build keeps running). Label only; no hash impact.
    _job_id = (os.environ.get("BITS_JOB_ID") or os.environ.get("CI_JOB_ID") or "").strip()

    # --confine-work-dir: made in run_build_command, when the build starts.
    spec["_own_paths"] = (own_paths(_pkg_env, abspath(args.workDir))
                          if getattr(args, "confineWorkDir", False) else None)
    build_command = (
      "{engine} run --rm --entrypoint= {userArg}{jobLabel}"
      "{platformArg}"
      "{mounts}"
      "{cvmfsMount}"
      "{mirrorVolume} {develVolumes} {additionalEnv} {additionalVolumes} "
      "-e HOME=/tmp -e SHELL=/bin/bash -e WORK_DIR_OVERRIDE={container_workDir} -e BITS_CONFIG_DIR_OVERRIDE=/pkgdist.bits {extraArgs} {image} bash -ex /build.sh"
    ).format(
      engine=container_engine(),
      userArg=("--userns=keep-id " if getattr(args, "rootless_podman", False)
               else "--user $(id -u):$(id -g) "),
      jobLabel=("--label bits-job=%s " % quote(_job_id)) if _job_id else "",
      # Mount /cvmfs read-only when reusing deployed components, so a reused
      # dep's init.sh (and its files under /cvmfs) resolve inside the container.
      cvmfsMount=(("-v /cvmfs:/cvmfs:ro " if cfg.reuse_cvmfs_base or
                   (cfg.symlink_packages_from and
                    (cfg.symlink_packages_from == "/cvmfs" or
                     cfg.symlink_packages_from.startswith("/cvmfs/"))) else "") +
                  "".join(
                    "-v %s " % quote("%s:%s:ro" % (root, root))
                    for root in dict.fromkeys((cfg.reuse_cvmfs_base,
                                               cfg.symlink_packages_from))
                    if cfg.symlink_packages_from and root and root.rstrip("/") != "/cvmfs"
                    and not root.startswith("/cvmfs/"))),
      platformArg="--platform %s " % quote(_docker_platform) if _docker_platform else "",
      image=quote(args.dockerImage),
      mounts=container_mounts(abspath(args.workDir), container_work_dir, _ro_sources,
                              abspath(args.configDir), script_dir, bits_dir, spec["_own_paths"]),
      container_workDir=container_work_dir,
      extraArgs=" ".join(map(quote, without_network(args.docker_extra_args)
                             if container_without_network(spec, args, True)
                             else args.docker_extra_args)),
      additionalEnv=" ".join([shell_env(build_environment, "-e ")] + ["-e " + quote(n) for n in _cli_names]),
      # Used e.g. by O2DPG-sim-tests to find the O2DPG repository.
      develVolumes=" ".join(
        '-v "$PWD/$(readlink {pkg} || echo {pkg})":/{pkg}:rw'.format(pkg=quote(spec["package"]))
        for spec in specs.values() if spec["is_devel_pkg"]),
      # cargo's registry: the site's bits-store, by /.cargo/config.toml (crates_registry)
      additionalVolumes=" ".join(
        "-v %s" % quote(volume) for volume in
        list(args.volumes) + [v for v in [crates_registry.container_volume(args.workDir)] if v]),
      mirrorVolume=("-v %s:/mirror:ro" % quote(dirname(spec["reference"]))
                    if "reference" in spec else ""),
    )
  else:
    env_vars = shell_env(build_environment)
    build_command =  "env -- {} {} -e -x {}/build.sh 2>&1".format(env_vars, BASH, quote(script_dir))

  # Apply recipe sandbox (the build container / podman / sandbox-exec) if configured.
  # sandbox=auto selects the best available mode; sandbox=off is a no-op.
  # Per-recipe: sandbox_network: on (default) blocks outgoing network;
  #             sandbox_network: off allows it.
  build_command = wrap_build_command(
      build_command,
      spec,
      args,
      workdir=abspath(args.workDir),
      docker_active=bool(getattr(args, "docker", False)),
      pkg_env=_pkg_env,
      build_workdir=abspath(build_work_dir(spec, args)),
      script_dir=abspath(script_dir),
  )
  return build_command


def prepare_build_script(p, spec, specs, args, cfg, defaults_meta, sync_helper, work_dir,
                         raw_architecture, devel_prefix, _cmake_prefix_env, monitored_dirs,
                         specs_for_checksum_phase):
  """Write build.sh and the recipe copy of package *p* into its SPECS directory. On the
  way: fetch its sources when it is built from source by a single builder, add it to the
  checksum phase, and write the relocation table of reused packages. Returns the tarball
  to reuse as the build sees it, the work directory inside the container, the checksum
  mode, the script directory and the relocation table's path."""
  # The actual build script.
  with open(join(paths.SCRIPTS_DIR, "build_template.sh")) as fp:
    cmd_raw = fp.read()

  container_work_dir = ""
  cached_tarball = spec["cachedTarball"]
  if args.docker:
    if not args.containerUseWorkDir:
      container_work_dir = "/container/bits/sw"
      cached_tarball = re.sub("^" + re.escape(work_dir), container_work_dir, cached_tarball)
    else:
      container_work_dir = work_dir

  # Resolve the effective checksum mode for this package, taking into account
  # CLI flags, per-recipe enforce_checksums, and the defaults-profile
  # checksum_mode field (via defaults_meta).
  effective_checksum_mode = checksum_enforcement_mode(spec, args, defaults_meta)

  if not cached_tarball:
    # During download only apply warn/enforce — these are security gates that
    # must fire before compilation.  print/write are deferred to the
    # post-build phase so they work for already-cached packages too.
    #
    # In --builders mode (args.builders > 1) we defer the checkout:
    # it is registered below as a scheduler "download" task (fetch:<pkg>) that
    # the build task depends on, so source downloads overlap compilation
    # instead of running serially here before any build starts.  Only the
    # single-builder path still checks out inline.
    if args.builders == 1:
      try:
        checkout_sources(spec, work_dir, args.referenceSources, args.docker,
                         enforce_mode=_download_time_mode(effective_checksum_mode),
                         sync_helper=sync_helper,
                         parallel_sources=cfg.parallel_sources,
                         architecture=raw_architecture)
      except OSError as e:
        die_on_error(True, "Failed to fetch sources for %s@%s: %s" % (
          spec.get("package", "?"), spec.get("version", "?"), e))

  # Collect every processed spec for the post-build checksum phase.
  # This includes specs whose tarball was cached (cached_tarball != "").
  specs_for_checksum_phase.append(spec)

  family = spec.get("pkg_family", "")

  # ver_rev(spec) is used so that the SPECS directory name matches the actual
  # install path when force_revision is set (e.g. "" drops the revision suffix).
  script_dir = join(work_dir, "SPECS", effective_arch(spec, args.architecture),
                   *([family] if family else []),
                   spec["package"],
                   ver_rev(spec))

  init_work_dir = container_work_dir if args.docker else args.workDir

  # Reused deps are set up by sourcing their deployed init.sh from the CVMFS
  # Packages base (an absolute /cvmfs path, identical on host and in the
  # container once /cvmfs is mounted).
  _reuse_cvmfs_base = cfg.reuse_cvmfs_base
  _reuse_relocations = {}
  _reuse_relocations_text = ""
  if cfg.symlink_packages_from:
    from bits.build.reuse_symlinks import serialize_relocation_table
    for _reused_spec in specs.values():
      if _reused_spec.get("reuse_symlinked"):
        _reuse_relocations.update(_reused_spec.get("reuse_reference_paths", {}))
    if _reuse_relocations:
      # Exact package mappings above preserve families and effective arches.
      # The fallback maps other paths under the deployment's Packages root.
      _reuse_relocations[cfg.symlink_packages_from.rstrip("/")] = abspath(init_work_dir)
    try:
      _reuse_relocations_text = serialize_relocation_table(_reuse_relocations)
    except ValueError as exc:
      die_on_error(True, str(exc))
  makedirs(script_dir, exist_ok=True)
  _reuse_relocations_file = ""
  if _reuse_relocations_text:
    _map_name = "reuse-relocations.tsv"
    write_all(join(script_dir, _map_name), _reuse_relocations_text + "\n")
    _reuse_relocations_file = join(
        abspath(init_work_dir), os.path.relpath(script_dir, abspath(args.workDir)),
        _map_name)

  # Remember where the resource monitor will write this package's trace so we
  # can aggregate build stats once the run finishes (P3).
  if args.resourceMonitoring:
    monitored_dirs[p] = script_dir
  write_all("{}/{}.sh".format(script_dir, spec["package"]), spec["recipe"])
  hook_params_locals = hook_params_exports(spec["package"], spec.get("hook_params", {}))
  write_all("%s/build.sh" % script_dir, cmd_raw % {
    "provenance": create_provenance_info(spec["package"], specs, args),
    "initdotsh_deps": generate_initdotsh(p, specs, args.architecture, work_dir=init_work_dir, post_build=False,
                                         from_modules=getattr(args, "initdotshFromModules", False),
                                         cmake_prefix_env=_cmake_prefix_env,
                                         reuse_cvmfs_base=_reuse_cvmfs_base),
    "initdotsh_full": generate_initdotsh(p, specs, args.architecture, work_dir=init_work_dir, post_build=True,
                                         from_modules=getattr(args, "initdotshFromModules", False),
                                         cmake_prefix_env=_cmake_prefix_env,
                                         reuse_cvmfs_base=_reuse_cvmfs_base),
    "develPrefix": devel_prefix,
    "workDir": work_dir,
    "configDir": abspath(args.configDir),
    "incremental_recipe": spec.get("incremental_recipe", ":"),
    "requires": " ".join(spec["requires"]),
    "build_requires": " ".join(spec["build_requires"]),
    "runtime_requires": " ".join(spec["runtime_requires"]),
    "BITS_HOOK_PARAMS": hook_params_locals,
    "notice_block": _notice_block(spec),
  })
  return cached_tarball, container_work_dir, effective_checksum_mode, script_dir, _reuse_relocations_file
