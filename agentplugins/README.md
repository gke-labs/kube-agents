# Agent plugins

Optional capabilities that ship **outside** the agent image. Each directory here is one
plugin: a Helm chart that creates an `AgentPlugin` custom resource, and an OCI image
holding the code the agent loads. The operator mounts the image and enables the plugin in
the profile the CR names; nothing in `deploy/` or `agents/` has to change to add one.

| Plugin                                                    | What it adds                                                                                                     |
| --------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| [`pubsub-platform`](pubsub-platform/)                     | A Pub/Sub ingress adapter: turns filtered Cloud Logging alerts into agent work                                   |
| [`gke-stockout-investigator`](gke-stockout-investigator/) | A skill that diagnoses GKE scale-up failures and proposes a GitOps remediation PR or chat-only diagnostic report |

The two are usually installed together — the investigator's alerts arrive through the
adapter — but neither requires the other.

## Installing

Plugins can be deployed in two ways:

1. **Declaratively via Terraform + Helm (Recommended)**:
   Set `enable_pubsub_platform = true` and `enable_stockout_investigator = true` in `terraform.tfvars` (or pass `--enable-pubsub-platform` and `--enable-stockout-investigator` to root `install.sh`). The main `kube-agents` Helm chart renders the `AgentPlugin` custom resources and Terraform provisions any supporting GCP resources (Pub/Sub topics, subscriptions, and logging sinks).

   > **Note on migrating from standalone installs:** If a plugin was previously installed via its standalone `install.sh` script, uninstall the standalone Helm release before enabling it in Terraform (`helm uninstall pubsubplatform -n <namespace>`, `helm uninstall gkestockoutinvestigator -n <namespace>`). Helm enforces resource ownership and rejects the upgrade if an existing release owns the `AgentPlugin`.

2. **Standalone via `install.sh` (Developer workflows)**:
   Each plugin directory carries an `install.sh` for developer iteration and dynamic attachment to existing clusters. It provisions necessary cloud resources via `gcloud`, builds and pushes a local OCI image, and deploys the plugin's standalone sub-chart. If the plugin is already managed by the main `kube-agents` release, the installer detects it and exits cleanly without conflicting.

See the plugin's own README for detailed parameters.

Before it provisions anything, an installer settles its image reference, checks its
builder, creates the registry repository if it is missing and confirms it can get a
credential for it — so anything you have to leave the terminal to fix costs you nothing to
fix. Confirms, not stores: the login that writes a token to `~/.docker/config.json` waits
until the push, so a run that fails partway leaves no credential behind. The one failure
that cannot be brought forward is push _permission_, which nothing short of a push
establishes. Everything after that point is idempotent.

## Images

A plugin image is built on `debian:trixie-slim` (pinned by immutable multi-arch digest in `images.json`),
with that base's Debian packages upgraded and then a COPY of the plugin files. On clusters where native `ImageVolumeSource`
is unsupported (such as GKE Autopilot, where GKE Warden restricts raw image volume mounts) a staging init container
copies the files into the agent pod. It runs the `stage` copier of the operator image, which needs nothing from the
plugin image. The Debian base provides the userland (`/bin/sh`, `cp`, `ls`) for the shell script that an operator
before the copier runs there, and that a newer operator runs when it could not read its own image digest at startup. The
builder (Docker, or crane appending the plugin directory layer onto `debian:trixie-slim` to create a
dual-layer image) is driven locally by [`lib/plugin_image.sh`](lib/plugin_image.sh) — shared by both
installers. Nothing here submits a Cloud Build: that needs the API, the billing and a credential
Cloud Build will accept for quota, none of which a laptop reliably has, and the installers have to
work there. A Docker build of a plugin image has to reach the Debian archive, and fails if it
cannot; a crane build reads the registry alone.

