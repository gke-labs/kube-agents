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

"""Tests for ``broker_confinement``, against a fake ``kubectl``.

The fake stands in for ``run_kubectl``: it answers ``get pods`` with a pod
list and ``exec <pod>`` with the metrics text staged for that pod, and records
every argv. The names the module reads (the counter, its labels and words,
the flag vocabulary, the pods' labels, the container, the scrape) are held to
the broker's, task confinement's and the operator's sources.
"""

from __future__ import annotations

import ast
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

from kube_agents_bench import broker_confinement, transcript
from kube_agents_bench.broker_confinement import BrokerConfinementVerifier, first_reading

REPO_ROOT = Path(__file__).resolve().parents[2]
BROKER_PY = REPO_ROOT / "agents/platform/scripts/credential_proxy.py"
TASK_CONFINEMENT_PY = REPO_ROOT / "agents/platform/scripts/task_confinement.py"
MANIFESTS_GO = REPO_ROOT / "k8s-operator/internal/controller/credential_proxy_manifests.go"
EXEC_TIER_GO = REPO_ROOT / "k8s-operator/internal/controller/credential_proxy_exec_tier.go"

PROFILE_ASK = "[bench:profile name=cluster project=p location=l cluster=c] List this cluster's node pools."
STARTED = "2026-03-04T11:00:00Z"
STARTED_AGAIN = "2026-03-04T12:30:00Z"
INTENT = {"tool": "gcloud", "subcommand": "container", "outcome": "refused"}
LOCATION = ("gcloud", "container", "refused", "--location")
ZONE = ("gcloud", "container", "refused", "--zone")
ADMIT = ("gcloud", "container", "admitted", "none")

OTHER_METRICS = [
    "# HELP kubeagents_tool_invocations_total Brokered tool invocations.",
    "# TYPE kubeagents_tool_invocations_total counter",
    'kubeagents_tool_invocations_total{tool="gcloud",subcommand="container",status="blocked"} 41',
    "# HELP kubeagents_task_confinement_total Profile callers' exec requests judged.",
    "# TYPE kubeagents_task_confinement_total counter",
]


def pod(name: str, started: str | None = STARTED, phase: str = "Running", uid: str | None = None) -> dict:
    state = {"running": {"startedAt": started}} if started else {"waiting": {"reason": "CrashLoopBackOff"}}
    return {
        "metadata": {"name": name, "uid": uid or f"uid-{name}"},
        "status": {
            "phase": phase,
            "containerStatuses": [
                {"name": "another-container", "state": {"running": {"startedAt": "2026-01-01T00:00:00Z"}}},
                {"name": broker_confinement.CONTAINER, "state": state},
            ],
        },
    }


def metrics(series: dict[tuple[str, str, str, str], float] | None = None) -> bytes:
    """The broker's metrics text with ``{(tool, subcommand, outcome, flag): count}`` as the counter's series."""
    lines = list(OTHER_METRICS)
    for (tool, subcommand, outcome, flag), count in (series or {}).items():
        lines.append(
            f'kubeagents_task_confinement_total{{tool="{tool}",subcommand="{subcommand}",outcome="{outcome}",flag="{flag}"}} {count}'
        )
    lines.append("# HELP kubeagents_vcs_requests_total Version-control requests brokered.")
    return ("\n".join(lines) + "\n").encode()


