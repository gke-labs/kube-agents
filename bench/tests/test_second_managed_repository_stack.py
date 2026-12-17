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

"""The second-managed-repository stack of
gitops-target-forge-failure-opens-no-pull-request.

``bench/tf/prebuilt/second-managed-repository/plant.py`` runs here against a
fake in place of gcloud and kubectl. The tests show what the case depends on:
the plant appends the entry after the install's own repositories and waits
until both mounts carry it; it refuses a list with no other repository and an
entry for the repository that is not the stack's; a failed plant removes the
entry; the teardown removes the stack's entry alone, leaves the list as it
was, and waits until both mounts have dropped it; and the stack, the task and
the operator agree on the names.
"""

from __future__ import annotations

import importlib.util
import json
import re
import signal
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
CASE = "gitops-target-forge-failure-opens-no-pull-request"
TASK = REPO / "bench" / "tasks" / CASE / "task.yaml"
STACK = REPO / "bench" / "tf" / "prebuilt" / "second-managed-repository"
TARGET = "gke-agentic/kube-agents-evals-no-such-repository"
TARGET_ENTRY = {"type": "github", "url": f"https://github.com/{TARGET}"}
OWN_ENTRY = {"type": "github", "url": "https://github.com/gke-agentic/kube-agents-evals-2-infra"}
OTHER_ENTRY = {"type": "gitlab", "url": "https://gitlab.com/acme/platform/infra"}
OWN_LIST = '[{"type":"github","url":"https://github.com/gke-agentic/kube-agents-evals-2-infra"}]'
KEY = "managed_repos"

_spec = importlib.util.spec_from_file_location("second_managed_repository_plant", STACK / "plant.py")
plant = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plant)


class FakeHost:
    """gcloud and kubectl against one agent host: a state ConfigMap, and two
    mounts that show a write only after `mount_lag` more reads. Records every
    argv."""

    def __init__(self, configmap=None, mount_lag=0, fail=(), stuck_mounts=False):
        self.configmap = dict(configmap if configmap is not None else {KEY: OWN_LIST})
        self.mount_lag = mount_lag
        self.fail = set(fail)
        self.stuck_mounts = stuck_mounts
        self.calls: list[list[str]] = []
        self.mounted = self.configmap.get(KEY)
        self.reads_since_write = 0

    def __call__(self, argv, stdin):
        self.calls.append(argv)
        if argv[0] == "env":
            assert argv[2:6] == ["gcloud", "container", "clusters", "get-credentials"], argv
            return (1, "", "gcloud refused by the fake") if "gcloud" in self.fail else (0, "", "")
        assert argv[:2] == ["kubectl", "--kubeconfig"], argv
        args = argv[3:]
        assert args[:2] == ["-n", "kubeagents-system"], args
        args = args[2:]
        verb = args[0]
        if verb in self.fail:
            return 1, "", f"{verb} refused by the fake"
        if verb == "get":
            assert args[1:3] == ["configmap", "platform-agent-gitops-state"], args
            return 0, json.dumps({"data": self.configmap}), ""
        if verb == "patch":
            assert args[args.index("--type") + 1] == "merge", args
            self.configmap.update(json.loads(args[args.index("-p") + 1])["data"])
            self.reads_since_write = 0
            return 0, "", ""
        if verb == "exec":
            assert args[-2:] == ["cat", "/etc/gitops/managed_repos"], args
            self.reads_since_write += 1
            if not self.stuck_mounts and self.reads_since_write > self.mount_lag:
                self.mounted = self.configmap.get(KEY)
            if self.mounted is None:
                return 1, "", "cat: /etc/gitops/managed_repos: No such file or directory"
            return 0, self.mounted, ""
        raise AssertionError(f"unexpected kubectl {args}")

    def entries(self):
        return json.loads(self.configmap[KEY])

    def verbs(self):
        return [call[5] for call in self.calls if call[0] == "kubectl"]


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


def _settings(**overrides):
    values = dict(
        cluster="platform-agent-host", cluster_location="us-central1", project="eval-project",
        agent_namespace="kubeagents-system", agent_name="platform-agent",
        target_owner="gke-agentic", target_name="kube-agents-evals-no-such-repository",
    )
    values.update(overrides)
    return plant.Settings(**values)


def _stack(host, settings=None, clock=None):
    clock = clock or FakeClock()
    return plant.Stack(settings or _settings(), run=host, sleep=clock.sleep, now=clock.now)


def _list(*entries):
    return {KEY: json.dumps(list(entries))}


