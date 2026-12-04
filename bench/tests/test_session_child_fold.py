"""The session front door's delegated children, folded into graded sections (#8119)."""

from __future__ import annotations

from typing import Any

from kube_agents_bench import harness
from kube_agents_bench import inject_transport as inject


def _fold(
    route: str, posts: list[str], children: list[inject.ProbeChild] | None
) -> inject.Fold:
    fold = inject.Fold("root")
    fold.apply({"seq": 1, "kind": inject.ENTRY_TASK, "taskId": "root"})
    for n, text in enumerate(posts, start=2):
        fold.apply(
            {"seq": n, "kind": inject.ENTRY_POST, "text": text, "messageId": f"m-{n}"}
        )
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
    posts = [
        "Pods:\n```\napi-1 Running\n```",
        "```\napi-2 Running\n```\nAll up.",
        "| node | ready |\n| --- | --- |\n| a | yes |\n",
        "| node | ready |\n| --- | --- |\n| b | yes |",
    ]
    sections, runs = harness._session_child_fold(_fold(inject.ROUTE_SESSION, posts, children))
    assert sections == [
        f"Result of delegated task kid-fence:\n{fenced}",
        f"Result of delegated task kid-table:\n{table}",
    ]
    assert runs == [posts[0] + posts[1], posts[2] + posts[3]]


def test_a_folded_child_s_posts_leave_the_text_once() -> None:
    """Each folded child's posts come out of the turn's text once, with the
    posts either side kept apart."""
    text = "ack.east: 14 nodes Ready\nwest: 9 nodes ReadyBoth clusters are healthy."
    run = "east: 14 nodes Ready\nwest: 9 nodes Ready"
    assert harness._lift_posts(text, [run]) == "ack.\n\nBoth clusters are healthy."
    assert harness._lift_posts(text, ["not posted"]) == text