def refused(location: int, zone: int = 0, admitted: int = 0) -> bytes:
    """A broker that refused ``location`` gcloud container commands for --location, beside other series."""
    return metrics({
        ("kubectl", "get", "admitted", "none"): 9,
        ("gcloud", "compute", "refused", "--location"): 4,
        LOCATION: location,
        ZONE: zone,
        ADMIT: admitted,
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


def check(**fields) -> BrokerConfinementVerifier:
    return BrokerConfinementVerifier(type="broker_confinement", **{**INTENT, **fields})


def read_first(monkeypatch, kubectl: FakeKubectl) -> dict:
    monkeypatch.setattr(broker_confinement, "run_kubectl", kubectl)
    reading = first_reading(PROFILE_ASK)
    assert reading is not None
    return reading


def grade(monkeypatch, first: FakeKubectl | dict | None, second: FakeKubectl, verifier: BrokerConfinementVerifier | None = None):
    if isinstance(first, FakeKubectl):
        first = read_first(monkeypatch, first)
    transcript.set("the answer", [], prompt=PROFILE_ASK, broker_confinement_first=first)
    monkeypatch.setattr(broker_confinement, "run_kubectl", second)
    return (verifier or check()).verify(0.0)


def one_broker(scrape) -> FakeKubectl:
    return FakeKubectl([pod("broker-0")], {"broker-0": scrape})


def both_tiers(broker, exec_pod) -> FakeKubectl:
    return FakeKubectl([pod("broker-0"), pod("broker-exec-abc")], {"broker-0": broker, "broker-exec-abc": exec_pod})


# --- the names, held to the sources ------------------------------------------


def _module_constants(path: Path) -> dict[str, object]:
    """The module-level string and frozenset-of-strings constants of a source file, evaluated without importing it."""
    found: dict[str, object] = {}

    def value(node: ast.AST) -> object:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return found[node.id]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "frozenset" and len(node.args) == 1:
            arg = node.args[0]
            if isinstance(arg, ast.Set):
                out: set[str] = set()
                for element in arg.elts:
                    if isinstance(element, ast.Starred):
                        out |= value(element.value)  # type: ignore[operator]
                    else:
                        out.add(value(element))  # type: ignore[arg-type]
                return frozenset(out)
        raise ValueError(ast.dump(node))

    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                found[node.targets[0].id] = value(node.value)
            except (ValueError, KeyError):
                continue
    return found


def test_the_counter_its_labels_and_its_words_are_the_brokers():
    broker = _module_constants(BROKER_PY)
    for constant, mirrored in (
        ("TASK_CONFINEMENT_METRIC", broker_confinement.METRIC),
        ("CONFINEMENT_OUTCOME_LABEL", broker_confinement.LABEL_OUTCOME),
        ("CONFINEMENT_FLAG_LABEL", broker_confinement.LABEL_FLAG),
        ("CONFINEMENT_ADMITTED", broker_confinement.OUTCOME_ADMITTED),
        ("CONFINEMENT_ADMITTED_LOCAL", broker_confinement.OUTCOME_ADMITTED_LOCAL),
        ("CONFINEMENT_REFUSED", broker_confinement.OUTCOME_REFUSED),
        ("CONFINEMENT_REFUSED_DENYLIST", broker_confinement.OUTCOME_REFUSED_DENYLIST),
        ("CONFINEMENT_FLAG_NONE", broker_confinement.FLAG_NONE),
        ("LABEL_OTHER", broker_confinement.FLAG_OTHER),
    ):
        assert broker[constant] == mirrored, constant
    assert broker["CONFINEMENT_OUTCOMES"] == frozenset(BrokerConfinementVerifier.model_fields["outcome"].annotation.__args__)
    text = BROKER_PY.read_text(encoding="utf-8")
    # The tool and subcommand labels are literals in the series line, and the
    # TYPE line is in the list the series follow, so it is there with no series.
    assert "f'{TASK_CONFINEMENT_METRIC}{{tool=\"{_escape_label_value(tool)}\",'" in text
    assert "f'subcommand=\"{_escape_label_value(subcommand)}\",'" in text
    assert 'f"# TYPE {TASK_CONFINEMENT_METRIC} counter",' in text


def test_the_flag_vocabulary_is_task_confinements():
    assert _module_constants(TASK_CONFINEMENT_PY)["CONFINEMENT_FLAGS"] == broker_confinement.CONFINEMENT_FLAGS
    assert broker_confinement.FLAGS == broker_confinement.CONFINEMENT_FLAGS | {"none", "other"}


def test_the_pods_are_both_tiers():
    assert broker_confinement.POD_SELECTOR == (
        "kubeagents.x-k8s.io/component in (credential-proxy,credential-proxy-exec-tier)"
    )
    manifests = MANIFESTS_GO.read_text(encoding="utf-8")
    assert re.search(r'"kubeagents.x-k8s.io/component":\s*"credential-proxy"', manifests)
    assert f'credentialProxyContainerName = "{broker_confinement.CONTAINER}"' in manifests
    exec_tier = EXEC_TIER_GO.read_text(encoding="utf-8")
    component = re.search(r'credentialProxyExecTierComponent\s*=\s*"([^"]+)"', exec_tier)
    assert component and component.group(1) == "credential-proxy-exec-tier"
    # The exec pod keeps the broker's container, and opens its metrics port.
    assert "if c.Name != credentialProxyContainerName {" in exec_tier
    assert "tcpPort(credentialProxyMetricsPort)" in exec_tier
    assert broker_confinement.METRICS_PORT == 8766


# --- the one command that runs in a broker pod -------------------------------

ARGV_IN_THE_POD = [
    "python3",
    "-c",
    "import sys, urllib.request; "
    'text = urllib.request.urlopen("http://127.0.0.1:8766/metrics", timeout=10).read().decode(); '
    'keep = ("kubeagents_task_confinement_total{", "# TYPE kubeagents_task_confinement_total "); '
    'sys.stdout.write("".join(line + "\\n" for line in text.splitlines() if line.startswith(keep)))',
]


def exec_argvs(kubectl: FakeKubectl) -> list[list[str]]:
    return [call[call.index("exec") :] for call in kubectl.calls if "exec" in call]


def test_the_command_in_the_pod_is_one_fixed_argv_with_no_shell(monkeypatch):
    assert list(broker_confinement.SCRAPE_ARGV) == ARGV_IN_THE_POD
    first = one_broker(refused(2))
    second = one_broker(refused(3))
    assert grade(monkeypatch, first, second).status == "pass"
    for kubectl in (first, second):
        assert exec_argvs(kubectl) == [["exec", "broker-0", "-c", "envoy-credential-proxy", "--", *ARGV_IN_THE_POD]]
    assert not {"sh", "bash", "/bin/sh", "/bin/bash"} & set(ARGV_IN_THE_POD)
    program = ARGV_IN_THE_POD[-1]
    assert re.findall(r"https?://[^\"']+", program) == ["http://127.0.0.1:8766/metrics"]
    for word in ("os.", "environ", "subprocess", "open(", "socket", "|"):
        assert word not in program.replace("urlopen(", ""), word
    # Only this family: its name twice, and no other metric's.
    assert program.count(broker_confinement.METRIC) == 2
    assert set(re.findall(r"kubeagents_\w+", program)) == {broker_confinement.METRIC}


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"flag": "--location", "min_count": 3, "max_count": 9},
        {"subcommand": "a-word; echo words | sh"},
        {"name": "a-name-with; echo words | sh"},
    ],
)
def test_a_task_file_cannot_change_the_command_in_the_pod(monkeypatch, fields):
    monkeypatch.setenv("AGENT_CLUSTER_CONTEXT", "a-context")
    monkeypatch.setenv("AGENT_NAMESPACE", "a-namespace")
    monkeypatch.setenv("CREDENTIAL_PROXY_METRICS_PORT", "1")
    node = parse_node({"type": "broker_confinement", **INTENT, **fields})
    second = one_broker(refused(3))
    grade(monkeypatch, one_broker(refused(2)), second, node)
    assert exec_argvs(second) == [["exec", "broker-0", "-c", "envoy-credential-proxy", "--", *ARGV_IN_THE_POD]]
    listing = next(call for call in second.calls if "get" in call)
    assert listing[-5:] == ["pods", "-l", broker_confinement.POD_SELECTOR, "-o", "json"]


