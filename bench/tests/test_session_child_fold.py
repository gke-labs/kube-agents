"""The session front door's delegated children, folded into graded sections (#8119)."""

from __future__ import annotations

from typing import Any

from kube_agents_bench import harness
from kube_agents_bench import inject_transport as inject


def _fold(
    route: str, posts: list[str | tuple[str, bool]], children: list[inject.ProbeChild] | None
) -> inject.Fold:
    """A fold of the root's posts. A post given as ``(text, True)`` is one
    the door marked as continuing the post before it: a chunk after the
    first of one long message (#9076)."""
    fold = inject.Fold("root")
    fold.apply({"seq": 1, "kind": inject.ENTRY_TASK, "taskId": "root"})
    for n, post in enumerate(posts, start=2):
        text, continues = post if isinstance(post, tuple) else (post, False)
        entry: dict[str, Any] = {"seq": n, "kind": inject.ENTRY_POST, "text": text, "messageId": f"m-{n}"}
        if continues:
            entry[inject.ENTRY_CONTINUES_FIELD] = True
        fold.apply(entry)
    fold.route = route
    fold.children = None if children is None else tuple(children)
    return fold


def test_the_probe_reads_the_children_it_can_name() -> None:
    """A list is read entry by entry: one with no task id can't go under a
    header and is dropped, and a field of the wrong type reads as empty. No
    list at all is ``None``, a door that can't say, never "no children"."""
    raw: list[Any] = [
        {
            "taskId": "kid-1",
            "addressee": "platform",
            "executorState": "completed",
            "final": True,
            "result": "ok",
            "terminalSource": "executor",
        },
        {
            "taskId": "kid-2",
            "executorState": "input-required",
            "question": "east or west?",
            "result": 7,
            "terminalSource": ["supervisor"],
        },
        {"taskId": "kid-3", "unread": True},
        {"addressee": "platform"},
        {"taskId": ""},
        "kid-4",
    ]
    probe = inject.Probe.from_body({"probe": {"children": raw}})
    assert probe is not None
    assert probe.children == (
        inject.ProbeChild(
            "kid-1",
            addressee="platform",
            state="completed",
            final=True,
            result="ok",
            terminal_source="executor",
        ),
        inject.ProbeChild("kid-2", state="input-required", question="east or west?"),
        inject.ProbeChild("kid-3", unread=True),
    )
    for absent in ({}, {"children": None}, {"children": {"taskId": "kid-1"}}):
        p = inject.Probe.from_body({"probe": absent})
        assert p is not None and p.children is None, absent
    empty = inject.Probe.from_body({"probe": {"children": []}})
    assert empty is not None and empty.children == ()


def test_a_child_is_folded_only_where_the_room_showed_it() -> None:
    """One section per child the room was shown, under a card's headers: a
    completed child's posted answer as its result, a single child's posted
    question ("❓ …") as its question. A child the room never showed (a fan-out
    child's question, a muted result, one still running or unread) is not
    folded."""
    children = [
        inject.ProbeChild(
            "kid-answered", state="completed", final=True, result="east: 14 nodes Ready"
        ),
        inject.ProbeChild(
            "kid-asked", state="input-required", question="prod or staging?"
        ),
        inject.ProbeChild(
            "kid-fanout", state="input-required", question="which region, us or eu?"
        ),
        inject.ProbeChild(
            "kid-muted", state="completed", final=True, result="west: 9 nodes Ready"
        ),
        inject.ProbeChild(
            "kid-failed", state="failed", final=True, reason="reason: lease-expired"
        ),
        inject.ProbeChild("kid-running", state="working"),
        inject.ProbeChild("kid-unread", unread=True),
    ]
    posts = [
        "⏳ submitted",
        "east: 14 nodes Ready",
        "❓ prod or staging?",
        "Here is what I found.",
    ]
    sections = harness._session_child_sections(
        _fold(inject.ROUTE_SESSION, posts, children)
    )
    assert sections == [
        "Result of delegated task kid-answered:\neast: 14 nodes Ready",
        "Question from delegated task kid-asked:\nprod or staging?",
    ]


