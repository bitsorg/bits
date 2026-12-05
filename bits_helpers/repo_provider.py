# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""
Iterative discovery and fetching of repository-provider packages.

A *repository provider* is a normal bits recipe that carries the extra YAML
field::

    provides_repository: true

Its ``source`` URL points to a **recipe repository** (a directory that
contains ``*.sh`` recipe files, just like a regular ``*.bits`` checkout).
When bits encounters such a package while scanning for dependencies it:

1. Clones the package's git source into a local cache directory.
2. Adds the checkout to ``BITS_PATH`` (prepend or append, controlled by the
   optional ``repository_position`` field).
3. Restarts dependency scanning so that recipes in the newly-visible directory
   become reachable.

The process repeats until the dependency graph is stable (no new providers
discovered) or ``MAX_PROVIDER_ITERATIONS`` is reached, which makes the
scheme naturally handle *nested providers* (a provider whose own recipe
repository contains further providers).

Cache layout
------------
::

    $BITS_WORK_DIR/
      REPOS/
        <package-lower>/          ← one directory per provider package
          <short_commit_hash>/    ← the actual checkout  (cache key = hash)
            .bits_provider_ok     ← written after a successful checkout
            *.sh                  ← recipe files live here
          latest -> <hash>        ← symlink to the most-recently used entry

If ``.bits_provider_ok`` already exists for the resolved commit hash bits
reuses the checkout without any network access (cache hit).

