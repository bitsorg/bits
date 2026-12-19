# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Defaults profile handling: read and merge the ``defaults-*.sh`` chain, resolve
per-package family/override policy, and validate a package against the selected
defaults. Sits above the recipe layer (it reads defaults recipes) and imports the
list-coercion primitive from utilities."""

import fnmatch
import json
import os
import sys
from collections import OrderedDict
from os.path import exists

from bits.log import banner, debug, die_on_error, info
from bits.recipes.matchers import resolve_variables
from bits.recipes.reader import get_recipe_reader, parse_recipe
from bits.paths import get_config_paths, resolve_defaults_filename
from bits.utilities import as_list

# Recipe keys that change what a package fetches (its sources, tag, patches).
SOURCE_KEYS = frozenset({"version", "tag", "source", "sources", "patches"})


def override_key(key):
  """An override's key as the overrides are kept: the package regex lowercased
  (anything from an @ on dropped), the :matcher as written."""
  pkg, sep, matcher = str(key).split("@", 1)[0].partition(":")
  return pkg.lower() + sep + matcher


def validate_defaults(final_pkg_spec, defaults):
  if "valid_defaults" not in final_pkg_spec:
    return (True, "", [])
  valid_defaults = as_list(final_pkg_spec["valid_defaults"])
  non_string_defaults = [x for x in valid_defaults if not isinstance(x, str)]
  if non_string_defaults:
    return (False, "valid_defaults needs to be a string or a list of strings. Found %s." % non_string_defaults, [])
  defaults_list = as_list(defaults)
  invalid_defaults = [d for d in defaults_list if d not in valid_defaults]
  if not invalid_defaults:
    return (True, "", valid_defaults)
  return (False, "Cannot compile %s with `%s' default. Valid defaults are\n%s" %
                  (final_pkg_spec["package"],
                   ", ".join(invalid_defaults),
                   "\n".join([" - " + x for x in valid_defaults])), valid_defaults)

def incompatible_flavor_defaults(valid_defaults, defaults, defaults_meta=None):
  """Evaluate the valid_defaults gate for a chained-defaults build, ignoring
  structural/overlay layers.

  Packages declare ``valid_defaults`` to gate on build *flavors* (e.g. ``o2``,
  ``o2-epn``). Structural layers are not flavors and must be ignored: the
  always-present ``release`` base, and any default whose file declares
  ``valid_defaults_exempt: true`` (e.g. the ``alidist`` variant). Their names
  are collected by :func:`read_defaults` into ``defaults_meta['_valid_defaults_exempt']``.

  Returns ``(bad, missing)``:

  * ``bad``     – chosen flavor defaults the packages do not accept;
  * ``missing`` – ``True`` when the packages require a flavor
    (``valid_defaults`` is non-empty, or None) but only structural layers were selected.

  When *valid_defaults* is an empty list (no package restricts defaults, e.g. a
  plain LCG build) the build is always compatible and ``([], False)`` is returned.
  ``None`` (get_package_list: the packages' lists have no profile in common)
  accepts no flavor: every chosen one is bad.
  """
  exempt = set((defaults_meta or {}).get("_valid_defaults_exempt", ()))
  exempt.add("release")
  flavors = [d for d in defaults if d not in exempt]
  if valid_defaults is None:
    return (flavors, not flavors)
  if not valid_defaults:
    return ([], False)
  bad = [d for d in flavors if d not in valid_defaults]
  return (bad, not flavors)




def valid_defaults_text(valid_defaults):
  """The profiles the packages accept, for a message; None: they have none in common."""
  if valid_defaults is None:
    return "none: the packages' valid_defaults lists have no profile in common"
  return "\n- ".join(sorted(valid_defaults))


def merge_dicts(dict1, dict2, skip_keys=None) -> OrderedDict:
  """
  Merge two ordered dictionaries where dict2's keys updates dict1's keys recursively.

  Args:
      dict1: First dictionary (base)
      dict2: Second dictionary (updates)
      skip_keys: Set of keys to skip during merge (won't be updated from dict2)

  Returns:
      OrderedDict with merged values
  """
  if dict2 is None:
    return dict1.copy()
  if skip_keys is None:
    skip_keys = set()

  # Add all keys from dict1 first
  merged = dict1.copy()

  # Overwrite with dict2's values and add new keys
  for key, value in dict2.items():
    # Skip keys that are in the skip list
    if key in skip_keys:
      continue

    if key not in merged:
      # Add new key from dict2
      merged[key] = value
    elif isinstance(merged[key], dict) and isinstance(value, dict):
      # Recursively merge nested ordered dictionaries
      merged[key] = merge_dicts(merged[key], value, skip_keys)
    elif isinstance(merged[key], list) and isinstance(value, list):
      # Merge lists, such as for "disabled"
      merged[key].extend(value)
    else:
      # Overwrite existing key
      merged[key] = value

  return merged

def resolve_pkg_family(defaults_meta: dict, package_name: str) -> str:
  """Return the package family for *package_name* from the defaults metadata.

  The ``package_family`` key in a defaults recipe is a mapping of the form::

      package_family:
        default: cms          # fallback when no pattern matches
        lcg:
          - ROOT
          - SCRAMV1
        cms:
          - data-*
          - coral

  Pattern matching uses :func:`fnmatch.fnmatch` (case-sensitive, ``*`` and
  ``?`` wildcards supported).  Families are tried in definition order; the
  first match wins.  If no pattern matches, the ``default`` family is
  returned.  If ``package_family`` is absent entirely, an empty string is
  returned so that the install path collapses to the legacy layout
  ``<arch>/<pkg>/<version>-<revision>``.

  **Defaults packages** (``defaults-*``) are always excluded from family
  assignment regardless of the ``package_family`` configuration, including the
  ``default:`` fallback.  These pseudo-packages carry configuration rather than
  installed software; assigning them to a family would corrupt their install
  path and break the ``init.sh`` sourcing chain for every downstream package.
  """
  # Defaults packages are special pseudo-packages and must never receive a
  # family.  The default: fallback in package_family would otherwise silently
  # pull them in, causing their SPECS/ and install paths to include a family
  # directory that nothing expects.
  if package_name.startswith("defaults-"):
    return ""
  family_cfg = defaults_meta.get("package_family")
  if not family_cfg or not isinstance(family_cfg, dict):
    return ""
  default_family = family_cfg.get("default", "")
  for family, patterns in family_cfg.items():
    if family == "default":
      continue
    if not isinstance(patterns, list):
      continue
    for pat in patterns:
      if fnmatch.fnmatch(package_name, str(pat)):
        return _checked_family(family)
  return _checked_family(default_family)


def _checked_family(family):
  """A family is a directory under the architecture: never one out of it."""
  family = str(family or "")
  die_on_error(bool(family) and any(p in ("", ".", "..") for p in family.split("/")),
             "package_family: %r is not a directory name under the architecture" % family)
  return family


# The build type a chain gets when it qualifies the architecture (a compiler
# profile's append_arch) but names none: every build of the same binaries then
# lands under one qualified architecture (…-gcc15-opt), never also …-gcc15.
DEFAULT_BUILD_TYPE = "opt"
_BUILD_TYPES = ("opt", "dbg")


def read_defaults(config_dir, defaults, error, architecture):
  """The merged defaults of the chain *defaults*, and their bodies.

  A chain that qualifies the architecture but names no build type (no profile
  marked ``own_hash_neutral``, such as defaults-opt / defaults-dbg) gets
  DEFAULT_BUILD_TYPE, when that profile can be found: it is inserted into
  *defaults* (in place, so every later step sees the chain actually built)
  before any trailing structural overlay, and exempt from recipes'
  valid_defaults (it was implied, not asked for).
  """
  meta, body = _read_defaults_chain(config_dir, defaults, error, architecture)
  if (meta.get("_append_arch_qualifiers") and not meta.get("_own_hash_drop_qualifiers")
      and not any(d in _BUILD_TYPES for d in defaults)
      and isinstance(defaults, list)
      and resolve_defaults_filename(DEFAULT_BUILD_TYPE, config_dir, fail_on_error=False)):
    exempt = set(meta.get("_valid_defaults_exempt") or ()) - {"release"}
    at = len(defaults)
    while at > 0 and defaults[at - 1] in exempt:
      at -= 1                                 # overlays stay last
    before = "::".join(defaults)
    defaults.insert(at, DEFAULT_BUILD_TYPE)
    info("--defaults %s names no build type: building %s", before, "::".join(defaults))
    meta, body = _read_defaults_chain(config_dir, defaults, error, architecture)

    # Implied, not asked for: a recipe's valid_defaults gate is not held against it.
    meta["_valid_defaults_exempt"] = list(meta.get("_valid_defaults_exempt") or []) + [
        DEFAULT_BUILD_TYPE]
  return meta, body


def read_defaults_with_variables(config_dir, defaults, error, architecture, flavours=None):
  """read_defaults, with the `variables:` resolved (gated entries, the predefined
  architecture variables, *flavours*): what a command that does not build needs
  for the (?NAME) matchers and for generated packages."""
  meta, body = read_defaults(config_dir, defaults, error, architecture)
  meta["variables"] = resolve_variables(meta.get("variables"), flavours or {}, architecture, defaults)
  return meta, body

def _read_defaults_chain(config_dir, defaults, error, architecture):
  defaults_meta = {}
  defaults_body = ""
  append_arch_qualifiers = []  # per-default append_arch values, in chain order
  own_hash_drop_qualifiers = []  # append_arch values own_hash pkgs drop (build-type)
  valid_defaults_exempt = []   # structural/overlay defaults, in chain order
  missing_defaults = []        # names with no defaults-<name>.sh on the search path
  defaults_dirs = {}           # name -> recipe dir its defaults file came from
  override_dirs = {}           # override key -> dir of the (last) profile setting it
  version_profiles = {}        # override key -> the (last) profile setting its version
  layout_dirs = set()          # repositories whose cvmfs.yaml is merged already

  # A repository's cvmfs.yaml never overrides a key that a more specific
  # repository's file set, whatever the chain order: first the group's (the
  # repository of the first profile after `release`, e.g. atlas.bits for
  # atlas::gcc15), then the search path (-c, then BITS_PATH).
  search = []
  group = [x for x in defaults if x != "release"][:1] or defaults[:1]
  group = [resolve_defaults_filename(x, config_dir, fail_on_error=False) for x in group]
  for d in [os.path.dirname(f) for f in group if f and exists(f)] + get_config_paths(config_dir):
    if os.path.abspath(d) not in search:
      search.append(os.path.abspath(d))
  layout_rank = {}             # layout key -> most specific rank that set it
  from bits.cvmfs.layout import read_layout_file, LAYOUT_KEYS
  _rank = lambda d: search.index(d) if d in search else len(search)

  def _layout(directory, meta):
    """*meta* with *directory*'s cvmfs.yaml merged in, without the keys a more
    specific repository set; its keys replace (a list does not add up)."""
    try:
      layout = read_layout_file(directory)
    except ValueError as exc:
      error(str(exc))
      sys.exit(1)
    rank = _rank(directory)
    keep = {k: v for k, v in layout.items() if layout_rank.get(k, rank + 1) > rank}
    if not keep:
      return meta
    for k in keep:
      layout_rank[k] = rank
    system = {k: v for k, v in (meta.get("system") or {}).items() if k not in keep}
    return merge_dicts(dict(meta, system=system), {"system": keep})

  for xdefaults in defaults:
    x_defaults = resolve_defaults_filename(xdefaults, config_dir, fail_on_error=False)
    x_meta = {}
    if x_defaults is None or not exists(x_defaults):
      # Not fatal here: this also runs before repository providers are loaded.
      # The build checks _missing_defaults once the search path is complete.
      missing_defaults.append(xdefaults)
    else:
      defaults_dirs[xdefaults] = os.path.dirname(os.path.abspath(x_defaults))
    if x_defaults is not None and exists(x_defaults):
      err, x_meta, x_body = parse_recipe(get_recipe_reader(x_defaults))
      if err:                                    # before its body: a recipe without --- has none
        error(err)
        sys.exit(1)
      if x_body.strip() != "":
        defaults_body += "\n" + x_body.strip()

      # Collect append_arch value before merging (merge_dicts would flatten it
      # into a single scalar and we need the ordered per-default list).
      if "append_arch" in x_meta:
        append_arch_qualifiers.append(x_meta["append_arch"])

        # `own_hash_neutral: true` marks a build-type (or otherwise
        # toolchain-irrelevant) append_arch; own_hash packages drop it from their
        # store/deploy arch so one compiler build serves every build type.
        if x_meta.get("own_hash_neutral"):
          own_hash_drop_qualifiers.append(x_meta["append_arch"])
      x_meta.pop("own_hash_neutral", None)  # profile marker, not merged metadata

      # A structural/overlay default (e.g. the 'alidist' variant) is not a
      # build flavor: packages must not gate their valid_defaults on it. Read
      # and strip the marker before the merge so it does not leak into the
      # merged metadata (see incompatible_flavor_defaults).
      if x_meta.pop("valid_defaults_exempt", False):
        valid_defaults_exempt.append(xdefaults)

      # Normalise this profile's overrides to dict-form *before* the chain merge
      # so that defaults chained as a::b::c deep-merge: the union of all entries,
      # last profile wins on a per-package key. Without this, merge_dicts sees a
      # list-form block ("- pkg = ver") and a dict-form block ("pkg:\n  ...") as
      # incompatible types and the later one REPLACES the earlier wholesale,
      # silently dropping the other profile's pins. as_dict turns both shapes into
      # an OrderedDict, which merge_dicts then merges recursively (key-by-key,
      # last wins).
      if "overrides" in x_meta:
        x_meta["overrides"] = as_dict(x_meta["overrides"])

        # Keyed as parse_defaults keys the merged overrides; only a profile that
        # changes what the package fetches claims it (the blocks deep-merge).
        for key, block in x_meta["overrides"].items():
          if SOURCE_KEYS & set(block or {}):
            override_dirs[override_key(key)] = defaults_dirs.get(xdefaults)
          if "version" in (block or {}):
            version_profiles[override_key(key)] = xdefaults

      # A repository's cvmfs.yaml (its CVMFS layout) counts as part of the
      # first profile taken from it, beneath that profile's own keys.
      d = defaults_dirs.get(xdefaults)
      if d not in layout_dirs:
        layout_dirs.add(d)
        defaults_meta = _layout(d, defaults_meta)
      defaults_meta = merge_dicts(defaults_meta, x_meta)

      # A profile's own layout keys always apply, and no less specific
      # repository's file overrides them later.
      for k in LAYOUT_KEYS:
        if k in (x_meta.get("system") or {}):
          layout_rank[k] = min(layout_rank.get(k, len(search)), _rank(d))

  # Store the collected per-default qualifiers so compute_combined_arch can
  # use them instead of appending every default name to the architecture.
  if append_arch_qualifiers:
    defaults_meta["_append_arch_qualifiers"] = append_arch_qualifiers
  if own_hash_drop_qualifiers:
    defaults_meta["_own_hash_drop_qualifiers"] = own_hash_drop_qualifiers

  # The 'release' base is auto-injected into every chain and is never a build
  # flavor, so it is always structural (exempt from the valid_defaults gate).
  if "release" in defaults and "release" not in valid_defaults_exempt:
    valid_defaults_exempt.append("release")
  defaults_meta["_valid_defaults_exempt"] = valid_defaults_exempt

  # The recipe directory's cvmfs.yaml, when no profile came from there: beneath
  # every profile.
  if os.path.abspath(config_dir) not in layout_dirs:
    defaults_meta = merge_dicts(_layout(os.path.abspath(config_dir), {}), defaults_meta)
  defaults_meta["_missing_defaults"] = missing_defaults
  defaults_meta["_defaults_dirs"] = defaults_dirs
  defaults_meta["_override_dirs"] = override_dirs
  defaults_meta["_version_profiles"] = version_profiles

  debug("Merged Defaults: %s ",json.dumps(defaults_meta,indent = 4))

  return (defaults_meta, defaults_body)



def as_dict(overrides_array):
  """
  Collapse an array of override dictionaries into a single OrderedDict.

  Args:
      overrides_array: A list containing dictionaries and/or lists of dictionaries
                      to be merged, with later elements taking precedence.
  Returns:
      OrderedDict: A single merged OrderedDict
  """
  debug("as_dict: %s ",json.dumps(overrides_array,indent = 4))

  if not overrides_array:
    return OrderedDict()

  if isinstance(overrides_array, OrderedDict):
    return overrides_array

  # Start with an empty OrderedDict
  result = OrderedDict()

  def _string_override(s):
    """Support the "name = value" version-pin shorthand in overrides:, the
    same syntax used for requires: pins. Returns {name: {version, tag}} so
    that tarball URLs (%(version)s) and git checkouts (tag) both use the
    pinned value, or None when the string is not a "name = value" pin."""
    name, sep, value = s.partition("=")
    name, value = name.strip(), value.strip()
    if not (sep and name and value):
      return None
    return OrderedDict([(name, OrderedDict([("version", value), ("tag", value)]))])

  for item in overrides_array:
    if isinstance(item, str):
      # e.g. "acts = 44.4.0" — previously silently ignored, which made a
      # list-of-strings overrides: block a no-op.
      d = _string_override(item)
      if d is not None:
        result = merge_dicts(result, d)
    elif isinstance(item, list):
      # Handle nested lists - recursively process each element
      for subitem in item:
        if isinstance(subitem, dict):
          result = merge_dicts(result, subitem)
        elif isinstance(subitem, str):
          d = _string_override(subitem)
          if d is not None:
            result = merge_dicts(result, d)
    elif isinstance(item, dict):
      result = merge_dicts(result, item)

  debug("as_dict (result): %s ",json.dumps(result))
  return result

# (Almost pure part of the defaults parsing)
# Override defaultsGetter for unit tests.
def parse_defaults(disable, defaults_getter, log, architecture=None, config_dir=None):
  defaults_meta, defaults_body = defaults_getter()
  if architecture and config_dir:
    arch_defaults = resolve_defaults_filename(architecture, config_dir, fail_on_error=False)
    if arch_defaults is not None and os.path.exists(arch_defaults):
      defaults_arch_meta = {}
      err, defaults_arch_meta, arch_body = parse_recipe(get_recipe_reader(arch_defaults, config_dir))
      if err:
        die_on_error(err, err)   # was die_on_error(err, None, None): 3 args + a None message
      banner("Using defaults-%s file found in %s", architecture, config_dir)
      debug("Architecture-specific defaults mentioned in: %s ", arch_defaults)
      defaults_meta = merge_dicts(defaults_meta, defaults_arch_meta, skip_keys={"package"})

  revision_policy = defaults_meta.get("revision_policy")
  if "revision_policy" in defaults_meta and revision_policy != "hash":
    return ("Unknown revision_policy %r; supported value is 'hash'." %
            revision_policy, None, None, {})

  # Defaults are actually special packages. They can override metadata
  # of any other package and they can disable other packages. For
  # example they could decide to switch from ROOT 5 to ROOT 6 and they
  # could disable alien for O2. For this reason we need to parse their
  # metadata early and extract the override and disable data.

  defaults_disable = as_list(defaults_meta.get("disable", []))

  for x in defaults_disable:
    log("Package %s has been disabled by current default.", x)
  disable.extend(defaults_disable)

  defaults_meta["overrides"] = as_dict(defaults_meta.get("overrides", OrderedDict()))

  if type(defaults_meta.get("overrides", OrderedDict())) != OrderedDict:
    return ("overrides should be a dictionary", None, None, {})

  overrides, taps = OrderedDict(), {}
  common_env = {"env": defaults_meta["env"]} if "env" in defaults_meta else {}
  overrides["defaults-release"] = common_env
  for k, v in defaults_meta.get("overrides", {}).items():
    f = override_key(k)
    if "@" in k:
      taps[f] = "dist:"+k
    overrides[f] = dict(**(v or {}))
  return (None, overrides, taps, defaults_meta)