The two builders ship the same plugin files, and not the same Debian packages. The upgrade is
a `RUN` in the `Dockerfile`, which takes the security updates Debian has published since the
pinned base was built. Docker runs it, without its build cache, so the packages are those of
the day of the build. crane cannot run a command: its image is the plugin layer on the base as
pinned, and the installer prints a note that says so. Docker runs the `RUN` on
`TARGET_PLATFORM`, so a platform that is not the build machine's needs emulation (binfmt and
QEMU) under Docker; crane runs nothing and only stamps the platform on the image. The plugin
loads the same from either; the difference is what an image scanner reports. The content tag
does not record the builder,
and a content tag that is already published is not rebuilt, so the first builder to publish a
tag decides which image it names. To replace a crane-built image with a Docker-built one, set
`IMAGE_BUILDER=docker` and a new `PLUGIN_IMAGE_TAG`, and repeat both on each later install: an
install without them goes back to the content tag and the image it names. A published image
also keeps the packages of its build day until the plugin's source changes. The release images
are built when their commit lands on `main`, and a release retags them without a rebuild; a
locally built one is rebuilt only when its source changes.

| Variable           | Default                                                    | What it changes                                       |
| ------------------ | ---------------------------------------------------------- | ----------------------------------------------------- |
| `PLUGIN_IMAGE`     | unset                                                      | Install this exact reference; skip the build          |
| `IMAGE_BUILDER`    | `auto` — `docker` when a daemon answers, otherwise `crane` | How the image is produced; only `docker` upgrades     |
| `CRANE_BIN`        | `crane`                                                    | Where crane lives                                     |
| `TARGET_PLATFORM`  | `linux/amd64`                                              | The image's platform; Docker may need emulation       |
| `AR_LOCATION`      | the agent image's, else `$REGION`, else `us-central1`      | Artifact Registry location                            |
| `AR_PROJECT`       | the agent image's, else the install project                | Artifact Registry project                             |
| `AR_REPOSITORY`    | the agent image's, else `kube-agents`                      | Artifact Registry repository (created if absent)      |
| `PLUGIN_IMAGE_TAG` | a 12-character digest of the source and the build          | The tag published; rebuilt but not rolled — see below |

`AR_LOCATION`, `AR_PROJECT` and `AR_REPOSITORY` each pin one part of the reference and
switch discovery off for that part alone. `REGION` and `GCP_ARTIFACT_REGISTRY_REPO_NAME` —
the variables the installer records in `install.env` and the dev tooling saves into its own
state file, and the last fallbacks for
the location and the repository — are deliberately not pins: one left in your shell by
`dev_rebuild_agent.sh` must not outrank the registry the agent is demonstrably being pulled
from.

What the image leaves out is the plugin's `.dockerignore`, read once and applied to the
content tag, to `docker build` and to the crane layer alike. It is the only place to write
an exclusion: a builder that had its own list could ship a different set of files under a
tag that claims otherwise, and since a published tag is never rebuilt, whichever builder
got there first would define that image for good. Keeping one reader means keeping to the
patterns it implements — `**/name`, anchored paths, `*` and `?` within a path segment — and
it refuses a `.dockerignore` that uses anything else (`!` re-includes, a `**` anywhere but
the front) rather than matching it differently from Docker.

A source tree may hold only regular files and directories, and an installer refuses one
that does not. A symlink is the case worth naming: it lands in the layer but not in the
digest, so re-pointing one would change the image without changing the tag — and the two
builders do not agree on what it becomes in the first place.

Two defaults are load-bearing:

- **Artifact Registry, not `gcr.io`.** Container Registry is deprecated and its hosts are
  being turned down. Which Artifact Registry is read off the agent's own image on the
  `PlatformAgent`, rather than guessed: nothing in this repository grants
  `artifactregistry.reader`, so whether the kubelet can pull a plugin image depends on how
  the fleet scoped that role, and the agent's image is the one reference it is already
  known to pull. Publishing beside it needs no new grant; publishing anywhere else may. So
  the whole reference is copied — location, project and repository — and not just the part
  that is convenient: taking the repository from the agent but the project from the install
  would name a repository that satisfies none of the above and most likely does not exist.
  Where that lands the images in a different project from the rest of the install, the
  installer says so. If it has to create a repository it says that too, because a new one
  has no reader binding of its own.

  There is only something to copy when the agent runs from Artifact Registry, which is the
  dev-rebuild path but not the chart's default: `charts/kube-agents` defaults the agent
  to `ghcr.io/gke-labs/kube-agents/platform-agent`, and an agent pulled from ghcr.io says
  nothing about where a plugin image should go. Neither does one installed from the
  project's published release repository in Artifact Registry, which an install cannot
  push to: the installer says so and does not copy it. The fallbacks then apply — `$REGION` or
  `us-central1`, `$GCP_ARTIFACT_REGISTRY_REPO_NAME` or `kube-agents`, the install project —
  and that is a guess, so the repository it names may be one the installer has to create.
  This is the case the reader-binding note above is printed for. Set `AR_LOCATION`,
  `AR_PROJECT` and `AR_REPOSITORY` to publish somewhere the nodes are known to be able to
  pull from.