Reproducibility
---------------
The commit hash of every provider whose recipes are used is stored in
``spec["recipe_provider"]`` / ``spec["recipe_provider_hash"]`` for each
package whose recipe came from that provider.  ``storeHashes`` in
``build.py`` folds the provider hash into the package's content-addressable
build hash so that upgrading a provider triggers a rebuild of all packages
sourced from it.
"""

import fcntl
import os
import re
import shutil
from collections import OrderedDict
from contextlib import contextmanager
from os.path import join, exists, abspath
from typing import Optional

from bits_helpers.log import debug, info, warning, banner, dieOnError
from bits_helpers.git import Git
from bits_helpers.workarea import updateReferenceRepoSpec, logged_scm
from bits_helpers.utilities import resolve_spec_data, symlink
from bits_helpers.recipe import getGeneratedPackages, getRecipeReader, parseRecipe
from bits_helpers.paths import checkForFilename, getConfigPaths, recipe_file_name, recipe_files
from bits_helpers.matchers import _parse_req_matcher

# Maximum provider-discovery iterations (guards against run-away recursion)
MAX_PROVIDER_ITERATIONS = 20

# Sub-directory under the work dir where provider checkouts are cached
REPOS_CACHE_SUBDIR = "REPOS"

# A provider tag that is a commit itself: 7 to 64 hex digits (SHA-1 or SHA-256).
_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")

# Reserved package name for the BITS_PROVIDERS / bits.rc synthesised provider
BITS_PROVIDERS_PACKAGE = "bits-providers"


# ── Internal helpers ────────────────────────────────────────────────────────

def _provider_cache_root(work_dir: str, package: str) -> str:
    """Return the per-package cache root: ``<work_dir>/REPOS/<package>/``."""
    return join(abspath(work_dir), REPOS_CACHE_SUBDIR, package.lower())


def _check_for_shadows(
    incoming_dir: str,
    position: str,
    provider_name: str = "",
) -> None:
    """Warn when *incoming_dir* being added as *position* would shadow recipes
    already visible on ``BITS_PATH``.

    Shadowing can only happen when *position* is ``"prepend"`` — the new
    directory lands before every entry already present.  The function computes
    the set of recipe base-names (``*.sh`` files, lower-cased, extension
    stripped) for *incoming_dir* and compares it against all directories
    currently listed in ``BITS_PATH``.  Each collision produces an individual
    warning so that the operator can take corrective action via
    ``provider_policy``.

    The primary config dir (always position 0 in ``getConfigPaths``) is *not*
    stored in ``BITS_PATH`` and is therefore not included in this scan.  It
    is searched first unconditionally and cannot be shadowed by any provider
    regardless of position.
    """
    if position != "prepend":
        return  # append can never shadow entries that come before it

    current = os.environ.get("BITS_PATH", "")
    existing_dirs = [p for p in current.split(",") if p and os.path.isdir(p)]
    if not existing_dirs:
        return  # nothing on BITS_PATH yet — no shadowing possible

    incoming_recipes = {
        recipe_file_name(f) for f in recipe_files(incoming_dir, include_defaults=True)
    }
    if not incoming_recipes:
        return  # empty provider directory — nothing to shadow

    label = (
        "Provider %r" % provider_name
        if provider_name
        else "Directory %r" % incoming_dir
    )
    for existing_dir in existing_dirs:
        existing_recipes = {
            recipe_file_name(f) for f in recipe_files(existing_dir, include_defaults=True)
        }
        shadowed = incoming_recipes & existing_recipes
        if shadowed:
            warning(
                "%s is being prepended and will shadow %d recipe(s) already "
                "visible from %s: %s\n"
                "  Expected if this provider is meant to override them; to keep\n"
                "  the existing recipes first use:\n"
                "    --provider-policy %s:append",
                label, len(shadowed), existing_dir,
                ", ".join(sorted(shadowed)),
                provider_name or "?",
            )


def _add_to_bits_path(
    directory: str,
    recipe_position: str = "append",
    provider_name: str = "",
    policy: dict = None,
) -> None:
    """Extend the in-process ``BITS_PATH`` with *directory*.

    The change is written to ``os.environ`` so that every subsequent call to
    ``getConfigPaths`` (which reads ``BITS_PATH``) picks it up.

    Position resolution (highest priority first)
    --------------------------------------------
    1. **User policy** — if *provider_name* appears in *policy* the value
       there wins unconditionally.
    2. **Recipe default** — ``repository_position`` from the provider recipe,
       but only when it is ``"append"`` (the safe direction).  A recipe that
       asks for ``"prepend"`` is *downgraded* to ``"append"`` unless the user
       has explicitly granted prepend via *policy* (rule 1).
    3. **Built-in default** — ``"append"`` when nothing else applies.

    This means providers can never self-elevate to ``"prepend"`` without an
    explicit user opt-in, closing the class of recipe-controlled PATH-hijacking
    attacks described in the security analysis.
    """
    policy = policy or {}

    # Determine effective position
    if provider_name and provider_name in policy:
        position = policy[provider_name]
        if position != recipe_position:
            debug(
                "Provider %r: policy overrides recipe position %r → %r",
                provider_name, recipe_position, position,
            )
    elif recipe_position == "prepend" and provider_name:
        # Recipe asks for prepend but the user has not granted it — downgrade.
        warning(
            "Provider %r requested repository_position: prepend but no "
            "provider_policy entry grants it.  Falling back to append (safe "
            "default).  To allow prepend, pass:\n"
            "  --provider-policy %s:prepend",
            provider_name, provider_name,
        )
        position = "append"
    else:
        position = recipe_position

    # Warn before mutating BITS_PATH (Solution B — shadow detection)
    _check_for_shadows(directory, position, provider_name)

    current = os.environ.get("BITS_PATH", "")
    parts = [p for p in current.split(",") if p]
    if directory in parts:
        debug("Provider dir already in BITS_PATH: %s", directory)
        return
    if position == "prepend":
        parts.insert(0, directory)
    else:
        parts.append(directory)
    os.environ["BITS_PATH"] = ",".join(parts)
    debug("BITS_PATH updated (%s): %s", position, os.environ["BITS_PATH"])


def _apply_provider_override(spec, pkg, overrides, defaults, default_vars):
    """Apply the defaults ``overrides:`` for a repository provider onto its spec.

    Repository providers are cloned on this early path, *before* getPackageList's
    override pass runs, so a ``overrides: <provider>: {source, tag}`` in the
    active defaults would otherwise be silently ignored. Honour the clone-relevant
    fields (``source``, ``tag``) here so e.g. a stacks-style config can point a
    provider at a fork or branch::

        variables: {lcgversion: main}
        overrides:
          lcg.bits:
            source: https://gitlab.cern.ch/sft/stacks/bits/lcg.bits
            tag: "%(lcgversion)s"

    ``%(var)s`` in the override value is expanded from the defaults ``variables:``
    (same engine recipes use). No-op when there is no override for *pkg*.
    """
    if not spec or not overrides:
        return spec
    ov = overrides.get((pkg or "").lower())
    if not ov:
        return spec
    for field in ("source", "tag"):
        if ov.get(field) is None:
            continue
        val = str(ov[field])
        if "%(" in val:
            try:
                val = resolve_spec_data(spec, val, defaults or ["release"],
                                        default_vars=default_vars, strict=True)
            except Exception as exc:   # pylint: disable=broad-except
                debug("provider override: could not expand %r for '%s' (%s)",
                      val, pkg, exc)
        spec[field] = val
    return spec


def _try_read_spec(pkg_lower: str, config_dir: str, taps: dict):
    """Try to locate and parse only the YAML header of *pkg_lower*.

    Returns an ``OrderedDict`` spec on success, ``None`` if the recipe is not
    found on the current ``BITS_PATH`` (without terminating the process).
    """
    generated = getGeneratedPackages(config_dir)
    for pkg_dir in getConfigPaths(config_dir):
        gen_pkgs_for_dir = generated.get(pkg_dir, {})
        if pkg_lower in gen_pkgs_for_dir:
            meta = gen_pkgs_for_dir[pkg_lower]
            filename = "generate:{}@{}".format(pkg_lower, meta["version"])
            gen_pkgs = gen_pkgs_for_dir
        else:
            filename = checkForFilename(taps, pkg_lower, pkg_dir)
            if not exists(filename):
                continue
            gen_pkgs = {}

        err, spec, _ = parseRecipe(getRecipeReader(filename, config_dir, gen_pkgs, repo_dir=pkg_dir))
        if err or spec is None:
            continue
        return spec
    return None


# ── Clone / cache a provider repository ────────────────────────────────────

def clone_or_update_provider(
    spec: OrderedDict,
    work_dir: str,
    reference_sources: str,
    fetch_repos: bool,
) -> tuple:
    """Clone (or reuse a cached checkout of) the repository described by *spec*.

    Returns ``(checkout_dir, commit_hash)`` where *checkout_dir* is the local
    directory that should be added to ``BITS_PATH``.

    The function follows the same mirror-then-clone pattern used by the main
    build system:

    1. Create / update a bare *mirror* of the source repository under
       *reference_sources* (same directory that ``--reference-sources`` uses).
    2. Resolve ``tag`` to an actual commit hash via ``ls-remote``.
    3. If a checkout for that hash already exists (cache hit), reuse it.
    4. Otherwise clone from the mirror into the cache directory and check
       out the requested tag.
    """
    package = spec["package"]
    source = spec.get("source", "")
    tag = spec.get("tag", spec.get("version", "HEAD"))

    dieOnError(not source,
               "Repository provider '%s' has no 'source' URL." % package)

    scm = Git()
    cache_root = _provider_cache_root(work_dir, package)
    os.makedirs(cache_root, exist_ok=True)

    # ── 1. Update / create bare mirror ──────────────────────────────────
    # Always refresh the mirror when a cached checkout already exists so that
    # we can detect upstream changes on every run (the user may have tagged a
    # new version of the provider repository since the last build).  On the
    # very first clone there is no cache yet, so we respect the caller's
    # ``fetch_repos`` flag to avoid unnecessary network access.
    has_cached_checkout = exists(join(cache_root, "latest"))
    mirror_spec = OrderedDict(spec)
    mirror_spec["scm"] = scm
    mirror_spec["is_devel_pkg"] = False
    updateReferenceRepoSpec(
        reference_sources, package, mirror_spec,
        fetch=fetch_repos or has_cached_checkout,
        usePartialClone=True, allowGitPrompt=False,
    )
    mirror_dir = mirror_spec.get("reference")

    # ── 2. Resolve tag → commit hash ────────────────────────────────────
    def _resolve(repo):
        try:
            refs = scm.parseRefs(logged_scm(scm, package, reference_sources,
                                            scm.listRefsCmd(repo), ".",
                                            prompt=False, logOutput=False))
        except SystemExit:
            refs = {}
        return refs, (refs.get("refs/tags/" + tag) or refs.get("refs/heads/" + tag)
                      or refs.get(tag))

    scm_refs, found = _resolve(mirror_dir or source)
    if not found and mirror_dir and tag != "HEAD" and not _COMMIT_RE.match(tag):
        scm_refs, found = _resolve(source)      # the mirror may predate the tag
    commit_hash = found or tag  # fall-back: tag is already a raw commit hash
    # A name that is no branch, tag or commit would only fail later, at checkout.
    dieOnError(commit_hash == tag and tag != "HEAD" and not _COMMIT_RE.match(tag),
               "Repository provider '%s': %s '%s' in %s." % (
                   package, "no branch or tag" if scm_refs else
                   "cannot list the branches and tags to find", tag, source))
    short_hash = commit_hash[:10] if len(commit_hash) > 10 else commit_hash
    # Safety: an empty hash would collapse checkout_dir to cache_root itself,
    # causing shutil.rmtree to wipe the entire package cache on the next step.
    dieOnError(not short_hash,
               "commit_hash resolved to empty string for provider '%s' tag '%s' — "
               "refusing to construct checkout_dir to prevent clobbering the "
               "package cache." % (package, tag))

    # M2: optional integrity pin. When the provider recipe declares ``commit:``,
    # the resolved commit MUST match it — so a force-push or account compromise
    # that moves ``tag`` to a different commit fails the build fail-closed instead
    # of silently changing what is cloned and built. Accepts a full hash or a
    # >= 7-char prefix; moving the pin is a deliberate, reviewed recipe change.
    pin = str(spec.get("commit") or "").strip().lower()   # blank/None -> no pin
    if pin:
        got = str(commit_hash).lower()
        dieOnError(len(pin) < 7 or not got.startswith(pin),
                   "Repository provider '%s' is pinned to commit '%s' but tag '%s' "
                   "resolves to '%s' — refusing to build (the branch moved, or the "
                   "pin is malformed). Update the `commit:` pin deliberately if this "
                   "change is intended." % (package, pin, tag, commit_hash))
        debug("provider %s: commit %s verified against pin %s", package, short_hash, pin)

    checkout_dir = join(cache_root, short_hash)

    # ── 3./4. Cache hit, else clone + checkout, one bits at a time ──────────
    # Under the lock a checkout without its marker is a failed or killed earlier
    # attempt (the cache root is this provider's own), so it is redone.
    with _cache_lock(cache_root, package):
        marker = join(checkout_dir, ".bits_provider_ok")
        if exists(marker):
            debug("Provider '%s' is up-to-date (cache hit @ %s)", package, short_hash)
            symlink(short_hash, join(cache_root, "latest"))
            return checkout_dir, commit_hash

        banner("Fetching repository provider '%s' @ %s", package, tag)
        if exists(checkout_dir):
            info("Removing an unfinished checkout of provider '%s' at %s", package, checkout_dir)
        shutil.rmtree(checkout_dir, ignore_errors=True)

        err, out = scm.exec(
            scm.cloneSourceCmd(source, checkout_dir, mirror_dir, usePartialClone=True),
            directory=".", check=False,
        )
        dieOnError(err,
                   "Failed to clone repository provider '%s' from %s:\n%s"
                   % (package, source, out))

        err, out = scm.exec(
            scm.checkoutCmd(tag), directory=checkout_dir, check=False,
        )
        dieOnError(err,
                   "Failed to check out tag '%s' for provider '%s':\n%s"
                   % (tag, package, out))

        # Ensure the checkout directory exists (the actual git clone creates it,
        # but tests or edge-cases may not – makedirs is idempotent).
        os.makedirs(checkout_dir, exist_ok=True)

        # Write the completion marker so subsequent runs get a cache hit
        with open(marker, "w") as fh:
            fh.write(commit_hash + "\n")

        symlink(short_hash, join(cache_root, "latest"))
        banner("Provider '%s' ready at %s", package, checkout_dir)
        return checkout_dir, commit_hash


@contextmanager
def _cache_lock(cache_root: str, package: str):
    """Hold *cache_root*'s lock: another bits checking this provider out is waited
    for. Where there is no lock to be had (permissions, NFS) it goes on without."""
    path, fd = join(cache_root, ".lock"), None
    for flags in (os.O_RDWR | os.O_CREAT, os.O_RDONLY):   # another user's lock file
        try:
            fd = os.open(path, flags, 0o666)
            break
        except OSError:
            continue
    try:
        if fd is None:
            raise OSError("cannot open it")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            info("Waiting for another bits checking out provider '%s'", package)
            fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError as e:
        warning("Provider '%s': cannot lock %s (%s); going on without it", package, path, e)
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)   # releases the lock


# ── Always-on provider loading ───────────────────────────────────────────────

def _parse_provider_url(url_spec: str) -> tuple:
  """Parse a provider URL with an optional ``@tag`` suffix.

  Returns ``(url, tag)`` where *tag* defaults to ``"main"`` when not given::

      _parse_provider_url("https://github.com/org/repo.git")
      # → ("https://github.com/org/repo.git", "main")

      _parse_provider_url("https://github.com/org/repo.git@stable")
      # → ("https://github.com/org/repo.git", "stable")
  """
  url, sep, tag = url_spec.partition("@")
  return url.strip(), (tag.strip() or "main")


def _make_bits_providers_spec(url: str, tag: str) -> OrderedDict:
  """Synthesise the virtual ``bits-providers`` provider spec from a URL + tag.

  The returned spec matches the layout bits.rc users would write by hand::

      package: bits-providers
      version: "1"
      source: <url>
      tag: <tag>
      provides_repository: true
      always_load: true
      repository_position: prepend
  """
  return OrderedDict([
    ("package",               BITS_PROVIDERS_PACKAGE),
    ("version",               "1"),
    ("source",                url),
    ("tag",                   tag),
    ("provides_repository",   True),
    ("always_load",           True),
    ("repository_position",   "append"),
  ])


def load_always_on_providers(
  config_dir: str,
  work_dir: str,
  reference_sources: str,
  fetch_repos: bool,
  bits_providers: str = None,
  taps: dict = None,
  provider_policy: dict = None,
  force_tracked: bool = False,
  overrides: dict = None,
  defaults: list = None,
  default_vars: dict = None,
) -> dict:
  """Clone providers that must be loaded unconditionally before any
  dependency-graph traversal.

  Two sources of always-on providers are consulted in order:

  1. **``bits_providers`` / ``BITS_PROVIDERS``** — when *bits_providers* is
     non-empty a virtual :data:`BITS_PROVIDERS_PACKAGE` recipe is synthesised
     from the URL (with an optional ``@tag`` suffix, default ``main``) and
     cloned immediately.  This corresponds to the auto-constructed recipe::

         package: bits-providers
         version: "1"
         source: <url>
         tag: <tag>
         provides_repository: true
         always_load: true
         repository_position: prepend

  2. **``always_load: true`` recipes in the primary config dir** — every
     recipe file in *config_dir* that declares **both** ``provides_repository:
     true`` and ``always_load: true`` is cloned before ``getPackageList``
     runs.  A recipe named ``bits-providers`` is skipped here when source 1
     already handled it (avoiding a double-clone).

  Returns a ``{checkout_dir: (package_name, commit_hash)}`` dict in the same
  format as :func:`fetch_repo_providers_iteratively`, so its entries can be
  merged into the final ``provider_dirs`` for build-hash propagation.

  Failures in individual clones are logged as warnings and do not abort the
  build, so a temporarily unreachable provider repository does not block work
  on packages that do not depend on it.
  """
  provider_dirs: dict = {}
  taps = taps or {}
  policy = provider_policy or {}

  # ── 1. BITS_PROVIDERS / bits.rc ``providers`` ───────────────────────────
  if bits_providers:
    url, tag = _parse_provider_url(bits_providers)
    spec = _make_bits_providers_spec(url, tag)
    debug("Always-on provider from BITS_PROVIDERS: %s @ %s", url, tag)
    try:
      checkout_dir, commit_hash = clone_or_update_provider(
        spec, work_dir, reference_sources, fetch_repos,
      )
      _add_to_bits_path(
        checkout_dir,
        recipe_position=spec["repository_position"],
        provider_name=BITS_PROVIDERS_PACKAGE,
        policy=policy,
      )
      provider_dirs[checkout_dir] = (BITS_PROVIDERS_PACKAGE, commit_hash)
    except SystemExit:
      warning(
        "Failed to load BITS_PROVIDERS from %s — continuing without it.",
        bits_providers,
      )

  # ── 2. ``always_load: true`` recipes in the primary config dir ──────────
  for sh_path in recipe_files(abspath(config_dir), include_defaults=True):
    try:
      err, spec, _ = parseRecipe(getRecipeReader(sh_path, repo_dir=config_dir))
    except Exception as exc:
      # Every recipe is scanned here; a broken one is reported when it is used.
      debug("%s: skipped while looking for always_load providers: %s", sh_path, exc)
      continue
    if err or spec is None:
      continue
    if not (spec.get("always_load") and spec.get("provides_repository")):
      continue
    pkg = spec["package"]
    # Skip if BITS_PROVIDERS already loaded a recipe with the reserved name so
    # we do not clone the same (or a conflicting) repository twice.
    if pkg == BITS_PROVIDERS_PACKAGE and bits_providers:
      debug("Skipping always_load recipe '%s': already handled via BITS_PROVIDERS",
            pkg)
      continue
    debug("Always-loading provider '%s' from config dir", pkg)
    # Same defaults `overrides: <provider>: {source, tag}` as the iterative path.
    _apply_provider_override(spec, pkg, overrides, defaults, default_vars)
    try:
      _local = None if force_tracked else _local_provider_dir(config_dir, pkg)
      if _local:
        checkout_dir, commit_hash = _local, _local_provider_hash(_local)
        info("Using local checkout of provider '%s' at %s (commit %s)",
             pkg, _local, commit_hash[:12])
      else:
        checkout_dir, commit_hash = clone_or_update_provider(
          spec, work_dir, reference_sources, fetch_repos,
        )
      _add_to_bits_path(
        checkout_dir,
        recipe_position=spec.get("repository_position", "append"),
        provider_name=pkg,
        policy=policy,
      )
      provider_dirs[checkout_dir] = (pkg, commit_hash)
    except SystemExit:
      warning(
        "Failed to always-load provider '%s' — continuing without it.", pkg,
      )

  if provider_dirs:
    banner(
      "Always-on providers loaded:\n%s",
      "\n".join(
        "  %-20s  %s  (commit %s)" % (name, checkout, commit[:10])
        for checkout, (name, commit) in provider_dirs.items()
      ),
    )

  return provider_dirs


# ── CWD recipe-directory detection ─────────────────────────────────────────

def cwd_is_recipe_dir() -> bool:
  """Return True if the current working directory looks like a bits recipe repo.

  The definitive marker of a bits recipe repository is the presence of a
  ``defaults-release.sh`` file.  Every community recipe repo ships one so
  that bits knows which default build profile to apply.  Checking for this
  specific file avoids false-positive matches on arbitrary directories that
  happen to contain ``*.sh`` files with YAML headers.

  This check is intentionally fast (a single ``os.path.exists`` call) so it
  can be called on every ``bits build`` invocation without measurable overhead.
  """
  return os.path.exists("defaults-release.sh")


def no_recipes_hint(config_dir):
  """What to do when *config_dir* holds no recipe repository: check out the
  community's repository first and run bits inside it (aliBuild: alidist)."""
  where = os.path.abspath(config_dir)
  if os.environ.get("BITS_BRANDING", "").strip().lower() == "alibuild":
    return ("No recipes in %s. Check them out first:\n"
            "  aliBuild init        # checks out alidist here\n"
            "or point -c/--config-dir at a recipe directory." % where)
  return ("No recipe repository in %s. bits builds from a community recipe\n"
          "repository: check yours out first and run bits inside it, e.g.\n"
          "  git clone https://github.com/bitsorg/stacks.bits && cd stacks.bits\n"
          "  # or: bits init stacks.bits && cd stacks.bits   (alice.bits, lhcb.bits, ...)\n"
          "or point -c/--config-dir at one." % where)


