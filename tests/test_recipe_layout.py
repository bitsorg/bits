# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from bits.commands.checksums import plan, recipes_in
from bits.compliance.audit import scan_recipes
from bits.paths import resolve_defaults_filename, resolve_filename, resolve_local_path
from bits.recipes.reader import GitReader, get_generated_packages, get_recipe_reader, parse_recipe
from bits.recipes.repo_provider import (
    _local_provider_dir, load_always_on_providers, resolve_registry_repo,
)
from bits.commands.upgrade import _bring_in, _cached_repo


def recipe(name):
    return f'package: {name}\nversion: "1"\n---\n'


class TestRecipeLayout(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('BITS_PATH', None)
        os.environ.pop('BITS_REPO_DIR', None)

    def test_layout_mixes_new_and_legacy_repositories(self):
        repo = self.directory / 'group[dev].bits'
        recipes = repo / 'recipes'
        recipes.mkdir(parents=True)
        provider = repo / 'base.bits'
        provider.mkdir()
        os.environ['BITS_PATH'] = 'base'
        (repo / 'defaults-release.sh').write_text(recipe('defaults-release'))
        (repo / 'foo.sh').write_text(recipe('Foo'))
        (repo / 'root-only.sh').write_text(recipe('Root-Only'))
        (recipes / 'foo.sh').write_text(recipe('Shadowed'))
        (recipes / 'nested-only.sh').write_text(recipe('Nested-Only'))
        (repo / 'nested-only.sh').mkdir()
        (recipes / 'pinned.sh').write_text(recipe('Shadowed'))
        (repo / 'pinned').mkdir()
        (repo / 'pinned' / 'latest').write_text(recipe('Pinned'))
        (provider / 'bar.sh').write_text(recipe('Bar'))
        (provider / 'packages').mkdir()
        (provider / 'packages' / 'latest').write_text(recipe('Packages'))
        (repo / 'extra.tar').touch()
        (recipes / 'latest').mkdir()
        (recipes / 'latest' / 'latest').write_text(recipe('Latest'))
        root = str(repo)
        for name, path, checkout in (
            ('foo', repo / 'foo.sh', repo),
            ('root-only', repo / 'root-only.sh', repo),
            ('nested-only', recipes / 'nested-only.sh', repo),
            ('pinned', repo / 'pinned' / 'latest', repo),
            ('latest', recipes / 'latest' / 'latest', repo),
            ('bar', provider / 'bar.sh', provider),
            ('packages', provider / 'packages' / 'latest', provider),
            ('defaults-release', repo / 'defaults-release.sh', repo),
        ):
            with self.subTest(name=name):
                self.assertEqual(resolve_filename({}, name, root, {}), (str(path), str(checkout)))
        self.assertEqual(resolve_defaults_filename('release', root), str(repo / 'defaults-release.sh'))
        self.assertEqual(resolve_local_path(root, 'file://extra.tar'), 'file:/' + str(repo / 'extra.tar'))
        self.assertEqual(recipes_in(root), {
            'foo': str(repo / 'foo.sh'), 'root-only': str(repo / 'root-only.sh'),
            'nested-only': str(recipes / 'nested-only.sh'), 'pinned': str(repo / 'pinned' / 'latest'),
        })
        self.assertEqual(set(scan_recipes(root)['by_package']),
                         {'foo', 'root-only', 'nested-only', 'pinned', 'defaults-release'})
        (repo / 'foo.sh').unlink()
        self.assertEqual(resolve_filename({}, 'foo', root, {}), (str(recipes / 'foo.sh'), root))

    def test_provider_discovery_uses_recipes_but_keeps_checkout_root(self):
        recipes = self.directory / 'recipes'
        recipes.mkdir()
        provider = self.directory / 'base.bits'
        (provider / 'recipes').mkdir(parents=True)
        (provider / 'recipes' / 'foo.sh').write_text(recipe('Foo'))
        text = 'package: base.bits\nversion: "1"\nsource: example\nprovides_repository: true\nalways_load: true\n---\n'
        (recipes / 'base.bits.sh').write_text(text)
        root = str(self.directory)
        self.assertEqual(_local_provider_dir(root, 'base.bits'), str(provider))
        self.assertEqual(load_always_on_providers(root, root, '', True), {str(provider): ('base.bits', 'local')})
        self.assertEqual(resolve_filename({}, 'foo', root, {}), (str(provider / 'recipes' / 'foo.sh'), str(provider)))
        args = type('Args', (), {'bits_providers': 'https://example.invalid/repo'})()
        with patch('bits.recipes.repo_provider.clone_or_update_provider', return_value=(root, 'hash')):
            self.assertEqual(resolve_registry_repo(args, 'base.bits', root)['source'], 'example')

    def test_git_reader_uses_layout_of_requested_reference(self):
        root = str(self.directory)

        def git(*args):
            return subprocess.check_output(['git', '-C', root, *args], text=True).strip()

        git('init', '-q')
        git('config', 'user.email', 'test@example.invalid')
        git('config', 'user.name', 'Recipe Layout Test')
        git('config', 'commit.gpgsign', 'false')
        (self.directory / 'foo.sh').write_text(recipe('Foo'))
        git('add', 'foo.sh')
        git('commit', '-qm', 'Flat layout')
        old = git('rev-parse', 'HEAD')
        recipes = self.directory / 'recipes'
        recipes.mkdir()
        (recipes / 'README.md').write_text('Notes for the flat checkout.')
        git('add', 'recipes/README.md')
        git('commit', '-qm', 'Add notes under recipes in the flat layout')
        assets = git('rev-parse', 'HEAD')
        self.assertEqual(recipes_in(root), {'foo': str(self.directory / 'foo.sh')})
        (recipes / 'latest').write_text(recipe('Recipes'))
        git('add', 'recipes/latest')
        git('commit', '-qm', 'Add a versioned legacy Recipes recipe')
        legacy = git('rev-parse', 'HEAD')
        self.assertEqual(resolve_filename({}, 'foo', root, {}), (str(self.directory / 'foo.sh'), root))
        self.assertEqual(resolve_filename({}, 'recipes', root, {}), (str(recipes / 'latest'), root))
        (recipes / 'foo.sh').write_text(recipe('FromNested'))
        git('add', 'recipes/foo.sh')
        git('commit', '-qm', 'Mixed layout')
        mixed = git('rev-parse', 'HEAD')
        git('rm', 'foo.sh')
        git('commit', '-qm', 'Remove the shadowing root copy')
        for ref, name in ((old, 'Foo'), (assets, 'Foo'), (legacy, 'Foo'), (mixed, 'Foo'), ('HEAD', 'FromNested')):
            with self.subTest(ref=ref):
                self.assertEqual(GitReader(f'dist:Foo@{ref}', root)().strip(), recipe(name).strip())

    def test_generated_packages_can_opt_into_defaults_variables(self):
        contextual = self.directory / 'contextual'
        contextual.mkdir()
        (contextual / 'packages.py').write_text(
            'def getPackagesWithDefaults(registry, config_dir, variables):\n'
            '    if variables.get("enabled"):\n'
            '        registry["contextual"] = {"version": variables["version"]}\n')
        legacy = self.directory / 'legacy'
        legacy.mkdir()
        (legacy / 'packages.py').write_text(
            'def getPackages(registry, config_dir):\n'
            '    registry["legacy"] = {"version": "1"}\n')

        root = str(self.directory)
        self.assertEqual(get_generated_packages(root)[root], {"legacy": {"version": "1"}})
        self.assertEqual(get_generated_packages(root, {"enabled": True, "version": "2"})[root],
                         {"legacy": {"version": "1"}, "contextual": {"version": "2"}})

    def test_generate_with_defaults_wins_over_get_packages(self):
        both = self.directory / 'both'
        both.mkdir()
        (both / 'packages.py').write_text(
            'def getPackages(registry, config_dir):\n'
            '    registry["plain"] = {"version": "1"}\n'
            'def getPackagesWithDefaults(registry, config_dir, variables):\n'
            '    registry["with-defaults"] = {"version": "2"}\n')
        root = str(self.directory)
        self.assertEqual(get_generated_packages(root)[root], {"with-defaults": {"version": "2"}})

    def test_a_generator_cannot_change_the_variables_of_the_defaults(self):
        mutating = self.directory / 'mutating'
        mutating.mkdir()
        (mutating / 'packages.py').write_text(
            'def getPackagesWithDefaults(registry, config_dir, variables):\n'
            '    variables["changed"] = True\n')
        variables = {"enabled": True}
        get_generated_packages(str(self.directory), variables)
        self.assertEqual(variables, {"enabled": True})

    def test_generated_packages_and_includes_use_repo_root(self):
        primary = self.directory / 'primary'
        primary.mkdir()
        (primary / 'root.inc').write_text('echo wrong repository')
        os.environ['BITS_REPO_DIR'] = str(primary)
        recipes = self.directory / 'recipes'
        generators = recipes / 'generated'
        generators.mkdir(parents=True)
        (generators / 'packages.py').write_text(
            'def getPackages(virtual_packages, config_dir):\n'
            '    for name in ("generated", "root-file", "root-generated"):\n'
            '        virtual_packages[name] = {"pkgdir": config_dir, "version": "1"}\n')
        root_generators = self.directory / 'generated'
        root_generators.mkdir()
        (root_generators / 'packages.py').write_text(
            'def getPackages(virtual_packages, config_dir):\n'
            '    virtual_packages["root-generated"] = {"pkgdir": config_dir, "version": "2"}\n')
        root_file = self.directory / 'root-file.sh'
        root_file.write_text(recipe('Root-File'))
        root = str(self.directory)
        generated = get_generated_packages(root)
        self.assertEqual(resolve_filename({}, 'generated', root, generated), ('generate:generated@1', root))
        self.assertEqual(resolve_filename({}, 'root-generated', root, generated), ('generate:root-generated@2', root))
        self.assertEqual(resolve_filename({}, 'root-file', root, generated), (str(root_file), root))
        path = recipes / 'foo.sh'
        path.write_text(recipe('Foo') + '#!include <root.inc>\n#!include "local.inc"\n')
        (self.directory / 'root.inc').write_text('echo root')
        (recipes / 'local.inc').write_text('echo local')
        err, _, body = parse_recipe(get_recipe_reader(str(path), repo_dir=root))
        self.assertIsNone(err)
        self.assertEqual(body.strip().splitlines(), ['echo root', 'echo local'])

    def test_checksums_resolves_patches_at_root_and_rejects_missing_checkout(self):
        (self.directory / 'recipes').mkdir()
        (self.directory / 'recipes' / 'foo.sh').write_text(
            'package: Foo\nversion: "1"\npatches: [foo.patch]\n---\n')
        root = str(self.directory)
        checks = plan(root, [], None, [], 'x86_64-el9')
        self.assertEqual(checks['Foo']['patches']['foo.patch'], (None, str(self.directory / 'patches')))
        with self.assertRaises(FileNotFoundError):
            plan(root, [str(self.directory / 'missing.bits')], 'all', [], 'x86_64-el9')
        scandir = os.scandir

        def deny_recipes(path):
            if Path(path) == self.directory / 'recipes':
                raise PermissionError(path)
            return scandir(path)

        with patch('bits.paths.os.scandir', side_effect=deny_recipes):
            with self.assertRaises(PermissionError):
                recipes_in(root)

    def test_upgrade_copies_recipe_under_recipes_and_patches_at_root(self):
        provider = self.directory / 'provider'
        (provider / 'recipes').mkdir(parents=True)
        (provider / 'patches').mkdir()
        (provider / '.bits_provider_ok').touch()
        (provider / 'patches' / 'foo.patch').write_text('patch')
        path = provider / 'recipes' / 'foo.sh'
        path.write_text('package: Foo\nversion: "1"\npatches: [foo.patch]\n---\n')
        config = self.directory / 'group.bits'
        (config / 'recipes').mkdir(parents=True)
        (config / 'recipes' / 'existing.sh').write_text(recipe('Existing'))
        self.assertEqual(_cached_repo(str(path)), str(provider))
        dest, copied = _bring_in(str(path), str(config), 'Foo', dry=False)
        self.assertEqual(dest, str(config / 'recipes' / 'foo.sh'))
        self.assertEqual(copied, ['recipes/foo.sh', 'patches/foo.patch'])
        self.assertEqual((config / 'patches' / 'foo.patch').read_text(), 'patch')
