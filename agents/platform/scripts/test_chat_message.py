"""Tests for chat_message, today's Slack presentation as kube-agents.chat/v1 messages.

The shared cases in tests/conformance/chat/ run through the emitter in
deploy/docker/patches/test_chat_conformance.py; these cover the composers' own
rules and keep the bridge's Go port on the same answers.
"""

import ast
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_message as cm

#: The shared label-check fixtures, beside the Go rule (a2a/lib/chattext).
CHATTEXT_TESTDATA = Path(__file__).resolve().parents[3] / "a2a" / "lib" / "chattext" / "testdata"
import slack_presenter as sp

#: The Go port's shared cases (a2a/lib/chatanswer), whose expected values are this module's.
BRIDGE_CASES = Path(__file__).resolve().parents[3] / "a2a" / "lib" / "chatanswer" / "testdata" / "chat_cases.json"
CHAT_CASES = Path(__file__).resolve().parents[3] / "tests" / "conformance" / "chat"


def _case(name):
    """A shared case from tests/conformance/chat/, whose input is the fixture these tests read."""
    return json.loads((CHAT_CASES / f"{name}.json").read_text(encoding="utf-8"))


def _row(task_id, status, **kw):
    return SimpleNamespace(task_id=task_id, title=kw.pop("title", task_id), lines=kw.pop("lines", []),
                           status=status, steps=kw.pop("steps", 0), note=kw.pop("note", ""),
                           result=kw.pop("result", ""), **kw)


class StandaloneTest(unittest.TestCase):
    def test_imports_nothing_from_the_gateway_or_slack(self):
        tree = ast.parse(Path(cm.__file__).read_text())
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots.add(node.module.split(".")[0])
        self.assertEqual(
            roots - {"__future__", "bisect", "re", "unicodedata", "urllib", "collections", "typing", "chat_notify", "slack_moments", "slack_presenter",
                     "slack_status"},
            set(),
        )


class BridgeCasesTest(unittest.TestCase):
    """The Go port's cases hold this module's answers, so the two cannot drift apart."""

    def test_the_bridge_cases_are_the_presenters_answers(self):
        cases = json.loads(BRIDGE_CASES.read_text(encoding="utf-8"))
        for case in cases["split_answer"]:
            with self.subTest(split=case["in"][:40]):
                self.assertEqual(sp.split_answer(case["in"]), (case["headline"], case["body"]))
        for case in cases["plain"]:
            with self.subTest(plain=case["in"]):
                self.assertEqual(sp._plain(case["in"]), case["out"])
        for case in cases["ask_kind"]:
            with self.subTest(ask=case["in"]):
                self.assertEqual(cm.ask_kind(case["in"]), case["kind"])
        for case in cases["answer_chat"]:
            with self.subTest(answer=case["in"][:40]):
                self.assertEqual(cm.answer_message(case["in"]), case["chat"])
        for case in cases["posted_offer"]:
            with self.subTest(posted=case["in"][:40]):
                self.assertEqual(cm._moments.posted_offer(case["in"]),
                                 (case["summary"], case["posted"], case["rest"], case["ok"]))
        self.assertGreater(len(cases["split_answer"]), 0)
        self.assertGreater(len(cases["answer_chat"]), 0)
        self.assertGreater(len(cases["posted_offer"]), 0)


class CommandWordTest(unittest.TestCase):
    """The gateway's command matchers (a2a/lib/chattext), each as the gateway reads it."""

    def test_commands(self):
        for text in ("stop", "Cancel!", " abort. ", "what's happening?", "any update", "status", "/session",
                     "/session off", "delegate: check seeded-a", "is it doing anything", "how is it going"):
            with self.subTest(text=text):
                self.assertTrue(cm.command_word(text))

    def test_not_commands(self):
        for text in ("stop the drain on seeded-a", "seeded-a", "Try again", "delegate", "delegated tasks",
                     "/sessions", "any update to the config should be reverted, it is long enough now", "continue"):
            with self.subTest(text=text):
                self.assertFalse(cm.command_word(text))


