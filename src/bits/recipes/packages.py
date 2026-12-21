# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""get_package_list — resolve a set of requested packages into the full, ordered
build list: read each recipe, evaluate architecture/variable gates, apply system
(prefer/require) checks via caller callbacks, register version pins and patches,
and fold in checksum-store data. The top of the dependency graph; imports from
every lower layer (reader, matchers, paths) plus the utilities primitives."""

import os
import re
from collections import OrderedDict
from shlex import quote

from bits.store.checksum_store import load_for_spec, merge_into_spec
from bits.log import banner, debug, die_on_error, warning
from bits.manifest import sbom_tool
from bits.recipes.matchers import (_collect_version_pins, _matcher_active,
                                   disabled_by_architecture_defaults,
                                   filter_by_architecture_defaults, filter_patches)
from bits.recipes.reader import get_recipe_reader, parse_recipe, get_generated_packages
from bits.paths import resolve_filename, get_config_paths, check_for_filename
from bits.utilities import recipe_source_label, resolve_version
from bits.recipes.defaults import SOURCE_KEYS, resolve_pkg_family
from urllib.parse import quote as pct

def shadowed_defaults_repo(pkg_filename, won_dir, search_dirs, defaults_dirs):
  """Return the first repo dir after *won_dir* in *search_dirs* that supplies an
  active defaults file (a key of *defaults_dirs*) and also has a recipe for
  *pkg_filename*, i.e. a group recipe hidden by an earlier repo; else None."""
  won = os.path.abspath(won_dir) if won_dir else ""
  if not defaults_dirs or won not in search_dirs:
    return None
  for later in search_dirs[search_dirs.index(won) + 1:]:
    if later in defaults_dirs and os.path.exists(check_for_filename({}, pkg_filename, later)):
      return later
  return None


# A line of a check's output that is only a version, e.g. `xml2-config --version`.
_VERSION_LINE = re.compile(r"v?\d+(?:\.\d+)+(?:[._+~-][0-9A-Za-z]+)*")


def system_version(output):
  """The version of a package taken from the system, from its check's output: a
  ``bits_system_version: X`` line, else the first line that is only a version."""
  m = re.search(r"^bits_system_version:[ \t]*(\S+)[ \t]*$", output or "", re.MULTILINE)
  if m:
    return m.group(1)
  return next((re.sub(r"^v", "", ln.strip()) for ln in (output or "").splitlines()
               if _VERSION_LINE.fullmatch(ln.strip())), "")


# q NAME...: the installed packages among NAME... (rpm and dpkg, in that order), as
# "rpm NAME EPOCH VERSION RELEASE ARCH SOURCE-RPM" or "deb NAME - VERSION - ARCH SRC@SRCVER".
_PKG_QUERY = r"""T=; command -v timeout >/dev/null 2>&1 && T="timeout 20"   # a locked rpm database
q() {
  for p in "$@"; do
    command -v rpm >/dev/null 2>&1 &&
      $T rpm -q --qf 'rpm %{NAME} %{EPOCH} %{VERSION} %{RELEASE} %{ARCH} %{SOURCERPM}\n' "$p" 2>/dev/null
    command -v dpkg-query >/dev/null 2>&1 &&
      $T dpkg-query -W -f='${db:Status-Abbrev}deb ${Package} - ${Version} - ${Architecture} ${source:Package}@${source:Version}\n' \
        "$p" 2>/dev/null | sed -n 's/^.i. *//p'
  done
}
"""
# A missing file to "." would end the whole sh script (POSIX): none on macOS.
_OS_QUERY = """[ -r /etc/os-release ] && . /etc/os-release && echo "os $ID $VERSION_ID"
true
"""
_FOUND = re.compile(r"(rpm|deb) (\S+) (\S+) (\S+) (\S+) (\S+)(?: (\S+))?")


def _query_names(spec):
  """Package names to ask the package manager for: the recipe's
  ``system_package:`` (one or a list), else the usual spellings of its name."""
  own = spec.get("system_package")
  if own:
    return [own] if isinstance(own, str) else [str(x) for x in own]
  n = spec["package"].lower()
  return list(dict.fromkeys([spec["package"], n, n + "-libs"] +
                            ([] if n.startswith("lib") else ["lib" + n])))


def _purl(found, os_line):
  """(version, purl) of a package the query found, as syft writes them."""
  kind, name, epoch, version, release, arch, source = found
  q = {"arch": arch}
  if os_line and os_line.group(2):
    q["distro"] = "%s-%s" % os_line.groups()
  if kind == "rpm":
    full = "%s-%s" % (version, release)
    if epoch.isdigit() and epoch != "0":
      q["epoch"] = epoch
    if source and source != "(none)":
      q["upstream"] = source
    shown = ("%s:%s" % (epoch, full)) if "epoch" in q else full
  else:
    full = shown = version
    src, _, src_version = (source or "").partition("@")
    if src and (src != name or src_version not in ("", version)):
      q["upstream"] = src if src_version in ("", version) else source
  ns = os_line.group(1) if os_line else ("redhat" if kind == "rpm" else "debian")
  return shown, "pkg:%s/%s/%s@%s?%s" % (
      kind, pct(ns), pct(name), pct(full, safe=".-_~+:"),
      "&".join("%s=%s" % (k, pct(v, safe=".-_~+")) for k, v in sorted(q.items())))


def distro_packages(output):
  """{package: (version, purl)} from the output of the query (see _system_query)."""
  os_line = re.search(r"^os (\S+) ?(\S*)$", output or "", re.MULTILINE)
  found, current = {}, None
  for line in (output or "").splitlines():
    if line.startswith("== "):
      current = line[3:]
    m = _FOUND.fullmatch(line)
    if current and m and current not in found:
      found[current] = _purl(m.groups(), os_line)
  return found


def _system_query(specs):
  """One script asking the package manager about the system packages *specs*."""
  return _PKG_QUERY + "".join("echo %s\nq %s\n" % (quote("== " + s["package"]),
                                                   " ".join(quote(n) for n in _query_names(s)))
                              for s in specs) + _OS_QUERY


def _record_system(info, taken, query):
  """Record in *info* the version of each system package in *taken* ([(spec, check
  output)]) and what names it for scanners: the distribution's package (a purl), else
  the version its check printed, with the recipe's references: filled with it."""
  if info is None or not taken:
    return
  from bits.manifest import _references
  try:
    err, out = query({"package": "system-packages"}, _system_query([s for s, _ in taken]))
    found = {} if err else distro_packages(out)
  except Exception as exc:              # pylint: disable=broad-except
    debug("Could not ask the package manager for the system packages: %s", exc)
    found = {}
  for spec, output in taken:
    if spec["package"] in found:
      version, purl = found[spec["package"]]
      info[spec["package"]] = {"version": version, "references": [purl]}
    else:
      version = system_version(output)
      info[spec["package"]] = {"version": version,
                               "references": _references(dict(spec, version=version)) if version else []}
    if sbom_tool(spec):                   # a host tool: the SBOM says so, scans leave it out
      info[spec["package"]]["sbom"] = "tool"


