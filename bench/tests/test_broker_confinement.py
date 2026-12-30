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
import importlib.util
import json
import re
import subprocess
import sys
import tomllib
import urllib.request
from pathlib import Path

import pytest
import yaml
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
        {"subcommand": "other"},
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
    scrape, why = broker_confinement.parse_series(printed)
    assert why == ""
    assert scrape.counts["gcloud|container|refused|--location"] == 3.0
    assert len(scrape.counts) == 5 and scrape.dropped == 0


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
        ({"subcommand": "a-word; echo words | sh"}, "is no value the broker writes"),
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
    assert broker_confinement.parse_series(metrics().decode()) == (broker_confinement.Scrape({}, 0), "")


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
    scrape, why = broker_confinement.parse_series(text)
    assert scrape is None and why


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
        ("kubectl", "get", "refused", "other"): 3,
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
        # The exit wins over a text that would parse: a reading must come from a scrape that ended well.
        (1, refused(3), "error: command terminated with exit code 1"),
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


def test_only_ended_pods_is_a_gap_not_a_count_of_zero(monkeypatch):
    # A broker with no running pod, only evicted or finished ones, read
    # nothing: a "never refused" case is an error, not a pass, and a case
    # that wants a refusal is an error, not a fail.
    ended = [pod("broker-old", started=None, phase="Failed")]
    for verifier in (check(min_count=0, max_count=0), check()):
        result = grade(monkeypatch, FakeKubectl(ended), FakeKubectl(ended), verifier)
        assert result.status == "error", result.reason
        assert "every listed pod has ended" in result.reason


def test_the_labels_are_read_in_any_order():
    text = "\n".join([
        "# TYPE kubeagents_task_confinement_total counter",
        'kubeagents_task_confinement_total{flag="--location",outcome="refused",tool="gcloud",subcommand="container"} 3',
    ])
    scrape, why = broker_confinement.parse_series(text)
    assert scrape is not None, why
    assert scrape.counts == {"gcloud|container|refused|--location": 3.0}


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


# --- the closed vocabularies: subcommands and flags per tool -----------------

SCRIPTS_DIR = REPO_ROOT / "agents/platform/scripts"
# Run in a child interpreter, isolated (-I) with the broker's directory first
# on its path, so the broker's modules never land in this process's
# sys.modules. It prints what the broker computes at run time.
_BROKER_VOCABULARY = """
import json, sys
sys.path.insert(0, sys.argv[1])
import credential_proxy as broker
print(json.dumps({
    "profile_tools": sorted(broker.ROLE_EXECUTABLES[broker.CALLER_ROLE_PROFILE]),
    "exec_route_tools": sorted(broker.EXEC_ROUTE_EXECUTABLES),
    "subcommands": {
        tool: sorted(broker._subcommand_vocabulary(tool) | {broker.SUBCOMMAND_NONE, broker.LABEL_OTHER})
        for tool in ("kubectl", "gcloud")
    },
    "bare": [list(broker._tool_labels([tool])) for tool in ("kubectl", "gcloud")],
    "unlisted": [list(broker._tool_labels([tool, "no-such-word"])) for tool in ("kubectl", "gcloud")],
}))
"""


@pytest.fixture(scope="module")
def broker_vocabulary() -> dict:
    done = subprocess.run(
        [sys.executable, "-I", "-c", _BROKER_VOCABULARY, str(SCRIPTS_DIR)],
        capture_output=True, text=True, timeout=120, check=False, cwd=SCRIPTS_DIR,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout)


def test_the_subcommands_of_each_tool_are_the_brokers(broker_vocabulary):
    assert {tool: sorted(words) for tool, words in broker_confinement.SUBCOMMANDS.items()} == broker_vocabulary["subcommands"]
    # The two words of no listed subcommand are the broker's: a bare tool, and one the vocabulary does not list.
    assert broker_vocabulary["bare"] == [["kubectl", "none"], ["gcloud", "none"]]
    assert broker_vocabulary["unlisted"] == [["kubectl", "other"], ["gcloud", "other"]]
    broker = _module_constants(BROKER_PY)
    assert broker["SUBCOMMAND_NONE"] == broker_confinement.SUBCOMMAND_NONE
    assert broker["LABEL_OTHER"] == broker_confinement.SUBCOMMAND_OTHER


def test_the_tools_are_the_only_ones_the_counter_carries(broker_vocabulary):
    """The profile role runs these two alone, and the exec route refuses every other executable before confinement."""
    assert sorted(broker_confinement.TOOLS) == broker_vocabulary["profile_tools"] == broker_vocabulary["exec_route_tools"]
    assert broker_confinement.TOOLS == BrokerConfinementVerifier.model_fields["tool"].annotation.__args__
    assert set(broker_confinement.SUBCOMMANDS) == set(broker_confinement.TOOL_FLAGS) == set(broker_confinement.TOOLS)
    assert broker_confinement.OUTCOMES == frozenset(BrokerConfinementVerifier.model_fields["outcome"].annotation.__args__)