def resolve_config_dir(args):
  """Resolve ``args.configDir`` in place: when it is the default and the current
  directory looks like a checked-out recipe repo, use ``.``; then abort with a
  'bits init' hint if no recipes are found. This is the read-only form used by
  ``status``/``cvmfs-path``; the ``build`` path additionally network-bootstraps a
  config dir before the same final check."""
  if not exists(args.configDir):
    _default = os.environ.get("BITS_REPO_DIR", "alidist")
    if args.configDir == _default and cwd_is_recipe_dir():
      debug("Recipe files detected in current directory; using '.' as config dir")
      args.configDir = "."
  dieOnError(not exists(args.configDir), no_recipes_hint(args.configDir))


# ── Local provider shadowing ────────────────────────────────────────────────

def _local_provider_dir(config_dir, package):
  """Return ``<config_dir>/<package>`` when it is a local directory of recipes.

  Lets a repository provider that is already DECLARED (a ``provides_repository``
  recipe) but also checked out locally next to its recipe be used from that
  checkout instead of cloned — mirroring how a locally checked-out package
  shadows its source. Only a declared provider is ever shadowed; this never
  scans for undeclared directories, so the recipe/package discovery path is
  unchanged (the local dir simply takes the clone's place on ``BITS_PATH``).
  """
  d = join(abspath(config_dir), package)
  if recipe_files(d, include_defaults=True):
    return d
  return None


