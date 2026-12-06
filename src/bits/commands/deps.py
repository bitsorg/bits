# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The `bits deps` command: draw the dependency graph of a package, or write it
as a Makefile."""

import os
from heapq import heapify, heappop, heappush
from os import remove
from tempfile import NamedTemporaryFile

from bits.commands.shared_options import _WarnAliasAction, _add_container_engine
from bits.cmd import credential_free_env, execute, getstatusoutput
from bits.recipes.defaults import (
    incompatible_flavor_defaults, parse_defaults, read_defaults, validate_defaults)
from bits.deps import deps_graph
from bits.log import debug, die_on_error, error, info
from bits.recipes.matchers import resolve_variables
from bits.recipes.packages import get_package_list
from bits.recipes.repo_provider import fetch_repo_providers_iteratively, load_always_on_providers


def add_deps_arguments(subparsers, ctx):
  """`bits deps` — generate a dependency graph for a package."""
  deps_parser = subparsers.add_parser("deps", help="generate a dependency graph for a given package",
                                      description="Generate a dependency graph for a given package.")

  # Options for the deps subcommand
  deps_parser.add_argument("package", metavar="PACKAGE",
                           help="Calculate dependency tree for %(metavar)s.")

  ctx.architecture(deps_parser,
                   help=("Resolve dependencies as if on the specified architecture. When used with "
                         "--docker, use a Docker image for the specified architecture. Default is "
                         "the current system architecture, which is '%(default)s'."))
  ctx.defaults(deps_parser,
               help="Use defaults from CONFIGDIR/defaults-%(metavar)s.sh.")
  deps_parser.add_argument("--disable", dest="disable", default=[], metavar="PACKAGE", action="append",
                           help=("Assume we're not building %(metavar)s and all its (unique) dependencies. "
                                 "You can specify this option multiple times or separate multiple arguments "
                                 "with commas."))
  deps_parser.add_argument("-e", dest="environment", action="append", default=[],
                           help="KEY=VALUE binding to add to the environment. May be specified multiple times.")

  deps_graph = deps_parser.add_argument_group(title="Customise graph output")
  deps_graph.add_argument("--neat", dest="neat", action="store_true",
                          help="Produce a graph with transitive reduction.")
  deps_graph.add_argument("--outdot", dest="outdot", metavar="FILE",
                          help="Keep intermediate Graphviz dot file in %(metavar)s.")
  deps_graph.add_argument("--outgraph", dest="outgraph", metavar="FILE",
                          help="Store final output PDF file in %(metavar)s.")
  deps_graph.add_argument("--outmake", dest="outmake", metavar="FILE",
                          help=("Write the package's dependency tree to %(metavar)s as Makefile rules "
                                "(`pkg: dep1 dep2`, dependencies first, no recipes). "
                                "Does not require Graphviz."))
  deps_graph.add_argument("--runtime-only", dest="runtimeOnly", action="store_true",
                          help=("With --outmake, follow only requires (runtime dependencies, plus "
                                "untracked_requires) and skip build_requires, so build-only packages "
                                "are left out."))

  deps_docker = deps_parser.add_argument_group(title="Use a Docker container", description="""\
  If you're planning to build inside a Docker container, e.g. using bits
  build's --docker option, it may be useful to resolve dependencies inside that
  container as well, as which system packages are picked up may differ.
  """)
  _add_container_engine(deps_docker)
  deps_docker.add_argument("--docker", dest="docker", action="store_true",
                           help="Check for available system packages inside a Docker container.")
  deps_docker.add_argument("--docker-image", dest="dockerImage", metavar="IMAGE", default=None,
                           help=("The Docker image to use. Implies --docker. By default, an image "
                                 "is chosen based on the current or selected architecture."))
  deps_docker.add_argument("--docker-extra-args", default="", metavar="ARGLIST",
                           help=("Command-line arguments to pass to 'docker run'. "
                                 "Passed through verbatim -- separate multiple arguments "
                                 "with spaces, and make sure quoting is correct! Implies --docker."))

  ctx.config_dir(deps_parser.add_argument_group(title="Customise bits directories"),
                 help="The directory containing build recipes. Default '%(default)s'.")
  ctx.search_path(deps_parser)

  deps_system = deps_parser.add_mutually_exclusive_group()
  deps_system.add_argument("--prefer-system", "--always-prefer-system", dest="preferSystem",
                           nargs=0, const=True, default=False, action=_WarnAliasAction,
                           help="Always use system packages when compatible.")
  deps_system.add_argument("--no-system", dest="noSystem", nargs="?", const="*", default=None, metavar="PACKAGES",
                           help="Never use system packages for PACKAGES, even if compatible.")
  return deps_parser


def _makefile_order(graph):
  """Dependency-first order with alphabetical ties, local to Makefile export."""
  users = {p: [] for p in graph}
  remaining = {p: len(deps) for p, deps in graph.items()}
  for p, deps in graph.items():
    for dep in deps:
      users[dep].append(p)
  ready = [p for p in graph if not remaining[p]]
  heapify(ready)
  order = []
  while ready:
    p = heappop(ready)
    order.append(p)
    for user in users[p]:
      remaining[user] -= 1
      if not remaining[user]:
        heappush(ready, user)
  die_on_error(len(order) != len(graph), "Dependency cycle detected in Makefile export")
  return order


def deps_makefile(specs, package, runtime_only=False, header=True):
  """Return ``deps_graph`` as Makefile rules (``pkg: dep1 dep2``), no recipes.

  *header* adds the "generated by" comment line, which suits a file written to
  disk but not a value embedded in .meta.json.
  """
  lines = ["# Dependencies of %s%s, generated by `bits deps --outmake`."
           % (package, " (runtime only)" if runtime_only else "")] if header else []
  graph = deps_graph(specs, package, runtime_only)
  order = _makefile_order(graph)
  position = {p: i for i, p in enumerate(order)}
  for p in order:
    deps = sorted(graph[p], key=position.get)
    lines.append(("%s: %s" % (p, " ".join(deps))).rstrip())
  return "\n".join(lines) + "\n"


def bits_deps(args, parser):

  # Check if we have an output file
  outmake = getattr(args, "outmake", None)
  if not args.outgraph and not outmake:
    parser.error("Specify a PDF output file with --outgraph and/or a Makefile with --outmake")

  # Resolve all the package parsing boilerplate
  specs = {}

  def defaults_reader():
    # `bits deps` has no --flavour input, but still resolve `variables:` so any
    # gated entries (and the predefined arch vars) are materialised into a flat
    # map for the (?NAME) matchers rather than leaking raw {value, when} dicts.
    meta, body = read_defaults(args.configDir, args.defaults, parser.error, args.architecture)
    meta["variables"] = resolve_variables(meta.get("variables"), {}, args.architecture, args.defaults)
    return meta, body
  (err, overrides, taps, defaults_meta) = parse_defaults(args.disable, defaults_reader, debug)

  # Repository-provider discovery — mirror the build path (bits_build). Without it,
  # packages provided by repository providers are not on BITS_PATH and resolution
  # fails with "not found". In particular the walk is seeded with the active
  # defaults' own requires, so a provider pulled in that way — e.g.
  # ``defaults-release: requires: [lcg.bits]`` — is cloned before resolution,
  # exactly as `bits build` does it. Same clone cache (<work_dir>/REPOS) as build.
  _work_dir = getattr(args, "workDir", None) or os.environ.get("BITS_WORK_DIR", "sw")
  _prov = dict(
      config_dir        = args.configDir,
      work_dir          = _work_dir,
      # update_reference_repo() does os.path.abspath() on this, so it must be a
      # path, never None — mirror build's "%(workDir)s/MIRROR" default (the deps
      # parser doesn't define --reference-sources).
      reference_sources = getattr(args, "referenceSources", None) or os.path.join(_work_dir, "MIRROR"),
      fetch_repos       = getattr(args, "fetchRepos", True),
      taps              = taps,
      provider_policy   = getattr(args, "provider_policy", {}) or {},
  )

  # Always-on providers first (e.g. bits-providers, which itself carries the
  # `lcg.bits` provider recipe): cloning them extends BITS_PATH so the iterative
  # walk below can then see and clone the providers they declare.
  always_on_dirs = load_always_on_providers(
      bits_providers = getattr(args, "bits_providers", None),
      overrides = overrides, defaults = args.defaults,
      default_vars = defaults_meta.get("variables"), **_prov)
  provider_dirs = fetch_repo_providers_iteratively(
      packages = [args.package]
                 + list(defaults_meta.get("requires", []))
                 + list(defaults_meta.get("build_requires", [])),
      overrides    = overrides,
      defaults     = args.defaults,
      default_vars = defaults_meta.get("variables"),
      **_prov)
  provider_dirs.update(always_on_dirs)

  def perform_check(pkg, cmd):
    return getstatusoutput(cmd, env=credential_free_env())   # recipe code: no tokens

  system_packages, own_packages, failed, valid_defaults = \
      get_package_list(packages                = [args.package],
                     specs                   = specs,
                     config_dir               = args.configDir,
                     prefer_system            = args.preferSystem,
                     no_system                = args.noSystem,
                     architecture            = args.architecture,
                     disable                 = args.disable,
                     defaults                = args.defaults,
                     perform_prefer_check      = perform_check,
                     perform_requirement_check = perform_check,
                     perform_validate_defaults = lambda spec: validate_defaults(spec, args.defaults),
                     overrides               = overrides,
                     taps                    = taps,
                     log                     = debug,
                     provider_dirs           = provider_dirs,
                     defaults_meta           = defaults_meta)

  _bad_defaults, _missing_flavor = incompatible_flavor_defaults(valid_defaults, args.defaults, defaults_meta)
  die_on_error(bool(_bad_defaults) or _missing_flavor,
             "Specified default `%s' is not compatible with the packages you want to build.\n" % "::".join(args.defaults) +
             "Valid defaults:\n\n- " +
             "\n- ".join(sorted(valid_defaults)))

  for s in specs.values():
    # Remove disabled packages
    s["requires"] = [r for r in s["requires"] if r not in args.disable and r != "defaults-release"]
    s["build_requires"] = [r for r in s["build_requires"] if r not in args.disable and r != "defaults-release"]
    s["runtime_requires"] = [r for r in s["runtime_requires"] if r not in args.disable and r != "defaults-release"]

  if outmake:
    with open(outmake, "w") as fp:
      fp.write(deps_makefile(specs, args.package, getattr(args, "runtimeOnly", False)))
    info("Dependencies Makefile generated: %s" % outmake)
    if not args.outgraph:
      return

  # Determine which packages are only build/runtime dependencies
  all_build   = set()
  all_runtime = set()
  for k,spec in specs.items():
    all_build.update(spec["build_requires"])
    all_runtime.update(spec["runtime_requires"])
  all_both = all_build.intersection(all_runtime)

  dot = "digraph {\n"
  dot += "ratio=\"0.52\"\n"
  dot += 'graph [nodesep=0.25, ranksep=0.2];\n'
  dot += 'node [width=1.5, height=1, fonsize=46, margin=0.1];\n'
  dot += 'edge [penwidth=2];\n'

  for k,spec in specs.items():
    if k == "defaults-release":
      continue

    # Determine node color based on its dependency status
    color = None
    if k in all_both:
      color = "tomato1"
    elif k in all_runtime:
      color = "greenyellow"
    elif k in all_build:
      color = "plum"
    elif k == args.package:
      color = "gold"
    else:
      # A package that is not in any dependency set and is not the top-level
      # target — this should never happen given the get_package_list results.
      raise AssertionError("Unclassified package %r — this is a bug" % k)

    # Node definition
    dot += '"{}" [shape=box, style="rounded,filled", fontname="helvetica", fillcolor={}]\n'.format(k,color)

    # Connections (different whether it's a build dependency or a runtime one)
    for dep in spec["build_requires"]:
      dot += '"{}" -> "{}" [color=grey70]\n'.format(k, dep)
    for dep in spec["runtime_requires"]:
      dot += '"{}" -> "{}" [color=dodgerblue3]\n'.format(k, dep)

  dot += "}\n"

  # Write the DOT source to either the user-supplied path or a temp file.
  if args.outdot:
    dot_path = args.outdot
    with open(dot_path, "w") as fp:
      fp.write(dot)
  else:
    with NamedTemporaryFile(delete=False, mode="wt", suffix=".dot") as fp:
      fp.write(dot)
      dot_path = fp.name

  # Check if we have dot in PATH
  try:
    execute(["dot", "-V"])
  except OSError:
    die_on_error(True, "Could not find dot in PATH. Please install graphviz and add it to PATH.")
  try:
    if args.neat:
      execute("tred {f} > {f}.0 && mv {f}.0 {f}".format(f=dot_path))
    execute(["dot", dot_path, "-Tpdf", "-o", args.outgraph])
  except Exception as e:
    error("Error generating dependencies with dot: %s: %s", type(e).__name__, e)
  else:
    info("Dependencies graph generated: %s" % args.outgraph)
  if dot_path != args.outdot:
    remove(dot_path)
  else:
    info("Intermediate dot file for Graphviz saved: %s" % args.outdot)
