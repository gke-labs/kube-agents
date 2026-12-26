"""The console door's bench pieces (#10581): the [bench:console] directive,
its routing, and the check that grades the turn's own reply."""

from __future__ import annotations


import pytest

from kube_agents_bench import console_directive, harness, transcript
from kube_agents_bench import console_transport as console
from kube_agents_bench.verifiers import ReportContainsVerifier

D = console_directive.DIRECTIVE + console_directive.DIRECTIVE_END


class TestDirective:
    def test_the_ask_after_the_directive_is_what_parse_returns(self):
        assert console_directive.parse(f"{D}\nIn one reply, give me both values.") == "In one reply, give me both values."
        assert console_directive.parse("no directive here") is None

    @pytest.mark.parametrize("prompt,why", [
        (f"{console_directive.DIRECTIVE} caller=x]\nask", "takes no fields"),
        (f"{console_directive.DIRECTIVE}\nask", "no closing"),
        (f"{D}   ", "nothing to ask"),
        (f"{D}\n[bench:a2a-door caller=x]\nask", "another bench directive"),
    ])
    def test_a_malformed_directive_is_refused(self, prompt, why):
        with pytest.raises(ValueError, match=why):
            console_directive.parse(prompt)


class TestRouting:
    def test_a_console_ask_goes_to_the_console_whatever_the_lanes_transport_without_the_directive(self, monkeypatch):
        # The lane's transport says inject; the console ask still goes to the
        # console, and what it sends is the ask alone: the directive is the
        # harness's and never reaches the agent.
        monkeypatch.setenv("AGENT_TRANSPORT", harness.TRANSPORT_INJECT)
        sent: list[str] = []

        def fake_console(prompt: str) -> harness.AgentResult:
            sent.append(prompt)
            return harness.AgentResult(output="ok", trajectory=[], tokens={}, errors=[], metadata={})

        monkeypatch.setattr(harness, "_execute_console", fake_console)
        monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject",
                            lambda self, prompt, **kw: pytest.fail("the inject door was used"))
        harness.KubeAgentsHarness()._execute(f"{D}\nIn one reply, give me both values.")
        assert sent == ["In one reply, give me both values."]
        assert console_directive.DIRECTIVE not in sent[0]

    def test_a_malformed_console_ask_errors_and_sends_nothing(self, monkeypatch):
        monkeypatch.setattr(harness, "_execute_console", lambda prompt: pytest.fail("sent"))
        result = harness.KubeAgentsHarness()._execute(f"{console_directive.DIRECTIVE} x]\nask")
        assert result.errors and "takes no fields" in result.errors[0]

    def test_a_malformed_or_longer_directive_is_refused_not_sent(self, monkeypatch):
        # An unclosed directive, or a longer name with the same prefix, is a
        # console ask that parse refuses: the prompt never reaches the agent
        # as text on the lane's transport.
        monkeypatch.setattr(harness, "_execute_console", lambda prompt: pytest.fail("sent"))
        monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject",
                            lambda self, prompt, **kw: pytest.fail("sent on the lane's transport"))
        # A longer name or an unclosed directive is one this harness doesn't
        # know: refused as infrastructure, the way a case newer than its
        # grader is, before any reader sees it.
        for prompt in ["[bench:console-x]\nask", "[bench:console\nask"]:
            result = harness.KubeAgentsHarness()._execute(prompt)
            assert result.errors and result.errors[0].startswith(harness.INFRA_FAILURE_MARKER), (prompt, result.errors)
            assert "does not know" in result.errors[0], (prompt, result.errors)
        # A known directive with fields or unclosed after a space is parse's.
        result = harness.KubeAgentsHarness()._execute(f"{console_directive.DIRECTIVE} caller=x\nask")
        assert result.errors and "no closing" in result.errors[0], result.errors

    def test_a_console_ask_takes_a_fixed_path(self):
        assert harness._skips_agent_transport(f"{D}\nask")


