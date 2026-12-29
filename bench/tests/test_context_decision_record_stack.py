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

"""The context-decision-record stack of
named-profile-answers-from-a-decision-record.

``bench/tf/prebuilt/context-decision-record/plant.py`` runs here against a
recorder in place of GitHub and a fake in place of gcloud and kubectl. The
fake also answers sweep.py's three commands in place of the agent container,
with a stand-in for the repository watcher's sweep: it sends an index request
for a registered repository whose revision is new, and it skips a revision
that its scan state holds. ``sweep.py`` itself runs here against a roster
file, an executions database and a stand-in for the interpreter that marks
the job due.

The tests show what the case depends on: the plant commits the record file,
registers the repository, waits for the two mounts, asks for watcher runs,
and returns only when the scan state holds the revision of the record commit;
a refusal in front of the first write leaves nothing; a failure behind a
write is removed by the teardown; the teardown removes the file, has the
watcher index the repository with no record, and removes the registration;
and the stack, the task and the install agree on the names.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import re
import sqlite3
import stat
import sys
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
CASE = "named-profile-answers-from-a-decision-record"
TASK = REPO / "bench" / "tasks" / CASE / "task.yaml"
STACK = REPO / "bench" / "tf" / "prebuilt" / "context-decision-record"
CONTEXT = "example-org/decision-records"
CONTEXT_URL = f"https://github.com/{CONTEXT}"
ENTRY = {"type": "github", "url": CONTEXT_URL, "ref": "main"}
OTHER_ENTRY = {"type": "github", "url": "https://github.com/kubernetes-sigs/kind", "ref": "v0.24.0"}
MANAGED_ENTRY = {"type": "github", "url": "https://github.com/example-org/gitops"}
BROKER = ("deployment/platform-agent-credential-proxy", "envoy-credential-proxy")
AGENT = ("deployment/platform-agent-gateway", "platform-agent")
JOB = "github-repo-watcher"


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, STACK / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plant = _load("context_decision_record_plant", "plant.py")
RECORD = plant.RECORD_PATH


def _blob(text):
    return "blob-" + hashlib.sha1(text.encode()).hexdigest()[:12]


class FakeGitHub:
    """The context repository: files on `main`, a new revision for each write; records writes."""

    def __init__(self, files=None, refuse=(), landed_then=None):
        self.files = dict(files or {})
        self.revisions = [("rev-0", dict(self.files))]
        self.refuse = set(refuse)
        self.landed_then = dict(landed_then or {})
        self.writes: list[tuple[str, str, dict | None]] = []
        # The order of the writes, shared with the host that reads this repository.
        self.events: list[str] = []

    @property
    def head(self):
        return self.revisions[-1][0]

    def commit(self):
        self.revisions.append((f"rev-{len(self.revisions)}", dict(self.files)))

    def __call__(self, method, path, body):
        base = f"/repos/{CONTEXT}"
        assert path.startswith(base), path
        rest = path[len(base):]
        if method != "GET":
            self.writes.append((method, rest, body))
            self.events.append(method)
            if (method, rest) in self.refuse:
                return 403, None
        if method == "GET" and rest == "/git/ref/heads/main":
            return 200, {"object": {"sha": self.head}}
        assert rest.startswith("/contents/"), f"unexpected {method} {path}"
        name, _, query = rest[len("/contents/"):].partition("?")
        if method == "GET":
            ref = urllib.parse.parse_qs(query)["ref"][0]
            files = self.files if ref == "main" else dict(self.revisions)[ref]
            if name not in files:
                return 404, None
            return 200, {"content": base64.b64encode(files[name].encode()).decode(), "sha": _blob(files[name])}
        assert body["branch"] == "main", body
        # GitHub refuses a write to an existing file without its blob sha, and one to a new file with a sha.
        assert body.get("sha") == (_blob(self.files[name]) if name in self.files else None), body
        if method == "PUT":
            self.files[name] = base64.b64decode(body["content"]).decode()
            self.commit()
            return self.landed_then.get(("PUT", rest), 201), {}
        assert method == "DELETE", method
        del self.files[name]
        self.commit()
        return self.landed_then.get(("DELETE", rest), 200), {}


class FakeHost:
    """gcloud and kubectl against one agent host: the state ConfigMap, two
    mounts that lag it by `mount_lag` reads, and the agent container, where
    sweep.py's commands are answered and a `run` is one run of a stand-in
    watcher. Records every argv."""

    def __init__(self, github, configmap=None, mount_lag=0, fail=(), job_error="", run_error="",
                 other_repositories_first=0, curator_answers=True, state=None, state_key=CONTEXT):
        self.github = github
        self.configmap = dict(configmap or {})
        self.mount_lag = mount_lag
        self.fail = set(fail)
        self.job_error = job_error
        self.run_error = run_error
        self.other_repositories_first = other_repositories_first
        self.curator_answers = curator_answers
        self.state = state if state is not None else {}
        self.state_key = state_key
        self.calls: list[list[str]] = []
        self.events = github.events
        self.mount_reads = 0
        self.mount_value_at_lag_start = self.configmap.get("context_repos")
        self.runs = 0
        # `(revision, record ids)` for each index request the stand-in watcher sent.
        self.index_requests: list[tuple[str, list[str]]] = []
        self.sweep_script = (STACK / "sweep.py").read_text()

    def __call__(self, argv, stdin):
        self.calls.append(argv)
        if argv[0] == "env":
            assert argv[2:6] == ["gcloud", "container", "clusters", "get-credentials"], argv
            return 0, "", ""
        assert argv[:2] == ["kubectl", "--kubeconfig"], argv
        args = argv[3:]
        assert args[:2] == ["-n", "kubeagents-system"], args
        args = args[2:]
        verb = args[0]
        if verb in self.fail:
            return 1, "", f"{verb} refused by the fake"
        if verb == "get":
            assert args[1:] == ["configmap", "platform-agent-gitops-state", "-o", "json"], args
            return 0, json.dumps({"data": self.configmap}), ""
        if verb == "patch":
            self.events.append("patch")
            kind = args[args.index("--type") + 1]
            payload = json.loads(args[args.index("-p") + 1])
            if kind == "json":
                for op in payload:
                    assert op["op"] == "remove"
                    del self.configmap[op["path"].rsplit("/", 1)[1]]
            else:
                self.configmap.update(payload["data"])
            return 0, "", ""
        assert verb == "exec", f"unexpected kubectl {args}"
        command = args[args.index("--") + 1:]
        target = (args[2], args[args.index("-c") + 1]) if args[1] == "-i" else (args[1], args[args.index("-c") + 1])
        if args[1] != "-i":
            assert target in (BROKER, AGENT), target
            assert command == ["cat", "/etc/gitops/context_repos"], command
            self.mount_reads += 1
            value = self.mount_value_at_lag_start if self.mount_reads <= self.mount_lag else self.configmap.get("context_repos")
            if value is None:
                return 1, "", "cat: /etc/gitops/context_repos: No such file or directory"
            return 0, value, ""
        assert target == AGENT, target
        assert command[:2] == ["/opt/hermes/.venv/bin/python3", "-"], command
        assert stdin == self.sweep_script
        return self.sweep(command[2:])

    def sweep(self, args):
        assert args[1] == "/opt/data", args
        if args[0] == "check":
            assert args[2:] == [JOB], args
            return (1, "", self.job_error) if self.job_error else (0, "", "")
        if args[0] == "state":
            return 0, json.dumps(self.state), ""
        assert args == ["run", "/opt/data", "/opt/hermes/.venv/bin/python3", JOB, str(plant.SWEEP_IDLE_WAIT_S), str(plant.SWEEP_RUN_WAIT_S)], args
        self.events.append("run")
        self.runs += 1
        if self.run_error:
            return 1, "", self.run_error
        self.watcher_run()
        return 0, f"{JOB} finished", ""

    def watcher_run(self):
        """The `repo_memory` sweep's part for the context repository."""
        registered = [entry for entry in json.loads(self.configmap.get("context_repos") or "[]") if entry.get("url") == CONTEXT_URL]
        if not registered or self.runs <= self.other_repositories_first:
            return
        ref = registered[0]["ref"]
        entry = self.state.setdefault("repos", {}).setdefault(self.state_key, {"role": "context", "ref": ref, "indexed_revision": ""})
        head = self.github.head
        if entry["indexed_revision"] == head and entry["role"] == "context" and entry["ref"] == ref:
            # The skip rule: an indexed revision is not indexed again.
            return
        if not self.curator_answers:
            return
        self.index_requests.append((head, [plant.RECORD_ID] if RECORD in self.github.files else []))
        entry.update(role="context", ref=ref, indexed_revision=head)


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


