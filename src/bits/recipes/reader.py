# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Recipe reading and parsing: locate a recipe (file / git / generated), load its
YAML front-matter (with ``!include`` support), and turn it into a validated spec
dict. Also the spec-level exception, spec validation, and the override merge
policy applied during parsing. Imports the file-path helpers from
bits.paths; utilities imports back the three entry points its defaults
and package-list code calls."""

import json
import os
import re
import sys
from collections import OrderedDict
from glob import escape, glob
from os.path import join
from typing import Any, IO

import yaml

from bits.cmd import getoutput
from bits.errors import BitsError, InvalidValue, ToolFailed
from bits.scm.git import git
from bits.log import die_on_error, warning
from bits.paths import RECIPE_SUBDIR, check_for_filename, get_config_paths, resolve_filename

class SpecError(BitsError):
  pass


def validate_spec(spec):
  if not spec:
    raise SpecError("Empty recipe.")
  if type(spec) != OrderedDict:
    raise SpecError("Not a YAML key / value.")
  if "package" not in spec:
    raise SpecError("Missing package field in header.")

  # A recipe may omit `version:` when it declares `version_from:` (the version is
  # taken from a named defaults variable at build time, see apply_version_from).
  # Seed a placeholder so every downstream spec["version"] read is safe; the real
  # value is set at the top of the build loop before it is materially used.
  if "version_from" in spec and "version" not in spec:
    spec["version"] = "0"


def get_recipe_reader(url: str, dist=None, gen_packages={}, repo_dir=None):
  m = re.search(r'^(dist|generate):(.*)@([^@]+)$', url)
  if m and m.group(1) == "generate":
    pkg, version = m.group(2), m.group(3)

    # search across all generated dirs
    if pkg in gen_packages and gen_packages[pkg]["version"] == version:
      return GeneratedPackage(gen_packages[pkg])
    raise ValueError(f"Generated package {pkg}@{version} not found")
  elif m and dist:
    return GitReader(url, dist)
  else:
    return FileReader(url, repo_dir)

# Generate a recipe of package
class GeneratedPackage:
  def __init__(self, obj) -> None:
    self.url = obj["url"]
    self.generate = obj.get("generate")
    self.command = obj.get("command")
    if self.generate is None and self.command is None:
      raise InvalidValue("Generated package %s needs 'generate' or 'command'" % self.url)
    if self.generate is not None and not callable(self.generate):
      raise InvalidValue("Generated package %s: 'generate' is not callable" % self.url)
  def __call__(self):
    if self.generate is not None:
      try:
        recipe = self.generate()
        if not isinstance(recipe, str):
          raise ToolFailed("generated recipe %s: callable must return a string, got %s" %
                           (self.url, type(recipe).__name__))
        return recipe.strip()

      # Whatever a generator raises: its command is tried, or the failure is said
      # (ToolFailed is a RuntimeError, whose text parse_recipe reports as it is).
      except Exception as exc:
        if self.command is None:
          if isinstance(exc, ToolFailed):
            raise
          raise ToolFailed("generated recipe %s: callable failed: %s: %s"
                           % (self.url, type(exc).__name__, exc)) from exc
        warning("generated recipe %s: callable failed (%s); falling back to command",
                self.url, exc)
    return getoutput(self.command).strip()

# Read a recipe from a file
class FileReader:
  def __init__(self, url, repo_dir=None) -> None:
    self.url = url
    self.repo_dir = None
    if repo_dir:
      nested = join(os.path.abspath(repo_dir), RECIPE_SUBDIR)
      path = os.path.abspath(url)
      if path.startswith(nested + os.sep) and path != join(nested, "latest"):
        self.repo_dir = repo_dir
  def __call__(self):
    with open(self.url) as f:
      return f.read()

# Read a recipe from a git repository using git show.
class GitReader:
  def __init__(self, url, config_dir) -> None:
    self.url, self.configDir = url, config_dir
  def __call__(self):
    m = re.search(r'^dist:(.*)@([^@]+)$', self.url)
    fn, gh = m.groups()
    fn = fn.lower()
    err, d = git(("show", f"{gh}:{fn}.sh"), directory=self.configDir, check=False)
    if err and not fn.startswith("defaults-"):
      err, d = git(("show", f"{gh}:{RECIPE_SUBDIR}/{fn}.sh"), directory=self.configDir, check=False)
    if err:
      raise RuntimeError("Cannot read recipe {fn} from reference {gh}.\n"
                         "Make sure you run first (this will not alter your recipes):\n"
                         "  cd {dist} && git remote update -p && git fetch --tags"
                         .format(dist=self.configDir, gh=gh, fn=fn))
    return d

def yaml_dump(s):
  # Ordered-map YAML dumper. Recipe generators (cms.bits) use it to re-emit a recipe
  # header, as yamlDump from bits_helpers.utilities.
  class YamlOrderedDumper(yaml.SafeDumper):
    pass
  def represent_ordereddict(dumper, data):
    rep = []
    for k, v in data.items():
      k = dumper.represent_data(k)
      v = dumper.represent_data(v)
      rep.append((k, v))
    return yaml.nodes.MappingNode('tag:yaml.org,2002:map', rep)
  YamlOrderedDumper.add_representer(OrderedDict, represent_ordereddict)
  return yaml.dump(s, Dumper=YamlOrderedDumper)


def yaml_load(s, root=None):
  """Load YAML from a string or an open file. *root*: the directory a relative
  ``!include`` of a string is read from; every include must stay in it (default:
  the file's own directory, else the current one)."""
  base = []     # the directory the includes are held in, then the files being included

  class YamlSafeOrderedLoader(yaml.SafeLoader):
    """YAML Loader with `!include` constructor."""

    def __init__(self, stream: IO) -> None:
      """Initialise Loader."""
      try:
        self._root = os.path.split(stream.name)[0]
      except AttributeError:
        self._root = root or os.path.curdir
      super().__init__(stream)

  def construct_include(loader: YamlSafeOrderedLoader, node: yaml.Node) -> Any:
    """Include file referenced at node."""
    if not base:
      base.append(os.path.realpath(root or loader._root or os.path.curdir))
    filename = os.path.realpath(os.path.join(loader._root, loader.construct_scalar(node)))
    if not filename.startswith(base[0].rstrip(os.sep) + os.sep):   # (links followed)
      raise yaml.constructor.ConstructorError(
        None, None, "!include: %r is outside %s" % (loader.construct_scalar(node), base[0]),
        node.start_mark)
    extension = os.path.splitext(filename)[1].lstrip('.')
    try:
      with open(filename) as f:
        if extension in ('yaml', 'yml'):
          if len(base) > MAX_INCLUDE_DEPTH:          # a file that includes itself
            raise yaml.constructor.ConstructorError(
              None, None, "!include: nesting too deep (>%d) at %r" % (MAX_INCLUDE_DEPTH, filename),
              node.start_mark)
          base.append(filename)
          try:
            return yaml.load(f, YamlSafeOrderedLoader)
          except (yaml.scanner.ScannerError, yaml.parser.ParserError) as e:
            raise yaml.constructor.ConstructorError(
              None, None,
              "!include: failed to parse YAML file %r: %s" % (filename, e),
              node.start_mark)
          finally:
            base.pop()
        elif extension in ('json', ):
          try:
            return json.load(f)
          except ValueError as e:
            raise yaml.constructor.ConstructorError(
              None, None,
              "!include: failed to parse JSON file %r: %s" % (filename, e),
              node.start_mark)
        else:
          return ''.join(f.readlines())
    except OSError as e:
      raise yaml.constructor.ConstructorError(
        None, None,
        "!include: cannot open file %r: %s" % (filename, e),
        node.start_mark)

  def construct_mapping(loader, node):
    loader.flatten_mapping(node)
    return OrderedDict(loader.construct_pairs(node))

  YamlSafeOrderedLoader.add_constructor('!include', construct_include)
  YamlSafeOrderedLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
                                        construct_mapping)
  return yaml.load(s, YamlSafeOrderedLoader)

