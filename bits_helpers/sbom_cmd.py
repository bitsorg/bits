# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""The `bits sbom` command: write the SBOM files of a build manifest."""

import json

from bits_helpers.sbom import FILES, has_dependency_graph, render


def add_sbom_arguments(subparsers, ctx):
  """`bits sbom` — export a build manifest as a CycloneDX / SPDX SBOM."""
  sbom_parser = subparsers.add_parser(
      "sbom",
      help="export a build manifest as an SBOM (CycloneDX 1.6 / SPDX 2.3 JSON)",
      description=(
          "Write the Software Bill of Materials of a build, from its bits build "
          "manifest (MANIFESTS/bits-manifest-*.json): CycloneDX 1.6 JSON "
          "(sbom.cdx.json) and/or SPDX 2.3 JSON (sbom.spdx.json). Deterministic: "
          "the same manifest gives identical files. Manifests before schema v4 "
          "have no dependency edges; their SBOM lists components only."
      ),
  )
  sbom_parser.add_argument("manifest", metavar="MANIFEST",
                           help="bits build manifest JSON file.")
  sbom_parser.add_argument("--format", dest="format", choices=["cyclonedx", "spdx", "both"],
                           default="both", help="SBOM format(s). Default: %(default)s.")
  sbom_parser.add_argument("-o", "--output-dir", dest="outDir", metavar="DIR", default=".",
                           help=("Directory to write sbom.cdx.json / sbom.spdx.json into, or '-' "
                                 "for stdout (single --format). Default: the current directory."))
  sbom_parser.add_argument("--build-id", dest="buildId", metavar="ID", default=None,
                           help="Release name in the SBOM. Default: the manifest's build id.")
  return sbom_parser


def doSbom(args, parser):  # noqa: N802
  """`bits sbom MANIFEST [--format …] [-o DIR]`: write the SBOM file(s)."""
  import os
  import sys
  from bits_helpers.log import info, warning
  from bits_helpers.provenance import build_id_from_manifest
  try:
    with open(args.manifest) as fh:
      manifest = json.load(fh)
    if not isinstance(manifest, dict):
      raise ValueError("not a JSON object")
  except (OSError, ValueError) as exc:
    parser.error("cannot read manifest %s: %s" % (args.manifest, exc))
  if not has_dependency_graph(manifest):
    warning("%s is a schema v%s manifest: no dependency edges, the SBOM lists "
            "components only (rebuild with this bits for the graph)",
            args.manifest, manifest.get("schema_version", "?"))
  # A published BOM names its release; a build manifest's id is recomputed.
  build_id = (args.buildId or manifest.get("build_id")
              or build_id_from_manifest(manifest) or "unknown")
  fmts = list(FILES) if args.format == "both" else [args.format]
  if args.outDir == "-" and len(fmts) != 1:
    parser.error("-o - (stdout) needs a single --format")
  try:
    texts = [(fmt, render(manifest, fmt, build_id)) for fmt in fmts]
  except ValueError as exc:
    parser.error("%s: %s" % (args.manifest, exc))
  if args.outDir == "-":
    sys.stdout.write(texts[0][1])
    return 0
  os.makedirs(args.outDir, exist_ok=True)
  for fmt, text in texts:
    path = os.path.join(args.outDir, FILES[fmt])
    with open(path, "w", encoding="utf-8") as fh:
      fh.write(text)
    info("SBOM (%s) -> %s", fmt, path)
  return 0