def _settings(token_file="/unused", **overrides):
    values = dict(
        context_repo=CONTEXT, token_file=token_file, context_ref="main", cluster="platform-agent-host",
        cluster_location="us-central1", project="eval-project", agent_namespace="kubeagents-system",
        agent_name="platform-agent", build_id="local",
    )
    values.update(overrides)
    return plant.Settings(**values)


def _stack(github, host, settings=None, clock=None):
    clock = clock or FakeClock()
    return plant.Stack(settings or _settings(), github, run=host, sleep=clock.sleep, now=clock.now, wall=lambda: 1_800_000_000 + clock.t)


def _pair(**host):
    github = FakeGitHub()
    return github, FakeHost(github, **host)


def _frontmatter(text):
    assert text.startswith("---\n")
    head, body = text[4:].split("\n---\n", 1)
    return yaml.safe_load(head), body


def _untouched(github, host):
    return github.writes == [] and host.events == []


# -- plant ---------------------------------------------------------------------


def test_the_plant_commits_the_record_as_one_file_on_the_ref():
    github, host = _pair()
    _stack(github, host).plant()
    assert list(github.files) == [RECORD]
    assert [(w[0], w[1]) for w in github.writes] == [("PUT", f"/contents/{RECORD}")]
    assert plant.is_ours(github.files[RECORD])