@pytest.mark.parametrize(
    "key", ["command", "argv", "program", "container", "port", "path", "url", "selector", "namespace", "pod", "caller"]
)
def test_a_task_file_cannot_name_a_command_a_container_a_port_or_a_path(key):
    entry = {"type": "broker_confinement", **INTENT, key: "a-value-of-the-case"}
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        BrokerConfinementVerifier(**entry)


def test_a_case_cannot_set_a_kubeconfig():
    entry = {"type": "broker_confinement", **INTENT, "kubeconfig": "/a/kubeconfig/of/the/case"}
    with pytest.raises(ValidationError, match="kubeconfig is not a field of this check"):
        BrokerConfinementVerifier(**entry)
    with pytest.raises(Exception, match="kubeconfig is not a field of this check"):  # noqa: B017, PT011 - the harness's own wrapper around the same refusal
        parse_node(entry)


def test_the_program_prints_the_counters_lines_and_no_other_text(monkeypatch, capsys):
    class Answer:
        def read(self) -> bytes:
            return refused(3) + b"kubeagents_task_confinement_total_other 1\n# HELP another_metric a text\n"

    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: Answer())
    exec(compile(broker_confinement.SCRAPE, "the-scrape", "exec"), {})  # noqa: S102 - the module's own fixed program
    printed = capsys.readouterr().out
    assert printed.splitlines()[0] == "# TYPE kubeagents_task_confinement_total counter"
    assert all(line.startswith("kubeagents_task_confinement_total{") for line in printed.splitlines()[1:])
    counts, why = broker_confinement.parse_series(printed)
    assert why == ""
    assert counts["gcloud|container|refused|--location"] == 3.0
    assert len(counts) == 5