- **A content tag, not `latest`.** With a fixed tag the second install renders a
  byte-identical `AgentPlugin`, so the operator sees no change, never rolls the pod, and
  the edited skill stays unpublished on a deployment that reports healthy. Tagging by
  content makes the CR change exactly when the image did — and re-running the installer
  with nothing changed still republishes nothing. The digest covers how the image is built
  as well as what goes in it — the plugin's `Dockerfile` and `.dockerignore` are hashed
  alongside the source tree — because a published tag is never rebuilt: were the build
  alone to change, every image already published would keep the old behaviour forever.
  `PLUGIN_IMAGE_TAG` opts out of all of this, and it opts out of the safety with it. A tag
  you chose is no evidence of what is behind it, so the installer never skips the build for
  one — it rebuilds and overwrites on every install. That republishes the bytes; it does
  not deliver them. The `AgentPlugin` still renders byte-identical, so the operator still
  sees no change and the pod still never rolls, and `spec.imagePullPolicy` defaults to
  `IfNotPresent`, so even a pod that did roll would mount the copy the node already has
  under that tag. Pin a tag only where something else moves it — a per-build tag from CI,
  or your own `imagePullPolicy: Always` — and reach for `PLUGIN_IMAGE` rather than
  `PLUGIN_IMAGE_TAG` when what you want is to install an image that already exists.

## Testing

| Kind             | Where                                  | Needs a cluster |
| ---------------- | -------------------------------------- | --------------- |
| Unit             | `<plugin>/tests/test_*.py`             | no              |
| Shared library   | `lib/tests/test_plugin_image.py`       | no              |
| Live deployment  | `<plugin>/tests/*_e2e_test.py`         | yes             |
| Manual scenarios | `gke-stockout-investigator/scenarios/` | yes             |

The shared-library suite shells out to bash and covers the parts of
[`lib/plugin_image.sh`](lib/plugin_image.sh) whose failures are silent: the `.dockerignore`
matcher, the content tag moving when it should and standing still when it should not, and
the registry discovery. It lives under `lib/tests/` so the same CI loop that discovers
`<plugin>/tests/` picks it up.

A live-deployment test installs what it tests by running the plugins' own `install.sh`
first, so what it exercises is the chart in this repository rather than whatever happens
to be deployed on the cluster; `SKIP_INSTALL=true` reuses the existing deployment.

CI runs the unit tests only, through `make test-python` (`python-tests.yml`), one discovery
pass per test file, rooted at the plugin's `tests/` directory; the rest are run by hand against
a deployment.

## Adding a plugin

A plugin is a chart plus an image, so the minimum is `Chart.yaml`, a `templates/` that
renders an `AgentPlugin`, a `Dockerfile` over the files the agent loads, and an
`install.sh`. Two things are worth copying from the existing pair rather than rediscovering:

- **`metadata.name` is `^[a-z][a-z0-9]*$`.** It is the Helm release, the CR name, the mount
  directory _and_ the Python module Hermes imports, so hyphens are rejected — the chart
  directory may be hyphenated, the release cannot be.
- **Where a plugin is installed decides whether its skills resolve.** A plugin with
  `spec.targetProfile` is loaded only by that profile; a skill it registers is addressed as
  `<plugin>:<skill>` and does not resolve anywhere else. See
  [the AgentPlugin CRD reference](../docs/site/src/content/docs/operator/agentplugin-crd.md).
- **`make images-check` fences the `Dockerfile`.** After comment and blank lines it must be
  exactly three lines: `FROM <the debian reference images.json pins>`, the upgrade `RUN` copied
  byte for byte from an existing plugin (`DEBIAN_UPGRADE_RUN` in the script), and
  `COPY <src> /`. `hack/check-image-inventory.sh` needs a `check_literal_from` line for it
  beside the existing two, naming the inventory entry and the `COPY` source. The check fails,
  naming the file, for a plugin `Dockerfile` that has no such line.
