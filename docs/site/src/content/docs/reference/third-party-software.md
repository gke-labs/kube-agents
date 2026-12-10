---
title: Third-party software in the images
description: Where each kube-agents container image lists the operating system packages it contains, where the license files of its other third-party software are, and where the source code is published.
sidebar:
  order: 13
---

The kube-agents container images are built on third-party base images: Debian and distroless. Those base images contain operating system packages, some of them under licenses such as the GNU GPL and LGPL. This page lists, for each image, where its packages, their licenses and their source code are. It covers the packages the images' package managers installed (dpkg); runtimes and tools copied in as files, such as Node.js, Python and Envoy, are not in those package lists. [Software from outside the package manager](#software-from-outside-the-package-manager) lists where their license files are.

## Where each image lists its packages

| Images                                                                                                                                                                                                                                              | Base                                                                      | Package list in the image | License of each package              |
| --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------- | ------------------------- | ------------------------------------ |
| `a2a-worker`, `agent-sandbox`, `replay-proxy`, `persona-cluster`, `persona-tse`, `persona-fleet-audit`, `persona-helpers`, `persona-helpers-cluster`, `persona-project-planner`, `pubsub-platform`, `gke-stockout-investigator`, `credential-proxy` | Debian (directly, or through `node` or `python` slim images)              | `/var/lib/dpkg/status`    | `/usr/share/doc/<package>/copyright` |
| `platform-agent`                                                                                                                                                                                                                                    | Debian, through the Hermes agent base image (`nousresearch/hermes-agent`) | `/var/lib/dpkg/status`    | `/usr/share/doc/<package>/copyright` |
| `a2a-gateway`, `a2a-dispatcher`, `a2a-tools`, `a2a-verifier`, `a2a-authcallout`, `a2a-teams-inbound`, `web-console`, `hermes-bridge`, `k8s-operator`, `kube-proxy`, `k8s-api-proxy`                                                                 | distroless static (`gcr.io/distroless/static`)                            | `/var/lib/dpkg/status.d/` | `/usr/share/doc/<package>/copyright` |

Each image names its Debian release in `/usr/lib/os-release`.

The row for `platform-agent` describes an image built on the Hermes agent base image.

In `platform-agent`, Node.js is not from Debian and not from the Hermes image. It is the release binary from nodejs.org at `/usr/local/bin/node` and is not in the package list. Its license text is at `/usr/share/licenses/node/LICENSE`.

`credential-proxy` also has software from outside Debian. `google-cloud-cli` and `google-cloud-cli-gke-gcloud-auth-plugin` come from the Google Cloud package repository (packages.cloud.google.com), and `gh` comes from its project's releases as a package; these three appear in its package list with their own maintainers. The `gh` package has no `copyright` file: the license of `gh` is at `/usr/share/licenses/gh/LICENSE`. `kubectl` is the release binary from dl.k8s.io at `/usr/local/bin/kubectl` and is not in the package list. Its Python packages are in `/usr/local/lib/python3.<minor>/site-packages`, where `<minor>` is the minor version of the Python in the image. Envoy is a file copied from the `envoyproxy/envoy` image to `/usr/local/bin/envoy`.

`agent-sandbox` also has tools from outside Debian. `kubectl`, `helm`, `yq`, `leeway` and `tofu` are release binaries of their projects. They are not in the package list.

## Software from outside the package manager

Some images install software that is not a Debian package. The image build puts the license and notice files of that software into the image. The table gives the path for each. Root owns each file under `/usr/share/licenses`, and any user can read it.

| Software                                  | Images                                              | License and notice files in the image                           |
| ----------------------------------------- | --------------------------------------------------- | --------------------------------------------------------------- |
| Python packages from PyPI                 | `replay-proxy`, `agent-sandbox`, `credential-proxy` | `/usr/share/licenses/python-packages/<distribution>-<version>/` |
| Python, from the `python` base image      | `replay-proxy`, `agent-sandbox`, `credential-proxy` | `/usr/local/lib/python3.<minor>/LICENSE.txt`                    |
| `kubectl`                                 | `agent-sandbox`, `credential-proxy`                 | `/usr/share/licenses/kubectl/`                                  |
| `helm`, `yq`, `leeway`, `tofu` (OpenTofu) | `agent-sandbox`                                     | `/usr/share/licenses/<tool>/LICENSE`                            |
| `gh`                                      | `credential-proxy`                                  | `/usr/share/licenses/gh/LICENSE`                                |
| Envoy                                     | `credential-proxy`                                  | `/usr/share/licenses/envoy/`                                    |

The `<minor>` in the path of the Python license is the minor version of the Python in the image: `python3 --version` prints it.

Each directory under `python-packages` holds the files that the installed distribution carries in its own metadata. The build fails when a distribution has no license text.

The `kubectl` directory holds the `LICENSES` tree of the Kubernetes release: the license of Kubernetes, and under `vendor/` and `third_party/` the license of each module that Kubernetes includes. For `helm`, `yq`, `leeway`, `tofu`, `gh` and Envoy, the image has the license of the project itself, and for Envoy its `NOTICE` file too. Those projects do not publish the license files of the modules and libraries that their binaries include. The same applies to a Python package that includes compiled libraries: the image has the files that the package carries.

The Google Cloud CLI packages in `credential-proxy` are Debian packages from Google. Each has a `copyright` file like the other packages in the package list.

## Where the source code is

- **Debian packages:** the current version of each package's source is at <https://sources.debian.org>. Versions it no longer carries, as an older image may contain, are in the snapshot archive at <https://snapshot.debian.org>. Use the package names and versions from the image's package list above.
- **Packages from outside Debian** (in `credential-proxy`): the Google Cloud CLI packages are published by Google (<https://cloud.google.com/sdk>), `kubectl`'s source is at <https://github.com/kubernetes/kubernetes>, `gh`'s at <https://github.com/cli/cli>, and Envoy's at <https://github.com/envoyproxy/envoy>.
- **Tools in `agent-sandbox`:** `kubectl`'s source is at <https://github.com/kubernetes/kubernetes>, `helm`'s at <https://github.com/helm/helm>, `yq`'s at <https://github.com/mikefarah/yq>, `leeway`'s at <https://github.com/go-steer/leeway>, and OpenTofu's at <https://github.com/opentofu/opentofu>. Each is at the tag of the version that the tool prints.
- **Python packages:** the source of each package is on PyPI (<https://pypi.org>), or in the repository that its PyPI page names. Use the name and the version of its directory under `/usr/share/licenses/python-packages/`.
- **Node.js** (in `platform-agent`): the source of each release is at <https://github.com/nodejs/node>, under the tag of the version that `node --version` prints.
- **distroless:** the base image's build definitions are at <https://github.com/GoogleContainerTools/distroless>. Its few packages are Debian packages, with source in the Debian archives above.
- **kube-agents itself:** the source of every image's own code is this repository, <https://github.com/gke-labs/kube-agents>, at the commit an image is tagged with.

## Reading an image's package list

To see the packages in an image without running it, export its filesystem and read the list. For example, for a Debian-based image:

```bash
crane export ghcr.io/gke-labs/kube-agents/a2a-worker:<tag> - | tar -xO var/lib/dpkg/status | grep -E '^(Package|Version|Source):'
```

For a distroless image, read the files under `var/lib/dpkg/status.d/` instead.