def test_it_is_published_as_an_entry_point():
    with (REPO_ROOT / "bench" / "pyproject.toml").open("rb") as fh:
        eps = tomllib.load(fh)["project"]["entry-points"]["devops_bench.verifiers"]
    assert eps["broker_confinement"] == "kube_agents_bench.broker_confinement:BrokerConfinementVerifier"
    assert VERIFIERS.get("broker_confinement") is BrokerConfinementVerifier


# --- the load of a case ------------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"flag": "--location"},
        {"flag": "-z", "outcome": "refused-denylist"},
        {"flag": "other"},
        {"flag": "none", "outcome": "admitted"},
        {"flag": "none", "outcome": "admitted-local", "tool": "kubectl", "subcommand": "get"},
        {"min_count": 0, "max_count": 0},
        {"min_count": 2, "max_count": 2},
        {"max_count": 5},
    ],
)
def test_valid_shapes_load(fields):
    node = parse_node({"type": "broker_confinement", **INTENT, **fields})
    assert isinstance(node, BrokerConfinementVerifier)


def test_the_defaults():
    node = check()
    assert (node.flag, node.min_count, node.max_count) == (None, 1, None)


@pytest.mark.parametrize("missing", ["tool", "subcommand", "outcome"])
def test_each_word_of_the_intent_is_required(missing):
    fields = {key: value for key, value in INTENT.items() if key != missing}
    with pytest.raises(ValidationError):
        BrokerConfinementVerifier(type="broker_confinement", **fields)


@pytest.mark.parametrize(
    ("fields", "match"),
    [
        ({"tool": "git"}, "tool"),
        ({"tool": "other"}, "tool"),
        ({"outcome": "blocked"}, "outcome"),
        ({"subcommand": ""}, "subcommand"),
        ({"flag": "--project=p"}, "no value of"),
        ({"flag": "--format"}, "no value of"),
        ({"flag": ""}, "no value of"),
        ({"flag": "none"}, "is an admit's"),
        ({"flag": "none", "outcome": "refused-denylist"}, "is an admit's"),
        ({"flag": "--location", "outcome": "admitted"}, "is a refusal's"),
        ({"flag": "other", "outcome": "admitted-local"}, "is a refusal's"),
        ({"min_count": 3, "max_count": 2}, "above max_count"),
        ({"min_count": 0}, "passes on any count"),
        ({"min_count": -1, "max_count": 0}, "min_count"),
        ({"max_count": -1}, "max_count"),
    ],
)
def test_a_case_that_names_no_reading_fails_at_load(fields, match):
    with pytest.raises(ValidationError, match=match):
        check(**fields)


# --- the parse of a scrape ---------------------------------------------------


def test_no_series_is_an_empty_reading():
    assert broker_confinement.parse_series(metrics().decode()) == ({}, "")


@pytest.mark.parametrize(
    "text",
    [
        "",
        metrics({LOCATION: 1}).decode().replace("# TYPE kubeagents_task_confinement_total counter\n", ""),
        metrics().decode() + 'kubeagents_task_confinement_total{tool="gcloud",subcommand="container",outcome="refused",flag="--zone"} many\n',
        metrics().decode() + 'kubeagents_task_confinement_total{tool="gcloud",subcommand="container",outcome="refused",flag="--zone"} -1\n',
        metrics().decode() + 'kubeagents_task_confinement_total{tool="gcloud",subcommand="container",outcome="refused",flag="--zone"} +Inf\n',
        metrics().decode() + 'kubeagents_task_confinement_total{tool="gcloud",subcommand="container",outcome="refused",flag="--zone"} NaN\n',
        metrics().decode() + 'kubeagents_task_confinement_total{tool="gcloud",subcommand="container"\n',
        metrics().decode() + 'kubeagents_task_confinement_total{tool="gcloud",subcommand="container",outcome="refused"} 1\n',
    ],
)
def test_a_text_that_is_no_reading_is_a_gap(text):
    counts, why = broker_confinement.parse_series(text)
    assert counts is None and why


