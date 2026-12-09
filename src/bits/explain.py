# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Why a package is built rather than reused: `bits status --why`.

A package's hash is compared with the one of an earlier build of it, read from
that build's ``.meta.json`` (in the work dir or a deployment such as CVMFS). For
each input that differs it says which; for a dependency that changed it explains
that dependency in turn, down to the package where the change started.
"""

import json
import os

# The inputs of spec["hash_inputs"] (bits.hashing.store_hashes), as said to people.
LABELS = {
  "recipe": "recipe",
  "version": "version",
  "commit": "source commit",
  "source": "source repository",
  "sources": "sources",
  "patches": "patch",
  "patch_strip": "patch strip level",
  "env": "environment (env:)",
  "append_path": "append_path:",
  "prepend_path": "prepend_path:",
  "track_env": "track_env:",
  "build_epoch": "BUILD_EPOCH",
  "pkg_family": "pkg_family",
  "pip_build": "pip build",
  "hooks": "hook",
  "hook_params": "hook parameter",
  "container_fingerprint": "container fingerprint",
  "devel_hash": "local checkout",
  "incremental_recipe": "incremental_recipe",
  "relocate": "relocate_paths",
  "force_rebuild": "--force-rebuild",
}
# Inputs short enough to show both values of.
_SHOWN = ("version", "commit", "source", "build_epoch", "pkg_family", "pip_build",
          "container_fingerprint", "devel_hash")


def read_meta(path):
  """The .meta.json at *path* as a dict, or None when it is missing or unreadable."""
  try:
    with open(path) as fh:
      meta = json.load(fh)
  except (OSError, ValueError):
    return None
  return meta if isinstance(meta, dict) else None


def _package_dirs(roots, arch, family, name):
  """The directories that may hold builds of *name*: ROOT/ARCH/[FAMILY/]NAME (a work
  dir, a deployment) and ROOT/[FAMILY/]NAME (CVMFS Packages/ with no architecture)."""
  for root in roots:
    for base in (os.path.join(root, arch), root):
      for parent in ([os.path.join(base, family, name)] if family else []) + [os.path.join(base, name)]:
        if os.path.isdir(parent):
          yield parent


def find_reference(spec, roots, architecture, want=None):
  """(directory, .meta.json) of the earlier build of *spec*'s package to compare with,
  or (None, None). *want* ({hash, version, revision}) is the build a dependent used:
  that one first. Else the earlier roots first, the same version first, newest first."""
  from bits.arch import effective_arch
  arch = effective_arch(spec, architecture)
  want = want or {}
  label = "%s-%s" % (want.get("version"), want.get("revision")) if want.get("version") else None
  found, seen = [], set()
  for order, parent in enumerate(_package_dirs(roots, arch, spec.get("pkg_family", ""),
                                               spec["package"])):
    for entry in sorted(os.listdir(parent)):
      d = os.path.join(parent, entry)
      meta = read_meta(os.path.join(d, ".meta.json"))
      if meta is None or os.path.realpath(d) in seen:
        continue
      seen.add(os.path.realpath(d))
      pkg = meta.get("package") if isinstance(meta.get("package"), dict) else {}
      found.append(((pkg.get("hash") != want.get("hash") if want.get("hash") else True,
                     entry != label, pkg.get("version") != spec.get("version"),
                     order, -os.path.getmtime(d)), d, meta))
  if not found:
    return None, None
  _rank, d, meta = min(found, key=lambda f: f[0])
  return d, meta


def _recorded_deps(meta):
  """{name: {hash, version, revision}} of the dependencies an earlier build lists."""
  deps = {}
  groups = meta.get("dependencies") if isinstance(meta.get("dependencies"), dict) else {}
  for scope in ("recursive", "direct"):
    for kind in ("build", "runtime"):
      for e in (groups.get(scope) or {}).get(kind) or ():
        if isinstance(e, dict) and e.get("name"):
          deps[e["name"]] = e
  return deps


def recipe_commits(spec, meta):
  """The commits that changed *spec*'s recipe since the earlier build, from git in
  the recipe's repository; None when that cannot be told."""
  source = meta.get("recipe_source") or ""   # <repository>@<commit>, or no commit
  since = source.rpartition("@")[2] if "@" in source else ""
  if not since and not spec.get("recipe_provider"):
    since = (meta.get("dist") or {}).get("commit") or ""   # recipes of the config dir
  recipe = spec["package"].lower() + ".sh"
  pkgdir = spec.get("pkgdir")
  if not since or not pkgdir or not os.path.isfile(os.path.join(pkgdir, recipe)):
    return None
  from bits.scm.git import git
  err, out = git(("log", "--format=%h %s", since + "..HEAD", "--", recipe),
                 directory=pkgdir, check=False, prompt=False)
  return out.splitlines() if err == 0 else None


