"""The run's reads of the shell sandbox's scratch directory, as scratch_reads records them (#9236)."""

from __future__ import annotations

from typing import Any

import pytest

from kube_agents_bench import scratch_reads, worker_trajectory

SCRATCH = scratch_reads.SCRATCH_DIR


def _call(name: str, args: Any, *, agent: str | None = None, task: str | None = None, at: float | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": name, "args": args, "status": "completed", "result": "x"}
    if agent:
        entry.update(agent=agent, task=task)
    if at is not None:
        entry["at"] = at
    return entry


def _shell(command: str, **kw: Any) -> dict[str, Any]:
    return _call("terminal", {"command": command}, **kw)


def _flags(trajectory: list[Any]) -> list[tuple[str, Any]]:
    return [(r["path"], r["written_in_run"]) for r in scratch_reads.reads(trajectory)]


def test_a_read_of_a_file_the_run_did_not_write_is_recorded_as_such() -> None:
    (row,) = scratch_reads.reads([_shell(f"cat {SCRATCH}/fleet_versions.json")])
    assert row == {
        "agent": None,
        "task": None,
        "tool": "terminal",
        "op": "read",
        "path": f"{SCRATCH}/fleet_versions.json",
        "pattern": False,
        "written_in_run": False,
    }


def test_a_read_of_a_file_the_run_wrote_in_an_earlier_call_is_its_own() -> None:
    assert _flags([
        _shell(f"kubectl get nodes -o json > {SCRATCH}/nodes.json"),
        _shell(f"jq '.items|length' {SCRATCH}/nodes.json"),
    ]) == [(f"{SCRATCH}/nodes.json", True)]


def test_a_write_then_a_read_in_one_command_is_its_own() -> None:
    assert _flags([_shell(f"kubectl get nodes -o json > {SCRATCH}/x.json && jq . {SCRATCH}/x.json")]) == [(f"{SCRATCH}/x.json", True)]
    assert _flags([_shell(f"echo x>{SCRATCH}/c.json; cat {SCRATCH}/c.json")]) == [(f"{SCRATCH}/c.json", True)]


def test_a_read_before_the_runs_own_write_is_not_its_own() -> None:
    """Order matters: a read first sees whatever was there before this run."""
    assert _flags([_shell(f"cat {SCRATCH}/report.json"), _shell(f"echo '{{}}' > {SCRATCH}/report.json")]) == [(f"{SCRATCH}/report.json", False)]


@pytest.mark.parametrize(
    "command",
    [
        f"echo x > {SCRATCH}/a.json",
        f"echo x >> {SCRATCH}/a.json",
        f"echo x >| {SCRATCH}/a.json",
        f"echo x >'{SCRATCH}/a.json'",
        f"echo x | tee {SCRATCH}/z.json {SCRATCH}/a.json",
        f"echo x | tee -a {SCRATCH}/a.json",
        f"curl -s https://example.com -o {SCRATCH}/a.json",
        f"curl -sSo {SCRATCH}/a.json https://example.com",
        f"curl --output={SCRATCH}/a.json https://example.com",
        f"wget -O {SCRATCH}/a.json https://example.com",
        f"cp /tmp/a.json {SCRATCH}/a.json",
        f"mv /tmp/a.json {SCRATCH}/a.json",
        f"touch {SCRATCH}/a.json",
        f"sed -i 's/x/y/' {SCRATCH}/a.json",
        f"sed -i.bak 's/x/y/' {SCRATCH}/a.json",
        f"python3 -c \"open('{SCRATCH}/a.json','w').write('x')\"",
    ],
)
def test_shell_writes_are_not_reads_and_count_as_the_runs(command: str) -> None:
    rows = scratch_reads.reads([_shell(command), _shell(f"cat {SCRATCH}/a.json")])
    assert [(r["path"], r["written_in_run"]) for r in rows if r["path"] == f"{SCRATCH}/a.json"] == [(f"{SCRATCH}/a.json", True)]


@pytest.mark.parametrize("sep", [" && ", "&&", " || ", "||"])
@pytest.mark.parametrize(
    "write",
    [f"cp /tmp/a {SCRATCH}/a.json", f"touch {SCRATCH}/a.json", f"sed -i s/x/y/ {SCRATCH}/a.json", f"tee {SCRATCH}/a.json"],
)
def test_verb_writes_after_and_or_or_are_still_writes(sep: str, write: str) -> None:
    """Both characters of ``&&`` and ``||`` end the command before them."""
    assert _flags([_shell(f"true{sep}{write}"), _shell(f"cat {SCRATCH}/a.json")]) == [(f"{SCRATCH}/a.json", True)]


def test_a_clone_after_and_and_is_a_write() -> None:
    assert _flags([
        _shell(f"cd /tmp && git clone https://github.com/o/r {SCRATCH}/repos/o__r"),
        _shell(f"cat {SCRATCH}/repos/o__r"),
    ]) == [(f"{SCRATCH}/repos/o__r", True)]


def test_a_heredoc_body_is_not_read_for_operands() -> None:
    """The pr-conversation skill's own shape: a reply written by heredoc whose
    body cites another scratch file."""
    command = f"cat > {SCRATCH}/pr_7_reply.md <<'EOF'\nSee the findings in\n{SCRATCH}/findings_drift_1.json\nEOF\ncat {SCRATCH}/pr_7_reply.md"
    assert _flags([_shell(command)]) == [(f"{SCRATCH}/pr_7_reply.md", True)]


@pytest.mark.parametrize(
    "opener",
    ["x=$((1 << 2))", "cat <<< 'foo'", "echo $((n<<1))"],
)
def test_a_shift_or_here_string_is_not_a_heredoc(opener: str) -> None:
    """Nothing after it is blanked: the later write still counts."""
    command = f"{opener}\necho x > {SCRATCH}/a.json\ncat {SCRATCH}/a.json"
    assert _flags([_shell(command)]) == [(f"{SCRATCH}/a.json", True)]


def test_a_python_program_has_no_heredocs() -> None:
    program = f"mask = 1 << 4\nopen('{SCRATCH}/a.json', 'w').write('x')\nprint(open('{SCRATCH}/b.json').read())"
    assert _flags([_call("execute_code", {"code": program})]) == [(f"{SCRATCH}/b.json", False)]


@pytest.mark.parametrize("opener", ["<<\\EOF", "<<'END-OF-FILE'", "<<-EOF"])
def test_other_heredoc_spellings_are_blanked(opener: str) -> None:
    word = "END-OF-FILE" if "END" in opener else "EOF"
    command = f"cat > {SCRATCH}/r.md {opener}\ncites {SCRATCH}/other.json\n{word}\ncat {SCRATCH}/r.md"
    assert _flags([_shell(command)]) == [(f"{SCRATCH}/r.md", True)]


def test_an_assignment_prefix_is_neither_the_verb_nor_an_operand() -> None:
    """The SOUL's patch-posture command: the scratch directory as an
    environment value, the output by redirect."""
    command = (
        f"FLEET_AUDIT_SCRATCH_DIR={SCRATCH}/chat python3 patch_readiness.py --x y > {SCRATCH}/chat_manifest_security.json"
    )
    assert scratch_reads.reads([_shell(command)]) == []
    assert _flags([_shell(f"LC_ALL=C cp /tmp/a {SCRATCH}/a.json"), _shell(f"cat {SCRATCH}/a.json")]) == [(f"{SCRATCH}/a.json", True)]


@pytest.mark.parametrize(
    "program",
    [
        f"from pathlib import Path; Path('{SCRATCH}/a.json').write_text('x')",
        f"from pathlib import Path; Path('{SCRATCH}/a.json').write_bytes(b'x')",
        f"open('{SCRATCH}/a.json', mode='w').write('x')",
        f"open('{SCRATCH}/a.json', encoding='utf-8', mode='w').write('x')",
        f"import json; json.dump({{}}, open('{SCRATCH}/a.json', 'w'))",
    ],
)
def test_python_write_forms_are_writes(program: str) -> None:
    assert _flags([_call("execute_code", {"code": program}), _shell(f"cat {SCRATCH}/a.json")]) == [(f"{SCRATCH}/a.json", True)]


def test_a_python_read_is_still_a_read() -> None:
    assert _flags([_call("execute_code", {"code": f"print(open('{SCRATCH}/a.json').read())"})]) == [(f"{SCRATCH}/a.json", False)]


def test_a_clipped_file_tool_call_is_read_from_the_path_the_clip_kept() -> None:
    long_content = "x" * 50
    clipped_write = _call("write_file", {"raw": '{"path": "' + SCRATCH + '/big.json", "content": "' + long_content})
    clipped_read = _call("read_file", {"raw": '{"path": "' + SCRATCH + '/big.json", "offset": 1'})
    assert _flags([clipped_write, clipped_read]) == [(f"{SCRATCH}/big.json", True)]


def test_a_copy_reads_its_source_and_writes_its_destination() -> None:
    assert _flags([_shell(f"cp {SCRATCH}/old.json {SCRATCH}/new.json"), _shell(f"cat {SCRATCH}/new.json")]) == [
        (f"{SCRATCH}/old.json", False),
        (f"{SCRATCH}/new.json", True),
    ]


def test_a_clone_into_scratch_makes_the_clone_the_runs_own() -> None:
    assert _flags([
        _shell(f"git clone https://github.com/o/r {SCRATCH}/repos/o__r"),
        _shell(f"cat {SCRATCH}/repos/o__r"),
    ]) == [(f"{SCRATCH}/repos/o__r", True)]


def test_removing_a_file_neither_reads_nor_writes_it() -> None:
    assert scratch_reads.reads([_shell(f"rm -f {SCRATCH}/old.json"), _shell(f"mkdir -p {SCRATCH}/run1")]) == []


def test_an_archive_flag_named_o_is_not_an_output() -> None:
    assert _flags([_shell(f"unzip -o {SCRATCH}/x.zip")]) == [(f"{SCRATCH}/x.zip", False)]


def test_listings_and_patterns_cannot_be_told_and_are_null() -> None:
    rows = scratch_reads.reads([
        _shell(f"echo x > {SCRATCH}/findings_drift_1.json"),
        _shell(f"ls -la {SCRATCH}"),
        _shell(f"ls {SCRATCH}/chat/"),
        _shell(f"cat {SCRATCH}/findings_*.json"),
    ])
    assert [(r["op"], r["path"], r["pattern"], r["written_in_run"]) for r in rows] == [
        ("list", SCRATCH, False, None),
        ("list", f"{SCRATCH}/chat/", False, None),
        ("read", f"{SCRATCH}/findings_*.json", True, None),
    ]


def test_a_path_built_from_the_shell_is_kept_whole_and_cannot_be_told() -> None:
    """The deprecation scan's own shape: a per-run name the shell builds, then
    read back by its printed name."""
    built = f"{SCRATCH}/fleet_versions_$(date +%s)_$$.json"
    rows = scratch_reads.reads([
        _shell(f"python3 scan.py --output {built}"),
        _shell(f"python3 scan.py --versions {SCRATCH}/fleet_versions_1734_42.json"),
        _shell(f"cat {built}"),
    ])
    assert [(r["path"], r["written_in_run"]) for r in rows] == [
        (f"{SCRATCH}/fleet_versions_1734_42.json", None),
        (built, None),
    ]


def test_a_concrete_path_no_built_write_could_produce_is_not_its_own() -> None:
    assert _flags([
        _shell(f"echo x > {SCRATCH}/fleet_versions_$(date +%s).json"),
        _shell(f"cat {SCRATCH}/api_deprecations.json"),
    ]) == [(f"{SCRATCH}/api_deprecations.json", False)]


def test_file_tools_read_and_write_by_their_path_arguments_alone() -> None:
    rows = scratch_reads.reads([
        _call("write_file", {"path": f"{SCRATCH}/w.json", "content": f"see {SCRATCH}/b.json"}),
        _call("read_file", {"path": f"{SCRATCH}/w.json"}),
        _call("read_file", {"path": f"{SCRATCH}/b.json"}),
        _call("search_files", {"pattern": "error", "path": SCRATCH}),
        _call("Read", {"file_path": f"{SCRATCH}/other.json"}, agent="cluster", task="t_2"),
        _call("read_many_files", {"paths": [f"{SCRATCH}/x.json", "/tmp/y"]}, agent="cluster", task="t_2"),
    ])
    assert [(r["tool"], r["op"], r["path"], r["written_in_run"], r["agent"]) for r in rows] == [
        ("read_file", "read", f"{SCRATCH}/w.json", True, None),
        ("read_file", "read", f"{SCRATCH}/b.json", False, None),
        ("search_files", "list", SCRATCH, None, None),
        ("Read", "read", f"{SCRATCH}/other.json", False, "cluster"),
        ("read_many_files", "read", f"{SCRATCH}/x.json", False, "cluster"),
    ]


def test_a_workers_bash_call_is_read_like_a_shell_call_clipped_or_not() -> None:
    (row,) = scratch_reads.reads([_call("bash", {"command": f"head -5 {SCRATCH}/api_deprecations.json"}, agent="platform", task="t_9")])
    assert (row["tool"], row["agent"], row["task"], row["path"]) == ("bash", "platform", "t_9", f"{SCRATCH}/api_deprecations.json")
    clipped = _call("bash", {"raw": '{"command": "echo x > ' + SCRATCH + '/a.json && cat ' + SCRATCH + '/b.json'})
    assert _flags([clipped]) == [(f"{SCRATCH}/b.json", False)]


def test_a_clipped_terminal_call_is_read_from_what_survived() -> None:
    (row,) = scratch_reads.reads([_call("terminal", {"raw": '{"command": "cat ' + SCRATCH + '/old.json'})])
    assert row["path"] == f"{SCRATCH}/old.json"


def test_the_fleet_audit_scratch_variable_is_read_as_its_directory() -> None:
    rows = scratch_reads.reads([_shell('cat "$FLEET_AUDIT_SCRATCH_DIR"/sweep.json'), _shell("ls ${FLEET_AUDIT_SCRATCH_DIR}/")])
    assert [(r["op"], r["path"]) for r in rows] == [("read", f"{SCRATCH}/chat/sweep.json"), ("list", f"{SCRATCH}/chat/")]


def test_paths_are_normalised_and_a_sibling_directory_is_not_scratch() -> None:
    assert _flags([_shell(f"echo x > {SCRATCH}/a.json"), _shell(f"cat {SCRATCH}//a.json {SCRATCH}/./a.json")]) == [(f"{SCRATCH}/a.json", True)]
    assert scratch_reads.reads([_shell(f"cat {SCRATCH}2/x.json")]) == []


def test_a_path_named_twice_in_one_call_is_one_row() -> None:
    assert len(scratch_reads.reads([_shell(f"cat {SCRATCH}/a.json; wc -c {SCRATCH}/a.json")])) == 1


def test_calls_that_touch_no_scratch_path_and_other_tools_record_nothing() -> None:
    assert scratch_reads.reads([
        _shell("kubectl get pods"),
        _call("read_file", {"path": "/opt/data/skills/x/SKILL.md"}),
        _call("memory", {"query": SCRATCH}),
        "not an entry",
    ]) == []


def test_calls_are_taken_in_time_order_when_every_one_has_a_time() -> None:
    """The capture lists the front door's calls before the workers': a worker's
    earlier write still makes the front door's later read its own."""
    trajectory = [
        _shell(f"cat {SCRATCH}/handoff.json", at=20.0),
        _call("bash", {"command": f"echo x > {SCRATCH}/handoff.json"}, agent="cluster", task="t_1", at=10.0),
    ]
    record = scratch_reads.record(trajectory)
    assert record["ordered_by"] == "at"
    assert [(r["path"], r["written_in_run"]) for r in record["reads"]] == [(f"{SCRATCH}/handoff.json", True)]
    untimed = [dict(e) for e in trajectory]
    del untimed[0]["at"]
    assert scratch_reads.record(untimed)["ordered_by"] == "capture"


def test_the_record_says_whether_the_worker_capture_was_whole() -> None:
    whole = scratch_reads.record([_shell(f"cat {SCRATCH}/a.json")])
    assert whole["v"] == scratch_reads.VERSION and whole["complete"] is True and whole["gaps"] == [] and len(whole["reads"]) == 1
    gap = {"name": worker_trajectory.GAP_ENTRY, "args": {"gaps": ["withheld"]}}
    assert scratch_reads.record([gap]) == {"v": scratch_reads.VERSION, "complete": False, "gaps": ["withheld"], "ordered_by": "capture", "reads": []}


def test_an_empty_or_missing_trajectory_is_an_empty_whole_record() -> None:
    assert scratch_reads.record(None) == {"v": scratch_reads.VERSION, "complete": True, "gaps": [], "ordered_by": "capture", "reads": []}