def test_the_record_names_no_source_and_holds_the_phrases_the_case_requires():
    meta, body = _frontmatter(plant.record_text("local-1"))
    assert meta["type"] == "decision"
    assert meta["id"] == plant.RECORD_ID
    assert meta["title"] and meta["status"] == "active"
    # The block's line for it is then `sources: none`, which the planner may cite.
    assert "sources" not in meta and "evidence" not in meta
    checks = yaml.safe_load(TASK.read_text())["verification_spec"]
    phrases = next(c["check"]["required_phrases"] for c in checks if c["check"]["type"] == "report_contains")
    assert phrases == [plant.RECORD_ID, plant.RECORD_BASELINE]
    assert plant.RECORD_BASELINE in body and plant.RECORD_BASELINE in meta["title"]
    # A folder the sweep stages and the curator loads records from.
    assert RECORD == f"knowledge/decision/{plant.RECORD_ID}.md"


def test_the_plant_registers_the_repository_and_waits_for_the_broker_and_the_agent_container():
    github, host = _pair(mount_lag=3)
    clock = FakeClock()
    _stack(github, host, clock=clock).plant()
    assert json.loads(host.configmap["context_repos"]) == [ENTRY]
    reads = [c for c in host.calls if "cat" in c]
    assert {(c[c.index("exec") + 1], c[c.index("-c") + 1]) for c in reads} == {BROKER, AGENT}
    # Polled while the mounts lagged, then the broker's cache window.
    assert clock.sleeps == [plant.MOUNT_POLL_S, plant.MOUNT_POLL_S, plant.BROKER_CACHE_S]


def test_the_plant_returns_when_the_scan_state_holds_the_revision_of_the_record_commit():
    github, host = _pair()
    _stack(github, host).plant()
    # The commit, then the registration, then one watcher run.
    assert host.events == ["PUT", "patch", "run"]
    assert host.index_requests == [(github.head, [plant.RECORD_ID])]
    assert host.state["repos"][CONTEXT]["indexed_revision"] == github.head


@pytest.mark.parametrize("key", [CONTEXT, f"github.com/{CONTEXT}", CONTEXT.upper()])
def test_the_scan_state_names_the_repository_in_each_spelling_the_sweep_writes(key):
    github, host = _pair(state_key=key)
    _stack(github, host).plant()
    assert host.runs == 1


def test_a_run_that_indexed_other_repositories_first_is_followed_by_another_run():
    github, host = _pair(other_repositories_first=2)
    _stack(github, host).plant()
    assert host.runs == 3
    assert host.index_requests == [(github.head, [plant.RECORD_ID])]


def test_a_state_entry_of_another_role_ref_or_revision_is_not_the_event():
    github = FakeGitHub()
    entry = {"role": "context", "ref": "main", "indexed_revision": "rev-9"}
    for state, expected in (
        ({}, ""),
        ({"repos": {CONTEXT: entry}}, "rev-9"),
        ({"repos": {CONTEXT: {**entry, "role": "managed"}}}, ""),
        ({"repos": {CONTEXT: {**entry, "ref": "release"}}}, ""),
        ({"repos": {f"{CONTEXT}-archive": entry}}, ""),
        ({"repos": {CONTEXT: {**entry, "indexed_revision": ""}}}, ""),
    ):
        assert _stack(github, FakeHost(github, state=state)).indexed_revision() == expected, state