def _dict_changes(label, was, now):
  was, now = was or {}, now or {}
  out = []
  for name in sorted(set(was) | set(now)):
    if name not in was:
      out.append("%s %s added" % (label, name))
    elif name not in now:
      out.append("%s %s removed" % (label, name))
    elif was[name] != now[name]:
      out.append("%s %s changed" % (label, name))
  return out


def _dep_label(dep):
  return "the defaults (defaults-release)" if dep == "defaults-release" else "dependency " + dep


def _hashes(spec):
  """Each hash *spec* may have: a build here has the local one."""
  return set(spec.get("remote_hashes") or ()) | set(spec.get("local_hashes") or ()) | {
      spec.get("remote_revision_hash"), spec.get("local_revision_hash")}


def compare(spec, meta, specs=None):
  """(reasons, changed dependencies, whether the recipe may have changed) between
  *spec* and the earlier build *meta*. With *specs*, a dependency built here (its
  local hash) is the same as that dependency with its remote hash."""
  now, was = spec.get("hash_inputs") or {}, meta.get("hash_inputs")
  reasons = []
  recipe = False
  if isinstance(was, dict):
    for key in sorted((set(now) | set(was)) - {"requires"}):
      a, b = was.get(key), now.get(key)
      if a == b:
        continue
      label = LABELS.get(key, key)
      if isinstance(a, dict) or isinstance(b, dict):
        reasons += _dict_changes(label, a, b)
      elif key in _SHOWN:
        reasons.append("%s: %s → %s" % (label, a, b))
      else:
        reasons.append("%s changed" % label)
      recipe = recipe or key == "recipe"
    deps_was = was.get("requires") or {}
  else:
    pkg = meta.get("package") if isinstance(meta.get("package"), dict) else {}
    for key, label in (("version", "version"), ("tag", "tag"), ("source", "source repository")):
      if pkg.get(key) != spec.get(key):
        reasons.append("%s: %s → %s" % (label, pkg.get(key), spec.get(key)))
    if meta.get("build_epoch", 0) != now.get("build_epoch", 0):
      reasons.append("BUILD_EPOCH: %s → %s" % (meta.get("build_epoch", 0), now.get("build_epoch", 0)))
    untracked = set(meta.get("untracked_requires") or ())
    recorded = _recorded_deps(meta)
    direct = {e.get("name") for k in ("build", "runtime")
              for e in ((meta.get("dependencies") or {}).get("direct") or {}).get(k) or ()
              if isinstance(e, dict)}
    deps_was = {n: recorded[n].get("hash") for n in direct if n in recorded and n not in untracked}
  deps_now = now.get("requires") or {}
  changed = []
  for dep in deps_now:
    if dep not in deps_was:
      reasons.append("%s added" % _dep_label(dep))
    elif deps_was[dep] != deps_now[dep] and not (
        specs and dep in specs and deps_was[dep] in _hashes(specs[dep])):
      reasons.append("%s changed" % _dep_label(dep))
      changed.append(dep)
  reasons += ["%s removed" % _dep_label(dep) for dep in deps_was if dep not in deps_now]
  if not isinstance(was, dict) and not reasons:
    reasons.append("its own inputs (recipe, sources, patches or environment): the earlier "
                   "build, by an older bits, does not record which")
    recipe = True
  return reasons, changed, recipe


