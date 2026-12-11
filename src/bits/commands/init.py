# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

# Standard library
import os
from os.path import join
import os.path as path

# Internal
from bits.cmd import credential_free_env, getstatusoutput
from bits.errors import BitsError
from bits.scm import SCMError
from bits.scm.git import git, Git
from bits.log import banner, debug, die_on_error, error, info, warning
from bits.recipes.defaults import (
    parse_defaults, read_defaults, validate_defaults, incompatible_flavor_defaults,
    valid_defaults_text)
from bits.recipes.packages import get_package_list
from bits.build.workarea import update_reference_repo_spec
from bits.commands.shared_options import add_dry_run_help
from bits.commands import use as bits_use
from bits.utilities import apply_version_from, resolve_tag
import copy
import re
import shutil
import tempfile


def parse_packages_definition(pkgname):
  return [ dict(zip(["name","ver"], y.split("@")[0:2]))
           for y in [ x+"@" for x in list(filter(lambda y: y, pkgname.split(","))) ] ]


def is_group_checkout(pkgname):
  """`bits init <group>.bits`: a recipe repository to check out, not a package."""
  pkgs = parse_packages_definition(pkgname or "")
  return len(pkgs) == 1 and pkgs[0]["name"].endswith(".bits")


# Mapping: (argparse attribute, bits.rc key, short-flag alias or None)
# Used by init_config to decide which settings to persist.
_INIT_RC_MAP = [
    # attr              rc_key               short_flag
    ("providers",       "providers",          None),
    ("initRemoteStore", "remote_store",       None),
    ("initWriteStore",  "write_store",        None),
    ("organisation",    "organisation",       None),
    ("workDir",         "work_dir",           "w"),
    ("architecture",    "architecture",       "a"),
    ("defaults",        "defaults",           None),
    ("configDir",       "config_dir",         "c"),
    ("referenceSources","reference_sources",  None),
]

# Canonical flag names that map directly to an rc key (long-form, normalised).
_LONG_FLAG_TO_RC = {entry[0].lower(): entry[1] for entry in _INIT_RC_MAP}
_LONG_FLAG_TO_RC.update({
    "community":          "organisation",
    "remote_store":       "remote_store",
    "write_store":        "write_store",
    "work_dir":           "work_dir",
    "config_dir":         "config_dir",
    "reference_sources":  "reference_sources",
})
_SHORT_FLAG_TO_ATTR = {entry[2]: entry[0] for entry in _INIT_RC_MAP if entry[2]}


def _explicit_rc_keys(explicit_flags):
  """Return the set of bits.rc keys the user explicitly requested."""
  keys = set()
  for flag in explicit_flags:
    if flag in _LONG_FLAG_TO_RC:
      keys.add(_LONG_FLAG_TO_RC[flag])
    elif flag in _SHORT_FLAG_TO_ATTR:
      attr = _SHORT_FLAG_TO_ATTR[flag]
      for a, rc_key, _ in _INIT_RC_MAP:
        if a == attr:
          keys.add(rc_key)
          break
  return keys


# Where each persistable setting is recorded in the bits use profile.
# (section, canonical flag, args attribute). --architecture (a platform) and
# --defaults go to [common], so q/enter find the tree they build into; the rest
# to [build]. community/providers have no build-time flag (see _INIT_ENV_ONLY).
_INIT_PROFILE_MAP = {
    "architecture":      ("common", "--architecture",      "architecture"),
    "work_dir":          ("build",  "--work-dir",          "workDir"),
    "config_dir":        ("build",  "--config-dir",        "configDir"),
    "defaults":          ("common", "--defaults",          "defaults"),
    "reference_sources": ("build",  "--reference-sources", "referenceSources"),
    "remote_store":      ("build",  "--remote-store",      "initRemoteStore"),
    "write_store":       ("build",  "--write-store",       "initWriteStore"),
}
_INIT_ENV_ONLY = {"organisation": ("BITS_COMMUNITY",    "organisation"),
                  "providers":    ("BITS_PROVIDERS",    "providers")}


