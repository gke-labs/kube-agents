from __future__ import annotations

import json
import time
import unittest
from datetime import UTC, datetime
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from admin_console.connections import CommandResult
from admin_console.domain import AttributionLevel, TriggerKind
from admin_console.telemetry import (
    LOGGING_TIMEOUT_SECONDS,
    TELEMETRY_LOAD_DEADLINE_SECONDS,
    CloudTelemetryProvider,
    _PageCursor,
    normalize_logging_row,
    normalize_trace,
    redact_evidence,
)

CLOUD_TRACE_SOURCE = "Cloud Trace"


class TokenRunner:
    def run(self, arguments: list[str], *, timeout: int = 15) -> CommandResult:
        if arguments == ["auth", "application-default", "print-access-token"]:
            return CommandResult(0, "test-token\n")
        return CommandResult(1, stderr="unexpected command")


class AllTokenRunner(TokenRunner):
    def run(self, arguments: list[str], *, timeout: int = 15) -> CommandResult:
        if arguments == ["auth", "print-access-token"]:
            return CommandResult(0, "logging-token\n")
        return super().run(arguments, timeout=timeout)


class JsonResponse:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


def trace_payload(trace_id: str) -> dict:
    return {
        "traceId": trace_id,
        "spans": [
            {
                "spanId": f"span-{trace_id}",
                "name": "agent",
                "startTime": "2026-08-01T10:00:00Z",
                "endTime": "2026-08-01T10:00:01Z",
                "labels": {"session.id": f"session-{trace_id}"},
            }
        ],
    }


def is_lifted_query(filter_text: str) -> bool:
    """The Logging query over lifted records, as opposed to the one over the wrapped text."""
    return 'jsonPayload.log:"audit_event"' not in filter_text


def logging_payload(insert_id: str) -> dict:
    return {
        "insertId": insert_id,
        "timestamp": "2026-08-01T10:00:00Z",
        "resource": {"labels": {}},
        "jsonPayload": {
            "audit_event": "tool_call_end",
            "tool_name": "terminal",
        },
    }


def cloud_trace_source(snapshot):
    return next(source for source in snapshot.sources if source.name == CLOUD_TRACE_SOURCE)


