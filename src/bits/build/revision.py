# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Which revision a package gets: the tarball links and store records of the
revisions already built, and the choice between reusing one and taking the next."""

import os
import re
from os import makedirs, readlink
from os.path import dirname, join

from bits.arch import effective_arch
from bits.build.trusted_reuse import trusted_reuse_records
from bits.log import debug, die_on_error, warning
from bits.store.rev_index import REVISION_TOKEN_PATTERN
from bits.utilities import (
    _pkg_install_path, call_ignoring_oserrors, resolve_links_path, resolve_store_path, symlink,
    tarball_name, ver_rev)
from bits.store import rev_index


def _cached_store_listing(sync_helper, arch, pkg_hash):
  """The store listing for (arch, hash), from the plan's if it listed that key.

  The plan lists the keys this counter will need 16 at a time; asking again here
  costs a connection each, ~110 ms per reused package. Only listings made live
  in this run are published, and never when a write store makes our own uploads
  change what the store holds.
  """
  cache = getattr(sync_helper, "_planListings", None)
  if cache is None:
    return sync_helper.list_store_tarballs(arch, pkg_hash)
  key = (arch, pkg_hash)
  if key not in cache:
    cache[key] = sync_helper.list_store_tarballs(arch, pkg_hash)
  return cache[key]


def _store_revision_records(spec, spec_arch, work_dir, sync_helper):
  """``[(revision, hash), …]`` read from the NAMES of our own content objects.

  This is the authoritative ``hash -> revision`` direction, and the only source
  that can answer "what revision does the store already use for *my* hash?".

  Both other sources answer the opposite question. The rev-index markers are
  keyed ``revision -> hash`` and are write-once, so once revision 1 is claimed by
  hash A, a later build of hash B at revision 1 cannot record itself; the manifest
  likewise only lists revisions that were certified. When a hash is missing from
  both, the counter sees its revision as "busy", assigns N+1, and then
  ``fetch_tarball`` — which matches purely by hash — happily unpacks the tarball
  named ``-N`` into the ``-(N+1)`` install root. Every reused package then fails.

  Reading the name back makes the counter self-correcting, and keeps a wiped or
  diverged rev-index from ever desynchronising the install directory from the
  tarball it contains.

  A hash dir *should* hold exactly one object, but the upload HEAD-skip is keyed
  on the full key (hash AND file name, see ``upload_symlinks_and_tarball``), so a
  hash that was once uploaded under two revision labels keeps both. We therefore
  pick the LOWEST numeric revision — the label that landed first — which is stable
  across builders and matches what an earlier build would already have installed.

  Hashes are probed in ``remote_hashes`` preference order and we stop at the first
  that yields a record: that hash is the one ``better_tarball`` would pick anyway.
  Local files (already prefetched) are consulted before the network.

  Returns at most one ``(revision, hash)`` pair, so the fold cannot tie against
  itself.
  """

  def _revs(names):
    # Skip revision-less objects (force_revision="" -> ""), and localN objects:
    # _fold_revision_records only ever matches against remote_hashes, and local
    # revisions are never published, so a localN record here could only mislabel
    # a remote tarball. Mirrors the version-link scan's own local/remote split.
    return sorted(int(rev) for rev in
                  (rev_index.revision_from_tarball(n, spec["package"],
                                                   spec["version"], spec_arch)
                   for n in names or ())
                  if rev and not rev.startswith("local"))

  for pkg_hash in spec["remote_hashes"]:
    try:
      local = os.listdir(os.path.join(work_dir,
                                      resolve_store_path(spec_arch, pkg_hash)))
    except OSError:
      local = []

    # The local hash dir may exist but be EMPTY: _prefetch_package makes it before
    # downloading. Never let that suppress the remote lookup — an empty local
    # listing is "unknown", not "absent".
    revs = _revs(local)
    if not revs:
      revs = _revs(_cached_store_listing(sync_helper, spec_arch, pkg_hash))
    if revs:
      if len(revs) > 1:
        warning("Store holds %s revisions %s for %s %s under one hash (%s); "
                "using the lowest.", len(revs), ", ".join(map(str, revs)),
                spec["package"], spec["version"], pkg_hash)

      # preference order: the first hash that exists is the one better_tarball
      # would pick anyway, so stop here.
      return [(str(revs[0]), pkg_hash)]
  return []


def _select_cached_tarball(tarballs, spec, spec_arch):
  """Pick the tarball to unpack, or "" to force a rebuild.

  ``fetch_tarball`` matches purely by HASH, and its name regex makes the revision
  group optional, so it happily hands back an object named ``-1`` when the counter
  assigned revision 2. build_template.sh then extracts the archive and moves
  ``TMP/<hash>/<pkg>/<version>-<revision>`` into INSTALLROOT — a path that does not
  exist in the ``-1`` tree — and the reused package fails with no useful error.

  So require the name to agree with ``spec["revision"]``. A revision-less object
  (``force_revision=""``) is still accepted, since it has no revision to disagree
  with. Anything else is discarded: rebuilding is always safe, unpacking the wrong
  revision never is.
  """
  if not tarballs:
    return ""
  want = "{pkg}-{ver}-{rev}.{arch}.tar.gz".format(
    pkg=spec["package"], ver=spec["version"], rev=spec["revision"], arch=spec_arch)
  revless = "{pkg}-{ver}.{arch}.tar.gz".format(
    pkg=spec["package"], ver=spec["version"], arch=spec_arch)
  for name in (want, revless):
    for tarball in tarballs:
      if os.path.basename(tarball) == name:
        return tarball
  warning("Ignoring cached tarball(s) %s for %s: none matches the assigned "
          "revision %s. Rebuilding instead of unpacking a mismatched tree.",
          ", ".join(sorted(os.path.basename(t) for t in tarballs)),
          spec["package"], spec["revision"])
  return ""


def _revision_index_records(spec, spec_arch, args, work_dir, sync_helper):
  """``[(revision, hash), …]`` candidates for (pkg, version, arch).

  Union of the store's own content-object names (authoritative for OUR hash), the
  certified common-manifest records, and the S3 rev-index markers (supplement, for
  uncertified rebuilds). A LIST of pairs, because one revision can legitimately
  carry several hashes (rebuilt after a recipe change). Best-effort: an empty list
  just means the counter relies on whatever local version links are present.

  For any hash the store has an object for, the object's NAME is definitive, so we
  drop every manifest/marker pair that mentions that same hash. Ordering alone
  would NOT achieve this: ``better_tarball`` tie-breaks on the position of the hash
  in ``remote_hashes``, and for two records with the SAME hash the tie resolves in
  favour of whichever is folded LAST. Filtering removes the tie entirely, so a
  stale ``(revision, our-hash)`` pairing can never out-rank the real object name.
  Pairs for other hashes are kept: they still reserve their revision numbers.
  """
  manifest_recs = rev_index.manifest_records(
    trusted_reuse_records(args, work_dir),
    spec["package"], spec["version"], spec_arch)
  markers = sync_helper.read_rev_markers(spec["package"], spec["version"], spec_arch)

  store_recs = _store_revision_records(spec, spec_arch, work_dir, sync_helper)
  covered = {h for _, h in store_recs}
  if covered:
    manifest_recs = [(r, h) for r, h in manifest_recs if h not in covered]
    markers = {r: h for r, h in markers.items() if h not in covered}
  return rev_index.merge_records(store_recs + manifest_recs, markers)


def reserve_revision(spec, arch, sync_helper, busy, attempts=20):
  """The revision just picked, or the next free one: its store marker is written now,
  before the build, so a build of another hash running meanwhile takes another number.
  A store that cannot be asked keeps the number (the upload records it, as before)."""
  first = rev = int(spec["revision"])
  mine = spec["remote_revision_hash"]
  for _ in range(attempts):
    try:
      holder = sync_helper.claim_rev_marker(spec["package"], spec["version"], str(rev), arch, mine)
    except Exception as exc:          # pylint: disable=broad-except
      warning("%s: could not reserve revision %d in the store (%s)", spec["package"], rev, exc)
      return str(rev)
    if holder is None or holder == mine:
      return str(rev)
    debug("%s: revision %d was taken by %s meanwhile", spec["package"], rev, holder)
    busy.add(rev)
    rev = min(set(range(1, max(busy) + 2)) - busy)
  warning("%s: no free revision to reserve after %d tries; using %d", spec["package"], attempts, first)
  return str(first)


def _fold_revision_records(records, spec, candidate, busy_revisions, revision_prefix):
  """Fold rev-index ``{revision: hash}`` records into the revision counter state.

  Mirrors the version-link scan: a record whose hash matches this
  build becomes a reuse candidate (via :func:`better_tarball`); any other reserves
  its revision number in *busy_revisions*. Records are remote-only — local
  revisions are never published, so they never appear here. Returns the updated
  ``(candidate, busy_revisions)``.

  Invoked when the scan found no candidate or only a local revision. Matching
  remote records take precedence over a local candidate.

  *records* is a list of ``(revision, hash)`` PAIRS, not a map: one revision may
  carry several hashes (rebuilt after a recipe change), and collapsing them would
  hide the very hash we are about to reuse — the counter would then mark that
  revision busy, assign a fresh one, and still unpack the old revision's tarball.
  A revision that matches on ANY of its hashes is reused; `busy` only collects
  revisions none of whose hashes we can use (and is ignored anyway once a
  candidate exists, since we then reuse instead of assigning).
  """
  for rev, rev_hash in (records or ()):
    if rev_hash in spec["remote_hashes"]:
      candidate = better_tarball(spec, candidate, (rev, rev_hash, None))
    elif rev.startswith(revision_prefix) and rev[len(revision_prefix):].isdigit():
      busy_revisions.add(int(rev[len(revision_prefix):]))
  return candidate, busy_revisions


def tarball_link_regex(spec, arch):
  """Names of a package's version links under TARS/<arch>/<pkg>/. The revision
  group is optional (force_revision="" links have none) and takes every label
  form: numeric, localN and hash (REVISION_TOKEN_PATTERN)."""
  return re.compile(
    r"{package}-{version}(?:-{revision})?\.{arch}\.tar\.gz".format(
      package=re.escape(spec["package"]), version=re.escape(spec["version"]),
      revision=REVISION_TOKEN_PATTERN, arch=re.escape(arch)))


def tarball_target_regex(spec, arch):
  """Pattern for a version link's store target; groups (hash, revision)."""
  return (
    r"\.\./\.\./{arch}/store/[0-9a-f]{{2}}/([0-9a-f]+)/"
    r"{package}-{version}(?:-({rev_re}))?\.{arch}\.tar\.gz$"
  ).format(arch=re.escape(arch), package=re.escape(spec["package"]),
           version=re.escape(spec["version"]), rev_re=REVISION_TOKEN_PATTERN)


