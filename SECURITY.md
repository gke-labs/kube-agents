# Security policy

## Report a vulnerability

Report a vulnerability in private: open the
[report form](https://github.com/gke-labs/kube-agents/security/advisories/new), which is also
behind **Report a vulnerability** on the repository's
[Security tab](https://github.com/gke-labs/kube-agents/security). Do not open a public issue, pull
request or discussion for it, and do not use the feedback form, which files a public issue.

A report is easier to act on when it names the release or commit, the component, the steps that
reproduce the problem, and the impact you expect.
[Security & IAM](https://gke-labs.github.io/kube-agents/reference/security-and-iam/) sets out what
the agent is and is not permitted to do; a way around one of those limits is a vulnerability.

The project is not eligible for the Google Open Source Software Vulnerability Rewards Program
([Disclaimer](https://github.com/gke-labs/kube-agents/blob/main/README.md#disclaimer)).

## Which releases get security fixes

A security fix merges to `main`. It is in the first release that is cut from a commit that holds
it, and in each later release from `main`. To get a fix,
[upgrade](https://gke-labs.github.io/kube-agents/install/upgrade/) to
[the latest release](https://github.com/gke-labs/kube-agents/releases/latest). If the install is
several releases behind, read
[Moving across more than one release](https://gke-labs.github.io/kube-agents/install/upgrade/#moving-across-more-than-one-release)
first.

An older release gets no fix by default. An urgent fix can ship as an emergency release ahead of
the next scheduled one.
[Release versioning](https://gke-labs.github.io/kube-agents/deploy/release-versioning/) explains
the version numbers, the release lines and the emergency release.

The project is at `0.y.z`. It commits to no response time and no fix time.

## How the project is scanned

- Code: [CodeQL](https://github.com/gke-labs/kube-agents/blob/main/.github/workflows/codeql.yml)
  analyses the code and the workflows, and semgrep runs in
  [Security Scanning](https://github.com/gke-labs/kube-agents/blob/main/.github/workflows/security-scan.yml).
  gosec runs inside the test workflow of each Go module, such as
  [the operator's](https://github.com/gke-labs/kube-agents/blob/main/.github/workflows/k8s-operator-test.yml).
- Configuration: in
  [Security Scanning](https://github.com/gke-labs/kube-agents/blob/main/.github/workflows/security-scan.yml),
  trivy scans the repository's configuration files and manifests, and checkov scans the Terraform
  configurations and the workflows.
- Dependencies:
  [Dependabot](https://github.com/gke-labs/kube-agents/blob/main/.github/dependabot.yml) opens
  update pull requests each week for the manifests that its configuration lists.
  [`images.json`](https://github.com/gke-labs/kube-agents/blob/main/images.json) lists each
  third-party and base image with its tag or digest.
- Images:
  [Image Vulnerability Scan](https://github.com/gke-labs/kube-agents/blob/main/.github/workflows/image-scan.yml)
  scans the first-party and third-party images of `images.json` at the newest release for known
  vulnerabilities. Its Critical and High findings go to the code scanning of the repository.
- Releases: each release signs its images and its Helm chart with Cosign and publishes a software
  bill of materials for each image.
  [Release versioning](https://gke-labs.github.io/kube-agents/deploy/release-versioning/#offline-distribution-bundles-and-sboms)
  has the steps to verify the release assets and to read the bills of materials.
