"""listing_none_watch.py in the worker image (#5622, I-1030).

The second pinned helper beside sa_role_watch.py: a2a/Dockerfile.worker copies
it, executable, into /opt/kube-agents/scripts/helpers, where it imports the
modules sa_role_watch.py's one closure copy puts there. This holds that copy
to the path the chart's helpers profile and its admission policy name, and
runs the script from that layout the way the worker runs it: by its path,
with no arguments and a cleared environment, against a stand-in broker that
answers its one read and the audit-report store.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_worker_helper_scripts as helpers  # noqa: E402

SCRIPT = "agents/platform/scripts/listing_none_watch.py"
NAME = "listing_none_watch.py"
SCRIPT_DEST = helpers.DEST + NAME
ROUTE = "/v1/helpers/listing-none-watch/listing"
STREAM = "listing-none-watch"
DAY_AGO = "2000-01-01T00:00:00Z"


def image_layout(tmp: str, interpreter: str = helpers.HOST_SHEBANG) -> Path:
    """The helpers directory as the image lays it out: this script and the shared closure."""
    d = Path(tmp) / helpers.DEST.strip("/")
    d.mkdir(parents=True)
    source = (helpers.REPO_ROOT / SCRIPT).read_text()
    assert source.startswith(helpers.SOURCE_SHEBANG + "\n")
    (d / NAME).write_text(interpreter + source[len(helpers.SOURCE_SHEBANG):])
    (d / NAME).chmod(0o755)
    for src in helpers.MODULES:
        shutil.copy(helpers.REPO_ROOT / src, d / Path(src).name)
    return d


class FakeBroker:
    """The broker as the script sees it: the listing route and the store routes, in memory."""

    def __init__(self, listing: tuple[int, dict]):
        self.listing = listing
        self.records: dict[str, bytes] = {}
        self.latest: bytes | None = None
        self.ring: dict[str, bytes] = {}
        self.seen: list[tuple[str, str, bool]] = []
        broker = self
        stream = f"/v1/audit-reports/{STREAM}/no_forge%2Flocal"

        class Handler(BaseHTTPRequestHandler):
            def answer(self, status, body=None, headers=()):
                data = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                broker.seen.append(("GET", self.path, bool(self.headers.get("X-Kube-Agents-Task-Credential"))))
                if self.path == ROUTE:
                    return self.answer(*broker.listing)
                if self.path == f"{stream}/latest" and broker.latest:
                    return self.answer(200, broker.latest, [("X-Report-Writer", f"builtin-schedule:{STREAM}:task-1")])
                if self.path == f"{stream}/runs":
                    return self.answer(200, sorted(broker.ring))
                name = self.path.rpartition("/")[2]
                if self.path.startswith(f"{stream}/runs/") and name in broker.records:
                    return self.answer(200, broker.records[name])
                return self.answer(404, {"error": "not found"})

            def do_PUT(self):  # noqa: N802
                broker.seen.append(("PUT", self.path, bool(self.headers.get("X-Kube-Agents-Task-Credential"))))
                data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                name = self.path.rpartition("/")[2]
                if self.path == f"{stream}/latest":
                    broker.latest = data
                elif name.startswith("state-"):
                    broker.records[name] = data
                else:
                    broker.ring[name] = data
                return self.answer(204)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def task_token() -> str:
    """The task credential of a built-in run of this script, as the worker hands it over."""
    def segment(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    nats = {"type": "task", "task": "task-1", "tier": "unattended", "trigger": {
        "name": f"schedule/{STREAM}", "origin": "builtin", "stream": STREAM, "script": "listing-none-watch"}}
    return f"{segment({'typ': 'JWT'})}.{segment({'jti': 'J', 'nats': nats})}.c2ln"


class WorkerListingNoneWatchTest(unittest.TestCase):
    def test_the_copy_is_the_script_at_its_pinned_path_beside_the_shared_closure(self):
        found = helpers.copies(helpers.WORKER_DOCKERFILE.read_text())
        self.assertEqual([["COPY", "--chmod=0755", SCRIPT, SCRIPT_DEST]], [c for c in found if c[-1] == SCRIPT_DEST])
        # One closure copy serves both pinned helpers; this script adds none.
        closure = [c for c in found if c[-1] == helpers.DEST and set(helpers.MODULES) & set(c[1:-1])]
        self.assertEqual(1, len(closure))
        self.assertNotIn(SCRIPT, closure[0])

    def test_the_image_checks_the_copy_as_it_checks_sa_role_watch(self):
        joined = re.sub(r"\\\n\s*", " ", helpers.WORKER_DOCKERFILE.read_text())
        for check in (
            f"sed -i '1s|^{helpers.SOURCE_SHEBANG}$|{helpers.IMAGE_SHEBANG}|' {NAME}",
            f"test \"$(head -n 1 {NAME})\" = '{helpers.IMAGE_SHEBANG}'",
            f"test \"$(stat -c '%U %a' {NAME})\" = 'root 755'",
            "import listing_none_watch, report_status, credential_proxy_client, gitops_workspace, repo_ref",
            f"./{NAME} --help | grep -q -- --dry-run",
        ):
            with self.subTest(check=check):
                self.assertIn(check, joined)

    def test_the_path_is_the_profiles_and_the_policys(self):
        m = re.search(r'define "kube-agents\.helpersScriptPaths" -\}\}\n(\{.*\})\n', helpers.HELPERS_TPL.read_text())
        self.assertTrue(m)
        self.assertEqual(SCRIPT_DEST, json.loads(m.group(1))["listing-none-watch"])
        profiles = helpers.PROFILES.read_text()
        self.assertRegex(profiles, r'- name: listing-none-watch\n\s+path: \{\{ index \(include "kube-agents\.helpersScriptPaths" \. \| fromJson\) "listing-none-watch" \}\}\n')
        # The same deadline as sa-role-watch's entry.
        timeouts = dict(re.findall(r'- name: (sa-role-watch|listing-none-watch)\n\s+path: .*\n\s+timeoutSeconds: (\d+)\n', profiles))
        self.assertEqual(2, len(timeouts), timeouts)
        self.assertEqual(timeouts["sa-role-watch"], timeouts["listing-none-watch"])
        self.assertTrue((helpers.REPO_ROOT / SCRIPT).read_text().startswith(helpers.SOURCE_SHEBANG + "\n"))

    def test_the_closure_imports_from_one_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = image_layout(tmp)
            env = {"PATH": os.environ.get("PATH", ""), "HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
            subprocess.run(
                [sys.executable, "-c", "import sys; sys.path[:0] = ['.']; import listing_none_watch, report_status, credential_proxy_client, gitops_workspace, repo_ref"],
                cwd=d, env=env, check=True, capture_output=True, text=True,
            )
            help_run = subprocess.run([sys.executable, str(d / NAME), "--help"], cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(0, help_run.returncode, help_run.stderr)
            self.assertIn("--dry-run", help_run.stdout)

    def run_script(self, broker: FakeBroker, tmp: str, d: Path, dry_run: str = "false") -> subprocess.CompletedProcess:
        (Path(tmp) / "broker-token").write_text("broker-token\n")
        (Path(tmp) / "task-token").write_text(task_token())
        state = Path(tmp) / "gitops"
        state.mkdir(exist_ok=True)
        (state / "managed_repos").write_text("[]")
        env = {
            "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
            "HOME": tmp,
            "CREDENTIAL_PROXY_URL": broker.url,
            "CREDENTIAL_PROXY_TOKEN_FILE": str(Path(tmp) / "broker-token"),
            "CREDENTIAL_PROXY_TASK_TOKEN_FILE": str(Path(tmp) / "task-token"),
            "KA_PARAM_DRY_RUN": dry_run,
            "GITOPS_STATE_PATH": str(state / "managed_repos"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        return subprocess.run([str(d / NAME)], cwd=tmp, env=env, capture_output=True, text=True, timeout=60)

    def test_the_script_runs_as_the_worker_runs_it(self):
        """By its path, with no arguments, and only the worker's hand-off
        variables and the task's parameters (a2a/worker-adapter/script.go)."""
        if not helpers.HOST_SHEBANG_FITS:
            self.skipTest("this suite's interpreter path does not fit a #! line")
        if helpers.ON_AN_OPERATOR_POD:
            self.skipTest("an operator pod's /etc/gitops is read in place of this run's state")
        key = "github:github.com/acme/infra"
        view = {
            "repositories": [{"repository": key, "state": "none", "path": "acme/infra", "reason": "not_found", "since": DAY_AGO}],
            "countedNone": [{"repository": key, "reason": "not_found", "since": DAY_AGO}],
            "noneBound": 3,
            "noneBoundExceeded": False,
        }
        broker = FakeBroker((200, view))
        self.addCleanup(broker.close)
        with tempfile.TemporaryDirectory() as tmp:
            d = image_layout(tmp)
            # A first run: the repository, counted long ago, is the Hermes sweep's, so it is
            # recorded as told and nothing is posted.
            first = self.run_script(broker, tmp, d)
            self.assertEqual((0, "[SILENT]\n"), (first.returncode, first.stdout), first.stderr)
            self.assertIn("first run", first.stderr)
            record = json.loads(broker.records["state-task-1"])
            self.assertEqual({key: DAY_AGO, "run_id": "task-1", "version": 1}, record)
            self.assertIsNotNone(broker.latest)
            reads = [path for _, path, _ in broker.seen if path.startswith("/v1/helpers/")]
            self.assertEqual([ROUTE], reads)
            self.assertTrue(all(sent for _, path, sent in broker.seen if path.startswith("/v1/helpers/")))
        # A dry run on an empty store writes nothing and says what a first run would record.
        dry = FakeBroker((200, view))
        self.addCleanup(dry.close)
        with tempfile.TemporaryDirectory() as tmp:
            run = self.run_script(dry, tmp, image_layout(tmp), dry_run="true")
            self.assertEqual(0, run.returncode, run.stderr)
            self.assertIn("would be recorded as already told", run.stdout)
            self.assertEqual([], [m for m, _, _ in dry.seen if m == "PUT"])

    def test_a_listing_the_install_has_off_is_quiet_and_another_failure_fails_the_run(self):
        if not helpers.HOST_SHEBANG_FITS:
            self.skipTest("this suite's interpreter path does not fit a #! line")
        if helpers.ON_AN_OPERATOR_POD:
            self.skipTest("an operator pod's /etc/gitops is read in place of this run's state")
        off = (503, {"error": "off", "code": "PROPOSAL_LISTING_UNAVAILABLE", "detail": "the listing is off (CREDENTIAL_PROXY_VCS_PROPOSAL_LISTING)"})
        failed = (502, {"error": "the proposal listing could not be read"})
        for listing, want in ((off, (0, "[SILENT]\n")), (failed, (1, ""))):
            with self.subTest(status=listing[0]), tempfile.TemporaryDirectory() as tmp:
                broker = FakeBroker(listing)
                self.addCleanup(broker.close)
                run = self.run_script(broker, tmp, image_layout(tmp))
                self.assertEqual(want, (run.returncode, run.stdout), run.stderr)
                self.assertEqual([], [m for m, _, _ in broker.seen if m == "PUT"])
                if want[0]:
                    self.assertEqual(1, len(run.stderr.splitlines()), run.stderr)


if __name__ == "__main__":
    unittest.main()
