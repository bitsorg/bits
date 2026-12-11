# Developing bits

For people who change bits itself: how to set up, where the code is, how to test and
how to contribute. Recipe authors want [Writing recipes](REFERENCE.md#12-writing-recipes);
how bits works inside is in the [Architecture overview](REFERENCE.md#9-architecture-overview).

## Setting up a development environment

```bash
git clone https://github.com/bitsorg/bits.git
cd bits

# Create and activate a virtual environment
python3 -m venv .venv
source .venv/bin/activate

# Install in editable mode with development extras
pip install -e '.[test,docs]'   # quotes needed in zsh
```

CI lints with ruff in check-only mode (`ruff check .`), configured under
`[tool.ruff]` in `pyproject.toml` and limited to real-bug rules (E9, F63, F7,
F82), unused imports (F401) unused variables (F841) and naming (N802, N803, N806, N812, N814, N815, N816). Run the same check before submitting a patch:

```bash
pip install ruff
ruff check .
```

Do not run `ruff format` or `ruff check --fix` on the tree: the hand-aligned
2-space style is kept on purpose, and `--fix` would strip deliberate
import-availability probes. `.flake8` and `.pylintrc` are still in the repository
but are not enforced by CI.

CI also checks the shell scripts (`build_template.sh`, the relocation scripts,
the `bits` wrapper) with ShellCheck, failing on errors only. Run the same check
with `tools/shellcheck.sh`; `tools/shellcheck.sh -S warning` shows the warnings too.

---

## Key source files

| Path | Purpose |
|------|---------|
| `bits` | Bash entry point; handles environment sub-commands, delegates build to `bitsBuild` |
| `bitsBuild` | Python entry point; calls `main()` of `src/bits/cli.py`, which dispatches all build sub-commands |
| `aliBuild` | Backward-compatible wrapper: sets the ALICE defaults and execs `bits` |
| `src/bits/args.py` | Argument parsing for all sub-commands |
| `src/bits/build/run.py` | Core build orchestration (~2 700 lines); `bits_build` |
| `src/bits/hashing.py` | Build-hash computation (`store_hashes`) and the hash-excluded recipe keys |
| `src/bits/recipes/` (`reader.py`, `packages.py`, `defaults.py`) | Recipe parsing (`parse_recipe`), dependency resolution (`get_package_list`), defaults loading and merging |
| `src/bits/arch.py`, `recipes/matchers.py`, `paths.py` | Architecture detection and effective arch; conditional `requires`/`patches:` matchers; recipe/defaults file lookup (`get_config_paths`) |
| `src/bits/utilities.py` | Small shared helpers (topological sort, version/tag resolution, `version_from`); re-exports `yaml_load` and `yaml_dump` of `recipes/reader.py` |
| `src/bits/recipes/repo_provider.py` | Iterative repository-provider discovery and caching |
| `src/bits/deps.py` | A package's dependency graph as data (`deps_graph`); `commands/deps.py` is `bits deps` (DOT/PDF via Graphviz, Makefile rules) |
| `bits_helpers/` (repository root) | The one name recipe repositories may import: `bits_helpers.utilities` with `yamlLoad` and `yamlDump`, the old names of `yaml_load` and `yaml_dump` (the generators of `cms.bits`). The package itself is `bits`, in `src/` |
| `src/bits/commands/` | One module per command: `bits NAME` is `commands/NAME.py`; `shared_options.py` holds the options several commands share. The commands of `cvmfs/` and `compliance/` are in those packages; `build` is `build/run.py`, `store`, `login` and `logout` are in `store/`, `overlay` in `overlay/` |
| `src/bits/commands/init.py` | `bits init` — writable development checkouts |
| `src/bits/commands/doctor/` (`command.py`, `checks.py`, `setup.py`) | `bits doctor` — system-requirements checking |
| `src/bits/commands/clean.py` | `bits clean` — stale artifact removal from temporary build area |
| `src/bits/cleanup.py` | `bits prune` — LRU + disk-pressure eviction from persistent workDir; sentinel management |
| `src/bits/publish.py` | What `bits publish` and `bits certify` share: publishing a build from its manifest to the store (tarballs, BOM). The commands are `commands/publish.py` (relocate a package and hand it to cvmfs-prepub) and `commands/certify.py` |
| `src/bits/trust/certify.py` | `bits sign` — merge BOMs, validate against the store, sign the common manifest |
| `src/bits/trust/signatures.py` | Manifest signing and verification, trust-key directories, key policy (`trusted_index`) |
| `src/bits/manifest.py` | Build manifest (`MANIFESTS/bits-manifest-*.json`) |
| `src/bits/store/gc.py` | `bits store gc` — reachability garbage collection of the S3 store |
| `src/bits/compliance/` (`audit.py`, `sbom.py`, `notice.py`) | `bits compliance`, `bits sbom` (CycloneDX / SPDX), NOTICE and source-offer generation |
| `src/bits/commands/verify.py` | `bits verify` — check a deployment against a build manifest |
| `src/bits/cvmfs/inspection.py` | `bits cvmfs` group — `platforms`/`show`/`summary`; dispatches `stage`/`publish`/`release` |
| `src/bits/cvmfs/publish.py` | `bits cvmfs publish` — place a build's packages, release view and merged view on CVMFS |
| `src/bits/cvmfs/modulefile_env.py` | What a release's bits modulefiles set, read without Tcl, for the merged view's `setup.sh` |
| `src/bits/commands/upgrade.py` | `bits upgrade`: new package versions set in the recipes |
| `src/bits/plan.py` | The build plan (`bits build`, `--dry-run`): per-package reuse and what is not needed |
| `src/bits/brew.py` | `bits brew` — macOS Brewfile from the recipes |
| `src/bits/overlay/lcg.py` | `bits overlay lcg` — LCG release view over a built closure |
| `src/bits/commands/use.py` | `bits use` — per-directory saved-argument profiles |
| `src/bits/build/scheduling/scheduler.py` | Multi-threaded parallel build scheduler |
| `src/bits/store/sync.py` | Remote binary store backends (HTTP, S3, Boto3, rsync; `cvmfs://` is rejected) |
| `src/bits/scm/git.py` | Git SCM wrapper |
| `src/bits/scm/sl.py` | Sapling (`sl`) SCM wrapper |
| `src/bits/build/workarea.py` | Source-checkout and reference-mirror management |
| `src/bits/build/download.py` | Tarball download helpers |
| `src/bits/log.py` | Logging and progress output |
| `src/bits/cmd.py` | Subprocess execution helpers; `DockerRunner` |
| `src/bits/build/scheduling/resource_manager.py` | Resource-aware build scheduling |
| `src/bits/templates/` | Example Jinja2 templates for the templating plugin (`bits build … --plugin templating < template`); the generated build script itself comes from `src/bits/build/scripts/build_template.sh` |
| `tests/` | Full test suite |
| `console-backend/` | The console's backend and the orchestrator (`console_backend/orch/`); its own tests are in `console-backend/tests` |
| `docs/` | MkDocs documentation source |

---

## Writing and running tests

Tests live in the `tests/` directory and use Python's built-in `unittest` framework.
They import the `bits` package: install the checkout once with `pip install -e .`,
or put `src` on the path as below. `pytest` finds `src` by itself.

tox and pytest (`tests/conftest.py`) run the tests with bits' own site configuration
and without CERN's git mirror and source stores; with plain unittest, set the same first:

```bash
export BITS_SITE_ISOLATED=1 BITS_SITE_DIR=$PWD/src/bits/etc/site.d \
       BITS_GIT_MIRROR= BITS_SOURCE_STORE= BITS_SOURCE_STORE_RESTRICTED= BITS_CRATES_REGISTRY=

# Run the full suite
PYTHONPATH=src python -m unittest discover -s tests -p "test_*.py" -v

# Run a single test file
PYTHONPATH=src python -m unittest tests/test_repo_provider.py -v

# Run a single test class or method
PYTHONPATH=src python -m unittest tests.test_build.BuildTestCase.test_hashing -v
```

If `pytest` is available:

```bash
pytest tests/ -v
tox -e py312   # one Python version on Linux (envlist: py38–py314)
tox -e darwin  # the macOS environment
# tox also runs bitsBuild integration commands that clone alidist from GitHub (needs network),
# build zlib and need Environment Modules; py311 also builds in Docker (ALICE's slc7 image)
```

The console backend has its own suite, which tox does not run:

```bash
pip install './console-backend[test]' -r requirements.txt
cd console-backend && PYTHONPATH=.:../src python -m unittest discover -s tests
```

CI also runs `tox -e check-readme` and ShellCheck.

### Test file overview

A selection of the main test files (`tests/` holds over 100):

| Test file | What it covers |
|-----------|---------------|
| `test_args.py` | CLI argument parsing (legacy tests) |
| `test_new_args.py` | New CLI arguments: `bits prune`/`cleanup` subparser; store/publish group renames; backward-compatibility assertions |
| `test_cleanup.py` | `src/bits/cleanup.py`: sentinel paths, LRU eviction, age-based eviction, disk-pressure mode, flock concurrency safety |
| `test_container_workdir.py` | `container_workDir` / `cachedTarball` path rewriting logic of `build/package.py` (a copy of it in the test); the three flag combinations; `re.escape()` correctness for paths with regex metacharacters |
| `test_always_on_providers.py` | `_parse_provider_url`, `_make_bits_providers_spec`, `load_always_on_providers` (BITS_PROVIDERS path, `always_load` scan, double-clone prevention, failure isolation) |
| `test_defaults_requires_provider.py` | `parse_defaults` propagating top-level `requires`; defaults-provider seed construction; provider discovery seeded from defaults requires; backward compatibility |
| `test_build.py` | `bits_build` integration, hash computation, build script generation |
| `test_clean.py` | Stale-artifact detection and removal |
| `test_cmd.py` | `DockerRunner` and subprocess helpers |
| `test_deps.py` | Dependency graph generation |
| `test_git.py` | Git SCM wrapper |
| `test_pkg_to_shell_id.py` | `pkg_to_shell_id` sanitisation (dots, dashes, `@`, `+`); `generate_initdotsh` export correctness for dot-in-package-name |
| `test_provider_staleness.py` | Mirror always refreshed when cache exists; upstream tag advances detected; `fetch_repos=False` respected on first run |
| `test_qualify_arch.py` | `compute_combined_arch`: legacy `qualify_arch` and new per-default `append_arch`; end-to-end through `effective_arch`, install path, and `init.sh` generation |
| `test_repo_provider.py` | Repository provider: `get_config_paths` absolute paths, `_add_to_bits_path`, `clone_or_update_provider` caching, iterative discovery, nested providers, provider commit recorded on specs but kept out of the build hash |
| `test_sync.py` | Remote store backends (requires `botocore` for S3 tests) |

### Guidelines for new tests

- Mock all network and filesystem side-effects; tests must pass offline.
- Place provider/SCM fixtures in `tempfile.mkdtemp()` directories cleaned up in `tearDown`.
- Use `unittest.mock.patch.object` to replace module-level functions (not `assertLogs` when the bits `LogFormatter` is active — patch `warning` directly instead).

---

## Contributing

### Workflow

- Before starting, open an issue at `https://github.com/bitsorg/bits/issues` describing the problem you are trying to solve, so effort isn't duplicated and the change has its reason on record.
- Fork the repository, create a feature branch from `dev`, and open a pull request against `dev` that references the issue when ready.
- All tests must pass (`tox -e py3XX` on Linux, `tox -e darwin` on macOS, and the console backend's own tests) before a PR is merged.
- The development branch is `dev`; `main` is the latest working version and is only moved forward to `dev` (see [CONTRIBUTING](https://github.com/bitsorg/bits/blob/main/CONTRIBUTING.md)).

### Code style

- Run `ruff check .` before pushing, as CI does (see [Setting up a development environment](#setting-up-a-development-environment)); keep the hand-aligned 2-space style.
- Write docstrings for all new public functions and classes.
- Keep the code Python 3.8 compatible (e.g. no `str.removeprefix`, no `ast.unparse`).
- Prefer small, focused commits; each commit should leave the test suite green.

### Which document to update

| What changed | Update |
|---|---|
| Installation, quick start, configuration, `bits enter/load/clean` usage | `docs/USERGUIDE.md` |
| The steps or output of a first build | `docs/TUTORIAL.md` |
| Practical how-to examples for common tasks | `docs/COOKBOOK.md` |
| CLI flags, recipe YAML fields, environment variables, architecture/store/Docker internals | `docs/REFERENCE.md` |
| End-to-end development-to-CVMFS workflow | `docs/WORKFLOWS.md` |
| A command, option or file renamed or removed | `docs/RENAMED.md` (not the page of the new name) |
| A new term | `docs/GLOSSARY.md` |
| A section added, renamed or moved | the links to it in `docs/TASKS.md` and `docs/FAQ.md`, and the `sources:` in `console-backend/chat-eval/cases.yaml` |
| How to develop, test or contribute to bits | `docs/DEVELOPING.md` (this file) |

When a change affects the public CLI (new flag, renamed option, changed default), also update the relevant entry in [§16 Command-Line Reference](REFERENCE.md#16-command-line-reference) and the short description in README.md.

### License

The project is licensed under the terms in `LICENSE.md`.