class ButtonTextTest(unittest.TestCase):
    """A button shows what a click sends: its label and reply carry no format characters
    (zero-width marks, bidirectional controls, tags), which the validator refuses
    (chatmsg.ButtonText, a2a/lib/chatmsg/validate.go)."""

    def test_a_choice_drops_format_characters_from_its_label_and_reply(self):
        for f in ("\u200b", "\u200d", "\u2060", "\u202e", "\u2066", "\ufeff", "\U000e0061"):
            with self.subTest(char=hex(ord(f))):
                choice = cm._choice("Raise the" + f + " limit", reply="Raise the" + f + " limit to 256Mi")
                self.assertEqual(choice, {"text": "Raise the limit", "reply": "Raise the limit to 256Mi"})

    def test_a_next_step_with_a_format_character_is_a_clean_button(self):
        msg = cm.answer_message("The pod is OOMKilled at its 64Mi limit.\n\n[next: raise the\u2060 memory limit]")
        self.assertEqual(msg["choices"], [{"text": "raise the memory limit", "next": True}])

    def test_a_format_character_between_spaces_keeps_the_choice(self):
        # The label's whitespace is collapsed, so the reply's is too: the reply still
        # contains the label, and the needs-you options keep their buttons.
        msg = cm.needs_you_message("Which way?\n\n1. Canary \u200b first\n2. All at once", card="K-12")
        self.assertEqual([c["text"] for c in msg["choices"]], ["Canary first", "All at once"])
        for c in msg["choices"]:
            self.assertIn(c["text"], c.get("reply", c["text"]))

    def test_a_link_label_drops_format_characters(self):
        links = cm._links([("\U0001f9d1\u200d\U0001f4bb On-call runbook", "https://example.com/runbook"),
                           ("Pro\u00adcedure", "https://example.com/p")])
        self.assertEqual([l["text"] for l in links], ["\U0001f9d1\U0001f4bb On-call runbook", "Procedure"])

    def test_the_label_host_check_answers_as_the_validator_does(self):
        # The vector the Go rule and the console page are held to (#9316).
        cases = json.loads((CHATTEXT_TESTDATA / "label-host-cases.json").read_text())
        self.assertGreaterEqual(len(cases), 10)
        for c in cases:
            with self.subTest(case=c["name"]):
                self.assertEqual(cm._label_misnames_host(c["label"], c["dest"]), c["misnames"])

    def test_the_ignorable_ranges_are_the_go_rules(self):
        # chattext.LabelIgnorable's set, which a Go test keeps current in this file.
        want = json.loads((CHATTEXT_TESTDATA / "label-ignorable-ranges.json").read_text())
        self.assertEqual([list(r) for r in cm.LABEL_IGNORABLE_RANGES], want)

    def test_letters_emoji_and_punctuation_are_kept(self):
        for label in ("Région · Zürich", "🚀 Canary first", "a – b"):
            with self.subTest(label=label):
                self.assertEqual(cm._choice(label)["text"], label)


class AnswerTest(unittest.TestCase):
    def test_the_rest_is_the_detail_and_a_long_one_goes_under_why(self):
        self.assertEqual(cm.answer_message("Yes. It restarts."),
                         {"schema": cm.SCHEMA, "headline": "Yes.", "detail": "It restarts."})
        long = "X" + "x" * cm.DETAIL_MAX
        self.assertEqual(cm.answer_message(f"Yes. {long}")["fold"], {"title": "why", "text": long})
        self.assertIsNone(cm.answer_message("Yes. X" + "x" * cm.FOLD_TEXT_MAX))
        self.assertIsNone(cm.answer_message("```\nkubectl get pods\n```"))

    def test_an_answer_asking_which_option_offers_them(self):
        """The payments-api answer: options as choices, the explanation under why, the question in sight."""
        chat = cm.answer_message(_case("answer-offers-its-options")["input"]["markdown"])
        self.assertEqual(chat["headline"], "The payments-api workload is CrashLooping.")
        self.assertEqual(
            chat["choices"],
            [{"text": "Fix the command", "primary": True}, {"text": "Increase the memory limit"},
             {"text": "Change the workload image and logic"}],
        )
        self.assertTrue(chat["detail"].startswith("Due to an OOMKill (exit code 137)"))
        self.assertTrue(chat["detail"].endswith("Which of these options would you like to proceed with?"))
        self.assertIn("1. **Fix the command** — If the container's purpose", chat["detail"])
        self.assertNotIn("## Root Cause", chat["detail"])
        self.assertEqual(chat["fold"]["title"], "why")
        self.assertTrue(chat["fold"]["text"].startswith("## Root Cause"))
        self.assertIn("## Evidence", chat["fold"]["text"])
        self.assertIn("`sleep infinity`", chat["fold"]["text"], "the options' full text stays under why")

    def test_choices_the_gateway_would_read_as_commands_keep_the_plain_layout(self):
        chat = cm.answer_message("Two ways.\n\n1. **stop**\n2. **Keep going**\n\nWhich do you want?")
        self.assertNotIn("choices", chat)
        self.assertEqual(chat["detail"], "1. **stop**\n2. **Keep going**\n\nWhich do you want?")

    def test_an_offer_with_a_fixed_option_reply_as_a_label_keeps_the_plain_layout(self):
        # Catches: an option button whose click the gateway reads as a click on an incident
        # option; the option's words lost with its button.
        offer = "Two ways to go.\n\n- **{label}**: the first way.\n- **Wait**: do nothing for now.\n\nWhich one should I go with?"
        # The third label is a fixed option reply once its format character is gone and its
        # spaces are single. Catches: the rule read on the label as written.
        for label in ("apply", "apply Option B", "apply  Option\u200b B"):
            with self.subTest(label=label):
                chat = cm.answer_message(offer.format(label=label))
                self.assertNotIn("choices", chat)
                self.assertEqual(chat["detail"], offer.format(label=label).split("\n\n", 1)[1])
        # The controls: the same offer with another label, with a label that only holds a
        # fixed option reply, or with one in another letter case, is two choices. Catches:
        # the rule applied to a longer label or to another letter case.
        for label in ("Raise it", "apply Option B to payments-api", "Apply option b"):
            with self.subTest(control=label):
                self.assertEqual(cm.answer_message(offer.format(label=label))["choices"],
                                 [{"text": label}, {"text": "Wait"}])

    def test_a_detail_keeps_its_markdown(self):
        md = _case("answer-markdown-detail")["input"]["markdown"]
        chat = cm.answer_message(md)
        self.assertEqual(chat["headline"], "checkout-gateway restarts on an OOM.")
        self.assertIn("## Evidence\n- Last state:", chat["detail"])
        self.assertIn("  ```yaml\n", chat["detail"])
        self.assertNotIn("choices", chat)