def _local_provider_hash(directory):
  """Best-effort reproducible identity of a local provider checkout: the git
  HEAD commit (plus a ``-dirty`` marker when the tree has changes), or
  ``local`` when the directory is not a git checkout."""
  scm = Git()
  err, out = scm.exec(("rev-parse", "HEAD"), directory=directory, check=False)
  if err or not out.strip():
    return "local"
  commit = out.strip()
  err2, dirty = scm.exec(("status", "--porcelain"), directory=directory, check=False)
  if not err2 and dirty.strip():
    warning("Local provider checkout %s has uncommitted changes; recording "
            "provenance as %s-dirty.", directory, commit[:10])
    return commit + "-dirty"
  return commit


# ── Backward-compat bootstrap ───────────────────────────────────────────────

def bootstrap_default_config(args, work_dir: str) -> Optional[str]:
  """Bootstrap a recipe repository when the config dir does not exist.

  Called when ``bits build <PKG>`` names a missing recipe directory with ``-c``
  (the default, ``.``, always exists).  The lookup order for which community
  recipe repo to clone is:

  1. **``$BITS_COMMUNITY``** — if set to e.g. ``LHCB``, bits looks for
     ``lhcb.bits.sh`` in the bits-providers checkout.
  2. **``default.bits.sh``** — legacy fallback; current bits-providers no longer
     ships one, so with no organisation nothing is bootstrapped.

  Procedure:

  1. Fetch **bits-providers** (using the URL from ``args.bits_providers``).
  2. Resolve the candidate recipe filename: ``<org>.bits.sh`` or
     ``default.bits.sh``.
  3. Parse that recipe and clone the ``source`` repository it points to.
  4. Return the local checkout path (caller assigns it to ``args.configDir``).

  Returns ``None`` when any step cannot proceed; the caller decides whether
  to die or show the normal "missing config dir" error.
  """
  bits_providers_url = getattr(args, "bits_providers", None)
  if not bits_providers_url:
    return None

  reference_sources = getattr(args, "referenceSources", "")
  fetch_repos = getattr(args, "fetchRepos", True)

  # ── 1. Clone / update bits-providers ──────────────────────────────────
  url, tag = _parse_provider_url(bits_providers_url)
  spec = _make_bits_providers_spec(url, tag)
  try:
    info("Bootstrapping: fetching bits-providers from %s …", url)
    providers_checkout, _ = clone_or_update_provider(
      spec, work_dir, reference_sources, fetch_repos,
    )
  except SystemExit:
    warning("Bootstrap failed: could not clone bits-providers from %s", url)
    return None

  # ── 2. Resolve candidate recipe file ──────────────────────────────────
  # Prefer <organisation>.bits.sh when $BITS_COMMUNITY is set; default.bits.sh
  # is a legacy fallback (no longer in bits-providers). The organisation is given
  # uppercase (e.g. "ALICE", "LHCB"), the bits-providers filenames are lowercase
  # (alice.bits.sh, lhcb.bits.sh).
  organisation = (getattr(args, "organisation", None) or "").lower()
  candidates = []
  if organisation:
    candidates.append(("%s.bits" % organisation, organisation))
  candidates.append(("default.bits", "default"))

  chosen_sh = None
  chosen_label = None
  for name, label in candidates:
    path = checkForFilename({}, name, providers_checkout)
    if exists(path):
      chosen_sh = path
      chosen_label = label
      break

  if chosen_sh is None:
    if organisation:
      debug(
        "Bootstrap: neither %s.bits.sh nor default.bits.sh found in "
        "bits-providers — cannot auto-configure",
        organisation,
      )
    else:
      debug("Bootstrap: no default.bits.sh in bits-providers — nothing to auto-configure")
    return None

  try:
    err, default_spec, _ = parseRecipe(getRecipeReader(chosen_sh, repo_dir=providers_checkout))
  except Exception as exc:
    warning("Bootstrap: could not parse %s.bits.sh: %s", chosen_label, exc)
    return None
  if err or default_spec is None:
    warning("Bootstrap: parse error in %s.bits.sh: %s", chosen_label, err)
    return None

  default_source = default_spec.get("source", "")
  if not default_source:
    warning("Bootstrap: %s.bits.sh has no 'source' URL", chosen_label)
    return None

  # ── 3. Clone the config repository ────────────────────────────────────
  try:
    info(
      "Bootstrapping: cloning %s recipe repository from %s …",
      chosen_label, default_source,
    )
    checkout_dir, _ = clone_or_update_provider(
      default_spec, work_dir, reference_sources, fetch_repos,
    )
  except SystemExit:
    warning(
      "Bootstrap failed: could not clone %s config repository from %s",
      chosen_label, default_source,
    )
    return None

  info("Bootstrap complete: using recipe repository at %s", checkout_dir)
  # The org-pointer recipe (e.g. alice.bits.sh) is itself a provider recipe, and
  # its own ``requires`` names sibling provider repositories the recipe repo
  # depends on (e.g. alidist.bits, which supplies the base recipes). Stash them so
  # doBuild can seed provider discovery with them — otherwise a base provider that
  # supplies needed recipes but is not itself a build-graph dependency would never
  # be loaded (the dependency walk starts from the build target, not the repo).
  try:
    args._bootstrap_provider_requires = (
      list(default_spec.get("requires", []))
      + list(default_spec.get("build_requires", []))
    )
  except (AttributeError, TypeError):
    # A recipe whose requires cannot be listed seeds no sibling providers.
    pass
  return checkout_dir


