# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Templated CVMFS layout resolved from the defaults profile.

Lets a single place (``defaults-release.sh``) declare where a build's packages
and modulefiles live on CVMFS, so the build / publish / reuse paths stop being
spelled out as scattered CLI flags. Three optional fields, each a template that
may reference ``%(architecture)s`` (the effective, combined arch string, e.g.
``ubuntu2510_x86-64-gcc15-dbg``):

    cvmfs_dir:    /cvmfs/sft.cern.ch/lcg/releases   # CVMFS root
    install_dir:  %(architecture)s/Packages         # relative to cvmfs_dir
    module_dir:   %(architecture)s/modules          # relative to cvmfs_dir
    shared_dir:   noarch                            # relative to cvmfs_dir (noarch)
    views_dir:    Views                             # relative to cvmfs_dir

Each has a sensible default when omitted (``%(architecture)s`` for packages,
``%(architecture)s/modules`` for modulefiles, ``noarch`` for architecture-
independent packages, ``Views`` for merged release views), so a profile can set
just ``cvmfs_dir`` and get the rest. The four are independent CVMFS directory
trees and are published separately. ``shared_dir`` is deliberately NOT arch-
scoped: noarch packages live in one place regardless of build architecture.

``install_path`` / ``module_path`` / ``shared_path`` / ``views_path`` are the resolved absolutes
(``cvmfs_dir`` joined with the relative dir). ``cvmfs_dir`` is the natural
``--remote-store cvmfs://`` root for reusing already-deployed components.
"""

import os
import re
from datetime import datetime, timezone
import yaml

_VAR_RE = re.compile(r"%\((\w+)\)s")


def _render(template, subst):
  """Substitute %(NAME)s for known names; leave unknown placeholders intact."""
  if not template:
    return template
  return _VAR_RE.sub(lambda m: str(subst.get(m.group(1), m.group(0))), template)


def reuse_from_option(given, environ=os.environ):
  """The ``--reuse-from`` value to use and whether it is the env default.

  ``$BITS_REUSE_FROM`` is the default (the bits.bits entry point on CVMFS sets
  it for a community). Any value given, from the command line or a ``bits use``
  profile, wins over it, an empty one turning reuse off. Returns
  ``(value, from_env)``.
  """
  if given is not None:
    return given, False
  value = environ.get("BITS_REUSE_FROM") or None
  return value, value is not None


def split_reuse_policy(reuse_from):
  """Split an optional trailing ``::<policy>`` off a ``--reuse-from`` value.

  Sugar so ``--reuse-from cvmfs::relaxed`` (or ``<path>::relaxed``) can set the
  reuse policy alongside the source. Returns ``(source, policy)`` where policy
  is ``"strict"``/``"relaxed"`` or ``None`` when no valid suffix is present.
  Absolute paths never contain ``::``, so splitting on the last ``::`` is
  unambiguous. Pure; the caller reconciles it with an explicit --reuse-policy.
  """
  if not reuse_from:
    return reuse_from, None
  head, sep, tail = reuse_from.rpartition("::")
  if sep and tail.strip().lower() in ("strict", "relaxed"):
    return head, tail.strip().lower()
  return reuse_from, None


def resolve_reuse_from(reuse_from, layout):
  """Resolve ``--reuse-from`` to an absolute modules-tree path, or None.

  ``None``/``""`` → None (no module reuse). The literal ``"cvmfs"`` →
  ``layout["module_path"]`` (raises ValueError if there is no layout /
  module_path). Any other value must be an absolute path (raises otherwise).
  Pure and side-effect free so the caller decides how to report the error.
  """
  if not reuse_from:
    return None
  if reuse_from == "cvmfs":
    module_path = layout.get("module_path") if layout else None
    if not module_path:
      raise ValueError(
          "--reuse-from cvmfs needs the modules location in the defaults: "
          "either the layout (module_dir/cvmfs_dir, top-level fields of a "
          "defaults file) or system: cvmfs_modules_template; none is configured.")
    return module_path
  if not os.path.isabs(reuse_from):
    raise ValueError(
        "--reuse-from must be an absolute path or the literal 'cvmfs' "
        "(got %r)." % reuse_from)
  return reuse_from


def reuse_module_path_from_templates(defaults_meta, architecture, injected_prefix=None,
                                     release="", arch=None):
  """Derive the modulefiles BASE dir from the group's ``cvmfs_modules_template``.

  Lets ``--reuse-from cvmfs`` work off the single publish template a group
  already declares (which also drives publishing), instead of duplicating it as
  ``cvmfs_dir`` + ``module_dir``. Expands ``{prefix}`` and ``{platform}`` and
  strips the trailing per-package leaf (``…/{pkg}``), yielding the base under
  which per-package modulefiles live. ``architecture`` MUST be the DEPLOYED arch
  (the raw ``-a`` value / ``abi_tag``), not the build-qualified family, so the
  path matches where the packages actually live. ``release`` is the PATH form
  of the release (``path_release``), baked like the publish path so a
  ``{release}`` template resolves; "" collapses the segment. ``arch`` fills
  ``{arch}`` (the build-qualified arch). Returns None when no
  modules template (or no prefix) is configured. Pure.
  """
  templates = resolve_cvmfs_templates(defaults_meta, injected_prefix)
  if not templates or not templates.get("modules"):
    return None

  # Drop the trailing "/{token}" run (the per-package leaf, e.g. /{pkg} or
  # /{pkg}/{tag}) to get the fixed base the modulefiles live under.
  base = re.sub(r"(?:/\{[^}]*\})+$", "", bake_release(templates["modules"], release))

  # {arch} is the build-qualified arch (e.g. x86_64-el9-gcc14-opt).
  return (base.replace("{prefix}", templates["prefix"])
              .replace("{platform}", architecture)
              .replace("{arch}", arch or architecture))


def resolve_cvmfs_layout(defaults_meta, architecture):
  """Return the resolved CVMFS layout dict, or None when not configured.

  Keys: cvmfs_dir, install_dir, module_dir, shared_dir, views_dir,
  install_path, module_path, shared_path, views_path. Returns None when none of
  cvmfs_dir / install_dir / module_dir / shared_dir / views_dir is set, so
  builds that don't opt in are unaffected.
  """
  if not defaults_meta:
    return None
  cvmfs_dir = defaults_meta.get("cvmfs_dir")
  install_dir = defaults_meta.get("install_dir")
  module_dir = defaults_meta.get("module_dir")
  shared_dir = defaults_meta.get("shared_dir")
  views_dir = defaults_meta.get("views_dir")
  if not (cvmfs_dir or install_dir or module_dir or shared_dir or views_dir):
    return None

  subst = {"architecture": architecture}
  cvmfs_dir = _render(cvmfs_dir or "", subst)

  # Sensible defaults for each independent tree when only cvmfs_dir (or a
  # subset) was given. Packages/modules are arch-scoped; shared (noarch)
  # packages and views are NOT — they live in one place regardless of the
  # build architecture.
  install_dir = _render(install_dir or "%(architecture)s", subst)
  module_dir = _render(module_dir or "%(architecture)s/modules", subst)
  shared_dir = _render(shared_dir or "noarch", subst)
  views_dir = _render(views_dir or "Views", subst)

  def _abs(rel):
    return os.path.join(cvmfs_dir, rel) if cvmfs_dir else rel

  return {
      "cvmfs_dir": cvmfs_dir,
      "install_dir": install_dir,
      "module_dir": module_dir,
      "shared_dir": shared_dir,
      "views_dir": views_dir,
      "install_path": _abs(install_dir),
      "module_path": _abs(module_dir),
      "shared_path": _abs(shared_dir),
      "views_path": _abs(views_dir),
  }


# CVMFS *publish* path templates. Distinct from resolve_cvmfs_layout above:
# that resolves the build/reuse trees (arch-scoped dirs under a cvmfs_dir);
# this resolves the publish-target templates (per-package paths the publish
# pipeline expands and the pre-build reserve checks). A group declares them in
# defaults-release.sh under system:, and only `prefix` is required — the four
# templates fall back to a conventional layout. Recorded verbatim in each
# package's .meta.json (cvmfs_templates); `bits cvmfs-path` resolves the same
# templates pre-build so the reserve and the publish cannot diverge.
# Trunk names: a release equal to one of these means "no dedicated release" — it
# selects the lcg.bits trunk branch and collapses out of the install path (so the
# default/main line keeps the pre-release layout).
_TRUNK_RELEASES = ("main", "master", "head")


def _declared_release(defaults_meta):
  """The release explicitly declared in the defaults, or "" if none.

  Looked up as the ``release`` variable first (the value ``%(release)s`` feeds
  to the lcg.bits branch override), then a ``release:`` field under ``system:``
  or bare top-level. dev3/dev4 set this; the base sets ``release: main``.
  """
  variables = (defaults_meta or {}).get("variables", {}) or {}
  val = variables.get("release")
  if not val:
    system = (defaults_meta or {}).get("system", {}) or {}
    val = system.get("release") or (defaults_meta or {}).get("release")
  return str(val).strip() if val else ""


def resolve_release(defaults_meta, branch=None):
  """Resolve the release LABEL — the SINGLE value that names both the lcg.bits
  recipe branch (via ``overrides: lcg.bits: tag: "%(release)s"``) and the CVMFS
  {release} path slot. Tagging stacks.bits pins it, so the tag pins the recipe
  pool and the publish location together.

  Precedence — highest first:
    1. an explicitly declared, non-trunk ``release`` (dev3/dev4/LCG_NNN): the
       deliberate choice of a dedicated release.
    2. the working-directory branch name, when it is not a trunk name: a build
       on a recipe branch tracks the matching lcg.bits branch and publishes
       under that branch's namespace. A trailing ``-patches`` is stripped, so a
       ``LCG_107-patches`` branch resolves to the ``LCG_107`` release (the
       aliBuild/LCG "stream"); a plain branch name is used verbatim.
    3. ``"main"`` — the default. Reproduces the old behaviour: the lcg.bits
       ``main`` branch, and (because ``main`` collapses out of the path, see
       ``path_release``) no ``/{release}/`` segment.

  A declared ``main``/``master``/``HEAD`` is a trunk sentinel (means "no
  dedicated release"), so it does NOT block branch derivation. ``branch`` is the
  raw branch name (as read from ``git symbolic-ref``); pass the basename, NOT the
  already-emptied ``branch_stream`` (which is blank for non-``-patches`` branches
  and would suppress derivation for a plain branch).
  """
  declared = _declared_release(defaults_meta)
  if declared and declared.lower() not in _TRUNK_RELEASES:
    return declared
  b = re.sub(r"-patches$", "", (branch or "").strip())
  if b and b.lower() not in _TRUNK_RELEASES:
    return b
  return "main"


def path_release(release):
  """The {release} value for the install PATH. The resolved release drives the
  path, except a trunk value (main/master/head) collapses to "" so the path has
  no release level — preserving the pre-release layout for the default/main line
  while branch- and explicitly-named releases get their own ``/{release}/``.
  """
  r = (release or "").strip()
  return "" if r.lower() in _TRUNK_RELEASES else r


def bake_release(template, release):
  """Substitute {release} in a path template. When ``release`` is empty, remove
  the whole ``{release}/`` segment so the path collapses cleanly (``…/releases/
  {pkg}/…``) instead of leaving a stray double slash — this is what makes the
  default/main layout byte-identical between the build's baked template and the
  pre-build reserve.
  """
  if not template:
    return template
  if release:
    return template.replace("{release}", release)
  return (template.replace("{release}/", "")
                  .replace("/{release}", "")
                  .replace("{release}", ""))


# Locale-independent weekday table so the {day} nightly slot is always "Fri",
# never a localised "ven". Layout-only: {day} is never hashed, never in the store
# path, never in the (effective_architecture, hash) manifest key.
_WEEKDAY_ABBR = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def resolve_day(defaults_meta, override=None, now=None):
  """The {day} value for the nightly path slot.

  Precedence: an explicit *override* (CLI --day / system: day / top-level day)
  wins verbatim, INCLUDING an explicit "" which collapses the {day}/ segment.
  With no override bits auto-fills the 3-letter English weekday (fixed table,
  UTC) so a nightly template gets Mon..Sun without the caller supplying it.
  *now* is injectable for tests and to freeze the value across a run.

  Note: bits computes the weekday from the current UTC time, so a long build
  that crosses midnight between the pre-build reserve (`bits cvmfs-path`) and
  publish could resolve different days. CI should pass --day explicitly to pin
  it; auto is the convenience default for single-shot local builds.
  """
  if override is not None:
    return str(override).strip()
  sysd = (defaults_meta or {}).get("system", {}) or {}
  if "day" in sysd:
    return str(sysd.get("day") or "").strip()
  if "day" in (defaults_meta or {}):
    return str((defaults_meta or {}).get("day") or "").strip()
  dt = now or datetime.now(timezone.utc)
  return _WEEKDAY_ABBR[dt.weekday()]


def bake_day(template, day):
  """Substitute {day} in a path template, mirroring bake_release: a value is
  substituted; an empty value strips the whole {day}/ (or /{day}) segment so a
  non-nightly path collapses cleanly. Templates without {day} are unaffected."""
  if not template:
    return template
  if day:
    return template.replace("{day}", day)
  return (template.replace("{day}/", "")
                  .replace("/{day}", "")
                  .replace("{day}", ""))


_SLOT = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SEGMENT_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")


def bake_variables(template, variables):
  """Fill {name} for each defaults variable a template uses (e.g. {root_release}),
  like {release}. A value must be one path segment; an empty one drops its slot,
  which must then be a whole segment. Raises ValueError, also for a {name} that is
  neither a defaults variable nor a token bits fills itself."""
  from bits.cvmfs.publish import _TOKENS   # the per-package tokens
  if not template:
    return template
  variables = variables or {}
  for name in sorted(set(_SLOT.findall(template)) - set(_TOKENS) - {"prefix", "release", "day"}):
    if name not in variables:
      raise ValueError("{%s} is neither a defaults variable nor a template token" % name)
    value = "" if variables[name] is None else str(variables[name]).strip()
    if value and not _SEGMENT_VALUE.fullmatch(value):
      raise ValueError("variable %s=%r is not a single path segment" % (name, value))
    slot = "{%s}" % name
    if value:
      template = template.replace(slot, value)
    elif re.search(r"[^/]%s|%s[^/]" % (re.escape(slot), re.escape(slot)), template):
      raise ValueError("variable %s is empty but {%s} is part of a segment" % (name, name))
    else:
      template = template.replace(slot + "/", "").replace("/" + slot, "").replace(slot, "")
  return template


def swap_repository(path, repository):
  """Replace the leading /cvmfs/<repo> of an absolute path with
  /cvmfs/<repository>. Template-relative values ({prefix}/...) and an empty
  repository are returned unchanged."""
  if not (path and repository):
    return path
  repository = str(repository).strip("/")
  if repository.startswith("cvmfs/"):
    repository = repository[len("cvmfs/"):]
  from bits.log import die_on_error
  die_on_error(not repository or "/" in repository,
             "cvmfs_repository must be a repository name such as "
             "test.cvmfs.io, got %r" % repository)
  return re.sub(r"^/cvmfs/[^/]+(?=/|$)", "/cvmfs/" + repository, path)


# cvmfs.yaml: a recipe repository's CVMFS layout in a file of its own, the same
# keys as under system: in its defaults. read_defaults merges it as part of the
# first profile taken from that repository, beneath that profile's own keys: so
# a later profile still changes a key (a nightly's releases and views), and a
# group overlay's file wins over the base repository's (atlas over stacks) and
# over its defaults; a file never overrides one of a repository earlier on the
# search path.
LAYOUT_FILE = "cvmfs.yaml"
LAYOUT_KEYS = ("prefix", "cvmfs_user_prefix", "cvmfs_packages_template",
               "cvmfs_releases_template", "cvmfs_modules_template",
               "cvmfs_shared_path_template", "cvmfs_views_template",
               "cvmfs_view_exclude")


def read_layout_file(directory):
  """The layout in <directory>/cvmfs.yaml as a dict: {} without the file.
  Raises ValueError on a file that is not a mapping of known keys."""
  path = os.path.join(directory or ".", LAYOUT_FILE)
  if not os.path.isfile(path):
    return {}
  with open(path) as fh:
    try:
      data = yaml.safe_load(fh)
    except yaml.YAMLError as exc:
      raise ValueError("%s: %s" % (path, exc))
  if data is None:
    return {}
  if not isinstance(data, dict):
    raise ValueError("%s: expected `key: value` lines" % path)
  unknown = sorted(str(k) for k in data if k not in LAYOUT_KEYS)
  if unknown:
    raise ValueError("%s: unknown key(s) %s; known: %s"
                     % (path, ", ".join(unknown), ", ".join(LAYOUT_KEYS)))
  for key, value in data.items():
    ok = (isinstance(value, list) and all(isinstance(v, str) for v in value)
          if key == "cvmfs_view_exclude" else isinstance(value, str))
    if not ok:
      raise ValueError("%s: %s must be a %s" % (
          path, key, "list of strings" if key == "cvmfs_view_exclude" else "string"))
  return data


def resolve_cvmfs_templates(defaults_meta, injected_prefix=None):
  """Resolve the group's CVMFS publish-path templates from the defaults.

  Returns a dict {prefix, user_prefix, path, modules, shared} — templates with
  {prefix} left intact (resolved at publish time to the admin `prefix` or the
  user `user_prefix`/<login> root), except user_prefix whose own {prefix}
  back-reference is resolved to the base prefix. Returns None when no CVMFS root
  is available at all.

  The root prefix is an AUTHORIZATION boundary (which namespace a build may write
  to), so `injected_prefix` — supplied by the trusted, change-controlled source
  (bits-console's per-community ui-config.yaml, threaded in as BITS_CVMFS_PREFIX /
  --prefix) — is AUTHORITATIVE and wins. A recipe-declared `system.prefix` is only
  honoured as a fallback for local dev builds with no injected prefix; it can NOT
  override the injected one, so a recipe (or a user who can edit/point at one)
  cannot redirect a build into another group's CVMFS tree.

  A declared prefix below the injected one is accepted and used (it is inside
  the authorized tree). ``cvmfs_repository`` (set by the testbed overlay)
  rewrites the /cvmfs/<repo> part of the declared prefix, user prefix and any
  absolute template, so a wrapped group keeps its layout in another repository.

  Only a prefix is required; a group that sets any template but has no prefix at
  all is misconfigured (die_on_error).
  """
  from bits.log import die_on_error
  system = (defaults_meta or {}).get("system", {}) or {}

  def opt(key):
    # system: wins; a bare top-level key is still honoured (never hashed).
    if key in system:
      return system[key]
    return (defaults_meta or {}).get(key, None)

  # The prefix is an AUTHORIZATION boundary. bits-console injects the authoritative
  # value (BITS_CVMFS_PREFIX); a recipe/defaults `prefix` is a declared copy that
  # MUST agree with it. If both are set and differ, refuse (fail-closed) rather than
  # silently publishing into the wrong namespace. With no injection (local dev) the
  # declared prefix is used as-is.
  # cvmfs_repository (e.g. the testbed overlay) swaps only the /cvmfs/<repo>
  # part of every declared path, keeping the group's own layout under it.
  swap = lambda v: swap_repository(v, opt("cvmfs_repository"))
  recipe_prefix = swap(opt("prefix") or opt("cvmfs_prefix"))

  # The declared prefix may equal the injected one or sit below it (a narrower
  # tree is still inside the authorized one); anything else is refused.
  inj = (injected_prefix or "").rstrip("/")
  rec = (recipe_prefix or "").rstrip("/")
  below = bool(inj and rec) and rec.startswith(inj + "/") and \
      ".." not in rec.split("/")
  die_on_error(
      bool(inj and rec) and rec != inj and not below,
      "CVMFS prefix mismatch: the defaults/recipe prefix %r is not the "
      "authoritative bits-console prefix %r (communities/<group>/ui-config.yaml: "
      "cvmfs_prefix) or a path below it. Reconcile the two — a build will not "
      "publish while they differ." % (recipe_prefix, injected_prefix))
  root = recipe_prefix if below else ((injected_prefix or None) or recipe_prefix)

  # cvmfs_releases_template is the current name; cvmfs_path_template is the
  # legacy alias, still accepted.
  rel = swap(opt("cvmfs_releases_template") or opt("cvmfs_path_template"))

  # Optional: the packages' own home. With it, the releases template is only
  # the release view (symlinks), created by `bits cvmfs publish --release-view`.
  pkgs = swap(opt("cvmfs_packages_template"))

  # Optional: the release's merged view (one per release and arch, e.g.
  # {prefix}/views/{release}/{arch}), created together with the release view.
  views = swap(opt("cvmfs_views_template"))
  view_exclude = opt("cvmfs_view_exclude") or []
  mod = swap(opt("cvmfs_modules_template"))
  shr = swap(opt("cvmfs_shared_path_template"))
  usr = swap(opt("cvmfs_user_prefix"))

  die_on_error(bool(rel or pkgs or mod or shr or usr) and not root,
             "a CVMFS prefix is required for publishing (an injected/community "
             "prefix, or a local recipe system.prefix) but none is set")
  if not root:
    return None

  # Built-in default layout; a group overrides any of these under system:.
  # With a packages template and no releases template there is no release
  # view: the releases path is then the packages path.
  rel = rel or pkgs or "{prefix}/{platform}/Packages/{pkg}/{tag}"
  mod = mod or "{prefix}/{platform}/Modules/modulefiles/{pkg}"
  shr = shr or "{prefix}/noarch/{pkg}/{tag}"
  usr = usr or "{prefix}/user"
  usr = usr.replace("{prefix}", root)
  out = {
      "prefix":      root,
      "user_prefix": usr,
      "path":        rel,   # the .path key is fed by cvmfs_releases_template
      "modules":     mod,
      "shared":      shr,
  }
  if pkgs:
    out["packages"] = pkgs
  if pkgs and views:
    out["views"] = views
    if view_exclude:
      out["view_exclude"] = sorted(str(p) for p in view_exclude)

  # system: nightly: packages (each its own slot, e.g. {version}-{release}-{day}) and their path.
  nightly = opt("nightly") or {}
  die_on_error(not isinstance(nightly, dict), "system: nightly: must be a mapping")
  n_pkgs, n_path = nightly.get("packages") or [], swap(nightly.get("path"))
  die_on_error(not isinstance(n_pkgs, list), "system: nightly: packages must be a list")
  die_on_error(bool(n_pkgs) != bool(n_path),
               "system: nightly: needs both packages and path")
  if n_path:
    out["nightly_path"] = n_path
    out["nightly_packages"] = sorted(str(p) for p in n_pkgs)
  if "expire_after" in nightly:
    days = re.fullmatch(r"([1-9][0-9]*)d", str(nightly["expire_after"]))
    die_on_error(not days or int(days.group(1)) > 366 or not n_pkgs,
                 "system: nightly: expire_after is a number of days, 1d to 366d, with packages")
    out["nightly_expire_days"] = int(days.group(1))
  return out


def nightly_expire_days(package, templates):
  """The days the store keeps *package*'s uploads (system: nightly: expire_after),
  None when it keeps them."""
  t = templates or {}
  return t.get("nightly_expire_days") if package in (t.get("nightly_packages") or ()) else None


def set_store_expiry(spec, templates):
  """Mark a nightly package's *spec* for upload with its expiry (store_expire_days)."""
  days = nightly_expire_days(spec["package"], templates)
  if days:
    spec["store_expire_days"] = days


def nightly_slot_gap(template, release, day):
  """The slot token *template* names that has no value ("{release}", "{day}"), or "":
  the path would read master--Mon (or master-dev-), and builds would share a slot."""
  for token, value in (("{release}", release), ("{day}", day)):
    if template and token in template and not value:
      return token
  return ""
