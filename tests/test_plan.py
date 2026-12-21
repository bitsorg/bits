"""Tests for the --dry-run reuse plan (src/bits/plan.py)."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from bits import plan

ARCH = "x86_64-el9-gcc14-opt"
RH, LH = "aa" + "0" * 38, "bb" + "0" * 38


def _spec(**kw):
  s = {"package": "zlib", "version": "1.3", "remote_hashes": [RH], "local_hashes": [LH],
       "remote_revision_hash": RH, "local_revision_hash": LH}
  s.update(kw)
  return s


class _Store:
  def __init__(self, names=()):
    self.names = list(names)
    self.listed = []

  def list_store_tarballs(self, arch, pkg_hash):
    self.listed.append(pkg_hash)
    return self.names if pkg_hash == RH else []


class ClassifyTest(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.mkdtemp()

  def _tarball(self, h, rev):
    d = os.path.join(self.tmp, "TARS", ARCH, "store", h[:2], h)
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, "zlib-1.3-%s.%s.tar.gz" % (rev, ARCH)), "w").close()

  def _installed(self, rev, h):
    d = os.path.join(self.tmp, ARCH, "zlib", "1.3-" + rev)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, ".build-hash"), "w") as f:
      f.write(h + "\n")

  def _classify(self, store=None, write_store=False, trusted=None, **kw):
    return plan.classify(_spec(**kw), ARCH, self.tmp, store, store is not None,
                         write_store, trusted)

  def test_installed(self):
    self._tarball(RH, "2")
    self._installed("2", RH)
    self.assertEqual(self._classify(), (plan.INSTALLED, RH, "2"))

  def test_installed_without_tarball(self):
    # A pruned tarball must not turn an existing install into a planned rebuild
    # (issue #157): the build recognises the install dir before it looks in TARS.
    self._installed("2", RH)
    self.assertEqual(self._classify(), (plan.INSTALLED, RH, "2"))

  def test_installed_without_tarball_with_write_store(self):
    self._installed("2", RH)
    self.assertEqual(self._classify(write_store=True), (plan.INSTALLED, RH, "2"))

  def test_installed_without_tarball_wrong_hash_is_not_reused(self):
    # A different hash's install tree must not be reported INSTALLED for this hash.
    self._installed("2", LH)
    self.assertEqual(self._classify()[0], plan.BUILD)

  def test_local_tarball(self):
    self._tarball(RH, "2")
    self.assertEqual(self._classify(), (plan.LOCAL_TARBALL, RH, "2"))

  def test_local_revision_under_local_hash(self):
    self._tarball(LH, "local1")
    self.assertEqual(self._classify(), (plan.LOCAL_TARBALL, LH, "local1"))

  def test_local_revision_under_remote_hash_ignored(self):
    self._tarball(RH, "local1")
    self.assertEqual(self._classify()[0], plan.BUILD)

  def test_remote(self):
    store = _Store(["zlib-1.3-4.%s.tar.gz" % ARCH])
    self.assertEqual(self._classify(store), (plan.REMOTE, RH, "4"))

  def test_remote_unsigned(self):
    store = _Store(["zlib-1.3-4.%s.tar.gz" % ARCH])
    self.assertEqual(self._classify(store, trusted={})[0], plan.REMOTE_UNSIGNED)
    self.assertEqual(self._classify(store, trusted={(ARCH, RH): "sha"})[0], plan.REMOTE)
    # Certified for another architecture only: not this tarball.
    self.assertEqual(self._classify(store, trusted={("other-arch", RH): "sha"})[0],
                     plan.REMOTE_UNSIGNED)

  def test_local_preferred_over_remote(self):
    self._tarball(RH, "2")
    store = _Store(["zlib-1.3-4.%s.tar.gz" % ARCH])
    self.assertEqual(self._classify(store)[0], plan.LOCAL_TARBALL)
    self.assertEqual(store.listed, [])

  def test_build_hash_follows_write_store(self):
    self.assertEqual(self._classify(_Store(), write_store=True), (plan.BUILD, RH, ""))
    self.assertEqual(self._classify(_Store(), write_store=False), (plan.BUILD, LH, ""))

  def _hash_policy_local_fallback(self):
    spec = _spec(
        revision_policy="hash", _revision_policy_hash_injected=True,
        force_revision=RH, hash=RH, revision=RH)
    self._tarball(LH, LH)
    return spec

  def test_hash_policy_local_fallback_finds_local_tarball(self):
    spec = self._hash_policy_local_fallback()
    self.assertEqual(self._classify(**spec), (plan.LOCAL_TARBALL, LH, LH))

  def test_hash_policy_local_fallback_finds_installed_local_build(self):
    spec = self._hash_policy_local_fallback()
    self._installed(LH, LH)
    self.assertEqual(self._classify(**spec), (plan.INSTALLED, LH, LH))

  def test_hash_policy_unsigned_remote_falls_back_to_local_hash(self):
    """Build discards an unsigned remote tarball and builds under the local hash."""
    spec = _spec(revision_policy="hash", _revision_policy_hash_injected=True,
                 force_revision=RH, hash=RH, revision=RH)
    store = _Store(["zlib-1.3-%s.%s.tar.gz" % (RH, ARCH)])
    self.assertEqual(self._classify(store, trusted={}, **spec),
                     (plan.REMOTE_UNSIGNED, LH, LH))
    self.assertEqual(self._classify(store, trusted={(ARCH, RH): "sha"}, **spec),
                     (plan.REMOTE, RH, RH))

  def test_hash_policy_fallback_does_not_change_virtual_package_hash(self):
    spec = _spec(
        provides_repository=True, _revision_policy_hash_injected=True,
        force_revision=RH, hash=RH, revision=RH)
    self.assertEqual(self._classify(**spec), (plan.BUILD, RH, RH))
    self.assertEqual(spec["hash"], RH)

  def test_devel(self):
    self.assertEqual(self._classify(is_devel_pkg=True)[0], plan.DEVEL)


class PrintPlanTest(unittest.TestCase):
  def test_summary(self):
    rows = [("a", "1", plan.INSTALLED, ""), ("b", "1", plan.REMOTE, ""),
            ("c", "1", plan.BUILD, ""), ("d", "1", plan.REMOTE_UNSIGNED, "")]
    with patch("bits.plan.banner") as b:
      plan.print_plan(rows, store_checked=True)
    text = b.call_args[0][0] % b.call_args[0][1:]
    self.assertIn("2 reused (1 installed, 0 local tarball, 1 from store), 2 to build", text)
    self.assertIn("1 to build is in the remote store but not reused: no verified signed manifest", text)
    self.assertNotIn("not checked", text)
    with patch("bits.plan.banner") as b:
      plan.print_plan(rows, store_checked=False)
    self.assertIn("remote store not checked", b.call_args[0][0] % b.call_args[0][1:])
    with patch("bits.plan.banner") as b, \
         patch("bits.build.trusted_reuse._try_import_trust", return_value=None):
      plan.print_plan(rows, store_checked=None)
    text = b.call_args[0][0] % b.call_args[0][1:]
    self.assertIn("no remote store used", text)
    self.assertIn("its signature cannot be checked without the Python package cryptography", text)


class NarrowPlanTest(unittest.TestCase):
  def test_fits_a_terminal(self):
    rows = [("jupyter_contrib_nbextensions_and_more", "0.7.0", plan.REMOTE, "", "lcg.bits@94a3bce60b"),
            ("dask_histogram", "2025.2.0", plan.REMOTE, "", "lcg.bits@94a3bce60b"),
            ("astropy_iers_data", "0.2026.5.25.1.14.13", plan.REMOTE, "", "lcg.bits@94a3bce60b"),
            ("LCG", "1", plan.BUILD, "", ".@43badb4")]
    with patch("bits.plan.banner") as b:
      plan.print_plan(rows, store_checked=True)
    lines = (b.call_args[0][0] % b.call_args[0][1:]).splitlines()
    self.assertIn("Recipes from lcg.bits@94a3bce60b, unless shown", lines)
    self.assertEqual(max(len(x) for x in lines if x.startswith("dask")), 58)
    self.assertTrue([x for x in lines if x.startswith("LCG ")][0].endswith("build  [.@43badb4]"))
    self.assertTrue(all(len(x) <= 76 for x in lines if not x.startswith(("jupyter", "astropy", "0 reused"))))


class ListingsTest(unittest.TestCase):
  def test_listed_once_in_parallel_then_from_the_cache(self):
    calls = []

    class Helper:
      def list_store_tarballs(self, arch, h):
        calls.append((arch, h))
        if h == "bad":
          raise OSError("timeout")
        return ["%s.tar.gz" % h]
    lister = plan._Listings(Helper())
    lister.prefetch([("a", "1"), ("a", "2"), ("a", "1"), ("a", "bad")])
    self.assertEqual(sorted(calls), [("a", "1"), ("a", "2"), ("a", "bad")])
    self.assertEqual(lister.list_store_tarballs("a", "2"), ["2.tar.gz"])
    self.assertEqual(lister.list_store_tarballs("a", "3"), ["3.tar.gz"])   # not foreseen
    with self.assertRaises(OSError):                                       # failed: asked again
      lister.list_store_tarballs("a", "bad")
    self.assertEqual(len(calls), 5)


  def test_packages_already_here_are_not_listed(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    work = tmp.name
    d = os.path.join(work, "TARS", ARCH, "store", RH[:2], RH)
    os.makedirs(d)
    open(os.path.join(d, "zlib-1.3-1.%s.tar.gz" % ARCH), "w").close()
    specs = {"zlib": _spec(), "curl": _spec(package="curl", remote_hashes=["cc" + "0" * 38])}
    args = SimpleNamespace(defaults=["release"], architecture=ARCH)
    with patch("bits.build.run.store_hook"), patch("bits.hashing.store_hashes"):
      keys = plan._foreseen(["zlib", "curl"], specs, args, "slc9_x86-64", work, False)
    self.assertEqual(keys, [(ARCH, "cc" + "0" * 38)])


class StoreListableTest(unittest.TestCase):
  def test_listing_backends(self):
    from bits.store.sync import RemoteSync, NoRemoteSync

    class Listing(RemoteSync):
      def list_store_tarballs(self, arch, pkg_hash):
        return []
    self.assertTrue(plan.store_can_list(Listing()))
    self.assertFalse(plan.store_can_list(NoRemoteSync()))
    self.assertFalse(plan.store_can_list(None))


class MoreClassifyTest(ClassifyTest):
  def test_write_store_skips_local_revisions(self):
    self._tarball(LH, "local1")
    self.assertEqual(self._classify(write_store=True), (plan.BUILD, RH, ""))

  def test_lowest_revision_picked(self):
    store = _Store(["zlib-1.3-10.%s.tar.gz" % ARCH, "zlib-1.3-2.%s.tar.gz" % ARCH])
    self.assertEqual(self._classify(store)[2], "2")

  def test_force_revision(self):
    self._tarball(RH, "")
    os.rename(os.path.join(self.tmp, "TARS", ARCH, "store", RH[:2], RH, "zlib-1.3-.%s.tar.gz" % ARCH),
              os.path.join(self.tmp, "TARS", ARCH, "store", RH[:2], RH, "zlib-1.3.%s.tar.gz" % ARCH))
    self.assertEqual(self._classify(force_revision=""), (plan.LOCAL_TARBALL, RH, ""))
    # Nothing found: a forced revision builds under the remote hash, even without a write store.
    self.assertEqual(self._classify(force_revision="X", remote_hashes=["cc" + "0" * 38],
                                    remote_revision_hash="cc" + "0" * 38),
                     (plan.BUILD, "cc" + "0" * 38, "X"))

  def test_overlay(self):
    got = plan.classify(_spec(), ARCH, self.tmp, None, False, False, None,
                        overlay=lambda spec: True)
    self.assertEqual(got, (plan.OVERLAY, RH, ""))


class PlanBuildTest(unittest.TestCase):
  def test_devel_disables_write_store_for_later_packages(self):
    import types
    specs = {"a": _spec(package="a", is_devel_pkg=True), "b": _spec(package="b", requires=["a"])}
    args = types.SimpleNamespace(defaults=["release"], architecture=ARCH)
    cfg = types.SimpleNamespace(require_signed_reuse=False, reuse_overlay=None)
    store = types.SimpleNamespace(write_store="b3://bucket")
    with patch("bits.build.run.store_hook"), patch("bits.hashing.store_hashes"), \
         patch("bits.plan.banner"):
      rows = plan.plan_build(["a", "b"], specs, args, tempfile.mkdtemp(), store, "x86_64",
                             cfg, lambda: {})
    self.assertEqual([r[2] for r in rows], [plan.DEVEL, plan.BUILD])
    self.assertEqual(specs["b"]["hash"], LH)   # local hash: uploads are off after a devel pkg


class NeededTest(unittest.TestCase):
  """Issue #141: a reused package's build_requires are not fetched."""

  def _specs(self):
    sp = lambda name, runtime=(), build=(): {
        "package": name, "version": "1", "runtime_requires": list(runtime),
        "build_requires": list(build), "untracked_requires": [],
        "requires": list(runtime) + list(build) + ["defaults-release"]}
    return {"defaults-release": sp("defaults-release"),
            "gcc-prerequisites": sp("gcc-prerequisites", build=["rocm-sources"]),
            "rocm-sources": sp("rocm-sources"),
            "zlib": sp("zlib"),
            "gcc": sp("gcc", runtime=["zlib"], build=["gcc-prerequisites"]),
            "app": sp("app", runtime=["gcc"], build=["cmake"]), "cmake": sp("cmake")}

  ORDER = ["defaults-release", "rocm-sources", "gcc-prerequisites", "zlib", "gcc", "cmake", "app"]

  def test_a_reused_packages_build_requires_are_not_needed(self):
    states = dict.fromkeys(self.ORDER, plan.BUILD)
    states.update(gcc=plan.REMOTE, zlib=plan.REMOTE)
    need = plan.needed(self.ORDER, self._specs(), states, ["app"])
    self.assertEqual(need, {"defaults-release", "app", "cmake", "gcc", "zlib"})

  def test_a_built_package_needs_everything_and_reuse_of_all_needs_runtime_only(self):
    specs = self._specs()
    built = plan.needed(self.ORDER, specs, dict.fromkeys(self.ORDER, plan.BUILD), ["app"])
    self.assertEqual(built, set(self.ORDER))
    reused = plan.needed(self.ORDER, specs, dict.fromkeys(self.ORDER, plan.INSTALLED), ["app"])
    self.assertEqual(reused, {"defaults-release", "app", "gcc", "zlib"})
    # --only-deps: the main package is built later, so its build_requires stay.
    deps = plan.needed(self.ORDER, specs, dict.fromkeys(self.ORDER, plan.INSTALLED), ["app"],
                       build_targets={"app"})
    self.assertIn("cmake", deps)

  def test_the_plan_names_who_does_not_need_it(self):
    specs = self._specs()
    states = dict.fromkeys(self.ORDER, plan.REMOTE)
    need = plan.needed(self.ORDER, specs, states, ["app"], build_targets={"app"})
    rows = {r[0]: r for r in plan.plan_rows(self.ORDER, specs, states, need,
                                            source=lambda p: "lcg.bits@abc")}
    self.assertNotIn("defaults-release", rows)
    self.assertEqual(rows["gcc-prerequisites"][2:4],
                     (plan.NOT_NEEDED, "  (build-only, for reused gcc)"))
    self.assertEqual(rows["gcc"][2:], (plan.REMOTE, "", "lcg.bits@abc"))
    with patch("bits.plan.banner") as b:
      plan.print_plan(list(rows.values()), store_checked=True, title="Build plan")
    text = b.call_args[0][0] % b.call_args[0][1:]
    self.assertTrue(text.startswith("Build plan"))
    self.assertIn("\nRecipes from lcg.bits@abc, unless shown\n", text)
    self.assertNotIn("[lcg.bits@abc]", text)
    self.assertIn("4 reused (0 installed, 0 local tarball, 4 from store), 0 to build,"
                  " 2 not needed", text)
    with patch("bits.plan.banner") as b:
      plan.print_plan(list(rows.values()), store_checked=None)
    self.assertNotIn("not checked", b.call_args[0][0] % b.call_args[0][1:])


  def test_with_the_legacy_init_sh_a_missing_build_require_is_needed(self):
    # O2 built on a reused abseil whose init.sh sources ninja: ninja gone, ninja needed.
    specs = self._specs()
    states = dict.fromkeys(self.ORDER, plan.INSTALLED)
    states.update(app=plan.BUILD, gcc=plan.INSTALLED, **{"gcc-prerequisites": plan.REMOTE})
    need = plan.needed(self.ORDER, specs, states, ["app"])
    self.assertNotIn("gcc-prerequisites", need)
    got = plan.sourced_needed(self.ORDER, specs, states, need)
    self.assertEqual(got - need, {"gcc-prerequisites"})       # rocm-sources: installed, kept out
    states["rocm-sources"] = plan.BUILD
    self.assertEqual(plan.sourced_needed(self.ORDER, specs, states, need) - need,
                     {"gcc-prerequisites", "rocm-sources"})

  def test_what_defaults_and_development_packages_require_is_needed(self):
    specs = self._specs()
    specs["defaults-release"]["requires"] = ["zlib"]
    specs["cmake"]["is_devel_pkg"] = True
    order = ["zlib", "defaults-release"] + self.ORDER[1:]
    need = plan.needed(order, specs, dict.fromkeys(order, plan.REMOTE), ["app"])
    self.assertEqual(need, {"defaults-release", "zlib", "app", "gcc", "cmake"})

  def test_fetch_build_requires_needs_everything(self):
    specs, states = self._specs(), dict.fromkeys(self.ORDER, plan.REMOTE)
    for fetch, not_needed in ((False, {"cmake", "gcc-prerequisites", "rocm-sources"}),
                              (True, set())):
      cfg = SimpleNamespace(fetch_build_requires=fetch)
      with patch.object(plan, "plan", return_value=(states, set(), True)), \
           patch.object(plan, "banner"):
        _, _, need = plan.decide(self.ORDER, specs, None, "/sw", None, "", cfg, None,
                                 targets=["app"])
      self.assertEqual(set(self.ORDER) - need, not_needed)
    for modules, not_needed in ((True, {"cmake", "gcc-prerequisites", "rocm-sources"}), (False, set())):
      cfg, args = SimpleNamespace(fetch_build_requires=False), SimpleNamespace(initdotshFromModules=modules)
      with patch.object(plan, "plan", return_value=(states, set(), True)), \
           patch.object(plan, "banner"):
        _, _, need = plan.decide(self.ORDER, specs, args, "/sw", None, "", cfg, None, targets=["app"])
      self.assertEqual(set(self.ORDER) - need, not_needed)   # legacy: none installed, all needed

  def test_not_needed_packages_adopt_the_planned_hash(self):
    specs, planned = self._specs(), self._specs()
    planned["cmake"].update(hash="c" * 40, revision="2", deps_hash="x")
    plan.adopt(specs, planned, {"cmake"})
    self.assertEqual((specs["cmake"]["hash"], specs["cmake"]["revision"], specs["cmake"]["not_needed"]),
                     ("c" * 40, "2", True))
    self.assertNotIn("deps_hash", specs["cmake"])

  def test_a_reused_package_hashes_as_planned_without_its_build_requires_built(self):
    import copy
    from bits.hashing import store_hashes
    sp = lambda name, build=(): {"package": name, "version": "1", "recipe": name,
                                 "commit_hash": "0", "is_devel_pkg": False,
                                 "requires": list(build), "build_requires": list(build)}
    specs = {"cmake": sp("cmake"), "app": sp("app", ["cmake"])}
    planned = copy.deepcopy(specs)
    for p in ("cmake", "app"):
      store_hashes(p, planned, consider_relocation=False)
      planned[p]["hash"], planned[p]["revision"] = planned[p]["remote_revision_hash"], "1"
    plan.adopt(specs, planned, {"cmake"})       # the loop then starts at app
    store_hashes("app", specs, consider_relocation=False)
    self.assertEqual(specs["app"]["remote_hashes"], planned["app"]["remote_hashes"])

  def test_with_consumer_hash_as_too(self):
    import copy
    from bits.hashing import store_hashes
    sp = lambda name, build=(), **more: dict({"package": name, "version": "2", "recipe": name,
                                              "commit_hash": "v2", "tag": "v2", "is_devel_pkg": False,
                                              "requires": list(build), "build_requires": list(build)}, **more)
    specs = {"tool": sp("tool", source="https://example.org/tool",
                        consumer_hash_as={"version": "1", "tag": "v1"}),
             "app": sp("app", ["tool"])}
    planned = copy.deepcopy(specs)
    for p in ("tool", "app"):
      store_hashes(p, planned, consider_relocation=False)
      planned[p]["hash"], planned[p]["revision"] = planned[p]["local_revision_hash"], "local1"
    self.assertNotEqual(planned["tool"]["_consumer_hash"], planned["tool"]["hash"])
    plan.adopt(specs, planned, {"tool"})        # tool is not needed: the loop starts at app
    store_hashes("app", specs, consider_relocation=False)
    self.assertEqual(specs["app"]["local_hashes"], planned["app"]["local_hashes"])


