# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""`bits publish --release-view <name>` — publish the merged view for a release.

Unions every package of one release (one ``build_id``) into
``<cvmfs-target>/Views/<name>-<build_id>/<arch>/`` with relative symlinks + a
nested ``.cvmfscatalog``, so consumers get a single-entry environment for the
release with no per-node view build (``bits enter --view`` prefers it).

The ``build_id`` is *not* given on the command line — it is read from the
packages' ``.meta.json``: from the named package's metadata when a package is
given, otherwise auto-detected from the build area (and, if the area holds more
than one build, you are asked to disambiguate by naming the top package).
"""

import json
import os

from bits_helpers.errors import BitsError
from bits_helpers.log import debug, info, warning
from bits_helpers.view import collect_build_id_roots, build_published_view, layout_views_dir


def _build_id_of_package(work_dir, architecture, package):
    """Read the build_id from a named package's .meta.json under the work area.

    *package* may be ``name`` or ``name/version``; the first installed match wins.
    Matching is on the recorded package name (``.meta.json``'s ``package.name``),
    not the directory layout.
    """
    name = package.split("/", 1)[0]
    base = os.path.join(work_dir, architecture)
    for dirpath, dirs, files in os.walk(base):
        if ".meta.json" not in files:
            continue
        dirs[:] = []   # a package root: do not descend into its contents
        try:
            with open(os.path.join(dirpath, ".meta.json")) as fh:
                meta = json.load(fh)
        except (OSError, ValueError) as exc:
            debug("view: %s/.meta.json cannot be read: %s", dirpath, exc)
            continue
        pkg = meta.get("package")
        pkg_name = pkg.get("name") if isinstance(pkg, dict) else pkg
        if pkg_name == name and meta.get("build_id"):
            return meta["build_id"]
    return None


def _build_ids_in_area(work_dir, architecture):
    """Return the set of build_ids present in the work area for this arch."""
    base = os.path.join(work_dir, architecture)
    ids = set()
    for dirpath, dirs, files in os.walk(base):
        if ".meta.json" not in files:
            continue
        dirs[:] = []
        try:
            with open(os.path.join(dirpath, ".meta.json")) as fh:
                bid = json.load(fh).get("build_id")
        except (OSError, ValueError, AttributeError) as exc:
            debug("view: %s/.meta.json cannot be read: %s", dirpath, exc)
            continue
        if bid:
            ids.add(bid)
    return ids


def _resolve_build_id(args, work_dir, architecture):
    """Derive the build_id to publish a view for; BitsError when there is none
    or more than one to choose from."""
    package = getattr(args, "package", None)
    if package:
        bid = _build_id_of_package(work_dir, architecture, package)
        if not bid:
            raise BitsError("publish --release-view: no build_id found for package %s under %s/%s"
                            % (package, work_dir, architecture))
        return bid
    ids = _build_ids_in_area(work_dir, architecture)
    if not ids:
        raise BitsError("publish --release-view: no packages with a build_id found under %s/%s"
                        % (work_dir, architecture))
    if len(ids) > 1:
        raise BitsError("publish --release-view: %d build_ids in the build area: %s. Name the "
                        "release's top package to pick one (e.g. `bits publish --release-view %s "
                        "ROOT/<ver>`)." % (len(ids), ", ".join(sorted(ids)),
                                           getattr(args, "publishView", "<name>")))
    return ids.pop()


def doPublishView(args, parser):
    """Build and place the named release view; BitsError when it cannot be."""
    name = args.publishView
    architecture = args.architecture
    work_dir = os.path.abspath(args.workDir)
    # The view's symlinks must resolve where the packages finally live, so they
    # are collected from the deployed target, not the raw build area.
    store = getattr(args, "cvmfsTarget", None) or work_dir

    build_id = _resolve_build_id(args, work_dir, architecture)

    roots = collect_build_id_roots(store, build_id, architecture=architecture)
    if not roots:
        raise BitsError("publish --release-view: no deployed packages for build_id %s under %s "
                        "(publish the packages first)." % (build_id, store))

    views_dir = layout_views_dir(roots)
    if getattr(args, "dryRun", False):      # nothing is made
        info("[dry-run] publish --release-view: would place '%s' (%s), %d package(s), under "
             "%s/%s", name, build_id, len(roots), store, views_dir)
        return
    result = build_published_view(roots, name, build_id, architecture, store,
                                  views_dir=views_dir)
    # Compliance obligations live at the release root: place NOTICE and the
    # GPL source offer in the published view, generated from this build's
    # manifest. Best-effort — never fails the view publish.
    try:
        from bits_helpers.certify import load_build_manifests
        from bits_helpers.notice import write_release_compliance
        from bits_helpers.provenance import build_id_from_manifest
        for man in load_build_manifests(os.path.join(work_dir, "MANIFESTS")):
            if build_id_from_manifest(man) == build_id:
                write_release_compliance(result["view_dir"],
                                         man.get("packages") or [], build_id,
                                         manifest=man)
                break
        else:
            debug("publish --release-view: no local manifest for %s — NOTICE skipped",
                  build_id)
    except Exception as exc:              # pylint: disable=broad-except
        warning("publish --release-view: could not write NOTICE/source-offer: %s", exc)
    info("publish --release-view: '%s' (%s) — %d package(s) -> %s (%d link(s))",
         name, build_id, len(roots), result["view_dir"], len(result["linked"]))
    if result["conflicts"]:
        warning("publish --release-view: %d file conflict(s), first writer kept; e.g. %s",
                len(result["conflicts"]),
                ", ".join(c[0] for c in result["conflicts"][:5]))
