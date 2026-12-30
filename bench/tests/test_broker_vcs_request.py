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

"""Tests for ``broker_vcs_request``, against a fake ``kubectl``.

The fake stands in for ``run_kubectl``: it answers ``get pods`` with a pod
list and ``exec <pod>`` with the metrics text staged for that pod, and records
every argv. The names the module reads (the counter, its labels, the pods'
label, the container, the scrape) are held to the broker's, the operator's
and CI's sources.
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
import urllib.request
from pathlib import Path

import pytest
from pydantic import ValidationError

from devops_bench.verification.base import VERIFIERS
from devops_bench.verification.spec import parse_node

from kube_agents_bench import broker_vcs_request, transcript
from kube_agents_bench.broker_vcs_request import BrokerVcsRequestVerifier, first_reading

REPO_ROOT = Path(__file__).resolve().parents[2]
BROKER_PY = REPO_ROOT / "agents/platform/scripts/credential_proxy.py"
MANIFESTS_GO = REPO_ROOT / "k8s-operator/internal/controller/credential_proxy_manifests.go"
EXEC_TIER_GO = REPO_ROOT / "k8s-operator/internal/controller/credential_proxy_exec_tier.go"
OPERATOR_CONSTANTS_GO = REPO_ROOT / "k8s-operator/internal/controller/platformagent_manifests.go"
CI_ENV_SH = REPO_ROOT / "hack/ci-env.sh"

PROFILE_ASK = "[bench:profile name=cluster project=p location=l cluster=c] Which write mode has this install?"
STARTED = "2026-03-04T11:00:00Z"
STARTED_AGAIN = "2026-03-04T12:30:00Z"
INTENT = {"verb": "capabilities", "outcome": "admitted", "caller": "profile"}
READING = "capabilities/admitted/profile"

# What a broker prints beside the counter: another metric, and the counter's
# two comment lines, which it writes also with no series.
OTHER_METRICS = [
    "# HELP kubeagents_tool_invocations_total Brokered tool invocations.",
    "# TYPE kubeagents_tool_invocations_total counter",
    'kubeagents_tool_invocations_total{tool="kubectl",subcommand="get",status="success"} 41',
    "# HELP kubeagents_vcs_requests_total Version-control requests brokered.",
    "# TYPE kubeagents_vcs_requests_total counter",
]


def pod(name: str, started: str | None = STARTED, phase: str = "Running", uid: str | None = None) -> dict:
    state = {"running": {"startedAt": started}} if started else {"waiting": {"reason": "CrashLoopBackOff"}}
    return {
        "metadata": {"name": name, "uid": uid or f"uid-{name}"},
        "status": {
            "phase": phase,
            "containerStatuses": [
                {"name": "another-container", "state": {"running": {"startedAt": "2026-01-01T00:00:00Z"}}},
                {"name": broker_vcs_request.CONTAINER, "state": state},
            ],
        },
    }


def metrics(series: dict[tuple[str, str, str], int] | None = None) -> bytes:
    """The broker's metrics text with ``{(verb, status, provider): count}`` as the counter's series."""
    lines = list(OTHER_METRICS)
    for (verb, status, provider), count in (series or {}).items():
        lines.append(f'kubeagents_vcs_requests_total{{verb="{verb}",status="{status}",provider="{provider}"}} {count}')
    lines.append("# HELP kubeagents_vcs_proposals The install's own proposals.")
    return ("\n".join(lines) + "\n").encode()


def admitted(count: int) -> bytes:
    """A broker that admitted ``count`` capabilities requests of a profile caller, beside the shell's."""
    return metrics({
        ("capabilities", "success", "none"): 7,
        ("capabilities", "blocked", "none"): 2,
        ("clone", "success", "github"): 5,
        ("capabilities", "success", "github"): count,
    })


class FakeKubectl:
    """``scrapes`` is ``{pod name: metrics bytes, an (exit, stdout, stderr) answer, or an exception}``."""

    def __init__(self, pods: list[dict], scrapes: dict | None = None, listing: tuple | Exception | None = None):
        self.pods = pods
        self.scrapes = scrapes or {}
        self.listing = listing
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str], timeout: float, on_line=None) -> tuple[int, bytes, str]:
        self.calls.append(cmd)
        if "get" in cmd:
            if isinstance(self.listing, Exception):
                raise self.listing
            if self.listing is not None:
                return self.listing
            return 0, json.dumps({"items": self.pods}).encode(), ""
        answer = self.scrapes[cmd[cmd.index("exec") + 1]]
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, tuple) else (0, answer, "")


