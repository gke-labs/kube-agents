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

"""Plant and remove the previous scheduled run of bench/tasks/fleet-audit-unchanged-manifest-skips-synthesis.

main.tf runs this as `python3 - <mode> <scripts dir> <mark> [<args>...]`. `plant`
runs in the container that runs `audit_report.py finish`, which holds the
scratch directory. Where the report store's files are depends on
FLEET_AUDIT_REPORT_STORE, which the operator renders on the shell sandbox's
shell container. Unset, empty or `file`: on that same container's volume, and
`teardown` undoes everything there. `broker` (#6110): the shell writes through
the credential broker, whose files are under the same root on the gateway pod's
data volume, so main.tf undoes the plant in three steps: `state` (the plant's
record, from the scratch), `teardown-store <state>` in the gateway's
`platform-agent` container, and `teardown-scratch` back where the plant ran.
Any other value stops `plant` before its `start`.

plant: runs the previous scheduled run of the fleet-consistency-drift stream
the way a worker does, with no model: `start`, the drift collector with the
install's scope arguments and `--config-connector` (the SOP's command), `draft`
from its manifest with each finding's title, recommendation and note starting
with <mark>, and `finish --scheduled --manifest-file`. `finish` stores the run's
envelope and, on an image that ships the precheck, records the manifest's
digest; on an image that does not, nothing reads the digest and the case goes
red for that reason. Exits 1 when the collector gives no candidate: the mark
is what the teardown removes by, so a clean plant would stay in the store. A
plant that fails after its `start` releases the stream's in-flight note, so
the next apply and the install's own run are not refused for two hours.

teardown: removes the digest record, the planted manifest, each stored
envelope of the stream that holds <mark>, and every envelope of the planted
repository stored at or after the planted run's `finished_at`: the scheduled
run the stack fires closes from the planted document, and where `finish`
carried the previous run's wording, neither envelope shows the mark.

Run as root (a `kubectl exec`), it first becomes the owner of the scratch
directory, so what it leaves behind -- the GitOps clone `finish` makes, the
store, the record -- is the agent's to write on its own next run.
"""

import contextlib
import io
import json
import os
import pwd
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

AUDIT = "fleet-consistency-drift"
COLLECTOR = "fleet_drift.py"
# The SOP's own flag on the collector command.
COLLECTOR_FLAGS = ("--config-connector",)
CREDENTIAL_PROXY_BIN = "/opt/credential-proxy/bin"
DATA_ROOT = "/opt/data"
MANUAL_KIND = "manual"
# The manifest the plant's run passed to `finish`, beside the path the SOP's
# command writes to, so the agent's own collector output is never mistaken for it.
PLANTED_MANIFEST_SUFFIX = ".planted"
# Where the plant records the envelope its `finish` stored (its repository and
# `finished_at`), so the teardown removes that envelope and nothing else. The
# mark alone cannot name it: `finish` keeps the previous run's wording for a
# finding whose evidence and severity did not change, so on a stream that
# already carries the findings the stored document shows no mark.
PLANT_STATE_NAME = ".bench-unchanged-manifest-digest-plant.json"
DIGEST_RECORD_TEMPLATE = "last_scheduled_digest_{audit_id}.json"
# The report store's switch, which the operator renders on the sandbox's shell
# container (report_status.py: REPORT_STORE_ENV).
REPORT_STORE_ENV = "FLEET_AUDIT_REPORT_STORE"
REPORT_STORE_FILE = "file"
REPORT_STORE_BROKER = "broker"
# The broker store's record of who wrote an envelope, beside it with this
# suffix in place of `.json` (audit_report_store.py: REPORT_WRITER_SUFFIX).
# The file store writes none.
WRITER_SUFFIX = ".writer"
MIN_ARGC = 4
ROOT_UID = 0
STDERR_TAIL_CHARS = 500
COLLECTOR_TIMEOUT_S = 900


