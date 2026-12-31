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

"""kube_agents_bench.watcher_submit against a fake install.

The fake plays the chart and the operator: an upgrade with the value on renders
the CR field, the triage profile, the identity-map entry and the gateway's env
and mount, and rolls the gateway; with it off it removes them. Nothing here runs
helm or kubectl.
"""

import json
import subprocess
from pathlib import Path

import pytest

from kube_agents_bench import watcher_submit as ws

NAME = "platform-agent"
RELEASE = "kube-agents"
DIGEST = "a" * 64
STAMP = ws.DESCRIPTION_PREFIX + DIGEST


def _crd(with_field: bool) -> dict:
    triage = (
        {"properties": {"watcherSubmit": {"type": "boolean"}}}
        if with_field
        else {"properties": {}}
    )
    spec = {
        "properties": {
            "harness": {"properties": {"tuning": {"properties": {"triage": triage}}}}
        }
    }
    return {
        "spec": {
            "versions": [
                {
                    "name": "v1alpha1",
                    "served": True,
                    "schema": {"openAPIV3Schema": {"properties": {"spec": spec}}},
                }
            ]
        }
    }


def _done(args, stdout="", rc=0, stderr=""):
    return subprocess.CompletedProcess(list(args), rc, stdout, stderr)


class FakeInstall:
    """One install's state, shared by every Install built on it (a crash and the
    next lease's restore are two Installs over one FakeInstall)."""

    def __init__(self, crd_field=True, chart_on=False):
        self.crd_field = crd_field
        self.on = False
        self.rows = [{"revision": 1, "status": "deployed", "description": STAMP}]
        self.upgrade_rc = 0
        self.render = True  # the operator renders what the value asks for
        self.collateral = False  # an upgrade also rolls an unrelated workload
        self.gateway_gen = 1
        self.gateway_pod = "platform-agent-gateway-5d8f-aaaaa"
        self.upgrades = []
        self.rollout_rc = 0
        self.other_gen = 1
        # Collateral that leaves the generation alone: a container restart in
        # the operator, a StatefulSet pod replaced, a non-triage profile pool
        # rolled. Each is set to the name of the change it makes.
        self.collateral_kind = ""
        self.cm_restarts = 0
        self.nats_uid = "uid-nats-0"
        self.tse_pool_gen = 1
        # The A2A fabric's three rolling workloads, by kind/name -> generation;
        # empty for an install without the fabric. `stuck` never take a new
        # template; `rollout_fail` never finish a rollout.
        self.a2a = {
            f"deployment/{NAME}-a2a-gateway": 1,
            f"deployment/{NAME}-a2a-callout": 1,
            f"statefulset/{NAME}-a2a-nats": 1,
        }
        self.stuck = set()
        self.rollout_fail = set()
        self.rollouts = []
        if chart_on:
            self._render(True)

    def _render(self, on):
        self.on = on
        self.gateway_gen += 1
        self.gateway_pod = f"platform-agent-gateway-5d8f-{self.gateway_gen:05d}"
        for key in self.a2a:
            if key not in self.stuck:
                self.a2a[key] += 1

    def _a2a(self, kind):
        return "".join(f"{k.split('/', 1)[1]} {g}\n" for k, g in self.a2a.items() if k.startswith(kind + "/"))

    # The seams Install takes.
    def kubectl(self, *args):
        if args[:2] == ("get", "crd"):
            return _done(args, json.dumps(_crd(self.crd_field)))
        if args[:2] == ("get", "platformagent"):
            triage = {"watcherSubmit": True} if self.on else {}
            return _done(
                args, json.dumps({"spec": {"harness": {"tuning": {"triage": triage}}}})
            )
        if args[:2] == ("get", "agentprofile"):
            if self.on:
                return _done(args, json.dumps({"metadata": {"name": ws.PROFILE_NAME}}))
            return _done(
                args,
                rc=1,
                stderr='Error from server (NotFound): agentprofiles "triage" not found',
            )
        if args[:3] == ("get", "configmap", "-o"):
            users = [{"user": "operator"}] + (
                [{"user": ws.IDENTITY_USER}] if self.on else []
            )
            return _done(args, json.dumps({"items": [
                {"metadata": {"name": NAME + ws.AUTHMAP_SUFFIX + "-0"}, "data": {"map.json": json.dumps({"identities": users})}},
                {"metadata": {"name": "unrelated"}, "data": {"x": json.dumps(ws.IDENTITY_USER)}},
            ]}))  # fmt: skip
        if args[:3] == ("get", "deployment", NAME + ws.GATEWAY_SUFFIX):
            env = [{"name": "A"}] + ([{"name": ws.SUBMIT_ENV}] if self.on else [])
            mounts = [{"name": "data"}] + (
                [{"name": ws.BUS_TOKEN_VOLUME}] if self.on else []
            )
            container = {
                "name": ws.GATEWAY_CONTAINER,
                "env": env,
                "volumeMounts": mounts,
            }
            return _done(
                args,
                json.dumps(
                    {
                        "spec": {
                            "template": {
                                "spec": {
                                    "containers": [
                                        {"name": "platform-agent"},
                                        container,
                                    ]
                                }
                            }
                        }
                    }
                ),
            )
        if args[:3] == ("get", "deployment", "-o"):
            return _done(
                args,
                f"{NAME}-gateway {self.gateway_gen}\ncontroller-manager {self.other_gen}\n" + self._a2a("deployment"),
            )
        if args[:3] == ("get", "statefulset", "-o"):
            return _done(args, "nats 3\n" + self._a2a("statefulset"))
        if args[:3] == ("get", "pod", "-o"):
            return _done(args, "\n".join([
                f"{self.gateway_pod} uid-{self.gateway_pod} ReplicaSet platform-agent-gateway-5d8f 0,0,",
                f"controller-manager-7c9-bbbbb uid-cm-{self.other_gen} ReplicaSet controller-manager-7c9 {self.cm_restarts},",
                f"nats-0 {self.nats_uid} StatefulSet nats 0,0,",
                "session-xyz uid-s Job session 0,",
            ]) + "\n")  # fmt: skip
        if args[:2] == ("rollout", "status"):
            self.rollouts.append(args[2])
            return _done(args, rc=1 if self.rollout_rc or args[2] in self.rollout_fail else 0)
        raise AssertionError(f"unexpected kubectl {args}")

    def helm(self, *args):
        assert args[:2] == ("history", RELEASE), args
        return _done(args, json.dumps(self.rows))

    def upgrade(self, release, chart, on, description):
        self.upgrades.append((release, on, description))
        if self.upgrade_rc != 0:
            self.rows.append(
                {
                    "revision": len(self.rows) + 1,
                    "status": "failed",
                    "description": 'Upgrade "kube-agents" failed: boom',
                }
            )
            return self.upgrade_rc
        self.rows[-1]["status"] = "superseded"
        self.rows.append(
            {
                "revision": len(self.rows) + 1,
                "status": "deployed",
                "description": description,
            }
        )
        if self.render:
            self._render(on)
        if self.collateral:
            self.other_gen += 1
        if self.collateral_kind == "restart":
            self.cm_restarts += 1
        elif self.collateral_kind == "statefulset":
            self.nats_uid += "x"
        elif self.collateral_kind == "profile-pool":
            self.tse_pool_gen += 1
        return 0

    def profiles_kubectl(self, *args):
        """The profiles namespace: the tse pool always, the triage pool while on."""
        pools = [("agentprofile-tse-default", self.tse_pool_gen)]
        if self.on:
            pools.append(("agentprofile-triage-default", 1))
        if args[:3] == ("get", "deployment", "-o"):
            return _done(args, "".join(f"{n} {g}\n" for n, g in pools))
        if args[:3] == ("get", "statefulset", "-o"):
            return _done(args, "")
        if args[:3] == ("get", "pod", "-o"):
            return _done(args, "".join(f"{n}-6b-p uid-{n}-{g} ReplicaSet {n}-6b 0,\n" for n, g in pools))
        raise AssertionError(f"unexpected profiles kubectl {args}")

    def install(self):
        return ws.Install(self.kubectl, self.helm, self.upgrade, NAME, RELEASE, self.profiles_kubectl)


