# Security policy

## Report a vulnerability

Report a vulnerability in private: open the
[report form](https://github.com/gke-labs/kube-agents/security/advisories/new), which is also
behind **Report a vulnerability** on the repository's
[Security tab](https://github.com/gke-labs/kube-agents/security). Do not open a public issue, pull
request or discussion for it, and do not use the feedback form, which files a public issue.

A report is easier to act on when it names the release or commit, the component, the steps that
reproduce the problem, and the impact you expect. A vulnerability in kube-agents' own code is
handled through Google's vulnerability process (g.co/vulnz) and published as a GitHub Security
Advisory, unless a maintainer's fix meets the [public track](#public-track); one in a third-party component of an image follows
[Remediation targets](#remediation-targets).
[Security & IAM](https://kubeagents.dev/reference/security-and-iam/) sets out what
the agent is and is not permitted to do; a way around one of those limits is a vulnerability.

The project is not eligible for the Google Open Source Software Vulnerability Rewards Program
([Disclaimer](https://github.com/gke-labs/kube-agents/blob/main/README.md#disclaimer)).

## Fixing a vulnerability the maintainers find

A maintainer who finds a vulnerability in kube-agents' own code, or fixes one, picks one of two tracks before writing anything public. The fix itself does not decide the track. The question is what a reader of the diff could do with it against an install that has not upgraded.

### Private track

Use the private track when any of these is true:

- Someone can cross a limit in [Security & IAM](https://kubeagents.dev/reference/security-and-iam/) without already holding the access that limit protects. For example: no login, a signed-in user acting as another user, or the agent or a workload reaching a credential it is not granted.
- The default install is affected, and the diff would show how to exploit it.
- The impact is High or Critical: code execution, credential disclosure, or a write outside the agent's documented permissions.

On the private track:

1. Open a draft advisory from the [report form](https://github.com/gke-labs/kube-agents/security/advisories/new) and start a temporary private fork from it.
2. Do the fix and its review in the fork. CI does not run there, so the author runs the test suites and, where the change needs it, a live check, and records the results in the pull request.
3. A repository admin merges from the advisory once the branch is up to date with `main` and the checks in step 2 pass; this is the one merge that does not go through the merge queue.
4. Publish the advisory after a release contains the fix. Use an emergency release if the flaw is under active exploitation.

Nothing about the flaw goes in a public issue, pull request, commit message or discussion until the advisory is published.

### Public track

Use a normal pull request when all of these are true:

- Exploiting it needs access that Security & IAM already treats as equivalent to what the flaw would grant, such as permission to create an `AgentPlugin`, cluster admin, or write access to the `PlatformAgent`, or the change is hardening with no known way to exploit it on its own.
- The impact is Medium or lower.

The title, description and commit messages say what the change does, not what was possible before it. A public-track fix gets no g.co/vulnz filing or advisory; its pull request is the record.

### Choosing

When every item of the public-track list holds, the public track applies even if a private-track item also does. When it is not clear which track applies, use the private track. A [security approver](https://github.com/gke-labs/kube-agents/blob/main/OWNERS_ALIASES) can move a fix from public to private, or the reverse, and says so on the advisory or the pull request.

## Which releases get security fixes

A security fix merges to `main`. It is in the first release that is cut from a commit that holds
it, and in each later release from `main`. To get a fix,
[upgrade](https://kubeagents.dev/install/upgrade/) to
[the latest release](https://github.com/gke-labs/kube-agents/releases/latest). If the install is
several releases behind, read
[Moving across more than one release](https://kubeagents.dev/install/upgrade/#moving-across-more-than-one-release)
first.

An older release gets no fix by default. An urgent fix can ship as an emergency release ahead of
the next scheduled one.
[Release versioning](https://kubeagents.dev/deploy/release-versioning/) explains
the version numbers, the release lines and the emergency release.

The project is at `0.y.z`. It commits to no response time. The times in
[Remediation targets](#remediation-targets) are targets, not guarantees.

## Remediation targets

These targets apply to a known vulnerability in an image that a release ships, when
[Image Vulnerability Scan](https://github.com/gke-labs/kube-agents/blob/main/.github/workflows/image-scan.yml)
reports it as Critical or High. A vulnerability is fixable when a fixed version is available in the
artifact kube-agents consumes (base image, package, Go/Python/npm module, or upstream-built binary),
not merely in an upstream library that a prebuilt binary has not yet picked up. When a fix exists in
a library but not yet in the upstream-built binary or base image consumed here, it follows the
unfixed OpenVEX path until that artifact ships a fix. The 24-hour triage clock starts when the scan
detects a new finding. The initial 7-day clock starts when the CVE is announced publicly and stops
when a kube-agents release contains the fix or, when no fix is available in the consumed artifact
yet, when the project publishes an assessed OpenVEX statement. When a fix becomes available in the
consumed artifact after the CVE announcement (including after an OpenVEX statement is published),
the target is a release containing the fix within 7 days of that fix becoming available.

The fix ships in the latest release
([Which releases get security fixes](#which-releases-get-security-fixes)). An older release gets
no backport by default.

Dependabot waits 7 days before it proposes a new version of a dependency. A fix for a Critical or
High vulnerability does not wait for that time: a triage or remediation issue or pull request is
targeted within 24 hours of detection, opened directly by a maintainer until automated creation is
in place.

| Vulnerability                                  | Target                                                                                                                                                    |
| ---------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| New Critical or High (triage)                  | A triage or remediation issue or pull request opens within 24 hours of detection (opened by a maintainer until automated creation exists).                |
| Critical or High, fixable in consumed artifact | A release contains the fix within 7 days of CVE announcement, or within 7 days of the fix becoming available in the consumed artifact if published later. |
| Critical or High, no fix in consumed artifact  | An assessed OpenVEX statement and the release notes show it within 7 days of CVE announcement.                                                            |
| Under active exploitation                      | An emergency release as soon as a fix is available.                                                                                                       |

When no fix is available in the consumed artifact for a Critical or High vulnerability, the initial
7-day target is met by publishing an assessed OpenVEX statement while tracking upstream for a fix.
Once a fix becomes available in that artifact, the 7-day fix target above applies. The assessment
says that the image is `not_affected`, with the justification, or that the image is `affected`, with
an `action_statement` explaining what to do until a fix is available. A Medium or Low vulnerability
with no fix in the consumed artifact is not listed in the release notes or the OpenVEX document: the
software bill of materials of each image lists its packages.
[`openvex_statements.json`](https://github.com/gke-labs/kube-agents/blob/main/scripts/release/openvex_statements.json)
holds these assessments. Each assessment names the first release that it applies to. An earlier
release, such as a patch of an older release line, does not get the statement. A release gets a
statement only when the commit of that release has the assessment in this file.
A security approver of the project must approve each change to this file.

## Known issues and OpenVEX in a release

The notes of each release have a section **Known Issues & Security**. Older releases have none.
The section has:

- A summary of each OpenVEX statement that applies to the images of the release, or a sentence
  that says that no statement applies. The section gives no scanner counts.
- Links to the OpenVEX document and its Cosign signature, to the software bill of materials of
  each image, and to `checksums.txt` and its Cosign signature.
- A subsection **Known Issues**. The maintainers add a functional or operational regression there
  when they find it after the release. It lists no CVEs: a check fails a release whose Known Issues
  name one.

A release that has a statement attaches the [OpenVEX](https://openvex.dev/) document
`kube-agents-<VERSION>.openvex.json` and its Cosign signature
`kube-agents-<VERSION>.openvex.json.bundle`. The document identifies each image by its digest. A
release that has no statement attaches neither file, because an OpenVEX document must have a
statement.

To use the document:

1. Download the document and its `.bundle` file from the release.
2. Verify the Cosign signature of the document with `cosign verify-blob`.
3. Give the document to the scanner. The scanner then omits the findings that a `not_affected`
   statement covers.

[Release versioning](https://kubeagents.dev/deploy/release-versioning/#using-the-openvex-document)
has the commands for each step.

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
  bill of materials for each image. A release with an assessed vulnerability publishes an OpenVEX
  document
  ([Known issues and OpenVEX in a release](#known-issues-and-openvex-in-a-release)).
  [Release versioning](https://kubeagents.dev/deploy/release-versioning/#offline-distribution-bundles-and-sboms)
  has the steps to verify the release assets and to read the bills of materials.
