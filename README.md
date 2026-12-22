# bits

bits builds large software stacks from recipes. It fetches the sources, works out the
order of the dependencies, builds packages in parallel, and reuses what was already
built: on your machine, or by your community's CI. The same command runs on a laptop
and in the CI that publishes to CVMFS.

- **Binary reuse** from a shared store, trusted through signed manifests.
- **CVMFS publishing**: each package is published once per platform; releases are views over them.
- **Supply chain**: reproducible tarballs, SBOMs (CycloneDX, SPDX), source checksums.

Documentation: [Your first build](docs/TUTORIAL.md) · [User Guide](docs/USERGUIDE.md) ·
[Find what you need](docs/TASKS.md) · [Cookbook](docs/COOKBOOK.md) ·
[FAQ](docs/FAQ.md) · [Reference](docs/REFERENCE.md)

## Installation

bits is on PyPI as `build-bits` (from 0.8.1; the name `bits` is another project's).
Install it as a command with [pipx](https://pipx.pypa.io/) (or `uv tool install build-bits`):

```bash
pipx install build-bits
bits version
```

It installs `bits`, `bitsBuild` and `aliBuild`. `pipx upgrade build-bits` updates it, and
`pipx install build-bits==0.8.1` takes a given release. Do not `pip install` it into an
environment shared with other packages: its Python package is `bits`, as is that of
PyPI's `bits`.

From the sources on GitHub, not bits' PyPI release (a release's source archive from 0.8.1 on):

```bash
pipx install git+https://github.com/bitsorg/bits.git@0.8.1   # a tag, branch or commit
pipx install https://github.com/bitsorg/bits/archive/refs/tags/0.8.1.tar.gz   # a release's source archive
```

To follow the development, or to change bits, run it from a git checkout instead:

```bash
git clone https://github.com/bitsorg/bits.git
cd bits
export PATH=$PWD:$PATH
python3 -m venv .venv
source .venv/bin/activate       # in every new shell
pip install -e .
```

bits needs Python 3.8+, git and patch (bits applies recipes' patches on this machine, also
for a container build). `bits enter` and `bits load` also need
[Environment Modules](https://modules.readthedocs.io/) (`modulecmd`); `bits doctor` says
when it is missing. A build needs one of:

- **docker or rootless podman** (recommended on Linux): bits builds in a builder image
  that has the compilers and system libraries. With podman and no `docker` command, add
  `--container-engine podman` or set `BITS_CONTAINER_ENGINE=podman`. See
  [Building in a container](docs/USERGUIDE.md#building-in-a-container).
- **the build tools and system libraries on this machine**. See
  [Building natively](docs/USERGUIDE.md#building-natively-what-to-install) for
  EL 8/9/10, Ubuntu and macOS.

`bits doctor` checks the machine and says what is missing.

## Quick Start

bits builds from a community's recipe repository. Clone one and work inside it:

```bash
git clone https://github.com/bitsorg/stacks.bits && cd stacks.bits

bits build --dry-run --docker --architecture x86_64-el9 --defaults gcc15::opt ROOT   # the plan
bits build           --docker --architecture x86_64-el9 --defaults gcc15::opt ROOT   # build it

bits enter ROOT/latest      # a shell with ROOT set up
root -b
exit
```

The dry run prints, per package, whether it comes from the store or is built.
`--architecture` names the platform to build for and `--defaults` the compiler and
build type. What the community's CI built is reused when you name one of its
platforms and build with `--docker`: see [Platforms](docs/USERGUIDE.md#platforms).
`bits use` saves these options for the directory, so later commands are just
`bits build ROOT`: see [Configuration](docs/USERGUIDE.md#4-configuration).

Other communities work the same way; each repository's README has its own commands:
[alice.bits](https://github.com/bitsorg/alice.bits),
[atlas.bits](https://github.com/bitsorg/atlas.bits),
[cms.bits](https://github.com/bitsorg/cms.bits),
[key4hep.bits](https://github.com/bitsorg/key4hep.bits),
[lhcb.bits](https://github.com/bitsorg/lhcb.bits),
[ship.bits](https://github.com/bitsorg/ship.bits).
ALICE's `aliBuild` workflow keeps working through the `aliBuild` wrapper.

## Basic Commands

`bits help` lists every command; `bits help COMMAND` prints one command's options.

| Command | Description |
|---------|-------------|
| `bits build <pkg>` | Build a package and its dependencies (`--dry-run` prints the plan). |
| `bits enter <pkg>/latest` | Open a shell with the package's environment. |
| `bits load <pkg>` | Print the commands that load it into this shell (use with `eval`). |
| `bits q [regex]` | List what is built. |
| `bits doctor [<pkg>]` | Check this machine, or a package's system requirements. |
| `bits deps <pkg> --outgraph deps.pdf` | Write the dependency graph as a PDF (needs Graphviz); `--outmake FILE` writes it as Makefile rules. |
| `bits use` | Save options for this directory, or show them. |
| `bits clean` | Remove temporary build directories. |
| `bits prune` | Remove packages not used recently, to free disk space. |

Publishing, certification, SBOMs, the binary store and CVMFS have their own commands:
[full command reference](docs/REFERENCE.md#16-command-line-reference).

## Writing a Recipe

A recipe is a file `<package>.sh` in a recipe repository: a YAML header, a line with
`---`, and the build script.

```yaml
package: mylib
version: "1.0"
source: https://github.com/example/mylib.git
tag: v1.0
requires:
  - zlib
---
"$SOURCEDIR"/configure --prefix="$INSTALLROOT"
make -j${JOBS:-1}
make install
```

The script runs in an empty build directory (`$BUILDDIR`); the sources are in
`$SOURCEDIR`. This recipe writes no modulefile, so `bits enter` and `bits load` do not
find the package: [bits-recipe-tools](docs/COOKBOOK.md#writing-recipes-with-bits-recipe-tools)
writes one.

See [Writing recipes](docs/REFERENCE.md#12-writing-recipes) and the
[recipe format](docs/REFERENCE.md#17-recipe-format-reference).

## From a laptop to CVMFS

A change follows one path: build and test locally, merge the recipe, and the
community's CI builds, certifies and publishes it. [Working with bits](docs/WORKFLOWS.md)
walks through it.

## Contributing

```bash
pip install -e .[test]
python -m unittest discover -s tests   # the unit tests
tox -e py312            # as CI runs them, for one Python (tox -e darwin on macOS); needs the network
```

Sign off your commits (`git commit -s`). See the
[Developing bits](docs/DEVELOPING.md).

## Acknowledgements

bits is a fork of [aliBuild](https://github.com/alisw/alibuild), the build tool of
the ALICE collaboration at CERN. The recipe format, the dependency resolution, the
build hashes, the remote binary store and the container builds all come from aliBuild,
and the first recipes from [alidist](https://github.com/alisw/alidist).

Parts of the code and of the documentation were written with the help of
[Claude](https://claude.ai), an AI model made by Anthropic. Every change is reviewed
and committed by the maintainers, who are responsible for it.

## Licensing

The bits ecosystem spans several repositories under two licenses, chosen by
provenance rather than preference.

### Why two licenses

`bits` and its recipe repositories descend from ALICE's **aliBuild** and
**alidist**, both licensed under **GPL-3.0**. Under the GPL's copyleft, these
derivative works must remain GPL-3.0-or-later.

The newer services written from scratch for the CVMFS publish chain — the Go
publisher (`cvmfs-bits` / cvmfs-prepub) and its deployment example
(`cvmfs-testbed`) — contain no aliBuild code, so they use the permissive
**Apache-2.0** license. Apache-2.0 is one-way compatible *into* GPL-licensed
combinations, so these components can still be combined with the GPL parts.

### Per-component licenses

| Component | License | SPDX identifier | Provenance |
|-----------|---------|-----------------|------------|
| `bits` (core) | GPL-3.0-or-later | `GPL-3.0-or-later` | derived from aliBuild |
| `common.bits`, `lcg.bits`, `stacks.bits` | GPL-3.0-or-later | `GPL-3.0-or-later` | recipes, derived from alidist |
| `bits-recipe-tools` | GPL-3.0-or-later | `GPL-3.0-or-later` | recipe helper snippets |
| `bits-providers` | GPL-3.0-or-later | `GPL-3.0-or-later` | provider/registry data |
| `bits-console` | GPL-3.0-or-later | `GPL-3.0-or-later` | web UI and backend |
| `cvmfs-bits` (cvmfs-prepub) | Apache-2.0 | `Apache-2.0` | bits/CVMFS pipeline  |
| `cvmfs-testbed` | Apache-2.0 | `Apache-2.0` | deployment example |

Each licensed source file carries an `SPDX-License-Identifier` header (the CLI
scripts and almost all Python modules in `bits`; Go in `cvmfs-bits`; JS, Python and config in
`bits-console`; shell/compose in `cvmfs-testbed`). Two deliberate exceptions
keep build hashes and generated output stable, and are governed by their
repository-level `LICENSE`/`COPYRIGHT` instead (`LICENSE.md` in `bits`):

- the `bits-recipe-tools` recipe snippets (sourced and hashed by bits); and
- the `bits` build harness sourced into per-package builds or copied into
  tarballs (`src/bits/build/scripts/build_template.sh`, `relocate-me.sh`,
  `relativize-configs.sh`, `view-list.sh`) and the Jinja scaffolding templates (`src/bits/templates/*.jnj`).

The recipe repositories (`lcg.bits`, `common.bits`, `stacks.bits`) and the
`bits-providers` data repository are likewise covered by their repository-level
`LICENSE`/`COPYRIGHT` only — recipes are content-addressed, so per-file headers
are omitted to keep their hashes stable.

### Copyright & contributions

Copyright (C) CERN and the bits
project contributors. Work produced by CERN personnel is owned by CERN; please
involve CERN Knowledge Transfer before changing any license.

Contributions are accepted under the **Developer Certificate of Origin (DCO)**:
sign off your commits with `git commit -s`.