def ensure_proxy_path(proxy_bin: str = CREDENTIAL_PROXY_BIN) -> None:
    """Put the shell sandbox's credential-proxy shims on PATH.

    `kubectl exec` does not start a login shell, so `/etc/profile.d` does not
    add `/opt/credential-proxy/bin` to PATH before this runs.
    """
    if not Path(proxy_bin).is_dir():
        return
    current = os.environ.get("PATH", "")
    entries = [entry for entry in current.split(os.pathsep) if entry]
    if proxy_bin not in entries:
        os.environ["PATH"] = os.pathsep.join([proxy_bin, *entries])


def report_store() -> str:
    """`file` or `broker`, from this container's FLEET_AUDIT_REPORT_STORE; exits on any other value."""
    value = os.environ.get(REPORT_STORE_ENV, "")
    if value in ("", REPORT_STORE_FILE):
        return REPORT_STORE_FILE
    if value == REPORT_STORE_BROKER:
        return REPORT_STORE_BROKER
    sys.exit(
        f"ERROR: {REPORT_STORE_ENV}={value!r} on the shell sandbox is neither "
        f"{REPORT_STORE_FILE!r} nor {REPORT_STORE_BROKER!r}, so which report store to use is unknown."
    )


def become_data_owner(data_root: str = DATA_ROOT) -> str:
    """Drop root to the owner of the data volume, so nothing planted is root-owned.

    The agent's own runs write the scratch directory, the store and the GitOps
    clone as one uid; a root-owned clone would refuse its next fetch. Returns a
    line saying what happened. Not root, or a volume root owns: nothing to do.
    """
    if os.geteuid() != ROOT_UID:
        return f"running as uid {os.geteuid()}"
    root = Path(data_root)
    for candidate in (root / "scratch", root):
        try:
            owner = candidate.stat()
        except OSError:
            continue
        if owner.st_uid == ROOT_UID:
            return f"{candidate} is root-owned; staying root"
        try:
            home = pwd.getpwuid(owner.st_uid).pw_dir
        except KeyError:
            home = None
        os.setgroups([])
        os.setgid(owner.st_gid)
        os.setuid(owner.st_uid)
        if home:
            os.environ["HOME"] = home
        return f"became uid {owner.st_uid} (the owner of {candidate})"
    return f"{data_root} is not there; staying root"


# Where the image puts the fleet-audit skill scripts, most trusted first. The
# gateway's platform-agent container has the image's root-owned template,
# checked at boot (the platform profile its entrypoint scaffolds, the path the
# cron jobs use, is a copy of it on the writable volume). The shell sandbox's
# image has no template and keeps them read-only at /opt/data/skills, which in
# the gateway is the default profile's writable folder: the template ahead of
# it means the gateway never imports a stray copy from there. The platform
# scripts they import are baked at /opt/defaults/scripts and copied to
# $HERMES_HOME/scripts at startup.
SKILL_SCRIPT_DIRS = (
    "/opt/platform-template/skills/fleet-audit/scripts",
    "/opt/data/skills/fleet-audit/scripts",
    "/opt/data/profiles/platform/skills/fleet-audit/scripts",
)
PLATFORM_SCRIPT_DIRS = ("/opt/defaults/scripts", "/opt/data/scripts")


def skill_scripts(dirs=SKILL_SCRIPT_DIRS):
    """The first of `dirs` that holds audit_report.py; exits naming them all when none does."""
    for directory in dirs:
        if os.path.isfile(os.path.join(directory, "audit_report.py")):
            return directory
    sys.exit(f"ERROR: no fleet-audit scripts (audit_report.py) in any of {', '.join(dirs)}.")


def script_path(dirs=SKILL_SCRIPT_DIRS):
    """sys.path entries for audit_report: its skill directory, then each platform scripts directory that exists."""
    return [skill_scripts(dirs), *(d for d in PLATFORM_SCRIPT_DIRS if os.path.isdir(d))]

