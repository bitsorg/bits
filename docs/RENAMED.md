# Renamed and removed

Commands, options and files that changed name or went away. If something you used to
type no longer works, or prints a deprecation warning, it is here. The rest of the
documentation uses the current names only.

## Commands

| Old | Now | Old one still works? |
|---|---|---|
| `bits cleanup` | `bits prune` | yes, with a warning |
| `bits lcg-view` | `bits overlay lcg` | yes, with a warning |
| `bits store-stats` | `bits store stats` | yes, with a warning |
| `bits cvmfs-stage` | `bits cvmfs stage` | yes, with a warning |
| `bits cvmfs-publish` | `bits cvmfs publish` | yes, with a warning |
| `bits gc` | `bits store gc` | no, removed |
| `bits publish --to s3`, `bits publish --write-store` | `bits store upload` | no, removed |
| `bits certify` (signing manifests with a key) | `bits sign` | the name now does something else, see below |

**`bits certify` changed meaning.** It used to merge and sign manifests. That is now
`bits sign`. `bits certify` is what a user runs to have a build approved with a
passkey and certified by the store's orchestrator. See
[Make a build trusted](USERGUIDE.md#make-a-build-trusted-bits-certify-vs-bits-sign).

## Options

| Old | Now | Where | Old one still works? |
|---|---|---|---|
| `--builders N` | `--parallel N` | `bits build` | yes |
| `--always-prefer-system` | `--prefer-system` | `bits build`, `bits deps`, `bits doctor`, `bits status` | yes |
| `--view NAME` | `--release-view NAME` | `bits publish` | yes |
| `--store URL` | `--remote-store URL` | `bits publish`, `certify`, `sign`, `compliance`, `prune`, `bits store upload`, `bits store gc`, `bits store stats` | yes |
| `--organisation NAME` | `--community NAME` | `bits init` | yes |
| `--force` | `--force-overwrite` | `bits import` | yes |
| `--sign-via-service` | `--sign-via-proxy` | `bits sign` | accepted with a warning, ignored |
| `--sign-service-url`, `--build-id` | nothing: they went with `--sign-via-service` | `bits sign` | accepted with a warning, ignored |
| `--manifests-remote`, `--ref`, `--gitlab-token`, `--certifier` | nothing: certification no longer goes through a merge request | `bits certify` | accepted with a warning, ignored |
| `--gitlab-token` | nothing: `bits login` gives the session | `bits compliance` | ignored |
| `--check-store` | `bits status --check-store PACKAGE` | `bits doctor` | no: it stops and names the command |
| `--docker`, `--docker-image`, `--docker-extra-args`, `--container-engine`, `-e` | nothing: the system checks always ran on this host; `bits doctor --docker PACKAGE` or `bits status --docker` check in a container | `bits deps` | no, removed |
| `--defaults` | nothing: every recipe is scanned, whatever the profile | `bits brew` | no, removed |

## Environment, files and recipe fields

| Old | Now | Old one still works? |
|---|---|---|
| `$BITS_ORGANISATION` | `$BITS_COMMUNITY` | yes |
| `.bitscmd` | `.bitsuse` | yes, read when there is no `.bitsuse` |
| sections `[global]`, `[cleanup]` of a `bits use` profile | `[common]`, `[prune]` | yes |
| `bits.rc`, `.bitsrc`, `~/.bitsrc` | mostly nothing: a community's settings are in the `system:` section of its `defaults-release.sh`. Your own options for a directory are saved with `bits use` ([Configuration](USERGUIDE.md#4-configuration), [Where defaults come from](USERGUIDE.md#where-defaults-come-from)) | no, the files are not read |
| `architecture: shared` in a recipe | `architecture: share` ([Shared packages](REFERENCE.md#19-architecture-independent-shared-packages)) | no: the package is built per architecture |
| CERN's stores, images and console built into bits | the site file `10-CERN.yaml` ([Where defaults come from](USERGUIDE.md#where-defaults-come-from)) | — |