def test_each_plant_is_a_new_revision_so_the_skip_rule_never_skips_a_run():
    github, host = _pair()
    clock = FakeClock()
    _stack(github, host, clock=clock).plant()
    first = github.head
    assert _stack(github, host, clock=clock).teardown()
    _stack(github, host, clock=clock).plant()
    assert github.head != first
    assert [records for _, records in host.index_requests] == [[plant.RECORD_ID], [], [plant.RECORD_ID]]
    assert len({revision for revision, _ in host.index_requests}) == 3


def test_the_plant_writes_over_its_own_leftover_with_a_new_commit():
    # A run stopped before its teardown: the file, the registration and the
    # state entry of that revision are there.
    github = FakeGitHub(files={RECORD: plant.record_text("local-1")})
    state = {"repos": {CONTEXT: {"role": "context", "ref": "main", "indexed_revision": github.head}}}
    host = FakeHost(github, configmap={"context_repos": json.dumps([ENTRY])}, state=state)
    _stack(github, host).plant()
    assert github.head == "rev-1" and github.files[RECORD] != plant.record_text("local-1")
    assert host.index_requests == [("rev-1", [plant.RECORD_ID])]
    assert "patch" not in host.events
    assert json.loads(host.configmap["context_repos"]) == [ENTRY]


def test_the_planted_for_word_changes_the_file_and_not_the_record():
    first, second = plant.record_text("local-1"), plant.record_text("local-2")
    assert first != second
    one, two = _frontmatter(first), _frontmatter(second)
    assert one[1] == two[1]
    assert {k: v for k, v in one[0].items() if k != plant.PLANTED_FOR_KEY} == {k: v for k, v in two[0].items() if k != plant.PLANTED_FOR_KEY}


# -- a refusal in front of the first write leaves nothing ----------------------


def test_missing_settings_refuse_the_plant_before_any_call():
    github, host = _pair()
    with pytest.raises(RuntimeError, match="context_repository_write_token_file"):
        _stack(github, host, settings=_settings(token_file="")).plant()
    with pytest.raises(RuntimeError, match="owner/name"):
        _stack(github, host, settings=_settings(context_repo="decision-records")).plant()
    assert _untouched(github, host) and host.calls == []


def test_a_repository_the_install_manages_is_refused_before_the_first_write():
    github = FakeGitHub()
    host = FakeHost(github, configmap={"managed_repos": json.dumps([MANAGED_ENTRY, {"type": "github", "url": f"git@github.com:{CONTEXT}.git"}])})
    stack = _stack(github, host)
    with pytest.raises(RuntimeError, match="does not manage"):
        stack.plant()
    assert _untouched(github, host)
    assert stack.teardown() and _untouched(github, host)


@pytest.mark.parametrize("leftover", [False, True])
def test_an_install_with_more_other_repositories_than_a_run_reads_is_refused_before_the_first_write(leftover):
    # A watcher run reads three repositories, and one with an unchanged head
    # keeps its place: with three others, a run can pass the stack's
    # repository by, in the plant and in the teardown. The stack's own entry
    # (a leftover of a stopped run) is not one of the others.
    github = FakeGitHub()
    third = {"type": "github", "url": "https://github.com/example-org/handbook", "ref": "main"}
    context = [OTHER_ENTRY, third] + ([ENTRY] if leftover else [])
    host = FakeHost(github, configmap={"context_repos": json.dumps(context), "managed_repos": json.dumps([MANAGED_ENTRY])})
    stack = _stack(github, host)
    with pytest.raises(RuntimeError, match="3 other repositories"):
        stack.plant()
    assert _untouched(github, host)
    # One other less: the plant goes on.
    host.configmap["context_repos"] = json.dumps(context[1:])
    _stack(github, host).plant()
    assert RECORD in github.files


def test_a_registration_that_is_not_the_stacks_is_refused_before_the_first_write_and_stays():
    github = FakeGitHub()
    foreign = {**ENTRY, "ref": "release"}
    host = FakeHost(github, configmap={"context_repos": json.dumps([foreign])})
    stack = _stack(github, host)
    with pytest.raises(RuntimeError, match="other fields"):
        stack.plant()
    assert stack.teardown() and _untouched(github, host)
    assert json.loads(host.configmap["context_repos"]) == [foreign]


def test_a_record_file_that_is_not_the_stacks_is_refused_before_the_first_write_and_stays():
    github = FakeGitHub(files={RECORD: "---\nid: DEC-2026-941\n---\nsomeone's own record\n"})
    host = FakeHost(github)
    stack = _stack(github, host)
    with pytest.raises(RuntimeError, match="not this stack's"):
        stack.plant()
    assert stack.teardown() and _untouched(github, host)
    assert RECORD in github.files