class TelemetryNormalizationTest(unittest.TestCase):
    def test_logging_continues_from_server_cursors_without_rereading(self):
        provider = CloudTelemetryProvider(
            "demo-project",
            log_limit=1,
            log_pages=1,
            runner=AllTokenRunner(),
        )
        provider._start = datetime(2026, 8, 1, tzinfo=UTC)
        provider._end = datetime(2026, 8, 2, tzinfo=UTC)
        requests = []

        def read(request, *, timeout):
            body = json.loads(request.data)
            requests.append((request, body, timeout))
            direct = is_lifted_query(body["filter"])
            token = body.get("pageToken", "")
            if not token:
                return JsonResponse(
                    {
                        "entries": [logging_payload("shared")],
                        "nextPageToken": "direct-next" if direct else "wrapped-next",
                    }
                )
            return JsonResponse(
                {
                    "entries": [
                        logging_payload("direct-two" if direct else "wrapped-two")
                    ]
                }
            )

        with patch(
            "admin_console.telemetry.urllib.request.urlopen",
            side_effect=read,
        ):
            provider._advance_logging(1, time.monotonic() + 90)
            first_state = provider._logging_source_state()
            provider._advance_logging(1, time.monotonic() + 90)

        state = provider._logging_source_state()
        self.assertEqual(first_state.records_read, 1)
        self.assertTrue(first_state.truncated)
        self.assertEqual(state.records_read, 3)
        self.assertEqual(state.pages_read, 4)
        self.assertFalse(state.truncated)
        self.assertTrue(all(request.method == "POST" for request, _, _ in requests))
        self.assertTrue(
            all(request.full_url.endswith("/entries:list") for request, _, _ in requests)
        )
        self.assertTrue(
            all(timeout <= LOGGING_TIMEOUT_SECONDS for _, _, timeout in requests)
        )
        self.assertTrue(all(timeout > 59 for _, _, timeout in requests))
        continuation_bodies = [body for _, body, _ in requests if "pageToken" in body]
        self.assertEqual(
            {body["pageToken"] for body in continuation_bodies},
            {"direct-next", "wrapped-next"},
        )
        self.assertTrue(
            all("pageToken" not in request.full_url for request, _, _ in requests)
        )

    def test_logging_timeout_retains_successful_pages(self):
        provider = CloudTelemetryProvider(
            "demo-project",
            log_limit=1,
            runner=AllTokenRunner(),
        )
        cursor = _PageCursor()
        responses = [
            JsonResponse(
                {
                    "entries": [logging_payload("first")],
                    "nextPageToken": "next",
                }
            ),
            TimeoutError(),
        ]

        with patch(
            "admin_console.telemetry.urllib.request.urlopen",
            side_effect=responses,
        ):
            rows = provider._advance_logging_query(
                "resource.type=\"k8s_container\"",
                cursor,
                "token",
                2,
                time.monotonic() + 90,
            )

        self.assertEqual([row["insertId"] for row in rows], ["first"])
        self.assertEqual(cursor.pages_read, 1)
        self.assertEqual(cursor.next_token, "next")
        self.assertEqual(cursor.error, "Cloud Logging read timed out.")

    def test_logging_keeps_one_query_when_the_other_times_out(self):
        provider = CloudTelemetryProvider(
            "demo-project",
            log_limit=1,
            log_pages=1,
            runner=AllTokenRunner(),
        )
        provider._start = datetime(2026, 8, 1, tzinfo=UTC)
        provider._end = datetime(2026, 8, 2, tzinfo=UTC)

        def read(request, *, timeout):
            body = json.loads(request.data)
            if is_lifted_query(body["filter"]):
                raise TimeoutError
            return JsonResponse({"entries": [logging_payload("wrapped")]})

        with patch(
            "admin_console.telemetry.urllib.request.urlopen",
            side_effect=read,
        ):
            provider._advance_logging(1, time.monotonic() + 90)

        state = provider._logging_source_state()
        self.assertEqual(state.status, "partial")
        self.assertEqual(state.records_read, 1)
        self.assertIn("Retained 1 audit record", state.detail)
        self.assertIn("timed out", state.detail)

    def test_trace_progressively_reads_requested_pages(self):
        provider = CloudTelemetryProvider(
            "demo-project",
            trace_limit=1,
            trace_pages=2,
            runner=TokenRunner(),
        )
        responses = [
            JsonResponse(
                {"traces": [trace_payload("one")], "nextPageToken": "page-two"}
            ),
            JsonResponse({"traces": [trace_payload("two")]}),
        ]
        provider._start = datetime(2026, 8, 1, tzinfo=UTC)
        provider._end = datetime(2026, 8, 2, tzinfo=UTC)

        with patch(
            "admin_console.telemetry.urllib.request.urlopen",
            side_effect=responses,
        ) as urlopen:
            provider._advance_trace(
                provider.trace_pages,
                time.monotonic() + TELEMETRY_LOAD_DEADLINE_SECONDS,
            )

        snapshot = provider._build_snapshot()
        events = snapshot.events
        state = cloud_trace_source(snapshot)

        self.assertEqual(len(events), 2)
        self.assertEqual(state.records_read, 2)
        self.assertEqual(state.pages_read, 2)
        self.assertFalse(state.truncated)
        self.assertIn("across 2 page(s)", state.detail)
        first_query = parse_qs(urlparse(urlopen.call_args_list[0].args[0].full_url).query)
        second_query = parse_qs(urlparse(urlopen.call_args_list[1].args[0].full_url).query)
        self.assertNotIn("pageToken", first_query)
        self.assertEqual(second_query["pageToken"], ["page-two"])

    def test_trace_reports_more_results_after_page_budget(self):
        provider = CloudTelemetryProvider(
            "demo-project",
            trace_limit=1,
            trace_pages=1,
            runner=TokenRunner(),
        )
        provider._start = datetime(2026, 8, 1, tzinfo=UTC)
        provider._end = datetime(2026, 8, 2, tzinfo=UTC)
        response = JsonResponse(
            {"traces": [trace_payload("one")], "nextPageToken": "more"}
        )

        with patch(
            "admin_console.telemetry.urllib.request.urlopen",
            return_value=response,
        ):
            provider._advance_trace(
                provider.trace_pages,
                time.monotonic() + TELEMETRY_LOAD_DEADLINE_SECONDS,
            )

        state = cloud_trace_source(provider._build_snapshot())

        self.assertTrue(state.truncated)
        self.assertEqual(state.records_read, 1)

    def test_trace_continues_from_the_retained_cursor(self):
        provider = CloudTelemetryProvider(
            "demo-project",
            trace_limit=1,
            trace_pages=1,
            runner=TokenRunner(),
        )
        cursor = _PageCursor()
        traces = {}
        responses = [
            JsonResponse(
                {"traces": [trace_payload("one")], "nextPageToken": "next"}
            ),
            JsonResponse({"traces": [trace_payload("two")]}),
        ]
        start = datetime(2026, 8, 1, tzinfo=UTC)
        end = datetime(2026, 8, 2, tzinfo=UTC)

        with patch(
            "admin_console.telemetry.urllib.request.urlopen",
            side_effect=responses,
        ) as urlopen:
            provider._read_trace_pages(
                start, end, cursor, traces, 1, time.monotonic() + 90
            )
            provider._read_trace_pages(
                start, end, cursor, traces, 1, time.monotonic() + 90
            )

        self.assertEqual(set(traces), {"one", "two"})
        self.assertEqual(cursor.pages_read, 2)
        self.assertTrue(cursor.complete)
        second_query = parse_qs(
            urlparse(urlopen.call_args_list[1].args[0].full_url).query
        )
        self.assertEqual(second_query["pageToken"], ["next"])

    def test_trace_page_budget_is_bounded(self):
        with self.assertRaisesRegex(ValueError, "trace pages"):
            CloudTelemetryProvider("demo-project", trace_pages=11)

    def test_logging_text_query_excludes_the_records_the_sidecar_lifted(self):
        provider = CloudTelemetryProvider("demo-project")
        provider._start = datetime(2026, 8, 1, tzinfo=UTC)
        provider._end = datetime(2026, 8, 2, tzinfo=UTC)

        wrapped, lifted = provider._logging_queries()

        self.assertIn('jsonPayload.log:"audit_event"', wrapped)
        self.assertIn("NOT jsonPayload.audit_event:*", wrapped)
        self.assertIn("jsonPayload.audit_event:*", lifted)
        self.assertNotIn("NOT", lifted)
        self.assertNotIn("jsonPayload.log", lifted)

    def test_normalizes_lifted_cron_tool_audit_from_the_line_prefix(self):
        # The row the fluent-bit sidecar writes: the record's keys lifted to
        # jsonPayload fields, the raw Hermes line kept under `log`. The cron
        # session tag is only in that line's prefix.
        line = (
            "2026-07-28 19:07:04,711 INFO [cron_capacity_20260728_190038] "
            'hermes.plugin.tool_call_audit: {"audit_event": "tool_call_end", '
            '"duration_ms": 711, "event_type": "tool_call_end", '
            '"result": "{\\"exit_code\\": 0}", "severity": "INFO", '
            '"status": "completed", "task_id": "task-1", '
            '"timestamp": "2026-07-28T19:07:04.711Z", "tool": "terminal", '
            '"tool_name": "terminal"}'
        )
        row = {
            "insertId": "log-lifted",
            "timestamp": "2026-07-28T19:07:04Z",
            "logName": "projects/demo/logs/stdout",
            "resource": {
                "labels": {
                    "cluster_name": "test-cluster-01",
                    "namespace_name": "kubeagents-system",
                    "container_name": "fluent-bit",
                }
            },
            "jsonPayload": {
                "log": line,
                "file_path": "/opt/data/logs/agent.log",
                "app": "agent",
                "log_source": "agent-file",
                "audit_event": "tool_call_end",
                "event_type": "tool_call_end",
                "severity": "INFO",
                "timestamp": "2026-07-28T19:07:04.711Z",
                "tool_name": "terminal",
                "tool": "terminal",
                "status": "completed",
                "task_id": "task-1",
                "duration_ms": 711,
                "result": '{"exit_code": 0}',
            },
        }

        event = normalize_logging_row(row, "demo-project")

        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.trigger_kind, TriggerKind.CRON)
        self.assertEqual(event.attribution, AttributionLevel.INHERITED)
        self.assertEqual(event.session_id, "cron_capacity_20260728_190038")
        self.assertEqual(event.interaction_id, "task-1")
        self.assertEqual(event.status, "completed")
        self.assertEqual(event.agent_name, "gateway-runtime")
        self.assertEqual(event.details["collector_container"], "fluent-bit")

    def test_normalizes_a_cron_tool_audit_tailed_from_the_audit_file(self):
        # The row the sidecar writes from the profile's audit file: the record's
        # keys as fields, no Hermes line at all, the session as a field, and the
        # emitter's own agent_profile naming the profile the console resolves.
        row = {
            "insertId": "log-tailed",
            "timestamp": "2026-07-28T19:07:04Z",
            "logName": "projects/demo/logs/stdout",
            "resource": {
                "labels": {
                    "cluster_name": "test-cluster-01",
                    "namespace_name": "kubeagents-system",
                    "container_name": "fluent-bit",
                }
            },
            "jsonPayload": {
                "file_path": "/opt/data/profiles/platform/logs/audit.jsonl",
                "agent_profile": "platform",
                "app": "agent",
                "log_source": "agent-file",
                "audit_event": "tool_call_end",
                "event_type": "tool_call_end",
                "severity": "INFO",
                "timestamp": "2026-07-28T19:07:04.711Z",
                "tool_name": "terminal",
                "tool": "terminal",
                "status": "completed",
                "task_id": "task-1",
                "session_id": "cron_capacity_20260728_190038",
                "duration_ms": 711,
                "result": '{"exit_code": 0}',
            },
        }

        event = normalize_logging_row(row, "demo-project")

        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.trigger_kind, TriggerKind.CRON)
        self.assertEqual(event.attribution, AttributionLevel.INHERITED)
        self.assertEqual(event.session_id, "cron_capacity_20260728_190038")
        self.assertEqual(event.interaction_id, "task-1")
        self.assertEqual(event.status, "completed")
        self.assertEqual(event.agent_name, "platform")
        self.assertEqual(event.details["collector_container"], "fluent-bit")

    def test_cron_session_under_the_dotted_key_sets_the_trigger(self):
        # A record whose session is spelled session.id, not session_id, and that
        # carries no line prefix: the trigger the session implies and the
        # session_id on the event are resolved from the one value, so a cron
        # session named only under the dotted key is still attributed to cron.
        row = {
            "insertId": "log-dotted",
            "timestamp": "2026-07-28T19:07:04Z",
            "logName": "projects/demo/logs/stdout",
            "resource": {"labels": {"container_name": "fluent-bit"}},
            "jsonPayload": {
                "file_path": "/opt/data/profiles/platform/logs/audit.jsonl",
                "app": "agent",
                "log_source": "agent-file",
                "audit_event": "tool_call_end",
                "severity": "INFO",
                "tool_name": "terminal",
                "status": "completed",
                "session.id": "cron_capacity_20260728_190038",
            },
        }

        event = normalize_logging_row(row, "demo-project")

        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.trigger_kind, TriggerKind.CRON)
        self.assertEqual(event.attribution, AttributionLevel.INHERITED)
        self.assertEqual(event.session_id, "cron_capacity_20260728_190038")

    def test_normalizes_a_record_the_agent_printed_when_the_file_could_not_take_it(self):
        # The fallback shape: the emitter printed the record to its stdout, so
        # the GKE log agent shipped it from the agent container, not the
        # sidecar. Same keys, no sidecar stamp, no line.
        row = {
            "insertId": "log-stdout",
            "timestamp": "2026-07-28T19:07:04Z",
            "logName": "projects/demo/logs/stdout",
            "resource": {
                "labels": {
                    "cluster_name": "test-cluster-01",
                    "namespace_name": "kubeagents-system",
                    "container_name": "platform-agent",
                }
            },
            "jsonPayload": {
                "audit_event": "tool_call_end",
                "event_type": "tool_call_end",
                "severity": "INFO",
                "timestamp": "2026-07-28T19:07:04.711Z",
                "tool_name": "terminal",
                "tool": "terminal",
                "status": "completed",
                "task_id": "task-1",
                "session_id": "cron_capacity_20260728_190038",
                "duration_ms": 711,
                "result": '{"exit_code": 0}',
            },
        }

        event = normalize_logging_row(row, "demo-project")

        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.trigger_kind, TriggerKind.CRON)
        self.assertEqual(event.session_id, "cron_capacity_20260728_190038")
        self.assertEqual(event.interaction_id, "task-1")
        self.assertEqual(event.status, "completed")
        self.assertEqual(event.agent_name, "platform-agent")
        self.assertNotIn("collector_container", event.details)

    def test_a_bracket_group_in_a_text_prefix_does_not_shadow_the_records_session(self):
        # A wrapped line whose prefix carries a bracket group that is not a
        # session tag. The record's own session_id decides the attribution.
        row = {
            "insertId": "log-errno",
            "timestamp": "2026-07-28T19:07:04Z",
            "logName": "projects/demo/logs/stdout",
            "resource": {"labels": {"container_name": "fluent-bit"}},
            "jsonPayload": {
                "log": (
                    "2026-07-28 19:07:04,711 ERROR hermes.plugin.tool_call_audit: "
                    "could not open /opt/data/logs/audit.jsonl ([Errno 28] No space left on device); "
                    'record: {"audit_event":"tool_call_end","session_id":"cron_capacity_20260728_190038",'
                    '"task_id":"task-1","tool_name":"terminal","status":"completed"}'
                )
            },
        }

        event = normalize_logging_row(row, "demo-project")

        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.trigger_kind, TriggerKind.CRON)
        self.assertEqual(event.attribution, AttributionLevel.INHERITED)
        self.assertEqual(event.session_id, "cron_capacity_20260728_190038")

    def test_normalizes_wrapped_cron_tool_audit(self):
        row = {
            "insertId": "log-one",
            "timestamp": "2026-07-28T19:07:04Z",
            "logName": "projects/demo/logs/stdout",
            "resource": {
                "labels": {
                    "cluster_name": "test-cluster-01",
                    "namespace_name": "kubeagents-system",
                    "container_name": "fluent-bit",
                }
            },
            "jsonPayload": {
                "log": (
                    "2026-07-28 19:07:04 INFO "
                    "[cron_capacity_20260728_190038] audit: "
                    '{"audit_event":"tool_call_end","duration_ms":711,'
                    '"result":"{\\"exit_code\\": 0}","task_id":"task-1",'
                    '"tool_name":"terminal"}'
                )
            },
        }

        event = normalize_logging_row(row, "demo-project")

        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.trigger_kind, TriggerKind.CRON)
        self.assertEqual(event.attribution, AttributionLevel.INHERITED)
        self.assertEqual(event.interaction_id, "task-1")
        self.assertEqual(event.status, "completed")
        self.assertEqual(event.details["source"], "cloud_logging")
        self.assertEqual(event.agent_name, "gateway-runtime")
        self.assertEqual(event.details["collector_container"], "fluent-bit")

    def test_normalizes_structured_user_audit_without_message_content(self):
        row = {
            "insertId": "audit-one",
            "timestamp": "2026-07-30T20:34:42Z",
            "logName": "projects/demo/logs/stdout",
            "resource": {"labels": {}},
            "jsonPayload": {
                "audit_event": "user_request_start",
                "session_id": "web_abc",
                "message_sha256": "f" * 64,
                "message_length": 42,
                "platform": "web",
                "user_id": "auditor@example.com",
                "cluster": "agent-host",
                "status": "running",
            },
        }

        event = normalize_logging_row(row, "demo-project")

        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.trigger_kind, TriggerKind.HUMAN)
        self.assertEqual(event.user_id, "auditor@example.com")
        self.assertTrue(event.interaction_id.startswith("message:web_abc:"))
        self.assertNotIn("message", event.details)

    def test_trace_uses_trace_as_interaction_and_inherits_session_user(self):
        trace = {
            "traceId": "trace-123",
            "spans": [
                {
                    "spanId": "root",
                    "name": "agent",
                    "startTime": "2026-07-30T20:34:43Z",
                    "endTime": "2026-07-30T20:34:45Z",
                    "labels": {
                        "session.id": "web_abc",
                        "correlation.id": "web_abc",
                        "hermes.turn.final_status": "completed",
                        "kubeagents.agent_name": "ux-e2e",
                        "k8s.cluster.name": "agent-host",
                    },
                },
                {
                    "spanId": "tool",
                    "parentSpanId": "root",
                    "name": "tool.terminal",
                    "startTime": "2026-07-30T20:34:43.1Z",
                    "endTime": "2026-07-30T20:34:43.2Z",
                    "labels": {
                        "session.id": "web_abc",
                        "tool.name": "terminal",
                        "hermes.tool.outcome": "success",
                        "gen_ai.tool.call.arguments": (
                            '{"api_key":"should-not-render","command":"kubectl get pods"}'
                        ),
                    },
                },
            ],
        }

        events = normalize_trace(
            trace, "demo-project", {"web_abc": "auditor@example.com"}
        )

        self.assertEqual(len(events), 2)
        self.assertTrue(all(event.interaction_id == "trace-123" for event in events))
        self.assertTrue(all(event.trigger_kind == TriggerKind.UNKNOWN for event in events))
        self.assertTrue(
            all(event.attribution == AttributionLevel.INHERITED for event in events)
        )
        self.assertIn("[REDACTED]", events[1].details["tool_arguments"])
        self.assertNotIn("should-not-render", events[1].details["tool_arguments"])
        self.assertEqual(events[1].details["parent_span_name"], "agent")
        self.assertEqual(events[1].details["otel.session.id"], "web_abc")

    def test_watcher_platform_remains_raw_and_is_not_classified_as_human(self):
        trace = {
            "traceId": "watcher-trace",
            "spans": [
                {
                    "spanId": "model",
                    "name": "api.model-default",
                    "startTime": "2026-08-13T10:00:00Z",
                    "endTime": "2026-08-13T10:00:01Z",
                    "labels": {
                        "session.id": "k8s-evt-abcd",
                        "chat.platform": "k8s-watcher",
                        "hermes.session.kind": "session",
                    },
                }
            ],
        }

        event = normalize_trace(trace, "demo-project")[0]

        self.assertEqual(event.trigger_kind, TriggerKind.UNKNOWN)
        self.assertEqual(event.platform, "k8s-watcher")
        self.assertEqual(event.details["otel.session.id"], "k8s-evt-abcd")
        self.assertEqual(event.details["otel.chat.platform"], "k8s-watcher")
        self.assertEqual(event.details["otel.hermes.session.kind"], "session")
        self.assertNotIn("otel.user.id", event.details)

    def test_trace_origin_is_preserved_on_child_spans(self):
        trace = {
            "traceId": "cron-trace",
            "spans": [
                {
                    "spanId": "root",
                    "name": "cron",
                    "startTime": "2026-08-13T10:00:00Z",
                    "endTime": "2026-08-13T10:00:02Z",
                    "labels": {
                        "session.id": "cron_compliance-audit_20260813_100000",
                        "hermes.session.kind": "cron",
                    },
                },
                {
                    "spanId": "model",
                    "parentSpanId": "root",
                    "name": "api.model-default",
                    "startTime": "2026-08-13T10:00:00Z",
                    "endTime": "2026-08-13T10:00:01Z",
                    "labels": {
                        "session.id": "cron_compliance-audit_20260813_100000"
                    },
                },
            ],
        }

        child = normalize_trace(trace, "demo-project")[1]

        self.assertEqual(child.trigger_kind, TriggerKind.CRON)
        self.assertEqual(
            child.details["otel.trace.hermes.session.kind"], "cron"
        )

    def test_redaction_caps_and_masks_evidence(self):
        evidence = "Authorization: Bearer abc123 " + ("x" * 9_000)
        rendered = redact_evidence(evidence)

        self.assertNotIn("abc123", rendered)
        self.assertIn("[REDACTED]", rendered)
        self.assertIn("[truncated by portal]", rendered)

    def test_redaction_masks_all_supported_secret_key_names(self):
        secrets = {
            "token": "token-value",
            "id_token": "id-token-value",
            "refresh_token": "refresh-value",
            "private_key": "private-key-value",
            "credential": "credential-value",
            "ssh_key": "ssh-key-value",
            "api_key": "api-key-control",
        }

        rendered = redact_evidence(secrets)

        self.assertEqual(rendered.count("[REDACTED]"), len(secrets))
        for value in secrets.values():
            self.assertNotIn(value, rendered)

    def test_malformed_logging_duration_falls_back_per_row(self):
        base = {
            "insertId": "duration-row",
            "jsonPayload": {
                "audit_event": "tool_call_end",
                "duration_ms": "12.5",
            },
        }

        decimal = normalize_logging_row(base, "demo-project")
        invalid = normalize_logging_row(
            {
                **base,
                "jsonPayload": {
                    "audit_event": "tool_call_end",
                    "duration_ms": {"unexpected": "shape"},
                },
            },
            "demo-project",
        )

        self.assertEqual(decimal.duration_ms, 12)
        self.assertEqual(invalid.duration_ms, 0)

    def test_invalid_time_falls_back_without_crashing(self):
        trace = {
            "traceId": "trace-time",
            "spans": [
                {
                    "spanId": "span",
                    "name": "agent",
                    "startTime": "invalid",
                    "labels": {"session.id": "session"},
                }
            ],
        }
        before = datetime.now(UTC)
        events = normalize_trace(trace, "demo-project")
        self.assertGreaterEqual(events[0].occurred_at, before)


if __name__ == "__main__":
    unittest.main()