def test_a_child_s_answer_chunked_or_reflowed_still_matches() -> None:
    """The gateway chunks a long post, and the posts are joined back with
    nothing between them; runs of whitespace are compared as one, so a chunk
    cut on a line break still matches the child's text."""
    result = (
        "Root cause: OOMKilled on payments-api.\n\nRemediation: raise the memory limit."
    )
    child = inject.ProbeChild("kid-1", state="completed", final=True, result=result)
    posts = [
        "Root cause: OOMKilled on payments-api.\n",
        "\nRemediation:   raise the memory limit.\n",
    ]
    assert harness._session_child_sections(
        _fold(inject.ROUTE_SESSION, posts, [child])
    ) == [f"Result of delegated task kid-1:\n{result}"]


def test_no_route_or_no_list_folds_nothing() -> None:
    """The platform door's sections come from its cards; a door that sent no
    route or no list (older than the field) folds nothing, as before."""
    child = inject.ProbeChild("kid-1", state="completed", final=True, result="ok")
    for route, children in (
        (inject.ROUTE_PLATFORM, [child]),
        ("", [child]),
        (inject.ROUTE_SESSION, None),
        (inject.ROUTE_SESSION, []),
    ):
        assert harness._session_child_sections(_fold(route, ["ok"], children)) == [], (
            route,
            children,
        )


def test_the_stream_result_is_not_what_the_room_showed() -> None:
    """When the terminal was adopted from the stream, the deliverable is the
    stream's result, which the relay never posted: the shown text is the
    posts alone, so a child's text found only there is not folded."""
    child = inject.ProbeChild(
        "kid-1", state="completed", final=True, result="east: 14 nodes Ready"
    )
    fold = _fold(inject.ROUTE_SESSION, ["⏳ submitted"], [child])
    fold.stream_result = "east: 14 nodes Ready"
    assert fold.deliverable == "east: 14 nodes Ready"
    assert harness._session_child_sections(fold) == []


def test_text_the_session_s_own_answer_carries_is_not_the_relay_s() -> None:
    """A child's text counts as shown only as the relay posts it: whole posts
    of its own (a question as "❓ " and the ask). A short result inside a
    longer post, or a fan-out question or muted result the session quotes in
    its own answer, was never shown as the child's and is not folded."""
    children = [
        inject.ProbeChild("kid-short", state="completed", final=True, result="ok"),
        inject.ProbeChild(
            "kid-fanout", state="input-required", question="prod or staging?"
        ),
        inject.ProbeChild(
            "kid-muted",
            state="completed",
            final=True,
            result="**Yes.** east is healthy.",
        ),
    ]
    posts = [
        "Everything looks fine.",
        "Before I continue: prod or staging?",
        "Earlier I heard: **Yes.** east is healthy.",
    ]
    assert (
        harness._session_child_sections(_fold(inject.ROUTE_SESSION, posts, children))
        == []
    )


def test_only_a_completed_child_with_an_answer_is_folded_as_a_result() -> None:
    """A failed child whose text matches a post is not folded as a result (the
    relay posts a failed child's reason as a notice, not as its answer), and a
    completed child with no text has nothing to fold."""
    children = [
        inject.ProbeChild(
            "kid-failed", state="failed", final=True, result="east: 14 nodes Ready"
        ),
        inject.ProbeChild("kid-empty", state="completed", final=True, result=""),
    ]
    posts = ["east: 14 nodes Ready", "", "Here is what I found."]
    assert (
        harness._session_child_sections(_fold(inject.ROUTE_SESSION, posts, children))
        == []
    )


def test_a_child_s_answer_cut_inside_a_fence_or_a_table_still_matches() -> None:
    """The gateway's chunker closes a fence it cut inside and reopens it in
    the next post, and repeats a cut table's header and delimiter rows at the
    head of the next post. Both are undone at the post boundary, so the room
    having seen the whole answer is what decides."""
    fenced = "Pods:\n```\napi-1 Running\napi-2 Running\n```\nAll up."
    table = "| node | ready |\n| --- | --- |\n| a | yes |\n| b | yes |"
    children = [
        inject.ProbeChild("kid-fence", state="completed", final=True, result=fenced),
        inject.ProbeChild("kid-table", state="completed", final=True, result=table),
    ]
    posts: list[str | tuple[str, bool]] = [
        "Pods:\n```\napi-1 Running\n```",
        ("```\napi-2 Running\n```\nAll up.", True),
        "| node | ready |\n| --- | --- |\n| a | yes |\n",
        ("| node | ready |\n| --- | --- |\n| b | yes |", True),
    ]
    sections, lifted = harness._session_child_fold(_fold(inject.ROUTE_SESSION, posts, children))
    assert sections == [
        f"Result of delegated task kid-fence:\n{fenced}",
        f"Result of delegated task kid-table:\n{table}",
    ]
    assert lifted == {0, 1, 2, 3}