@pytest.fixture
def chart(tmp_path: Path) -> Path:
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "cr.yaml").write_text(
        "watcherSubmit: {{ .Values.platformAgent.harness.tuning.triage.watcherSubmit }}\n"
    )
    return tmp_path


def _run(step, fake, chart, logs=None):
    slept = []
    return step(
        fake.install(),
        chart,
        DIGEST,
        sleep=slept.append,
        clock=lambda: len(slept) * ws.POLL_SECONDS,
        log=(logs.append if logs is not None else (lambda _m: None)),
    )


# ─── the key ─────────────────────────────────────────────────────────────────


def _task(tmp_path: Path, case: str, body: str) -> Path:
    path = tmp_path / case / "task.yaml"
    path.parent.mkdir()
    path.write_text("id: x\n" + body, encoding="utf-8")
    return path


def test_a_bare_true_declares_the_switch(tmp_path):
    assert ws.declares(_task(tmp_path, "on", "watcher_submit: true\n")) is True
    assert ws.declares(_task(tmp_path, "plain", "owner: x\n")) is False


@pytest.mark.parametrize(
    "value", ["false", "'true'", "1", "{on: true}", "[true]", "null"]
)
def test_anything_but_a_bare_true_is_refused(tmp_path, value, capsys):
    task = _task(tmp_path, "bad", f"watcher_submit: {value}\n")
    assert ws.main(["cases", str(task)]) == 1
    assert "'watcher_submit:' must be a bare true" in capsys.readouterr().err