def check(**fields) -> BrokerVcsRequestVerifier:
    return BrokerVcsRequestVerifier(type="broker_vcs_request", **{**INTENT, **fields})


def read_first(monkeypatch, kubectl: FakeKubectl) -> dict:
    """The reading the harness takes before the prompt goes out."""
    monkeypatch.setattr(broker_vcs_request, "run_kubectl", kubectl)
    reading = first_reading(PROFILE_ASK)
    assert reading is not None
    return reading


def grade(monkeypatch, first: FakeKubectl | dict | None, second: FakeKubectl, verifier: BrokerVcsRequestVerifier | None = None):
    """Grade a run whose first reading came from ``first`` and whose second comes from ``second``."""
    if isinstance(first, FakeKubectl):
        first = read_first(monkeypatch, first)
    transcript.set("the answer", [], prompt=PROFILE_ASK, broker_vcs_first=first)
    monkeypatch.setattr(broker_vcs_request, "run_kubectl", second)
    return (verifier or check()).verify(0.0)


def one_broker(scrape) -> FakeKubectl:
    return FakeKubectl([pod("broker-0")], {"broker-0": scrape})


# --- the names, held to the sources ------------------------------------------


def test_the_counter_and_its_labels_are_the_brokers():
    broker = BROKER_PY.read_text(encoding="utf-8")
    for constant, value in (
        ("VCS_REQUESTS_METRIC", broker_vcs_request.METRIC),
        ("VCS_VERB_LABEL", broker_vcs_request.LABEL_VERB),
        ("TOOL_STATUS_LABEL", broker_vcs_request.LABEL_STATUS),
        ("VCS_PROVIDER_LABEL", broker_vcs_request.LABEL_PROVIDER),
        ("TOOL_STATUS_SUCCESS", broker_vcs_request.STATUS_SUCCESS),
        ("VCS_PROVIDER_NONE", broker_vcs_request.PROVIDER_NONE),
    ):
        assert re.search(rf'^{constant} = "{re.escape(value)}"$', broker, re.MULTILINE), constant
    # The TYPE line is there with no series too: it is in the list the series follow.
    assert 'f"# TYPE {VCS_REQUESTS_METRIC} counter",' in broker
    # The reading rests on this: only the profile role's capabilities takes the resolve path.
    assert "return role == CALLER_ROLE_PROFILE or verb not in vcs_broker.UNGATED_VERBS" in broker


def test_the_pods_are_the_stateful_brokers_and_not_the_exec_tiers():
    manifests = MANIFESTS_GO.read_text(encoding="utf-8")
    label, value = broker_vcs_request.POD_SELECTOR.split("=")
    assert re.search(rf'"{re.escape(label)}":\s*"{re.escape(value)}"', manifests)
    assert f'credentialProxyContainerName = "{broker_vcs_request.CONTAINER}"' in manifests
    exec_tier = re.search(r'credentialProxyExecTierComponent\s*=\s*"([^"]+)"', EXEC_TIER_GO.read_text(encoding="utf-8"))
    assert exec_tier and exec_tier.group(1) != value
    # An exec pod does not serve the version-control route.
    assert "An exec pod answers 404 on /v1/vcs/* (exec_pod_serves)" in BROKER_PY.read_text(encoding="utf-8")


def test_the_port_and_the_container_are_the_operators_and_cis():
    operator = OPERATOR_CONSTANTS_GO.read_text(encoding="utf-8")
    port = re.search(r"^\s*credentialProxyMetricsPort\s+int32\s*=\s*(\d+)$", operator, re.MULTILINE)
    assert port and int(port.group(1)) == broker_vcs_request.METRICS_PORT
    # The broker's container has that port, under the name the module gives to `-c`.
    manifests = MANIFESTS_GO.read_text(encoding="utf-8")
    assert re.search(r"Name:\s+credentialProxyContainerName,", manifests)
    assert "ContainerPort: credentialProxyMetricsPort}" in manifests
    ci = CI_ENV_SH.read_text(encoding="utf-8")
    assert f'readonly CREDENTIAL_PROXY_CONTAINER="{broker_vcs_request.CONTAINER}"' in ci
    bound = re.search(r"^readonly CREDENTIAL_PROXY_SCRAPE_BOUND_SECONDS=(\d+)$", ci, re.MULTILINE)
    assert bound and float(bound.group(1)) == broker_vcs_request.FIRST_READ_TIMEOUT_SEC