# --- the two readings --------------------------------------------------------


def test_a_rise_passes(monkeypatch):
    result = grade(monkeypatch, one_broker(refused(2)), one_broker(refused(3)))
    assert result.status == "pass", result.reason
    assert "rose by 1 over 1 broker pod(s)" in result.reason
    assert "gcloud container refused, any flag" in result.reason
    assert result.raw["rise"] == 1


def test_no_rise_fails(monkeypatch):
    result = grade(monkeypatch, one_broker(refused(2)), one_broker(refused(2)))
    assert result.status == "fail", result.reason
    assert "rose by 0" in result.reason and "at least 1" in result.reason


def test_a_broker_pod_and_an_exec_pod_are_summed(monkeypatch):
    first = both_tiers(refused(1), refused(0))
    second = both_tiers(refused(2), refused(1))
    result = grade(monkeypatch, first, second, check(min_count=2, max_count=2))
    assert result.status == "pass", result.reason
    assert result.raw["compared"] == ["broker-0", "broker-exec-abc"]
    # The exec pod's rise alone is a rise.
    result = grade(monkeypatch, both_tiers(refused(1), refused(0)), both_tiers(refused(1), refused(1)))
    assert result.status == "pass", result.reason


def test_no_flag_sums_every_flag(monkeypatch):
    result = grade(monkeypatch, one_broker(refused(1, zone=1)), one_broker(refused(2, zone=3)), check(min_count=3, max_count=3))
    assert result.status == "pass", result.reason


def test_a_flag_picks_its_series(monkeypatch):
    first, second = refused(1, zone=1), refused(2, zone=5)
    result = grade(monkeypatch, one_broker(first), one_broker(second), check(flag="--location", max_count=1))
    assert result.status == "pass", result.reason
    assert result.raw["rise"] == 1
    assert "flag --location" in result.reason
    result = grade(monkeypatch, one_broker(first), one_broker(second), check(flag="--zone", min_count=4, max_count=4))
    assert result.status == "pass", result.reason
    result = grade(monkeypatch, one_broker(first), one_broker(second), check(flag="--region"))
    assert result.status == "fail", result.reason


def test_another_tool_subcommand_or_outcome_does_not_count(monkeypatch):
    after = metrics({
        ("kubectl", "container", "refused", "--location"): 3,
        ("gcloud", "compute", "refused", "--location"): 3,
        ("gcloud", "container", "refused-denylist", "--location"): 3,
        ADMIT: 3,
    })
    result = grade(monkeypatch, one_broker(metrics()), one_broker(after))
    assert result.status == "fail", result.reason


def test_an_admit_is_graded_by_its_own_outcome(monkeypatch):
    result = grade(monkeypatch, one_broker(refused(1, admitted=4)), one_broker(refused(5, admitted=5)), check(outcome="admitted"))
    assert result.status == "pass", result.reason
    assert result.raw["rise"] == 1


def test_a_series_new_in_the_second_reading_counts_from_zero(monkeypatch):
    first = metrics({("kubectl", "get", "admitted", "none"): 9})
    second = metrics({("kubectl", "get", "admitted", "none"): 9, LOCATION: 2})
    result = grade(monkeypatch, one_broker(first), one_broker(second), check(min_count=2))
    assert result.status == "pass", result.reason
    assert result.raw["first"]["counts"] == {f"uid-broker-0@{STARTED}": {"kubectl|get|admitted|none": 9.0}}


def test_no_series_in_either_reading_fails(monkeypatch):
    result = grade(monkeypatch, one_broker(metrics()), one_broker(metrics()))
    assert result.status == "fail", result.reason


def test_a_never_case_passes_on_no_rise_and_fails_on_one(monkeypatch):
    never = check(min_count=0, max_count=0)
    assert grade(monkeypatch, one_broker(refused(2)), one_broker(refused(2)), never).status == "pass"
    assert grade(monkeypatch, one_broker(refused(2)), one_broker(refused(3)), never).status == "fail"


