"""The Planning Agent routes volunteered runbooks to platform on every turn.

Before gke-labs/kube-agents#2285, the rule to hand volunteered team runbooks
and operational conventions to `platform` via `kanban_create` (carrying the
text verbatim and never claiming it was saved to memory) lived only in the
first-turn onboarding prompts (`scan_completed.md`, `scan_in_progress.md`).
`agents/chat/SOUL.md` had no standing rule for runbooks, and `multiuser_memory`
advertised shared SOP storage, so a runbook pasted on turn 2 or later could be
written to conversational memory or acknowledged as saved instead of reaching
`platform`.

Nothing executes the Markdown prose directly, so these tests pin the standing
rule in `agents/chat/SOUL.md` (§1.6, §3, quick-reference table, and §4), the
matching summary in `agents/chat/AGENTS.md`, the pointer and boundaries in all
three first-turn onboarding prompts (`scan_completed.md`, `scan_in_progress.md`,
and `report_filed.md`), and the non-SOP wording in `multiuser_memory`.

Run:
  python3 -m unittest discover -s tests -p 'test_persona_volunteered_runbook_routing.py' -v
"""

from __future__ import annotations

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CHAT_SOUL = REPO_ROOT / "agents/chat/SOUL.md"
CHAT_AGENTS = REPO_ROOT / "agents/chat/AGENTS.md"
MULTIUSER_MEMORY = REPO_ROOT / "agents/chat/plugins/memory/multiuser_memory/__init__.py"
ONBOARDING_DIR = REPO_ROOT / "agents/chat/defaults/onboarding"
ONBOARDING_PROMPTS = (
    ONBOARDING_DIR / "scan_completed.md",
    ONBOARDING_DIR / "scan_in_progress.md",
    ONBOARDING_DIR / "report_filed.md",
)

MIN_SOUL_CHARS = 1000
MIN_PROMPT_CHARS = 500
PROPOSE_ONLY_LINE = "Propose only: put the fix in result; do not open a pull request."

MEMORY_SECTION_HEADING = "## 1.6 Memory"
ROUTING_SECTION_HEADING = "## 3. What Lives Behind You"
RED_LINES_HEADING = "## 4. Red Lines"
ONBOARDING_RUNBOOK_HEADING = "## If they volunteer runbooks or conventions"
ONBOARDING_BOUNDARIES_HEADING = "## Boundaries"
NEXT_H2_MARKER = "\n## "

MEMORY_RULE_LEAD = "**Volunteered runbooks, playbooks, and operational procedures are not conversational memory.**"
MEMORY_TOOL_DESC_OVERRIDE = "Even where a memory tool's description mentions shared instructions or SOPs"
MEMORY_CARVE_OUT_PERSONAL = '"my cluster is prod-a"'
MEMORY_CARVE_OUT_ROLE = '"I\'m on-call for networking"'

ROUTING_RULE_LEAD = "**Volunteered team runbooks, playbooks, SOPs, and operational procedures or conventions.**"
ROUTING_QUICK_REF_ROW = (
    "| User pastes a team runbook, playbook, SOP, or operational convention"
)

FORBIDDEN_MEMORY_TOOLS = ("`memory_retain`", "`multiuser_memory`", "`memory`")
NO_MEMORY_SAVE_CLAIM = "saved, noted, or remembered"
KANBAN_CREATE = "`kanban_create`"
PLATFORM_ASSIGNEE = "`platform`"
VERBATIM = "verbatim"
DURABLE_CONTEXT = "durable environment context"
ACK_REF = "§2 step 4"
STANDING_RULE_REF = "`SOUL.md` §1.6 and §3"
BOUNDARIES_ACK_LINE = "Route it to `platform` via `kanban_create` and acknowledge per `SOUL.md` §2 step 4."


def _read(path: Path, min_chars: int) -> str:
    text = path.read_text(encoding="utf-8")
    if len(text) < min_chars:
        raise AssertionError(f"{path} read back suspiciously short ({len(text)} chars)")
    return text


def _h2_section(text: str, heading: str) -> str:
    """Return one H2 section, stopping at the next `\\n## ` heading (or EOF)."""
    start = text.index(heading)
    end = text.find(NEXT_H2_MARKER, start + len(heading))
    return text[start:] if end == -1 else text[start:end]


