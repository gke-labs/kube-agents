# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""A listener this run did not open on the inject door's port, found when the
tunnel is first set up, is refused at once on every path that sets it up: the
plain inject run, the session-cap ask and the burst-reads ask. Retrying cannot
clear another session's port-forward, and reporting it as a tunnel that
"failed to establish" hides the fix the refusal names."""

from __future__ import annotations

import socket
from collections.abc import Callable, Generator
from typing import Any

import pytest

from kube_agents_bench import burst_reads, harness, session_cap
from kube_agents_bench import inject_transport as inject

SESSION_ASK = "/session Reply with the single word PINEAPPLE and nothing else."
# A session cap every path's precondition accepts: at or below the session-cap
# ask's ceiling and at or above the burst ask's highest default level.
SESSION_CAP = "2"
BURST_CAP = "50"
RETRY_WORDING = "failed to establish"


@pytest.fixture
def foreign_listener(monkeypatch: pytest.MonkeyPatch) -> Generator[int, None, None]:
    """The inject port, held by a plain listener this process never spawned."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        monkeypatch.setenv("AGENT_TRANSPORT", "inject")
        monkeypatch.setenv("AGENT_INJECT_TOKEN", "tok")
        monkeypatch.delenv("AGENT_INJECT_URL", raising=False)
        monkeypatch.setenv("AGENT_INJECT_LOCAL_PORT", str(port))
        monkeypatch.setattr(harness, "_gateway_door_target", lambda agent_service, service: f"svc/{service}")
        yield port


@pytest.fixture
def attempts(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Every tunnel set-up the run tries, through the real forward functions;
    kubectl itself is never spawned and nothing reaches the door."""
    tried: list[int] = []
    for name in ("_ensure_port_forward", "_reset_port_forward"):
        real = getattr(harness, name)

        def _counted(port: int, *args: Any, _real: Callable[..., None] = real, **kwargs: Any) -> None:
            tried.append(port)
            _real(port, *args, **kwargs)

        monkeypatch.setattr(harness, name, _counted)

    def _no_kubectl(cmd: list[str], **kwargs: Any) -> None:
        raise AssertionError(f"kubectl spawned: {cmd}")

    def _no_request(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a request was sent to the door")

    monkeypatch.setattr(harness.subprocess, "Popen", _no_kubectl)
    monkeypatch.setattr(inject, "_request", _no_request)
    return tried


def _assert_refused_at_once(result: Any, port: int, tried: list[int]) -> None:
    assert result.errors and result.errors[0].startswith(harness.INFRA_FAILURE_MARKER), result.errors
    error = result.errors[0]
    assert tried == [port], "the refusal is not retried"
    assert str(port) in error
    assert "AGENT_INJECT_LOCAL_PORT" in error and "AGENT_INJECT_URL" in error
    assert RETRY_WORDING not in error


def test_the_inject_run_refuses_a_foreign_listener_at_first_setup(foreign_listener: int, attempts: list[int]) -> None:
    result = harness.KubeAgentsHarness().run("hello")
    _assert_refused_at_once(result, foreign_listener, attempts)


def test_the_session_cap_ask_refuses_a_foreign_listener_at_first_setup(
    foreign_listener: int, attempts: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(harness, "_kubectl_read", lambda *a, **k: SESSION_CAP)
    result = harness.KubeAgentsHarness()._execute(f"{session_cap.DIRECTIVE}\n{SESSION_ASK}")
    _assert_refused_at_once(result, foreign_listener, attempts)


def test_the_burst_reads_ask_refuses_a_foreign_listener_at_first_setup(
    foreign_listener: int, attempts: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(harness, "_kubectl_read", lambda *a, **k: BURST_CAP)
    result = harness.KubeAgentsHarness()._execute(f"{burst_reads.DIRECTIVE}\n{SESSION_ASK}")
    _assert_refused_at_once(result, foreign_listener, attempts)