def _saved(section):
  """The active profile's *section* tokens ([] without one)."""
  path = bits_use._read_path()
  return bits_use.read_all(path).get(section, []) if path else []


def _merged(old, new):
  """*old* tokens without the options *new* sets (flag VALUE pairs), then *new*."""
  aliases = {"-a": "--architecture"}
  flags = {aliases.get(t, t) for t in new[::2]}
  kept, skip = [], False
  for t in old:
    if skip:
      skip = False
    elif aliases.get(t, t) in flags:
      skip = True
    elif t.split("=", 1)[0] not in flags:
      kept.append(t)
  return kept + new


def init_config(args):
  """Record the options supplied on the CLI as a reusable ``bits use`` profile
  (``./.bitsuse`` or a ~/.bits/use record), so they need not be repeated on
  every build. Only settings the user explicitly named are saved:
  ``--architecture`` and ``--defaults`` go to ``[common]``, the rest to ``[build]``.

  ``organisation`` (the community) and ``providers`` have no build-time flag; for
  those the user is pointed at ``$BITS_COMMUNITY`` / ``$BITS_PROVIDERS``. With --dry-run the
  resulting profile is printed without writing.
  """

  explicit = getattr(args, "_init_explicit", set())
  rc_keys  = _explicit_rc_keys(explicit)

  if not rc_keys:
    info("No configuration options specified — nothing to save.\n"
         "Run 'bits init --help' to see the settings you can persist.\n"
         "To clone package sources for development, supply a PACKAGE name:\n"
         "  bits init [--dist USER/REPO@BRANCH] PACKAGE")
    return

  tokens = {"common": [], "build": []}
  for key in rc_keys:
    if key in _INIT_ENV_ONLY:
      env, attr = _INIT_ENV_ONLY[key]
      val = getattr(args, attr, None)
      warning("'%s' has no build-time flag and is not saved to the profile; "
              "set it globally with %s=%s", key, env,
              val if val is not None else "…")
      continue
    section, flag, attr = _INIT_PROFILE_MAP[key]
    val = getattr(args, attr, None)
    if val is None:
      continue
    if isinstance(val, list):          # defaults is a list after finalise_args
      val = "::".join(val)
    tokens[section] += [flag, str(val)]

  if args.dryRun:
    preview = "\n".join("[%s] %s" % (s, " ".join(t)) for s, t in tokens.items() if t)
    info("Would save to the bits use profile:\n%s", preview or "(nothing)")
    return

  if tokens["common"]:                   # [common] keeps the other one of -a / --defaults
    tokens["common"] = _merged(_saved("common"), tokens["common"])
  saved_to = None
  for section in ("common", "build"):
    if tokens[section]:
      saved_to = bits_use.write_section(section, tokens[section])
  if saved_to:
    banner("Saved to the bits use profile (%s).", bits_use._src_label(saved_to))
  else:
    info("Nothing saved (community/providers use environment variables).")


def _checkout_recipes_only(args):
  """Clone the recipe (alidist) repository into ``args.configDir`` and exit.

  This is the classic ``aliBuild init`` behaviour when no PACKAGE is given:
  check out the recipes for development. The repository and branch come from
  ``--dist`` (default ``alisw/alidist``, its default branch); the destination is
  ``--config-dir`` (default ``alidist``).
  """
  dist = args.dist if isinstance(args.dist, dict) else {}
  repo = dist.get("repo") or "alisw/alidist"
  ver  = dist.get("ver") or ""          # "" = the repository's default branch
  url  = repo if ":" in repo else "https://github.com/" + repo

  if path.exists(args.configDir):
    warning("Recipes already checked out at %s — leaving them as is.", args.configDir)
    return
  if args.dryRun:
    info("Would clone recipes from %s (branch %s) into %s.\n"
         "--dry-run / -n specified. Doing nothing.", url, ver or "default", args.configDir)
    return

  cmd = ["clone", "--origin", "upstream", url]
  if ver:
    cmd.extend(["-b", ver])
  cmd.append(args.configDir)
  git(cmd)
  banner("Recipes checked out at %s.\n"
         "Edit them there, then build with: aliBuild build <PACKAGE>", args.configDir)