# Whole-line recipe-body include directive:
#     #!include <repo/qualified/path.sh>   (resolved under the recipes repo root)
#     #!include "local/path.sh"            (resolved relative to the recipe's dir)
#
# The marker is `#!include`, NOT plain `#include`: recipe bodies routinely embed
# literal C `#include <string.h>` lines inside heredocs that generate test
# programs (e.g. lcg.bits/gcc-toolchain.sh), so a plain `#include` directive would
# collide with them and try to splice a system header. `#!include` cannot appear
# in C or ordinary shell; it stays `#`-prefixed (so it is an inert comment if the
# preprocessor never runs) and echoes the existing header `!include` YAML tag.
# Only a full line of exactly this shape matches, so C includes, shell `#`
# comments, shebangs, and `# include …` prose are all left untouched.
INCLUDE_RE = re.compile(
  r'^[ \t]*#!include[ \t]+(?:<([^>\n]+)>|"([^"\n]+)")[ \t]*$',
  re.MULTILINE,
)
MAX_INCLUDE_DEPTH = 32


def resolve_includes(body, recipe_url, repo_dir=None, _visited=None, _depth=0):
  """Splice ``#!include`` directives in a recipe *body* with the referenced file.

  This is a deliberately narrow, bits-owned preprocessor — NOT a full C
  preprocessor (running shell through ``cpp`` mangles ``#`` comments, ``//`` in
  URLs / ``${x//a/b}``, and predefined macros like ``linux``).  It touches only
  whole-line ``#!include <...>`` / ``#!include "..."`` directives and leaves every
  other byte verbatim — crucially including the literal ``#include <header>``
  lines that recipe heredocs use to generate C test programs.

  Resolution mirrors the existing ``from:`` mechanism and C's two include forms:
  ``<path>`` resolves under the recipes repo root (``$BITS_REPO_DIR``), ``"path"``
  relative to the including recipe's own directory.  Inclusion is recursive with
  cycle detection and a depth cap; a path that escapes its base (``..`` or an
  absolute path) is rejected.

  The spliced text is returned verbatim, BEFORE variable substitution and hashing
  run downstream — so an included file's content is expanded in the consumer's
  context (``%(compiler)s`` etc.) and folds into the consumer package's hash,
  exactly as if it had been written inline.
  """
  if body is None or "#!include" not in body:
    return body  # fast path: nothing to do
  if _depth > MAX_INCLUDE_DEPTH:
    raise RuntimeError("#!include: nesting too deep (>%d) at %s" % (MAX_INCLUDE_DEPTH, recipe_url or "?"))
  if _visited is None:
    _visited = []
  if repo_dir is None:
    repo_dir = os.environ.get("BITS_REPO_DIR") or os.path.dirname(recipe_url or "") or "."
  recipe_dir = os.path.dirname(recipe_url or "") or "."

  def _splice(m):
    angle, quoted = m.group(1), m.group(2)
    rel = (angle if angle is not None else quoted).strip()
    base = repo_dir if angle is not None else recipe_dir
    base_abs = os.path.realpath(base)
    path_abs = os.path.realpath(os.path.join(base_abs, rel))

    # Path safety: reject absolute references and any escape outside base, by `..` or a link.
    if os.path.isabs(rel) or not (path_abs == base_abs or path_abs.startswith(base_abs + os.sep)):
      raise RuntimeError("#!include: unsafe path %r in %s" % (rel, recipe_url or "?"))
    if path_abs in _visited:
      raise RuntimeError("#!include: cyclic include: %s" % " -> ".join(_visited + [path_abs]))
    try:
      with open(path_abs) as f:
        content = f.read()
    except OSError as e:
      raise RuntimeError("#!include: cannot open %r referenced in %s: %s" % (rel, recipe_url or "?", e))

    # Recurse so an included file may itself include (cycle-guarded by _visited).
    return resolve_includes(content, path_abs, repo_dir, _visited + [path_abs], _depth + 1)

  return INCLUDE_RE.sub(_splice, body)