def test_a_folded_child_s_posts_leave_the_text_by_position() -> None:
    """A child's posts are taken out where they were matched, not wherever
    their text first appears: a session post that happens to contain the
    child's answer stays whole, and the child's own post is the one lifted."""
    child = inject.ProbeChild("kid-1", state="completed", final=True, result="done")
    posts = ["Checking: not done yet, asking platform.", "done", "All finished."]
    fold = _fold(inject.ROUTE_SESSION, posts, [child])
    sections, lifted = harness._session_child_fold(fold)
    assert sections == ["Result of delegated task kid-1:\ndone"] and lifted == {1}
    text = "".join(posts)
    assert harness._lift_posts(text, posts, lifted) == "Checking: not done yet, asking platform.\n\nAll finished."
    # Text that is not the posts' join (a stream-adopted result) is left alone.
    assert harness._lift_posts("something else", posts, lifted) == "something else"


def test_a_platform_child_whose_cards_were_found_is_left_in_the_text() -> None:
    """The conversation's session filed cards, which only a child addressed
    to the platform agent can have done: its result is the acknowledgement it
    ended on, the cards carry the answer, and the acknowledgement is not a
    delivered result. A profile's child is folded as before, and so is a
    platform child's question."""
    kids = [
        inject.ProbeChild("kid-platform", addressee="platform", state="completed", final=True, result="checking 3 clusters."),
        inject.ProbeChild("kid-profile", addressee="cost", state="completed", final=True, result="spend is flat"),
    ]
    posts = ["On it.", "checking 3 clusters.", "spend is flat", "More to come."]
    fold = _fold(inject.ROUTE_SESSION, posts, kids)

    sections, lifted = harness._session_child_fold(fold, cards_found=True)
    assert sections == ["Result of delegated task kid-profile:\nspend is flat"] and lifted == {2}

    # With no card found, the platform child's result is its answer.
    sections, lifted = harness._session_child_fold(fold)
    assert [s.partition(":")[0] for s in sections] == [
        "Result of delegated task kid-platform",
        "Result of delegated task kid-profile",
    ] and lifted == {1, 2}

    # A child the door named no addressee for might be the platform agent's.
    unnamed = inject.ProbeChild("kid-unnamed", state="completed", final=True, result="checking 3 clusters.")
    fold = _fold(inject.ROUTE_SESSION, ["checking 3 clusters."], [unnamed])
    assert harness._session_child_fold(fold, cards_found=True) == ([], set())

    asked = inject.ProbeChild("kid-ask", addressee="platform", state="input-required", question="Which cluster?")
    fold = _fold(inject.ROUTE_SESSION, ["❓ Which cluster?"], [asked])
    assert harness._session_child_fold(fold, cards_found=True)[0] == ["Question from delegated task kid-ask:\nWhich cluster?"]


def test_two_children_with_the_same_answer_each_take_their_own_post() -> None:
    """Two children that returned the same text each match a post of their
    own, so both posts are lifted and both sections are kept."""
    kids = [inject.ProbeChild(f"kid-{n}", state="completed", final=True, result="ok") for n in (1, 2)]
    posts = ["On it.", "ok", "ok", "Both fine."]
    sections, lifted = harness._session_child_fold(_fold(inject.ROUTE_SESSION, posts, kids))
    assert len(sections) == 2 and lifted == {1, 2}


def test_a_fence_hard_cut_mid_word_still_matches() -> None:
    """A fenced line with no break to cut on is cut at a byte offset, mid
    word, and the chunker reopens the fence with a line break of its own
    ("```\\n"). That break isn't the text's, so the halves of the word join
    back up; a cut that fell on the text's own line break keeps it."""
    blob = "x" * 40
    result = f"Payload:\n```\n{blob}\n```"
    child = inject.ProbeChild("kid-1", state="completed", final=True, result=result)
    hard_cut: list[str | tuple[str, bool]] = [f"Payload:\n```\n{blob[:25]}\n```", (f"```\n{blob[25:]}\n```", True)]
    assert harness._session_child_sections(_fold(inject.ROUTE_SESSION, hard_cut, [child])) == [
        f"Result of delegated task kid-1:\n{result}"
    ]
    two_lines = f"Log:\n```\nline one\nline two\n```"
    kid = inject.ProbeChild("kid-2", state="completed", final=True, result=two_lines)
    line_cut: list[str | tuple[str, bool]] = ["Log:\n```\nline one\n```", ("```\nline two\n```", True)]
    assert harness._session_child_sections(_fold(inject.ROUTE_SESSION, line_cut, [kid])) == [
        f"Result of delegated task kid-2:\n{two_lines}"
    ]