def test_cases_names_only_the_declaring_tasks(tmp_path, capsys):
    on = _task(tmp_path, "on-case", "watcher_submit: true\n")
    plain = _task(tmp_path, "plain", "owner: x\n")
    assert ws.main(["cases", str(plain), str(on)]) == 0
    assert capsys.readouterr().out == "on-case\n"


# ─── apply ───────────────────────────────────────────────────────────────────


def test_apply_turns_it_on_through_one_upgrade_and_waits_for_the_gateway(chart):
    fake = FakeInstall()
    assert _run(ws.apply, fake, chart) == 0
    assert fake.upgrades == [(RELEASE, True, STAMP)]
    assert fake.on


def test_an_install_whose_crd_lacks_the_field_is_left_alone(chart):
    fake = FakeInstall(crd_field=False)
    assert _run(ws.apply, fake, chart) == ws.EXIT_UNSUPPORTED
    assert fake.upgrades == []


def test_a_chart_that_does_not_read_the_value_is_left_alone(tmp_path):
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "cr.yaml").write_text("tuning: {}\n")
    fake = FakeInstall()
    assert _run(ws.apply, fake, tmp_path) == ws.EXIT_UNSUPPORTED
    assert fake.upgrades == []


@pytest.mark.parametrize(
    "status", ["pending-upgrade", "pending-install", "pending-rollback", "failed"]
)
def test_apply_does_not_upgrade_over_a_release_that_is_not_deployed(chart, status):
    fake = FakeInstall()
    fake.rows[-1]["status"] = status
    with pytest.raises(ws.WatcherSubmitError, match=status):
        _run(ws.apply, fake, chart)
    assert fake.upgrades == []


@pytest.mark.parametrize(
    "description", ["Install complete", ws.DESCRIPTION_PREFIX + "b" * 64, ws.DESCRIPTION_PREFIX + "unavailable", ""]
)
def test_apply_does_not_upgrade_a_release_another_chart_made(chart, description):
    fake = FakeInstall()
    fake.rows[-1]["description"] = description
    with pytest.raises(ws.WatcherSubmitError, match="not installed from this chart"):
        _run(ws.apply, fake, chart)
    assert fake.upgrades == []


def test_a_failed_upgrade_reports_only_its_exit_code_and_the_release_status(chart):
    fake = FakeInstall()
    fake.upgrade_rc = 1
    with pytest.raises(ws.WatcherSubmitError) as exc:
        _run(ws.apply, fake, chart)
    assert str(exc.value).endswith("exited 1; release status failed")


def test_a_gateway_the_operator_never_renders_fails_the_apply(chart):
    fake = FakeInstall()
    fake.render = False
    with pytest.raises(
        ws.WatcherSubmitError, match="was not rendered with the switch on"
    ):
        _run(ws.apply, fake, chart)


def test_a_rollout_that_does_not_finish_fails_the_apply(chart):
    fake = FakeInstall()
    fake.rollout_rc = 1
    with pytest.raises(ws.WatcherSubmitError, match="did not finish its rollout"):
        _run(ws.apply, fake, chart)


def test_a_switch_that_rolls_anything_but_the_gateway_fails(chart):
    fake = FakeInstall()
    fake.collateral = True
    with pytest.raises(ws.WatcherSubmitError, match="deployment/controller-manager"):
        _run(ws.apply, fake, chart)