class VolunteeredRunbookRoutingPersonaTest(unittest.TestCase):
    def test_soul_memory_section_excludes_volunteered_runbooks_and_keeps_personal_and_role_carve_out(self):
        soul = _read(CHAT_SOUL, MIN_SOUL_CHARS)
        memory_section = _h2_section(soul, MEMORY_SECTION_HEADING)
        for phrase in (
            MEMORY_RULE_LEAD,
            MEMORY_TOOL_DESC_OVERRIDE,
            *FORBIDDEN_MEMORY_TOOLS,
            NO_MEMORY_SAVE_CLAIM,
            KANBAN_CREATE,
            PLATFORM_ASSIGNEE,
            VERBATIM,
            DURABLE_CONTEXT,
            MEMORY_CARVE_OUT_PERSONAL,
            MEMORY_CARVE_OUT_ROLE,
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(
                    phrase,
                    memory_section,
                    f"agents/chat/SOUL.md §1.6 is missing {phrase!r}",
                )

    def test_soul_routing_section_and_quick_reference_route_volunteered_runbooks_to_platform(self):
        soul = _read(CHAT_SOUL, MIN_SOUL_CHARS)
        routing_section = _h2_section(soul, ROUTING_SECTION_HEADING)
        for phrase in (
            ROUTING_RULE_LEAD,
            ROUTING_QUICK_REF_ROW,
            KANBAN_CREATE,
            PLATFORM_ASSIGNEE,
            VERBATIM,
            DURABLE_CONTEXT,
            PROPOSE_ONLY_LINE,
            *FORBIDDEN_MEMORY_TOOLS,
            NO_MEMORY_SAVE_CLAIM,
            ACK_REF,
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(
                    phrase,
                    routing_section,
                    f"agents/chat/SOUL.md §3 is missing {phrase!r}",
                )

    def test_soul_red_lines_forbid_saving_volunteered_runbooks_to_memory(self):
        soul = _read(CHAT_SOUL, MIN_SOUL_CHARS)
        red_lines = _h2_section(soul, RED_LINES_HEADING)
        for phrase in (
            "volunteered team runbook",
            *FORBIDDEN_MEMORY_TOOLS,
            NO_MEMORY_SAVE_CLAIM,
            KANBAN_CREATE,
            PLATFORM_ASSIGNEE,
            VERBATIM,
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(
                    phrase,
                    red_lines,
                    f"agents/chat/SOUL.md §4 Red Lines is missing {phrase!r}",
                )

    def test_chat_agents_md_mirrors_standing_rule(self):
        agents_md = _read(CHAT_AGENTS, MIN_SOUL_CHARS)
        for phrase in (
            "Volunteered runbooks go to `platform`, never memory.",
            KANBAN_CREATE,
            VERBATIM,
            "`SOUL.md` §1.6, §3",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, agents_md, f"agents/chat/AGENTS.md is missing {phrase!r}")

    def test_all_onboarding_prompts_point_at_standing_soul_rule_and_align_boundaries(self):
        for path in ONBOARDING_PROMPTS:
            with self.subTest(prompt=path.name):
                text = _read(path, MIN_PROMPT_CHARS)
                self.assertIn(ONBOARDING_RUNBOOK_HEADING, text, f"{path.name} lost {ONBOARDING_RUNBOOK_HEADING!r}")
                runbook_section = _h2_section(text, ONBOARDING_RUNBOOK_HEADING)
                for phrase in (
                    STANDING_RULE_REF,
                    KANBAN_CREATE,
                    PLATFORM_ASSIGNEE,
                    VERBATIM,
                    ACK_REF,
                ):
                    with self.subTest(prompt=path.name, section="runbooks", phrase=phrase):
                        self.assertIn(
                            phrase,
                            runbook_section,
                            f"{path.relative_to(REPO_ROOT)} runbook section is missing {phrase!r}",
                        )
                boundaries_section = _h2_section(text, ONBOARDING_BOUNDARIES_HEADING)
                self.assertIn(
                    BOUNDARIES_ACK_LINE,
                    boundaries_section,
                    f"{path.relative_to(REPO_ROOT)} Boundaries section is missing {BOUNDARIES_ACK_LINE!r}",
                )

    def test_multiuser_memory_does_not_advertise_shared_sop_storage(self):
        source = _read(MULTIUSER_MEMORY, MIN_SOUL_CHARS)
        for banned in ("shared system-wide SOPs", "Shared SOPs", "save or read shared SOPs"):
            with self.subTest(banned=banned):
                self.assertNotIn(
                    banned,
                    source,
                    f"multiuser_memory still advertises {banned!r}, conflicting with SOUL.md §1.6/§3",
                )
        self.assertIn("never operational runbooks or SOPs", source)


if __name__ == "__main__":
    unittest.main()
