# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""`bits import` — import a foreign CVMFS deployment into a bits reuse overlay.

Harvest each deployed module's *resolved* environment (via `modulecmd display`)
or read an equivalent manifest, classify it, closure-check the set, stamp it with
one deterministic ``build_id``, and generate a per-build_id overlay
(``MODULES/<build_id>/<arch>/``: bits modulefiles + build-sufficient ``init.sh``
+ module-side ``.meta.json`` + a ``.cvmfscatalog`` subcatalog) that relaxed reuse
can graft without recompiling.

This is the thin CLI driver; all transform logic lives in
``bits_helpers.cvmfs_import`` (stdlib-only, fully unit-tested). The only
non-deterministic step is the ``modulecmd`` shell-out during harvest.
"""

import json
import os

from bits_helpers.log import error, info, warning
from bits_helpers.cvmfs_import import (
    AliasMap, harvest_display, corpus_from_manifest, import_release,
)
from bits_helpers.args_common import _WarnAliasAction

_MODULERC_NAMES = ("modulerc", ".modulerc", ".version")


def _list_modules(modulepath):
    """Enumerate ``<name>/<version>`` module ids under a modulepath directory.

    Hidden files and modulerc/version control files are skipped; the directory
    tree below *modulepath* maps to the module name, the leaf file to the version.
    """
    ids = []
    for root, _dirs, files in os.walk(modulepath):
        rel = os.path.relpath(root, modulepath)
        name = "" if rel == "." else rel
        for fname in files:
            if fname.startswith(".") or fname in _MODULERC_NAMES:
                continue
            ids.append("%s/%s" % (name, fname) if name else fname)
    return sorted(ids)


def doImport(args, parser):
    """Drive `bits import`. Returns True on success, False on refusal/error."""
    out_root = getattr(args, "importOut", None) or os.path.join(
        args.workDir, "MODULES")
    arch = args.architecture or "unknown"
    label = getattr(args, "importLabel", None) or "import"
    alias_path = getattr(args, "importAliases", None)
    alias = AliasMap.load(alias_path) if alias_path else AliasMap()
    force = bool(getattr(args, "importForce", False))

    manifest = getattr(args, "importManifest", None)
    modulepath = getattr(args, "importModulepath", None)

    # Trusted mode: harvest a bits-built deployment directly (no modulecmd) and
    # re-anchor its own modulefiles to the absolute Packages root.
    if getattr(args, "importTrusted", False):
        from bits_helpers.cvmfs_import import import_trusted_release
        install_base = getattr(args, "importInstallBase", None)
        if not (modulepath and install_base):
            error("import --trusted needs --modulepath <modules-tree> and "
                  "--install-base <Packages-root>")
            return False
        result = import_trusted_release(modulepath, install_base, arch, out_root,
                                        label=label, force=force)
        if result["build_id"] is None:
            error("import: release is not closed; missing deps: %s",
                  ", ".join(result["dangling"]))
            return False
        info("import: build_id %s", result["build_id"])
        info("import: wrote %d module(s) under %s", len(result["written"]),
             os.path.join(out_root, result["build_id"], arch))
        return True

    if manifest:
        try:
            with open(manifest) as fh:
                corpus = corpus_from_manifest(json.load(fh))
        except Exception as exc:
            error("import: cannot read manifest %s: %s", manifest, exc)
            return False
        if not corpus:
            error("import: manifest %s contained no packages", manifest)
            return False
    elif modulepath:
        if not os.path.isdir(modulepath):
            error("import: modulepath %s does not exist", modulepath)
            return False
        corpus = {}
        for mid in _list_modules(modulepath):
            entry = harvest_display(mid, modulepath)
            if entry is not None:
                corpus[mid] = entry
        if not corpus:
            error("import: no modules harvested from %s "
                  "(is environment-modules installed?)", modulepath)
            return False
    else:
        error("import: provide --manifest <file> or --modulepath <dir>")
        return False

    result = import_release(corpus, label, arch, out_root, alias=alias,
                            abi_tag=(args.architecture or ""), force=force)

    if result["dangling"] and not force:
        error("import: release is not closed; these dependencies are "
              "missing from the set: %s", ", ".join(result["dangling"]))
        info("Import the missing packages too, add aliases, or re-run with "
             "--force to stamp an open set anyway.")
        return False

    info("import: build_id %s", result["build_id"])
    info("import: wrote %d module(s) under %s",
         len(result["written"]),
         os.path.join(out_root, result["build_id"], arch))

    if alias_path:
        gaps = alias.unmapped([mid.split("/", 1)[0] for mid in corpus])
        if gaps:
            warning("import: %d name(s) had no bits alias and were passed "
                    "through unchanged: %s", len(gaps), ", ".join(gaps))
    return True


def add_import_arguments(subparsers, ctx):
  """`bits import` — import a foreign CVMFS deployment into a reuse overlay."""
  import_parser = subparsers.add_parser(
      "import",
      help="import a foreign CVMFS deployment (e.g. LCG) into a bits reuse overlay",
      description=(
          "Harvest each deployed module's resolved environment (or read a "
          "manifest), closure-check the set, stamp it with one deterministic "
          "build_id, and generate a per-build_id overlay (build-sufficient bits "
          "modulefiles + module-side .meta.json + .cvmfscatalog) that "
          "'bits build --reuse-from <modules-path>|cvmfs' can reuse without "
          "recompiling."
      ),
  )
  ctx.work_dir(import_parser,
               help="Build work area (overlay defaults to <work-dir>/MODULES).")
  ctx.architecture(import_parser,
                   help="Architecture the deployment was built for (default: %(default)s).")
  ctx.arch_defaults(import_parser)
  import_parser.add_argument("--modulepath", dest="importModulepath",
                             metavar="DIR", default=None,
                             help="MODULEPATH of the foreign deployment to harvest via modulecmd.")
  import_parser.add_argument("--manifest", dest="importManifest",
                             metavar="FILE", default=None,
                             help="JSON manifest to import instead of harvesting (fallback when "
                                  "no modulefiles exist).")
  import_parser.add_argument("--trusted", dest="importTrusted", action="store_true",
                             help="Trusted mode: harvest a bits-built deployment directly, reading "
                                  "its own modulefiles (--modulepath) and re-anchoring them to "
                                  "--install-base, capturing package hashes from the install tree. "
                                  "Deterministic (no modulecmd); publishable strict reuse.")
  import_parser.add_argument("--install-base", dest="importInstallBase",
                             metavar="DIR", default=None,
                             help="With --trusted, the absolute Packages root the modulefiles' "
                                  "BASEDIR resolves to (and where each package's .meta.json lives).")
  import_parser.add_argument("--aliases", dest="importAliases",
                             metavar="FILE", default=None,
                             help="JSON name-alias map (foreign -> bits names).")
  import_parser.add_argument("--label", dest="importLabel",
                             metavar="NAME", default=None,
                             help="Human-readable build_id prefix (e.g. LCG_109). Default: import.")
  import_parser.add_argument("--out", dest="importOut",
                             metavar="DIR", default=None,
                             help="Overlay root to write into (default: <work-dir>/MODULES).")
  import_parser.add_argument("--force-overwrite", "--force", dest="importForce",
                             nargs=0, const=True, default=False, action=_WarnAliasAction,
                             help="Stamp and write even if the release is not closed (deps missing).")
  return import_parser
