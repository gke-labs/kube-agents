---
title: Third-party software in the images
description: Where each kube-agents container image lists the operating system packages it contains, where their licenses are, and where their source code is published.
sidebar:
  order: 13
---

The kube-agents container images are built on third-party base images: Debian and distroless. Those base images contain operating system packages, some of them under licenses such as the GNU GPL and LGPL. This page lists, for each image, where its packages, their licenses and their source code are.

## Where each image lists its packages

| Images                                                                                                                                                 | Base                                                                      | Package list in the image | License of each package              |
| ------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------- | ------------------------- | ------------------------------------ |
| `a2a-worker`, `agent-sandbox`, `replay-proxy`, `persona-cluster`, `persona-tse`, `persona-fleet-audit`, `pubsub-platform`, `gke-stockout-investigator` | Debian (directly, or through `node` or `python` slim images)              | `/var/lib/dpkg/status`    | `/usr/share/doc/<package>/copyright` |
| `platform-agent`, `credential-proxy`, `hermes-bridge`                                                                                                  | Debian, through the Hermes agent base image (`nousresearch/hermes-agent`) | `/var/lib/dpkg/status`    | `/usr/share/doc/<package>/copyright` |
| `a2a-gateway`, `a2a-dispatcher`, `a2a-console`, `a2a-verifier`, `a2a-authcallout`, `a2a-teams-inbound`, `web-console`, `k8s-operator`, `kube-proxy`    | distroless static (`gcr.io/distroless/static`)                            | `/var/lib/dpkg/status.d/` | `/usr/share/doc/<package>/copyright` |

Each Debian-based image names its Debian release in `/etc/os-release`.

The rows for `platform-agent`, `credential-proxy` and `hermes-bridge` cover the packages that come from the Hermes agent base image. They go away when those images stop being built on it.

## Where the source code is

- **Debian packages:** the source of every package, at the version an image contains, is in the Debian archive at <https://sources.debian.org>. Earlier versions are in the snapshot archive at <https://snapshot.debian.org>. Use the package names and versions from the image's package list above.
- **distroless:** the base image's build definitions are at <https://github.com/GoogleContainerTools/distroless>. Its few packages are Debian packages, with source in the Debian archives above.
- **kube-agents itself:** the source of every image's own code is this repository, <https://github.com/gke-labs/kube-agents>, at the commit an image is tagged with.

## Reading an image's package list

To see the packages in an image without running it, export its filesystem and read the list. For example, for a Debian-based image:

```bash
crane export ghcr.io/gke-labs/kube-agents/a2a-worker:<tag> - | tar -xO var/lib/dpkg/status | grep -E '^(Package|Version|Source):'
```

For a distroless image, read the files under `var/lib/dpkg/status.d/` instead.
