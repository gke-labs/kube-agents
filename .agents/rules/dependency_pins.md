---
# Claude Code loads this rule only beside files matching `paths`; Antigravity uses `trigger` and `description`.
paths:
  - "**/go.mod"
  - "**/*requirements*.txt"
  - "**/*requirements*.in"
  - "**/pyproject.toml"
  - "**/package.json"
  - "images.json"
  - "**/Dockerfile*"
  - ".github/workflows/**"
  - ".github/dependabot.yml"
  - "**/versions.tf"
  - "**/Chart.yaml"
trigger: model_decision
description: "New version pins are current. A dependency, tool, image or GitHub Action that a pull request introduces is the latest stable release, with named exceptions, and the pull request records how that was checked."
---

# A pin you add is current

[`AGENTS.md`](../../AGENTS.md) states the rule under Engineering Rules. This file holds what counts
as a new pin, what "current" means, the exceptions, and what the pull request records.

A pin copied from memory, from another repository, or from an old lockfile is months old on the day
it merges. Dependabot then opens the bump, and a second pull request pays for review, CI and a merge
queue slot that the first one could have saved. Three shapes this has taken here:

- A new tool module whose one direct requirement was the latest release, and whose indirect
  requirements were sixteen months old. Go selects the minimum version each requirement asks for, so
  a tool that last released a year ago brings a year-old graph. A security alert on one of those
  versions opened one minute after the merge.
- A direct `require` two patch releases behind, with three published advisories.
- A GitHub Action pinned to the commit of a release that had a successor for six months.

## What is a new pin

A version this pull request introduces: a dependency, a tool, a container image, a GitHub Action,
a Terraform provider held to one version or a Helm chart dependency whose name the manifest did not
have at the base.
The rule binds the lines you add.

Not a new pin:

- A pin the pull request sits beside and does not add.
- The target of a bump. A pull request that moves an existing pin states its target in its title.
- A pin moved from one file to another at the same version, for example from an install command to
  a lockfile. Say that in the record.
- A second use of a GitHub Action or image the tree already pins. Use the commit the tree uses.
- An indirect version the resolver adds to a manifest that exists at the base, and a workflow or
  action of this repository.
- A lower bound, such as a Terraform `required_providers` range: the exception under "What is
  current" says why. The report lists a lower bound that it reads with the status `floor`; the
  record can hold that line, and a record without it is complete.

## What is current

The latest stable release on the day the pull request opens. Releases marked alpha, beta or
release candidate do not count. Five exceptions:

- **Cooldown.** Dependabot waits `cooldown.default-days` (`.github/dependabot.yml`) before it
  proposes a release. A release younger than that is permitted and not required: the newest release
  older than the cooldown is current.
- **Compatibility.** A pin held below the latest for a reason carries the reason in a comment beside
  the pin: what breaks above it, and what lifts the hold. Where the manifest takes no comment
  (`package.json`, `images.json`), the reason goes in the nearest file that does: the Dockerfile,
  the test that holds the pin, or the `ignore` entry in `.github/dependabot.yml`. An `images.json`
  entry that stays on its release line states the reason in its `lineHeld` field, which the weekly
  pin report reads. A hold that Dependabot would undo also needs that `ignore` entry.
- **Versions a resolver selected.** In a manifest that exists at the base, leave the indirect
  versions the resolver adds for your new requirement; the weekly grouped update moves them. The
  module of a `tool` directive you add is your pin, although Go marks it `// indirect`. Do not copy
  a lockfile or a `go.sum` from elsewhere: resolve in this tree.
- **The `go` and `toolchain` lines of a new `go.mod`** match the other modules of the tree, not the
  latest Go release. `make images-check` compares only the `go` line, and only with the Go builder
  of a Dockerfile that has a `check_go_directive` call for that module in
  `hack/check-image-inventory.sh`. `tests/test_go_toolchain_floor.py` holds every module to the same
  selected Go (its `toolchain` line, or its `go` line where it has none), at or above the floor that
  test names, with no `toolchain` line older than its `go` line.
- **A lower bound is not a pin.** A constraint that names the oldest version that works leaves the
  version to the resolver or to the user of the module: a Terraform `required_version` or
  `required_providers` range (`>= 6.11, < 8.0`, `~> 1.5`), a `>=` or `~=` in a `pyproject.toml` or a
  requirements file, a `^` or `~` range in a `package.json`. Set the bound to what the code needs;
  the `terraform-floor` job tests the low end on purpose. The lockfile beside a lower bound holds
  the pin, and a new lockfile is resolved in this tree.

A new manifest has no base, so its whole graph is new. Upgrade it once before the first commit:

```bash
# A new Go module. `tool` selects the tool requirements; use ./... for a library or a binary.
go get -u tool
go mod tidy

# A new package.json: install by name, without a version, and commit the lockfile it writes.
npm install <package>

# A new hashed requirements file: the compile command in the header of its .in file, with --upgrade.
```

A pin by commit or digest (a GitHub Action, an image) is the commit or digest of that latest
release, with the release in the comment
([`github_actions.md`](github_actions.md#pin-github-actions-to-a-full-commit-sha)). A new image also
follows the `images.json` steps in
[`docs/pull-request-workflow.md`](../../docs/pull-request-workflow.md#local-validation-before-committing).

## What the pull request records

Under **Testing**, the output of the report, or "New pins: none":

```bash
make new-pins LATEST=1
```

`scripts/check_new_pins.py` reads the range from the merge base with `upstream/main` to the working
tree; it uses `origin/main` when that ref is absent, and `BASE=<ref>` names another. It lists each
pin whose name the base did not have, and with `LATEST=1` it asks the registry for the latest stable
release and applies the cooldown. Each line has one status:

- `current`, `cooldown` and `floor` need no reason. `cooldown` says that the only newer release is
  younger than the cooldown. `floor` says that the line is a lower bound, and the report asks no
  registry about it.
- `behind` is fixed, or the record names the exception beside it.
- `ahead` and `not checked` get one sentence from you.

The report reads Go modules, pip requirements, `package.json` and GitHub Actions. It lists new
images without a registry read. It does not read:

- Terraform providers held to one version, and Helm chart dependencies;
- lockfiles (`package-lock.json`, `go.sum`);
- `uses: docker://` and the `container.image` of a workflow;
- a second tag of an image repository that `images.json` already has;
- a version in a Dockerfile `ARG`, a Makefile, a script or an install command.

For those, add a line by hand: the pin, the latest release, and the command or page that showed it.
A newer major version of a Go module has another module path, so the report cannot show it; check
the module's repository.

The report compares one file with itself at the base. It lists the `FROM` line of a new Dockerfile
and each pin of a renamed manifest, although the tree already has the pin. The record says so.

## Who checks it

The report is not a CI check. A registry that does not answer must not turn a pull request red.

A reviewer reads the record against the diff: each added pin has a line, and each line shows the
version the diff pins. A reviewer with a shell runs the report again. A reviewer without one, the
automated review included, cannot read a registry and does not state a latest version from memory.
It holds the pull request to what the tree and the body show:

- the diff adds a pin and **Testing** has no record for it;
- the record names another version than the diff pins;
- the record shows `behind` and names no exception;
- a new `go.mod` whose `go` or `toolchain` line differs from the other modules;
- a new pin older than the version another manifest of the tree pins for the same dependency.

Each of these is a MEDIUM finding, 🟠 Medium in the automated review, so a first review does not go
green on it: the next pull request pays for a stale pin.