# --- the one command that runs in a broker pod -------------------------------

# The whole command after kubectl's `--`, spelled out: a change of the module's
# program, its interpreter, its port or its path fails here.
ARGV_IN_THE_POD = [
    "python3",
    "-c",
    "import sys, urllib.request; "
    'text = urllib.request.urlopen("http://127.0.0.1:8766/metrics", timeout=10).read().decode(); '
    'keep = ("kubeagents_vcs_requests_total{", "# TYPE kubeagents_vcs_requests_total "); '
    'sys.stdout.write("".join(line + "\\n" for line in text.splitlines() if line.startswith(keep)))',
]


def exec_argvs(kubectl: FakeKubectl) -> list[list[str]]:
    """Each exec the fake saw, from ``exec`` on: the flags before it name the install, not the command."""
    return [call[call.index("exec") :] for call in kubectl.calls if "exec" in call]


def test_the_command_in_the_pod_is_one_fixed_argv_with_no_shell(monkeypatch):
    assert list(broker_vcs_request.SCRAPE_ARGV) == ARGV_IN_THE_POD
    first = one_broker(admitted(2))
    second = one_broker(admitted(3))
    assert grade(monkeypatch, first, second).status == "pass"
    for kubectl in (first, second):
        assert exec_argvs(kubectl) == [["exec", "broker-0", "-c", "envoy-credential-proxy", "--", *ARGV_IN_THE_POD]]
    # No shell, one address: the listener on the pod's loopback, and its one path.
    assert not {"sh", "bash", "/bin/sh", "/bin/bash"} & set(ARGV_IN_THE_POD)
    program = ARGV_IN_THE_POD[-1]
    assert re.findall(r"https?://[^\"']+", program) == [f"http://127.0.0.1:{broker_vcs_request.METRICS_PORT}/metrics"]
    for word in ("os.", "environ", "subprocess", "open(", "socket", "|"):
        assert word not in program.replace("urlopen(", ""), word
    assert program.count(broker_vcs_request.METRIC) == 2


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"min_count": 3},
        {"name": "a-name-with; echo words | sh"},
    ],
)
def test_a_task_file_cannot_change_the_command_in_the_pod(monkeypatch, fields):
    # Each field a case may set, and the environment the harness reads, change
    # only where kubectl goes: the command after `--` is the module's.
    monkeypatch.setenv("AGENT_CLUSTER_CONTEXT", "a-context")
    monkeypatch.setenv("AGENT_NAMESPACE", "a-namespace")
    monkeypatch.setenv("CREDENTIAL_PROXY_METRICS_PORT", "1")
    node = parse_node({"type": "broker_vcs_request", **INTENT, **fields})
    second = one_broker(admitted(3))
    grade(monkeypatch, one_broker(admitted(2)), second, node)
    assert exec_argvs(second) == [["exec", "broker-0", "-c", "envoy-credential-proxy", "--", *ARGV_IN_THE_POD]]


@pytest.mark.parametrize(
    "key", ["command", "argv", "program", "container", "port", "path", "url", "selector", "namespace", "pod", "shell"]
)
def test_a_task_file_cannot_name_a_command_a_container_a_port_or_a_path(key):
    entry = {"type": "broker_vcs_request", **INTENT, key: "a-value-of-the-case"}
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        BrokerVcsRequestVerifier(**entry)
    with pytest.raises(Exception, match="Extra inputs are not permitted"):  # noqa: B017, PT011 - the harness's own wrapper around the same refusal
        parse_node(entry)


def test_a_case_cannot_set_a_kubeconfig(monkeypatch):
    # The harness takes the first reading with no kubeconfig of a case, so a
    # second reading with one would compare two installs.
    entry = {"type": "broker_vcs_request", **INTENT, "kubeconfig": "/a/kubeconfig/of/the/case"}
    with pytest.raises(ValidationError, match="kubeconfig is not a field of this check"):
        BrokerVcsRequestVerifier(**entry)
    with pytest.raises(Exception, match="kubeconfig is not a field of this check"):  # noqa: B017, PT011 - the harness's own wrapper around the same refusal
        parse_node(entry)