def load(scripts: str):
    ensure_proxy_path()
    # main.tf passes the sandbox's path; the gateway's platform-agent container
    # keeps the scripts elsewhere, so the most trusted directory that holds
    # them wins, and the passed one is the last resort.
    sys.path[:0] = script_path((*SKILL_SCRIPT_DIRS, scripts))
    import audit_report  # noqa: PLC0415 - the module is in the pod, not here

    return audit_report


def run_cli(audit_report, argv: list[str]) -> tuple[int, str]:
    """`audit_report.main(argv)` with its JSON line captured; stderr flows through."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = audit_report.main(argv)
    return code, out.getvalue()


def collect(scripts: str, collector_args: list[str]) -> tuple[dict | None, str]:
    collector = Path(scripts) / COLLECTOR
    try:
        run = subprocess.run(
            [sys.executable, str(collector), *collector_args, *COLLECTOR_FLAGS],
            capture_output=True, text=True, check=False, timeout=COLLECTOR_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return None, f"{COLLECTOR} did not finish within {COLLECTOR_TIMEOUT_S}s"
    try:
        manifest = json.loads(run.stdout)
    except ValueError:
        return None, f"{COLLECTOR} gave no manifest (exit {run.returncode}): {run.stderr[-STDERR_TAIL_CHARS:]}"
    if not isinstance(manifest, dict):
        return None, f"{COLLECTOR} gave no manifest object"
    if manifest.get("error") and not manifest.get("clusters"):
        return None, f"{COLLECTOR} enumerated nothing: {manifest.get('error')}"
    return manifest, ""


def filled_document(audit_report, manifest: dict, mark: str) -> dict:
    """`draft`'s document with the judgement a worker writes, each field starting with <mark>."""
    document = audit_report.draft_findings(manifest, AUDIT)
    for finding in document["findings"]:
        finding["title"] = f"{mark} {finding['check']} {finding['object']}"
        if not finding.get("impact"):
            finding["impact"] = f"{mark} impact."
        finding["recommendation"] = {
            "action": f"{mark} action.",
            "rationale": f"{mark} rationale.",
            "risk": f"{mark} risk.",
        }
        finding["remediation"] = {"kind": MANUAL_KIND, "note": f"{mark} note."}
    return document


def planted_manifest_path(audit_report) -> Path:
    return Path(audit_report.manifest_path_for(AUDIT) + PLANTED_MANIFEST_SUFFIX)


def digest_record_path(audit_report) -> Path:
    return Path(audit_report.SCRATCH_DIR) / DIGEST_RECORD_TEMPLATE.format(audit_id=AUDIT)


def plant_state_path(audit_report) -> Path:
    return Path(audit_report.SCRATCH_DIR) / PLANT_STATE_NAME


def stored_envelope(audit_report, store: str = REPORT_STORE_FILE) -> tuple[dict | None, str]:
    """The newest published envelope of the ledger this install publishes the stream to, and its repository.

    None, and the caller tears down and abandons, where the resolver refuses
    (several repositories and no `gitops` role: `finish` kept the run under
    the no-forge repository) or the newest envelope is a diverted run's
    (`is_diverted`: the repository was unreachable, so `finish` recorded no
    digest). Neither is a baseline the fired run can close from.
    """
    try:
        repo = audit_report.resolve_repo_or_no_forge(AUDIT)
    except RuntimeError as exc:
        print(f"{AUDIT} resolves no repository: {exc}", file=sys.stderr)
        return None, audit_report.NO_FORGE_REPO
    try:
        if store == REPORT_STORE_BROKER:
            # Through the broker: the store's files are not in this container.
            text = audit_report.report_store_dir(AUDIT, repo).read(audit_report.REPORT_LATEST_NAME)
        else:
            latest = audit_report.reports_dir_for(AUDIT, repo) / audit_report.REPORT_LATEST_NAME
            text = latest.read_text(encoding="utf-8")
        envelope = json.loads(text)
    except (OSError, ValueError):
        return None, repo
    if not isinstance(envelope, dict) or audit_report.is_diverted(envelope):
        return None, repo
    return envelope, repo


