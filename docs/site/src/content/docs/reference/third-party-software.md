---
title: Third-party software in the images
description: Where each kube-agents container image lists the operating system packages it contains, where the license files of its other third-party software are, and where the source code is published.
sidebar:
  order: 13
---

The kube-agents container images are built on third-party base images: Debian and distroless. Those base images contain operating system packages, some of them under licenses such as the GNU GPL and LGPL. This page lists, for each image, where its packages, their licenses and their source code are. It covers the packages the images' package managers installed (dpkg); runtimes and tools copied in as files, such as Node.js, Python and Envoy, are not in those package lists. [Software from outside the package manager](#software-from-outside-the-package-manager) lists where their license files are.

## Where each image lists its packages

| Images                                                                                                                                                                                                                                                                                                                                                                                       | Base                                                                      | Package list in the image | License of each package              |
| -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------- | ------------------------- | ------------------------------------ |
| `a2a-worker`, `agent-sandbox`, `replay-proxy`, `credential-proxy`                                                                                                                                                                                                                                                                                                                            | Debian (directly, or through `node` or `python` slim images)              | `/var/lib/dpkg/status`    | `/usr/share/doc/<package>/copyright` |
| `platform-agent`                                                                                                                                                                                                                                                                                                                                                                             | Debian, through the Hermes agent base image (`nousresearch/hermes-agent`) | `/var/lib/dpkg/status`    | `/usr/share/doc/<package>/copyright` |
| `a2a-gateway`, `a2a-dispatcher`, `a2a-tools`, `a2a-verifier`, `a2a-authcallout`, `a2a-teams-inbound`, `web-console`, `hermes-bridge`, `k8s-operator`, `kube-proxy`, `k8s-api-proxy`, `github-token-minter`, `persona-cluster`, `persona-tse`, `persona-fleet-audit`, `persona-helpers`, `persona-helpers-cluster`, `persona-project-planner`, `pubsub-platform`, `gke-stockout-investigator` | distroless static (`gcr.io/distroless/static`)                            | `/var/lib/dpkg/status.d/` | `/usr/share/doc/<package>/copyright` |

Each image names its Debian release in `/usr/lib/os-release`.

The row for `platform-agent` describes an image built on the Hermes agent base image.

In `platform-agent`, Node.js is not from Debian and not from the Hermes image. It is the release binary from nodejs.org at `/usr/local/bin/node` and is not in the package list. Its license text is at `/usr/share/licenses/node/LICENSE`. `uv` is the release binary of its project at `/usr/local/bin/uv`.

`credential-proxy` also has software from outside Debian. `google-cloud-cli` and `google-cloud-cli-gke-gcloud-auth-plugin` come from the Google Cloud package repository (packages.cloud.google.com); both appear in its package list with their own maintainers. The build compiles `gh` from release source and places it at `/usr/bin/gh`, outside the package list. Its license and transitive Go module notices live under `/usr/share/licenses/gh/`, and its MPL-2.0 dependency source archive lives under `/usr/share/src/gh/`. `kubectl` is the release binary from dl.k8s.io at `/usr/local/bin/kubectl` and is not in the package list. Its Python packages are in `/usr/local/lib/python3.<minor>/site-packages`, where `<minor>` is the minor version of Python in the image. Envoy is copied from `envoyproxy/envoy` to `/usr/local/bin/envoy`.

`agent-sandbox` also has tools from outside Debian. `kubectl` is the release binary from dl.k8s.io. The image build compiles `yq`, `helm`, `leeway` and `tofu` from the source of their releases. They are not in the package list.

`a2a-worker` also has `kubectl`: the release binary from dl.k8s.io at `/usr/local/libexec/kubectl`. It is not in the package list.

`github-token-minter` has one program, `/minty`. The image build compiles it from the source of `abcxyz/github-token-minter` at an upstream tag, with newer versions of the Go modules it links than upstream's own build has. It is not in the package list.

## Software from outside the package manager

Some images install software that is not a Debian package. The image build puts the license and notice files of that software into the image. The table gives the path for each. Root owns each file under `/usr/share/licenses` and `/usr/share/src`, and any user can read it.