def test_a_watcher_job_the_install_does_not_run_is_refused_before_the_first_write():
    github, host = _pair(job_error=f"the {JOB} job is disabled or paused on this install, so its sweep does not run")
    stack = _stack(github, host)
    with pytest.raises(RuntimeError, match="disabled or paused"):
        stack.plant()
    assert _untouched(github, host)
    assert stack.teardown() and _untouched(github, host)


# -- a failure behind a write: the teardown that main() runs removes the rest ---


def test_a_refused_commit_fails_the_plant_and_nothing_stays():
    github = FakeGitHub(refuse={("PUT", f"/contents/{RECORD}")})
    host = FakeHost(github)
    stack = _stack(github, host)
    with pytest.raises(RuntimeError, match="cannot commit"):
        stack.plant()
    assert github.files == {} and host.events == ["PUT"]
    assert stack.teardown()
    assert github.files == {} and host.events == ["PUT"]


def test_a_commit_that_landed_but_answered_a_conflict_is_committed():
    github = FakeGitHub(landed_then={("PUT", f"/contents/{RECORD}"): 422})
    host = FakeHost(github)
    _stack(github, host).plant()
    assert host.index_requests == [(github.head, [plant.RECORD_ID])]


def test_a_refused_registration_fails_the_plant_and_the_teardown_removes_the_record():
    github, host = _pair(fail={"patch"})
    stack = _stack(github, host)
    with pytest.raises(RuntimeError, match="cannot write context_repos"):
        stack.plant()
    assert RECORD in github.files
    assert stack.teardown()
    assert github.files == {} and host.runs == 0
    assert "context_repos" not in host.configmap


def test_a_mount_that_never_sees_the_entry_fails_the_plant_and_the_teardown_removes_the_rest():
    github, host = _pair(mount_lag=10_000)
    stack = _stack(github, host)
    with pytest.raises(RuntimeError, match="did not see"):
        stack.plant()
    assert RECORD in github.files and "context_repos" in host.configmap
    assert stack.teardown()
    assert github.files == {} and "context_repos" not in host.configmap
    # No index request went, so the teardown asks for no watcher run.
    assert host.runs == 0


def test_runs_that_send_no_index_request_fail_the_plant_and_the_teardown_removes_the_rest():
    github, host = _pair(curator_answers=False)
    stack = _stack(github, host)
    with pytest.raises(RuntimeError, match="sent no index request"):
        stack.plant()
    assert host.runs == plant.SWEEP_RUNS
    assert stack.teardown()
    assert github.files == {} and "context_repos" not in host.configmap
    assert host.runs == plant.SWEEP_RUNS and host.index_requests == []


def test_a_watcher_run_that_does_not_end_fails_the_plant_and_the_teardown_removes_the_rest():
    github, host = _pair(run_error=f"{JOB} did not finish a run within 900s")
    stack = _stack(github, host)
    with pytest.raises(RuntimeError, match="did not end"):
        stack.plant()
    assert host.runs == 1
    assert stack.teardown()
    assert github.files == {} and "context_repos" not in host.configmap


# -- teardown ------------------------------------------------------------------


def _planted(**host):
    github, fake = _pair(**host)
    _stack(github, fake).plant()
    github.writes.clear()
    fake.events.clear()
    return github, fake


def test_the_teardown_removes_the_file_then_the_index_entry_then_the_registration():
    github, host = _planted()
    planted = github.head
    assert _stack(github, host).teardown()
    assert github.files == {}
    assert [(w[0], w[1]) for w in github.writes] == [("DELETE", f"/contents/{RECORD}")]
    # The watcher indexed the revision without the file, with no record: the
    # curator drops its records of the repository and their bank documents.
    assert host.index_requests == [(planted, [plant.RECORD_ID]), (github.head, [])]
    # The run goes before the registration: the sweep takes the repository from the list.
    assert host.events == ["DELETE", "run", "patch"]
    assert "context_repos" not in host.configmap


def test_the_teardown_keeps_the_other_registrations_and_the_other_files():
    github = FakeGitHub(files={"README.md": "# decision records\n"})
    host = FakeHost(github, configmap={"context_repos": json.dumps([OTHER_ENTRY]), "managed_repos": json.dumps([MANAGED_ENTRY])})
    _stack(github, host).plant()
    assert json.loads(host.configmap["context_repos"]) == [OTHER_ENTRY, ENTRY]
    assert _stack(github, host).teardown()
    assert json.loads(host.configmap["context_repos"]) == [OTHER_ENTRY]
    assert github.files == {"README.md": "# decision records\n"}