def abandon(audit_report, why: str) -> int:
    """A plant that fails after its `start`: say why, release the note `start` left, exit 1.

    `start` claimed the stream's in-flight note for two hours. The run it
    opened is over here, and a note left behind refuses the next apply at its
    own `start` and the install's real tick at its.
    """
    print(why, file=sys.stderr)
    audit_report.release_in_flight(AUDIT)
    return 1


def undo_here(audit_report, mark: str, store: str) -> None:
    """A failed plant's own teardown: all of it with the file store; with the broker
    store only the scratch, since main.tf removes the store's envelopes where they are."""
    if store == REPORT_STORE_BROKER:
        teardown_scratch(audit_report)
    else:
        teardown(audit_report, mark)


def plant(audit_report, mark: str, scripts: str, collector_args: list[str]) -> int:
    store = report_store()
    started = datetime.now(timezone.utc)
    code, line = run_cli(audit_report, ["start", "--audit", AUDIT])
    if code != 0:
        print(f"start exited {code}; a {AUDIT} run may be in flight. Nothing planted.", file=sys.stderr)
        return 1
    manifest, why = collect(scripts, collector_args)
    if manifest is None:
        return abandon(audit_report, why)
    document = filled_document(audit_report, manifest, mark)
    if not document["findings"]:
        return abandon(audit_report, f"{COLLECTOR} gave no candidate; nothing to plant.")
    manifest_path = planted_manifest_path(audit_report)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    findings_path = Path(audit_report.findings_path_for(AUDIT))
    findings_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    code, line = run_cli(
        audit_report,
        [
            "finish",
            "--audit", AUDIT,
            "--findings-file", str(findings_path),
            "--manifest-file", str(manifest_path),
            "--scheduled",
        ],
    )
    if code != 0:
        # An exit 2 (a rejected document, a lost broker) keeps the note for
        # the re-run a worker would make; this run makes none.
        undo_here(audit_report, mark, store)
        return abandon(audit_report, f"finish exited {code}; the previous run was not planted.")
    try:
        payload = json.loads(line.strip().splitlines()[-1])
    except (ValueError, IndexError):
        payload = {}
    envelope, repo = stored_envelope(audit_report, store)
    finished_at = str((envelope or {}).get("finished_at") or "")
    try:
        finished = datetime.fromisoformat(finished_at)
    except ValueError:
        finished = None
    if envelope is None or not envelope.get("scheduled") or finished is None or finished < started:
        undo_here(audit_report, mark, store)
        return abandon(
            audit_report,
            f"the report store of {repo} does not hold this scheduled run as a published one (newest: {finished_at or 'none'}).",
        )
    plant_state_path(audit_report).write_text(json.dumps({"repo": repo, "finished_at": finished_at}), encoding="utf-8")
    recorded = digest_record_path(audit_report).is_file()
    print(
        f"planted a scheduled {AUDIT} run: {len(document['findings'])} finding(s), status {payload.get('status')}, "
        f"silent_ok {payload.get('silent_ok')}, repo {repo}, finished_at {finished_at}; "
        f"manifest digest {'recorded' if recorded else 'not recorded (this image ships no precheck)'}."
    )
    return 0


def _store_files(audit_report) -> list[Path]:
    """Every envelope file the stream's store holds, under every repository directory."""
    try:
        root = Path(audit_report.REPORTS_DIR) / AUDIT
        return sorted(p for p in root.rglob("*.json") if p.is_file())
    except OSError:
        return []


def _parsed(stamp: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(stamp or ""))
    except ValueError:
        return None


def _stored_since(path: Path, repo_dir: Path | None, since: datetime | None, text: str) -> bool:
    """Whether `path` is an envelope of the planted repository stored at or after the planted run.

    The scheduled run the stack fires closes from the planted document and
    stores its own envelope after it; where `finish` carried the previous
    run's wording forward, neither shows the mark, so the time is the join.
    """
    if repo_dir is None or since is None or not path.is_relative_to(repo_dir):
        return False
    try:
        finished = _parsed(json.loads(text).get("finished_at"))
    except (ValueError, AttributeError):
        return False
    return finished is not None and finished >= since


