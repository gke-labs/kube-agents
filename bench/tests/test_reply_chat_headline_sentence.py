"""``reply_chat``'s ``headline_sentence``: the chat headline is a whole sentence.

The check reads the presenter's own split (``kube_agents_bench.presenter``), so
these tests lay each answer out with that same presenter, as the emitter does,
and pin the three shapes that broke the earlier mirrored attempts (#7982):

- a label or fragment past the headline cap, which the presenter cuts and ends
  with its own ``.`` or ``…``;
- a delegated run, whose final message opens on the router's note while the
  chat message lays out the card's result;
- a step line written straight under a one-paragraph answer.

Every answer here is made up for the test.
"""

from __future__ import annotations

import pytest

from kube_agents_bench import presenter, transcript
from kube_agents_bench.verifiers import ReplyChatVerifier

_TRAJECTORY = [{"name": "inject.task"}]


def _split():
    loaded = presenter.load()
    assert loaded is not None, f"the presenter did not load from {presenter.presenter_dir()}"
    return loaded


def _headline(text: str) -> str:
    slack_presenter, slack_moments = _split()
    return slack_presenter.split_answer(slack_moments.visible_text(text))[0]


def _run(final_message: str, headline: str | None = None, laid_out: str | None = None):
    """Grades ``final_message`` whose chat message's headline is ``headline``, or the
    headline the presenter gives ``laid_out`` (default: the final message itself)."""
    if headline is None:
        headline = _headline(final_message if laid_out is None else laid_out)
    chat = {"schema": "kube-agents.chat/v1", "headline": headline}
    transcript.set("ok", _TRAJECTORY, final_message=final_message, answer_chat=chat)
    return ReplyChatVerifier(type="reply_chat", headline_sentence=True).verify(5.0)


@pytest.fixture(autouse=True)
def _clear():
    yield
    transcript.clear()


def test_a_sentence_headline_passes():
    res = _run("**A PodDisruptionBudget limits voluntary disruptions such as drains.** It does not cover node failures.")
    assert res.success, res.reason


def test_a_label_headline_fails():
    res = _run("PodDisruptionBudgets:\n\n- they limit drains\n- they do not stop node failures")
    assert not res.success and res.status != "error"
    assert "without a stop" in res.reason


def test_a_short_sentence_is_a_label_not_a_sentence():
    res = _run("PDBs limit drains.\n\nThey do not stop node failures.")
    assert not res.success and res.status != "error"
    assert "3 word(s)" in res.reason


def test_a_label_past_the_headline_cap_fails_though_the_presenter_ends_its_cut_with_a_stop():
    # The first High: the presenter cuts a long first line and adds "." or "…",
    # so the headline alone reads as a cut sentence.
    label = "PodDisruptionBudgets across " + ", ".join(f"the checkout-{i} and payments-{i} deployments" for i in range(8)) + ":"
    answer = f"{label}\n\n- they limit drains"
    headline = _headline(answer)
    assert len(headline) <= 151 and headline.rstrip().endswith((".", "…")), headline
    res = _run(answer)
    assert not res.success and res.status != "error", res.reason


def test_a_long_sentence_the_presenter_cuts_still_passes():
    clause = (
        "A PodDisruptionBudget limits how many replicas of checkout-gateway a voluntary disruption may take down at once, "
        "which covers node drains, GKE node-pool upgrades and cluster autoscaler scale-downs, "
        "but it does nothing about a node that fails on its own."
    )
    words = "A PodDisruptionBudget " + " ".join(["limits"] + ["voluntary"] * 40) + " disruptions."
    for answer in (clause, words):
        assert len(_headline(answer)) < len(answer), "the case needs the presenter to cut"
        res = _run(answer + "\n\nIt is the floor, not a guarantee.")
        assert res.success, res.reason


def test_a_delegated_run_grades_the_cards_result_not_the_routers_note():
    # The second High: the final message opens on the router's hand-off note,
    # while the chat message lays out the card's result.
    card = "PodDisruptionBudgets:\n\n- they limit drains"
    final = "I handed this to the platform agent, which is checking it now.\n\nResult of delegated task t_1:\n" + card
    res = _run(final, laid_out=card)
    assert not res.success and res.status != "error", res.reason
    good = "A PodDisruptionBudget limits voluntary disruptions such as drains."
    res = _run("On it.\n\nResult of delegated task t_1:\n" + good, laid_out=good)
    assert res.success, res.reason


