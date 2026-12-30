---
# Claude Code loads a rule without `paths` unconditionally; Antigravity uses `trigger` and `description`.
trigger: model_decision
description: "How a release or a CVE fix handles third-party CVEs in the images: Known Issues lists regressions only, OpenVEX covers Critical and High CVEs with no upstream fix, nothing else is listed, and first-party vulnerabilities go through g.co/vulnz and GitHub Security Advisories unless SECURITY.md's public track applies."
---

# Third-party CVEs in releases

[`SECURITY.md`](../../SECURITY.md) owns the policy; this is what a release or CVE-fix session does.

1. **Known Issues** in release notes is for functional or operational regressions only. Never add a
   CVE ID or a CVE list there. `scripts/release/check_known_issues.py` fails a release whose Known
   Issues name one.
2. **OpenVEX** (`scripts/release/openvex_statements.json`) covers a **Critical or High** upstream
   CVE with no available fix in the consumed artifact, and only those: `not_affected` with the
   justification when the vulnerable code is absent or unreachable, or `affected` with an
   `action_statement` while waiting on upstream (target: within 7 days of CVE announcement). A
   vulnerability is fixable when a fixed version is available in the artifact kube-agents consumes
   (base image, package, Go/Python/npm module, or upstream-built binary), not merely in an upstream
   library that a prebuilt binary has not yet picked up. When a fix exists in a library but not yet
   in the upstream-built binary or base image consumed here, it follows the unfixed OpenVEX path
   until that artifact ships a fix.
3. A Medium or Low upstream CVE with no fix in the consumed artifact goes in neither the release
   notes nor OpenVEX. The SPDX SBOMs and `SECURITY.md`'s targets cover Critical and High CVEs (24
   hours from scan detection for a triage or remediation issue or pull request, opened by a
   maintainer until automated creation is in place; 7 days from CVE announcement to ship a fix in a
   release or publish an assessed OpenVEX statement, and 7 days to ship a release once a later fix
   becomes available in the consumed artifact).
4. A **first-party** kube-agents vulnerability goes through g.co/vulnz and a GitHub Security
   Advisory, never a public issue or pull request, unless SECURITY.md's public track allows a
   normal pull request.