def check_fixed_label(spec, arch, sync_helper, write_store):
  """A fixed force_revision labels one package (#146), as no_revision's version does
  (#154): reused for a changed one, its write-once rev-index marker would keep
  naming the first. Stops the build."""
  rev = spec.get("revision") or ""
  if not write_store or not (rev or spec.get("no_revision")) or spec.get("_revision_policy_hash_injected"):
    return
  recorded = sync_helper.read_rev_marker(spec["package"], spec["version"], "", arch) if not rev \
      else sync_helper.read_rev_markers(spec["package"], spec["version"], arch).get(rev)
  from bits.store.rev_index import fixed_label_taken
  die_on_error(bool(recorded) and recorded not in spec["remote_hashes"],
             fixed_label_taken(spec["package"], spec["version"], rev, recorded,
                               spec["remote_revision_hash"]))


def create_version_link(spec, arch, work_dir):
  """Rebuild the version link from the graph (no S3 fetch).

  ``TARS/<eff>/<pkg>/<pkg>-<verrev>.<eff>.tar.gz`` -> the content-addressed store
  tarball, where ``eff = effective_arch(spec, arch)`` (``shared`` for noarch).
  Produces the exact link string the build/reuse paths write today
  (``../../<eff>/store/<h2>/<hash>/<file>``), so it is a drop-in for what
  ``fetch_symlinks`` currently downloads from S3.
  """
  eff = effective_arch(spec, arch)
  links_dir = os.path.join(work_dir, resolve_links_path(eff, spec["package"]))
  makedirs(links_dir, exist_ok=True)
  tarball = tarball_name(spec, eff)
  target = "../../{arch}/store/{short_hash}/{hash}/{tarball}".format(
      arch=eff, short_hash=spec["hash"][:2], hash=spec["hash"], tarball=tarball)
  symlink(target, os.path.join(links_dir, tarball))


