# Your first build

This page takes you through one build from start to finish: ROOT, from the LCG stack,
on a Linux machine with docker. Most of it is downloaded, not compiled, because the
community's CI has already built it. At the end you have a shell in which `root` runs.

Follow it as written the first time. The [User Guide](USERGUIDE.md) explains the
choices made here and the alternatives (a native build, macOS, another community).

## What you need

- A Linux machine, x86-64, running AlmaLinux, Rocky or RHEL 9.
  On another system the build works the same, but step 6 does not: what is built for
  EL9 runs on EL9. `bits architecture` prints your machine's platform; if it is one of
  `x86_64-el8`, `x86_64-el10`, `x86_64-ubuntu2204`, `x86_64-ubuntu2404` or
  `x86_64-ubuntu2604`, use that name wherever this page says `x86_64-el9`.
- docker, or podman run by your user. With podman and no `docker` command, first
  `export BITS_CONTAINER_ENGINE=podman`.
- Python 3.8 or later, git and patch.
- Environment Modules (`dnf install environment-modules`): `bits enter` in step 6 uses
  its `modulecmd`.
- Disk space and network for the builder image and the packages.
  <!-- TODO(real run): size of the image and of sw/ after the build -->

## 1. Install bits

```bash
pipx install build-bits
```

([pipx](https://pipx.pypa.io/) installs a Python command in an environment of its own;
`uv tool install build-bits` does the same.) To install it from the sources, or run it
from a git checkout, see the [README](https://github.com/bitsorg/bits#installation).

## 2. Get the recipes

bits builds from a community's recipe repository and is run inside it:

```bash
git clone https://github.com/bitsorg/stacks.bits
cd stacks.bits
```

## 3. Check the machine

```bash
bits doctor
```

It checks Python, git, patch, Environment Modules, the container engine, the work directory,
disk space and the stores, and says what to fix. Go on when it reports no failure and the
container engine line is not SKIP (SKIP: the engine was not found). Before the first build the
work directory line is a WARN: `sw` is not there yet, and the build creates it. A WARN for
Environment Modules can wait until step 6, which needs it.

<!-- TODO(real run): the last lines of `bits doctor` on a machine that passes -->

## 4. Say once what to build for

```bash
bits use --architecture x86_64-el9 --defaults gcc15::opt
bits use build --docker
```

The first line names the platform and, with `gcc15::opt`, the compiler and build
type. The second makes every build run in the platform's builder image. They are
saved in `.bitsuse` in this directory, so the commands below need no options.
`bits use` alone shows what is saved.

## 5. Look at the plan, then build

```bash
bits build --dry-run ROOT
```

Nothing is built and no package is downloaded yet. The first dry run does fetch what the
plan needs: the builder image, the recipe repositories (`sw/REPOS/`) and the git mirrors
of the sources (`sw/MIRROR/`). For each
package ROOT needs, the plan says where it will come from: **from store** (downloaded,
the CI built it), **build** (compiled here), or **installed** (already in `sw/`).
**not needed** marks a package that only serves to build one that is reused, and
**build (unsigned)** one the store has but no signed manifest vouches for.
A summary line counts them.

<!-- TODO(real run): the summary lines of the dry run -->

If most packages say **build**, stop and check step 4: the platform or the defaults
do not match what the CI builds. See
[Finding a platform with pre-built binaries](USERGUIDE.md#finding-a-platform-with-pre-built-binaries).

```bash
bits build ROOT
```

<!-- TODO(real run): how long it takes, and the last lines of a successful build -->

## 6. Use what you built

```bash
bits enter ROOT/latest
root-config --version
exit
```

`bits enter` opens a new shell with ROOT and everything it needs set up; the prompt
shows `[ROOT/latest]`. `exit` returns to your own shell.

## What you now have

Everything is under `sw/` in the `stacks.bits` directory:

| Directory | Contents |
|---|---|
| `sw/x86_64-el9-gcc15-opt/` | the installed packages, one directory each |
| `sw/x86_64-el9-gcc15/` | the compiler, when it was installed: one build serves `opt` and `dbg` |
| `sw/TARS/` | a tarball of each package, as stores share them |
| `sw/SOURCES/`, `sw/REPOS/` | sources, and the recipe repositories bits cloned |

`bits q` lists the packages you can enter or load.

## Where to go next

- [Use the environment without a sub-shell](USERGUIDE.md#6-managing-environments)
- [Work on a package's source](COOKBOOK.md#develop-and-iterate-on-a-single-package)
- [Build your own community's software](USERGUIDE.md#3-quick-start)
- [How bits decides what to rebuild](USERGUIDE.md#how-bits-works)
- [Free disk space](USERGUIDE.md#7-cleaning-up)