class ConfirmMarkerTest(unittest.TestCase):
    """A final ``[confirm: <summary>]`` line is the gateway's offer marker (#4429): the layout
    leaves it out and makes no choice of it, and the answer's text keeps it."""

    MARKER = "[confirm: upgrade seeded-c to 1.33.4]"

    def test_left_out_of_the_layout(self):
        chat = cm.answer_message(f"seeded-c is behind. It runs 1.32.9.\n\n{self.MARKER}")
        self.assertEqual(chat, cm.answer_message("seeded-c is behind. It runs 1.32.9."))
        self.assertEqual((chat["headline"], chat["detail"]), ("seeded-c is behind.", "It runs 1.32.9."))
        self.assertNotIn("choices", chat)

    def test_the_text_keeps_it(self):
        answer = f"Up.\n\n{self.MARKER}"
        self.assertEqual(cm._moments.visible_text(answer), answer)

    def test_a_step_line_above_it_stays_the_step(self):
        chat = cm.answer_message(f"Up.\n\n[next: check seeded-b]\n{self.MARKER}")
        self.assertEqual(chat, {"schema": cm.SCHEMA, "headline": "Up.", "choices": [{"text": "check seeded-b", "next": True}]})

    def test_anywhere_else_it_is_prose(self):
        for answer, detail in (
            (f"Up.\n\n{self.MARKER}\n\nSay the word.", f"{self.MARKER}\n\nSay the word."),
            (f"Up. Below.\n\n```\n{self.MARKER}", f"Below.\n\n```\n{self.MARKER}"),
            (f"Up.\n\n{self.MARKER}\n[next: check seeded-b]\nMore.", f"{self.MARKER}\n[next: check seeded-b]\nMore."),
        ):
            with self.subTest(answer=answer):
                self.assertEqual(cm.answer_message(answer)["detail"], detail)

    def test_a_step_line_below_it_comes_off_the_posted_text_so_the_gateway_takes_it(self):
        # The posted text drops the trailing step line and ends on the marker, which the gateway
        # takes: the layout leaves it out and the step is the choice (#4429).
        answer = f"Up.\n\n{self.MARKER}\n[next: check seeded-b]"
        self.assertEqual(cm._moments.posted_offer(answer),
                         ("upgrade seeded-c to 1.33.4", f"Up.\n\n{self.MARKER}", "Up.", True))
        self.assertEqual(cm.answer_message(answer),
                         {"schema": cm.SCHEMA, "headline": "Up.", "choices": [{"text": "check seeded-b", "next": True}]})

    def test_only_a_marker_is_no_offer_and_shows(self):
        self.assertEqual(cm.answer_message(self.MARKER)["headline"], self.MARKER)

    def test_offer_marker_is_the_gateways_rule(self):
        om = cm._moments.offer_marker
        long = "x" * cm._moments.OFFER_SUMMARY_MAX
        self.assertEqual(om("Up.\n\n[confirm: a]"), ("a", "Up.", True))
        self.assertEqual(om("\r\nUp.\n[confirm:  a b ]\r\n\n"), ("a b", "Up.", True))
        self.assertEqual(om(f"Up.\n[confirm: {long}]"), (long, "Up.", True))
        self.assertEqual(om("Up.\n[next: a]\n[confirm: b]"), ("b", "Up.\n[next: a]", True))
        for text in (f"Up.\n[confirm: {long}x]", "Up.\n[confirm: ]", "Up.\n[confirm: a [b]]",
                     "Up.\n[confirm: a\u200eb]", "Up.\n[confirm: a\x7fb]", "Up.\n[confirm: a\ud800b]",
                     "Up.\n[confirm: a]\x1f", "Up.\n[confirm: a]\n[confirm: b]", "Up.\n[confirm: a]\nMore.",
                     "Up.\n```\n[confirm: a]", "[confirm: a]", "[CONFIRM: a]", ""):
            with self.subTest(text=text):
                self.assertEqual(om(text), ("", text, False))

    def test_visible_text_sets_the_offer_aside(self):
        vt = cm._moments.visible_text
        for text, shown in (
            ("Up.\n[next: a]\n[confirm: b]", "Up.\n\n[confirm: b]"),
            ("Up.\n\n[next: a]\n\n  [confirm: b]  \n\n", "Up.\n\n[confirm: b]"),
            ("Up.\n[confirm: b]", "Up.\n[confirm: b]"),
            ("[next: a]\n[confirm: b]", "[confirm: b]"),
            ("Up.\n[next: a]\n[confirm: [b]]", "Up.\n[next: a]\n[confirm: [b]]"),
            ("Up.\n[confirm: b]\n[next: a]", "Up.\n[confirm: b]"),
        ):
            with self.subTest(text=text):
                self.assertEqual(vt(text), shown)