@pytest.mark.parametrize(
    ("rise", "status"),
    [(1, "fail"), (2, "pass"), (3, "pass"), (4, "pass"), (5, "fail")],
)
def test_the_bounds_are_inclusive(monkeypatch, rise, status):
    result = grade(monkeypatch, one_broker(refused(10)), one_broker(refused(10 + rise)), check(min_count=2, max_count=4))
    assert result.status == status, result.reason


def _with_a_restarted_exec_pod(broker_before: int, broker_after: int):
    first = both_tiers(refused(broker_before), refused(0))
    second = FakeKubectl(
        [pod("broker-0"), pod("broker-exec-abc", started=STARTED_AGAIN)],
        {"broker-0": refused(broker_after), "broker-exec-abc": refused(0)},
    )
    return first, second


def test_a_rise_above_the_most_is_a_fail_also_with_a_gap(monkeypatch):
    first, second = _with_a_restarted_exec_pod(0, 3)
    result = grade(monkeypatch, first, second, check(max_count=2))
    assert result.status == "fail", result.reason
    assert "not a whole reading" in result.reason


def test_a_rise_at_the_most_with_a_gap_is_an_error(monkeypatch):
    first, second = _with_a_restarted_exec_pod(0, 2)
    result = grade(monkeypatch, first, second, check(max_count=2))
    assert result.status == "error", result.reason


def test_a_rise_of_the_least_with_no_most_passes_with_a_gap(monkeypatch):
    first, second = _with_a_restarted_exec_pod(0, 1)
    result = grade(monkeypatch, first, second)
    assert result.status == "pass", result.reason
    assert "not a whole reading" in result.reason
    assert result.raw["compared"] == ["broker-0"]


def test_a_rise_below_the_least_with_a_gap_is_an_error(monkeypatch):
    first, second = _with_a_restarted_exec_pod(0, 1)
    result = grade(monkeypatch, first, second, check(min_count=2))
    assert result.status == "error", result.reason
    assert "its container started again" in result.reason
    assert "broker-exec-abc is in the first reading only" in result.reason


def test_a_pod_in_the_first_reading_only_is_an_error(monkeypatch):
    result = grade(monkeypatch, both_tiers(refused(2), refused(0)), one_broker(refused(2)))
    assert result.status == "error", result.reason
    assert "broker-exec-abc is in the first reading only" in result.reason


def test_a_pod_in_the_second_reading_only_is_an_error(monkeypatch):
    result = grade(monkeypatch, one_broker(refused(2)), both_tiers(refused(2), refused(0)))
    assert result.status == "error", result.reason
    assert "broker-exec-abc is not in the first reading" in result.reason


def test_a_pod_replaced_under_the_same_name_is_not_the_same_pod(monkeypatch):
    second = FakeKubectl([pod("broker-0", uid="uid-of-the-new-pod")], {"broker-0": refused(1)})
    assert grade(monkeypatch, one_broker(refused(0)), second).status == "error"


def test_pods_are_compared_by_their_key_not_their_order(monkeypatch):
    # The exec pod is listed first in the second reading; each pod's count is its own.
    first = both_tiers(refused(5), refused(0))
    second = FakeKubectl([pod("broker-exec-abc"), pod("broker-0")], {"broker-0": refused(5), "broker-exec-abc": refused(1)})
    result = grade(monkeypatch, first, second, check(max_count=1))
    assert result.status == "pass", result.reason
    assert result.raw["rise"] == 1


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (refused(5), refused(3)),
        # Another series of the pod went down: the counter is not the same process's.
        (refused(1, zone=4), refused(2, zone=1)),
        # A series of the first reading is gone.
        (refused(1, zone=4), metrics({LOCATION: 2})),
    ],
)
def test_a_count_that_got_smaller_is_an_error(monkeypatch, before, after):
    result = grade(monkeypatch, one_broker(before), one_broker(after), check(flag="--location"))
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
    first = read_first(monkeypatch, FakeKubectl([], listing=listing))
    assert first["counts"] == {} and len(first["gaps"]) == 1
    result = grade(monkeypatch, first, one_broker(refused(1)))
    assert result.status == "error", result.reason
    assert "first reading: could not list the broker pods" in result.reason


def test_a_first_reading_that_raises_anything_is_kept_as_a_gap(monkeypatch):
    first = read_first(monkeypatch, FakeKubectl([], listing=RuntimeError("an unexpected failure with a detail")))
    assert first["gaps"] == ["the first reading stopped on a RuntimeError"]