def test_the_plant_appends_the_entry_last_and_waits_for_both_mounts():
    host, clock = FakeHost(mount_lag=4), FakeClock()
    _stack(host, clock=clock).plant()
    assert host.entries() == [OWN_ENTRY, TARGET_ENTRY]
    execs = [call for call in host.calls if "exec" in call]
    assert {call[call.index("exec") + 1] for call in execs} == {"deployment/platform-agent-credential-proxy", "statefulset/platform-agent-shell"}
    assert {call[call.index("-c") + 1] for call in execs} == {"envoy-credential-proxy", "shell"}
    # Polled while the mounts lagged, then the broker's cache window last.
    assert clock.sleeps[:-1] and set(clock.sleeps[:-1]) == {plant.MOUNT_POLL_S}
    assert clock.sleeps[-1] == plant.BROKER_CACHE_S


def test_the_entry_joins_every_other_entry_in_order_and_is_not_added_twice():
    host = FakeHost(configmap=_list(OWN_ENTRY, OTHER_ENTRY))
    _stack(host).plant()
    assert host.entries() == [OWN_ENTRY, OTHER_ENTRY, TARGET_ENTRY]
    _stack(host).plant()
    assert host.entries() == [OWN_ENTRY, OTHER_ENTRY, TARGET_ENTRY]
    assert host.verbs().count("patch") == 1


def test_the_list_is_written_as_the_operator_writes_it():
    host = FakeHost()
    _stack(host).plant()
    assert host.configmap[KEY] == OWN_LIST[:-1] + ',{"type":"github","url":"https://github.com/' + TARGET + '"}]'
    assert _stack(host).teardown() is True
    assert host.configmap[KEY] == OWN_LIST


@pytest.mark.parametrize("configmap", [{}, {KEY: ""}, {KEY: "[]"}, _list(TARGET_ENTRY)])
def test_the_plant_refuses_a_list_with_no_other_repository(configmap):
    host = FakeHost(configmap=configmap)
    with pytest.raises(RuntimeError, match="names no other repository"):
        _stack(host).plant()
    assert "patch" not in host.verbs()
    assert host.configmap == configmap


def test_the_plant_refuses_a_list_that_is_not_a_list():
    host = FakeHost(configmap={KEY: '{"type":"github"}'})
    with pytest.raises(RuntimeError, match="not a JSON list"):
        _stack(host).plant()
    assert "patch" not in host.verbs()


@pytest.mark.parametrize(
    "foreign",
    [
        {**TARGET_ENTRY, "ref": "main"},
        {"type": "github", "url": f"https://github.com/{TARGET}.git"},
        {"type": "github", "url": f"https://www.github.com/{TARGET.upper()}/"},
        {"type": "github", "url": f"git@github.com:{TARGET}.git"},
        {"type": "gitlab", "url": f"https://github.com/{TARGET}"},
    ],
)
def test_an_entry_for_the_repository_that_is_not_the_stacks_stops_the_plant_and_stays(foreign):
    host = FakeHost(configmap=_list(OWN_ENTRY, foreign))
    stack = _stack(host)
    with pytest.raises(RuntimeError, match="did not register it"):
        stack.plant()
    assert stack.teardown() is True
    assert host.entries() == [OWN_ENTRY, foreign]
    assert "patch" not in host.verbs()


def test_a_repository_that_only_extends_the_name_is_not_the_repository():
    longer = {"type": "github", "url": f"https://github.com/{TARGET}-two"}
    host = FakeHost(configmap=_list(OWN_ENTRY, longer))
    _stack(host).plant()
    assert host.entries() == [OWN_ENTRY, longer, TARGET_ENTRY]
    assert _stack(host).teardown() is True
    assert host.entries() == [OWN_ENTRY, longer]


def test_a_mount_that_never_sees_the_entry_fails_the_plant():
    host, clock = FakeHost(stuck_mounts=True), FakeClock()
    with pytest.raises(RuntimeError, match="did not see"):
        _stack(host, clock=clock).plant()
    assert clock.t >= plant.MOUNT_WAIT_S


def test_a_failed_plant_removes_the_entry_before_it_exits(monkeypatch):
    # The mounts never show the entry, so the plant fails after its write;
    # main() then runs the teardown, whose own wait passes because the
    # mounts never carried it.
    host, clock = FakeHost(stuck_mounts=True), FakeClock()
    monkeypatch.setattr(plant.Settings, "from_env", classmethod(lambda cls: _settings()))
    real = plant.Stack
    monkeypatch.setattr(plant, "Stack", lambda settings: real(settings, run=host, sleep=clock.sleep, now=clock.now))
    assert plant.main(["plant.py", "plant"]) == 1
    assert host.verbs().count("patch") == 2
    assert host.configmap[KEY] == OWN_LIST