def get_package_list(packages, specs, config_dir, prefer_system, no_system,
                   architecture, disable, defaults, perform_prefer_check, perform_requirement_check,
                   perform_validate_defaults, overrides, taps, log, force_rebuild=(),
                   provider_dirs=None, defaults_meta=None, satisfied_requirements=None,
                   system_info=None):
  """Resolve the full set of packages required by *packages*.

  *satisfied_requirements*, when a set, collects the ``system_requirement``
  packages whose check passed (taken from the system, like the prefer_system
  ones in the returned ``system_packages``, but not reported as such).
  *system_info*, when a dict, gets for every package taken from the system its
  version and references (see system_version), for the SBOM.

  *provider_dirs* is an optional ``dict`` returned by
  ``repo_provider.fetch_repo_providers_iteratively``, mapping each provider
  checkout directory to a ``(package_name, commit_hash)`` tuple.  When a
  recipe is found inside one of these directories the corresponding spec
  gains two extra keys:

  ``spec["recipe_provider"]``
      The name of the provider package whose checkout contains this recipe.

  ``spec["recipe_provider_hash"]``
      The git commit hash of that provider checkout.  Recorded in the manifest
      for provenance; it does not enter the build hash (see hashing.py).
  """
  system_packages = set()
  own_packages = set()
  failed_requirements = set()
  test_cache = {}
  requirements_cache = {}
  taken_from_system = {}      # package -> (spec, check output), for system_info
  tracking_env_cache = {}
  packages = packages[:]
  generated_packages = get_generated_packages(config_dir, (defaults_meta or {}).get("variables"))
  valid_defaults = []  # empty list: all OK; None: no valid default; non-empty list: list of valid ones
  if provider_dirs is None:
    provider_dirs = {}
  recipe_sources = {}   # package name -> "<repository>@<commit>" origin label
  required_by = {}      # dep name (bare, lowercased) -> set of "requirer (source)"
  _disable_set = set(disable)

  # version_pins accumulates ``name -> version`` entries declared via the
  # ``name = version`` syntax in any spec's requires / build_requires lists.
  # Pins are applied to the dependency spec just before it is stored in
  # *specs*, overriding the version stated in the recipe and any defaults-file
  # override.  Conflicts (two different pins for the same name, or a pin that
  # arrives after the dependency was already resolved) are fatal errors.
  _version_pins = {}

  # Repos that supply an active defaults file (e.g. ship.bits for defaults-ship)
  # usually carry that group's own versions of shared recipes: warn when one of
  # them is searched AFTER the repo a recipe was taken from (see below).
  _search_dirs = [os.path.abspath(d) for d in get_config_paths(config_dir)]

  # The repo holding defaults-release (and usually the compiler/build-type axes)
  # is the shared base that group repos override on purpose: not a group repo.
  _ddirs = (defaults_meta or {}).get("_defaults_dirs") or {}
  _odirs = (defaults_meta or {}).get("_override_dirs") or {}
  _vprofiles = (defaults_meta or {}).get("_version_profiles") or {}
  _pin_owners = {}    # pinned package -> the package whose requires pin it
  _base = os.path.abspath(_ddirs["release"]) if "release" in _ddirs else None
  _defaults_dirs = {}
  for _dname, _ddir in _ddirs.items():
    if os.path.abspath(_ddir) != _base:
      _defaults_dirs.setdefault(os.path.abspath(_ddir), []).append("defaults-" + _dname)
  while packages:
    p = packages.pop(0)
    if p in specs:
      continue

    # A package already known to be disabled (prefer_system or system_requirement
    # passed on a prior iteration) should not be re-processed.  Without this
    # guard the package is re-evaluated once per occurrence in the queue —
    # i.e. once per dependent — and disable.append() fires each time, producing
    # hundreds of duplicate --disable=GCC-Toolchain entries in the argument log.
    if p in _disable_set:
      continue
    skip = False
    for d in defaults:
      if p == "defaults-release" and ("defaults-" + d) in specs:
        skip = True
        break
      else:
        pkg_filename = ("defaults-" + d) if p == "defaults-release" else p.lower()
    if skip:
      continue

    # We rewrite all defaults to "defaults-release", so load the correct
    # defaults package here.
    # The reason for this rewriting is (I assume) so that packages that are
    # not overridden by some defaults can be shared with other defaults, since
    # they will end up with the same hash. The defaults must be called
    # "defaults-release" for this to work, since the defaults are a dependency
    # and all dependencies' names go into a package's hash.
    filename,pkgdir = resolve_filename(taps, pkg_filename, config_dir, generated_packages)

    die_on_error(not filename, "Package {} not found in {}".format(p, config_dir))
    assert(filename is not None)

    if p != "defaults-release" and pkg_filename not in taps and not filename.startswith("generate:"):
      _later = shadowed_defaults_repo(pkg_filename, pkgdir, _search_dirs, _defaults_dirs)
      if _later:
        warning("%s: using the recipe from %s; %s (which provides %s) also has one but is "
                "searched later. Move it earlier in the repository order if its version "
                "is the intended one.", p, recipe_source_label(pkgdir, provider_dirs),
                recipe_source_label(_later, provider_dirs), ", ".join(_defaults_dirs[_later]))

    reader = get_recipe_reader(filename, config_dir, generated_packages[pkgdir], repo_dir=pkgdir)
    err, spec, recipe = parse_recipe(reader, generated_packages)
    die_on_error(err, err)

    # Unless there was an error, both spec and recipe should be valid.
    # otherwise the error should have been caught above.
    assert(spec is not None)
    assert(recipe is not None)
    die_on_error(spec["package"].lower() != pkg_filename,
               "{}.sh has different package field: {}".format(p, spec["package"]))
    spec["pkgdir"] = pkgdir

    # The recipe's own git identity: a legacy single-SHA checksum pin is only
    # valid for it (see the checksum-store merge below).
    _as_written = (spec.get("tag", spec.get("version")), spec.get("version"), spec.get("source"))

    # Per-recipe origin trace: record which repository@commit actually supplied
    # this recipe — for every package, not only provider-sourced ones.  This is
    # the first thing to consult when a recipe resolves to an unexpected (e.g.
    # stale) version: if the commit here predates an upstream change, the source
    # checkout was out of date.
    spec["recipe_source"] = recipe_source_label(pkgdir, provider_dirs)
    recipe_sources[spec["package"]] = spec["recipe_source"]
    debug("Recipe '%s' resolved from %s  (dir: %s)",
          spec["package"], spec["recipe_source"], pkgdir)

    # Track which repository provider supplied this recipe, for the manifest.
    if pkgdir in provider_dirs:
      prov_name, prov_hash = provider_dirs[pkgdir]
      spec["recipe_provider"] = prov_name
      spec["recipe_provider_hash"] = prov_hash

    if p == "defaults-release":
      # Re-rewrite the defaults' name to "defaults-release". Everything auto-
      # depends on "defaults-release", so we need something with that name.
      spec["package"] = "defaults-release"

      # Never run the defaults' recipe, to match previous behaviour.
      # Warn if a non-trivial recipe is found (i.e., one with any non-comment lines).
      for line in map(str.strip, recipe.splitlines()):
        if line and not line.startswith("#"):
          warning("%s.sh contains a recipe, which will be ignored", pkg_filename)
      recipe = ""

      # Strip top-level ``requires`` / ``build_requires`` from the defaults
      # spec before the dependency-following step below.  These fields are
      # consumed earlier, in the Phase 2 provider scan (before get_package_list
      # is called), to seed ``fetch_repo_providers_iteratively``.  If they
      # were left here, every package listed in defaults ``requires`` would
      # auto-receive a ``defaults-release`` build dependency (line 1037), which
      # creates an unresolvable cycle:
      #
      #   defaults-release → provider-pkg → defaults-release
      #
      # Clearing them here is safe: the provider repos they reference are
      # already loaded and their recipes are on BITS_PATH.
      spec.pop("requires", None)
      spec.pop("build_requires", None)

    die_on_error(spec["package"] != p,
               "{} should be spelt {}.".format(p, spec["package"]))

    # If an override fully matches a package, we apply it. This means
    # you can have multiple overrides being applied for a given package.
    # An override key may carry an optional ":matcher" suffix (same syntax as
    # requires/patches: arch regex, defaults=, version<op>, (?VAR), &&/||) to
    # gate it, e.g. "ROOT:osx" applies only on macOS architectures. Package
    # names never contain ":", so splitting on the first ":" is unambiguous.
    _ovr_vars = (defaults_meta or {}).get("variables")
    _ovr_dir = None   # repo of the profile whose override changed the sources
    for override in overrides:
      # parse_defaults() lowercases an override's package regex, not its matcher,
      # so the package name is matched lowercased. FIXME: re.IGNORECASE would do.
      pkg_re, sep, matcher = override.partition(":")
      if not re.fullmatch(pkg_re, p.lower()):
        continue
      if sep and not _matcher_active(matcher, architecture, defaults, _ovr_vars,
                                     spec.get("version")):
        continue
      log("Overrides for package %s: %s", spec["package"], overrides[override])
      spec.update(overrides.get(override, {}) or {})
      if "version" in (overrides.get(override) or {}):
        spec["pinned_by"] = "defaults:" + _vprofiles.get(override, "?")   # for the SBOM
      if SOURCE_KEYS & set(overrides.get(override) or {}):
        _ovr_dir = _odirs.get(override) or _ovr_dir

    # no_revision: true drops the revision suffix as force_revision "" does, and the
    # version alone then names one build: the store refuses another hash (issue #154).
    if "no_revision" in spec:
      die_on_error(not isinstance(spec["no_revision"], bool),
                   "%s: no_revision is true or false, not %r" % (spec["package"], spec["no_revision"]))
      die_on_error(spec["no_revision"] and spec.get("force_revision") not in (None, ""),
                   "%s: no_revision and force_revision %r contradict each other"
                   % (spec["package"], spec.get("force_revision")))
      if spec["no_revision"]:
        spec["force_revision"] = ""

    # Apply global force_revision from the top-level defaults field as a
    # fallback.  Per-package overrides (set via spec.update() above) take
    # precedence because they ran first.  A value of "" means "drop the
    # revision suffix entirely"; None means "not set, do not apply".
    if "force_revision" not in spec \
            and defaults_meta is not None \
            and "force_revision" in defaults_meta:
      raw = defaults_meta.get("force_revision")
      if raw is not None:
        spec["force_revision"] = "" if raw == "" else str(raw)
    die_on_error("/" in str(spec.get("force_revision") or ""),
               "%s: force_revision %r has a '/'" % (spec["package"], spec.get("force_revision")))

    # Resolve hash labels only once store_hashes has computed package identity.
    if (defaults_meta or {}).get("revision_policy") == "hash":
      spec["revision_policy"] = "hash"

    # If --always-prefer-system is passed or if prefer_system is set to true
    # inside the recipe, use the script specified in the prefer_system_check
    # stanza to see if we can use the system version of the package.
    system_re = spec.get("prefer_system", "(?!.*)")
    try:
      system_rematches = re.match(system_re, architecture)
    except TypeError:
      die_on_error(True, "Malformed entry prefer_system: {} in {}".format(system_re, spec["package"]))

    no_system_list = []
    if no_system == "*":
      no_system_list = [spec["package"]]
    elif no_system is not None:
      no_system_list = no_system.split(",")
    system_excluded = (spec["package"] in no_system_list)
    allow_system_package_upload = spec.get("allow_system_package_upload", False)

    # Fill the track env with the actual result from executing the script.
    for env, tracking_code in spec.get("track_env", {}).items():
      key = spec["package"] + env
      if key not in tracking_env_cache:
        status, out = perform_prefer_check(spec, tracking_code)
        die_on_error(status, f"Error while executing track_env for {key}: {tracking_code} => {out}")
        tracking_env_cache[key] = out
      spec["track_env"][env] = tracking_env_cache[key]

    if (not system_excluded or allow_system_package_upload) and  (prefer_system or system_rematches):
      requested_version = resolve_version(spec, defaults, "unavailable", "unavailable")
      cmd = "REQUESTED_VERSION={version}\n{check}".format(
        version=quote(requested_version),
        check=spec.get("prefer_system_check", "false"),
      ).strip()
      if spec["package"] not in test_cache:
        test_cache[spec["package"]] = perform_prefer_check(spec, cmd)
      err, output = test_cache[spec["package"]]
      if err:
        # prefer_system_check errored; this means we must build the package ourselves.
        own_packages.add(spec["package"])
      else:
        # prefer_system_check succeeded; this means we should use the system package.
        match = re.search(r"^bits_system_replace:(?P<key>.*)$", output, re.MULTILINE)
        if not match and system_excluded:
          # No replacement spec name given. Fall back to old system package
          # behaviour and just disable the package.
          own_packages.add(spec["package"])
        elif not match and not system_excluded:
          # No replacement spec name given. Fall back to old system package
          # behaviour and just disable the package.
          system_packages.add(spec["package"])
          taken_from_system[spec["package"]] = (spec, output)
          if spec["package"] not in _disable_set:
            disable.append(spec["package"])
            _disable_set.add(spec["package"])
        elif match:
          # The check printed the name of a replacement; use it.
          key = match.group("key").strip()
          replacement = None
          for replacement_matcher in spec["prefer_system_replacement_specs"]:
            if re.match(replacement_matcher, key):
              replacement = spec["prefer_system_replacement_specs"][replacement_matcher]
              break
          if replacement:
            # We must keep the package name the same, since it is used to
            # specify dependencies.
            replacement["package"] = spec["package"]

            # The version is required for all specs. What we put there will
            # influence the package's hash, so allow the user to override it.
            replacement.setdefault("version", requested_version)

            # Carry over structural keys set on the original spec earlier in
            # get_package_list that build/run.py needs and that are NOT recomputed for
            # the replacement. pkgdir (the recipe directory, used for PKGDIR) is
            # mandatory — without it bits_build raises KeyError: 'pkgdir' when it
            # builds the replacement (e.g. a HomebrewRecipe shim).
            for _carry in ("pkgdir", "recipe_provider", "recipe_provider_hash",
                           "recipe_source", "force_revision", "revision_policy"):
              if _carry in spec and _carry not in replacement:
                replacement[_carry] = spec[_carry]
            recipe_spec, spec = spec, replacement

            # Allows generalising the version based on the actual key provided
            spec["version"] = spec["version"].replace("%(key)s", key)

            # We need the key to inject the version into the replacement recipe later.
            spec["key"] = key 
            recipe = replacement.get("recipe", "")

            # If there's an explicitly-specified recipe, we're still building
            # the package. If not, Bits will still "build" it, but it's
            # basically instantaneous, so report to the user that we're taking
            # it from the system.
            if recipe:
              own_packages.add(spec["package"])
            else:
              system_packages.add(spec["package"])
              taken_from_system[spec["package"]] = (recipe_spec, output)
          else:
            warning(f"Could not find named replacement spec for {spec['package']}: {key}, "
                    "falling back to building the package ourselves.")

    die_on_error(("system_requirement" in spec) and recipe.strip("\n\t "),
               "System requirements %s cannot have a recipe" % spec["package"])
    if re.match(spec.get("system_requirement", "(?!.*)"), architecture):
      cmd = spec.get("system_requirement_check", "false")
      if spec["package"] not in requirements_cache:
        requirements_cache[spec["package"]] = perform_requirement_check(spec, cmd.strip())

      err, output = requirements_cache[spec["package"]]
      if err:
        failed_requirements.update([spec["package"]])
        spec["version"] = "failed"
      else:
        if spec["package"] not in _disable_set:
          disable.append(spec["package"])
          _disable_set.add(spec["package"])
        if satisfied_requirements is not None:
          satisfied_requirements.add(spec["package"])
        taken_from_system[spec["package"]] = (spec, output)

    spec["disabled"] = list(disable)
    if spec["package"] in disable:
      continue

    # Check whether the package is compatible with the specified defaults
    if valid_defaults is not None:
      (ok,msg,valid) = perform_validate_defaults(spec)
      if valid:
        valid_defaults = [ v for v in valid_defaults if v in valid ] if valid_defaults else valid[:]
        if not valid_defaults:
          valid_defaults = None  # no valid default works for all current packages

    # Collect version pins declared by this spec's requires / build_requires
    # *before* the lists are reduced to plain package names by the filter step
    # below.  We pass the raw YAML lists so that _collect_version_pins can see
    # the full "name = version[:matcher]" strings.
    # Variables declared in the active --defaults profile(s) (`variables:` block)
    # gate "(?VAR)" conditional requires, e.g. "- cuda:(?cuda)".
    _default_vars = (defaults_meta or {}).get("variables")

    # The depending package's own version, so a requirement can be gated on it
    # via "name:version>=X" (matched in sort -V order). Use the recipe/defaults
    # value resolved so far (dependent-declared pins are applied later and do
    # not affect a package's own requires gating).
    _own_version = spec.get("version")
    _collect_version_pins(
      architecture, defaults,
      list(spec.get("requires", [])) + list(spec.get("build_requires", [])),
      spec["package"], _version_pins, specs,
      default_vars=_default_vars, version=_own_version,
    )
    for _pinned in _version_pins:
      _pin_owners.setdefault(_pinned, spec["package"])

    # For the moment we treat build_requires just as requires.
    fn = lambda what: disabled_by_architecture_defaults(architecture, defaults, spec.get(what, []), _default_vars, _own_version)
    spec["disabled"] += [x for x in fn("requires")]
    spec["disabled"] += [x for x in fn("build_requires")]
    spec["disabled"] += [x for x in fn("untracked_requires")]
    fn = lambda what: filter_by_architecture_defaults(architecture, defaults, spec.get(what, []), _default_vars, _own_version)

    # Before disabled (e.g. system-provided) packages are dropped: the build
    # manifest keeps the edges to system packages for the SBOM. Not hashed.
    spec["unfiltered_requires"] = {"runtime": list(fn("requires")) + list(fn("untracked_requires")),
                                   "build": list(fn("build_requires"))}
    spec["requires"] = [x for x in fn("requires") if x not in disable]
    spec["build_requires"] = [x for x in fn("build_requires") if x not in disable]

    # untracked_requires: real, runtime-linked dependencies that are deliberately
    # NOT folded into this package's identity hash (see store_hashes), so editing
    # one does not invalidate/rebuild its consumers. They still take part in the
    # dependency graph, build ordering and environment via `requires`.
    spec["untracked_requires"] = [x for x in fn("untracked_requires") if x not in disable]
    if spec["package"] != "defaults-release":
      spec["build_requires"].append("defaults-release")
    spec["runtime_requires"] = spec["requires"]
    spec["requires"] = spec["runtime_requires"] + spec["build_requires"] + spec["untracked_requires"]

    # Reverse-dependency trace: remember who pulled in each dependency so a later
    # "package not found" can name the requiring recipe(s) and their origin
    # instead of only the missing name.  Keyed by the bare dep name (version /
    # arch qualifiers stripped) lowercased, matching how pkg_filename is derived
    # when the dep is later resolved.
    _req_label = "{} ({})".format(spec["package"], spec.get("recipe_source", "?"))
    for _dep in spec["requires"]:
      _dk = re.split(r"[:=]", _dep, maxsplit=1)[0].strip().lower()
      if _dk:
        required_by.setdefault(_dk, set()).add(_req_label)

    # Check that version is a string
    die_on_error(not isinstance(spec["version"], str),
               "In recipe \"%s\": version must be a string" % p)
    spec["tag"] = spec.get("tag", spec["version"])

    # Apply any version pin registered for this package.  The pin is set by a
    # dependent that declared "- depname = version" in its requires list.  We
    # apply it here — after recipe defaults and defaults-*.sh overrides — so
    # that the pin takes the highest precedence.  Both "version" and "tag" are
    # updated so that tarball URLs (%(version)s) and git checkouts (tag) both
    # see the pinned value.
    if spec["package"] in _version_pins:
      _pin = _version_pins[spec["package"]]
      debug("Applying version pin to %s: %s -> %s", spec["package"],
            spec.get("version"), _pin)
      spec["version"] = _pin
      spec["tag"] = _pin
      spec["pinned_by"] = "requires:" + _pin_owners.get(spec["package"], "?")

    # External checksum store: the recipe repo's checksums/<pkg>.checksum, with
    # those of the repos providing the active defaults profiles merged over it
    # (for the sources their overrides introduce). Loaded only now, after the
    # overrides and pins, because a legacy single-SHA pin names no tag: it is
    # kept only while the tag, version and source are the recipe's own.
    _legacy = _as_written == (spec["tag"], spec["version"], spec.get("source"))
    _store = load_for_spec(spec, list(_ddirs.values())) or {}
    if _store.get("tag") and not _legacy:
      debug("%s: tag/version/source overridden, legacy commit pin %s not applied",
            spec["package"], _store["tag"][:10])
    merge_into_spec(spec, _store, legacy_pin=_legacy)

    # --write-checksums records what a profile's override introduced in that
    # profile's repository, as `bits checksums --defaults` does.
    if _ovr_dir:
      spec["checksums_dir"] = _ovr_dir
    spec["version"] = spec["version"].replace("/", "_")

    # The version names a directory under the package's: never one out of it.
    die_on_error(spec["version"] in ("", ".", ".."),
               "%s: version %r is not a directory name" % (spec["package"], spec["version"]))

    # Resolve version-/arch-/defaults-conditional patches now that the version is
    # final (after overrides + pins). filter_patches drops inactive entries and
    # strips the :matcher, so the hash, checkout copy, $PATCHn env and patch
    # application all see the same plain name[,checksum] list.
    if "patches" in spec:
      spec["patches"], spec["patch_strip"] = filter_patches(
                                      spec.get("patches"), architecture, defaults,
                                      _default_vars, spec["version"])
    spec["recipe"] = recipe.strip("\n")
    if spec["package"] in force_rebuild:
      spec["force_rebuild"] = True

    # Resolve optional package family (e.g. "cms", "lcg") from defaults metadata.
    # Falls back to "" when no package_family mapping is configured, preserving
    # the legacy install layout <arch>/<pkg>/<version>-<revision>.
    spec["pkg_family"] = resolve_pkg_family(defaults_meta or {}, spec["package"])

    specs[spec["package"]] = spec
    packages += spec["requires"]

  # ── Recipe-origin summary (package@repository:commit) ───────────────────────
  # One compact, always-on block grouping every resolved recipe by the
  # repository@commit it was loaded from.  Complements the per-recipe debug lines
  # above with an at-a-glance map of which source supplied which packages — the
  # authoritative trace for diagnosing stale or unexpected recipe resolution.
  if recipe_sources:
    by_source = OrderedDict()
    for _pkg, _src in sorted(recipe_sources.items()):
      by_source.setdefault(_src, []).append(_pkg)
    banner("Recipe origins: %d package(s) from %d source(s)",
           len(recipe_sources), len(by_source))
    for _src, _pkgs in by_source.items():
      log("  %s  ←  %s", _src, ", ".join(_pkgs))

  _record_system(system_info, list(taken_from_system.values()), perform_prefer_check)
  return (system_packages, own_packages, failed_requirements, valid_defaults)