# ─── restore ─────────────────────────────────────────────────────────────────


def test_restore_on_an_install_with_the_switch_off_only_reads(chart):
    fake = FakeInstall()
    fake.rows[-1]["status"] = "pending-upgrade"  # never consulted when nothing is on
    assert _run(ws.restore, fake, chart) == 0
    assert fake.upgrades == []


def test_restore_on_an_install_without_the_field_only_reads(chart):
    # Current main: no field, no profile, no identity, no env.
    fake = FakeInstall(crd_field=False)
    assert _run(ws.restore, fake, chart) == 0
    assert fake.upgrades == []


def test_restore_turns_it_off_and_every_read_back_clears(chart):
    fake = FakeInstall()
    _run(ws.apply, fake, chart)
    logs = []
    assert _run(ws.restore, fake, chart, logs) == 0
    assert fake.upgrades[-1] == (RELEASE, False, STAMP)
    assert not any(fake.install().read_backs().values())
    assert "every read-back clear" in logs[-1]


def test_a_crash_between_apply_and_restore_is_put_right_by_the_next_lease(chart):
    # The run that turned the switch on dies: no restore, no EXIT trap. The next
    # lease's restore starts from the install alone, in a new process.
    fake = FakeInstall()
    assert _run(ws.apply, fake, chart) == 0
    fresh = FakeInstall()
    fresh.__dict__.update(fake.__dict__)
    fresh.upgrades = []
    assert _run(ws.restore, fresh, chart) == 0
    assert fresh.upgrades == [(RELEASE, False, STAMP)]
    assert not any(fresh.install().read_backs().values())


def test_a_crash_mid_upgrade_leaves_pending_and_the_lease_stops(chart):
    fake = FakeInstall(chart_on=True)
    fake.rows.append({"revision": 2, "status": "pending-upgrade", "description": STAMP})
    with pytest.raises(ws.WatcherSubmitError, match="pending-upgrade"):
        _run(ws.restore, fake, chart)
    assert fake.upgrades == []


def test_restore_upgrades_over_a_failed_revision_vouched_for_by_the_one_before(chart):
    fake = FakeInstall(chart_on=True)
    fake.rows.append(
        {
            "revision": 2,
            "status": "failed",
            "description": 'Upgrade "kube-agents" failed: boom',
        }
    )
    assert _run(ws.restore, fake, chart) == 0
    assert fake.upgrades == [(RELEASE, False, STAMP)]


@pytest.mark.parametrize("left_on", ws.READ_BACKS)
def test_any_one_read_back_still_on_fails_the_restore(chart, left_on, monkeypatch):
    fake = FakeInstall()
    _run(ws.apply, fake, chart)
    real = ws.Install.read_backs
    calls = []

    def stuck(self, crd_has_field=True):
        result = real(self, crd_has_field)
        calls.append(result)
        if len(calls) > 1:  # the read-back after the upgrade
            result[left_on] = True
        return result

    monkeypatch.setattr(ws.Install, "read_backs", stuck)
    with pytest.raises(
        ws.WatcherSubmitError, match=f"still shows on after the restore: {left_on}"
    ):
        _run(ws.restore, fake, chart)


@pytest.mark.parametrize("on", ws.READ_BACKS)
def test_any_one_read_back_on_triggers_the_restore(chart, on, monkeypatch):
    fake = FakeInstall()
    monkeypatch.setattr(
        ws.Install,
        "read_backs",
        lambda self, crd_has_field=True: {
            k: (k == on and not fake.upgrades) for k in ws.READ_BACKS
        },
    )
    assert _run(ws.restore, fake, chart) == 0
    assert [u[1] for u in fake.upgrades] == [False]


def test_restore_reads_no_cr_field_from_a_crd_without_it(chart):
    fake = FakeInstall(crd_field=False)
    fake.on = True  # a stale field the API would prune; the other three decide
    reads = fake.install().read_backs(crd_has_field=False)
    assert reads["cr-field"] is False