class NextStepTest(unittest.TestCase):
    def test_mock_07(self):
        """The declared step is the one choice, not primary, and its line is not in the detail."""
        chat = cm.answer_message(_case("answer-declares-next-step")["input"]["markdown"])
        self.assertEqual(chat["choices"], [{"text": "upgrade plan for seeded-c", "next": True}])
        self.assertTrue(chat["detail"].endswith("are current."))

    def test_a_long_rest_folds_and_keeps_the_step(self):
        long = "X" + "x" * cm.DETAIL_MAX
        chat = cm.answer_message(f"Behind. {long}\n\n[next: upgrade plan for seeded-c]")
        self.assertEqual((chat["fold"]["text"], chat["choices"]),
                         (long, [{"text": "upgrade plan for seeded-c", "next": True}]))

    def test_options_win_over_a_step(self):
        chat = cm.answer_message("Two ways.\n\n1. **Raise it**\n2. **Roll back**\n\nWhich do you want?\n\n[next: raise it]")
        self.assertEqual(chat["choices"], [{"text": "Raise it"}, {"text": "Roll back"}])

    def test_a_command_word_step_is_no_button_and_is_not_said(self):
        # Saying it would invite the typed command its button was refused to prevent.
        for step in ("stop", "delegate [redacted] to seeded-a"):
            with self.subTest(step=step):
                self.assertEqual(cm.answer_message(f"Running.\n\n[next: {step}]"),
                                 {"schema": cm.SCHEMA, "headline": "Running."})

    def test_a_step_that_reads_as_a_fixed_option_reply_is_no_button_and_is_said_in_words(self):
        # The Go port's rule (a2a/lib/chatanswer, TestAStepThatReadsAsAFixedOptionReplyIsNoButton).
        # Catches: a step button whose click the gateway reads as a click on an incident
        # option; the words of the step lost with its button.
        for step, said in (("apply", "apply"), ("apply Option B", "apply Option B"),
                           ("**apply Option B**", "apply Option B"), ("apply  Option\u200b B", "apply Option B")):
            with self.subTest(step=step):
                self.assertEqual(
                    cm.answer_message(f"The limit is too low.\n\nOption B raises it.\n\n[next: {step}]"),
                    {"schema": cm.SCHEMA, "headline": "The limit is too low.",
                     "detail": f"Option B raises it.\n\nNext step: {said}"})

    def test_a_step_that_only_holds_a_fixed_option_reply_stays_a_button(self):
        # Catches: the rule applied to a longer step, to another letter case, or to a step
        # that is no fixed option reply once its format characters are gone.
        for step, text in (("apply Option B to payments-api", "apply Option B to payments-api"),
                           ("Apply option b", "Apply option b"), ("apply option B", "apply option B"),
                           ("apply Option BB", "apply Option BB"), ("reapply", "reapply"),
                           ("apply the fix", "apply the fix"), ("apply Option\u200b\u200bB", "apply OptionB")):
            with self.subTest(step=step):
                self.assertEqual(cm.answer_message(f"The limit is too low.\n\n[next: {step}]"),
                                 {"schema": cm.SCHEMA, "headline": "The limit is too low.",
                                  "choices": [{"text": text, "next": True}]})

    def test_a_fixed_option_reply_step_past_the_detail_cap_goes_in_the_fold_with_the_rest(self):
        # The rest alone fits the detail: the line of the step takes it past the cap.
        rest = "X" + "x" * (cm.DETAIL_MAX - 2)
        self.assertEqual(cm.answer_message(f"Behind. {rest}")["detail"], rest)
        chat = cm.answer_message(f"Behind. {rest}\n\n[next: apply Option B]")
        self.assertNotIn("detail", chat)
        self.assertNotIn("choices", chat)
        self.assertEqual(chat["fold"], {"title": "why", "text": f"{rest}\n\nNext step: apply Option B"})

    def test_a_step_the_scrub_redacted_is_said_in_words_not_shown_as_its_line(self):
        case = _case("answer-says-a-refused-step")
        chat = cm.answer_message(case["input"]["markdown"])
        self.assertEqual(chat, case["expected"][0]["chat"])
        self.assertNotIn("choices", chat)
        self.assertTrue(chat["detail"].endswith("\n\nNext step: rotate [redacted]"))
        self.assertEqual(cm.answer_message("The key leaked.\n\nRotate it today.\n\n[next: rotate [redacted]]")["detail"],
                         "Rotate it today.\n\nNext step: rotate [redacted]")

    def test_a_step_too_long_for_a_button_is_said_in_words(self):
        label = "upgrade plan for seeded-c, then the same plan for seeded-a and for seeded-b after it"
        self.assertGreater(len(label), cm._presenter.BUTTON_TEXT_MAX)
        chat = cm.answer_message(f"seeded-c is behind.\n\n[next: {label}]")
        self.assertNotIn("choices", chat)
        self.assertEqual(chat["detail"], f"Next step: {label}")

    def test_a_step_with_a_link_or_a_mention_is_not_said(self):
        for step in ("ask <@U123> about it", "open <https://x.example|x>", "open [the runbook](https://x.example/r)",
                     "[link](https://x.example/?q=1)"):
            with self.subTest(step=step):
                self.assertEqual(cm.answer_message(f"Up.\n\n[next: {step}]"), {"schema": cm.SCHEMA, "headline": "Up."})

    def test_options_win_over_a_refused_step_too(self):
        chat = cm.answer_message("Two ways.\n\n1. **Raise it**\n2. **Roll back**\n\nWhich do you want?\n\n[next: stop]")
        self.assertNotIn("Next step", str(chat))

    def test_a_step_of_only_a_redacted_value_is_not_said(self):
        self.assertEqual(cm.answer_message("Up.\n\n[next: [redacted]]"), {"schema": cm.SCHEMA, "headline": "Up."})

    def test_a_refused_step_that_takes_the_rest_past_the_fold_cap_posts_as_text(self):
        step = "rotate [redacted] " + "and restart it " * 6
        body = "x" * (cm.FOLD_TEXT_MAX - 5)
        self.assertIsNotNone(cm.answer_message(f"Behind.\n\n{body}"))
        self.assertIsNone(cm.answer_message(f"Behind.\n\n{body}\n\n[next: {step}]"))

    def test_a_refused_step_past_the_detail_cap_goes_in_the_fold_with_the_rest(self):
        long = "It restarts. " * (cm.DETAIL_MAX // 10)
        chat = cm.answer_message(f"Behind. {long}\n\n[next: rotate [redacted]]")
        self.assertNotIn("detail", chat)
        self.assertTrue(chat["fold"]["text"].endswith("Next step: rotate [redacted]"))

    def test_a_second_step_line_is_not_laid_out_at_all(self):
        chat = cm.answer_message("seeded-c is behind.\n\n[next: a]\n[next: b]")
        self.assertNotIn("choices", chat)
        self.assertNotIn("[next:", str(chat))

    def test_a_failure_reply_offers_its_step_in_place_of_try_again(self):
        self.assertEqual(cm.failure_message("I couldn't. Check it there?", True, "check seeded-a")["choices"],
                         [{"text": "check seeded-a", "next": True}])
        self.assertEqual(cm.failure_message("I couldn't. Retry?", True)["choices"], [{"text": cm.OFFER_LABEL}])
        self.assertNotIn("choices", cm.failure_message("I couldn't. Retry?", False, "check seeded-a"))


class PlanTest(unittest.TestCase):
    def test_mark_follows_the_rows(self):
        running, pending = _row("a", "in_progress"), _row("b", "pending")
        done, failed = _row("c", "complete"), _row("d", "error")
        archived = _row("e", "error", archived=True)
        self.assertEqual(cm.plan_mark("fleet", [running, pending]), {"ask": "fleet", "settle": "blocked"})
        self.assertEqual(cm.plan_mark("fleet", [running, done]), {"ask": "fleet"})
        self.assertEqual(cm.plan_mark("fleet", [done, failed]), {"settle": "failed"})
        self.assertEqual(cm.plan_mark("fleet", [done, archived]), {"settle": "done"}, "an archive is not a failure")
        self.assertIsNone(cm.plan_mark("", [running]), "no recorded kind: a running plan leaves the mark alone")
        self.assertIsNone(cm.plan_mark("fleet", []))

    def test_each_step_is_one_line(self):
        rows = [_row("a", "in_progress", lines=["two\nlines"], note="two\nlines", steps=1)]
        self.assertEqual(cm.plan_message(None, rows)["plan"]["items"][0]["steps"], ["two lines"])

    def test_text_is_unescaped(self):
        rows = [_row("a", "in_progress", title="R&D <!here>", note="x", lines=["x"], steps=1)]
        self.assertEqual(cm.plan_text(None, rows), "R&D <!here>\n◌ x")

    def test_text_draws_a_lone_row_with_nothing_to_say_once(self):
        # One card, no note yet: the plan is titled by the card, and its row would repeat it.
        self.assertEqual(cm.plan_text(None, [_row("a", "in_progress", title="check seeded-a")]), "◌ check seeded-a")
        self.assertEqual(cm.plan_text("the ask", [_row("a", "in_progress", title="check seeded-a")]), "the ask\n◌ check seeded-a")
        queued = "Queued: the system is busy. Your request will start when a worker frees up."
        rows = [_row("a", "in_progress", title="check seeded-a", note=queued, lines=[queued], steps=1)]
        self.assertEqual(cm.plan_text(None, rows), f"check seeded-a\n◌ {queued}")


class ChoicesTest(unittest.TestCase):
    def test_a_report_choice_the_gateway_would_act_on_stays_in_the_detail(self):
        chat = cm.report_message("3 findings", choices=["Look at seeded-a", "stop"], detail="checked 3")
        self.assertEqual(chat["choices"], [{"text": "Look at seeded-a", "primary": True}])
        self.assertEqual(chat["detail"], "checked 3\nstop")

    def test_a_report_reply_is_found_by_the_label_as_the_button_spells_it(self):
        label = "Fix it\n"
        chat = cm.report_message("h", choices=[label], replies={label: "Fix it: the leak"})
        self.assertEqual(chat["choices"], [{"text": "Fix it", "reply": "Fix it: the leak", "primary": True}])

    def test_a_report_reply_the_choice_refuses_leaves_the_label(self):
        chat = cm.report_message("h", choices=["Fix it"], replies={"Fix it": "x" * (cm.REPLY_MAX + 1)})
        self.assertEqual(chat["choices"], [{"text": "Fix it", "primary": True}])

    def test_a_needs_you_reply_names_the_card(self):
        chat = cm.needs_you_message("Which cluster?\n- seeded-a\n- seeded-b", "t_1")
        self.assertEqual(chat["choices"][0], {"text": "seeded-a", "reply": "seeded-a\n\n(Clicked on the question from card t_1.)"})
        self.assertNotIn("choices", cm.needs_you_settled(chat))

    def test_an_option_with_inner_space_keeps_its_buttons(self):
        chat = cm.needs_you_message("Which one?\n- Scale  to 3\n- Leave\tit", "t_1")
        self.assertEqual([c["text"] for c in chat["choices"]], ["Scale to 3", "Leave it"])
        self.assertEqual(chat["choices"][0]["reply"], "Scale to 3\n\n(Clicked on the question from card t_1.)")

    def test_a_severity_alone_is_the_rows_text(self):
        chat = cm.report_message("x", rows=[{"severity": "high"}])
        self.assertEqual(chat["rows"], [{"text": "`high`"}])

    def test_an_after_past_five_lines_keeps_the_first_five(self):
        chat = cm.report_message("x", after_rows="\n".join(f"line {i}" for i in range(7)))
        self.assertEqual(chat["after"], [f"line {i}" for i in range(5)])

    def test_a_triage_reply_names_its_option_and_holds_no_title(self):
        triage = {"headline": "Down.", "fold_title": "why", "links": [],
                  "choices": [("Roll back (recommended)", "apply Option A", True),
                              ("Scale", "apply Option B", False)]}
        chat = cm.triage_message(triage, "report")
        self.assertEqual(chat["choices"], [
            {"text": "Roll back", "reply": "apply Option A", "primary": True},
            {"text": "Scale", "reply": "apply Option B"},
        ])
        self.assertIsNone(cm.triage_message(triage, "x" * (cm.FOLD_TEXT_MAX + 1)))
        # The fallback names each option beside the reply that asks for it.
        self.assertTrue(cm.triage_text(triage, "report").startswith("Down.\nRoll back — apply Option A\nScale — apply Option B\n"))
        single = {"headline": "Down.", "fold_title": "why", "links": [], "choices": [("Roll back", "apply", True)]}
        self.assertEqual(cm.triage_message(single, "report")["choices"], [{"text": "Roll back", "reply": "apply", "primary": True}])

    def test_a_triage_fallback_names_an_option_by_the_text_of_its_button(self):
        # A zero-width space between two spaces and a right-to-left override in the title, by their code points.
        title = "Roll " + chr(0x200B) + " back" + chr(0x202E)
        triage = {"headline": "Down.", "fold_title": "why", "links": [],
                  "choices": [(title, "apply Option A", True), ("Scale", "apply Option B", False)]}
        chat = cm.triage_message(triage, "report")
        self.assertEqual(chat["choices"][0], {"text": "Roll back", "reply": "apply Option A", "primary": True})
        head = cm.triage_text(triage, "report").split("\n\n", 1)[0]
        self.assertEqual(head, "\n".join([
            "Down.",
            cm.TRIAGE_OFFER.format(label="Roll back", reply="apply Option A"),
            cm.TRIAGE_OFFER.format(label="Scale", reply="apply Option B"),
        ]))

    def test_a_triage_fallback_has_its_headline_and_its_detail_on_one_line_each_with_no_format_character(self):
        # A zero-width space between two spaces and a right-to-left override, by their code points.
        mark, override = chr(0x200B), chr(0x202E)
        offer = cm.TRIAGE_OFFER.format(label="Roll back", reply="apply Option A")
        triage = {"headline": "Down " + mark + " since " + override + "noon.", "detail": "Changed " + mark + " by a person." + override,
                  "fold_title": "why", "links": [], "choices": [("Roll back", "apply Option A", True)]}
        head = cm.triage_text(triage, "report").split("\n\n", 1)[0]
        self.assertEqual(head, "\n".join(["Down since noon.", "Changed by a person.", offer]))
        # A headline or a detail that holds nothing else gives no line.
        bare = dict(triage, headline=override, detail=mark)
        self.assertEqual(cm.triage_text(bare, "report").split("\n\n", 1)[0], offer)
        # The limit of the headline counts the characters that the line keeps.
        long = dict(triage, headline=mark * cm._presenter.HEADLINE_MAX + "Checkout is down.", detail="")
        self.assertEqual(cm.triage_text(long, "report").split("\n\n", 1)[0], "\n".join(["Checkout is down.", offer]))

    def test_a_triage_reply_that_is_not_a_fixed_option_reply_makes_no_message(self):
        # A triage choice whose reply is not a fixed option reply makes no message: the alert keeps the threaded reply.
        for reply in (
            "apply Option A: Roll back", "apply: Roll back", "Roll back — apply Option A", "Roll back",
            "apply option a", "apply Option AB", "apply Option A\nScale", "apply Option A ", "",
            "apply:", "apply Option b",
        ):
            with self.subTest(reply=reply):
                triage = {"headline": "Down.", "fold_title": "why", "links": [], "choices": [("Roll back", reply, True)]}
                self.assertIsNone(cm.triage_message(triage, "report"))

    def test_only_a_fixed_option_reply_may_leave_its_label_out(self):
        for reply in ("apply", "apply Option A", "apply Option Z"):
            self.assertEqual(cm._choice("Roll back", reply), {"text": "Roll back", "reply": reply})
        for reply in (
            "apply Option A: Scale", "apply the second one", "apply Option a", "apply Option A\nnow", "Apply",
            "apply:", "apply Option b",
        ):
            self.assertIsNone(cm._choice("Roll back", reply), reply)

    def test_a_link_whose_label_names_another_host_is_dropped(self):
        # The validator refuses the whole message for it; the composer drops the one link.
        chat = cm.report_message("x", links=[
            ("https://grafana.example/d/x", "https://console.cloud.google.com/a"),
            ("**https**://console.cloud.google.com", "https://console.cloud.google.com/b"),
            ("Read https://console.CLOUD.google.com.", "https://console.cloud.google.com:443/c"),
            ("https://good.example@evil.example", "https://evil.example/d"),
            ("Dashboard", "https://grafana.example/e"),
        ])
        self.assertEqual([link["url"] for link in chat["links"]], [
            "https://console.cloud.google.com/b", "https://console.cloud.google.com:443/c", "https://grafana.example/e",
        ])

    def test_the_host_check_reads_the_label_as_clipped(self):
        # Clipped, the label's host ends mid-name, which the validator reads as another host.
        url = "https://monitoring-dashboards.observability.internal.example.com/d/abc"
        chat = cm.report_message("x", links=[(f"Grafana restarts dashboard (prod): {url}", url)])
        self.assertNotIn("links", chat)

    def test_failure_offers_try_again_only_when_asked(self):
        self.assertEqual(cm.failure_message("It failed. Retry?", True)["choices"], [{"text": "Try again"}])
        self.assertNotIn("choices", cm.failure_message("It failed. Retry?", False))
        self.assertIsNone(cm.failure_message("It failed. X" + "x" * cm.DETAIL_MAX, True))


class PrOpenedTest(unittest.TestCase):
    def test_a_merge_request_reads_as_one(self):
        mr = "https://gitlab.com/platform/infra/-/merge_requests/12"
        chat = cm.pr_message(mr, "infra", "12", f"I opened a merge request: {mr}")
        self.assertEqual(chat["headline"], "I opened merge request !12 in infra. It's yours to review.")
        self.assertEqual(chat["note"], "I opened an MR !12")
        self.assertEqual(chat["links"], [
            {"text": "Open MR ↗", "url": mr, "primary": True},
            {"text": "Files changed ↗", "url": mr + "/diffs"},
        ])
        self.assertTrue(cm.pr_text(mr, "infra", "12", "x").startswith("I opened merge request !12 in infra."))

    def test_a_bitbucket_cloud_pull_request_links_its_diff(self):
        pr = "https://bitbucket.org/acme/infra/pull-requests/12"
        chat = cm.pr_message(pr, "infra", "12", f"Opened {pr} for review.")
        self.assertEqual(chat["headline"], "I opened PR #12 in infra. It's yours to review.")
        self.assertEqual(chat["note"], "Opened PR #12 for review.")
        self.assertEqual(chat["links"], [
            {"text": "Open PR ↗", "url": pr, "primary": True},
            {"text": "Files changed ↗", "url": pr + "/diff"},
        ])

    def test_a_pull_request_keeps_its_layout(self):
        pr = "https://github.com/acme/fleet-config/pull/412"
        chat = cm.pr_message(pr, "fleet-config", "412", f"Opened {pr} for review.")
        self.assertEqual(chat["headline"], "I opened PR #412 in fleet-config. It's yours to review.")
        self.assertEqual(chat["note"], "Opened PR #412 for review.")
        self.assertEqual([link["text"] for link in chat["links"]], ["Open PR ↗", "Files changed ↗"])
        self.assertEqual(chat["links"][1]["url"], pr + "/files")

    def test_a_draft_proposal_says_it_is_a_draft(self):
        pr = "https://github.com/acme/fleet-config/pull/412"
        headline = "I opened draft PR #412 in fleet-config. It's yours to review and mark ready."
        self.assertEqual(cm.pr_message(pr, "fleet-config", "412", f"Opened {pr}", draft=True)["headline"], headline)
        self.assertTrue(cm.pr_text(pr, "fleet-config", "412", "x", draft=True).startswith(headline))
        mr = "https://gitlab.com/platform/infra/-/merge_requests/12"
        mr_headline = "I opened draft merge request !12 in infra. It's yours to review and mark ready."
        self.assertEqual(cm.pr_message(mr, "infra", "12", f"Opened {mr}", draft=True)["headline"], mr_headline)
        self.assertTrue(cm.pr_text(mr, "infra", "12", "x", draft=True).startswith(mr_headline))

    def test_a_merged_proposal_says_it_auto_merged(self):
        pr = "https://github.com/acme/fleet-config/pull/412"
        chat = cm.pr_message(pr, "fleet-config", "412", f"Opened {pr}", state="merged")
        self.assertEqual(chat["headline"], "I opened PR #412 in fleet-config and it auto-merged.")
        self.assertTrue(cm.pr_text(pr, "fleet-config", "412", "x", state="merged").startswith(
            "I opened PR #412 in fleet-config and it auto-merged."
        ))
        mr = "https://gitlab.com/platform/infra/-/merge_requests/12"
        mr_chat = cm.pr_message(mr, "infra", "12", f"Opened {mr}", state="merged")
        self.assertEqual(mr_chat["headline"], "I opened merge request !12 in infra and it auto-merged.")
        self.assertTrue(cm.pr_text(mr, "infra", "12", "x", state="merged").startswith(
            "I opened merge request !12 in infra and it auto-merged."
        ))
        open_chat = cm.pr_message(pr, "fleet-config", "412", f"Opened {pr}", state="open")
        self.assertEqual(open_chat["headline"], "I opened PR #412 in fleet-config. It's yours to review.")


class MarkTest(unittest.TestCase):
    def test_tokens_only(self):
        self.assertEqual(cm.mark("fleet", "done"), {"ask": "fleet", "settle": "done"})
        self.assertEqual(cm.mark("Fleet!", "maybe"), {})


if __name__ == "__main__":
    unittest.main()
