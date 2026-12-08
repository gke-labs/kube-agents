---
name: skill-review
description: >-
  Review agent skill definitions (`SKILL.md` files) for YAML loadability, trigger
  precision, token efficiency, and progressive disclosure. Use when authoring or
  reviewing a skill under `agents/` or `.agents/skills/`. Don't use for syncing
  upstream-mirrored `gke-*` overlays (use `edit-mirrored-skill`).
---

# Task

Review agent skill definitions (`SKILL.md` files) to enforce strict YAML loadability, clear trigger boundaries, token efficiency, and progressive disclosure without losing functional fidelity.

# Checks

## 1. Frontmatter

- **Discovery**: A harness loads `name` and `description` at session start and the body only once the description matches the request. Require `description` to open with the action and target, include positive `Use when...` triggers, and name `Don't use for...` negative boundaries pointing to the right sibling skill wherever domains overlap.
- **Length**: Keep `description` at or under 1,024 UTF-8 bytes (enforced on every shipped skill tree and `.agents/skills/` by `scripts/check_prompt_assets.py` with a monotonic ratchet for pre-existing exceptions, matching `maxDescription` in `a2a/lib/persona/load.go`); prefer 40–70 words so multi-skill profiles stay within a lean session-start prompt budget.
- **Loadability**: Require valid YAML accepted by `yaml.safe_load` (checked across all shipped skill trees by `tests/test_shipped_skill_frontmatter.py` and on `.agents/skills/` by `tests/test_skill_discovery.py`) and `sigs.k8s.io/yaml` (`a2a/lib/persona/load.go`). Use a folded `>-` block scalar for multi-sentence descriptions. Flag duplicate top-level keys (rejected on every shipped skill tree and `.agents/skills/` by `scripts/check_prompt_assets.py`), unquoted `: ` in plain scalars, and unquoted values opening with `{`, `[`, `*`, or `&`.

## 2. Structure & Progressive Disclosure

- **Clear Top-Level Flow**: Require a clear, terse top-level structure (such as `# Task` / `# Workflow` / `# Checks` or domain-specific numbered steps). Flag verbose headers.
- **Progressive Disclosure**: Keep `SKILL.md` under 500 lines and keep every shipped skill document (every `*.md` outside `scripts/` across the shipped skill trees in `deploy/docker/skill_documents.py`, excluding `.agents/skills/`) well below the `scripts/check_skill_size.py` ceiling (40,000 chars). Offload lengthy reference tables, rubrics, or worked examples into `references/*.md` and deterministic logic into unit-tested `scripts/`.

## 3. Prose & Verbosity

- **Persona Elimination**: Flag conversational AI persona setups (e.g., "You are an expert..."). Replace with imperative instructions.
- **Conversational Fluff**: Flag transitional phrases, unnecessary adverbs, and filler words.
- **Imperative Voice**: Start rules and checklists with direct verbs (`Flag...`, `Require...`, `Run...`).

## 4. Formatting & Hygiene

- **Density**: Break multi-hundred-word prose walls into concise numbered steps or compact tables.
- **No Local or Transient Leakage**: Flag machine-local paths (`~/.claude/...`, `~/...`), stale dated addenda, or internal issue numbers that do not belong in evergreen procedures.
- **Fidelity**: Ensure no deterministic rules, checks, or domain knowledge are lost during token optimization.