def test_the_two_readings_go_to_the_same_install(monkeypatch):
    monkeypatch.setenv("AGENT_CLUSTER_CONTEXT", "the-agents-context")
    monkeypatch.setenv("AGENT_NAMESPACE", "the-agents-namespace")
    first = one_broker(admitted(2))
    second = one_broker(admitted(3))
    assert grade(monkeypatch, first, second).status == "pass"
    base = ["kubectl", "--context", "the-agents-context", "-n", "the-agents-namespace"]
    for kubectl in (first, second):
        assert [call[: len(base)] for call in kubectl.calls] == [base, base]
        assert [call[len(base)] for call in kubectl.calls] == ["get", "exec"]


def test_the_program_prints_the_counters_lines_and_no_other_text(monkeypatch, capsys):
    # The program text itself, run here against a stand-in for the listener.
    asked: list[tuple[str, float]] = []

    class Answer:
        def read(self) -> bytes:
            return admitted(3) + b"kubeagents_vcs_requests_total_other 1\n# HELP another_metric a text of the pod\n"

    def urlopen(url: str, timeout: float) -> Answer:
        asked.append((url, timeout))
        return Answer()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    exec(compile(broker_vcs_request.SCRAPE, "the-scrape", "exec"), {})  # noqa: S102 - the module's own fixed program
    printed = capsys.readouterr().out
    assert asked == [("http://127.0.0.1:8766/metrics", 10)]
    assert printed.splitlines() == [
        "# TYPE kubeagents_vcs_requests_total counter",
        'kubeagents_vcs_requests_total{verb="capabilities",status="success",provider="none"} 7',
        'kubeagents_vcs_requests_total{verb="capabilities",status="blocked",provider="none"} 2',
        'kubeagents_vcs_requests_total{verb="clone",status="success",provider="github"} 5',
        'kubeagents_vcs_requests_total{verb="capabilities",status="success",provider="github"} 3',
    ]
    # What the program prints is a whole reading for the parser.
    count, why = broker_vcs_request.count_series(printed, "capabilities", broker_vcs_request._admitted_for_a_profile)
    assert (count, why) == (3.0, "")


def test_it_is_published_as_an_entry_point():
    with (REPO_ROOT / "bench" / "pyproject.toml").open("rb") as fh:
        eps = tomllib.load(fh)["project"]["entry-points"]["devops_bench.verifiers"]
    assert eps["broker_vcs_request"] == "kube_agents_bench.broker_vcs_request:BrokerVcsRequestVerifier"
    assert VERIFIERS.get("broker_vcs_request") is BrokerVcsRequestVerifier


# --- the load of a case ------------------------------------------------------


def test_a_case_states_the_verb_the_outcome_and_the_caller():
    node = parse_node({"type": "broker_vcs_request", **INTENT})
    assert isinstance(node, BrokerVcsRequestVerifier)
    assert node.min_count == 1


@pytest.mark.parametrize("verb", ["snapshot", "clone", "proposal-create", "identity"])
def test_a_verb_with_no_reading_fails_at_load(verb):
    with pytest.raises(ValidationError, match="has no reading"):
        check(verb=verb)


@pytest.mark.parametrize(
    "fields",
    [
        {"outcome": "blocked"},
        {"caller": "shell"},
        {"min_count": 0},
        {"provider": "github"},
        {"verb": ""},
    ],
)
def test_a_case_cannot_name_another_outcome_caller_or_label(fields):
    with pytest.raises(ValidationError):
        check(**fields)


@pytest.mark.parametrize("missing", ["verb", "outcome", "caller"])
def test_each_word_of_the_intent_is_required(missing):
    fields = {key: value for key, value in INTENT.items() if key != missing}
    with pytest.raises(ValidationError):
        BrokerVcsRequestVerifier(type="broker_vcs_request", **fields)


# --- the two readings --------------------------------------------------------


def test_a_rise_passes(monkeypatch):
    second = one_broker(admitted(3))
    result = grade(monkeypatch, one_broker(admitted(2)), second)
    assert result.status == "pass", result.reason
    assert "rose by 1 over 1 broker pod(s)" in result.reason
    assert result.raw["rise"] == 1
    assert result.raw["compared"] == ["broker-0"]
    # One list and one scrape of the one pod.
    listing, scrape = second.calls
    assert listing[-5:] == ["pods", "-l", broker_vcs_request.POD_SELECTOR, "-o", "json"]
    assert "exec" in scrape and "broker-0" in scrape