def _checkout_group_repo(args, group):
  """`bits init <group>.bits`: resolve *group* in the provider registry
  (bits-providers) and clone the repository it points to into $CWD, so packages
  can then be developed beside it (`bits init -c <group> <PACKAGE>`)."""
  from bits.recipes.repo_provider import resolve_registry_repo

  # The registry is read in a scratch work dir: the work dir belongs inside the
  # checkout (cd <group>; bits build), not in $CWD.
  with tempfile.TemporaryDirectory(prefix="bits-init-") as scratch:
    lookup = copy.copy(args)
    lookup.referenceSources = join(scratch, "MIRROR")
    reg_spec = resolve_registry_repo(lookup, group, scratch)
  if not reg_spec:
    raise BitsError("init: cannot resolve %s in the provider registry" % group)
  source = reg_spec["source"]
  ver    = reg_spec.get("tag", reg_spec.get("version", ""))
  url    = source if ":" in source else "https://github.com/" + source
  dest = join(getattr(args, "develPrefix", ".") or ".", group)

  if path.exists(dest):
    warning("%s already exists — leaving it as is.", dest)
    return
  if args.dryRun:
    info("Would clone recipe repository %s (branch %s) into %s.\n"
         "--dry-run / -n specified. Doing nothing.", url, ver or "default", dest)
    return

  cmd = ["clone", "--origin", "upstream", url]
  if ver:
    cmd.extend(["-b", ver])
  cmd.append(dest)
  git(cmd)
  banner("Recipe repository '%s' checked out at %s.\n"
         "Build in it with:                  cd %s && bits build <PACKAGE>\n"
         "or develop a package beside it:    bits init -c %s <PACKAGE>",
         group, dest, dest, dest)


def _branch_of(directory):
  """The branch checked out in *directory*: "" for none, or outside a repository."""
  try:
    err, out = Git().exec(("symbolic-ref", "-q", "--short", "HEAD"), directory=directory,
                          check=False)
  except OSError:
    return ""
  return out.strip() if err == 0 else ""


def _clone_at(cmd, ver, dest):
  """Clone with *cmd* into *dest*, at *ver*: a branch or a tag, else a commit id.
  git clone -b takes only the first two, and 20261106 can be a tag or the start
  of an id: the commit is tried when no ref has that name (#179)."""
  try:
    git(cmd + (["-b", ver] if ver else []) + [dest])
    return
  except SCMError:
    if not re.fullmatch("[0-9a-f]{7,64}", ver or ""):
      raise
  git(cmd + [dest])
  try:
    git(("checkout", "-q", "--detach", ver), directory=dest)
  except SCMError:
    shutil.rmtree(dest, ignore_errors=True)   # not a checkout of something else
    raise