def parse_recipe(reader, generate_packages=None, visited=None, from_root=None):
  assert(reader.__call__)
  err, spec, recipe = (None, None, None)
  try:
    d = reader()
    _m = re.search(r'^[ \t]*---[ \t]*$', d, re.M)
    if _m is None:
      raise RuntimeError("%s: recipe has no '---' front-matter terminator line" % (getattr(reader, "url", "") or "<recipe>"))
    header, recipe = d[:_m.start()], d[_m.end():]

    # Splice any `#!include` directives in the body before anything else sees it,
    # so the included text is variable-expanded and hashed as if written inline.
    repo_dir = getattr(reader, "repo_dir", None)
    recipe = resolve_includes(recipe, getattr(reader, "url", "") or "", repo_dir)

    # YAML forbids '%' as the first character of a plain (unquoted) scalar because
    # it is reserved for directives (e.g. %YAML, %TAG).  Recipe authors may want
    # to write  "- %(name)s-%(version)s.patch"  in patches: (and similar lists)
    # for the same variable substitution that sources: already supports.  Auto-
    # quoting those list items here lets them write the bare %(…)s form without
    # needing to remember YAML quoting rules.
    header = re.sub(
      r'^(\s*-\s+)(%[^\n\'"#\[\{].*)$',
      lambda m: m.group(1) + '"' + m.group(2).replace('\\', '\\\\').replace('"', '\\"') + '"',
      header,
      flags=re.MULTILINE,
    )

    # Free-text metadata (description, acknowledgment, license, url, homepage,
    # source_url) is prose that routinely contains ": ", parentheses or other
    # characters YAML forbids in an unquoted (plain) scalar — e.g.
    #   description: Foo: the bar
    # trips "mapping values are not allowed here". Auto-quote the single-line value
    # of these keys so authors need not remember YAML quoting, mirroring the
    # %(…)s list-item quoting above. Values that are already quoted, a block scalar
    # (|/>), an anchor/alias/tag, or an inline comment are left alone, and the
    # transform is idempotent. For these prose keys a mid-value '#' is kept as text.
    header = re.sub(
      r'^(\s*(?:description|acknowledge?ment|license|url|homepage|source_url)\s*:[ \t]+)'
      r'(?![|>&*!#"\'])(.*\S)[ \t]*$',
      lambda m: m.group(1) + '"' + m.group(2).replace('\\', '\\\\').replace('"', '\\"') + '"',
      header,
      flags=re.MULTILINE,
    )
    # A header's !include: under the recipe's repository (its own directory at the root).
    _dir = repo_dir or os.path.dirname(getattr(reader, "url", "") or "")
    spec = yaml_load(header, root=_dir if os.path.isdir(_dir) else None)
    if spec and "from" in spec:
      basename = os.path.basename(getattr(reader, "url", "") or "")
      filename = basename[:-3] if basename.endswith(".sh") else basename
      # As for #!include: a recipe at the repository root has no repo_dir, and its
      # directory is the root; a parent's from: is under that same root (from_root).
      base_repo_dir = (repo_dir or os.environ.get("BITS_REPO_DIR") or from_root
                       or os.path.dirname(getattr(reader, "url", "") or "") or ".")
      if visited is None:
        visited = []
      if spec["from"] in visited:
        raise RuntimeError(f" Cyclic Dependency: {' -> '.join(list(visited) + [spec['from']])}")
      visited.append(spec["from"])
      parent_dir = os.path.join(base_repo_dir, spec["from"])
      base_filename, pkgdir = resolve_filename({}, filename, parent_dir, generate_packages or {})
      base_reader = get_recipe_reader(base_filename, base_repo_dir, (generate_packages or {}).get(pkgdir, {}), pkgdir)
      err, base_spec, base_recipe = parse_recipe(base_reader, generate_packages, visited,
                                                 base_repo_dir)
      if err:
        raise RuntimeError(err)                  # e.g. no ---: no recipe to append
      spec, recipe_append = handle_merge_policy(spec, base_spec)
      recipe = recipe + base_recipe if recipe_append else recipe
    validate_spec(spec)
  except RuntimeError as e:
    err = str(e)
  except OSError as e:
    err = str(e)
  except SpecError as e:
    err = "Malformed header for {}\n{}".format(reader.url, str(e))
  except yaml.YAMLError as e:
    err = "Unable to parse {}\n{}".format(reader.url, str(e))
  except ValueError:
    err = "Unable to parse %s. Header missing." % reader.url
  except Exception as e:
    err = "Unknown Exception in parse_recipe {}.\n{}".format(reader.url, e)
  return err, spec, recipe