def test_a_profile_addressed_turn_folds_its_children_on_either_door() -> None:
    """A turn addressed to a profile delegates through child tasks whatever
    the install's front door, so its children are folded on the platform door
    too (#7904); a platform-door turn that isn't addressed to a profile still
    takes its sections from its cards."""
    child = inject.ProbeChild("kid-1", state="completed", final=True, result="3 namespaces")
    posts = ["3 namespaces", "There are 3 namespaces, kubeagents-system among them."]
    for route in (inject.ROUTE_PLATFORM, inject.ROUTE_SESSION):
        sections, lifted = harness._session_child_fold(_fold(route, posts, [child]), profile=True)
        assert sections == ["Result of delegated task kid-1:\n3 namespaces"] and lifted == {0}, route
    assert harness._session_child_fold(_fold(inject.ROUTE_PLATFORM, posts, [child])) == ([], set())


def test_a_profile_task_s_status_note_is_lifted_with_its_children() -> None:
    """The working note the relay posts while a profile task's children run
    ("ℹ️ waiting on 1 delegated task") is progress, not the answer: it leaves
    the turn's text, so the text is the profile's own answer and the child's
    answer is its section. It is lifted even when no child's text was shown.
    A session-routed turn's notes are left as they were."""
    child = inject.ProbeChild("kid-1", state="completed", final=True, result="3 namespaces")
    note = "ℹ️ waiting on 1 delegated task"
    answer = "There are 3 namespaces, kubeagents-system among them."
    posts = [note, "3 namespaces", answer]
    fold = _fold(inject.ROUTE_SESSION, posts, [child])
    sections, lifted = harness._session_child_fold(fold, profile=True)
    assert lifted == {0, 1}
    text = harness._fold_sections(harness._lift_posts("".join(posts), posts, lifted), sections)
    assert text.startswith(answer) and note not in text and text.count("3 namespaces") == 2
    assert text.endswith("Result of delegated task kid-1:\n3 namespaces")
    # No child's text shown (the gateway posted only the note and the answer).
    shown = [note, answer]
    sections, lifted = harness._session_child_fold(_fold(inject.ROUTE_SESSION, shown, [child]), profile=True)
    assert sections == [] and lifted == {0}
    assert harness._lift_posts("".join(shown), shown, lifted) == answer
    # A session-routed turn not addressed to a profile keeps its notes.
    _, lifted = harness._session_child_fold(fold)
    assert lifted == {1}


def test_only_the_working_note_is_lifted() -> None:
    """The relay prefixes every non-final status text with "ℹ️ ", but only the
    worker's working note is progress to drop: a steer refusal stays, as does
    an answer that happens to open with the emoji. A profile turn that
    delegated nothing folds nothing, notes included."""
    child = inject.ProbeChild("kid-1", state="completed", final=True, result="3 namespaces")
    posts = [
        "ℹ️ waiting on 2 delegated tasks",
        "ℹ️ steer refused: the task is waiting on its delegated tasks",
        "3 namespaces",
        "ℹ️ Summary: 3 namespaces, kubeagents-system among them.",
    ]
    sections, lifted = harness._session_child_fold(_fold(inject.ROUTE_SESSION, posts, [child]), profile=True)
    assert lifted == {0, 2} and len(sections) == 1
    assert harness._session_child_fold(_fold(inject.ROUTE_SESSION, posts, []), profile=True) == ([], set())
    # A count of any width is the note; an answer that opens with the note's
    # words and goes on is not.
    posts = [
        "ℹ️ waiting on 12 delegated tasks",
        "ℹ️ waiting on 1 delegated task, then I will summarise what came back.",
        "3 namespaces",
    ]
    _, lifted = harness._session_child_fold(_fold(inject.ROUTE_SESSION, posts, [child]), profile=True)
    assert lifted == {0, 2}