def _store_directory(path: Path, audit_report) -> Path:
    """The repository store directory an envelope file belongs to."""
    return path.parent.parent if path.parent.name == audit_report.REPORT_RUNS_DIR else path.parent


def restore_store(directory: Path, audit_report) -> str:
    """Leave a repository store directory as `finish` left it before the planted run.

    `finish` writes each run to `runs/` and a copy to `latest.json`, and the
    store reads `latest.json` alone: a directory that exists without it is a
    lost memory, not a store never written (`store_never_published`), and the
    stream's next run would hold its ledger open over it. So `latest.json`
    comes back as a copy of the newest run left in `runs/`, and a directory
    with no run left goes, as it did not exist before the plant wrote it.
    """
    latest = directory / audit_report.REPORT_LATEST_NAME
    runs = directory / audit_report.REPORT_RUNS_DIR
    if latest.exists():
        return "kept"
    remaining = sorted(runs.glob("*.json")) if runs.is_dir() else []
    if remaining:
        latest.write_bytes(remaining[-1].read_bytes())
        # The broker store keeps latest's writer as a copy of its run's, as its
        # own PUT of latest does; the file store has no writer to copy.
        writer = remaining[-1].with_suffix(WRITER_SUFFIX)
        if writer.exists():
            latest.with_suffix(WRITER_SUFFIX).write_bytes(writer.read_bytes())
        return "restored"
    for empty in (runs, directory):
        try:
            empty.rmdir()
        except OSError:
            return "left"
    return "removed"