def _snap(turn_reply: str | None, final: str) -> None:
    transcript.set(final, [], final_message=final, turn_reply=turn_reply)


class TestTurnScope:
    def setup_method(self):
        transcript.clear()

    def test_markers_only_in_the_late_card_reports_fail_the_turn_scope(self):
        # A broken card wait: the turn ends on its acknowledgement and the
        # values arrive later as card reports. The final scope reads those
        # and passes; the turn scope reads the turn alone and fails.
        final = "I've opened two cards.\n\nResult of delegated task console-6:\nalpha-7341 and beta-9902"
        _snap("I've opened two cards.", final)
        markers = ["alpha-7341", "beta-9902"]
        assert ReportContainsVerifier(type="report_contains", required_phrases=markers).verify(5).success
        turn = ReportContainsVerifier(type="report_contains", required_phrases=markers, scope="turn").verify(5)
        assert not turn.success and turn.status != "error"

    def test_markers_in_the_turns_own_reply_pass_the_turn_scope(self):
        _snap("Both: alpha-7341 and beta-9902.", "Both: alpha-7341 and beta-9902.")
        v = ReportContainsVerifier(type="report_contains", required_phrases=["alpha-7341", "beta-9902"], scope="turn")
        assert v.verify(5).success

    @pytest.mark.parametrize("turn_reply", [None, "", "   "])
    def test_a_run_with_no_turn_reply_is_an_error_under_the_turn_scope(self, turn_reply):
        _snap(turn_reply, "alpha-7341 beta-9902")
        got = ReportContainsVerifier(type="report_contains", required_phrases=["alpha-7341"], scope="turn").verify(5)
        assert got.status == "error" and not got.success


class TestTranscriptFields:
    @pytest.mark.parametrize("metadata,want", [
        ({"transport": harness.TRANSPORT_CONSOLE, "turn_reply": "both"}, {"turn_reply": "both"}),
        ({"transport": harness.TRANSPORT_CONSOLE, "turn_reply": None}, {"turn_reply": ""}),
        # Another transport carrying the same key isn't read: it can't say.
        ({"transport": harness.TRANSPORT_INJECT, "turn_reply": "both"}, {"turn_reply": None}),
    ])
    def test_the_harness_takes_the_turn_reply_only_from_the_console(self, metadata, want):
        assert harness._console_transcript_fields(metadata) == want


def _lint(prompt: str, checks: list[dict]) -> list[str]:
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "validate_bench_cases.py"
    spec = importlib.util.spec_from_file_location("validate_bench_cases_for_console", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    problems: list[str] = []
    module._console_ask_directive({"prompt": prompt, "verification_spec": [{"name": "c", "check": c} for c in checks]}, problems)
    return problems


class TestLint:
    def test_a_console_ask_with_turn_scoped_checks_passes(self):
        assert _lint(f"{D}\nask", [{"type": "report_contains", "scope": "turn", "required_phrases": ["x"]}]) == []

    def test_a_console_ask_grades_report_contains_only_on_the_turn(self):
        assert _lint(f"{D}\nask", [{"type": "report_contains", "required_phrases": ["x"]}])
        nested = {"type": "none", "check": {"type": "all", "checks": [{"type": "report_contains", "scope": "full"}]}}
        assert _lint(f"{D}\nask", [nested])

    def test_scope_turn_needs_a_console_ask(self):
        assert _lint("ask", [{"type": "report_contains", "scope": "turn", "required_phrases": ["x"]}])
        assert _lint("ask", [{"type": "report_contains", "required_phrases": ["x"]}]) == []

    def test_a_trace_check_on_a_console_ask_is_refused(self):
        assert _lint(f"{D}\nask", [{"type": "tool_called", "tool_names": ["kubectl"]}])

    def test_a_malformed_or_misplaced_console_directive_is_refused(self):
        assert _lint(f"{console_directive.DIRECTIVE} caller=x]\nask", [])
        assert _lint(f"please {D}\nask", [])