class HashPolicyFallbackTest(unittest.TestCase):
  """Issue #193: with revision_policy: hash and no store, a build-only dependency the
  plan will not build keeps its remote hash, so what was built with it is reused."""

  ORDER = ["gcc-prerequisites", "gcc", "zlib"]

  def _specs(self):
    sp = lambda name, deps=(), build=(): {   # noqa: E731
        "package": name, "version": "1", "recipe": name, "commit_hash": "0", "is_devel_pkg": False,
        "revision_policy": "hash", "requires": list(deps) + list(build), "build_requires": list(build),
        "runtime_requires": list(deps)}
    return {"gcc-prerequisites": sp("gcc-prerequisites"), "gcc": sp("gcc", build=["gcc-prerequisites"]),
            "zlib": sp("zlib", deps=["gcc"])}

  def _dir(self):
    import shutil
    d = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, d, True)
    return d

  def _install(self, work_dir, name, h):
    d = os.path.join(work_dir, ARCH, name, "1-" + h)
    os.makedirs(d)
    with open(os.path.join(d, ".build-hash"), "w") as f:
      f.write(h + "\n")

  def _decide(self, work_dir, specs, store=None):
    from bits.store.sync import NoRemoteSync
    args = SimpleNamespace(defaults=["release"], architecture=ARCH, initdotshFromModules=True)
    cfg = SimpleNamespace(require_signed_reuse=False, reuse_overlay=None, symlink_packages_from=None,
                          fetch_build_requires=False)
    with patch("bits.build.run.store_hook"), patch.object(plan, "banner"), patch.object(plan, "print_plan"):
      _, states, need = plan.decide(self.ORDER, specs, args, work_dir, store or NoRemoteSync(), "x86_64",
                                    cfg, lambda: None, targets=[self.ORDER[-1]])
    return states, need

  def _remote_hash(self, name):
    import copy
    from bits.hashing import store_hashes
    specs = copy.deepcopy(self._specs())
    for p in self.ORDER:                          # as a build with the store hashed them
      store_hashes(p, specs, consider_relocation=False)
      specs[p]["hash"] = specs[p]["remote_revision_hash"]
    return specs[name]["remote_revision_hash"]

  def test_an_installed_package_is_reused_though_its_build_requires_are_not_here(self):
    work_dir = self._dir()
    self._install(work_dir, "gcc", self._remote_hash("gcc"))
    specs = self._specs()
    states, need = self._decide(work_dir, specs)
    self.assertEqual((states["gcc"], states["zlib"]), (plan.INSTALLED, plan.BUILD))
    self.assertEqual(need, {"gcc", "zlib"})                  # gcc-prerequisites: not needed
    self.assertEqual(specs["gcc-prerequisites"]["hash"], self._remote_hash("gcc-prerequisites"))
    self.assertEqual(specs["zlib"]["hash"], specs["zlib"]["local_revision_hash"])   # built here: local

  def test_the_build_then_reuses_the_installed_package(self):
    import copy
    from bits.hashing import store_hashes
    work_dir, installed = self._dir(), self._remote_hash("gcc")
    self._install(work_dir, "gcc", installed)
    specs = self._specs()
    planned = copy.deepcopy(specs)                # as build/run.py's plan_what_to_build
    _, need = self._decide(work_dir, planned)
    self.assertNotIn("gcc-prerequisites", need)
    plan.adopt(specs, planned, set(self.ORDER) - need)
    store_hashes("gcc", specs, consider_relocation=False)   # the build loop starts at gcc
    self.assertEqual(specs["gcc"]["remote_revision_hash"], installed)

  def test_a_build_requirement_that_is_built_still_takes_its_local_hash(self):
    work_dir = self._dir()                                   # nothing installed: all built
    specs = self._specs()
    states, need = self._decide(work_dir, specs)
    self.assertEqual(need, set(self.ORDER))
    self.assertEqual({p: states[p] for p in self.ORDER}, dict.fromkeys(self.ORDER, plan.BUILD))
    self.assertEqual({p: specs[p]["hash"] == specs[p]["local_revision_hash"] for p in self.ORDER},
                     dict.fromkeys(self.ORDER, True))

  def test_planned_again_the_store_is_not_listed_again(self):
    work_dir = self._dir()
    self._install(work_dir, "gcc", self._remote_hash("gcc"))
    store = _Store()                              # lists nothing: none of them is in it
    store.write_store = ""
    with patch.object(plan, "store_can_list", return_value=True), \
         patch("bits.store.cache.store_id", return_value="test"), \
         patch.object(plan, "plan", wraps=plan.plan) as passes:
      states, _ = self._decide(work_dir, self._specs(), store)
    self.assertEqual((states["gcc"], passes.call_count), (plan.INSTALLED, 2))
    self.assertEqual(len(store.listed), len(set(store.listed)))   # each hash once, whatever the passes

  def test_a_virtual_package_built_asks_for_no_other_plan(self):
    specs = self._specs()
    for s in specs.values():                      # all installed but a repository package
      s["revision_policy"] = ""
    specs["repo"] = {"package": "repo", "version": "1", "recipe": "repo", "commit_hash": "0",
                     "is_devel_pkg": False, "revision_policy": "hash", "provides_repository": True,
                     "requires": [], "build_requires": [], "runtime_requires": []}
    self.ORDER = ["repo"]
    with patch.object(plan, "plan", wraps=plan.plan) as passes:
      self._decide(self._dir(), specs)
    self.assertEqual(passes.call_count, 1)

if __name__ == "__main__":
  unittest.main()
