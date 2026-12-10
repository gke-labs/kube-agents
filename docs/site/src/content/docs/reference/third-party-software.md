---
title: Third-party software in the images
description: Where each kube-agents container image lists the operating system packages it contains, where their licenses are, and where their source code is published.
sidebar:
  order: 13
---

The kube-agents container images are built on third-party base images: Debian and distroless. Those base images contain operating system packages, some of them under licenses such as the GNU GPL and LGPL. This page lists, for each image, where its packages, their licenses and their source code are. It covers the packages the images' package managers installed (dpkg); runtimes and tools copied in as files, such as Node.js, Python and Envoy, are not in those package lists.

## Where each image lists its packages

| Images                                                                                                                                                                                                                                                              | Base                                                                      | Package list in the image | License of each package              |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------- | ------------------------- | ------------------------------------ |
| `a2a-worker`, `agent-sandbox`, `replay-proxy`, `persona-cluster`, `persona-tse`, `persona-fleet-audit`, `persona-helpers`, `persona-helpers-cluster`, `persona-project-planner`, `tools-leeway`, `pubsub-platform`, `gke-stockout-investigator`, `credential-proxy` | Debian (directly, or through `node` or `python` slim images)              | `/var/lib/dpkg/status`    | `/usr/share/doc/<package>/copyright` |
| `platform-agent`                                                                                                                                                                                                                                                    | Debian, through the Hermes agent base image (`nousresearch/hermes-agent`) | `/var/lib/dpkg/status`    | `/usr/share/doc/<package>/copyright` |
| `a2a-gateway`, `a2a-dispatcher`, `a2a-tools`, `a2a-verifier`, `a2a-authcallout`, `a2a-teams-inbound`, `web-console`, `hermes-bridge`, `k8s-operator`, `kube-proxy`, `k8s-api-proxy`                                                                                 | distroless static (`gcr.io/distroless/static`)                            | `/var/lib/dpkg/status.d/` | `/usr/share/doc/<package>/copyright` |

Each image names its Debian release in `/usr/lib/os-release`.

The row for `platform-agent` describes an image built on the Hermes agent base image.

In `platform-agent`, Node.js is not from Debian and not from the Hermes image. It is the release binary from nodejs.org at `/usr/local/bin/node` and is not in the package list. Its license text is at `/usr/share/licenses/node/LICENSE`.

`credential-proxy` also has software from outside Debian. `google-cloud-cli` and `google-cloud-cli-gke-gcloud-auth-plugin` come from the Google Cloud package repository (packages.cloud.google.com), and `gh` comes from its project's releases as a package; these three appear in its package list with their own maintainers. `kubectl` is the release binary from dl.k8s.io at `/usr/local/bin/kubectl` and is not in the package list. Its Python packages are in `/usr/local/lib/python3.14/site-packages`, each with its own license metadata.

`tools-leeway` also carries the `leeway` binary from go-steer/leeway's releases, which isn't a Debian package. Its license (Apache-2.0) is at `/files/share/licenses/leeway/LICENSE`, and its source is at the release's tag in the go-steer/leeway repository. The licenses and NOTICE files of the Go modules built into it, and Go's own, are under `/files/share/licenses/leeway/third_party/`.

## Where the source code is

- **Debian packages:** the current version of each package's source is at <https://sources.debian.org>. Versions it no longer carries, as an older image may contain, are in the snapshot archive at <https://snapshot.debian.org>. Use the package names and versions from the image's package list above.
- **Packages from outside Debian** (in `credential-proxy`): the Google Cloud CLI packages are published by Google (<https://cloud.google.com/sdk>), `kubectl`'s source is at <https://github.com/kubernetes/kubernetes>, and `gh`'s at <https://github.com/cli/cli>.
- **Node.js** (in `platform-agent`): the source of each release is at <https://github.com/nodejs/node>, under the tag of the version that `node --version` prints.
- **distroless:** the base image's build definitions are at <https://github.com/GoogleContainerTools/distroless>. Its few packages are Debian packages, with source in the Debian archives above.
- **kube-agents itself:** the source of every image's own code is this repository, <https://github.com/gke-labs/kube-agents>, at the commit an image is tagged with.

## Reading an image's package list

To see the packages in an image without running it, export its filesystem and read the list. For example, for a Debian-based image:

```bash
crane export ghcr.io/gke-labs/kube-agents/a2a-worker:<tag> - | tar -xO var/lib/dpkg/status | grep -E '^(Package|Version|Source):'
```

For a distroless image, read the files under `var/lib/dpkg/status.d/` instead.
