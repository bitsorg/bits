# Frequently asked questions

Short answers, each with a link to where the docs explain it in full, grouped by what
you are doing. [Find what you need](TASKS.md) lists the common tasks. The help chat in
bits-console and the phone app answers from the same docs.

## Contents

- [Installing bits and checking your machine](#installing-bits-and-checking-your-machine)
- [Platforms and architectures](#platforms-and-architectures)
- [Saving settings](#saving-settings)
- [Building](#building)
- [Using what you built](#using-what-you-built)
- [Writing recipes](#writing-recipes)
- [Defaults profiles and recipe repositories](#defaults-profiles-and-recipe-repositories)
- [Binary stores and trust](#binary-stores-and-trust)
- [CVMFS](#cvmfs)
- [The console, nightly builds and CI](#the-console-nightly-builds-and-ci)
- [Communities](#communities)
- [Contributing to bits](#contributing-to-bits)

## Installing bits and checking your machine

### How do I install bits?

From PyPI, where it is `build-bits` (from 0.8.1): `pipx install build-bits` (or `uv tool install build-bits`), and `pipx upgrade build-bits` to update it. Not with `pip install` into an environment shared with other packages: its Python package is `bits`, as is that of PyPI's `bits`, another project. From the sources on GitHub: `pipx install git+https://github.com/bitsorg/bits.git@0.8.1` (a tag, branch or commit), or a release's source archive, `pipx install https://github.com/bitsorg/bits/archive/refs/tags/0.8.1.tar.gz` (from 0.8.1 on). To follow the development, run it from a git checkout: `git clone https://github.com/bitsorg/bits.git`, `cd bits`, add it to your PATH with `export PATH=$PWD:$PATH`, create and activate a virtual environment (`python3 -m venv .venv && source .venv/bin/activate`) and run `pip install -e .`. Activate the venv in every new shell; recent distributions refuse a system-wide pip install.

See: [Installing Bits](USERGUIDE.md#installing-bits), [Installation](https://github.com/bitsorg/bits#installation).

### What do I need installed to use bits?

bits itself needs Python 3.8+, git and patch (it applies recipes' patches on the host, also for a container build). What a build needs depends on where it runs: in a container (`bits build --docker`, recommended on Linux) the host needs docker or rootless podman and the builder image brings compilers, build tools and system libraries; for a native build the host must have the build tools and system `-devel` libraries the recipes expect. `bits doctor` checks either setup.

See: [2. Installation & Prerequisites](USERGUIDE.md#2-installation--prerequisites), [Installation](https://github.com/bitsorg/bits#installation).

### Should I build with --docker or natively on my Linux box?

Building in a container with `--docker` is recommended on Linux. Outside ALICE, only a container build reuses what the community's CI built; a native build hashes differently and builds everything. A native build is possible if you install the system packages the recipes expect.

See: [2. Installation & Prerequisites](USERGUIDE.md#2-installation--prerequisites), [Finding a platform with pre-built binaries](USERGUIDE.md#finding-a-platform-with-pre-built-binaries).

### Can I use rootless podman instead of docker for --docker builds? Do I still need gcc on the host?

Yes: the host needs docker, or podman run by your user (`podman-docker` provides the `docker` command); bits adapts its container options to rootless podman and `bits doctor` says which cgroup controllers to delegate. No compiler or `-devel` packages are needed on the host for a container build.

See: [Building in a container](USERGUIDE.md#building-in-a-container).

### What do I need to install on AlmaLinux 9 to build natively?

Install `dnf-plugins-core` and `epel-release`, enable CRB with `sudo dnf config-manager --set-enabled crb` (on 8 it is `powertools`), then install the long `dnf install` list in the guide (build tools such as bison, flex, make, gcc, gcc-c++, gcc-gfortran, environment-modules, git, plus `-devel` libraries such as krb5-devel, openssl-devel and the X11/GL ones). On RHEL itself, enable `codeready-builder-for-rhel-N-$(arch)-rpms` with `subscription-manager` and install EPEL from its release RPM. The lists are those the builder images are made from, so installing them makes the host match its platform's image.

See: [Building natively: what to install](USERGUIDE.md#building-natively-what-to-install).

### Ubuntu 24.04 native build - which apt packages?

Run `sudo apt-get update` and then the `sudo apt-get install -y --no-install-recommends ...` list from the guide (build tools such as bison, flex, make, gcc, g++, gfortran, environment-modules, git, curl, python3-venv and `-dev` libraries such as libkrb5-dev, uuid-dev, libssl-dev and the X11/GL ones). Also install `linux-tools-generic` for perf, which some recipes check for. The same list applies to Ubuntu 22.04, 24.04 and 26.04.

See: [Building natively: what to install](USERGUIDE.md#building-natively-what-to-install).

### How do I build on my Mac? The first bits build just wrote a Brewfile and stopped.

On macOS (Intel or Apple silicon) there is no container build: install the Xcode command-line tools (`xcode-select --install`) and `brew install modules gnu-tar`. The first `bits build ROOT` writes `sw/<arch>/Brewfile` and stops; install the listed formulae with `brew bundle --file sw/<arch>/Brewfile` and run `bits build ROOT` again. Alternatively `bits build --brew ROOT` installs missing formulae on demand, and `bits brew` writes the Brewfile without resolving a build.

See: [Building natively: what to install](USERGUIDE.md#building-natively-what-to-install).

### Can I use bits without installing it, straight from CVMFS?

Yes: run `/cvmfs/bits.cern.ch/bits/bin/bits`, which brings its own Python, Tcl and Environment Modules runtime. Given a community (`--community key4hep`, `BITS_COMMUNITY=LHCB`, or a link named e.g. `bits-key4hep`) it builds with that community's recipes and reuses what the community has published on CVMFS. It runs on glibc Linux: el8 and later on x86_64, el9 and later on aarch64, and current Ubuntu, but not on musl systems such as Alpine.

See: [bits.bits](https://github.com/bitsorg/bits.bits/blob/main/README.md#bitsbits), [Building and publishing](https://github.com/bitsorg/bits.bits/blob/main/README.md#building-and-publishing).

### What does bits doctor check?

Also asked as: *How do I check my machine is set up to run bits?*

With no package, `bits doctor` checks that this machine is set up to run bits: Python modules, git, patch and a compiler (only a warning when missing: a container build needs none), docker or rootless podman, disk and stores, and says how to install what is missing; it also lists the site configuration files in effect. `bits doctor <package>` checks that package's system requirements, and `bits doctor --runner` validates a full CI build-runner environment (Docker, podman, QEMU binfmt, CVMFS mounts, disk, store, prepub).

See: [bits doctor](REFERENCE.md#bits-doctor), [Building natively: what to install](USERGUIDE.md#building-natively-what-to-install), [Where defaults come from](USERGUIDE.md#where-defaults-come-from), [bits doctor](REFERENCE.md#bits-doctor).

### bits says a Python module is missing. How do I install it?

Also asked as: *ModuleNotFoundError: No module named 'yaml'*

Run what bits prints: it fits how bits was installed. With pipx, `pipx reinstall build-bits` (with uv, `uv tool upgrade --reinstall build-bits`) installs its requirements again. In a virtual environment (a checkout's `.venv`, say), install them with that environment's pip, `python -m pip install -r requirements.txt` in a checkout. A Python the system manages (Ubuntu 24.04, Debian 12) refuses `pip install`, also with `--user`: install the module's system package (`apt install python3-qrcode`, say), or bits with pipx or in a virtual environment. Then run `bits doctor`.

See: [Installation](https://github.com/bitsorg/bits#installation), [bits doctor](REFERENCE.md#bits-doctor).

### Build stops before starting and complains about a missing system requirement

When a recipe's system requirement is missing, bits stops before building and lists it. Run `bits doctor <package>` to see that package's system requirements with each recipe's install hint, and install the native packages listed in the guide for your platform. Building with `--docker` avoids the need for host `-devel` packages.

See: [Building natively: what to install](USERGUIDE.md#building-natively-what-to-install), [Building in a container](USERGUIDE.md#building-in-a-container).

### bits doctor --runner fails on my workstation because there's no Docker daemon

`--runner` mode is meant for CI build hosts: a missing Docker daemon is a FAIL there, and it does not check Python modules, and of a write store only that it answers or has credentials, not that its bucket is accessible. On a workstation use setup mode, i.e. `bits doctor` without `--runner`.

See: [bits doctor](REFERENCE.md#bits-doctor).

## Platforms and architectures

### Which platforms does bits support?

Supported means three things. bits runs on RHEL/AlmaLinux/Rocky (any version) on x86-64, aarch64 and ppc64le, Ubuntu, Debian and Fedora on x86-64, and macOS on Intel and Apple silicon. Builder images exist for `x86_64-el8`, `x86_64-el9`, `x86_64-el10`, `aarch64-el9`, `x86_64-ubuntu2204`, `x86_64-ubuntu2404` and `x86_64-ubuntu2604`. Pre-built binaries exist for the platforms a community builds: all seven for LCG, CMS, Key4hep, LHCb and SHiP, the four EL ones for ATLAS, and five under its own names for ALICE.

See: [Platforms](USERGUIDE.md#platforms).

### Does bits work on Debian?

bits runs on Debian on x86-64, but Debian is not a builder platform. The Ubuntu package list mostly applies (perf is `linux-perf` there), and nothing pre-built is reused, so everything is built.

See: [Building natively: what to install](USERGUIDE.md#building-natively-what-to-install), [Platforms](USERGUIDE.md#platforms).

### Does bits work on Windows, and can recipes fetch sources from SVN or Mercurial?

No. bits runs on Linux and macOS (Intel and Apple Silicon) only, and version-controlled sources must come from Git or Sapling. Plain archives can still be downloaded through a recipe's `sources:` list (HTTP(S), FTP(S) or local `file:` URLs).

See: [Current limitations](REFERENCE.md#current-limitations).

### What should I pass to --architecture?

Name the platform (CPU and OS) the community's CI builds: `x86_64-el8`, `x86_64-el9`, `x86_64-el10`, `aarch64-el9`, `x86_64-ubuntu2204`, `x86_64-ubuntu2404` or `x86_64-ubuntu2604` (a community may build fewer; ALICE uses older names such as `slc9_x86-64`). To run the result on this machine, pick the one matching its OS and CPU; the compiler and build type come from `--defaults`. The community's console Build dialog or `platforms:` in its `ui-config.yaml` lists its platforms.

See: [Platforms](USERGUIDE.md#platforms), [Finding a platform with pre-built binaries](USERGUIDE.md#finding-a-platform-with-pre-built-binaries).

### bits architecture says slc9_x86-64 and my build rebuilds everything from scratch, why?

`slc9_x86-64` (and `ubuntu2404_x86-64` on Ubuntu 24.04) is ALICE's name for the machine, which bits detects only under the `aliBuild` wrapper, or with `BITS_LEGACY_ARCH=1` in the environment; otherwise it detects the platform name, `x86_64-el9`. ALICE's names are not the other communities' CI platforms, so a build under them reuses nothing their CI built. Unset `BITS_LEGACY_ARCH` and build with `--docker --architecture x86_64-el9` and the community's defaults.

See: [Platforms](USERGUIDE.md#platforms).

### I passed --architecture x86_64-el9 but stuff ends up in sw/x86_64-el9-gcc15-opt, is that right?

Yes. A build adds its compiler and build type from the defaults (`append_arch`) to the platform name, so `--architecture x86_64-el9 --defaults gcc15::opt` installs under `sw/x86_64-el9-gcc15-opt/`. That full architecture names the directory everything is installed in.

See: [Platforms](USERGUIDE.md#platforms), [How bits works](USERGUIDE.md#how-bits-works).

### I built with --architecture x86_64-el9 on my Ubuntu machine. Can I run it here?

What is built runs where its platform runs: an `x86_64-el9` build made on an Ubuntu host is for EL9 machines, and you `bits enter` it on an EL9 host. To run the result on this machine, build for the platform matching its OS and CPU.

See: [Building in a container](USERGUIDE.md#building-in-a-container).

### Can I build aarch64 packages on my x86-64 machine?

Also asked as: *Can I build aarch64 packages on my x86 laptop?*; *Can I build an aarch64 version on my x86 machine?*

Yes, with `--docker` and QEMU user-mode emulation. Register the QEMU binfmt handlers once on the host (e.g. `docker run --rm --privileged multiarch/qemu-user-static --reset -p yes`), then run e.g. `bits build MyAnalysis -a aarch64-el9 --docker`; bits injects the matching `--platform` automatically. Expect roughly 20-50 % of native speed, so it suits small analysis packages and validation builds, not full stacks like ROOT or Geant4.

See: [22.2 Cross-compilation via QEMU](REFERENCE.md#222-cross-compilation-via-qemu), [Automatic platform injection](REFERENCE.md#automatic-platform-injection), [Performance expectations](REFERENCE.md#performance-expectations), [Building in a container](USERGUIDE.md#building-in-a-container), [Build for a different OS or architecture (Docker)](COOKBOOK.md#build-for-a-different-os-or-architecture-docker).

### bits build --docker on an EL9 host tries to pull an x86_64-slc9 image that doesn't exist. What's going on?

Also asked as: *ALICE build with --docker fails pulling gitlab-registry.cern.ch/bits/containers/x86_64-slc9*

Without `--docker-image`, the image name is derived from the architecture (OS, CPU and any `cuda` part). ALICE's name for an EL9 host, `slc9_x86-64` (detected under the `aliBuild` wrapper), asks for `x86_64-slc9`, which bits-containers does not publish; it publishes `x86_64-el8/el9/el10`, `aarch64-el9` and `x86_64-ubuntu2204/2404/2604`. Use an architecture whose image exists (e.g. `x86_64-el9`) or pass `--docker-image` explicitly. ALICE builds under the `slc9_x86-64` names in its own images: use the `aliBuild` wrapper, which picks them, or `--docker-image registry.cern.ch/alisw/slc9-builder`.

See: [22. Docker Support](REFERENCE.md#22-docker-support), [Platforms](USERGUIDE.md#platforms).

## Saving settings

### I'm tired of typing --docker --architecture ... on every command. Is there a config file?

Record the options once per directory with `bits use`: the platform and the defaults without a section name, e.g. `bits use --architecture x86_64-el9 --defaults gcc15::opt`, go to `[common]`, applied to every architecture-aware command (`bits q` and `bits enter` use them to find the tree the build installed into); `bits use build --docker` saves options for `bits build` only. The profile is saved in `./.bitsuse` and inserted before your own arguments, so an explicit flag still wins. Each `bits use SECTION ...` replaces that whole section, `bits use` alone shows the active profile and `bits use --clear [SECTION]` removes it.

See: [4. Configuration](USERGUIDE.md#4-configuration), [Finding a platform with pre-built binaries](USERGUIDE.md#finding-a-platform-with-pre-built-binaries).

### I'm tired of passing --remote-store on every build. Can I save it?

Also asked as: *How do I stop typing --remote-store on every build?*

Yes, record it once inside your community repository, e.g. `bits use build --remote-store https://store.example.com/store --write-store b3://mybucket/store`; every later `bits build` from that directory picks it up. The settings go into the profile's `[build]` section (`./.bitsuse`, or a record under `~/.bits/use/` when the directory is not writeable or not owned by you), and `bits use` with no arguments shows what is saved. `bits init --remote-store URL` with no PACKAGE saves the same way. Flags you give explicitly on a later command still win.

See: [Set up a project with a persistent binary store](COOKBOOK.md#set-up-a-project-with-a-persistent-binary-store), [Config mode — record persistent settings with `bits use`](REFERENCE.md#config-mode--record-persistent-settings-with-bits-use).

### My .bitsuse file seems to be ignored

A local `.bitsuse` is only honoured when it is owned by you; otherwise the record under `~/.bits/use/` is used. That record is also where the profile goes when the current directory is not writeable or not owned by you. Run `bits use` to show the active profile and where it lives.

See: [4. Configuration](USERGUIDE.md#4-configuration).

### My ~/.bitsrc settings are being ignored

Also asked as: *My old .bitsrc settings stopped working after upgrading*

`bits.rc` has been retired: `bits.rc`, `.bitsrc` and `~/.bitsrc` are no longer read, and mostly not needed. A community's settings are in the `system:` section of its `defaults-release.sh`; your own options for a directory are saved in a `bits use` profile; a few global settings can also come from environment variables such as `$BITS_WORK_DIR`, `$BITS_REPO_DIR` (config dir), `$BITS_COMMUNITY` and `$BITS_PATH`.

See: [Config mode — record persistent settings with `bits use`](REFERENCE.md#config-mode--record-persistent-settings-with-bits-use), [4. Configuration](USERGUIDE.md#4-configuration), [Renamed and removed](RENAMED.md#environment-files-and-recipe-fields).

### Which wins, the command line, bits use, environment variables or site config?

A setting is taken from the first that gives it: the command line, the `bits use` profile, the environment, the community's defaults (`system:` block of `defaults-*.sh`), the site configuration (`NN-<name>.yaml`), then bits' own `00-bits.yaml`. The exception is `$BITS_PATH`, which when set overrides `--search-path`.

See: [Where defaults come from](USERGUIDE.md#where-defaults-come-from).

### bits -a slc9_x86-64 build ROOT doesn't pick up my architecture, why?

A command's own options come after the command: write `bits build -a ARCH PKG`, not `bits -a ARCH build PKG`. Options such as `--community NAME` are the exception and go first, before the command.

See: [16. Command-Line Reference](REFERENCE.md#16-command-line-reference).

### How do I see the options of just one bits command?

Run `bits help COMMAND`, which is the same as `bits COMMAND --help` (e.g. `bits help cvmfs stage`). `bits help` or `bits -h` on its own lists all commands by group.

See: [16. Command-Line Reference](REFERENCE.md#16-command-line-reference).

### We're not at CERN. How do I point bits at our own S3 store and console?

Also asked as: *We're not at CERN. How do I stop bits using CERN's stores and console?*

CERN's values live in the site file `10-CERN.yaml`, in the `site.d/` shipped in bits' package (`src/bits/etc/site.d/`). bits reads one site directory, the first that exists of `$BITS_SITE_DIR`, `~/.bits/site.d`, `/etc/bits/site.d` and the shipped one: copy the shipped `site.d/` to `/etc/bits/site.d/` without `10-CERN.yaml` and add a file of your own, e.g. `10-mylab.yaml` with `store:` (`read`, `operations`, `s3_endpoint`) and `console:` (`backend_url`) keys. A host overrides single keys in a later file of that directory (`50-...`). A person's `~/.bits/site.d` is read *instead of* the host's, so it must be a complete copy (with `00-bits.yaml`) plus the person's own `90-...` file. `bits doctor` lists the files in effect.

See: [Where defaults come from](USERGUIDE.md#where-defaults-come-from), [Site configuration](REFERENCE.md#site-configuration).

## Building

### What are the steps for a first build of ROOT?

Inside the community repository, run `bits doctor`, then `bits build --dry-run --docker --architecture x86_64-el9 --defaults gcc15::opt ROOT` and `bits build --docker --architecture x86_64-el9 --defaults gcc15::opt ROOT`, which in a container on the CI's platform reuses what the CI built. Natively, with the system packages installed, use `bits doctor --defaults gcc15 ROOT` and `bits build --defaults gcc15 ROOT`. Then `bits enter ROOT/latest`, run `root -b`, and `exit`; after a `--docker` build do that on an EL9 host or inside the builder image, since the build is for the container's system, not the host's.

See: [2. Check, then build](USERGUIDE.md#2-check-then-build).

### I ran bits build ROOT in my home directory and it just stops. What am I missing?

bits always builds from a community recipe repository and uses the current directory as its recipe directory; in a directory without recipes a build stops. Clone your community's repository and run bits inside it, e.g. `git clone https://github.com/bitsorg/stacks.bits && cd stacks.bits`, or `bits init stacks.bits && cd stacks.bits` to resolve it in the bits-providers registry. Community repositories are `stacks.bits`, `alice.bits`, `atlas.bits`, `cms.bits`, `key4hep.bits`, `lhcb.bits` and `ship.bits`.

See: [1. Check out your community's recipe repository](USERGUIDE.md#1-check-out-your-communitys-recipe-repository).

### How do I build the full alice software stack on my laptop?

Clone the community recipe repository and build from inside it: `git clone https://github.com/bitsorg/alice.bits.git`, `cd alice.bits`, then `bits build ROOT`, which resolves the dependency graph and builds everything. Afterwards `bits enter ROOT/latest` opens a sub-shell with the environment loaded.

See: [Phase 1 — Local setup from shared recipes](WORKFLOWS.md#phase-1--local-setup-from-shared-recipes).

### How do I see which packages will be downloaded and which built, before building?

Also asked as: *Can I see what bits build is going to do before it starts compiling?*; *Can I see what bits is going to rebuild before actually starting a build?*

Run a dry run with the same options as the build, in the recipe repository, e.g. `bits build --dry-run --docker --architecture x86_64-el9 --defaults gcc15::opt ROOT`. It computes every hash and prints per package installed, local tarball, from store, from overlay, or build, followed by a summary. No package tarball or source archive is downloaded, nothing is installed and no build manifest is written; the git mirrors are cloned or fetched as for a build (add `--no-fetch-repos` to use them as they are). With `--docker` it needs docker and pulls the builder image the first time, to read its fingerprint. `bits status PACKAGE` also shows what `bits build` would do for each package without building.

See: [Previewing a build: `--dry-run`](USERGUIDE.md#previewing-a-build---dry-run), [Finding a platform with pre-built binaries](USERGUIDE.md#finding-a-platform-with-pre-built-binaries), [16. Command-Line Reference](REFERENCE.md#16-command-line-reference), [bits status](REFERENCE.md#bits-status), [Preview what will rebuild](WORKFLOWS.md#preview-what-will-rebuild).

### Dry run shows "build (unsigned)" for packages that are in the store - why won't it reuse them?

Remote reuse is fail-closed: a tarball from a remote store is only reused when a verified signed manifest vouches for it, and `build (unsigned)` means the package is in the store but no signed manifest does. `--no-require-signed-reuse` turns this off, e.g. to bootstrap a new store. Local and CVMFS artifacts are unaffected.

See: [Sharing binaries through a store](USERGUIDE.md#sharing-binaries-through-a-store), [Previewing a build: `--dry-run`](USERGUIDE.md#previewing-a-build---dry-run).

### bits status reports hash_unknown for some packages

`hash_unknown` means the hash could not be computed: an error while hashing, which a warning after the table names (run with `--debug` to see it). A missing mirror does not give it: with `--no-fetch-repos` a package without a mirror is hashed by its tag or branch name, right for a tag but, for a branch, not the commit a build would use. Run `bits status` without `--no-fetch-repos` to fetch the mirrors first (it needs network access).

See: [bits status](REFERENCE.md#bits-status).

### bits status says every package will be built from source, but my --docker build reuses them

Give `bits status` the same `--docker` / `--docker-image IMAGE` as the build: system packages are then checked in the image and `own_hash` packages (the toolchain) hash its container fingerprint; without it every package is built. To see tarballs that are only in the remote store (`from_remote_store`), add `--check-store` with `--remote-store URL`, which is only consulted with `--check-store`.

See: [bits status](REFERENCE.md#bits-status).

### How does bits decide whether a package needs rebuilding?

Every package gets a hash computed from its recipe, its sources, the hashes of the packages it needs and the build settings. A package whose hash was built before is taken, not rebuilt: from your `sw/`, from a binary store, or, when asked with `--reuse-from`, from what is already published on CVMFS. Change one recipe and only that package and what depends on it are rebuilt.

See: [How bits works](USERGUIDE.md#how-bits-works).

### What decides the package hash? I changed something small and the whole thing rebuilt.

The hash is a 40-character SHA-1 of the recipe text (comments stripped), package name, version and family, the source commit, `sources:` and patches, `env`/path settings, hooks, and the hashes of its dependencies (on macOS also the relocation paths). Changing anything in this set gives a new hash and therefore a new cache entry, and because dependency hashes are included, a change to a dependency changes the hashes of the packages that depend on it.

See: [Content-addressable tarball layout](REFERENCE.md#content-addressable-tarball-layout).

### How can I see why a package was built from source instead of being taken from the store?

At the end of a build bits prints a reuse summary from the build manifest: how many packages were already installed, taken from the store and built, and the built ones by name with the reason. The same reason is stored per package in the manifest field `rebuilt_because` (for example `store tarball not certified`), when it is known.

To see why its hash is not the one of an earlier build, run `bits status --why PACKAGE` with the build's options, and `--against ROOT` for a deployment (e.g. a nightly's CVMFS `Packages/`). It names the input that changed (recipe, version, sources, patches, environment, `BUILD_EPOCH`, a dependency), follows a changed dependency down to where the change started, and lists the commits to a recipe that changed.

See: [25. Build Manifest](REFERENCE.md#25-build-manifest), [What is recorded](REFERENCE.md#what-is-recorded), [bits status](REFERENCE.md#bits-status).

### bits builds my packages one after another, how do I build several at once?

Also asked as: *Which option builds several packages at the same time?*; *How to build several packages in parallel?*

Use the built-in scheduler, e.g. `bits build --parallel 4 --jobs 8 my_large_stack` builds up to 4 packages at a time sharing 8 compile jobs, and the final top-level package gets all 8 (memory permitting). `--parallel` on its own uses 4, and without it the build is serial (`--builders` is a kept alias). To avoid running out of memory, declare per-package CPU and memory budgets with `--resources <file>` or reuse a previous run's statistics with `--auto-resources`.

See: [Speed up large builds](COOKBOOK.md#speed-up-large-builds), [Build memory-hungry packages without exhausting RAM](COOKBOOK.md#build-memory-hungry-packages-without-exhausting-ram), [bits build](REFERENCE.md#bits-build), [Building several packages at once](USERGUIDE.md#building-several-packages-at-once), [Common options](USERGUIDE.md#common-options).

### Why is $JOBS so much lower than my core count when I build with --parallel?

bits caps `$JOBS` so concurrent builders don't oversubscribe the machine: at `ceil(requested × oversubscribe ÷ builders)` for CPU, and by memory (available memory split across builders, times `mem_utilisation`, divided by `mem_per_job`, which defaults to 2 GiB via `mem_per_job_default`). The result is at least 1. The final top-level package is exempt from the CPU split by default for `--parallel > 1`.

See: [Memory-aware parallelism](REFERENCE.md#memory-aware-parallelism).

### Which packages took longest or used most memory in my last parallel build?

Run `bits stats`; it summarises the data recorded with `--resource-monitoring` (on by default for `--parallel > 1`). Recording needs the Python module `psutil`, which bits does not install: `pipx inject build-bits psutil` (in a virtual environment, `pip install psutil`). Without it bits warns `Unable to use psutil. Disabling resource monitoring` and `bits stats` has nothing to show. `--sort time|rss|cpu` sorts by wall time, peak memory or peak CPU, `--top N` sets the number of packages (default 10), and `--package NAME` shows one package's timeline.

See: [bits stats](REFERENCE.md#bits-stats).

### How do I build in docker with my own image?

Use `bits build --docker-image IMAGE ...`, which implies `--docker`; without it the image is derived from the architecture and registry. Extra `docker run` arguments go in `--docker-extra-args ARGS` (bits adds, unless given, `--network=host` and `--cpuset-cpus=<host CPUs>`), and `-v VOLUME` mounts an additional volume (repeatable).

See: [bits build](REFERENCE.md#bits-build).

### Fetching a git repo over SSH fails inside the --docker build. Are my SSH keys available in the container?

No: `~/.ssh` is not mounted into the container. But a recipe's `source:` repository is cloned by bits on the host, with your keys, before the container starts; only git commands in the recipe body run in the container. So declare the repository as `source:` rather than cloning it in the body. bits mounts the work directory (with `SOURCES/` read-only), the recipe directory (read-only), the bits installation and any `-v` volumes, plus `/cvmfs` read-only when `--reuse-from` is used.

See: [22. Docker Support](REFERENCE.md#22-docker-support).

### I'm on a laptop with no network. Will bits build still work?

By default (`-u`, `--fetch-repos`) bits fetches the source mirrors, but a mirror that cannot be fetched is used as it is, with a warning. An `http(s)://` or `b3://` read store that does not answer is noticed once at the start and the build goes on without it, with a warning (not when a write store is set). `--no-fetch-repos` skips fetching so a branch builds the commit its mirror already has (missing mirrors are still cloned), and `--no-remote-store` disables the default remote store.

See: [bits build](REFERENCE.md#bits-build).

### What does --flavour do, e.g. --flavour cuda?

Also asked as: *How do I switch on a flavour for a build?*

A flavour tunes a single build without editing defaults files: `--flavour NAME` (aliases `--flavor`, `--set`) sets it to `true`, `NAME=VALUE` to that value, `!NAME` to `false` (repeatable, comma-separated). It is merged into the defaults `variables:` (so `(?NAME)` matchers see it) and into `env:` (exported as `$NAME` in every recipe's build and part of the package hash), unless the variable is declared `export: false`. Flavours are global to the build and changing one re-hashes the affected packages, triggering a rebuild.

See: [Flavours](REFERENCE.md#flavours), [bits build](REFERENCE.md#bits-build).

### Why do my packages get revisions like local1 instead of 1?

Also asked as: *Why are my packages installed as version-local1 instead of version-1?*

Builds without a write store, and development packages (`bits init`), get `local` revisions (`local1`, `local2`, …). They are never uploaded, so in-progress work cannot reach the shared cache. With a write store, a new hash gets the next free integer revision. Setting `force_revision` bypasses this.

See: [Revision numbering](REFERENCE.md#revision-numbering), [Risks and caveats](REFERENCE.md#risks-and-caveats), [Package identity](REFERENCE.md#package-identity).

### BUILD FAILED for my package - where's the log and how do I debug it?

The BUILD FAILED message includes an Error excerpt (the matched error lines plus the tail of the log) and prints the path of the build directory, which is kept after a failure. There you find the full `log` (e.g. `sw/BUILD/my_package-latest/log`); the build itself runs in its `my_package/` subdirectory, where you can re-run the failing command by hand. Re-run with `bits build --debug my_package` for more verbose bits output. If the build stopped before its recipe started (unpacking a dependency, loading its environment), the Log File reads `none: the build stopped before its recipe started` and the message shows what bits' build script printed; a `log` left in the build directory is from an earlier build. The `Arguments:` line lists a selection of the effective arguments, not the command typed: one `--defaults` per profile, the full architecture, and under `--disable` the defaults' `disable:` entries and the packages taken from the system; `--set`, `--docker-image` and `--config-dir` are not shown.

See: [Debug a failed build](COOKBOOK.md#debug-a-failed-build), [Error handling in recipes — how failures are detected](COOKBOOK.md#error-handling-in-recipes--how-failures-are-detected).

### After a successful build the BUILD directory and its log are gone. How do I keep them?

`BUILD/` directories are removed after a successful build unless `--no-auto-cleanup` is given, so run `bits build --no-auto-cleanup ...`. Development packages from `bits init` keep theirs anyway.

See: [bits build](REFERENCE.md#bits-build), [Work Directory Layout](REFERENCE.md#work-directory-layout).

### How do I get an editable checkout of a package's source to develop on?

Inside the recipe repository run `bits init -c . PACKAGE[@VERSION]` (several comma-separated; from its parent directory, `bits init -c alice.bits PACKAGE`, or with the `-c` saved by `bits use`): it clones the upstream source repository into a writable local directory, `<devel-prefix>/PACKAGE` (`-z` / `--devel-prefix`, default `.`). Without `-c` or a saved one, `bits init` takes the recipes from `./alidist` and, when that is missing, clones ALICE's `alisw/alidist` there (it says so). A `bits build` run in that same directory then uses the checkout as the package's source.

See: [Clone mode — create a writable source checkout](REFERENCE.md#clone-mode--create-a-writable-source-checkout), [Develop two packages of a stack together](COOKBOOK.md#develop-two-packages-of-a-stack-together).

### I cloned mylib next to my alice.bits checkout. What flag tells bits build to use my local copy?

None is needed, but the checkout must be in the directory bits runs in: `bits build` takes every sub-directory of the current directory (after `-C`) that is named exactly as a package in the build as that package's source instead of the upstream remote; there is no flag to pass, no environment variable to set and no copy of the recipe to edit. Running inside `alice.bits`, clone (or link) it there as `alice.bits/mylib`; with `mylib` next to `alice.bits`, run bits from their parent directory, `bits build -c alice.bits mylib`. A directory with a package's name in another case (`gcc-toolchain` for `GCC-Toolchain`) stops `bits build`, which says to rename it; `bits status` warns and leaves it out. `bits status mylib` shows `local_checkout` when it is picked up; `--no-local mylib` or `--force-tracked` ignores it. All other packages still resolve from the recipe repository, so `mylib` is compiled against the same dependency versions CI uses.

See: [Build with the local checkout](WORKFLOWS.md#build-with-the-local-checkout), [Develop two packages of a stack together](COOKBOOK.md#develop-two-packages-of-a-stack-together).

### Every time I change libfoo the whole stack above it rebuilds. Can I avoid that while iterating?

Also asked as: *I'm iterating on a library I control and don't want every change to rebuild everything above it. Is there a way?*

In each consumer that can tolerate it, list the dependency under `untracked_requires:` instead of `requires:`, and give the dependency a stable install label with `force_revision` (e.g. `"dev"`). Then `bits build MyApp` rebuilds only libfoo and reuses MyApp, which picks up the new libfoo at run time. The consumer is neither recompiled nor relinked, so this is valid only while libfoo stays binary-compatible, and such builds are recorded as `provenance: loose`.

See: [Iterate on a dependency without rebuilding the stack above it](COOKBOOK.md#iterate-on-a-dependency-without-rebuilding-the-stack-above-it), [Dependencies](REFERENCE.md#dependencies).

### bits deps wants Graphviz. Can I get the dependency tree without it?

Yes: `bits deps --outmake FILE PACKAGE` writes the dependency tree as Makefile rules (`pkg: dep1 dep2`) and does not require Graphviz; `--outgraph FILE` is the PDF graph that needs it. At least one of `--outgraph`/`--outmake` is required, and `--runtime-only` (with `--outmake`) leaves out build-only dependencies.

See: [bits deps](REFERENCE.md#bits-deps).

### Where does bits build write its manifest?

Every `bits build` (not a `--dry-run`) writes a JSON manifest to `$WORK_DIR/MANIFESTS/` as `bits-manifest-<package>-<UTC timestamp>.json`, and keeps the symlink `bits-manifest-latest.json` pointing at the newest one; the file name is also printed in the success banner. It is written incrementally, so a failed build still leaves a partial manifest with `status: failed` and the `failed_package`.

See: [25. Build Manifest](REFERENCE.md#25-build-manifest), [Manifest location and naming](REFERENCE.md#manifest-location-and-naming), [Manifest schema reference](REFERENCE.md#manifest-schema-reference).

### Does bits build --from-manifest rebuild exactly what the manifest recorded?

No. A replay takes only the package list (`requested_packages`) from the manifest; the architecture, `--defaults` and the recipe repository come from the current invocation and checkout, versions and hashes are not pinned, and recalled tarballs are not checked against `tarball_sha256`. For an exact replay, check out the manifest's `config_commit` (and provider commits), pass the recorded `architecture` and `defaults`, and use `bits verify` to check tarballs.

See: [Replaying a build with `--from-manifest`](REFERENCE.md#replaying-a-build-with---from-manifest).

### What's the difference between bits clean and bits prune? My disk is full.

Also asked as: *What's the difference between bits clean and bits prune?*; *Is there still a bits cleanup command? I need to free disk space in sw/*

`bits clean` removes temporary build artifacts (`TMP/`, `INSTALLROOT/`, unreferenced `BUILD/` directories and installed versions no `latest*` symlink points to); `--aggressive-cleanup` also removes `SOURCES/` and the store tarballs, keeping `MIRROR/`. `bits prune` evicts packages from a persistent workDir, by age (`--max-age DAYS`, default 7) or until free space is reached (`--min-free GIB`); it is meant for persistent CI build caches. `bits cleanup` was renamed `bits prune`; the old name still works as a deprecated alias. Both take `-n`/`--dry-run` to show what would be removed.

See: [bits clean — remove temporary build artifacts](USERGUIDE.md#bits-clean--remove-temporary-build-artifacts), [bits prune — evict packages from a persistent workDir](USERGUIDE.md#bits-prune--evict-packages-from-a-persistent-workdir), [Confusing command pairs](REFERENCE.md#confusing-command-pairs), [bits clean](REFERENCE.md#bits-clean), [bits prune](REFERENCE.md#bits-prune), [Evict old packages to free disk space](COOKBOOK.md#evict-old-packages-to-free-disk-space), [Clean up the workDir](WORKFLOWS.md#clean-up-the-workdir), [Renamed and removed](RENAMED.md#commands).

## Using what you built

### I built ROOT, how do I actually use it?

Also asked as: *How do I get a shell with ROOT loaded?*

Run `bits enter ROOT/latest`: a sub-shell opens with ROOT and all its dependencies set up, and the prompt is prefixed with the loaded modules, e.g. `[ROOT/latest]`. Type `exit` to return to your normal shell. Your `.bashrc`/`.zshrc` is not sourced unless you add `--shellrc`. `bits q [REGEXP]` lists the available modules; nesting `bits enter` inside another bits environment is blocked.

See: [Enter a sub-shell with modules loaded](USERGUIDE.md#enter-a-sub-shell-with-modules-loaded), [Load / unload in the current shell](USERGUIDE.md#load--unload-in-the-current-shell), [bits enter](REFERENCE.md#bits-enter).

### How do I load and unload bits modules in my current shell instead of a sub-shell?

Add `export BITS_WORK_DIR=/path/to/sw` and `eval "$(bits shell-helper)"` once to `~/.bashrc`, `~/.zshrc` or `~/.kshrc`. Then use `bits load ROOT/latest,Python/3.11-1`, `bits unload ROOT` (the version can be omitted) and `bits list` to show what is loaded. Without the shell helper, use `eval "$(bits load ROOT/latest)"`.

See: [Use the built environment](COOKBOOK.md#use-the-built-environment).

### bits load ROOT just prints commands and my environment doesn't change

Also asked as: *bits load ROOT/latest just prints stuff and my environment doesn't change*

`bits load` (alias `printenv`) only prints the shell commands; they must be `eval`'d: `eval "$(bits load MODULE)"`. Alternatively put `eval "$(bits shell-helper)"` in your `~/.bashrc`, `~/.zshrc` or `~/.kshrc`; after that `bits load` and `bits unload` change the current shell directly.

See: [bits load / printenv](REFERENCE.md#bits-load--printenv), [bits shell-helper](REFERENCE.md#bits-shell-helper), [Load / unload in the current shell](USERGUIDE.md#load--unload-in-the-current-shell), [Basic Commands](https://github.com/bitsorg/bits#basic-commands).

### How do I run a script with a published release's environment in a grid job?

Also asked as: *Can I run one command with the ROOT environment without opening a shell, e.g. in a script?*; *How do I run one command in the bits environment from a script, without an interactive shell?*

Use `bits setenv MODULE -c COMMAND [ARGS...]`, e.g. `bits setenv ROOT/latest -c root -b`: it loads the modules into the current process and `exec`s the command, with no new shell, preserving its exit code. Through the CVMFS entry point select the community first, e.g. `/cvmfs/bits.cern.ch/bits/bin/bits --community key4hep setenv key4hep/2026-10-01 -c ./run.sh`. For an interactive sub-shell use `bits enter ROOT/latest` instead.

See: [bits setenv](REFERENCE.md#bits-setenv), [16. Command-Line Reference](REFERENCE.md#16-command-line-reference), [Run a single command in a module environment](USERGUIDE.md#run-a-single-command-in-a-module-environment), [Use the built environment](COOKBOOK.md#use-the-built-environment).

### What's the difference between bits q, bits list and bits avail?

`bits q [REGEXP]` lists the available modules, optionally filtered by a case-insensitive extended regex, straight from the install tree (no module refresh, no `modulecmd`), so it stays fast. `bits list` shows the currently loaded modules. `bits avail` refreshes the modules directory and prints the raw `modulecmd avail` output.

See: [bits query / list / avail](REFERENCE.md#bits-query--list--avail).

### bits enter can't find my package built with a gcc13 profile. What should I do?

With several trees in the work directory the module commands may pick another one (the host's, else the one that has the package, else the newest, with a NOTE), so name the tree: give it the platform and the defaults the package was built with, e.g. `bits enter -a slc7_x86-64 --defaults dev::gcc13 MyPackage/1.2.3-1`, or record them for the directory with `bits use --architecture slc7_x86-64 --defaults dev::gcc13`; the combined architecture works too (`bits -a slc7_x86-64-dev-gcc13 enter ...`), and the success banner prints that command. To clean such a tree, use `bits clean -a slc7_x86-64 --defaults dev::gcc13`.

See: [Entering a qualified-architecture build](REFERENCE.md#entering-a-qualified-architecture-build), [Cleaning up](REFERENCE.md#cleaning-up), [bits enter](REFERENCE.md#bits-enter).

## Writing recipes

### How do I write a new recipe? What should the file be called and what goes in it?

Also asked as: *How should I name the recipe file for a package called ROOT?*

A recipe is a file named after its package in lower case, `<package>.sh` (e.g. `root.sh` for `ROOT`), placed in a recipe repository, by convention a `*.bits` directory. Packages that depend on it spell the name exactly as in its `package:` field (`ROOT`). It has two sections separated by a line containing only `---`: a YAML header with package metadata, dependencies and environment, and a Bash build script with the actual build steps.

See: [12. Writing Recipes](REFERENCE.md#12-writing-recipes), [Identity](REFERENCE.md#identity).

### bits says "recipe has no '---' front-matter terminator line". What's wrong with my recipe?

A recipe is a YAML header, a line containing only `---`, then the Bash build script. The header ends at the first line that holds only `---` (surrounding spaces or tabs are allowed); a `---` sharing its line with other text, such as a comment or a value, does not count. Put `---` alone on its own line between the header and the script. The same rule applies to `defaults-*.sh` files.

See: [File layout](REFERENCE.md#file-layout).

### Where should my recipe install files, and where is the source?

Install everything into `$INSTALLROOT`, a staging prefix that bits creates before the recipe runs and then packs and relocates to the package's final directory (so do not keep its path in installed files). The source is in `$SOURCEDIR`, and `$BUILDDIR` is a temporary build directory created automatically. Use `$JOBS` for parallelism, e.g. `make -j$JOBS`.

See: [Core build paths](REFERENCE.md#core-build-paths).

### In my recipe can I just run ./configure and make inside $SOURCEDIR?

No. The build script runs in `$BUILDDIR`, and you should build from a copy, never inside `$SOURCEDIR`. The minimal recipe copies the sources first with `rsync -a --delete --exclude '**/.git' "$SOURCEDIR"/ ./`, then runs `./configure --prefix="$INSTALLROOT"`, `make -j${JOBS:-1}` and `make install`.

See: [Minimal recipe](REFERENCE.md#minimal-recipe).

### Is there a less boilerplate way to write CMake or autotools recipes?

The optional `bits-recipe-tools` package provides reusable shell function hooks such as `CMakeRecipe` and `AutoToolsRecipe`. Instead of writing a flat Bash build script, you override only the lifecycle hooks that differ from the defaults (`Prepare`, `Configure`, `Make`, `MakeInstall`, `PostInstall`). Worked examples are in the Cookbook section "Writing Recipes with bits-recipe-tools".

See: [Function-based recipes with bits-recipe-tools](REFERENCE.md#function-based-recipes-with-bits-recipe-tools).

### Can I share a chunk of bash between several recipes instead of copy-pasting it?

Yes. In the Bash body, a line consisting only of `#!include <path.sh>` (resolved under the recipes repository root) or `#!include "path.sh"` (relative to the recipe's own directory) is replaced by that file's content before variable substitution and hashing, as if written inline. Includes may nest, but cycles, absolute paths and paths escaping their base with `..` are rejected. Ordinary `#include` lines are left alone.

See: [File layout](REFERENCE.md#file-layout).

### A command in my Configure() hook failed but the build carried on as if nothing happened - why?

With bits-recipe-tools older than 0.0.38: the include files ran the hooks as one chain (`Prepare && Configure && Make && …`), and bash switches `set -e` off in functions called from such a chain, so only the last command of a hook decided whether it failed. From 0.0.38 each hook runs as a plain command and `set -e` applies in it: the first failing command fails the build (add `|| true` where a failure is fine).

See: [Error handling in recipes — how failures are detected](COOKBOOK.md#error-handling-in-recipes--how-failures-are-detected).

### My build uses a custom tool and the console just says "Running build recipe" the whole time. Can I show configure/compile/install stages?

Yes. bits detects stages from commands for Autotools, CMake, Make, Ninja, Meson, Python builds and the `Configure`, `Make` and `MakeInstall` hooks; a recipe without a recognizable command or marker keeps the `Running build recipe` label until installation. Recipes using custom tools can mark their own transitions by printing `echo bits:stage:configure`, `echo bits:stage:compile` and `echo bits:stage:install` before the corresponding commands.

See: [Build pipeline](REFERENCE.md#build-pipeline).

### My version 3.10 shows up as 3.1. Why?

YAML reads an unquoted `3.10` as the number 3.1. `version` must be a YAML string, and values in `variables:` that look like numbers should be quoted too, e.g. `version: "3.10"`.

See: [Miscellaneous](REFERENCE.md#miscellaneous), [Identity](REFERENCE.md#identity).

### Do I need to untar the archives listed under sources: myself?

No. bits downloads each file to `$SOURCEDIR` and unpacks archives (`.tar.gz`, `.tgz`, `.tar.bz2`, `.tbz2`, `.tar.xz`, `.txz`, `.tar.zst`, `.zip`) in place, stripping the top-level directory common to all their entries, so `$SOURCEDIR` holds the source tree, unless the recipe sets `auto_extract: false`, which leaves the archives for its body to unpack. Other files are left as they are, and the names stay available as `$SOURCE0`, `$SOURCE1`, … with `$SOURCE_COUNT` giving the number of entries.

See: [Source](REFERENCE.md#source).

### The upstream URL for a tarball in my recipe's sources: has disappeared. Can bits still build it?

Yes, if it was archived before: when a remote store is configured, files fetched through `sources:` are archived in it automatically under `SOURCES/cache/`, and bits looks in the local cache, then the store, before going to the upstream URL. Uploading the archive needs a write store (an `http(s)://` store alone is read-only), and it is skipped when the recipe's `redistributable:` forbids redistributing sources.

See: [Source archive caching](REFERENCE.md#source-archive-caching), [How it works](REFERENCE.md#how-it-works), [Enabling source archive caching](REFERENCE.md#enabling-source-archive-caching).

### Where do patch files go and how are they applied?

List the file names under `patches:`; they must exist in the `patches/` subdirectory of the recipe repository. bits copies them to `$SOURCEDIR` and by default applies them there in order with `patch -p1` before the recipe body runs, writing a `.bits_patched` sentinel so incremental rebuilds don't apply them twice.

See: [Source](REFERENCE.md#source), [Controlling patch application](REFERENCE.md#controlling-patch-application).

### I need to apply a patch after a code generation step. How do I stop bits applying patches automatically?

Add `auto_patch: false` to that recipe's header; bits still stages the patch files in `$SOURCEDIR` and exports `$PATCH0`, … and `$PATCH_COUNT`. Then call the `bits_apply_patches` helper where you need it in the body (it applies every staged patch in order with `patch -p1`, or e.g. `bits_apply_patches 0` for another strip level, and is idempotent across incremental rebuilds). The `--no-auto-patch` flag or `auto_patch: false` in a defaults profile turns it off for every package instead.

See: [Controlling patch application](REFERENCE.md#controlling-patch-application).

### My patch was made with bare paths and needs -p0. Do I have to turn off auto patching?

No. Declare the level on the entry, e.g. `- generator-fix.patch:strip=0`; bits then applies it with `patch -p0` instead of `-p1`. `strip=N` may stand alone or be `&&`-joined with matcher clauses, but not combined with `||`, and the declared level is part of the build hash.

See: [Controlling patch application](REFERENCE.md#controlling-patch-application).

### How do I apply a patch only for one upstream version?

Add a matcher suffix to the entry, e.g. `"gaudi-GaudiToolbox.cmake.patch:version=v40r2"`. It is evaluated against the resolved version (after defaults `overrides:` and `requires:` pins), versions compare in natural (`sort -V`) order, and atoms combine with `&&` and `||`. Inactive patches are dropped before hashing, checkout and application, so they never affect the build hash.

See: [Conditional patches](REFERENCE.md#conditional-patches).

### What's the difference between requires and build_requires?

`requires` lists runtime plus build-time dependencies; `build_requires` lists build-time-only ones such as `cmake` or `ninja`. `runtime_requires` is not a recipe input: bits fills it from the resolved `requires:` list, so a value written in a recipe is ignored.

See: [Dependencies](REFERENCE.md#dependencies).

### How do I add a dependency only on macOS, and its Linux counterpart?

Use the predefined platform variables: `pkg:(?osx)` is a macOS-only dependency and `pkg:(?linux)` its counterpart. Note that `pkg:(?!osx)` is a negative-lookahead regex matched against the architecture string, not variable negation; there is no variable-negation atom.

See: [Defaults `variables:` and predefined platform variables](REFERENCE.md#defaults-variables-and-predefined-platform-variables).

### What's the variable for the install path of my dependency common.bits?

For every dependency bits exports `<PKG>_ROOT`, `<PKG>_VERSION`, `<PKG>_REVISION`, `<PKG>_HASH` and `<PKG>_COMMIT`, where `<PKG>` is the package name with every non-alphanumeric character turned into `_` and upper-cased. So `common.bits` gives `$COMMON_BITS_ROOT` (and `boost` gives `$BOOST_ROOT`).

See: [`variables` vs `env` vs `flavours` — quick comparison](REFERENCE.md#variables-vs-env-vs-flavours--quick-comparison).

### How do I let bits use the system's package instead of building it?

Set `prefer_system` to an architecture regex and give a `prefer_system_check` Bash snippet (it sees `$REQUESTED_VERSION`). When the regex matches, or with `--always-prefer-system`, bits runs the check: exit 0 uses the system package, non-zero builds it.

See: [System-package integration](REFERENCE.md#system-package-integration).

### I defined a value under variables: but $NAME is empty in my build script. Why?

`variables:` is text templating only: it is used as `%(NAME)s` and never becomes a shell variable. `env:` is a shell variable only (`$NAME`). To use one name as both, pass it as a `--flavour` or define it in both `variables:` and `env:`.

See: [`variables` vs `env` vs `flavours` — quick comparison](REFERENCE.md#variables-vs-env-vs-flavours--quick-comparison).

### I set env: FOO_INCLUDE: "$INSTALLROOT/include" in my recipe but packages that depend on it get a wrong path

`env`, `prepend_path` and `append_path` values are written into the package's `etc/profile.d/init.sh` and evaluated when that file is sourced, for example while a dependent package builds. Refer to the install location as `$<PACKAGE>_ROOT` (e.g. `$BOOST_ROOT`, which bits exports automatically), not `$INSTALLROOT`, which is only valid while the package itself builds.

See: [Annotated Boost recipe (showing environment fields)](REFERENCE.md#annotated-boost-recipe-showing-environment-fields).

### Do I need to add my package's bin and lib dirs to PATH and LD_LIBRARY_PATH with prepend_path?

No. bits already prepends the package's `bin`, `lib`/`lib64` and `lib*/pkgconfig` directories to `PATH`, `LD_LIBRARY_PATH` (`DYLD_LIBRARY_PATH` on macOS), `LIBRARY_PATH` and `PKG_CONFIG_PATH`, so these need not be listed. Use `prepend_path` for other variables, such as `ROOT_INCLUDE_PATH` in the Boost example.

See: [Annotated Boost recipe (showing environment fields)](REFERENCE.md#annotated-boost-recipe-showing-environment-fields).

### My --flavour use-openloops gate never fires. Why?

Flavour and defaults `variables:` names must be plain identifiers (`[A-Za-z_][A-Za-z0-9_]*`); hyphens are not allowed. A gate with a hyphenated name, `(?use-openloops)`, is not recognised as a variable and is taken as a regular expression, which it is not: bits stops with `re.error: unknown flag ...`. Such a name could not be exported as an env var either. Use `use_openloops` instead.

See: [Flavours](REFERENCE.md#flavours).

### Pip install fails in my recipe when building with the sandbox on. How do I allow network access?

Also asked as: *Pip install fails in my recipe with no network. How do I allow it?*

The sandbox blocks outgoing network by default. Add `sandbox_network: off` to the recipe header to allow it for that recipe; a build-wide default can be set with `bits build --sandbox-network on|off` or `sandbox_network:` in the defaults, but the recipe's own field always wins (a deliberate exception for now, see REFERENCE "Per-recipe network control"). The field is ignored when the sandbox is off.

See: [Per-recipe network control](REFERENCE.md#per-recipe-network-control), [Build sandbox](REFERENCE.md#build-sandbox).

### How do I add a sha256 checksum to a source URL in a recipe?

Append it after a comma: `<url>,sha256:<hexdigest>`. The algorithm may be `sha256`, `sha512`, `sha1` or `md5`, and only a suffix matching `<algo>:<hex>` after the last comma is treated as a checksum, so URLs with commas in query parameters are safe. bits strips it before setting `$SOURCE0`, … .

See: [Checksum verification](REFERENCE.md#checksum-verification).

### How do I generate checksums for my recipes the first time?

Run `bits checksums --write` in the recipe repository to record every recipe's checksums without building, or `bits build --write-checksums <package>` to record those of the packages a build fetched. They go into `checksums/<pkgname>.checksum` sidecar files, which win over inline values; both commands add new entries and never overwrite one that disagrees. `--print-checksums` instead just prints the SHA-256 of every source and patch after the build.

See: [External checksum files](REFERENCE.md#external-checksum-files).

### What's the difference between --check-checksums and --enforce-checksums?

`--check-checksums` warns on a source/patch checksum mismatch and continues the build; `--enforce-checksums` aborts on a mismatch or a missing checksum; `--print-checksums` prints them in YAML after the build. These three are mutually exclusive, and the command-line flag beats a recipe's `enforce_checksums: true` and the defaults' `checksum_mode:`. `--write-checksums` (adds them to `checksums/<package>.checksum`) is independent and can be combined with any of them.

See: [bits build](REFERENCE.md#bits-build).

### I added checksums but a wrong one doesn't fail the build. Why?

The default mode is `off`: checksums are stored but never evaluated. Use `--check-checksums` (warn on mismatch) or `--enforce-checksums` (abort on mismatch, and also on a missing checksum), set `checksum_mode:` in the defaults profile, or `enforce_checksums: true` in the recipe. Precedence: `--print-checksums` > `--enforce-checksums` > `--check-checksums` > recipe `enforce_checksums: true` > defaults `checksum_mode:` > `off`.

See: [Checksum verification](REFERENCE.md#checksum-verification).

### How do I make bits refuse sources whose checksum doesn't match?

First record checksums with `bits build --write-checksums MyPackage`, which writes `checksums/mypackage.checksum` in the recipe directory. Then build with `bits build --enforce-checksums MyPackage`, or set `checksum_mode: enforce` in a defaults profile to make it the site default. Any mismatch or missing checksum then aborts the build.

See: [Enforce reproducible source downloads with checksums](COOKBOOK.md#enforce-reproducible-source-downloads-with-checksums).

### How do I install CMSSW_13_0_0 without the -1 revision at the end of the path?

Set `force_revision: ""` in a defaults profile, per package under `overrides:` (e.g. `"cmssw_.*": force_revision: ""`) or as a top-level fallback for every package. Beware: two builds of the same version then share one install path, `latest` symlinks are silently overwritten (bits warns), and the `local` prefix protection is bypassed. To have a second build of the version refused instead, add `no_revision: true` next to it (in the recipe or an override): the version then names one build.

See: [Forcing or Dropping the Revision Suffix (`force_revision`)](REFERENCE.md#forcing-or-dropping-the-revision-suffix-force_revision), [A version that names one build](REFERENCE.md#a-version-that-names-one-build-no_revision), [Risks and caveats](REFERENCE.md#risks-and-caveats).

### How do I build a pure data package once for all platforms?

Add `architecture: share` to the recipe header. It is installed under `<work_dir>/share/…` instead of the architecture directory, and if all its dependencies are shared too it has the same hash on every platform, so one store artifact serves all of them. The old spelling `architecture: shared` is no longer recognised and builds as a normal per-architecture package.

See: [19. Architecture-Independent (Shared) Packages](REFERENCE.md#19-architecture-independent-shared-packages).

### How do I mark a package whose licence forbids redistribution so it never gets uploaded?

Set `redistributable:` in the recipe front-matter to `all` (default), `binaries`, `sources` or `none`; with `none` the binaries go to no public store (only to a bits-store that keeps them in its restricted area, for build jobs and admins) and source archives are never uploaded; the package is still built and usable locally. Licence fields (`license:`, `acknowledgment:`, `redistributable:`) are hash-excluded, so editing them causes no rebuilds. An unrecognised value fails closed as `none` with a warning.

See: [Licence compliance and redistribution policy](REFERENCE.md#licence-compliance-and-redistribution-policy).

### I pushed a fix to mylib's repo. What do I do in the recipe repo so everyone gets it?

In the recipe repository edit `mylib.sh` and set its `tag:` (a tag, or a commit hash) to the new revision, run `bits build --write-checksums mylib` to recompute the checksums, and `bits doctor mylib` to check the recipe is consistent. Then commit, push and open a merge request on the recipe repository for peer review; reviewers can check out your branch and run `bits build mylib` to reproduce the build.

See: [Phase 3 — Commit and share](WORKFLOWS.md#phase-3--commit-and-share).

### I exported an upgrade plan CSV from the console. How do I apply it to my recipes?

Run `bits upgrade PACKAGE ... plan.csv` (without a file it takes the newest `upgrade-plan-*.csv` in the current directory); `--wave N` limits it to waves (0 known exploited, 1 within the major version, 2 major upgrades), `--line LINE` picks a release line from the converged plan, and `--to PKG=VER` adds or overrides versions. `bits upgrade -n ...` only reports what it would change. Then build, fix what is left, and commit the edited and copied files to a branch.

See: [bits upgrade](REFERENCE.md#bits-upgrade).

## Defaults profiles and recipe repositories

### What does --defaults gcc15::opt mean?

Build settings such as compiler, build type and publish location come from `defaults-<name>.sh` files, chained with `::`. `--defaults gcc15::opt` is GCC 15, optimised; `release` is always the base and comes first (`--defaults gcc15` means `release::gcc15`, and with the stacks.bits profiles `release::gcc15::opt`: `opt` is added when no build type is named), and the default is `release`. A few values are set with `--set`, e.g. `--set release=LCG_110`.

See: [How bits works](USERGUIDE.md#how-bits-works), [Common options](USERGUIDE.md#common-options).

### Which defaults profile is used if I don't pass --defaults?

`release`, loading `defaults-release.sh`. Any other selection is layered on top of it: `--defaults dev` behaves like `release::dev` (a missing `defaults-release.sh` is skipped).

See: [Selecting a profile](REFERENCE.md#selecting-a-profile).

### How do I combine two defaults profiles, like dev and gcc13?

Also asked as: *How do I use my project's defaults on top of release?*

Join them with `::`, e.g. `bits build --defaults dev::gcc13 MyPackage`. This loads `defaults-release.sh`, `defaults-dev.sh` and `defaults-gcc13.sh` in that order and deep-merges their headers left to right: later scalars win, lists are concatenated, dicts are recursively merged. `release` is always prepended, so `--defaults myproject` is the same as `--defaults release::myproject`.

See: [Combining multiple profiles with `::`](REFERENCE.md#combining-multiple-profiles-with-), [bits build](REFERENCE.md#bits-build), [Selecting a profile](REFERENCE.md#selecting-a-profile).

### How do I build a different ROOT version without editing the recipe?

Also asked as: *How do I change the version of ROOT for my group without editing root.sh?*

Add an `overrides:` block to a defaults profile, e.g. in `defaults-myproject.sh` give `root:` a `version: "6.32.02"` and `tag: "v6-32-02"`; it is merged into the spec after the recipe is parsed and takes precedence over the recipe's values. Then build with `bits build --defaults release::myproject MyStack`. Keys are case-insensitive patterns that must match the whole package name, so `root` and `ROOT` both work. Each field in the entry replaces that field of the recipe; lists and maps are not merged with the recipe's.

See: [Override a package version without editing the recipe](COOKBOOK.md#override-a-package-version-without-editing-the-recipe), [YAML fields specific to defaults files](REFERENCE.md#yaml-fields-specific-to-defaults-files).

### Building with gcc12 and gcc13 profiles overwrites the same install tree. How do I keep them apart?

Qualify the install architecture. Add `append_arch: -gcc13` to `defaults-gcc13.sh` (used verbatim, include the separator) so only files that opt in add a suffix, e.g. `sw/slc7_x86-64-gcc13/`. Alternatively `qualify_arch: true` appends every non-`release` default name in the chain; if any file uses `append_arch`, `qualify_arch` is ignored.

See: [Qualifying the install architecture](REFERENCE.md#qualifying-the-install-architecture), [Selective qualification with `append_arch`](REFERENCE.md#selective-qualification-with-append_arch).

### Where do the ~1100 LCG recipes come from if stacks.bits only has a few?

The community repository holds its settings and a few recipes and names the shared recipe repositories it builds on (`lcg.bits`, with about 1,100 LCG recipes; `alidist` for ALICE). bits finds those in its registry, bits-providers, and clones them itself on demand at the branch the community asks for, adding them to the search path.

See: [How bits works](USERGUIDE.md#how-bits-works).

### How do I use my own private recipes together with the public recipe repo?

Set `BITS_PATH` to add a repository to the recipe search path, e.g. `BITS_PATH=myorg bits build MyPackage` (a plain name means `<recipe dir>/myorg.bits`, an absolute path is used as is), or record it with `bits use build --search-path myorg`. These directories are searched after the main recipe directory, so a recipe the main directory already has is not replaced this way.

See: [Use a private recipe repository alongside the defaults](COOKBOOK.md#use-a-private-recipe-repository-alongside-the-defaults).

### What is a repository provider and how do I make one?

A repository provider is a recipe that, instead of a package to build, describes another recipe repository to load at dependency-resolution time. Add `provides_repository: true` to a recipe's YAML header, with `source` pointing to a git repository whose top level contains `*.sh` recipe files, and `tag` selecting the branch, tag or commit (default: `version`). You can also set `repository_position` (append by default).

See: [Defining a repository provider](REFERENCE.md#defining-a-repository-provider).

### How do I check out the alice recipes to work on them and build ROOT?

Name the recipe repository on `bits init`: `bits init alice.bits` resolves it in the registry and clones it into `./alice.bits`. Then `bits init -c alice.bits ROOT` checks out a package for development beside it (even one whose recipe lives in a required provider repo such as `alidist.bits`), and `bits build -c alice.bits --architecture slc9_x86-64 --defaults alidist::o2 ROOT` builds it (or record these once with `bits use`, see [How do I build O2Physics for ALICE](#how-do-i-build-o2physics-for-alice-with-bits)).

See: [Bootstrapping a recipe repository from the registry](REFERENCE.md#bootstrapping-a-recipe-repository-from-the-registry).

### I'm editing lcg.bits locally but bits keeps cloning the remote provider. How do I use my local copy?

Before cloning a declared provider `<pkg>`, bits looks for `<config_dir>/<pkg>/`; if it contains `*.sh` recipes it is used instead of a clone, with its git `HEAD` recorded (plus `-dirty` for uncommitted changes). So put the checkout there, e.g. `lcg.bits/` next to `lcg.bits.sh`. `--force-tracked` disables this, and an undeclared local sub-repo must be put on `BITS_PATH` with `--search-path NAMES`.

See: [How providers are discovered (two-phase)](REFERENCE.md#how-providers-are-discovered-two-phase).

### How can I use my patched zlib.sh instead of the one from the upstream recipes?

Put the modified `zlib.sh` in a provider (e.g. `myorg-patches`) and grant it prepend access: `bits build --provider-policy myorg-patches:prepend ROOT`. bits then warns that the provider will shadow `zlib`; that warning is informational and expected. Note that the primary config directory (`-c`/`--config-dir`) is always first in the search order and cannot be shadowed by any provider.

See: [Example: patching a default recipe](REFERENCE.md#example-patching-a-default-recipe), [How position is resolved](REFERENCE.md#how-position-is-resolved).

### I set repository_position: prepend in my provider but I get a warning and it's appended anyway

By default every provider checkout is appended to `BITS_PATH`, whatever `repository_position` says; provider recipes cannot self-elevate. A `prepend` without a policy is downgraded to `append` with a warning naming the required entry. Whoever runs the build must grant it, e.g. `bits build --provider-policy myorg-extras:prepend MyPackage` (entries `name:prepend|append`, comma-separated).

See: [How position is resolved](REFERENCE.md#how-position-is-resolved), [Configuration](REFERENCE.md#configuration).

### I don't want to type --provider-policy every time. Can I save it?

Yes, persist it for the current directory with `bits use build --provider-policy …`. Only `bits build` takes this flag.

See: [Configuration](REFERENCE.md#configuration).

### What's the best way to give my whole team a curated set of approved recipes?

Use a provider recipe with both `provides_repository: true` and `always_load: true` in the primary config directory (`-c`/`--config-dir`). It is cloned and added to `BITS_PATH` at startup, before the dependency graph is traversed, so its recipes are visible without any package declaring a dependency on it. The text calls this the recommended way to distribute a curated set of approved recipes across a team.

See: [Always-on providers (`always_load: true`)](REFERENCE.md#always-on-providers-always_load-true).

### Can my defaults file pull in our organisation's recipe repo automatically?

Yes. Declare the provider in a top-level `requires` or `build_requires` of the defaults file; its recipe (e.g. `myorg-recipes.sh`, with `provides_repository: true`) must be findable on the search path. These fields only seed the provider scan and do not become build dependencies. Unlike `always_load: true`, which fires on every build, this loads the provider only when that defaults profile is active.

See: [Triggering providers from a defaults file](REFERENCE.md#triggering-providers-from-a-defaults-file).

### How do I make sure a provider tag hasn't been moved to a different commit?

Add an optional `commit:` integrity pin to the provider recipe, with the full hash or a prefix of at least 7 characters. The build fails if `tag` no longer resolves to that commit.

See: [Defining a repository provider](REFERENCE.md#defining-a-repository-provider).

### We pushed a new tag to our provider repo. Do I need to clear a cache for bits to see it?

No. Once a provider has a cached checkout, bits refreshes its git mirror on every run (even with `--no-fetch-repos`), so tag advances are detected and picked up on the next build without a manual cache purge. Checkouts are cached under `$BITS_WORK_DIR/REPOS/<package-lower>/<short_commit_hash>/`; a new commit gets a fresh checkout alongside the old one.

See: [Cache layout and staleness](REFERENCE.md#cache-layout-and-staleness).

### If the provider repo gets a new commit, will every package from it be rebuilt?

No. A provider's commit does not enter the build hash; each package is hashed from its own recipe text, sources, patches and its dependencies' hashes. A new provider commit rebuilds only packages whose recipes changed and their dependents. The provider name and commit are still recorded in the build manifest for provenance.

See: [Effect on build hashes](REFERENCE.md#effect-on-build-hashes).

### How do I use my own provider registry instead of bitsorg/bits-providers?

Set `BITS_PROVIDERS`, e.g. `export BITS_PROVIDERS=https://github.com/myorg/my-recipes.git@main`, or prefix a single command with it. The `@tag` suffix is optional (default `main`); everything after the first `@` is taken as the tag, so use an `https://` URL, as SSH URLs like `git@github.com:org/repo` are not supported. An empty value falls back to the default; native `bits` cannot switch the registry off.

See: [The `bits-providers` standard repository](REFERENCE.md#the-bits-providers-standard-repository).

### Why does aliBuild not load the bits-providers registry like bits does?

The `aliBuild` wrapper emulates legacy aliBuild: its providers default is empty, so no registry is loaded and recipes come from a local `alidist` checkout (`aliBuild init` clones `alisw/alidist`). Native `bits` defaults `$BITS_PROVIDERS` to the official registry. An explicit `$BITS_PROVIDERS` overrides the default in either mode.

See: [Front-end choice: native `bits` (provider path) vs `aliBuild` (legacy path)](REFERENCE.md#front-end-choice-native-bits-provider-path-vs-alibuild-legacy-path).

## Binary stores and trust

### How do I upload my builds to our binary store?

Also asked as: *How do I upload the tarballs I build to my own bucket?*

Use `--remote-store URL::rw` to reuse from and upload to the same store, e.g. `bits build --remote-store b3://mybucket::rw ROOT`; without `::rw` the store is only read. `--write-store URL` pushes newly built tarballs; given alone it is also the read store, except where a default remote store applies, where you use `--remote-store URL::rw`. To upload a single package you already built, use `bits store upload PKG`.

See: [Sharing binaries through a store](USERGUIDE.md#sharing-binaries-through-a-store), [Common options](USERGUIDE.md#common-options), [bits build](REFERENCE.md#bits-build).

### What's the difference between --remote-store and --write-store, and what does ::rw do?

`--remote-store URL` is where bits fetches pre-built tarballs before deciding whether to build; `--write-store URL` is where each newly built tarball is uploaded after a successful build (it may be the same URL). `--remote-store URL::rw` sets both to the same URL in one flag and cannot be combined with `--write-store`.

See: [CLI options](REFERENCE.md#cli-options).

### Before a long build, how can I see which packages are already pre-built in the store?

`bits status --check-store PACKAGE ...` resolves the packages as `bits build` does and says, for each, whether it would be built or reused; with `--check-store` (and `--remote-store` or the default store) the tarballs that are only in the remote store show as `from_remote_store`. Give it the build's `-a`, `--defaults` and, for a container build, `--docker-image`. (`bits doctor --check-store` is gone: it never computed the hashes of a build.)

See: [bits status](REFERENCE.md#bits-status).

### I uploaded my build to our S3 store, but other machines still rebuild everything instead of downloading it. Why?

Reuse is signed by default: a remote tarball is reused only once a signature-verified manifest lists it, so until the build is certified (`bits certify`) and signed (`bits sign`), other builds rebuild those packages. Uploading only needs valid S3 keys. `--no-require-signed-reuse` turns the check off, but it is insecure and bits warns.

See: [Publishing an existing local build to S3 (`bits publish`)](REFERENCE.md#publishing-an-existing-local-build-to-s3-bits-publish), [CLI options](REFERENCE.md#cli-options).

### We use a shared NFS directory as --remote-store /nfs/shared/bits-cache::rw but nothing is ever reused from it. What's wrong?

bits cannot find a signed manifest in an rsync or local-filesystem store, so nothing is reused from it by default. Pass `--trust-manifest` to name a manifest to trust, or `--no-require-signed-reuse` for a store you control.

See: [rsync / local filesystem](REFERENCE.md#rsync--local-filesystem), [Local filesystem cache for team NFS](REFERENCE.md#local-filesystem-cache-for-team-nfs).

### I built with --write-store but some packages were not uploaded. Which packages does bits skip?

Packages with `local` revisions, repository providers and packages whose `redistributable:` forbids binary redistribution are not uploaded (the last go to a bits-store write store only, into its private `/restricted`). A package that is already installed is uploaded too when the write store lacks it and its tarball is still in the work directory ("uploaded from local cache"); without that tarball bits warns that it must be rebuilt to be published.

See: [Build lifecycle with a store](REFERENCE.md#build-lifecycle-with-a-store).

### My bucket is on AWS (or MinIO). Should I use s3:// or b3://?

Use `b3://`. The `s3://` backend uses `s3cmd` with `~/.s3cfg` and bits pins its host to CERN S3 (`s3.cern.ch`). `b3://` uses `boto3`, is the preferred S3 backend and works with any S3-compatible endpoint (CERN S3 by default; set `--s3-endpoint` otherwise).

See: [S3 via `s3cmd` (`s3://`)](REFERENCE.md#s3-via-s3cmd-s3), [S3-compatible via `boto3` (`b3://`)](REFERENCE.md#s3-compatible-via-boto3-b3).

### My b3:// store is a MinIO bucket, not CERN S3. What do I have to set?

Set the endpoint with `--s3-endpoint URL` (or `$S3_ENDPOINT_URL`); the default is `https://s3.cern.ch`. MinIO usually needs `--s3-addressing-style path`. Give credentials preferably as `$AWS_ACCESS_KEY_ID` / `$AWS_SECRET_ACCESS_KEY` rather than `--s3-access-key` / `--s3-secret-key`, so the secret is not on the command line.

See: [bits build](REFERENCE.md#bits-build).

### Where do I put my S3 access keys for a b3:// store?

Set `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` in the environment, or, to keep them out of the environment, put them in a private file, by default `~/.bits/s3keys` with mode 600 (override the path with `$BITS_AWS_KEYS_FILE`). The file accepts plain `KEY=value`, `export`-prefixed, quoted, and AWS credentials INI forms, and may also set `S3_ENDPOINT_URL` and `AWS_DEFAULT_REGION`.

See: [S3-compatible via `boto3` (`b3://`)](REFERENCE.md#s3-compatible-via-boto3-b3).

### Uploads to my b3 store seem to use different S3 keys than the ones in my ~/.bits/s3keys. Which credentials win?

The precedence is: `--s3-*` flags, then the environment (as set by CI), then the `~/.bits/s3keys` file, then the built-in default. So keys in the environment override the file; CI-injected credentials are never overridden by it.

See: [S3-compatible via `boto3` (`b3://`)](REFERENCE.md#s3-compatible-via-boto3-b3).

### REMOTE_STORE is set as a GitLab CI/CD variable. How can one gitlab-runner use a different store?

Set `BITS_REMOTE_STORE` in that runner's `config.toml` `environment`: bits consults the `BITS_`-prefixed name before the plain one, because GitLab makes a CI/CD variable win over a same-named runner entry. The order is the command-line flag, then `BITS_<NAME>`, then `<NAME>`, then (for the store URL) `remote_store:` in the defaults' `system:` block, then the built-in default. The same works for `WRITE_STORE`, `S3_ENDPOINT_URL`, `AWS_ACCESS_KEY_ID` and the other S3 settings.

See: [S3 store: common CI/CD config with per-runner overrides](REFERENCE.md#s3-store-common-cicd-config-with-per-runner-overrides).

### Using a b3:// store with bits build --docker: does boto3 need to be in my build image?

No, it must be on the build host: bits runs the remote-store sync in its own host-side Python process even for `bits build --docker`; the container only runs the compile steps. Install it with e.g. `sudo apt install python3-boto3` (Ubuntu/Debian) or `sudo dnf install python3-boto3` from EPEL (AlmaLinux/RHEL/Fedora), or `pip3 install --break-system-packages boto3`. `s3://` stores instead need the `s3cmd` binary and an `~/.s3cfg`.

See: [S3 store: common CI/CD config with per-runner overrides](REFERENCE.md#s3-store-common-cicd-config-with-per-runner-overrides).

### Can I upload build tarballs to an https:// store?

No. The HTTP/HTTPS backend is read-only: bits downloads tarballs from it with automatic retries (up to four attempts) but cannot upload. Pair it with a writable `--write-store` (rsync, `s3://`, `b3://` or a `bits-store+https://` service) if you need uploads.

See: [HTTP / HTTPS](REFERENCE.md#http--https).

### I already built my stack locally without --write-store. How do I push it to the S3 store now?

Use `bits publish`: with no package name it reads the latest build manifest and uploads each package's tarball to the S3 store. Choose the bucket with `--remote-store` (e.g. `bits publish --remote-store https://s3.cern.ch/lcgapp-bits-testing`) or a specific manifest with `--from-manifest`. Running the build again with `--write-store` also uploads the installed packages whose tarballs are still in the work directory.

See: [Publishing an existing local build to S3 (`bits publish`)](REFERENCE.md#publishing-an-existing-local-build-to-s3-bits-publish).

### Can I see what bits publish would upload before actually pushing?

Yes: `bits publish --dry-run` (or `-n`) lists exactly what would be uploaded and to which store without contacting S3, so no credentials or network are needed.

See: [Publishing an existing local build to S3 (`bits publish`)](REFERENCE.md#publishing-an-existing-local-build-to-s3-bits-publish).

### bits publish --to s3 doesn't work anymore. How do I upload a single package to the store?

The single-package S3-store upload is now `bits store upload`, which replaces the removed `bits publish --to s3`, e.g. `bits store upload ROOT --remote-store b3://lcgapp-bits-testing`. `bits publish PACKAGE --cvmfs-target … --prepub-url …` is for publishing one package to CVMFS.

See: [Publishing an existing local build to S3 (`bits publish`)](REFERENCE.md#publishing-an-existing-local-build-to-s3-bits-publish).

### After bits publish, I don't see a manifest under MANIFESTS/ in the bucket, and some packages are missing. Why?

A bulk publish uploads a trimmed copy of the manifest (one per architecture) under `MANIFESTS/` only if every package uploaded, so any failed upload leaves it out. Packages whose `redistributable:` forbids binary redistribution are skipped, and so are packages whose tarball is no longer in the work directory (`skip ... no local store tarball`).

See: [Publishing an existing local build to S3 (`bits publish`)](REFERENCE.md#publishing-an-existing-local-build-to-s3-bits-publish).

### How do I turn on checksum verification of tarballs downloaded from the store?

The store integrity ledger is off by default. Enable it per run with `bits build --store-integrity ...`, or persistently for the directory with `bits use build --store-integrity`. Set `BITS_STRICT_STORE_INTEGRITY=1` to also make a tarball with no ledger entry fatal (useful in CI).

See: [Enabling store integrity verification](REFERENCE.md#enabling-store-integrity-verification), [Strict mode for CI (no unverified tarballs)](REFERENCE.md#strict-mode-for-ci-no-unverified-tarballs).

### My build aborted with a store integrity mismatch showing expected and actual SHA-256. What should I do?

A mismatch is always fatal: the tarball from the store differs from the digest recorded at upload time. Delete the local tarball (`rm -rf $WORK_DIR/TARS/<arch>/store/<h2>/<hash>/`), fetch it from an independent source, compute `sha256sum`, and compare with the ledger file under `$WORK_DIR/STORE_CHECKSUMS/`. If the independent copy matches the ledger but the store does not, treat the store as compromised (rotate credentials, audit access logs, rebuild from source); if the change is confirmed benign, delete the `.sha256` ledger file and the next build re-records it.

See: [Investigating a mismatch](REFERENCE.md#investigating-a-mismatch).

### How do I make my build's binaries trusted so others can reuse them?

Use `bits certify`: it uploads what the store is missing, gets a passkey approval through bits-console, and the store's bits-orchestrator certifies the build (certification is asked for by `bits certify`, not `bits publish`; the merge request is retired). `bits sign` signs a build manifest; it is the former `bits certify`. `bits certify --help` and `bits sign --help` list every option.

See: [bits certify / bits sign](REFERENCE.md#bits-certify--bits-sign), [bits publish](REFERENCE.md#bits-publish).

### How do I sign a build from the command line (CLI)?

Run `bits certify` where the build was made (`bits sign` is for a store without bits-orchestrator, which `bits certify` refuses). It needs the store's write keys (`~/.bits/s3keys`), the group (`--group` or `system: certify_group:`), the bits-console URL (`https://bits.cern.ch` at CERN; `--console-cafile` if the host does not trust its CA), and a passkey enrolled on bits-console's Signing tab whose owner is an admin of the group. bits prints a code, a QR code and a link; open the link on your phone, type the code the terminal shows, and approve with the passkey within 10 minutes. bits-orchestrator, which owns the store's certified set, then signs the build. A store without it is refused: the certification merge request is retired.

```bash
bits certify --group lhcb
```

See: [Sign a build from the command line: prerequisites](USERGUIDE.md#sign-a-build-from-the-command-line-cli-prerequisites) and [procedure](USERGUIDE.md#sign-a-build-from-the-command-line-cli-procedure).

## CVMFS

### Should I use bits publish or bits cvmfs publish?

`bits publish` publishes one package (or a release view) from your local work dir to CVMFS through the cvmfs-prepub service (`bits publish PACKAGE --cvmfs-target PATH --prepub-url URL`). `bits cvmfs publish` publishes every package of a build manifest from its store tarballs; that is the CI publish pipeline. Writing a single package's tarball to the S3 reuse store is `bits store upload`.

See: [Confusing command pairs](REFERENCE.md#confusing-command-pairs), [bits publish](REFERENCE.md#bits-publish).

### Can I find out where on CVMFS a package will be published before building it?

Yes: `bits cvmfs-path --admin --package NAME --version VER` prints the absolute `/cvmfs/<repo>/<path>` the package will be published to under the community's prefix, resolved from the path templates in the defaults `system:` block, without building (`--login USER` instead of `--admin` gives the path under `<user prefix>/USER`; one of the two is required). It loads the provider repositories as the build does. Add `--kind {releases,packages,modules,shared}` and the same `--defaults`, `-a` and `--set` as the build; `--day` defaults to the current UTC weekday, so pass the same `--day` as the build.

See: [bits cvmfs-path](REFERENCE.md#bits-cvmfs-path).

### How do I build just my package on top of an LCG release that's already on CVMFS?

Also asked as: *I want to build just the top of my stack on top of an LCG release already on CVMFS. Which options?*

Use `--reuse-from` pointing at the release's published modules tree, or the literal `cvmfs` to resolve it from the defaults. Reused components are sourced in place from `/cvmfs` and logged as 'Reusing CVMFS overlay module … (not built)'; only the top of the stack is compiled. With `--reuse-policy relaxed` (or `--reuse-from cvmfs::relaxed`) any deployed build of the same version is accepted; such builds have loose provenance and cannot be published, so combining them with `--write-store` is refused. Add `--build-local PKG[,PKG…]` to force specific packages to build locally anyway.

See: [Reusing deployed components (`--reuse-from`)](REFERENCE.md#reusing-deployed-components---reuse-from), [bits build](REFERENCE.md#bits-build).

### Why is --reuse-policy relaxed rejected when I also pass --write-store?

Relaxed reuse takes any deployed build of the recipe's version, whatever its hash, so the result has loose provenance and is not reproducible from the hash alone; the publish path therefore refuses it. The default `--reuse-policy strict` reuses a component only on an exact content-hash match, which keeps the build reproducible and publishable.

See: [Reusing deployed components (`--reuse-from`)](REFERENCE.md#reusing-deployed-components---reuse-from).

### A package I built with --reuse-from doesn't work when moved to another machine or prefix. Why?

Reused components are used in place, so a package built on them references their `/cvmfs/...` paths (in `init.sh`, and possibly RPATHs and config files) and needs that repository mounted at run time; relocation moves only the package's own prefix. For a self-contained, relocatable work directory, or to publish to a different repository or prefix, build without `--reuse-from`. Also make sure the builder image matches the reused release's OS and compiler.

See: [Reusing deployed components (`--reuse-from`)](REFERENCE.md#reusing-deployed-components---reuse-from).

### bits build --remote-store cvmfs://... fails with an error. How do I reuse what's already on CVMFS?

`cvmfs://` is not a `--remote-store` backend; `--remote-store` is the tarball store, and a `cvmfs://` value is rejected with an error pointing at `--reuse-from`. To reuse components already deployed on CVMFS, use `--reuse-from` with the release's modules tree or the literal `cvmfs`.

See: [Supported backends](REFERENCE.md#supported-backends), [Reusing deployed components (`--reuse-from`)](REFERENCE.md#reusing-deployed-components---reuse-from).

### How can I check that what's deployed on CVMFS matches what was built?

Also asked as: *How can I check that what's on CVMFS is exactly what was built?*

Run `bits verify --from-manifest <manifest.json> --cvmfs-root /cvmfs/<repo> --work-dir <dir>`. The manifest is written during `bits build` to `$WORK_DIR/MANIFESTS/`. For each package bits verify locates the content-addressed tarball (first under `--cvmfs-root`, then the work directory) and compares its SHA-256 with `tarball_sha256` in the manifest; it also checks provider commits and the architecture, reporting PASS, FAIL, MISS or SKIP. Add `--json` for machine-readable output.

See: [23. bits verify — Deployment Verification](REFERENCE.md#23-bits-verify--deployment-verification), [What is checked](REFERENCE.md#what-is-checked), [Search order](REFERENCE.md#search-order), [Phase 5 — Verify the deployment](WORKFLOWS.md#phase-5--verify-the-deployment), [Verify a live deployment against a build manifest](COOKBOOK.md#verify-a-live-deployment-against-a-build-manifest).

### What do the bits verify exit codes mean? My CI job exits with 2.

Also asked as: *bits verify exited with code 2, what does it mean?*

0 means everything verifiable matches; 1 means at least one FAIL (checksum, commit or architecture mismatch); 2 means at least one MISS (a tarball not found, so consistency is unknown) and no FAIL; 3 means the manifest file is missing, unreadable or not valid JSON. If there are both FAILs and MISSes, exit code 1 takes precedence.

See: [Exit codes](REFERENCE.md#exit-codes), [bits verify](REFERENCE.md#bits-verify).

### bits verify says Architecture FAIL even though I'm on the right kind of node. Why?

The manifest's `architecture` must begin with the name bits detects on the host, so a defaults suffix (for example `x86_64-el9-gcc15-opt`) passes. bits detects `x86_64-el9` on EL9, and ALICE's `slc9_x86-64` under the `aliBuild` wrapper, so an ALICE manifest is verified with `aliBuild verify` and the others with `bits verify`; otherwise the architecture reports FAIL. The FAIL counts toward the exit code.

See: [What is checked](REFERENCE.md#what-is-checked).

### How do I find out who built, published and approved a library on CVMFS?

Run `bits trace /cvmfs/.../lib/libCore.so`: from the package's `.meta.json` it shows package, version, content hash, the build, the recipes' commit and bits version, and the console backend names the publishing pipeline and, for each pipeline, who requested it and who approved it with their passkey. It authenticates with the session `bits login` keeps; without one it shows the package only. The path need not be mounted.

See: [bits trace](REFERENCE.md#bits-trace).

### How can I test publishing an LHCb or ALICE build without touching the production CVMFS repository?

Use the `testbed` overlay from testbed.bits, which changes only `system.cvmfs_repository` to `test.cvmfs.io`, so the tree moves from `/cvmfs/bits.cern.ch/<group>/...` to `/cvmfs/test.cvmfs.io/<group>/...`. It must be the last element of the defaults chain, e.g. `--defaults lhcb::gcc14::opt::testbed` (for ALICE `alidist::o2::testbed`). Locally, put testbed.bits on the search path (`--search-path`) and check what it resolves to with `bits build --dry-run` or `bits cvmfs-path`. The publish itself runs in the bits-console Testbed community, which appends `testbed` to the chain automatically and only publishes under `/cvmfs/test.cvmfs.io`; the testbed services must be running for it to succeed.

See: [testbed.bits](https://github.com/bitsorg/testbed.bits/blob/main/README.md#testbedbits), [Getting started: trying the overlay locally](https://github.com/bitsorg/testbed.bits/blob/main/README.md#getting-started-trying-the-overlay-locally), [How it is used in testing](https://github.com/bitsorg/testbed.bits/blob/main/README.md#how-it-is-used-in-testing).

### Will adding the testbed overlay make bits rebuild the whole stack?

No. A package's hash comes from its recipe, sources, patches, dependencies and the merged `env:` of the defaults, not from where it is published, and the `system:` block the overlay changes is never hashed. The hashes are the same as in the production build, so the certified store is reused and only the publish destination changes.

See: [Why the overlay changes nothing else](https://github.com/bitsorg/testbed.bits/blob/main/README.md#why-the-overlay-changes-nothing-else).

### The CVMFS bits reuses my community's published packages. How do I turn that off?

For a community listed in `etc/communities` the entry point sets `BITS_REUSE_FROM=cvmfs` unless the variable is already set, so a build reuses what the community published on CVMFS by exact content hash and builds the rest. Set `BITS_REUSE_FROM=` (empty) to turn it off; an explicit `--reuse-from`, also from a `bits use` profile, wins.

See: [The entry point](https://github.com/bitsorg/bits.bits/blob/main/README.md#the-entry-point).

## The console, nightly builds and CI

### How do I log in to bits-console?

Go to bits-console.web.cern.ch, select your community, and click Sign in: you sign in with your CERN account (CERN SSO). The bits-console documentation says which GitLab access you need.

See: [Step 1 — Connect to bits-console](WORKFLOWS.md#step-1--connect-to-bits-console).

### Who can build from the console's Build dialog? Where are Build → Production and Personal area?

The Build dialog has one button, Trigger Build, and only the community's admins and bits admins can use it: the console backend checks you against its admin policy and answers 403 "not an admin for community" otherwise. There is no personal-area build any more: a console build goes to the community's binary store, and with Publish to CVMFS ticked (or later with ⤴ CVMFS… on the Builds page) it is published under the community's prefix, e.g. `/cvmfs/bits.cern.ch/lcg`. The `GROUP_ADMINS_*` CI variables are no longer used.

See: [Step 2 — Browse and trigger a build](WORKFLOWS.md#step-2--browse-and-trigger-a-build), [Phase 4 — CI build and CVMFS publication via bits-console](WORKFLOWS.md#phase-4--ci-build-and-cvmfs-publication-via-bits-console).

### Where can I follow my console build and know when it's on CVMFS?

The Builds page in bits-console lists the builds and updates the running ones; a build's log opens on a click and is reloaded with Refresh. A build that published carries the tag "on CVMFS" there (with "copy path"), once the stratum-0 transaction is published; stratum-1 replicas then pick up the change automatically.

See: [Step 3 — Monitor progress](WORKFLOWS.md#step-3--monitor-progress).

### How do I define a schedule in bits-console, and what can it do?

Make a job on the Jobs tab (+ New job, from a pinned template if you like, Save as job in the Build dialog, or New job in a package's details): what it builds (package, version, defaults chain, variants, platforms, variables), then give it schedules on the Schedules tab of any kind (8 in all), each turned on or off on its own. A nightly schedule builds on chosen days at a time, and with Its nightlies publish to CVMFS publishes by the defaults' templates with {day} the night's weekday. An on commits schedule builds when a followed branch gets new commits (CI, store only), never publishing. A publish schedule publishes where a Production build goes, without {day}, on its days at its time, for a job that Publishes to the final destination; Publish now does it at once. A job that certifies or publishes to the final destination needs Approve with a passkey.

See: [Defining a job and its schedules](https://gitlab.cern.ch/buncic/bits-console/-/blob/main/README.md#defining-a-job-and-its-schedules), [Step 4 — Schedule nightly builds](WORKFLOWS.md#step-4--schedule-nightly-builds).

### How do I set up a nightly build in the console?

On the Jobs tab click + New job, fill in what it builds and Save, or set up the build in the Build dialog and click 💾 Save as job. A new job has no schedule: click Save and schedule it… (or, on the Schedules tab, + New schedule), choose the job, the kind nightly, the days and the time, and Add. If the job certifies, also click Approve and then Use your passkey.

See: [Step 4 — Schedule nightly builds](WORKFLOWS.md#step-4--schedule-nightly-builds).

### Can any user create or approve a nightly slot?

No. In the console the Jobs tab (where nightly builds are defined, as jobs with schedules) is shown only to the community's admins, who make, change and approve jobs there; for a certifying job, that means the admins of every group it certifies for. Everyone signed in sees the results on the Nightlies and CI builds pages, and the jobs in the phone app.

See: [Step 4 — Schedule nightly builds](WORKFLOWS.md#step-4--schedule-nightly-builds).

### How long does approving a certifying nightly slot last? Do I have to re-approve after changing it?

An approval covers 30 nights of every cell, but at most 100 builds (so fewer nights for a job of more than 3 cells), or 30 days, whichever ends first; ▶ Run now uses it up too. A night it cannot cover whole, or a job without an approval, still builds but certifies nothing. Changing what the job builds or where needs a new approval (so do Force rebuild, Debug output, CPUs per build, extra build arguments, its groups, and turning on the release view or replacing); adding, changing or turning off one of its schedules (a time, days, followed branches) does not.

See: [Step 4 — Schedule nightly builds](WORKFLOWS.md#step-4--schedule-nightly-builds).

### Where do nightly builds with dev3 end up? and what if one starts after midnight?

The job's Defaults chain decides how it is built and where its builds go: with stacks.bits' `dev3`, builds go to `…/nightlies/dev3/{day}/…`. The orchestrator gives each build its night's weekday as `{day}`, so a build that starts after midnight still lands in its night's directory. A blank defaults chain means `release`.

See: [Step 4 — Schedule nightly builds](WORKFLOWS.md#step-4--schedule-nightly-builds).

### My nightly cell says 'not run' - why would a nightly be skipped?

At its time the orchestrator queues a build per cell, and they start as build hosts become free. A cell whose last build is still running skips the night, and a build that finds no free host for 12 hours is not run; a night missed by less than 6 hours still runs. The nightly matrix shows a cell skipped because the previous night still runs as 'skipped', and the others as 'not run' together with the reason.

See: [Step 4 — Schedule nightly builds](WORKFLOWS.md#step-4--schedule-nightly-builds).

### Where do I see last night's nightly results?

In the nightly matrix: the console's Nightlies page shows 14 nights (a build opens its log) and the phone app's Nightlies tab shows 7. There is a row per job and a cell per platform, variant and night with its state: queued, running, passed, failed and where, or not run and why. In the app, a job's page has Run again for the failed cells of its last night.

See: [Step 4 — Schedule nightly builds](WORKFLOWS.md#step-4--schedule-nightly-builds).

### Can a slot build automatically whenever someone pushes to ROOT master?

Yes. On the Schedules tab click + New schedule, choose the job and the kind on commits, and list up to 8 `https://host/path.git@branch` entries separated by `;`, e.g. `https://github.com/root-project/root.git@master`. The list only decides when the job builds: the build still takes its recipes and versions as a nightly does, so following a source branch helps only when the job's recipes build that branch (as dev3 builds ROOT `master`). Follow its recipe repositories fills the list with the community's recipe repository at the branch the job's `release` variable names (else `main`), plus those of its extra recipe repositories that name a branch.

See: [Step 5 — Build on each push (CI)](WORKFLOWS.md#step-5--build-on-each-push-ci).

### I pushed to a followed branch but no CI build has started

The orchestrator reads each branch's head every 2 minutes and waits until the branches have not moved for 5 minutes (30 minutes at most after the first new commit), then builds every cell once for the burst. A job runs one CI build at a time, so commits pushed meanwhile are built together when it ends. Also, a branch just added is not built (its next commit is), an on commits schedule turned off or a paused job follows nothing, and only public repositories can be followed; no webhook or token is used.

See: [Step 5 — Build on each push (CI)](WORKFLOWS.md#step-5--build-on-each-push-ci).

### Do CI builds on push get certified or published to CVMFS?

No: a build of an on commits schedule goes to the binary store only, is never certified nor published to CVMFS and just shows whether the branches build. Its results have their own matrix: the console's CI builds page shows each job's latest 10 builds and the phone app's CI tab its latest 7. A commit never publishes: to keep the latest version published, give the job a publish schedule (it fires at its days and time, or by Publish now).

See: [Step 5 — Build on each push (CI)](WORKFLOWS.md#step-5--build-on-each-push-ci).

### How can I keep the latest bits published in /cvmfs/bits.cern.ch?

In the Bits community, make a job for package `bits` on `x86_64-el8` and `aarch64-el9` that Publishes to the final destination, with Create release view; give it an on commits schedule with the branches `https://github.com/bitsorg/bits.git@main;https://github.com/bitsorg/bits.bits.git@main` and a publish schedule every day at a time of your choice, then Approve it with your passkey. Each commit is built (CI); at its time, and by Publish now after a release, it builds bits `main` and publishes it where a Production build goes, replacing `/cvmfs/bits.cern.ch/bits/views/current/<arch>`, which the CVMFS entry point runs. A commit does not trigger a publish, so a push is published only at the next publishing time or Publish now; what is published is still what the branches hold then.

See: [Step 6 — Publish the latest version to its final destination](WORKFLOWS.md#step-6--publish-the-latest-version-to-its-final-destination), [Publishing the latest version to its final destination](https://gitlab.cern.ch/buncic/bits-console/-/blob/main/README.md#publishing-the-latest-version-to-its-final-destination).

### My scheduled builds land in the per-weekday nightly directory. Can a slot publish to the normal release location instead?

Yes: turn on the job's Publishes to the final destination and give it a publish schedule. Its publishing runs build with `--day=`, so a template's `{day}` is left out and the builds go where a Production build of the Build dialog goes. They fire on the schedule's days at its time, and by Publish now (a commit only builds); a nightly schedule, if any, still publishes by the nightly templates. It publishes only under the job's standing approval.

See: [Step 6 — Publish the latest version to its final destination](WORKFLOWS.md#step-6--publish-the-latest-version-to-its-final-destination), [Publishing the latest version to its final destination](https://gitlab.cern.ch/buncic/bits-console/-/blob/main/README.md#publishing-the-latest-version-to-its-final-destination).

### My slot's publishing run says 'built, not published: no standing approval'. What do I do?

A job publishes to its final destination only under its standing approval in force. An admin of the community (of every group it certifies for) clicks Approve on its row on the Jobs tab, then Use your passkey. The approval lasts 30 days and a number of builds (at most 100; each build that publishes or certifies takes one), and a change of what the job builds or where, or publishing turned on, needs a new one; adding or changing a schedule does not. Then Publish now, or wait for the next publishing time. When it says "the standing approval has N runs left", fewer runs are left than the job has cells, so the night builds without publishing. Approve is offered again when the approval is used up, its 30 days are over, it is revoked, or what the job builds changes.

See: [Step 6 — Publish the latest version to its final destination](WORKFLOWS.md#step-6--publish-the-latest-version-to-its-final-destination), [Step 4 — Schedule nightly builds](WORKFLOWS.md#step-4--schedule-nightly-builds).

### How can I be sure my change will build in CI before I push it?

Run the build inside the builder image of the platform CI builds, e.g. `bits build --docker --architecture x86_64-el9 mylib`. This spins up the official builder container, bind-mounts the current directory (including your local `mylib/` checkout) and runs the build inside it; the docs say that if this succeeds, CI will succeed for the same reason.

See: [Validate in the CI image](WORKFLOWS.md#validate-in-the-ci-image).

### We run our own console instance. What has to be configured for nightly slots and commit CI?

Jobs and their schedules need the orchestrator's build queue, `BITS_ORCH_QUEUE=1`, its database (`BITS_ORCH_DB`), the console's `ops_backend_url`, and WebAuthn for Approve. The instance's time zone is the site setting `console.time_zone`, `BITS_ORCH_WATCH_S` (120 s, at least 30) sets how often branch heads are read, and the worker must reach the repositories' hosts over HTTPS. Details are under "Jobs and their schedules" and "Commit CI" in `backend/README.md` in bits-console.

See: [Step 5 — Build on each push (CI)](WORKFLOWS.md#step-5--build-on-each-push-ci).

### How do I build several communities' jobs as one workflow, e.g. Key4hep on LCG?

On the Workflows page of the console's overall admin view (**🔑 bits-admin** at the top right of the community picker, for bits admins only), or, for a workflow of your own community's jobs, on your community console's Workflows tab as its admin: + New workflow, then add steps, each building a copy of a community's job (its own copy: changing the community's job never changes it, and the workflow says what changed so it can be taken or kept), on the platforms you choose, after the steps it names have succeeded, published to the store or reached CVMFS on the same platform (and the same variant, or else the same compiler and build type, as across communities: LHCb's `lhcb::gcc14::opt` after LCG's `gcc14::opt`). A step's build goes to the build host where the step before it built (to reuse what is there), or to any host once that one has been offline for an hour. Each platform runs top to bottom, so a failure stops only its own platform. Run now, or its own nightly and on commits schedules, start a development run (built to the store only, neither certified nor published), a test run (built and tested: each step's package, also when reused; test packages such as `ROOT-test` or `lcg-stack-test` are steps like any other, which can run in some stages only (runs in: test, release; skipped elsewhere); failed tests fail the step and stop what follows) or a release run (tested as a test run, then its jobs publish under their standing approvals, built from the tag its goal or job names as release=refs/tags/<tag>, each job that certifies or publishes approved as it builds it (a test package's job is built and tested only, from a tag too, with no approval); nothing is published when its tests fail); its goals (saved with its steps) set each step's job variables per stage, e.g. release=LCG_110c in development and test and release=refs/tags/LCG_110d (a tag) in release, and a run or a schedule chooses one; a running run's stage can be changed (Change stage: what still waits builds in the new stage, what fired keeps its own; to a release, what waits is checked first); a run's failed platforms can be retried, and a finished run run again in any stage (the same version: a development run again as a test).

See: [Step 7 — Run several communities' jobs as one workflow](WORKFLOWS.md#step-7--run-several-communities-jobs-as-one-workflow), [Workflows](https://gitlab.cern.ch/buncic/bits-console/-/blob/main/README.md#workflows).

## Communities

### How do I tell bits which experiment's recipes to use?

Check out the community's recipe repository and run bits in it: `bits init <name>.bits && cd <name>.bits` (bits-providers maps the name to the repository), or point `-c` at a checkout. bits follows its `requires:` to the shared pools (e.g. `lhcb.bits → stacks.bits → lcg.bits`) and clones them into `sw/REPOS/`. `BITS_COMMUNITY=<NAME>` or `bits --community <NAME>` (`BITS_ORGANISATION`, its former name, still works) fetches a repository only when `-c` names a directory that does not exist; through the CVMFS entry point it turns on that community's CVMFS reuse and modules.

See: [Adding a provider](https://github.com/bitsorg/bits-providers/blob/main/README.md#adding-a-provider), [How bits uses this repository](https://github.com/bitsorg/bits-providers/blob/main/README.md#how-bits-uses-this-repository).

### How do I build O2Physics for ALICE with bits?

In an empty directory (e.g. `mkdir alice && cd alice`) run `bits init alice.bits`, record the options once with `bits use --architecture slc9_x86-64 --defaults alidist::o2` (ALICE's name for an EL9 machine, which plain bits does not detect) and `bits use build -c alice.bits`, then run `bits build O2Physics`; alidist is fetched automatically. Afterwards `bits enter O2Physics/latest` opens a sub-shell with O2Physics loaded (leave with `exit`). `O2` builds the same way.

See: [Getting started with native bits](https://github.com/bitsorg/alice.bits/blob/main/README.md#getting-started-with-native-bits).

### Should I use aliBuild or native bits to build ALICE software?

Native `bits` with `alice.bits` is recommended and is what the bits-console CI uses; it loads alidist (at branch `master`) through the provider registry together with the fixes and CVMFS layout of alice.bits. The `aliBuild` front-end with a local `alidist` checkout is the legacy path: no registry, legacy `init.sh` and the `alisw/<distro>-builder` images for `--docker`; alice.bits is not used there.

See: [Two ways to build ALICE software](https://github.com/bitsorg/alice.bits/blob/main/README.md#two-ways-to-build-alice-software).

### Which --architecture do I use for ALICE on EL9? Is it x86_64-el9 like the other experiments?

No. ALICE uses aliBuild-style names because the alidist recipes only recognise `slc*` and `ubuntu*` values of `$ARCHITECTURE`: `slc9_x86-64` (EL9 x86-64), `slc9_aarch64` (EL9 ARM64), `slc8_x86-64` (EL8 x86-64), `ubuntu2204_x86-64` and `ubuntu2404_x86-64`. On a matching host the `aliBuild` wrapper detects them itself (it sets `BITS_LEGACY_ARCH=1`; plain `bits` detects `x86_64-el9`). EL10 and Ubuntu 26.04 are not supported by alidist yet.

See: [Prerequisites](https://github.com/bitsorg/alice.bits/blob/main/README.md#prerequisites).

### How do I build ALICE O2 with the o2-epn defaults instead of o2?

Replace `o2` with the alidist flavour you want, e.g. `--defaults alidist::o2-epn`. `alidist::<flavour>` loads `release` and the `alidist` variant from alice.bits plus alidist's defaults for that flavour. Packages reject flavours they do not list in their `valid_defaults`.

See: [Getting started with native bits](https://github.com/bitsorg/alice.bits/blob/main/README.md#getting-started-with-native-bits).

### I want to change compiler flags or a version pin for ALICE O2. Do I edit alice.bits?

No. Compiler flags, disabled packages and version pins come from the alidist flavour (`defaults-o2.sh`, ...), so change them in alidist. alice.bits holds the CVMFS layout and the bits-specific build settings, and its own `grpc.sh` and `vecgeom.sh`, which hide alidist's (change those two in alice.bits); its `defaults-release.sh` must stay, because it hides alidist's legacy ROOT 5 file of the same name.

See: [Notes for ALICE users](https://github.com/bitsorg/alice.bits/blob/main/README.md#notes-for-alice-users).

### Where do ALICE packages end up on CVMFS?

Under `/cvmfs/bits.cern.ch/alice/<install-dir>/Packages/<pkg>/<version>`, with modulefiles in `/cvmfs/bits.cern.ch/alice/<install-dir>/Modules/modulefiles/<pkg>` and architecture-independent packages under `/cvmfs/bits.cern.ch/alice/noarch/`. The install directory follows the OS-first ALICE convention (`el9-x86_64`, `el9-aarch64`, `ubuntu2404_x86_64`), not the architecture string. To check where a package would land, use `bits cvmfs-path -c alice.bits --admin --install-dir <install-dir> --package <pkg> --version <version>-<revision>`.

See: [Notes for ALICE users](https://github.com/bitsorg/alice.bits/blob/main/README.md#notes-for-alice-users).

### Why doesn't the CVMFS bits reuse published ALICE packages? I get a warning that reuse is skipped.

Reuse from CVMFS, and the published CVMFS modules, do not work yet for `alice` (nor for `cms`): the hand-written community table has no prefix for them. For alice, bits cannot expand the `{install_dir}` in alice.bits' modules template (cms.bits declares no CVMFS layout), so their builds skip reuse with a warning. (In an alice.bits checkout `bits q` and `bits enter` do find the published ALICE modules, through its `cvmfs.yaml`.)

See: [Open points](https://github.com/bitsorg/bits.bits/blob/main/README.md#open-points).

### How do I build Athena for ATLAS with bits?

Run `bits init atlas.bits && cd atlas.bits`, record the settings with `bits use --architecture x86_64-el9 --defaults atlas::gcc15::opt` and `bits use build --docker --set release=LCG_110 --set athena_release=release/25.0.75`, then `bits build Athena`, which builds the LCG base, AthenaExternals and Athena. `bits enter Athena/latest` gives you a shell with it; the build architecture is `x86_64-el9-gcc15-opt`.

See: [Getting started](https://github.com/bitsorg/atlas.bits/blob/main/README.md#getting-started).

### Which platforms have pre-built ATLAS binaries? Can I build Athena on Ubuntu?

The ATLAS CI builds `x86_64-el9` (ATLAS targets `x86_64-el9-gcc15-opt`), `x86_64-el8`, `x86_64-el10` and `aarch64-el9`; Ubuntu is not a supported Athena platform. Pass the platform as `--architecture` (on an EL9 machine bits detects `x86_64-el9` itself) and build with `--docker`, the only way to reuse what the ATLAS CI built.

See: [Prerequisites](https://github.com/bitsorg/atlas.bits/blob/main/README.md#prerequisites).

### How do I pick which Athena release is built for ATLAS, and can I build an older one?

Set `athena_release` (default `main`) to the athena ref, e.g. `--set athena_release=release/25.0.75`; it is used by both `Athena` and `atlasexternals`. The ref must use the LCG that `lcg-view` provides (`LCG_110_ATLAS_5` on atlas.bits `main`: Athena 25.0.71 to 25.0.75; Athena 25.0.81 needs `LCG_110_ATLAS_10`, which is on the atlas.bits branch of that name), or the build stops. Athena 25.0.74 and later need gcc15; build an older ref with the compiler it was released with, e.g. `--defaults atlas::gcc14::opt`.

See: [Notes for ATLAS users](https://github.com/bitsorg/atlas.bits/blob/main/README.md#notes-for-atlas-users), [Getting started](https://github.com/bitsorg/atlas.bits/blob/main/README.md#getting-started).

### Building Athena for ATLAS, lcg-view stops with an error. What's wrong?

Most likely no release was given: `lcg-view` stops with an error on the default `main`, because the ATLAS manifest needs an LCG release number. Always pass the release, `--set release=LCG_110`, or record it with `bits use`: it selects the lcg.bits branch every group builds from and is lcg-view's version. (On the atlas.bits branch `LCG_110_ATLAS_10` the release names the ATLAS LCG, `--set release=LCG_110_ATLAS_10`.)

See: [Notes for ATLAS users](https://github.com/bitsorg/atlas.bits/blob/main/README.md#notes-for-atlas-users).

### How do I build the Key4hep stack with bits?

Run `bits init key4hep.bits && cd key4hep.bits`, then `bits use --architecture x86_64-el9 --defaults key4hep::gcc15::opt` and `bits use build --docker --set release=LCG_110`, and `bits build key4hep` for the complete stack (`bits build --dry-run key4hep` first shows what would be reused). `bits enter key4hep/latest` opens a shell with the whole stack. A single package builds the same way, e.g. `bits build DD4hep`.

See: [Getting started](https://github.com/bitsorg/key4hep.bits/blob/main/README.md#getting-started).

### I build Key4hep on my EL9 machine but nothing is reused from CI. Which platforms have binaries?

The Key4hep CI builds `x86_64-el8`, `x86_64-el9`, `x86_64-el10`, `aarch64-el9`, `x86_64-ubuntu2204`, `x86_64-ubuntu2404` and `x86_64-ubuntu2604`. Pass the platform as `--architecture` (on an EL9 machine bits detects `x86_64-el9` itself) and build with `--docker`; without `--docker` bits uses this machine's compilers and reuses nothing the CI built.

See: [Prerequisites](https://github.com/bitsorg/key4hep.bits/blob/main/README.md#prerequisites), [Getting started](https://github.com/bitsorg/key4hep.bits/blob/main/README.md#getting-started).

### How do I use the Key4hep software published on CVMFS without building anything?

Run `/cvmfs/bits.cern.ch/bits/bin/bits --community key4hep -a x86_64-el9-gcc15-opt enter <pkg>/<tag>`. In a grid job use `... setenv <pkg>/<tag> -c ./run.sh` instead; no work directory is needed.

See: [Notes for Key4hep users](https://github.com/bitsorg/key4hep.bits/blob/main/README.md#notes-for-key4hep-users).

### How do I set up nightly or on-push CI builds for Key4hep?

They are set up in bits-console, as jobs with schedules on the Key4hep community's Jobs tab (steps 4 and 5 of Phase 4 of *Working with bits*). The binary store, certification group and manifests repository are supplied by bits-console in CI, not set in key4hep.bits.

See: [Notes for Key4hep users](https://github.com/bitsorg/key4hep.bits/blob/main/README.md#notes-for-key4hep-users).

### How do I build the LHCb externals with bits?

Run `bits init lhcb.bits && cd lhcb.bits`, then `bits use --architecture x86_64-el9 --defaults lhcb::gcc14::opt` and `bits use build --docker --set release=LCG_110`, then `bits build lcg-view`, which builds all LHCb externals, then the manifest and toolchain. `bits enter lcg-view/latest` opens a sub-shell with the externals loaded. To build only the externals, without manifest and toolchain, build `lcg-externals` instead.

See: [Getting started](https://github.com/bitsorg/lhcb.bits/blob/main/README.md#getting-started).

### How do I build LHCb projects like Gaudi or LHCb against the bits-built externals?

Enter a published `lcg-view` with `BITS_CVMFS_PREFIX=/cvmfs/bits.cern.ch/lhcb bits enter -a x86_64-el9-gcc14-opt lcg-view/<version>` (`bits q -a x86_64-el9-gcc14-opt lcg-view` with the same prefix lists them; in an lhcb.bits checkout no prefix is needed; a local build is `lcg-view/latest`), then `source setupLHCb.sh` in that sub-shell. The script comes with `lcg-view`; it sources LbEnv (`/cvmfs/lhcb.cern.ch/lib/LbEnv`) when needed, sets `BINARY_TAG`, `LCG_VERSION`, `LCG_RELEASE_BASE` and `CMAKE_PREFIX_PATH`, and prints the lb-stack-setup settings. Apply them with `utils/config.py` in the stack directory and run `make Gaudi`, in native mode (`useDocker false`), not in lb-stack-setup's Docker container.

See: [Building Gaudi and the LHCb projects](https://github.com/bitsorg/lhcb.bits/blob/main/README.md#building-gaudi-and-the-lhcb-projects).

### Why don't the LHCb externals built with bits have the LCG_110 versions?

lhcb.bits builds the externals at the versions of LHCb's own LCG flavour (now `LCG_108c` `LHCB_11`), not those of the LCG release the recipes come from. They are carried as overrides in `defaults-lhcb.sh`, generated by `tools/lcg-deltas.py` from LHCb's lcg-toolchains; to move to another flavour, regenerate them with that script.

See: [LHCb versions](https://github.com/bitsorg/lhcb.bits/blob/main/README.md#lhcb-versions).

### How do I build FairShip for SHiP?

Run `bits init ship.bits && cd ship.bits`, then `bits use --architecture x86_64-el9 --defaults ship::gcc15::opt` and `bits use build --docker --set release=LCG_110` (on macOS leave out `--docker` and `--architecture`), `bits build FairShip` and `bits enter FairShip/latest`. The build architecture is `x86_64-el9-gcc15-opt`.

See: [Getting started](https://github.com/bitsorg/ship.bits/blob/main/README.md#getting-started).

### Why does the SHiP build rebuild ROOT instead of reusing the LCG one?

ship.bits has its own ROOT recipe (v6.38.00, built with Pythia8, because FairShip uses TPythia8) that replaces the lcg.bits one (v6.40.02, Pythia8 off) for the whole SHiP build; `pythia6` and `GENIE` (FairShip needs GENIE 3) are replaced the same way. Each replacement changes the hash of that package and of everything depending on it, so those are rebuilt for SHiP; everything below them is still reused.

See: [Notes for SHiP users](https://github.com/bitsorg/ship.bits/blob/main/README.md#notes-for-ship-users).

### Where is SHiP software published on CVMFS? Is there a release view?

Under `/cvmfs/bits.cern.ch/ship`, with the packages and modulefiles templates of the shared stacks.bits layout. SHiP has no release views (the release and view templates are empty), so the path does not depend on the release. Preview a path with `bits cvmfs-path -c . --defaults ship::gcc15::opt -a x86_64-el9 --admin --package <pkg> --version <version>-<revision>`.

See: [Notes for SHiP users](https://github.com/bitsorg/ship.bits/blob/main/README.md#notes-for-ship-users).

### How do I build ROOT from the LCG stack with bits?

Build from stacks.bits: `bits init stacks.bits && cd stacks.bits`, then `bits use --architecture x86_64-el9 --defaults gcc14::opt` and `bits use build --docker --set release=LCG_110` (on macOS without `--docker` and `--architecture`), `bits build ROOT` and `bits enter ROOT/latest`. `bits build externals` builds every external and `bits build generators` the MC generators.

See: [Getting started](https://github.com/bitsorg/stacks.bits/blob/main/README.md#getting-started).

### How do --defaults profiles combine for the LCG stack? What does gcc14::opt mean?

Profiles are joined with `::`; `release` is always the base and is prepended automatically, so you name only the overlays. Pick one compiler (`gcc13`, `gcc14`, `gcc15`, `clang`) and then one build type (`opt`, `dbg`), in that order, optionally adding `cuda`; each appends a suffix so the architecture matches the LCG platform name, e.g. `x86_64-el9-gcc14-opt`. A compiler profile is needed for a complete build.

See: [Composing profiles](https://github.com/bitsorg/stacks.bits/blob/main/README.md#composing-profiles).

### Which LCG releases can I build with bits, and how do I select one?

Pass `--set release=LCG_110`: the value names the CVMFS `{release}` level and the lcg.bits branch, and matches what the other groups build; it is not itself part of the package hashes. Otherwise bits takes a `release:` from a chosen profile, else the branch of the stacks.bits checkout (`LCG_110-patches` gives `LCG_110`), else `main`. The release must exist as an lcg.bits branch: currently `main`, `dev`, `LCG_108c`, `LCG_110`, `LCG_110b` (LCG_110 with security upgrades of some packages), `LCG_110c` and `devel`.

See: [Choosing a release](https://github.com/bitsorg/stacks.bits/blob/main/README.md#choosing-a-release).

### Where is the LCG stack published on CVMFS?

Under the prefix `/cvmfs/bits.cern.ch/lcg`: packages in `{prefix}/{arch}/Packages/{pkg}/{tag}`, modulefiles in `{prefix}/{arch}/Modules/modulefiles/{pkg}`, release symlink trees in `{prefix}/releases/{release}/{family}{pkg}/{version}/{arch}` and merged views in `{prefix}/views/{release}/{arch}`. `{release}` collapses for `main`, and MC generators get an `MCGenerators/` family level. Preview a path with `bits cvmfs-path --defaults gcc14::opt -a x86_64-el9 --set release=LCG_110 --admin --kind releases --package ROOT --version v6.40.02` (the preview leaves out the family level).

See: [CVMFS layout](https://github.com/bitsorg/stacks.bits/blob/main/README.md#cvmfs-layout), [Mapping to lcgcmake](https://github.com/bitsorg/stacks.bits/blob/main/README.md#mapping-to-lcgcmake).

### I pushed to a branch of lcg.bits. Will that CI build be published to CVMFS?

No. Nightly builds and builds on each push to a branch of lcg.bits are set up as schedules in bits-console; a build on a push goes to the binary store only, and is neither certified nor published. Publishing and certifying the LCG stack is done by bits-console.

See: [CI and publishing](https://github.com/bitsorg/lcg.bits/blob/main/README.md#ci-and-publishing).

## Contributing to bits

### What lint check should I run before submitting a patch to bits? Can I run ruff format?

CI runs `ruff check .` in check-only mode, configured under `[tool.ruff]` in `pyproject.toml`; install it with `pip install ruff` and run the same check. Do not run `ruff format` or `ruff check --fix`: the hand-aligned 2-space style is kept on purpose and `--fix` would strip deliberate import-availability probes.

See: [Setting up a development environment](DEVELOPING.md#setting-up-a-development-environment).
