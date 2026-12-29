---
title: Release versioning & artifacts
description: What a kube-agents version number means, what each release publishes, how to verify a release bundle, how to install from a provider mirror on a restricted network, how the Helm chart is versioned, and how to pin a release in Terraform.
sidebar:
  order: 4
---

`kube-agents` follows [Semantic Versioning 2.0.0](https://semver.org/) (`MAJOR.MINOR.PATCH`) without a `v` prefix across container images, OCI Helm charts, and Terraform modules. The one exception is the Go module tag below, which Go requires to carry a `v`.

Every release is cut from one commit: the installer scripts (`install.sh`, `uninstall.sh`, `upgrade.sh`), the Helm chart and the container images of a release all come from it, and the release has passed an install and end-to-end run on a live GKE cluster before its tag is published. An emergency release can skip that live run, never the build checks: its images must already exist for the commit, and a version tag that already points elsewhere aborts it. The maintainers' procedure is [`scripts/release/README.md`](https://github.com/gke-labs/kube-agents/tree/main/scripts/release).

Moving an install back to the previous GA release is its own page,
[Rolling back a release](/deploy/rollback/): the two `upgrade.sh` commands run from the
older release's checkout, and what they leave as it is.

## What a version number means

The next version is calculated from the Conventional Commits merged since the previous release:

- A release from `main` bumps `MINOR`. Almost every range carries a `feat:`, and once the previous minor has its release line (`release/X.Y`), a fix-only range bumps `MINOR` too, because the patch numbers belong to the line. So the minor number advances with each release rather than with how much changed; the release notes say what changed between two versions.
- A `PATCH` release, `X.Y.Z+1`, is cut from the release line `release/X.Y`: fixes are cherry-picked onto the line. A `feat:` or a breaking change is refused on a line.
- A breaking change (`feat!:`, `fix!:`, `BREAKING CHANGE:`) bumps `MINOR` while the version is `0.y.z`, per [SemVer 2.0 Clause 4](https://semver.org/#spec-item-4), and `MAJOR` from `1.0.0` on.
- Nothing promotes `0.y.z` to `1.0.0` on its own. Declaring API stability is a decision the maintainers make and publish with an explicit version.

[The releases page](https://github.com/gke-labs/kube-agents/releases) lists every release; count
the releases between two versions there, not by date.
[The latest release](https://github.com/gke-labs/kube-agents/releases/latest) is the numerically
highest version, which may be a patch cut on the newest release line; a patch below the newest
minor is published without the `latest` mark.

## What the next release contains

Generated release notes are the tracking mechanism. GitHub milestones are unused.

GitHub writes each release's notes from the pull requests merged between the previous release tag
and the new one, grouped by label: features, bug fixes, security, documentation, infrastructure,
and a catch-all for anything else. The grouping is the label-to-category map in
[`.github/release.yml`](https://github.com/gke-labs/kube-agents/blob/main/.github/release.yml),
so a pull request's labels decide the heading it appears under. Dependabot's pull requests, and any
labelled `duplicate`, `invalid` or `wontfix`, are left out.

No workflow applies these labels, so today every pull request appears under "Other Changes". The
titles follow Conventional Commits, and a `!` before the colon marks a breaking change. The Upgrade
page lists [the breaking changes in recent releases](/install/upgrade/#breaking-changes-in-recent-releases).

Before it exists, the next release from `main` is whatever has merged since the most recent
release cut from `main`:
`https://github.com/gke-labs/kube-agents/compare/<MAIN_GA_TAG>...main`, with the newest GA tag
cut from `main`, lists every pull request it will contain if it is cut from the tip of `main`.

## What a release publishes

1. The container images built for the release's commit are retagged to `X.Y.Z` in GHCR without being rebuilt, and signed with keyless Cosign through GitHub Actions OIDC. The same images go to a public Artifact Registry repository, signed there too ([Pulling a release from Artifact Registry](#pulling-a-release-from-artifact-registry)).
2. The Helm chart is packaged at version `X.Y.Z` (matching `appVersion`), pushed as an OCI package to `oci://ghcr.io/gke-labs/kube-agents/charts/kube-agents:X.Y.Z`, and its OCI manifest signed with Cosign. The Artifact Registry repository gets the same chart, pushed and signed there as well.
3. The tag sits on a stamped release commit: `BAKED_RELEASE_VERSION="X.Y.Z"` is written into the root scripts (`install.sh`, `uninstall.sh`, `upgrade.sh`), the chart version (`charts/kube-agents/Chart.yaml`) and the Terraform default image tags (`terraform/examples/full-install/variables.tf`, `terraform.tfvars.example`). Both `install.sh` and `upgrade.sh` check that a Git checkout matches the tag's commit and that a tree outside Git carries a matching stamp or bundle marker, refusing a tree whose marker or script stamp names another release. [Provenance attribution](#provenance-attribution-and-release-bundle-marker) has the steps.
4. The offline bundle is staged from the tagged commit with `git archive`, carries the `.release-bundle` provenance marker, and is packaged as `.tar.gz` and `.zip`.
5. Software Bills of Materials are generated with Syft, SPDX 2.3 JSON and CycloneDX 1.5 JSON for the bundle and SPDX 2.3 JSON for each container image, and published with `checksums.txt`, which carries SHA256 checksums for every release asset. When the maintainers have assessed a Critical vulnerability with no upstream fix in one of the release's images, an OpenVEX document with its own Cosign signature is published too. The release notes carry a **Known Issues & Security** section either way ([Using the OpenVEX document](#using-the-openvex-document)).
6. The `k8s-api-proxy` Go module is tagged `k8s-api-proxy/vX.Y.Z` at the release commit, so `go get github.com/gke-labs/kube-agents/k8s-api-proxy@vX.Y.Z` builds the proxy library that release ships. The module is v0 and its API may change in any release; a release at `1.0.0` or later tags no module until its own versioning is decided. See the [module README](https://github.com/gke-labs/kube-agents/tree/main/k8s-api-proxy).
7. The `k8s-api-proxy` binary is attached for Linux and macOS on amd64 and arm64, as `k8s-api-proxy_X.Y.Z_<os>_<arch>.tar.gz` with its license, its README and the licenses of the third-party Go modules compiled into it, built from the release commit and covered by `checksums.txt`. The build fails on a module whose license is not on the allowed list in `hack/licenses/allowed-licenses.txt`. Releases published before this step existed, and patches on lines older than 0.24, carry none. No SBOM is generated for these archives; the `k8s-api-proxy` image is built from the same source and has one, in each release that ships that image.
8. The `kube-agents-mcp` workstation MCP bridge is attached for macOS and Linux on amd64 and arm64, as `kube-agents-mcp_X.Y.Z_<os>_<arch>.tar.gz`; there is no Windows build yet. Each archive carries the license, the repository README and the licenses of the third-party Go modules compiled into the bridge, is built from the release commit, and is covered by `checksums.txt`. `kube-agents-mcp --version` prints the release. A release whose bridge build fails on any platform, or whose bridge links a module with a license that is not on the allowed list, is published without any `kube-agents-mcp` archive, and releases published before this step existed carry none. No SBOM is generated for these archives.

## Pulling a release from Artifact Registry

Each release is also published to a public Artifact Registry repository,
`us-docker.pkg.dev/kube-agents-release/kube-agents`. It holds the same images as GHCR, under the
same names and the same `X.Y.Z` tag, at the same digests, and the chart at
`oci://us-docker.pkg.dev/kube-agents-release/kube-agents/charts/kube-agents`. Both are signed
there as they are on GHCR. The first release in the repository is 0.46.0; earlier releases are on
GHCR alone.

GHCR stays the default. To install from Artifact Registry, set the prefix for the images this
project builds to that repository: `--registry-prefix` for `install.sh`, `global.imageRegistry`
for the chart, `image_registry` for the Terraform composition. The repository holds release
versions only: run `install.sh` from a release checkout or bundle, and with the chart or the
composition set the image tag to the release version. It does not carry the third-party images, so
leave their prefix unset.
[Point the install at it](/deploy/docker-images/#2-point-the-install-at-it) describes
the three settings; that page's first step, mirroring the images, does not apply here.

## Offline distribution bundles and SBOMs

For air-gapped or restricted network environments where cloning the repository or pulling directly from GitHub is disallowed, official releases provide pre-packaged distribution bundles and Software Bill of Materials (SBOM).

### Distribution bundle assets

Each GA release attaches the following distribution artifacts to the GitHub Release:

- `kube-agents-<VERSION>.tar.gz` and `kube-agents-<VERSION>.zip`: Complete, self-contained offline distribution bundles containing Terraform provisioning modules (`terraform/`), Kubernetes operator manifests (`k8s-operator/`), deployment configs (`deploy/`), Helm charts (`charts/`), utility scripts (`scripts/`), examples (`examples/`), installer scripts (`install.sh`, `upgrade.sh`, `uninstall.sh`), and the mirrored image catalog (`images.json`). Tracked example files (`terraform.tfvars.example`) are preserved, while sensitive tokens and local caches are sanitized.
- `kube-agents-<VERSION>.tgz`: Packaged Helm chart with matching `version` and `appVersion`.
- `kube-agents-<VERSION>.spdx.json` and `kube-agents-<VERSION>.cdx.json`: Software Bill of Materials (SBOM) for the filesystem bundle in SPDX 2.3 and CycloneDX 1.5 JSON formats.
- `<image>-<VERSION>.spdx.json` for each container image the release ships, the `REQUIRED_RELEASE_IMAGES` list in `scripts/release/common.sh` at the release's own commit (a patch cut from an older release line ships the images that line has): Container image SBOMs in SPDX 2.3 JSON format generated by Syft.
- `k8s-api-proxy_<VERSION>_<os>_<arch>.tar.gz` for `linux` and `darwin` on `amd64` and `arm64`: the standalone `k8s-api-proxy` binary built from the release commit (statically linked on Linux), with its license and README. Older releases have none.
- `kube-agents-mcp_<VERSION>_<os>_<arch>.tar.gz` for `darwin` and `linux` on `amd64` and `arm64` (Windows: not yet): the `kube-agents-mcp` MCP bridge built from the release commit, with its license and the repository README. Older releases, and a release whose bridge build failed, have none.

- `kube-agents-<VERSION>.openvex.json`: an [OpenVEX](https://openvex.dev/) v0.2.0 document with the maintainers' assessments of Critical vulnerabilities with no upstream fix in the release's container images, each image named by its digest. Attached only when at least one assessment applies to the release; the release notes say so when none does.
- `kube-agents-<VERSION>.openvex.json.bundle`: Keyless Cosign signature bundle of the OpenVEX document, signed via GitHub Actions OIDC. Attached with the document.
- `validated-capabilities.json`: the [validated capabilities](/reference/validated-capabilities/) list most recently published before the release was cut, graded on an earlier release. A patch on an older release line, whose version is below the graded release's, carries none, and so do releases from before the list.
- `checksums.txt`: SHA256 cryptographic checksums covering all distribution tarballs, zips, charts, binary archives, SBOM JSON files, the OpenVEX document and the validated capabilities list.
- `checksums.txt.bundle`: Keyless Cosign signature bundle attesting to the provenance and authenticity of `checksums.txt` signed via GitHub Actions OIDC.

Each archive of the two binaries has a `licenses/` directory beside the binary. `licenses/third_party/` has the license of each Go module compiled into that platform's binary, and the Go license under `licenses/third_party/go/`. Beside the license of a module are the other license and notice files that the module has there, such as `NOTICE`, `PATENTS`, `AUTHORS` or a second license file. Archives from releases published before the directory was added do not have it.

### Provenance attribution and `.release-bundle` marker

Every packaged release bundle contains a `.release-bundle` metadata file at its root, attesting to the release provenance:

```ini
name=kube-agents
version=<VERSION>
tag=<VERSION>
commit=<STAMPED_RELEASE_COMMIT_SHA>
build_date=YYYY-MM-DDTHH:MM:SSZ
```

The `commit` field records the SHA of the tagged release commit (the single-parent stamped commit created on detached HEAD parented by the candidate commit).

When `install.sh` or `upgrade.sh` executes from an unversioned directory outside Git, `verify_local_source_ref` verifies source integrity in two steps:

1. If `.release-bundle` is present with matching `version` or `tag`, and the `BAKED_RELEASE_VERSION` stamped into the running script matches the requested release, it attributes the source directory to the official release bundle and logs:

```text
✓ Verified install sources match official release bundle <VERSION>.
```

(or `✓ Verified upgrade sources match official release bundle <VERSION>.` during upgrades). If the marker, or the version stamped into the tree's own root scripts, names a different release, both scripts refuse (`install.sh` downgrades this to a warning under `--dry-run` or `--allow-unverified-source`).

2. If `.release-bundle` is absent, both scripts accept a matching `BAKED_RELEASE_VERSION` stamped into the script and report matching the baked release. With no stamp, `install.sh` refuses unless `--allow-unverified-source` is passed and `upgrade.sh` refuses; under `--dry-run` both warn and continue.

### Verifying release bundle integrity and provenance

Consumers can verify both the cryptographic provenance and integrity of downloaded release assets. First, verify the authenticity of `checksums.txt` using Keyless Cosign:

```bash
cosign verify-blob \
  --bundle checksums.txt.bundle \
  --certificate-identity-regexp "^https://github\.com/gke-labs/kube-agents/" \
  --certificate-oidc-issuer "https://token.actions.githubusercontent.com" \
  checksums.txt
```

Once `checksums.txt` is verified against GitHub Actions OIDC provenance, verify downloaded files against the checksums:

```bash
sha256sum -c checksums.txt --ignore-missing
```

### Inspecting Software Bill of Materials (SBOM)

SBOMs are generated using Syft and can be inspected using standard security and compliance tooling:

```bash
# Inspect filesystem package inventory from SPDX SBOM using jq:
jq '.packages[] | {name: .name, version: .versionInfo, license: .licenseConcluded}' kube-agents-<VERSION>.spdx.json

# Inspect filesystem components in CycloneDX format:
jq '.components[] | {name: .name, version: .version, type: .type}' kube-agents-<VERSION>.cdx.json

# Inspect container image packages (e.g. operator runtime dependencies):
jq '.packages[] | {name: .name, version: .versionInfo}' k8s-operator-<VERSION>.spdx.json
```

### Using the OpenVEX document

Each release's notes have a **Known Issues & Security** section that summarises the OpenVEX statements for that release and links the document, or says that no statement applies. Older releases have none. A statement covers a Critical vulnerability with no upstream fix, and records that an image is `not_affected` by it, with the justification, or `affected`, with the action to take. Known Issues lists functional or operational regressions only, never CVEs. The [security policy](https://github.com/gke-labs/kube-agents/blob/main/SECURITY.md#fixes-for-image-vulnerabilities) says how image vulnerabilities are fixed.

The document has a Cosign signature of its own, `kube-agents-<VERSION>.openvex.json.bundle`. Verify the document with it:

```bash
cosign verify-blob \
  --bundle kube-agents-<VERSION>.openvex.json.bundle \
  --certificate-identity-regexp "^https://github\.com/gke-labs/kube-agents/" \
  --certificate-oidc-issuer "https://token.actions.githubusercontent.com" \
  kube-agents-<VERSION>.openvex.json
```

`checksums.txt` lists the document's SHA256 as well, so the checksum verification above covers it too.

Pass the verified document to a scanner so it leaves out the findings a `not_affected` statement covers:

```bash
# Trivy:
trivy image --vex kube-agents-<VERSION>.openvex.json \
  ghcr.io/gke-labs/kube-agents/platform-agent:<VERSION>

# Grype:
grype ghcr.io/gke-labs/kube-agents/platform-agent:<VERSION> \
  --vex kube-agents-<VERSION>.openvex.json
```

The statements name each image as it is published, in every registry the release is published to. A copy in your own registry has another repository name, so a scanner may not match it.

### Terraform providers on a restricted network

The bundle carries the Terraform modules and the kube-agents chart, which `terraform/examples/full-install` reads from local paths. Three things still come from the internet during `terraform init` and `terraform apply`: the providers, from `registry.terraform.io`; the cert-manager chart, from `https://charts.jetstack.io`; and the container images. Point the images at your registry as [Private / custom registry](/deploy/docker-images/#private--custom-registry) describes. For cert-manager, either allow that one host or set `enable_cert_manager = false` and install cert-manager from your mirror before the apply, since the operator's webhooks need it serving; the [full-install README](https://github.com/gke-labs/kube-agents/tree/main/terraform/examples/full-install#installing-from-a-mirrored-registry) has the details.

For the providers, build a mirror on a connected machine, from the same release's `terraform/examples/full-install`, with the same Terraform you will run the install with:

```bash
cd terraform/examples/full-install
terraform init -backend=false
terraform providers mirror -platform=linux_amd64 /path/to/provider-mirror
```

The `init` registers the composition's local modules, which `providers mirror` reads to find the providers only they declare; without it the command stops with `Module not installed`. Add a `-platform` for each OS and architecture the install will run on (`darwin_arm64` for an Apple-silicon laptop). No lock file is committed, so the mirror's contents decide which provider versions the install uses. Copy the directory to the restricted machine, or serve it over HTTPS, and point the Terraform CLI at it in `~/.terraformrc` (or the file `TF_CLI_CONFIG_FILE` names):

```hcl
provider_installation {
  filesystem_mirror {
    path    = "/path/to/provider-mirror"
    include = ["registry.terraform.io/*/*"]
  }
  direct {
    exclude = ["registry.terraform.io/*/*"]
  }
}
```

To serve the mirror over HTTPS, use `network_mirror { url = "https://mirror.example.com/providers/" }` in place of `filesystem_mirror`. HashiCorp's [provider installation](https://developer.hashicorp.com/terraform/cli/config/config-file#provider-installation) reference has both forms. The Terraform version the configurations need is on [Prerequisites](/install/prerequisites/).

## Helm chart versioning

The chart `version` tracks the application `appVersion`: the release workflow packages the
chart with both `version` and `appVersion` set to the exact SemVer release tag `X.Y.Z`, so every
chart release corresponds to exactly one application release. There is no chart-only release
train — a chart-template fix ships with the next `X.Y.Z` tag.

## Pinning Terraform module versions in GitOps

When configuring GitOps repositories, pin companion Terraform modules using the exact SemVer Git tag:

```hcl
module "gke_cluster" {
  source       = "git::https://github.com/gke-labs/kube-agents.git//terraform/modules/gke-cluster?ref=0.19.0"
  project_id   = var.project_id
  cluster_name = "production-host-01"
  location     = "us-central1"
}
```
