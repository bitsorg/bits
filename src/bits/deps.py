#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The dependency graph of a package (the `bits deps` command is in commands/deps.py)."""


def deps_graph(specs, package, runtime_only=False):
  """Return a canonical {pkg: [direct deps]} for only this package's closure.

  Visit each node once, then sort node names and deduplicated edges for stable
  JSON regardless of hash seed, recipe ordering or unrelated build targets.
  No topological sort is needed. Runtime graphs include untracked runtime deps.
  Virtual defaults-release is excluded from both metadata and Makefile output.
  """
  graph, todo = {}, [package]
  while todo:
    p = todo.pop()
    if p in graph or p == "defaults-release":
      continue
    spec = specs[p]
    if runtime_only:
      deps = set(spec.get("runtime_requires", ())) | set(spec.get("untracked_requires", ()))
    else:
      deps = set(spec["requires"])
    # Names without a spec (e.g. an untracked dep satisfied by the system and
    # disabled during resolution) are not part of the closure.
    deps = {d for d in deps if d in specs and d != "defaults-release"}
    graph[p] = sorted(deps)
    todo.extend(dep for dep in deps if dep not in graph)
  return {p: graph[p] for p in sorted(graph)}