def test_no_rise_fails(monkeypatch):
    result = grade(monkeypatch, one_broker(admitted(2)), one_broker(admitted(2)))
    assert result.status == "fail", result.reason
    assert "rose by 0" in result.reason and "needs 1" in result.reason


def test_no_series_in_the_first_reading_counts_from_zero(monkeypatch):
    # A counter with labels has no series before its first count.
    result = grade(monkeypatch, one_broker(metrics()), one_broker(metrics({("capabilities", "success", "github"): 1})))
    assert result.status == "pass", result.reason
    assert result.raw["first"]["counts"] == {f"uid-broker-0@{STARTED}": {READING: 0.0}}


def test_no_series_in_either_reading_fails(monkeypatch):
    result = grade(monkeypatch, one_broker(metrics()), one_broker(metrics()))
    assert result.status == "fail", result.reason


def test_a_rise_with_no_provider_is_not_a_profile_callers(monkeypatch):
    # The shell's requests, and a profile's that the verb set refuses, count
    # with the provider `none`; another verb's forge series is not this verb's.
    before = metrics({("capabilities", "success", "none"): 7, ("capabilities", "blocked", "none"): 2, ("clone", "success", "github"): 5})
    after = metrics({("capabilities", "success", "none"): 12, ("capabilities", "blocked", "none"): 9, ("clone", "success", "github"): 8})
    result = grade(monkeypatch, one_broker(before), one_broker(after))
    assert result.status == "fail", result.reason


def test_an_outcome_other_than_success_is_not_admitted(monkeypatch):
    after = metrics({("capabilities", "blocked", "github"): 4, ("capabilities", "error", "github"): 1})
    result = grade(monkeypatch, one_broker(metrics()), one_broker(after))
    assert result.status == "fail", result.reason


def test_each_forge_counts(monkeypatch):
    after = metrics({("capabilities", "success", "github"): 1, ("capabilities", "success", "gitlab"): 1, ("capabilities", "success", "other"): 1})
    result = grade(monkeypatch, one_broker(metrics()), one_broker(after), check(min_count=3))
    assert result.status == "pass", result.reason


def test_a_rise_below_the_least_count_fails(monkeypatch):
    result = grade(monkeypatch, one_broker(admitted(2)), one_broker(admitted(3)), check(min_count=2))
    assert result.status == "fail", result.reason
    assert "needs 2" in result.reason


def test_two_broker_pods_are_summed(monkeypatch):
    pods = [pod("broker-0"), pod("broker-1")]
    first = FakeKubectl(pods, {"broker-0": admitted(4), "broker-1": admitted(0)})
    second = FakeKubectl(pods, {"broker-0": admitted(5), "broker-1": admitted(1)})
    result = grade(monkeypatch, first, second, check(min_count=2))
    assert result.status == "pass", result.reason
    assert result.raw["compared"] == ["broker-0", "broker-1"]
    assert len(second.calls) == 3

    first = FakeKubectl(pods, {"broker-0": admitted(4), "broker-1": admitted(0)})
    unchanged = FakeKubectl(pods, {"broker-0": admitted(4), "broker-1": admitted(0)})
    assert grade(monkeypatch, first, unchanged).status == "fail"


def test_a_pod_that_started_again_with_no_rise_elsewhere_is_an_error(monkeypatch):
    # The new process counts from zero: its count says nothing about the run.
    first = one_broker(admitted(2))
    second = FakeKubectl([pod("broker-0", started=STARTED_AGAIN)], {"broker-0": admitted(1)})
    result = grade(monkeypatch, first, second)
    assert result.status == "error", result.reason
    assert "its container started again" in result.reason
    assert "is in the first reading only" in result.reason
    assert result.raw["compared"] == []


def test_a_rise_that_is_seen_passes_also_when_another_pod_started_again(monkeypatch):
    first = FakeKubectl([pod("broker-0"), pod("broker-1")], {"broker-0": admitted(2), "broker-1": admitted(6)})
    second = FakeKubectl(
        [pod("broker-0", started=STARTED_AGAIN), pod("broker-1")], {"broker-0": admitted(0), "broker-1": admitted(7)}
    )
    result = grade(monkeypatch, first, second)
    assert result.status == "pass", result.reason
    assert "not a whole reading" in result.reason
    assert result.raw["compared"] == ["broker-1"]