def resolve_registry_repo(args, name: str, work_dir: str, quiet: bool = False):
  """Look up *name* (e.g. ``alice.bits``) in the bits-providers registry and
  return the parsed registry recipe (an OrderedDict with at least ``source``;
  also ``tag``/``version`` and any ``requires``), or ``None`` if there is no
  registry configured or no ``<name>.sh`` entry.

  Used by ``bits init <group>.bits`` to check out a recipe repository named in
  the provider registry (the caller clones it), and by the package-init path to
  read a checked-out group's own ``requires`` for provider-discovery seeding.
  *quiet* suppresses the warnings, for best-effort callers.
  """
  def _warn(*a):
    if not quiet:
      warning(*a)

  bits_providers_url = getattr(args, "bits_providers", None)
  if not bits_providers_url:
    _warn("No provider registry is configured (BITS_PROVIDERS); cannot resolve '%s'.",
          name)
    return None
  reference_sources = getattr(args, "referenceSources", "")
  fetch_repos = getattr(args, "fetchRepos", True)

  url, tag = _parse_provider_url(bits_providers_url)
  try:
    providers_checkout, _ = clone_or_update_provider(
      _make_bits_providers_spec(url, tag), work_dir, reference_sources, fetch_repos)
  except SystemExit:
    _warn("Could not fetch the provider registry from %s.", url)
    return None

  sh = checkForFilename({}, name, providers_checkout)
  if not exists(sh):
    _warn("No '%s.sh' in the provider registry %s.", name, url)
    return None
  try:
    err, reg_spec, _ = parseRecipe(getRecipeReader(sh, repo_dir=providers_checkout))
  except Exception as exc:  # pylint: disable=broad-except
    _warn("Could not parse %s.sh from the registry: %s", name, exc)
    return None
  if err or reg_spec is None:
    _warn("Parse error in %s.sh from the registry: %s", name, err)
    return None
  if not reg_spec.get("source", ""):
    _warn("Registry entry %s.sh has no 'source' URL.", name)
    return None
  return reg_spec