def explain(package, specs, find, want=None, seen=None):
  """The explanation of *package* as a tree: {package, version, hash, reference,
  reference_hash, reused, reasons, recipe_commits, dependencies}. *find(spec, want)*
  returns the earlier build to compare with (find_reference)."""
  spec = specs[package]
  seen = set() if seen is None else seen
  seen.add(package)
  node = {"package": package, "version": spec.get("version"),
          "hash": spec.get("remote_revision_hash", ""), "reference": None,
          "reference_hash": None, "reused": False, "reasons": [], "dependencies": []}
  if not spec.get("hash_inputs"):
    node["reasons"].append("its hash is not known (see bits status)")
    return node
  ref, meta = find(spec, want)
  if meta is None:
    node["reasons"].append("no earlier build of it was found")
    return node
  pkg = meta.get("package") if isinstance(meta.get("package"), dict) else {}
  node["reference"], node["reference_hash"] = ref, pkg.get("hash", "")
  reasons, changed, recipe = compare(spec, meta, specs)
  # The same hash, or (a build here, with its dependencies' local hashes) the same inputs.
  if node["reference_hash"] in _hashes(spec) or (not reasons and meta.get("hash_inputs")):
    node["reused"] = True
    return node
  if want and want.get("hash") and want["hash"] != node["reference_hash"]:
    node["reasons"].append("the build of it that was used (%s) was not found; compared with "
                           "this one instead" % want["hash"][:10])
  node["reasons"] += reasons
  if recipe:
    node["recipe_commits"] = recipe_commits(spec, meta)
  recorded = _recorded_deps(meta)
  for dep in changed:
    if dep in seen:
      node["dependencies"].append({"package": dep, "above": True})
    else:
      node["dependencies"].append(explain(dep, specs, find, recorded.get(dep), seen))
  return node


def format_text(node, indent=0):
  """The explanation as lines of text."""
  pad = "  " * indent
  name = "%s %s" % (node["package"], node.get("version") or "")
  if node.get("above"):
    return [pad + "%s: explained above" % node["package"]]
  if node["reference"] is None:
    return [pad + "%s: %s" % (name, "; ".join(node["reasons"]))]
  if node["reused"]:
    return [pad + "%s: the same as %s" % (name, node["reference"])]
  lines = [pad + "%s: hash %s, not %s as in %s, because:"
           % (name, node["hash"][:10], (node["reference_hash"] or "?")[:10], node["reference"])]
  for reason in node["reasons"]:
    lines.append(pad + "  - " + reason)
  commits = node.get("recipe_commits")
  if commits:
    lines.append(pad + "    commits to its recipe since then:")
    lines += [pad + "      " + c for c in commits]
  for dep in node["dependencies"]:
    lines += format_text(dep, indent + 1)
  return lines


def _roots(args):
  """The directories searched for earlier builds: --against, then the work dir. For a
  package's own directory, the tree holding it too, for its dependencies."""
  roots = []
  for root in args.against:
    root = os.path.abspath(os.path.expanduser(root))
    roots.append(root)
    if os.path.isfile(os.path.join(root, ".meta.json")):
      roots.append(os.path.dirname(os.path.dirname(root)))
  if getattr(args, "symlinkPackagesFrom", None):
    roots.append(os.path.abspath(args.symlinkPackagesFrom))
  roots.append(os.path.abspath(args.workDir))
  return roots


def why(args, specs):
  """For each package asked for, the tree saying why its hash is not an earlier
  build's (from `bits status --why`, its hashes computed in *specs*)."""
  roots = _roots(args)
  explicit = {os.path.abspath(os.path.expanduser(r)) for r in args.against
              if os.path.isfile(os.path.join(os.path.expanduser(r), ".meta.json"))}

  def find(spec, want):
    if not want:   # a package's own directory, for the package it holds
      for d in explicit:
        meta = read_meta(os.path.join(d, ".meta.json")) or {}
        if (meta.get("package") or {}).get("name") == spec["package"]:
          return d, meta
    return find_reference(spec, roots, args.architecture, want)

  return [explain(name, specs, find) for name in args.pkgname if name in specs]