| Software                                             | Images                                                                | License and notice files in the image                                                         |
| ---------------------------------------------------- | --------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- |
| Python packages from PyPI                            | `replay-proxy`, `agent-sandbox`, `credential-proxy`, `platform-agent` | `/usr/share/licenses/python-packages/<distribution>-<version>/`                               |
| Python, from the `python` base image                 | `replay-proxy`, `agent-sandbox`, `credential-proxy`                   | `/usr/local/lib/python3.<minor>/LICENSE.txt`                                                  |
| `kubectl`                                            | `a2a-worker`, `agent-sandbox`, `credential-proxy`                     | `/usr/share/licenses/kubectl/`                                                                |
| `helm`, `yq`, `leeway`, `tofu` (OpenTofu)            | `agent-sandbox`                                                       | `/usr/share/licenses/<tool>/LICENSE`, `/usr/share/licenses/<tool>/third_party/`               |
| `gh`                                                 | `credential-proxy`                                                    | `/usr/share/licenses/gh/`                                                                     |
| Envoy                                                | `credential-proxy`                                                    | `/usr/share/licenses/envoy/`                                                                  |
| Node.js                                              | `platform-agent`                                                      | `/usr/share/licenses/node/LICENSE`                                                            |
| `uv`                                                 | `platform-agent`                                                      | `/usr/share/licenses/uv/`                                                                     |
| npm packages of `mcp-remote`                         | `platform-agent`                                                      | `/usr/share/licenses/npm-packages/<package>@<version>/`                                       |
| Hermes agent, `mcp-remote`, the `hermes-otel` plugin | `platform-agent`                                                      | `/opt/hermes/LICENSE`, `/opt/mcp-remote/LICENSE`, `/opt/defaults/plugins/hermes_otel/LICENSE` |
| Go modules in the kube-agents binaries               | each image that has a kube-agents Go binary                           | `/usr/share/licenses/kube-agents/`                                                            |

The `<minor>` in the path of the Python license is the minor version of the Python in the image: `python3 --version` prints it.

Each directory under `python-packages` holds the files that the installed distribution carries in its own metadata. Each directory under `npm-packages` holds the files that the package carries in its own directory. The directory of an npm package with a scope has the scope above it: `npm-packages/@<scope>/<name>@<version>/`. A few distributions and packages carry no license text. For those, the directory holds the license file from the project's repository, or the package's README where that is the only file that states the license. The build fails when a distribution or a package has no license text and the build names no file for it.

In `platform-agent`, the Python packages are the packages of the Hermes agent's environment, and the Python interpreter is a Debian package. The npm packages are the packages that `mcp-remote` loads, and the packages that its build includes in its own files.

The `kubectl` directory holds the `LICENSES` tree of the Kubernetes release: the license of Kubernetes, and under `vendor/` and `third_party/` the license of each module that Kubernetes includes. For `gh`, `/usr/share/licenses/gh/` holds `LICENSE`, a `README`, and `third_party/` with the license and notice files of every Go module linked into `gh` plus Go itself; `/usr/share/src/gh/` bundles the verified module source archives for its MPL-2.0 dependencies (listed in `/usr/share/src/gh/README`).

For Envoy, `/usr/share/licenses/envoy/` holds `LICENSE`, `NOTICE`, a `README`, and `third_party/` for the runtime C++ libraries, API protos, and Rust standard library linked into the binary. Under `/usr/share/licenses/envoy/rust/`, it holds the external crates.io Rust crates resolved from Envoy's `Cargo.lock` for builtin dynamic-module extensions. `/usr/share/src/envoy/` holds a `README` (and any verified MPL-2.0 `.crate` source archives if an Envoy release links any).

For `uv`, `/usr/share/licenses/uv/` holds `LICENSE-APACHE`, `LICENSE-MIT`, a `README`, `third_party/` (the license and notice files of every external crates.io crate resolved for `uv`), and `workspace/` (third-party license files embedded inside reachable `uv` workspace crates). Where a published `.crate` archive omits its license text, the directory holds the upstream license file, README, or `Cargo.toml` manifest pinned in the build. `/usr/share/src/uv/` bundles the verified `.crate` source archives of `uv`'s MPL-2.0 crate dependencies.

The directory of `helm`, `yq`, `leeway` and `tofu` holds the license of the project in `LICENSE`, a `README`, and `third_party/`. `third_party/` has the license of each Go module that the binary of the tool includes, and the license of Go itself. It also has the other license and notice files that are beside the license in the module, such as `NOTICE`, `PATENTS`, `AUTHORS` or a second license file. The image build reads the list of modules and their versions from the binary, and it fails when a module has no license file. To read the same list, run `go version -m` on the binary.