def get_generated_packages(config_dir, default_vars=None):
  all_pkgs = {}
  pkg_dirs = get_config_paths(config_dir)
  def generated_in(directory, pkgdir):
    dir_pkgs = {}
    for packages_py in glob(join(escape(directory), "*", "packages.py")):
      sys.path.insert(0, os.path.dirname(packages_py))
      try:
        pkg = __import__("packages")
      except (ImportError, SyntaxError) as e:
        sys.path.pop(0)
        die_on_error(True, "Failed to import generated-packages script %r: %s" % (packages_py, e))
        continue
      try:
        with_defaults = getattr(pkg, "getPackagesWithDefaults", None)
        if with_defaults is None:
          pkg.getPackages(dir_pkgs, pkgdir)
        else:
          with_defaults(dir_pkgs, pkgdir, dict(default_vars or {}))
      except Exception as e:
        die_on_error(True, "Error running getPackages() or getPackagesWithDefaults() in %r: %s" % (packages_py, e))
      sys.modules.pop("packages")
      sys.path.pop(0)
    return dir_pkgs

  for pkgdir in pkg_dirs:
    dir_pkgs = generated_in(pkgdir, pkgdir)
    nested_pkgs = generated_in(join(pkgdir, RECIPE_SUBDIR), pkgdir)
    for name, meta in nested_pkgs.items():
      if name not in dir_pkgs and not os.path.exists(check_for_filename({}, name, pkgdir, nested=False)):
        dir_pkgs[name] = meta
    all_pkgs[pkgdir] = dir_pkgs
  return all_pkgs