def _refusal_functions_naming_a_flag(path: Path) -> set[str]:
    """The top-level functions of ``path`` that raise a ConfinementRefusal with a ``flag``."""
    found: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if not isinstance(node, ast.FunctionDef):
            continue
        for call in ast.walk(node):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "ConfinementRefusal"
                and any(keyword.arg == "flag" for keyword in call.keywords)
            ):
                found.add(node.name)
    return found


def test_only_a_gcloud_refusal_names_a_flag():
    """Task confinement names a flag in _confine_gcloud alone, so a kubectl verdict carries `none` or `other`."""
    assert _refusal_functions_naming_a_flag(TASK_CONFINEMENT_PY) == {"_confine_gcloud"}
    assert broker_confinement.TOOL_FLAGS["kubectl"] == {"none", "other"}
    assert broker_confinement.TOOL_FLAGS["gcloud"] == broker_confinement.FLAGS


@pytest.mark.parametrize(
    ("tool", "subcommand"),
    [(tool, word) for tool, words in sorted(broker_confinement.SUBCOMMANDS.items()) for word in sorted(words)],
)
def test_every_subcommand_the_broker_writes_loads(tool, subcommand):
    flag = "other" if tool == "kubectl" else "--location"
    assert isinstance(parse_node({"type": "broker_confinement", "tool": tool, "subcommand": subcommand, "outcome": "refused", "flag": flag}), BrokerConfinementVerifier)


@pytest.mark.parametrize(
    ("tool", "subcommand"),
    [
        ("gcloud", "clusters"),
        ("gcloud", "container clusters"),
        ("gcloud", "Container"),
        ("gcloud", " container"),
        ("gcloud", "get"),
        ("kubectl", "container"),
        ("kubectl", "gets"),
        ("kubectl", "get pods"),
    ],
)
def test_a_subcommand_the_broker_never_writes_fails_at_load(tool, subcommand):
    entry = {"type": "broker_confinement", "tool": tool, "subcommand": subcommand, "outcome": "refused", "min_count": 0, "max_count": 0}
    with pytest.raises(ValidationError, match=f"subcommand {re.escape(repr(subcommand))} is no value the broker writes for {tool}"):
        BrokerConfinementVerifier(**entry)


@pytest.mark.parametrize("flag", sorted(broker_confinement.CONFINEMENT_FLAGS))
def test_a_kubectl_verdict_cannot_name_a_gcloud_flag(flag):
    with pytest.raises(ValidationError, match=f"flag {re.escape(repr(flag))} is never written for kubectl"):
        check(tool="kubectl", subcommand="get", flag=flag)
    assert check(tool="gcloud", subcommand="container", flag=flag).flag == flag


def test_a_kubectl_verdict_carries_none_or_other():
    assert check(tool="kubectl", subcommand="get", flag="other").flag == "other"
    assert check(tool="kubectl", subcommand="get", outcome="admitted", flag="none").flag == "none"


@pytest.fixture(scope="module")
def validator():
    spec = importlib.util.spec_from_file_location(
        "validate_bench_cases_for_broker_confinement_tests", REPO_ROOT / "scripts" / "validate_bench_cases.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _parser_problems(validator, tmp_path: Path, check_fields: dict) -> list[str]:
    case = {"id": "made-up-case", "name": "A case", "domain": "security", "fixtures": ["rbac-overgrant"], "writes_alone": True}
    path = tmp_path / "made-up-case" / "task.yaml"
    path.parent.mkdir(exist_ok=True)
    entry = {"name": "the-verdict", "role": "objective", "mode": "assert", "check": {"type": "broker_confinement", **check_fields}}
    path.write_text(yaml.safe_dump({**case, "verification_spec": [entry]}), encoding="utf-8")
    problems = validator.validate_paths([path])["made-up-case"]
    return [problem for problem in problems if validator.UNLOADABLE_ENTRY in problem]


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"tool": "gcloud", "subcommand": "clusters", "outcome": "refused"}, "is no value the broker writes"),
        ({"tool": "kubectl", "subcommand": "get", "outcome": "refused", "flag": "--location"}, "is never written for kubectl"),
    ],
)
def test_the_case_validator_refuses_what_the_broker_never_writes(validator, tmp_path, fields, reason):
    assert not isinstance(validator.spec_parser(), str)
    (problem,) = _parser_problems(validator, tmp_path, fields)
    assert problem.startswith("check 'the-verdict': ") and reason in problem
    assert _parser_problems(validator, tmp_path, {**fields, "subcommand": "container" if fields["tool"] == "gcloud" else "get", "flag": "other"}) == []


# --- the bounds of a scrape --------------------------------------------------


def _line(tool: str, subcommand: str, outcome: str, flag: str, count: float = 1) -> str:
    return f'kubeagents_task_confinement_total{{tool="{tool}",subcommand="{subcommand}",outcome="{outcome}",flag="{flag}"}} {count}\n'


