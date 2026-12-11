# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""``bits cvmfs-path`` — resolve a package's CVMFS publish path from the group's
templates, without building.

The publish pipeline records each group's path templates (declared once in
defaults-release.sh under system:) in every package's .meta.json and expands
them at publish time. But the pre-build *reserve* — which takes a gateway lease
on the target namespace before spending hours building — runs before any
.meta.json exists. Rather than re-deriving the path from scattered ui-config
keys (which could drift from what the build records), the reserve asks bits:
this command resolves the very same templates (layout.resolve_cvmfs_templates)
and prints the target path, so the reserved namespace and the published path
cannot diverge.

Authorization (who may publish where) stays in the pipeline: it decides admin
vs user and passes --admin/--login. This command only resolves paths.
"""

import os
import re

from bits.log import debug, die_on_error
from bits.utilities import git
from bits.paths import get_config_paths
from bits.recipes.defaults import parse_defaults, read_defaults
from bits.recipes.matchers import resolve_variables
from bits.arch import compute_combined_arch
from bits.cvmfs.layout import (
    resolve_cvmfs_templates, resolve_release, path_release, bake_release,
    resolve_day, bake_day, bake_variables, nightly_slot_gap)


# The placeholder set the publish pipeline's _expand_tmpl understands. {commit}
# and {revision} are not known before the build, so the reserve resolves them to
# empty — it is a best-effort, version-level pre-check (the reserve itself is
# documented as such). {tag} and {version} both map to the version segment.
def _expand(tmpl, subst):
  for key, val in subst.items():
    tmpl = tmpl.replace("{%s}" % key, val)
  return tmpl


def _load_providers(args, defaults_reader, cli_disable, overrides, taps, defaults_meta):
  """The defaults with the provider repositories loaded, as bits build loads them:
  in ship or key4hep the compiler and build-type profiles are in stacks.bits."""
  from bits.build.run import providers_and_defaults   # heavy: imported when used
  if not getattr(args, "referenceSources", None):     # cvmfs-path has no --reference-sources
    args.referenceSources = os.path.join(args.workDir, "MIRROR")
  _, _, defaults_meta, _, _ = providers_and_defaults(
    args, [args.package], os.path.abspath(args.workDir), defaults_reader, cli_disable,
    overrides, taps, defaults_meta, parse=parse_defaults)
  return defaults_meta


def bits_cvmfs_path(args, parser):
  """Resolve and print the CVMFS publish path for one package.

  The path is printed to stdout. Aborts via die_on_error when a defaults
  profile is found in no repository, the group declares no CVMFS prefix, or a
  non-admin path is requested without a login.
  """
  from bits.recipes.repo_provider import resolve_config_dir
  resolve_config_dir(args)

  # The recipes' branch, read as build/run.py does: empty when detached or not a
  # checkout (git's error text must never become the {release} segment).
  _err, _value = git(("symbolic-ref", "-q", "HEAD"),
                     directory=args.configDir, check=False)
  _branch_basename = re.sub("refs/heads/", "", _value) if _err == 0 else ""

  # Load the defaults and the provider repositories as `bits build` does: the
  # profiles' append_arch makes {arch}, the release picks the providers' branch.
  from bits.build.run import resolve_defaults_variables

  def defaults_reader():
    meta, body = read_defaults(args.configDir, args.defaults, parser.error, args.architecture)
    resolve_defaults_variables(meta, args, _branch_basename)
    return meta, body
  cli_disable = list(args.disable)
  err, overrides, taps, defaults_meta = parse_defaults(
      args.disable, defaults_reader, debug, args.architecture, args.configDir)
  die_on_error(err, err)
  defaults_meta = _load_providers(args, defaults_reader, cli_disable, overrides, taps,
                                  defaults_meta)
  missing = [d for d in (defaults_meta or {}).get("_missing_defaults", []) if d != "release"]
  die_on_error(bool(missing),
               "No defaults-%s.sh found for --defaults %s. Searched:\n  %s\n"
               "Check the name, or add the repository that provides it."
               % ("/defaults-".join(missing), "::".join(args.defaults),
                  "\n  ".join(get_config_paths(args.configDir))))

  # Fold --set values into the variables exactly as the build does, so an
  # explicit --set release=LCG_110 reaches the {release} segment.
  defaults_meta = dict(defaults_meta or {})
  defaults_meta["variables"] = resolve_variables(
      defaults_meta.get("variables"), getattr(args, "flavours", None) or {},
      args.architecture, args.defaults)

  tmpls = resolve_cvmfs_templates(
      defaults_meta, getattr(args, "prefix", None) or None)
  die_on_error(tmpls is None,
             "no CVMFS root: the loaded defaults declare no system.prefix and "
             "no --prefix fallback was given; cannot resolve a publish path")

  # Effective root: admins publish under the group prefix; users publish under
  # <user_prefix>/<login>. This mirrors the publish loop (IS_ADMIN + user_prefix).
  if args.admin:
    root = tmpls["prefix"].rstrip("/")
  else:
    die_on_error(not args.login,
               "--login is required to resolve a non-admin (user) path")
    root = tmpls["user_prefix"].rstrip("/") + "/" + args.login

  kind = args.kind or ("packages" if tmpls.get("packages") else "releases")
  tmpl = {"releases": tmpls["path"],
          "packages": tmpls.get("packages") or tmpls["path"],
          "modules":  tmpls["modules"],
          "shared":   tmpls["shared"]}[kind]

  # A package of system: nightly: has its own slot for its tree, as the publish places it.
  tree_kind = "packages" if tmpls.get("packages") else "releases"
  nightly = kind == tree_kind and (args.package or "") in (tmpls.get("nightly_packages") or ())
  if nightly:
    tmpl = tmpls["nightly_path"]

  # {release} is resolved exactly as the build does, so the reserved namespace
  # matches the published path: an explicit non-trunk release: in the defaults,
  # else the recipe dir's branch name (-patches stripped), else main (which
  # collapses out of the path).
  _release = path_release(resolve_release(defaults_meta, _branch_basename))
  _day = resolve_day(defaults_meta, getattr(args, "day", None))
  _gap = nightly and nightly_slot_gap(tmpl, _release, _day)
  die_on_error(bool(_gap), "system: nightly: path names %s, but it has no value: pass "
               "--set release=... and --day ..." % _gap)
  tmpl = bake_release(tmpl, _release)

  # {day} baked identically to the build so the reserved path matches the
  # published one (see layout.resolve_day for the auto-weekday / --day rule).
  tmpl = bake_day(tmpl, _day)
  try:
    tmpl = bake_variables(tmpl, defaults_meta.get("variables"))   # as the build
  except ValueError as exc:
    die_on_error(True, str(exc))

  # {family} is per-package and unknown before the build, so it collapses to
  # empty — the templates use the trailing-slash form {family}{pkg}.
  _fam = getattr(args, "family", None)
  subst = {
      "prefix":      root,
      "pkg":         args.package or "",
      "tag":         args.version or "",
      "version":     args.version or "",
      "revision":    "",
      "platform":    args.platform or "",
      # The build-qualified arch the build would use (e.g. x86_64-el9-gcc14-opt).
      "arch":        compute_combined_arch(defaults_meta, args.defaults,
                                           args.architecture),
      "install_dir": args.installDir or "",
      "commit":      "",
      "user":        args.login or "",
      "family":      (_fam + "/") if _fam else "",
  }

  # Expand the remaining tokens literally — do NOT normalise/collapse slashes:
  # the publish pipeline expands the same .meta.json template literally, so the
  # reserve path this produces must match it byte-for-byte. ({release} is already
  # baked/collapsed above by the shared bake_release, exactly as the build does.)
  path = _expand(tmpl, subst)
  left = re.search(r"\{\w+\}", path)
  die_on_error(bool(left), "unresolved %s in CVMFS path %s"
             % (left.group(0) if left else "", path))
  print(path)


def add_cvmfs_path_arguments(subparsers, ctx):
  """`bits cvmfs-path` — resolve a package's CVMFS publish path."""

  # ── cvmfs-path ────────────────────────────────────────────────────────────
  # Resolve a package's CVMFS publish path from the group's templates
  # (defaults-release.sh) without building. Used by the publish pipeline's
  # pre-build namespace reserve so the reserved path matches what the build
  # will record in .meta.json. Authorization stays in the pipeline (it passes
  # --admin/--login); this command only expands templates.
  cvmfs_path_parser = subparsers.add_parser(
      "cvmfs-path",
      help="resolve a package's CVMFS publish path from the group's templates",
      description=(
          "Resolve the CVMFS publish path for a package from the group's path "
          "templates (declared in defaults-release.sh under system:), without "
          "building. Prints the absolute /cvmfs/<repo>/<path>. The publish "
          "pipeline's pre-build reserve uses this so the reserved namespace and "
          "the published path derive from the same single source."
      ),
  )
  cvmfs_path_parser.add_argument(
      "--package", dest="package", metavar="NAME", required=True,
      help="Package name ({pkg} in the template).")
  cvmfs_path_parser.add_argument(
      "--version", dest="version", metavar="VER", default="",
      help="Version/tag segment ({tag}/{version} in the template).")
  cvmfs_path_parser.add_argument(
      "--platform", dest="platform", metavar="PLAT", default="",
      help="Platform ({platform} in the template).")
  cvmfs_path_parser.add_argument(
      "--install-dir", dest="installDir", metavar="DIR", default="",
      help="CVMFS install-dir ({install_dir} in the template).")
  cvmfs_path_parser.add_argument(
      "--day", dest="day", metavar="DAY", default=None,
      help="Value for the {day} nightly slot; must match the build (pass the same "
           "--day). Default: auto UTC weekday when the template uses {day}.")
  cvmfs_path_parser.add_argument(
      "--kind", dest="kind", choices=["releases", "packages", "modules", "shared"],
      default=None,
      help="Which template to resolve (default: packages when the group has a "
           "cvmfs_packages_template, else releases).")
  cvmfs_path_parser.add_argument(
      "--admin", dest="admin", action="store_true", default=False,
      help="Resolve the admin (group-prefix) path. Without it, a user path "
           "under <user_prefix>/<login> is resolved (requires --login).")
  cvmfs_path_parser.add_argument(
      "--login", dest="login", metavar="USER", default="",
      help="User login for a non-admin path ({user}; appended to user_prefix).")
  cvmfs_path_parser.add_argument(
      "--prefix", dest="prefix", metavar="ROOT", default="",
      help="Fallback CVMFS root used only when the loaded defaults declare no "
           "system.prefix (for recipe sets that cannot declare their own).")
  ctx.defaults(cvmfs_path_parser,
               help="Use defaults from CONFIGDIR/defaults-%(metavar)s.sh.")
  ctx.architecture(cvmfs_path_parser,
                   help="Target architecture used to load the defaults. Default '%(default)s'.")
  ctx.config_dir(cvmfs_path_parser,
                 help="The directory containing build recipes. Default '%(default)s'.")
  ctx.work_dir(cvmfs_path_parser,
               help="Where the provider repositories are cloned, as for bits build. "
                    "Default '%(default)s'.")
  ctx.search_path(cvmfs_path_parser)
  ctx.chdir(cvmfs_path_parser,
            help="Change to the specified directory before doing anything. "
                 "Default '%(default)s'.")
  cvmfs_path_parser.add_argument(
      "--disable", dest="disable", metavar="PACKAGE", default=[], action="append",
      help="Disable the given package(s) when loading defaults. May be repeated.")
  cvmfs_path_parser.add_argument(
      "--flavour", "--flavor", "--set", dest="flavours", action="append",
      default=[], metavar="NAME[=VALUE]",
      help="Same as `bits build --set`; pass the build's values (e.g. "
           "release=LCG_110) so {release} resolves as it does in the build.")
  return cvmfs_path_parser
