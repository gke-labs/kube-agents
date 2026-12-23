---
title: Pre-merge pull request verification
description: Verify developer and coding-agent pull requests against Decision Memory guards and deterministic risk rules through the CLI, GitHub Action, or MCP.
sidebar:
  order: 14
---

Developer and coding-agent pull requests can pass through the same deterministic safety checks that govern the Platform Agent's [`submit-suggestion`](/concepts/declarative-workflow/#the-submit-suggestion-skill) path. The verification door runs locally, in CI, or over MCP with zero model calls and zero cluster write permissions.

Every run evaluates two deterministic engines against the target GitOps repository:

1. Decision Memory guards read active and proposed `DEC-*` and `LES-*` records under `knowledge/` and any paths in `.kube-agents/intent.yaml`. In git-range mode, records are loaded from the base branch so a pull request cannot weaken its own guards.
2. Four-axis risk classification grades `risk_level`, `blast_radius`, `revertability`, and `disruptiveness` from changed Kubernetes manifests and repository paths. Invalid YAML or path integrity faults fail closed as `block`.

## Verdict rules

Each check returns one of three verdicts: `pass`, `warn`, or `block`.

| Verdict | When it fires                                                                                                        | Default exit code (`--fail-on block`) |
| ------- | -------------------------------------------------------------------------------------------------------------------- | ------------------------------------- |
| `pass`  | No blocking or warning Decision Memory violations, valid manifests, and `low` or `medium` risk (or an empty diff).   | `0`                                   |
| `warn`  | A `severity: warn` guard violation, a `proposed` block guard violation, or `high`, `critical`, or `unknown` risk.    | `0`                                   |
| `block` | An active `severity: block` guard violation, an invalid active OKF record, invalid YAML, or risk above `--max-risk`. | `1`                                   |

Operational errors such as a missing base revision, path traversal, or a symbolic link exit with `2`. Guard violations cite each matching `DEC-*` or `LES-*` record identifier, its rule, the offending file, and recorded evidence links.

## Standalone CLI

Run `scripts/kube_agents_verify.py` with Python 3 and `PyYAML`. No cluster connection or kubeconfig is required.

```bash
# Verify committed changes on the current branch against main
python3 scripts/kube_agents_verify.py \
  --repo-root /path/to/gitops-repo \
  --base-ref main \
  --format markdown \
  --fail-on block

# Verify uncommitted working-tree edits before pushing
python3 scripts/kube_agents_verify.py \
  --repo-root /path/to/gitops-repo \
  --base-ref main \
  --worktree \
  --format markdown

# Verify explicit manifest paths offline with a risk ceiling and post-merge marker
python3 scripts/kube_agents_verify.py \
  --repo-root /path/to/gitops-repo \
  --files clusters/prod-east/checkout/deploy.yaml \
  --max-risk medium \
  --post-merge-marker \
  --format json
```

Pass `--fail-on warn` to gate on warnings as well as blocks, or `--fail-on never` when collecting advisory reports. Use `--output-file` to write the JSON report and `--summary-file` to append a GitHub Step Summary.

## Reusable GitHub Action

Add the composite action at `.github/actions/verify-pr` to any GitOps repository workflow. The job needs only `contents: read` and holds no cluster credentials.

```yaml
name: Verify GitOps PR

on:
  pull_request:
    branches: [main]

permissions:
  contents: read

jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@<checkout-commit-sha>
        with:
          fetch-depth: 0

      - id: kube-agents-verify
        uses: gke-labs/kube-agents/.github/actions/verify-pr@<kube-agents-commit-sha>
        with:
          base-ref: ${{ github.event.pull_request.base.sha }}
          fail-on: block
          post-merge-marker: "true"
```

Pin both actions to a full 40-character commit SHA in your workflow. The action detects changed files through git rather than the pull request files API, writes a Markdown verdict to the job summary, and exposes six outputs: `verdict`, `risk-tier`, `blocked-count`, `warn-count`, `report-path`, and `post-merge-marker`.

## Coding-agent MCP integration

Coding agents such as Claude Code, Antigravity, or Cursor can invoke the same verifier before committing or opening a pull request. Two MCP setups are supported.

### Zero-cluster standalone MCP server

Start the verifier script with `--mcp` to run an offline stdio MCP server exposing the read-only `verify_pr` tool:

```json
{
  "mcpServers": {
    "kube-agents-verify": {
      "command": "python3",
      "args": ["/path/to/kube-agents/scripts/kube_agents_verify.py", "--mcp"]
    }
  }
}
```

This server needs no cluster install, no kubeconfig, and no third-party packages beyond `PyYAML`.

### Workstation bridge (`kube-agents-mcp`)

If you already use [kube-agents over MCP](/install/mcp/), set `KUBE_AGENTS_VERIFY_SCRIPT` to the path of `scripts/kube_agents_verify.py` (or place `kube-agents-verify` on `PATH`). The bridge then advertises `verify_pr` alongside its cluster tools and executes it locally without opening a cluster connection.

```bash
claude mcp add kube-agents --scope user \
  -e KUBE_AGENTS_VERIFY_SCRIPT="/path/to/kube-agents/scripts/kube_agents_verify.py" \
  -- "$(command -v kube-agents-mcp)"
```

## Verification metadata trailer

Pass `--post-merge-marker` on the CLI, set `post-merge-marker: "true"` on the GitHub Action, or pass `post_merge_marker: true` to the `verify_pr` MCP tool to emit a structured `<!-- kube-agents:verify-pr ... -->` metadata trailer.

The trailer records the verification verdict, risk tier, affected clusters and resources, cited record identifiers, and `post_merge_check_mode` (matching `KUBEAGENTS_POST_MERGE_CHECK=report` or `silent`) for external or future post-merge watchers while CI stays read-only. Automatic in-cluster `post_merge_records` enrollment currently applies only to broker-authored `submit-suggestion` pull requests, configured per the [Autonomy pilot runbook](/deploy/autonomy-pilot/).

## Choosing between verification and `submit-suggestion`

Use the pre-merge verification door when developers or external coding agents author pull requests directly in your GitOps repository. Keep [`submit-suggestion`](/concepts/declarative-workflow/#the-submit-suggestion-skill) for changes proposed by the in-cluster Platform Agent through the credential broker. Both paths enforce the same Decision Memory `DEC-*` and `LES-*` guards and deterministic risk rules.