def _coerce_to_list(val):
  """Return *val* as a list.

  If *val* is a comma-separated string (spaces stripped), split it.
  If it is already a list, return it unchanged.
  """
  if isinstance(val, str):
    return val.replace(" ", "").split(",")
  return val

def handle_merge_policy(override_spec, final_base):
  merge_policy = override_spec.get("merge_policy", {})
  remove_keys  = _coerce_to_list(merge_policy.get("remove", []))
  force_inherit = _coerce_to_list(merge_policy.get("inherit", []))
  merge_keys   = _coerce_to_list(merge_policy.get("merge", []))
  recipe_append = "recipe" not in remove_keys
  for k in remove_keys:
    if k in final_base:
      final_base.pop(k, None)
  for key in force_inherit:
    if key in final_base:
      override_spec[key] = final_base[key]
  override_spec.pop("merge_policy", None)
  override_spec.pop("from", None)
  for key in merge_keys:
    if key not in override_spec:
      raise ValueError(f"Merge key {key} not found in override spec")
    if key not in final_base:
      final_base[key] = override_spec[key]
    else:
      if isinstance(final_base[key], OrderedDict) and isinstance(
        override_spec[key], OrderedDict
      ):
        merged = final_base[key].copy()
        merged.update(override_spec[key])
        final_base[key] = merged
      elif isinstance(final_base[key], list) and isinstance(
        override_spec[key], list
      ):
        for x in override_spec[key]:
          if x not in final_base[key]:
            final_base[key].append(x)
      else:
        raise ValueError(
          f"Merge key not allowed for {key} as it's of type {type(final_base.get(key, 'unknown'))}"
        )
    override_spec.pop(key)
  for k, v in override_spec.items():
    final_base[k] = override_spec[k]
  return final_base, recipe_append