def bits_init(args):
  if args.pkgname is None:
    raise ValueError("bits_init: args.pkgname must not be None")

  pkgs = parse_packages_definition(args.pkgname) if args.pkgname else []

  # ── `bits init <group>.bits` ────────────────────────────────────────────────
  # An argument named like a recipe repository (the `.bits` convention) is a
  # request to check out that repository from the provider registry, rather than
  # to develop a package source.
  if is_group_checkout(args.pkgname):
    _checkout_group_repo(args, pkgs[0]["name"])
    return

  # ── No PACKAGE given ────────────────────────────────────────────────────────
  if not pkgs:
    # aliBuild compatibility: `aliBuild init` with no PACKAGE checks out the
    # recipe (alidist) repository for development and exits, like classic
    # aliBuild. Plain `bits init` instead records the supplied options as a
    # `bits use` profile — backward-compatible: callers that supply a PACKAGE are
    # unaffected either way.
    if os.environ.get("BITS_BRANDING", "").strip().lower() == "alibuild":
      _checkout_recipes_only(args)
    else:
      init_config(args)
    return

  # ── Clone mode (existing behaviour) ────────────────────────────────────────
  assert isinstance(args.dist, dict), "args.dist must be a dict"
  assert sorted(args.dist.keys()) == ["repo", "ver"], "args.dist must have keys 'repo' and 'ver'"
  assert isinstance(pkgs, list), "pkgs must be a list"

  if args.dryRun:
    info("This will initialise local checkouts for %s\n"
         "--dry-run / -n specified. Doing nothing.", ",".join(x["name"] for x in pkgs))
    return
  try:
    path.exists(args.develPrefix) or os.mkdir(args.develPrefix)
    path.exists(args.referenceSources) or os.makedirs(args.referenceSources)
  except OSError as e:
    raise BitsError(str(e)) from e

  # Fetch recipes first if necessary
  if path.exists(args.configDir):
    warning("using existing recipes from %s", args.configDir)
  else:
    # Said aloud outside aliBuild: a mistyped -c otherwise gets alidist (#179).
    if os.environ.get("BITS_BRANDING", "").strip().lower() != "alibuild":
      warning("no recipes at %s: cloning %s there. For another repository, check it "
              "out first (bits init <group>.bits) and name it with -c.",
              args.configDir, args.dist["repo"])
    cmd = ["clone", "--origin", "upstream",
           args.dist["repo"] if ":" in args.dist["repo"] else "https://github.com/" + args.dist["repo"]]
    if args.dist["ver"]:
      cmd.extend(["-b", args.dist["ver"]])
    cmd.append(args.configDir)
    git(cmd)

  # Use standard functions supporting overrides and taps. Ignore all disables
  # and system packages as they are irrelevant in this context
  specs = {}
  # The defaults as bits build reads them: the release is the recipes' branch
  # unless set, and it names the branch of the providers (#179).
  from bits.build.run import providers_and_defaults, resolve_defaults_variables
  branch = _branch_of(args.configDir)

  def defaults_reader():
    meta, body = read_defaults(args.configDir, args.defaults,
                               lambda msg: error("%s", msg), args.architecture)
    resolve_defaults_variables(meta, args, branch)
    return meta, body
  (err, overrides, taps, _defaults_meta) = parse_defaults([], defaults_reader, debug,
                                                         args.architecture, args.configDir)

  # Native (provider) mode: the providers as bits build clones them, at the
  # branches the defaults' overrides name, so that a package of a required
  # repository (Python of lcg.bits, for stacks.bits) is found at the release's
  # version. Discovery is seeded with the group's own registry `requires`, which
  # are not dependencies of the package. Best-effort: a registry hiccup must not
  # block a checkout, and aliBuild's legacy path (no registry) is unaffected.
  if getattr(args, "bits_providers", None):
    try:
      from bits.recipes.repo_provider import resolve_registry_repo
      _wd = getattr(args, "workDir", "sw")
      _group = os.path.basename(os.path.normpath(args.configDir))
      _reg = (resolve_registry_repo(args, _group, _wd, quiet=True)
              if _group.endswith(".bits") else None)
      args._bootstrap_provider_requires = list((_reg or {}).get("requires", []))
      args.disable = []
      overrides, taps, _defaults_meta, _, _ = providers_and_defaults(
        args, [p["name"] for p in pkgs], _wd, defaults_reader, [], overrides, taps,
        _defaults_meta, parse=parse_defaults)
    except Exception as _e:  # pylint: disable=broad-except
      debug("init: provider loading skipped (%r)", _e)

  (_,_,_,valid_defaults) = get_package_list(packages=[ p["name"] for p in pkgs ],
                                         specs=specs,
                                         config_dir=args.configDir,
                                         prefer_system=False,
                                         no_system="*",
                                         architecture="",
                                         disable=[],
                                         defaults=args.defaults,
                                         perform_prefer_check=lambda pkg, cmd: getstatusoutput(
                                             ["bash", "-c", cmd], env=credential_free_env()),
                                         perform_requirement_check=lambda *x, **y: (0, ""),
                                         perform_validate_defaults=lambda spec : validate_defaults(spec, args.defaults),
                                         overrides=overrides,
                                         taps=taps,
                                         log=debug,
                                         defaults_meta=_defaults_meta)
  _bad_defaults, _missing_flavor = incompatible_flavor_defaults(valid_defaults, args.defaults, _defaults_meta)
  die_on_error(bool(_bad_defaults) or _missing_flavor,
             "Specified default `%s' is not compatible with the packages you want to build.\n" % "::".join(args.defaults) +
             "Valid defaults:\n\n- " +
             valid_defaults_text(valid_defaults))

  for p in pkgs:
    spec = specs.get(p["name"])
    spec["is_devel_pkg"] = False
    spec["scm"] = Git()
    die_on_error(spec is None, "cannot find recipe for package %s" % p["name"])
    dest = join(args.develPrefix, spec["package"])
    write_repo = spec.get("write_repo", spec.get("source"))
    die_on_error(not write_repo, "package %s has no source field and cannot be developed" % spec["package"])
    if path.exists(dest):
      warning("not cloning %s since it already exists", spec["package"])
      continue
    if not p["ver"]:
      # The recipe's tag as bits build reads it: "v%(version)s" is v3.13.1 (#179).
      apply_version_from(spec, _defaults_meta.get("variables"))
      spec.setdefault("tag", spec["version"])
      p["ver"] = resolve_tag(spec, _defaults_meta.get("variables"))
    debug("cloning %s%s for development", spec["package"], " version "+p["ver"] if p["ver"] else "")

    update_reference_repo_spec(args.referenceSources, spec["package"], spec, True, False)

    cmd = ["clone", "--origin", "upstream", spec["source"],
           "--reference", join(args.referenceSources, spec["package"].lower())]
    _clone_at(cmd, p["ver"], dest)
    git(("remote", "set-url", "--push", "upstream", write_repo), directory=dest)

    # Make it point relatively to the mirrors for relocation: as per Git specifics, the path has to
    # be relative to the repository's `.git` directory. Don't do it if no common path is found
    repo_objects = os.path.join(os.path.realpath(dest), ".git", "objects")
    ref_objects = os.path.join(os.path.realpath(args.referenceSources),
                              spec["package"].lower(), "objects")
    repo_alt_conf = os.path.join(repo_objects, "info", "alternates")
    if len(os.path.commonprefix([repo_objects, ref_objects])) > 1:
      with open(repo_alt_conf, "w") as fil:
        fil.write(os.path.relpath(ref_objects, repo_objects) + "\n")

  banner("Development directory %s created%s", args.develPrefix,
         " for "+", ".join(x["name"].lower() for x in pkgs) if pkgs else "")