def test_the_identity_is_read_only_from_the_authmap_shards():
    other = {
        "items": [
            {
                "metadata": {"name": "unrelated"},
                "data": {"x": json.dumps(ws.IDENTITY_USER)},
            }
        ]
    }
    assert not ws.identity_in_map(other, NAME)
    for name in (NAME + ws.AUTHMAP_SUFFIX, NAME + ws.AUTHMAP_SUFFIX + "-3"):
        cm = {
            "items": [
                {
                    "metadata": {"name": name},
                    "data": {"m": json.dumps({"user": ws.IDENTITY_USER})},
                }
            ]
        }
        assert ws.identity_in_map(cm, NAME), name
    cm = {
        "items": [
            {
                "metadata": {"name": NAME + ws.AUTHMAP_SUFFIX + "-x"},
                "data": {"m": json.dumps({"user": ws.IDENTITY_USER})},
            }
        ]
    }
    assert not ws.identity_in_map(cm, NAME)


def test_the_kubectl_runner_bounds_requests_but_not_the_rollout_watch(monkeypatch):
    seen = []
    monkeypatch.setattr(
        ws.subprocess, "run", lambda cmd, **_kw: seen.append(cmd) or _done(cmd)
    )
    run = ws.runner(["kubectl"], 5, request_timeout=True)
    run("get", "pod")
    run("rollout", "status", "deployment/x")
    assert seen[0] == [
        "kubectl",
        f"--request-timeout={ws.REQUEST_TIMEOUT}",
        "get",
        "pod",
    ]
    assert seen[1] == ["kubectl", "rollout", "status", "deployment/x"]