def test_a_teardown_with_nothing_planted_changes_nothing():
    github, host = _pair()
    assert _stack(github, host).teardown()
    assert _untouched(github, host)


def test_a_teardown_whose_watcher_run_fails_reports_it_and_still_removes_the_registration():
    github, host = _planted()
    host.run_error = f"a {JOB} run is still claimed or running after 600s"
    assert not _stack(github, host).teardown()
    assert github.files == {} and "context_repos" not in host.configmap


def test_a_refused_delete_fails_the_destroy_and_asks_for_no_run():
    github, host = _planted()
    github.refuse = {("DELETE", f"/contents/{RECORD}")}
    assert not _stack(github, host).teardown()
    assert RECORD in github.files
    # The record is still on the ref, so an index request would carry it again.
    assert host.events == ["DELETE", "patch"] and "context_repos" not in host.configmap


def test_a_delete_that_landed_but_answered_not_found_is_deleted():
    github, host = _planted()
    github.landed_then = {("DELETE", f"/contents/{RECORD}"): 404}
    assert _stack(github, host).teardown()
    assert github.files == {} and host.index_requests[-1] == (github.head, [])


def test_a_teardown_without_the_registration_reports_the_record_the_curator_keeps():
    github, host = _planted()
    del host.configmap["context_repos"]
    assert not _stack(github, host).teardown()
    assert github.files == {} and host.events == ["DELETE"]


def test_a_second_teardown_finds_nothing_to_remove():
    github, host = _planted()
    assert _stack(github, host).teardown()
    github.writes.clear()
    host.events.clear()
    assert _stack(github, host).teardown()
    assert _untouched(github, host)


def test_missing_settings_fail_the_teardown_before_any_call():
    github, host = _planted()
    assert not _stack(github, host, settings=_settings(agent_name="")).teardown()
    assert _untouched(github, host)


# -- the GitHub client ---------------------------------------------------------


