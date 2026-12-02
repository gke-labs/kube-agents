"""The gateway redaction hook against the shared credential-shapes fixture.

`tests/conformance/fixtures/credential-shapes.json` is the one list of
credential shapes and must-keep text. Conformance C1 holds the credential
broker's tool-output redactor to it, and the answer scrubber
(a2a/lib/answerscrub) is held to its answer cases. This holds the LiteLLM
pre-call hook (`charts/kube-agents/files/litellm_redaction_callback.py`) to
the same list, at these positions where a tool's output reaches the model:

- an Anthropic `tool_result` whose content is a string;
- an Anthropic `tool_result` whose content is a list of text blocks;
- an OpenAI-wire `role: tool` message;
- a Gemini `functionResponse`'s response, and the same under its snake_case
  key `function_response`;
- core-agent's bash result as it sends it: a Gemini `functionResponse`
  whose response is the object `{"exit_code", "stderr", "stdout"}`
  (a2a/worker-adapter/testdata/coreagent/tool-step.jsonl), with the
  output in `stdout` and, separately, in `stderr`;
- the same Gemini `functionResponse` under the streaming call type as well.
  The hook doesn't read the call type, so this row pins that the
  `streamGenerateContent` route takes the same path; whether LiteLLM calls
  the hook on that route at all is not something a unit test can see.

The hook also walks a Responses-API `function_call_output`. No current
harness sends one, so it isn't built here.

A redact case's secret must not survive, nor any 8-character fragment of it,
as the fixture's own description states. A keep case's whole request must
come out byte-identical, except where the gateway is deliberately wider than
the broker (`DELIBERATELY_WIDER`), whose exact output is pinned at every
position. Over-masking there costs the model some context; a miss would
forward the credential.

The hook runs with IP pseudonymisation off and no operator rules, so only the
credential shapes act on the text.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_litellm_redaction as gateway  # noqa: E402  (its loader stubs LiteLLM)

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURE = _REPO_ROOT / "tests" / "conformance" / "fixtures" / "credential-shapes.json"
TOOL_OUTPUT_SCOPE = "tool-output"
FRAGMENT_LENGTH = 8

# Keep cases the gateway masks on purpose: the reason, and the exact text the
# gateway gives at every position, so only the known values may change. The
# gateway is a backstop for output that never passed the broker, so it keeps
# the audit redactor's wider forms (#6822, which chose them).
DELIBERATELY_WIDER = {
    "bearer-and-basic-in-prose": {
        "why": (
            "AuditRedactor masks any `bearer` or `basic` followed by twelve value "
            "characters; the broker's tool-output form needs a header's context or "
            "a value with a digit or symbol in it. At the gateway, a masked word "
            "costs context and a missed header value would forward a credential (#6822)."
        ),
        "gateway_text": (
            "Following the basic [REDACTED_SECRET], the Bearer [REDACTED_SECRET] flow still "
            "returned 401; basic [REDACTED_SECRET] did not help.\n"
        ),
    },
}


# The LiteLLM call types a Gemini harness's two routes arrive as.
GEMINI_CALL_TYPES = ("agenerate_content", "agenerate_content_stream")


def _gemini_streaming_shapes(text: str):
    """The Gemini functionResponse row under the streaming call type too."""
    for call_type in GEMINI_CALL_TYPES[1:]:
        yield (
            f"gemini functionResponse ({call_type})",
            {
                "contents": [
                    {
                        "role": "user",
                        "parts": [{"functionResponse": {"name": "run_command", "response": {"output": text}}}],
                    }
                ]
            },
            call_type,
            lambda r: r["contents"][0]["parts"][0]["functionResponse"]["response"]["output"],
        )


def _gemini_snake_case_shapes(text: str):
    """The Gemini functionResponse row under its snake_case key."""
    yield (
        "gemini function_response (snake_case)",
        {
            "contents": [
                {"role": "user", "parts": [{"function_response": {"name": "run_command", "response": {"output": text}}}]}
            ]
        },
        "agenerate_content",
        lambda r: r["contents"][0]["parts"][0]["function_response"]["response"]["output"],
    )


def _core_agent_shapes(text: str):
    """core-agent's bash function response, the output in stdout and in stderr."""
    for stream in ("stdout", "stderr"):
        response = {"exit_code": 0, "stderr": "", "stdout": ""}
        response[stream] = text
        yield (
            f"core-agent bash {stream}",
            {
                "contents": [
                    {"role": "user", "parts": [{"functionResponse": {"id": "t", "name": "bash", "response": response}}]}
                ]
            },
            "agenerate_content",
            lambda r, stream=stream: r["contents"][0]["parts"][0]["functionResponse"]["response"][stream],
        )