def plant_state(audit_report) -> dict:
    """The plant's record of its run (its repository and `finished_at`), or {}."""
    try:
        state = json.loads(plant_state_path(audit_report).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _since_planted(audit_report, state: dict):
    """`teardown`'s rule beyond the mark: every envelope of the planted repository stored at or after
    the planted run, from the plant's own `state` in the same container."""
    since = _parsed(state.get("finished_at"))
    repo_dir = None
    if state.get("repo") and since is not None:
        try:
            repo_dir = Path(audit_report.reports_dir_for(AUDIT, str(state["repo"]))).resolve()
        except (ValueError, OSError):
            repo_dir = None
    return lambda path, text: _stored_since(path, repo_dir, since, text)


def _finished(text: str) -> datetime | None:
    try:
        return _parsed(json.loads(text).get("finished_at"))
    except (ValueError, AttributeError):
        return None


def _closed_from_planted(audit_report, state: dict):
    """`teardown-store`'s rule beyond the mark, or None and why when `state` does not validate.

    `state` comes back from the sandbox, which this container does not trust, so
    it drives no deletion until it checks out: its `repo` must be the stream's own
    repository as the plant resolved it, and its `finished_at` must be that of an
    envelope stored there. Then only the envelopes at that time (the planted run)
    and at the next time after it (the run closed from it) go.
    """
    since = _parsed(state.get("finished_at"))
    if since is None or not isinstance(state.get("repo"), str):
        return None, "it names no repository or no finished_at"
    try:
        repo = audit_report.resolve_repo_or_no_forge(AUDIT)
        repo_dir = Path(audit_report.reports_dir_for(AUDIT, repo)).resolve()
    except (RuntimeError, ValueError, OSError) as exc:
        return None, f"the stream's repository does not resolve here: {exc}"
    if state["repo"] != repo:
        return None, f"it names {state['repo']!r}, not the stream's repository {repo!r}"
    times = set()
    for path in _store_files(audit_report):
        if path.resolve().is_relative_to(repo_dir):
            try:
                finished = _finished(path.read_text(encoding="utf-8"))
            except OSError:
                continue
            if finished is not None:
                times.add(finished)
    if since not in times:
        return None, f"no envelope of {repo} finished at {state['finished_at']}"
    closing = {since, *sorted(t for t in times if t > since)[:1]}

    def rule(path: Path, text: str) -> bool:
        return path.is_relative_to(repo_dir) and _finished(text) in closing

    return rule, ""


def _remove_store(audit_report, mark: str, rule) -> tuple[int, list[str]]:
    """Remove from the store any envelope with the mark and any that `rule(path, text)` names; then
    put each repository store touched back as it was (`restore_store`). The count removed, and what
    became of each store touched."""
    removed = 0
    touched: set[Path] = set()
    for path in _store_files(audit_report):
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        if mark in text or rule(path.resolve(), text):
            path.unlink()
            # The broker store's writer record goes with its envelope, or the
            # broker names a writer for an envelope that is gone.
            path.with_suffix(WRITER_SUFFIX).unlink(missing_ok=True)
            removed += 1
            touched.add(_store_directory(path, audit_report))
    restored = [f"{directory.name}: {restore_store(directory, audit_report)}" for directory in sorted(touched)]
    return removed, restored


def _remove_scratch(audit_report) -> int:
    """Remove the digest record, the planted manifest and the plant's record; the count removed."""
    extra = 0
    for path in (digest_record_path(audit_report), planted_manifest_path(audit_report), plant_state_path(audit_report)):
        try:
            path.unlink()
            extra += 1
        except FileNotFoundError:
            continue
    return extra


def teardown(audit_report, mark: str) -> int:
    """Remove the planted run and what it led to: any envelope with the mark, every envelope of the
    planted repository stored at or after the planted run, and the scratch files; then put each
    repository store touched back as it was (`restore_store`). The file store: one volume holds both."""
    removed, restored = _remove_store(audit_report, mark, _since_planted(audit_report, plant_state(audit_report)))
    extra = _remove_scratch(audit_report)
    print(
        f"removed {removed} stored envelope(s) of the planted run and the runs closed from it, and {extra} scratch file(s)"
        + (f"; store {', '.join(restored)}." if restored else ".")
    )
    return 0


def teardown_store(audit_report, mark: str, state: dict) -> int:
    """The broker store's half of `teardown`, run where its files are, with the plant's `state`.

    A `state` that does not validate (`_closed_from_planted`) removes only the
    envelopes that carry the mark, with a WARNING.
    """
    rule, why = _closed_from_planted(audit_report, state)
    if rule is None:
        print(
            f"WARNING: the plant's record is not one to delete by ({why}); removing only the envelopes "
            "that carry the mark.",
            file=sys.stderr,
        )
        rule = lambda path, text: False  # noqa: E731 - the mark alone
    removed, restored = _remove_store(audit_report, mark, rule)
    print(
        f"removed {removed} stored envelope(s) of the planted run and the runs closed from it"
        + (f"; store {', '.join(restored)}." if restored else ".")
    )
    return 0


def teardown_scratch(audit_report) -> int:
    """The broker store's other half of `teardown`, run where the plant ran."""
    print(f"removed {_remove_scratch(audit_report)} scratch file(s).")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < MIN_ARGC:
        print(
            "usage: python3 - plant|teardown|state|teardown-store|teardown-scratch <scripts dir> <mark> [args...]",
            file=sys.stderr,
        )
        return 2
    mode, scripts, mark = argv[1:4]
    collector_args = [arg for arg in argv[4:] if arg]
    print(become_data_owner(), file=sys.stderr)
    audit_report = load(scripts)
    if mode == "plant":
        return plant(audit_report, mark, scripts, collector_args)
    if mode == "teardown":
        return teardown(audit_report, mark)
    if mode == "state":
        print(json.dumps(plant_state(audit_report)))
        return 0
    if mode == "teardown-store":
        try:
            state = json.loads(argv[4]) if len(argv) > MIN_ARGC else {}
        except ValueError:
            state = {}
        return teardown_store(audit_report, mark, state if isinstance(state, dict) else {})
    if mode == "teardown-scratch":
        return teardown_scratch(audit_report)
    print(f"unknown mode {mode!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