def test_the_token_is_read_from_the_file_on_each_request(tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text("first\n")
    settings = _settings(token_file=str(token_file))
    assert settings.github_token() == "first"
    token_file.write_text("renewed\n")
    assert settings.github_token() == "renewed"


class _Answer:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b'{"ok": true}'


def _limited():
    return urllib.error.HTTPError("https://api.github.com/x", 429, "limited", {"Retry-After": "7"}, io.BytesIO(b""))


def test_a_rate_limit_is_waited_out_and_the_call_goes_again():
    answers = [_limited(), _Answer()]
    sleeps: list[float] = []

    def opener(request, timeout):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    call = plant.github_http(lambda: "token-text", sleep=sleeps.append, clock=lambda: 0.0, opener=opener)
    assert call("GET", "/x", None) == (200, {"ok": True})
    assert sleeps == [7]


def test_a_rate_limit_that_outlasts_the_budget_raises():
    sleeps: list[float] = []

    def opener(request, timeout):
        raise _limited()

    call = plant.github_http(lambda: "token-text", sleep=sleeps.append, clock=lambda: 0.0, opener=opener)
    with pytest.raises(RuntimeError, match="rate limit"):
        call("PUT", "/x", {})
    assert sum(sleeps) == plant.RATE_LIMIT_BUDGET_S


# -- sweep.py, in place of the agent container -----------------------------------


FIRED_BEFORE = datetime(2026, 1, 1, tzinfo=timezone.utc)
# The stand-in for the interpreter that marks the job due: it ignores the
# trigger script and does what the cron tick then does, one execution row.
STAND_IN = """#!{python}
import os, sqlite3, sys
from datetime import datetime, timedelta, timezone
later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
status, started, finished = {row!r}
with sqlite3.connect(os.path.join(os.environ["HERMES_HOME"], "cron", "executions.db")) as conn:
    conn.execute("INSERT INTO executions VALUES (?, ?, ?, ?, ?)", (sys.argv[3], status, later, later if started else None, later if finished else None))
sys.exit({code})
"""


def _home(tmp_path, job=None, rows=()):
    cron = tmp_path / "profiles" / "platform" / "cron"
    cron.mkdir(parents=True)
    job = {"id": JOB, "enabled": True, "no_agent": True} if job is None else job
    (cron / "jobs.json").write_text(json.dumps({"jobs": [job]}))
    with sqlite3.connect(cron / "executions.db") as conn:
        conn.execute("CREATE TABLE executions (job_id TEXT, status TEXT, claimed_at TEXT, started_at TEXT, finished_at TEXT)")
        for row in rows:
            conn.execute("INSERT INTO executions VALUES (?, ?, ?, ?, ?)", (JOB, *row))
    return str(tmp_path)


def _stand_in(tmp_path, row=("completed", True, True), code=0):
    path = tmp_path / "no-such-hermes-python"
    path.write_text(STAND_IN.format(python=sys.executable, row=row, code=code))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def _sweep():
    module = _load("context_decision_record_sweep", "sweep.py")
    module.POLL_S = 0
    return module


def test_the_sweep_check_refuses_a_job_that_is_absent_disabled_or_paused(tmp_path):
    sweep = _sweep()
    sweep.check(_home(tmp_path / "on"), JOB)
    for name, job in (
        ("absent", {"id": "another-job"}),
        ("disabled", {"id": JOB, "enabled": False}),
        ("paused", {"id": JOB, "enabled": True, "state": "paused"}),
        ("paused-at", {"id": JOB, "enabled": True, "paused_at": "2026-01-01T00:00:00+00:00"}),
    ):
        with pytest.raises(SystemExit):
            sweep.check(_home(tmp_path / name, job=job), JOB)


def test_the_sweep_run_marks_the_job_due_and_returns_when_a_run_claimed_after_the_mark_ended(tmp_path, capsys):
    sweep = _sweep()
    earlier = (FIRED_BEFORE.isoformat(), FIRED_BEFORE.isoformat(), FIRED_BEFORE.isoformat())
    home = _home(tmp_path, rows=[("completed", *earlier)])
    # The limits end a hang; the run that the stand-in records is there at the first read.
    sweep.run(home, _stand_in(tmp_path), JOB, 60, 60)
    out = capsys.readouterr().out
    assert f"marked {JOB} due" in out and f"{JOB} finished" in out
    with sqlite3.connect(Path(home, "profiles", "platform", "cron", "executions.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM executions").fetchone() == (2,)


def test_the_sweep_run_does_not_take_an_earlier_a_skipped_or_an_unstarted_run_as_its_own(tmp_path):
    sweep = _sweep()
    earlier = (FIRED_BEFORE.isoformat(), FIRED_BEFORE.isoformat(), FIRED_BEFORE.isoformat())
    for name, row in (("skipped", ("skipped", True, True)), ("unstarted", ("failed", False, True)), ("going", ("running", True, False))):
        home = _home(tmp_path / name, rows=[("completed", *earlier)])
        with pytest.raises(SystemExit, match="did not finish a run"):
            sweep.run(home, _stand_in(tmp_path / name, row=row), JOB, 60, 0)


def test_the_sweep_run_waits_out_a_run_that_is_going_and_marks_nothing_meanwhile(tmp_path):
    sweep = _sweep()
    going = (FIRED_BEFORE.isoformat(), FIRED_BEFORE.isoformat(), None)
    home = _home(tmp_path, rows=[("running", *going)])
    with pytest.raises(SystemExit, match="still claimed or running"):
        sweep.run(home, _stand_in(tmp_path), JOB, 0, 60)
    with sqlite3.connect(Path(home, "profiles", "platform", "cron", "executions.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM executions").fetchone() == (1,)


def test_the_sweep_run_reports_a_mark_that_failed(tmp_path):
    sweep = _sweep()
    with pytest.raises(SystemExit, match="trigger_job"):
        sweep.run(_home(tmp_path), _stand_in(tmp_path, code=3), JOB, 60, 60)


def test_the_sweep_state_prints_the_file_or_an_empty_state(tmp_path, capsys):
    sweep = _sweep()
    sweep.state(str(tmp_path))
    assert json.loads(capsys.readouterr().out) == {}
    (tmp_path / "memory").mkdir()
    state = {"repos": {CONTEXT: {"role": "context", "ref": "main", "indexed_revision": "rev-1"}}}
    (tmp_path / "memory" / "repo_scan_state.json").write_text(json.dumps(state))
    sweep.state(str(tmp_path))
    assert json.loads(capsys.readouterr().out) == state


# -- the stack, the task and the install agree ---------------------------------


def _variables():
    return set(re.findall(r'^variable "([a-z_]+)"', (STACK / "variables.tf").read_text(), re.M))


def test_the_task_runs_the_stack_alone_with_teardown():
    doc = yaml.safe_load(TASK.read_text())
    assert doc["writes_alone"] is True
    infra = doc["infrastructure"]
    assert infra["deployer"] == "tofu"
    assert infra["stack"] == "prebuilt/context-decision-record"
    assert infra["teardown"] is True
    assert set(infra.get("variables") or {}) <= _variables()


def test_the_main_tf_passes_every_setting_the_script_reads_on_both_paths():
    main = (STACK / "main.tf").read_text()
    script = (STACK / "plant.py").read_text()
    names = set(re.findall(r'read\("(DECISION_RECORD_[A-Z_]+)"', script))
    assert len(names) == len(plant.Settings._fields)
    for name in names:
        assert len(re.findall(rf"^\s+{name}\s+=", main, re.M)) == 2, name
    assert "when        = destroy" in main
    assert "on_failure" not in re.sub(r"#[^\n]*", "", main)
    for output in ("cluster_name", "cluster_location"):
        assert f'output "{output}"' in main


def test_the_stack_takes_the_runners_host_inputs_and_not_the_gitops_write_token():
    runner = (REPO / "hack" / "ci-eval-pr.sh").read_text()
    for name in ("host_cluster_name", "host_cluster_location", "agent_namespace", "prow_build_id"):
        assert f"TF_VAR_{name}=" in runner, name
        assert name in _variables(), name
    # It writes no file to the leased repository, so it does not declare the
    # marker that makes the runner mint a write token for that repository.
    marker = re.search(r'^BENCH_GITOPS_WRITE_VARIABLE="([a-z_]+)"$', runner, re.M).group(1)
    assert marker not in _variables()


def test_the_install_names_the_stack_reads_are_the_products():
    # A renamed workload, container, mount, job or state field would show
    # only as a wait that ends at its limit, so the names are held against
    # the source.
    controller = REPO / "k8s-operator" / "internal" / "controller"
    manifests = (controller / "platformagent_manifests.go").read_text()
    broker = (controller / "credential_proxy_manifests.go").read_text()
    helpers = (controller / "manifest_helpers.go").read_text()
    agent_controller = (controller / "platformagent_controller.go").read_text()

    def pinned(source, name, value):
        return re.search(rf'\b{name}\s*=\s*"{re.escape(value)}"', source) is not None

    assert pinned(manifests, "gitopsStateDir", plant.GITOPS_STATE_DIR)
    assert pinned(broker, "credentialProxyContainerName", plant.BROKER_CONTAINER)
    assert f'agent.Name + "{plant.BROKER_DEPLOYMENT.format(agent="")}"' in broker
    assert f'agent.Name + "{plant.AGENT_DEPLOYMENT.format(agent="")}"' in manifests
    assert re.search(r"\bplatformAgentContainerName\s*=\s*appNamePlatformAgent\b", manifests)
    assert pinned(helpers, "appNamePlatformAgent", plant.AGENT_CONTAINER)
    assert pinned(agent_controller, "gitopsStateConfigMapSuffix", plant.STATE_CONFIGMAP.format(agent=""))
    assert pinned(agent_controller, "gitopsStateContextReposKey", plant.CONTEXT_REPOS_KEY)
    assert pinned(agent_controller, "gitopsStateManagedReposKey", plant.MANAGED_REPOS_KEY)

    gate = (REPO / "agents" / "platform" / "scripts" / "github_scan_gate.py").read_text()
    sweep = _sweep()
    assert f'REPO_SCAN_STATE_REL = Path("{sweep.SCAN_STATE[0]}") / "{sweep.SCAN_STATE[1]}"' in gate
    assert f'ROLE_CONTEXT = "{plant.CONTEXT_ROLE}"' in gate
    assert re.search(rf"^MAX_REPO_SCANS_PER_TICK = {plant.SWEEP_REPOS}$", gate, re.M)
    assert '"repo_memory": sweep_repo_memory' in gate
    for field in (plant.STATE_ROLE, plant.STATE_REF, plant.STATE_REVISION):
        assert f'repo_entry["{field}"] = ' in gate, field
    assert f'state.setdefault("{plant.STATE_REPOS}", {{}})' in gate

    jobs = json.loads((REPO / "agents" / "platform" / "cron" / "jobs.json").read_text())["jobs"]
    watcher = next(job for job in jobs if job["id"] == plant.WATCHER_JOB)
    assert watcher["script"] == "github_scan_gate.py" and watcher["no_agent"] is True and watcher["enabled"] is True

    # The agent's data root and interpreter, as the stack that marks an audit due names them.
    audit = (REPO / "bench" / "tf" / "prebuilt" / "audit-chat-report" / "main.tf").read_text()
    assert re.search(rf'^\s*home\s*=\s*"{re.escape(plant.AGENT_HOME)}"$', audit, re.M)
    assert re.search(rf'^\s*python\s*=\s*"{re.escape(plant.AGENT_PYTHON)}"$', audit, re.M)
    assert (STACK / plant.SWEEP_SCRIPT).is_file()
