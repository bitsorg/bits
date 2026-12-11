# Contributing to bits

- Before you start, open an issue at <https://github.com/bitsorg/bits/issues> that describes the problem you are trying to solve.
- Branch from `dev` and open a pull request against `dev` that references the issue (for example `Fixes #123`).
- Run `ruff check .` and the tests (`pytest`, or for the full suite `tox -e py312` on Linux or `tox -e darwin` on macOS, which need the network).
- Sign off your commits: `git commit -s` (Developer Certificate of Origin).

## Branches and releases

| Ref | What it is |
|---|---|
| `dev` | Development. Pull requests are made against it. |
| `main` | The latest working version. It is moved forward to `dev` once `dev` passes the tests and the nightly builds; nothing is committed to it directly. |
| A version tag (`0.8.1`) | A release: tagged on `main`, published on PyPI as `build-bits`. |

- Keep a feature on a branch of its own, cut from `dev`, until it is ready: one change per pull request.
- To try a branch before it is merged: `pipx install git+https://github.com/bitsorg/bits.git@<branch>`.
- A fix that users of `main` cannot wait for: branch from `main` and open the pull request against `main`. A maintainer then merges `main` into `dev`, so that `main` stays an ancestor of `dev`.

## Feature branches

- Name: `<issue number>-<short-description>`, lower case with hyphens and no slash, for example `152-package-alias`. Not `main`, `dev`, a name starting with `LCG_`, or one that looks like a version (`0.8.2`): those are the branches and tags of the scheme above.
- A branch is deleted when its pull request is merged.
- A pull request is squashed into one commit on `dev`, whose message says why and names the issue. Commits that are deliberate steps, each working on its own, are kept instead (rebase and merge). There are no merge commits on `dev`, except the merge of `main` after such a fix.

## Who may push

- Contributors change `dev` by pull request; a maintainer reviews and merges it.
- The maintainers of a repository may push to its `dev` directly; the commit message then names the issue (`#123`). The tests and the nightly builds of `dev` are the check before `main`.
- Only maintainers move `main` forward to `dev` and make release tags. A tag is never moved.
- Nobody force-pushes or deletes `dev`, `main` or a tag.

The recipe repositories (lcg.bits, stacks.bits and the groups' own) follow the same rules, with a branch for each LCG series and a tag for each release: see their READMEs.

Setting up, where the code is, how to test and which document to update are in
[Developing bits](docs/DEVELOPING.md). Licences are described in the
[README](README.md#licensing).

Security flaws are reported privately: see [SECURITY.md](SECURITY.md).
