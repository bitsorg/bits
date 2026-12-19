# Glossary

The words bits uses, each in a sentence or two, with the section that explains it.
Two pairs are easy to mix up and come first.

## Easily confused

**Platform** and **architecture.** A *platform* is a CPU and an operating system:
`x86_64-el9`. An *architecture* is the platform plus what the defaults add, usually
the compiler and the build type: `x86_64-el9-gcc15-opt`. The option is called
`--architecture`, but what you pass to it is a platform; the architecture names the
directory the build is installed in, `sw/<architecture>/`.
See [Platforms](USERGUIDE.md#platforms).

**Defaults profile** and **`bits use` profile.** A *defaults profile* is a file
`defaults-<name>.sh` in a recipe repository that says how a stack is built (compiler,
versions, CVMFS layout); several are chained with `::`, as in `--defaults gcc15::opt`.
A *`bits use` profile* is your own saved command-line options for one directory, kept
in `.bitsuse`. See [Defaults profiles](REFERENCE.md#18-defaults-profiles) and
[Configuration](USERGUIDE.md#4-configuration).

## Recipes and repositories

**Recipe.** The file `<package>.sh` that describes one package: a YAML header
(version, source, dependencies) and a Bash script that builds it.
See [Recipe format](REFERENCE.md#17-recipe-format-reference).

**Recipe repository.** A git repository of recipes and defaults, named `<name>.bits`.
bits is run inside one.

**Community.** A group that builds its own stack (ALICE, ATLAS, Key4hep, …). Each
has a recipe repository with its settings and a few recipes of its own.

**Recipe pool.** A recipe repository shared by several communities, such as
`lcg.bits`. A community's repository names the pools it builds on.

**Provider.** A recipe that stands for a whole recipe repository
(`provides_repository: true`). When a build needs it, bits clones that repository and
searches it for recipes. The list of known providers is the *registry*,
[bits-providers](https://github.com/bitsorg/bits-providers).
See [Repository providers](REFERENCE.md#13-repository-provider-feature).

**Flavour.** A build-wide variable set with `--flavour NAME` (or `--set NAME=VALUE`)
that switches optional parts of recipes on or off. See [Flavours](REFERENCE.md#flavours).

**Package family.** An optional extra directory level between the architecture and
the package name. See [Package families](REFERENCE.md#package-families).

**Shared package.** A package that is the same on every platform (data, pure
Python), installed once under `sw/share/`.
See [Shared packages](REFERENCE.md#19-architecture-independent-shared-packages).

**System package.** A package taken from the machine instead of being built, when
its recipe allows it (`prefer_system`). `bits doctor <package>` reports which are
found.

**Development package.** A package built from a source checkout you made next to
the recipes, so that your changes are what gets built.

## Building and reuse

**Hash.** The identity of one build of a package, computed from its recipe, its
sources, the hashes of its dependencies and the build settings. Same hash, same
build: it is reused instead of rebuilt. See [How bits works](USERGUIDE.md#how-bits-works).

**Revision.** The suffix after a package's version in its install path (`1.0-1`).
A build that is uploaded to a store gets the next free number for that version; one
that is not gets `local1`, `local2`, ….

**Work directory.** Where bits keeps sources, builds, installations and tarballs:
`sw/` unless `--work-dir` says otherwise.
See [Work directory layout](REFERENCE.md#work-directory-layout).

**Builder image.** The container image of a platform, with its compilers and system
libraries. `--docker` builds inside it.

**Store.** A place holding the tarballs of built packages, usually an S3 bucket,
from which other builds download them (`--remote-store`, `--write-store`).
See [Remote stores](REFERENCE.md#21-remote-binary-store-backends).

**Overlay.** Packages already installed elsewhere, typically a release on CVMFS,
that a build uses instead of building them (`--reuse-from`).
See [Reusing deployed components](REFERENCE.md#relaxed-cvmfs-reuse).

**Module.** The Environment Modules file of a package, `etc/modulefiles/<package>` in its
installation, written by its recipe, usually through
[bits-recipe-tools](COOKBOOK.md#writing-recipes-with-bits-recipe-tools). `bits enter`
and `bits load` use it to set up `PATH` and the rest; `bits q` lists only packages that have one.
See [Managing environments](USERGUIDE.md#6-managing-environments).

## Trust and publishing

**Build manifest.** The JSON file each build writes under `sw/MANIFESTS/`: what was
built, from which recipes and sources, with which hashes.
See [Build manifest](REFERENCE.md#25-build-manifest).

**Signed manifest.** The list of builds a store vouches for. A package from a
store is reused only when a signed manifest lists it (or, for a build the store keeps
privately, its own signature); otherwise the dry run shows it as *build (unsigned)*.
`--no-require-signed-reuse` turns the check off.

**Certify** and **sign.** `bits certify` is what a user runs to have a build
approved and added to the signed manifest. `bits sign` does the signing itself in a
store that has no orchestrator.
See [Make a build trusted](USERGUIDE.md#make-a-build-trusted-bits-certify-vs-bits-sign).

**SBOM.** A software bill of materials of a build, in CycloneDX or SPDX format,
exported with `bits sbom`.

**Release view.** One merged tree (`bin/`, `lib/`, `include/`, …) over all packages
of a release, with a `setup.sh`, as published on CVMFS.

**bits-console.** The web interface from which a community's builds are started,
scheduled, certified and published. See [Working with bits](WORKFLOWS.md).

**Job** and **schedule.** In bits-console, a *job* is what a community builds without
anyone clicking: a package, its defaults and variants, on its platforms. Its
*schedules* say when: nightly at a time, on each commit to branches it follows (CI),
or publishing to its final destination. See
[Schedule nightly builds](WORKFLOWS.md#step-4--schedule-nightly-builds).

**Workflow** (formerly *pipeline*). In bits-console, jobs of one or several communities built as
one, step after step on each platform (e.g. Key4hep on LCG). The console calls a GitLab
pipeline a *build*. See [Run several communities' jobs as one workflow](WORKFLOWS.md#step-7--run-several-communities-jobs-as-one-workflow).

**prepub.** The service that receives packages from a build and publishes them to
CVMFS. See [CVMFS publishing](REFERENCE.md#26-cvmfs-publishing-pipeline).

**Site configuration.** Files `site.d/NN-<name>.yaml` with an installation's stores,
images and console. See [Where defaults come from](USERGUIDE.md#where-defaults-come-from).

For commands whose names are easy to mix up, see
[Confusing command pairs](REFERENCE.md#confusing-command-pairs).