def _shapes(text: str):
    """(name, request, call type, how to read the text back) per walked position."""
    return (
        (
            "anthropic tool_result string",
            {"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": text}]}]},
            "anthropic_messages",
            lambda r: r["messages"][0]["content"][0]["content"],
        ),
        (
            "anthropic tool_result text blocks",
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "t", "content": [{"type": "text", "text": text}]}
                        ],
                    }
                ]
            },
            "anthropic_messages",
            lambda r: r["messages"][0]["content"][0]["content"][0]["text"],
        ),
        (
            "openai role tool",
            {"messages": [{"role": "tool", "tool_call_id": "t", "content": text}]},
            "completion",
            lambda r: r["messages"][0]["content"],
        ),
        (
            "gemini functionResponse",
            {
                "contents": [
                    {
                        "role": "user",
                        "parts": [{"functionResponse": {"name": "run_command", "response": {"output": text}}}],
                    }
                ]
            },
            "agenerate_content",
            lambda r: r["contents"][0]["parts"][0]["functionResponse"]["response"]["output"],
        ),
    )


class TestGatewayMeetsTheCredentialShapesFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._previous_salt = os.environ.get(gateway._SALT_ENV_VAR)
        os.environ[gateway._SALT_ENV_VAR] = "test-salt"
        cls.hook = gateway._load_callback_module({"ip": {"action": "off"}, "rules": []}).proxy_handler_instance
        cases = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]
        cls.cases = [c for c in cases if TOOL_OUTPUT_SCOPE in c["scope"]]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._previous_salt is None:
            os.environ.pop(gateway._SALT_ENV_VAR, None)
        else:
            os.environ[gateway._SALT_ENV_VAR] = cls._previous_salt

    def _through_the_hook(self, request: dict, call_type: str) -> dict:
        return asyncio.run(self.hook.async_pre_call_hook({}, None, request, call_type))

    def test_the_fixture_has_tool_output_cases_of_both_kinds(self) -> None:
        kinds = {c["expect"] for c in self.cases}
        self.assertEqual({"redact", "keep"}, kinds, "the fixture lost its redact or keep cases")

    def test_every_redact_case_is_redacted_at_every_walked_position(self) -> None:
        for case in (c for c in self.cases if c["expect"] == "redact"):
            secret = case["secret"]
            fragments = {secret[i : i + FRAGMENT_LENGTH] for i in range(len(secret) - FRAGMENT_LENGTH + 1)}
            for name, request, call_type, _ in self._every_shape(case["text"]):
                with self.subTest(case=case["id"], position=name):
                    # Every string of the returned request, not only the field
                    # read back: a hook that kept the original anywhere else in
                    # the request would forward it.
                    out = "\n".join(self._strings(self._through_the_hook(request, call_type)))
                    self.assertNotIn(secret, out)
                    self.assertEqual([], sorted(f for f in fragments if f in out), "a fragment of the secret survived")

    @staticmethod
    def _strings(document):
        """Every string in a request, keys and values, at any depth."""
        if isinstance(document, str):
            yield document
        elif isinstance(document, dict):
            for key, value in document.items():
                yield from TestGatewayMeetsTheCredentialShapesFixture._strings(key)
                yield from TestGatewayMeetsTheCredentialShapesFixture._strings(value)
        elif isinstance(document, list):
            for item in document:
                yield from TestGatewayMeetsTheCredentialShapesFixture._strings(item)

    def _every_shape(self, text: str):
        return (*_shapes(text), *_gemini_streaming_shapes(text), *_gemini_snake_case_shapes(text), *_core_agent_shapes(text))

    def test_every_keep_case_is_kept_at_every_walked_position(self) -> None:
        # The whole request, not only the read-back field: a hook that rewrote
        # `exit_code`, the empty `stderr` or a sibling field must fail too.
        for case in (c for c in self.cases if c["expect"] == "keep" and c["id"] not in DELIBERATELY_WIDER):
            for name, request, call_type, _ in self._every_shape(case["text"]):
                with self.subTest(case=case["id"], position=name):
                    want = copy.deepcopy(request)
                    self.assertEqual(want, self._through_the_hook(request, call_type))

    def test_a_deliberately_wider_case_gives_its_pinned_text_at_every_position(self) -> None:
        # The list must not outlive its reason, and the gateway must not get
        # wider still: a case the fixture dropped, or one whose gateway text
        # changed (kept, masked more, or prose mangled), fails here.
        by_id = {c["id"]: c for c in self.cases}
        for case_id, entry in DELIBERATELY_WIDER.items():
            with self.subTest(case=case_id):
                self.assertIn(case_id, by_id, "listed as deliberately wider but not a tool-output case")
                case = by_id[case_id]
                self.assertEqual("keep", case["expect"])
                self.assertNotEqual(case["text"], entry["gateway_text"])
            text = by_id.get(case_id, {}).get("text", "")
            for name, request, call_type, _ in self._every_shape(text):
                with self.subTest(case=case_id, position=name):
                    # The whole request: the pinned text in the field, and
                    # everything else as it came.
                    want = json.loads(json.dumps(request).replace(json.dumps(text)[1:-1], json.dumps(entry["gateway_text"])[1:-1]))
                    self.assertEqual(want, self._through_the_hook(request, call_type))


if __name__ == "__main__":
    unittest.main()