def better_tarball(spec, old, new):
  """Return which tarball we should prefer to reuse."""
  if not old: return new
  if not new: return old
  old_rev, old_hash, _ = old
  new_rev, new_hash, _ = new
  old_is_local, new_is_local = old_rev.startswith("local"), new_rev.startswith("local")

  # If one is local and one is remote, return the remote one.
  if old_is_local and not new_is_local: return new
  if new_is_local and not old_is_local: return old

  # Finally, return the one that appears in the list of hashes earlier.
  hashes = spec["local_hashes" if old_is_local else "remote_hashes"]
  return old if hashes.index(old_hash) < hashes.index(new_hash) else new


def pick_revision(p, spec, args, work_dir, sync_helper, main_package, devel_package_branch):
  """Give *spec* its revision, hash and build family: a revision already built
  with a matching hash, or else the next free one. Returns the development prefix."""
  # Decide how it should be called, based on the hash and what is already
  # available.
  debug("Checking for packages already built.")

  # ---- force_revision bypass -----------------------------------------------
  # When force_revision is provided in defaults-*.sh (per-package overrides:
  # block or top-level global field), skip the symlink-scanning and revision
  # counter logic entirely.  The content-addressed store still uses the
  # package hash, so binary integrity is preserved regardless of the label.
  #
  # Risk: if force_revision is "" (empty), two incompatible builds of the
  # same version will share the same install path (<pkg>/<version>/) and the
  # convenience symlink will be silently overwritten by the later build.
  # The hash-addressed store path is NOT affected.
  if "force_revision" in spec:
    forced = spec["force_revision"]   # "" → revision-less; "X" → literal
    spec["revision"] = forced
    enforced = spec.get("no_revision") and getattr(sync_helper, "write_store", None)
    if not forced and not enforced:            # no_revision with a write store refuses a second build
      warning(
        "Package %s: force_revision is empty — install path will omit "
        "the revision suffix (%s/%s). If two incompatible builds of "
        "this version coexist the convenience symlink will be silently "
        "overwritten.", spec["package"], spec["package"], spec["version"],
      )

    # Keep the remote hash for lookup and reuse. A policy-injected label can
    # fall back to the local hash after the remote reuse attempt below.
    spec["hash"] = spec["remote_revision_hash"]
    check_fixed_label(spec, effective_arch(spec, args.architecture), sync_helper,
                      getattr(sync_helper, "write_store", None))
  else:
    # Normal revision-counter logic: scan existing symlinks and find the
    # next free (or already-matching) revision number.
    #
    # Make sure this regex broadly matches the regex below that parses the
    # symlink's target. Overly-broadly matching the version, for example,
    # can lead to false positives that trigger a warning below.
    spec_arch = effective_arch(spec, args.architecture)
    links_regex = tarball_link_regex(spec, spec_arch)
    symlink_dir = join(work_dir, resolve_links_path(spec_arch, spec["package"]))
    try:
      packages = [join(symlink_dir, symlink_path)
                  for symlink_path in os.listdir(symlink_dir)
                  if links_regex.fullmatch(symlink_path)]
    except OSError:
      # If symlink_dir does not exist or cannot be accessed, return an empty
      # list of packages.
      packages = []
    del links_regex, symlink_dir

  # Calculate the build_family for the package.
  #
  # If the package is a devel package, we need to associate it a devel
  # prefix, either via the -z option or using its checked out branch. This
  # affects its build hash.
  #
  # Moreover we need to define a global "buildFamily" which is used
  # to tag all the packages incurred in the build, this way we can have
  # a latest-<buildFamily> link for all of them an we will not incur in the
  # flip - flopping described in https://github.com/alisw/alibuild/issues/325.
  devel_prefix = ""
  possible_devel_prefix = getattr(args, "develPrefix", devel_package_branch)
  if spec["is_devel_pkg"]:
    devel_prefix = possible_devel_prefix

  if possible_devel_prefix:
    spec["build_family"] = "{}-{}".format(possible_devel_prefix, "_".join(args.defaults))
  else:
    spec["build_family"] = "_".join(args.defaults)

  if "force_revision" not in spec:
    # Normal revision-counter path: scan existing symlinks to find a reusable
    # or the next free revision number.
    # In case there is no installed software, revision is 1
    # If there is already an installed package:
    # - Remove it if we do not know its hash
    # - Use the latest number in the version, to decide its revision
    debug("Packages already built using this version\n%s", "\n".join(packages))

    candidate = None
    busy_revisions = set()

    # We can tell that the remote store is read-only if it has an empty or
    # no write_store property. See below for explanation of why we need this.
    revision_prefix = "" if getattr(sync_helper, "write_store", "") else "local"
    for symlink_path in packages:
      # Skip dangling symlinks: a missing target means the tarball was deleted
      # from the store (e.g. by a partial cleanup) and cannot be reused.
      # readlink() succeeds even for dangling symlinks, so we must check
      # existence explicitly.
      if not os.path.isfile(symlink_path):
        # Benign and self-healing: a leftover from a failed build or a cleanup
        # that removed the store tarball. The scan skips it and the build
        # rebuilds, so this is diagnostic noise, not actionable — keep it debug.
        debug("Ignoring dangling symlink in tarball directory: %s", symlink_path)
        continue
      real_path = readlink(symlink_path)
      match = re.match(tarball_target_regex(spec, spec_arch), real_path)
      if not match:
        warning("Symlink %s -> %s couldn't be parsed", symlink_path, real_path)
        continue
      rev_hash, revision = match.groups()
      if revision is None:
        # Symlink points to a revision-less tarball (force_revision="").
        # Treat it as a busy slot so we do not overwrite it inadvertently.
        continue

      if not (("local" in revision and rev_hash in spec["local_hashes"]) or
              ("local" not in revision and rev_hash in spec["remote_hashes"])):
        # This tarball's hash doesn't match what we need. Remember that its
        # revision number is taken, in case we assign our own later.
        if revision.startswith(revision_prefix) and revision[len(revision_prefix):].isdigit():
          # Strip revision_prefix; the rest is an integer. Convert it to an int
          # so we can get a sensible max() existing revision below.
          busy_revisions.add(int(revision[len(revision_prefix):]))
        continue

      # Don't re-use local revisions when we have a read-write store, so that
      # packages we'll upload later don't depend on local revisions.
      if getattr(sync_helper, "write_store", False) and "local" in revision:
        debug("Skipping revision %s because we want to upload later", revision)
        continue

      # If we have an hash match, we use the old revision for the package
      # and we do not need to build it. Because we prefer reusing remote
      # revisions, only store a local revision if there is no other candidate
      # for reuse yet.
      candidate = better_tarball(spec, candidate, (revision, rev_hash, symlink_path))

    # A local reuse candidate must not hide a matching remote package. Its
    # local hash would also change the identities of dependent packages.
    # Remote candidates already satisfy our preference; devel packages stay local.
    if (not spec["is_devel_pkg"] and
        (candidate is None or candidate[0].startswith("local"))):
      try:
        candidate, busy_revisions = _fold_revision_records(
          _revision_index_records(spec, spec_arch, args, work_dir, sync_helper),
          spec, candidate, busy_revisions, revision_prefix)
      except Exception as exc:
        # The rev-index is a best-effort supplement; never let a manifest/marker
        # read (network, S3, parse) abort or misdirect a build. Fall back to the
        # local scan's result.
        debug("rev-index fold failed for %s: %s", spec["package"], exc)

    try:
      revision, rev_hash, symlink_path = candidate
    except TypeError:  # raised if candidate is still None
      # If we can't reuse an existing revision, assign the next free revision
      # to this package. If we're not uploading it, name it localN to avoid
      # interference with the remote store -- in case this package is built
      # somewhere else, the next revision N might be assigned there, and would
      # conflict with our revision N.
      # The code finding busy_revisions above already ensures that revision
      # numbers start with revision_prefix, and has left us plain ints.
      spec["revision"] = revision_prefix + str(
        min(set(range(1, max(busy_revisions) + 2)) - busy_revisions)
        if busy_revisions else 1)
      if not revision_prefix:          # a write store: take the number in it before building
        spec["revision"] = reserve_revision(spec, spec_arch, sync_helper, busy_revisions)
    else:
      spec["revision"] = revision

      # Remember what hash we're actually using.
      spec["local_revision_hash" if revision.startswith("local")
           else "remote_revision_hash"] = rev_hash
      if spec["is_devel_pkg"] and "incremental_recipe" in spec:
        spec["obsolete_tarball"] = symlink_path
      else:
        debug("Package %s with hash %s is already found in %s. Not building.",
              p, rev_hash, symlink_path)

        # Ignore errors here, because the path we're linking to might not
        # exist (if this is the first run through the loop). On the second run
        # through, the path should have been created by the build process.
        call_ignoring_oserrors(symlink, ver_rev(spec),
                               join(dirname(_pkg_install_path(work_dir, effective_arch(spec, args.architecture), spec)),
                                    "latest-{build_family}".format(**spec)))
        call_ignoring_oserrors(symlink, ver_rev(spec),
                               join(dirname(_pkg_install_path(work_dir, effective_arch(spec, args.architecture), spec)), "latest"))

    # Now we know whether we're using a local or remote package, so we can
    # set the proper hash and tarball directory.
    if spec["revision"].startswith("local"):
      spec["hash"] = spec["local_revision_hash"]
    else:
      spec["hash"] = spec["remote_revision_hash"]
  return devel_prefix
