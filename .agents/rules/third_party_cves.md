---
# Claude Code loads a rule without `paths` unconditionally; Antigravity uses `trigger` and `description`.
trigger: model_decision
description: "How a release or a CVE fix handles third-party CVEs in the images: Known Issues lists regressions only, OpenVEX covers Critical CVEs with no upstream fix, nothing else is listed, and first-party vulnerabilities go through g.co/vulnz and GitHub Security Advisories unless SECURITY.md's public track applies."
---

# Third-party CVEs in releases

[`SECURITY.md`](../../SECURITY.md) owns the policy; this is what a release or CVE-fix session does.

1. **Known Issues** in release notes is for functional or operational regressions only. Never add a
   CVE ID or a CVE list there. `scripts/release/check_known_issues.py` fails a release whose Known
   Issues name one.
2. **OpenVEX** (`scripts/release/openvex_statements.json`) covers a **Critical** upstream CVE with no
   available fix, and only those: `not_affected` with the justification when the vulnerable code is
   unreachable, or `affected` with an `action_statement` while waiting on upstream.
3. A High, Medium or Low upstream CVE with no fix goes in neither the release notes nor OpenVEX. The
   SPDX SBOMs and SECURITY.md's targets cover it (7 days for Critical and 30 for High, from when an
   upstream fix exists).
4. A **first-party** kube-agents vulnerability goes through g.co/vulnz and a GitHub Security
   Advisory, never a public issue or pull request, unless SECURITY.md's public track allows a
   normal pull request.