@pytest.mark.parametrize(
    "unknown",
    [
        ("git", "status", "refused", "other"),
        ("other", "other", "refused", "other"),
        ("gcloud", "clusters", "refused", "--location"),
        ("gcloud", "container", "blocked", "--location"),
        ("gcloud", "container", "refused", "--format"),
        ("kubectl", "get", "refused", "--location"),
        ("kubectl", "container", "refused", "other"),
        # A `|` inside a value: no value of the broker's holds one, so it can never pass for another series' key.
        ("gcloud", "container|refused", "refused", "--location"),
        ("gcloud", "container", "refused", "--location|x"),
    ],
)
def test_a_series_the_broker_never_writes_is_dropped_and_counted(monkeypatch, unknown):
    scrape, why = broker_confinement.parse_series((refused(1) + _line(*unknown, count=7).encode()).decode())
    assert why == ""
    assert scrape.dropped == 1
    assert broker_confinement.series_key(*unknown) not in scrape.counts
    assert scrape.counts == broker_confinement.parse_series(refused(1).decode())[0].counts
    # In a graded run: the count of the dropped series per pod, and none of its values.
    after = refused(1) + _line(*unknown, count=7).encode()
    result = grade(monkeypatch, one_broker(refused(1)), one_broker(after), check(min_count=0, max_count=0))
    assert result.status == "pass", result.reason
    assert result.raw["second"]["dropped"] == {f"uid-broker-0@{STARTED}": 1}
    assert result.raw["first"]["dropped"] == {}
    text = json.dumps(result.raw) + result.reason
    baseline = grade(monkeypatch, one_broker(refused(1)), one_broker(refused(1)), check(min_count=0, max_count=0))
    known_text = json.dumps(baseline.raw) + baseline.reason
    assert [value for value in unknown if value in text and value not in known_text] == []
    assert broker_confinement.series_key(*unknown) not in text


def test_no_value_of_the_vocabularies_holds_the_separator_or_is_too_long():
    values = set(broker_confinement.FLAGS) | set(broker_confinement.OUTCOMES) | set(broker_confinement.TOOLS)
    for words in broker_confinement.SUBCOMMANDS.values():
        values |= words
    assert not any(broker_confinement.SERIES_SEPARATOR in value or "\\" in value or '"' in value for value in values)
    assert max(map(len, values)) <= broker_confinement.MAX_LABEL_VALUE_LENGTH


def test_the_series_cap_is_above_every_series_the_broker_can_write():
    possible = sum(
        len(broker_confinement.SUBCOMMANDS[tool])
        * sum(len(broker_confinement.TOOL_FLAGS[tool] & ({"none"} if outcome.startswith("admitted") else broker_confinement.FLAGS - {"none"})) for outcome in broker_confinement.OUTCOMES)
        for tool in broker_confinement.TOOLS
    )
    assert possible < broker_confinement.MAX_SERIES_PER_POD


def _many(count: int) -> str:
    # Dropped series: a cap that counted kept series alone would not bound them.
    return metrics().decode() + "".join(_line("gcloud", f"surface-{index}", "refused", "other") for index in range(count))


def test_a_scrape_over_the_series_cap_is_a_gap(monkeypatch):
    cap = broker_confinement.MAX_SERIES_PER_POD
    scrape, why = broker_confinement.parse_series(_many(cap))
    assert why == "" and scrape.dropped == cap
    scrape, why = broker_confinement.parse_series(_many(cap + 1))
    assert scrape is None and f"more than {cap} series" in why
    result = grade(monkeypatch, one_broker(refused(1)), one_broker((refused(2).decode() + _many(cap + 1)).encode()))
    assert result.status == "error", result.reason
    assert f"more than {cap} series" in result.reason


def test_a_label_value_over_the_length_cap_is_a_gap():
    longest = broker_confinement.MAX_LABEL_VALUE_LENGTH
    scrape, why = broker_confinement.parse_series(metrics().decode() + _line("gcloud", "s" * longest, "refused", "other"))
    assert why == "" and scrape.dropped == 1
    for labels in (("gcloud", "s" * (longest + 1), "refused", "other"), ("g" * (longest + 1), "container", "refused", "other")):
        scrape, why = broker_confinement.parse_series(metrics().decode() + _line(*labels))
        assert scrape is None and f"longer than {longest} characters" in why
        assert "s" * (longest + 1) not in why


@pytest.mark.parametrize("subcommand", ['cont\\"ainer', "container\\\\", "cont\\nainer", "\\container"])
def test_an_escaped_label_value_is_a_gap(subcommand):
    scrape, why = broker_confinement.parse_series(refused(1).decode() + _line("gcloud", subcommand, "refused", "--location"))
    assert scrape is None and "carries an escape" in why


def test_one_series_on_two_lines_is_a_gap_not_a_sum(monkeypatch):
    twice = refused(1).decode() + _line(*LOCATION, count=1)
    scrape, why = broker_confinement.parse_series(twice)
    assert scrape is None and "on two lines" in why
    result = grade(monkeypatch, one_broker(refused(1)), one_broker(twice.encode()))
    assert result.status == "error", result.reason
    # A dropped series on two lines is still dropped, each line counted.
    scrape, why = broker_confinement.parse_series(refused(1).decode() + _line("git", "x", "refused", "other") * 2)
    assert why == "" and scrape.dropped == 2