The directory of `tofu` also holds `source/`: the source code of OpenTofu at the version of the binary, as the zip file of its Go module. OpenTofu has the Mozilla Public License 2.0. Beside the zip file, `build-module.tar.gz` has the `go.mod` and `go.sum` that the image build compiled OpenTofu with. That `go.mod` sets the version of each module in the binary. The `README` gives the module, its version, the checksum of the zip file, and the address of the tag upstream.

For a Python package that includes compiled libraries, the image has the files that the package carries.

The Hermes agent files in `platform-agent` include JavaScript that the Hermes build made: the dashboard (`/opt/hermes/hermes_cli/web_dist`) and the terminal interface (`/opt/hermes/ui-tui/dist`). Each includes npm packages. The Hermes build does not record which packages, so the image has no license files for them.

The three license files under `/opt` are where their projects put them. The user `hermes` owns the license of the `hermes-otel` plugin, and root owns the other two.

The `kube-agents` directory holds a `README`, the license of kube-agents in `LICENSE`, and `third_party/`. `third_party/` has the license of each Go module in the binaries, and the license of Go itself. In `platform-agent`, `credential-proxy`, `a2a-worker`, `kube-proxy`, `k8s-api-proxy` and `github-token-minter`, it also has the other license and notice files that are beside the license in the module, such as `NOTICE`, `PATENTS`, `AUTHORS` or a second license file. In the other images, a module has its license and its `NOTICE` file, and no other such file. `platform-agent` and `credential-proxy` have binaries from two Go modules of this repository. They have one such set for each module: `/usr/share/licenses/kube-agents/k8s-operator/` and `/usr/share/licenses/kube-agents/a2a/`.

The Google Cloud CLI packages in `credential-proxy` are Debian packages from Google. Each has a `copyright` file like the other packages in the package list.

## Where the source code is

- **Debian packages:** the current version of each package's source is at <https://sources.debian.org>. Versions it no longer carries, as an older image may contain, are in the snapshot archive at <https://snapshot.debian.org>. Use the package names and versions from the image's package list above.
- **Packages from outside Debian** (in `credential-proxy`): the Google Cloud CLI packages are published by Google (<https://cloud.google.com/sdk>), `kubectl`'s source is at <https://github.com/kubernetes/kubernetes>, `gh`'s at <https://github.com/cli/cli> (with its MPL-2.0 Go module source archive also bundled under `/usr/share/src/gh/`), and Envoy's at <https://github.com/envoyproxy/envoy>.
- **Tools in `agent-sandbox`:** `kubectl`'s source is at <https://github.com/kubernetes/kubernetes>, `helm`'s at <https://github.com/helm/helm>, `yq`'s at <https://github.com/mikefarah/yq>, `leeway`'s at <https://github.com/go-steer/leeway>, and OpenTofu's at <https://github.com/opentofu/opentofu>. Each is at the tag of the version that the tool prints. For OpenTofu, the image also has that source in `/usr/share/licenses/tofu/source/`. `a2a-worker` has the same `kubectl`.
- **minty** (in `github-token-minter`): the source is at <https://github.com/abcxyz/github-token-minter>, under the tag of the version that `minty -version` prints. The modules it links are in the Go build information of the binary, each with its version.
- **Python and npm packages:** the source of each Python package is on PyPI (<https://pypi.org>), or in the repository that its PyPI page names. The source of each npm package is in the npm registry (<https://www.npmjs.com>). Use the name and the version of the package's directory under `/usr/share/licenses/python-packages/` or `/usr/share/licenses/npm-packages/`.
- **Node.js** (in `platform-agent`): the source of each release is at <https://github.com/nodejs/node>, under the tag of the version that `node --version` prints.
- **`uv`** (in `platform-agent`): the source of each release is at <https://github.com/astral-sh/uv>, under the tag of the version that `uv --version` prints. The verified `.crate` source archives of its MPL-2.0 crate dependencies are also bundled inside the image under `/usr/share/src/uv/`.
- **distroless:** the base image's build definitions are at <https://github.com/GoogleContainerTools/distroless>. Its few packages are Debian packages, with source in the Debian archives above.
- **kube-agents itself:** the source of every image's own code is this repository, <https://github.com/gke-labs/kube-agents>, at the commit an image is tagged with.

## Reading an image's package list

To see the packages in an image without running it, export its filesystem and read the list. For example, for a Debian-based image:

```bash
crane export ghcr.io/gke-labs/kube-agents/a2a-worker:<tag> - | tar -xO var/lib/dpkg/status | grep -E '^(Package|Version|Source):'
```

For a distroless image, read the files under `var/lib/dpkg/status.d/` instead.