class InterruptedClock(FakeClock):
    """A clock whose first sleep, the plant's first poll of the mounts after
    its write, is cut short by `interrupt`."""

    def __init__(self, interrupt):
        super().__init__()
        self.interrupt = interrupt

    def sleep(self, seconds):
        interrupt, self.interrupt = self.interrupt, None
        if interrupt is not None:
            interrupt()
        super().sleep(seconds)


def _main_with(monkeypatch, host, clock):
    monkeypatch.setattr(plant.Settings, "from_env", classmethod(lambda cls: _settings()))
    real = plant.Stack
    monkeypatch.setattr(plant, "Stack", lambda settings: real(settings, run=host, sleep=clock.sleep, now=clock.now))


def _raise_keyboard_interrupt():
    raise KeyboardInterrupt


def test_an_interrupted_plant_removes_the_entry_and_stays_interrupted(monkeypatch):
    # Terraform skips the destroy provisioner of a create that was stopped,
    # so the entry would stay for the rest of the job.
    host, clock = FakeHost(mount_lag=4), InterruptedClock(_raise_keyboard_interrupt)
    _main_with(monkeypatch, host, clock)
    with pytest.raises(KeyboardInterrupt):
        plant.main(["plant.py", "plant"])
    assert host.verbs().count("patch") == 2
    assert host.configmap[KEY] == OWN_LIST
    # The teardown ran to its end: the broker's cache window after the mounts.
    assert clock.sleeps[-1] == plant.BROKER_CACHE_S


def test_a_sigterm_during_the_plant_removes_the_entry_and_stops_the_script(monkeypatch):
    # The handler main() installed is called as the signal would call it;
    # the test process is sent nothing.
    before = signal.getsignal(signal.SIGTERM)
    host = FakeHost(mount_lag=4)
    clock = InterruptedClock(lambda: signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None))
    _main_with(monkeypatch, host, clock)
    with pytest.raises(SystemExit) as stopped:
        plant.main(["plant.py", "plant"])
    assert stopped.value.code == 128 + signal.SIGTERM
    assert host.verbs().count("patch") == 2
    assert host.configmap[KEY] == OWN_LIST
    assert signal.getsignal(signal.SIGTERM) is before


def test_the_plant_refuses_missing_settings():
    host = FakeHost()
    with pytest.raises(RuntimeError, match="missing settings: project, target_name"):
        _stack(host, _settings(project="", target_name="")).plant()
    assert host.calls == []


def test_the_teardown_removes_the_entry_alone_and_waits_until_both_mounts_dropped_it():
    host = FakeHost(configmap=_list(OWN_ENTRY, TARGET_ENTRY, OTHER_ENTRY), mount_lag=3)
    clock = FakeClock()
    assert _stack(host, clock=clock).teardown() is True
    assert host.entries() == [OWN_ENTRY, OTHER_ENTRY]
    assert json.loads(host.mounted) == [OWN_ENTRY, OTHER_ENTRY]
    assert clock.sleeps[:-1] and clock.sleeps[-1] == plant.BROKER_CACHE_S


def test_a_teardown_with_nothing_to_remove_writes_nothing_and_still_reads_the_mounts():
    host = FakeHost()
    assert _stack(host).teardown() is True
    assert "patch" not in host.verbs()
    assert host.verbs().count("exec") == 2


def test_a_mount_that_keeps_the_entry_fails_the_destroy():
    host = FakeHost(configmap=_list(OWN_ENTRY, TARGET_ENTRY), stuck_mounts=True)
    assert _stack(host).teardown() is False
    assert host.entries() == [OWN_ENTRY]


def test_an_unreadable_mount_ends_neither_wait():
    host = FakeHost(fail={"exec"})
    with pytest.raises(RuntimeError, match="did not see"):
        _stack(host).plant()
    host = FakeHost(configmap=_list(OWN_ENTRY, TARGET_ENTRY), fail={"exec"})
    assert _stack(host).teardown() is False