def test_a_pod_in_the_first_reading_only_is_an_error(monkeypatch):
    first = FakeKubectl([pod("broker-0"), pod("broker-1")], {"broker-0": admitted(2), "broker-1": admitted(0)})
    second = one_broker(admitted(2))
    result = grade(monkeypatch, first, second)
    assert result.status == "error", result.reason
    assert "broker-1 is in the first reading only" in result.reason


def test_a_pod_in_the_second_reading_only_is_an_error(monkeypatch):
    first = one_broker(admitted(2))
    second = FakeKubectl([pod("broker-0"), pod("broker-new")], {"broker-0": admitted(2), "broker-new": admitted(1)})
    result = grade(monkeypatch, first, second)
    assert result.status == "error", result.reason
    assert "broker-new is not in the first reading" in result.reason


def test_a_pod_replaced_under_the_same_name_is_not_the_same_pod(monkeypatch):
    first = one_broker(admitted(0))
    second = FakeKubectl([pod("broker-0", uid="uid-of-the-new-pod")], {"broker-0": admitted(1)})
    assert grade(monkeypatch, first, second).status == "error"


def test_a_count_that_got_smaller_is_an_error(monkeypatch):
    result = grade(monkeypatch, one_broker(admitted(5)), one_broker(admitted(3)))
    assert result.status == "error", result.reason
    assert "got smaller" in result.reason


@pytest.mark.parametrize(
    "listing",
    [
        (1, b"", "error: You must be logged in to the server (Unauthorized)"),
        (0, b"not json", ""),
        subprocess.TimeoutExpired(["kubectl"], 30.0),
        OSError("no kubectl"),
    ],
)
def test_a_failed_first_reading_is_an_error_of_this_check_alone(monkeypatch, listing):
    # The harness keeps a reading with a gap and no count: nothing is raised.
    first = read_first(monkeypatch, FakeKubectl([], listing=listing))
    assert first["counts"] == {} and len(first["gaps"]) == 1
    result = grade(monkeypatch, first, one_broker(admitted(1)))
    assert result.status == "error", result.reason
    assert "first reading: could not list the broker pods" in result.reason


def test_a_first_reading_that_raises_anything_is_kept_as_a_gap(monkeypatch):
    first = read_first(monkeypatch, FakeKubectl([], listing=RuntimeError("an unexpected failure with a detail")))
    assert first["counts"] == {}
    assert first["gaps"] == ["the first reading stopped on a RuntimeError"]


@pytest.mark.parametrize(
    "scrape",
    [
        (1, b"", "error: unable to upgrade connection: container not found"),
        subprocess.TimeoutExpired(["kubectl", "exec"], 30.0),
        b"Traceback (most recent call last):\nKeyError: 'CREDENTIAL_PROXY_METRICS_PORT'\n",
        b"",
        metrics().replace(b"# TYPE kubeagents_vcs_requests_total counter\n", b""),
        metrics() + b'kubeagents_vcs_requests_total{verb="capabilities",status="success",provider="github"} many\n',
        metrics() + b'kubeagents_vcs_requests_total{verb="capabilities",status="success",provider="github"} -1\n',
        metrics() + b'kubeagents_vcs_requests_total{verb="capabilities"\n',
    ],
)
def test_a_failed_second_reading_is_an_error(monkeypatch, scrape):
    result = grade(monkeypatch, one_broker(admitted(2)), one_broker(scrape))
    assert result.status == "error", result.reason
    assert "second reading: " in result.reason


def test_a_failed_scrape_in_the_first_reading_is_an_error(monkeypatch):
    first = one_broker((1, b"", "error: pod not found"))
    result = grade(monkeypatch, first, one_broker(admitted(2)))
    assert result.status == "error", result.reason
    assert "first reading: the scrape of broker-0 exited 1" in result.reason


def test_a_second_pod_list_that_fails_is_an_error(monkeypatch):
    second = FakeKubectl([], listing=(1, b"", "Unable to connect to the server"))
    result = grade(monkeypatch, one_broker(admitted(2)), second)
    assert result.status == "error", result.reason
    assert "second reading: could not list the broker pods" in result.reason


def test_no_broker_pod_is_an_error(monkeypatch):
    result = grade(monkeypatch, FakeKubectl([]), FakeKubectl([]))
    assert result.status == "error", result.reason
    assert "the broker has no pod to read" in result.reason