def test_the_upgrade_discards_helm_output_and_never_rolls_back(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return _done(cmd)

    monkeypatch.setattr(ws.subprocess, "run", fake_run)
    assert (
        ws.helm_upgrade_runner("ctx", "ns")(
            RELEASE, Path("charts/kube-agents"), True, STAMP
        )
        == 0
    )
    assert (
        seen["kw"]["stdout"] is subprocess.DEVNULL
        and seen["kw"]["stderr"] is subprocess.DEVNULL
    )
    cmd = seen["cmd"]
    assert cmd[:3] == ["helm", "upgrade", RELEASE]
    assert cmd.count("--set") == 1 and cmd[cmd.index("--set") + 1] == f"{ws.VALUE}=true"
    assert "--reuse-values" in cmd and "--wait" in cmd and "--atomic" not in cmd


@pytest.mark.parametrize(
    "container, on",
    [
        ({"name": ws.GATEWAY_CONTAINER, "env": [{"name": ws.SUBMIT_ENV}]}, True),
        ({"name": ws.GATEWAY_CONTAINER, "volumeMounts": [{"name": ws.BUS_TOKEN_VOLUME}]}, True),
        ({"name": ws.GATEWAY_CONTAINER, "env": [{"name": "OTHER"}], "volumeMounts": [{"name": "data"}]}, False),
        ({"name": "platform-agent", "env": [{"name": ws.SUBMIT_ENV}]}, False),
    ],
)
def test_the_gateway_shows_on_by_the_env_or_the_mount_on_agent_api_auth_alone(container, on):
    deployment = {"spec": {"template": {"spec": {"containers": [container]}}}}
    assert ws.gateway_on(deployment) is on


def test_a_restore_that_rolls_anything_but_the_gateway_fails(chart):
    fake = FakeInstall()
    _run(ws.apply, fake, chart)
    fake.collateral = True
    with pytest.raises(ws.WatcherSubmitError, match="restore changed workloads.*deployment/controller-manager"):
        _run(ws.restore, fake, chart)


@pytest.mark.parametrize(
    "kind, changed",
    [
        ("restart", "deployment/controller-manager"),
        ("statefulset", "statefulset/nats"),
        ("profile-pool", "profiles:deployment/agentprofile-tse-default"),
    ],
)
@pytest.mark.parametrize("step", ["apply", "restore"])
def test_collateral_that_keeps_the_generation_still_fails(chart, kind, changed, step):
    fake = FakeInstall()
    if step == "restore":
        _run(ws.apply, fake, chart)
    fake.collateral_kind = kind
    with pytest.raises(ws.WatcherSubmitError, match=f"workloads it must not touch: {changed}$"):
        _run(getattr(ws, step), fake, chart)


def test_the_triage_profile_pools_may_come_and_go(chart):
    fake = FakeInstall()
    assert _run(ws.apply, fake, chart) == 0
    assert "profiles:deployment/agentprofile-triage-default" in fake.install().workloads()
    assert _run(ws.restore, fake, chart) == 0
    assert "profiles:deployment/agentprofile-triage-default" not in fake.install().workloads()


def test_an_unavailable_digest_upgrades_nothing(chart):
    fake = FakeInstall(chart_on=True)
    slept = []
    with pytest.raises(ws.WatcherSubmitError, match="digest is unavailable"):
        ws.restore(fake.install(), chart, "", sleep=slept.append, clock=lambda: 0, log=lambda _m: None)
    assert fake.upgrades == []


def test_an_apply_from_a_checkout_with_no_digest_upgrades_nothing(chart):
    fake = FakeInstall()
    with pytest.raises(ws.WatcherSubmitError, match="digest is unavailable"):
        ws.apply(fake.install(), chart, "", sleep=lambda _s: None, clock=lambda: 0, log=lambda _m: None)
    assert fake.upgrades == []


def test_an_unavailable_digest_still_lets_a_clear_restore_read_and_pass(chart):
    fake = FakeInstall()
    assert ws.restore(fake.install(), chart, "", sleep=lambda _s: None, clock=lambda: 0, log=lambda _m: None) == 0


@pytest.mark.parametrize("description", ["Upgrade complete", ws.DESCRIPTION_PREFIX + "unavailable"])
def test_a_restore_over_an_unstamped_release_stops_as_infrastructure(chart, description):
    # A release installed before the stamp, or by a checkout with no digest.
    fake = FakeInstall(chart_on=True)
    fake.rows[-1]["description"] = description
    with pytest.raises(ws.WatcherSubmitError, match="not installed from this chart"):
        _run(ws.restore, fake, chart)
    assert fake.upgrades == []


@pytest.mark.parametrize(
    "workload",
    ["deployment/platform-agent-gateway", "deployment/platform-agent-a2a-gateway",
     "deployment/platform-agent-a2a-callout", "statefulset/platform-agent-a2a-nats",
     "profiles:deployment/agentprofile-triage-unattended"],
)  # fmt: skip
def test_what_the_switch_rolls_may_change(workload):
    install = FakeInstall().install()
    before = {workload: {"generation": "1", "pods": {}}, "deployment/controller-manager": {"generation": "1", "pods": {}}}
    after = {workload: {"generation": "2", "pods": {}}, "deployment/controller-manager": {"generation": "1", "pods": {}}}
    assert install.blast_radius(before, after) == []
    assert install.rolled(before, after) == [workload]


@pytest.mark.parametrize(
    "workload",
    ["statefulset/platform-agent-a2a-callout", "deployment/platform-agent-a2a-nats",
     "deployment/platform-agent-a2a-dispatcher", "profiles:deployment/agentprofile-tse-unattended",
     "deployment/other-gateway"],
)  # fmt: skip
def test_nothing_else_may(workload):
    install = FakeInstall().install()
    before = {workload: {"generation": "1", "pods": {}}}
    after = {workload: {"generation": "2", "pods": {}}}
    assert install.blast_radius(before, after) == [workload]


def test_the_apply_logs_what_it_rolled(chart):
    logs = []
    _run(ws.apply, FakeInstall(), chart, logs)
    assert (
        "Watcher submit: workloads rolled by the switch: deployment/platform-agent-a2a-callout, "
        "deployment/platform-agent-a2a-gateway, deployment/platform-agent-gateway, "
        "profiles:deployment/agentprofile-triage-default, statefulset/platform-agent-a2a-nats"
    ) in logs


ROLLING = sorted(
    [f"deployment/{NAME}-gateway", f"deployment/{NAME}-a2a-gateway", f"deployment/{NAME}-a2a-callout", f"statefulset/{NAME}-a2a-nats"]
)


@pytest.mark.parametrize("step", ["apply", "restore"])
def test_every_rolling_workload_finishes_its_rollout_before_the_step_returns(chart, step):
    fake = FakeInstall()
    if step == "restore":
        _run(ws.apply, fake, chart)
        fake.rollouts = []
    assert _run(getattr(ws, step), fake, chart) == 0
    assert sorted(fake.rollouts) == ROLLING


@pytest.mark.parametrize("step", ["apply", "restore"])
@pytest.mark.parametrize("workload", ROLLING[:3] + [f"statefulset/{NAME}-a2a-nats"])
def test_a_rollout_that_times_out_fails_the_step(chart, step, workload):
    fake = FakeInstall()
    if step == "restore":
        _run(ws.apply, fake, chart)
    fake.rollout_fail = {workload}
    with pytest.raises(ws.WatcherSubmitError, match=f"{workload} did not finish its rollout"):
        _run(getattr(ws, step), fake, chart)


@pytest.mark.parametrize("workload", [f"statefulset/{NAME}-a2a-nats", f"deployment/{NAME}-a2a-gateway"])
def test_a_workload_that_never_takes_its_new_template_fails_rather_than_passing_on_the_old_one(chart, workload):
    fake = FakeInstall()
    fake.stuck = {workload}
    with pytest.raises(ws.WatcherSubmitError, match=f"{workload} did not take a new template"):
        _run(ws.apply, fake, chart)
    assert workload not in fake.rollouts


def test_an_install_without_the_a2a_fabric_waits_on_the_gateway_alone(chart):
    fake = FakeInstall()
    fake.a2a = {}
    assert _run(ws.apply, fake, chart) == 0
    assert fake.rollouts == [f"deployment/{NAME}-gateway"]


def test_the_lease_restore_after_a_crash_waits_on_the_bus_too(chart):
    fake = FakeInstall()
    _run(ws.apply, fake, chart)
    fake.rollouts = []
    fake.rollout_fail = {f"statefulset/{NAME}-a2a-nats"}
    with pytest.raises(ws.WatcherSubmitError, match="a2a-nats did not finish its rollout"):
        _run(ws.restore, fake, chart)


@pytest.mark.parametrize("step", ["apply", "restore"])
def test_settle_retries_a_transient_workloads_read_while_waiting_for_new_templates(chart, step):
    fake = FakeInstall()
    if step == "restore":
        _run(ws.apply, fake, chart)
        fake.rollouts = []
    # Fail the first `get deployment -o` read after the upgrade (inside _settle),
    # then answer normally so the retry observes every rolling workload moved.
    upgrades_before = len(fake.upgrades)
    failed_once = False
    real_kubectl = fake.kubectl

    def flaky_kubectl(*args):
        nonlocal failed_once
        if (
            not failed_once
            and len(fake.upgrades) > upgrades_before
            and args[:3] == ("get", "deployment", "-o")
        ):
            failed_once = True
            return _done(args, rc=1, stderr="Client.Timeout exceeded while awaiting headers")
        return real_kubectl(*args)

    fake.kubectl = flaky_kubectl
    slept = []
    assert (
        getattr(ws, step)(
            fake.install(),
            chart,
            DIGEST,
            sleep=slept.append,
            clock=lambda: len(slept) * ws.POLL_SECONDS,
            log=lambda _m: None,
        )
        == 0
    )
    assert failed_once
    assert slept == [ws.POLL_SECONDS]
    assert sorted(fake.rollouts) == ROLLING


def test_settle_fails_at_deadline_when_workloads_reads_never_recover(chart):
    fake = FakeInstall()
    real_kubectl = fake.kubectl

    def broken_kubectl(*args):
        if fake.upgrades and args[:3] == ("get", "deployment", "-o"):
            return _done(args, rc=1, stderr="the server was unable to return a response")
        return real_kubectl(*args)

    fake.kubectl = broken_kubectl
    slept = []
    with pytest.raises(
        ws.WatcherSubmitError,
        match="could not read workloads.*the server was unable to return a response",
    ):
        ws.apply(
            fake.install(),
            chart,
            DIGEST,
            sleep=slept.append,
            clock=lambda: len(slept) * ws.POLL_SECONDS,
            log=lambda _m: None,
        )
    assert len(slept) * ws.POLL_SECONDS >= ws.SETTLE_SECONDS
    assert fake.rollouts == []


def test_settle_reports_unmoved_workloads_after_a_transient_read_recovers(chart):
    fake = FakeInstall()
    stuck = f"statefulset/{NAME}-a2a-nats"
    fake.stuck = {stuck}
    failed_once = False
    real_kubectl = fake.kubectl

    def flaky_kubectl(*args):
        nonlocal failed_once
        if not failed_once and fake.upgrades and args[:3] == ("get", "deployment", "-o"):
            failed_once = True
            return _done(args, rc=1, stderr="Client.Timeout exceeded while awaiting headers")
        return real_kubectl(*args)

    fake.kubectl = flaky_kubectl
    with pytest.raises(ws.WatcherSubmitError, match=f"{stuck} did not take a new template"):
        _run(ws.apply, fake, chart)
    assert failed_once
    assert stuck not in fake.rollouts