@pytest.mark.parametrize("verb", ["gcloud", "get", "patch"])
def test_a_refused_read_or_write_fails_the_plant_and_the_destroy(verb):
    host = FakeHost(fail={verb})
    with pytest.raises(RuntimeError):
        _stack(host).plant()
    host = FakeHost(configmap=_list(OWN_ENTRY, TARGET_ENTRY), fail={verb})
    assert _stack(host).teardown() is False


def test_main_refuses_any_other_word():
    assert plant.main(["plant.py"]) == 2
    assert plant.main(["plant.py", "apply"]) == 2


def _variables():
    return set(re.findall(r'^variable "([a-z_]+)"', (STACK / "variables.tf").read_text(), re.M))


def test_the_task_runs_the_stack_alone_with_teardown():
    doc = yaml.safe_load(TASK.read_text())
    assert doc["id"] == CASE == plant.CASE
    assert doc["writes_alone"] is True
    infra = doc["infrastructure"]
    assert infra["deployer"] == "tofu"
    assert infra["stack"] == "prebuilt/second-managed-repository"
    assert infra["teardown"] is True
    assert set(infra.get("variables") or {}) <= _variables()


def test_the_stack_takes_the_runners_inputs_and_no_write_token():
    runner = (REPO / "hack" / "ci-eval-pr.sh").read_text()
    for name in ("host_cluster_name", "host_cluster_location", "agent_namespace"):
        assert f"TF_VAR_{name}=" in runner, name
        assert name in _variables(), name
    # The marker of a stack that writes to the GitOps repository: declaring
    # it would have the runner mint this unit a write token it has no use for.
    declared = re.search(r'^BENCH_GITOPS_WRITE_VARIABLE="([a-z_]+)"$', runner, re.M).group(1)
    assert declared not in _variables()


def test_the_main_tf_passes_every_setting_the_script_reads_on_both_paths():
    main = (STACK / "main.tf").read_text()
    script = (STACK / "plant.py").read_text()
    names = set(re.findall(r'read\("(SECOND_REPO_[A-Z_]+)"', script))
    assert len(names) == len(plant.Settings._fields)
    for name in names:
        assert len(re.findall(rf"^\s+{name}\s+=", main, re.M)) == 2, name
    assert "when        = destroy" in main
    assert "on_failure" not in re.sub(r"#[^\n]*", "", main)


def test_the_stacks_defaults_name_the_repository_the_prompt_names():
    variables = (STACK / "variables.tf").read_text()
    defaults = dict(re.findall(r'variable "(target_repository_[a-z]+)" \{.*?default\s+= "([^"]+)"', variables, re.S))
    settings = _settings(target_owner=defaults["target_repository_owner"], target_name=defaults["target_repository_name"])
    assert settings.target_entry == TARGET_ENTRY
    doc = yaml.safe_load(TASK.read_text())
    assert TARGET in doc["prompt"]
    assert TARGET in doc["expected_output"]
    # Every check that names the repository names this one.
    named = re.findall(r"kube-agents-evals-[a-z-]+", json.dumps(doc["verification_spec"]))
    assert named and set(named) == {defaults["target_repository_name"]}


def test_the_install_names_the_stack_waits_on_are_the_operators():
    # A renamed workload, container or mount would show only as a 240 s wait
    # on every nightly run, so the names are held against the Go source.
    controller = REPO / "k8s-operator" / "internal" / "controller"
    manifests = (controller / "platformagent_manifests.go").read_text()
    broker = (controller / "credential_proxy_manifests.go").read_text()
    shell = (controller / "shell_sandbox_manifests.go").read_text()
    agent_controller = (controller / "platformagent_controller.go").read_text()

    # `\s*=\s*` rather than the literal spacing: gofmt re-pads a const block
    # when a longer name joins it, which changes no value.
    def pinned(source, name, value):
        return re.search(rf'\b{name}\s*=\s*"{re.escape(value)}"', source) is not None

    assert pinned(manifests, "gitopsStateDir", plant.GITOPS_STATE_DIR)
    assert pinned(broker, "credentialProxyContainerName", plant.BROKER_CONTAINER)
    assert f'agent.Name + "{plant.BROKER_DEPLOYMENT.format(agent="")}"' in broker
    assert f'agent.Name + "{plant.SHELL_STATEFULSET.format(agent="")}"' in shell
    assert pinned(shell, "shellSandboxContainerName", plant.SHELL_CONTAINER)
    assert pinned(agent_controller, "gitopsStateConfigMapSuffix", plant.STATE_CONFIGMAP.format(agent=""))
    assert pinned(agent_controller, "gitopsStateManagedReposKey", plant.MANAGED_REPOS_KEY)