# This is syntactic sugar for the --dist option (which should really be called
# --dist-tag). It can be either:
# - A tag name
# - A repository spec in the for org/repo@tag
def bits_string(s):
  repo, have_repo_spec, ver = s.partition("@")
  if not have_repo_spec:
    repo, ver = "alisw/alidist", s   # bare BRANCH ("" = the repo's default branch)
  return {"repo": repo, "ver": ver}


def add_init_arguments(subparsers, ctx):
  """`bits init` — initialise development packages."""
  init_parser = subparsers.add_parser("init", help="initialise local packages",
                                      description="Initialise development packages.")

  # Options for the init subcommand
  add_dry_run_help(init_parser, "Show what would be cloned or written, without doing it.")
  init_parser.add_argument("pkgname", nargs="?", default="", metavar="PACKAGE",
                           help="Package to clone locally. One of the packages in CONFIGDIR.")
  ctx.architecture(init_parser,
                   help=("Parse defaults using the specified architecture. Default is "
                         "the current system architecture, which is '%(default)s'."))

  ctx.defaults(init_parser,
               help="Use defaults from CONFIGDIR/defaults-%(metavar)s.sh.")
  init_parser.add_argument(
      "--flavour", "--flavor", "--set", dest="flavours", action="append",
      default=[], metavar="NAME[=VALUE]",
      help="Same as `bits build --set`: pass the build's values (e.g. release=LCG_110) "
           "for the recipes and the tag that build takes.")
  init_parser.add_argument("-z", "--devel-prefix", dest="develPrefix", default=".",
                           help=("Directory under which to clone the repository of build recipes. "
                                 "See also: -c/--config-dir. Default '%(default)s'."))

  init_parser.add_argument("--dist", metavar="[USER/REPO@]BRANCH", dest="dist", default="",
                           type=bits_string,
                           help=("Download the given repository containing build recipes into "
                                 "CONFIGDIR. Syntax: [user/repo@]branch or [url@]branch. The "
                                 "default repo is 'alisw/alidist'; the default branch is the "
                                 "repository's main branch."))

  init_dirs = init_parser.add_argument_group(title="Customise bits directories")
  ctx.chdir(init_dirs,
            help=("Change to the specified directory before doing anything. "
                  "Alternatively, set BITS_CHDIR. Default '%(default)s'."))
  ctx.work_dir(init_dirs,
               help=("The toplevel directory under which builds should be done and "
                     "build results should be installed. Default '%(default)s'."))
  ctx.config_dir(init_dirs, default="%(prefix)salidist",
                 help=("The directory where build recipes will be placed. '%%(prefix)s' will "
                       "be replaced with 'DEVELPREFIX/'. Default '%(default)s'."))
  init_dirs.add_argument("--reference-sources", dest="referenceSources", metavar="MIRRORDIR",
                         default="%(workDir)s/MIRROR",
                         help=("The directory where reference git repositories will be cloned. "
                               "'%%(workDir)s' will be substituted by WORKDIR. Default '%(default)s'."))

  # Options recorded as a `bits use` profile (config mode: no PACKAGE given)
  init_cfg = init_parser.add_argument_group(
      title="Persistent configuration (bits use)",
      description="With no PACKAGE, 'bits init' records the supplied options as a "
                  "'bits use' profile (./.bitsuse or a ~/.bits/use record) so you do not "
                  "repeat them on every build, then exits. --architecture and --defaults go to "
                  "[common], the rest to [build]. community/providers are not saved — set "
                  "$BITS_COMMUNITY (or 'bits --community') / $BITS_PROVIDERS for those.")
  init_cfg.add_argument("--providers", dest="providers", default=None, metavar="URL",
                        help="URL of the bits-providers repository. Has no build-time flag; "
                             "set the BITS_PROVIDERS environment variable instead.")
  init_cfg.add_argument("--remote-store", dest="initRemoteStore", default=None, metavar="URL",
                        help="Binary store to fetch pre-built tarballs from (saved as "
                             "'--remote-store' in the [build] profile).")
  init_cfg.add_argument("--write-store", dest="initWriteStore", default=None, metavar="URL",
                        help="Binary store to upload newly-built tarballs to (saved as "
                             "'--write-store' in the [build] profile).")
  init_cfg.add_argument("--community", "--organisation", dest="organisation", default=None,
                        metavar="NAME",
                        help="Community selecting the registry/provider 'home' repo. Not "
                             "saved; set the BITS_COMMUNITY environment variable or give "
                             "'bits --community NAME' before the sub-command (the aliBuild "
                             "wrapper sets it).")

  # version takes no options; the architecture is auto-detected for display.
  return init_parser
