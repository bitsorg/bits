# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Site configuration: the defaults and assumptions an installation may change
(stores, container images, providers, ...).

One directory is read, the first of: $BITS_SITE_DIR, ~/.bits/site.d,
/etc/bits/site.d and the site.d beside the `bits` script, which holds bits' own
defaults and CERN's. Its files NN-<name>.yaml are merged in name order, the last
one winning: mappings merge key by key; any other value replaces; null removes.
The command line, the environment and the community's defaults (system:) still
come first.
"""

import os
import re
import sys
from os.path import expanduser, isabs, isdir, isfile, join

from bits.paths import bits_dir

USER_DIR = "~/.bits/site.d"
SYSTEM_DIR = "/etc/bits/site.d"
DIRECTORY = None       # the directory to read instead (tests)
_NAME = re.compile(r"^\d\d-[^/]+\.yaml$")
_loaded = None


def directory():
  """The one directory read, or None: a pip-installed bits ships none."""
  if DIRECTORY is not None:
    return DIRECTORY
  named = os.environ.get("BITS_SITE_DIR")
  if named:
    if not isdir(named):      # a mistyped name must not mean "no configuration"
      sys.exit("bits: site configuration: $BITS_SITE_DIR is not a directory: %s" % named)
    return named
  # BITS_SITE_ISOLATED: not this user's or this host's (tests, reproducible runs).
  if os.environ.get("BITS_SITE_ISOLATED", "").strip().lower() not in ("1", "true", "yes", "on"):
    # isabs: with no home to expand to, "~/…" would be read under the current directory.
    for d in (expanduser(USER_DIR), SYSTEM_DIR):
      if isabs(d) and isdir(d):
        return d
  # What bits ships, beside the `bits` script of a checkout or a deployed tree.
  # A bare copy of the package has no script there and trusts no neighbour.
  root = bits_dir()
  return join(root, "site.d") if isfile(join(root, "bits")) else None


def files():
  """The files read, in the order they are merged."""
  d = directory()
  try:
    names = os.listdir(d) if d else []
  except OSError:
    names = []
  return [join(d, n) for n in sorted(names) if _NAME.match(n) and isfile(join(d, n))]


def _merge(into, src, path, origin, origins):
  for key, value in src.items():
    name = path + str(key)
    if value is None:
      into.pop(key, None)
      for k in [k for k in origins if k == name or k.startswith(name + ".")]:
        del origins[k]
    elif isinstance(value, dict):
      if not isinstance(into.get(key), dict):
        into[key] = {}
      _merge(into[key], value, name + ".", origin, origins)
    else:
      into[key] = value
      origins[name] = origin


def load():
  """({merged values}, {dotted key: file it came from}); stops bits on a bad file."""
  import yaml
  data, origins = {}, {}
  for path in files():
    try:
      with open(path) as f:
        doc = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as exc:
      sys.exit("bits: site configuration %s: %s" % (path, exc))
    if doc is None:
      continue
    if not isinstance(doc, dict):
      sys.exit("bits: site configuration %s: not a mapping" % path)
    _merge(data, doc, "", path, origins)
  return data, origins


def _config():
  global _loaded
  if _loaded is None:
    _loaded = load()
  return _loaded


def reset():
  """Read the files again on the next lookup (tests)."""
  global _loaded
  _loaded = None


def get(key, default=None):
  """The value of a dotted key ("store.operations"), or *default*."""
  node = _config()[0]
  for part in key.split("."):
    if not isinstance(node, dict) or part not in node:
      return default
    node = node[part]
  return node


def origin(key):
  """The file a dotted key's value came from, or None."""
  return _config()[1].get(key)


def read_store(architecture, fallback=True):
  """The read store for *architecture* when none is given: store.read_by_arch
  (the key is the architecture or its start before a "-" qualifier), else
  store.read (unless not *fallback*), else "". Exact names: x86_64-ubuntu2404 is
  not ALICE's ubuntu2404_x86-64."""
  a = str(architecture or "")
  for arch, url in (get("store.read_by_arch") or {}).items():
    if url and (a == str(arch) or a.startswith(str(arch) + "-")):
      return str(url)
  return str(get("store.read") or "") if fallback else ""


def main(argv):
  """Print the values of dotted keys, one per line ("" when unset): for scripts."""
  for key in argv:
    value = get(key)
    print("" if value is None else value)


if __name__ == "__main__":
  main(sys.argv[1:])