# ── Iterative provider discovery ────────────────────────────────────────────

def announce_providers(provider_dirs: dict) -> None:
    """Print the 'Repository providers loaded' banner for *provider_dirs*."""
    if provider_dirs:
        banner(
            "Repository providers loaded:\n%s",
            "\n".join(
                "  %s  ->  %s  (commit %s)" % (name, checkout, commit[:10])
                for checkout, (name, commit) in provider_dirs.items()
            ),
        )


def fetch_repo_providers_iteratively(
    packages: list,
    config_dir: str,
    work_dir: str,
    reference_sources: str,
    fetch_repos: bool,
    taps: dict,
    provider_policy: dict = None,
    overrides: dict = None,
    defaults: list = None,
    default_vars: dict = None,
    force_tracked: bool = False,
    announce: bool = True,
) -> dict:
    """Discover, clone, and register all repository-provider packages
    reachable from the *packages* list.

    Returns a dict ``{checkout_dir: (package_name, commit_hash)}`` suitable
    for passing to ``getPackageList`` as *provider_dirs*.

    Algorithm
    ---------
    Each outer iteration does a depth-first walk of the dependency graph
    using whatever is currently on ``BITS_PATH``.  When a package with
    ``provides_repository: true`` is encountered for the first time, its
    repository is cloned and added to ``BITS_PATH``; the walk then restarts
    from scratch so that recipes newly visible on the extended path (including
    any providers *inside* the freshly-cloned repository) are discovered.
    The loop terminates when a full walk completes without finding any new
    providers (stable point) or after ``MAX_PROVIDER_ITERATIONS`` restarts.
    """
    # checkout_dir -> (pkg_name, commit_hash)
    provider_dirs: dict = {}
    policy = provider_policy or {}
    # package names already cloned (avoids re-cloning on every restart)
    cloned: set = set()
    # provider name -> tag it was actually cloned at, so we can warn when a
    # later reference asks for a *different* version of an already-loaded
    # provider (which is silently ignored — one version per provider per build).
    cloned_tag: dict = {}
    warned_version_conflicts: set = set()
    # packages we have successfully read (cache to avoid re-parsing)
    resolved: dict = {}
    # packages that couldn't be found on the most recent full walk
    not_found: set = set()

    for iteration in range(MAX_PROVIDER_ITERATIONS):
        debug("Provider discovery: starting iteration %d", iteration + 1)

        found_new_provider = False
        # Packages to visit in this walk.  After a provider is cloned, we
        # also re-queue anything that was "not found" in previous walks
        # because it might now be reachable.
        queue = list(packages)
        visited: set = set()

        while queue:
            pkg = queue.pop(0)
            pkg_lower = pkg.lower()

            if pkg_lower in visited:
                continue
            visited.add(pkg_lower)

            # Use cached spec when available
            if pkg in resolved:
                spec = resolved[pkg]
            else:
                spec = _try_read_spec(pkg_lower, config_dir, taps)
                if spec is None:
                    not_found.add(pkg)
                    continue
                # Honour `overrides: <provider>: {source, tag}` from the active
                # defaults — this early path predates getPackageList's override
                # pass, so without this a provider fork/branch could not be
                # selected from defaults.
                _apply_provider_override(spec, pkg, overrides, defaults, default_vars)
                resolved[pkg] = spec
                not_found.discard(pkg)

            # ── New provider found ───────────────────────────────────────
            if spec.get("provides_repository") and pkg not in cloned:
                _local = None if force_tracked else _local_provider_dir(config_dir, pkg)
                if _local:
                    checkout_dir, commit_hash = _local, _local_provider_hash(_local)
                    info("Using local checkout of provider '%s' at %s (commit %s)",
                         pkg, _local, commit_hash[:12])
                else:
                    checkout_dir, commit_hash = clone_or_update_provider(
                        spec, work_dir, reference_sources, fetch_repos,
                    )
                _add_to_bits_path(
                    checkout_dir,
                    recipe_position=spec.get("repository_position", "append"),
                    provider_name=pkg,
                    policy=policy,
                )
                provider_dirs[checkout_dir] = (pkg, commit_hash)
                cloned.add(pkg)
                cloned_tag[pkg] = spec.get("tag", spec.get("version", "HEAD"))

                # Invalidate the resolved-spec cache for packages that were
                # not previously findable; they may now be reachable via the
                # newly-added directory.
                for missed in list(not_found):
                    resolved.pop(missed, None)
                queue.extend(not_found)

                found_new_provider = True
                break  # restart the walk with the extended BITS_PATH

            # ── Enqueue transitive dependencies ─────────────────────────
            deps = (
                list(spec.get("requires", []))
                + list(spec.get("build_requires", []))
            )
            # Warn if any dependency asks for a *specific* version of a provider
            # repository that is already loaded at a different one. A repository
            # provider is cloned once per build (deduped by name, at the tag from
            # its provider recipe), so the version pin here is silently ignored —
            # make that visible instead of mysterious.
            for _r in deps:
                try:
                    _dep_name, _matcher, _pin = _parse_req_matcher(_r)
                except Exception:  # pylint: disable=broad-except
                    # Only a diagnostic is at stake: a requirement that does
                    # not parse is reported where it is resolved.
                    continue
                if _pin and _dep_name in cloned and _pin != cloned_tag.get(_dep_name):
                    _key = (_dep_name, _pin)
                    if _key not in warned_version_conflicts:
                        warned_version_conflicts.add(_key)
                        warning(
                            "%s requests provider repository '%s' at version '%s', "
                            "but it is already loaded at '%s' (first reference wins). "
                            "The requested version is IGNORED: a provider repo is "
                            "loaded once per build, at the tag from its provider "
                            "recipe. Set '%s' as that recipe's tag (or an @tag on its "
                            "source URL) if every consumer in this build should use it.",
                            spec.get("package", pkg), _dep_name, _pin,
                            cloned_tag.get(_dep_name, "?"), _pin)
            queue.extend(r for r in deps if r.lower() not in visited)

        if not found_new_provider:
            debug("Provider discovery stable after %d iteration(s).", iteration + 1)
            break
    else:
        warning(
            "Reached the maximum number of provider-discovery iterations (%d). "
            "Some repository providers may not have been loaded.",
            MAX_PROVIDER_ITERATIONS,
        )

    if announce:
        announce_providers(provider_dirs)

    return provider_dirs
