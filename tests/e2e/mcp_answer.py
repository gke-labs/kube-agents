"""Reading a send_message answer from the MCP server (a2a/mcp/tools.go).

Without step streaming, send_message answers with plain text: any gateway
notices (quoted with "> "), then one head line per task,
"Task `<ref>`: **<state>**" (with " (still running; ...)" while unfinished),
the answer under it, and then paragraphs about delegated tasks and card
reports. A turn whose root delegated reads "...; the answer came from a
delegated task." and then the child's own head line and answer; a chain's
result reads "...; the answer is the delegated chain's result." and the
result under it.

`completed_answer` returns the answer of a turn that completed, or the reason
it didn't.
"""

import re
from typing import Optional, Tuple

# A task's head line, at the start of a line, so a quoted notice ("> Task ...")
# or the agent's own text can't stand in for it.
_HEAD = re.compile(r"^Task `(?P<ref>[^`]+)`: \*\*(?P<state>[^*]+)\*\*(?P<rest>[^\n]*)$", re.MULTILINE)
_DELEGATED = "the answer came from a delegated task"
_STILL_RUNNING = "still running"
# What the server writes after the answer (writeFollowed, writeReports): the
# answer ends at the first of these.
_TRAILERS = (
    "\nDelegated tasks:",
    "\nCard reports on this turn",
    "\nThe turn's tasks",
    "\nThe delegated chain (root",
    "\nThis server's buffer",
    "\nThis is a re-read of a finished turn",
)


def completed_answer(text: str) -> Tuple[Optional[str], str]:
    """(answer, "") for a completed turn with an answer, else (None, reason)."""
    # Everything from the first trailer on is the server's own paragraphs,
    # card reports among them: an agent writes those, and a report line can
    # read like a head line at column 0. Only text before it is the turn's.
    text = text[:min((i for i in (text.find(t) for t in _TRAILERS) if i >= 0), default=len(text))]
    head = _HEAD.search(text)
    if head is None:
        return None, "no task in the answer (the gateway answered with notices only, or refused)"
    state, rest = head.group("state").strip(), head.group("rest")
    if state != "completed" or _STILL_RUNNING in rest:
        return None, f"the turn's task ended {state}{rest}"
    start = head.end()
    if _DELEGATED in rest:
        child = _HEAD.search(text, start)
        if child is None:
            return None, "the answer came from a delegated task, but no delegated task was shown"
        cstate, crest = child.group("state").strip(), child.group("rest")
        if cstate != "completed" or _STILL_RUNNING in crest:
            return None, f"the delegated task that answered ended {cstate}{crest}"
        start = child.end()
    answer = text[start:].strip()
    if not answer:
        return None, "the turn completed with no answer"
    return answer, ""