def test_a_step_line_straight_under_the_answer_is_not_read_as_part_of_it():
    # The third High: a step line with no blank line before it.
    res = _run('The payments-api pod failed ("OOMKilled.")\n[next: raise the memory limit]')
    assert res.success, res.reason
    res = _run("payments-api is crash-looping\n[next: check payments. See logs]")
    assert not res.success and res.status != "error", res.reason


def test_a_headline_the_recorded_text_does_not_give_is_an_error_not_a_grade():
    res = _run("A PodDisruptionBudget limits voluntary disruptions such as drains.", headline="Something else entirely.")
    assert not res.success and res.status == "error"
    assert "different message" in res.reason


def test_a_presenter_that_cannot_be_loaded_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(presenter, "_loaded", None)
    monkeypatch.setenv(presenter.DIR_ENV, str(tmp_path))
    transcript.set("ok", _TRAJECTORY, final_message="A PodDisruptionBudget limits drains.",
                   answer_chat={"schema": "kube-agents.chat/v1", "headline": "A PodDisruptionBudget limits drains."})
    res = ReplyChatVerifier(type="reply_chat", headline_sentence=True).verify(5.0)
    assert not res.success and res.status == "error"
    assert str(tmp_path) in res.reason
    monkeypatch.setattr(presenter, "_loaded", None)


def test_no_headline_fails_the_sentence_check():
    transcript.set("ok", _TRAJECTORY, final_message="x", answer_chat={"schema": "kube-agents.chat/v1", "detail": "x"})
    res = ReplyChatVerifier(type="reply_chat", headline_sentence=True).verify(5.0)
    assert not res.success and res.status != "error"


def test_the_sentence_check_alone_satisfies_the_one_check_rule():
    ReplyChatVerifier(type="reply_chat", headline_sentence=True)


def test_the_repository_presenter_is_the_default():
    assert presenter.REPO_DIR.joinpath("slack_presenter.py").is_file()
    assert presenter.REPO_DIR.joinpath("slack_moments.py").is_file()


@pytest.mark.parametrize(
    "answer",
    [
        "**What it protects against:** voluntary disruptions such as drains and evictions.",
        "**What it protects against**: voluntary disruptions such as drains and evictions.",
        "Summary:\nA PodDisruptionBudget limits voluntary disruptions such as drains.",
        # A bold label may hold the other delimiter's character: a snake_case
        # name, or a code span with one in it.
        "**pod_disruption_budget:** voluntary disruptions such as drains are limited.",
        "**What `max_unavailable` covers:** voluntary disruptions such as drains.",
        "__What it protects against:__ voluntary disruptions such as drains and evictions.",
        # Only the closing marker ends a bold run, as in the presenter: a `*`
        # in a code span or a single-asterisk emphasis stays inside it.
        "**What `app=web-*` selects:** every web pod in the namespace.",
        "**What *really* matters:** drains are limited by the PDB.",
        "__What pod_name_prefix sets:__ the prefix of every pod the job creates.",
        # An own-line label on a list item: the presenter drops the marker.
        "- Summary:\nA PodDisruptionBudget limits voluntary disruptions.",
        "1. Summary:\nA PodDisruptionBudget limits voluntary disruptions.",
    ],
)
def test_a_sentence_that_opens_on_a_label_fails(answer):
    res = _run(answer)
    assert not res.success and res.status != "error"
    assert "opens on a label" in res.reason


def test_a_colon_in_running_prose_is_not_a_label():
    for answer in (
        # The first line ends on a colon, but the lead is the sentence inside
        # it, not a label line joined to the sentence below.
        "All four pods work. Details:\n- pod-a\n- pod-b",
        "PDBs protect against drains: they limit how many pods an eviction may take.",
        "The pod failed at 14:02 because it hit its memory limit.",
    ):
        res = _run(answer)
        assert res.success, (answer, res.reason)


def test_an_abbreviation_or_a_trailing_off_is_no_stop():
    for answer, reason in (
        ("Here is what a PodDisruptionBudget covers, i.e.\n\nDrains and evictions.", "abbreviation"),
        ("It limits voluntary disruptions such as drains...", "without a stop"),
        ("It limits voluntary disruptions such as drains…", "without a stop"),
    ):
        res = _run(answer)
        assert not res.success and res.status != "error", answer
        assert reason in res.reason, (answer, res.reason)
