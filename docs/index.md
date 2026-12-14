# bits

bits builds large software stacks from recipes: it fetches the sources, works out the
order of the dependencies, builds each package once and reuses what was built before.
The same command builds on a laptop and in the CI that publishes to CVMFS.

## Where to start

| You want to | Read |
|---|---|
| Try bits for the first time | [Your first build](TUTORIAL.md) |
| Build or use your community's software | [User Guide](USERGUIDE.md): [how bits works](USERGUIDE.md#how-bits-works), [install](USERGUIDE.md#2-installation--prerequisites), [quick start](USERGUIDE.md#3-quick-start) |
| Do one particular thing | [Find what you need](TASKS.md), then the [Cookbook](COOKBOOK.md) |
| Write or change a recipe | [Writing recipes](REFERENCE.md#12-writing-recipes), [recipe format](REFERENCE.md#17-recipe-format-reference) |
| Change bits itself | [Developing bits](DEVELOPING.md) |
| Look up a command or an option | [Command-line reference](REFERENCE.md#16-command-line-reference) |
| Publish to CVMFS, run nightly builds | [Working with bits](WORKFLOWS.md) |
| Get a short answer | [FAQ](FAQ.md) |
| Know what a word means | [Glossary](GLOSSARY.md) |
| Find the new name of an old command | [Renamed and removed](RENAMED.md) |

## Communities

Each community has a recipe repository with its own getting-started page:
[ALICE](https://github.com/bitsorg/alice.bits#readme),
[ATLAS](https://github.com/bitsorg/atlas.bits#readme),
[CMS](https://github.com/bitsorg/cms.bits#readme),
[Key4hep](https://github.com/bitsorg/key4hep.bits#readme),
[LHCb](https://github.com/bitsorg/lhcb.bits#readme),
[SHiP](https://github.com/bitsorg/ship.bits#readme) and
[the LCG stack](https://github.com/bitsorg/stacks.bits#readme).

The source is at [github.com/bitsorg/bits](https://github.com/bitsorg/bits).