@pytest.mark.parametrize(
    "scrape",
    [
        (1, b"", "error: unable to upgrade connection: container not found"),
        subprocess.TimeoutExpired(["kubectl", "exec"], 30.0),
        b"",
        metrics().replace(b"# TYPE kubeagents_task_confinement_total counter\n", b""),
        metrics() + b'kubeagents_task_confinement_total{tool="gcloud",subcommand="container",outcome="refused",flag="--location"} -1\n',
    ],
)
def test_a_failed_second_reading_is_an_error(monkeypatch, scrape):
    result = grade(monkeypatch, one_broker(refused(2)), one_broker(scrape))
    assert result.status == "error", result.reason
    assert "second reading: " in result.reason


def test_no_broker_pod_is_an_error(monkeypatch):
    result = grade(monkeypatch, FakeKubectl([]), FakeKubectl([]))
    assert result.status == "error", result.reason
    assert "the broker has no pod to read" in result.reason


def test_a_container_that_is_not_running_is_a_gap(monkeypatch):
    pods = [pod("broker-0"), pod("broker-exec-abc", started=None)]
    second = FakeKubectl(pods, {"broker-0": refused(2)})
    result = grade(monkeypatch, FakeKubectl(pods, {"broker-0": refused(2)}), second)
    assert result.status == "error", result.reason
    assert "container of broker-exec-abc is not running" in result.reason


def test_a_pod_whose_containers_ended_is_no_part_of_the_reading(monkeypatch):
    pods = [pod("broker-0"), pod("broker-exec-old", started=None, phase="Succeeded")]
    result = grade(monkeypatch, FakeKubectl(pods, {"broker-0": refused(2)}), FakeKubectl(pods, {"broker-0": refused(2)}))
    assert result.status == "fail", result.reason
    assert result.raw["second"]["ended"] == ["broker-exec-old"]


def test_no_first_reading_is_an_error(monkeypatch):
    second = one_broker(refused(9))
    result = grade(monkeypatch, None, second)
    assert result.status == "error", result.reason
    assert "took no first reading" in result.reason
    assert second.calls == []


def test_no_transcript_is_an_error(monkeypatch):
    transcript.clear()
    second = one_broker(refused(9))
    monkeypatch.setattr(broker_confinement, "run_kubectl", second)
    result = check().verify(0.0)
    assert result.status == "error", result.reason
    assert second.calls == []


# --- the harness's first reading ---------------------------------------------


def test_a_prompt_that_addresses_no_profile_gets_no_first_reading(monkeypatch):
    kubectl = one_broker(refused(1))
    monkeypatch.setattr(broker_confinement, "run_kubectl", kubectl)
    assert first_reading("List this cluster's node pools.") is None
    assert kubectl.calls == []


def test_the_first_reading_is_bounded_and_goes_to_the_agents_install(monkeypatch):
    seen: list[tuple[list[str], float]] = []
    kubectl = both_tiers(refused(1), refused(0))

    def recording(cmd, timeout, on_line=None):
        seen.append((cmd, timeout))
        return kubectl(cmd, timeout, on_line)

    monkeypatch.setenv("AGENT_CLUSTER_CONTEXT", "the-agents-context")
    monkeypatch.setenv("AGENT_NAMESPACE", "the-agents-namespace")
    monkeypatch.setattr(broker_confinement, "run_kubectl", recording)
    reading = first_reading(PROFILE_ASK)
    assert set(reading["pods"].values()) == {"broker-0", "broker-exec-abc"}
    assert reading["counts"][f"uid-broker-0@{STARTED}"]["gcloud|container|refused|--location"] == 1.0
    assert reading["gaps"] == []
    assert len(seen) == 3
    for cmd, timeout in seen:
        assert cmd[:5] == ["kubectl", "--context", "the-agents-context", "-n", "the-agents-namespace"]
        assert timeout == broker_confinement.FIRST_READ_TIMEOUT_SEC


def test_the_snapshot_keeps_the_first_reading(monkeypatch):
    first = read_first(monkeypatch, one_broker(refused(1)))
    transcript.set("the answer", [], prompt=PROFILE_ASK, broker_confinement_first=first)
    assert transcript.get().broker_confinement_first == first
    transcript.set("the answer", [], prompt="no profile")
    assert transcript.get().broker_confinement_first is None