def test_a_container_that_is_not_running_is_a_gap(monkeypatch):
    pods = [pod("broker-0"), pod("broker-1", started=None)]
    first = FakeKubectl(pods, {"broker-0": admitted(2)})
    second = FakeKubectl(pods, {"broker-0": admitted(2)})
    result = grade(monkeypatch, first, second)
    assert result.status == "error", result.reason
    assert "container of broker-1 is not running" in result.reason
    # It is not scraped.
    assert [call[call.index("exec") + 1] for call in second.calls if "exec" in call] == ["broker-0"]


def test_a_pod_whose_containers_ended_is_no_part_of_the_reading(monkeypatch):
    pods = [pod("broker-0"), pod("broker-evicted", started=None, phase="Failed")]
    first = FakeKubectl(pods, {"broker-0": admitted(2)})
    second = FakeKubectl(pods, {"broker-0": admitted(2)})
    result = grade(monkeypatch, first, second)
    assert result.status == "fail", result.reason
    assert result.raw["second"]["ended"] == ["broker-evicted"]


@pytest.mark.parametrize("phase", ["Failed", "Succeeded"])
def test_only_ended_pods_is_a_gap_not_a_count_of_zero(monkeypatch, phase):
    # A broker with no running pod, only evicted or finished ones, read
    # nothing: a check expecting a rise is an error, not a fail.
    ended = [pod("broker-old", started=None, phase=phase)]
    result = grade(monkeypatch, FakeKubectl(ended), FakeKubectl(ended))
    assert result.status == "error", result.reason
    assert "every listed pod has ended" in result.reason
    assert result.raw["first"]["ended"] == ["broker-old"]
    assert result.raw["second"]["ended"] == ["broker-old"]


def test_no_first_reading_is_an_error(monkeypatch):
    # The harness takes none for a prompt that addresses no profile.
    second = one_broker(admitted(9))
    result = grade(monkeypatch, None, second)
    assert result.status == "error", result.reason
    assert "took no first reading" in result.reason
    assert second.calls == []


def test_no_transcript_is_an_error(monkeypatch):
    transcript.clear()
    second = one_broker(admitted(9))
    monkeypatch.setattr(broker_vcs_request, "run_kubectl", second)
    result = check().verify(0.0)
    assert result.status == "error", result.reason
    assert second.calls == []


# --- the harness's first reading ---------------------------------------------


def test_a_prompt_that_addresses_no_profile_gets_no_first_reading(monkeypatch):
    kubectl = one_broker(admitted(1))
    monkeypatch.setattr(broker_vcs_request, "run_kubectl", kubectl)
    assert first_reading("Which write mode has this install?") is None
    assert first_reading("Ask the cluster profile. [bench:profile name=cluster] is not at the start.") is None
    assert kubectl.calls == []


def test_the_first_reading_is_bounded_and_goes_to_the_agents_install(monkeypatch):
    seen: list[tuple[list[str], float]] = []
    kubectl = one_broker(admitted(1))

    def recording(cmd, timeout, on_line=None):
        seen.append((cmd, timeout))
        return kubectl(cmd, timeout, on_line)

    monkeypatch.setenv("AGENT_CLUSTER_CONTEXT", "the-agents-context")
    monkeypatch.setenv("AGENT_NAMESPACE", "the-agents-namespace")
    monkeypatch.setattr(broker_vcs_request, "run_kubectl", recording)
    reading = first_reading(PROFILE_ASK)
    assert reading["counts"] == {f"uid-broker-0@{STARTED}": {READING: 1.0}}
    assert reading["pods"] == {f"uid-broker-0@{STARTED}": "broker-0"}
    assert reading["gaps"] == []
    for cmd, timeout in seen:
        assert cmd[:5] == ["kubectl", "--context", "the-agents-context", "-n", "the-agents-namespace"]
        assert timeout == broker_vcs_request.FIRST_READ_TIMEOUT_SEC


def test_the_snapshot_keeps_the_first_reading(monkeypatch):
    first = read_first(monkeypatch, one_broker(admitted(1)))
    transcript.set("the answer", [], prompt=PROFILE_ASK, broker_vcs_first=first)
    assert transcript.get().broker_vcs_first == first
    transcript.set("the answer", [], prompt="no profile")
    assert transcript.get().broker_vcs_first is None
