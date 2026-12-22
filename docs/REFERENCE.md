# Bits — Reference Manual

> **See also:** [User Guide](USERGUIDE.md) · [Cookbook](COOKBOOK.md) · [Working with bits](WORKFLOWS.md)

## Table of Contents

> **Note:** Sections §§1–8 (Introduction through Publishing, Trust and Release Tasks) are in [USERGUIDE.md](USERGUIDE.md). This document continues from §9. §§10, 11, 14 and 15, for people who change bits itself, are now in [Developing bits](DEVELOPING.md).

**Where to look:**

| You are… | Start with |
|----------|------------|
| a user running builds | [§16 Command-Line Reference](#16-command-line-reference), [§20 Environment Variables](#20-environment-variables) |
| a recipe author | [§12 Writing Recipes](#12-writing-recipes), [§17 Recipe Format](#17-recipe-format-reference), [§18 Defaults Profiles](#18-defaults-profiles), [§19 Shared Packages](#19-architecture-independent-shared-packages), [§13 Repository Providers](#13-repository-provider-feature) |
| a community admin or CI operator | [Trust-tiered reuse, publishing and signing](#artifact-resolution-order-trust-tiered-reuse), [§21 Binary Stores](#21-remote-binary-store-backends), [§22 Docker](#22-docker-support), [§23 Verification](#23-bits-verify--deployment-verification), [§25 Build Manifest](#25-build-manifest) |
| a bits developer | [§9 Architecture](#9-architecture-overview), then [Developing bits](DEVELOPING.md) |

### Part I — Architecture and Recipes
9. [Architecture Overview](#9-architecture-overview)
12. [Writing Recipes](#12-writing-recipes)
13. [Repository Provider Feature](#13-repository-provider-feature)

### Part II — Technical Reference
16. [Command-Line Reference](#16-command-line-reference)
    - [Work Directory Layout](#work-directory-layout)
17. [Recipe Format Reference](#17-recipe-format-reference)
18. [Defaults Profiles](#18-defaults-profiles)
    - [Forcing or Dropping the Revision Suffix](#forcing-or-dropping-the-revision-suffix-force_revision)
      - [A version that names one build](#a-version-that-names-one-build-no_revision)
19. [Architecture-Independent (Shared) Packages](#19-architecture-independent-shared-packages)
20. [Environment Variables](#20-environment-variables)
21. [Remote Binary Store Backends](#21-remote-binary-store-backends)
22. [Docker Support](#22-docker-support)
    - [22.1 Recipe Sandbox](#221-recipe-sandbox)
    - [22.2 Cross-compilation via QEMU](#222-cross-compilation-via-qemu)
23. [bits verify — Deployment Verification](#23-bits-verify--deployment-verification)
24. [Design Principles & Limitations](#24-design-principles--limitations)
25. [Build Manifest](#25-build-manifest)
26. [CVMFS Publishing Pipeline](#26-cvmfs-publishing-pipeline)

---
# Part I — Architecture and Recipes

## 9. Architecture Overview

Bits is structured as a thin Bash entry point (`bits`) that delegates to a Python backend (`bitsBuild`) for all build-related work. The Python code lives in the `src/bits/` package.

```
bits  (Bash)
  │
  ├─ environment sub-commands (enter, load, unload, printenv, setenv, q, list, avail)
  │    └─ handled directly via modulecmd calls
  │
  ├─ stand-alone commands (store, cvmfs, use, overlay, preload, trace, login, logout)
  │    └─ dispatched to a bits module, before any work-dir setup
  │
  └─ build sub-commands (build, clean, deps, doctor, init, publish, certify, sign, version …)
       └─ bitsBuild  (Python entry point)
            └─ src/bits/
                 ├─ cli.py            runs the sub-command (called by bitsBuild)
                 ├─ args.py           argument parsing
                 ├─ build/run.py      main orchestration loop
                 ├─ recipes/          recipe parsing, defaults, dependency resolution,
                 │                    recipe-repository loading
                 ├─ hashing.py        content-addressable package hashes
                 ├─ build/scheduling/ parallel build scheduler
                 ├─ store/sync.py     remote binary store backends
                 ├─ build/workarea.py source checkout management
                 ├─ scm/              SCM wrappers (git, sl)
                 └─ ...
```

### Architecture string and the `architecture:` template

The architecture string (e.g. `x86_64-el9`) names install dirs, tarballs,
store paths and Docker images. By default it is auto-detected as
`%(_machine)s-%(os)s` (`x86_64-el9`, `x86_64-ubuntu2404`), on macOS and with
`BITS_LEGACY_ARCH=1` (the `aliBuild` wrapper) as `%(os)s_%(machine)s`
(`osx_arm64`, `slc9_x86-64`). A defaults file (typically `defaults-release.sh`) may
override the *layout* with an `architecture:` field — either a literal string or
a template using these `%(...)s` keys (same substitution syntax as recipe
sources):

| key          | example     | notes                                  |
| ------------ | ----------- | -------------------------------------- |
| `%(os)s`     | `ubuntu2510`| distro + version: `el9` for the RHEL family (`slc9` with `BITS_LEGACY_ARCH=1`), or `osx` |
| `%(machine)s`| `x86-64`    | bits-canonical dashed CPU form         |
| `%(_machine)s`| `x86_64`   | uname/underscore CPU form              |

```yaml
# defaults-release.sh
architecture: "%(os)s_%(_machine)s"     # -> ubuntu2510_x86_64
# architecture: "%(_machine)s-%(os)s"   # -> x86_64-ubuntu2510
# architecture: ubuntu2510_x86-64       # literal, no substitution
```

Precedence (for `bits build`): an explicit `--architecture`
always wins and the template is ignored; otherwise a template set by any defaults
file in the chain is rendered against the detected platform; with neither, the
auto-detected default stands. `bits clean` reads no defaults file: with a templated
architecture give it the rendered name, `bits clean -a ubuntu2510_x86_64`. The
other commands (`status`, `deps`, `doctor`, `publish`, `certify`) do not apply the
template either: give them `-a` with the rendered name too. When bits checks whether an architecture is
supported or picks the Docker builder image, it looks only at the distro and CPU
tokens — whatever their order and whether the CPU is spelled `x86-64` or `x86_64`
— so custom layouts work without `--force-unknown-architecture`. The default read
store is chosen by the exact architecture name (`store.read_by_arch`, also for
`<name>-<qualifier>`), else `store.read`.

### CVMFS layout

A defaults profile (typically `defaults-release.sh`) may declare where a build's
packages and modulefiles live on CVMFS, so the reuse paths are derived from one
place instead of repeated CLI flags. Five optional, templated
top-level fields (templates may use `%(architecture)s`, the effective combined
architecture):

```yaml
cvmfs_dir:   /cvmfs/sft.cern.ch/lcg/releases   # CVMFS root
install_dir: "%(architecture)s/Packages"       # relative to cvmfs_dir
module_dir:  "%(architecture)s/modules"        # relative to cvmfs_dir
shared_dir:  noarch                           # architecture-independent packages
views_dir:   Views                            # merged release views
```

Fields left out take defaults (`install_dir`: `%(architecture)s`, `module_dir`:
`%(architecture)s/modules`, `shared_dir`: `noarch`, `views_dir`: `Views`), so
setting `cvmfs_dir` alone is enough. bits joins each with `cvmfs_dir` and uses
the result for:

- **provenance:** the resolved paths are recorded in each package's `.meta.json`;
  the release-view tools read `views_dir` from it. Publish paths do not come from
  these fields: they come from the `system:` templates (`prefix`,
  `cvmfs_packages_template`, `cvmfs_modules_template`, see
  [cvmfs.yaml](#the-cvmfs-layout-file-cvmfsyaml)) or from `--cvmfs-target`;
- **reuse:** `--reuse-from cvmfs` resolves the deployed modules tree from the
  same layout (or, if none is declared, from the group's
  `cvmfs_modules_template`), so already-deployed components are set up from
  their published modulefiles. `--remote-store` stays the tarball store; a
  `cvmfs://` store URL is rejected.

Builds that don't set any of these fields are unaffected.

### Build pipeline

```
load repository providers      ← clone any repository-provider packages,
                                 extend BITS_PATH, repeat until stable
        │
resolve packages               ← parse all recipes, resolve the full
                                 dependency graph, sort it (dependencies first)
        │
update source mirrors          ← refresh the reference mirror of each source repo
                                 (not one fetched in the last 8 hours that has the
                                 wanted ref; --force-fetch or BITS_FETCH_TTL=0
                                 always fetch)
        │
        ├─ prefetch in the background (only with a remote store): source archives
        │  and pre-built tarballs
        │  (best effort; anything missing is fetched when needed)
        │
        └─ for each package, dependencies first:
               compute its content hash (includes its dependencies' hashes)
               reuse a matching existing build if there is one (see below);
               otherwise:
                 check out the sources into the build area
                 run the recipe's build script, then pack the install root
                 upload the tarball to the write store (if configured)
```

The console shows each package's position in the selected plan and its current
stage. Source fetching names where the sources come from: the URL or repository
and ref, the local cache, or the store that had the archive. An archive
downloaded from its URL after no store had it names the stores asked. An archive
prefetched in the background is reported as the local cache when the package
checks it out (its prefetch is logged at `--debug`). Configuration, compilation,
and installation are reported separately. For example:

```text
==> [2/16] zlib@1.3.1: Fetching sources from store https://s3.cern.ch/swift/v1/bits-repo (source: https://zlib.net/zlib-1.3.1.tar.gz)
==> [3/16] Python@3.13.11: Fetching sources from https://www.python.org/ftp/python/3.13.11/Python-3.13.11.tar.xz (not found in store https://s3.cern.ch/swift/v1/bits-repo)
==> [3/16] Python@3.13.11: Configuring
==> [3/16] Python@3.13.11: Compiling
==> [3/16] Python@3.13.11: Installing
==> [3/16] Python@3.13.11: done
```

The count includes packages reused from an existing installation or cache and
excludes the internal `defaults-release` package. `--only-deps` counts only the
selected dependencies. With multiple builders, each package keeps its position
from the plan, so messages can arrive out of numerical order. Stage changes also
appear in redirected output and CI logs. Terminal builds retain compiler
percentages within a stage; `--debug` shows the full command output. Stage
transitions are detected from the executed shell commands for Autotools, CMake,
Make, Ninja, Meson, Python builds, and the `Configure`, `Make`, and `MakeInstall`
recipe hooks. Post-install hooks, packaging, and relocation belong to the
installation stage. Recipes using custom tools can mark their own transitions:

```bash
echo bits:stage:configure
# Custom configuration commands
echo bits:stage:compile
# Custom compilation commands
echo bits:stage:install
# Custom installation commands
```

A recipe that does not expose a recognizable command or marker retains the
`Running build recipe` label until installation. Incremental builds use the
same stage detection. Only steps that actually run are shown; cached binaries
report archive unpacking and installation.

### Artifact resolution order (trust-tiered reuse)

Before compiling a package, bits looks for an existing, trusted build of the
*exact same content hash* and reuses it. Tiers are consulted in order — first hit
wins — and each has its own root of trust:

1. **A deployment linked with `--symlink-packages-from`** — packages installed
   under that root are linked into the work directory (with `--symlink-policy
   strict`, the default, only on a build-hash match).
2. **CVMFS**, when reusing a deployed release (`--reuse-from`) — the published
   read-only tree. Trusted by CVMFS itself: the repository is signed at Stratum-0
   and the client verifies it against the repo key in `/etc/cvmfs/keys`. No extra
   bits-level attestation is needed for these artifacts.
3. **Local store on the build node** (already-unpacked `INSTALLROOT`, then
   `$WORK_DIR/TARS`) — artifacts this node built or fetched earlier. Trusted
   (produced here).
4. **Remote archive (S3/HTTP), verified against a signed manifest** — content-
   addressed tarballs. Integrity comes from the content hash + `tarball_sha256`;
   *authenticity* comes from a signature-verified release manifest: a tarball is
   reused only if its hash appears in a trusted signed manifest **and** its
   sha256 matches. This is what makes a public archive safe to reuse from.
5. **Build from source** — the fallback; the source archive is integrity-pinned
   by the recipe's `source_checksums`. Trusted by construction.

By default, reuse at any tier requires an exact content-hash match. The hash
covers the recipe, its sources and patches, and the hashes of all its
dependencies (including the defaults package); the store keys each artifact by
architecture *and* hash. A hit is therefore the artifact bits would otherwise
have built. The one exception is `--reuse-policy relaxed` (CVMFS tier only, for
local development): it also reuses a deployed package of the same version
without a hash match. Such a build is refused at build time when it has a write
store (`--write-store`); `bits publish` and `bits certify` do not check it, so do
not publish its result.

`--no-remote-store` disables the S3/HTTP archive tier (a `--write-store`, if
given, is still read from). CVMFS reuse is controlled separately, by
`--reuse-from`. The local store and build-from-source always remain.

#### Signing and verifying the archive tier

Reuse from the remote archive (tier 4) is controlled by these `bits build` options:

- `--sign-manifest KEY.pem` — after a successful build, sign the build manifest
  (`MANIFESTS/bits-manifest-<package>-<timestamp>.json`, the file
  `bits-manifest-latest.json` points to) with an Ed25519 private key. The detached
  signature is `<that file>.sig`; give that file, not the `latest` link, to
  `--trust-manifest`. Run this on the release/CI
  host that produced the archive; the private key never ships.
- `--trust-manifest URL|PATH` — the signed release manifest a consumer trusts as
  the authority for archive reuse. Its signature is verified against the public
  keys shipped in `src/bits/etc/keys/` (plus `$BITS_TRUST_KEYS` and
  `~/.config/bits/keys`).
- `--require-signed-reuse` (the default) — fail closed: a tarball fetched from
  the remote store is reused only when a trusted signed manifest lists its hash
  **and** its sha256 matches. Unlisted or sha256 mismatch → discard and rebuild,
  with a warning. A tarball a build in this work dir packed is not checked while it
  is unchanged (the build records its sha256 in `PACKED/`); any other tarball found on
  disk is, whether a download an interrupted run left or one another bits process
  fetched. A refused tarball is moved to `QUARANTINE/` (kept, never unpacked, removed by
  hand); one that was on disk before the fetch is then asked of the store once more.
  When the signed manifests vouch for nothing (none could be read, as offline), a
  tarball is not reused but left where it is.
  Tarballs packed before bits recorded them are checked once, also without a remote
  store. A CI cache of the work dir must keep `PACKED/` with `TARS/`. CVMFS artifacts
  are unaffected.
  Maximal reuse is the default: with no `--trust-manifest`, a build trusts
  every signed manifest present in the store, under `system: trust_manifest_prefix`
  (default `MANIFESTS/common-manifest`; several prefixes, comma-separated, are
  tried in order, and for each architecture the first that has a manifest is
  used). An entry names an architecture and a hash, as the store keys its
  objects; an object two verified manifests certify with different sha256 is
  trusted by neither. Scope it with `--trust-groups`, or turn verification off
  with `--no-require-signed-reuse`. A build writing through bits-store stops when
  no signed manifest can be read (a wrong /MANIFESTS binding would hide the revision
  markers too), unless none exists and the store's /MANIFESTS holds the orchestrator's
  marker (`orchestrator.json`): an architecture's first build, which reuses nothing.
  Every build fetches the manifests afresh (an unchanged one is revalidated with
  its ETag, not downloaded again) and verifies and parses the same bytes; a
  manifest that cannot be fetched trusts nothing. Besides signature and expiry,
  a numbered manifest (`sequence`, as the orchestrator writes them) is checked
  against the highest number this node has verified for its issuer and
  architecture, as signed by that key (another trusted key cannot use up an issuer's
  numbers) (`~/.bits/trust-sequence.json`, or `$BITS_TRUST_SEQUENCE_STATE`):
  an older one put back is refused. Each key counts on its own: a key no longer
  used should leave the trust directory, as until then its last manifest can be put
  back, bounded by `expires`. On a runner whose home is fresh for every job
  (docker or Kubernetes executors), point `$BITS_TRUST_SEQUENCE_STATE` at a file
  in a kept directory (e.g. `/cache/bits/trust-sequence.json`); without that only
  `expires` bounds a rollback, and bits warns about a manifest that has none.
- `--trust-groups G1,G2,…` — scope reuse by group. The signed common manifest may
  tag each entry with a `group`; with `--trust-groups` a consumer trusts only
  those groups plus the always-trusted `common` base (untagged entries count as
  base). Omit it to trust every signed entry. Produce group tags at certification
  time with `bits sign --group GROUP`.
- `--reuse-beacon URL` (or `$BITS_REUSE_BEACON`) — report the hashes this build
  reused from the store to `<URL>/api/reuse` (best effort, in the background; it
  never blocks or fails the build). Only small references are sent, never
  artifact data. This lets the console see which stored artifacts are in use.

#### Publishing and certifying a build — `bits publish`, `bits certify`

Three commands, one per step:

| Command | What it does | Credentials |
|---|---|---|
| `bits publish` | uploads the latest build (or `--manifest M`) to the S3 store, with its per-architecture BOMs | `~/.bits/s3keys` |
| `bits certify` | makes that build trusted: uploads whatever is still missing and gets a passkey approval; the store's bits-orchestrator certifies it | `~/.bits/s3keys`, a passkey |
| `bits sign` | merges the BOMs, validates them against the store and signs — in a store without bits-orchestrator, run by its key holder | the signing key |

`bits certify` on its own:

1. uploads anything not yet in the store (idempotent, so it is harmless after
   `bits publish`);
2. asks bits-console to pre-approve the build and prints a QR code, the approve
   link, and a short code. Open the link on your phone, check that the code
   matches, and approve with your passkey. The link and the code come together, so a
   message that carries both proves nothing: check that the address and time the
   page shows (the request as bits-console saw it) are yours. The approval binds the
   build's exact package hashes;
bits-orchestrator then certifies the build from its pre-approval, as soon as the
build is in the store. If the approval is refused or times out, nothing is certified.

`bits certify` needs a store whose certified set bits-orchestrator owns: it has
`MANIFESTS/orchestrator.json`. Any other store is refused before anything is
uploaded. In a store bits-orchestrator owns, `bits sign` refuses
to sign, as it does in one whose marker cannot be read;
`bits store rm --stale-boms --manifests-dir` and `bits compliance
--enforce` request decertify actions from bits-console (`--console`, your
`bits login` session) instead of removing BOM files or re-signing with `--key`; and
`bits store rm` never deletes the orchestrator's signed manifests, nor its marker
unless named exactly with `--raw` and `--force`. `--enforce` asks for each restricted package to be taken out of the
BOMs of every group you administer (`decertify-package`: each BOM is replaced by
itself without it, so the builds' other packages stay certified). Signing a store
without bits-orchestrator again removes the marker, once the worker no longer owns
the set (it would write it again): `bits store rm --raw MANIFESTS/orchestrator.json --force`.
The marker is not signed: whoever can write that key in the store decides whether bits
leaves signing to the orchestrator (with it) or a holder of a signing key signs (without).

The manifests repository (bits-manifests at CERN) is then the certified set's mirror,
no longer where anything is signed or merged: bits-orchestrator commits every change
to the set there, an account and a backup copy of all the manifests that cannot be
easily altered (only its bot pushes to `main`, and git keeps every earlier version).
The repository's merge requests and sign pipeline below are for a store
bits-orchestrator does not own.

`--group` and `--console` default from the active
defaults' `system:` block (`--console` after `$BITS_CONSOLE_URL`), and `--console`
last from the site configuration's `console.backend_url` (`https://bits.cern.ch`
at CERN), so a configured community just runs `bits certify`:

```yaml
system:
  certify_group:    ship
  console_url:      https://bits.cern.ch
```

These live under `system:` because they are publish policy, not part of any
package hash. `--approval none` only publishes, without asking for an approval, for
builds approved elsewhere (a bits-console build is pre-approved in the browser).
`--console-cafile PEM`
trusts a private CA; `--console-insecure` allows a plain-http console for the
pre-approval on a trusted testbed, and only skips the certificate check where a
token goes to the console.

#### Signing — `bits sign`

`bits sign <manifests…> --key <ed25519.pem> -o common-manifest.json` merges
published build manifests into one signed common manifest (the trust unit), after
validating every hash against the S3 store (`--remote-store`). Instead of a local `--key`, CI can sign through a signing
proxy (`--sign-via-proxy`). An entry's group is its BOM's directory
(`manifests/<group>/`), else `--group`; an entry naming another is refused.
`--no-store-check`
does an offline dry merge. `--digest-cache FILE` keeps each store tarball's sha256
(by key, ETag and size) so an unchanged one is not hashed again; its entries are
signed as they are, so FILE must be the signer's alone (never a shared CI cache).
In the manifests-repo CI,
`--require-approval --admins ADMINS` refuses to sign unless the certifier is an
authorised admin. The identity is established in one of three ways (in order):
`--certifier USERNAME` (taken as given, from a caller that authenticated it: the
manifests CI's merged merge request author; no API call); `--certifier-token PAT`
(identify via `GET /user`); or, failing both, reading who approved the merge
request that merged `$CI_COMMIT_SHA` into `$CI_COMMIT_BRANCH`. See the
`bits-manifests` repo for the pipeline scaffolding.

Offline freshness: `--valid-days N` stamps an `expires` timestamp and
`--source-commit SHA` (default `$CI_COMMIT_SHA`) records the certified commit. A
consumer rejects a signed manifest whose `expires`
has passed — fail-closed, so a stale manifest cannot be replayed offline. A
manifest without `expires` never expires (backward compatible). See `src/bits/etc/keys/README.md`
for key rotation using the multi-key trust anchor.

Certifier identity and authority:

- `--admins FILE` is an overall/per-group admin policy. Lines `@handle` or
  `* @handle` are **overall** admins (can approve/override any group; mirrors
  bits-console `bits_admins`); `<group> @handle` lines are that group's admins
  (mirrors per-community `admins`). A `&group-path` token resolves to that GitLab
  **group's live members** via the API at certify time (so the list never needs
  manual syncing): its active members at Developer level or above, but for
  access-token bots (`group_<id>_bot_…`, `project_<id>_bot_…`) and service accounts
  (`service_account_…`), while explicit `@handle` entries remain as a manual override.
  A group ref that can't be resolved (API/permission failure) is skipped with a
  warning, so literal admins keep working. `--changed-groups G1,G2` scopes the
  check to the groups changed in the MR (else every group present).
- Identity: with `--certifier-token PAT` (or `$BITS_CERTIFIER_TOKEN`) the
  initiating admin's own GitLab PAT authenticates them via `GET /user` — an
  unforgeable identity — which must be an authorised admin and is recorded as
  `certified_by` in the signed manifest. Each package's `approvals` there holds
  who uploaded it when not its build (`stored_by`; a named uploader over
  `unknown`), then each certification of a BOM listing it that the BOM records,
  by time (`certified_by`, `certified_at`). The console's certifier stamps the
  BOMs it puts in the set; certifying a build again does not change them. The
  chain is as trustworthy as what writes the set's BOMs (the console's worker
  when it owns the set, else the manifests repository's merge requests), and an
  upload named on a direct S3 store as its `bits-by` metadata, which anyone
  holding the store's write keys sets.
  Without a certifier token, the gate
  falls back to reading who approved the merge request (read-only bot token).
  Either way the certifier identity travels with the signature.
- Per-key group binding: a `key-policy.json` (shipped: `src/bits/etc/keys/`) mapping `key_id -> [groups]`
  restricts which groups each signing key may certify (`"*"` = overall key).
  Enforced both when signing and when a consumer verifies a manifest; with no
  policy file there is no restriction. bits ships a policy with `"default": []`:
  a key of your own (`$BITS_TRUST_KEYS`, `~/.config/bits/keys`) must also be
  enrolled in a `key-policy.json` in a trust directory (`{"<key_id>": ["*"]}` or
  its groups), or the entries it signed are dropped. See `src/bits/etc/keys/README.md`.

Per-platform certification: the store is content-addressed **per
architecture** — object identity is `(effective_architecture, hash)` — so
entries from different platforms can never conflict and certification is
scoped by platform. `bits publish` emits **one BOM per effective
architecture** (`share` — noarch — is just another platform; the arch is in
the BOM file name), and `bits sign --architectures A1,A2` merges,
store-validates and signs only those platforms' BOMs, leaving the other
platforms' signed manifests untouched. A scoped platform whose BOMs are all
gone is re-signed **empty** — deleting a platform's BOMs revokes its entries.
The manifests-repo CI derives the changed architectures from the merge diff,
so validation cost scales with the change, not with the whole store, and one
platform's problem never blocks another's certification. Without
`--architectures` every architecture present is re-derived (full run).

Store objects are **authoritative** for their checksum. Package tarballs are
packed deterministically (see [Build lifecycle with a store](#build-lifecycle-with-a-store)),
but an object packed by an older bits or with a different tar/compressor
toolchain is not byte-identical, so the same content hash re-packed by a later
build can be a different file — expected and benign. An upload that finds an object already
at its designated path keeps it and records **its** sha256 in the build
manifest and BOM (read from the checksum stored with the object; for older
objects without one, bits hashes the object once and records it), so every
manifest converges on the
one stable object that certification verifies. Store objects are never
overwritten.

A BOM can still outlive the bytes it describes: the store was wiped and the
same hashes rebuilt, or two nodes raced to upload one missing object. When two
BOMs disagree on an `(arch, hash)`, certification asks the store and keeps the
entry matching the stored object (one summary warning); it fails closed when
the store confirms none or more than one of the claims. `bits store ls
--stale-boms` lists BOMs no entry of which matches the store any more and at
least one of which it contradicts; `rm --stale-boms` removes them and `verify
--stale-boms` exits 1 while any exist. `--manifests-dir DIR` checks the files of
a local bits-manifests checkout — the copy certify reads, so removing them there
(commit + MR, on a store bits-orchestrator does not own) is what clears the conflict — instead of the store's `MANIFESTS/`
copies. A BOM is never selected when any of its entries still matches the store
or cannot be checked, or when its objects are merely absent.

#### Store garbage collection — `bits store gc`

`bits store gc --trust-manifest <signed-common-manifest>` sweeps unreferenced objects
from the shared S3 store. The roots are every content hash in the *verified*
signed common manifest; any store object whose hash is not a root and is older
than `--grace-days` (default 7) is removed. Each run sweeps one architecture's
store tree (`-a`, default: the detected architecture). It is deliberately
conservative:

- **Fail-closed** — if the manifest does not verify, or verifies to zero roots,
  nothing is swept (an unverifiable manifest never becomes "delete everything");
  only `--allow-empty` permits a sweep with zero roots.
- **Bounded namespace** — only keys matching `TARS/<arch>/store/<shard>/<hash>/<file>`
  with `shard == hash[:2]` and no whitespace/control characters are eligible;
  everything else is skipped.
- **Object-by-object** — deletes individual keys (re-validated at delete time),
  never a prefix/directory delete.

Use `-n/--dry-run` to see what would be swept. Because objects are shared and
keyed by content, dropping one build's roots never deletes an object another
certified build still references.

#### Uploads and certification

Reads need no credentials. Uploading to the S3 store is governed by possession of
S3 credentials (see the `b3://` backend below and the `~/.bits/s3keys` file) — any
user or CI job with write keys can upload artifacts and the build manifest.

Certification (signing) is a separate, deliberate step: a **group admin**
approves the build (in bits-console, or with a passkey via `bits certify`), and
the store's bits-orchestrator then certifies it. In a store without
bits-orchestrator the key holder signs with `bits sign` (manifests-repo CI). By
default, consumers reuse only artifacts listed in a verified signed manifest
(see `--require-signed-reuse` above).

#### Licence compliance and redistribution policy

Recipes carry licence metadata in the YAML front-matter. All of it is
**hash-excluded** (like comments): editing it never changes a package hash, so
licence corrections cost zero rebuilds.

```yaml
license: GPL-2.0-or-later        # SPDX id (LicenseRef-* for custom licences)
acknowledgment: "This product includes …"   # attribution text, if required
redistributable: none            # all | binaries | sources | none
```

`redistributable:` declares which **forms** of the package may be
redistributed — a "no redistribution" licence clause covers both the source
code and the binaries unless it says otherwise:

| Value      | Binaries → store/CVMFS | Source archives → store mirror |
|------------|------------------------|--------------------------------|
| `all` (default) | yes | yes |
| `binaries` | yes | no |
| `sources`  | no  | yes |
| `none`     | no  | no  |

Legacy booleans parse as `all`/`none`; an unrecognised value fails **closed**
(`none`, with a warning) — a typo must never publish a restricted package.
Enforcement is at every boundary: the end-of-build upload and the bulk
`bits publish` skip restricted binaries (they never enter the BOM either: they
are never certified, and reused only from bits-store's `/restricted`, below), the per-package CVMFS
publish refuses them, and the source-archive mirror (`SOURCES/cache/`) drops
restricted sources while still allowing *fetches* from the mirror. Restricted
packages are still built and usable locally; they just never leave the host, but
for one store: through bits-store with a store token they go to the service's
private `/restricted`, kept apart for the token's community (see "The site's
package store").

Attribution and the GPL source obligation are discharged mechanically: the
build script writes a per-package `NOTICE` into `$INSTALLROOT` when one is
needed (the recipe declares an `acknowledgment:` or a copyleft `license:`),
built from those fields and the source location, and `bits publish`
generates the per-release aggregation — `NOTICE` (required attributions,
every distributed package with its SPDX id, and the licence-excluded list)
plus `LICENSE-SOURCE-OFFER.txt` (where the corresponding sources of every
copyleft component are archived, and for how long) and the release's SBOMs
(`sbom.cdx.json`, CycloneDX 1.6; `sbom.spdx.json`, SPDX 2.3; see `bits sbom`) —
uploaded next to the release's BOMs under `MANIFESTS/<build_id>/` and placed at
the root of a published release view.

`bits compliance` audits it all (see the command reference), and
`bits compliance --enforce` is the admin tool to purge non-compliant packages
from the store and its manifests, and take them out of the signed manifests.

---

## 12. Writing Recipes

A recipe is a file named after its package in lower case (`<package>.sh`, e.g. `python.sh` for `Python`), placed in a recipe repository (by convention a `*.bits` directory). It has two sections separated by a line containing only `---`:

1. A **YAML header** — package metadata, dependencies, and environment.
2. A **Bash build script** — the actual build steps.

Generated packages declared by a repository's `packages.py` may provide a
`generate` callable that returns the complete recipe as a string. This runs in
the bits process, avoiding a subprocess for each generated recipe. Existing
`command` generators keep working. If both are present, bits tries `generate`
first and warns before falling back to `command` if it raises or returns a
non-string value. A callable runs after bits has finished
reading `packages.py` and no longer has its directory on the import path: it
must import what it needs when `packages.py` is loaded, not when it is called.
A callable should avoid side effects: if it fails after
changing state, the fallback command runs with those changes still in place.

The generated recipe text is an input to the package hash. Adopting `generate`
changes a package's hash and causes one rebuild if its returned text differs
from the command's output after recipe hash normalization (which ignores blank
lines and full-line comments). This affects only packages from that generator.

A `packages.py` may define `getPackagesWithDefaults(registry, config_dir, variables)`
in place of `getPackages(registry, config_dir)`. `variables` is the `variables:` of the
active `--defaults` chain (`a::b::c`, merged; `bits build` adds the flavours of `--set`),
so a generator can offer different packages for different defaults. If a `packages.py`
defines both functions, only `getPackagesWithDefaults` is called; if it defines
neither, bits reports it. `bits build`, `deps`, `doctor`, `init` and the discovery of
repository providers all pass the variables.

### Minimal recipe

```yaml
package: zlib
version: "1.2.13"
source: https://github.com/madler/zlib.git
tag: v1.2.13
---
# The script runs in $BUILDDIR; build from a copy, never inside $SOURCEDIR
rsync -a --delete --exclude '**/.git' "$SOURCEDIR"/ ./
./configure --prefix="$INSTALLROOT"
make -j${JOBS:-1}
make install
```

### CMake-based package

```yaml
package: opencv
version: "4.5.3"
source: https://github.com/opencv/opencv.git
tag: "4.5.3"
requires:
  - zlib
  - jpeg
build_requires:
  - cmake
  - ninja
---
cmake -S "$SOURCEDIR" -B "$BUILDDIR" \
      -DCMAKE_INSTALL_PREFIX="$INSTALLROOT" \
      -DCMAKE_BUILD_TYPE=Release
cmake --build "$BUILDDIR" --parallel ${JOBS:-1}
cmake --install "$BUILDDIR"
```

### Annotated Boost recipe (showing environment fields)

```yaml
package: boost
version: "1.82.0"
source: https://github.com/boostorg/boost.git
tag: boost-1.82.0
requires:
  - zlib
  - bzip2
build_requires:
  - Python
env:
  BOOST_INCLUDEDIR: "$BOOST_ROOT/include"
prepend_path:
  ROOT_INCLUDE_PATH: "$BOOST_ROOT/include"
---
rsync -a --delete --exclude '**/.git' "$SOURCEDIR"/ ./
./bootstrap.sh --prefix="$INSTALLROOT" --with-python=$(which python3)
./b2 -j${JOBS:-1} \
     --build-dir="$BUILDDIR" \
     --prefix="$INSTALLROOT" \
     variant=release link=shared install
```

`env`, `prepend_path` and `append_path` values are written into the package's `etc/profile.d/init.sh` and evaluated when that file is sourced (e.g. while a dependent package builds). Refer to the install location as `$<PACKAGE>_ROOT` (here `$BOOST_ROOT`, which bits exports automatically), not `$INSTALLROOT`, which is only valid while the package itself builds. bits already prepends the package's `bin`, `lib`/`lib64` and `lib*/pkgconfig` directories to `PATH`, `LD_LIBRARY_PATH` (`DYLD_LIBRARY_PATH` on macOS), `LIBRARY_PATH` and `PKG_CONFIG_PATH`, so these need not be listed.

For the complete list of YAML header fields and build-time environment variables see [§17 Recipe Format Reference](#17-recipe-format-reference).

### Function-based recipes with bits-recipe-tools

To write a CMake or autotools recipe with less boilerplate, use the optional [`bits-recipe-tools`](https://github.com/bitsorg/bits-recipe-tools) package. It provides a higher-level authoring style using reusable shell function hooks (`CMakeRecipe`, `AutoToolsRecipe`, etc.). Instead of writing a flat Bash build script, you override only the lifecycle hooks that differ from the defaults (`Prepare`, `Configure`, `Make`, `MakeInstall`, `PostInstall`). See [Writing Recipes with bits-recipe-tools](COOKBOOK.md#writing-recipes-with-bits-recipe-tools) in the Cookbook for worked examples.

---

## 13. Repository Provider Feature

A **repository provider** is a recipe that, instead of describing a software package to build, describes *another recipe repository* to load dynamically at dependency-resolution time.

### Why it exists

Normally the set of recipe repositories searched is fixed at startup: the config directory plus whatever `BITS_PATH` (or `--search-path`) names. The repository provider feature lets a recipe itself pull in an additional recipe repository from git, enabling modular recipe sets and nested providers.

### Defining a repository provider

Add these fields to any recipe's YAML header:

```yaml
package: my-extra-recipes
version: "1.0"
source: https://github.com/myorg/my-extra-recipes.git
tag: v1.0

# Mark this recipe as a repository provider
provides_repository: true

# Where to insert the checkout in BITS_PATH: append (default) or prepend.
# prepend takes effect only when granted with --provider-policy (see Provider policy).
repository_position: append

# Optional integrity pin: the build fails if `tag` no longer resolves to this commit
# (full hash or a prefix of at least 7 characters).
# commit: 1a2b3c4d
```

The `source` URL must point to a git repository with `*.sh` package recipes at the root, in `recipes/`, or both. `tag` selects the branch, tag or commit to check out (default: `version`). A provider repository is loaded once per build; a `requires` entry that asks for a different version of an already-loaded provider is ignored, with a warning.

### Always-on providers (`always_load: true`)

A provider recipe can be marked to load unconditionally — before the dependency graph is even traversed — by setting `always_load: true` alongside `provides_repository: true`:

```yaml
package: shared-recipes
version: "1"
source: https://github.com/myorg/shared-recipes.git
tag: stable
provides_repository: true
always_load: true
repository_position: prepend   # honoured only with --provider-policy shared-recipes:prepend
```

Any recipe file in the primary config directory (`-c`/`--config-dir`) that has both flags set is cloned and added to `BITS_PATH` at startup, making its recipes visible to all subsequent dependency resolution without any package needing to declare an explicit dependency on it. This is the recommended way to distribute a curated set of approved recipes across a team. A registry or always-on provider that cannot be cloned is skipped with a warning; the build continues without its recipes.

### The `bits-providers` standard repository

Bits ships a **built-in default provider** pointing at the official `bitsorg/bits-providers` repository on GitHub. This repository is the provider registry: it maps each community name to its recipe repository (e.g. `alice.bits.sh`, `lhcb.bits.sh`). Native `bits` loads it automatically on every build; under the `aliBuild` wrapper it is off unless `BITS_PROVIDERS` is set:

```
BITS_PROVIDERS=https://github.com/bitsorg/bits-providers  (default)
```

**Overriding the default** (an empty value falls back to the default; a site configuration that removes `providers.url` leaves native `bits` without a registry):

```bash
# Use a private provider repository instead
export BITS_PROVIDERS=https://github.com/myorg/my-recipes.git@main

# Or for one run only
BITS_PROVIDERS=https://github.com/myorg/my-recipes.git@stable bits build ROOT

# Pin to a specific tag
export BITS_PROVIDERS=https://github.com/bitsorg/bits-providers@v2.0
```

The `@tag` suffix is optional; when omitted, `main` is used. Everything after the first `@` is taken as the tag, so use an `https://` URL here; an SSH URL such as `git@github.com:org/repo` is not supported.

### Front-end choice: native `bits` (provider path) vs `aliBuild` (legacy path)

Which path is used is chosen by the front-end:

- **Native `bits`** uses the **provider path**: `$BITS_PROVIDERS` defaults to the official `bitsorg/bits-providers` registry, so the registry is loaded on every build and a missing recipe directory can be bootstrapped from it (see below).
- **The `aliBuild` wrapper** (it exports `BITS_BRANDING=aliBuild`, `BITS_COMMUNITY=ALICE` and `BITS_REPO_DIR=alidist`) emulates **legacy aliBuild**: the providers default is *empty*, so no registry is loaded and recipes come from a local `alidist` checkout instead. `aliBuild init` clones `alisw/alidist`, `aliBuild build <PKG>` uses it directly, and the legacy build-time `init.sh` is kept (`BITS_LEGACY_INITDOTSH=1`, alidist-compatible hashes; `--legacy-initdotsh` selects it explicitly).

An explicit `$BITS_PROVIDERS` overrides the default in either mode.

### Bootstrapping a recipe repository from the registry

When `-c`/`--config-dir` names a recipe directory that does not exist, native `bits build` bootstraps one through the registry (the default config dir is `.`, which always exists, so this applies only to an explicit `-c`): it follows the `<community>.bits.sh` pointer (`$BITS_COMMUNITY`) in `bits-providers` and clones the recipe repo it names under the work directory; with no community set nothing is bootstrapped. That pointer recipe's own `requires` are then seeded into provider discovery, so a base provider it depends on (e.g. `alice.bits` `requires: [alidist.bits]`) is loaded too — even though it is not a dependency of the package being built.

To check out a recipe repository explicitly for development, name it on `bits init` (the `.bits` convention):

```bash
bits init alice.bits           # resolve alice.bits in the registry, clone it into ./alice.bits
bits init -c alice.bits ROOT   # develop a package beside it (incl. one from a required provider repo)
bits build -c alice.bits ROOT
```

`bits init -c <group> <pkg>` loads the provider chain and seeds it with the checked-out group's registry `requires`, so a package whose recipe lives in a required provider repository (e.g. `ROOT` in `alidist.bits`) is found and checked out side by side.

### Auto-synthesised `bits-providers` package

When `BITS_PROVIDERS` is set (explicitly or via the built-in default), bits automatically synthesises and loads a virtual package named **`bits-providers`** equivalent to writing the following recipe by hand:

```yaml
package: bits-providers
version: "1"
source: <BITS_PROVIDERS URL>
tag: <BITS_PROVIDERS tag>          # defaults to "main"
provides_repository: true
always_load: true
repository_position: append        # prepend only with --provider-policy bits-providers:prepend
```

It is loaded first, before the dependency-driven scan, so its recipes are visible from the very first dependency-resolution pass. The name `bits-providers` is reserved: while `BITS_PROVIDERS` is in effect, an always-load recipe of that name in the config directory is skipped, so the registry is not cloned twice.

### Provider configuration

Per run the registry is set with `$BITS_PROVIDERS`; the default is the site
configuration's `providers.url` (shipped: `bitsorg/bits-providers`), which a site.d
file may change or remove (see [Site configuration](#site-configuration)). An
empty `$BITS_PROVIDERS` falls back to that default; under the `aliBuild` wrapper
there is none. `bits init
--providers` only points you at the variable; no command takes a per-run
`--providers`.

```bash
export BITS_PROVIDERS=https://github.com/myorg/my-recipes.git@stable
```

### Provider policy

By default every repository-provider's checkout is **appended** to `BITS_PATH`, regardless of what its `repository_position` field declares.  This is the safe default: an appended provider can only add new recipes, never silently replace an existing one.

A provider that needs to appear *before* other directories — for example to shadow a recipe in the default repository with a patched version — must be explicitly granted `prepend` access by whoever runs the build, with `--provider-policy`.  Provider recipes cannot self-elevate.

#### Configuration

Grant prepend access with the `--provider-policy` flag (format
`name:prepend|append`, entries comma-separated):

```bash
# Grant one provider prepend access; keep all others at the safe default.
bits build --provider-policy bits-providers:prepend MyPackage

# Multiple entries are comma-separated.
bits build --provider-policy bits-providers:prepend,myorg-extras:append MyPackage
```

Persist it for the current directory with `bits use build --provider-policy …`.
Only `bits build` takes this flag: `bits status`, `deps` and `doctor` resolve with
every provider appended, so for a recipe a prepended provider shadows they show
the other copy.

#### How position is resolved

For each provider, bits evaluates the policy in this order:

| Priority | Source | Effect |
|----------|--------|--------|
| 1 (highest) | `provider_policy` entry for this provider | Exact position used, overrides recipe |
| 2 | Recipe's `repository_position` field, **only if `append`** | Respected as-is |
| 3 (default) | Recipe's `repository_position: prepend` **without policy** | Downgraded to `append`; a warning names the required `--provider-policy` entry |
| 4 | No field in recipe | `append` |

When a provider is about to be prepended (which needs a policy grant), bits compares its recipes with those in the directories already on `BITS_PATH` and warns, listing every recipe it will shadow. The warning is informational and is shown even when the prepend was granted.  The primary config directory (passed via `-c / --config-dir`) is always position 0 in the search order and **cannot** be shadowed by any provider.

#### Example: patching a default recipe

Suppose `myorg-patches` contains a modified `zlib.sh` that you want to take precedence over the version in the upstream provider:

```bash
bits build --provider-policy myorg-patches:prepend ROOT
# WARNING: Provider 'myorg-patches' is being prepended and will shadow 1 recipe(s)
#   already visible from /path/to/bits-providers: zlib
# (expected and intended — the warning is informational)
```

### Precedence for `BITS_PROVIDERS`

| Priority | Source | Example |
|----------|--------|---------|
| 1 (highest) | `BITS_PROVIDERS` environment variable (non-empty) | `export BITS_PROVIDERS=…` |
| 2 (default) | Built-in default (none under the `aliBuild` wrapper) | `https://github.com/bitsorg/bits-providers` |

### How providers are discovered (two-phase)

`bits build` loads providers in two phases before it resolves the full dependency graph:

**Phase 1 — always-on providers:**

1. If `BITS_PROVIDERS` is in effect, clone the registry as the `bits-providers` package and add it to `BITS_PATH` (appended unless `--provider-policy bits-providers:prepend` is given).
2. Clone every recipe in the config directory that has both `provides_repository: true` and `always_load: true` (skipping `bits-providers` if already handled).

**Phase 2 — iterative dependency-driven scan:**

The scan is seeded with the union of:
- the user-requested packages, and
- any top-level `requires` / `build_requires` declared in the active defaults file(s), and
- when the recipe directory was just bootstrapped from the registry, the `requires`/`build_requires` of its registry pointer recipe.

This second seed is what allows a defaults file to trigger provider loading (see [Triggering providers from a defaults file](#triggering-providers-from-a-defaults-file) below).

1. Walk the dependency graph from the seeded list.
2. When a package with `provides_repository: true` is encountered for the first time, clone its source repository into the cache and add the checkout to `BITS_PATH`.
3. Restart the walk — recipes newly visible on the extended path (including further providers) are now reachable.
4. Repeat until stable (no new providers found), for at most 20 restarts.

This naturally handles **nested providers**: a provider whose own recipe repository contains a further provider recipe.

During the walk, an `overrides:` entry for a provider in the active defaults (`source` and/or `tag`, with `%(variable)s` expansion) is applied before cloning, so a defaults profile can point a provider at a fork or branch. Because defaults files can themselves live in provider repositories, bits then re-reads the defaults with the providers on the search path and repeats the scan until the set of provider commits stops changing.

#### Using a local checkout of a provider

To build with your own copy of a provider's recipes, for example while editing `lcg.bits`, check it out in the config directory under the provider's name. Before cloning a declared provider `<pkg>` (in either phase, except the registry itself), bits looks for `<config_dir>/<pkg>/`; if that checkout contains package recipes (under `recipes/` or in a legacy flat layout) or defaults profiles, it is used instead of the remote, with its git `HEAD` recorded as provenance (plus `-dirty` if it has uncommitted changes). So a provider you are editing (e.g. `lcg.bits/` next to `lcg.bits.sh`) is picked up as-is, just as a local package checkout shadows its `source`. Only declared providers are shadowed; bits never picks up undeclared `*.bits/` directories this way. `--force-tracked` disables this (and all local-checkout pickup), forcing the remote clone. For an *undeclared* local sub-repo, put it on `BITS_PATH` with `--search-path NAMES`.

### Triggering providers from a defaults file

A defaults file can load a repository provider for all builds that use it by declaring the provider in a top-level `requires` or `build_requires` field:

```yaml
package: defaults-gcc13
version: "1"

# Pull in the organisation's recipe repository on every build that uses
# defaults-gcc13, even if no individual package lists it as a dependency.
requires:
  - myorg-recipes      # must have provides_repository: true in its .sh file
```

The provider's recipe (`myorg-recipes.sh`) must be findable on the search path: in the config directory, in an always-on provider, or in a provider loaded earlier in the scan. Once cloned, its recipes are visible to all subsequent dependency resolution.

> **Important — provider packages only.** A defaults file's top-level `requires` / `build_requires` only seed the Phase 2 provider scan; they do **not** become build dependencies. Every package already depends on `defaults-release`, so letting the defaults depend on packages would create a cycle (`defaults-release → provider-pkg → defaults-release`); bits therefore drops these fields from the defaults before resolving the build graph. The provider repositories are already on `BITS_PATH` by then, so nothing is lost.

This is subtly different from `always_load: true` on the provider recipe itself:

| Mechanism | When it fires | Scope |
|-----------|--------------|-------|
| `always_load: true` on the provider | Every build, unconditionally | Global — applies regardless of which defaults are active |
| `requires: [provider]` in a defaults file | Only when that defaults profile is active | Per-defaults — different profiles can load different providers |

Both mechanisms are fully backward-compatible: existing defaults files without a top-level `requires` are unaffected.

### Cache layout and staleness

Provider checkouts are cached under the work directory so that identical commits are never re-cloned:

```
$WORK_DIR/
  REPOS/
    <package-lower>/          one directory per provider package
      <short_commit_hash>/    the actual checkout  (cache key = commit hash)
        .bits_provider_ok     written only after a successful checkout
        *.sh                  recipe files live here
      latest -> <hash>        symlink to the most-recently used entry
```

A checkout is reused (cache hit) when `.bits_provider_ok` already exists for the resolved commit hash. If the recipe's `tag` resolves to a new commit, a fresh checkout is made alongside the old one; no stale data is ever overwritten.

**Staleness detection:** Once a provider has a cached checkout, bits refreshes its git mirror on every run (even with `--no-fetch-repos`) so that tag advances in the upstream repository are always detected. This ensures that a team-wide recipe update published as a new tag is picked up on the next build without any manual cache purge.

### Effect on build hashes

A provider's commit does **not** enter the build hash. Each package is hashed from its own inputs (recipe text, sources, patches and its dependencies' hashes), so a new provider commit rebuilds only the packages whose recipes changed (and their dependents), not every package from that repository. The providers of a build and their commits are recorded in the build manifest (`providers`), and each package's `.meta.json` names the repository and commit its recipe came from (`recipe_source`).

The exception is a package that lists the provider itself in its `requires` (a list of the whole pool, such as `lcg-externals`): it depends on the provider package, which is hashed by the commit its `tag` resolves to. That commit is the same whether `tag` names a branch or a tag on it, lightweight or annotated, so as far as the provider goes a release built from a tag has the hashes of a build of the branch at that commit. A provider whose `tag` is a commit id, or a name that could not be found among the repository's refs (bits warns), is hashed by that name instead.

---

# Part II — Technical Reference

## 16. Command-Line Reference

All commands go through the `bits` entry point. `bits help` (or `bits -h`) lists
them by group; `bits help COMMAND...`, the same as `bits COMMAND... --help`, prints
one command's options (`bits help cvmfs stage`).

```
bits [--community NAME] COMMAND [OPTIONS]
bits --version
```

| Option | Applies to | Description |
|--------|------------|-------------|
| `--community NAME` | every command, first | The same as `BITS_COMMUNITY=NAME`. Through the CVMFS entry point it also selects the community's published modules, e.g. `/cvmfs/bits.cern.ch/bits/bin/bits --community key4hep setenv key4hep/2026-10-01 -c ./run.sh` in a grid job. |
| `-h`, `--help` | every command | The commands; after a command, that command's help. |
| `--version` | alone | The bits version. |
| `-d`, `--debug` | all but the module commands, `cvmfs`, `store`, `use`, `overlay`, `preload`, `trace`, `login`, `logout` | Verbose debug output. |
| `-n`, `--dry-run` | `build`, `certify`, `clean`, `init`, `publish`, `prune`, `upgrade` (`compliance`: `--dry-run`; `store rm`, `store gc` and `store upload` have their own `-n`, `cvmfs stage` and `cvmfs publish` their own `--dry-run`) | Print what would happen without doing it. For `bits build`, the build plan (see below). |
| `-a ARCH`, `-w DIR`, `--no-refresh`, `-q`, `--view`, `--archive`, `--dev`, `--shellrc` | module commands | See [bits enter](#bits-enter) and `bits enter --help`. |

More on these options:

- **`--dry-run` with `bits build`**: prints the build plan a real build prints before it starts: per package where it comes from (installed, local tarball, from the remote store, from the reuse overlay, build, or not needed), its recipe source, and a summary. It writes no build manifest, so `bits-manifest-latest.json` stays on the last build. No tarball or source archive is downloaded and nothing is built: the remote store is only listed, which is possible for `http(s)://`, `s3://` and `b3://` stores. The source mirrors and the provider repositories are still cloned or fetched as for a build. A tarball found there that a signed manifest lists is remembered in `<work dir>/.store-cache/` and not asked for again while the manifest lists it (with signed reuse on, the default); deleting that directory only means asking again. The summary says when there is no remote store, and how many packages to build are in the store but not reused, and why (no signed manifest vouches for them, or the Python package `cryptography`, which checks the signatures, is missing).

A command's own options come after it (`bits build -a ARCH PKG`, not `bits -a ARCH build PKG`).

| Group | Commands |
|-------|----------|
| Using software (the module commands) | [`q`, `query`, `list`, `avail`](#bits-query--list--avail), [`enter`](#bits-enter), [`setenv`](#bits-setenv), [`load`, `printenv`](#bits-load--printenv), [`unload`](#bits-unload), [`modulecmd`](#bits-modulecmd), [`shell-helper`](#bits-shell-helper) |
| Building | [`build`](#bits-build), [`status`](#bits-status), [`deps`](#bits-deps), [`doctor`](#bits-doctor), [`init`](#bits-init), `use` (in [bits init](#bits-init)), [`checksums`](#bits-checksums), [`upgrade`](#bits-upgrade), [`stats`](#bits-stats), [`brew`](#bits-brew), [`rpm`](#bits-rpm), [`clean`](#bits-clean), [`prune`](#bits-prune), [`architecture`, `version`](#bits-version--architecture) |
| CVMFS | [`cvmfs`](#bits-store--bits-cvmfs-admin--ci-groups), [`publish`](#bits-publish), [`cvmfs-path`](#bits-cvmfs-path), [`import`](#bits-import), [`overlay`](#bits-overlay-lcg), `preload` (`bits preload --help`) |
| Trust and compliance | [`certify`, `sign`](#bits-certify--bits-sign), [`verify`](#bits-verify), [`sbom`](#bits-sbom), [`trace`](#bits-trace), [`compliance`](#bits-compliance) |
| Binary store | [`store`](#bits-store--bits-cvmfs-admin--ci-groups), [`login`, `logout`](#bits-login) |

Saved arguments from a `bits use` profile are inserted right after the sub-command, before your own (see [bits init](#bits-init)).

---

### bits build

Build one or more packages and all their dependencies.

```bash
bits build [options] PACKAGE [PACKAGE ...]
```

The options, by what they are for:

#### bits build: what to build and with which defaults

Which packages, for which platform and defaults profiles, with which flavours and system packages:

| Option | Description |
|--------|-------------|
| `--defaults PROFILE` | Defaults profile(s); use `::` to combine (e.g. `release::myproject`). Default: `release`. |
| `--flavour NAME[=VALUE]` (aliases `--flavor`, `--set`) | Set a build-wide flavour variable (repeatable, comma-separated): `NAME` is `true`, `NAME=VALUE` is `VALUE`, `!NAME` is `false`. See [Flavours](#flavours). |
| `--pip-build wheel\|source\|all` | How PythonPipRecipe packages install, for this build: `wheel` (prebuilt where pip finds one), `source` (each from its sdist) or `all` (their build tools too). Default: `$BITS_PIP_BUILD`, else the defaults' `system.pip_build`, else `wheel`; see [The site's pip index](#the-sites-pip-index-bits-store). |
| `-a ARCH`, `--architecture ARCH` | Target architecture. Default: auto-detected, or the `architecture:` template from defaults (see [The `architecture:` template](#architecture-string-and-the-architecture-template)). An explicit value here overrides the template. |
| `--force-unknown-architecture` | Proceed even if architecture is unrecognised. |
| `--day DAY` | Value of the `{day}` nightly CVMFS path slot (e.g. `Fri`). Default: the UTC weekday, filled in only when a template uses `{day}`; `''` collapses the slot. Layout only — never hashed. See [bits store / bits cvmfs](#bits-store--bits-cvmfs-admin--ci-groups). |
| `-e KEY=VALUE` | Extra environment variable binding (repeatable); `-e KEY` alone hands the build script KEY's value from bits' environment, as `docker run -e KEY` does, without it appearing on a command line. |
| `--force-rebuild PACKAGE` | Always rebuild PACKAGE from scratch (repeatable; same as `force_rebuild: true` in its recipe). |
| `--only-deps` | Build only the dependencies, not the requested package (e.g. to warm a cache). |
| `--run-tests` | Run the tests (`UnitTest()`, bits-recipe-tools) of every package built and sum them up in `<work dir>/TESTS/summary.json`; a package not built takes the results kept for its hash in the bits-store. A failed test does not fail the build. Default: `run_tests` under the defaults' `system:`. |
| `--test-packages PKG[,PKG...]` | With `--run-tests` (implied): test only the packages named; the others are built as without `--run-tests`, and nothing is recorded or kept for their tests. A name that is no package of the build stops it. For a development build that tests the package worked on, or a release stage that tests only its top-level packages (e.g. `lhcb-stack-test`). |
| `--retest` | With `--run-tests` (implied): then run again, for its tests only, the recipe of each package named (not its dependencies, a development package or one that may not be redistributed; with `--only-deps`, none; with `--test-packages`, only those it names too) with no test result, neither of this build nor kept for its hash; nothing of it is packed, installed or uploaded, and only a pass is kept. `bits test PACKAGE` is `bits build PACKAGE --retest`. |
| `--annotate PACKAGE=COMMENT` | Store COMMENT in PACKAGE's build metadata when it is built or downloaded in this run. |
| `--from-manifest FILE` | Rebuild the packages a manifest JSON file requested (`requested_packages`); versions and tarballs are resolved afresh, not pinned or checked against the manifest. `PACKAGE` is then optional: without it, the manifest's requested packages are built. See [§25 Build Manifest](#25-build-manifest). |
| `--disable PACKAGE` | Do not build PACKAGE nor the dependencies only it needs (repeatable or comma-separated). |
| `--prefer-system` | Always prefer system packages where supported. Also turns off the site's default read store (the defaults' `system: remote_store` still applies): give `--remote-store` to reuse tarballs. |
| `--no-system [PACKAGES]` | Never use system packages for the comma-separated PACKAGES; bare, for any package. |
| `--brew` | **macOS only.** Let a recipe that sources a system library from Homebrew run `brew install <formula>` on demand (during dependency resolution) when the formula is missing. Without it, such a recipe fails with a message naming the formula to install. Exported to recipe `prefer_system_check` scripts as `BITS_BREW=1`. See [macOS Homebrew system layer](#macos-homebrew-system-layer). |
| `--no-auto-patch` | Do not apply recipe `patches:` automatically for any package in this build; each recipe applies them itself. See [Controlling patch application](#controlling-patch-application). |
| `--legacy-initdotsh` / `--initdotsh-from-modules` | How each build's dependency environment is set up: from the dependencies' modulefiles (the default) or from the old build-time `init.sh`. The choice changes package hashes. |
| `--plugin PLUGIN` | Plugin that performs the actual build. |

More on these options:

- **`--flavour`**: gates `(?NAME)` conditional requires/sources/patches and is exported into the build environment (not for a variable declared `export: false`); it overrides a defaults `variables:` entry of the same name.
- **`--no-auto-patch`**: the patch files are still staged in `$SOURCEDIR` and exported as `$PATCH0..$PATCH_COUNT`; each recipe must then apply them itself (e.g. with the `bits_apply_patches` helper). A single recipe or a defaults profile can also opt out with `auto_patch: false`.
- **`--legacy-initdotsh`**: the default (`--initdotsh-from-modules`) derives the environment from the dependencies' modulefiles, the same environment used at run time, so recipes need not rebuild `PYTHONPATH`, include paths etc. by hand. `--legacy-initdotsh` uses the old build-time `init.sh` and gives the same hashes as before, so bits can still reuse **alidist** tarballs. Legacy mode can also be selected with `BITS_LEGACY_INITDOTSH=1` (the aliBuild compatibility wrapper sets it).

#### bits build: directories, recipe repositories and local checkouts

Where the work directory and the recipes are, and which local checkouts are built:

Point `--config-dir` and `BITS_PATH` entries at repository roots. Bits looks for packages at each checkout root first, then in `recipes/` before trying the next checkout. A root recipe or generator still takes precedence over any copy in `recipes/`. When moving a recipe, the root copy stays active until removed. Keep shell helpers outside the recipe search locations. Defaults profiles, `patches/`, `checksums/`, `cvmfs.yaml`, and repository-relative file sources and hooks stay at the root.

| Option | Description |
|--------|-------------|
| `-C DIR`, `--chdir DIR` | Change to DIR first (or set `$BITS_CHDIR`). |
| `-w DIR`, `--work-dir DIR` | Work/output directory. Default: `$BITS_WORK_DIR`, else `sw`. |
| `-c DIR`, `--config-dir DIR` | Recipe checkout root. Default: `$BITS_REPO_DIR`, else `.`. |
| `--search-path NAMES` | Comma-separated recipe sub-repos to search besides the config dir. A relative NAME resolves to `<config-dir>/NAME.bits`; absolute paths are used as-is. Seeds `BITS_PATH` (an explicit `$BITS_PATH` wins). |
| `--reference-sources DIR` | Directory for the local mirrors of git repositories. Default: `<work-dir>/MIRROR`. |
| `--provider-policy POLICY` | Control where each repository provider is inserted into `BITS_PATH`. Format: comma-separated `name:prepend\|append` pairs; every provider defaults to `append`, and this flag is the only way to grant `prepend`. See [§13 Provider policy](#provider-policy). |
| `-u`, `--fetch-repos` | Fetch updates into the source mirrors before building, so a branch (`tag: main`) builds its current commit. The default; a mirror that cannot be fetched (offline) is used as it is, with a warning. A mirror fetched within the last 8 hours (`$BITS_FETCH_TTL` seconds; `0`: always fetch) is not fetched again when the tags the build needs are already in it; branches are always fetched. |
| `--no-fetch-repos` | Do not fetch: a branch builds the commit its mirror already has. Missing mirrors are still cloned. |
| `--force-fetch` | Fetch every mirror now, ignoring the 8-hour window: for a tag moved upstream. It does not by itself rebuild a package (a tag build is identified by the tag name). Not with `--no-fetch-repos`. |
| `--no-local PACKAGE` | Do not use a local checkout for PACKAGE (repeatable). |
| `--force-tracked` | Do not pick up any package from a local checkout. |
| `-z PREFIX`, `--devel-prefix PREFIX` | Version prefix for development packages. |

#### bits build: reusing what is already deployed on CVMFS

Build only the top of the stack on top of a release already on CVMFS (an LCG release, say), or link packages installed elsewhere:

| Option | Description |
|--------|-------------|
| `--reuse-from PATH\|cvmfs` | Reuse components already deployed on CVMFS, found through their modulefiles at this absolute modules-tree path; `cvmfs` takes the path from the defaults. Defaults to `$BITS_REUSE_FROM`. See [Reusing deployed components](#relaxed-cvmfs-reuse). |
| `--reuse-policy {strict,relaxed}` | How a `--reuse-from` component is matched: `strict` (default), only on an exact content-hash match; `relaxed`, any deployed build of the same version. Falls back to the defaults `reuse_policy:` value. |
| `--build-local PKG[,PKG…]` | Packages to always build locally even when they could be reused (e.g. one you need patched), instead of taking them from `--reuse-from`. |
| `--symlink-packages-from ROOT` | Link matching packages installed under ROOT into the local work directory, with private relocated initialization files. |
| `--symlink-policy {strict,relaxed}` | How `--symlink-packages-from` matches: `strict` (default), by build hash; `relaxed`, by architecture, family and version path. Independent of `--reuse-policy`. |

More on these options:

- **`--reuse-from`**: the path is a tree of published modulefiles, unlike `--remote-store`, which is a tarball store. The literal `cvmfs` takes the location from the defaults' top-level CVMFS layout (`module_dir` under `cvmfs_dir`, see [CVMFS layout](#cvmfs-layout)) or, failing that, from `cvmfs_modules_template` (under `system:`). A trailing `::relaxed` or `::strict` also sets the reuse policy (e.g. `cvmfs::relaxed`); it must agree with `--reuse-policy` if both are given.
- **`--reuse-policy`**: with `strict` the result is publishable. `relaxed` accepts any deployed build of the **same version** (revision and hash may differ), for fast local development on top of e.g. an LCG release, so only the top of the stack is built. Relaxed builds have *loose* provenance and cannot be published: combining them with `--write-store` is refused.
- **`--symlink-packages-from`**: ROOT contains `ROOT/<architecture>/[family/]<package>/<version[-revision]>`; shared packages are found under `ROOT/share`, and a family-free layout is supported. No modulefiles are required. An existing local installation with the same build hash is kept as is. Selection skips development packages, virtual packages and `--build-local` entries. Unmatched packages proceed through normal store/build handling. The source installation must remain accessible.
- **`--symlink-policy`**: `strict` requires `.build-hash` to match the computed remote package hash and, with signed reuse on, the signed manifest to certify that hash. `relaxed` does not require a matching hash. Explicit `force_revision` values, including an empty revision, are respected. Otherwise the expected directory label is preferred, followed by sorted versions of the same package version. Relaxed builds have loose provenance and cannot use `--write-store`.

#### bits build: parallel builds and resources

Build several packages at once, share the CPUs and memory between them, and watch the build host:

| Option | Description |
|--------|-------------|
| `-j N`, `--jobs N` | Parallel compilation jobs per package. Default: CPU count. |
| `--parallel [N]` | Number of packages to build at the same time. Bare `--parallel` uses 4; without it the build is serial (the default). With N>1 each build's `$JOBS` is divided across the builders so that together they do not oversubscribe the machine (see [Memory-aware parallelism](#memory-aware-parallelism)). |
| `--oversubscribe FACTOR` | CPU oversubscription factor (≥ 1.0) for the per-builder `-j` share: each package gets `ceil(jobs × FACTOR ÷ parallel)`, still clamped to `-j` and to the (unscaled) memory cap. Falls back to `build_oversubscribe:` in the active defaults, then 1.0. |
| `--unleash-final` / `--no-unleash-final` | Give the final (top-level) package, which builds last and alone, the full `-j` instead of the per-builder share. On by default; only affects `--parallel` > 1. |
| `--critical-path-schedule` / `--no-critical-path-schedule` | Start ready `--parallel` jobs in order of their critical path, so the slowest chain starts first. On by default. Changes only the order, never what is built or any hash. |
| `--build-nice` / `--no-build-nice` | Give concurrent `--parallel` builds staggered OS priorities, so CPU contention degrades gracefully. Off by default; only affects `--parallel` > 1. |
| `--build-nice-step N` | Nice increment between concurrent build slots when `--build-nice` is set: slot *k* → nice `min(k×N, 19)`. `N=1` gives a gentle `0,1,2,3` ladder; larger values separate the slots more aggressively. Default: 5. |
| `--build-nice-boost-after SECONDS` | With `--build-nice`, raise the priority of one long-running straggler at a time after this many seconds. `0` disables. Default: 600. |
| `--auto-resources` | Opt-in for `--parallel` > 1: load the per-package CPU and memory statistics recorded by a previous run, and turn on monitoring to refresh them, so a new build starts only while the machine still has CPU and memory to spare. Off by default (concurrency is then limited only by `--parallel`); explicit `--resources` / `--resource-monitoring` still apply. |
| `--resource-monitoring` | Enable per-package CPU/memory monitoring. **Default: on when `--parallel` > 1**, off for serial builds. |
| `--no-resource-monitoring` | Disable per-package monitoring even when `--parallel` > 1. |
| `--resources FILE` | JSON resource-utilisation file for scheduling. |
| `--monitor` / `--no-monitor`, `--monitor-url URL`, `--monitor-interval SECS`, `--monitor-disk-interval SECS`, `--monitor-instance NAME` | Best-effort background sampler of the build host and the building packages, pushed to a VictoriaMetrics/Prometheus URL. On when a URL is configured (`--monitor-url`, `$METRICS_URL` or `system: monitor_url`), unless `--no-monitor` or `system: monitor: false`; off otherwise, and `--monitor` without a URL only warns. Never blocks or fails the build. |

More on these options:

- **`--unleash-final`**: the final package depends on all the others, so it always builds last and alone. The `mem_per_job` cap still applies to it. `--no-unleash-final` keeps it on the per-builder share. Falls back to `build_unleash_final:` in the defaults `system:` block.
- **`--critical-path-schedule`**: the **critical path** of a job is the longest chain, weighted by recorded build times, from the job to the final target. Build times come from a previous run's `bits_build_stats.json`; without history, depth in the dependency graph is used. `--no-critical-path-schedule` starts jobs in the order they were queued. Falls back to `build_critical_path_schedule:` in the defaults `system:` block.
- **`--build-nice`**: one build runs at full priority and the others are progressively lowered; when a build finishes, the next one moves up. Native builds run under `nice -n N`; `--docker`/podman builds get `docker run --cpu-shares=W`. Memory is still capped separately by `mem_per_job`.
- **`--build-nice-boost-after`**: a watchdog does this so that a single heavy compile does not drag out the end of the build. Native builds: the longest-running lowered build is reniced towards 0 (needs root or `CAP_SYS_NICE`; otherwise a logged no-op). `--docker`/podman builds: a compiler process (e.g. `cc1plus`, `f951`) running longer than this is reniced as root inside the container; this **needs `ps` (package `procps`) in the build image**, see the note below.
- **`--monitor`**: samples load, memory, filesystem and `sw/` size, and pushes to `<URL>/api/v1/import/prometheus`; the URL falls back to `$METRICS_URL`, then the system `monitor_url`. bits-console enables it. The instance and intervals fall back to `system: monitor_instance`, `monitor_interval` and `monitor_disk_interval`; the intervals default to 15 s and 60 s.

**Build-image requirement: `procps`.** With `--build-nice` under `--docker`/podman, the straggler boost finds the compiler process by running `ps` inside the build container, so build images for `bits build --docker` should include the **`procps`** package (`procps-ng` on RPM distros). Without `ps`, bits warns once and skips in-container boosting; the build itself is unaffected. Native builds use `psutil` on the host and need no `ps` in any image.

#### bits build: Docker, containers and the sandbox

Build in a container with your own image, for another Linux or CPU, and isolate the build:

| Option | Description |
|--------|-------------|
| `--docker` | Build inside a Docker container. |
| `--container-engine docker\|podman` | The engine containers run with (default: `$BITS_CONTAINER_ENGINE`, else `docker`). `podman` runs them rootless (see [Rootless podman](#22-docker-support)); also for `bits doctor` and `bits status`. |
| `--docker-image IMAGE` | Docker image to use. Implies `--docker`. Default: derived from the architecture and registry (see [§22](#22-docker-support)). |
| `--docker-extra-args ARGS` | Extra arguments for `docker run`. Implies `--docker`. bits adds, unless given, `--network=host` and `--cpuset-cpus=<host CPUs>`. |
| `-v VOLUME` | Additional volume to mount in the container (repeatable; passed to `docker run`). |
| `--container-use-workdir` | Mount the work directory at the same absolute path inside the container (without this flag it is mounted at `/container/bits/sw`). |
| `--confine-work-dir` | Mount the work directory read-only, but for the package's own paths: its `BUILD/<hash>`, `INSTALLROOT/<hash>`, `TMP/<hash>`, tarball folder, installation, fetch cache and, when it packs its tarball, its record under `PACKED/` and (built with tests) `TESTS/<package>`. A build can then not change another package's files. For shared build hosts; needs `--docker`. See [workDir mount point inside the container](#workdir-mount-point-inside-the-container). |
| `--docker-platform PLATFORM` | Docker `--platform` for cross-compilation (e.g. `linux/arm64`). Inferred automatically from `--architecture`; pass `native` to suppress. Requires QEMU binfmt handlers. See [§22.2 Cross-compilation via QEMU](#222-cross-compilation-via-qemu). |
| `--sandbox MODE` | Sandbox recipe builds: `off` (default), `auto`, `podman`, or `sandbox-exec` (macOS). See [§22.1 Recipe Sandbox](#221-recipe-sandbox). |
| `--sandbox-allow-write PATH` | With `sandbox-exec`, also let builds write under PATH (repeatable). |
| `--sandbox-image IMAGE` | Container image for `--sandbox=podman` when not using `--docker`. Implies `--sandbox=podman`. |
| `--sandbox-network MODE` | Default network restriction inside the sandbox: `on` blocks network access, `off` allows it. A recipe's `sandbox_network:` always wins; falls back to `sandbox_network:` in the active defaults, then `on`. No effect where sandboxing is off. |

#### bits build: source checksums

Check the downloaded sources against the checksums in the recipes:

| Option | Description |
|--------|-------------|
| `--check-checksums` | Warn on source/patch checksum mismatch; continue the build. |
| `--enforce-checksums` | Abort on source/patch checksum mismatch or missing checksum. |
| `--print-checksums` | Print checksums for all sources/patches in YAML format after the build. |
| `--write-checksums` | Add the fetched sources', patches' and git tags' checksums to `checksums/<package>.checksum` after the build. For a whole repository, use `bits checksums`. |

The three `--*-checksums` flags are mutually exclusive. Precedence (highest → lowest): the command-line flag > per-recipe `enforce_checksums: true` > `checksum_mode:` in the defaults profile > `off`. `--write-checksums` is independent, can be combined with any of them, and can also be turned on with `write_checksums: true` in the defaults profile. See [§18 — Checksum policy in defaults profiles](#checksum-policy-in-defaults-profiles).

#### bits build: cleaning up

What is removed after a successful build:

| Option | Description |
|--------|-------------|
| `--no-auto-cleanup` | Keep the build directories after a successful build. |
| `--aggressive-cleanup` | Delete as much build data as possible when cleaning up. |

#### bits build: reporting to CDash

At the end of the run, successful or not, submit the build to a CDash project, as lcgcmake's `ctest_submit` does. Off unless `--cdash` is given:

| Option | Description |
|--------|-------------|
| `--cdash URL` | The project's `submit.php`, e.g. `https://cdash.cern.ch/submit.php?project=Bits` (use `https://`: a redirect from `http://` is not followed). |
| `--cdash-group GROUP` | The CDash group (ctest's `TRACK`). Default: `Experimental`. |
| `--cdash-build-name NAME` | The build's name on CDash. Default: `PACKAGES-DEFAULTS-ARCH`, e.g. `ROOT-release-x86_64-el9`. The site is the host name. |

Each package the run built, took from the store (or this work directory's tarball) or failed on is also a test, named after the package (with `@<version>` when there are two versions of it), so CDash shows a status and time for every package. A passed one is labelled with its outcome in the build manifest, `built_from_source` or `from_store`, as the end-of-run summary counts it, with its start time and build time from the manifest's `started_at` and `completed_at`, and for one built here its `$JOBS`. A failed one has its log excerpt, the same as its build error. Packages already installed, and `defaults-release`, are not tests. Each package that failed is a build error with its log excerpt and the path of its log, and its log (the last 16 MiB) is an uploaded file, `<package>-<version>-build.log`, up to 64 MiB of logs in all (the others are left out, with a warning); a run that stopped before any package failed has one error saying how it stopped. The build manifest is a note. Anyone who can see the project can read these logs. A submission that fails is a warning: it does not change the build's exit code. Ctrl-C and `--dry-run` submit nothing.

#### bits build: binary stores, uploads and downloads

Reuse pre-built tarballs from a binary store, upload what you build to your own bucket, and how downloads run:

| Option | Description |
|--------|-------------|
| `--remote-store URL` | Binary store to fetch pre-built tarballs from; several, comma-separated, are tried in order (e.g. production, then the PR store). Append `::rw` to also upload to a single store (cannot be combined with `--write-store`). Default: the site's (see below). |
| `--write-store URL` | Binary store to upload built tarballs to; several, comma-separated, all receive every built package. Given alone (no `--remote-store`), it is also the read store, except where a default remote store applies (then use `--remote-store URL::rw`). |
| `--no-remote-store` | Disable the default remote store; a `--write-store` is still read from. Without it, an http(s):// or b3:// read store that does not answer (an offline laptop) is noticed once at the start, and the build goes on without it, with a warning. Not when a write store is set. |
| `--insecure` | Do not validate TLS certificates of an `https://` store. |
| `--sign-manifest KEY.pem`, `--trust-manifest URL\|PATH`, `--require-signed-reuse` / `--no-require-signed-reuse`, `--trust-groups G1,G2` | Signed reuse of remote tarballs: on by default (fail-closed), trust derived from the store's signed manifests. See [Signing and verifying the archive tier](#signing-and-verifying-the-archive-tier). |
| `--reuse-beacon URL` | Report reused-from-store hashes to `<URL>/api/reuse` (best-effort; falls back to `$BITS_REUSE_BEACON`). |
| `--s3-endpoint URL` | S3 endpoint for `b3://` stores. Overrides `$S3_ENDPOINT_URL` / `$AWS_ENDPOINT_URL_S3`; default `https://s3.cern.ch`. Set for a **non-CERN** bucket (AWS, MinIO, Ceph RGW). |
| `--s3-access-key KEY` | S3 access key id. Overrides `$AWS_ACCESS_KEY_ID` (prefer the env var — a CI/CD variable or gitlab-runner `environment` entry — so the secret is not on the command line). |
| `--s3-secret-key KEY` | S3 secret access key. Overrides `$AWS_SECRET_ACCESS_KEY`. |
| `--s3-region REGION` | S3 region. Overrides `$AWS_DEFAULT_REGION`. |
| `--s3-addressing-style {auto,path,virtual}` | S3 addressing style for `b3://` stores. MinIO usually needs `path`. Overrides `$S3_ADDRESSING_STYLE`. |
| `--store-integrity` | Record the SHA-256 of each uploaded tarball and verify it every time the tarball is fetched again; a mismatch is fatal. Persist it with `bits use build --store-integrity`. See [§21 Store integrity verification](#store-integrity-verification). |
| `--prefetch-workers N` | Spawn *N* background threads to fetch remote tarballs and source archives ahead of the main build loop, so downloads overlap with compilation instead of blocking the serial preparation pass. Default: `-1` (auto — scales with `--parallel`, capped at 4); `0` disables. No effect without a remote store (`--remote-store`, `--write-store` or the default store). |
| `--fetch-build-requires` | Also fetch or build the build-only dependencies (`build_requires`) of packages reused from a store. By default they are skipped. |
| `--parallel-downloads N` | Maximum concurrent source/tarball downloads the `--parallel` scheduler runs as standalone download tasks (so a checkout overlaps the previous package's build). Default: 2. |
| `--parallel-sources N` | Download up to *N* `sources:` URLs concurrently within a single package checkout. Default: 1 (sequential). |

More on these options:

- **`--remote-store`**: a store behind the site's bits-store is `bits-store+https://host/store` (see [The site's package store](#the-sites-package-store-bits-store)). Without the option, the [site configuration](#site-configuration)'s `store.read_by_arch` / `store.read` is the default (at CERN `https://s3.cern.ch/lcgapp-bits-testing`, where the bits CI builds publish, and ALICE's public store for ALICE's architectures; with `--write-store` alone, or under the aliBuild wrapper, only the latter); a `remote_store:` entry in the defaults `system:` block replaces that default.
- **`--write-store`**: an upload failure to any store fails the package. Revision numbers are chosen from the markers of every read and write store, so the stores never disagree on one.
- **`--fetch-build-requires`**: by default they are **not needed**: the build plan printed before the build lists them as `not needed (build-only, for reused X)`. With the legacy init.sh (alidist: `system: legacy_initdotsh`), one that is not installed is fetched or built anyway, since a reused package's init.sh sources it. If a package planned as reused is built after all (e.g. its tarball is not vouched for by the signed manifest), its skipped dependencies are fetched or built first.

#### S3 store: common CI/CD config with per-runner overrides

The store URL and its S3 connection can be configured entirely through the
environment, so that a bucket is defined once as a **common GitLab CI/CD
variable** and a specific `gitlab-runner` can **override** it locally. Because
GitLab makes a CI/CD variable win over a same-named runner `environment` entry,
the per-host override uses a distinct `BITS_`-prefixed name that bits consults
first. Precedence for every setting (highest first):

1. the command-line flag (`--remote-store` / `--write-store` / `--s3-*`);
2. `BITS_<NAME>` — the per-host override, set in the gitlab-runner `config.toml`
   `environment`;
3. `<NAME>` — the common value, set as a GitLab CI/CD variable;
4. for the store URL only, `remote_store:` in the active defaults' `system:` block;
5. the site's default read store (`store.read_by_arch`, else `store.read`; see [Site configuration](#site-configuration)); not with `--prefer-system`.

S3 credentials, endpoint and region not set by 1–3 are also read from
`~/.bits/s3keys` (see [S3-compatible via boto3](#s3-compatible-via-boto3-b3)).

| Setting | CLI flag | Common var (CI/CD) | Per-runner override (config.toml) |
|---------|----------|--------------------|-----------------------------------|
| Read store / bucket | `--remote-store` | `REMOTE_STORE` | `BITS_REMOTE_STORE` |
| Write store | `--write-store` | `WRITE_STORE` | `BITS_WRITE_STORE` |
| Endpoint | `--s3-endpoint` | `S3_ENDPOINT_URL` | `BITS_S3_ENDPOINT_URL` |
| Access key | `--s3-access-key` | `AWS_ACCESS_KEY_ID` | `BITS_AWS_ACCESS_KEY_ID` |
| Secret key | `--s3-secret-key` | `AWS_SECRET_ACCESS_KEY` | `BITS_AWS_SECRET_ACCESS_KEY` |
| Region | `--s3-region` | `AWS_DEFAULT_REGION` | `BITS_AWS_DEFAULT_REGION` |
| Addressing style | `--s3-addressing-style` | `S3_ADDRESSING_STYLE` | `BITS_S3_ADDRESSING_STYLE` |

A store set as `REMOTE_STORE=b3://mybucket::rw` (or the flag) reads from and
uploads to the same bucket.

**Several buckets, each with its own credentials.** Each `b3://` bucket may have
its own endpoint and credentials: `BITS_S3_<BUCKET>_ACCESS_KEY_ID`,
`BITS_S3_<BUCKET>_SECRET_ACCESS_KEY`, and optionally `…_SESSION_TOKEN`,
`…_ENDPOINT_URL`, `…_REGION` and `…_ADDRESSING_STYLE`, where `<BUCKET>` is the
bucket's name upper-cased with other characters as `_` (`cms-pr` →
`BITS_S3_CMS_PR_…`), or a `[bucket cms-pr]` section in `~/.bits/s3keys` with the
same keys (other sections still count for every bucket, as before). The key, secret and token are taken together from one of these. A bucket
with none of its own uses the settings above. For example, a PR job that reuses
production packages and uploads to the PR bucket:

```bash
export BITS_S3_CMS_PROD_ACCESS_KEY_ID=… BITS_S3_CMS_PROD_SECRET_ACCESS_KEY=…
export BITS_S3_CMS_PR_ACCESS_KEY_ID=…   BITS_S3_CMS_PR_SECRET_ACCESS_KEY=…
bits build --remote-store b3://cms-prod,b3://cms-pr --write-store b3://cms-pr …
```

A package recalled from one store is copied to every write store that does not
hold it yet (each write store is checked first), and so is an installed package
whose local tarball a write store lacks: in the example the PR bucket also
receives the production packages the build reused. If the write stores already hold
different tarballs for a hash, the build manifest records the first store's.
Signed reuse applies to every read store, with the signed manifests of each.
Recipes never see any of these credentials. `bits publish`, `bits store upload`
and `bits store gc` take a list too and work on every store in turn, `bits compliance`
audits (and with `--enforce` cleans) each, and `bits certify` publishes to each
but certifies the build once, as the first store holds it (it warns when another
store holds other tarballs, which signed reuse then rejects). `bits store stats`,
`bits store ls/rm/verify/cat` and `bits cvmfs release` work on one store. With no store and no env vars, the site's default
read store is used (see `--remote-store` in [bits build](#bits-build)), and nothing is uploaded.

**Client requirement — install on the build host, not in the container.** bits
runs the remote-store sync in its own host-side Python process (the system
`python3` that the `bits` wrapper invokes), even for `bits build --docker`; the
container only runs the per-package compile steps. So the S3 client must be
installed on each build (gitlab-runner) host:

- `b3://` stores need **boto3**:
  - Ubuntu/Debian: `sudo apt install python3-boto3`
  - AlmaLinux/RHEL/Fedora: `sudo dnf install python3-boto3` (from EPEL: `sudo dnf install epel-release` first)
  - or, respecting PEP 668: `pip3 install --break-system-packages boto3`
- `s3://` stores need the **s3cmd** binary and an `~/.s3cfg` instead.

The bits-console runner installer (`runner_installer.sh`, part of bits-console,
not of this repository) installs `python3-boto3` automatically on both Ubuntu
and AlmaLinux hosts.

---

### bits deps

Generate a visual dependency graph for a package (requires Graphviz), and/or a
Makefile listing its dependency tree. The virtual `defaults-release` package and
its edges are excluded from dependency output.

```bash
bits deps [options] PACKAGE
```

| Option | Description |
|--------|-------------|
| `--outgraph FILE` | Output PDF file. |
| `--outmake FILE` | Output the package's dependency tree as Makefile rules (`pkg: dep1 dep2`), one per package, dependencies first (alphabetical among equals), with no recipes; the target package is the last rule, so name it when running `make`. Does not require Graphviz. At least one of `--outgraph`/`--outmake` is required. |
| `--runtime-only` | With `--outmake`, follow only `requires` (runtime) dependencies plus `untracked_requires`, and skip `build_requires`, so build-only packages are left out. |
| `--defaults PROFILE` | Defaults profile(s); use `::` to combine (e.g. `release::myproject`). Default: `release`. |
| `-a ARCH` | Architecture for dependency resolution. |
| `--disable PACKAGE` | Assume PACKAGE, and the dependencies only it needs, are not built (repeatable or comma-separated). |
| `--prefer-system` | Resolve as if system packages are used when compatible. |
| `--no-system [PACKAGES]` | Never use system packages for PACKAGES (bare: any). |
| `--neat` | Graph with transitive reduction. |
| `--outdot FILE` | Keep the intermediate Graphviz dot file. |
| `-c DIR`, `--config-dir DIR`, `--search-path NAMES` | Recipe directory and extra recipe sub-repos, as for `bits build`. |

Colour coding in the generated graph: **gold** = requested top-level package; **green-yellow** = runtime-only dependency; **plum** = build-only dependency; **tomato** = both runtime and build dependency. Build-dependency edges are grey, runtime edges blue.

**Recorded at build time.** Each package's `.meta.json` also contains
`dependency_graph`: for every package in its runtime closure (itself included),
the list of its direct runtime dependencies, `untracked_requires` included and
build-only dependencies and `defaults-release` left out. Names and lists are
sorted alphabetically, so the graph does not depend on build order; installation
order can be derived from the edges. (Other recursive dependency lists in the
metadata are sorted too; direct lists keep the recipe's order.) Each entry also
records `pkg_family` and `effective_architecture` (`share` for noarch recipes,
otherwise the architecture the package was built for), while the top-level
`architecture` stays the build architecture. None of this enters the package
hash, but it does change the bytes of newly built tarballs, so existing signed
checksums do not cover rebuilt tarballs.

---

### bits doctor

Check that the system satisfies all requirements for the requested packages, or validate the full build-runner environment with `--runner`. To see, before a long build, which packages are already in the remote store, use [`bits status --check-store`](#bits-status).

```bash
bits doctor [options]                        # is this machine set up to run bits?
bits doctor [options] PACKAGE ...            # recipe system-requirement check
bits doctor --runner [options]               # runner environment validation
```

**Setup mode** (no `PACKAGE`) checks the machine itself: the Python bits runs with and its modules (boto3 is required when a `b3://` store is given; qrcode, for the QR code `bits login` shows, is optional), running as root, git and `patch` (bits applies recipe patches on the host, also for `--docker` builds), a C++ compiler (WARN when missing: only a build on this machine needs one), Environment Modules (`modulecmd`, looked for as the module commands look for it; WARN when missing: `bits enter`, `load` and `setenv` need it, a build and `bits q` do not), the container engine (`--container-engine`, else `docker`; for rootless podman: delegated cgroup controllers, `/etc/subuid`/`/etc/subgid` ranges, storage not on AFS/NFS, SELinux), the work directory (WARN when it does not exist: `bits doctor` does not create it, a build does; FAIL when it is not a directory or cannot be written), disk space, and each `--remote-store`/`--write-store` (reachability; for `b3://`, credentials and bucket access; for `s3://`, s3cmd and `~/.s3cfg`). Each check is PASS / WARN / FAIL / SKIP with a one-line fix; any FAIL gives exit code 1. `--json` is supported. A missing git, patch or compiler is named with its install command (`dnf`, `yum`, `zypper` or `apt-get`; on macOS `xcode-select --install`). The fix for a missing Python module fits how bits was installed: `pipx reinstall build-bits`, `uv tool upgrade --reinstall build-bits`, the virtual environment's `python -m pip install`, or `python3 -m pip install --user`; for a Python the system manages (pip refuses to install into it, PEP 668), the module's system package (e.g. `apt install python3-qrcode`), or bits with pipx or in a virtual environment. bits says the same when a module it needs at startup is missing, before any command runs.

**Recipe-check mode** (with `PACKAGE`) evaluates each package's `system_requirement` and `prefer_system` snippets in the dependency tree and reports which packages can be satisfied by the host and which will be built by bits. The `PACKAGE` positional argument is required in this mode. A work directory that does not exist is a warning (builds made in another directory are not seen); the provider repositories are then cloned into it. One that is not a directory or cannot be written is an error (exit code 1).

**`--runner` mode** skips the recipe scan and instead runs a structured checklist of the build-runner environment. Each check returns PASS / FAIL / WARN / SKIP. WARN is advisory; only FAIL affects the exit code. It is meant for CI build hosts: a missing Docker daemon is a FAIL; it does not check Python modules, and checks the read and write stores only for reachability or the presence of credentials (setup mode also tries a `b3://` bucket), so on a workstation use setup mode instead.

| Check performed | When included |
|-----------------|---------------|
| `git` on PATH | always |
| `patch` on PATH (bits applies recipe patches on the host) | always |
| C++ compiler (`c++`, `g++`, or `clang++`) | always |
| Docker daemon reachable | always |
| QEMU binfmt handler for the target architecture (`-a`) | always |
| Xcode Command Line Tools, XQuartz, Homebrew Brewfile | macOS only |
| podman availability and user-namespace support | always |
| CVMFS repository path(s) accessible and non-empty | `--cvmfs-repos` / `$BITS_CVMFS_REPOS` |
| Work directory (`--work-dir`): WARN when it does not exist (it is not created), FAIL when it is not a directory or cannot be written | always |
| Free disk space in `--work-dir` ≥ `--min-disk` GiB | always |
| Remote store reachable (`https://`: HEAD request; `s3://`: `~/.s3cfg` present; `b3://`: an access key for its bucket set: `BITS_S3_<BUCKET>_ACCESS_KEY_ID`, its `~/.bits/s3keys` section, else `AWS_ACCESS_KEY_ID`) | when a remote store is configured (including the default store) |
| cvmfs-prepub service healthy (`GET <URL>/api/v1/health`) | `--prepub-url` |

| Option | Default | Description |
|--------|---------|-------------|
| `--runner` | off | Validate the full build-runner environment instead of checking package recipes. |
| `--json` | off | Emit a machine-readable JSON report (setup mode and `--runner`). |
| `--cvmfs-repos PATH` | _(none)_ | CVMFS mount path to check (repeatable, `--runner` mode only). Can also be set as `$BITS_CVMFS_REPOS=/cvmfs/a,/cvmfs/b`. |
| `--min-disk GIB` | `10.0` | Minimum free disk in `--work-dir` (setup and `--runner` modes). Less triggers WARN, not FAIL. |
| `-a ARCH`, `--architecture ARCH` | auto-detected | Target architecture. |
| `--defaults PROFILE` | `release` | Defaults profile for dependency resolution. |
| `-w DIR`, `--work-dir DIR` | `$BITS_WORK_DIR`, else `sw` | Work directory: checked for being there and for disk space (setup and `--runner` modes); with `PACKAGE`, where the provider repositories are cloned. `bits doctor` warns when it does not exist and does not create it; one that no build can use is a failure. |
| `--docker` | off | Run recipe checks inside a Docker container, as `bits build --docker` would. |
| `--remote-store URL` | `$BITS_REMOTE_STORE`, `$REMOTE_STORE`, else the site's read store, as for `bits build` | Remote binary store URL(s), comma-separated; each is checked for reachability (and, for `b3://`, its bucket's credentials) in setup and `--runner` mode. Unlike `bits build`, the defaults' `system: remote_store` is not read. |
| `--write-store URL` | `$BITS_WRITE_STORE`, `$WRITE_STORE` | Write store(s); each checked like `--remote-store`, in setup and `--runner` mode. |
| `--no-remote-store` | off | Disable the default remote store. |
| `--insecure` | off | Skip TLS certificate validation when probing an `https://` store. |
| `--s3-endpoint`, `--s3-access-key`, `--s3-secret-key`, `--s3-region`, `--s3-addressing-style` | — | S3 connection for `b3://` stores, as for `bits build`. |
| `--prepub-url URL` | _(none)_ | `--runner` mode: probe the cvmfs-prepub service health. |
| `--disable PACKAGE`, `-e KEY=VALUE`, `--prefer-system`, `--no-system [PACKAGES]` | — | As for `bits build` (recipe-check mode). |
| `--docker-image IMAGE`, `--docker-extra-args ARGS` | — | Image and `docker run` arguments for `--docker`. |
| `-c DIR`, `--config-dir DIR`, `--search-path NAMES`, `-C DIR` | `$BITS_REPO_DIR` (`-c`), `$BITS_CHDIR` (`-C`), else `.` | Recipe directory, extra recipe sub-repos, and directory to change to first. |

**Exit codes (recipe-check mode):** 0 = all requirements satisfied; 1 = missing system packages, compiler/git absent, or a work directory that is not a directory or cannot be written; 2 = no valid defaults combination; 3 = no valid defaults for the package set at all.

**Exit codes (`--runner` mode):** 0 = all checks PASS or WARN; 1 = one or more checks FAIL.

**Example — pre-build system check:**
```bash
bits doctor O2Physics
```

**Example — which packages are already in the store** (`bits doctor --check-store` is gone: it never computed the hashes of a build):
```bash
bits status --check-store \
    --remote-store https://s3.cern.ch/swift/v1/alibuild-repo \
    -a slc9_x86-64 -c lcg.bits ROOT
```

**Example — runner health check (human-readable):**
```bash
bits doctor --runner -a slc9_x86-64 \
    --remote-store https://s3.cern.ch/swift/v1/alibuild-repo \
    --cvmfs-repos /cvmfs/alice.cern.ch
```

**Example — runner health check (JSON):**
```bash
bits doctor --runner --json \
    --cvmfs-repos /cvmfs/alice.cern.ch \
    --remote-store https://s3.cern.ch/swift/v1/alibuild-repo
```

**Environment variables relevant to `bits doctor`:**

| Variable | Description |
|----------|-------------|
| `$BITS_PREREQUISITES_URL` | URL shown when the C++ compiler or git is missing. Defaults to the ALICE prerequisite guide. |
| `$BITS_CVMFS_REPOS` | Comma-separated list of CVMFS paths checked in `--runner` mode (e.g. `/cvmfs/alice.cern.ch,/cvmfs/sft.cern.ch`). |

---

### bits status

See what `bits build` is going to do before it starts compiling: for each package in the dependency tree, whether it would be built or reused (with `--check-store`, also whether the remote store has it), without building anything. Each package is classified into one of the states below. The mirrors are fetched first, as `bits build` does, so a branch resolves to the commit a build would use; with `--no-fetch-repos` the refs are read from the local mirrors only, and a package whose mirror is missing is hashed by its tag or branch name, without a warning: right for a tag, but for a branch not the hash a build would compute.

```bash
bits status [options] PACKAGE [PACKAGE...]
```

To inspect the same deployment selection as a symlink build, use matching
architecture, defaults, deployment root and remote store options:

```bash
bits status -c cms.bits -a el9_amd64_gcc14 -w temp \
  --symlink-packages-from /path/to/sw \
  --remote-store b3://bits --check-store Python
```

`--check-store` checks remote dependencies before status chooses their hashes;
this matters when some dependencies are absent from the deployment root.

| Option | Default | Description |
|--------|---------|-------------|
| `--defaults PROFILE` | `release` | Defaults profile(s); use `::` to combine. |
| `-a ARCH`, `--architecture ARCH` | detected | Target architecture. |
| `-w DIR`, `--work-dir DIR` | `$BITS_WORK_DIR`, else `sw` | bits work directory to inspect. |
| `-c DIR`, `--config-dir DIR` | `$BITS_REPO_DIR`, else `.` | Recipe directory. |
| `--search-path NAMES` | _(none)_ | Extra recipe sub-repos, as for `bits build`. |
| `--set NAME=VALUE` | _(none)_ | As for `bits build` (e.g. `release=LCG_110`), so the packages get the build's hashes. |
| `-C DIR`, `--chdir DIR` | `.` | Change to DIR first. |
| `--reference-sources DIR` | `<workDir>/MIRROR` | Mirror directory for git ref cache. |
| `--no-local PACKAGE` | _(none)_ | Exclude a package from local-checkout detection. May be repeated. |
| `--force-tracked` | off | Ignore all local checkouts. |
| `--disable PACKAGE` | _(none)_ | Exclude a package from the dependency tree. |
| `--force-rebuild PACKAGE` | _(none)_ | Report the named package as needing a rebuild regardless of its hash. |
| `-u`, `--fetch-repos` | on | Clone / fetch reference repos to populate the git ref cache before computing hashes. Requires network access. |
| `--no-fetch-repos` | off | Use only the refs in the local mirrors (offline); a package without a mirror is hashed by its tag or branch name (see above). |
| `--remote-store URL` | as `bits build` | Remote binary store URL(s), comma-separated, looked up in order. Only consulted when `--check-store` is given. Without it, as for `bits build`: `$BITS_REMOTE_STORE`, `$REMOTE_STORE`, the defaults' `system: remote_store`, else the site configuration's read store for the architecture (`store.read_by_arch`, `store.read`). |
| `--write-store URL` | _(none)_ | As for `bits build` (also `$BITS_WRITE_STORE`, `$WRITE_STORE`), so the packages get the hashes of a build that uploads; nothing is written. |
| `--no-remote-store` | off | Disable any remote store, even a configured default. |
| `--check-store` | off | Probe the remote store to detect tarballs not mirrored locally. Adds a network round-trip per uncached package. |
| `--symlink-packages-from ROOT` | off | Report packages that `bits build` would link from `ROOT`. Uses the same architecture, family, version and hash selection. |
| `--symlink-policy {strict,relaxed}` | `strict` | Strict requires the deployed `.build-hash` to match the computed remote hash; relaxed matches the package path. The signed manifest is not checked here. |
| `--build-local PKG[,PKG...]` | _(none)_ | Exclude these packages from symlink selection. |
| `--json` | off | Emit a machine-readable JSON report. |
| `--why` | off | For each `PACKAGE`, say why its hash is not an earlier build's: see "Why a package is rebuilt" below. |
| `--against ROOT` | _(none)_ | Implies `--why`: compare with the builds in `ROOT`, a deployment laid out `ROOT/ARCH/PACKAGE/VERSION` (a work directory, `--symlink-packages-from`) or `ROOT/PACKAGE/VERSION` (CVMFS `Packages/`), or one package's directory. May be repeated; the earlier ones are searched first. |
| `--docker`, `--docker-image IMAGE`, `--docker-extra-args ARGS` | off | As for `bits build --docker`: the system packages are checked in the image, and `own_hash` packages (the toolchain) hash its container fingerprint. Use the build's image to get the hashes of a `--docker` build; without it, the system packages are checked on this host, as `bits build` does. |
| `--container-engine docker\|podman` | `$BITS_CONTAINER_ENGINE`, else `docker` | The engine for `--docker`, as for `bits build`. |
| `--prefer-system`, `--no-system [PACKAGES]` | off | As for `bits build`: always take compatible system packages, or never (for PACKAGES, or all). |

**Package states:**

| State | Meaning |
|-------|---------|
| `already_installed` | Hash matches the installed package; nothing to do. |
| `from_store` | Matching tarball found in the local TARS store; will be unpacked. |
| `from_remote_store` | Tarball only in remote store; will be downloaded then unpacked. Detected only with `--check-store`. |
| `symlink_from_deployment` | Matching deployed package will be linked into the work directory. JSON output includes its `source` path. |
| `local_checkout` | A directory matching the package name exists in cwd; will be compiled from local sources. |
| `local_checkout_unchanged` | Devel package whose content hash has not changed; rebuild would be skipped. |
| `build_from_source` | No cached result found; will be compiled from scratch. |
| `not_needed` | A build-only dependency of reused packages, not installed: `bits build` neither fetches nor builds it (its plan's "not needed"). With the hash policy and no write store, it keeps its remote hash, so what was built with it is shown reused. |
| `hash_unknown` | The hash could not be computed (an error while hashing; a warning names the packages). A missing mirror does not give this state. |

**JSON output** (`--json`):

```json
{
  "architecture": "slc9_x86-64",
  "packages": [
    { "package": "zlib", "version": "1.2.13", "hash": "abc...", "state": "already_installed" },
    { "package": "boost", "version": "1.83.0", "hash": "def...", "state": "from_store" },
    { "package": "ROOT",  "version": "6.32.06", "hash": "123...", "state": "build_from_source" }
  ]
}
```

**Why a package is rebuilt** (`--why`): for each `PACKAGE`, why `bits build` builds it instead of reusing an earlier build. Its hash is compared with the `.meta.json` of an earlier build: in each `--against ROOT`, then in the work directory. For each input that differs it says which; a dependency that changed is explained in turn, down to the package where the change started. When the recipe changed, the commits to it since the earlier build are listed, from git in the recipe's repository. This says more than the build's reuse summary (`rebuilt_because`, e.g. `not found in the store`): which input made the hash new.

```
$ bits status -a x86_64-el9 --defaults dev3 --against $NIGHTLY/Packages ROOT
...
Why:
ROOT 6.36.00: hash 66126365f6, not a1631f8921 as in $NIGHTLY/Packages/ROOT/6.36.00-1, because:
  - dependency hepmc3 changed
  hepmc3 3.3.1: hash 61b341205c, not 63d7a2c236 as in $NIGHTLY/Packages/hepmc3/3.3.1-1, because:
    - recipe changed
      commits to its recipe since then:
        0cf64a2 hepmc3: install the Python bindings to sitearch
```

(Illustrative: the hashes and commit are from a test.) With `--json` the explanation is the report's `why` list: per package its `hash`, the `reference` directory and its `reference_hash`, whether it is `reused`, the `reasons`, `recipe_commits` and the `dependencies` explained.

Of the builds found, the one a dependent was built with is taken first, then the same version, then the newest. The inputs a hash is made of are recorded per package in `.meta.json` (`hash_inputs`) from this version of bits on; an earlier build without them is compared by version, tag, source, `BUILD_EPOCH` and its dependencies' hashes, and when those are the same its own inputs (recipe, sources, patches, environment) are named together.

---

### bits verify

Check that a live deployment matches the build manifest written by `bits build`. See [§23 bits verify — Deployment Verification](#23-bits-verify--deployment-verification) for full details.

```bash
bits verify --from-manifest FILE [options]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--from-manifest FILE` | _(required)_ | Path to the bits build manifest JSON file. |
| `--cvmfs-root PATH` | _(none)_ | Root of a CVMFS tarball store to search first (e.g. `/cvmfs/alice.cern.ch`). |
| `-w DIR`, `--work-dir DIR` | `$BITS_WORK_DIR`, else `sw` | Local bits work directory containing the `TARS/` store. |
| `--no-providers` | off | Skip provider checkout commit verification. |
| `--json` | off | Emit a machine-readable JSON report. |

**Exit codes:** 0 = consistent; 1 = FAIL (hash or commit mismatch, an unreadable tarball, or a manifest of another architecture than this host's); 2 = MISS (tarball not found); 3 = manifest unreadable.

---

### bits trace

Who built, published and approved a file on CVMFS.

```bash
bits trace /cvmfs/bits.cern.ch/atlas/x86_64-el9-gcc15-opt/Packages/ROOT/v6.40.02-2/lib/libCore.so
```

From the file (symlinks of a release view resolved) it finds its package, the `.meta.json` above it: package, version, content hash, the build that compiled it, the recipes' commit and the bits version. The console backend's orchestrator then names the pipeline that published the package (from prepub's measurement records, `BITS_ORCH_PREPUB_URLS`) and the pipelines of the build that compiled it, and for each who requested it and who approved it with their passkey, with the approval's event in the orchestrator's audit chain. Pipelines of communities you do not administer are named by id only. The path need not be mounted: without a `.meta.json` only the publish is shown.

| Option | Default | Description |
|--------|---------|-------------|
| `--backend URL` | `$BITS_BACKEND_URL`, else site `console.backend_url` | Console backend to ask. |
| `--cafile FILE` | system | CA bundle for the backend's certificate. |
| `--json` | off | The answer as JSON. |

It authenticates to bits-console with the session `bits login` keeps for the same URL; without one it shows the package only. `bits trace` does not read `$BITS_CONSOLE_URL`: give `--backend` (or `$BITS_BACKEND_URL`) the URL `bits login` used.

---

### bits login

Logs this terminal in to bits-console and, with `--group`, gets the group's bits-store
token. The console session goes to `~/.bits/console-session` (mode 0600), for 12 hours
(`BITS_CLI_SESSION_TTL` on the console): it is what `bits compliance --enforce`,
`bits store rm --stale-boms` and `bits trace` send to the console, which takes no
GitLab token. The session reaches only what the CLI asks (`/me`, `/ops/certified`,
`/ops/trace`, decertify actions); building, signing and administering stay with the
console's own sign-in. When the console no longer knows it (it lasts 12 hours, and a
console restart forgets it), the CLI says to run `bits login` again. The store token goes to `~/.bits/token` (mode 0600; `$BITS_STORE_TOKEN_FILE` when
set, where bits then also reads it), so the store can be read and written without
storage keys.

```bash
bits login                 # a console session
bits login --group lcg     # and lcg's store token
bits logout                # end the console session, here and on the console
```

`bits logout` removes `~/.bits/console-session` and revokes the session on the console
it came from (a copy of the file stops working too; `--console-cafile` and
`--console-insecure` as for `bits login`); a store token stays until it expires. A
second `bits login` replaces the file without revoking the session it held.

It shows a link (and QR code) to the console's approve page and a code. You open the
link, type the code (the page never shows it; three wrong codes end the request), and
approve with your passkey; the session is yours. For a store token you must be an admin
of the group: it is issued in your name, for a day
(`BITS_STORE_CLI_TOKEN_TTL` on the console), with read and write on the site's
packages and their revision markers (one namespace per site; a stored build is never
replaced), on the group's packages that may not be redistributed (bits-store's
`/restricted`, and those of the groups it is a reader of: they land on this machine)
and on the group's manifests; read on the sources, and adding those no build can
download (`bits store add-source`); and read on the Python package index. A restricted build uploaded
with it is signed and reused like one from CI: by the group's CI and its readers,
with no certification. Only this terminal can collect them:
the link alone does not give them out.

| Option | Default | Description |
|--------|---------|-------------|
| `--group GROUP` | none | The group (community) whose store token to get. |
| `--console URL` | `$BITS_CONSOLE_URL`, else site `console.backend_url` | The console backend. |
| `--token-file FILE` | `$BITS_STORE_TOKEN_FILE`, else `~/.bits/token` | Where the token is written. |
| `--timeout SECONDS` | 600 | How long to wait for the approval. |
| `--console-cafile FILE` | system | CA bundle for the console's certificate. |
| `--console-insecure` | off | Skip TLS verification (a trusted testbed only); never plain `http://`, as the token comes back over it. |

---

### bits sbom

Export a build manifest as a Software Bill of Materials: CycloneDX 1.6 JSON
(`sbom.cdx.json`) and/or SPDX 2.3 JSON (`sbom.spdx.json`). `bits publish`
writes both automatically next to the release NOTICE; this command produces
them on demand from any manifest.

```bash
bits sbom MANIFEST [--format cyclonedx|spdx|both] [-o DIR|-] [--build-id ID]
```

| Option | Default | Description |
|--------|---------|-------------|
| `MANIFEST` | _(required)_ | A bits build manifest (`MANIFESTS/bits-manifest-*.json`). |
| `--format` | `both` | `cyclonedx`, `spdx` or `both`. |
| `-o DIR`, `--output-dir DIR` | `.` | Where to write the files; `-` prints one format to stdout. |
| `--build-id ID` | the manifest's build id | Release name in the SBOM. |

Each built package is a component: the upstream version (the bits revision is
the `bits:revision` property), the tarball SHA-256, the SPDX licence, a purl and,
when the recipe gives one, a CPE (see the recipe field `references`), source
archives with their checksums, the git origin, and bits properties (build hash,
architecture, patches, redistributable, and `bits:pinned_by` when a defaults override or another package pinned its version). The purl is the recipe's own, else
`pkg:pypi/<PYPI_NAME or package>@<version>` for a `PythonPipRecipe`, else
`pkg:github/…@<commit>` for GitHub code, else `pkg:generic/…`.
Dependencies come from the manifest (schema v4 and later): runtime and
untracked `requires` become dependency edges (CycloneDX `dependencies`, SPDX
`DEPENDS_ON`); `build_requires` become a `bits:build_requires` property in
CycloneDX and `BUILD_DEPENDENCY_OF` in SPDX. Packages taken from
the system (`system_packages`) appear as components marked
`bits:provided_by = system`. A recipe with `sbom: tool` (hash-excluded) is a host
tool, run by the stack but never shipped with it (perf, git): its component is
marked `bits:sbom = tool`, and bits-console's scans leave it out of the
vulnerability counts and upgrade plans, as they do a system package only
`build_requires` reach. Older (v3) manifests have no dependency edges:
their SBOM lists components only. A recipe `license:` that is not a valid SPDX
expression is kept verbatim (a licence name in CycloneDX, a declared
`LicenseRef-bits-…` in SPDX), so both files stay valid. URLs lose any credentials, and a local (non-URL) source
is not exported. The output is deterministic: the same manifest and bits
version give byte-identical files. The SBOMs `bits publish` uploads carry the
stored tarballs' sha256, as the BOM does.

The console backend serves a published build's SBOMs to its community's admins and
developers (`GET /ops/builds/{pipeline}/sbom?format=cyclonedx|spdx`); the console draws the
CycloneDX one as a report of its components and dependencies. With
`BITS_ORCH_SCANNER_URL` (the sbom-scanner service of bits-services, grype), the
worker scans every published build's SBOM, and again whenever the vulnerability
database is newer or a newer pipeline publishes the build (a re-run, which writes
its SBOM anew; a re-publish replays the old build manifest, and so the old SBOM); the report then shows the build's vulnerabilities, and
`GET /ops/sbom/scans?community=&flagged=` lists the scanned builds, most severe
first (the console's Vulnerabilities page). A package is checked only through
its purl or CPE (the recipe field `references`, or the distribution's package for
one taken from the system); each scan counts the components a scanner can
identify, and a build with none is not scannable: its zero findings say nothing.
`GET /ops/sbom/history?community=&days=` gives each release's open findings by
severity and their risk over time: a release is a community's top-level package
(its compiler and build-type variants share their sources), recorded once a day
from its newest scanned build (earlier builds at their publish days, with their
counts when recorded). A release its community's admins hid (`POST
/ops/sbom/history/hidden` `{community, top, hidden: true}`; `false` shows it again)
is left out of it and only listed under `hidden`; it is still recorded.

A scan also indexes the SBOM, for the admins of the build's community:
`GET /ops/sbom/packages?name=&version=` lists the scanned builds that contain a
package (by its SBOM name or its bits name; `2.9` or `2.9.x` covers 2.9.13, not
2.90), with its findings, and `GET /ops/sbom/vulnerabilities/{id}` the builds a
vulnerability was found in. They triage findings (`POST /ops/sbom/triage`): a
vulnerability is `not_affected` (with a CycloneDX justification), a
`false_positive` or `will_not_fix` (an accepted risk) in their community, for
one version of a package, every version of it or every package, or for every
vulnerability of a package, now and later (`vuln_id` `*`: one taken out of the
analysis, such as a host tool; its licence findings stay), with a reason
and an optional expiry in days; revoked with `POST /ops/sbom/triage/{id}/revoke`.
Both are events. The findings a rule covers are left out of the effective counts
of `/ops/sbom/scans`, and `GET /ops/builds/{pipeline}/sbom?vulnerabilities=1`
serves the SBOM with its findings and the rules as CycloneDX `analysis` (VEX).
So are, with no rule, the findings of components the stack does not ship
(`not_shipped`, counted apart): host tools (`bits:sbom = tool`), what only host
tools use at run time, and system packages outside the runtime closure of what
the release asks for (only `build_requires` reach them); the served SBOM marks them
`not_affected` with `bits:not_shipped`, and the upgrade plans skip them.
A job with *Development head* (`head`) builds its package's development branch:
in the builds it fired, while that package's version is a branch (`master`, not
a release), its findings a release fixes are left out too (counted with the
triage's), served `not_affected` with `bits:head`, the job's name and who claimed
it (the admin who turned *Development head* on, `head_by`: the claim is theirs, not
checked), and not planned as upgrades; those no release fixes stay open.

`GET /ops/sbom/plan?community=` plans upgrades from them. For each release line
(a community's release on one platform, from its newest scanned build), each
package with open findings gets a target: the smallest stable version newer than
its own that fixes each of them. The packages fall into waves, each one set of
version bumps and one rebuild: known exploited (CISA KEV), upgrades within the
major version, major upgrades, ordered by the risk they remove (grype's score:
severity, EPSS, KEV) per package rebuilt; packages taken from the system and
findings no version fixes are listed apart. The converged plan then picks one
version per package for all the release lines in scope, the highest any needs or
a higher one already built and scanned clean; a line whose version is pinned
(`bits:pinned_by` in its SBOM: a defaults `overrides:` entry or another
package's `name = version` requires) is an exception.

`GET /ops/sbom/licences?community=` lists the release lines with their open
licence findings, and `GET /ops/sbom/licences/{build}` analyses a line's newest
build, from the licences its SBOM gives (the recipes' `license:`, as SPDX
expressions). Its findings are licence conflicts along runtime dependency paths
(GPL-2.0-only with GPL-3.0, AGPL or Apache-2.0; GPL-3.0 or AGPL with
GPL-2.0-only), each with its paths, and packages with no licence, a
`LicenseRef-` or a name that is no SPDX id. Build-only
dependencies, standalone build tools listed in `requires:` (CMake, autotools,
...) and packages from the host form no combined work and are not followed. An
admin accepts a finding as a triage rule on `licence:conflict` or
`licence:unknown`. It also lists the GPL and AGPL code each package the release
asks for uses at run time, and the packages whose binaries are not
redistributed. `GET /ops/sbom/dependencies?community=` gives the release lines
and the packages their newest builds have in several versions, and
`GET /ops/sbom/dependencies/{build}` a line's newest build: the packages most
others depend on (how many rebuild when one changes, how many use it at run
time), those needed only to build, those nothing needs, and what changed since
the line's previous build (packages added, removed, in another version, under
another licence).

---

### bits checksums

Compute, check and record the checksums of every recipe in a recipe
repository, without building. Writes the [external checksum
files](#external-checksum-files).

```bash
bits checksums [PACKAGE ...] [-c DIR] [--recipes DIR ...] [--defaults all|P1,P2]
               [--write] [-w WORKDIR] [-a ARCH] [--remote-store URL] [--fresh] [-j N]
```

| Option | Default | Description |
|--------|---------|-------------|
| `PACKAGE ...` | all | Only these packages. |
| `-c DIR`, `--config-dir DIR` | `$BITS_REPO_DIR`, else `.` | The recipe repository to check and write (`DIR/checksums/`). |
| `--recipes DIR` | — | Another repository, searched after `-c`, for the recipes the profiles override (repeatable). |
| `--defaults PROFILES` | — | Also check the overrides of `DIR`'s `defaults-*.sh`: `all` or a comma list. |
| `--write` | off | Record new entries. Without it the command only reports. |
| `-w WORKDIR` | `$BITS_WORK_DIR`, else `sw` | Holds the download cache (`SOURCES/cache/`), shared with builds. |
| `-a ARCH` | detected | Architecture for `$(...)` sources. |
| `--remote-store URL` | upstream only | Store(s), comma-separated, whose source mirrors are tried in order before upstream (read only). |
| `--fresh` | off | Download every source again from upstream into a private cache, ignoring the download cache and the remote store. |
| `-j N`, `--jobs N` | 8 | Parallel downloads and git queries. |

Sources and tags are resolved as a build resolves them (`%(version)s` etc.;
the group's `source_mode` picks between a recipe's git and tarball sources).
Each tarball is downloaded through the download cache and hashed (SHA-256),
every `(arch)url` variant included; each patch is hashed from the recipe's
`patches/`; each git tag is resolved to its commit with `git ls-remote` (a
branch is reported as moving and never pinned). A profile's entries are those
its overrides add over the release profile, or, for `defaults-release`, over
the recipe as written; they belong to the profile's repository:

```bash
bits checksums -c lcg.bits --write                                     # the recipes' own
bits checksums -c stacks.bits --write --defaults all --recipes lcg.bits  # the overrides
```

Each result is compared with the existing file (including a legacy `tag:`
pin, for the recipe's own tag) and with inline `url,algo:hex` suffixes and
printed as `new`, `ok`, `MISMATCH`, `failed`, `moving` or
`skipped` (e.g. a `file://` source), or `unverified` when the recorded
checksum uses another algorithm. A disagreeing entry is never overwritten;
new ones are added to their section, keeping the file's comments.
A profile override that cannot be resolved is reported as `failed`, as the
build would stop there too. Exit status 1 on any `MISMATCH` or `failed`.

---

### bits upgrade

Set new versions of packages in the recipes, in place, to build and fix them
from there.

```bash
bits upgrade PACKAGE ... [plan.csv] [--defaults D] [-a ARCH] [-c DIR] [-w WORKDIR]
             [--set NAME=VALUE] [--wave N ... | --line LINE] [--to PKG=VER ...]
             [--hold PKG ...] [--no-check] [--plan FILE] [--search-path NAMES]
bits upgrade -n ...          # report what it would change, write nothing

bits upgrade LCG plan.csv --wave 0 --wave 1 -a x86_64-el9-gcc14-dbg
```

`PACKAGE`, `--defaults`, `-a`, `-c`, `-w`, `--set` and `--search-path` are the
build's: the packages are resolved as `bits build` resolves them (as `bits
status` does). The new versions come from a plan exported as CSV from the
console's Plan view (Vulnerabilities, made from the SBOM scans of the builds):
the `.csv` file given after the packages (or with `--plan`), by default the
newest `upgrade-plan-*.csv` in the current directory.
From a release line's plan, every wave is taken, each package at its target
version, or only the waves given with `--wave` (repeatable; 0 known exploited,
1 within the major version, 2 major upgrades); from the converged plan, the
release line given with `--line`. `--to` (repeatable) adds or overrides
versions; given alone, no plan is read.

`--hold PKG` (repeatable) keeps a package in its release series, its first two
version numbers (Python 3.13.x, for frameworks built for one Python): a version
beyond it is replaced by the newest release in the series (from PyPI for a
`PythonPipRecipe`, else from its git source's tags), and the package is reported
as held, with the version asked for; with no newer release in the series it is
left as it is. When no release of its series is found at all (offline, or neither a
PyPI name nor a git source), it is left for a hand edit and the run exits 1. So is a package
whose version is not a plain release (`7.3.0p1`): it has no series to keep it in.

For each package, the file that sets its version is edited:

| The version comes from | Edited |
|---|---|
| the recipe | its `version:`, and its `tag:` when the tag spells the version (`v1.2.3`, `curl-8_18_0`); a tag built from `%(version)s` is left alone |
| a defaults profile's `overrides:` | that profile's entry for the package (with a matcher, only the entry active for the architecture) |
| another recipe's `- pkg = version` requires | that line of that recipe |

Only the YAML header is edited, keeping its layout and comments. A recipe of a
repository provider's cached checkout (`WORKDIR/REPOS/`) is not edited there:
it is copied, with the patches and the checksum file it uses, into the recipe
directory `-c`, which the build searches first; a copy never replaces a file
there. A defaults profile in such a checkout is left for a hand edit: check that
repository out and build with it. Anything else (a tag that does not spell
the version, an override of another version, a package not in the build) is
reported for a hand edit, and the exit status is 1. Unless `--no-check`, for a version set in the recipe itself (an override or a requires
pin is edited unchecked), the
new tarball URLs are tried (HTTP HEAD), a git source's new tag is looked up (`git
ls-remote`) and a `PythonPipRecipe` version on PyPI: a missing one is reported,
since the build would stop there, and the exit status is 1.

When none of a recipe's new tarballs exists, the version is taken from upstream
instead: from the recipe's own `source:`, else the GitHub projects PyPI names for
its `pkg:pypi` references, else a GitHub search by the package's name (reported
as a guess to check; `$GITHUB_TOKEN` raises GitHub's rate limits). The first of
these repositories with the version wins. Its release tarball comes first: a file
of the GitHub release of the version's tag, or GNOME's download site for
`gitlab.gnome.org`; it replaces the recipe's one `sources:` entry, patches kept.
Otherwise its git tag (the recipe's `tag:` spelling, else `1.2.3`, `v1.2.3`,
`name-1.2.3`, `name_1_2_3` and similar): the recipe gets `source:` and `tag:`
(as `v%(version)s` when it spells the version), and its `sources:` and
`patches:` are commented out, under a line saying why. A git checkout has no generated
`configure` (release tarballs ship it), so an autotools recipe also gets
`autoreconf -fi` (when `configure` is missing) first in its `Configure()`, or
in a `Configure()` added for `AutoToolsRecipe`'s default; a recipe that runs a
configure otherwise is reported to check. So is a repository found by the
search, and the exit status is then 1.

Then build, fix what is left (recipe bodies, patches), and commit the edited and
copied files to a branch of the repositories they belong to.

---

### bits stats

Summarise the resource data recorded when a build ran with `--resource-monitoring`
(on by default for `--parallel > 1`). Reads `<work-dir>/LOGS/<arch>/bits_build_stats.json`
(per-package peaks; one file per architecture) and the per-package traces
under `SPECS/` (for average CPU and thread counts). `bits stats` has no `-a`: it reads
the most recent `LOGS/*/bits_build_stats.json`, whichever architecture (for example
`x86_64-el9-gcc14-opt`) the last monitored build was made for.

**CPU-utilisation tuning hint.** At the end of a `--parallel` run, bits estimates
the whole-run CPU utilisation (useful core-seconds ÷ cores × wall-clock) and the
average number of builders busy at once, and writes them under a `"tuning"` key
in `bits_build_stats.json` together with a `recommendation`. When there is
headroom (utilisation below ~90%) the recommendation is also printed at the end
of the build: if the builder slots were mostly full it suggests a higher
`--oversubscribe` (which raises each builder's `-j` without changing the memory
budget); if the slots were often empty it points at the dependency graph and
suggests more `--parallel` and/or reusing prebuilt tarballs.

```bash
bits stats [options]
```

| Option | Default | Description |
|--------|---------|-------------|
| `-w DIR`, `--work-dir DIR` | `$BITS_WORK_DIR`, else `sw` | Build work area to read stats from. |
| `--package NAME` | _(none)_ | Show the resource timeline detail for one package instead of the summary. |
| `--top N` | `10` | Number of packages in the table. |
| `--sort time\|rss\|cpu` | `time` | Sort the table by wall time, peak memory, or peak CPU. |
| `--json` | off | Emit machine-readable JSON instead of the text report. |

The report leads with a headline (machine size, serial build time, peak memory,
longest build), then a top-N table (time / peak RSS / peak & average CPU /
threads / memory-per-thread), then **flags** that each point at a concrete fix.
`MEM/THR` is the worst-case peak RSS ÷ thread count: when it is high, the
recipe's `-j` parallelism multiplies it into a large footprint, so cap `JOBS`
or set `mem_per_job`. The flags:

- **Under-threaded heavy build** — a long build using few cores on average →
  the recipe probably isn't running parallel make; add `${JOBS:+-j$JOBS}`.
- **OOM risk** — a package whose peak RSS is a large fraction of RAM → set
  `mem_per_job` on the recipe so the `--parallel` scheduler reserves for it.

---

### bits compliance

Audit recipe licence metadata and the binary store; optionally enforce.
Read-only by default; exit `0` = clean, `1` = issues found, so it can gate CI. `--remote-store` may list several stores, comma-separated, each handled in turn; with `--enforce` the exit code is the number of stores left with issues (at most 255).

```bash
bits compliance [--recipes DIR] [--remote-store URL] [--no-store-check]
bits compliance [-c DIR] [--defaults P] [-a ARCH] PACKAGE ...   # group mode
bits compliance --enforce [--dry-run] [--key PEM]     # admin
```

| Option | Default | Description |
|--------|---------|-------------|
| `PACKAGE ...` | _(none)_ | Group mode: audit exactly the resolved dependency closure of these roots (e.g. the group's meta-packages), discovering recipe repositories as `bits build` does (config dir, defaults profile, repository providers). |
| `-c DIR`, `--search-path NAMES`, `-a ARCH`, `--defaults PROFILE`, `--disable PACKAGE` | as `bits build` | Group mode: how the closure is resolved. |
| `--recipes DIR` | `.` | Without `PACKAGE`: recipe repository to audit (a directory of `*.sh` recipes). |
| `--remote-store URL` | the site's `store.operations` (CERN: `lcgapp-bits-testing`) | S3 store to audit against the recipe flags (`https`, `b3://`, `s3://`). `$BITS_S3_STORE` changes the default. |
| `--no-store-check` | off | Audit the recipes only. |
| `--enforce` | off | ADMIN: purge non-compliant packages from the store (see below). |
| `--dry-run` | off | With `--enforce`: print every action, touch nothing. |
| `--key PEM` | _(none)_ | With `--enforce`: sign the signed manifests again without the restricted packages. |
| `--console URL` | `$BITS_CONSOLE_URL`, else site `console.backend_url` | With `--enforce`, in a store bits-orchestrator certifies: the console to send the decertify requests to. |
| `--console-cafile PEM` | system | CA bundle for the console's certificate. |
| `--console-insecure` | off | Skip TLS verification to the console (a trusted testbed only); never plain `http://`. |
| `-w DIR`, `--work-dir DIR` | `$BITS_WORK_DIR`, else `sw` | Scratch for the store client. |

More on these options:

- **`--key**: each manifest is checked first (it verifies, the key may sign what stays, the orchestrator did not number it): when one fails, nothing is removed. One certified again meanwhile is read again, its signature waited for (10 s); if it never verifies, that one is not signed again and the run says so: run it again (the removals are done).

The **audit** reports: recipes missing a `license:` field, unverified
`LicenseRef-*` ids, `NOASSERTION` system shims, and the binaries-restricted /
sources-restricted sets (`redistributable:`, see [Licence compliance and redistribution policy](#licence-compliance-and-redistribution-policy)). The **store walk**
probes whether the bucket answers *unauthenticated* requests (anonymous access
working at all is a finding: a restricted object in a world-readable bucket is
public redistribution regardless of any CVMFS gate), then checks every
per-build BOM and signed manifest for packages whose **current** recipe forbids
redistribution — the recipes are the source of truth, the store is audited
against them. Works without S3 credentials (degrades to an unsigned client).

`--enforce` removes what the audit found: deletes the offending packages'
store objects (all files under their `TARS/<arch>/store/…` prefixes), their
rev-index markers and their `SOURCES/cache/` archives (resolved from the
recipes; unresolvable URLs are reported, never guessed), rewrites the
per-build BOMs without the offending entries (an emptied BOM is deleted), and
with `--key` (checked before anything is removed) signs each signed manifest
that lists a restricted package again without it, once it verifies: only the
entries its signer could certify stay and nothing is added (the BOMs in the
store are not approvals); one bits-orchestrator numbered is refused. Without
`--key` the next CI certification self-heals.
On a store bits-orchestrator does not own it prints the matching `bits-manifests`
repo files to prune, since CI re-derives the signed manifests from the repo.
In a store whose certified set bits-orchestrator owns (`MANIFESTS/orchestrator.json`),
`--key` is refused: each restricted package is taken out of the set by a decertify
request to the console (`--console`), in the groups of the set you administer, which
needs a `bits login` session. Requires S3 write credentials
(`--dry-run` does not). Always dry-run first.

---

### bits init

`bits init` has two modes, selected by whether a PACKAGE name is given. (A name ending in `.bits` instead checks out that recipe repository from the provider registry — see [Bootstrapping a recipe repository from the registry](#bootstrapping-a-recipe-repository-from-the-registry).)

#### Clone mode — create a writable source checkout

```bash
bits init [options] PACKAGE[@VERSION][,PACKAGE[@VERSION]...]
```

Clones the upstream source repository for each named package into a writable local directory. After `bits init`, the created directory is automatically used as the source for subsequent `bits build` invocations of that package.

| Option | Description |
|--------|-------------|
| `--dist [USER/REPO@]BRANCH` | Recipe repository cloned into the config dir if that does not exist yet (`[user/repo@]branch` or `[url@]branch`; a bare `branch` is a branch of `alisw/alidist`). Default: `alisw/alidist` on its default branch. |
| `-z PREFIX`, `--devel-prefix PREFIX` | Directory for development checkouts. Default: `.`. |
| `-c DIR`, `--config-dir DIR` | Recipe directory. Default: `<devel-prefix>/alidist`. |
| `--reference-sources DIR` | Mirror directory to speed up cloning. Default: `<work-dir>/MIRROR`. |
| `-w DIR`, `--work-dir DIR` | Work directory. Default: `$BITS_WORK_DIR`, else `sw`. |
| `-C DIR`, `--chdir DIR` | Change to DIR first. Default: `$BITS_CHDIR`, else `.`. |
| `-n`, `--dry-run` | Show what would be cloned or written, without doing it. |
| `-a ARCH`, `--architecture ARCH` | Architecture used to read the defaults. Default: detected. |
| `--defaults PROFILE` | Defaults profile(s); use `::` to combine (e.g. `release::myproject`). Default: `release`. |
| `--set NAME[=VALUE]` | As for `bits build`: e.g. `--set release=LCG_110` for the recipes of that release. Default: the release of the recipes' checkout. |

`bits init PACKAGE` follows the `bits use` profile of the directory: `[common]`, an `[init]` section if there is one, and from `[build]` the options it shares with `bits build` (`-c`, `-w`, `--reference-sources`, `--set`). Options on the command line win.

The recipe is found as `bits build` finds it: in the config dir and the recipe repositories it requires, at the branches the defaults name. The source is cloned at the recipe's tag, with its variables expanded (`tag: "v%(version)s"`), or at `@VERSION` when given. A tag or `@VERSION` that is a commit id is checked out after the clone, leaving a detached HEAD: make a branch there before committing.

#### Config mode — record persistent settings with `bits use`

To stop typing the same options (`--remote-store`, `--architecture`, …) on every build, record them once. `bits use build …` (below) is the general way to record persistent settings. As a shortcut, when **no PACKAGE** is given, `bits init` saves only the options you name on its command line as a `bits use` profile (`./.bitsuse`, or a record under `~/.bits/use/` when the directory is not writeable or not owned by you) and exits, so you do not repeat them on every build. `--architecture` and `--defaults` go to the `[common]` section (used by every command that takes an architecture), each keeping the other, the rest to `[build]`, which is replaced as with `bits use`. Flags you give explicitly on a later command still win. Under the `aliBuild` wrapper, `aliBuild init` with no PACKAGE instead clones the recipe repository (`--dist`) into the config dir, as classic aliBuild did.

```bash
# Persist a remote binary store for the current project
bits init --remote-store https://store.example.com/store

# Persist both a read store and a write store
bits init --remote-store https://store.example.com/store \
          --write-store b3://mybucket/store

# Preview what would be saved without touching the profile
bits init --dry-run --remote-store https://store.example.com/store
```

| Config option | Saved to | Description |
|---------------|----------|-------------|
| `--remote-store URL` | `[build]` | Binary store to fetch pre-built tarballs from. |
| `--write-store URL` | `[build]` | Binary store to upload newly-built tarballs to. |
| `-a ARCH`, `--architecture ARCH` | `[common]` | Default platform (e.g. `x86_64-el9`). |
| `--defaults PROFILE` | `[common]` | Default profile(s), `::` separated. |
| `-c DIR`, `--config-dir DIR` | `[build]` | Default recipe directory. |
| `-w DIR`, `--work-dir DIR` | `[build]` | Default work/output directory. |
| `--reference-sources DIR` | `[build]` | Default mirror directory. |
| `--community NAME` | env only | Not saved; set `$BITS_COMMUNITY` or use `bits --community NAME build …` (the `aliBuild` wrapper sets it). |
| `--providers URL` | env only | No build-time flag; set `$BITS_PROVIDERS`. |

> The `bits.rc` / `.bitsrc` / `~/.bitsrc` files of earlier versions are no longer read and mostly not needed: a community's settings are in the `system:` section of its `defaults-release.sh`, and your own options for a directory in a `bits use` profile (above). A few global settings can also come from environment variables: `$BITS_WORK_DIR`, `$BITS_REPO_DIR` (config dir), `$BITS_COMMUNITY`, `$BITS_PROVIDERS`, `$BITS_PATH` (recipe search path — see `--search-path`), `$BITS_S3_STORE`, `$BITS_PREREQUISITES_URL`, `$BITS_CVMFS_REPOS`. Display prefix and branding (`$BITS_PKG_PREFIX`, `$BITS_BRANDING`) are set by the `aliBuild` wrapper.

**Saving frequently-used CLI args (`bits use`).** `bits use` records raw command-line arguments per directory so you don't retype them. `bits use --architecture x86_64-el9 --defaults gcc14::opt` saves to the `[common]` section (applied to every arch-aware command: `bits build` (and `bits test`, which takes its `[build]` options too) installs into the tree they make, and the commands that work on an installed tree, `q`, `enter`, `load`, `setenv`, `clean`, `prune`, `import`, `publish`, `certify` and `sign`, find it with them, see [bits enter](#bits-enter)); `bits use build --docker --sandbox off` saves to `[build]` (that command only). Saved args are injected right after the action and before your own args, so an explicit flag still wins. Saving a section replaces it, so give all of its args in one call. `bits use` (no args) shows the active profile and its source; `bits use --clear [SECTION]` clears it; `bits use --help` prints the forms (a `-h`/`--help` is never saved). Storage is two-tier: a local `./.bitsuse` when the directory is writeable and owned by you, otherwise a per-directory record under `~/.bits/use/` — so a choice persists even in a read-only checkout. A local `.bitsuse` is used only when you own it; otherwise it is ignored and the `~/.bits/use/` record applies. `.bitscmd`, the file's previous name, is still read as a fallback.

---

### bits clean

Delete build leftovers: `TMP/`, `INSTALLROOT/`, `BUILD/` trees that no `<package>-latest` link points to, and installed package versions (for the architecture and `share/`) that no `latest` link points to.

```bash
bits clean [options]
```

| Option | Description |
|--------|-------------|
| `-w DIR`, `--work-dir DIR` | Work directory to clean. Default: `$BITS_WORK_DIR`, else `sw`. |
| `-a ARCH`, `--architecture ARCH` | Architecture whose installed packages and tarballs are considered. Default: detected. |
| `--defaults DEFAULTS` | With a platform as `-a` (e.g. `x86_64-el9`), the defaults it was built with (e.g. `gcc14::opt`): the work dir's tree for them. Default: none. |
| `-C DIR`, `--chdir DIR` | Change to DIR first. |
| `--aggressive-cleanup` | Also delete `SOURCES/` and the tarball store (`TARS/<arch>/store`, `TARS/share/store`; by-name links are kept). Git mirrors are not touched. |
| `-n`, `--dry-run` | Show what would be removed without deleting. |

---

### bits prune

Evict packages from a **persistent workDir** based on last-use age and/or available disk space. Intended for shared CI build caches where packages accumulate over time. See [User Guide §7 — bits prune](USERGUIDE.md#bits-prune--evict-packages-from-a-persistent-workdir) for full details.

```bash
bits prune [options]
```

Each run without `--retain` first gives an install tree without a sentinel (`.packages/<arch>/[<family>/]<package>/<version>`) one, as if used now: a bits before 2026-11-27 put a family's or another effective architecture's sentinel elsewhere, and its tree was never evicted. Such a tree is evicted once it is as old as `--max-age`, or by disk pressure; one written in the last day is left for a later run, as a build may be on it.

| Option | Default | Description |
|--------|---------|-------------|
| `-w DIR`, `--work-dir DIR` | `$BITS_WORK_DIR`, else `sw` | workDir to manage. |
| `-a ARCH`, `--architecture ARCH` | auto-detected | Architecture to evict packages for. |
| `--defaults DEFAULTS` | _(none)_ | With a platform as `-a` (e.g. `x86_64-el9`), the defaults it was built with (e.g. `gcc14::opt`): the work dir's tree for them. |
| `--max-age DAYS` | `7.0` | Evict packages not touched in more than `DAYS` days. Set to `0` to disable age-based eviction. |
| `--min-free GIB` | _(none)_ | Evict packages until `GIB` GiB are free on the workDir filesystem: the day last used longest ago first, the biggest first within a day. A package's local store tarball goes with it when the write store has it (bits marks one it uploaded, or found there, `.in-store`). |
| `--all-architectures` | — | Evict from every architecture under `.packages`, as one list (instead of `-a`'s). |
| `--keep-recent DAYS` | `2.0` | Disk pressure never evicts a package used in the last `DAYS` days: it stops short of `--min-free` instead, with a warning. `0` for none. |
| `--leftovers` | — | First remove what failed builds and jobs left behind: build and install directories of builds that did not run, unwritten `tmp/` entries, and store tarballs of no installed package. |
| `--stored-tarballs [DAYS]` | — | Remove every local store tarball the write store has, its package installed or not, once not used in `DAYS` days (without `DAYS`, `--keep-recent`'s; 1 at least), with its links: the installed tree and the store serve without it. A tarball only on this host stays. |
| `--assume-stored` | — | Take every local store tarball as in the write store, also those bits has not marked (from before it marked them): for a host whose builds always upload. Otherwise a tarball only on this host is never removed. |
| `--disk-pressure-only` | — | Run only the disk-pressure pass; skip age-based eviction. |
| `--retain` | off | Retention sweep over **all** architectures: keeps recent and not-yet-published packages, evicts what is safely upstream. |
| `--keep-builds N` | `2` | With `--retain`: build manifests to keep per architecture. |
| `--remote-store URL` | _(none)_ | With `--retain`: store to derive the signed common manifests from, one per architecture on disk. `--store` is its old name. |
| `--trust-manifest PATH\|URL` | _(none)_ | With `--retain`: explicit signed common manifest(s), in addition to or instead of the store (repeatable). |
| `--mark-published-from PATH\|URL` | _(none)_ | With `--retain`: backfill CVMFS publish markers (`.published/`) from a `cvmfs-status.json` record first, so released content becomes evictable. |
| `--grace-days DAYS` | `1.0` | With `--retain`: never evict anything modified more recently. |
| `-n`, `--dry-run` | — | Show what would be evicted without removing anything. |

More on these options:

- **`--leftovers`**: removes `BUILD/<hash>` and `INSTALLROOT/<hash>` whose build (its `BUILD/<hash>/log`) has not run, `tmp/` entries not written, and store tarballs (`TARS/<arch>/store/<h2>/<hash>`) the write store has of no installed package, in `--keep-recent` days (1 at least: a CI job runs 24 hours at most). A successful build removes its own; installed packages and `SOURCES/` are untouched. After it, and after evicting packages, links under `TARS/` (version links, `dist` trees) to tarballs no longer there go too, with the directories that leaves empty.
- **`--retain`**: keeps the packages of the newest `--keep-builds` local build manifests per arch, and certified packages not yet on CVMFS. Evicts what is safe upstream (in the store, in the verified signed manifest **and** recorded as published to CVMFS), plus superseded attempts, orphan store tarballs, `BUILD/` dirs and dangling links. An arch whose signed manifest cannot be verified, or certifies nothing (a retired platform too), is skipped entirely.

---

### bits enter

Spawn a new interactive sub-shell with one or more modules loaded. Exit the sub-shell with `exit` to return to the original environment.

```bash
bits enter [-q] [--shellrc] [--dev] [--view] MODULE1[,MODULE2,...]
```

| Option | Description |
|--------|-------------|
| `--shellrc` | Source the user's shell startup file (`.bashrc`, `.zshrc`, etc.) in the new shell. Suppressed by default to avoid environment conflicts. |
| `--dev` | Source `etc/profile.d/init.sh` from each package directly instead of using `modulecmd`. Development use only. Appends `(dev)` to the shell prompt. |
| `-q` | Silence the module-load messages. |
| `--view` | Collapse `PATH`, `LD_LIBRARY_PATH`, `DYLD_LIBRARY_PATH`, `CMAKE_PREFIX_PATH`, `PKG_CONFIG_PATH`, `PYTHONPATH`, `ROOT_INCLUDE_PATH` and `CPATH` onto a merged view of the loaded closure (cached under `$WORK_DIR/.bits-view-cache/<arch>`; a published view of the same release in the work dir is used instead when there is one), so the environment stays small on big stacks. `<PKG>_ROOT` and other `setenv`s are untouched. Without a work dir the path variables are not collapsed; only a release's complete view (below) is used. Turned on automatically when a loaded package's recipe sets `view: true`. |

**A release with a complete view.** When the request is one CVMFS module `<pkg>/<ver-rev>`
of a release whose view is complete (its modules directory has `.<ver-rev>.view`, see
[the merged view](#bits-store--bits-cvmfs-admin--ci-groups)) and the view is to be used
(`--view`; for `enter` and `setenv` also `view: true`), `enter`, `setenv` and
`load`/`printenv` source the view's `setup.sh` (`setup.csh` for csh) instead of loading
the modules: `modulecmd` is not run (it must still be installed), no Python, one file read. `bits list` then shows no modules, and `unload` does not undo it.
A local build of the module, several modules, a bare `<pkg>` or `--dev` take the modules
path as before.

The shell type is auto-detected from the parent process (`bash`, `zsh`, `ksh`, `csh`/`tcsh`, `sh`). Override with the `MODULES_SHELL` environment variable. Without `--shellrc`, the prompt of bash, sh, zsh and ksh is set to `[MODULE_LIST] \w $>` (or the zsh/ksh equivalent) for the duration of the session; csh/tcsh keep theirs. Nesting `bits enter` inside another bits environment is blocked.

All module commands (`enter`, `load`, `unload`, `setenv`, `q`, `avail`, `modulecmd`) also accept `-w DIR` (default: `$BITS_WORK_DIR`, else `./sw` or `../sw`; with none of them, `q`, `enter`, `load`, `printenv`, `unload` and `setenv` use the community's CVMFS modules alone, e.g. in a grid job; `--dev` needs a work dir), `-a ARCH` (default: the installed architecture, preferring the host's CPU and OS when several are present; with none installed, the one the community's CVMFS module trees publish for this host, if exactly one), `--defaults PROFILES` and `--no-refresh` (do not refresh the modules directory).

With a platform as `-a` and `--defaults`, as a `bits use` profile gives them, the commands use the installed or published tree the platform builds into with those defaults: `-a x86_64-el9 --defaults gcc14::opt` finds `x86_64-el9-gcc14-opt`, not `-gcc15-opt` or `-gcc14-dbg`. An `-a` that is itself a tree is used as it is. Otherwise the tree's qualifiers must all be named in the chain (`opt` when it names no build type), and the tree with the most of them wins; with none, or a tie, bits says so and keeps `-a` as given. Without `-a`, `--defaults` changes nothing here. `clean`, `prune`, `import`, `publish`, `certify` and `sign` take `--defaults` the same way, over the work directory's trees.

---

### bits load / printenv

Print the shell commands to load one or more modules. Must be `eval`'d to take effect, or used via `bits shell-helper`.

```bash
eval "$(bits load [-q] [--view] MODULE1[,MODULE2,...])"
```

`-q` suppresses the informational message on stderr; `--view` collapses the path variables onto a merged view as for `bits enter` (pass it explicitly). `printenv` is an alias for `load`. The modules directory is refreshed and the module is verified to exist before printing. `--dev` mode prints manual `source` commands to stderr instead (eval of dev mode is unsupported).

---

### bits unload

Print the shell commands to unload one or more modules. Must be `eval`'d to take effect.

```bash
eval "$(bits unload [-q] MODULE1[,MODULE2,...])"
```

The version may be omitted; `modulecmd` will unload whichever version is currently loaded. `-q` suppresses stderr output. Override the shell with `MODULES_SHELL`.

---

### bits setenv

Run one command or script with a release's environment, for example in a batch or grid job: load modules into the current process and `exec` the command. No new shell is spawned; the exit code of the command is preserved.

```bash
bits setenv [-q] [--view] MODULE1[,MODULE2,...] -c COMMAND [ARGS...]
```

Everything after `-c` is executed as-is. The modules directory is refreshed and modules are verified before execution. `--view` works as for `bits enter` and is likewise turned on by a `view: true` package.

```bash
bits setenv ROOT/v6-30 -c root -b
```

---

### bits query / list / avail

```bash
bits q [REGEXP]    # list available modules, optionally filtered by regex
bits list          # show currently loaded modules
bits avail         # raw modulecmd avail output
```

`bits q` lists modules in the native `PKG/VERSION` form. When a display prefix is set in the environment (`BITS_PKG_PREFIX`, e.g. via the `aliBuild` wrapper) the output is reformatted to `PREFIX@PKG::VERSION` (so `aliBuild q` prints `VO_ALICE@zstd::1.5.7-local1`). The optional `REGEXP` is a case-insensitive extended regular expression; the exit status is 1 when no module matches it. `bits q` lists the installed packages straight from the install tree, without refreshing the modules directory or running `modulecmd`, so it stays fast even with hundreds of packages. `bits avail` refreshes the modules directory and runs `modulecmd avail`.

**Listing on CVMFS.** `bits q` and the module refresh list a tree on CVMFS with a
directory walk: once the CVMFS client has the tree's catalogs in its cache, that
takes milliseconds. The first time it downloads them, one per nested catalog, so a
modules directory should be a single catalog. With `BITS_CATALOG_LISTING=1` they
first read the listing from the tree's CVMFS catalog in one HTTP fetch
(`bits.cvmfs.catalog`); it applies only when the tree is the root of its own
catalog with no nested catalogs below it, and otherwise bits walks the directory,
with the same result.

**A community's modules on CVMFS.** With `BITS_CVMFS_PREFIX` set to a community's
CVMFS prefix (the bits entry point on CVMFS sets it), `bits q`, `enter`, `load`,
`printenv`, `unload` and `setenv` also use the modules the community published there,
after the local ones. bits uses the trees `<prefix>/<arch>/Modules/modulefiles` of
`ARCHITECTURE` and of `ARCHITECTURE` without its `-opt`/`-dbg` (the toolchain, and
communities published without a build type); an `ARCHITECTURE` without one is `-opt`.
So `-a x86_64-el9-gcc14-opt` uses `x86_64-el9-gcc14-opt` and `x86_64-el9-gcc14`, never
the `-dbg` tree, another compiler or OS; `bits q` notes when the other build type is
published. A module comes from the first
tree that has it, local builds first; `q` lists each name once. Each tree's modules
are loaded against that tree alone, with its own `BASEDIR`, so modules from several
trees can be loaded together; `unload` uses the tree each module was loaded from. The
CVMFS trees are not put on `MODULEPATH`: inside `bits enter`, a `module load` by hand
sees only the local modules. `--dev` works with local modules only. A tree's retired
modulefiles, in `Modules/archive` beside `Modules/modulefiles` (ALICE's convention,
which `alienv --archive` searches), are found only with `--archive` (`-archive`; not
`-a`, the architecture): after the tree's own, against the same packages. `unload`
always looks there too, for a module loaded from it.

Without `BITS_CVMFS_PREFIX` (unset; set but empty turns CVMFS modules off), a recipe
repository's [`cvmfs.yaml`](#the-cvmfs-layout-file-cvmfsyaml) gives the trees: in the
current directory, or beside the work directory (`sw/`). They are the directory of its
`cvmfs_modules_template` (`{prefix}/{arch}/Modules/modulefiles/{pkg}`, say), with the
`<arch>` order above. Without `-a` and with no tree for the local architecture,
`<arch>` is the one published for this host's CPU and OS (`el<N>` or `ubuntu<NNNN>`, as the CVMFS entry point picks its view) when there
is exactly one compiler for it; otherwise bits uses none and says which there are, so
`bits -a <arch> q` picks one. A template with `{install_dir}` instead of `{arch}`, as
alice.bits' `{prefix}/{install_dir}/Modules/modulefiles/{pkg}`, has a tree per install
dir (`el9-x86_64`, as on `/cvmfs/alice.cern.ch`): bits uses the one published with the
architecture's CPU and OS (`slc9_x86-64` → `el9-x86_64`), or, without a work
directory and without `-a`, the host's. `-a` can also name the install dir itself;
that is the only way to use one without an OS (`x86_64-2.6-gnu-4.8.3`) or one of
several for the same CPU and OS.

---

### bits modulecmd

Pass arguments directly to the underlying `modulecmd` binary, after refreshing the module directory. Useful for operations not covered by the higher-level commands or for targeting a specific shell:

```bash
bits modulecmd zsh load ROOT/v6-30
# Consult man modulecmd for the full argument list.
```

---

### bits shell-helper

Emit a shell function definition to be `eval`'d in a shell rc file. Once active, `bits load` and `bits unload` modify the current shell's environment directly without requiring an explicit `eval`.

```bash
# Add to ~/.bashrc, ~/.zshrc, or ~/.kshrc:
export BITS_WORK_DIR=/path/to/sw
eval "$(bits shell-helper)"
```

All other `bits` sub-commands pass through to the `bits` binary unchanged.

---

### bits version / architecture

```bash
bits --version      # e.g. bits 0.5-199-g648dfe8 (tag 0.5 +199, commit 648dfe8, 2026-10-02)
bits version        # the same line plus the detected architecture
bits architecture   # print only the architecture string (e.g. x86_64-ubuntu2204; ubuntu2204_x86-64 under aliBuild, which sets BITS_LEGACY_ARCH=1)
```

From a git checkout the version is `git describe --tags` (the plain tag when bits
runs exactly from it, `-dirty` with local changes) with the commit date; an
installed package reports its setuptools_scm version. The same string is recorded
as `bits_version` in build manifests and SBOMs.

---

### bits publish

Publish one built package to CVMFS through the cvmfs-prepub service — unpack the
package's tarball in a working copy, relocate it to `--cvmfs-target`, tar it and submit
it to `--prepub-url` — or, with no `PACKAGE`, bulk-upload the latest build manifest to
the S3 store (see [Publishing an existing local build to S3](#publishing-an-existing-local-build-to-s3-bits-publish)).
A single package's S3-store write is `bits store upload`.

The tarball is the work directory's (`TARS/<arch>/store/<h2>/<hash>/`), else fetched from
`--remote-store`, e.g. when the build removed it after uploading it. The installed tree's content is
not used (it is already relocated to the work directory, and it is never changed), but the
tree must be there: it gives the version and the build hash (`.build-hash`) that name the
tarball. The tarball is published only when its sha256 is the one the store's signed
manifests list, else the one the newest build manifest recorded; with neither the package
is refused. A package whose recipe declares `redistributable: sources` or `none` is not
published (exit 0).
Only the package's own paths are mapped to `--cvmfs-target`: paths into its dependencies'
installations become `<target>/<arch>/<dependency>/<version>`, which does not exist
(`bits cvmfs publish` places a whole build, dependencies included).

```bash
bits publish PACKAGE [VERSION] --cvmfs-target PATH --prepub-url URL [options]
bits publish --release-view NAME [--cvmfs-target ROOT] [PACKAGE]
bits publish [--manifest [FILE]] [--remote-store URL]       # bulk S3 upload
```

| Option | Description |
|--------|-------------|
| `PACKAGE [VERSION]` | Package to publish; `VERSION` (optionally with revision) defaults to the latest build. |
| `--cvmfs-target PATH` | Absolute CVMFS path the package will occupy. With `--release-view`, a local, writable tree that already holds the build's deployed packages; the view is written into it (default: the work directory). |
| `--module-target PATH` | CVMFS path of the separate modules tree; the package's `etc/modulefiles` are published there as an independent job. |
| `--release-view NAME` | Instead of a package, write the merged view of a release (relative symlinks, and a `.cvmfscatalog` one level up) directly into `<cvmfs-target>/<views_dir>/NAME-<build_id>/<arch>/`; `views_dir` comes from the packages' `.meta.json` (default `Views`), the build id from the `.meta.json` of the packages in the work directory. Nothing is sent to cvmfs-prepub: the `--prepub-*` options are not used. With `-n` it only reports. |
| `--scratch-dir DIR` | Directory for the temporary CVMFS working copy (default: under the work directory's `TMP/`). |
| `-w DIR`, `-a ARCH` | Work directory (default `sw`) and architecture. |
| `-n`, `--dry-run` | Show what would be published, without submitting anything. |
| `--manifest [FILE]`, `--from-manifest [FILE]` | Bulk-upload every package of a build manifest to the S3 store (`latest` by default). This is the mode when no `PACKAGE` is given. |
| `--remote-store URL` | S3 store for the bulk upload, and the stores a package's tarball is fetched from when the work directory has none (default: `$BITS_S3_STORE`, else `store.operations` of the site configuration, which is CERN's store in the files bits ships; with neither, the bulk upload stops with `no store`). |
| `--prepub-url URL` | cvmfs-prepub API base URL. Required for a CVMFS publish. |
| `--prepub-token TOKEN` | API token (default `$PREPUB_API_TOKEN`). Each request is HMAC-signed and the secret never leaves the host; `--prepub-bearer-auth` sends it as an `Authorization: Bearer` header instead (only for a prepub running `auth_mode=bearer`). |
| `--prepub-repo REPO`, `--prepub-path SUBPATH` | Repository and lease sub-path; derived from `--cvmfs-target` when omitted. Give both or neither; deriving them needs a target of the form `/cvmfs/<repo>/<sub-path>`. |
| `--prepub-webhook URL` | URL prepub POSTs to when the job completes. |
| `--prepub-poll-interval SEC`, `--prepub-timeout SEC` | Status polling interval (default 10 s) and total wait (default 1800 s). |
| `--prepub-no-verify-tls` | Skip TLS certificate verification (self-signed / dev only). |

Certification is asked for by `bits certify`, not
`bits publish` (see [Publishing and certifying a build](#publishing-and-certifying-a-build--bits-publish-bits-certify)).

---

### bits certify / bits sign

Make a build's binaries trusted for reuse: `bits certify` uploads what the store is missing, gets a passkey approval through bits-console, and bits-orchestrator certifies it; `bits sign` signs a build manifest. Both are described, with their options, under [Publishing and certifying a build](#publishing-and-certifying-a-build--bits-publish-bits-certify) and [Signing — `bits sign`](#signing--bits-sign); `bits certify --help` and `bits sign --help` list every option.

---

### bits brew

Meant for macOS (`osx*` architectures; for any other architecture the Brewfile
is empty). Scan the recipes (config dir and provider repositories) for
`homebrew_formula:` and write a Brewfile listing the formulae the stack expects
(see [macOS Homebrew system layer](#macos-homebrew-system-layer)).

```bash
bits brew [-a ARCH] [-o FILE|-] [--check] [-c DIR] [-w DIR]
```

| Option | Default | Description |
|--------|---------|-------------|
| `-o FILE`, `--output FILE` | `<work-dir>/<arch>/Brewfile` | Where to write; `-` prints to stdout. A local per-arch build artifact, not committed next to the recipes. |
| `--check` | off | Do not write; exit non-zero if the file is missing or differs from what would be generated now. |
| `-a ARCH`, `--architecture ARCH` | detected | Only recipes with a `homebrew_formula` and either no `prefer_system` or one that matches this architecture are included. |
| `-c DIR`, `--config-dir DIR` | `.` | Recipe directory. |
| `-w DIR`, `--work-dir DIR` | `sw` | Work area: the Brewfile is written under it and the providers cloned under `<work-dir>/REPOS` are scanned. |
| `-C DIR`, `--chdir DIR` | `.` | Change to DIR first. |

On macOS `gnu-tar` is always listed: package tarballs are packed with GNU tar so that
they are byte-reproducible (see [Build lifecycle with a store](#build-lifecycle-with-a-store)).

---

### bits rpm

Make RPMs of a package built in the work directory and of everything it needs at
run time, one RPM per package, for machines that install software with `dnf`
rather than from CVMFS. The package must be installed in the work directory (build
it here first); its dependencies too, unless `--remote-store` gives a store to fetch
them from. Nothing is built.

```bash
bits rpm [-a ARCH] [--defaults DEFAULTS] [-w DIR] [--prefix PATH] [-o DIR]
         [--view NAME] [--repo DIR [--repo-url URL]] [--sign KEY]
         [--remote-store URL] PACKAGE [VERSION]
```

| Option | Default | Description |
|--------|---------|-------------|
| `PACKAGE [VERSION]` | the `latest` build | The package, and the version (`<version>-<revision>`, or its start) to take. |
| `-a ARCH`, `--defaults DEFAULTS` | detected, none | The tree it was built into; with a platform as `-a`, `--defaults` picks the tree for those defaults, as for `bits clean`. A package not found there is taken from `share/`. |
| `-w DIR`, `--work-dir DIR` | `$BITS_WORK_DIR`, else `sw` | The work directory. |
| `--prefix PATH` | `/opt/bits` | Where the RPMs install. Each package goes to `PATH/[<family>/]<package>/<version>-<12 characters of its hash>/<arch>`, relocated to it; an RPM is relocatable (`rpm --prefix`). |
| `-o DIR`, `--output-dir DIR` | `WORKDIR/RPMS/<the top package's RPM name>` | Where the RPMs are written. |
| `--view NAME` | — | Also make `bits-view-NAME_<arch>`, which requires them all and links `PREFIX/NAME/[<family>/]<package>/<version>/<arch>` to each. |
| `--repo DIR` | — | Also add them to the yum repository in DIR (`createrepo_c`), with `DIR/bits.repo` to copy to `/etc/yum.repos.d/`. A package whose RPM is already there is not made again, so a repository can be kept up to date with each build; an RPM already there with another prefix stops it before anything is made. |
| `--repo-url URL` | `file://DIR` | Where users reach DIR, for `bits.repo`. Needs `--repo`. |
| `--sign KEY` | — | Sign the RPMs, and with `--repo` the repository metadata, with this GPG key of your keyring; its public key goes to `DIR/RPM-GPG-KEY-bits`. A repository signed before must be signed with the same key, one not signed before is not signed later. |
| `--remote-store URL` | — | Fetch the run-time dependencies not installed in the work directory from these stores (comma-separated, tried in order, the URLs `bits build` takes). They are unpacked in a temporary directory, not installed in the work directory. With `--repo`, a dependency whose RPM is already there is not fetched. |

An RPM is named `<package>-<12 characters of the hash>_<version>_<arch>` and requires
the RPMs of the package's direct run-time dependencies. Its License and Summary are the
recipe's `license` and `description`, and its URL the recipe's `url`, else `homepage`, else
an http(s) `source`, as `.meta.json` records them; a package built before bits recorded
them gets `NOASSERTION` and a generic Summary. To use a package, source
`PREFIX/<its path>/etc/profile.d/init.sh`. It needs `rpmbuild` (`dnf install
rpm-build`; `createrepo_c` for `--repo`, `rpm-sign` and `gnupg2` for `--sign`).

---

### bits overlay lcg

Emit an lcgcmake-style LCG release view over a built closure, so that a
consumer's `find_package(LCG <n> EXACT)` (e.g. ATLAS's AtlasLCG) resolves
against the bits install tree instead of an lcgcmake release. It runs after the
build: it scans the installed packages under `<work-dir>/<arch>` (including
package-family directories; `<pkg>/latest` links are skipped), reads each
package's `.meta.json`, and writes `LCG_<num><postfix>/LCG_externals_<platform>.txt`
and `LCG_generators_<platform>.txt` under `--out` (all packages go into the externals
file; the generators file is a placeholder, written because AtlasLCG requires both). `bits overlay` with no format
lists the available formats.

With `--lcginfo` it also writes `LCG_<num><postfix>/lcg_<platform>.info`, and with `--build-view` the same
file as `lcg.info` next to the view's `setup.sh`. It is JSON and says what the stack holds
and how it was built, without running bits: the `release`, `platform`, `architecture` and
`created_at`; the `bits_version`, `config_commit` and `providers` (each `name`, `commit`,
`remote_url`, e.g. lcg.bits) of the build; and per package its `name`, `version`,
`revision`, `hash`, install `dir`, runtime `deps` and the `bits_version` that built it,
plus `outcome` and `completed_at` when the build manifest has this build of it. The build
commits come from the build manifest (`--manifest`); without one, or with one of another
architecture, they are empty and a warning says so.

```bash
bits overlay lcg -a ARCH --platform PLATFORM --version-number N \
                 [--postfix P] [--out DIR] [--build-view DIR] [-w DIR] [--closure META]
                 [--add NAME=DIR]... [--entries FILE] [--lcginfo] [--manifest FILE]
```

| Option | Description |
|--------|-------------|
| `-a ARCH`, `--architecture ARCH` | Arch subtree under the work dir (e.g. `x86_64-el9-gcc15`). Required. |
| `-w DIR`, `--work-dir DIR` | Work dir holding the install tree (default `sw`). |
| `--platform PLATFORM` | LCG platform string for the manifest file name (e.g. `x86_64-el9-gcc15-opt`). Required. |
| `--version-number N` | LCG version number of the release directory (e.g. `110`). Required. |
| `--postfix P` | LCG version postfix (e.g. `_ATLAS_5`). Default: none. |
| `--out DIR` | `LCG_RELEASE_BASE` root to write `LCG_<num><postfix>/` under (default: current directory). |
| `--closure META` | List only the packages of the dependency closure in META, a `.meta.json` (the view package passes its own), at their versions; without it every package of the arch subtree is listed. |
| `--add NAME=DIR` | Also take the package installed in DIR, which the scan does not cover (for instance a toolchain under another architecture); it replaces a scanned package of that name, and `--closure` does not filter it. Repeatable. |
| `--entries FILE` | Also write FILE, a JSON list with one record per listed package: its `name`, manifest `line`, `pkg`, `version`, `revision`, `tag`, `family`, `arch` and its own CVMFS `templates`. A recipe uses it to rewrite the manifest when the packages are published. |
| `--lcginfo` | Also write `lcg_<platform>.info` (and `lcg.info` in `--build-view`): JSON with the stack content and the build commits. Off by default; `--manifest` implies it. |
| `--manifest FILE` | Build manifest to take the build commits of `lcg.info` from (default: `<work-dir>/MANIFESTS/bits-manifest-latest.json`, if it exists). A FILE that cannot be read is an error. Implies `--lcginfo`. |
| `--build-view DIR` | Also build the merged symlink view of the closure in DIR, with a `setup.sh` that collapses `PATH`/`LD_LIBRARY_PATH`/… onto it (no lcgcmake `create_lcg_view` needed). |
| `--lib-path-var VAR` | Loader path variable for that `setup.sh` (default `LD_LIBRARY_PATH`; use `DYLD_LIBRARY_PATH` on macOS). |

---

### bits import

Turn a foreign deployment (e.g. an LCG release on CVMFS) into a reuse overlay:
harvest each deployed module's resolved environment (or read `--manifest`), check
that the set is closed, stamp it with one deterministic `build_id`, and write a
per-`build_id` overlay (modulefiles plus module-side `.meta.json`) that
`bits build --reuse-from <modules-path>|cvmfs` can reuse without recompiling.

| Option | Description |
|--------|-------------|
| `--modulepath DIR` | MODULEPATH of the deployment to harvest via `modulecmd`. |
| `--manifest FILE` | JSON manifest to import instead of harvesting (when no modulefiles exist). |
| `--trusted` | Harvest a bits-built deployment directly from its own modulefiles, re-anchored to `--install-base`, reading package hashes from the install tree. Deterministic (no `modulecmd`); publishable strict reuse. |
| `--install-base DIR` | With `--trusted`: the absolute Packages root the modulefiles' `BASEDIR` resolves to. |
| `--aliases FILE` | JSON map of foreign → bits package names. |
| `--label NAME` | `build_id` prefix (e.g. `LCG_109`; default `import`). |
| `--out DIR` | Overlay root (default `<work-dir>/MODULES`). |
| `--force-overwrite` | Stamp and write even if the release is not closed. |
| `-w DIR`, `-a ARCH` | Work dir, and the architecture the deployment was built for. |

---

### bits cvmfs-path

Find out where on CVMFS a package will be published before building it: print the
absolute `/cvmfs/<repo>/<path>`, resolved from the group's path templates in the defaults `system:` block. The publish pipeline uses it to reserve the path before the
build; both resolve the same templates. Tokens not known before the build are empty
here: `{revision}`, `{commit}` and `{family}`; `{tag}` is what `--version` gives (pass
`<version>-<revision>` to get the published directory). The path is exact for templates
that use none of these, such as a nightly slot.

It loads the defaults as `bits build` does, provider repositories included: in a
community whose compiler and build-type profiles come from stacks.bits (`--defaults
ship::gcc15::opt`), their `append_arch` makes `{arch}` (`x86_64-el9-gcc15-opt`). The
providers are cloned into the work directory on the first run, and fetched on the next
ones. A profile found in no repository stops it, as it stops the build.

| Option | Description |
|--------|-------------|
| `--package NAME` | `{pkg}`. Required. |
| `--version VER` | `{tag}` / `{version}`. |
| `--platform PLAT`, `--install-dir DIR` | `{platform}`, `{install_dir}`. |
| `--kind {releases,packages,modules,shared}` | Which template to resolve (default: `packages` when the group has a `cvmfs_packages_template`, else `releases`). |
| `--admin` / `--login USER` | One of the two is required: `--admin` gives the admin (group-prefix) path, `--login USER` a user path under `<user_prefix>/<login>`. |
| `--day DAY` | `{day}` value (default: the current UTC weekday); pass the same value as the build. |
| `--set NAME=VALUE` (`--flavour`, `--flavor`) | As for `bits build` (e.g. `release=LCG_110`), so `{release}` resolves as in the build. |
| `--prefix ROOT` | The authoritative CVMFS root, as `$BITS_CVMFS_PREFIX` is for a build. Used when the defaults declare no `system.prefix`; a declared prefix must be ROOT or below it (the declared one is then used), otherwise the command stops with `CVMFS prefix mismatch`. |
| `--defaults`, `-a`, `-c`, `--search-path`, `-C`, `--disable` | As for `bits build`, to load the defaults. |
| `-w DIR`, `--work-dir DIR` | Where the provider repositories are cloned, as for `bits build` (default: `$BITS_WORK_DIR`, else `sw`). |

---

### bits store / bits cvmfs (admin & CI groups)

Two `bits <noun> <verb>` groups act on shared infrastructure rather than a local build.

**`bits store <verb>`** — the shared S3 binary store:

```bash
bits store ls                         # list manifests / store objects (default verb)
bits store verify --arch <A>          # check signed manifests against the store
bits store gc --trust-manifest <M>    # reachability GC
bits store stats                      # per-arch/per-build usage report
bits store upload <PKG>               # upload one built package to the store
bits store rm <selection>             # delete objects (narrowed selection required)
bits store cat <key>                  # dump a store object's bytes to stdout
bits store add-source <URL> <FILE>    # an archive no build can download, by hand (sources store)
bits store ls|rm --stale-boms [--manifests-dir DIR]  # BOMs the store no longer backs
bits store ls|rm --stale-rev-markers [--older-than DAYS]  # revision claims of failed builds
```

`ls`, `rm`, `verify` and `cat` act on `$BITS_S3_STORE`, else the site's
`store.operations`, with the bucket's own S3 keys (`~/.bits/s3keys`, or
`$BITS_AWS_KEYS_FILE`, or `AWS_ACCESS_KEY_ID`); `gc`, `stats` and `upload` also take
`--remote-store`. `rm` with nothing to narrow the selection refuses and exits 2, unless
`--force`.

A build claims its revision number in the store (`MANIFESTS/rev-index/`) before it
starts; one that fails leaves the claim, which the same package hash takes again.
`--stale-rev-markers` selects the claims no stored tarball carries, older than
`--older-than` days (default 7; a build taking its claim again refreshes it, so one
still running keeps its own), narrowed by `--arch`, `--package` and `--version`. An S3
store only: bits-store keeps what is written.

**`bits cvmfs <verb>`** — a deployed CVMFS tree and the producer-side publish pipeline:

```bash
bits cvmfs platforms|show|summary     # inspect a deployed tree (read-only)
bits cvmfs stage --repo REPO --path PATH --tar TAR …   # producer-side staging
bits cvmfs publish --manifest FILE --repo REPO …        # producer-side publish of a build manifest
bits cvmfs release --pipeline ID …    # make a release (links + merged view) from one build, any time
```

`bits cvmfs platforms|show|summary` inspect the tree under `--cvmfs`, by default the
`prefix:` of `./cvmfs.yaml`.

`bits cvmfs publish` reads each package's tarball as
`<tars-root>/<arch>/<package>/<package>-<version>-<revision>.<arch>.tar.gz`
(`--tars-root` default `$BITS_WORK_DIR/TARS`, `--arch` default `$BITS_ARCH`). Other
defaults from the environment: `--prepub-url` `$PREPUB_URL`, `--token`
`$PREPUB_API_TOKEN`, `--build-id` `$CI_PIPELINE_ID`, `--trust-manifest`
`$BITS_TRUST_MANIFEST`. It prints `PUBLISHED <job id> <label>` or `SKIPPED …` per
package on stdout and `FAILED …` on stderr, and exits non-zero when a package failed.

#### The CVMFS layout file: cvmfs.yaml

A recipe repository may keep its CVMFS layout in a `cvmfs.yaml` in its top directory,
beside its `defaults-*.sh`, with the same keys as under `system:` in its defaults:
`prefix`, `cvmfs_user_prefix`, `cvmfs_packages_template`, `cvmfs_releases_template`,
`cvmfs_modules_template`, `cvmfs_shared_path_template`, `cvmfs_views_template` and
`cvmfs_view_exclude`. It counts as part of the first profile of the `--defaults`
chain taken from that repository, beneath that profile's own keys. So a later
profile still changes a key (e.g. a nightly's releases and views templates), and a
group overlay's file wins over the base repository's layout (`--defaults
atlas::gcc15` publishes with atlas.bits' layout, not stacks.bits'). Where several of the chain's
repositories have a layout, a file never overrides a key that a more specific one
set, in its file or its profiles: first the group's (the repository of the first
profile after `release`, as in `--defaults <group>::<compiler>`), then the search
path (`-c`, then `BITS_PATH`). A key the group's file leaves out comes from the
others (an empty string, written `key: ""`, clears it; a bare `key:` is an error). A `cvmfs.yaml` in the recipe directory (`-c`) that no profile came
from lies beneath all of them. Profiles in such a chain should use the current key
names under `system:` (not `cvmfs_prefix`, `cvmfs_path_template` or top-level keys).
A file's `cvmfs_view_exclude` replaces the list before it; profiles' lists add up. The
prefix bits-console injects still bounds it: a declared prefix must be that one or
below it. The layout never enters a package hash. Without the file, the defaults
alone give the layout, as before. Besides builds and publishing, `bits q`, `enter`
and `load` use it for the group's modules (from the current directory, or beside the
work directory), and `bits cvmfs platforms|show|summary` for their root (from the
current directory).

```yaml
prefix:                     /cvmfs/bits.cern.ch/lcg
cvmfs_user_prefix:          "{prefix}/user"
cvmfs_packages_template:    "{prefix}/{arch}/Packages/{pkg}/{tag}"
cvmfs_modules_template:     "{prefix}/{arch}/Modules/modulefiles/{pkg}"
cvmfs_shared_path_template: "{prefix}/noarch/{pkg}/{tag}"
cvmfs_releases_template:    "{prefix}/releases/{release}/{family}{pkg}/{version}/{arch}"
cvmfs_views_template:       "{prefix}/views/{release}/{arch}"
```

The shell reads `prefix` and `cvmfs_modules_template` as plain `key: value` lines; a
modules template that is not `<absolute directory with one {arch}, {platform} or {install_dir}>/{pkg}`
(default when the file has none: `{prefix}/{platform}/Modules/modulefiles/{pkg}`),
or a file without `prefix`, gives `bits q`, `enter`, `printenv`, `load` and `setenv` no
CVMFS modules. The file is not read when `$BITS_CVMFS_PREFIX` is set; an empty value
turns the CVMFS modules off.

Before a package is unpacked, its tarball's sha256 must be the one certified for it: the entry of the store's signed manifests (`--trust-manifest URLS`, default `$BITS_TRUST_MANIFEST`, else the store's, found as a build finds them; `none` uses the build manifest alone), else, for a build not signed yet, the build manifest's `tarball_sha256`. That fallback checks consistency, not provenance: the tarball is the one the build recorded, but nothing signed says the build was trusted; each package published so says so on stderr. When a signed manifest is there but does not verify (a wrong trust key, an expired or tampered one), a package of its architecture (any, for the shared one or one given by `--trust-manifest`) without a signed entry is refused, and when none verifies the publish stops: none falls back to the build manifest. In a store with the orchestrator's marker (`MANIFESTS/orchestrator.json`), an architecture with no signed manifest that verifies (its own; `-shared` for noarch packages) is not "nothing certified yet" either: the publish to the final destination takes only the packages this run built (`outcome: built_from_source`, not `packed_earlier`) on their build manifest and refuses the others; a store that cannot say whether it has the marker counts as having it. So an architecture the orchestrator has not certified anything for yet publishes only what its build built, until its first certification (`bits publish PACKAGE` refuses such a package too). Manifests given by `--trust-manifest` cover every architecture. With `--require-signed-installed` (bits-console's CI passes it), a publish to the final destination (the build's path has no `{day}`, or an empty one) stops before sending anything, with exit status 4, when a package an earlier run installed or packed on this host (`outcome: already_installed`, or `packed_earlier`) has no signed entry (one with no tarball here, such as an overlay's, is not sent and not checked; one already on CVMFS with its tarball here is); one this run built or fetched still goes on its build manifest, and a nightly's dated path takes them all so. A build manifest from before 2026-11-29 records no day: its publish counts as final. The build manifest's `cvmfs_templates.day` is the day its path has. A local tarball that differs is replaced by the certified object fetched from the store (`--store`, comma-separated, default `$BITS_REMOTE_STORE`, else `$REMOTE_STORE`); without one the package is refused. A tarball packed by a bits older than 2026-07-11 is refused too (by `bits publish PACKAGE` as well): its `relocate-me.sh` cannot place it on CVMFS; so is one older than 2026-10-09 whose target contains its build's `PKG_DIR` (a build with the removed `--cvmfs-prefix`). Rebuild such a package.

`bits cvmfs publish` places every package of the build with the build's own CVMFS
templates (recorded in its manifest). A group that sets `cvmfs_packages_template`
(e.g. `{prefix}/{arch}/{family}{pkg}/{tag}`) publishes each package once at that
path: one already published by the same build hash is skipped, one published by a
different build is refused. Its `cvmfs_releases_template` is then the **release
view** (the release links), created only with `--release-view` (bits-console:
*Create release view*) or by `bits cvmfs release`, and only after every package
published (never for a build whose top-level packages all live outside its arch,
such as the toolchain alone, nor for a build on the main line, with no `release`
variable or `--set release=...` and a recipe branch named main, master or HEAD; then
`--release-view` prints `[publish] no release: ...` and the packages are still published): one relative symlink per package, sent
via prepub's ingest path so it merges into a release directory other platforms
already use (without ingest, only a new release directory works). Such a publish
also adds, once per arch, a `BASE/1.0` modulefile in the modules directory that
sets `BASEDIR` (relative to itself) to the packages directory, which is what bits
modulefiles resolve against ($BASEDIR/<pkg>/<ver-rev>). Packages published
elsewhere (noarch packages, a toolchain with [`own_hash: true`](#shared-toolchains-own_hash)) get a relative symlink there. With the
ALICE-style templates
`{prefix}/{arch}/Packages/…` and `{prefix}/{arch}/Modules/modulefiles/{pkg}`,
`BITS_CVMFS_PREFIX=<prefix> bits q`, `enter`, `setenv` … then use them.
A package's modulefile is published inside it (`etc/modulefiles/<pkg>`); after
the packages, one job adds a relative symlink `<modules dir>/<pkg>/<ver-rev>` to
it for each package that has none yet, instead of a commit per modulefile. Like
the release view, it merges into an existing directory and so needs prepub's
ingest path; two publishes adding the same links at the same time make the
second one fail (the next publish finds them there). Template tokens: `{prefix}` (the group's or the user's root) `{pkg} {version} {revision} {tag}`
(version-revision) `{family} {platform}` (console platform, e.g. `x86_64-el9`)
`{arch}` (build arch, e.g. `x86_64-el9-gcc15-opt`) `{install_dir}` (`--install-dir`) `{commit}` `{user}` `{release}` `{day}`, and any
variable of the defaults as `{name}` (e.g. `{root_release}`, also from `--set`),
filled for the whole build like `{release}`: an empty value drops its segment, and a
value must be one path segment (letters, digits, `._+-`).

A store tarball's file times are zero (it is reproducible, see the Pack step of the
[build lifecycle](#build-lifecycle-with-a-store)); the published files get the time
the build recorded the package instead (its manifest `completed_at`), so CVMFS
shows when it was built (a reused package: when the build reused it), not 1970.

`--publish-path` chooses how prepub receives each package: `ingest` (default) sends
the tar and prepub commits it alone; `ingest-batch` sends the same tar and lets
prepub commit packages that wait at the same time together (the prepub must offer
that path, `ingest_batch_max`); `staged` prepares the package here and sends prepub
the result to graft. On the ingest paths `--compress` writes each package's tar
straight through `pigz -1` and sends it gzip-compressed (prepub decompresses it into
`cvmfs_server ingest`), when `pigz` is installed and prepub lists `gzip` in its
health's `tar_encodings`; otherwise the tar is sent as it is and the log says why.

`{day}` is a nightly path slot: when a template uses it, bits fills in the UTC
weekday (`Mon` … `Sun`); `bits build --day DAY` (or `day:` under `system:`) sets
it, and an empty value collapses the segment. It is layout only — never hashed,
never part of the store path or manifest key. A reserved build (`bits cvmfs-path`,
then the build) should pass the same `--day` to both, so the two agree across a
UTC midnight.

A nightly can give the packages it rebuilds every night slots of their own, so they
rotate rather than pile up as `<version>-<revision>`:

```yaml
system:
  nightly:
    packages: [ROOT]
    path: "{prefix}/{arch}/Packages/{pkg}/{version}-{release}-{day}"
    expire_after: 8d       # optional: the store deletes their builds 8 days later
```

Only the listed packages go to `path` (e.g. `Packages/ROOT/master-dev-Mon`); the
rest of the build keeps the packages template. `{release}` and `{day}` are filled as
in the other templates, and a `path` that names `{release}` needs one (`--set
release=...`); `bits cvmfs-path` gives the same path. Such a package gets no
modulefile (its baked `<version>-<revision>` would name a directory that is not
there): the view's `setup.sh` sets its environment, pointing at its slot. Publishing
into a slot that holds last week's build needs `--replace-on-conflict` (bits-console:
the job's *Replace a package at the same path*). A group with a release view
(`cvmfs_releases_template`) still gets a release link per revision for it.

With `expire_after` (`1d` to `366d`), uploading to bits-store asks it to delete those
packages' builds, and the BOMs that list one, that many days later (bits-store with
`expire` on). A build a common manifest lists stays, and one a later build reused stays
while that build's BOM does. Their dependencies and revision markers stay. Only uploads
to bits-store carry the expiry; other stores ignore `expire_after`. A bits-store older than 2026-12-07 refuses such an upload: update
it first.

When a `cvmfs_packages_template` is set, each package upload carries its target
path and build hash, so cvmfs-prepub
completes a rerun queued behind the original without publishing it twice, and
refuses a path another build published. With `--replace-on-conflict` a package
whose published hash differs is sent with `replace`: prepub deletes the old
subtree and commits this build's. That needs prepub with `replace_on_conflict`
(its `/api/v1/health` says `replace_allowed`), which bits checks before uploading;
a package published without a hash is never replaced. Modulefiles, release views
and aliases are never replaced. On the staged path, replacing also needs the
ingest path on the prepub node, which does the delete.
Before uploading on the ingest path, bits asks prepub for its per-package size limit
(`max_tar_size`) and refuses a larger tar with a message naming both sizes,
instead of failing with a bare connection reset.

A group that sets `cvmfs_views_template` (e.g. `{prefix}/views/{release}/{arch}`)
and a `cvmfs_packages_template` (without it the views template is ignored)
gets, with each release, a **merged view** like an LCG view: `bin lib lib64 include
share cmake python libexec man` of every package merged into one tree of relative
symlinks to the published packages (the dependent package wins a collision; each
is logged). The view links into the packages, not through the release links, so a
group can have views without `cvmfs_releases_template`; each is made when its
template is set. A subdirectory only one package fills, with nothing of it excluded, is
linked whole (e.g. `include/boost`); the top-level directories, `lib*/pkgconfig`,
`lib*/python*`, `lib*/python*/site-packages` and `share/man` stay real directories. The view also has
`setup.sh` (locates itself under bash/zsh) and `setup.csh`. They also set what
loading the release's modules sets: each package's `<PKG>_ROOT` and the
recipes' other `setenv`s (pointing at the packages, not the view), and path
entries outside the view. The modulefiles are read without Tcl, in the forms bits
writes; the view's `.meta.json` records under `setup` whether that covers all of
them (`modules`) and, if not, what was not understood (`problems`). When it covers them and
the release has one top-level module, the view also has
`.setup-complete.<pkg>.<ver-rev>`, and that module a link to it beside its
modulefile, `<modules dir>/<pkg>/.<ver-rev>.view` (a file, so modulecmd passes it
over). A view later made for another revision has no such file for this one: the
link then leads nowhere.
`system.cvmfs_view_exclude: [pkg, …]` leaves packages out. The file lists come from `.bits-view.json`, which every build writes into the package just
before packing (so later changes to the local tree don't leak in); for a tarball
built before that, from the tarball itself. A recipe shapes its own part of the
view with `view:`: `false` keeps the package out, `exclude: [share/doc, lib/*.a]`
drops paths, `include: [etc/root]` adds paths beyond the default directories.
`view:` is presentation only: it is not hashed (no rebuild), and the rules of the
build that creates the view (recorded in its manifest) apply.

A release is **one build**, normally of a top-level package that requires the
whole release (e.g. an `LCG` metapackage requiring externals and generators): its
view holds that build's packages and nothing else. The view's `.meta.json` records
a fingerprint of its links, setup scripts and members, the members (every package,
with its published path), the top-level packages and the build id. A view that
was published without a fingerprint is left as it is; one that
differs is replaced (prepub must allow replacing: `replace_on_conflict` on the
node; `--replace-on-conflict` is not needed), one that is unchanged is not sent
again, and one made from other top-level packages is replaced only with
`--force-view` (also when prepub cannot say whose view it is). Packages are put in
dependency order, ties by name, so the same build gives the same view whether it
is made at build time or later. Replacing deletes the old view and publishes the new one in the
next revision, so for one revision there is none; running the release again
restores a view lost there. Release links are only added: an existing link is
kept, so a release keeps the revision it was first published with.
`--wait` waits for every job, the packages before the release, so the release
never links a package that did not land.

**`bits cvmfs release`** makes the release of a build that was published without
it, or makes it again, from the S3 store alone (no work directory):

```bash
bits cvmfs release --pipeline 15952964 --repo bits.cern.ch --remote-store b3://bits-store \
    --prepub-url https://prepub.example --trust-manifest URL[,URL]
```

| Option | Meaning |
|---|---|
| `--pipeline ID` | The CI pipeline that made the build; its BOMs are found through `BUILDS/by-pipeline/<ID>/` in the store |
| `--build-id ID` | Or: the build id (`MANIFESTS/<ID>/`); with `--pipeline` too, that pipeline's build of that id (a pipeline that built several platforms needs it). One of `--pipeline`, `--build-id` is required |
| `--repo REPO` | The CVMFS repository. Required |
| `--remote-store URL` | One S3 store (`b3://`) with the BOMs and tarballs (`$BITS_REMOTE_STORE`) |
| `--trust-manifest URLS` | Signed manifests that must attest every package (its hash and sha256) (default `$BITS_TRUST_MANIFEST`); without either, certification is not checked |
| `--trust-groups G1,G2` | With `--trust-manifest`: the groups whose signed entries are trusted, as for `bits build` |
| `--prepub-url URL`, `--token TOKEN`, `--bearer-auth` | cvmfs-prepub API URL (`$PREPUB_URL`), its token (`$PREPUB_API_TOKEN`) and the bearer-header form of it, as for `bits cvmfs publish` |
| `--arch ARCH` | The build's architecture, when its top-level package is noarch (otherwise the one most of its packages have) |
| `--work-dir DIR` | Where fetched tarballs go (default: a temporary directory, removed afterwards) |
| `--tmpl-prefix`, `--prefix-fallback`, `--platform`, `--install-dir`, `--user` | As for `bits cvmfs publish`; used both to see what is on CVMFS already and to publish |
| other options | Passed to `bits cvmfs publish` (e.g. `--publish-path`, `--direct-s3`, `--force-view`) |

It reads the build's BOMs (one per effective architecture: the build's, its
toolchain's, noarch), which carry the build's `cvmfs_templates`, its requested
packages and per package its `view:` rules and `requires`. Packages not yet on
CVMFS are fetched from the store (exactly the tarball the BOM names), their sha256
checked against the BOM;
then `bits cvmfs publish --release-view --wait` publishes them and makes the
release links and the view. BOMs written before they carried templates cannot be
released this way: publish the build again with a current bits.

Earlier names of these commands are listed in [Renamed and removed](RENAMED.md#commands).

### Confusing command pairs

| Pair | Acts on | Which is which |
|---|---|---|
| `clean` vs `prune` | build leftovers vs persistent workDir | `clean` deletes temporary build trees and installed versions no `latest` link points to; `prune` evicts packages by age, disk pressure or retention rules |
| `prune` vs `store gc` | persistent workDir vs shared S3 store | `prune` is local disk/age eviction; `store gc` is reachability GC of the S3 store |
| `stats` vs `store stats` | local build logs vs S3 store | `stats` reports a monitored build; `store stats` summarises store usage |
| `publish` vs `store upload` | CVMFS vs S3 store | `publish` puts a package on CVMFS; `store upload` writes a tarball to the S3 reuse store |
| `publish` vs `cvmfs publish` | one local package vs a whole build | `bits publish` publishes one package from the local work dir (or writes a release view into a local tree that holds the deployed packages); `bits cvmfs publish` publishes every package of a build manifest from its store tarballs (the CI publish pipeline) |

---

### Work Directory Layout

After `bits build ROOT` the work directory (`sw/` by default) has this structure:

```
sw/
├── <arch>/                        ← architecture string (e.g. slc9_x86-64)
│   ├── <package>/
│   │   ├── <version>-<revision>/  ← installed package tree
│   │   │   ├── bin/, lib/, include/, etc/
│   │   │   └── etc/profile.d/init.sh
│   │   └── latest -> <version>-<revision>   ← convenience symlink
│   ├── <family>/<package>/…       ← same layout when package_family is set
│   └── Brewfile                   ← macOS only: Homebrew system layer (bits brew)
│
├── share/                         ← architecture-independent packages (architecture: share)
│   └── <package>/<version>-<revision>/
│
├── BUILD/                         ← temporary per-package build trees
│   └── <pkghash>/
│       ├── <package>/             ← $BUILDDIR during compilation
│       └── log                    ← build log (removed with the tree after a successful build)
├── INSTALLROOT/<pkghash>/         ← staging install area holding $INSTALLROOT (removed after a successful build)
├── TMP/                           ← staging area while a tarball is unpacked
├── LOGS/<arch>/                   ← build stats (bits stats) and --parallel failure summaries
│
├── TARS/                          ← content-addressed tarball store
│   └── <arch>/
│       ├── store/<h2>/<hash>/*.tar.gz
│       ├── <package>/<tarball> -> ../../<arch>/store/<h2>/<hash>/<tarball>   ← by-name symlinks
│       └── dist/, dist-direct/, dist-runtime/     ← dependency-set symlinks
│
├── SOURCES/                       ← source checkouts and downloads
│   ├── <package>/<version>/<commit>/   ← $SOURCEDIR
│   └── cache/<h2>/<hash>/<filename>    ← downloaded source archives (sources: field)
│
├── REPOS/                         ← cached repository-provider checkouts
│   └── <provider>/<commit>/       ← recipe files live here
│
├── MODULES/                       ← modulefile cache for bits enter / load
│   ├── <arch>/
│   └── <build_id>/<arch>/         ← reuse overlays (bits import)
│
├── .bits-view-cache/<arch>/       ← merged views built for --view (unused ones removed after $BITS_VIEW_TTL_DAYS days, default 7)
│
├── MIRROR/                        ← git mirrors (--reference-sources)
├── FETCH_CACHE/<arch>/<package>/<version>/   ← $BITS_FETCH_CACHE of a build
├── PACKED/TARS/<arch>/store/<h2>/<hash>/<tarball>.sha256   ← tarballs packed on this host
├── QUARANTINE/                    ← tarballs signed reuse refused (kept, never unpacked)
├── TESTS/                         ← test results (--run-tests)
│   ├── summary.json               ← the run's, for CI
│   └── <package>/                 ← result.json, junit.xml, test.log (bits-recipe-tools), summary.json
├── wrapper-scripts/               ← put first on PATH during a build
├── tmp/                           ← scratch of bits cvmfs publish
├── .packages/<arch>/[<family>/]<package>/<version>   ← sentinels bits prune ages packages by
├── .published/<arch>/<package>/<version>-<revision>   ← CVMFS publish markers (bits prune --retain)
│
├── SPECS/                         ← generated build scripts
│   └── <arch>/[<family>/]<package>/<version>-<revision>/
│
├── MANIFESTS/                     ← build manifests (see §25)
│   ├── bits-manifest-<package>-<timestamp>.json   ← <package>: the last one named on the command line
│   └── bits-manifest-latest.json  ← symlink to most recent
│
└── STORE_CHECKSUMS/               ← integrity ledger (opt-in, see §21)
    └── TARS/<arch>/store/…/<tarball>.sha256
```

`BUILD/` directories are removed after a successful build unless `--no-auto-cleanup` is given (development packages from `bits init` keep theirs). Use `bits clean` to remove stale `BUILD/` and `TMP/` trees, or `bits prune` to evict old packages from `<arch>/` and `TARS/` based on age or disk pressure.

---

## 17. Recipe Format Reference

### File layout

```
<recipe-repo>.bits/
  <package>.sh         normal recipe
  defaults-<name>.sh   defaults profile
  patches/             patch files referenced by the patches: field
  recipes/<package>.sh recipes may live here instead (a copy at the root wins;
                       defaults-*.sh, patches/ and checksums/ stay at the root)
```

A recipe file consists of a YAML block, a `---` separator, and a Bash script:

```
<yaml header>
---
<bash build script>
```

The header ends at the first line that contains only `---` (surrounding spaces or
tabs allowed). A `---` that shares its line with other text (a comment or a value)
does not end it, but a bare `---` line inside a block scalar does. A file with
no such line is rejected ("recipe has no '---' front-matter terminator line"). The
same rule applies to `defaults-*.sh` files.

**Includes.** In the Bash body, a line consisting only of `#!include <path.sh>`
(resolved under the recipes repository root) or `#!include "path.sh"` (relative to
the recipe's own directory) is replaced by that file's content before variable
substitution and hashing, exactly as if it were written inline. Includes may nest;
cycles, absolute paths and paths escaping their base with `..` are rejected. Ordinary
`#include` lines (e.g. C code in a heredoc) are left alone. In the YAML header,
`key: !include file` inserts a file's content (`.yaml`/`.yml` parsed as YAML, `.json`
as JSON, anything else as text); the path is relative to the recipe's repository and
must stay inside it.

### YAML header fields

#### Identity

| Field | Required | Description |
|-------|----------|-------------|
| `package` | Yes | Package name. The file name must be this name in lower case plus `.sh` (`ROOT` → `root.sh`), and dependants must spell it exactly as written here. |
| `version` | Yes, unless `version_from` is set | Version string (must be a YAML string). May use `%(year)s`, `%(month)s`, `%(day)s`, `%(hour)s`, `%(tag)s`, `%(tag_basename)s`, `%(commit_hash)s`, `%(short_hash)s`, `%(name)s` (or `%(package)s`), `%(branch_basename)s` and `%(branch_stream)s` (the recipe repository's branch, and that branch without `-patches`), `%(defaults_upper)s`, `%(root_dir)s`, `%(platform_machine)s`, `%(sys_platform)s`, `%(os_name)s` and the recipe's own `variables:`. The same placeholders, plus `%(version)s`, serve `source`, `sources` and `patches`. |
| `version_from` | No | Name of a defaults `variables:` entry whose value becomes this package's `version`. For a package without `source:`/`sources:` it also sets `tag` and the commit hash, so a synthetic package (e.g. a release view) can follow a release variable. Fatal if the variable is not defined in the active defaults. |

#### Source

| Field | Description |
|-------|-------------|
| `source` | Git repository URL (or a local path). The repository is cloned / updated into `$SOURCEDIR`. Only a development package's local checkout may be a Sapling one; a URL is always cloned with git. |
| `tag` | Tag, branch, or commit to check out (default: `version`). May use the date substitutions (`%(year)s`, `%(month)s`, `%(day)s`, `%(hour)s`), other header fields such as `%(version)s`, and defaults or recipe `variables:`, whose values may name other variables (a `variables:` entry `lcg_branch` with value `"%(release)s"`; expanded in up to ten passes). |
| `write_repo` | Push URL set on the clone of `source:`, in the build and in `bits init` (default: `source`). |
| `sources` | List of source archive URLs to download before the build, or `file://<path>`: a file inside a recipe repository, given relative to its root (the config dir and each `BITS_PATH` repository are searched; an absolute path is looked up there too), whose content is part of the package hash. Each file is placed in `$SOURCEDIR` and exposed as `$SOURCE0`, `$SOURCE1`, … |
| `patches` | List of patch file names, relative to the `patches/` directory of the recipe repository. They are copied to `$SOURCEDIR`, exposed as `$PATCH0`, `$PATCH1`, …, and by default applied with `patch -p1` before the recipe body runs. Each entry may carry an inline checksum, a `strip=N` level and/or a conditional matcher — see [Conditional patches](#conditional-patches). |
| `auto_extract` | Whether bits unpacks the `sources:` archives in `$SOURCEDIR`. Default `true`; a value other than `true` or `false` stops the build. With `false` (in the recipe, or in the active defaults for every package), the archives are left there as downloaded (`$SOURCE0`, …) for the recipe body to unpack; bits still applies `patches:` unless `auto_patch` is `false` too, so a recipe with patches sets both. It is not part of the build hash: switching it rebuilds nothing, so rebuild with `--force-rebuild <package>`. |
| `auto_patch` | Whether bits applies the `patches:` itself. Default `true`; a value other than `true` or `false` stops the build. With `false`, bits still stages the patch files in `$SOURCEDIR` and exports `$PATCH0`, … and `$PATCH_COUNT`, but the recipe body must apply them. The global `--no-auto-patch` flag or `auto_patch: false` in the active defaults turns it off for **every** package. See [Controlling patch application](#controlling-patch-application). |

More on these fields:

- **`sources`**: an entry may start with `(regex)` to apply only on matching architectures; the outer parentheses only delimit the pattern, which is matched from the start of the architecture (as a glob if it is not a valid regex), so "not macOS" is `((?!osx).*)https://…`. An entry written `$(…)` is passed to bash as `echo …` with `$ARCHITECTURE` set, and the output is the URL (e.g. `$(https://example.com/tool-${ARCHITECTURE}.tar.gz)`). A plain or `(regex)` entry may carry an inline checksum (see [Checksum verification](#checksum-verification)). If a recipe declares both `source:` and `sources:`, the defaults choose which one is built: `source_mode: tar` (default) or `git`, under `system:` or `variables:`; `BITS_SOURCE_MODE` overrides it for one build. In `tar` mode the recipe's `tag:` is dropped with `source:`, so `%(tag)s` is then the version; a development package always builds from its checkout.

Metadata / publish-policy fields — all **hash-excluded** (editing them never
rebuilds anything; see [Licence compliance and redistribution policy](#licence-compliance-and-redistribution-policy)):

| Field | Description |
|-------|-------------|
| `license` | SPDX licence identifier (`LicenseRef-*` for custom licences; `NOASSERTION` for system shims). Recorded in the build manifest, the publish BOM, the signed manifest and the package's `.meta.json` (the License of its RPM, `bits rpm`); feeds the per-package and per-release `NOTICE` files and the `bits compliance` audit. |
| `acknowledgment` | Attribution text required by the licence; written into the per-package `NOTICE`. |
| `references` | Names of the package for vulnerability scanners: CPEs (`cpe:2.3:a:<vendor>:<product>:<version>:…`) and purls (`pkg:…`), with `%(version)s`, `%(name)s` and `%(tag)s` filled in. Hash-excluded. |
| `fetch_cache` | `true` for a recipe whose build downloads sources itself (Bazel externals, OpenLoops process lists, ATLAS externals): bits keeps what it downloaded in the store and gives it back to later builds. Not part of the package hash. |
| `redistributable` | Which forms may be redistributed: `all` (default), `binaries`, `sources`, `none`. Restricted binaries are never uploaded to the store (but bits-store's private `/restricted`) nor published to CVMFS; restricted sources are never mirrored to `SOURCES/cache/`. Legacy `true`/`false` = `all`/`none`; unknown values fail closed as `none`. |
| `description`, `url`, `homepage`, `source_url` | Free-text metadata, also hash-excluded. `description`, `url` and `homepage` are recorded in the package's `.meta.json`: the Summary and URL of its RPM (`bits rpm`). |

More on these fields:

- **`references`**: a leading `v` is dropped from a CPE's version. They are written into the SBOMs: the first CPE and the purl on the CycloneDX component, further CPEs as `syft:cpe23` properties (as syft writes them, which grype reads), every CPE in SPDX. A `PythonPipRecipe` without a purl gets `pkg:pypi/…` automatically.
- **`fetch_cache`**: bits fills `$BITS_FETCH_CACHE` from the store before the build and saves what the build left there after a successful build, so a later build of the same version keeps working when upstream changes or disappears. Only honoured when the defaults name the cache under `system: fetch_cache: <name>`. The recipe points its tool at the directory, e.g. `bazel build ${BITS_FETCH_CACHE:+--repository_cache=$BITS_FETCH_CACHE}`. Each file is stored once by sha256 (under `SOURCES/cache/`, shared by all versions). The list of files of a version on an architecture is written once, by the first build that saves it; a later build restores exactly that list and warns about files it downloaded that are not in it. Nothing is saved without a write store or when `redistributable` forbids sources. File names with a newline or a backslash are not saved.

**Source archives detail.** When `sources:` is specified, bits downloads each file to `$SOURCEDIR` under its basename. Archives (`.tar.gz`, `.tgz`, `.tar.bz2`, `.tbz2`, `.tar.xz`, `.txz`, `.tar.zst`, `.zip`) are then **unpacked in place**, with the top-level directory common to all their entries stripped, so `$SOURCEDIR` holds the source tree (not with `auto_extract: false`); other files are left as they are. A downloaded file in `$SOURCEDIR` is a hard link to its copy in `SOURCES/cache/` (a copy when linking fails, and for `file://` sources), so a recipe must not change it in place. `$SOURCE_COUNT` holds the number of entries:

```yaml
sources:
  - https://example.com/mylib-1.0.tar.gz,sha256:e3b0c...
  - https://example.com/mylib-data-1.0.tar.gz
```

```bash
# Both archives are already unpacked into $SOURCEDIR; their names stay available
echo "building from $SOURCE0 ($SOURCE_COUNT source files)"
cmake -S "$SOURCEDIR" -B "$BUILDDIR" -DCMAKE_INSTALL_PREFIX="$INSTALLROOT"
```

**Patches detail.** Patch file names listed in `patches:` must exist in the `patches/` subdirectory of the recipe repository. They are copied to `$SOURCEDIR` and, by default, applied there in order with `patch -p1` before the recipe body runs:

```yaml
patches:
  - fix-include-order.patch
  - disable-broken-test.patch,md5:d41d8cd98f00b204e9800998ecf8427e
```

The `$PATCH0`, `$PATCH1`, … and `$PATCH_COUNT` variables are exported too; you only need them when you apply the patches yourself (next section).

##### Controlling patch application

By default bits applies the `patches:` list automatically (with `patch -p1`) before
the recipe body runs, and writes a `.bits_patched` sentinel so incremental rebuilds
don't double-apply. Sometimes a recipe needs to patch differently — a non-default
strip level, a patch that must be applied *after* an in-tree code generation step, or
a source tree that has to be rearranged first. For those cases you can turn the
automatic application **off** and do it yourself; the patch files are still staged in
`$SOURCEDIR` and named by `$PATCH0..$PATCH_COUNT` either way. A development package
without `sources:` is the exception: its checkout is used as it is, no patch is
staged or applied, yet
`$PATCH0`, … are still exported. A package with neither `source:` nor `sources:` has
its patches staged but never applied.

Three ways to disable automatic application, from most to least targeted:

- **Per recipe** — add `auto_patch: false` to the recipe header. Only that package is
  affected; everything else still auto-patches. This is almost always the right choice.
- **Whole build, command line** — pass `--no-auto-patch` to `bits build`. No package is
  auto-patched for that invocation.
- **Whole build, defaults profile** — add `auto_patch: false` to a `defaults-*.sh`
  file. Every build using that profile skips automatic patching.

A global switch (CLI flag or defaults) wins over the per-recipe field, and **every
patched recipe** is then responsible for applying its own patches or it will build
against unpatched sources.

When you take over, use the `bits_apply_patches` shell helper (available in every
recipe body) instead of hand-rolling the loop — it applies every staged patch in
order with a single strip level (per-entry `strip=N` is not used) and is idempotent
across incremental rebuilds:

```yaml
package: mylib
version: "1.0"
sources:
  - https://example.com/mylib-1.0.tar.gz
patches:
  - fix-include-order.patch
auto_patch: false        # bits stages the patches; we apply them ourselves
---
#!/bin/bash -e
cd "$SOURCEDIR"
bits_apply_patches          # apply all staged patches with patch -p1
# bits_apply_patches 0      # ...or a different strip level
./configure --prefix="$INSTALLROOT"
make -j"$JOBS" install
```

`auto_patch` itself is not part of the build hash: switching it (in the recipe, the
defaults or with `--no-auto-patch`) rebuilds nothing, and a package already built is
reused as it was patched. Editing the recipe body to apply the patches does change the
hash; when only the switch changes, rebuild with `--force-rebuild <package>`.

**Per-patch strip level.** A patch authored with bare paths (or the `file.orig`
convention) can keep automatic application by declaring its level on the entry,
e.g. `- generator-fix.patch:strip=0`; bits then applies it with `patch -p0`
instead of the default `-p1`. `strip=N` is an apply option, not a gate: it may
stand alone or be `&&`-joined with matcher clauses (`foo.patch:(?cuda)&&strip=0`),
but not combined with `||`; a malformed form is an error. A declared level is part
of the build hash.

##### Conditional patches

A `patches:` entry may carry a `:matcher` suffix that gates whether the patch is
applied for a given build. This is the same matcher syntax used by conditional
`requires:`, plus a version comparison, and it is most useful when a patch only
applies to a particular upstream version:

```yaml
version: "v40r4"
patches:
  # only applied (and only hashed) when the resolved version is v40r2
  - "gaudi-GaudiToolbox.cmake.patch:version=v40r2"
  # always applied
  - gaudi-merge_confdb2_parts.patch
```

The matcher is evaluated against the **resolved** version (after defaults
`overrides:` and `requires:` pins), so the same recipe patches correctly whether
the version comes from the recipe, an override, or a pin. It is the version as
written, before `%(…)s` placeholders and `version_from` are applied (`"0"` for a
recipe with `version_from` and no `version`), so gate only on a literal version. Inactive patches are
dropped *before* hashing, checkout and application, so they never affect the
build hash.

Matcher atoms:

- `version<op><value>` — `op` is one of `=`, `==`, `!=`, `<`, `<=`, `>`, `>=`;
  versions compare in **natural order** (`sort -V` semantics, so `v40r10 > v40r2`).
- `(?!osx)` / arch regex — matched against the architecture string (as in `requires:`).
- `defaults=<regex>` — active when the regex matches an active defaults profile.
- `(?VAR)` — active when the variable `VAR` is truthy (a defaults `variables:`
  entry, or a `--flavour` — see [Flavours](#flavours)).

Atoms combine with `&&` (all) and `||` (any); `||` has the lower precedence, e.g.
`version>=v40r2 && version<v41r0` or `(?cuda) || version<v40r0`. A single `|`
inside an arch regex stays ordinary alternation — only the doubled `||` combines.
If a patch carries both a matcher and an inline checksum, write them as
`name:matcher,algo:digest` (the checksum comes last). The same matcher grammar
is also accepted on `requires:`/`build_requires:` entries (there `version` means the
requiring package's own version) and on defaults `overrides:` keys.

##### Flavours

Flavour variables let a single build be tuned without editing defaults files.
They feed the `(?NAME)` matcher above and are also exported into the build
environment, so a recipe body can read them:

```bash
bits build --defaults gcc15::dev4 --flavour cuda --flavour onnx=cpu key4hep
```

Grammar (repeatable, comma-separated): `NAME` → `true`, `NAME=VALUE` → `VALUE`,
`!NAME` → `false`. A value is *truthy* unless it is empty, `0`, `false`, `off`,
or `no`. Each flavour is merged into the defaults' `variables:` map (so `(?NAME)`
sees it) **and** the `env:` map (so it is exported as `$NAME` in every recipe's
build and contributes to the package hash), unless the variable is declared
`export: false` (below). A `--flavour` overrides a defaults `variables:`/`env:`
entry of the same name.

`NAME` must be a plain identifier — `[A-Za-z_][A-Za-z0-9_]*` (a letter or
underscore, then letters/digits/underscores). **Hyphens are not allowed:** use
`use_openloops`, not `use-openloops`. The `(?NAME)` matcher only recognises an
identifier, so a hyphenated name is taken for an architecture regex, which it is
not: the build stops with a Python `re.error` ("unknown flag"). Names are also
exported as `$NAME` env vars, which cannot contain `-`. The same rule applies to defaults `variables:` keys.

Because flavours enter the shared `defaults-release` environment, they are
**global** to the build (they gate dependencies anywhere in the DAG, not just on
the named package) and changing one re-hashes the affected packages, triggering
a rebuild — the same as changing a defaults `env:` value.

##### Defaults `variables:` and predefined platform variables

The `(?NAME)` matcher reads from three merged sources:

- a `--flavour NAME[=VALUE]` on the command line (above);
- a `variables:` entry in any active defaults file;
- **predefined platform variables** derived from the architecture — on
  `osx_arm64` these are `osx`, `arm64`, and `aarch64` (the full set is `osx`,
  `linux`, `arm64`, `aarch64`, `x86_64`; only those that apply are set).

A dependency for one platform only:

- `pkg:(?osx)`: only on macOS;
- `pkg:(?linux)`: only on Linux;
- `pkg:(?!osx)`: everywhere except macOS. This one is a negative-lookahead
  **regex** matched against the architecture string, not a test of the `osx`
  variable: there is no way to negate a variable.

A defaults `variables:` entry is either a plain `name: value`, or a **gated**
form that only takes effect when its own matcher (same grammar as above) holds:

```yaml
variables:
  cuda: false                        # plain default
  use_openloops:
    value: true
    when: "(?openloops) && (?!osx)"  # only with --flavour openloops, and off macOS
```

A truthy value is anything except empty, `0`, `false`, `off`, or `no`. A
`--flavour` of the same name overrides a defaults `variables:` value.

A `--flavour`/`--set` normally also goes into the build environment, and so into
every package's hash. For a variable declared `export: false` it sets only the
variable, which then enters only the hashes of the recipes that use it:

```yaml
variables:
  athena_release:
    value: main
    export: false     # --set athena_release=release/25.0.75 rebuilds only what uses it
```

Defaults variables expand in a recipe's `tag:` and body (not in `version:`, which can
use `%(tag_basename)s`). A later profile in the chain that sets the same name to a
plain value replaces the whole entry, `export: false` included.

##### `variables` vs `env` vs `flavours` — quick comparison

These three are easy to confuse. `variables:` is **text templating only** (Python
`%(NAME)s`, never a shell variable); `env:` is a **shell variable only** (`$NAME`,
never `%(NAME)s`); a `flavour` is a CLI knob that feeds **both** at once. All keep
the name **verbatim** — none of them upper-cases it.

| | `variables:` | `env:` | `flavours` (`--flavour`) |
|---|---|---|---|
| Defined in | defaults / recipe `variables:` | defaults `env:` | CLI (repeatable) |
| Surface in recipe | `%(NAME)s` (text) | `$NAME` (shell) | both `%(NAME)s` **and** `$NAME` |
| Gates `(?NAME)` in requires/patches/overrides | defaults `variables:` only | no | yes |
| Exported into build shell | no | yes (via `defaults-release`) | yes, unless the variable is `export: false` |
| In the package hash | only through the text they expand into: recipe `variables:` in `version`/`tag`/`source`/`sources`/`patches`/body; defaults `variables:` in `tag` and the body | yes (via the `defaults-release` environment) | yes (both paths; for an `export: false` variable only through the text) |
| When evaluated | build-time text substitution, **before** hashing | exported into the shell before the recipe body runs | both |
| Name case | verbatim | verbatim | verbatim |

To use one name as *both* `%(NAME)s` and `$NAME`, pass it as a `--flavour`, or
define it in **both** `variables:` and `env:`.

> **Auto-uppercased shell variables are a separate, per-package mechanism.** For
> every dependency, bits exports `<PKG>_ROOT`, `<PKG>_VERSION`, `<PKG>_REVISION`,
> `<PKG>_HASH`, and `<PKG>_COMMIT`, where `<PKG>` is the package name with every
> non-alphanumeric character turned into `_`, then upper-cased: `boost` →
> `$BOOST_ROOT`, `common.bits` → `$COMMON_BITS_ROOT`, `o2.framework` →
> `$O2_FRAMEWORK_ROOT`. The same transform backs `%(root_dir)s` (→ `${<PKG>_ROOT}`).
> This is keyed off the **package name**, not off any `variables`/`env`/`flavour`
> entry — those keep whatever case you write.

#### Dependencies

| Field | Description |
|-------|-------------|
| `requires` | Runtime + build-time dependencies. |
| `build_requires` | Build-time-only dependencies (e.g. `cmake`, `ninja`). |
| `runtime_requires` | Not a recipe input: bits fills it from the resolved `requires:` list, so a value written in a recipe is ignored. |
| `untracked_requires` | Runtime-linked dependencies **left out of this package's identity hash**: changing one rebuilds only the dependency, not this package or anything above it. **You are responsible for ABI compatibility.** |

More on these fields:

- **`untracked_requires`**: meant for iterating on a dependency you control; the dependency itself is hashed normally, and a reused consumer is not recompiled against the new dependency. Builds whose closure includes one are recorded as `provenance: loose` in `.meta.json` (still publishable). A reused consumer's `init.sh` names the dependency by the `<version>-<revision>` it was built with. With a fixed `force_revision` (`""` or a label) that path stays the same and reused consumers pick up the new build; without one bits warns, and a consumer set up on its own keeps its build-time revision unless the new one is set up first.

Each entry in `requires` / `build_requires` is a string in one of these forms:

| Form | Meaning |
|------|---------|
| `name` | Plain dependency. |
| `name:matcher` | Conditional dependency. `matcher` uses the [patch matcher grammar](#conditional-patches): an architecture regex matched from the start of the architecture string (`(?!osx)` for non-macOS, `osx` for macOS only), `defaults=<regex>`, `(?VAR)`, or `version<op><value>` on the requiring package's version, combined with `&&`/`\|\|`. |
| `name = version` | Pin the dependency to `version` (sets both its `version` and `tag`). |
| `name = version:matcher` | Version pin that applies only when `matcher` is satisfied. |

Only one version pin per dependency is allowed across the whole graph; conflicting pins (or a pin that arrives after the dependency was already resolved) abort the build. Prefer the defaults `overrides:` block (see [Defaults Profiles](#18-defaults-profiles)) for version pinning; the in-recipe `= version` form is for constraints that belong to the consuming package.

#### Environment exported by this package

| Field | Description |
|-------|-------------|
| `env` | Variables exported by this package's `etc/profile.d/init.sh`, which the build of every package that depends on it and `bits enter --dev` source; values may use `%(…)s` placeholders. Part of the package hash. bits does not put them in the modulefile that `bits enter` / `bits load` use without `--dev`: the recipe writes that one (e.g. with bits-recipe-tools' `ModuleRecipe`). |
| `prepend_path` | Variables to prepend to (e.g. `PATH`, `LD_LIBRARY_PATH`), in the same `init.sh` as `env`; values may use `%(…)s` placeholders. |
| `append_path` | Variables to append to, in the same `init.sh` as `env`. |

#### System-package integration

| Field | Description |
|-------|-------------|
| `prefer_system` | Architecture regex. When it matches (or with `--always-prefer-system`), bits runs `prefer_system_check`. |
| `prefer_system_check` | Bash snippet (sees `$REQUESTED_VERSION`). Exit 0 to use the system package instead of building it; non-zero to build it. |
| `prefer_system_replacement_specs` | Map of regex to replacement spec. When `prefer_system_check` succeeds and prints a line `bits_system_replace: <key>`, the first entry whose regex matches `<key>` takes the package's place: built from its own `recipe:` (`%(key)s` in its `version` is replaced by the key), or taken from the system when it has none. With no matching entry bits warns and builds the package. |
| `system_package` | Name (or list of names) of the distribution package that provides a package taken from the system, for the SBOM. Default: the recipe's name, lower-case, with `-libs` and `lib` spellings. |
| `system_requirement` | Architecture regex. When it matches, bits runs `system_requirement_check`; a non-zero exit aborts the build with a missing-requirement error. Such a recipe must have an empty body. |
| `system_requirement_check` | Bash snippet that checks for the required system package. |
| `system_requirement_missing` | Message (e.g. install instructions) printed by `bits doctor` when `system_requirement_check` fails. |

More on these fields:

- **`system_package`**: bits asks rpm and dpkg (once per build, for all such packages) for the installed package and records it in the SBOM under the distribution's name and version, with a `pkg:rpm/...` or `pkg:deb/...` purl, which vulnerability scanners match against the distribution's advisories. If none is installed, the version comes from the check's output: a `bits_system_version: X` line, else the first line that is only a version (as `xml2-config --version` prints); the recipe's `references:` are then filled with it. Also applies to a passing `system_requirement_check`.

#### Repository provider

| Field | Description |
|-------|-------------|
| `provides_repository` | Set to `true` to mark this recipe as a repository provider. |
| `tag` | The git ref of the provider repository to clone — a branch, tag, or commit hash. Selects which snapshot of the recipe repository is pulled (falls back to `version`, then the repo's default branch). The resolved commit is recorded in the build manifest; it does not enter package build hashes (a package's hash depends only on its own recipe, sources and dependencies). |
| `always_load` | Set to `true` (alongside `provides_repository: true`) to clone this provider unconditionally at startup, before any dependency-graph traversal. Recipes in the provider's repository are then visible to all packages without requiring an explicit dependency. |
| `repository_position` | `append` (default) or `prepend` — where to insert the cloned directory in `BITS_PATH`. A provider cannot grant itself `prepend`: it is honoured only when the operator allows it with `--provider-policy NAME:prepend` (see [Provider policy](#provider-policy)); otherwise bits appends. |

The bits-providers repository URL itself accepts an `@<tag>` suffix (`$BITS_PROVIDERS`; without it, `main`), e.g. `https://github.com/bitsorg/bits-providers@<tag>`. A defaults `overrides:` entry for a provider package (`source:` and/or `tag:`, which may use `%(var)s` from `variables:`) does change which repository and snapshot is cloned; the bits-providers registry itself is chosen only by `$BITS_PROVIDERS` and its `@<tag>` suffix.

When `provides_repository: true` is set, the package's `source` URL must point to a git repository containing recipe files. It is cloned before the main build and its directory added to `BITS_PATH`. With `always_load: true` the clone happens unconditionally at startup, before dependency resolution, rather than only when the package appears in the dependency graph. See [§13](#13-repository-provider-feature) for full details.

#### Memory-aware parallelism

bits sets `$JOBS` for each package build so that concurrent `--parallel` builds do not oversubscribe the machine. Two limits apply:

- **CPU / load (all packages).** `$JOBS` is capped at `ceil(requested × oversubscribe ÷ builders)`, so the combined `-j` of all builders stays near the single-builder budget (`oversubscribe` comes from `--oversubscribe`, default 1.0).
- **Memory (all packages).** The available memory is split across the concurrent builders and divided by the per-job footprint: the recipe's `mem_per_job`, or else `mem_per_job_default` under the defaults `system:` block (2 GiB when unset; `0`/`off` removes the cap for recipes without `mem_per_job`).

The result is `min(requested, ceil(requested × oversubscribe ÷ builders), floor((available ÷ builders) × utilisation ÷ mem_per_job))`, and at least 1. With `--parallel 1` only the memory cap can lower `$JOBS`.

The **final (top-level) package** is exempt from the `÷ builders` CPU split: it depends on every other package, so it builds alone once they finish, and dividing its `-j` would needlessly starve the largest compile of the run. It is computed as if `builders = 1` — i.e. the full `-j`, bounded only by the (now full-RAM) `mem_per_job` cap. Controlled by [`--unleash-final` / `--no-unleash-final`](#bits-build) and `build_unleash_final:` under the defaults `system:` block (default on for `--parallel > 1`). `$JOBS` never enters a package hash, so this is wall-time-only build-host policy.

| Field | Description |
|-------|-------------|
| `mem_per_job` | Expected peak RSS per parallel compilation process. Accepts a plain integer (MiB) or a string with a unit suffix: `512`, `"1500"`, `"1.5 GiB"`, `"2 GB"`. When set, bits samples available system memory at the start of the package's build and applies the memory term above. Without it, `mem_per_job_default` (2 GiB unless the defaults change it) is assumed. |
| `mem_utilisation` | Fraction of available memory bits may commit, in the range `0.0`–`1.0`. Default: `0.9`. Applies to the memory cap, whether the footprint comes from `mem_per_job` or the host default. |

See also `--build-nice` ([bits build options](#bits-build)) for staggering the *priority* of concurrent builders on top of these caps.

Examples:

```yaml
# LLVM — each clang process can peak at ~2 GiB with LTO
mem_per_job: 2048

# ROOT — template-heavy; be more conservative on shared hosts
mem_per_job: 1500
mem_utilisation: 0.80
```

#### Build sandbox

| Field | Description |
|-------|-------------|
| `sandbox_network` | Outgoing network access for the build script when it runs in a sandbox: `on`, the network is **blocked**; `off`, it is **allowed** (for recipes that `pip install` or `gem install` at build time). See [§22.1 Recipe Sandbox](#221-recipe-sandbox). |

More on these fields:

- **`sandbox_network`**: without the field, `--sandbox-network` or `sandbox_network:` under the defaults `system:` block decides, else `on`. It may also be given under the recipe's `system:` block; the top-level field wins. Ignored when `--sandbox=off`.

Example:

```yaml
package: my-python-tool
version: "1.0"
tag: v1.0
sandbox_network: off   # allow pip install during build
---
pip install -r requirements.txt
```

#### Checksum verification

Each entry in the `sources` and `patches` lists may carry an inline checksum using a comma suffix:

```
<url-or-filename>,<algorithm>:<hexdigest>
```

The checksum is appended after the **last comma** in the entry. Bits recognises a suffix as a checksum only when it matches the pattern `<algo>:<hex>` where `<algo>` is one of `sha256`, `sha512`, `sha1`, or `md5` (case-insensitive). This means URLs that happen to contain commas in query parameters (e.g. `https://example.com/file?a=1,2`) are handled safely — only a suffix that looks like an actual checksum is stripped.

Examples:

```yaml
sources:
  # Plain entry — no verification
  - https://example.com/mylib-1.0.tar.gz

  # SHA-256 checksum declared inline
  - https://example.com/mylib-1.0.tar.gz,sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855

  # SHA-512 is also supported
  - https://example.com/data.tar.bz2,sha512:cf83e1357eefb8bdf1542850d66d8007d620e4050b5715dc83f4a921d36ce9ce47d0d13c5d85f2b0ff8318d2877eec2f63b931bd47417a81a538327af927da3e

patches:
  # Patch with MD5 checksum
  - fix-build.patch,md5:d41d8cd98f00b204e9800998ecf8427e
```

The `sources` entries are used to populate the `$SOURCE0`, `$SOURCE1`, … environment variables inside the build script. Bits automatically strips the checksum suffix before setting these variables, so the build script always sees the file name (the URL's basename). Entries gated off for the architecture keep their `$SOURCEn` number and count in `$SOURCE_COUNT`.

The enforcement behaviour is controlled by the `--check-checksums`, `--enforce-checksums`, and `--print-checksums` CLI flags (see [§16](#16-command-line-reference)) and by the per-recipe field below:

| Field | Description |
|-------|-------------|
| `enforce_checksums` | Set to `true` to verify this package's checksums in `enforce` mode even when the defaults profile asks for less. A `--print-checksums`, `--enforce-checksums` or `--check-checksums` flag still takes precedence. |

Mode precedence (highest wins): `--print-checksums` > `--enforce-checksums` > `--check-checksums` > recipe `enforce_checksums: true` > defaults `checksum_mode:` > `off`.

| Mode | Behaviour |
|------|-----------|
| `off` (default) | Checksums in the recipe are stored but never evaluated. |
| `warn` | A declared checksum is verified; a mismatch emits a warning and the build continues. |
| `enforce` | A declared checksum is verified and must match; the build aborts on mismatch. A **missing** checksum also aborts the build, however `enforce` was selected. |
| `print` | No verification. After the build, bits prints the SHA-256 of every source (from `SOURCES/cache/`) and patch, including packages taken from cache. Use this to populate recipes with correct checksums for the first time. |

#### External checksum files

As an alternative to embedding checksums inline, a recipe repository may store them in a dedicated sidecar file. This keeps recipes readable and makes automated checksum management simpler.

**File location:** `<recipe-repo>.bits/checksums/<package name in lower case>.checksum` (`ROOT` → `checksums/root.checksum`)

The `checksums/` directory is optional. If the file does not exist, bits falls back to any inline comma-suffix values in the recipe.

**File format (YAML):**

```yaml
# checksums/mylib.checksum
# Re-generate with:  bits checksums --write mylib

commits:                  # git tag -> pinned commit SHA
  v1.0: abc123def456abc123def456abc123def456abc1

sources:
  https://example.com/mylib-1.0.tar.gz: sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
  https://example.com/extra-data.tar.bz2: sha512:cf83e1357eefb8bdf1542850d66d8007d620e4050b5715dc83f4a921d36ce9ce47d0d13c5d85f2b0ff8318d2877eec2f63b931bd47417a81a538327af927da3e

patches:
  fix-endian.patch: sha256:a665a45920422f9d417e4867efdc4fb8a04a1f3fff1fa07e998e86f7f7a27ae3
  add-missing-header.patch: md5:d41d8cd98f00b204e9800998ecf8427e
```

All sections are optional. `commits` maps a git `tag:` to the **pinned commit SHA** expected after checking out `source:` + `tag:`. This protects against tag movement (force-pushed tags pointing to a different commit). Keyed by tag, pins for the recipe's own tag and for the tags defaults profiles override it to coexist; a branch is never pinned, since it moves. The value is a bare 40-character (SHA-1) or 64-character (SHA-256) hex string without an algorithm prefix. The older single `tag: <sha>` pin is still honoured, but only while the recipe's own tag, version and source are built: an override or version pin that changes them drops it.

**Profile repositories:** a repository providing an active `defaults-*.sh` profile (e.g. `stacks.bits`) may carry `checksums/<pkgname>.checksum` files for the sources and tags its overrides introduce. They are merged over the recipe repository's file, per entry. `bits checksums --defaults` writes them.

**Merge semantics — external file wins:** if a URL or patch filename appears in both the checksum file and as an inline comma-suffix in the recipe, the checksum file value takes precedence. This makes the checksum file the single authoritative security artefact while retaining the inline syntax as a convenient fallback for simple cases.

**Generating checksum files:** run `bits checksums --write` in a recipe repository to record every recipe's checksums without building (see [bits checksums](#bits-checksums)), or `bits build --write-checksums <package>` to record those of the packages a build fetched (for a package whose sources a defaults profile's override changed, into that profile's repository). Both add new entries to the existing file, keeping its comments, and never overwrite one that disagrees. Subsequent builds will pick it up without any further changes to the recipe `.sh` file.

**Commit pin enforcement:** the commit pin is verified using the same `--check-checksums` / `--enforce-checksums` modes as source and patch checksums. A mismatch means the tag has been moved to a different commit since the checksum file was generated.

#### Miscellaneous

| Field | Description |
|-------|-------------|
| `valid_defaults` | List of defaults profiles this recipe is compatible with. |
| `incremental_recipe` | Bash snippet for fast incremental (development) rebuilds. |
| `track_env` | Map of variable name to a Bash snippet, run on the host when the build is planned; its output is exported to the build under that name and is part of the package hash (not for a development package). |
| `hook`, `hook_params` | Hooks to run, by stage: `hook: {POST_INSTALL: "a,b"}` runs the scripts `hooks/a` and `hooks/b` of the recipe repositories after the install. A recipe without `hook:` takes the defaults profile's; `hook: disable` turns them off. `hook_params` are exported to the hooks as shell variables, merged over the defaults'. Both are part of the package hash. |
| `force_revision` | Revision label of the installed package (`""` drops the suffix); the defaults' top-level value applies only when neither the recipe nor an override sets one. See [Forcing or dropping the revision suffix](#forcing-or-dropping-the-revision-suffix-force_revision). |
| `no_revision` | `true` drops the revision suffix as `force_revision: ""` does, and the version then names one build: a write store holding another hash of it refuses the build (opt-in, `true` or `false`; not part of the hash). See [A version that names one build](#a-version-that-names-one-build-no_revision). |
| `relocate_paths` | Directories, relative to the install root, searched on macOS for binaries and libraries whose install names and rpaths are relocated (default `bin lib lib64`). Not used on Linux; part of the package hash on macOS only. |
| `variables` | Custom key-value pairs for `%(name)s` substitution in `version`, `tag`, `source`, `sources`, `patches` and the recipe body. Quote values that look like numbers (`"3.10"`): YAML reads `3.10` as 3.1. |
| `from` | Recipe inheritance: names a directory, relative to the recipe repository's root, whose recipe with the same file name is the parent (the parent may itself use `from:`). The child's header keys replace the parent's and its body is placed before the parent's; `merge_policy:` (`remove`, `inherit`, `merge` key lists) adjusts this, and `remove: [recipe]` drops the parent's body. |
| `architecture` | Set to `share` to mark a package as architecture-independent (see [§19](#19-architecture-independent-shared-packages)). |
| `own_hash` | Set to `true` for a package whose output does not depend on the community/build-type defaults — the compiler toolchain — so one build is reused across them. See [Shared toolchains](#shared-toolchains-own_hash) below. |
| `consumer_hash_as` | `{version: "V", tag: "T"}`: packages that depend on this one fold its hash as it was at version `V` and tag `T`, so a new version rebuilds only this package. Only for build-only tools such as bits-recipe-tools. |
| `view` | How the package appears in a release's merged view (see [bits store / bits cvmfs](#bits-store--bits-cvmfs-admin--ci-groups)): `false` keeps it out; a mapping with `exclude:` / `include:` path lists shapes it. `true` also makes `bits enter` / `bits setenv` turn on `--view` automatically when the package is loaded. Hash-excluded (presentation only). |

More on these fields:

- **`variables`**: setting it (or `expand_recipe: true`, here or in the defaults) makes an unknown `%(name)s` in the body an error; otherwise only known variables are replaced there. A recipe that requires `Python` also gets `python_major_version`, `python_minor_version`, `python_patch_version`, `python_major_minor` and `python_major_minor_str`, and is then expanded strictly; `Python` itself gets them too, its body still expanded softly.
- **`consumer_hash_as`**: the values are quoted; `T` is a git tag of the `source:`; not for tarball `sources:`. Reused dependants were built with the old version, which is why it suits only build-only tools. It holds while the recipe body, environment, sources and dependencies are those of `V`; anything else changes the dependants' hashes as usual. Dependants built while the key is set are stored under the pinned hash too, though built with the new version. A development checkout of the package is not pinned, so its edits still rebuild dependants. Remove the key to go back to normal hashing; dependants then rebuild against the current version.

#### Shared toolchains (`own_hash`)

`own_hash: true` gives a package an identity independent of the ambient defaults,
so one build (typically GCC) serves several communities and build types:

- **Hash.** The merged `defaults-release` is left out of its identity hash (it is
  still a dependency, and still in the dependency hash that drives development
  rebuilds), and the build container's fingerprint is folded in
  (`/opt/bits/container-fingerprint.hash` in a bits-containers image; `none` for a
  native build). A `--docker` build whose image has no readable fingerprint stops
  with an error rather than hash a container build under the native identity.
- **Architecture.** It is installed, stored and published under a
  build-type-neutral architecture: the combined architecture without the
  `append_arch` qualifiers a defaults file marks `own_hash_neutral: true` (e.g.
  `-opt`/`-dbg`); compiler qualifiers such as `-gcc15` are kept. Dependants'
  `init.sh` source it from that path, and when it is reused bits links the
  build-arch path to the neutral one so references baked by older builds resolve.
- **Provenance.** Its `.meta.json` records `provenance: own_hash`, with
  `defaults-release` listed in `untracked_requires`.

### Build-time environment variables

For the complete reference of all variables injected by bits into each package build script, see [§20 Environment Variables — Recipe build-time variables](#20-environment-variables). The key variables are `$INSTALLROOT`, `$BUILDDIR`, `$SOURCEDIR`, `$JOBS`, `$PKGNAME`, `$PKGHASH`, `$SOURCE0`/`$SOURCEn`, `$PATCH0`/`$PATCHn`, and `${DEP_ROOT}` for each dependency.

---

## 18. Defaults Profiles

A **defaults profile** is a special recipe file named `defaults-<name>.sh` that lives in the recipe repository alongside ordinary package recipes. It is not a buildable package — its Bash body is never executed. Instead, its YAML header carries **global configuration** that is applied across the entire dependency graph before any package is resolved.


### Selecting a profile

The active profile is selected with `--defaults PROFILE`. If the flag is omitted, bits uses `release`, loading `defaults-release.sh`. Any other selection is layered on top of `release`: `--defaults dev` behaves like `release::dev` (a missing `defaults-release.sh` is skipped).

A chain that qualifies the architecture (a compiler profile's `append_arch`) but names no build type gets `opt` when the repository has `defaults-opt.sh`: `--defaults key4hep::gcc15` builds as `key4hep::gcc15::opt`, so the same binaries always land under one architecture (`…-gcc15-opt`) and match its certified tarballs. The implied `opt` is placed before any trailing overlay and is not held against a recipe's `valid_defaults`.

`defaults-release.sh` occupies a privileged position: every package in the build graph automatically depends on a pseudo-package named `defaults-release`, which is fulfilled by whatever profile(s) are loaded. This is the mechanism that injects the global `env:` block into every package's `init.sh`.


---

### Combining multiple profiles with `::`

Two or more profiles can be combined in a single `--defaults` value using `::` as a separator:

```
bits build --defaults dev::gcc13 MyPackage
```

This loads `defaults-release.sh`, `defaults-dev.sh` and `defaults-gcc13.sh` (in that order) and deep-merges their YAML headers left to right into a single configuration: scalars from the later file win, lists are concatenated, dicts are recursively merged.

> **Note:** `release` is prepended automatically unless it already appears in the chain, so `--defaults myproject` and `--defaults release::myproject` are equivalent. Name `release` explicitly only to place it somewhere other than first.


---

### File syntax

A defaults file is a standard bits recipe file. The YAML header supports a superset of ordinary recipe fields:

```yaml
package: defaults-release          # must match the file name (without .sh)
version: v1                        # required; the last profile's version is in every package's hash

# ── Global environment ────────────────────────────────────────────────────────
env:
  CXXSTD: '20'
  CMAKE_BUILD_TYPE: 'Release'
  MY_GLOBAL_FLAG: '-O3'

# ── Disable packages ──────────────────────────────────────────────────────────
disable:
  - alien
  - monalisa

# ── Per-package overrides ─────────────────────────────────────────────────────
overrides:
  ROOT:
    version: "6-30-06"
    requires:
      - Python
      - XRootD

  # Regular expression matching — this applies to any package starting with "O2"
  O2.*:
    env:
      O2_BUILD_TYPE: Release

# ── Package families (optional) ───────────────────────────────────────────────
package_family:
  default: cms
  lcg:
    - ROOT
    - SCRAMV1
    - demo2
  cms:
    - data-*
    - coral
---
# Any Bash body is ignored (bits warns if it contains more than comments).
```


---

### YAML fields specific to defaults files

| Field | Description |
|-------|-------------|
| `env` | Key-value pairs exported into every package's `init.sh` (via `defaults-release` auto-dependency). Equivalent to setting the same `env:` in every recipe. Through `defaults-release`, a change to it changes the hash of every package except `own_hash` ones. |
| `disable` | List of package names to exclude from the dependency graph. |
| `overrides` | Map keyed by package name or regex, matched against the whole name case-insensitively. Each field in an entry **replaces** that field of the recipe (lists and maps are not merged with the recipe's). Two keys that differ only in case (`ROOT`, `root`), in one profile or in two, do not add up: the last one replaces the other. |
| `valid_defaults` | A recipe field (see [§17](#17-recipe-format-reference)), not a setting of the chain: in a defaults file it is read only when that file is the last profile of the chain, where it acts like a recipe's list. Do not use it in a defaults file. |
| `package_family` | Optional install grouping; see [Package families](#package-families) below. |
| `qualify_arch` | Set to `true` to append **all** non-`release` default names to the install architecture string; see [Qualifying the install architecture](#qualifying-the-install-architecture) below. |
| `append_arch` | String appended **verbatim** to the install architecture string, **only for this defaults file** (include the separator, e.g. `-gcc13`). Unlike `qualify_arch`, which qualifies with every default name in the chain, each file opts in independently and chooses the exact string; see [Selective qualification with append_arch](#selective-qualification-with-append_arch) below. |
| `own_hash_neutral` | Set to `true` next to an `append_arch` (typically a build type such as `opt`/`dbg`) to leave that qualifier out of the architecture of `own_hash` packages, so one toolchain build serves every build type. See [Shared toolchains](#shared-toolchains-own_hash). |
| `docker_registry`, `docker_tag` | (in `defaults-release`, under `system:`; a top-level `docker_registry:` is still read) Registry and tag of the default `--docker` builder image; `$BITS_DOCKER_REGISTRY` / `$BITS_DOCKER_TAG` win, the [site configuration](#site-configuration) comes after. See [§22](#22-docker-support). |
| `checksum_mode` | Base checksum verification policy for every build using this profile. Accepted values: `off` (default), `warn`, `enforce`, `print`. Equivalent to passing the corresponding `--*-checksums` flag on every invocation. CLI flags override this setting; see [Checksum policy in defaults profiles](#checksum-policy-in-defaults-profiles) below. |
| `write_checksums` | Set to `true` to automatically write/update `checksums/<pkg>.checksum` files after every build. Equivalent to passing `--write-checksums` on every invocation. The CLI flag overrides this setting. |
| `variables` | Values for `(?NAME)` matchers and `%(NAME)s` substitution; see [Defaults `variables:` and predefined platform variables](#defaults-variables-and-predefined-platform-variables). |
| `expand_recipe` | `true` expands every recipe body strictly, as a recipe's own `variables:` or `expand_recipe: true` does: an unknown `%(name)s` in it is an error. |
| `auto_patch` | `false` turns off automatic patch application for every package; see [Controlling patch application](#controlling-patch-application). |
| `force_revision`, `revision_policy` | Revision labels for installed packages; see [Forcing or dropping the revision suffix](#forcing-or-dropping-the-revision-suffix-force_revision). |
| `system` | Build-host and publishing settings, e.g. `remote_store`, `fetch_cache` (the name of the community's cache of downloaded sources, see the recipe field `fetch_cache`), `sandbox_network`, `mem_per_job_default`, `build_oversubscribe`, `build_unleash_final`, `source_mode`, `pip_build`, `run_tests` and the CVMFS path templates (see [The CVMFS layout file](#the-cvmfs-layout-file-cvmfsyaml)). |

More on these fields:

- **`overrides`**: a key may carry a `:matcher` suffix to apply only when it holds (e.g. `ROOT:osx`). A list item `name = version` is shorthand for setting `version` and `tag`.


---

### Role in the build pipeline

Defaults are applied in two steps:

**1. Before package resolution**, bits loads each profile in the chain, merges their YAML headers into one configuration, overlays an architecture-specific file if one exists (e.g. `defaults-slc9_x86-64.sh`), then extracts:

- `disable` — packages to exclude from the build graph entirely.
- `env` — environment variables propagated to every package's `init.sh` (injected via the `defaults-release` pseudo-dependency).
- `overrides` — per-package YAML patches applied after the recipe is parsed (see below).
- `package_family` — optional install grouping (see [Package families](#package-families) below).
- `requires` / `build_requires` — repository providers (packages with `provides_repository: true`) to clone and add to `BITS_PATH` for builds using this profile. They are used only to find and clone providers and are **not** added as regular build dependencies (to avoid a dependency cycle — see [Triggering providers from a defaults file](#triggering-providers-from-a-defaults-file) in §13).

**2. As each recipe is parsed**, every `overrides` entry whose key matches the package name (a case-insensitive regex over the whole name) is applied: each field it sets replaces the recipe's value. This means a defaults file can change any recipe field — version, `requires`, `env`, `prefer_system`, etc. — for targeted packages.


---

### Checksum policy in defaults profiles

Groups that require a consistent security policy can embed it directly in the defaults file rather than relying on every developer to remember the right CLI flag:

```yaml
# In defaults-production.sh — enforce checksums on all builds using this profile
checksum_mode: enforce

# Also regenerate checksums automatically after each build
write_checksums: true
```

**Accepted values for `checksum_mode`:**

| Value | Behaviour | CLI equivalent |
|-------|-----------|----------------|
| `off` | No verification (default) | *(none)* |
| `warn` | Verify declared checksums; warn on mismatch; ignore missing | `--check-checksums` |
| `enforce` | Verify declared checksums; abort on mismatch; abort if any declaration is missing | `--enforce-checksums` |
| `print` | Compute and print checksums after the build; no verification | `--print-checksums` |

**Precedence (highest → lowest):**

1. CLI flag (`--print/enforce/check-checksums`) — unconditional override for this run.
2. Per-package recipe field (`enforce_checksums: true`) — opts that package into `enforce` mode regardless of the profile.
3. Defaults profile `checksum_mode:` — site-wide base policy.
4. `off` — no verification if nothing is configured.

**Timing:** `warn` and `enforce` fire during source download (before compilation), acting as a security gate. `print` and `write` operations run as a single consolidated pass **after all packages have finished building**. This means they cover packages whose binary tarball was already cached (and whose sources were not re-downloaded during this run), as long as the source files are still present in `SOURCES/cache/`.


---

### Package families

The `package_family` key enables optional **install-path grouping**. When present, bits inserts an extra directory segment between the architecture and the package name in every path where the package appears:

```
sw/<arch>/<family>/<package>/<version>-<revision>/
```

Without `package_family` the layout is the legacy two-level form and everything is fully backward compatible:

```
sw/<arch>/<package>/<version>-<revision>/
```

#### Configuration

```yaml
package_family:
  default: cms          # fallback family for any package not matched below
  lcg:
    - ROOT
    - SCRAMV1
    - demo2
  cms:
    - data-*            # fnmatch glob — matches data-Geometry, data-L1T, …
    - coral
```

`default` is optional. When omitted, any package that does not match any pattern gets an empty family and falls back to the legacy two-level layout. This means you can roll out families incrementally — only packages explicitly listed get a family segment; packages not listed, and not depending on a listed one, are unchanged.

#### Matching rules

- Patterns are shell-style globs, matched case-sensitively: `*` matches any sequence of characters, `?` a single character.
- Families are tried in definition order; the **first match wins**.
- The `default` key is a fallback, not a pattern list, so it is never tried as a family name during matching.
- A package may only belong to one family.

#### What the family segment affects

Every place that bits constructs a path based on the install location is family-aware:

| Path type | Without family | With family `lcg` |
|-----------|---------------|------------------|
| Install dir | `sw/<arch>/ROOT/v6-30-06-1/` | `sw/<arch>/lcg/ROOT/v6-30-06-1/` |
| `$ROOT_ROOT` in `init.sh` | `…/$BITS_ARCH_PREFIX/ROOT/v6-30-06-1` | `…/$BITS_ARCH_PREFIX/lcg/ROOT/v6-30-06-1` |
| Dep sourcing in `init.sh` | `. …/ROOT/v6-30-06-1/etc/profile.d/init.sh` | `. …/lcg/ROOT/v6-30-06-1/etc/profile.d/init.sh` |
| `SPECS/` script dir | `SPECS/<arch>/ROOT/v6-30-06-1/` | `SPECS/<arch>/lcg/ROOT/v6-30-06-1/` |
| `latest` symlink parent | `sw/<arch>/ROOT/` | `sw/<arch>/lcg/ROOT/` |
| Shell build `$PKGPATH` | `<arch>/ROOT/<version>-<revision>` | `<arch>/lcg/ROOT/<version>-<revision>` |
| `$PKGFAMILY` env var | _(empty)_ | `lcg` |
| `bits q`, `enter`, `load`, `printenv`, `setenv` | `ROOT/v6-30-06-1` from `sw/<arch>/ROOT/…` | the same module name, from `sw/<arch>/lcg/ROOT/…` |

The content-addressed tarball store (`TARS/<arch>/store/<h2>/<hash>/`) and the TARS convenience symlinks are **not** family-aware — they are indexed by hash, not by install path. The family is part of a package's hash, though: assigning or changing it rebuilds the package and everything that depends on it, and tarballs built without it are not reused.

Module names stay `<package>/<version>`. A package's modulefile finds it at `$BASEDIR/<package>/<version>`, the layout on CVMFS (whose packages templates have no family); when bits copies the modulefile of a family package into `sw/MODULES/<arch>/` it adds the family to that path, so the same modulefile works locally. It does so for the literal `$::env(BASEDIR)/<package>/` (or `$env(BASEDIR)/<package>/`) that bits-recipe-tools and `alibuild-generate-module` write; a modulefile that builds the path another way (e.g. `set base $::env(BASEDIR)` first) is not adapted. For the same reason a CVMFS `cvmfs_packages_template` should not contain `{family}` (a releases template may).

#### Dependency paths in `init.sh`

Each dependency's sourcing line uses **that dependency's own family**, not the family of the package being built. If `MyPkg` (family `cms`) depends on `ROOT` (family `lcg`), the generated `init.sh` for `MyPkg` contains:

```bash
[ -n "${ROOT_REVISION}" ] || \
  . "$WORK_DIR/$BITS_ARCH_PREFIX"/lcg/ROOT/v6-30-06-1/etc/profile.d/init.sh
```

and exports:

```bash
export MYPKG_ROOT="$WORK_DIR/$BITS_ARCH_PREFIX"/cms/MyPkg/v1-1
```

This means every package in a mixed-family build is correctly self-describing in its `init.sh` without any additional configuration.

#### Backward compatibility guarantee

`package_family` is entirely opt-in. When the key is absent from all defaults files:

- every package has an empty family, and `$PKGFAMILY` is exported as an empty string;
- `$PKGPATH`, the `init.sh` paths, `SPECS/` and the `latest` symlinks use the original `<arch>/<package>/…` layout.

An existing recipe repository with no `package_family` key will produce bit-for-bit identical install trees, tarballs, and hashes compared to a build that predates the feature.

---

### Qualifying the install architecture

By default all packages built with any set of defaults land under the same architecture directory (e.g. `sw/slc7_x86-64/`). If you maintain two profiles that are **incompatible with each other** — for example `gcc12` and `gcc13` — builds from both profiles share one tree: each gets its own revision (e.g. `-1`, `-2`), but `latest` points at whichever was built last and nothing in the path says which profile a revision belongs to.

Bits provides two complementary mechanisms to add a qualifying suffix to the architecture string (e.g. `slc7_x86-64-gcc13`). The combined string is then used for the install tree, tarballs, and `init.sh` generation.

#### How the combined architecture is used

Whichever mechanism is active, the derived string is used consistently for:

- **Install tree** — `sw/<combined_arch>/<package>/<version>-<revision>/`
- **`BITS_ARCH_PREFIX` default** in every `init.sh` — so the environment resolves to the right prefix at runtime
- **`$EFFECTIVE_ARCHITECTURE`** passed to the build script
- **`TARS/<combined_arch>/`** symlink directories and store paths — ensuring tarballs from different defaults combinations do not collide

The original platform architecture (`slc7_x86-64`) is still passed to the build script as **`$ARCHITECTURE`** (used for platform detection such as the macOS `${ARCHITECTURE:0:3}` check) and to system-package preference matching, so build scripts need no changes.

Packages that declare `architecture: share` (see [§19](#19-architecture-independent-shared-packages)) are **unaffected** by either mechanism: their effective architecture is always `share` regardless of which defaults are active. `own_hash` packages drop the `append_arch` qualifiers marked `own_hash_neutral: true` (see [Shared toolchains](#shared-toolchains-own_hash)).

##### Entering a qualified-architecture build

Without `-a`, the module frontend (`bits enter`/`q`/`load`) picks one of the installed
architectures (see below), so with several qualified trees, give it the platform and the defaults
(`bits enter -a slc7_x86-64 --defaults dev::gcc13 …`, see [bits enter](#bits-enter)),
or the combined string. After a successful qualified build the success banner prints
the exact command, e.g. `bits -a slc7_x86-64-dev-gcc13 enter MyPackage/1.2.3-1` (the
version just built; `MyPackage/latest-<build family>` enters the family's newest), and
suggests `bits use --architecture slc7_x86-64 --defaults dev::gcc13` to record both
for the directory. Without `-a`
the frontend takes the architecture from the install trees under the work dir: the
only one, if there is one (a qualified tree too); of several, the one for this host's
CPU and OS, else the host's own, else one that holds the requested package, else the
most recently built, with a note naming it. An explicit `-a` is always respected.

---

#### Global qualification with `qualify_arch`

Setting `qualify_arch: true` in **any** defaults file instructs bits to append **every non-`release` default name** in the chain to the architecture string. For example:

```
bits build --defaults dev::gcc13 MyPackage
```

with `qualify_arch: true` in `defaults-gcc13.sh` installs everything under:

```
sw/slc7_x86-64-dev-gcc13/
```

instead of the plain `sw/slc7_x86-64/`. The `release` component is never appended (it is the implicit baseline); all other components are joined with `-` in the order they appear on the command line.

```yaml
# defaults-gcc13.sh
package: defaults-gcc13
version: v1
qualify_arch: true            # ← all non-release defaults are appended
env:
  CC: gcc-13
  CXX: g++-13
```

The trade-off is that **every** default in the chain contributes to the suffix. With a long chain like `--defaults release::base::gcc13::cuda`, the install tree becomes `slc7_x86-64-base-gcc13-cuda` — which may include components (like `base`) that do not actually affect binary compatibility.

---

#### Selective qualification with `append_arch`

`append_arch` is a per-file alternative that gives each defaults file independent control over its contribution to the architecture suffix. Only files that declare `append_arch` add anything to the suffix; the rest are transparent.

```yaml
# defaults-gcc13.sh
package: defaults-gcc13
version: v1
append_arch: -gcc13           # ← only this file contributes "-gcc13"
env:
  CC: gcc-13
  CXX: g++-13
```

```yaml
# defaults-release.sh
package: defaults-release
version: v1
                              # ← no append_arch → contributes nothing
```

With `--defaults release::gcc13`, the effective architecture is:

```
sw/slc7_x86-64-gcc13/
```

`release` adds nothing because it has no `append_arch`. If `defaults-cuda.sh` also declares `append_arch: -cuda`, then `--defaults release::gcc13::cuda` produces `slc7_x86-64-gcc13-cuda` — only the two files that opted in contribute, in chain order.

The value of `append_arch` is used **verbatim** and need not match the filename. No separator is added, so include it in the value (`-gcc13`; `_gcc13` or no separator also work). This lets you decouple the defaults filename from the suffix token:

```yaml
# defaults-gcc13-lto.sh
package: defaults-gcc13-lto
version: v1
append_arch: -gcc13-lto       # ← custom suffix, not derived from the filename
```

**Precedence:** when any defaults file in the chain uses `append_arch`, the `append_arch` mechanism takes full control — `qualify_arch` is ignored. This keeps the behaviour predictable when both fields appear in a mixed chain.

---

#### Comparison

| | `qualify_arch` | `append_arch` |
|---|---|---|
| Granularity | Global — one file enables it for the whole chain | Per-file — each file opts in independently |
| Suffix content | Every non-`release` default name | Only the explicit `append_arch` values |
| Suffix token | Default filename | Arbitrary string set by the author |
| Precedence | Fallback (used when no `append_arch` present) | Takes precedence when any file uses it |

---

#### Cleaning up

The `bits clean` command accepts an explicit `-a`/`--architecture` flag. To clean a qualified-arch tree, pass the combined string:

```
bits clean -a slc7_x86-64-gcc13
```


---

### Architecture-specific overlay

If a file named `defaults-<architecture>.sh` exists on the recipe search path (e.g. `defaults-osx_arm64.sh`), bits also loads it (and says so in the log) and merges its header on top of the already-merged profile, skipping the `package` key to avoid a name clash. `<architecture>` is the platform as given with `-a` or detected, not the architecture qualified by the defaults, and an `append_arch` in this file has no effect. This is the mechanism for per-platform tweaks such as disabling packages that do not build on a particular OS.


---

### macOS Homebrew system layer

macOS is a developer platform for bits — it does not build or publish CVMFS
tarballs there, so stable low-level system libraries and build tools are sourced
from **Homebrew** rather than built. A recipe opts in via its YAML header:

```yaml
homebrew_formula: readline          # one formula, or a list
homebrew_taps:                      # optional, rarely needed
  - some/tap
```

`bits brew` scans the recipes and writes a Brewfile (default
`<work-dir>/<arch>/Brewfile`, a local per-arch build artifact) listing every
declared formula that applies to the target architecture, plus `gnu-tar` (GNU tar
for reproducible package tarballs). `bits build` on macOS records the same file
from a recipe scan. On the **first** macOS build, when that file did not exist yet
and `--brew` is not given, bits writes it and stops (exit 2) with the
`brew bundle` command to run; the next build proceeds. Two ways to install them:

- **Build node (all up front):** `brew bundle --file sw/<arch>/Brewfile`.
- **Individual user (on demand):** `bits build --brew …`. With `--brew`, a
  recipe's `prefer_system_check` (which runs unsandboxed during dependency
  resolution and sees `BITS_BREW=1`) runs `brew install <formula>` only for a
  formula a package actually being built needs and that is missing. With `--brew`
  and an existing Brewfile, bits first runs `brew bundle` on it in one shot.

The build phase does not install either (with `--sandbox auto` it runs under
`sandbox-exec`, without network): `HomebrewRecipe` never installs — it only exposes an installed formula as a bits package by
symlinking its prefix into `$INSTALLROOT` (so `<PKG>_ROOT`, `PKG_CONFIG_PATH`
etc. resolve to the Homebrew tree). `bits doctor` runs `brew bundle check`
against `<work-dir>/<arch>/Brewfile`, else a `macos/Brewfile` or `Brewfile` next to the
recipes, on macOS and reports missing formulae.

The Brewfile is a **derived** artifact (the recipes are the source of truth):
regenerate it whenever a recipe's `homebrew_formula` changes, and use
`bits brew --check` to detect a stale file before building. With defaults that qualify the architecture, the build writes
`<work-dir>/<qualified-arch>/Brewfile`: give `bits brew` that architecture with `-a`,
or the file with `-o`; it has no `--defaults`.


---

### Merge semantics

When the `::` list contains more than one name (e.g. `--defaults release::alice`), bits merges their YAML headers left to right (a deep merge):

- Scalar values: later profile wins.
- Lists: concatenated.
- Dicts: recursively merged.

This lets a project-level profile (`alice`) layer on top of a base profile (`release`) without duplicating common settings. Bits also checks each component of the `::` list (except `release` and profiles marked `valid_defaults_exempt: true`) against the `valid_defaults` lists of the packages being built, and aborts with an error if one is not accepted. When a package being built has a `valid_defaults` list, the chain must also name at least one profile that is not exempt: with `release` alone bits aborts, and listing `release` in `valid_defaults` has no effect.

---

### Forcing or Dropping the Revision Suffix (`force_revision`)

By default every installed package path and tarball filename includes a **revision counter** assigned by bits, e.g. `slc9_amd64/gcc/15.2.1-1`. The trailing `-1` is the revision. For some packages — notably CMS software releases where the version string `CMSSW_13_0_0` is the authoritative label used by downstream infrastructure — this suffix is undesirable. The `force_revision` field lets you pin the revision to a specific value or drop it entirely, **without touching the recipe file**.

`force_revision` is normally set in a `defaults-*.sh` file, so different groups can reuse the same recipes while opting in or out independently; a recipe may also set it directly.

#### Per-package override

```yaml
overrides:
  "cmssw_.*":
    force_revision: ""          # drop the revision suffix entirely
  "special-tool":
    force_revision: "rc1"       # pin to a literal string
```

When the regex matches a package name (case-insensitive), the package's revision is set to that value instead of a counter.

A fixed label names one package: once the store records `<version>-<label>`, a changed
package (another hash) needs a new label or version. With a write store, bits stops before
building it (from the read store's record) and at upload (from the write store's), rather
than publish two packages under one label.

#### A version that names one build (`no_revision`)

`force_revision: ""` lets two builds of a version share its install path: the later one
replaces the earlier, and bits only warns. With `no_revision: true` as well, in the recipe
or in an override, the path is the same, but the version names one build, as a fixed label
does:

```yaml
force_revision: ""              # kept: a bits without no_revision drops the suffix too
no_revision: true
```

- `no_revision: true` alone drops the suffix as well, but a bits from before it knows
  nothing of the key and would install `<version>-1`; keep `force_revision: ""` while
  older bits build the recipe. A non-empty `force_revision` in the recipe or an override
  contradicts it and stops the build; the defaults' top-level `force_revision` does not
  apply to it. Neither key is part of the package hash: adding it rebuilds nothing.
- With a write store, `bits build` stops before building a package whose version the store
  already records under another hash, and at upload when another build took it first, or
  when the store cannot record or read the version's record: then nothing is uploaded. A
  changed package needs a new version.
- The record is the marker `MANIFESTS/rev-index/<arch>/<pkg>/<version>`, written once: a
  conditional write on S3 (where the store does not support it, two builds uploading at
  the same moment can both succeed), create-only on bits-store. s3cmd, rsync and http
  stores keep no markers, and `bits publish` records none: they enforce nothing.
- Nothing is backfilled: the first upload after the switch claims the version, and a
  version the store already holds under several hashes then takes only that one.
- A version ending in `-<number>` shares its marker with that number as a revision of the
  shorter version (`v6-36-10` and `v6-36` revision 10), as their tarballs and install
  paths already do.

#### Global fallback

Add a top-level `force_revision:` field to apply to every package not matched by an override:

```yaml
# drops the revision suffix from every package in this defaults profile
force_revision: ""
```

A global value of `~` (YAML null) means "not set" and has no effect.

#### Hash revision policy

Set this top-level field in `defaults-*.sh` to label each package with its own
full build hash:

```yaml
revision_policy: "hash"
```

Once a package's build hash is known, bits uses it as the revision when no
`force_revision` is set.
Explicit recipe values, per-package overrides, and the global `force_revision`
fallback retain precedence, including `force_revision: ""`.
An untracked dependency without an explicit `force_revision` gets the hash as its
label too, so each change gives it a new path (bits warns; see
`untracked_requires`). Development
packages keep counter (`localN`) revisions: they are built from a local checkout
under their local hash.
The hash includes tracked dependencies; this is the package build hash, not its
source commit hash. Install paths and tarball names use `<version>-<hash>` with
no `local` prefix, through the existing forced-revision mechanism. With a
read-only store, or none, bits checks for the remote hash first and reuses it
when available; if it must build the package locally, it uses the local hash as
the label and store path, and its dependents then hash in that local hash. With a
writable store (`--write-store`, `::rw`, also from the defaults'
`system: remote_store`) it keeps the remote hash. Uploads keep using the same
content-addressed store paths. `bits status` and the build plan (`bits build
--dry-run`) make the same choice; without `--check-store`, or for a store that cannot be listed, `bits
status` cannot see what the store holds and assumes a local build.
Omitting `revision_policy` retains the existing revision-counter behavior.

#### How the install path changes

| `force_revision` | Example install path |
|---|---|
| *(not set, default)* | `slc9_amd64/CMSSW_13_0_0/CMSSW_13_0_0-1` |
| `"1"` (pinned to 1) | `slc9_amd64/CMSSW_13_0_0/CMSSW_13_0_0-1` |
| `"rc1"` (literal) | `slc9_amd64/CMSSW_13_0_0/CMSSW_13_0_0-rc1` |
| `""` (empty, drop) | `slc9_amd64/CMSSW_13_0_0/CMSSW_13_0_0` |

The content-addressed store path (`TARS/<arch>/store/<h2>/<hash>/`) is unaffected — binary integrity is always preserved via the hash.

#### Risks and caveats

**Symlink overwrite risk (empty revision only).** When `force_revision: ""` is used, two different builds of the same version share the same install path. The convenience symlinks (`latest`, `latest-*`) will be silently overwritten by the later build. bits emits a `WARNING` when it detects `force_revision: ""` on a package; with [`no_revision: true`](#a-version-that-names-one-build-no_revision) the store refuses the second build instead.

**No `local` prefix protection.** Normally bits prefixes revision numbers with `local` (e.g. `local1`) when there is no writable remote store. When `force_revision` is set, this prefix logic is bypassed and the revision is used exactly as given — revision collision is possible if a literal integer is used in a mixed local/remote workflow.

**Shared across defaults profiles.** If you share a workspace between two groups using different defaults files — one with `force_revision: ""` and one without — the paths they install to will differ. Keep workspaces separate or agree on a common value.

---

### Site configuration

To use bits outside CERN, with your own binary stores and bits-console instead of CERN's, change its site configuration. The defaults and assumptions an installation may change (stores, container images, the console, the providers repository, the SBOM namespace and a few paths) are in YAML files named `NN-<name>.yaml`; CERN's values are in its `10-CERN.yaml`. One directory is read, the first of these that applies:

1. `$BITS_SITE_DIR`, when set;
2. `~/.bits/site.d/` (a person);
3. `/etc/bits/site.d/` (a host, a runner);
4. bits' own, `src/bits/etc/site.d/` in its package (a pip install too): `00-bits.yaml` (site-neutral) and `10-CERN.yaml` (CERN).

`$BITS_SITE_DIR`, when set, must be a directory; otherwise the first of the others that exists is read. With `BITS_SITE_ISOLATED` set to `1` (or `true`, `yes`, `on`), 2 and 3 are skipped (tests, reproducible runs); `$BITS_SITE_DIR` still wins. Its files are not merged with those of another directory. So a directory of your own must be complete: start from a copy of the `site.d/` shipped with bits, drop `10-CERN.yaml` and add your file. The files of the directory are merged in name order, the last winning: mappings key by key, other values replaced whole, `null` removing a value. Suggested ranges: `00`–`09` bits, `10`–`49` organisation, `50`–`89` host or runner, `90`–`99` personal. The command line, the environment and the community's `system:` defaults come before all of them. `bits doctor` lists the files in effect and where the main values come from; a file that does not parse stops bits.

| Key | Use |
|-----|-----|
| `store.read` | Read store of `bits build`/`doctor`/`status` without `--remote-store` (after `$BITS_REMOTE_STORE`, `$REMOTE_STORE` and `system: remote_store`); not for a build with `--prefer-system`, and not when a write store is given or under the aliBuild wrapper (`store.read_by_arch` still applies then). |
| `store.read_by_arch` | Architecture → read store, before `store.read` (the architecture itself, or followed by `-` qualifiers such as `-gcc13`). |
| `store.operations` | Store of `certify`, `sign`, `compliance`, `publish` and `bits store` (`ls`, `stats`, `gc`, …) (after `--remote-store`, `$BITS_S3_STORE`). |
| `store.s3_endpoint` | Endpoint of `b3://` stores (after `--s3-endpoint` and the environment); unset: boto3's default. |
| `store.sources` | bits-store's `sources` binding, asked first for source archives (after `$BITS_SOURCE_STORE`; set empty, none); see [The site's sources store](#the-sites-sources-store-bits-store). |
| `store.sources_restricted` | bits-store's restricted `sources` binding: archives that may not be passed on, read with a store token only (after `$BITS_SOURCE_STORE_RESTRICTED`; set empty, none); same section. |
| `store.pypi` | bits-store's public `pypi` binding, the pip index of builds (after `$BITS_PYPI_INDEX`); see [The site's pip index](#the-sites-pip-index-bits-store). |
| `store.crates` | bits-store's `crates` binding, cargo's registry in build containers (after `$BITS_CRATES_REGISTRY`; set empty, none); see [The site's crates registry](#the-sites-crates-registry-bits-store). |
| `store.git` | bits-store's `git` binding, the mirror of git sources (after `$BITS_GIT_MIRROR`; set empty, none); see [The site's git mirror](#the-sites-git-mirror-bits-store). |
| `containers.registry`, `containers.tag`, `containers.legacy_image` | The default `--docker` image; see [§22](#22-docker-support). |
| `providers.url` | The always-on providers repository (after `$BITS_PROVIDERS`). |
| `sbom.namespace` | SPDX document namespace base. |
| `console.backend_url` | The console backend: what `bits trace` asks (after `--backend`, `$BITS_BACKEND_URL`), and the console `bits certify` asks for approvals (after `--console`, `$BITS_CONSOLE_URL`, `system: console_url`) and `bits compliance --enforce` for decertifications (after `--console`, `$BITS_CONSOLE_URL`). |
| `console.time_zone` | The bits instance's time zone, for every community it serves: the time of its nightly schedules, and the times the console and the app show (`UTC`; at CERN `Europe/Zurich`). |
| `console.docs` | The console's own docs that the help chat answers from beside the bits repositories, unless `BITS_CHAT_DOCS` lists the sources: GitLab projects (`https://host/group/project`, all their markdown files) or raw `https://…/file.md` addresses (none; at CERN bits-console). On the site's own GitLab they are read with the console's read token, a private project too. |
| `paths.work_dir`, `paths.gitlab_token_file`, `paths.s3_keys_file` | Defaults after `$BITS_WORK_DIR`, the token and S3 key file variables. |

Outside CERN, give bits a directory of your own, e.g. `/etc/bits/site.d/` with a copy of `00-bits.yaml` and a `10-mylab.yaml` with your stores and console. The order in which a value is looked for, from the command line down to these files, is in [USERGUIDE — Where defaults come from](USERGUIDE.md#where-defaults-come-from).

```yaml
# /etc/bits/site.d/50-runner.yaml, beside copies of the files this runner keeps:
# it reads and writes its own bucket
store:
  read: b3://my-bucket
  operations: b3://my-bucket
  s3_endpoint: https://minio.example.org
```

---

## 19. Architecture-Independent (Shared) Packages

Some packages — calibration databases, reference data files, pure-Python libraries, architecture-neutral scripts — produce identical output regardless of the build platform. Rebuilding them on every architecture wastes time and storage. The `architecture: share` recipe field tells bits to install such packages into a single, platform-neutral directory tree that all architectures can read.

> The value is `share`. A recipe that says `architecture: shared`, the earlier
> spelling, is no longer recognised and is built per architecture without a warning.

### Declaring a package as shared

Add the field to the YAML header of the recipe:

```yaml
package: my-calibration-db
version: "2024-01"
---
# Bash body that downloads or generates the data
curl -O https://example.com/calib-2024-01.tar.gz
tar -xzf calib-2024-01.tar.gz -C "$INSTALLROOT"
```

becomes

```yaml
package: my-calibration-db
version: "2024-01"
architecture: share
---
curl -O https://example.com/calib-2024-01.tar.gz
tar -xzf calib-2024-01.tar.gz -C "$INSTALLROOT"
```

No other change to the recipe or to the packages that depend on it is required.

### Install-tree layout

| Package type | Install path |
|---|---|
| Normal | `<work_dir>/<arch>/<pkg>/<version>-<revision>` |
| Shared, no family | `<work_dir>/share/<pkg>/<version>-<revision>` |
| Shared, with family | `<work_dir>/share/<family>/<pkg>/<version>-<revision>` |

The `share/` segment replaces the architecture string throughout: in the install tree, in tarball names (`<pkg>-<version>-<revision>.share.tar.gz`), and in the remote binary store (`TARS/share/store/…`).

### `$EFFECTIVE_ARCHITECTURE`

Every build script receives two architecture variables:

- `$ARCHITECTURE` — the platform given with `--architecture`, or without it the name bits detects (e.g. `x86_64-el9`; `slc9_x86-64` under the `aliBuild` wrapper); always present, unchanged.
- `$EFFECTIVE_ARCHITECTURE` — `share` for shared packages; otherwise the architecture of the install tree, `$ARCHITECTURE` with the defaults' qualifiers (see [§18](#how-the-combined-architecture-is-used)).

Use `$EFFECTIVE_ARCHITECTURE` wherever a path should end up in the shared tree. The existing `$ARCHITECTURE` variable is still available for platform-specific logic such as selecting compiler flags.

```bash
# $INSTALLROOT already points into the share/ tree for a shared package
install -m 644 mydata.db "$INSTALLROOT/"
echo "Installing into the $EFFECTIVE_ARCHITECTURE tree (built on $ARCHITECTURE)"
```

### Environment initialisation (`init.sh`)

When a package depends on a shared package, bits generates the corresponding `init.sh` source line with a **literal** path prefix instead of the runtime variable `$BITS_ARCH_PREFIX`. The `share/` tree has the same name on every platform, so the literal path is correct for every consumer architecture, including in CVMFS deployments.

```bash
# Dependency on an arch-specific package — uses runtime variable:
[ -n "${MYLIB_REVISION}" ] || \
  . "$WORK_DIR/$BITS_ARCH_PREFIX"/mylib/1.0-1/etc/profile.d/init.sh

# Dependency on a shared package — uses literal path:
[ -n "${MY_CALIBRATION_DB_REVISION}" ] || \
  . "$WORK_DIR/share"/my-calibration-db/2024-01-1/etc/profile.d/init.sh
```

### Hashing and reproducibility

The build hash of a shared package is computed from the same inputs as any other package (recipe text, dependency hashes). Because `architecture` is not hashed directly (it enters only through the dependency tree), a shared package whose dependencies are all shared (apart from `defaults-release`) has the **same hash on every platform**, as long as the defaults give the same `env:` there (no `env:` in a `defaults-<architecture>.sh`, the same `--defaults` chain). On macOS, relocation paths are also left out of a shared package's hash. This means:

- A shared package built on `slc7_x86-64` can be fetched and reused on `osx_x86-64` or `ubuntu2204_x86-64` without rebuilding.
- Once uploaded to the remote store, it is a single artifact shared by all build platforms.

### Warning: arch-specific dependencies

If a package marked `architecture: share` depends on a package that is *not* shared (other than `defaults-release`), bits emits a warning at build time:

```
WARNING: Package my-calibration-db declares 'architecture: share' but depends on
arch-specific package(s): mylib. Its hash may differ across platforms.
```

This is not an error — bits will still build the package — but the hash will vary across platforms (because the arch-specific dependency has a different hash on each platform), negating the cross-platform reuse benefit. In most cases the fix is either to remove the arch-specific dependency or to mark that dependency as shared too.

### Relocation

Shared packages go through the normal relocation step, but their relocation paths never enter the hash, so one tarball serves every platform. Keep them to data, scripts and pure-Python code: a package with compiled binaries that need per-platform path rewriting should not be marked `architecture: share`. When published to CVMFS, shared packages go to the layout's `cvmfs_shared_path_template` (default `{prefix}/noarch/{pkg}/{tag}`) instead of the per-architecture packages tree.

### Backward compatibility

The feature is entirely opt-in. A recipe without `architecture: share` behaves exactly as before — its effective architecture is the `--architecture` platform and its install paths are unchanged.

---

## 20. Environment Variables

### Recipe build-time variables

bits sets these variables in each package's build script before the recipe body runs. Treat them as read-only.

#### Core build paths

| Variable | Purpose |
|----------|---------|
| `$INSTALLROOT` | Install all files here: the package's prefix in the staging area `INSTALLROOT/<pkghash>/`, copied into the work directory after the build (a development package installs into its final prefix directly). Created by bits before the recipe runs. |
| `$BUILDDIR` | Temporary build directory inside `$BUILDROOT`. Created automatically. |
| `$SOURCEDIR` | Checked-out source directory (git), or the directory where `sources:` archives are downloaded and unpacked. |
| `$BUILDROOT` | Parent of `$BUILDDIR`; corresponds to `BUILD/<pkghash>/` in the work directory, or in `$BITS_BUILD_WORK_DIR` when that is set. |
| `$PKGPATH` | Relative path from the work directory to the install root: `<arch>[/<family>]/<pkg>/<version>-<revision>`. |
| `$WORK_DIR` | Absolute path of the work directory (`sw/` by default). |
| `$PKGDIR` | Directory containing the package's recipe file (its `patches/` live here). |
| `$BITS_CONFIG_DIR` | Absolute path of the recipe directory (`-c`/`--config-dir`). |
| `$BITS_FETCH_CACHE` | With `fetch_cache: true` in the recipe and a cache named by the defaults (`system: fetch_cache: <name>`): `FETCH_CACHE/<arch>/<pkg>/<version>/` in the work directory, restored from the store before the build; empty otherwise. |

#### Package identity

| Variable | Purpose |
|----------|---------|
| `$PKGNAME` | Package name as declared in the recipe. |
| `$PKGVERSION` | Package version string. |
| `$PKGREVISION` | Build revision: `1`, `2`, … (or `local1`, `local2`, … when there is no write store); empty when `force_revision` is `""`. |
| `$PKGHASH` | Unique content-addressable build hash (hex string). |
| `$PKGFAMILY` | Install family (empty string if no family is assigned). |
| `$BUILD_FAMILY` | Full `build_family` string, which may include the defaults combination used. |
| `$ARCHITECTURE` | The platform given with `--architecture`, or without it the name bits detects (e.g. `x86_64-el9`; `slc9_x86-64` under the `aliBuild` wrapper). |
| `$EFFECTIVE_ARCHITECTURE` | `share` for shared packages; the build-type-neutral arch for `own_hash` packages; otherwise `$ARCHITECTURE` with the defaults' qualifiers (e.g. `x86_64-el9-gcc14-opt`). |
| `$JOBS` | Parallel compilation jobs. Pass to `make -j$JOBS`, `cmake --build --parallel $JOBS`, etc. Already divided across `--parallel` and reduced by `mem_per_job` when memory is tight (see [Memory-aware parallelism](#memory-aware-parallelism)). |
| `$COMMIT_HASH` | Commit checked out for the `source:` field, shortened to 10 characters (the ref as written if it could not be resolved to a commit). |
| `$BITS_SCRIPT_DIR` | Absolute path to the bits installation directory. |
| `$INCREMENTAL_BUILD_HASH` | Non-zero when an incremental recipe is in use (development mode). |
| `$DEVEL_PREFIX` | Non-empty for development packages (directory name of the devel source tree). |
| `$SOURCE_DATE_EPOCH` | The build's start time (seconds since the epoch), unless set already. Tools that follow [reproducible-builds.org](https://reproducible-builds.org/specs/source-date-epoch/) use it; Python's byte-compiling (pip, `compileall`, its own install) then writes hash-based `.pyc` files, which stay valid in a package unpacked from its tarball (zero file times). |
| `$BITS_RUN_TESTS` | `1` when this build runs the package's tests (`bits build --run-tests`, or `--test-packages` naming it), else empty; bits-recipe-tools' `TestRecipe` then writes them to `$WORK_DIR/TESTS/$PKGNAME`. |
| `$BITS_TEST_RUN_ID` | With `$BITS_RUN_TESTS`: the run's id, written to `result.json`, so that bits takes only this run's results. |
| `$BITS_TEST_ONLY` | `1` when `bits build --retest` runs the recipe again for its tests only: the build script ends after the recipe, and nothing of it is packed or installed (a development package is refused). |

#### Source archives (`sources:` field)

When the recipe uses the `sources:` field, bits downloads each archive to `$SOURCEDIR` before the recipe runs:

| Variable | Purpose |
|----------|---------|
| `$SOURCE0` | Filename (basename) of the first archive. |
| `$SOURCE1` | Filename of the second archive (if present). |
| `$SOURCEn` | Filename of the *n*-th archive (zero-indexed). |
| `$SOURCE_COUNT` | Total number of source archives (`0` if no `sources:` field). |

```bash
# The archives are already unpacked in $SOURCEDIR; $SOURCE0 is the first one's name
echo "building from $SOURCE0 ($SOURCE_COUNT source files)"
cmake -S "$SOURCEDIR" -B "$BUILDDIR"
```

#### Patch files (`patches:` field)

| Variable | Purpose |
|----------|---------|
| `$PATCH0` | Filename (basename) of the first patch file. |
| `$PATCHn` | Filename of the *n*-th patch file (zero-indexed). |
| `$PATCH_COUNT` | Total number of patch files (`0` if no `patches:` field). |

```bash
# bits applies patches itself unless auto_patch is false (or --no-auto-patch);
# only then does the recipe apply them, with the built-in helper:
bits_apply_patches        # patch -p1 in declaration order; bits_apply_patches 0 for -p0
```

#### Dependency variables

| Variable | Purpose |
|----------|---------|
| `$REQUIRES` | Space-separated runtime, build-time and `untracked_requires:` dependencies. |
| `$BUILD_REQUIRES` | Space-separated build-time-only dependencies. |
| `$RUNTIME_REQUIRES` | Space-separated runtime dependencies: the recipe's `requires:` (not `build_requires:` or `untracked_requires:`). |
| `$FULL_REQUIRES` | Full transitive closure of `requires`. |
| `$FULL_BUILD_REQUIRES` | Full transitive closure of `build_requires`. |
| `$FULL_RUNTIME_REQUIRES` | Full transitive closure of `runtime_requires`. |

For each built dependency `DEP`, bits also sets `${DEP_ROOT}` to its absolute install path (e.g. `$ZLIB_ROOT/include/zlib.h`).

| Variable | Purpose |
|----------|---------|
| `$BITS_PROVIDERS` | URL of the active repository-provider set, inherited from the environment (see below); host builds only, not passed into a `--docker` build. |

### Build and configuration variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `BITS_BRANDING` | _(empty)_ | `aliBuild` (set by the `aliBuild` wrapper) selects aliBuild's behaviour: the program name, no default `BITS_PROVIDERS`, no site `store.read` default read store, and `init` without a package checks out the recipes. |
| `BITS_COMMUNITY` | _(empty)_ | Community whose registry entry (`<community>.bits.sh`) the bootstrap clones when `-c` names a missing recipe directory. Empty by default; the `aliBuild` wrapper sets `ALICE`. (`bits init --community` does not persist it; set the variable, or give `bits --community NAME` before the sub-command.) |
| `BITS_PKG_PREFIX` | _(empty)_ | Display prefix for `bits q`. Empty prints native `PKG/VERSION`; when set (e.g. `VO_ALICE` via `aliBuild`) output becomes `PREFIX@PKG::VERSION`. |
| `BITS_REPO_DIR` | `.` (`alidist` under the `aliBuild` wrapper) | Recipe directory (`-c`/`--config-dir` default): normally the community repository you run bits in. |
| `BITS_WORK_DIR` | `sw` | Output and work directory. The `bits` launcher sets `sw` when it is unset, so the site's `paths.work_dir` is not reached through `bits`. The `aliBuild` wrapper sets it from `ALIBUILD_WORK_DIR`, else `ALICE_WORK_DIR`, when it is unset. |
| `BITS_PATH` | _(empty)_ | Comma-separated list of additional recipe search directories. Absolute paths are used directly; a relative name resolves to `<recipe dir>/<name>.bits`. `--search-path` seeds it; an explicit `BITS_PATH` wins. |
| `BITS_CHDIR` | _(unset)_ | Directory to change to before building (same as `-C`). |
| `BITS_TAR_COMPRESSOR` | `gzip -n` | Compressor for package tarballs. Must be deterministic (e.g. `pigz -n -p4` on a farm with a uniform pigz, never plain `pigz`). |
| `BITS_DOCKER_REGISTRY` | site `containers.registry` | Registry of the default `--docker` builder image (wins over `system: docker_registry` in `defaults-release`). |
| `BITS_DOCKER_TAG` | site `containers.tag` (`latest`) | Tag of the default builder image. |
| `BITS_LEGACY_REGISTRY` | _(unset)_ | `1` selects the site's `containers.legacy_image` (the `aliBuild` wrapper sets it). |
| `BITS_LEGACY_ARCH` | _(unset)_ | `1` makes bits detect ALICE's architecture names (`slc9_x86-64`, `ubuntu2404_x86-64`) instead of the platform names (`x86_64-el9`, `x86_64-ubuntu2404`); the `aliBuild` wrapper sets it. |
| `BITS_SITE_DIR` | _(unset)_ | The directory of [site configuration](#site-configuration) files to read instead of `~/.bits/site.d`, `/etc/bits/site.d` and bits' own, so it must be complete. Not a directory: bits stops. |
| `BITS_LEGACY_INITDOTSH` | _(unset)_ | `1` selects the legacy build-time `init.sh` (same as `--legacy-initdotsh`); the `aliBuild` wrapper sets it. |
| `BITS_PROVIDERS` | `https://github.com/bitsorg/bits-providers` (empty under the `aliBuild` wrapper) | URL of the repository-provider set; an `@<tag>` suffix pins a snapshot. Environment only (no build flag). |
| `BITS_CVMFS_PREFIX` | _(unset)_ | A community's CVMFS prefix (e.g. `/cvmfs/bits.cern.ch/key4hep`): `bits q`, `enter`, `load`, `printenv`, `unload` and `setenv` also use its modules for the architecture, after the local ones (see [bits query](#bits-query--list--avail)). The bits entry point on CVMFS sets it for a community. Unset, a recipe repository's `cvmfs.yaml` gives the trees; empty turns them off. |
| `BITS_CATALOG_LISTING` | _(unset)_ | `1`: list trees on CVMFS (module and install trees) from their serving catalog before walking the directory (see [bits query](#bits-query--list--avail)). |
| `BITS_REUSE_FROM` | _(unset)_ | Default of `--reuse-from` for `bits build` (e.g. `cvmfs`); the bits entry point on CVMFS sets it for a community. Any `--reuse-from` wins, and an empty one turns reuse off. |
| `REMOTE_STORE`, `WRITE_STORE` | _(unset)_ | Read and write store URLs when no flag is given; `BITS_REMOTE_STORE`/`BITS_WRITE_STORE` override them (see [§21](#21-remote-binary-store-backends)). |
| `BITS_S3_STORE` | the site's `store.operations` | Default store for `bits publish`, `certify`, `sign`, `bits store` and `compliance`. |
| `BITS_AWS_KEYS_FILE` | `~/.bits/s3keys` | Private file with S3 credentials, used when they are not in the environment. |
| `BITS_STRICT_STORE_INTEGRITY` | _(unset)_ | `1` makes a recalled tarball with no integrity-ledger entry fatal (with `--store-integrity`). |
| `BITS_BUILD_WORK_DIR` | the work directory | Where `BUILD/<hash>/` is made (e.g. another disk); ignored with `--docker` and for development packages. |
| `BITS_FETCH_TTL` | `28800` | Seconds within which a source mirror holding the tags a build needs is not fetched again; `0` always fetches. |
| `BITS_TRUST_MANIFEST` | _(unset)_ | Default of `--trust-manifest` for `bits cvmfs publish` and `bits cvmfs release`. |
| `BITS_TRUST_KEYS` | _(unset)_ | More directories of trusted public keys (`:`-separated), after bits' own `src/bits/etc/keys` and before `~/.config/bits/keys`. |
| `BITS_STORE_TOKEN_FILE` | `~/.bits/token` | File holding the bits-store token. |
| `BITS_SITE_ISOLATED` | _(unset)_ | `1` skips `~/.bits/site.d` and `/etc/bits/site.d`: only bits' own site configuration is read (unless `BITS_SITE_DIR` is set). |
| `BITS_SANDBOX` | _(unset)_ | `1` runs a macOS build without `--docker` in `sandbox-exec`, `0` turns that off whatever the defaults say (see [Recipe Sandbox](#221-recipe-sandbox)). |
| `BITS_DOCKER_MEMORY` | host memory minus max(4 GiB, 10 %) | Memory cap of a `--docker` build on Linux (docker syntax, e.g. `48g`); `off` removes it. |
| `BITS_JOB_ID` | _(unset)_ | The CI job's id: `bits build --run-tests` records it as `job` in `TESTS/summary.json` and, at its start, removes an earlier summary only when it is this job's or has none. With `--docker` it (else `CI_JOB_ID`) labels the build's container. |

More on these variables:

- **`BITS_REUSE_FROM`**: a `--reuse-from` from the command line or a `bits use` profile wins. When the recipes declare no CVMFS layout, or the modules tree it names does not exist, the default is skipped with a warning instead of stopping the build; an explicit `--reuse-policy` wins over its `::relaxed`/`::strict` suffix.

### Environment module variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `MODULES_SHELL` | _(auto-detected)_ | Shell type passed to `modulecmd` and used when spawning a new sub-shell via `bits enter`. Auto-detected from the parent process. Accepted values: `bash`, `zsh`, `ksh`, `csh`, `tcsh`, `sh`. |
| `MODULEPATH` | _(set by bits)_ | Colon-separated list of directories searched by `modulecmd` for modulefiles. Bits prepends `<WORK_DIR>/MODULES/<ARCH>` (plus any reused-release module trees) and keeps existing entries. |
| `BITSLVL` | `0` | Nesting counter, incremented by the environment commands (`q`, `enter`, `load`, `setenv`, `printenv`, `unload`, `list`, `avail`, `modulecmd`, `shell-helper`); `bits build` and the other commands leave it alone. `bits enter` refuses to run inside an environment it already opened (`BITSLVL` already set to 1 or more). |
| `BITS_ENV` | _(optional)_ | Absolute path to the `bits` executable, used by `shell-helper` to locate bits without relying on `$PATH`. If unset, `shell-helper` resolves `bits` via `type -p bits`. |
| `BITSBUILD_CHDIR` | _(unset)_ | If set, `<value>/sw` is added to the list of default work directories tried when `--work-dir` is not specified. |

### `modulecmd` discovery

The `bits` script locates `modulecmd` by trying these paths in order:

1. `runtime/bin/modulecmd` beside the `bits` script — an install that brings its own runtime (the CVMFS one).
2. `modulecmd` on `$PATH` — Environment Modules v3.
3. `$(dirname $(which envml))/../libexec/modulecmd-compat` — Environment Modules v4+.
4. `$(brew --prefix modules)/libexec/modulecmd-compat` — Homebrew on macOS.

If none is executable, the module commands print an install hint and exit with an error; `bits q` does not run `modulecmd` and works without it. `bits doctor` looks for it the same way.

---

## 21. Remote Binary Store Backends

A **remote binary store** is an external storage location where bits uploads completed build tarballs and from which future builds can download them, skipping recompilation entirely. The mechanism is content-addressable: every tarball is keyed on a hash that captures the recipe, source commit, dependency hashes, and build environment. If the hash already exists in the store, bits fetches the tarball instead of building.

### CLI options

| Option | Description |
|--------|-------------|
| `--remote-store URL` | Fetch pre-built tarballs from this store before deciding whether to build. |
| `--write-store URL` | Upload each newly-built tarball to this store after a successful build. May be the same URL as `--remote-store`. |
| `--remote-store URL::rw` | Shorthand: sets both `--remote-store` and `--write-store` to `URL` in a single flag. Cannot be combined with `--write-store`. |
| `--no-remote-store` | Disable the remote store even on architectures where one is enabled by default (a `--write-store` is still read from). |
| `--insecure` | Skip TLS certificate verification for `https://` stores. |
| `--trust-manifest SRC`, `--no-require-signed-reuse` | Signed reuse is on by default: a remote tarball is reused only if a verified signed manifest lists it. `--trust-manifest` (or `trust_manifest:` in the defaults `system:` block) names the manifest; otherwise it is derived from an `http(s)`/`s3`/`b3` store, for `s3://`/`b3://` read anonymously from `<S3 endpoint>/swift/v1/<bucket>/MANIFESTS/` (Ceph's swift API, as at CERN), so another S3 service or a private bucket needs `--trust-manifest`. `--no-require-signed-reuse` disables the check (insecure, warns). See [Signing and verifying the archive tier](#signing-and-verifying-the-archive-tier). |

A `--write-store` given on its own is also used as the read store; the site configuration's `store.read` is then not used. Two stores stay the read store instead: a `remote_store:` in the defaults `system:` block, and the architecture's own read store in the [site configuration](#site-configuration) (`store.read_by_arch`: at CERN `https://s3.cern.ch/swift/v1/alibuild-repo` on slc7/slc8/slc9 and ubuntu2004/2204/2404 x86-64 and on slc9_aarch64; not with `--prefer-system`). To read from and write to one store, use `--remote-store URL::rw`. Each option takes several stores, comma-separated: reads try them in order, and every write store gets each package; `::rw` takes one store only. Unlike aliBuild, configuring a store does **not** force `--no-system` (reuse is content-hash addressed); pass `--no-system` for a self-contained build. Store URLs may also come from the environment (`REMOTE_STORE`/`WRITE_STORE`, overridden by `BITS_`-prefixed names; see [S3 store: common CI/CD config](#s3-store-common-cicd-config-with-per-runner-overrides)) or from `remote_store:` under the defaults `system:` block. CERN S3 path-style URLs (`https://s3.cern.ch/<bucket>`) are accepted and rewritten to the listable form.

### Supported backends

| URL scheme | Backend | Read | Write | Authentication |
|------------|---------|:----:|:-----:|----------------|
| `http://` or `https://` | HTTP/HTTPS | ✓ | — | None (public) or TLS; use `--insecure` to skip cert check |
| `s3://BUCKET/PATH` | CERN S3 via `s3cmd` | ✓ | ✓ | `~/.s3cfg` config file |
| `b3://BUCKET/PATH` | Any S3-compatible service via `boto3` | ✓ | ✓ | `AWS_ACCESS_KEY_ID` + `AWS_SECRET_ACCESS_KEY` (environment, `--s3-*` flags or `~/.bits/s3keys`) |
| `HOST:/PATH` (or `ssh://HOST:/PATH`), `rsync://HOST/MODULE`, `/local/path` | rsync | ✓ | ✓ | SSH keys, rsync-daemon access, or filesystem permissions |
| `bits-store+https://HOST/store` | [The site's package store](#the-sites-package-store-bits-store) | ✓ | ✓ | Store token (`bits login`, `~/.bits/token` or `$BITS_STORE_TOKEN_FILE`); writing needs it |

> `cvmfs://` is **not** a `--remote-store` backend. `--remote-store` is the
> tarball store; to reuse components already deployed on CVMFS use
> [`--reuse-from`](#relaxed-cvmfs-reuse). A `cvmfs://` `--remote-store` is
> rejected with an error pointing at `--reuse-from`.

#### Mixing a read-only remote with a separate write store

A read-only `--remote-store` (`http(s)://`) can be paired with a writable `--write-store` of a different backend, e.g. recall pre-built packages from an HTTP mirror and upload newly-built ones to S3:

```bash
bits build ... --remote-store https://mirror.example/bits/ --write-store b3://mybucket
```

Reads (recall) go to the remote store; uploads go to the write store. A package recalled from the read store, or installed earlier with its tarball still in the work directory, is also uploaded to a write store that does not hold it yet (each write store is checked first); only a freshly built one is logged as uploaded.

#### HTTP / HTTPS

The HTTP backend is the simplest and most portable. It is read-only: bits fetches tarballs with automatic exponential-backoff retries (up to four attempts) but cannot upload. Use it for public artifact mirrors or CI read caches:

```bash
bits build --remote-store https://artifacts.example.com/bits ROOT
```

The server must answer a GET of a package's directory (`TARS/<arch>/store/<h2>/<hash>/`) with a JSON list of `{"name": ...}` entries (e.g. nginx `autoindex_format json`; CERN S3's `swift/v1` URLs bits lists itself); otherwise bits finds no tarball and builds the package. Pair it with a writable `--write-store` (rsync, `s3://` or `b3://`) if needed.

#### S3 via `s3cmd` (`s3://`)

Uses the [`s3cmd`](https://s3tools.org/s3cmd) command-line tool. Credentials are read from `~/.s3cfg`. bits pins the host to CERN S3 (`s3.cern.ch`), so for AWS, MinIO, Ceph or any other endpoint use `b3://` instead.

```bash
bits build --remote-store s3://mybucket/bits-cache \
           --write-store  s3://mybucket/bits-cache ROOT
```

#### S3-compatible via `boto3` (`b3://`)

The preferred S3 backend. Uses the `boto3` Python library over one reused connection and works with any S3-compatible endpoint (the site's `store.s3_endpoint` by default: CERN S3 with bits' own site files, boto3's default without; set `--s3-endpoint` or `$S3_ENDPOINT_URL` otherwise). Credentials come from environment variables:

```bash
export AWS_ACCESS_KEY_ID=your-key-id
export AWS_SECRET_ACCESS_KEY=your-secret-key

bits build --remote-store b3://mybucket/bits-cache \
           --write-store  b3://mybucket/bits-cache ROOT
# Equivalent shorthand:
bits build --remote-store b3://mybucket/bits-cache::rw ROOT
```

To keep the keys out of the environment, put them in a private file (default
`~/.bits/s3keys`, mode 600; override the path with `$BITS_AWS_KEYS_FILE`) instead:

```ini
# ~/.bits/s3keys   (chmod 600)
AWS_ACCESS_KEY_ID=your-key-id
AWS_SECRET_ACCESS_KEY=your-secret-key
# optional: S3_ENDPOINT_URL=https://s3.cern.ch, AWS_DEFAULT_REGION=...
```

`export`-prefixed, quoted, and `aws_access_key_id = …` (AWS credentials INI)
forms are all accepted. Precedence is: `--s3-*` flags > environment (CI) > this
file > built-in default — so CI-injected credentials are never overridden by the
file.

The `b3://` store holds only the content-addressed tarballs, plus a small revision marker per build under `MANIFESTS/rev-index/`; no package or dist symlink objects are written. A tarball already present in the store is kept, never overwritten, and its stored sha256 is what the build manifest records.

#### Publishing an existing local build to S3 (`bits publish`)

Building with `--write-store` uploads each package **as it is built**. To push a
store you already built (nothing re-uploads on a cached rebuild), use
`bits publish` — it reads the build manifest and uploads each package's content
tarball, checking 8 packages at a time (`BITS_PUBLISH_JOBS`).

```bash
# credentials from the environment or ~/.bits/s3keys (see above)

# Bulk: upload every package in the latest manifest. This is the default when
# no PACKAGE is given, so bare `bits publish` is the whole-stack push:
bits publish
bits publish --remote-store https://s3.cern.ch/lcgapp-bits-testing  # pick the bucket
bits publish --from-manifest /path/to/bits-manifest-XYZ.json  # a specific manifest

# Single package to the S3 store (from its manifest entry):
bits store upload ROOT --remote-store b3://lcgapp-bits-testing

# Preview without uploading (no credentials/network needed):
bits publish --dry-run
```

Modes: bare `bits publish` (or `--from-manifest`) bulk-uploads a build manifest to the
S3 store — the community push shown above. `bits publish PACKAGE --cvmfs-target … --prepub-url …`
publishes one package to CVMFS. The single-package S3-store write is now `bits store upload`
(it replaces the removed `bits publish --to s3`).

`--dry-run` (`-n`) lists exactly what would be uploaded and to which store,
without contacting S3 — handy to check the package set and target before pushing.

`--remote-store` accepts an `https://<host>/<bucket>` URL (from which the boto3
endpoint and path-style addressing are derived), or `b3://<bucket>` / `s3://<bucket>`.
It is the canonical store flag across `publish`, `certify`, `sign`, `prune --retain`,
`bits store` (`gc`/`stats`/`upload`) and `compliance`.
The default is `$BITS_S3_STORE` if set, else the site's `store.operations` (at CERN
`https://s3.cern.ch/lcgapp-bits-testing`, i.e. `b3://lcgapp-bits-testing`).
A bulk publish also uploads a trimmed copy of the manifest (one per architecture)
under `MANIFESTS/`, but only if every package uploaded; `bits certify` and
`bits sign` turn it into the signed manifest that consumers trust. Packages whose
`redistributable:` forbids binary redistribution are skipped.

Uploading needs only valid S3 keys, but reuse is **signed by default**: other
builds reuse an uploaded tarball only once a signature-verified manifest lists
it, so until the build is certified and signed they rebuild those packages.
`--no-require-signed-reuse` turns the check off (insecure; bits warns). See
[Artifact resolution order](#artifact-resolution-order-trust-tiered-reuse).

#### Signing a manifest on a GitLab runner (no private server)

A GitLab CI runner **dials out** to fetch jobs, so signing needs no
inbound-reachable service. In a store without bits-orchestrator, the manifests project's CI can run
`bits sign` with `--key`: the
Ed25519 **private** key in a Protected + Masked CI/CD variable and the job limited
to **protected** refs, so fork/MR pipelines never see it. Consumers verify with
the **public** keys in `src/bits/etc/keys/`; its `key-policy.json` says which key may sign
for which group. See [Signing — `bits sign`](#signing--bits-sign).

#### rsync / local filesystem

Supports remote hosts (over SSH or an rsync daemon) and local paths. Useful for shared NFS or a build server reachable over SSH. bits cannot find a signed manifest in such a store, so pass `--trust-manifest`, or `--no-require-signed-reuse` for a store you control; otherwise nothing is reused from it:

```bash
# Remote via SSH
bits build --remote-store buildserver.example.com:/srv/bits-cache::rw ROOT

# Local filesystem path (useful for cross-project caching on the same machine)
bits build --remote-store /shared/bits-cache \
           --write-store  /shared/bits-cache ROOT
```

### Content-addressable tarball layout

Every tarball is named and stored by its build hash. The local layout (in the `TARS/` work directory) is below. A `b3://` store holds only the `store/` part of it (and its own `MANIFESTS/`, see above); `rsync` and `s3://` stores also receive the package symlinks and dist trees:

```
TARS/
└── <architecture>/
    ├── store/
    │   └── <hash[0:2]>/          ← two-character prefix for directory sharding
    │       └── <hash>/
    │           └── <pkg>-<version>-<revision>.<architecture>.tar.gz
    ├── <package>/                 ← convenience symlinks by package name
    │   └── <pkg>-<version>-<revision>.<architecture>.tar.gz -> ../../<architecture>/store/…
    └── dist/ dist-direct/ dist-runtime/   ← dependency-set symlink trees (see below)
```

For packages marked `architecture: share` (see [§19](#19-architecture-independent-shared-packages)) the architecture segment is replaced with `share`:

```
TARS/share/store/<hash[0:2]>/<hash>/<pkg>-<version>-<revision>.share.tar.gz
```

`own_hash` packages use their build-type-neutral architecture here (see [Shared toolchains](#shared-toolchains-own_hash)).

The hash is a 40-character SHA-1 of the recipe text (comments stripped), package name, version and family, the source commit, `sources:` and patches, `env`/path settings, hooks, and the hashes of its dependencies (which cover theirs in turn); on macOS also the relocation paths. Changing anything in this set produces a different hash and therefore a different cache entry.

The bits code that runs a build is not in the hash: a change to how bits builds (the build environment, the generated `init.sh`, what relocation bakes in) leaves every hash as it was, so packages built before and after it would be mixed. `BUILD_EPOCH` in `src/bits/build/epoch.py` covers that: bumping it changes every hash, and every package rebuilds once (and is published under a new revision). At 0 it is not hashed. Builds record it in `.meta.json` and the build manifest (`build_epoch`). That file also holds a checksum of the seven files in its `COVERED` list (the build template, the four shell scripts it uses, `initdotsh.py` and `reuse_symlinks.py`), which `tests/test_build_epoch.py` checks; changing one fails the test until the checksum is updated, in the commit that also decides whether to bump `BUILD_EPOCH` (a bump also updates the golden hashes in `tests/test_build.py`). `build/run.py`, which fills in the build script and its environment, changes too often for a checksum: a change there that alters builds bumps the epoch by review.

### Dependency-set symlink trees

After each successful build, bits creates three symlink trees under `TARS/<arch>/` that group together everything needed to reproduce or run the package:

| Directory | Contents |
|-----------|----------|
| `dist/<pkg>/<pkg>-<ver>-<rev>/` | Full transitive closure — all build and runtime dependencies. |
| `dist-direct/<pkg>/<pkg>-<ver>-<rev>/` | Direct dependencies only (`requires` + `build_requires`). |
| `dist-runtime/<pkg>/<pkg>-<ver>-<rev>/` | Runtime transitive closure (`runtime_requires`). |

Each entry in these trees is a symlink to the corresponding tarball in `store/`. The `rsync` and `s3://` backends also upload the trees; the `b3://` backend does not, and bits rebuilds them locally from the dependency graph.

### Build lifecycle with a store

```
bits build --remote-store URL --write-store URL PACKAGE
```

For each package in topological order:

1. **Hash** — Compute the content-addressable hash from recipe, source commit, and dependency hashes.
2. **Fetch** — Ask the remote store for `TARS/<arch>/store/<h2>/<hash>/*.tar.gz`. If found, download it. With signed reuse (the default) it is kept only if a verified signed manifest lists that hash with a matching sha256 (or, for a build from bits-store's `/restricted`, bits-store's own signature verifies, see "The site's package store"); otherwise it is moved to `QUARANTINE/` in the work directory and the package is built. A tarball this work directory packed itself (recorded under `PACKED/`) needs no manifest.
3. **Unpack or build** — If a cached tarball was downloaded, unpack it into `$INSTALLROOT` and skip compilation. Otherwise run the full Bash build script.
4. **Pack** — After a successful from-source build (and any `POST_INSTALL` hooks), bits makes the package's pkg-config, CMake and `bin/*-config` files use relative paths, records which files need relocating and the file list for merged views, then packs `$INSTALLROOT` into `TARS/<arch>/store/<h2>/<hash>/<pkg>-<ver>-<rev>.<arch>.tar.gz`. Packing is **deterministic** (sorted members, owner/group 0, fixed mtime, pinned compressor `gzip -n` or `$BITS_TAR_COMPRESSOR`) so that two nodes building the same hash produce the same bytes. A package unpacked from it locally keeps the archive's file times (zero); `bits cvmfs publish` stamps the build time on the published files. This needs **GNU tar** (`gtar` or a GNU `tar`); without it (e.g. macOS without `brew install gnu-tar`) bits warns and the tarball may not be byte-reproducible.
5. **Upload** — Bits uploads the tarball to the write store (the `rsync` and `s3://` backends also upload the package symlink and dist trees). `local` revisions and packages whose `redistributable:` forbids binary redistribution are not uploaded (the latter only to a bits-store write store, into its private `/restricted`); a package recalled from a store goes to a write store that lacks it.

### Revision numbering

Revisions count builds of the same package version: a build whose hash matches an existing revision reuses it, and a new hash gets the next free integer (`1`, `2`, …). Builds without a write store, and development packages (`bits init`), get `local` revisions (`local1`, `local2`, …), which are never uploaded so in-progress work cannot reach the shared cache.

### CI/CD patterns

#### Read-only cache for developers, read-write for CI

```bash
# CI job: build and publish
export AWS_ACCESS_KEY_ID=ci-key
export AWS_SECRET_ACCESS_KEY=ci-secret
bits build --remote-store b3://mybucket/bits-cache::rw MyStack

# Developer workstation: fetch from CI cache, never upload
bits build --remote-store b3://mybucket/bits-cache MyStack
```

Developers reuse the CI tarballs once that build is certified and signed (see
[Signing — `bits sign`](#signing--bits-sign)); for a private bucket you trust,
add `--no-require-signed-reuse` instead.

#### Layered stores: fast read from HTTP, write to S3

```bash
bits build --remote-store https://public-mirror.example.com/bits \
           --write-store  b3://private-bucket/bits MyStack
```

Bits tries to download from the HTTP mirror first; if a tarball is missing it builds from source and uploads to the private S3 bucket. A periodic sync job can mirror the S3 bucket to the HTTP server.

#### Local filesystem cache for team NFS

```bash
bits build --remote-store /nfs/shared/bits-cache::rw MyStack
```

All team members building on machines with access to the shared NFS path reuse each other's artifacts, once reuse is trusted with `--no-require-signed-reuse` or a `--trust-manifest` (see [rsync / local filesystem](#rsync--local-filesystem)).

### Source archive caching

Packages that use the `sources:` key in their recipe (downloadable URL tarballs, distinct from the primary `source:` git repository) are also archived in the remote store, besides being cached locally. This means bits can rebuild a package even if the upstream server has removed or moved the tarball.

#### How it works

When bits encounters a `sources:` entry it proceeds in three steps:

1. **Local cache hit** — if `SOURCES/cache/<h2>/<hash>/<filename>` already exists on disk, it is used immediately and the remote store is not contacted at all.
2. **Remote store hit** — if the local cache is empty, bits asks the configured backend for the archived copy before contacting the upstream URL. On success the file is placed in the local cache and no upload is required (it is already in the store).
3. **Upstream download + archive** — only when both the local cache and the remote store miss does bits download from the original URL. The freshly downloaded file is then uploaded to the write store so that future builds (and other machines) can benefit from step 2, unless the recipe's `redistributable:` forbids redistributing sources.

#### Remote namespace

Source archives occupy a dedicated namespace inside the same store used for build tarballs:

```
SOURCES/cache/<hash[0:2]>/<hash>/<filename>
```

This mirrors the local `SOURCES/cache/` layout exactly, so the remote path follows from the MD5 of the source URL (`hash`) and the bare filename. For example:

```
SOURCES/cache/a1/a1b2c3d4.../libfoo-1.2.tar.gz
```

#### Backend support matrix

| Store | Fetch sources | Upload sources | Notes |
|-------|:-------------:|:--------------:|-------|
| none | — | — | Local cache only. |
| `http(s)://` | ✓ | — | Read-only; add a `--write-store` to archive sources. |
| rsync / local path | ✓ | ✓ | Upload needs a write store; existing files are kept. |
| `s3://` (s3cmd) | ✓ | ✓ | Upload needs a write store; existing objects are kept. |
| `b3://` (boto3) | ✓ | ✓ | Upload needs a write store; existing objects are kept. |
| `bits-store+https://` | — | — | Sources come from the site's [sources store](#the-sites-sources-store-bits-store) (`store.sources`), not from this store. |

#### Enabling source archive caching

No extra flags are needed. Source caching is activated automatically whenever a remote store other than a `bits-store+` one is configured:

```bash
# Build ROOT; source tarballs fetched via sources: are archived to S3.
bits build --remote-store b3://mybucket/bits-cache::rw ROOT
```

Without a write store (an `http(s)://` store alone is read-only), bits still fetches source archives from the store but does not upload them — the same as for build tarballs.

#### The site's package store (bits-store)

`--remote-store bits-store+https://store.example.org/store` reads pre-built packages through bits-store's `tarballs` binding: bits asks for a build by its hash (`<arch>/<hash>`) and bits-store redirects to it, naming its file; bits never lists the store. The store token (`bits login`, `~/.bits/token`; over https, or plain http to this host only; never to the redirect) goes with every request; a token the store does not take is said once and dropped, and bits reads as anyone. A request that fails or gets a 5xx is tried 3 times; a download that fails is said, and the package built. The files are laid out as in any other store, so bits-store can serve an existing bucket as it is.

As a `--write-store` (or `--remote-store …::rw`) it takes uploads with the store token only; bits stops at the start without one. A CI job keeps its token (from the console's `POST /ops/ci/store-token`, with the job's ID token) in a file of its own, named by `$BITS_STORE_TOKEN_FILE`, outside the build container. For each package bits writes the revision marker first (`/MANIFESTS/rev-index/<arch>/<pkg>/<version>-<revision>` at the service's root, write-once; a marker that cannot be written fails the package, so the token needs `PUT` there too), then the build: one PUT up to 5 GiB, parts of 1 GiB above, staged and promoted by bits-store. A hash that already holds a build keeps it, whatever its file name (bits-store keeps one build per hash), and the build manifest records the stored build's sha256, as its writer declared it. Revision markers are read with `?revisions`, never by listing. A build that may not be redistributed (`redistributable: sources|none`) goes to `/restricted/<arch>/<hash>` at the service's root instead, which bits-store keeps in a private bucket, apart for each community (the token's), and signs (arch, hash, community, file name, sha256); its revision marker is written as any other. Such an upload needs every write store to be a bits-store; one bits-store does not store (a token without the right, no such binding, its signer without its key) is kept on the host, with a warning. With a store token, reads look there after the store (first, for a build that may not be redistributed), and keep a build only when bits-store's signature verifies over the bytes downloaded and the community it names (`Bits-Object-Group`) with a key under a trust dir's `restricted/` (bits' own `src/bits/etc/keys/restricted/`, that of each directory of `$BITS_TRUST_KEYS`, and `~/.config/bits/keys/restricted/`; these keys sign nothing else); signed reuse then takes it without a signed manifest. Without such a key `/restricted` is neither read nor written. A token that may not read `/restricted` is not asked again in the run. The signature says only that a build of that community uploaded these bytes through bits-store: no certification, `--trust-groups` or withdrawal applies, and a bad build stays reusable until its object is deleted. The binding is at `/restricted` of the service's root. `bits publish` of a whole build manifest (the default without a package) and `bits certify` also work through a `bits-store+` store, with the store token. `bits sign`, `bits compliance`, `bits store upload`, `bits store gc` and `bits store stats` work on the bucket with its own keys (`b3://`) and refuse a `bits-store+` store.

Signed reuse reads the signed common manifests from the service's root: `https://store.example.org/MANIFESTS/common-manifest-<arch>.json`, which bits-store serves from a binding `/MANIFESTS` (key prefix `MANIFESTS`, the same bucket). Without one, or with bits-store under a path of a proxy (`https://host/bits/store`), give `--trust-manifest`.

#### The site's sources store (bits-store)

A site running bits-store names its `sources` binding in the [site configuration](#site-configuration) (`store.sources`, e.g. `https://store.example.org/sources/archives`) or in `$BITS_SOURCE_STORE` (CERN's: `https://bits.cern.ch:8444/sources/archives`; set empty: none). bits asks it once per run whether it answers (`/health`; when it does not, off-site say, archives come from their URLs), then asks it for each archive before the remote store and the upstream URL:

- With a store token (`bits login`, `~/.bits/token` or `$BITS_STORE_TOKEN_FILE`; sent over https, or plain http to this host only) bits passes the archive's URL, and the store fetches a missing archive itself. The download waits while the store answers `202` (up to 8 minutes), then takes the archive from it. A token the store does not take reads as anyone (said once).
- Without a token the read is anyone's: a missing archive is downloaded from the upstream URL as before.
- bits never passes the URL of a recipe whose `redistributable` forbids sources (what the store fetches, it serves), nor a URL with credentials or of another scheme than http(s). An archive whose file name the store cannot hold (outside `A-Z a-z 0-9 . _ - ~ + ! @ = , :`, e.g. a URL with a query) is not asked for.
- Any other answer, or an unreachable store, leaves the download to the remote store and the upstream URL.

An archive no build can download itself (behind a licence page, or without a direct link) is added by hand: `bits store add-source URL FILE`, the URL as the recipe's `sources:` line has it, with its checksum (`URL,sha256:HEX`) when the recipe gives one, the file then checked against it. It is uploaded with your store token (`bits login`; a community admin's may), under the key bits reads it by, and the first upload for a URL stays. Builds then take it from the store, checked against the recipe's checksum as any download. What the sources store holds is public: an archive whose licence forbids passing it on does not go there, but to the site's restricted sources store (`store.sources_restricted`, CERN's `https://bits.cern.ch:8444/sources/restricted`, or `$BITS_SOURCE_STORE_RESTRICTED`; `add-source --restricted`), a binding that is not public: only store tokens read it (build jobs, community admins with `bits login`). For a recipe whose sources may not be passed on (`redistributable: binaries` or `none`) bits asks it first, with the URL, so it may fetch one it lacks and keep it there; such an archive never goes to the public one, nor to the write store. Without a token bits does not ask it.

An archive from the sources store is not uploaded to the write store: it is already stored. The recipe's checksum is checked on it as on any download (see [Checksum verification](#checksum-verification)).

#### The site's crates registry (bits-store)

A site running bits-store names its `crates` binding in the site configuration (`store.crates`, e.g. `https://store.example.org/crates`) or in `$BITS_CRATES_REGISTRY` (CERN's: `https://bits.cern.ch:8444/crates`; set empty: none). A build in a container then has `/.cargo/config.toml`, which replaces crates.io with it (`sparse+<url>/index/`), so each crate cargo downloads, for a Rust package or a pip package built from its sdist, is kept in the store, checked against the checksum crates.io's index lists, and stays available when crates.io drops it or is down:

- cargo reads that file whatever `CARGO_HOME` a recipe sets; there is no environment variable for it.
- bits asks the store once per run (`/health`); when it does not answer, cargo reads crates.io as before.
- Outside a container nothing changes.
- The bits-containers images trust the CERN CA; another image needs the store's CA.

#### The site's git mirror (bits-store)

A site running bits-store names its `git` binding in the site configuration (`store.git`, e.g. `https://store.example.org/git`) or in `$BITS_GIT_MIRROR` (CERN's: `https://bits.cern.ch:8444/git`; `BITS_GIT_MIRROR=` set empty turns it off). bits' clones, fetches and `ls-remote` of https sources, and the files its checkouts of partial clones fetch, then go through it (git's `url.<mirror>/.insteadOf=https://`, also for the recipe repositories and submodules bits fetches), so each tag built is kept in the store and stays available when upstream moves it, deletes it or is down:

- bits asks the store once per run (`/health`); when it does not answer, sources come from upstream, as before.
- A git command that fails through the mirror is run again upstream, and bits says so once.
- The store's own URLs are left as they are; the CA bundle bits verifies the store with (`$REQUESTS_CA_BUNDLE` or `$CURL_CA_BUNDLE`) is given to git for the store only.
- Sources over http, ssh or git:// are not rewritten; nor is git run by a recipe during its build.

#### The site's pip index (bits-store)

A site running bits-store names its public `pypi` binding in the site configuration (`store.pypi`, e.g. `https://store.example.org/pypi/simple`) or in `$BITS_PYPI_INDEX`. bits makes it the index of every build's pip (`PIP_INDEX_URL`), so each file pip installs is kept in the store, with the SHA-256 the index lists, and stays available when the index drops it or is down:

- The binding is public: no store token reaches recipe code.
- bits asks it once per run; when it does not answer (off-site, say), pip reads its own index, and says so.
- Outside a container bits also gives pip the CA bundle it verifies the store with (`$REQUESTS_CA_BUNDLE` or `$CURL_CA_BUNDLE`, as `PIP_CERT`); the bits-containers images trust the CERN CA themselves. In a container the index is set only when the image sets `PIP_CERT` (the bits-containers images do); with another image pip reads its own index, and bits says so. A `PIP_INDEX_URL` or `PIP_CERT` already in the environment of a build outside a container is kept, and `-e PIP_INDEX_URL=...` wins in any build.
- Neither enters a package's hash.

A group builds its pip packages from source with `pip_build` in its defaults' `system:` (`wheel`, the default; `source`; `all`), and anyone for one build with `--pip-build` or `$BITS_PIP_BUILD`. `source` builds each PythonPipRecipe package from its sdist (`--no-binary <package>`), its build tools still wheels; `all` builds those too (`--no-binary :all:`: slower, and some do not build). It enters the hash of PythonPipRecipe packages only (`source` and `all` each their own), so switching rebuilds those and what depends on them, and back to `wheel` finds the wheel builds again. Recipes that replace `MakeInstall` are not affected. It needs bits-recipe-tools with `BITS_PIP_BUILD`.

Each PythonPipRecipe package installs one file, pinned by its sha256: the first build through bits-store writes `MANIFESTS/pip-pins/<arch>/<project>/<version>/<python>-<mode>.json` (`{"file", "sha256"}`, create-only; `<python>` is Python's major.minor, `<mode>` the `pip_build`), from what PythonPipRecipe recorded in the package (`.pip-source.json`, from pip's `--report`). A later build with a bits-store as its remote store reads the pin and installs that file only (`BITS_PIP_PIN`, `--require-hashes`): a file uploaded to the index since is never taken instead, and one the index no longer has comes from the store's `/pypi`. pip builds without isolation, so a package built from its sdist needs its build tools beyond Python's own among its `build_requires`. Without a bits-store (a plain S3 or local store) nothing is pinned, nor read.

With `bits build --run-tests`, the tests of a package built through a bits-store write store are kept there when they passed (or it has none): `MANIFESTS/tests/<arch>/<h2>/<hash>.tar.gz` holds its `result.json`, `junit.xml` and `test.log`, each its last 4 MiB (a longer JUnit file as its counts), create-only, with the tarball's expiry, and not for a package that may not be redistributed. A later run that does not test the package (reused, or installed already) takes them (`reused: true` in `TESTS/summary.json`); a failure is never kept or taken, so `--retest` tests the package again. Only a single bits-store keeps and gives them: not a plain S3 or local store, nor several stores.

#### A build's test results (`TESTS/`)

A package whose tests run (`--run-tests`, `--test-packages` naming it, `--retest`, `bits test`) has them run by bits-recipe-tools' `TestRecipe`, which writes `<work dir>/TESTS/<package>/` (for a package built by a recipe that does not use it, bits writes a `result.json` with no tests: `no_tests`):

| File | What |
|------|------|
| `test.log` | The output of its `UnitTest()`. |
| `result.json` | `{"rc": <exit code>, "run": "<the run's id>"}`. One of another run is not this run's: the package is *not run*. |
| `junit.xml` | The tests' JUnit file, when they write one (`RunCTest` does). |
| `summary.json` | bits' summary of the package: the entry below (none for a package not run). |

`TESTS/summary.json` is the run's, written at its end (by a rename, so CI never reads it half written): `state` (`failed` when a package's tests failed, else `passed`: no tests, or not run, is no failure), `run` (the run's id), `job` (`$BITS_JOB_ID`, empty outside CI) and `packages`, an entry for each package whose tests the run was to run:

| Field | What |
|-------|------|
| `package`, `version`, `revision`, `hash` | The package. |
| `state` | `passed`; `failed` (its tests' exit code was not 0); `no_tests` (exit code 0, no test counted); `not_run` (no result of this run, and none kept for its hash). |
| `rc` | The tests' exit code (`null` when not run). |
| `tests`, `failed`, `skipped` | Counts from `junit.xml`: failures and errors count as failed, and so does a ctest test that did not run (`status="notrun"`). |
| `failed_tests` | The names of the failed tests, at most 50. |
| `log` | The path of its `test.log`. |
| `reused` | `true` when taken from the results kept in the store for its hash. |

A failed test does not fail `bits build`; a CI job that should fail on it reads `summary.json` (bits-console's `BITS_TESTS_GATE`).

### Store integrity verification

Remote store backends — S3 buckets, rsync servers, HTTP mirrors — are operated by infrastructure that bits does not control.  An operator with write access to the backend, or an attacker who has compromised it, could silently replace a legitimate build tarball with a trojanised one.  Because bits unpacks and executes tarball content directly, such a replacement would result in arbitrary code execution on every machine that subsequently fetches the affected package.

The **store integrity ledger** is an opt-in defence against this class of attack.  It is disabled by default to preserve backward compatibility with existing work directories.

#### How it works

After each successful upload to the write store, bits writes the SHA-256 digest of the local tarball to a file in `$WORK_DIR/STORE_CHECKSUMS/`, mirroring the remote store path. A `b3://` store or bits-store that already held this hash keeps its own object, which may differ (a `.tar.gz` is not byte-reproducible): then nothing is recorded, since one digest cannot describe both, and the first verification records what it finds (with a warning). When the local tarball is gone, the store's digest is recorded.

```
$WORK_DIR/
  STORE_CHECKSUMS/
    TARS/
      <architecture>/
        store/
          <hash[0:2]>/
            <hash>/
              <pkg>-<ver>-<rev>.<arch>.tar.gz.sha256
```

`STORE_CHECKSUMS/` is a **local-only subtree** — it is never uploaded to the remote store and therefore cannot be forged through the same channel it protects against.

The next time the tarball is recalled from the store, bits recomputes the SHA-256 and compares it against the ledger.  Three outcomes are possible:

| Outcome | Effect |
|---------|--------|
| **Match** | The file is intact; the build continues normally. |
| **No ledger entry** | The tarball predates the feature, or the work directory was rebuilt. A warning is emitted and the digest is recorded for future verification. Build continues. |
| **Mismatch** | Always fatal: bits prints the expected and actual digests, explains how to investigate, and aborts. |

A missing ledger entry can be made fatal too — useful for CI pipelines that have adopted the feature from day one — by setting the environment variable `BITS_STRICT_STORE_INTEGRITY=1`.

#### Enabling store integrity verification

Per-invocation:

```bash
bits build --store-integrity --remote-store b3://mybucket/bits-cache::rw ROOT
```

Persistent opt-in for the current directory (recommended for teams that have adopted the feature):

```bash
bits use build --store-integrity
```

This saves `--store-integrity` to the profile's `[build]` section so every `bits build` in this directory verifies recalled tarballs.

#### Strict mode for CI (no unverified tarballs)

```bash
export BITS_STRICT_STORE_INTEGRITY=1
bits build --store-integrity --remote-store b3://mybucket/bits-cache ROOT
```

In strict mode a tarball that has no ledger entry — rather than a mismatched entry — is also treated as a fatal error.  Use this when you want to guarantee that every recalled tarball was recorded by *this* instance (not an older one that predates the feature).

#### Investigating a mismatch

When bits reports an integrity failure the output includes:

- The **expected** SHA-256 from the local ledger (what was recorded at upload time).
- The **actual** SHA-256 of the recalled file (what arrived from the remote store).
- The local tarball path and the ledger file path.

Steps to investigate:

1. Delete the local tarball so bits will re-fetch it:
   ```bash
   rm -rf $WORK_DIR/TARS/<arch>/store/<h2>/<hash>/
   ```
2. Fetch the tarball from a second, independent source (e.g. a different mirror or the original CI artefact) and compute its SHA-256 manually:
   ```bash
   sha256sum <pkg>-<ver>-<rev>.<arch>.tar.gz
   ```
3. Compare with the ledger entry:
   ```bash
   cat $WORK_DIR/STORE_CHECKSUMS/TARS/<arch>/store/<h2>/<hash>/<tarball>.sha256
   ```
4. If the independent source matches the ledger but the store does not, the store has been compromised.  Rotate credentials, audit access logs, and rebuild from source.
5. If you have confirmed the mismatch is benign (e.g. a legitimate force-push to the store), reset the ledger entry:
   ```bash
   rm $WORK_DIR/STORE_CHECKSUMS/TARS/<arch>/store/<h2>/<hash>/<tarball>.sha256
   ```
   The next build run will re-record the current digest and warn instead of aborting.

<a id="relaxed-cvmfs-reuse"></a>
### Reusing deployed components (`--reuse-from`)

To build just your own packages on top of a release already deployed on CVMFS,
such as an LCG release, point `--reuse-from` at
its published **modules tree** (or the literal `cvmfs`, which resolves the
location from the defaults `system:` layout / `cvmfs_modules_template`). Each
reused component is set up from its deployed modulefile / `init.sh` — sourced in
place from `/cvmfs`, not copied — so only the top of the stack is built and
everything below it is consumed from the deployment. `--reuse-from` is distinct
from `--remote-store`, which remains the tarball store.

```bash
bits build --reuse-from cvmfs::relaxed \
           --docker --docker-image <img> \
           --architecture x86_64-el9-gcc14-opt \
           --defaults lcg::release::gcc14::opt \
           --build-local xrootd  xrootd
```

Reused components are logged as **Reusing CVMFS overlay module … (not built)**;
only the requested top package is **Compiling**. Use `--build-local PKG[,PKG…]` to force specific
packages to build locally anyway (e.g. one you need patched).

Use `--symlink-packages-from ROOT` to stage each selected dependency at
`<work-dir>/<effective-arch>/<family>/<package>/<version-revision>`. Payload
entries such as `bin`, `lib`, and `include` link to the deployed package.
bits copies `etc/profile.d`, which holds `init.sh`; copied regular files are
made writable, and symlinks inside copied directories remain symlinks.
Anything else a package needs as its own copy is the recipe repository's
business: a `SYMLINK_STAGE` hook (`hook: {SYMLINK_STAGE: name[,name]}` in the
recipe or the defaults, the script in `hooks/<name>` as for the other hooks)
runs with `bash -e` in the staged package, at its final place, before its
reference paths are replaced. It gets `PKG_ROOT` (the stage), `SOURCE_ROOT`
(the deployed package), `REFERENCE_ROOT`, `WORK_DIR`, `ARCHITECTURE`,
`PKGNAME` and `PKGVERSION`. Entries in the stage are links into the
deployment: a hook replaces a link with a copy before it changes it. For CMS,
cms.bits' hook copies `etc/scram.d`, `tools` (with `tools/selected`), and for
SCRAM projects `.SCRAM` and `config`, then runs
`config/SCRAM/projectAreaRename.pl`, as `REFERENCE_PACKAGE_POST` does. The
hook is not part of the package hash: it shapes no build. A stage is made once,
so a changed hook applies to new stages (remove a stage to make it again); one
left unfinished by an interrupted hook is made again. `init.sh` retains bits' local architecture setup. Builds
source this local copy, so environment-derived dependency paths are inside the
work directory and can be rewritten by the consumer's normal relocation step.
The deployment is never modified. Existing local installations are not
overwritten; repeated staging of the same source and initialization is accepted.

```bash
bits build -c cms.bits -a el9_amd64_gcc14 --force-unknown-architecture -w temp \
  --symlink-packages-from /path/to/sw Python
```

This requires access to the source installation while using the links. A user
moving a consumer elsewhere must provide its compatible dependencies in the
destination layout. The option does not rewrite config files in linked packages
(`.pc`, `.la`, `*-config`). Instead, after POST_INSTALL it rewrites reference paths
in the newly built consumer's regular text files, like CMS `relocateReference`.
Exact dependency roots retain their local family and effective architecture;
reference work-directory prefixes recorded by the reused packages are also
mapped to the local work directory. This runs before `.bits-relocate` is collected
and before packing, so later relocation can rewrite the resulting local paths.
Relocation uses CMS's `find`/`grep`/`perl` pattern: it substitutes each
literal prefix globally, without restricting matches to path boundaries or
special config extensions. It skips symlinks and binary files. Rewriting a leaked `BUILD/...` path does not
provide the missing build directory; such references still need a recipe fix.
`--reuse-from` continues to select packages through deployed modulefiles and
source their initialization files directly; it does not create local package links.

**Which to use.** `--reuse-from` builds on a release published with modulefiles
(an LCG or Key4hep stack on CVMFS): its packages are used in place, and what is
built on them refers to `/cvmfs/...` and is meant for the same repository.
`--symlink-packages-from` takes a package tree without modulefiles (a CMS `sw`
area, another work directory): each package it finds gets a local stage, so the
packages built on it refer to the work directory and are packed and relocated
like any other. A package neither option finds comes from the store or is built.
With signed reuse on (the default), strict symlinking takes only packages whose
hash the signed manifest certifies, as for store tarballs. The build manifest
records a symlinked package as `already_installed`, with `symlinked_from` and
`symlink_policy`.

**Policy.** `--reuse-policy strict` (default) reuses a component only on an exact
content-hash match, so the build stays reproducible and publishable.
`--reuse-policy relaxed` reuses any version present in the one-release overlay
(matched via its `build_id`) — faster for local iteration, but **loose
provenance**: the result is not reproducible from hash alone, so the **publish
path refuses it** (`--reuse-policy relaxed` with `--write-store`
is rejected). The `<src>::relaxed`/`::strict` suffix on `--reuse-from` sets the
policy inline; an explicit `--reuse-policy` must agree with it.

> The builder image must match the reused release's ABI (OS + compiler): reused
> binaries carry the toolchain they were built with, so run them in an image that
> provides a compatible runtime.

**Results depend on the reused paths.** Reused components are used in place, so a
package built on top of them references their `/cvmfs/...` paths (its `init.sh`
sources theirs, and its build may record them in RPATHs and config files) and
needs that repository mounted at run time. Relocation moves only the package's
own prefix. This is what publishing to the same CVMFS repository needs. For a
self-contained, relocatable work directory, or to publish to a different
repository or prefix, build without `--reuse-from`: the dependencies then come
from the remote store (the same artifacts, where the store has them) or are
built, and are installed and relocated with the rest of the tree.

> **Note.** Earlier versions reused deployed packages through a `cvmfs://`
> `--remote-store` and a `--reuse-base <build_id>` graft; that path has been
> removed in favour of `--reuse-from`. A `cvmfs://` `--remote-store` now errors
> and points here.

---

## 22. Docker Support

When `--docker` is specified, bits wraps the build in a `docker run` invocation. This is useful for building against an older Linux ABI from a newer host, or for reproducible CI.

```bash
# Use the default image for the target architecture
bits build --docker --architecture x86_64-ubuntu2404 ROOT

# Specify an image explicitly
bits build --docker --docker-image alisw/slc9-builder:latest ROOT

# Pass extra options to docker run
bits build --docker --docker-extra-args "--memory=8g --cpus=4" ROOT
```

Without `--docker-image`, the image is derived from the architecture as `<registry>/<machine>-<distro>[-cuda]:<tag>`, for example `gitlab-registry.cern.ch/bits/containers/x86_64-el9:latest` for `x86_64-el9` (or `x86_64-el9-gcc15-opt`). The images [bits-containers](https://github.com/bitsorg/bits-containers) publishes are those of its `platforms.yaml` (`x86_64-el8/el9/el10`, `aarch64-el9`, `x86_64-ubuntu2204/2404/2604`); ALICE's name for an EL9 host, `slc9_x86-64` (detected under the `aliBuild` wrapper), asks for `x86_64-slc9`, which it does not publish (see [USERGUIDE — Platforms](USERGUIDE.md#platforms)). Only the OS, the CPU and a `cuda` part of the architecture select the image; compiler and build-type parts do not. The registry is `$BITS_DOCKER_REGISTRY`, else `system: docker_registry` in `defaults-release` (a top-level `docker_registry:` is still read), else the [site configuration](#site-configuration)'s `containers.registry` (at CERN `gitlab-registry.cern.ch/bits/containers`). The tag is `$BITS_DOCKER_TAG`, else `system: docker_tag`, else `containers.tag` (`latest`). With `BITS_LEGACY_REGISTRY=1` (set by default by the `aliBuild` wrapper), or without a registry or when the architecture cannot be split into OS and CPU, the site's `containers.legacy_image` is used instead (at CERN `registry.cern.ch/alisw/<distro>-builder`); without one, `--docker-image` must be given. Images are pulled when missing.

Bits mounts into the container the work directory (read-write, except `SOURCES/`, which is read-only so a recipe cannot modify shared sources in place; `BITS_READONLY_SOURCES=0` turns this off), the recipe directory (read-only), the bits installation, and any `-v` volumes. `~/.ssh` is **not** mounted. When components deployed on CVMFS are reused (`--reuse-from`, or `--symlink-packages-from` under `/cvmfs`), `/cvmfs` is also mounted read-only; another `--symlink-packages-from` root is mounted read-only at its own path. The package's git mirror is mounted at `/mirror` (read-only) and a development package's source at `/<package>` (read-write).

The build runs under your own user ID, with `HOME=/tmp` and `SHELL=/bin/bash`. Unless you pass them yourself in `--docker-extra-args`, bits adds `--network=host`, `--cpuset-cpus=<all online host CPUs>` and a memory cap of host memory minus max(4 GiB, 10 %) (`BITS_DOCKER_MEMORY=<size>` sets the cap, `BITS_DOCKER_MEMORY=off` removes it).

**Rootless podman.** With `--container-engine podman` (or `BITS_CONTAINER_ENGINE=podman`), bits runs its containers with podman itself: no root daemon, and a recipe that leaves its container has only your own privileges. The same holds when `docker` is podman run by a non-root user (for example via `podman-docker`). Either way bits runs the container with `--userns=keep-id` instead of `--user`, disables SELinux labelling (`--security-opt=label=disable`) unless you pass a `--security-opt` yourself, and drops any CPU or memory limit whose cgroup controller is not delegated to your user, with a warning explaining how to delegate it. `bits doctor` checks this setup.

### workDir mount point inside the container

By default the workDir is bind-mounted at `/container/bits/sw` inside the container, so that the container-internal paths do not collide with the host paths. One flag changes this behaviour:

| Flag | Effect |
|------|--------|
| `--container-use-workdir` | Mount the workDir at the same path as on the host (i.e. `container_workDir = workDir`). Useful when the host and container share the same filesystem. |

Whatever its mount point, the work dir is read-write in the container, but for what the host reuses after a build (`REPOS/`, the git mirrors, `LOGS/`, `MANIFESTS/`, a CI job's `jobs/`) and `SOURCES/`. With `--confine-work-dir` it is read-only, and only the package's own paths are mounted read-write. bits makes them before the container starts and stops when one is reached through a symlink. The `latest` links and the tarball's version link are made by bits on the host. A recipe that writes elsewhere in the work dir (another package's installation, `MODULES/`) fails with "Read-only file system". Two of its paths are per version, not per build: its installation (`<arch>/<pkg>/<version>-<revision>`) and its fetch cache, so a build of the same version can still change them.

**Persistent workDir across CI jobs.** For communities that publish to CVMFS regularly, keeping the workDir alive between CI jobs (on a persistent build runner) turns it into an incremental cache: only packages whose recipe or source changed are rebuilt; already-installed dependencies are reused from the previous run. The `bits prune` subcommand manages the cache size over time (see [bits prune](#bits-prune)).

---

### 22.1 Recipe Sandbox

Bits can run each recipe build script inside an isolated sandbox to limit the damage a malicious or buggy recipe can do. The sandbox wraps the actual `bash build.sh` execution — it does not affect source downloads, tarball extraction, or publishing.

#### How it works

Sandboxing is **off by default** (`--sandbox=off`); opt in with `--sandbox=auto` (or a specific mode), or persist it with `bits use build --sandbox auto`. A macOS build without `--docker` also runs in `sandbox-exec` when `BITS_SANDBOX=1` is set, or when the active defaults say `sandbox: on` under `system:` (where a sandbox cannot start, with a warning, it does not); `BITS_SANDBOX=0` turns that off, and `--sandbox` overrides both. The network is then blocked as with any sandbox, unless `sandbox_network: off` (below). With `auto`:

| Platform | With `--sandbox=auto` | Mechanism |
|----------|-----------------|-----------|
| Linux (local build, no `--docker`) | `off` | podman is **not** used (or even probed) for plain local builds |
| macOS (local build) | `sandbox-exec` if available, otherwise `off` | Built-in SBPL sandbox profile; no VM, no overhead |
| Any platform, `--docker` active | The build container itself | It sees only its mounts (read-only but for the work dir, or the package's own paths with `--confine-work-dir`) and runs with `--network=none` instead of `--network=host` unless the recipe allows the network. A recipe that fetches during its build (pip or cargo through bits-store, git-lfs) needs `sandbox_network: off` |

> **Note.** On a local Linux build without `--docker`, `--sandbox=auto` resolves to `off` and bits never invokes `podman` (not even `podman info`). podman is only used when it is requested explicitly with `--sandbox=podman` / `--sandbox-image` on a build without `--docker`.

With podman (no `--docker`), the workDir is bind-mounted at the same absolute path inside the podman container so that all paths embedded in the build environment (`$WORK_DIR`, `$INSTALLROOT`, `$SOURCEDIR`, etc.) resolve correctly. bits itself, the recipes (`-c`), the package's git mirror and `/cvmfs` are mounted read-only at their paths too, and a development package's source read-write.

#### Sandbox modes

Pass `--sandbox MODE` to `bits build`:

| Mode | Behaviour |
|------|-----------|
| `auto` | Pick the best available option: `sandbox-exec` on macOS, the build container when `--docker` is active, and `off` on a local Linux build (no `--docker`). On local Linux, podman is neither used nor probed — request it explicitly with `--sandbox=podman` if you want it. |
| `podman` | With `--docker`, the same as `auto` (rootless podman cannot run inside the build container). Without `--docker`, podman: when `podman info` fails on the host the build stops before it starts; without `--sandbox-image` sandboxing is disabled with a warning. |
| `sandbox-exec` | macOS only. Fails with an error on Linux, and where a sandbox cannot start (inside another seatbelt sandbox, which cannot nest; `auto` is then `off`, with a warning). |
| `off` | (default) No sandboxing. Recipe runs directly on the host. |

```bash
# Let bits choose
bits build --sandbox=auto ROOT

# Force podman with a specific image (no --docker required)
bits build --sandbox=podman --sandbox-image alisw/slc9-builder:latest ROOT

# No sandbox (the default)
bits build ROOT
```

Giving `--sandbox-image` alone selects `--sandbox=podman`. With `--docker` it is not needed:

```bash
# Docker build: the build container is the sandbox
bits build --docker --sandbox=auto --docker-image alisw/slc9-builder:latest ROOT
```

#### What a build may write (macOS)

Under `sandbox-exec` a build may write only its own files in the work dir: its `BUILD/<hash>`, `INSTALLROOT/<hash>`, `TMP/<hash>`, its store tarball and tarball links under `TARS/`, its installation (`<arch>/[<family>/]<package>/<version>-<revision>`, with its `latest` links), its source directory under `SOURCES/` (a development package's checkout too), when it packs its tarball its record under `PACKED/` and, when it is built with tests, `TESTS/<package>`; besides those, the temp directories (`/tmp`, `/var/folders`, `/var/tmp`, and `$TMPDIR` wherever it is, unless it is the home directory or overlaps the work dir: that stops the build), `$CCACHE_DIR`, `~/Library/Caches`, and the module files a `post-relocate.sh` writes to `$MODULES_STAGING` or the work dir's `MODULES/`. Other caches in the home directory (`~/.cargo`, `~/.m2`, `~/.npm`, `~/.cache`, …) are refused: `--sandbox-allow-write` them, or point the tool at a cache under the temp directory. Another package's installation, tarballs or sources are out of its reach. `--sandbox-allow-write PATH` (repeatable) allows more. The profile is kept as `sandbox.sb` beside the package's `build.sh`, and replays its build with `sandbox-exec -f sandbox.sb /bin/bash -e -x build.sh`; a failed build says so, and `grep 'Operation not permitted'` in its log shows what was refused. A sandbox that cannot run, or a path the profile cannot hold (one with `"` or `\`: the work dir, `$BITS_BUILD_WORK_DIR`, `$TMPDIR`, the home directory, `--sandbox-allow-write`), stops the build before it starts.

#### Per-recipe network control

By default the sandbox blocks all outgoing network access from the recipe script. Some recipes need to reach the internet during their build (for example, to run `pip install` or `gem install`). Use the `sandbox_network` recipe field to opt in:

```yaml
package: my-tool
version: "1.0"
sandbox_network: off   # allow outgoing network inside the sandbox
---
pip install -r requirements.txt
make install
```

| `sandbox_network` value | Effect |
|-------------------------|--------|
| `on` | (default) Outgoing network is **blocked**. The restriction is active. |
| `off` | Outgoing network is **allowed**. The restriction is lifted. |

The field is silently ignored when `--sandbox=off`. The build-wide default comes from `bits build --sandbox-network on|off`, then `sandbox_network:` in the active defaults, then `on`; a recipe's own field always wins.

That a recipe can lift the block is a deliberate exception, for now: builds that fetch during their build (pip, gem, git-lfs) need it, and neither the command line nor the defaults can keep it on for them. The block therefore stops a build's mistakes, not a recipe written to reach out: reviewing a recipe includes its `sandbox_network:` line. This is expected to change once bits-store serves what such builds fetch.

---

### 22.2 Cross-compilation via QEMU

Bits supports cross-compilation on any Docker-capable host by combining Docker's
`--platform` flag with QEMU user-mode emulation.  When the target architecture
differs from the host, Docker pulls the matching image variant (e.g. `arm64`)
and uses QEMU to transparently execute the foreign ELF binaries — the build script
sees a native `aarch64` environment without any changes to the recipe.

#### One-time host setup

Register QEMU binfmt handlers on the Docker host (persists until reboot):

```bash
# Option A — via the multiarch helper image (recommended, requires docker)
docker run --rm --privileged multiarch/qemu-user-static --reset -p yes

# Option B — via the OS package manager (Debian / Ubuntu)
apt-get install -y qemu-user-static binfmt-support
update-binfmts --enable

# Verify
docker run --rm --platform linux/arm64 alpine uname -m   # should print: aarch64
docker run --rm --platform linux/ppc64le alpine uname -m # should print: ppc64le
```

This is a one-time privileged operation on the runner host.  Subsequent containers
do not need elevated privileges; the kernel handles the QEMU dispatch transparently.

#### Supported target platforms

| bits `--architecture` substring | Docker `--platform` |
|----------------------------------|---------------------|
| `x86-64` / `x86_64` | `linux/amd64` |
| `aarch64` / `arm64` | `linux/arm64` |
| `ppc64le` | `linux/ppc64le` |
| `s390x` | `linux/s390x` |
| `riscv64` | `linux/riscv64` |

#### Automatic platform injection

When `--docker` is active, bits derives the required `--platform` string from
`--architecture` automatically and compares it to the detected host architecture.
If they differ, `--platform` is injected into both `docker run` invocations (the
long-running helper container used for pre-flight checks and the per-package build
container).  **No extra flags are needed for the common case**:

```bash
# On an x86-64 host, build for aarch64 — platform injected automatically
bits build MyAnalysis -a aarch64-el9 --docker

# Equivalent explicit form
bits build MyAnalysis -a aarch64-el9 --docker --docker-platform linux/arm64
```

Pass `--docker-platform native` to suppress automatic injection and always use the
daemon-default image variant (useful on a native ARM runner running an x86-64 bits
client, or for testing without QEMU overhead).

#### Builder image availability

A builder image must exist for the target CPU. The default images carry the CPU in
their name (`gitlab-registry.cern.ch/bits/containers/aarch64-el9` for `aarch64-el9`); the legacy
`alisw/<distro>-builder` images need an arm64 variant in their multi-arch manifest.
Confirm availability before scheduling cross-compilation CI jobs:

```bash
# Check that the default EL9 builder image for aarch64 exists
docker manifest inspect gitlab-registry.cern.ch/bits/containers/aarch64-el9:latest
```

If no image exists for the target CPU, an ARM-native runner (available on CERN's
infrastructure and cheaply on cloud spot markets) is the practical alternative for
full-stack cross-compilation.

#### Architecture matching for batch jobs

Tarballs built for one architecture will not run on another.  When using the
S3-overlay workflow (personal analysis packages pushed to an S3 bucket and fetched
by WLCG batch jobs), the batch job description must constrain worker node selection
to match the build architecture:

```
# HTCondor
Requirements = (TARGET.OpSysAndVer == "CentOS9") && (TARGET.Arch == "X86_64")

# DIRAC JDL
SystemConfig = x86_64-slc9-gcc13-opt
```

bits does not check the worker node's architecture for you. Run
[`bits verify`](#23-bits-verify--deployment-verification) on a node to compare the
manifest's `architecture` with the node's.

#### Performance expectations

QEMU user-mode emulation runs at roughly 20–50 % of native execution speed for
compute-heavy C++ compilation.  This is acceptable for small analysis packages
(seconds to minutes per package) but impractical for large stacks such as ROOT or
Geant4 (builds would take 10–20 hours).  The recommended scope for QEMU
cross-compilation is:

- Personal analysis overlays (the S3-overlay workflow above): a few packages, tens of MB of output.
- Validation builds: confirming that a recipe compiles clean on a target
  architecture before scheduling a native-runner CI job for the full stack.

For full experiment stacks on non-x86-64 architectures, use a native runner of
the target architecture.

#### Sandbox interaction

With `--docker` the sandbox is the emulated build container itself (no nested
container), so cross-compilation needs nothing more than `--sandbox=auto`.

---

## 23. bits verify — Deployment Verification

`bits verify` confirms that the package tarballs of a tarball store — the
`TARS/` store of a CVMFS mount or a local work directory — match the build
manifest written by `bits build`. It does not read installed (unpacked)
packages: a root with no `TARS/` store gives MISS for every package. It
is the primary tool for closing the loop between the build record and what is
actually deployed on worker nodes.

```
bits verify --from-manifest bits-manifest-2026-01-15.json \
            --cvmfs-root /cvmfs/alice.cern.ch \
            --work-dir /opt/sw
```

### What is checked

**Packages** — for each entry in `manifest.packages[]`:

1. The tarball is located in the content-addressed store under `TARS/<arch>/store/<hash[:2]>/<hash>/<tarball>`, where `<arch>` is the entry's `effective_architecture` (`share` for a noarch package), or the manifest's top-level `architecture` when the entry has none.
2. Its SHA-256 is recomputed and compared to `tarball_sha256` in the manifest. When the upload kept an object another build had already stored at that hash (the entry then has `stored_by`), `tarball_sha256` is the digest of the store's copy, not of the tarball this build packed: the build's own work directory then gives FAIL for it; verify against a copy of the store's object.
3. Packages with no tarball or checksum recorded in the manifest (for example `outcome: already_installed`) are marked **SKIP**.

**Providers** — for each entry in `manifest.providers[]`:

1. If the `checkout_dir` does not exist on the current machine, the entry is **SKIP** (provider checkouts are usually only present on build hosts).
2. Otherwise, the checkout's current `HEAD` commit is compared to the manifest's `commit` field. If `HEAD` cannot be read, the entry is **MISS**.

**Architecture** — the manifest's `architecture` must begin with the architecture bits
detects on the current host, so a defaults suffix (for example `x86_64-el9-gcc15-opt`)
passes. A mismatch is a **FAIL** and counts toward the exit code. bits detects
`x86_64-el9` on EL9, and `slc9_x86-64` under the `aliBuild` wrapper, so a manifest of an
ALICE build is verified with `aliBuild verify`. A manifest built with an `architecture:` template in the defaults, or with `-a`, may not begin with the detected name and is then reported FAIL; `bits verify` has no option to name the architecture.

### Search order

Tarballs are searched in this order:

1. `--cvmfs-root PATH` (if given) — typically the CVMFS mount point.
2. `--work-dir DIR` (default: `$BITS_WORK_DIR`, else `sw`) — the local bits work directory.

The first root where the content-addressed tarball file exists is used.  This
allows verifying a deployment that spans both CVMFS (for the common stack) and
a local overlay (for personal analysis packages).

### Output formats

**Human-readable (default)**

```
bits verify  —  bits-manifest-2026-01-15.json

  File:       /builds/bits-manifest-2026-01-15.json
  Schema:     v4
  Created:    2026-01-15T08:42:11Z
  Build:      complete

  Architecture: PASS  slc9_x86-64

  Packages (4):
        package                        version-revision   detail
    --------------------------------------------------------------------------
    PASS  ROOT                           6.32.02-1          sha256 OK
    PASS  Geant4                         11.2.1-2           sha256 OK
    SKIP  CMake                          3.28.0-0           already_installed — no tarball recorded
    MISS  MyAnalysis                     1.0-3              tarball not found
        searched: /cvmfs/alice.cern.ch/TARS/slc9_x86-64/store/ab/ab3f.../MyAnalysis-1.0-3.slc9_x86-64.tar.gz; /opt/sw/TARS/slc9_x86-64/store/ab/ab3f.../MyAnalysis-1.0-3.slc9_x86-64.tar.gz

  Providers (1):
        name                           detail
    --------------------------------------------------------------------------
    SKIP  alidist                        checkout not present locally

  Summary: 2 PASS  0 FAIL  1 MISS  2 SKIP  (of 5 total)
```

ANSI colours are emitted when stdout is a TTY: green for PASS, red for FAIL,
yellow for MISS, dark grey for SKIP.

**JSON (`--json`)**

```json
{
  "manifest_created_at": "2026-01-15T08:42:11Z",
  "manifest_status": "complete",
  "schema_version": 4,
  "architecture": { "manifest": "slc9_x86-64", "host": "slc9_x86-64", "status": "PASS" },
  "packages": [
    { "package": "ROOT", "version": "6.32.02", "revision": "1", "status": "PASS", "detail": "sha256 OK" },
    ...
  ],
  "providers": [ ... ],
  "summary": { "PASS": 2, "FAIL": 0, "MISS": 1, "SKIP": 2 },
  "exit_code": 2
}
```

### Exit codes

| Code | Meaning |
|------|---------|
| 0 | All verifiable entries match — deployment is consistent with the manifest. |
| 1 | One or more entries are **FAIL** (hash mismatch, provider commit mismatch, or the architecture check). |
| 2 | One or more entries are **MISS** (tarball not found; consistency unknown). If there are also FAILs, exit code 1 takes precedence. |
| 3 | The manifest file is missing, cannot be read, or is not valid JSON. |

### Status values

| Status | Meaning |
|--------|---------|
| **PASS** | Entry verified successfully. |
| **FAIL** | Checksum or commit mismatch — the deployed artifact differs from the build record. |
| **MISS** | Tarball not found in any search root, or a provider checkout's `HEAD` cannot be read — cannot confirm consistency. |
| **SKIP** | No tarball or checksum in the manifest entry (for example an already-installed package whose tarball was no longer in the work directory), or an absent provider checkout. |

### Options

See the [`bits verify`](#bits-verify) entry of the command-line reference.

---

## 24. Design Principles & Limitations

### Principles

1. **Reproducibility** — Stripping the shell environment and pinning exact git commits ensures the same inputs always produce the same build.
2. **Incrementalism** — The content-addressable hash scheme rebuilds only what has changed, keeping iteration fast even on large stacks.
3. **Isolation** — Each package builds in its own directory with a sanitised environment (locale forced to `C`, `BASH_ENV` unset, only declared dependencies visible).
4. **Parallelism** — Independent packages can build at the same time (`--builders N`), and each build script can run parallel jobs (`$JOBS`).
5. **Simplicity** — Build scripts are plain Bash, not a new DSL; the YAML header is metadata only.
6. **Portability** — Runs on any modern Linux distribution and on macOS (Intel and Apple Silicon).
7. **Extensibility** — The repository provider mechanism allows recipe sets to be composed dynamically from versioned git repositories without modifying the main configuration.

### Current limitations

- **Linux and macOS only** — Bits runs on Linux and macOS (Intel and Apple Silicon); Windows is not supported.
- **Git and Sapling only** — Version-controlled sources must come from Git or Sapling; Subversion and Mercurial are not supported. Plain archives can be downloaded through a recipe's `sources:` list (HTTP(S), FTP(S) or local `file:` URLs).
- **Environment Modules required** for `bits enter / load / unload` — the `modulecmd` binary must be installed separately for a git checkout or a pip install; an installation with its own runtime (`/cvmfs/bits.cern.ch/bits`) brings its own.
- **Active development** — The recipe format and Python APIs may change between versions. Evaluate thoroughly before adopting in production pipelines.

---

## 25. Build Manifest

Every `bits build` run (not a `--dry-run`) writes a self-contained JSON manifest to the work
directory. It records the inputs and outputs of the build: the requested
packages, architecture, defaults profile, recipe and provider commits, and the
identity (hash and tarball checksum) of every package that was built, taken from
the store, or already installed.

```bash
# Build normally — manifest is always written
bits build ROOT

# The manifest file is printed in the success banner, e.g.:
#   Build manifest written to:
#     $WORK_DIR/MANIFESTS/bits-manifest-ROOT-20260411T143000Z.json
#
# A convenience symlink is kept current after every write:
ls -la $WORK_DIR/MANIFESTS/bits-manifest-latest.json
```

At the end, the build prints a reuse summary from the manifest: how many
packages were already installed, taken from the store and built, and the built
ones by name with the reason (`rebuilt_because`). With build-host metrics on,
the counts are pushed there too.

### What is recorded

The manifest records every input and output that could affect reproducibility:

**Global build parameters**

| Field | Description |
|---|---|
| `bits_version` | Version string of the bits tool itself |
| `bits_dist_hash` | Commit of the recipe repository checkout (`$BITS_DIST_HASH`; same value as `config_commit`) |
| `requested_packages` | Packages passed on the command line |
| `architecture` | Combined architecture string (may include defaults suffix) |
| `defaults` | Active defaults profile(s) |
| `config_dir` | Absolute path to the recipe repository (`.bits` checkout) |
| `config_commit` | HEAD commit of the recipe repository at build time |
| `status` | `"in_progress"` → `"complete"` or `"failed"` |
| `system_packages` | Packages taken from the system instead of built (schema v4) |
| `cvmfs_templates` | The build's CVMFS path templates, used by `bits cvmfs publish` to place every package (optional) |
| `build_epoch` | bits' build epoch: the version of what bits itself puts into every build |
| `system_package_info` | `{name: {version, references, sbom}}` for system packages whose versions are known (optional) |

**Providers** (one entry per repository-provider package)

| Field | Description |
|---|---|
| `name` | Provider package name |
| `checkout_dir` | Absolute path of the local clone |
| `commit` | Full git commit hash of the cloned provider |
| `remote_url` | `origin` remote URL (or `null` if not readable) |

**Packages** (one entry per package, in build order)

| Field | Description |
|---|---|
| `package` | Package name |
| `version` | Package version |
| `revision` | Assigned revision (local or remote) |
| `hash` | Content-addressable build hash |
| `commit_hash` | Source commit hash (or `"0"` for untracked sources) |
| `outcome` | `"already_installed"`, `"from_store"`, or `"built_from_source"` |
| `packed_earlier` | `true` on a `from_store` entry whose tarball this work directory packed earlier; only then |
| `tarball` | Tarball filename (or `null`) |
| `tarball_sha256` | `sha256:<hex>` digest of the tarball, if present; when the package is in the remote store, the digest of the store copy |
| `source_checksums` | List of `{url, checksum, store_path}` entries from the recipe's `sources:` list; `checksum` is `null` when none was declared; `store_path` only for non-`file:` URLs |
| `pip_source` | `{file, sha256, url}` of the file pip installed (Python pip recipes); only then |
| `built_by` | `user@host` that compiled this hash; `null` unless `outcome` is `"built_from_source"` (recalled artifacts carry their builder in another build's manifest) |
| `started_at` | ISO-8601 UTC timestamp of when its build or unpacking started; `from_store` and `built_from_source` only |
| `completed_at` | ISO-8601 UTC timestamp of package completion |
| `jobs` | The `$JOBS` it was built with; `built_from_source` only |
| `rebuilt_because` | Why a package built here was not reused (e.g. `store tarball not certified`); only when known |
| `references`, `pinned_by`, `sbom` | The recipe's CPEs and purls for scanners, the profile or package that pinned its version, and `tool` for a host tool; only when set |
| `stored_by` | Who uploaded the stored object `tarball_sha256` names, when it is not this build's: one already at the hash that the upload kept (another build's `build:<job>`, a person's user name, or `unknown` when the store does not say), or a restricted build reused on bits-store's signature; only then |
| `symlinked_from`, `symlink_policy` | The deployed package an `already_installed` package was linked from (`--symlink-packages-from`), and the policy; only then |
| `pkg_family` | Install family sub-directory (empty if none) |
| `effective_architecture` | `share` for noarch packages, the neutral arch for `own_hash` packages, else the build arch |
| `patches`, `variables` | Recipe patches with their checksums, and the resolved recipe variables (schema v3) |
| `requires`, `build_requires` | Direct runtime (+ untracked) and build-only dependencies, including system-provided ones (schema v4; the SBOM dependency graph) |
| `source`, `tag` | Git repository URL and tag/branch built (empty if none; schema v4) |
| `provides_repository`, `redistributable`, `license`, `view` | Recipe metadata used when publishing: repository-provider packages are skipped; `redistributable` (`all`, `binaries`, `sources` or `none`) limits what may be uploaded or published; `license` feeds the release NOTICE file; `view` (only when the recipe sets it) holds the recipe's merged-view rules |

### Manifest location and naming

Manifests are written to a dedicated subdirectory of the bits work directory (`--work-dir`, default `sw`):

```
$WORK_DIR/
  MANIFESTS/
    bits-manifest-ROOT-20260411T143000Z.json   ← one file per build run (top-level package + UTC timestamp)
    bits-manifest-latest.json             ← symlink to the most recent manifest
```

Keeping manifests in `MANIFESTS/` prevents them from cluttering the work directory root alongside package install trees.

The manifest is written **incrementally**: at most every 5 seconds as packages
complete (or are confirmed already installed), before each build script starts,
and when the build ends or is interrupted, so a failed build still produces a
partial manifest recording what succeeded.

The `bits-manifest-latest.json` symlink is replaced atomically after every
write, so readers always see a complete manifest.

### Manifest schema reference

```json
{
  "schema_version": 4,
  "bits_version": "1.0.0",
  "bits_dist_hash": "abc123def456...",
  "created_at": "2026-04-11T14:30:00Z",
  "updated_at": "2026-04-11T14:45:12Z",
  "status": "complete",
  "requested_packages": ["ROOT"],
  "architecture": "slc7_x86-64",
  "defaults": ["release"],
  "config_dir": "/home/user/myrecipes",
  "config_commit": "abc123def456...",
  "providers": [
    {
      "name": "myorg-recipes",
      "checkout_dir": "/home/user/sw/REPOS/myorg-recipes",
      "commit": "deadbeef12345678...",
      "remote_url": "https://github.com/myorg/recipes.git"
    }
  ],
  "packages": [
    {
      "package": "zlib",
      "version": "1.2.11",
      "revision": "3",
      "hash": "abcd1234abcd1234...",
      "commit_hash": "0",
      "outcome": "from_store",
      "tarball": "zlib-1.2.11-3.slc7_x86-64.tar.gz",
      "tarball_sha256": "sha256:e3b0c44298fc1c14...",
      "source_checksums": [
        {"url": "https://zlib.net/zlib-1.2.11.tar.gz",
         "checksum": "sha256:c3e5e9fdd5004dcb542feda5ee4f0ff0744628baf8ed2dd5d66f8ca1197cb1a1"}
      ],
      "completed_at": "2026-04-11T14:31:05Z"
    },
    {
      "package": "ROOT",
      "version": "6.32.04",
      "revision": "2",
      "hash": "ef567890ef567890...",
      "commit_hash": "feedcafe12345678...",
      "outcome": "built_from_source",
      "tarball": "ROOT-6.32.04-2.slc7_x86-64.tar.gz",
      "tarball_sha256": "sha256:f4ca408ad2b...",
      "source_checksums": [],
      "completed_at": "2026-04-11T14:45:10Z"
    }
  ]
}
```

(Abbreviated: the v3/v4 fields listed above are omitted from the example.)

When a build fails, the manifest has `"status": "failed"` and a `"failure_reason"`.
When a build script failed, the reason is `its build script failed` and
`"failed_package"` is `<package>@<version>`:

```json
{
  "status": "failed",
  "failed_package": "ROOT@6.32.04",
  "failure_reason": "its build script failed"
}
```

A build stopped otherwise (an error, Ctrl-C, a non-zero exit) has
`"failure_reason": "stopped (<why>)"` and no `failed_package`.

### Replaying a build with `--from-manifest`

Pass `--from-manifest FILE` to instruct bits to re-run the build described
by a manifest.  The `PACKAGE` positional argument is optional when
`--from-manifest` is given — the manifest's `requested_packages` list is
used automatically:

```bash
# Replay from the latest manifest (no package name needed):
bits build --from-manifest $WORK_DIR/MANIFESTS/bits-manifest-latest.json

# Build the named package instead of the manifest's package list:
bits build --from-manifest bits-manifest-ROOT-20260411T143000Z.json ROOT

# Replay an older manifest:
bits build --from-manifest bits-manifest-ROOT-20260101T090000Z.json
```

During a replay run bits takes only the package list (`requested_packages`)
from the manifest. Everything else comes from the current invocation, as for a
normal build: the architecture, `--defaults`, and the recipe repository as it is
checked out now. Versions and hashes are not pinned to the manifest, and recalled
tarballs are not checked against its `tarball_sha256` values.

> **Exact replay.** Check out the manifest's `config_commit` in the recipe
> repository (and the recorded provider commits), and pass the recorded
> `architecture` and `defaults` on the command line. Use
> [`bits verify`](#23-bits-verify--deployment-verification) to check tarballs
> against the manifest's checksums.

### Manifest and store integrity

The build manifest and the [store integrity ledger](#store-integrity-verification)
are complementary:

- The **ledger** (`STORE_CHECKSUMS/`) guards individual tarballs against
  store-backend tampering during the current build cycle.
- The **manifest** records the complete provenance of a build run and
  enables future replays and audits.

With `--store-integrity` on, the manifest's `tarball_sha256` fields are a
second, portable copy of each digest, which survives even if the local ledger
directory is deleted.

---

## 26. CVMFS Publishing Pipeline

The publishing commands are part of bits: [`bits publish`](#bits-publish) sends one package (or a release view) to CVMFS through the cvmfs-prepub service, and `bits cvmfs publish` publishes every package of a build from its manifest (see [bits store / bits cvmfs](#bits-store--bits-cvmfs-admin--ci-groups)).

The bits-console web interface, which triggers and monitors these CI builds, is maintained in the **[bits-console](https://gitlab.cern.ch/buncic/bits-console)** repository, together with the community `ui-config.yaml` reference, role-based access configuration (production vs personal-area builds) and the pipeline variable reference. Its backend (approvals, signing, the orchestrator) is in the same repository, under `backend/`.

---

*Back to [User Guide](USERGUIDE.md) · [Cookbook](COOKBOOK.md)*
