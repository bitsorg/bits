# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Config- and recipe-file path resolution: locate recipe/defaults ``.sh`` files
across the config dir and taps, and list the search paths. Split out of
utilities.py as a leaf (depends only on the logger and checksum.parse_entry), so the recipe and defaults
layers above it can share these without an import cycle."""

import os
from os.path import basename, dirname, exists, isdir, isfile, join

from bits.log import die_on_error, error

RECIPE_SUBDIR = "recipes"

# Where this package is.
PACKAGE_DIR = dirname(os.path.realpath(__file__))

# The shell scripts of a build: the template and what it runs or installs.
SCRIPTS_DIR = join(PACKAGE_DIR, "build", "scripts")


def bits_dir():
  """The directory bits runs from, where `bits`, keys/ and requirements.txt
  are: the checkout (the parent of src/) or, installed, the package's parent."""
  parent = dirname(PACKAGE_DIR)
  return dirname(parent) if basename(parent) == "src" else parent


def recipe_file_name(path):
  """Package lookup name of a listed .sh file or versioned latest recipe."""
  name = basename(path)
  return (basename(dirname(path)) if name == "latest" else name[:-3]).lower()


def recipe_files(repo, include_defaults=False, strict=False):
  """List .sh recipes from both locations, with root copies taking precedence."""
  def scan(directory, defaults=False, optional=False):
    try:
      with os.scandir(directory) as entries:
        return sorted(e.path for e in entries if e.name.endswith(".sh")
                      and (defaults or not e.name.startswith("defaults-")) and e.is_file())
    except OSError as exc:
      if strict and not (optional and isinstance(exc, (FileNotFoundError, NotADirectoryError))):
        raise
      return []

  root = scan(repo, defaults=include_defaults)
  names = {recipe_file_name(path) for path in root}
  for path in scan(join(repo, RECIPE_SUBDIR), optional=True):
    name = recipe_file_name(path)
    if name not in names:
      latest = join(repo, name, "latest")
      root.append(latest if isfile(latest) else path)
  return root


def check_for_filename(taps, pkg, d, ext=".sh", *, nested=True):
  if pkg in taps:
    return taps[pkg]

  def candidates(directory):
    yield "{}/{}{}".format(directory, pkg, ext)
    yield "{}/{}".format(directory, pkg) if "/" in pkg else "{}/{}/latest".format(directory, pkg)

  root, fallback = candidates(d)
  if exists(root) and (ext != ".sh" or not isdir(root)):
    return root
  if nested and ext == ".sh" and not pkg.startswith("defaults-") and not isfile(fallback):
    for recipe in candidates(join(d, RECIPE_SUBDIR)):
      if isfile(recipe):
        return recipe
  return fallback

def resolve_local_path(configDir, s):
  """
  Resolves a local path if it is a file://filename.
  If the path is not a file://filename, it returns the string `s` as is.
  Args:
    configDir: The configuration directory.
    s: The path to resolve.
  Returns:
    The resolved path.
  """
  if s.startswith("file://"):
    from bits.checksum import parse_entry   # keep a ",algo:hex" checksum after the path
    url, checksum = parse_entry(s)
    path = os.path.abspath(resolve_filename({}, url[len("file://"):], configDir, {}, ext="")[0])
    return "file:/" + path + ("," + checksum if checksum else "")
  else:
    return s

def get_config_paths(configDir):
  """Return the ordered list of directories to search for recipe files.

  Each entry in the ``BITS_PATH`` environment variable is interpreted as:

  * An **absolute path** – used directly (no ``.bits`` suffix appended).
    Used by repository-provider checkouts: a cloned provider under
    ``$BITS_WORK_DIR/REPOS/``, or a locally-shadowed provider under the
    config dir (see repo_provider._local_provider_dir).
  * A **relative name** – resolved as ``<configDir>/<name>.bits`` (the
    original behaviour for named recipe repositories).
  """
  configPath = os.environ.get("BITS_PATH")
  pkgDirs = [configDir]
  if configPath:
    for r in [x for x in configPath.split(",") if x]:
      if os.path.isabs(r):
        d = r          # provider checkout – absolute path used directly
      else:
        d = join(configDir, "%s.bits" % r)
      if exists(d):
        pkgDirs.append(d)
  return pkgDirs

def resolve_filename(taps, pkg, configDir, generatedPackages, ext=".sh", required_by=None):
  for d in get_config_paths(configDir):
    if d in generatedPackages and pkg in generatedPackages[d]:
      meta = generatedPackages[d][pkg]
      return ("generate:{}@{}".format(pkg, meta["version"]), meta["pkgdir"])
    filename = check_for_filename(taps, pkg, d, ext=ext)
    if exists(filename):
      return (filename, d)

  # Name the recipe(s) that pulled this dependency in (with their origin), so the
  # operator sees WHO required a missing package, not just that it is missing.
  reqline = ""
  if required_by:
    reqline = "\nRequired by: " + ", ".join(sorted(required_by))
  die_on_error(True,
             "Package {pkg} not found on any loaded recipe path (searched "
             "BITS_PATH, primary config dir: {cfg}).{req}\n"
             "If {pkg} is provided by a repository that was not loaded, add "
             "`always_load: true` to that provider's recipe (alongside "
             "`provides_repository: true`) so it is cloned before resolution — or "
             "list it in BITS_PROVIDERS. A repository-provider is otherwise "
             "auto-loaded only when it appears as a dependency in the build graph, "
             "which a base recipe repository usually does not.".format(
               pkg=pkg, cfg=configDir, req=reqline))

def resolve_defaults_filename(defaults, configDir, failOnError=True):
  """Return the path of ``defaults-<defaults>.sh`` searched across all config paths.

  Uses :func:`get_config_paths` to build the search list so that BITS_PATH
  provider checkouts are honoured consistently with :func:`resolve_filename`.
  """
  filename = None
  for d in get_config_paths(configDir):
    candidate = "{}/defaults-{}.sh".format(d, defaults)
    if exists(candidate):
      return candidate
    filename = candidate  # keep last candidate for the error message

  if failOnError:
    error("Default `%s' does not exist.\n" % (defaults or "<no defaults specified>"))
