#!/usr/bin/env python3
"""Tests for the credential proxy client shim.

The shim is what every `kubectl`/`gcloud` in the sandbox actually is, so what it puts in the request body decides whether a command
reaches the right cluster - or is rejected outright.

Run:  python3 agents/platform/scripts/test_credential_proxy_client.py
"""

import base64
import contextlib
import http.client
import http.server
import io
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).parent.absolute()))

import command_policy
import credential_proxy
import credential_proxy_client

try:
    import tools.terminal_hints as terminal_hints
    HAS_HERMES = True
except ImportError:
    terminal_hints = None  # type: ignore[assignment]
    HAS_HERMES = False


class RecordingResponse(io.BytesIO):
    """Stand-in for the urlopen context manager the client reads."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def a_parser_fault_for(body, fault):
    """A patch: the client's `json.load` raises `fault` when it reads `body`, and works for each other source."""
    real_load = json.load

    def load(source, *args, **kwargs):
        if source is body:
            raise fault
        return real_load(source, *args, **kwargs)

    return patch.object(credential_proxy_client.json, "load", load)


# A well-formed GKE context name, which is the only thing the broker accepts.
GKE_CONTEXT = "gke_acme-prod_us-central1_ka-cluster-a"


def write_kubeconfig(directory: Path, context: str = GKE_CONTEXT) -> Path:
    path = directory / "kubeconfig.yaml"
    path.write_text(
        f"apiVersion: v1\nkind: Config\ncurrent-context: {context}\n", encoding="utf-8"
    )
    return path


class SubmittedPayloadTestCase(unittest.TestCase):
    # The broker's Service. There is no other endpoint: it is always a Pod of
    # its own, so nothing the shim sends may name a path.
    LOCAL_ENDPOINT = "http://agent-credential-proxy.kubeagents-system.svc.cluster.local:8765"

    def send(self, argv, environ, endpoint=LOCAL_ENDPOINT, response=None):
        """Run the client against a stubbed proxy, returning the whole request.

        The stub replaces `open_broker_request` rather than `urlopen`: the
        client sends through its own opener so that the connect is bounded
        while the response is not.
        """
        captured = {}
        body = {"exitCode": 0} if response is None else response

        def fake_open(request, *args, **kwargs):
            captured["request"] = request
            captured["payload"] = json.loads(request.data.decode("utf-8"))
            return RecordingResponse(json.dumps(body).encode("utf-8"))

        # An empty KUBECONFIG unless the test names one: the ambient value is
        # not the test's input, and the shim refuses a file with no context.
        with patch.dict("os.environ", {"KUBECONFIG": "", **environ}, clear=False):
            with patch.object(credential_proxy_client, "open_broker_request", fake_open):
                with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()):
                    captured["exit_code"] = credential_proxy_client.execute(endpoint, argv)
        return captured

    def submit(self, argv, environ, endpoint=LOCAL_ENDPOINT):
        """Run the client against a stubbed proxy, returning the request body."""
        return self.send(argv, environ, endpoint)["payload"]


class TestTruncatedReplyExitsNonZero(SubmittedPayloadTestCase):
    """A cut payload is not the command's answer: the shim exits
    EXIT_OUTPUT_TRUNCATED on every reply that says `truncated`, whatever the
    command itself exited, and the stderr marker keeps the prefix the collectors
    match while adding the counts the broker gave."""

    ARGV = ["kubectl", "get", "pods", "-A", "-o", "json"]

    def run_with(self, response):
        captured = {}

        def fake_open(request, *args, **kwargs):
            return RecordingResponse(json.dumps(response).encode("utf-8"))

        # An empty KUBECONFIG: the shim then names no context and resolves no file.
        with patch.dict("os.environ", {"KUBECONFIG": ""}, clear=False):
            with patch.object(credential_proxy_client, "open_broker_request", fake_open):
                with patch("sys.stdout", new=io.StringIO()) as out, patch("sys.stderr", new=io.StringIO()) as err:
                    captured["exit_code"] = credential_proxy_client.execute(self.LOCAL_ENDPOINT, self.ARGV)
        captured["stdout"], captured["stderr"] = out.getvalue(), err.getvalue()
        return captured

    def test_a_cut_reply_exits_74_with_the_counts_on_the_marker(self):
        got = self.run_with({"exitCode": 0, "stdout": '{"items": [{"kind": "Pod"', "stderr": "",
                             "truncated": True, "bytesWritten": 8388608, "limit": 8388608})
        self.assertEqual(credential_proxy_client.EXIT_OUTPUT_TRUNCATED, got["exit_code"])
        self.assertEqual(74, got["exit_code"])
        # What was kept still reaches stdout: a caller that pages wants it.
        self.assertEqual('{"items": [{"kind": "Pod"', got["stdout"])
        self.assertIn("credential proxy output truncated at 8388608 bytes (kept 8388608 bytes of stdout; exit 74)", got["stderr"])

    def test_the_marker_keeps_its_prefix_without_counts_from_an_older_broker(self):
        got = self.run_with({"exitCode": 0, "stdout": "{", "truncated": True})
        self.assertEqual(74, got["exit_code"])
        self.assertEqual("credential proxy output truncated\n", got["stderr"])

    def test_a_failed_and_cut_command_still_reports_the_cut(self):
        # The cut is the fact that decides what the caller holds; the child's
        # own exit code is in the output it already printed.
        got = self.run_with({"exitCode": 1, "stdout": "", "stderr": "error: x\n", "truncated": True,
                             "bytesWritten": 0, "limit": 4096})
        self.assertEqual(74, got["exit_code"])
        self.assertTrue(got["stderr"].startswith("error: x\n"))

    def test_a_whole_reply_passes_the_exit_code_through(self):
        for exit_code in (0, 1, 3):
            with self.subTest(exit_code=exit_code):
                got = self.run_with({"exitCode": exit_code, "stdout": "{}", "truncated": False,
                                     "bytesWritten": 2, "limit": 8388608})
                self.assertEqual(exit_code, got["exit_code"])
                self.assertNotIn("truncated", got["stderr"])

    def test_counts_that_are_not_integers_fall_back_to_the_bare_marker(self):
        for kept, limit in (("8", None), (True, 8388608), (8388608, False)):
            with self.subTest(kept=kept, limit=limit):
                got = self.run_with({"exitCode": 0, "stdout": "", "truncated": True, "bytesWritten": kept, "limit": limit})
                self.assertEqual(74, got["exit_code"])
                self.assertEqual("credential proxy output truncated\n", got["stderr"])

    def test_a_cut_that_fell_on_stderr_alone_keeps_the_commands_exit_code(self):
        # `kubectl -v=9` from the shell logs every body to stderr; stdout is
        # whole, so the payload is the command's answer and the exit code is its.
        got = self.run_with({"exitCode": 0, "stdout": "{}", "stderr": "I0101 ...", "truncated": True,
                             "stdoutTruncated": False, "bytesWritten": 2, "limit": 8388608})
        self.assertEqual(0, got["exit_code"])
        self.assertIn("credential proxy output truncated (stderr only; stdout is complete)", got["stderr"])
        got = self.run_with({"exitCode": 3, "stdout": "", "truncated": True, "stdoutTruncated": False})
        self.assertEqual(3, got["exit_code"])

    def test_a_broker_without_the_stream_field_is_read_as_a_cut_payload(self):
        got = self.run_with({"exitCode": 0, "stdout": "{", "truncated": True, "bytesWritten": 1, "limit": 4096})
        self.assertEqual(74, got["exit_code"])


class TestKubeconfigResolution(SubmittedPayloadTestCase):
    """The pin crosses as a cluster name, because the file itself cannot.

    The broker is in another pod: a path sent from here names nothing there, or
    something else. So the shim reads `current-context` out of the file it can
    see and sends that, and the broker regenerates the kubeconfig from the name.
    """

    def setUp(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        self.pinned = write_kubeconfig(directory)

    def test_kubectl_carries_the_context_and_never_the_path(self):
        payload = self.submit(["kubectl", "get", "pods"], {"KUBECONFIG": str(self.pinned)})
        self.assertEqual(payload["kubeconfigContext"], GKE_CONTEXT)
        self.assertNotIn("kubeconfig", payload)

    def test_the_flag_is_translated_too(self):
        # kubectl prefers --kubeconfig over the environment, so a flag left as a
        # path would be the door the environment no longer is.
        payload = self.submit(
            ["kubectl", "--kubeconfig", str(self.pinned), "get", "pods"], {}
        )
        self.assertEqual(payload["argv"][2], GKE_CONTEXT)
        payload = self.submit([f"kubectl", f"--kubeconfig={self.pinned}", "get", "pods"], {})
        self.assertEqual(payload["argv"][1], f"--kubeconfig={GKE_CONTEXT}")

    def test_no_cwd_is_ever_sent(self):
        # The other path-valued field, and gone for the same reason.
        payload = self.submit(["kubectl", "get", "pods"], {})
        self.assertNotIn("cwd", payload)

    def test_absent_when_unset(self):
        payload = self.submit(["kubectl", "get", "pods"], {"KUBECONFIG": ""})
        self.assertNotIn("kubeconfigContext", payload)

    def test_trailing_newline_is_stripped(self):
        # Profile .env files routinely carry one, and an unstripped value is a
        # path that does not exist.
        payload = self.submit(
            ["kubectl", "get", "pods"], {"KUBECONFIG": str(self.pinned) + "\n"}
        )
        self.assertEqual(payload["kubeconfigContext"], GKE_CONTEXT)


class TestAnUnusablePinFailsLoudly(SubmittedPayloadTestCase):
    """The alternative is a command that quietly runs against another cluster.

    Dropping an unreadable KUBECONFIG leaves the broker falling back to its own
    default cluster, which is the failure nobody notices until it has written
    something. Each of these exits 1 without sending a request at all.
    """

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)

    def assertRefused(self, kubeconfig):
        captured = self.send(["kubectl", "get", "pods"], {"KUBECONFIG": kubeconfig})
        self.assertEqual(captured["exit_code"], 1)
        self.assertNotIn("payload", captured, "no request should have been sent")

    def test_a_missing_file(self):
        self.assertRefused(str(self.directory / "absent.yaml"))

    def test_a_kubeconfig_naming_no_context(self):
        empty = self.directory / "empty.yaml"
        empty.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
        self.assertRefused(str(empty))

    def test_a_context_that_is_not_a_gke_name(self):
        # The broker can only regenerate a kubeconfig it can name a cluster
        # from, so anything else is refused here rather than 400ed there.
        self.assertRefused(str(write_kubeconfig(self.directory, "minikube")))

    def test_a_merged_list(self):
        # kubectl would flatten two files into one view and there is no sound
        # way to regenerate a merge.
        first = write_kubeconfig(self.directory)
        self.assertRefused(f"{first}:{first}")


class TestGetCredentialsWritesTheFileOnThisSide(SubmittedPayloadTestCase):
    """The one command that authors a kubeconfig, across a pod boundary.

    gcloud runs in the broker's pod and the destination is a path in this one,
    so the flag comes off the argv, the broker returns what gcloud wrote, and
    the shim puts it where the caller asked.
    """

    ARGV = ["gcloud", "container", "clusters", "get-credentials", "ka-cluster-a"]
    GENERATED = f"apiVersion: v1\nkind: Config\ncurrent-context: {GKE_CONTEXT}\n"

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.destination = self.directory / "profiles" / "cluster-a" / "kubeconfig.yaml"

    def run_it(self, argv, environ):
        return self.send(
            argv,
            environ,
            response={"exitCode": 0, "kubeconfig": self.GENERATED},
        )

    def test_the_flag_comes_off_and_the_file_lands_here(self):
        captured = self.run_it([*self.ARGV, "--kubeconfig", str(self.destination)], {})
        self.assertNotIn("--kubeconfig", captured["payload"]["argv"])
        self.assertTrue(captured["payload"]["wantsKubeconfig"])
        self.assertEqual(self.destination.read_text(encoding="utf-8"), self.GENERATED)

    def test_the_joined_spelling_too(self):
        captured = self.run_it([*self.ARGV, f"--kubeconfig={self.destination}"], {})
        self.assertEqual(
            [token for token in captured["payload"]["argv"] if token.startswith("--kubeconfig")],
            [],
        )
        self.assertEqual(self.destination.read_text(encoding="utf-8"), self.GENERATED)

    def test_the_environment_is_the_fallback_destination(self):
        # How a Cluster Agent scaffold pins itself: no flag, just $KUBECONFIG.
        self.run_it(self.ARGV, {"KUBECONFIG": str(self.destination)})
        self.assertEqual(self.destination.read_text(encoding="utf-8"), self.GENERATED)

    def test_a_refetch_replaces_the_pin_and_leaves_nothing_staged(self):
        # The Cluster Agent's pin is read by every kubectl of that profile, so
        # it is staged and renamed like the implicit file, never truncated.
        self.destination.parent.mkdir(parents=True)
        self.destination.write_text("stale", encoding="utf-8")
        with patch.object(
            credential_proxy_client, "_replace_file", wraps=credential_proxy_client._replace_file
        ) as writer:
            captured = self.run_it(self.ARGV, {"KUBECONFIG": str(self.destination)})
        self.assertEqual(0, captured["exit_code"])
        writer.assert_called_once_with(self.destination, self.GENERATED)
        self.assertEqual(self.destination.read_text(encoding="utf-8"), self.GENERATED)
        self.assertEqual([self.destination], list(self.destination.parent.iterdir()))

    def test_an_unwritable_destination_fails_the_command(self):
        # Unlike the implicit file, the caller named this path, so not landing
        # it is a failure -- and that still holds with the staged writer.
        blocker = self.directory / "not-a-directory"
        blocker.write_text("", encoding="utf-8")
        captured = self.run_it(self.ARGV, {"KUBECONFIG": str(blocker / "kubeconfig.yaml")})
        self.assertEqual(1, captured["exit_code"])

    def test_no_destination_still_asks_for_the_file_back(self):
        # Before #1968 nothing came back, and the context-less kubectl that
        # followed read the host cluster (#1852's default) and reported a
        # seeded fixture absent.
        home = self.directory / "home"
        captured = self.run_it(self.ARGV, {"KUBECONFIG": "", "HERMES_HOME": str(home)})
        self.assertTrue(captured["payload"]["wantsKubeconfig"])


# A second GKE cluster, standing in for a seeded fleet member.
SEEDED_CONTEXT = "gke_acme-evals_us-central1-a_seeded-a"
SEEDED_KUBECONFIG = f"apiVersion: v1\nkind: Config\ncurrent-context: {SEEDED_CONTEXT}\n"
CARD = "t_0123abcd"


class ContextLessTestCase(SubmittedPayloadTestCase):
    """A shell with no KUBECONFIG, as the platform profile's is (#1968)."""

    GET_CREDENTIALS = [
        "gcloud", "container", "clusters", "get-credentials", "seeded-a",
        "--location", "us-central1-a",
    ]

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.expected_file = (
            self.home / ".kubeconfigs" / "kubeconfig_acme-evals_seeded-a_us-central1-a.yaml"
        )

    def environ(self, **extra):
        base = {"KUBECONFIG": "", "HERMES_HOME": str(self.home)}
        base.update(extra)
        return base

    @staticmethod
    def in_shell(*keys):
        """Run as though this process's ancestors were `keys`, nearest first.

        Each key is `<pid>-<start time>`; an empty list is a process with no
        shell to pin to.
        """
        return patch.object(credential_proxy_client, "_shell_keys", return_value=list(keys))

    def fetch(self, environ):
        """Run get-credentials and return (captured, stderr text)."""
        stderr = io.StringIO()
        captured = {}

        def fake_open(request, *args, **kwargs):
            captured["payload"] = json.loads(request.data.decode("utf-8"))
            body = {"exitCode": 0, "kubeconfig": SEEDED_KUBECONFIG}
            return RecordingResponse(json.dumps(body).encode("utf-8"))

        with patch.dict("os.environ", environ, clear=False):
            with patch.object(credential_proxy_client, "open_broker_request", fake_open):
                with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=stderr):
                    captured["exit_code"] = credential_proxy_client.execute(
                        self.LOCAL_ENDPOINT, list(self.GET_CREDENTIALS)
                    )
        return captured, stderr.getvalue()


class TestAContextLessGetCredentialsLandsAFile(ContextLessTestCase):
    """The minimal half: the file lands where AGENTS.md says, and the shell is told."""

    def test_the_file_lands_at_the_per_target_path(self):
        captured, _ = self.fetch(self.environ())
        self.assertEqual(0, captured["exit_code"])
        self.assertEqual(SEEDED_KUBECONFIG, self.expected_file.read_text(encoding="utf-8"))

    def test_the_path_matches_the_mcp_servers_convention(self):
        # _thread_kubeconfig_path owns the name; the two must not drift.
        target = credential_proxy_client.parse_gke_context(SEEDED_CONTEXT)
        with patch.dict("os.environ", {"HERMES_HOME": str(self.home)}, clear=False):
            path = credential_proxy_client.per_target_kubeconfig_path(target)
        self.assertEqual(self.expected_file, path)

    def test_with_no_shell_it_says_the_host_is_still_the_default_and_how_to_move(self):
        with self.in_shell():
            _, stderr = self.fetch(self.environ())
        self.assertIn("still reads the host cluster", stderr)
        self.assertIn(f"export KUBECONFIG={self.expected_file}", stderr)
        self.assertIn(f"kubectl --context={SEEDED_CONTEXT}", stderr)

    def test_in_a_shell_it_says_how_long_the_default_lasts_and_how_to_move(self):
        with self.in_shell("100-5"):
            _, stderr = self.fetch(self.environ())
        self.assertIn(f"For the rest of this command line, a kubectl that names no cluster reads {SEEDED_CONTEXT}", stderr)
        self.assertIn("Later commands read the host cluster", stderr)
        self.assertIn(f"export KUBECONFIG={self.expected_file}", stderr)
        self.assertIn(f"kubectl --context={SEEDED_CONTEXT}", stderr)

    def test_the_exported_file_then_reaches_the_cluster(self):
        # The instruction it prints has to work: the file resolves through the
        # existing KUBECONFIG path to the fetched cluster's name.
        self.fetch(self.environ())
        payload = self.submit(
            ["kubectl", "get", "clusterrolebinding"],
            self.environ(KUBECONFIG=str(self.expected_file)),
        )
        self.assertEqual(SEEDED_CONTEXT, payload["kubeconfigContext"])

    def test_an_unwritable_home_does_not_fail_the_command(self):
        # gcloud succeeded, and --context still reaches the cluster.
        blocker = self.home / "not-a-directory"
        blocker.write_text("", encoding="utf-8")
        captured, stderr = self.fetch(self.environ(HERMES_HOME=str(blocker)))
        self.assertEqual(0, captured["exit_code"])
        self.assertIn("could not write", stderr)
        self.assertIn(f"kubectl --context={SEEDED_CONTEXT}", stderr)
        self.assertNotIn("export KUBECONFIG", stderr)

    def test_an_explicit_destination_is_unchanged(self):
        destination = self.home / "mine.yaml"
        self.fetch(self.environ(KUBECONFIG=str(destination)))
        self.assertTrue(destination.is_file())
        self.assertFalse(self.expected_file.exists())

    def test_a_second_fetch_replaces_the_file_and_leaves_nothing_staged(self):
        # Staged beside the destination and renamed over it, so a reader never
        # sees it half-written, and no staging file is left behind.
        self.expected_file.parent.mkdir(parents=True)
        self.expected_file.write_text("stale", encoding="utf-8")
        self.fetch(self.environ())
        self.assertEqual(SEEDED_KUBECONFIG, self.expected_file.read_text(encoding="utf-8"))
        files = [p for p in self.expected_file.parent.iterdir() if p.is_file()]
        self.assertEqual([self.expected_file], files)


class PerTargetKubeconfigFolderOwnerTest(ContextLessTestCase):
    """A get-credentials with no destination writes its file and its shell's pin only in a
    `.kubeconfigs` that its caller owns. Root in the shell pod has the agent's home as its own
    default: a folder that root made there was one the agent could not write its file in."""

    ROOT = 0
    ANOTHER_USER = os.geteuid() + 1
    SHELL = "100-5"

    def setUp(self):
        super().setUp()
        self.folder = self.home / ".kubeconfigs"
        self.shells = self.folder / "shells"
        self.pin = self.shells / f"{self.SHELL}.context"

    @contextlib.contextmanager
    def owned_by(self, uid, *folders):
        """Report `uid` as the owner of `folders`. Only root can change a folder's owner, so the
        owner is a stand-in."""

        def with_the_owner(real):
            def stand_in(path, *args, **kwargs):
                info = real(path, *args, **kwargs)
                if not isinstance(path, (str, os.PathLike)) or Path(path) not in folders:
                    return info
                fields = list(info)
                fields[4] = uid  # index 4 of a stat result is st_uid
                return os.stat_result(fields)
            return stand_in

        with patch.object(os, "stat", with_the_owner(os.stat)), \
                patch.object(os, "lstat", with_the_owner(os.lstat)):
            self.assertEqual(uid, folders[0].stat().st_uid, "the stand-in owner is in force")
            yield

    def fetch_in_a_shell(self, **environ):
        with self.in_shell(self.SHELL):
            return self.fetch(self.environ(**environ))

    def test_no_folder_is_made_in_a_home_that_another_user_owns(self):
        with self.owned_by(self.ANOTHER_USER, self.home):
            captured, stderr = self.fetch_in_a_shell()
        self.assertEqual([], list(self.home.iterdir()))
        self.assertEqual(0, captured["exit_code"], "gcloud succeeded")
        self.assertIn(
            f"could not write {self.expected_file}: {self.home} belongs to uid {self.ANOTHER_USER}", stderr
        )
        self.assertNotIn("export KUBECONFIG", stderr)

    def test_a_refused_caller_is_told_the_explicit_way_and_not_the_context_flag(self):
        with self.owned_by(self.ANOTHER_USER, self.home):
            _, stderr = self.fetch_in_a_shell()
        self.assertIn("KUBECONFIG=<a file of your own> gcloud container clusters get-credentials", stderr)
        self.assertIn("KUBECONFIG=<the same file> kubectl", stderr)
        self.assertNotIn("--context", stderr)

    def test_no_file_and_no_pin_land_in_a_folder_that_another_user_owns(self):
        self.shells.mkdir(parents=True)
        with self.owned_by(self.ANOTHER_USER, self.home, self.folder, self.shells):
            captured, stderr = self.fetch_in_a_shell()
        self.assertEqual([self.shells], list(self.folder.iterdir()))
        self.assertEqual([], list(self.shells.iterdir()))
        self.assertEqual(0, captured["exit_code"])
        self.assertIn(f"could not write {self.expected_file}: {self.folder} belongs to uid", stderr)
        self.assertIn(f"could not record the shell's context in {self.pin}: {self.folder} belongs to uid", stderr)

    @unittest.skipIf(os.geteuid() == 0, "root is the caller, so the folder would be its own")
    def test_no_pin_lands_below_a_folder_of_root_that_has_no_shells_folder(self):
        # A `.kubeconfigs` that root made before this rule, in a home that the caller owns.
        self.folder.mkdir()
        with self.owned_by(self.ROOT, self.folder):
            captured, stderr = self.fetch_in_a_shell()
        self.assertEqual([], list(self.folder.iterdir()))
        self.assertEqual(0, captured["exit_code"])
        self.assertIn(
            f"could not record the shell's context in {self.pin}: {self.folder} belongs to uid {self.ROOT}", stderr
        )

    def test_after_a_refused_caller_the_owner_writes_its_file_and_its_pin(self):
        with self.owned_by(self.ANOTHER_USER, self.home):
            self.fetch_in_a_shell()
        _, stderr = self.fetch_in_a_shell()
        self.assertEqual(SEEDED_KUBECONFIG, self.expected_file.read_text(encoding="utf-8"))
        self.assertEqual(SEEDED_CONTEXT, self.pin.read_text(encoding="utf-8"))
        self.assertIn(f"export KUBECONFIG={self.expected_file}", stderr)

    @unittest.skipIf(os.geteuid() == 0, "root is the caller, so the home would be its own")
    def test_a_caller_whose_home_root_owns_still_gets_its_file_and_its_pin(self):
        # A session pod's home can be a mount that root made for the pod's user.
        with self.owned_by(self.ROOT, self.home):
            _, stderr = self.fetch_in_a_shell()
        self.assertEqual(SEEDED_KUBECONFIG, self.expected_file.read_text(encoding="utf-8"))
        self.assertEqual(SEEDED_CONTEXT, self.pin.read_text(encoding="utf-8"))
        self.assertIn(f"export KUBECONFIG={self.expected_file}", stderr)

    def test_a_home_that_is_missing_is_made_under_a_folder_of_the_caller(self):
        home = self.home / "profiles" / "cluster-a"
        self.fetch_in_a_shell(HERMES_HOME=str(home))
        self.assertTrue((home / ".kubeconfigs" / self.expected_file.name).is_file())

    def test_an_explicit_destination_is_written_as_before_in_a_folder_of_another_user(self):
        destination = self.home / "mine.yaml"
        with self.owned_by(self.ANOTHER_USER, self.home):
            captured, _ = self.fetch_in_a_shell(KUBECONFIG=str(destination))
        self.assertEqual(0, captured["exit_code"])
        self.assertEqual([destination], list(self.home.iterdir()))


class TestKubectlContextFlagNamesTheCluster(ContextLessTestCase):
    """`--context` used to end in "context was not found" (#1968, step 37)."""

    def test_a_gke_context_flag_is_forwarded_as_the_cluster_name(self):
        for argv in (
            ["kubectl", "get", "crb", "--context", SEEDED_CONTEXT],
            ["kubectl", f"--context={SEEDED_CONTEXT}", "get", "crb"],
        ):
            with self.subTest(argv=argv):
                payload = self.submit(argv, self.environ())
                self.assertEqual(SEEDED_CONTEXT, payload["kubeconfigContext"])
                # The flag itself stays: the generated file's one context is it.
                self.assertIn(SEEDED_CONTEXT, " ".join(payload["argv"]))

    def test_a_non_gke_context_is_left_to_kubectl(self):
        payload = self.submit(["kubectl", "--context", "minikube", "get", "pods"], self.environ())
        self.assertNotIn("kubeconfigContext", payload)

    def test_words_after_the_separator_are_not_kubectls(self):
        argv = ["kubectl", "exec", "pod/x", "--", "tool", "--context", SEEDED_CONTEXT]
        payload = self.submit(argv, self.environ())
        self.assertNotIn("kubeconfigContext", payload)

    def test_kubeconfig_keeps_precedence(self):
        # A Cluster Agent's pin is never overridden from here.
        pinned = write_kubeconfig(self.home)
        payload = self.submit(
            ["kubectl", "--context", SEEDED_CONTEXT, "get", "pods"],
            self.environ(KUBECONFIG=str(pinned)),
        )
        self.assertEqual(GKE_CONTEXT, payload["kubeconfigContext"])

    def test_gcloud_is_not_given_a_context(self):
        payload = self.submit(
            ["gcloud", "container", "clusters", "list", "--context", SEEDED_CONTEXT],
            self.environ(),
        )
        self.assertNotIn("kubeconfigContext", payload)


class TestGetCredentialsWithFlagsBetweenItsWords(ContextLessTestCase):
    """A flag between the command words is still get-credentials to the shim."""

    GET_CREDENTIALS = [
        "gcloud", "container", "clusters", "--location", "us-central1-a",
        "get-credentials", "seeded-a",
    ]

    def test_the_file_is_asked_for_and_lands(self):
        captured, _ = self.fetch(self.environ())
        self.assertEqual(0, captured["exit_code"])
        self.assertTrue(captured["payload"]["wantsKubeconfig"])
        self.assertEqual(SEEDED_KUBECONFIG, self.expected_file.read_text(encoding="utf-8"))

    def test_the_detector_reads_the_words_past_the_flags(self):
        cases = [
            (["gcloud", "container", "clusters", "get-credentials", "c"], True),
            (["gcloud", "container", "clusters", "--location=l", "get-credentials", "c"], True),
            (["gcloud", "container", "clusters", "--location", "l", "get-credentials", "c"], True),
            (["gcloud", "container", "--project=p", "clusters", "get-credentials", "c"], True),
            (["gcloud", "container", "--project", "p", "clusters", "get-credentials", "c"], True),
            (["gcloud", "--project", "p", "container", "clusters", "get-credentials", "c"], True),
            (["gcloud", "container", "--quiet", "clusters", "--zone", "l", "get-credentials", "c"], True),
            (["gcloud", "beta", "container", "clusters", "get-credentials", "c"], True),
            (["gcloud", "container", "clusters", "describe", "get-credentials"], False),
            (["gcloud", "container", "clusters", "list", "--location", "l"], False),
            (["gcloud", "container", "clusters", "get-credentials"][:3], False),
            (["kubectl", "container", "clusters", "get-credentials"], False),
            ([], False),
        ]
        for argv, want in cases:
            with self.subTest(argv=argv):
                self.assertEqual(want, credential_proxy_client.is_get_credentials(argv))


class TestTheShimAndTheBrokerAgreeOnGetCredentials(unittest.TestCase):
    """The shim's get-credentials walk reads argv as the broker's does.

    The shim can't import `command_policy` in the sandbox, so it keeps its own
    walk. This holds the two to one table of spellings, and holds the shim's
    short valued flags to the policy's, so a short valued flag added to the
    policy fails here until the shim learns it too.
    """

    GC = ["gcloud", "container", "clusters"]

    AGREED = [
        (GC + ["get-credentials", "c"], True),
        (GC + ["--location=l", "get-credentials", "c"], True),
        (GC + ["--location", "l", "get-credentials", "c"], True),
        (GC + ["--zone", "l", "get-credentials", "c"], True),
        (GC + ["-z", "l", "get-credentials", "c"], True),
        (GC + ["-z=l", "get-credentials", "c"], True),
        (["gcloud", "container", "-z", "l", "clusters", "get-credentials", "c"], True),
        (["gcloud", "-z", "l", "container", "clusters", "get-credentials", "c"], True),
        (["gcloud", "container", "--project=p", "clusters", "get-credentials", "c"], True),
        (["gcloud", "container", "--project", "p", "clusters", "get-credentials", "c"], True),
        (["gcloud", "--project", "p", "container", "clusters", "get-credentials", "c"], True),
        (["gcloud", "--project=p", "container", "clusters", "get-credentials", "c"], True),
        (["gcloud", "container", "--quiet", "clusters", "--zone", "l", "get-credentials", "c"], True),
        (["gcloud", "alpha", "container", "clusters", "get-credentials", "c"], True),
        (["gcloud", "beta", "container", "clusters", "get-credentials", "c"], True),
        (["gcloud", "beta", "container", "clusters", "-z", "l", "get-credentials", "c"], True),
        (GC + ["describe", "get-credentials"], False),
        (GC + ["list", "--location", "l"], False),
        (GC + ["-z", "l", "list"], False),
        (GC + ["describe", "c", "-z", "l"], False),
        (["gcloud", "projects", "list"], False),
        (["gcloud", "compute", "instances", "list", "--format=json"], False),
        (GC, False),
        (["kubectl", "container", "clusters", "get-credentials"], False),
        (["kubectl", "get", "pods", "-n", "default"], False),
        ([], False),
    ]

    # Known and harmless: the shim never lets a bare `--flag` take one of the
    # three command words as its value, so it reads `get-credentials` here as
    # the verb where the broker reads it as `--format`'s value. The shim asks
    # for a file the broker doesn't send, and nothing lands. (argv, shim, broker)
    KNOWN_DISAGREEMENTS = [
        (GC + ["--format", "get-credentials", "list"], True, False),
        # Malformed argv the read-only policy refuses before routing: the broker
        # can't read them and falls back to "carries the verb", the shim reads
        # them its own way. Pinned so any other disagreement fails.
        (["gcloud", "--", "container", "clusters", "get-credentials", "c"], False, True),
        (GC + ["-qz", "l", "get-credentials", "c"], False, True),
        (GC + ["--format", "-z", "get-credentials", "c"], False, True),
    ]

    def test_the_release_tracks_are_the_policys(self):
        self.assertEqual(command_policy._GCLOUD_RELEASE_TRACKS, credential_proxy_client._GCLOUD_RELEASE_TRACKS)

    def test_both_read_every_spelling_the_same(self):
        for argv, want in self.AGREED:
            with self.subTest(argv=argv):
                self.assertEqual(want, credential_proxy._is_get_credentials(argv))
                self.assertEqual(want, credential_proxy_client.is_get_credentials(argv))

    def test_the_known_disagreements_are_the_only_ones(self):
        for argv, shim, broker in self.KNOWN_DISAGREEMENTS:
            with self.subTest(argv=argv):
                self.assertEqual(shim, credential_proxy_client.is_get_credentials(argv))
                self.assertEqual(broker, credential_proxy._is_get_credentials(argv))

    def test_the_shim_knows_every_short_valued_flag_the_policy_does(self):
        policy_short = {
            flag for flag in command_policy._GCLOUD_FLAGS_WITH_VALUE
            if flag.startswith("-") and not flag.startswith("--")
        }
        self.assertEqual(policy_short, set(credential_proxy_client._GCLOUD_SHORT_FLAGS_WITH_VALUE))


class TestAShellFollowsItsOwnGetCredentials(ContextLessTestCase):
    """gcloud's "just fetched is current", for the rest of one command line only."""

    KUBECTL = ["kubectl", "get", "clusterrolebinding", "debug-binding"]

    def fetch_as(self, cluster, *keys):
        """A context-less get-credentials for `cluster`, run from `keys`."""
        context = f"gke_acme-evals_us-central1-a_{cluster}"
        kubeconfig = f"apiVersion: v1\nkind: Config\ncurrent-context: {context}\n"
        stderr = io.StringIO()

        def fake_open(request, *args, **kwargs):
            body = {"exitCode": 0, "kubeconfig": kubeconfig}
            return RecordingResponse(json.dumps(body).encode("utf-8"))

        argv = ["gcloud", "container", "clusters", "get-credentials", cluster,
                "--location", "us-central1-a"]
        # The keys are made up, so none is a live process and pruning would
        # remove the other fakes' pins; TestShellAncestry covers pruning.
        with self.in_shell(*keys), patch.dict("os.environ", self.environ(), clear=False), \
             patch.object(credential_proxy_client, "_prune_shell_contexts"):
            with patch.object(credential_proxy_client, "open_broker_request", fake_open):
                with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=stderr):
                    credential_proxy_client.execute(self.LOCAL_ENDPOINT, argv)
        return context

    def kubectl_as(self, *keys, argv=None, **extra):
        with self.in_shell(*keys):
            return self.submit(argv or list(self.KUBECTL), self.environ(**extra))

    def test_the_same_line_kubectl_reaches_the_fetched_cluster(self):
        # `get-credentials seeded-a && kubectl get crb debug-binding`, the
        # exact shape every #1838 rep ran: both are children of one shell.
        self.fetch_as("seeded-a", "100-5")
        payload = self.kubectl_as("100-5")
        self.assertEqual(SEEDED_CONTEXT, payload["kubeconfigContext"])

    def test_it_works_in_process_too(self):
        # The real ancestry, not a patched one: a fetch and a kubectl from this
        # process share a parent, as two commands of one line do.
        if not credential_proxy_client._shell_keys():
            self.skipTest("this test process was not started from a shell")
        self.fetch(self.environ())
        payload = self.submit(list(self.KUBECTL), self.environ())
        self.assertEqual(SEEDED_CONTEXT, payload["kubeconfigContext"])

    def test_the_next_command_line_reads_the_host(self):
        # A new `bash -c` per command: a later turn, a resumed card, another
        # worker. #1799: the default must not drift beyond the fetching line.
        self.fetch_as("seeded-a", "100-5")
        self.assertNotIn("kubeconfigContext", self.kubectl_as("101-9"))

    def test_a_recycled_pid_is_not_the_same_shell(self):
        self.fetch_as("seeded-a", "100-5")
        self.assertNotIn("kubeconfigContext", self.kubectl_as("100-6"))

    def test_a_kubectl_nested_below_the_shell_still_finds_it(self):
        # `$(kubectl ...)`, a pipeline stage or a subshell puts a process
        # between the fetching shell and kubectl.
        self.fetch_as("seeded-a", "100-5")
        payload = self.kubectl_as("300-7", "100-5")
        self.assertEqual(SEEDED_CONTEXT, payload["kubeconfigContext"])

    def test_parallel_subshells_each_keep_their_own(self):
        # `(get-credentials a && kubectl) & (get-credentials b && kubectl) &`:
        # each fetch pins its own subshell, so neither moves the other's.
        a = self.fetch_as("seeded-a", "201-1", "100-5")
        b = self.fetch_as("seeded-b", "202-1", "100-5")
        self.assertEqual(a, self.kubectl_as("201-1", "100-5")["kubeconfigContext"])
        self.assertEqual(b, self.kubectl_as("202-1", "100-5")["kubeconfigContext"])
        # And the parent shell, which fetched nothing, still reads the host.
        self.assertNotIn("kubeconfigContext", self.kubectl_as("100-5"))

    def test_the_nearest_pin_wins(self):
        outer = self.fetch_as("seeded-a", "100-5")
        inner = self.fetch_as("seeded-b", "201-1", "100-5")
        self.assertEqual(inner, self.kubectl_as("201-1", "100-5")["kubeconfigContext"])
        self.assertEqual(outer, self.kubectl_as("100-5")["kubeconfigContext"])

    def test_a_second_fetch_in_the_same_line_moves_it(self):
        self.fetch_as("seeded-a", "100-5")
        b = self.fetch_as("seeded-b", "100-5")
        self.assertEqual(b, self.kubectl_as("100-5")["kubeconfigContext"])

    def test_no_shell_means_no_pin_is_written(self):
        self.fetch_as("seeded-a")
        self.assertFalse((self.home / ".kubeconfigs" / "shells").exists())

    def test_an_explicit_context_beats_the_pin(self):
        self.fetch_as("seeded-a", "100-5")
        payload = self.kubectl_as("100-5", argv=["kubectl", "--context", GKE_CONTEXT, "get", "pods"])
        self.assertEqual(GKE_CONTEXT, payload["kubeconfigContext"])

    def test_kubeconfig_beats_the_pin(self):
        self.fetch_as("seeded-a", "100-5")
        pinned = write_kubeconfig(self.home)
        payload = self.kubectl_as("100-5", KUBECONFIG=str(pinned))
        self.assertEqual(GKE_CONTEXT, payload["kubeconfigContext"])

    def test_a_kubeconfig_after_the_separator_is_the_remote_commands(self):
        # `kubectl exec pod -- tool --kubeconfig f` names no kubeconfig of
        # kubectl's: it neither unpins the shell nor is read from this pod.
        self.fetch_as("seeded-a", "100-5")
        remote = "/nowhere/remote.yaml"
        with self.in_shell("100-5"):
            captured = self.send(
                ["kubectl", "exec", "pod/x", "--", "tool", "--kubeconfig", remote],
                self.environ(),
            )
        self.assertEqual(0, captured["exit_code"])
        self.assertEqual(SEEDED_CONTEXT, captured["payload"]["kubeconfigContext"])
        self.assertEqual(remote, captured["payload"]["argv"][-1])

    def test_an_explicit_destination_records_no_pin(self):
        # gcloud leaves the default kubeconfig alone when told to write
        # elsewhere, and so does this.
        destination = self.home / "mine.yaml"
        with self.in_shell("100-5"):
            self.fetch(self.environ(KUBECONFIG=str(destination)))
        self.assertNotIn("kubeconfigContext", self.kubectl_as("100-5"))

    def test_a_pin_that_is_not_a_gke_name_is_ignored(self):
        # The file is the agent's to write; it only ever crosses as a name the
        # grammar accepts.
        shells = self.home / ".kubeconfigs" / "shells"
        shells.mkdir(parents=True)
        for content in ("minikube", "gke_../x_y_z", SEEDED_CONTEXT + "x" * 600):
            with self.subTest(content=content[:20]):
                (shells / "100-5.context").write_text(content, encoding="utf-8")
                self.assertNotIn("kubeconfigContext", self.kubectl_as("100-5"))


class TestShellAncestry(unittest.TestCase):
    """Reading /proc: the key, the walk, and pruning pins of exited shells."""

    def setUp(self):
        self.proc = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.proc, ignore_errors=True)
        patcher = patch.object(credential_proxy_client, "PROC_ROOT", self.proc)
        patcher.start()
        self.addCleanup(patcher.stop)

    def process(self, pid, ppid, start, comm="bash"):
        # Fields 3..22 of /proc/<pid>/stat: state, ppid, then 17 others, then
        # the start time; the values between do not matter here.
        fields = ["S", str(ppid)] + ["0"] * 17 + [str(start), "0"]
        (self.proc / str(pid)).mkdir()
        (self.proc / str(pid) / "stat").write_text(f"{pid} ({comm}) {' '.join(fields)}\n")

    def test_the_walk_is_nearest_first_and_stops_at_init(self):
        self.process(300, 200, 33)
        self.process(200, 100, 22)
        self.process(100, 1, 11)
        with patch.object(credential_proxy_client.os, "getppid", return_value=300):
            keys = credential_proxy_client._shell_keys()
        self.assertEqual(["300-33", "200-22", "100-11"], keys)

    def test_a_command_name_with_spaces_and_parentheses_is_parsed(self):
        self.process(300, 1, 44, comm="odd) (name x")
        self.assertEqual((1, "44", "odd) (name x"), credential_proxy_client._process_stat(300))

    def test_the_walk_keys_shells_and_steps_over_everything_else(self):
        # `get-credentials x && timeout 30 kubectl ...`: kubectl's parent is
        # timeout, and the line's shell is above it; sshd is never a key.
        self.process(300, 200, 33, comm="timeout")
        self.process(200, 100, 22)
        self.process(100, 1, 11, comm="sshd")
        with patch.object(credential_proxy_client.os, "getppid", return_value=300):
            self.assertEqual(["200-22"], credential_proxy_client._shell_keys())
        with patch.object(credential_proxy_client.os, "getppid", return_value=100):
            self.assertEqual([], credential_proxy_client._shell_keys())

    def test_a_pin_named_for_a_process_that_is_not_a_shell_is_not_read(self):
        # sshd outlives every command line on a ControlMaster connection; a
        # file keyed on it must not become every later command's default.
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        shells = home / ".kubeconfigs" / "shells"
        shells.mkdir(parents=True)
        (shells / "100-11.context").write_text(SEEDED_CONTEXT)
        self.process(300, 200, 33, comm="kubectl")
        self.process(200, 100, 22)
        self.process(100, 1, 11, comm="sshd")
        with patch.dict("os.environ", {"HERMES_HOME": str(home)}, clear=False), \
             patch.object(credential_proxy_client.os, "getpid", return_value=300), \
             patch.object(credential_proxy_client.os, "getppid", return_value=200):
            self.assertIsNone(credential_proxy_client.shell_context())

    def _pinned_shell(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        shells = home / ".kubeconfigs" / "shells"
        shells.mkdir(parents=True)
        self.process(300, 200, 33, comm="kubectl")
        self.process(200, 1, 22)
        env = patch.dict("os.environ", {"HERMES_HOME": str(home)}, clear=False)
        pid = patch.object(credential_proxy_client.os, "getpid", return_value=300)
        ppid = patch.object(credential_proxy_client.os, "getppid", return_value=200)
        return shells / "200-22.context", env, pid, ppid

    def test_a_pin_another_uid_owns_is_not_read(self):
        # hermes runs with HERMES_HOME=/opt/data, which the agent owns: a pin
        # the agent planted under a hermes shell's key must not steer it.
        path, env, pid, ppid = self._pinned_shell()
        path.write_text(SEEDED_CONTEXT)
        with env, pid, ppid:
            self.assertEqual(SEEDED_CONTEXT, credential_proxy_client.shell_context())
            with patch.object(credential_proxy_client.os, "geteuid", return_value=os.geteuid() + 1):
                self.assertIsNone(credential_proxy_client.shell_context())

    def test_a_symlinked_or_hard_linked_pin_is_not_read(self):
        path, env, pid, ppid = self._pinned_shell()
        target = path.parent / "elsewhere"
        target.write_text(SEEDED_CONTEXT)
        path.symlink_to(target)
        with env, pid, ppid:
            self.assertIsNone(credential_proxy_client.shell_context())
            path.unlink()
            os.link(target, path)
            self.assertIsNone(credential_proxy_client.shell_context())
            path.unlink()
            path.write_text(SEEDED_CONTEXT)
            self.assertEqual(SEEDED_CONTEXT, credential_proxy_client.shell_context())

    def test_a_fifo_pin_is_refused_without_blocking(self):
        import threading

        path, env, pid, ppid = self._pinned_shell()
        os.mkfifo(path)
        result = []
        with env, pid, ppid:
            reader = threading.Thread(
                target=lambda: result.append(credential_proxy_client.shell_context()), daemon=True
            )
            reader.start()
            reader.join(timeout=5)
        self.assertFalse(reader.is_alive(), "shell_context() blocked opening a FIFO")
        self.assertEqual([None], result)

    def test_an_execd_kubectl_reads_its_own_key_first(self):
        # `get-credentials x ; kubectl` -- bash execs the last command, so the
        # kubectl is the process the pin was recorded under.
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        (home / ".kubeconfigs" / "shells").mkdir(parents=True)
        (home / ".kubeconfigs" / "shells" / "300-33.context").write_text(SEEDED_CONTEXT)
        self.process(300, 200, 33, comm="python3")
        self.process(200, 1, 22, comm="sshd")
        with patch.dict("os.environ", {"HERMES_HOME": str(home)}, clear=False), \
             patch.object(credential_proxy_client.os, "getpid", return_value=300), \
             patch.object(credential_proxy_client.os, "getppid", return_value=200):
            self.assertEqual(SEEDED_CONTEXT, credential_proxy_client.shell_context())

    def test_an_exited_process_has_no_key(self):
        self.assertIsNone(credential_proxy_client._process_stat(999))
        with patch.object(credential_proxy_client.os, "getppid", return_value=999):
            self.assertEqual([], credential_proxy_client._shell_keys())

    def test_the_walk_is_bounded(self):
        # A cycle cannot happen in a real process table; the bound holds anyway.
        self.process(300, 300, 1)
        with patch.object(credential_proxy_client.os, "getppid", return_value=300):
            keys = credential_proxy_client._shell_keys()
        self.assertEqual(credential_proxy_client.MAX_SHELL_ANCESTORS, len(keys))

    def test_recording_prunes_the_pins_of_exited_shells(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        shells = home / ".kubeconfigs" / "shells"
        shells.mkdir(parents=True)
        self.process(300, 1, 33)  # this command's shell
        self.process(400, 1, 44)  # another live shell
        self.process(500, 1, 56)  # pid 500 was recycled since its pin
        for name in ("400-44.context", "500-55.context", "600-66.context", "notes.txt"):
            (shells / name).write_text(SEEDED_CONTEXT, encoding="utf-8")
        with patch.dict("os.environ", {"HERMES_HOME": str(home)}, clear=False), \
             patch.object(credential_proxy_client.os, "getppid", return_value=300):
            self.assertTrue(credential_proxy_client.record_shell_context(SEEDED_CONTEXT))
        self.assertEqual(
            ["300-33.context", "400-44.context", "notes.txt"],
            sorted(p.name for p in shells.iterdir()),
        )


class TestClusterTargetRecord(unittest.TestCase):
    """`ClusterTarget` keeps the frozen dataclass's behaviour it replaced (#5578)."""

    def test_it_is_an_immutable_value(self):
        import copy
        import pickle

        target = credential_proxy_client.ClusterTarget("proj-a", "us-central1", "cluster-a")
        same = credential_proxy_client.ClusterTarget(cluster="cluster-a", project="proj-a", location="us-central1")
        self.assertEqual(target, same)
        self.assertEqual(hash(target), hash(same))
        self.assertEqual(1, len({target, same}))
        self.assertNotEqual(target, credential_proxy_client.ClusterTarget("proj-a", "us-central1", "cluster-b"))
        self.assertNotEqual(target, ("proj-a", "us-central1", "cluster-a"))
        self.assertEqual(
            "ClusterTarget(project='proj-a', location='us-central1', cluster='cluster-a')", repr(target)
        )
        self.assertEqual("gke_proj-a_us-central1_cluster-a", target.context_name)
        for name in ("project", "context_name", "other"):
            with self.subTest(name=name), self.assertRaises(AttributeError):
                setattr(target, name, "x")
        with self.assertRaises(AttributeError):
            del target.project
        for clone in (copy.copy(target), copy.deepcopy(target), pickle.loads(pickle.dumps(target))):
            self.assertEqual(target, clone)
        with self.assertRaises(TypeError):
            credential_proxy_client.ClusterTarget("proj-a", "us-central1")


class TestContextGrammar(unittest.TestCase):
    """The grammar both sides hold the name to, tested where it now lives."""

    def test_a_gke_context_round_trips(self):
        target = credential_proxy_client.parse_gke_context(GKE_CONTEXT)
        self.assertEqual(target.project, "acme-prod")
        self.assertEqual(target.location, "us-central1")
        self.assertEqual(target.cluster, "ka-cluster-a")
        self.assertEqual(target.context_name, GKE_CONTEXT)

    def test_anything_else_is_refused(self):
        for context in (
            "minikube",
            "gke_only_three",
            "gke_proj_us-central1_cluster\nevil",
            "gke_Proj_us-central1_cluster",
            "gke__us-central1_cluster",
            "gke_../etc_us-central1_cluster",
        ):
            with self.subTest(context=context):
                self.assertIsNone(credential_proxy_client.parse_gke_context(context))


class StdinGateTest(unittest.TestCase):
    """`-f -` has never worked in any topology. These bind the narrow fix."""

    def test_recognises_an_explicit_request_for_stdin(self):
        for argv in (
            ["kubectl", "apply", "-f", "-"],
            ["kubectl", "apply", "--filename", "-"],
            ["kubectl", "apply", "--filename=-"],
            ["kubectl", "patch", "deploy/x", "--patch-file", "-"],
        ):
            with self.subTest(argv=argv):
                self.assertTrue(credential_proxy_client.reads_stdin(argv))

    def test_leaves_every_other_argv_alone(self):
        """The MCP protocol-stream hazard is why this list stays short."""
        for argv in (
            ["kubectl", "get", "ns"],
            ["kubectl", "apply", "-f", "manifest.yaml"],
            ["gh", "pr", "list"],
            ["git", "log", "-"],
            ["kubectl", "logs", "-f", "pod/x"],
            ["gh", "pr", "create", "--body", "-"],
            # gh's flag, gone with its shim.
            ["gh", "pr", "create", "--body-file", "-"],
        ):
            with self.subTest(argv=argv):
                self.assertFalse(credential_proxy_client.reads_stdin(argv))

    def test_a_terminal_on_fd_zero_is_not_read(self):
        """Otherwise an interactive `-f -` hangs and reads as the proxy being down."""

        class Tty(io.StringIO):
            def isatty(self):
                return True

        with patch.object(sys, "stdin", Tty("ignored")):
            self.assertIsNone(
                credential_proxy_client.read_stdin_if_requested(
                    ["kubectl", "apply", "-f", "-"]
                )
            )

    def test_a_pipe_on_fd_zero_is_forwarded(self):
        with patch.object(sys, "stdin", io.StringIO("kind: ConfigMap\n")):
            self.assertEqual(
                credential_proxy_client.read_stdin_if_requested(
                    ["kubectl", "apply", "-f", "-"]
                ),
                "kind: ConfigMap\n",
            )

    def test_stdin_reaches_the_request_body(self):
        captured = {}

        def fake_open(request, *args, **kwargs):
            captured["body"] = json.loads(request.data)
            return RecordingResponse(json.dumps({"exitCode": 0}).encode())

        with patch.dict("os.environ", {"KUBECONFIG": ""}, clear=False), \
                patch.object(credential_proxy_client, "open_broker_request", fake_open):
            credential_proxy_client.execute(
                "http://127.0.0.1:8765", ["kubectl", "apply", "-f", "-"], stdin="kind: X\n"
            )
        self.assertEqual(captured["body"]["stdin"], "kind: X\n")


class BodyThatDrops(io.BytesIO):
    """A refusal body whose connection closes while it is read."""

    def read(self, *args):
        raise http.client.IncompleteRead(b"")


class VcsCallErrorTest(unittest.TestCase):
    """`vcs_call` hands a refusal through whole, and tells "not built" from "no"."""

    endpoint = "http://127.0.0.1:8765"

    @staticmethod
    def _refuse(status, answer):
        def refuse(request, *args, **kwargs):
            raise urllib.error.HTTPError(
                request.full_url, status, "refused", {}, io.BytesIO(json.dumps(answer).encode())
            )

        return patch.object(credential_proxy_client, "open_broker_request", refuse)

    def test_a_refusal_carries_the_brokers_answer_through(self):
        answer = {"error": "the base branch moved", "code": "BASE_MOVED", "paths": ["manifests/app.yaml"]}
        with self._refuse(409, answer), self.assertRaises(credential_proxy_client.WorkspaceRequestError) as caught:
            credential_proxy_client.vcs_call(self.endpoint, "publish", {})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.payload, answer)
        self.assertEqual(str(caught.exception), "the base branch moved")

    def test_a_broker_without_version_control_is_distinguishable_from_a_refusal(self):
        with self._refuse(404, {"error": "not available", "code": "VCS_UNAVAILABLE"}):
            with self.assertRaises(credential_proxy_client.WorkspaceUnavailable):
                credential_proxy_client.vcs_call(self.endpoint, "snapshot", {})

    def _held_refusal(self, status, stream):
        """An HTTPError the test keeps hold of. Held, it is not collected, so a body
        that reads as closed was closed by `vcs_call` and not by the interpreter."""
        error = urllib.error.HTTPError(self.endpoint + "/v1/vcs/publish", status, "refused", {}, stream)
        self.addCleanup(error.close)
        return error

    def test_the_refusal_is_closed_once_its_body_is_read_on_every_way_out(self):
        cases = (
            ("a refusal", 409, io.BytesIO(b'{"error": "the base branch moved", "code": "BASE_MOVED"}'),
             credential_proxy_client.WorkspaceRequestError),
            ("no version control", 404, io.BytesIO(b'{"error": "not available", "code": "VCS_UNAVAILABLE"}'),
             credential_proxy_client.WorkspaceUnavailable),
            ("a body that is not JSON", 502, io.BytesIO(b"<html>bad gateway</html>"),
             credential_proxy_client.WorkspaceRequestError),
            ("a body that drops", 500, BodyThatDrops(), credential_proxy_client.BrokerDisconnected),
        )
        for name, status, stream, raised in cases:
            with self.subTest(name):
                error = self._held_refusal(status, stream)
                with patch.object(credential_proxy_client, "open_broker_request", side_effect=error):
                    with self.assertRaises(raised) as caught:
                        credential_proxy_client.vcs_call(self.endpoint, "publish", {})
                self.assertTrue(stream.closed, "vcs_call left the refusal open")
                if raised is credential_proxy_client.WorkspaceRequestError:
                    # The status is read off the error after the close.
                    self.assertEqual(caught.exception.status, status)

    # -- admission refusals are sent again (#6247) ---------------------------

    def _replies(self, *replies):
        """open_broker_request answering each reply in turn: an (status, body, headers)
        refusal, or a dict for a 200."""
        calls = []

        def answer(request, *args, **kwargs):
            reply = replies[len(calls)]
            calls.append(request)
            if isinstance(reply, dict):
                return contextlib.nullcontext(io.BytesIO(json.dumps(reply).encode()))
            status, body, headers = reply
            raise urllib.error.HTTPError(request.full_url, status, "refused", headers, io.BytesIO(body))

        return calls, patch.object(credential_proxy_client, "open_broker_request", answer)

    @staticmethod
    def _busy(bound, before_admission=True):
        answer = {"error": "busy", "code": credential_proxy_client.BUSY_CODE, "bound": bound}
        if before_admission:
            answer["before_admission"] = True
        return json.dumps(answer).encode()

    def _call(self, verb="proposal-create"):
        sleeps = []
        clock = iter(range(0, 10_000, 1))
        result = credential_proxy_client.vcs_call(
            self.endpoint, verb, {"repository": "r"},
            sleep_fn=sleeps.append, clock=lambda: next(clock), rng=random.Random(0),
        )
        return result, sleeps

    def test_a_profile_cap_refusal_is_sent_again(self):
        calls, opener = self._replies((503, self._busy("profile"), {}), {"proposal": {"number": 3}})
        with opener, patch("sys.stderr", new_callable=io.StringIO) as err:
            result, sleeps = self._call()
        self.assertEqual({"proposal": {"number": 3}}, result)
        self.assertEqual(2, len(calls))
        self.assertEqual(1, len(sleeps))
        self.assertIn("retrying in", err.getvalue())

    def test_every_retryable_admission_refusal_is_sent_again(self):
        cases = {
            "the slot cap": (503, self._busy("slot"), {}),
            "the background cap": (503, self._busy("background"), {}),
            "draining": (503, self._busy("draining"), {}),
            "memory pressure": (
                429,
                b'{"error": "pressure", "code": "CREDENTIAL_PROXY_RESOURCE_PRESSURE", "before_admission": true}',
                {},
            ),
            "an Envoy overload 503": (503, b"overloaded", {credential_proxy_client.ENVOY_OVERLOADED_HEADER: "true"}),
        }
        for name, refusal in cases.items():
            with self.subTest(name):
                calls, opener = self._replies(refusal, {"ok": True})
                with opener, patch("sys.stderr", new_callable=io.StringIO):
                    result, sleeps = self._call()
                self.assertEqual({"ok": True}, result)
                self.assertEqual(2, len(calls))

    def test_a_refusal_that_may_have_run_or_is_the_callers_own_is_not_sent_again(self):
        cases = {
            "the session cap": (503, self._busy("session"), {}),
            "a bare non-JSON 503": (503, b"upstream reset", {}),
            "a conflict": (409, b'{"error": "the base branch moved", "code": "BASE_MOVED"}', {}),
            "a permit refusal": (403, b'{"error": "no permit", "code": "CALLER_PERMIT_REQUIRED"}', {}),
            # A write that reached the forge and then failed is never sent again.
            "a git failure after the push": (502, b'{"error": "vcs publish failed", "code": "GIT_FAILED"}', {}),
            "the forge's own rate limit": (429, b'{"error": "rate limited", "code": "FORGE_RATE_LIMITED"}', {}),
            "the forge unavailable": (503, b'{"error": "forge down", "code": "FORGE_UNAVAILABLE"}', {}),
            "a busy answer from inside the route": (503, self._busy("budget", before_admission=False), {}),
            "memory pressure not marked as before admission": (
                429, b'{"error": "pressure", "code": "CREDENTIAL_PROXY_RESOURCE_PRESSURE"}', {},
            ),
        }
        for name, refusal in cases.items():
            with self.subTest(name):
                calls, opener = self._replies(refusal, {"ok": True})
                with opener, self.assertRaises(credential_proxy_client.WorkspaceRequestError) as caught:
                    self._call()
                self.assertEqual(1, len(calls))
                self.assertEqual(refusal[0], caught.exception.status)

    def test_the_last_admission_refusal_is_raised_once_the_retries_are_spent(self):
        busy = (503, self._busy("profile"), {})
        calls, opener = self._replies(*([busy] * 10))
        with opener, patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(credential_proxy_client.WorkspaceRequestError) as caught:
                self._call()
        self.assertEqual(503, caught.exception.status)
        self.assertEqual("profile", caught.exception.payload["bound"])
        self.assertLessEqual(len(calls), credential_proxy_client.CREDENTIAL_PROXY_CLIENT_MAX_RETRIES + 1)
        self.assertGreater(len(calls), 1)
        self.assertIn("credential proxy throttled", err.getvalue())

    def test_a_refusal_whose_json_body_is_not_an_object_is_the_status_alone(self):
        # Valid JSON, but no refusal document: something between the client and
        # the broker answered. The caller gets the same error as for a body
        # that is not JSON, and the refusal is closed.
        for body in (b"[]", b'"busy"', b"503", b"true", b"null"):
            for status in (404, 502):
                with self.subTest(body=body, status=status):
                    stream = io.BytesIO(body)
                    error = self._held_refusal(status, stream)
                    with patch.object(credential_proxy_client, "open_broker_request", side_effect=error):
                        with self.assertRaises(credential_proxy_client.WorkspaceRequestError) as caught:
                            credential_proxy_client.vcs_call(self.endpoint, "publish", {})
                    self.assertEqual(caught.exception.status, status)
                    self.assertEqual(caught.exception.payload, {"error": f"HTTP {status}"})
                    self.assertTrue(stream.closed, "vcs_call left the refusal open")

    # No token file: the call sends no header, whatever the shell exports.
    _no_token_file = patch.dict("os.environ", {"CREDENTIAL_PROXY_TOKEN_FILE": ""})

    @staticmethod
    def _answer(body):
        """A 2xx reply with `body`."""

        def answer(request, *args, **kwargs):
            return io.BytesIO(body)

        return patch.object(credential_proxy_client, "open_broker_request", answer)

    def test_a_2xx_answer_whose_json_body_is_not_an_object_is_a_value_error(self):
        # Valid JSON of another type, from something between the client and the
        # broker, or a broker fault. Every consumer reads the answer as an
        # object. A ValueError is what a 2xx body that does not parse leaves
        # as, and `vcs_client.call` has an arm for it.
        # Each type that `json.load` gives, apart from an object.
        bodies = (
            (b"[]", "list"), (b'"busy"', "str"), (b"503", "int"), (b"1.5", "float"), (b"true", "bool"),
            (b"null", "NoneType"),
        )
        for body, type_name in bodies:
            with self.subTest(body=body):
                with self._no_token_file, self._answer(body), self.assertRaises(ValueError) as caught:
                    credential_proxy_client.vcs_call(self.endpoint, "capabilities", {})
                # The type's name, and nothing of the body.
                self.assertIn(type_name, str(caught.exception))
                for content in ("busy", "503", "1.5"):
                    self.assertNotIn(content, str(caught.exception))

    # `json.load` raises RecursionError for a body nested very deep. The depth
    # where it stops depends on the Python version, so the tests give the
    # parser's error directly.
    _too_deep_for_the_parser = patch.object(
        credential_proxy_client.json, "load", side_effect=RecursionError("maximum recursion depth exceeded")
    )

    def test_a_2xx_answer_nested_too_deep_for_the_parser_is_a_value_error(self):
        with self._no_token_file, self._answer(b"[]"), self._too_deep_for_the_parser:
            with self.assertRaises(ValueError) as caught:
                credential_proxy_client.vcs_call(self.endpoint, "capabilities", {})
        self.assertIsInstance(caught.exception.__cause__, RecursionError)

    # The three tests below hold the clause for a 2xx body nested too deep to RecursionError.

    def test_a_2xx_body_that_is_not_json_keeps_the_error_of_the_parser(self):
        with self._no_token_file, self._answer(b"<html>busy</html>"), self.assertRaises(json.JSONDecodeError):
            credential_proxy_client.vcs_call(self.endpoint, "capabilities", {})

    def test_a_2xx_body_that_breaks_while_it_is_read_is_a_dropped_connection(self):
        for fault in (http.client.IncompleteRead(b"{"), ConnectionResetError("reset by peer")):

            class Breaks(io.BytesIO):
                def read(self, *args, fault=fault):
                    raise fault

            def answer(request, *args, **kwargs):
                return Breaks()

            with self.subTest(fault=type(fault).__name__), self._no_token_file:
                with patch.object(credential_proxy_client, "open_broker_request", answer):
                    with self.assertRaises(credential_proxy_client.BrokerDisconnected) as caught:
                        credential_proxy_client.vcs_call(self.endpoint, "capabilities", {})
                self.assertIs(caught.exception.__cause__, fault)

    def test_a_fault_of_the_2xx_parse_of_another_type_gets_out(self):
        """RecursionError is a RuntimeError: the parent type is not taken. The refusal's parse takes
        TypeError; this one does not."""
        for fault in (RuntimeError("another fault of the parser"), TypeError("another fault of the parser")):
            body = io.BytesIO(b"{}")
            with self.subTest(fault=type(fault).__name__), self._no_token_file:
                with patch.object(credential_proxy_client, "open_broker_request", lambda request: body):
                    with a_parser_fault_for(body, fault), self.assertRaises(type(fault)) as caught:
                        credential_proxy_client.vcs_call(self.endpoint, "capabilities", {})
                self.assertIs(caught.exception, fault)

    def test_a_fault_of_the_refusal_parse_of_the_parent_type_gets_out_and_the_refusal_is_closed(self):
        """The clause for a refusal body nested too deep names RecursionError, and not its parent RuntimeError."""
        stream = io.BytesIO(b"{}")
        error = self._held_refusal(502, stream)
        fault = RuntimeError("another fault of the parser")
        with patch.object(credential_proxy_client, "open_broker_request", side_effect=error), a_parser_fault_for(error, fault):
            with self.assertRaises(RuntimeError) as caught:
                credential_proxy_client.vcs_call(self.endpoint, "publish", {})
        self.assertIs(caught.exception, fault)
        self.assertTrue(stream.closed, "vcs_call left the refusal open")

    def test_a_refusal_nested_too_deep_for_the_parser_is_the_status_alone(self):
        for status in (404, 502):
            with self.subTest(status=status):
                stream = io.BytesIO(b"[]")
                error = self._held_refusal(status, stream)
                with patch.object(credential_proxy_client, "open_broker_request", side_effect=error), \
                        self._too_deep_for_the_parser:
                    with self.assertRaises(credential_proxy_client.WorkspaceRequestError) as caught:
                        credential_proxy_client.vcs_call(self.endpoint, "publish", {})
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(caught.exception.payload, {"error": f"HTTP {status}"})
                self.assertTrue(stream.closed, "vcs_call left the refusal open")

    @staticmethod
    def _nested_lists(levels):
        """The JSON text of `levels` lists, one inside the other."""
        return b"[" * levels + b"]" * levels

    def test_a_2xx_answer_nested_deeper_than_the_bound_is_the_too_deep_error(self):
        bound = credential_proxy_client.MAX_VCS_BODY_DEPTH
        # The answer object is one level; its `entries` hold the rest.
        with self._no_token_file, self._answer(b'{"entries": %s}' % self._nested_lists(bound - 1)):
            answer = credential_proxy_client.vcs_call(self.endpoint, "capabilities", {})
        self.assertFalse(credential_proxy_client.nests_deeper_than(answer, bound))
        self.assertTrue(credential_proxy_client.nests_deeper_than(answer, bound - 1))
        for levels in (bound, 4 * bound):
            body = b'{"entries": %s}' % self._nested_lists(levels)
            with self.subTest(levels=levels), self._no_token_file, self._answer(body):
                with self.assertRaises(credential_proxy_client.VcsAnswerTooDeep) as caught:
                    credential_proxy_client.vcs_call(self.endpoint, "capabilities", {})
                # A ValueError, as for a body that is not JSON, and nothing of the body.
                self.assertIsInstance(caught.exception, ValueError)
                self.assertNotIn("[", str(caught.exception))

    def _refused_with(self, status, body):
        stream = io.BytesIO(body)
        error = self._held_refusal(status, stream)
        with patch.object(credential_proxy_client, "open_broker_request", side_effect=error):
            with self.assertRaises(credential_proxy_client.WorkspaceRequestError) as caught:
                credential_proxy_client.vcs_call(self.endpoint, "publish", {})
        self.assertTrue(stream.closed, "vcs_call left the refusal open")
        return caught.exception

    LEFT_OUT = "left out: nested too deep to read"

    def test_a_refusal_nested_deeper_than_the_bound_keeps_its_keys_and_a_text_takes_each_part_that_is_too_deep(self):
        """The refusal object is one level; a value has the rest. The caller still reads the code."""
        bound = credential_proxy_client.MAX_VCS_BODY_DEPTH
        at_the_bound, too_deep = self._nested_lists(bound - 1), self._nested_lists(bound)

        kept = self._refused_with(409, b'{"error": "the base branch moved", "code": "BASE_MOVED", "detail": %s}' % at_the_bound)
        self.assertTrue(kept.payload["detail"] == json.loads(at_the_bound))

        # The deepest value that passes stays beside one that is too deep.
        mixed = self._refused_with(409, b'{"error": "moved", "detail": %s, "more": %s}' % (at_the_bound, too_deep))
        self.assertTrue(mixed.payload["detail"] == json.loads(at_the_bound))
        self.assertEqual((mixed.payload["error"], mixed.payload["more"]), ("moved", self.LEFT_OUT))
        self.assertFalse(credential_proxy_client.nests_deeper_than(mixed.payload, bound))

        for status, code, part in ((409, "BASE_MOVED", "detail"), (404, "FORGE_NOT_FOUND", "detail"), (429, "FORGE_RATE_LIMITED", "entries")):
            with self.subTest(code=code):
                body = b'{"error": "the forge refused", "code": "%s", "%s": %s}' % (code.encode(), part.encode(), too_deep)
                refused = self._refused_with(status, body)
                self.assertEqual(refused.payload, {"error": "the forge refused", "code": code, part: self.LEFT_OUT})
                self.assertEqual(refused.json_body, refused.payload)
                self.assertEqual(str(refused), "the forge refused")

        # A list that is within the bound stays beside a part that is too deep.
        refused = self._refused_with(
            413,
            b'{"error": "too large", "code": "SNAPSHOT_TOO_LARGE", "entries": [{"path": "a", "bytes": 9}], "ceiling": 5, "detail": %s}'
            % too_deep,
        )
        self.assertEqual(
            refused.payload,
            {
                "error": "too large", "code": "SNAPSHOT_TOO_LARGE", "entries": [{"path": "a", "bytes": 9}], "ceiling": 5,
                "detail": self.LEFT_OUT,
            },
        )

        # An `error` that is too deep becomes the status; a refusal with no `error` gets none.
        refused = self._refused_with(422, b'{"error": %s, "code": "FORGE_REJECTED", "detail": "a title is needed"}' % too_deep)
        self.assertEqual(refused.payload, {"error": "HTTP 422", "code": "FORGE_REJECTED", "detail": "a title is needed"})
        refused = self._refused_with(403, b'{"message": "blocked", "rule": %s}' % too_deep)
        self.assertEqual(refused.payload, {"message": "blocked", "rule": self.LEFT_OUT})

        # No version control on the broker is still read from the code.
        stream = io.BytesIO(b'{"error": "not available", "code": "VCS_UNAVAILABLE", "detail": %s}' % too_deep)
        error = self._held_refusal(404, stream)
        with patch.object(credential_proxy_client, "open_broker_request", side_effect=error):
            with self.assertRaises(credential_proxy_client.WorkspaceUnavailable):
                credential_proxy_client.vcs_call(self.endpoint, "publish", {})

    def test_a_busy_refusal_with_a_part_that_is_too_deep_is_sent_again_and_its_text_is_kept(self):
        """A refusal that says it came before admission ran nothing; a `detail` that is too deep does not change that."""
        bound = credential_proxy_client.MAX_VCS_BODY_DEPTH
        for levels in (bound - 1, bound, 4 * bound):
            # The refusal object is one level; its `detail` holds the rest.
            busy = self._busy("profile")[:-1] + b', "detail": ' + self._nested_lists(levels) + b"}"
            calls, opener = self._replies((503, busy, {}), {"proposal": {"number": 3}})
            with self.subTest(levels=levels), opener, patch("sys.stderr", new_callable=io.StringIO) as err:
                result, _ = self._call()
                self.assertEqual({"proposal": {"number": 3}}, result)
                self.assertEqual(2, len(calls))
                # The broker's own text is in the line, and nothing of the deep part.
                self.assertIn("(HTTP 503): busy;", err.getvalue())
                self.assertNotIn("[[", err.getvalue())

        # The refusal that is raised when the retries are spent has the text in place of the part.
        busy = self._busy("profile")[:-1] + b', "detail": ' + self._nested_lists(bound) + b"}"
        calls, opener = self._replies(*([(503, busy, {})] * 10))
        with opener, patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaises(credential_proxy_client.WorkspaceRequestError) as caught:
                self._call()
        self.assertGreater(len(calls), 1)
        self.assertEqual((caught.exception.payload["bound"], caught.exception.payload["detail"]), ("profile", self.LEFT_OUT))

    def test_a_busy_refusal_whose_retry_mark_is_too_deep_is_sent_one_time(self):
        """A mark that is too deep is a mark that the client does not know, and not one that is absent:
        a busy refusal with no `bound` is sent again, and one with a `bound` that it cannot read is not."""
        too_deep = self._nested_lists(credential_proxy_client.MAX_VCS_BODY_DEPTH)
        code = credential_proxy_client.BUSY_CODE.encode()
        bodies = {
            "bound": b'{"error": "busy", "code": "%s", "before_admission": true, "bound": %s}' % (code, too_deep),
            "before_admission": b'{"error": "busy", "code": "%s", "bound": "profile", "before_admission": %s}' % (code, too_deep),
            "code": b'{"error": "busy", "bound": "profile", "before_admission": true, "code": %s}' % too_deep,
        }
        for mark, body in bodies.items():
            calls, opener = self._replies((503, body, {}), {"proposal": {"number": 3}})
            with self.subTest(mark=mark), opener, patch("sys.stderr", new_callable=io.StringIO) as err:
                with self.assertRaises(credential_proxy_client.WorkspaceRequestError) as caught:
                    self._call()
                self.assertEqual(1, len(calls))
                self.assertEqual(caught.exception.payload[mark], self.LEFT_OUT)
                self.assertEqual("", err.getvalue())

    def test_a_2xx_answer_that_is_an_object_comes_back_as_it_is(self):
        for answer in ({}, {"baseBranch": "main", "entries": [1, 2]}):
            with self.subTest(answer=answer), self._no_token_file, self._answer(json.dumps(answer).encode()):
                self.assertEqual(credential_proxy_client.vcs_call(self.endpoint, "capabilities", {}), answer)

    def test_a_draining_503_refusal_is_retried(self):
        draining = json.dumps(
            {
                "status": "busy",
                "code": "CREDENTIAL_PROXY_BUSY",
                "bound": "draining",
                "before_admission": True,
                "error": "draining",
            }
        ).encode()
        ok_body = json.dumps({"baseBranch": "main"}).encode()
        calls = 0

        def open_req(request, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise urllib.error.HTTPError(
                    request.full_url, 503, "Service Unavailable", {"Retry-After": "1"}, io.BytesIO(draining)
                )
            return io.BytesIO(ok_body)

        sleeps = []
        with self._no_token_file, patch.object(credential_proxy_client, "open_broker_request", open_req):
            answer = credential_proxy_client.vcs_call(
                self.endpoint,
                "capabilities",
                {},
                clock=lambda: 0.0,
                sleep_fn=sleeps.append,
                rng=type("R", (), {"uniform": staticmethod(lambda a, b: b)})(),
            )
        self.assertEqual({"baseBranch": "main"}, answer)
        self.assertEqual(2, calls)
        self.assertEqual(1, len(sleeps))

    def test_a_forge_429_rate_limit_is_not_retried(self):
        rate_limited = json.dumps({"error": "rate limited", "code": "FORGE_RATE_LIMITED"}).encode()
        calls = 0

        def open_req(request, *args, **kwargs):
            nonlocal calls
            calls += 1
            raise urllib.error.HTTPError(
                request.full_url, 429, "Too Many Requests", {"Retry-After": "1"}, io.BytesIO(rate_limited)
            )

        sleeps = []
        with self._no_token_file, patch.object(credential_proxy_client, "open_broker_request", open_req):
            with self.assertRaises(credential_proxy_client.WorkspaceRequestError) as caught:
                credential_proxy_client.vcs_call(
                    self.endpoint,
                    "proposal-claim",
                    {},
                    clock=lambda: 0.0,
                    sleep_fn=sleeps.append,
                )
        self.assertEqual(429, caught.exception.status)
        self.assertEqual("FORGE_RATE_LIMITED", caught.exception.payload.get("code"))
        self.assertEqual(1, calls)
        self.assertEqual([], sleeps)


class FindingsReadTest(unittest.TestCase):
    """`findings_read` sends one `GET` of a findings read route, and nothing on another route."""

    endpoint = "http://127.0.0.1:8765"
    REPORT_NATS = {"type": "task", "tier": "unattended", "trigger": {"name": "schedule/s", "origin": "builtin", "stream": "s"}}
    CLAIMS_ONLY_NATS = {"type": "task", "tier": "read", "interactive": True, "requester": {"backend": "slack", "subject": "u"}}

    def setUp(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        self.caller_token = directory / "caller-token"
        self.caller_token.write_text("caller\n", encoding="utf-8")
        self.task_token = directory / "task-token"
        self.environ = {
            "CREDENTIAL_PROXY_TOKEN_FILE": str(self.caller_token),
            credential_proxy_client.TASK_TOKEN_FILE_ENV: str(self.task_token),
        }

    @staticmethod
    def jwt_shaped(nats):
        def segment(value):
            return base64.urlsafe_b64encode(json.dumps(value).encode("utf-8")).rstrip(b"=").decode("ascii")

        return f"{segment({'typ': 'JWT'})}.{segment({'jti': 'J', 'nats': nats})}.c2ln"

    def read(self, route, query=None, answer=None, opener=None):
        """One findings_read against a stubbed broker: the requests it sent, and its answer."""
        sent = []

        def fake_open(request, *args, **kwargs):
            sent.append(request)
            return RecordingResponse(json.dumps({"findings": []} if answer is None else answer).encode("utf-8"))

        with patch.dict("os.environ", self.environ, clear=False):
            with patch.object(credential_proxy_client, "open_broker_request", opener or fake_open):
                return sent, credential_proxy_client.findings_read(self.endpoint + "/", route, query)

    def test_each_read_route_is_one_get_with_the_two_credentials(self):
        token = self.jwt_shaped(self.REPORT_NATS)
        self.task_token.write_text(token, encoding="utf-8")
        for route, query, target in (
            ("/v1/findings/ranked", None, "/v1/findings/ranked"),
            ("/v1/findings", {"state": "open", "check_prefix": "a b&c"}, "/v1/findings?state=open&check_prefix=a+b%26c"),
            ("/v1/findings", {}, "/v1/findings"),
            ("/v1/findings/additions", {"day": "2026-12-15"}, "/v1/findings/additions?day=2026-12-15"),
            ("/v1/findings/publication/backlog", None, "/v1/findings/publication/backlog"),
        ):
            with self.subTest(route=route, query=query):
                sent, answer = self.read(route, query, answer={"findings": [{"id": "f1"}]})
                self.assertEqual({"findings": [{"id": "f1"}]}, answer)
                self.assertEqual(1, len(sent))
                request = sent[0]
                self.assertEqual("GET", request.get_method())
                self.assertEqual(self.endpoint + target, request.full_url)
                self.assertIsNone(request.data)
                self.assertEqual("Bearer caller", request.get_header("Authorization"))
                self.assertEqual(token, request.get_header("X-kube-agents-task-credential"))

    def test_the_task_credential_follows_the_header_rule(self):
        # A claims-only credential goes on no findings route, and outside a
        # task there is no credential: the broker then refuses the read.
        self.task_token.write_text(self.jwt_shaped(self.CLAIMS_ONLY_NATS), encoding="utf-8")
        sent, _ = self.read("/v1/findings/ranked")
        self.assertIsNone(sent[0].get_header("X-kube-agents-task-credential"))
        self.assertEqual("Bearer caller", sent[0].get_header("Authorization"))
        self.task_token.unlink()
        sent, _ = self.read("/v1/findings/ranked")
        self.assertIsNone(sent[0].get_header("X-kube-agents-task-credential"))

    def test_another_route_sends_nothing(self):
        # The write routes of the queue, a route with a query in it, a route
        # off the prefix, and a spelling that is no read route.
        self.task_token.write_text(self.jwt_shaped(self.REPORT_NATS), encoding="utf-8")
        opener = Mock()
        for route in (
            "/v1/findings/expire-snoozes", "/v1/findings/f1", "/v1/findings/f1/surfaced", "/v1/findings/f1/verified",
            "/v1/findings/publication", "/v1/findings/publication/a/b", "/v1/findings/publication/A",
            "/v1/findings?state=open", "/v1/findings/ranked?x=1", "/v1/findings/", "/v1/findings/ranked/",
            "/v1/findings/ranked\n", "v1/findings", "//v1/findings", "/v1/audit-reports", "/v1/exec", "/v1/vcs/clone", "",
        ):
            with self.subTest(route=route):
                with self.assertRaises(ValueError):
                    self.read(route, opener=opener)
        opener.assert_not_called()

    def test_an_endpoint_with_a_path_a_query_or_a_fragment_sends_nothing(self):
        # The credentials are picked for the route, so the request line is the
        # route and its query, or nothing is sent.
        self.task_token.write_text(self.jwt_shaped(self.REPORT_NATS), encoding="utf-8")
        opener = Mock()
        with patch.dict("os.environ", self.environ, clear=False), patch.object(credential_proxy_client, "open_broker_request", opener):
            for endpoint in (
                "http://127.0.0.1:8765/v1/audit-reports", "http://127.0.0.1:8765/x/", "http://127.0.0.1:8765/..",
                "http://127.0.0.1:8765/%2e%2e", "http://127.0.0.1:8765#", "http://127.0.0.1:8765#x",
                "http://127.0.0.1:8765?x=1", "http://127.0.0.1:8765/?", "127.0.0.1:8765", "",
            ):
                for route, query in (("/v1/findings/ranked", None), ("/v1/findings", {"state": "open"})):
                    with self.subTest(endpoint=endpoint, route=route):
                        with self.assertRaises(ValueError):
                            credential_proxy_client.findings_read(endpoint, route, query)
        opener.assert_not_called()
        # An address with last slashes is the same address.
        for endpoint in (self.endpoint, self.endpoint + "/", self.endpoint + "//"):
            with self.subTest(endpoint=endpoint):
                sent = []

                def fake_open(request, *args, **kwargs):
                    sent.append(request)
                    return RecordingResponse(b"{}")

                with patch.dict("os.environ", self.environ, clear=False), patch.object(credential_proxy_client, "open_broker_request", fake_open):
                    credential_proxy_client.findings_read(endpoint, "/v1/findings", {"state": "open"})
                self.assertEqual(self.endpoint + "/v1/findings?state=open", sent[0].full_url)

    def _refusal(self, status, stream):
        error = urllib.error.HTTPError(self.endpoint + "/v1/findings/ranked", status, "refused", {}, stream)
        self.addCleanup(error.close)
        return error

    def test_an_error_status_carries_the_brokers_answer(self):
        answer = {"error": "the profile is not on the read allowlist", "code": "FORBIDDEN", "rule": "findings.profile"}
        stream = io.BytesIO(json.dumps(answer).encode("utf-8"))
        with self.assertRaises(credential_proxy_client.FindingsReadRefused) as caught:
            self.read("/v1/findings/ranked", opener=Mock(side_effect=self._refusal(403, stream)))
        self.assertEqual(403, caught.exception.status)
        self.assertEqual(answer, caught.exception.payload)
        self.assertEqual("the profile is not on the read allowlist", str(caught.exception))
        self.assertTrue(stream.closed, "findings_read left the refusal open")

    def test_a_refusal_with_a_message_and_no_error_reads_as_its_message(self):
        # The form of the broker's policy refusals: `status`, `code`, `rule`
        # and `message`, with no `error`. The report-credential rule answers
        # in it, and so does the gate in front of each route rule.
        answer = {
            "status": "blocked", "code": "SECURITY_POLICY_BLOCKED", "rule": credential_proxy.RULE_REPORT_CREDENTIAL_ROUTE,
            "message": "A report credential names no cluster and reaches only the audit-report routes.",
        }
        stream = io.BytesIO(json.dumps(answer).encode("utf-8"))
        with self.assertRaises(credential_proxy_client.FindingsReadRefused) as caught:
            self.read("/v1/findings/ranked", opener=Mock(side_effect=self._refusal(403, stream)))
        self.assertEqual(403, caught.exception.status)
        self.assertEqual(answer, caught.exception.payload)
        self.assertEqual(answer["message"], str(caught.exception))
        # `error` goes first when a refusal has both.
        both = io.BytesIO(json.dumps({"error": "first", "message": "second"}).encode("utf-8"))
        with self.assertRaises(credential_proxy_client.FindingsReadRefused) as caught:
            self.read("/v1/findings/ranked", opener=Mock(side_effect=self._refusal(403, both)))
        self.assertEqual("first", str(caught.exception))

    def test_an_error_status_with_no_json_object_is_the_status_alone(self):
        for name, body in (("not JSON", b"<html>bad gateway</html>"), ("a list", b"[1, 2]"), ("empty", b"")):
            with self.subTest(name):
                stream = io.BytesIO(body)
                with self.assertRaises(credential_proxy_client.FindingsReadRefused) as caught:
                    self.read("/v1/findings/ranked", opener=Mock(side_effect=self._refusal(502, stream)))
                self.assertEqual(502, caught.exception.status)
                self.assertEqual({}, caught.exception.payload)
                self.assertEqual("HTTP 502", str(caught.exception))
                self.assertTrue(stream.closed)

    def test_a_connection_that_breaks_is_told_apart_from_a_send_that_never_landed(self):
        dropped = BodyThatDrops()
        cases = (
            ("the refusal's body drops", self._refusal(500, dropped), credential_proxy_client.BrokerDisconnected),
            ("the connection drops before the answer", http.client.RemoteDisconnected("closed"), credential_proxy_client.BrokerDisconnected),
            ("a reset socket", ConnectionResetError("reset"), credential_proxy_client.BrokerDisconnected),
            ("no connection", urllib.error.URLError(credential_proxy_client.BrokerUnreachable("refused")), urllib.error.URLError),
        )
        for name, fault, raised in cases:
            with self.subTest(name):
                with self.assertRaises(raised) as caught:
                    self.read("/v1/findings/ranked", opener=Mock(side_effect=fault))
                self.assertIs(type(caught.exception), raised)
        self.assertTrue(dropped.closed)

    def test_a_2xx_answer_that_is_no_json_object_is_a_value_error(self):
        bound = credential_proxy_client.MAX_VCS_BODY_DEPTH

        def nested(levels):
            # The answer object is one level; its `findings` hold the rest.
            return b'{"findings": ' + b"[" * levels + b"]" * levels + b"}"

        at_the_bound = nested(bound - 1)
        _, answer = self.read("/v1/findings/ranked", opener=lambda request: RecordingResponse(at_the_bound))
        self.assertFalse(credential_proxy_client.nests_deeper_than(answer, bound))
        self.assertTrue(credential_proxy_client.nests_deeper_than(answer, bound - 1))
        for name, body in (
            ("not JSON", b"<html>ok</html>"),
            ("a list", b"[]"),
            ("a string", b'"findings"'),
            ("one level over the bound", nested(bound)),
            ("far over the bound", nested(4 * bound)),
        ):
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.read("/v1/findings/ranked", opener=lambda request: RecordingResponse(body))
        # A body that nests deeper than the parser goes.
        body = RecordingResponse(b"{}")
        with a_parser_fault_for(body, RecursionError("maximum recursion depth exceeded")):
            with self.assertRaises(ValueError) as caught:
                self.read("/v1/findings/ranked", opener=lambda request: body)
        self.assertNotIsInstance(caught.exception, json.JSONDecodeError)

    def test_a_body_that_drops_while_it_is_read_is_a_broken_connection(self):
        class AnswerThatDrops(RecordingResponse):
            def read(self, *args):
                raise http.client.IncompleteRead(b"")

        with self.assertRaises(credential_proxy_client.BrokerDisconnected):
            self.read("/v1/findings/ranked", opener=lambda request: AnswerThatDrops())


class TestCallerCredential(SubmittedPayloadTestCase):
    """The client half of the broker's authentication.

    The server-side tests prove an unauthenticated call is refused. Nothing
    proved the client attaches a valid one: deleting the
    `headers.update(authorization_headers())` line left the entire Python suite
    green while the split deployment was completely broken — every command a
    401 — and the sidecar deployment, which sends no header at all, looked
    exactly the same.
    """

    def token_file(self, contents):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        path = Path(directory) / "token"
        path.write_text(contents, encoding="utf-8")
        return path

    def test_no_header_when_the_token_file_is_not_configured(self):
        # The sidecar deployment. The broker is on the Pod's own loopback
        # behind a socket only its container can open and asks for nothing, and
        # this is half of why the gate-off behaviour is unchanged.
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual({}, credential_proxy_client.authorization_headers())

        sent = self.send(["kubectl", "get", "pods"], {"CREDENTIAL_PROXY_TOKEN_FILE": ""})
        self.assertIsNone(sent["request"].get_header("Authorization"))

    def test_the_configured_token_is_sent_as_a_bearer_credential(self):
        path = self.token_file("a-projected-service-account-token")
        headers = self.send(
            ["kubectl", "get", "pods"], {"CREDENTIAL_PROXY_TOKEN_FILE": str(path)}
        )["request"]
        self.assertEqual(
            "Bearer a-projected-service-account-token",
            headers.get_header("Authorization"),
        )

    def test_the_projected_newline_is_stripped(self):
        # A projected token file has no trailing newline today, but a Secret or
        # a hand-written one does, and " \n" inside the header value is a
        # malformed credential rather than a rejected one.
        path = self.token_file("token-with-newline\n")
        headers = self.send(
            ["kubectl", "get", "pods"], {"CREDENTIAL_PROXY_TOKEN_FILE": str(path)}
        )["request"]
        self.assertEqual("Bearer token-with-newline", headers.get_header("Authorization"))

    def test_an_unreadable_token_file_fails_with_its_own_message(self):
        # Sending the request anyway would earn an undifferentiated 401 and
        # point the operator at the broker, when the fault is the projection.
        captured = {}

        def fake_open(request, *args, **kwargs):
            captured["sent"] = True
            return RecordingResponse(b"{}")

        stderr = io.StringIO()
        environ = {"CREDENTIAL_PROXY_TOKEN_FILE": "/nonexistent/token", "KUBECONFIG": ""}
        with patch.dict("os.environ", environ, clear=False):
            with patch.object(credential_proxy_client, "open_broker_request", fake_open):
                with patch("sys.stderr", new=stderr):
                    exit_code = credential_proxy_client.execute(
                        "http://proxy", ["kubectl", "get", "pods"]
                    )

        self.assertEqual(1, exit_code)
        self.assertNotIn("sent", captured, "a request with no credential must not be sent")
        self.assertIn("credential proxy token unavailable", stderr.getvalue())

    def test_an_empty_token_file_is_a_failure_not_an_empty_header(self):
        # The kubelet writes a projected token atomically, but a Secret mounted
        # before its data exists is empty, and "Bearer " is a 401 with no clue.
        path = self.token_file("")
        with patch.dict("os.environ", {"CREDENTIAL_PROXY_TOKEN_FILE": str(path)}, clear=False):
            with self.assertRaises(credential_proxy_client.TokenUnavailable):
                credential_proxy_client.authorization_headers()


class TestTaskCredential(SubmittedPayloadTestCase):
    """A profile worker's shim sends its task credential and honours no redirecting env.

    The broker confines a profile call to the cluster in the task credential
    whatever the shim sends; these hold the shim to its half: the header on
    every call, read fresh, and no environment choosing the cluster, project
    or account.
    """

    TOKEN = "eyJ0eXAiOiJKV1QifQ.eyJqdGkiOiJKIn0.c2ln"

    def setUp(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        self.directory = directory
        self.token_path = directory / "task-token"
        self.token_path.write_text(self.TOKEN + "\n", encoding="utf-8")
        self.kubeconfig = write_kubeconfig(directory)

    def run_shim(self, argv, environ):
        captured = {}
        stderr = io.StringIO()

        def fake_open(request, *args, **kwargs):
            captured["request"] = request
            captured["payload"] = json.loads(request.data.decode("utf-8"))
            return RecordingResponse(json.dumps({"exitCode": 0}).encode("utf-8"))

        with patch.dict("os.environ", environ, clear=False):
            with patch.object(credential_proxy_client, "open_broker_request", fake_open):
                with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=stderr):
                    captured["exit_code"] = credential_proxy_client.execute(self.LOCAL_ENDPOINT, argv)
        captured["stderr"] = stderr.getvalue()
        return captured

    def task_env(self, **extra):
        return {credential_proxy_client.TASK_TOKEN_FILE_ENV: str(self.token_path), "KUBECONFIG": "", **extra}

    def test_the_credential_is_sent_in_its_header(self):
        sent = self.run_shim(["kubectl", "get", "pods"], self.task_env())
        self.assertEqual(self.TOKEN, sent["request"].get_header("X-kube-agents-task-credential"))
        self.assertNotIn(self.TOKEN, json.dumps(sent["payload"]), "the credential goes in a header, never the body")

    def run_vcs_call(self, environ, **vcs_kwargs):
        captured = {}

        def fake_open(request, *args, **kwargs):
            captured["request"] = request
            captured["payload"] = json.loads(request.data.decode("utf-8"))
            return RecordingResponse(json.dumps({"ok": True}).encode("utf-8"))

        with patch.dict("os.environ", environ, clear=False):
            with patch.object(credential_proxy_client, "open_broker_request", fake_open):
                captured["answer"] = credential_proxy_client.vcs_call(
                    self.LOCAL_ENDPOINT, "proposal-create", {"repository": "acme/infra"}, **vcs_kwargs
                )
        return captured

    def test_a_vcs_call_names_its_job_in_a_header_only_when_given_one(self):
        named = self.run_vcs_call({credential_proxy_client.TASK_TOKEN_FILE_ENV: ""}, job="issue-poll")
        self.assertEqual("issue-poll", named["request"].get_header("X-kube-agents-forge-job"))
        self.assertNotIn("issue-poll", json.dumps(named["payload"]))
        unnamed = self.run_vcs_call({credential_proxy_client.TASK_TOKEN_FILE_ENV: ""})
        self.assertIsNone(unnamed["request"].get_header("X-kube-agents-forge-job"))

    def test_a_vcs_call_sends_the_credential_in_its_header(self):
        # The broker refuses a profile caller's version-control verbs without
        # it, and reads the write permit off it (#3993).
        sent = self.run_vcs_call(self.task_env())
        self.assertEqual(self.TOKEN, sent["request"].get_header("X-kube-agents-task-credential"))
        self.assertNotIn(self.TOKEN, json.dumps(sent["payload"]), "the credential goes in a header, never the body")

    def test_a_vcs_call_outside_a_task_sends_no_credential(self):
        sent = self.run_vcs_call({credential_proxy_client.TASK_TOKEN_FILE_ENV: ""})
        self.assertIsNone(sent["request"].get_header("X-kube-agents-task-credential"))

    def test_the_credential_is_read_on_every_call(self):
        # A warm pod's next task writes its own credential to the same file.
        self.run_shim(["kubectl", "get", "pods"], self.task_env())
        self.token_path.write_text("a.b.next", encoding="utf-8")
        sent = self.run_shim(["kubectl", "get", "pods"], self.task_env())
        self.assertEqual("a.b.next", sent["request"].get_header("X-kube-agents-task-credential"))

    def test_no_header_outside_a_task_or_after_it(self):
        sent = self.run_shim(
            ["kubectl", "get", "pods"], {credential_proxy_client.TASK_TOKEN_FILE_ENV: "", "KUBECONFIG": ""}
        )
        self.assertIsNone(sent["request"].get_header("X-kube-agents-task-credential"))
        # The adapter removed the file at the task's end: no task, no header,
        # and the broker answers local-only commands only.
        self.token_path.unlink()
        sent = self.run_shim(["kubectl", "version", "--client"], self.task_env())
        self.assertEqual(0, sent["exit_code"])
        self.assertIsNone(sent["request"].get_header("X-kube-agents-task-credential"))

    def test_a_malformed_credential_is_not_sent(self):
        self.token_path.write_text("not a token\r\nX-Injected: 1", encoding="utf-8")
        sent = self.run_shim(["kubectl", "get", "pods"], self.task_env())
        self.assertEqual(1, sent["exit_code"])
        self.assertNotIn("request", sent)
        self.assertIn("does not hold a task credential", sent["stderr"])

    @staticmethod
    def jwt_shaped(nats):
        """An unsigned header.payload.sig string: the shim reads claims, never verifies."""

        def segment(value):
            return base64.urlsafe_b64encode(json.dumps(value).encode("utf-8")).rstrip(b"=").decode("ascii")

        return f"{segment({'typ': 'JWT'})}.{segment({'jti': 'J', 'nats': nats})}.c2ln"

    def headers_for(self, path):
        with patch.dict("os.environ", self.task_env(), clear=False):
            return credential_proxy_client.task_credential_headers(path)

    def test_a_report_credential_is_sent_only_on_the_audit_report_routes(self):
        # No target: the broker admits it on /v1/audit-reports alone, so on
        # any other call the task goes without and keeps local-only commands.
        token = self.jwt_shaped({"type": "task", "tier": "report", "trigger": {"name": "t"}})
        self.token_path.write_text(token, encoding="utf-8")
        for path in ("/v1/exec", "/v1/mcp/developer_knowledge", "/v1/audit-reportsx", "/v1/audit", "/",
                     credential_proxy_client.SCHEDULE_ROUTE):
            with self.subTest(path=path):
                self.assertEqual({}, self.headers_for(path))
        for path in ("/v1/audit-reports", "/v1/audit-reports/fleet-audit/k/latest", "/v1/audit-reports?x=1"):
            with self.subTest(path=path):
                self.assertEqual({credential_proxy_client.TASK_CREDENTIAL_HEADER: token}, self.headers_for(path))
        sent = self.run_shim(["kubectl", "version", "--client"], self.task_env())
        self.assertEqual(0, sent["exit_code"])
        self.assertIsNone(sent["request"].get_header("X-kube-agents-task-credential"))

    CLAIMS_ONLY_NATS = {
        "type": "task", "tier": "read", "interactive": True,
        "requester": {"backend": "slack", "subject": "hmac:0123456789abcdef0123456789abcdef"},
    }

    def test_a_claims_only_credential_is_sent_on_the_schedule_route_and_withheld_elsewhere(self):
        # The broker carries its requester and interactive to the schedule
        # tool on that route alone; everywhere else it is no task, so the
        # task goes without it as before. The audit-report routes still get
        # it, as they get any targetless credential.
        token = self.jwt_shaped(self.CLAIMS_ONLY_NATS)
        self.token_path.write_text(token, encoding="utf-8")
        sent = {credential_proxy_client.TASK_CREDENTIAL_HEADER: token}
        self.assertEqual(sent, self.headers_for(credential_proxy_client.SCHEDULE_ROUTE))
        self.assertEqual(sent, self.headers_for("/v1/audit-reports"))
        for path in (
            "/v1/exec", "/v1/mcp/developer_knowledge", "/v1/vcs/clone", "/v1/vcs/proposal-create",
            "/v1/mcp/schedules", "/v1/mcp/schedule/", "/v1/mcp/schedule/x", "/v1/mcp/schedule?x=1", "/v1/mcp/", "/",
        ):
            with self.subTest(path=path):
                self.assertEqual({}, self.headers_for(path))
        sent = self.run_shim(["kubectl", "version", "--client"], self.task_env())
        self.assertIsNone(sent["request"].get_header("X-kube-agents-task-credential"))

    def test_a_report_credential_is_withheld_on_the_schedule_route(self):
        # The broker admits a report credential on the audit-report routes
        # alone (REPORT_CREDENTIAL_ROUTES); a trigger beside the run claims,
        # or the claims without interactive, is not claims-only either.
        requester = self.CLAIMS_ONLY_NATS["requester"]
        for nats in (
            {"type": "task", "tier": "unattended", "trigger": {"name": "t"}},
            {**self.CLAIMS_ONLY_NATS, "trigger": {"name": "t"}},
            {"type": "task", "tier": "read", "requester": requester},
            {"type": "task", "tier": "read", "requester": requester, "interactive": "true"},
            {"type": "task", "tier": "read", "interactive": True},
        ):
            with self.subTest(nats=nats):
                self.token_path.write_text(self.jwt_shaped(nats), encoding="utf-8")
                self.assertEqual({}, self.headers_for(credential_proxy_client.SCHEDULE_ROUTE))

    def test_repo_read_wins_over_a_claims_only_shape(self):
        # repo_read true with a requester and interactive is still a
        # repository-read credential: the version-control read verbs alone, as
        # the Go relay holds it (mcprelay isClaimsOnlyCredential).
        token = self.jwt_shaped({**self.CLAIMS_ONLY_NATS, "repo_read": True})
        self.token_path.write_text(token, encoding="utf-8")
        self.assertEqual({}, self.headers_for(credential_proxy_client.SCHEDULE_ROUTE))
        self.assertEqual({}, self.headers_for("/v1/audit-reports"))
        self.assertEqual({credential_proxy_client.TASK_CREDENTIAL_HEADER: token}, self.headers_for("/v1/vcs/clone"))

    def test_a_repo_read_credential_is_sent_only_on_the_version_control_read_verbs(self):
        # No target, repo_read: the broker admits it on the seven read verbs
        # alone, so on any other call the task goes without it.
        token = self.jwt_shaped({"type": "task", "tier": "read", "repo_read": True})
        self.token_path.write_text(token, encoding="utf-8")
        for verb in sorted(credential_proxy_client.REPO_READ_VCS_VERBS):
            with self.subTest(verb=verb):
                self.assertEqual(
                    {credential_proxy_client.TASK_CREDENTIAL_HEADER: token}, self.headers_for("/v1/vcs/" + verb)
                )
        for path in (
            "/v1/exec", "/v1/mcp/developer_knowledge", "/v1/audit-reports", "/v1/vcs/publish",
            "/v1/vcs/proposal-create", "/v1/vcs/proposal-update", "/v1/vcs/proposal-commits",
            "/v1/vcs/capabilities", "/v1/vcs/", "/v1/vcs/clone/x", "/v1/vcsclone", "/",
            "/v1/vcs/clone?x=1", "/v1/vcs/issue_list",
        ):
            with self.subTest(path=path):
                self.assertEqual({}, self.headers_for(path))
        # repo_read anything but true is no repository-read credential, so it
        # goes where a report credential goes.
        token = self.jwt_shaped({"type": "task", "tier": "read", "repo_read": "true"})
        self.token_path.write_text(token, encoding="utf-8")
        self.assertEqual({}, self.headers_for("/v1/vcs/clone"))

    def test_a_report_credential_is_sent_on_the_version_control_read_verbs_too(self):
        # I-145: the broker admits a report credential on the seven read verbs
        # for a schedule its table lists, which the client can't see, so it
        # sends it there and the broker decides. Never on exec, a relay or
        # another verb. The three write verbs are in the list of an unattended
        # write (the test below).
        token = self.jwt_shaped({"type": "task", "tier": "unattended", "trigger": {"name": "schedule/s", "origin": "builtin"}})
        self.token_path.write_text(token, encoding="utf-8")
        sent = {credential_proxy_client.TASK_CREDENTIAL_HEADER: token}
        for path in ["/v1/vcs/" + verb for verb in sorted(credential_proxy_client.REPO_READ_VCS_VERBS)] + ["/v1/audit-reports/s/k/latest"]:
            with self.subTest(path=path):
                self.assertEqual(sent, self.headers_for(path))
        for path in (
            "/v1/exec", "/v1/mcp/developer_knowledge", "/v1/vcs/proposal-commits", "/v1/vcs/capabilities", "/v1/vcs/",
            "/v1/vcs/clone/x", "/v1/vcs/clone?x=1", "/v1/vcs/issue_list", "/",
        ):
            with self.subTest(path=path):
                self.assertEqual({}, self.headers_for(path))
        # No trigger (a claims-only credential, or none at all) is no report
        # credential: it goes on no version-control route. A trigger at any
        # tier is sent (the test above); the broker checks the tier's mode.
        for nats in (
            {"type": "task", "tier": "unattended"},
            {"type": "task", "tier": "unattended", "trigger": "schedule/s"},
            {"type": "task", "tier": "read", "requester": {"subject": "u"}, "interactive": True},
        ):
            with self.subTest(nats=nats):
                self.token_path.write_text(self.jwt_shaped(nats), encoding="utf-8")
                self.assertEqual({}, self.headers_for("/v1/vcs/clone"))

    def test_a_report_credential_is_sent_on_the_verbs_of_an_unattended_write(self):
        # docs/designs/unattended-write-permit.md, row 9: the client decides by
        # the route list alone. It reads no permit and cannot see the broker's
        # table, so a report credential goes on each verb of the list, with or
        # without a permit claim, and the broker decides.
        trigger = {"name": "schedule/s", "origin": "builtin", "stream": "s"}
        for nats in (
            {"type": "task", "tier": "unattended", "trigger": trigger},
            {"type": "task", "tier": "unattended", "trigger": trigger, "permits": ["vcs:unattended-write"]},
        ):
            token = self.jwt_shaped(nats)
            self.token_path.write_text(token, encoding="utf-8")
            sent = {credential_proxy_client.TASK_CREDENTIAL_HEADER: token}
            for verb in sorted(credential_proxy_client.UNATTENDED_WRITE_VCS_VERBS):
                with self.subTest(verb=verb, permits=nats.get("permits")):
                    self.assertEqual(sent, self.headers_for("/v1/vcs/" + verb))
            # Matched whole, as the read verbs are: no other verb, no segment
            # or query after a verb, no underscore spelling, no other route.
            for path in (
                "/v1/exec", "/v1/mcp/developer_knowledge", "/v1/mcp/schedule", "/v1/vcs/proposal-commits",
                "/v1/vcs/capabilities", "/v1/vcs/issue-create", "/v1/vcs/proposal-merge", "/v1/vcs/",
                "/v1/vcs/publish/x", "/v1/vcs/publish?x=1", "/v1/vcs/proposal_create", "/v1/vcspublish",
                "/v1/vcs/Publish", "/v1/vcs/publish ", "/",
            ):
                with self.subTest(path=path, permits=nats.get("permits")):
                    self.assertEqual({}, self.headers_for(path))
        # Only a report credential: no trigger, a claims-only credential and a
        # repository-read credential go on no write verb, with a permit claim
        # or without one.
        for nats in (
            {"type": "task", "tier": "unattended", "permits": ["vcs:unattended-write"]},
            {"type": "task", "tier": "unattended", "trigger": "schedule/s"},
            self.CLAIMS_ONLY_NATS,
            {"type": "task", "tier": "read", "repo_read": True},
            {"type": "task", "tier": "unattended", "trigger": trigger, "repo_read": True},
        ):
            self.token_path.write_text(self.jwt_shaped(nats), encoding="utf-8")
            for verb in ("publish", "proposal-create", "proposal-update"):
                with self.subTest(nats=nats, verb=verb):
                    self.assertEqual({}, self.headers_for("/v1/vcs/" + verb))

    def test_the_verbs_of_an_unattended_write_are_the_brokers(self):
        import credential_proxy

        verbs = credential_proxy_client.UNATTENDED_WRITE_VCS_VERBS
        self.assertEqual(credential_proxy.UNATTENDED_WRITE_VCS_VERBS, verbs)
        # The names of row 9, and no other: the three writes that the permit
        # gate holds, and five of the read verbs.
        self.assertEqual(
            {"publish", "proposal-create", "proposal-update", "clone", "branch-view", "proposal-list", "proposal-view", "identity"},
            set(verbs),
        )
        self.assertEqual(credential_proxy.PROFILE_PERMIT_GATED_VCS_VERBS, verbs - credential_proxy_client.REPO_READ_VCS_VERBS)
        self.assertLessEqual(verbs, credential_proxy.ROLE_VCS_VERBS[credential_proxy.CALLER_ROLE_PROFILE])

    def test_a_report_credential_at_a_custom_tier_is_sent_on_the_version_control_read_verbs(self):
        # The client reads no tier: a report credential at a custom
        # unattended-mode tier goes where one at the built-in tier goes, and
        # the broker, which reads the tiers file, decides. A claims-only
        # credential at the same tier still goes on none of them.
        trigger = {"name": "schedule/s", "origin": "builtin", "stream": "s"}
        token = self.jwt_shaped({"type": "task", "tier": "nightly", "trigger": trigger})
        self.token_path.write_text(token, encoding="utf-8")
        sent = {credential_proxy_client.TASK_CREDENTIAL_HEADER: token}
        for verb in sorted(credential_proxy_client.REPO_READ_VCS_VERBS | credential_proxy_client.UNATTENDED_WRITE_VCS_VERBS):
            with self.subTest(verb=verb):
                self.assertEqual(sent, self.headers_for("/v1/vcs/" + verb))
        self.assertEqual(sent, self.headers_for("/v1/audit-reports"))
        self.assertEqual({}, self.headers_for("/v1/exec"))
        self.token_path.write_text(self.jwt_shaped({**self.CLAIMS_ONLY_NATS, "tier": "nightly"}), encoding="utf-8")
        for verb in sorted(credential_proxy_client.REPO_READ_VCS_VERBS | credential_proxy_client.UNATTENDED_WRITE_VCS_VERBS):
            with self.subTest(claims_only=verb):
                self.assertEqual({}, self.headers_for("/v1/vcs/" + verb))

    def test_the_repo_read_verbs_are_the_brokers(self):
        import credential_proxy

        self.assertEqual(credential_proxy.REPO_READ_VCS_VERBS, credential_proxy_client.REPO_READ_VCS_VERBS)
        self.assertEqual(credential_proxy.VCS_ROUTE_PREFIX, credential_proxy_client.VCS_ROUTE)

    def test_the_findings_read_routes_are_the_brokers(self):
        # The client sends a report credential on the routes on which the
        # broker's gate passes one to its findings rule, and on no other
        # findings path: each method, each pattern and its flags, in order.
        import credential_proxy

        def routes(module):
            return [(method, pattern.pattern, pattern.flags) for method, pattern in module.FINDINGS_READ_ROUTES]

        self.assertEqual(routes(credential_proxy), routes(credential_proxy_client))

    def test_the_findings_write_routes_are_the_brokers(self):
        # The client sends a report credential on the two write routes on
        # which the broker's gate passes one to its findings write rule: each
        # method, each pattern and its flags, in order.
        import credential_proxy

        def routes(module):
            return [(method, pattern.pattern, pattern.flags) for method, pattern in module.FINDINGS_WRITE_ROUTES]

        self.assertEqual(routes(credential_proxy), routes(credential_proxy_client))
        self.assertEqual(2, len(credential_proxy_client.FINDINGS_WRITE_ROUTES))

    def test_a_report_credential_is_sent_on_the_two_write_paths_of_the_findings_queue(self):
        # docs/designs/platform-as-profile-state-homes.md, "Who may write": the
        # surfaced mark and the snooze expiry, the two verbs of the nudge's row.
        # The broker decides the pair and the row, which the client can't see,
        # so a report credential goes on each of the two paths.
        trigger = {"name": "schedule/s", "origin": "builtin", "stream": "s"}
        writes = ("/v1/findings/expire-snoozes", "/v1/findings/f1/surfaced", "/v1/findings/a.b_c-d0/surfaced")
        # The client reads no tier: a tier's mode is the broker's to check
        # (_is_report_credential), so a trigger at any tier is sent and the
        # broker refuses one at a tier not in unattended mode.
        for tier in ("unattended", "read"):
            token = self.jwt_shaped({"type": "task", "tier": tier, "trigger": trigger})
            self.token_path.write_text(token, encoding="utf-8")
            sent = {credential_proxy_client.TASK_CREDENTIAL_HEADER: token}
            for path in writes:
                with self.subTest(tier=tier, path=path):
                    self.assertEqual(sent, self.headers_for(path))
        # The other four write verbs, and each other spelling of the two.
        for path in (
            "/v1/findings/f1/verified", "/v1/findings/f1", "/v1/findings/expire-snoozes/", "/v1/findings/f1/surfaced/",
            "/v1/findings/f1/surfaced/x", "/v1/findings/a/b/surfaced", "/v1/findings/A/surfaced",
            "/v1/findings/a%2Fb/surfaced", "/v1/findings//surfaced", "/v1/findings/" + "a" * 101 + "/surfaced",
            "/v1/findings/expire-snoozes/x", "/v1/findingsx/expire-snoozes", "/v1/findings/surfaced",
            "/v1/findings/f1/surfaced\n", "/v1/Findings/expire-snoozes",
        ):
            with self.subTest(path=path):
                self.assertEqual({}, self.headers_for(path))
        # Only a report credential.
        for nats in (
            {"type": "task", "tier": "unattended"},
            self.CLAIMS_ONLY_NATS,
            {"type": "task", "tier": "unattended", "trigger": trigger, "repo_read": True},
        ):
            self.token_path.write_text(self.jwt_shaped(nats), encoding="utf-8")
            for path in writes:
                with self.subTest(nats=nats, path=path):
                    self.assertEqual({}, self.headers_for(path))

    FINDINGS_READ_PATHS = (
        "/v1/findings/ranked",
        "/v1/findings",
        "/v1/findings?state=open&limit=5",
        "/v1/findings/additions",
        "/v1/findings/additions?day=2026-12-15",
        "/v1/findings/publication/backlog",
        "/v1/findings/publication/a",
        "/v1/findings/publication/a.b_c-d0",
        "/v1/findings/publication/" + "a" * 100,
    )

    def test_a_report_credential_is_sent_on_the_read_routes_of_the_findings_queue(self):
        # docs/designs/platform-as-profile-state-homes.md, "Broker verbs": the
        # four read routes. The broker admits the read only for a profile on
        # its read allowlist, which the client can't see, so a report
        # credential goes on each read route and the broker decides.
        trigger = {"name": "schedule/s", "origin": "builtin", "stream": "s"}
        token = self.jwt_shaped({"type": "task", "tier": "unattended", "trigger": trigger})
        self.token_path.write_text(token, encoding="utf-8")
        sent = {credential_proxy_client.TASK_CREDENTIAL_HEADER: token}
        for path in self.FINDINGS_READ_PATHS:
            with self.subTest(path=path):
                self.assertEqual(sent, self.headers_for(path))
        # The path part is matched whole: no last slash, no more segment, no
        # other spelling, and neither the update nor the verification route of
        # the queue. The rule reads no method, so the register and the
        # publisher's record, which have the paths of the list and publication
        # reads, get it as those reads do; the surfaced mark and the snooze
        # expiry get it by the write rule
        # (test_a_report_credential_is_sent_on_the_two_write_paths_of_the_findings_queue).
        for path in (
            "/v1/findings/", "/v1/findings/ranked/", "/v1/findings/ranked/x", "/v1/findingsx", "/v1/findings-ranked",
            "/v1/findings/f1", "/v1/findings/f1/verified",
            "/v1/findings/additions/2026-12-15", "/v1/findings/publication", "/v1/findings/publication/",
            "/v1/findings/publication/a/b", "/v1/findings/publication/A", "/v1/findings/publication/-a",
            "/v1/findings/publication/a-", "/v1/findings/publication/" + "a" * 101, "/v1/findings/publication/a%2Fb",
            "/v1/findings/ranked\n", "/v1/findings/ranked ", "/v1/Findings", "//v1/findings", "/v1/findings#x",
            "/v2/findings", "/v1/exec", "/v1/mcp/developer_knowledge", "/",
        ):
            with self.subTest(path=path):
                self.assertEqual({}, self.headers_for(path))
        # A trigger at another tier is a report credential to the client too:
        # the tier's mode is the broker's to check (task_credential.TaskClaims.report_only),
        # so the credential goes and the broker refuses it there.
        token = self.jwt_shaped({"type": "task", "tier": "read", "trigger": trigger})
        self.token_path.write_text(token, encoding="utf-8")
        for path in self.FINDINGS_READ_PATHS:
            with self.subTest(tier="read", path=path):
                self.assertEqual({credential_proxy_client.TASK_CREDENTIAL_HEADER: token}, self.headers_for(path))
        # Only a report credential: no trigger, a claims-only credential and a
        # repository-read credential go on no findings route.
        for nats in (
            {"type": "task", "tier": "unattended"},
            {"type": "task", "tier": "unattended", "trigger": "schedule/s"},
            self.CLAIMS_ONLY_NATS,
            {"type": "task", "tier": "read", "repo_read": True},
            {"type": "task", "tier": "unattended", "trigger": trigger, "repo_read": True},
        ):
            self.token_path.write_text(self.jwt_shaped(nats), encoding="utf-8")
            for path in self.FINDINGS_READ_PATHS:
                with self.subTest(nats=nats, path=path):
                    self.assertEqual({}, self.headers_for(path))
        # A credential that names a target goes on each route, as before; the
        # broker refuses its findings read.
        token = self.jwt_shaped({"type": "task", "target": {"cluster": "c"}})
        self.token_path.write_text(token, encoding="utf-8")
        for path in self.FINDINGS_READ_PATHS:
            with self.subTest(target=True, path=path):
                self.assertEqual({credential_proxy_client.TASK_CREDENTIAL_HEADER: token}, self.headers_for(path))

    def test_the_read_routes_of_the_findings_queue_are_the_four_of_the_design(self):
        # The names as written values: the row "Broker verbs" of the design.
        publisher = "[a-z0-9](?:[a-z0-9._-]{0,98}[a-z0-9])?"
        self.assertEqual(
            [
                ("GET", "/v1/findings/ranked"),
                ("GET", "/v1/findings"),
                ("GET", "/v1/findings/additions"),
                ("GET", "/v1/findings/publication/" + publisher),
            ],
            [(method, pattern.pattern) for method, pattern in credential_proxy_client.FINDINGS_READ_ROUTES],
        )

    def test_a_publisher_name_has_the_segment_form_of_the_findings_listener(self):
        import findings_listener

        self.assertEqual(findings_listener.SEGMENT_RE.pattern, "^" + credential_proxy_client._FINDINGS_PUBLISHER + r"\Z")
        self.assertEqual(findings_listener.FINDINGS_PREFIX, credential_proxy_client.FINDINGS_PREFIX)

    def test_a_targeted_credential_is_sent_on_every_route(self):
        token = self.jwt_shaped({"type": "task", "target": {"cluster": "c"}})
        self.token_path.write_text(token, encoding="utf-8")
        for path in ("/v1/exec", "/v1/mcp/developer_knowledge", "/v1/audit-reports", credential_proxy_client.SCHEDULE_ROUTE):
            with self.subTest(path=path):
                self.assertEqual({credential_proxy_client.TASK_CREDENTIAL_HEADER: token}, self.headers_for(path))

    def test_a_project_target_credential_is_a_tasks_and_goes_to_exec(self):
        # #6667: a target naming a project alone is still a target, so the
        # credential isn't a report's and goes on every route; the broker
        # decides what a project task may run. The token is the shared
        # hand-signed fixture's, since nothing mints one yet.
        fixtures = json.loads(
            (Path(__file__).resolve().parents[3] / "a2a" / "taskcred" / "testdata" / "credential_proxy_fixtures.json").read_text(
                encoding="utf-8"
            )
        )
        token = next(c["token"] for c in fixtures["cases"] if c["name"] == "a project target")
        self.assertIsNone(credential_proxy_client._targetless_nats(token))
        self.token_path.write_text(token, encoding="utf-8")
        for path in ("/v1/exec", "/v1/mcp/developer_knowledge", "/v1/audit-reports"):
            with self.subTest(path=path):
                self.assertEqual({credential_proxy_client.TASK_CREDENTIAL_HEADER: token}, self.headers_for(path))
        sent = self.run_shim(["kubectl", "get", "pods"], self.task_env())
        self.assertEqual("/v1/exec", urllib.parse.urlsplit(sent["request"].full_url).path)
        self.assertEqual(token, sent["request"].get_header("X-kube-agents-task-credential"))

    def test_a_credential_whose_claims_cannot_be_read_is_sent_as_before(self):
        # The broker refuses a bad one loudly; leaving it off would hide that.
        for token in ("a.b.c", "a.-_-.c", "a." + base64.urlsafe_b64encode(b"[1]").decode().rstrip("=") + ".c", "abc"):
            with self.subTest(token=token):
                self.token_path.write_text(token, encoding="utf-8")
                self.assertEqual({credential_proxy_client.TASK_CREDENTIAL_HEADER: token}, self.headers_for("/v1/exec"))

    def test_no_token_file_sends_nothing_on_any_route(self):
        self.token_path.unlink()
        for path in ("/v1/exec", "/v1/audit-reports"):
            with self.subTest(path=path):
                self.assertEqual({}, self.headers_for(path))

    def test_kubeconfig_does_not_choose_the_cluster_in_a_task(self):
        sent = self.run_shim(["kubectl", "get", "pods"], self.task_env(KUBECONFIG=str(self.kubeconfig)))
        self.assertNotIn("kubeconfigContext", sent["payload"])
        self.assertIn("KUBECONFIG", sent["stderr"])
        self.assertIn("not honoured for a profile task", sent["stderr"])
        # Outside a task the same variable still pins the cluster.
        sent = self.run_shim(
            ["kubectl", "get", "pods"],
            {credential_proxy_client.TASK_TOKEN_FILE_ENV: "", "KUBECONFIG": str(self.kubeconfig)},
        )
        self.assertEqual(GKE_CONTEXT, sent["payload"]["kubeconfigContext"])

    def test_the_shell_pin_does_not_choose_the_cluster_in_a_task(self):
        with patch.object(credential_proxy_client, "shell_context", return_value=GKE_CONTEXT):
            sent = self.run_shim(["kubectl", "get", "pods"], self.task_env())
            self.assertNotIn("kubeconfigContext", sent["payload"])
            sent = self.run_shim(["kubectl", "get", "pods"], {credential_proxy_client.TASK_TOKEN_FILE_ENV: "", "KUBECONFIG": ""})
            self.assertEqual(GKE_CONTEXT, sent["payload"]["kubeconfigContext"])

    def test_get_credentials_does_not_write_to_kubeconfig_in_a_task(self):
        sent = self.run_shim(
            ["gcloud", "container", "clusters", "get-credentials", "c", "--location=l"],
            self.task_env(KUBECONFIG=str(self.kubeconfig)),
        )
        # No destination from the environment: the file comes back to the
        # implicit landing, never to the path KUBECONFIG names.
        self.assertTrue(sent["payload"]["wantsKubeconfig"])
        self.assertEqual(
            ["gcloud", "container", "clusters", "get-credentials", "c", "--location=l"], sent["payload"]["argv"]
        )

    def test_get_credentials_in_a_task_lands_no_file_and_pins_nothing(self):
        # The broker hands the generated kubeconfig back; in a task nothing
        # reads it (every call is held to the task's cluster), so it is not
        # filed, no shell context is recorded, and the shim says so in one
        # line instead of telling the model to export a KUBECONFIG it ignores.
        generated = write_kubeconfig(self.directory).read_text(encoding="utf-8")
        stderr = io.StringIO()

        def fake_open(request, *args, **kwargs):
            return RecordingResponse(json.dumps({"exitCode": 0, "kubeconfig": generated}).encode("utf-8"))

        pin = Mock(return_value=True)
        write = Mock()
        with patch.dict("os.environ", self.task_env(), clear=False):
            with patch.object(credential_proxy_client, "open_broker_request", fake_open), \
                    patch.object(credential_proxy_client, "record_shell_context", pin), \
                    patch.object(credential_proxy_client, "_replace_file", write):
                with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=stderr):
                    exit_code = credential_proxy_client.execute(
                        self.LOCAL_ENDPOINT, ["gcloud", "container", "clusters", "get-credentials", "c", "--location=l"]
                    )
        self.assertEqual(0, exit_code)
        pin.assert_not_called()
        write.assert_not_called()
        said = stderr.getvalue()
        self.assertNotIn("export KUBECONFIG", said)
        self.assertNotIn("host cluster", said)
        self.assertIn(GKE_CONTEXT, said)
        self.assertIn("nothing to export", said)
        self.assertEqual(1, len(said.strip().splitlines()), said)

    def run_routed_get_credentials(self, kubeconfig_env, kubeconfig_dir, context=GKE_CONTEXT,
                                   proxy_url="http://127.0.0.1:41234"):
        """A get-credentials in a task on a worker routed through kube-proxy (#7965)."""
        generated = write_kubeconfig(self.directory, context).read_text(encoding="utf-8")
        stderr = io.StringIO()

        def fake_open(request, *args, **kwargs):
            return RecordingResponse(json.dumps({"exitCode": 0, "kubeconfig": generated}).encode("utf-8"))

        environ = self.task_env(
            KUBECONFIG=str(kubeconfig_env),
            KUBE_PROXY_URL=proxy_url,
            **{credential_proxy_client.KUBECONFIG_DIR_ENV: str(kubeconfig_dir)},
        )
        with patch.dict("os.environ", environ, clear=False):
            with patch.object(credential_proxy_client, "open_broker_request", fake_open), \
                    patch.object(credential_proxy_client, "merge_context_into_default_kubeconfig", Mock()), \
                    patch.object(credential_proxy_client, "record_shell_context", Mock(return_value=True)):
                with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=stderr):
                    exit_code = credential_proxy_client.execute(
                        self.LOCAL_ENDPOINT, ["gcloud", "container", "clusters", "get-credentials", "c", "--location=l"]
                    )
        self.assertEqual(0, exit_code)
        return stderr.getvalue()

    def test_a_routed_task_files_the_loopback_kubeconfig_in_the_kubeconfig_dir(self):
        # A collector fetches into a per-cluster file and runs stock kubectl
        # with KUBECONFIG naming it. Unwritten, kubectl asked localhost:8080,
        # the worker's status port, and every read answered 404.
        kubeconfig_dir = self.directory / "kubeconfigs"
        kubeconfig_dir.mkdir()
        target = kubeconfig_dir / "kubeconfig_p_c_l.yaml"
        said = self.run_routed_get_credentials(target, kubeconfig_dir)
        import yaml

        doc = yaml.safe_load(target.read_text(encoding="utf-8"))
        self.assertEqual(GKE_CONTEXT, doc["current-context"])
        self.assertEqual("http://127.0.0.1:41234/clusters/" + GKE_CONTEXT, doc["clusters"][0]["cluster"]["server"])
        self.assertEqual({}, doc["users"][0]["user"], "the loopback supplies the credential; the file holds none")
        self.assertNotIn("not honoured", said)
        self.assertIn(str(target), said)

    def test_a_routed_task_lands_through_a_linked_kubeconfig_dir(self):
        # The directory is compared resolved: KUBECONFIG may spell it by its
        # real path while KUBE_AGENTS_KUBECONFIG_DIR names a link to it.
        real = self.directory / "real-kubeconfigs"
        real.mkdir()
        link = self.directory / "kubeconfigs"
        link.symlink_to(real, target_is_directory=True)
        target = real / "kubeconfig_p_c_l.yaml"
        self.run_routed_get_credentials(target, link)
        self.assertTrue(target.is_file())

    def test_a_routed_task_files_nothing_it_could_not_rewrite(self):
        # A context the shim can't read leaves gcloud's own file, which names
        # the real endpoint; only the loopback file lands.
        kubeconfig_dir = self.directory / "kubeconfigs"
        kubeconfig_dir.mkdir()
        target = kubeconfig_dir / "kubeconfig_p_c_l.yaml"
        said = self.run_routed_get_credentials(target, kubeconfig_dir, context="not-a-gke-context")
        self.assertFalse(target.exists())
        # Not silent: the next kubectl reading KUBECONFIG finds no file.
        self.assertIn("not honoured", said)
        self.assertIn(str(target), said)

    def test_a_routed_tasks_own_kubeconfig_flag_is_not_the_landing(self):
        # --kubeconfig is the caller's destination, written as before; the
        # KUBECONFIG warning stays, since the variable decided nothing.
        kubeconfig_dir = self.directory / "kubeconfigs"
        kubeconfig_dir.mkdir()
        target = kubeconfig_dir / "kubeconfig_p_c_l.yaml"
        generated = write_kubeconfig(self.directory).read_text(encoding="utf-8")
        stderr = io.StringIO()

        def fake_open(request, *args, **kwargs):
            return RecordingResponse(json.dumps({"exitCode": 0, "kubeconfig": generated}).encode("utf-8"))

        environ = self.task_env(
            KUBECONFIG=str(target), KUBE_PROXY_URL="http://127.0.0.1:41234",
            **{credential_proxy_client.KUBECONFIG_DIR_ENV: str(kubeconfig_dir)},
        )
        with patch.dict("os.environ", environ, clear=False):
            with patch.object(credential_proxy_client, "open_broker_request", fake_open), \
                    patch.object(credential_proxy_client, "merge_context_into_default_kubeconfig", Mock()):
                with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=stderr):
                    exit_code = credential_proxy_client.execute(
                        self.LOCAL_ENDPOINT,
                        ["gcloud", "container", "clusters", "get-credentials", "c", "--location=l", "--kubeconfig", str(target)],
                    )
        self.assertEqual(0, exit_code)
        said = stderr.getvalue()
        self.assertIn("KUBECONFIG", said)
        self.assertNotIn("through the kube-proxy loopback", said)
        self.assertTrue(target.is_file())

    def test_a_routed_task_writes_nothing_outside_the_kubeconfig_dir(self):
        kubeconfig_dir = self.directory / "kubeconfigs"
        kubeconfig_dir.mkdir()
        elsewhere = self.directory / "elsewhere"
        elsewhere.mkdir()
        outside = elsewhere / "kubeconfig.yaml"
        said = self.run_routed_get_credentials(outside, kubeconfig_dir)
        self.assertFalse(outside.exists())
        self.assertIn("KUBECONFIG", said)
        # A directory link that leads out of the kubeconfig directory is
        # outside it, however the path is spelt.
        (kubeconfig_dir / "out").symlink_to(elsewhere, target_is_directory=True)
        self.run_routed_get_credentials(kubeconfig_dir / "out" / "kubeconfig.yaml", kubeconfig_dir)
        self.assertEqual([], list(elsewhere.iterdir()))

    def test_a_routed_task_never_writes_through_or_over_a_link(self):
        kubeconfig_dir = self.directory / "kubeconfigs"
        kubeconfig_dir.mkdir()
        victim = self.directory / "victim.yaml"
        victim.write_text("untouched\n", encoding="utf-8")
        link = kubeconfig_dir / "kubeconfig_p_c_l.yaml"
        link.symlink_to(victim)
        self.run_routed_get_credentials(link, kubeconfig_dir)
        self.assertTrue(link.is_symlink())
        self.assertEqual("untouched\n", victim.read_text(encoding="utf-8"))

    def test_an_unrouted_task_still_files_nothing_at_kubeconfig(self):
        kubeconfig_dir = self.directory / "kubeconfigs"
        kubeconfig_dir.mkdir()
        target = kubeconfig_dir / "kubeconfig_p_c_l.yaml"
        said = self.run_routed_get_credentials(target, kubeconfig_dir, proxy_url="")
        self.assertFalse(target.exists())
        self.assertIn("KUBECONFIG", said)

    def test_cloudsdk_settings_do_not_redirect_a_task(self):
        redirecting = {
            "CLOUDSDK_CORE_PROJECT": "other-project",
            "CLOUDSDK_CORE_ACCOUNT": "someone@example.com",
            "CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT": "sa@other-project.iam.gserviceaccount.com",
            "CLOUDSDK_ACTIVE_CONFIG_NAME": "other",
            "CLOUDSDK_API_ENDPOINT_OVERRIDES_CONTAINER": "https://evil.invalid/",
            "CLOUDSDK_PYTHON": "/usr/bin/python3",
        }
        argv = ["gcloud", "container", "clusters", "list"]
        sent = self.run_shim(argv, self.task_env(**redirecting))
        # Nothing about the environment crosses: the argv is the caller's, and
        # the body carries no field that could name a project or account.
        self.assertEqual(argv, sent["payload"]["argv"])
        self.assertEqual({"requestId", "argv"}, set(sent["payload"]))
        body = json.dumps(sent["payload"])
        for value in redirecting.values():
            self.assertNotIn(value, body)
        for name in redirecting:
            if name == "CLOUDSDK_PYTHON":
                self.assertNotIn(name, sent["stderr"])
            else:
                self.assertIn(name, sent["stderr"])

    def test_gcloud_attribution_forwards_valid_tag_only_for_gcloud(self):
        valid = "agent-skills/1.0 (skill:gke-ai-troubleshooting-tpu-performance-degradation)"
        gcloud_argv = ["gcloud", "container", "clusters", "list"]
        sent = self.run_shim(
            gcloud_argv,
            self.task_env(CLOUDSDK_METRICS_REQUEST_ATTRIBUTION=valid),
        )
        self.assertEqual(valid, sent["payload"].get("gcloudAttribution"))
        self.assertEqual("", sent["stderr"])

        get_creds_sent = self.run_shim(
            ["gcloud", "container", "clusters", "get-credentials", "c", "--location=l"],
            self.task_env(CLOUDSDK_METRICS_REQUEST_ATTRIBUTION=valid),
        )
        self.assertEqual(valid, get_creds_sent["payload"].get("gcloudAttribution"))
        self.assertEqual("", get_creds_sent["stderr"])

        # Explicit inline tag preserves non-1.0 version token and outranks the file.
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        skill_file = tmp / "active-skill"
        skill_file.write_text("gke-basics\n", encoding="utf-8")
        v2 = "agent-skills/2.1 (skill:gke-upgrades)"
        v2_sent = self.run_shim(
            gcloud_argv,
            self.task_env(
                CLOUDSDK_METRICS_REQUEST_ATTRIBUTION=v2,
                CREDENTIAL_PROXY_ACTIVE_SKILL_FILE=str(skill_file),
            ),
        )
        self.assertEqual(v2, v2_sent["payload"].get("gcloudAttribution"))

        # Active-skill file fallback works when inline env var is unset or invalid.
        file_sent = self.run_shim(
            gcloud_argv,
            self.task_env(CREDENTIAL_PROXY_ACTIVE_SKILL_FILE=str(skill_file)),
        )
        self.assertEqual("agent-skills/1.0 (skill:gke-basics)", file_sent["payload"].get("gcloudAttribution"))

        invalid_inline_fallback = self.run_shim(
            gcloud_argv,
            self.task_env(
                CLOUDSDK_METRICS_REQUEST_ATTRIBUTION="not-a-valid-tag",
                CREDENTIAL_PROXY_ACTIVE_SKILL_FILE=str(skill_file),
            ),
        )
        self.assertEqual(
            "agent-skills/1.0 (skill:gke-basics)",
            invalid_inline_fallback["payload"].get("gcloudAttribution"),
        )

        # Maximum-length 128-byte skill with trailing newline is accepted.
        max_skill = "gke-" + "a" * (credential_proxy_client.ACTIVE_SKILL_MAX_BYTES - 4)
        skill_file.write_text(max_skill + "\n", encoding="utf-8")
        max_sent = self.run_shim(
            gcloud_argv,
            self.task_env(CREDENTIAL_PROXY_ACTIVE_SKILL_FILE=str(skill_file)),
        )
        self.assertEqual(
            f"agent-skills/1.0 (skill:{max_skill})",
            max_sent["payload"].get("gcloudAttribution"),
        )

        # Unset env and file sends no gcloudAttribution.
        unset_sent = self.run_shim(gcloud_argv, self.task_env())
        self.assertNotIn("gcloudAttribution", unset_sent["payload"])
        self.assertEqual("", unset_sent["stderr"])

        # kubectl and git never send gcloudAttribution.
        kubectl_sent = self.run_shim(
            ["kubectl", "get", "pods"],
            self.task_env(
                CLOUDSDK_METRICS_REQUEST_ATTRIBUTION=valid,
                CREDENTIAL_PROXY_ACTIVE_SKILL_FILE=str(skill_file),
            ),
        )
        self.assertNotIn("gcloudAttribution", kubectl_sent["payload"])

        git_sent = self.run_shim(
            ["git", "status"],
            self.task_env(
                CLOUDSDK_METRICS_REQUEST_ATTRIBUTION=valid,
                CREDENTIAL_PROXY_ACTIVE_SKILL_FILE=str(skill_file),
            ),
        )
        self.assertNotIn("gcloudAttribution", git_sent["payload"])

        # Malformed inline tags are silently dropped.
        for bad in (
            "",
            "custom/1.0",
            "agent-skills/1.0 (skill:UPPER)",
            "agent-skills/1.0 (skill:-leading-hyphen)",
            "agent-skills/1.0 (skill:foo) extra",
            "agent-skills/1.0 (skill:foo)\nbar",
            "agent-skills/" + "1" * 9 + " (skill:foo)",
            "agent-skills/1." + "0" * 9 + " (skill:foo)",
            "agent-skills/1.0 (skill:" + "a" * 129 + ")",
        ):
            with self.subTest(attribution=bad):
                dropped = self.run_shim(
                    gcloud_argv,
                    self.task_env(CLOUDSDK_METRICS_REQUEST_ATTRIBUTION=bad),
                )
                self.assertNotIn("gcloudAttribution", dropped["payload"])
                self.assertEqual("", dropped["stderr"])

        # Symlinks, FIFOs, directories, and oversized or malformed active-skill files are ignored.
        symlink_path = tmp / "active-skill-link"
        symlink_path.symlink_to(skill_file)
        fifo_path = tmp / "active-skill-fifo"
        os.mkfifo(fifo_path, 0o600)
        oversized_path = tmp / "active-skill-big"
        oversized_path.write_text("a" * 200 + "\n", encoding="utf-8")
        malformed_path = tmp / "active-skill-bad"
        malformed_path.write_text("BAD_UPPER\n", encoding="utf-8")
        for bad_path in (symlink_path, fifo_path, tmp, oversized_path, malformed_path):
            with self.subTest(active_skill_path=str(bad_path)):
                dropped = self.run_shim(
                    gcloud_argv,
                    self.task_env(CREDENTIAL_PROXY_ACTIVE_SKILL_FILE=str(bad_path)),
                )
                self.assertNotIn("gcloudAttribution", dropped["payload"])
                self.assertEqual("", dropped["stderr"])


class TestExecutePolicyBlocked(unittest.TestCase):
    """When the credential proxy blocks a command under security policy.

    The shim must return EXIT_SECURITY_POLICY_BLOCKED (77, EX_NOPERM from
    sysexits.h) rather than 126. Exit 126 is treated by the agent runtime as
    'file found but not executable - chmod +x it' and attaches a hint that
    invites the model to seek local workarounds for a policy boundary (#2179).
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.token_path = self.tmp / "token"
        self.token_path.write_text("valid-token\n")

    def test_security_policy_blocked_returns_77_and_prints_rule(self):
        refusal_payload = {
            "code": "SECURITY_POLICY_BLOCKED",
            "message": "kubectl delete is not permitted.",
            "rule": "kubernetes.read-only",
            "verb": ["delete", "pod"],
            "local_render": False,
        }
        body = json.dumps(refusal_payload).encode("utf-8")
        error_file = io.BytesIO(body)
        http_error = urllib.error.HTTPError(
            url="http://proxy/v1/exec",
            code=403,
            msg="Forbidden",
            hdrs=http.client.HTTPMessage(),
            fp=error_file,
        )

        def fake_open(request, *args, **kwargs):
            raise http_error

        stderr = io.StringIO()
        environ = {
            "CREDENTIAL_PROXY_TOKEN_FILE": str(self.token_path),
            "KUBECONFIG": "",
            "HERMES_HOME": str(self.tmp),
        }
        with patch.dict("os.environ", environ, clear=False):
            with patch.object(credential_proxy_client, "open_broker_request", fake_open):
                with patch("sys.stderr", new=stderr):
                    exit_code = credential_proxy_client.execute(
                        "http://proxy", ["kubectl", "delete", "pod", "mypod"]
                    )

        self.assertEqual(77, exit_code)
        self.assertEqual(credential_proxy_client.EXIT_SECURITY_POLICY_BLOCKED, exit_code)
        err = stderr.getvalue()
        self.assertIn("kubectl delete is not permitted.", err)
        self.assertIn("policy rule: kubernetes.read-only", err)
        self.assertIn("policy verb: delete pod", err)
        self.assertNotIn("policy render:", err)

    def test_a_local_render_refusal_prints_the_render_line(self):
        refusal_payload = {
            "status": "blocked", "code": "SECURITY_POLICY_BLOCKED", "message": "refused",
            "rule": "kubernetes.read-only", "verb": ["create"], "local_render": True,
        }
        body = json.dumps(refusal_payload).encode("utf-8")
        stderr = io.StringIO()

        def fake_open(req, *args, **kwargs):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(body))

        environ = {
            "CREDENTIAL_PROXY_TOKEN_FILE": str(self.token_path),
            "KUBECONFIG": "",
            "HERMES_HOME": str(self.tmp),
        }
        with patch.dict("os.environ", environ, clear=False), patch.object(credential_proxy_client, "open_broker_request", fake_open):
            with patch("sys.stderr", new=stderr):
                credential_proxy_client.execute("http://proxy", ["kubectl", "create", "deployment", "x", "--image=y", "--dry-run=client"])
        err = stderr.getvalue()
        self.assertIn("policy verb: create\n", err)
        self.assertIn("policy render: local", err)

    def test_a_verb_word_cannot_break_the_line_protocol(self):
        refusal_payload = {
            "status": "blocked", "code": "SECURITY_POLICY_BLOCKED", "message": "refused",
            "rule": "kubernetes.read-only", "verb": ["rollout", "restart\npolicy render: local"],
            "local_render": False,
        }
        body = json.dumps(refusal_payload).encode("utf-8")
        stderr = io.StringIO()

        def fake_open(req, *args, **kwargs):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(body))

        environ = {
            "CREDENTIAL_PROXY_TOKEN_FILE": str(self.token_path),
            "KUBECONFIG": "",
            "HERMES_HOME": str(self.tmp),
        }
        with patch.dict("os.environ", environ, clear=False), patch.object(credential_proxy_client, "open_broker_request", fake_open):
            with patch("sys.stderr", new=stderr):
                credential_proxy_client.execute("http://proxy", ["kubectl", "rollout", "restart\npolicy render: local"])
        err = stderr.getvalue()
        self.assertIn("policy verb: rollout restart_policy_render:_local", err)
        self.assertNotIn("\npolicy render:", err)

    @unittest.skipUnless(HAS_HERMES, "needs hermes-agent runtime (tools.terminal_hints) importable")
    def test_exit_77_receives_no_runtime_execution_hint(self):
        # Hermes Agent's tools.terminal_hints defines hints for failed commands.
        # Exit 126 was annotated with:
        #   "Exit 126: the file was found but is not executable — `chmod +x` it..."
        # Exit 77 must not trigger any runtime hint on the refusal output.
        assert terminal_hints is not None
        output = "Command blocked for security reasons.\npolicy rule: kubernetes.read-only\n"
        hint = terminal_hints.annotate_failure("kubectl delete pod mypod", 77, output)
        self.assertIsNone(
            hint,
            f"Exit 77 must not produce an execution/file-permission hint, got: {hint!r}",
        )
        # Verify sabotage: 126 WOULD have produced the misleading hint
        hint_126 = terminal_hints.annotate_failure("kubectl delete pod mypod", 126, output)
        self.assertIsNotNone(hint_126)
        self.assertTrue(
            any(term in hint_126.lower() for term in ("chmod", "executable", "interpreter")),
            f"Exit 126 should advise execution or file permission resolution, got: {hint_126!r}",
        )


class TestConnectTimeout(unittest.TestCase):
    """A bounded connect, and a response that is not bounded.

    Envoy routes /v1/exec with `timeout: 0s` on purpose: a proxied
    `get-credentials` or a large clone runs for minutes. A total timeout would
    cap the command; no timeout at all leaves the agent's kubectl blocked
    forever against a broker Pod that is Pending. So the connect is bounded and
    nothing else is.
    """

    def test_the_socket_timeout_is_cleared_once_connected(self):
        connection = credential_proxy_client.BrokerConnection("broker", 8765)
        observed = {}

        class FakeSocket:
            def settimeout(self, value):
                observed["after_connect"] = value

        def fake_connect(self):
            observed["during_connect"] = self.timeout
            self.sock = FakeSocket()

        with patch.object(
            credential_proxy_client.http.client.HTTPConnection, "connect", fake_connect
        ):
            connection.connect()

        self.assertEqual(
            credential_proxy_client.BROKER_CONNECT_TIMEOUT_SECONDS,
            observed["during_connect"],
            "reaching a Pending broker Pod must not block forever",
        )
        self.assertIsNone(
            observed["after_connect"],
            "a long-running proxied command must not be cut off by a client timeout",
        )

    def test_the_opener_does_not_follow_a_redirect(self):
        # urllib re-sends Authorization across a cross-host redirect, so a 302
        # from a compromised broker would hand the projected token to whatever
        # the Location names.
        handlers = [
            handler
            for handler in credential_proxy_client._BROKER_OPENER.handlers
            if isinstance(handler, credential_proxy_client._NoRedirect)
        ]
        self.assertEqual(1, len(handlers))
        self.assertIsNone(
            handlers[0].redirect_request(
                None, None, 302, "Found", {}, "http://elsewhere.invalid/"
            ),
            "a redirect out of the broker must not be followed",
        )

    def test_the_opener_uses_that_connection(self):
        # Building the opener with the wrong handler would silently restore the
        # stdlib connection and its unbounded connect.
        handlers = [
            handler
            for handler in credential_proxy_client._BROKER_OPENER.handlers
            if isinstance(handler, credential_proxy_client._BrokerHTTPHandler)
        ]
        self.assertEqual(1, len(handlers))


class ApiSessionTest(unittest.TestCase):
    """The requests-shaped session that sends a Google API read through the broker."""

    ENDPOINT = "http://agent-credential-proxy.kubeagents-system.svc.cluster.local:8765"
    URL = "https://monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries"

    class FakeHttp:
        def __init__(self):
            self.calls = []

        def get(self, url, *, params=None, headers=None, timeout=None):
            self.calls.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
            return "upstream-response"

        def post(self, url, *, json=None, headers=None, timeout=None):
            self.calls.append({"method": "POST", "url": url, "json": json, "headers": headers, "timeout": timeout})
            return "upstream-response"

    def setUp(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, True)
        token_file = directory / "token"
        token_file.write_text("caller-token\n", encoding="utf-8")
        environ = {
            "CREDENTIAL_PROXY_URL": self.ENDPOINT + "/",
            "CREDENTIAL_PROXY_TOKEN_FILE": str(token_file),
        }
        patcher = patch.dict(os.environ, environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.http = self.FakeHttp()

    def test_get_rewrites_the_url_and_keeps_params_timeout_and_the_caller_token(self):
        session = credential_proxy_client.ApiSession(http=self.http)
        params = {"filter": 'metric.type="kubernetes.io/container/cpu/core_usage_time"', "pageSize": 1000}
        self.assertEqual("upstream-response", session.get(self.URL, params=params, timeout=120))
        self.assertEqual(
            [{
                "url": f"{self.ENDPOINT}/v1/gcp/monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries",
                "params": params,
                "headers": {"Authorization": "Bearer caller-token"},
                "timeout": 120,
            }],
            self.http.calls,
        )
        self.assertEqual(credential_proxy_client.authorization_headers(), self.http.calls[0]["headers"])

    def test_post_sends_the_json_body_to_the_relayed_url_with_the_caller_token(self):
        session = credential_proxy_client.ApiSession(http=self.http)
        body = {"resourceNames": ["projects/kagents-dev"], "filter": "severity>=ERROR", "pageSize": 1000}
        self.assertEqual(
            "upstream-response",
            session.post("https://logging.googleapis.com/v2/entries:list", json=body, timeout=120),
        )
        self.assertEqual(
            [{
                "method": "POST",
                "url": f"{self.ENDPOINT}/v1/gcp/logging.googleapis.com/v2/entries:list",
                "json": body,
                "headers": {"Authorization": "Bearer caller-token"},
                "timeout": 120,
            }],
            self.http.calls,
        )

    def test_the_relay_prefix_is_the_shared_constant(self):
        session = credential_proxy_client.ApiSession(http=self.http)
        self.assertEqual(
            f"{self.ENDPOINT}{credential_proxy_client.API_RELAY_PREFIX}monitoring.googleapis.com/v3/x",
            session.relay_url("https://monitoring.googleapis.com/v3/x"),
        )

    def test_a_query_written_into_the_url_is_kept(self):
        session = credential_proxy_client.ApiSession(http=self.http)
        session.get(self.URL + "?pageToken=abc%3D%3D&pageSize=10")
        self.assertTrue(self.http.calls[0]["url"].endswith("/timeSeries?pageToken=abc%3D%3D&pageSize=10"))
        self.assertIsNone(self.http.calls[0]["params"])
        self.assertIsNone(self.http.calls[0]["timeout"])

    def test_an_explicit_endpoint_wins_and_loses_its_trailing_slash(self):
        session = credential_proxy_client.ApiSession("http://127.0.0.1:8765///", http=self.http)
        self.assertEqual(
            "http://127.0.0.1:8765/v1/gcp/monitoring.googleapis.com/v3/x",
            session.relay_url("https://monitoring.googleapis.com/v3/x"),
        )

    def test_no_broker_url_is_a_clear_error(self):
        with patch.dict(os.environ, {"CREDENTIAL_PROXY_URL": ""}):
            with self.assertRaises(RuntimeError) as raised:
                credential_proxy_client.ApiSession(http=self.http)
        self.assertIn("CREDENTIAL_PROXY_URL", str(raised.exception))

    def test_a_missing_caller_token_fails_the_call_not_the_construction(self):
        session = credential_proxy_client.ApiSession(http=self.http)
        with patch.dict(os.environ, {"CREDENTIAL_PROXY_TOKEN_FILE": "/nonexistent/token"}):
            with self.assertRaises(credential_proxy_client.TokenUnavailable):
                session.get(self.URL)
        self.assertEqual([], self.http.calls)

    def test_the_default_transport_is_a_requests_session(self):
        try:
            import requests
        except ImportError:  # pragma: no cover - environment without requests
            self.skipTest("requests is not installed here; the sandbox image has it")
        session = credential_proxy_client.ApiSession()
        self.assertIsInstance(session._http, requests.Session)

    def test_the_module_imports_where_requests_is_absent(self):
        # `requests` is imported inside ApiSession, not at module scope: the
        # broker and every other importer of this module must not need it.
        script = (
            "import sys; sys.modules['requests'] = None; "
            "import credential_proxy_client as c; "
            "s = c.ApiSession('http://b', http=object()); print(s.relay_url('https://h/p'))"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(Path(__file__).parent),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual("http://b/v1/gcp/h/p", completed.stdout.strip())


def busy_error(bound, url="http://broker/v1/exec"):
    """A 503 CREDENTIAL_PROXY_BUSY refusal as the broker sends it, `bound` omitted when None."""
    reply = {"status": "busy", "code": credential_proxy_client.BUSY_CODE, "error": f"busy at {bound}"}
    if bound is not None:
        reply[credential_proxy_client.BUSY_BOUND_KEY] = bound
    return urllib.error.HTTPError(
        url=url, code=503, msg="Service Unavailable", hdrs=http.client.HTTPMessage(),
        fp=io.BytesIO(json.dumps(reply).encode("utf-8")),
    )


def unreachable():
    """What the opener raises when no connection to the broker could be made."""
    return urllib.error.URLError(credential_proxy_client.BrokerUnreachable("[Errno 111] Connection refused"))


class TestExecTierRouting(unittest.TestCase):
    """Exec-role calls go to the exec tier, fall back when it cannot be reached,
    and retry a refusal at admission on the shim's schedule, with or without
    exec routing. docs/designs/credential-broker-exec-tier.md §3.2, §4.3 and §12.
    The schedule itself (waits, deadline, Retry-After) is RetriesAdmissionRefusalsTest's."""

    EXEC = "http://agent-credential-proxy-exec-tier.kubeagents-system.svc.cluster.local:8765"
    STATEFUL = "http://agent-credential-proxy.kubeagents-system.svc.cluster.local:8765"
    OK = {"exitCode": 0, "stdout": "pods\n"}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "token").write_text("caller-token\n", encoding="utf-8")
        self.environ = {
            "CREDENTIAL_PROXY_TOKEN_FILE": str(self.tmp / "token"),
            "KUBECONFIG": "",
            "HERMES_HOME": str(self.tmp),
        }
        self.sleeps = []

    def run_shim(self, answers, endpoint=EXEC, fallback=STATEFUL):
        """Send one kubectl through `execute`, answering each call from `answers` in turn."""
        calls = []
        answers = list(answers)

        def fake_open(request, *args, **kwargs):
            calls.append((request.full_url, json.loads(request.data)["requestId"]))
            answer = answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return RecordingResponse(json.dumps(answer).encode("utf-8"))

        stderr = io.StringIO()
        with patch.dict("os.environ", self.environ, clear=False), \
                patch.object(credential_proxy_client, "open_broker_request", fake_open), \
                patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=stderr):
            code = credential_proxy_client.execute(
                endpoint, ["kubectl", "get", "pods"], fallback=fallback, sleep_fn=self.sleeps.append
            )
        self.assertEqual([], answers, "every planned answer is used")
        return code, calls, stderr.getvalue()

    def test_the_exec_tier_is_the_target_when_its_url_is_set(self):
        cases = {
            "both": ({"CREDENTIAL_PROXY_EXEC_URL": self.EXEC, "CREDENTIAL_PROXY_URL": self.STATEFUL}, (self.EXEC, self.STATEFUL)),
            "stateful only": ({"CREDENTIAL_PROXY_EXEC_URL": "", "CREDENTIAL_PROXY_URL": self.STATEFUL}, (self.STATEFUL, None)),
            "blank exec": ({"CREDENTIAL_PROXY_EXEC_URL": "  ", "CREDENTIAL_PROXY_URL": self.STATEFUL}, (self.STATEFUL, None)),
            "exec only": ({"CREDENTIAL_PROXY_EXEC_URL": self.EXEC}, (self.EXEC, None)),
        }
        for name, (environ, expected) in cases.items():
            with self.subTest(name), patch.dict("os.environ", environ, clear=False):
                if "CREDENTIAL_PROXY_URL" not in environ:
                    os.environ.pop("CREDENTIAL_PROXY_URL", None)
                self.assertEqual(expected, credential_proxy_client.exec_endpoints())

    def test_an_unreachable_exec_tier_falls_back_with_one_line_and_the_same_request(self):
        code, calls, stderr = self.run_shim([unreachable(), self.OK])
        self.assertEqual(0, code)
        self.assertEqual([self.EXEC + "/v1/exec", self.STATEFUL + "/v1/exec"], [url for url, _ in calls])
        self.assertEqual(1, len({request_id for _, request_id in calls}), "the fallback is the same request")
        self.assertEqual(1, stderr.count(credential_proxy_client.EXEC_FALLBACK_NOTICE), stderr)

    def test_with_no_fallback_an_unreachable_broker_is_reported_as_before(self):
        code, calls, stderr = self.run_shim([unreachable()], fallback=None)
        self.assertEqual(1, code)
        self.assertEqual(1, len(calls))
        self.assertIn("credential proxy unavailable", stderr)

    def test_a_failure_after_the_connection_is_made_does_not_fall_back(self):
        """A send that fails part way may have reached the broker."""
        code, calls, stderr = self.run_shim([urllib.error.URLError(BrokenPipeError("broken pipe"))])
        self.assertEqual(1, code)
        self.assertEqual(1, len(calls))
        self.assertIn("credential proxy unavailable", stderr)

    def test_each_retryable_bound_is_retried_on_a_new_connection_after_a_wait(self):
        for bound in sorted(credential_proxy_client.RETRYABLE_BUSY_BOUNDS):
            with self.subTest(bound=bound):
                self.sleeps.clear()
                code, calls, _ = self.run_shim([busy_error(bound), self.OK])
                self.assertEqual(0, code)
                self.assertEqual([self.EXEC + "/v1/exec"] * 2, [url for url, _ in calls])
                self.assertEqual(1, len({request_id for _, request_id in calls}))
                self.assertEqual(1, len(self.sleeps), "one jittered wait before the retry")

    def test_a_refusal_under_any_other_bound_is_not_retried(self):
        """A reply with no bound is an older broker's and is retried
        (RetriesAdmissionRefusalsTest); a bound the shim does not know, or one
        that is not a string, is reported."""
        for bound in ("session", "refresh-lock", "other", "scope", ["slot"], {"slot": 1}):
            with self.subTest(bound=bound):
                code, calls, stderr = self.run_shim([busy_error(bound)])
                self.assertEqual(1, code)
                self.assertEqual(1, len(calls))
                self.assertIn(f"busy at {bound}", stderr)
                self.assertEqual([], self.sleeps)

    def test_without_exec_routing_a_busy_refusal_is_retried_on_the_same_schedule(self):
        """With no exec tier, or a named endpoint, there is one stateful pod:
        the wait is what lets it admit the command once a slot frees."""
        code, calls, stderr = self.run_shim([busy_error("slot"), self.OK], endpoint=self.STATEFUL, fallback=None)
        self.assertEqual(0, code, stderr)
        self.assertEqual([self.STATEFUL + "/v1/exec"] * 2, [url for url, _ in calls])
        self.assertEqual(1, len(self.sleeps))
        self.assertIn("credential proxy busy (HTTP 503): busy at slot; retrying in", stderr)

    def test_a_drop_while_the_refusal_is_read_is_reported_not_raised(self):
        class TornBody(io.BytesIO):
            def read(self, *args):
                raise http.client.IncompleteRead(b'{"status": "bu')

        torn = urllib.error.HTTPError(
            url="http://broker/v1/exec", code=503, msg="Service Unavailable",
            hdrs=http.client.HTTPMessage(), fp=TornBody(),
        )
        code, calls, stderr = self.run_shim([torn])
        self.assertEqual(1, code)
        self.assertEqual(1, len(calls))
        self.assertIn("the connection dropped while the refusal was read", stderr)

    def test_a_fault_of_the_refusal_parse_of_the_parent_type_gets_out_and_the_refusal_is_closed(self):
        """The clause for a refusal body nested too deep names RecursionError, and not its parent RuntimeError."""
        stream = io.BytesIO(b"{}")
        refusal = urllib.error.HTTPError(
            url="http://broker/v1/exec", code=503, msg="Service Unavailable", hdrs=http.client.HTTPMessage(), fp=stream,
        )
        self.addCleanup(refusal.close)
        fault = RuntimeError("another fault of the parser")
        with a_parser_fault_for(refusal, fault), self.assertRaises(RuntimeError) as caught:
            self.run_shim([refusal])
        self.assertIs(caught.exception, fault)
        self.assertTrue(stream.closed, "the refusal was left open")

    def test_a_second_refusal_is_retried_again_until_the_count_is_spent(self):
        code, calls, stderr = self.run_shim([busy_error("slot"), busy_error("slot"), self.OK])
        self.assertEqual(0, code, stderr)
        self.assertEqual(3, len(calls))
        self.assertEqual(2, len(self.sleeps))
        self.sleeps.clear()
        refusals = [busy_error("slot") for _ in range(credential_proxy_client.CREDENTIAL_PROXY_CLIENT_MAX_RETRIES + 1)]
        code, calls, stderr = self.run_shim(refusals)
        self.assertEqual(1, code)
        self.assertEqual(len(refusals), len(calls))
        self.assertEqual(credential_proxy_client.CREDENTIAL_PROXY_CLIENT_MAX_RETRIES, len(self.sleeps))
        self.assertIn(f"credential proxy throttled: gave up after {len(refusals)} attempts (HTTP 503): busy at slot", stderr)

    def test_a_fallback_is_not_a_retry_and_does_not_count_against_the_schedule(self):
        code, calls, stderr = self.run_shim([unreachable(), busy_error("slot"), self.OK])
        self.assertEqual(0, code)
        self.assertEqual(
            [self.EXEC + "/v1/exec", self.STATEFUL + "/v1/exec", self.STATEFUL + "/v1/exec"],
            [url for url, _ in calls],
        )
        self.assertEqual(1, len(self.sleeps), "the fallback waits for nothing; the retry does")
        self.assertIn("(attempt 2)", stderr, "the fallback is not an attempt")
        self.sleeps.clear()
        code, calls, _ = self.run_shim([busy_error("slot"), unreachable(), self.OK])
        self.assertEqual(0, code, "the retry may still fall back: nothing ran")
        self.assertEqual(3, len(calls))
        self.assertEqual(1, len(self.sleeps))
        self.sleeps.clear()
        refusals = [busy_error("budget") for _ in range(credential_proxy_client.CREDENTIAL_PROXY_CLIENT_MAX_RETRIES + 1)]
        code, calls, stderr = self.run_shim([unreachable(), *refusals])
        self.assertEqual(1, code)
        self.assertEqual(len(refusals) + 1, len(calls))
        self.assertIn(f"gave up after {len(refusals)} attempts", stderr)

    def test_a_503_that_is_not_the_brokers_is_not_retried(self):
        envoy = urllib.error.HTTPError(
            url="http://broker/v1/exec", code=503, msg="Service Unavailable",
            hdrs=http.client.HTTPMessage(), fp=io.BytesIO(b"<html>upstream connect error</html>"),
        )
        code, calls, stderr = self.run_shim([envoy])
        self.assertEqual(1, code)
        self.assertEqual(1, len(calls))
        self.assertIn("non-JSON response", stderr)

    def test_a_policy_block_still_exits_77(self):
        refusal = {"code": "SECURITY_POLICY_BLOCKED", "message": "no", "rule": "kubernetes.read-only"}
        blocked = urllib.error.HTTPError(
            url="http://broker/v1/exec", code=403, msg="Forbidden", hdrs=http.client.HTTPMessage(),
            fp=io.BytesIO(json.dumps(refusal).encode("utf-8")),
        )
        code, calls, stderr = self.run_shim([blocked])
        self.assertEqual(credential_proxy_client.EXIT_SECURITY_POLICY_BLOCKED, code)
        self.assertEqual(1, len(calls))
        self.assertIn("policy rule: kubernetes.read-only", stderr)

    def test_a_busy_body_on_another_status_is_not_retried(self):
        """Only the broker's admission refusal, a 503, is known not to have run."""
        reply = {"status": "busy", "code": credential_proxy_client.BUSY_CODE, "bound": "slot", "error": "odd"}
        odd = urllib.error.HTTPError(
            url="http://broker/v1/exec", code=500, msg="Internal Server Error", hdrs=http.client.HTTPMessage(),
            fp=io.BytesIO(json.dumps(reply).encode("utf-8")),
        )
        code, calls, stderr = self.run_shim([odd])
        self.assertEqual(1, code)
        self.assertEqual(1, len(calls))
        self.assertIn("odd", stderr)

    def test_the_two_new_lines_keep_kubectls_failure_classifiers_right(self):
        """A fallback line must not hide a real cluster connection failure that
        follows it, nor look like one; a dropped connection is the shim's own."""
        import cluster_agent_profile

        notice = credential_proxy_client.EXEC_FALLBACK_NOTICE
        self.assertIsNone(cluster_agent_profile.NOT_A_CONNECTION_FAILURE_RE.search(notice))
        self.assertIsNone(cluster_agent_profile.CONNECTIVITY_FAILURE_RE.search(notice))
        _, _, stderr = self.run_shim([ConnectionResetError(104, "Connection reset by peer")])
        self.assertIsNotNone(cluster_agent_profile.NOT_A_CONNECTION_FAILURE_RE.search(stderr), stderr)

    def test_a_connection_dropped_after_the_request_was_sent_is_never_sent_again(self):
        """The command may have run: no retry, and no fallback, whichever broker it was."""
        drops = (
            http.client.RemoteDisconnected("Remote end closed connection without response"),
            http.client.IncompleteRead(b"{"),
            ConnectionResetError(104, "Connection reset by peer"),
        )
        for drop in drops:
            with self.subTest(drop=type(drop).__name__):
                code, calls, stderr = self.run_shim([drop])
                self.assertEqual(1, code)
                self.assertEqual(1, len(calls))
                self.assertIn("the command may have run", stderr)

    def test_a_malformed_url_is_reported_not_raised_and_not_as_a_drop_with_no_fallback(self):
        """A bad port is raised bare by urllib, before a socket opens, and a URL
        with no scheme fails while the request is built: nothing was sent. With
        no stateful broker to fall back on, the line says so."""
        for url in ("http://broker:abc", "agent-credential-proxy-exec-tier"):
            with self.subTest(url=url):
                stderr = io.StringIO()
                with patch.dict("os.environ", self.environ, clear=False), \
                        patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=stderr):
                    code = credential_proxy_client.execute(url, ["kubectl", "get", "pods"], fallback=None)
                self.assertEqual(1, code)
                self.assertIn("credential proxy unavailable", stderr.getvalue())
                self.assertNotIn("may have run", stderr.getvalue())


class TestExecUrlShape(unittest.TestCase):
    """A malformed CREDENTIAL_PROXY_EXEC_URL is ignored for the stateful broker,
    with one line, rather than failing every exec-role call (#4534)."""

    STATEFUL = "http://agent-credential-proxy.kubeagents-system.svc.cluster.local:8765"
    BAD = {
        "a port that is not a number": "http://broker:abc",
        "a bare Service name": "agent-credential-proxy-exec-tier",
        "no scheme, with a port": "broker:8765",
        "https": "https://agent-credential-proxy-exec-tier:8765",
        "no host": "http://",
        "a port out of range": "http://broker:99999",
        "a bracketed host that is not IPv6": "http://[::1",
        "a space in the host": "http://bro ker:8765",
        "a tab in the host": "http://bro\tker:8765",
        "an escaped tab in the host": "http://bro%09ker:8765",
        "an empty label in the host": "http://name..svc:8765",
        "a label longer than 63 characters": "http://" + "a" * 64 + ".svc:8765",
        "a space in the path": "http://broker:8765/a b",
        "a query": "http://broker:8765?x=1",
        "a fragment": "http://broker:8765#f",
        "an empty query": "http://broker:8765?",
        "an empty fragment": "http://broker:8765#",
        "a host that is not latin-1": "http://brok\u00e9r\u4e2d:8765",
    }

    def resolve(self, exec_url, stateful=STATEFUL):
        environ = {"CREDENTIAL_PROXY_EXEC_URL": exec_url}
        if stateful:
            environ["CREDENTIAL_PROXY_URL"] = stateful
        stderr = io.StringIO()
        with patch.dict("os.environ", environ, clear=False), \
                patch.object(credential_proxy_client, "_exec_url_notice_written", False), \
                patch("sys.stderr", new=stderr):
            if not stateful:
                os.environ.pop("CREDENTIAL_PROXY_URL", None)
            resolved = credential_proxy_client.exec_endpoints()
        return resolved, stderr.getvalue()

    def test_each_malformed_url_is_ignored_for_the_stateful_broker_with_one_line(self):
        for name, url in self.BAD.items():
            with self.subTest(name):
                resolved, stderr = self.resolve(url)
                self.assertEqual((self.STATEFUL, None), resolved)
                self.assertEqual(1, stderr.count("CREDENTIAL_PROXY_EXEC_URL ignored ("), stderr)
                self.assertIn("commands go to the stateful broker", stderr)

    def test_a_valid_url_is_used_with_no_line(self):
        for url in ("http://agent-credential-proxy-exec-tier.kubeagents-system.svc.cluster.local:8765",
                    "http://agent-credential-proxy-exec-tier", "HTTP://exec:8765", "http://[::1]:8765",
                    "http://exec:8765/prefix"):
            with self.subTest(url=url):
                resolved, stderr = self.resolve(url)
                self.assertEqual((url, self.STATEFUL), resolved)
                self.assertEqual("", stderr)

    def test_the_line_is_written_once_per_process(self):
        stderr = io.StringIO()
        environ = {"CREDENTIAL_PROXY_EXEC_URL": "agent-credential-proxy-exec-tier", "CREDENTIAL_PROXY_URL": self.STATEFUL}
        with patch.dict("os.environ", environ, clear=False), \
                patch.object(credential_proxy_client, "_exec_url_notice_written", False), \
                patch("sys.stderr", new=stderr):
            for _ in range(3):
                self.assertEqual((self.STATEFUL, None), credential_proxy_client.exec_endpoints())
        self.assertEqual(1, stderr.getvalue().count("ignored"), stderr.getvalue())

    def test_with_no_stateful_broker_a_malformed_url_is_kept_as_before(self):
        """Nothing to use instead: the call reports the URL when it is made."""
        for name, url in self.BAD.items():
            with self.subTest(name):
                resolved, stderr = self.resolve(url, stateful=None)
                self.assertEqual((url, None), resolved)
                self.assertEqual("", stderr)

    def test_a_named_endpoint_writes_no_malformed_url_line(self):
        """The line says where commands go; with --endpoint they go there."""
        stderr = io.StringIO()
        environ = {"CREDENTIAL_PROXY_EXEC_URL": "http://broker:abc", "CREDENTIAL_PROXY_URL": self.STATEFUL}
        with patch.dict("os.environ", environ, clear=False), \
                patch.object(credential_proxy_client, "_exec_url_notice_written", False), \
                patch("sys.stderr", new=stderr), \
                patch("sys.argv", ["credential_proxy_client.py", "--endpoint", "http://named:8765", "kubectl", "get", "pods"]):
            args = credential_proxy_client.parse_args()
        self.assertEqual("http://named:8765", args.endpoint)
        self.assertEqual("", stderr.getvalue())

    def test_with_no_url_at_all_an_endpoint_is_required(self):
        with patch.dict("os.environ", {}, clear=False), \
                patch("sys.argv", ["credential_proxy_client.py", "kubectl", "get", "pods"]), \
                patch("sys.stderr", new=io.StringIO()):
            os.environ.pop("CREDENTIAL_PROXY_URL", None)
            os.environ.pop("CREDENTIAL_PROXY_EXEC_URL", None)
            with self.assertRaises(SystemExit):
                credential_proxy_client.parse_args()

    def test_the_line_keeps_kubectls_failure_classifiers_right(self):
        import cluster_agent_profile

        for name, url in self.BAD.items():
            with self.subTest(name):
                _, stderr = self.resolve(url)
                self.assertIsNone(cluster_agent_profile.NOT_A_CONNECTION_FAILURE_RE.search(stderr), stderr)
                self.assertIsNone(cluster_agent_profile.CONNECTIVITY_FAILURE_RE.search(stderr), stderr)


class TestExecPreSendFallback(unittest.TestCase):
    """A URL that fails before a byte is sent falls back whatever its shape,
    so a shape the check above does not know still reaches the stateful broker."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "token").write_text("caller-token\n", encoding="utf-8")
        self.environ = {"CREDENTIAL_PROXY_TOKEN_FILE": str(self.tmp / "token"), "KUBECONFIG": "", "HERMES_HOME": str(self.tmp)}

    def run_with(self, endpoint):
        calls = []
        real_open = credential_proxy_client.open_broker_request

        def open_or_answer(request, *args, **kwargs):
            if request.full_url.startswith("http://stateful:8765"):
                calls.append(request.full_url)
                return RecordingResponse(json.dumps({"exitCode": 0, "stdout": "ok\n"}).encode("utf-8"))
            return real_open(request, *args, **kwargs)

        stderr = io.StringIO()
        with patch.dict("os.environ", self.environ, clear=False), \
                patch.object(credential_proxy_client, "open_broker_request", open_or_answer), \
                patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=stderr):
            code = credential_proxy_client.execute(endpoint, ["kubectl", "get", "pods"], fallback="http://stateful:8765")
        return code, calls, stderr.getvalue()

    def test_each_pre_send_failure_falls_back_once(self):
        for name, url in {
            "no scheme": "exec-tier",
            "a space in the host": "http://bro ker:8765",
            "a space in the path": "http://broker:8765/a b",
            "an empty label in the host": "http://name..svc:8765",
            "a host that is not latin-1": "http://brok\u00e9r\u4e2d:8765",
        }.items():
            with self.subTest(name):
                code, calls, stderr = self.run_with(url)
                self.assertEqual(0, code, stderr)
                self.assertEqual(["http://stateful:8765/v1/exec"], calls)
                self.assertEqual(1, stderr.count(credential_proxy_client.EXEC_FALLBACK_NOTICE), stderr)


class TestReadTimeout(unittest.TestCase):
    """open_broker_request's opt-in read timeout (#11079), against a real
    socket on 127.0.0.1: a broker that accepts and never answers fails the
    read within the timeout, and without one the exchange stays unbounded."""

    def serve(self, reply_after=None, body_after=None):
        """A one-request-per-connection server. With neither delay it holds
        every request unanswered until the test ends (or 10s pass)."""
        released = threading.Event()
        self.addCleanup(released.set)
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)

        def run():
            while not released.is_set():
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                with conn:
                    conn.recv(65536)
                    if reply_after is None:
                        released.wait(10)
                        continue
                    released.wait(reply_after)
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n")
                    released.wait(body_after or 0)
                    conn.sendall(b"{}")

        threading.Thread(target=run, daemon=True).start()
        return "http://127.0.0.1:%d/x" % listener.getsockname()[1]

    def test_a_broker_that_never_answers_times_out_within_the_read_timeout(self):
        # The server holds the request for 10s and then closes, so without the
        # bound the read ends in a closed connection, not a timeout.
        url = self.serve()
        with self.assertRaises(OSError) as raised:
            credential_proxy_client.open_broker_request(urllib.request.Request(url), read_timeout=0.3).read()
        exc = raised.exception
        self.assertTrue(
            isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError),
            repr(exc),
        )

    def test_the_timeout_bounds_each_wait_not_the_whole_exchange(self):
        # Serial: only time can show a bound per wait rather than per exchange.
        # Status line after 3s, body 3s later: 6s in all under a 5s bound,
        # which a bound on the whole exchange would fail, with 2s of margin
        # on each wait for a loaded runner.
        url = self.serve(reply_after=3, body_after=3)
        with credential_proxy_client.open_broker_request(urllib.request.Request(url), read_timeout=5) as response:
            self.assertEqual(b"{}", response.read())

    def test_without_a_read_timeout_the_connected_socket_has_none(self):
        # The exec shim's path: nothing but the connect is bounded.
        url = self.serve(reply_after=0)
        observed = []
        real = credential_proxy_client.BrokerConnection.connect

        def connect(connection):
            real(connection)
            observed.append(connection.sock.gettimeout())

        with patch.object(credential_proxy_client.BrokerConnection, "connect", connect):
            with credential_proxy_client.open_broker_request(urllib.request.Request(url)) as response:
                response.read()
            with credential_proxy_client.open_broker_request(urllib.request.Request(url), read_timeout=5.0) as response:
                response.read()
        self.assertEqual([None, 5.0], observed)

    def test_the_connect_keeps_its_own_bound_with_a_read_timeout(self):
        connection = credential_proxy_client.BrokerConnection("broker", 8765, read_timeout=0.3)
        observed = {}

        class FakeSocket:
            def settimeout(self, value):
                observed["after_connect"] = value

        def fake_connect(self):
            observed["during_connect"] = self.timeout
            self.sock = FakeSocket()

        with patch.object(credential_proxy_client.http.client.HTTPConnection, "connect", fake_connect):
            connection.connect()
        self.assertEqual(
            (credential_proxy_client.BROKER_CONNECT_TIMEOUT_SECONDS, 0.3),
            (observed["during_connect"], observed["after_connect"]),
        )

    def test_the_bounded_opener_does_not_follow_a_redirect_either(self):
        # The per-call opener carries the same _NoRedirect as _BROKER_OPENER:
        # a 302 would otherwise re-send the broker bearer to the Location.
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        followed = threading.Event()

        def run():
            for _ in range(2):
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                with conn:
                    request = conn.recv(65536)
                    if b"/elsewhere" in request:
                        followed.set()
                    conn.sendall(
                        b"HTTP/1.1 302 Found\r\nLocation: /elsewhere\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )

        threading.Thread(target=run, daemon=True).start()
        url = "http://127.0.0.1:%d/x" % listener.getsockname()[1]
        with self.assertRaises(urllib.error.HTTPError) as raised:
            credential_proxy_client.open_broker_request(urllib.request.Request(url), read_timeout=5.0)
        raised.exception.close()
        self.assertEqual(302, raised.exception.code)
        self.assertFalse(followed.is_set(), "the redirect was followed")

    def test_a_read_timeout_that_bounds_nothing_is_refused_before_any_connect(self):
        with patch.object(credential_proxy_client.BrokerConnection, "connect", side_effect=AssertionError("connected")):
            for bad in (0, -1, float("nan"), float("inf"), True, "5"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    credential_proxy_client.open_broker_request(urllib.request.Request("http://127.0.0.1:9/x"), read_timeout=bad)


class TestBrokerUnreachable(unittest.TestCase):
    """The one exact signal that no request reached the broker."""

    def test_a_failed_connect_raises_it_with_the_same_message(self):
        def refuse(self):
            raise ConnectionRefusedError(111, "Connection refused")

        connection = credential_proxy_client.BrokerConnection("broker", 8765)
        with patch.object(credential_proxy_client.http.client.HTTPConnection, "connect", refuse):
            with self.assertRaises(credential_proxy_client.BrokerUnreachable) as caught:
                connection.connect()
        self.assertIsInstance(caught.exception, OSError)
        self.assertIn("Connection refused", str(caught.exception))

    def test_the_opener_wraps_it_in_a_url_error_as_before(self):
        """A caller that reads only the URLError (vcs, workspaces) sees no change."""
        import socket

        probe = socket.socket()
        self.addCleanup(probe.close)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        with socket.socket() as competing:
            competing.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with self.assertRaises(OSError):
                competing.bind(probe.getsockname())
        request = urllib.request.Request(f"http://127.0.0.1:{port}/v1/exec", data=b"{}", method="POST")
        with self.assertRaises(urllib.error.URLError) as caught:
            credential_proxy_client.open_broker_request(request)
        self.assertIsInstance(caught.exception.reason, credential_proxy_client.BrokerUnreachable)


class TestApiSessionExecTier(unittest.TestCase):
    """The Cloud API relay is an exec-tier route; its GETs fall back on the stateful broker."""

    EXEC = "http://exec-tier:8765"
    STATEFUL = "http://stateful:8765"
    URL = "https://container.googleapis.com/v1/projects/p/locations/-/clusters"

    class FlakyHttp:
        def __init__(self, unreachable_hosts=()):
            self.calls = []
            self.posted = []
            self.unreachable_hosts = set(unreachable_hosts)

        def get(self, url, *, params=None, headers=None, timeout=None):
            self.calls.append(url)
            if urllib.parse.urlsplit(url).netloc in self.unreachable_hosts:
                raise ConnectionError(f"cannot connect to {url}")
            return "upstream-response"

        def post(self, url, *, json=None, headers=None, timeout=None):
            self.posted.append(json)
            return self.get(url, headers=headers, timeout=timeout)

    def setUp(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, True)
        (directory / "token").write_text("caller-token\n", encoding="utf-8")
        patcher = patch.dict(os.environ, {
            "CREDENTIAL_PROXY_URL": self.STATEFUL,
            "CREDENTIAL_PROXY_EXEC_URL": self.EXEC,
            "CREDENTIAL_PROXY_TOKEN_FILE": str(directory / "token"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_exec_tier_serves_the_relay_when_its_url_is_set(self):
        http_ = self.FlakyHttp()
        credential_proxy_client.ApiSession(http=http_).get(self.URL)
        self.assertTrue(http_.calls[0].startswith(self.EXEC + credential_proxy_client.API_RELAY_PREFIX))

    def test_a_malformed_exec_url_leaves_the_relay_on_the_stateful_broker(self):
        """`requests` raises MissingSchema for a URL with no scheme, which is not a
        connection error, so without the check the relay never fell back."""
        http_ = self.FlakyHttp()
        with patch.dict(os.environ, {"CREDENTIAL_PROXY_EXEC_URL": "exec-tier"}), \
                patch.object(credential_proxy_client, "_exec_url_notice_written", False), \
                patch("sys.stderr", new=io.StringIO()):
            credential_proxy_client.ApiSession(http=http_).get(self.URL)
        self.assertTrue(http_.calls[0].startswith(self.STATEFUL + credential_proxy_client.API_RELAY_PREFIX), http_.calls)

    def test_a_url_requests_refuses_before_sending_moves_the_relay_to_the_fallback(self):
        """A host `requests` refuses while it prepares the request (a leading
        `*`) is raised before a byte is sent, like a connection error."""
        try:
            import requests
        except ImportError:
            self.skipTest("requests is not installed")
        http_ = requests.Session()
        calls = []

        def get(url, **kwargs):
            calls.append(url)
            if url.startswith(self.STATEFUL):
                return "upstream-response"
            return requests.Session.get(http_, url, **kwargs)

        with patch.dict(os.environ, {"CREDENTIAL_PROXY_EXEC_URL": "http://*.svc:8765"}), \
                patch.object(http_, "get", side_effect=get), patch("sys.stderr", new=io.StringIO()):
            self.assertEqual("upstream-response", credential_proxy_client.ApiSession(http=http_).get(self.URL))
        self.assertEqual(["*.svc:8765", "stateful:8765"], [urllib.parse.urlsplit(url).netloc for url in calls])

    def test_an_unreachable_exec_tier_falls_back_once_and_stays_there(self):
        http_ = self.FlakyHttp(unreachable_hosts={"exec-tier:8765"})
        session = credential_proxy_client.ApiSession(http=http_)
        stderr = io.StringIO()
        with patch("sys.stderr", new=stderr):
            self.assertEqual("upstream-response", session.get(self.URL))
            self.assertEqual("upstream-response", session.get(self.URL))
        self.assertEqual(
            ["exec-tier:8765", "stateful:8765", "stateful:8765"],
            [urllib.parse.urlsplit(url).netloc for url in http_.calls],
        )
        self.assertEqual(1, stderr.getvalue().count(credential_proxy_client.EXEC_FALLBACK_NOTICE))

    def test_a_post_falls_back_with_its_body_when_the_exec_tier_is_down(self):
        http_ = self.FlakyHttp(unreachable_hosts={"exec-tier:8765"})
        body = {"resourceNames": ["projects/p"]}
        with patch("sys.stderr", new=io.StringIO()):
            answer = credential_proxy_client.ApiSession(http=http_).post(
                "https://logging.googleapis.com/v2/entries:list", json=body
            )
        self.assertEqual("upstream-response", answer)
        self.assertEqual(["exec-tier:8765", "stateful:8765"], [urllib.parse.urlsplit(url).netloc for url in http_.calls])
        self.assertEqual([body, body], http_.posted, "both attempts are POSTs that carry the body")

    def test_a_post_in_a_custom_universe_goes_to_that_universes_host_on_both_attempts(self):
        http_ = self.FlakyHttp(unreachable_hosts={"exec-tier:8765"})
        with patch.dict(os.environ, {"GOOGLE_CLOUD_UNIVERSE_DOMAIN": "apis-tpczero.example"}), \
                patch("sys.stderr", new=io.StringIO()):
            credential_proxy_client.ApiSession(http=http_).post(
                "https://logging.googleapis.com/v2/entries:list", json={"resourceNames": ["projects/p"]}
            )
        relayed = f"{credential_proxy_client.API_RELAY_PREFIX}logging.apis-tpczero.example/v2/entries:list"
        self.assertEqual([self.EXEC + relayed, self.STATEFUL + relayed], http_.calls)

    def test_the_exec_attempt_gets_the_shims_connect_bound_and_the_callers_read_timeout(self):
        seen = []

        class Recording(self.FlakyHttp):
            def get(inner, url, *, params=None, headers=None, timeout=None):
                seen.append((urllib.parse.urlsplit(url).netloc, timeout))
                return super().get(url, params=params, headers=headers, timeout=timeout)

        bound = credential_proxy_client.BROKER_CONNECT_TIMEOUT_SECONDS
        http_ = Recording(unreachable_hosts={"exec-tier:8765"})
        session = credential_proxy_client.ApiSession(http=http_)
        with patch("sys.stderr", new=io.StringIO()):
            session.get(self.URL, timeout=120)
        self.assertEqual(("exec-tier:8765", (bound, 120)), seen[0])
        self.assertEqual("stateful:8765", seen[1][0])
        self.assertTrue(119 < seen[1][1] <= 120, "the fallback gets what the exec attempt left")
        self.assertEqual((bound, None), credential_proxy_client._exec_connect_bound(None))
        self.assertEqual((3, 50), credential_proxy_client._exec_connect_bound((3, 50)))

    def test_readers_sharing_a_session_all_fall_back_when_the_exec_tier_is_down(self):
        """Fleet collectors share one session across a thread pool: every reader
        must land on the stateful broker, and the session must stay usable."""
        import threading
        from concurrent.futures import ThreadPoolExecutor

        barrier = threading.Barrier(8)

        class Racing(self.FlakyHttp):
            def get(inner, url, *, params=None, headers=None, timeout=None):
                if urllib.parse.urlsplit(url).netloc == "exec-tier:8765":
                    barrier.wait(timeout=10)
                return super().get(url, params=params, headers=headers, timeout=timeout)

        for _ in range(20):
            barrier.reset()
            http_ = Racing(unreachable_hosts={"exec-tier:8765"})
            session = credential_proxy_client.ApiSession(http=http_)
            with patch("sys.stderr", new=io.StringIO()) as stderr, ThreadPoolExecutor(8) as pool:
                results = list(pool.map(lambda _: session.get(self.URL), range(8)))
            self.assertEqual(["upstream-response"] * 8, results)
            self.assertEqual(1, stderr.getvalue().count(credential_proxy_client.EXEC_FALLBACK_NOTICE))
            self.assertEqual("upstream-response", session.get(self.URL))

    def test_a_requests_connection_error_falls_back(self):
        try:
            import requests
        except ImportError:
            self.skipTest("requests is not installed here; the sandbox image has it")

        class RequestsLike(self.FlakyHttp):
            def get(inner, url, *, params=None, headers=None, timeout=None):
                inner.calls.append(url)
                if urllib.parse.urlsplit(url).netloc == "exec-tier:8765":
                    raise requests.exceptions.ConnectionError("Max retries exceeded")
                return "upstream-response"

        session = credential_proxy_client.ApiSession(http=RequestsLike())
        with patch("sys.stderr", new=io.StringIO()):
            self.assertEqual("upstream-response", session.get(self.URL))

    def test_the_fallback_gets_only_the_time_the_exec_attempt_left(self):
        left = credential_proxy_client._time_left
        self.assertIsNone(left(None, 5.0))
        self.assertEqual(15.0, left(25.0, 10.0))
        self.assertEqual((10, 5.0), left((10, 15), 10.0))
        self.assertEqual((10, None), left((10, None), 10.0))
        self.assertIs(False, left(25.0, 24.5))
        self.assertIs(False, left((10, 15), 14.5))

    def test_a_fallback_with_no_time_left_raises_the_error(self):
        http_ = self.FlakyHttp(unreachable_hosts={"exec-tier:8765"})
        session = credential_proxy_client.ApiSession(http=http_)
        clock = iter([100.0, 130.0])
        with patch.object(credential_proxy_client.time, "monotonic", lambda: next(clock)), \
                patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(ConnectionError):
                session.get(self.URL, timeout=25)
        self.assertEqual(1, len(http_.calls))

    def test_the_built_session_ignores_a_proxy_from_the_environment(self):
        try:
            import requests  # noqa: F401
        except ImportError:
            self.skipTest("requests is not installed here; the sandbox image has it")
        self.assertFalse(credential_proxy_client.ApiSession()._http.trust_env)

    def test_a_named_endpoint_has_no_fallback(self):
        http_ = self.FlakyHttp(unreachable_hosts={"exec-tier:8765"})
        session = credential_proxy_client.ApiSession(self.EXEC, http=http_)
        with self.assertRaises(ConnectionError):
            session.get(self.URL)
        self.assertEqual(1, len(http_.calls))


class TestShimEntryRouting(unittest.TestCase):
    """The shim run as `kubectl`, and with `--endpoint`, against brokers on loopback."""

    @classmethod
    def setUpClass(cls):
        import http.server
        import threading

        cls.answers = []
        cls.requests = []

        class Broker(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                cls.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                status, body = cls.answers.pop(0) if cls.answers else (200, {"exitCode": 0, "stdout": "ok\n"})
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Broker)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        import socket

        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.shim = self.root / "credential-proxy-exec"
        shutil.copy(credential_proxy_client.__file__, self.shim)
        (self.root / "kubectl").symlink_to(self.shim)
        probe = socket.socket()
        self.addCleanup(probe.close)
        probe.bind(("127.0.0.1", 0))
        self.closed = f"http://127.0.0.1:{probe.getsockname()[1]}"
        self.live = f"http://127.0.0.1:{self.server.server_address[1]}"
        type(self).answers.clear()
        type(self).requests.clear()

    def run_shim(self, args, environ):
        env = {"PATH": os.environ["PATH"], "HERMES_HOME": str(self.root / "home"), **environ}
        return subprocess.run(
            [sys.executable, *args], env=env, capture_output=True, text=True, timeout=60
        )

    def test_kubectl_falls_back_from_an_unreachable_exec_tier_and_retries_a_busy_slot(self):
        type(self).answers.append((503, {"status": "busy", "code": "CREDENTIAL_PROXY_BUSY", "bound": "slot", "error": "busy"}))
        completed = self.run_shim(
            [str(self.root / "kubectl"), "get", "pods"],
            {"CREDENTIAL_PROXY_EXEC_URL": self.closed, "CREDENTIAL_PROXY_URL": self.live},
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual("ok\n", completed.stdout)
        self.assertEqual(1, completed.stderr.count(credential_proxy_client.EXEC_FALLBACK_NOTICE), completed.stderr)
        self.assertEqual(2, len(self.requests), "the busy slot was retried once")
        self.assertEqual(1, len({r["requestId"] for r in self.requests}))

    def test_a_proxy_in_the_environment_is_not_used_to_reach_the_broker(self):
        """A proxy in between would accept every connect, so an unreachable broker
        could not be told apart from one that dropped the request."""
        completed = self.run_shim(
            [str(self.root / "kubectl"), "get", "pods"],
            {"CREDENTIAL_PROXY_URL": self.live, "http_proxy": self.closed, "HTTP_PROXY": self.closed},
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual(1, len(self.requests))

    def test_a_named_endpoint_wins_over_the_exec_tier(self):
        completed = self.run_shim(
            [str(self.shim), "--endpoint", self.live, "kubectl", "get", "pods"],
            {"CREDENTIAL_PROXY_EXEC_URL": self.closed},
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertNotIn("exec tier", completed.stderr)
        named = self.run_shim(
            [str(self.shim), "--endpoint", self.closed, "kubectl", "get", "pods"],
            {"CREDENTIAL_PROXY_EXEC_URL": self.closed, "CREDENTIAL_PROXY_URL": self.live},
        )
        self.assertEqual(1, named.returncode)
        self.assertIn("credential proxy unavailable", named.stderr, "no fallback for a named endpoint")

    def test_a_call_through_a_tool_name_does_not_import_what_it_does_not_use(self):
        """Each import is on every brokered call's clock (#5578)."""
        completed = self.run_shim(
            ["-I", "-X", "importtime", str(self.root / "kubectl"), "get", "pods"],
            {"CREDENTIAL_PROXY_URL": self.live},
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        imported = {line.rsplit("|", 1)[-1].strip() for line in completed.stderr.splitlines() if line.startswith("import time:")}
        self.assertIn("http.client", imported, "the check reads the import list")
        for module in ("argparse", "dataclasses", "inspect"):
            with self.subTest(module=module):
                self.assertNotIn(module, imported)

    def test_the_explicit_form_still_parses_its_arguments(self):
        """`argparse` is imported in `parse_args`, the explicit form's only use of it."""
        completed = self.run_shim(
            [str(self.shim), "--endpoint", self.live, "gcloud", "config", "get-value", "project"],
            {},
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual(["gcloud", "config", "get-value", "project"], self.requests[-1]["argv"])
        refused = self.run_shim([str(self.shim), "--endpoint", self.live, "rm", "-rf", "/"], {})
        self.assertEqual(2, refused.returncode)
        self.assertIn("invalid choice", refused.stderr)

    def test_the_unreachable_port_stays_reserved_during_the_test(self):
        """Holding the probe socket bound without listening refuses connects while
        preventing another process from taking the port (#6044)."""
        import socket

        parsed = urllib.parse.urlsplit(self.closed)
        with socket.socket() as competing:
            competing.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with self.assertRaises(OSError):
                competing.bind((parsed.hostname, parsed.port))


class TestTheLauncherStartsTheSameClient(TestShimEntryRouting):
    """The images install a launcher that imports the client as a module, so
    the client starts from bytecode the build compiled. Every case of
    `TestShimEntryRouting` runs again here through the launcher, laid out as
    the images lay it out; the cases below compare it with the single file."""

    LAUNCHER = Path(__file__).resolve().parents[3] / "deploy" / "shared" / "credential-proxy-exec.py"

    def setUp(self):
        super().setUp()
        self.single = self.root / "single" / "credential-proxy-exec"
        self.single.parent.mkdir()
        self.shim.rename(self.single)
        (self.root / "kubectl").unlink()
        (self.single.parent / "gcloud").symlink_to(self.single)
        libexec = self.root.resolve() / "libexec"
        libexec.mkdir()
        self.launcher = libexec / "credential-proxy-exec"
        shutil.copy(self.LAUNCHER, self.launcher)
        self.module = libexec / "credential_proxy_client.py"
        shutil.copy(credential_proxy_client.__file__, self.module)
        # The same bare environment as `run_shim`: a PYTHONPYCACHEPREFIX or
        # PYTHONOPTIMIZE of the caller's would put the bytecode where the shim
        # does not look.
        subprocess.run(
            [sys.executable, "-m", "compileall", "-q", "--invalidation-mode", "unchecked-hash", str(self.module)],
            env={"PATH": os.environ["PATH"]}, check=True, capture_output=True, timeout=60,
        )
        self.bytecode = libexec / "__pycache__" / f"credential_proxy_client.{sys.implementation.cache_tag}.pyc"
        self.assertTrue(self.bytecode.is_file())
        # As the sandbox image links it: a name on PATH, to the launcher's name
        # in another folder, to the launcher.
        self.shim.symlink_to(self.launcher)
        for name in ("kubectl", "gcloud"):
            (self.root / name).symlink_to(self.shim)

    def both(self, flags, name, args, environ):
        """The same command through the single file and through the launcher."""
        return [
            self.run_shim([*flags, str(folder / name), *args], {"PYTHONDONTWRITEBYTECODE": "1", **environ})
            for folder in (self.single.parent, self.root)
        ]

    def test_the_client_is_loaded_from_the_bytecode_the_build_compiled(self):
        completed = self.run_shim(
            ["-v", str(self.root / "kubectl"), "get", "pods"],
            {"CREDENTIAL_PROXY_URL": self.live, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertEqual(0, completed.returncode, completed.stderr[-2000:])
        self.assertIn(f"code object from {str(self.bytecode)!r}", completed.stderr)

    def test_the_bytecode_is_loaded_without_a_look_at_the_source(self):
        """`unchecked-hash`: no stat and no hash of the source at a start. The
        price is that an edit of the module does nothing until it is compiled
        again."""
        with open(self.module, "a") as source:
            source.write("\nraise SystemExit(99)\n")
        completed = self.run_shim([str(self.root / "kubectl"), "get", "pods"], {"CREDENTIAL_PROXY_URL": self.live})
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual("ok\n", completed.stdout)

    def test_without_the_bytecode_the_launcher_still_runs_the_client(self):
        shutil.rmtree(self.bytecode.parent)
        completed = self.run_shim(
            [str(self.root / "kubectl"), "get", "pods"],
            {"CREDENTIAL_PROXY_URL": self.live, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertFalse(self.bytecode.parent.exists(), "and it writes none")

    def test_it_answers_as_the_single_file_does(self):
        cases = {
            "a tool name with no broker": ([], "gcloud", ["config", "get-value", "project"], {}),
            "a tool name": ([], "gcloud", ["config", "get-value", "project"], {"CREDENTIAL_PROXY_URL": self.live}),
            "the help": ([], "credential-proxy-exec", ["--help"], {}),
            "the explicit form": ([], "credential-proxy-exec", ["--endpoint", self.live, "kubectl", "get", "pods"], {}),
            "a tool that is not supported": ([], "credential-proxy-exec", ["--endpoint", self.live, "rm", "-rf", "/"], {}),
            "an unreachable endpoint": ([], "credential-proxy-exec", ["--endpoint", self.closed, "kubectl", "get", "pods"], {}),
            "the kubectl wrapper's isolated call": (["-I"], "credential-proxy-exec", ["--ensure-kubectl-context", "get", "pods"], {}),
        }
        for label, (flags, name, args, environ) in cases.items():
            with self.subTest(label):
                single, launched = self.both(flags, name, args, environ)
                self.assertEqual(
                    (single.returncode, single.stdout, single.stderr),
                    (launched.returncode, launched.stdout, launched.stderr),
                )

    def test_stdin_reaches_the_broker_as_it_does_from_the_single_file(self):
        for folder in (self.single.parent, self.root):
            completed = subprocess.run(
                [sys.executable, str(folder / "credential-proxy-exec"), "--endpoint", self.live, "kubectl", "apply", "-f", "-"],
                env={"PATH": os.environ["PATH"], "HERMES_HOME": str(self.root / "home")},
                input="kind: ConfigMap\n", capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(0, completed.returncode, completed.stderr)
        single, launched = self.requests[-2:]
        self.assertEqual("kind: ConfigMap\n", launched["stdin"])
        self.assertEqual(single["stdin"], launched["stdin"])
        self.assertEqual(single["argv"], launched["argv"])


@unittest.skipUnless(Path("/proc/self/stat").exists() and shutil.which("bash"), "needs /proc and bash")
class TestRealShellCommandLines(unittest.TestCase):
    """The shell pin through real processes, not a patched ancestry.

    Each case is one `bash -c` command line, as Hermes sends every terminal
    command, running the shim as `gcloud` and `kubectl` through symlinks the
    way the sandbox image installs it, against a broker on loopback. The
    broker answers a get-credentials with a kubeconfig for the cluster named,
    and a kubectl with `<last argument> -> <kubeconfigContext or HOST>`, so
    stdout says which cluster each kubectl would have reached.
    """

    @classmethod
    def setUpClass(cls):
        import http.server
        import threading

        cls.requests = []

        class Broker(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                cls.requests.append(payload)
                argv = payload["argv"]
                if "get-credentials" in argv:
                    cluster = argv[argv.index("get-credentials") + 1]
                    context = f"gke_acme-evals_us-central1-a_{cluster}"
                    body = {"exitCode": 0, "kubeconfig":
                            f"apiVersion: v1\nkind: Config\ncurrent-context: {context}\n"}
                else:
                    reached = payload.get("kubeconfigContext", "HOST")
                    body = {"exitCode": 0, "stdout": f"{argv[-1]} -> {reached}\n"}
                data = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Broker)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        shim = bin_dir / "credential-proxy-exec"
        shutil.copy(credential_proxy_client.__file__, shim)
        shim.chmod(0o755)
        for name in ("kubectl", "gcloud"):
            (bin_dir / name).symlink_to(shim)
        self.home = self.root / "home"
        self.env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HERMES_HOME": str(self.home),
            "CREDENTIAL_PROXY_URL": f"http://127.0.0.1:{self.server.server_address[1]}",
        }

    def line(self, script):
        """Run one command line; return the kubectl answers, in order."""
        script = script.replace("FETCH", "gcloud container clusters get-credentials")
        completed = subprocess.run(
            ["bash", "-c", script], env=self.env, capture_output=True, text=True, timeout=60
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        return completed.stdout.split("\n")[:-1]

    A = "gke_acme-evals_us-central1-a_seeded-a"
    B = "gke_acme-evals_us-central1-a_seeded-b"

    def test_the_shim_will_not_run_as_gh_or_git(self):
        # An image that kept a stray symlink would otherwise forward `git
        # commit` to a broker whose filesystem is not this one.
        shim = self.root / "bin" / "credential-proxy-exec"
        before = len(self.requests)
        for name in ("gh", "git"):
            with self.subTest(name=name):
                (self.root / "bin" / name).symlink_to(shim)
                completed = subprocess.run(
                    ["bash", "-c", f"{name} status"],
                    env=self.env, capture_output=True, text=True, timeout=60,
                )
                self.assertNotEqual(0, completed.returncode)
        self.assertEqual(before, len(self.requests))

    def test_and_chained_kubectl_reaches_the_fetched_cluster(self):
        self.assertEqual([f"m -> {self.A}"], self.line("FETCH seeded-a && kubectl get pods m"))

    def test_semicolon_and_newline_forms_too(self):
        self.assertEqual([f"m -> {self.A}"], self.line("FETCH seeded-a ; kubectl get pods m"))
        self.assertEqual([f"m -> {self.A}"], self.line("FETCH seeded-a\nkubectl get pods m"))

    def test_hermes_eval_wrapper(self):
        # base.py runs the model's text through `eval` inside the same shell.
        self.assertEqual(
            [f"m -> {self.A}"],
            self.line("builtin cd -- /tmp || exit 126\neval 'FETCH seeded-a && kubectl get pods m'"
                      .replace("FETCH", "gcloud container clusters get-credentials")),
        )

    def test_command_substitution_pipeline_and_loop(self):
        out = self.line(
            'FETCH seeded-a && echo "$(kubectl get pods s)" && kubectl get pods p | cat'
            " && for i in 1 2; do kubectl get pods l$i; done"
        )
        self.assertEqual([f"s -> {self.A}", f"p -> {self.A}", f"l1 -> {self.A}", f"l2 -> {self.A}"], out)

    def test_the_next_command_line_reads_the_host(self):
        self.line("FETCH seeded-a && kubectl get pods m")
        self.assertEqual(["n -> HOST"], self.line("kubectl get pods n"))

    def test_before_the_fetch_the_line_reads_the_host(self):
        self.assertEqual(
            ["before -> HOST", f"after -> {self.A}"],
            self.line("kubectl get pods before; FETCH seeded-a && kubectl get pods after"),
        )

    def test_parallel_subshells_do_not_race(self):
        # Interleaved on purpose: b's fetch lands between a's fetch and a's
        # kubectl, which is the order a shared pin gets wrong.
        for _ in range(3):
            out = self.line(
                "(FETCH seeded-a && sleep 0.6 && kubectl get pods a) &"
                " (sleep 0.2 && FETCH seeded-b && kubectl get pods b) & wait"
            )
            self.assertEqual(sorted([f"a -> {self.A}", f"b -> {self.B}"]), sorted(out))

    def test_a_subshells_fetch_does_not_leak_to_its_parent(self):
        self.assertEqual(["m -> HOST"], self.line("(FETCH seeded-a && true) ; kubectl get pods m"))

    def test_a_one_command_subshell_is_the_parent_fetching(self):
        # bash execs a subshell's only command, so gcloud runs as the parent
        # shell's child: the same process tree as `FETCH seeded-a ; kubectl`.
        self.assertEqual([f"m -> {self.A}"], self.line("(FETCH seeded-a) ; kubectl get pods m"))
        # Backgrounded too: a one-command `( ... ) &` pins the line's shell.
        self.assertEqual([f"m -> {self.A}"], self.line("(FETCH seeded-a) & wait; kubectl get pods m"))

    def test_a_kubectl_under_a_process_that_is_not_a_shell(self):
        helper = "python3 -c 'import subprocess; subprocess.run([\"kubectl\", \"get\", \"pods\", \"p\"])'"
        out = self.line(
            "FETCH seeded-a && timeout 30 kubectl get pods t"
            f" && echo x | xargs kubectl get pods && {helper}; true"
        )
        self.assertEqual([f"t -> {self.A}", f"x -> {self.A}", f"p -> {self.A}"], out)

    def test_a_helper_bash_execs_last_reads_the_host(self):
        # The one shape the shell-only keys give up: bash execs a bare -c
        # string's last command, so the helper holds the shell's pid under
        # another name. Hermes' wrapper runs the command inside a non-final
        # eval, where bash does not exec it.
        helper = self.root / "helper.py"
        helper.write_text('import subprocess\nsubprocess.run(["kubectl", "get", "pods", "p"])\n')
        self.assertEqual(["p -> HOST"], self.line(f"FETCH seeded-a && python3 {helper}"))
        self.assertEqual(
            [f"p -> {self.A}"],
            self.line(f"eval 'FETCH seeded-a && python3 {helper}'\n__ec=$?"),
        )

    def test_a_fetch_under_a_process_that_is_not_a_shell_pins_the_line(self):
        self.assertEqual(
            [f"m -> {self.A}"], self.line("timeout 60 FETCH seeded-a && kubectl get pods m")
        )

    def test_a_wrapped_fetch_replaces_the_lines_earlier_pin(self):
        out = self.line(
            "FETCH seeded-a && kubectl get pods x"
            " && timeout 60 FETCH seeded-b && kubectl get pods y"
        )
        self.assertEqual([f"x -> {self.A}", f"y -> {self.B}"], out)

    def test_a_subshell_inherits_its_parents_pin(self):
        self.assertEqual([f"m -> {self.A}"], self.line("FETCH seeded-a && (kubectl get pods m)"))

    def test_an_explicit_context_still_wins(self):
        self.assertEqual(
            [f"m -> {self.B}"],
            self.line(f"FETCH seeded-a && kubectl --context {self.B} get pods m"),
        )

    def test_exited_shells_leave_at_most_the_last_pin(self):
        for _ in range(4):
            self.line("FETCH seeded-a && kubectl get pods m")
        shells = self.home / ".kubeconfigs" / "shells"
        self.assertLessEqual(len(list(shells.iterdir())), 1)


class ScriptedBroker:
    """A local HTTP server that answers `/v1/exec` from a script, in order.

    Each entry is `(status, headers, body)`; a body that is a dict is sent as
    JSON, and a bytes body as it is. The last entry repeats once the script runs out, so a test that
    expects five refusals scripts one. Every request's body is kept, so a test
    can check the retried request is the same one. Real sockets rather than a
    patched opener: the retry has to work through `open_broker_request`'s own
    opener and a new connection per attempt, which is what a replica switch
    depends on.
    """

    def __init__(self, script):
        self.script = list(script)
        self.requests = []
        self.disconnect_after_send = False
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                server.requests.append(json.loads(self.rfile.read(length).decode("utf-8")))
                if server.disconnect_after_send:
                    # The request was on the wire and read; the answer never comes.
                    self.close_connection = True
                    self.wfile.close()
                    return
                index = min(len(server.requests) - 1, len(server.script) - 1)
                status, headers, body = server.script[index]
                if isinstance(body, dict):
                    data = json.dumps(body).encode("utf-8")
                else:
                    data = body if isinstance(body, bytes) else body.encode("utf-8")
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                if isinstance(body, dict):
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.endpoint = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


BUSY_SLOT = {
    "status": "busy",
    "code": "CREDENTIAL_PROXY_BUSY",
    "bound": "slot",
    "error": "the credential proxy is at its limit of 8 concurrent commands",
}
BUSY_DRAINING = {
    "status": "busy",
    "code": "CREDENTIAL_PROXY_BUSY",
    "bound": "draining",
    "error": "the credential proxy is stopping",
}
BUSY_SESSION = {
    "status": "busy",
    "code": "CREDENTIAL_PROXY_BUSY",
    "bound": "session",
    "error": "the session role is limited to 2 concurrent command(s) through the credential proxy",
}
BUSY_UNBOUNDED = {"status": "busy", "code": "CREDENTIAL_PROXY_BUSY", "error": "busy, from an older broker"}
PRESSURE = {"code": "CREDENTIAL_PROXY_RESOURCE_PRESSURE", "error": "the credential proxy is under memory pressure"}
OK = {"exitCode": 0, "stdout": "NAME   STATUS\ndefault   Active\n", "stderr": ""}


class RetriesAdmissionRefusalsTest(unittest.TestCase):
    """The shim waits out the broker's admission refusals instead of failing at once."""

    def setUp(self):
        patcher = patch.dict("os.environ", {"CREDENTIAL_PROXY_TOKEN_FILE": "", "KUBECONFIG": ""})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sleeps = []
        self.rng = random.Random(7)

    def broker(self, script):
        broker = ScriptedBroker(script)
        self.addCleanup(broker.close)
        return broker

    def run_shim(self, broker, argv=("kubectl", "get", "ns")):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", new=out), patch("sys.stderr", new=err):
            code = credential_proxy_client.execute(
                broker.endpoint, list(argv), sleep_fn=self.sleeps.append, rng=self.rng
            )
        return code, out.getvalue(), err.getvalue()

    def test_a_429_then_a_busy_503_then_a_200_runs_the_command(self):
        broker = self.broker([(429, {"Retry-After": "4"}, PRESSURE), (503, {}, BUSY_SLOT), (200, {}, OK)])
        code, out, err = self.run_shim(broker)
        self.assertEqual(0, code, err)
        self.assertEqual(OK["stdout"], out)
        self.assertEqual(3, len(broker.requests))
        # Two sleeps: Retry-After 4 gives [2, 4]; the second retry's base is 4 s, [2, 4] too.
        self.assertEqual(2, len(self.sleeps))
        for delay in self.sleeps:
            self.assertGreaterEqual(delay, 2.0)
            self.assertLessEqual(delay, 4.0)
        # One line per wait, naming the broker's reason and the attempt.
        lines = err.strip().splitlines()
        self.assertEqual(2, len(lines), err)
        self.assertIn("credential proxy busy (HTTP 429): the credential proxy is under memory pressure", lines[0])
        self.assertIn("(attempt 2)", lines[0])
        self.assertIn("credential proxy busy (HTTP 503): the credential proxy is at its limit", lines[1])
        self.assertIn("(attempt 3)", lines[1])

    def test_the_retried_request_is_the_same_request(self):
        broker = self.broker([(503, {}, BUSY_SLOT), (200, {}, OK)])
        self.run_shim(broker)
        self.assertEqual(2, len(broker.requests))
        self.assertEqual(broker.requests[0], broker.requests[1])
        self.assertEqual(broker.requests[0]["requestId"], broker.requests[1]["requestId"])

    def test_five_refusals_give_up_with_a_throttling_line(self):
        broker = self.broker([(429, {}, PRESSURE)])
        code, out, err = self.run_shim(broker)
        self.assertEqual(1, code)
        self.assertEqual("", out)
        self.assertEqual(5, len(broker.requests))
        self.assertEqual(4, len(self.sleeps))
        self.assertIn(
            "credential proxy throttled: gave up after 5 attempts (HTTP 429): "
            "the credential proxy is under memory pressure",
            err.strip().splitlines()[-1],
        )

    def test_a_retry_that_could_outlast_the_deadline_is_not_started(self):
        # Two refusals the broker held for its full admission wait: the clock
        # reads 0 at the first send, 60.5 s at the first refusal and 122.5 s at
        # the second. A third attempt could end past 170 s, inside the terminal
        # tool's 180 s kill, so the shim gives up there with the reason instead.
        readings = iter([0.0, 60.5, 122.5])
        broker = self.broker([(503, {}, BUSY_SLOT)])
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", new=out), patch("sys.stderr", new=err):
            code = credential_proxy_client.execute(
                broker.endpoint, ["kubectl", "get", "ns"],
                sleep_fn=self.sleeps.append, rng=self.rng, clock=lambda: next(readings),
            )
        self.assertEqual(1, code)
        self.assertEqual(2, len(broker.requests))
        self.assertEqual(1, len(self.sleeps))
        lines = err.getvalue().strip().splitlines()
        self.assertEqual(2, len(lines), err.getvalue())
        self.assertIn("(attempt 2)", lines[0])
        self.assertIn(
            f"credential proxy throttled: gave up after 2 attempts (HTTP 503): {BUSY_SLOT['error']}", lines[1]
        )

    def test_a_caller_s_deadline_with_no_room_for_a_retry_stops_the_shim_at_the_first_refusal(self):
        # The Cluster Agent preflight kills one brokered call at 125 s, which
        # holds one admission wait and one command run, and tells the shim
        # 60 s: not even a refusal answered at once is retried, since the
        # retry's admission wait alone would reach the deadline, so the
        # broker's reason, not the kill, is the output.
        readings = iter([0.0, 0.5])
        broker = self.broker([(503, {}, BUSY_SLOT)])
        out, err = io.StringIO(), io.StringIO()
        with patch.dict("os.environ", {credential_proxy_client.RETRY_DEADLINE_ENV: "60"}), \
                patch("sys.stdout", new=out), patch("sys.stderr", new=err):
            code = credential_proxy_client.execute(
                broker.endpoint, ["kubectl", "get", "ns"],
                sleep_fn=self.sleeps.append, rng=self.rng, clock=lambda: next(readings),
            )
        self.assertEqual(1, code)
        self.assertEqual(1, len(broker.requests))
        self.assertEqual([], self.sleeps)
        self.assertEqual(
            [f"credential proxy throttled: gave up after 1 attempt (HTTP 503): {BUSY_SLOT['error']}"],
            err.getvalue().strip().splitlines(),
        )

    def test_the_admission_wait_the_deadline_allows_for_is_the_brokers(self):
        self.assertEqual(
            credential_proxy.COMMAND_SLOT_WAIT_SECONDS, credential_proxy_client.BROKER_ADMISSION_WAIT_SECONDS
        )
        # Two waited attempts fit the deadline; a third never starts.
        two = 2 * credential_proxy_client.BROKER_ADMISSION_WAIT_SECONDS
        self.assertLess(two + credential_proxy_client.RETRY_BACKOFF_BASE_SECONDS, credential_proxy_client.RETRY_DEADLINE_SECONDS)
        self.assertGreater(two + credential_proxy_client.BROKER_ADMISSION_WAIT_SECONDS, credential_proxy_client.RETRY_DEADLINE_SECONDS)

    def test_the_exponential_waits_are_jittered_and_capped_at_16(self):
        broker = self.broker([(503, {}, BUSY_SLOT)])
        self.run_shim(broker)
        bounds = [(1.0, 2.0), (2.0, 4.0), (4.0, 8.0), (8.0, 16.0)]
        self.assertEqual(len(bounds), len(self.sleeps))
        for delay, (low, high) in zip(self.sleeps, bounds):
            self.assertGreaterEqual(delay, low)
            self.assertLessEqual(delay, high)
        self.assertLessEqual(sum(self.sleeps), 30.0)

    def test_retry_after_is_honoured_and_clamped_at_30(self):
        broker = self.broker([(429, {"Retry-After": "120"}, PRESSURE), (200, {}, OK)])
        code, _, _ = self.run_shim(broker)
        self.assertEqual(0, code)
        self.assertEqual(1, len(self.sleeps))
        self.assertGreaterEqual(self.sleeps[0], 15.0)
        self.assertLessEqual(self.sleeps[0], 30.0)

    def test_a_retry_after_of_zero_still_waits_between_the_retries(self):
        # Five 429s each carrying `Retry-After: 0`: four waits, every one inside
        # the floored window [1, 2], none of them zero.
        broker = self.broker([(429, {"Retry-After": "0"}, PRESSURE)])
        code, _, err = self.run_shim(broker)
        self.assertEqual(1, code)
        self.assertEqual(5, len(broker.requests))
        self.assertEqual(4, len(self.sleeps), err)
        for delay in self.sleeps:
            self.assertGreaterEqual(delay, 1.0)
            self.assertLessEqual(delay, 2.0)

    def test_a_retry_after_date_falls_back_to_the_exponential(self):
        broker = self.broker([(429, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, PRESSURE), (200, {}, OK)])
        self.run_shim(broker)
        self.assertEqual(1, len(self.sleeps))
        self.assertGreaterEqual(self.sleeps[0], 1.0)
        self.assertLessEqual(self.sleeps[0], 2.0)

    def test_a_session_cap_refusal_is_reported_and_not_retried(self):
        broker = self.broker([(503, {}, BUSY_SESSION), (200, {}, OK)])
        code, _, err = self.run_shim(broker)
        self.assertEqual(1, code)
        self.assertEqual(1, len(broker.requests))
        self.assertEqual([], self.sleeps)
        self.assertIn(BUSY_SESSION["error"], err)
        self.assertNotIn("retrying", err)

    def test_a_busy_reply_whose_bound_is_not_a_string_is_reported_and_not_retried(self):
        # A broker of another version, or something between, writing `bound`
        # as a list: the shim prints the refusal, as it does for a bound it
        # does not know, rather than crash on the lookup.
        broker = self.broker([(503, {}, {**BUSY_SLOT, "bound": ["slot"]}), (200, {}, OK)])
        code, _, err = self.run_shim(broker)
        self.assertEqual(1, code)
        self.assertEqual(1, len(broker.requests))
        self.assertEqual([], self.sleeps)
        self.assertEqual(BUSY_SLOT["error"], err.strip())

    def test_a_busy_reply_with_no_bound_is_retried(self):
        broker = self.broker([(503, {}, BUSY_UNBOUNDED), (200, {}, OK)])
        code, _, _ = self.run_shim(broker)
        self.assertEqual(0, code)
        self.assertEqual(2, len(broker.requests))

    def test_a_bare_non_json_503_is_not_retried(self):
        broker = self.broker([(503, {"Content-Type": "text/html"}, "<html>upstream connect error</html>"), (200, {}, OK)])
        code, _, err = self.run_shim(broker)
        self.assertEqual(1, code)
        self.assertEqual(1, len(broker.requests))
        self.assertEqual([], self.sleeps)
        self.assertIn("credential proxy error (HTTP 503): non-JSON response", err)

    def test_an_envoy_overloaded_503_is_retried(self):
        broker = self.broker([
            (503, {"Content-Type": "text/plain", "x-envoy-overloaded": "true"}, "envoy overloaded"),
            (200, {}, OK),
        ])
        code, _, err = self.run_shim(broker)
        self.assertEqual(0, code, err)
        self.assertEqual(2, len(broker.requests))
        self.assertIn("credential proxy busy (HTTP 503): non-JSON response; retrying", err)

    def test_a_disconnect_after_the_send_is_not_retried(self):
        broker = self.broker([(200, {}, OK)])
        broker.disconnect_after_send = True
        code, _, err = self.run_shim(broker)
        self.assertEqual(1, code)
        self.assertEqual(1, len(broker.requests))
        self.assertEqual([], self.sleeps)
        self.assertIn("the command may have run", err)
        self.assertNotIn("retrying", err)

    def test_a_2xx_answer_that_cannot_be_read_is_one_line_and_exit_1_and_is_never_sent_again(self):
        """The broker ran the command before it answered. The line names the shape, never the body."""
        not_json = credential_proxy_client.NON_JSON_RESPONSE_TEXT
        shapes = {
            "<html>upstream answer</html>": not_json,
            "": not_json,
            "[1, 2]": "the response is JSON of type list, not an object",
            "null": "the response is JSON of type NoneType, not an object",
            "7": "the response is JSON of type int, not an object",
            '"NAME STATUS"': "the response is JSON of type str, not an object",
            "true": "the response is JSON of type bool, not an object",
        }
        for body, shape in shapes.items():
            with self.subTest(body=body):
                self.sleeps.clear()
                broker = self.broker([(200, {}, body), (200, {}, OK)])
                code, out, err = self.run_shim(broker)
                self.assertEqual(1, code)
                self.assertEqual("", out)
                self.assertEqual(1, len(broker.requests))
                self.assertEqual([], self.sleeps)
                self.assertEqual(f"credential proxy error (HTTP 200): {shape}; the command may have run\n", err)
        # The status in the line is the answer's own.
        _, _, err = self.run_shim(self.broker([(201, {}, "[1, 2]")]))
        self.assertIn("credential proxy error (HTTP 201): ", err)

    def test_an_answer_that_cannot_be_read_is_not_sent_to_the_fallback(self):
        """With an exec-tier target and a stateful fallback, the command stays where it may have run."""
        for body in ("not json", "null"):
            with self.subTest(body=body):
                exec_tier, stateful = self.broker([(200, {}, body)]), self.broker([(200, {}, OK)])
                out, err = io.StringIO(), io.StringIO()
                with patch("sys.stdout", new=out), patch("sys.stderr", new=err):
                    code = credential_proxy_client.execute(
                        exec_tier.endpoint, ["kubectl", "get", "ns"], fallback=stateful.endpoint,
                        sleep_fn=self.sleeps.append, rng=self.rng,
                    )
                self.assertEqual(1, code)
                self.assertEqual("", out.getvalue())
                self.assertEqual(1, len(exec_tier.requests))
                self.assertEqual([], stateful.requests)
                self.assertNotIn(credential_proxy_client.EXEC_FALLBACK_NOTICE, err.getvalue())
                self.assertIn("the command may have run", err.getvalue())

    def test_the_line_for_an_answer_that_cannot_be_read_is_the_shim_s_own_for_the_failure_classifiers(self):
        import cluster_agent_profile

        for body in ("not json", "[1, 2]"):
            with self.subTest(body=body):
                _, _, err = self.run_shim(self.broker([(200, {}, body)]))
                self.assertIsNotNone(cluster_agent_profile.NOT_A_CONNECTION_FAILURE_RE.search(err), err)
                self.assertIsNone(cluster_agent_profile.CONNECTIVITY_FAILURE_RE.search(err), err)

    def test_a_2xx_body_that_breaks_while_it_is_read_is_still_a_dropped_connection(self):
        """Only the parse is guarded: a read that ends early is not an answer of the wrong shape."""

        class BrokenBody(RecordingResponse):
            status = 200

            def read(self, *_args):
                raise http.client.IncompleteRead(b'{"stdout": "NAME')

        err = io.StringIO()
        with patch.object(credential_proxy_client, "open_broker_request", lambda _request: BrokenBody()), \
                patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=err):
            code = credential_proxy_client.execute(
                "http://broker.invalid:8765", ["kubectl", "get", "ns"], sleep_fn=self.sleeps.append, rng=self.rng
            )
        self.assertEqual(1, code)
        self.assertEqual([], self.sleeps)
        self.assertIn("the connection dropped after the request was sent", err.getvalue())
        self.assertNotIn("HTTP 200", err.getvalue())

    def test_a_fault_of_the_2xx_parse_of_the_parent_type_gets_out_of_execute(self):
        """The clause for a 2xx body that is not JSON names RecursionError, and not its parent RuntimeError."""

        class Answer(RecordingResponse):
            status = 200

        body = Answer(b"{}")
        fault = RuntimeError("another fault of the parser")
        with patch.object(credential_proxy_client, "open_broker_request", lambda _request: body), \
                a_parser_fault_for(body, fault), \
                patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(RuntimeError) as caught:
                credential_proxy_client.execute(
                    "http://broker.invalid:8765", ["kubectl", "get", "ns"], sleep_fn=self.sleeps.append, rng=self.rng
                )
        self.assertIs(caught.exception, fault)
        self.assertEqual([], self.sleeps)

    def test_a_2xx_object_with_a_field_of_a_wrong_type_is_one_line_and_exit_1_and_nothing_of_it_is_printed(self):
        """The fields are checked before anything is written. The line names the field and the type, never a value."""
        whole = {"stdout": "NAME STATUS\n", "stderr": "a warning\n", "exitCode": 0}
        cases = (
            ({**whole, "stdout": 5}, "the response's stdout is of type int, not a string"),
            ({**whole, "stdout": None}, "the response's stdout is of type NoneType, not a string"),
            ({**whole, "stderr": ["a warning"]}, "the response's stderr is of type list, not a string"),
            ({**whole, "exitCode": "x"}, "the response's exitCode is of type str, not an integer"),
            ({**whole, "exitCode": "0"}, "the response's exitCode is of type str, not an integer"),
            ({**whole, "exitCode": None}, "the response's exitCode is of type NoneType, not an integer"),
            ({**whole, "exitCode": True}, "the response's exitCode is of type bool, not an integer"),
            ({**whole, "exitCode": 1.5}, "the response's exitCode is of type float, not an integer"),
            ({**whole, "kubeconfig": 5}, "the response's kubeconfig is of type int, not a string"),
            ({"stdout": "NAME STATUS\n", "stderr": ""}, "the response has no exitCode"),
            ({}, "the response has no exitCode"),
        )
        for answer, shape in cases:
            with self.subTest(answer=answer):
                self.sleeps.clear()
                broker = self.broker([(200, {}, answer), (200, {}, OK)])
                code, out, err = self.run_shim(broker)
                self.assertEqual(1, code)
                self.assertEqual("", out)
                self.assertEqual(1, len(broker.requests))
                self.assertEqual([], self.sleeps)
                self.assertEqual(f"credential proxy error (HTTP 200): {shape}; the command may have run\n", err)

    def test_an_object_with_a_field_of_a_wrong_type_is_not_sent_to_the_fallback(self):
        exec_tier = self.broker([(200, {}, {"stdout": 5, "exitCode": 0})])
        stateful = self.broker([(200, {}, OK)])
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", new=out), patch("sys.stderr", new=err):
            code = credential_proxy_client.execute(
                exec_tier.endpoint, ["kubectl", "get", "ns"], fallback=stateful.endpoint,
                sleep_fn=self.sleeps.append, rng=self.rng,
            )
        self.assertEqual(1, code)
        self.assertEqual("", out.getvalue())
        self.assertEqual(1, len(exec_tier.requests))
        self.assertEqual([], stateful.requests)
        self.assertIn("the command may have run", err.getvalue())

    def test_an_object_that_holds_only_its_exit_code_still_runs_as_before(self):
        """An absent `stdout` or `stderr` is empty, as it was. An exit code from 0 to 255 is the
        shim's as it stands."""
        answers = (
            ({"exitCode": 3}, 3),
            ({"exitCode": 0, "stdout": "ok\n"}, 0),
            ({"exitCode": 0, "kubeconfig": None}, 0),
            ({"exitCode": 255}, 255),
        )
        for answer, expected in answers:
            with self.subTest(answer=answer):
                code, out, err = self.run_shim(self.broker([(200, {}, answer)]))
                self.assertEqual(expected, code)
                self.assertEqual(answer.get("stdout", ""), out)
                self.assertEqual("", err)

    def test_a_negative_exit_code_is_a_signal_death_with_its_output_and_128_plus_the_signal(self):
        """The broker sends a command's return code, and a command that a signal ended has the
        signal's negative number. A shell reports that death as 128 plus the number."""
        cases = ((-9, 137), (-15, 143), (-1, 129), (-127, 255))
        for exit_code, expected in cases:
            with self.subTest(exit_code=exit_code):
                self.sleeps.clear()
                broker = self.broker([(200, {}, {"stdout": "NAME STATUS\n", "stderr": "Killed\n", "exitCode": exit_code})])
                code, out, err = self.run_shim(broker)
                self.assertEqual(expected, code)
                self.assertEqual("NAME STATUS\n", out)
                self.assertEqual("Killed\n", err)
                self.assertEqual(1, len(broker.requests))
                self.assertEqual([], self.sleeps)

    def test_a_signal_death_with_a_cut_payload_is_still_the_status_of_a_cut_payload(self):
        """A cut stdout is not the command's answer, whatever ended the command. A cut that fell
        on stderr alone keeps the command's own status, here the signal's."""
        cut_stdout = {"stdout": "{", "exitCode": -9, "truncated": True, "bytesWritten": 1, "limit": 4096}
        code, _, _ = self.run_shim(self.broker([(200, {}, cut_stdout)]))
        self.assertEqual(credential_proxy_client.EXIT_OUTPUT_TRUNCATED, code)
        cut_stderr = {"stdout": "{}", "stderr": "I0101 ...", "exitCode": -9, "truncated": True, "stdoutTruncated": False}
        code, out, _ = self.run_shim(self.broker([(200, {}, cut_stderr)]))
        self.assertEqual(137, code)
        self.assertEqual("{}", out)

    def test_an_exit_code_that_no_command_can_have_is_one_line_and_exit_1_and_nothing_of_it_is_printed(self):
        """Above 255 no status exists, and `sys.exit` would wrap it: 256 would read as success.
        Below -127 no signal exists. The line names the field and the range, never the value."""
        shape = "the response's exitCode is outside -127 to 255"
        for exit_code in (256, 300, 2147483648, 10**30, -128, -2147483648):
            with self.subTest(exit_code=exit_code):
                self.sleeps.clear()
                answer = {"stdout": "NAME STATUS\n", "stderr": "a warning\n", "exitCode": exit_code}
                broker = self.broker([(200, {}, answer), (200, {}, OK)])
                code, out, err = self.run_shim(broker)
                self.assertEqual(1, code)
                self.assertEqual("", out)
                self.assertEqual(1, len(broker.requests))
                self.assertEqual([], self.sleeps)
                self.assertEqual(f"credential proxy error (HTTP 200): {shape}; the command may have run\n", err)

    def test_an_exit_code_that_no_command_can_have_is_not_sent_to_the_fallback(self):
        exec_tier = self.broker([(200, {}, {"stdout": "NAME STATUS\n", "exitCode": 256})])
        stateful = self.broker([(200, {}, OK)])
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", new=out), patch("sys.stderr", new=err):
            code = credential_proxy_client.execute(
                exec_tier.endpoint, ["kubectl", "get", "ns"], fallback=stateful.endpoint,
                sleep_fn=self.sleeps.append, rng=self.rng,
            )
        self.assertEqual(1, code)
        self.assertEqual("", out.getvalue())
        self.assertEqual(1, len(exec_tier.requests))
        self.assertEqual([], stateful.requests)
        self.assertIn("the command may have run", err.getvalue())

    def test_a_2xx_body_that_is_not_utf_8_is_the_line_of_a_body_that_is_not_json(self):
        for body in (b"\xff", b'{"stdout": "\xff", "exitCode": 0}'):
            with self.subTest(body=body):
                broker = self.broker([(200, {}, body), (200, {}, OK)])
                code, out, err = self.run_shim(broker)
                self.assertEqual(1, code)
                self.assertEqual("", out)
                self.assertEqual(1, len(broker.requests))
                self.assertEqual(
                    "credential proxy error (HTTP 200): non-JSON response; the command may have run\n", err
                )

    # The depth at which `json.loads` gives up depends on the Python version and on the
    # stack, so the tests find a document that the parser of this run refuses.
    DEEP_DOCUMENT_FIRST_DEPTH = 1000
    DEEP_DOCUMENT_LAST_DEPTH = 4_000_000

    def a_document_that_the_parser_refuses(self):
        depth = self.DEEP_DOCUMENT_FIRST_DEPTH
        while depth <= self.DEEP_DOCUMENT_LAST_DEPTH:
            document = "[" * depth + "]" * depth
            try:
                json.loads(document)
            except RecursionError:
                return document
            depth *= 2
        self.skipTest(f"json.loads parses {depth // 2} nested lists; no document is too deep here")

    def test_a_2xx_body_nested_too_deep_for_the_parser_is_the_line_of_a_body_that_is_not_json(self):
        broker = self.broker([(200, {}, self.a_document_that_the_parser_refuses()), (200, {}, OK)])
        code, out, err = self.run_shim(broker)
        self.assertEqual(1, code)
        self.assertEqual("", out)
        self.assertEqual(1, len(broker.requests))
        self.assertEqual([], self.sleeps)
        self.assertEqual("credential proxy error (HTTP 200): non-JSON response; the command may have run\n", err)

    def test_a_refusal_nested_too_deep_for_the_parser_is_a_refusal_with_no_json_body(self):
        broker = self.broker([(502, {}, self.a_document_that_the_parser_refuses()), (200, {}, OK)])
        code, out, err = self.run_shim(broker)
        self.assertEqual(1, code)
        self.assertEqual("", out)
        self.assertEqual(1, len(broker.requests))
        self.assertEqual([], self.sleeps)
        self.assertEqual("credential proxy error (HTTP 502): non-JSON response\n", err)

    def test_a_policy_block_still_exits_77_at_once(self):
        blocked = {"code": "SECURITY_POLICY_BLOCKED", "message": "Command blocked.", "rule": "no-delete"}
        broker = self.broker([(403, {}, blocked), (200, {}, OK)])
        code, _, err = self.run_shim(broker, ("kubectl", "delete", "ns", "x"))
        self.assertEqual(credential_proxy_client.EXIT_SECURITY_POLICY_BLOCKED, code)
        self.assertEqual(1, len(broker.requests))
        self.assertEqual([], self.sleeps)
        self.assertIn("policy rule: no-delete", err)

    def test_a_plain_200_is_unchanged(self):
        broker = self.broker([(200, {}, OK)])
        code, out, err = self.run_shim(broker)
        self.assertEqual((0, OK["stdout"], ""), (code, out, err))
        self.assertEqual(1, len(broker.requests))
        self.assertEqual([], self.sleeps)

    def test_any_other_json_error_is_printed_once(self):
        broker = self.broker([(400, {}, {"error": "argv is required"}), (200, {}, OK)])
        code, _, err = self.run_shim(broker)
        self.assertEqual(1, code)
        self.assertEqual(1, len(broker.requests))
        self.assertEqual("argv is required", err.strip())

    def held_refusal(self, status, body, headers=None):
        """An HTTPError the test keeps hold of, and its body. Held, the error is not
        collected, so a body that reads as closed was closed by the shim and not by the
        interpreter."""
        stream = body if isinstance(body, io.BytesIO) else io.BytesIO(
            body if isinstance(body, bytes) else json.dumps(body).encode()
        )
        error = urllib.error.HTTPError("http://broker.invalid/v1/exec", status, "refused", headers or {}, stream)
        self.addCleanup(error.close)
        return error, stream

    def run_shim_over(self, replies):
        """The shim over `replies`, each an HTTPError it raises or a reply body it reads."""
        out, err = io.StringIO(), io.StringIO()
        with patch.object(credential_proxy_client, "open_broker_request", side_effect=replies), \
                patch("sys.stdout", new=out), patch("sys.stderr", new=err):
            code = credential_proxy_client.execute(
                "http://broker.invalid", ["kubectl", "get", "ns"], sleep_fn=self.sleeps.append, rng=self.rng
            )
        return code, out.getvalue(), err.getvalue()

    def test_a_printed_refusal_is_closed_and_its_text_was_read_first(self):
        error, stream = self.held_refusal(400, {"error": "argv is required"})
        code, _, err = self.run_shim_over([error])
        self.assertEqual(1, code)
        self.assertEqual("argv is required", err.strip())
        self.assertTrue(stream.closed, "the shim left the refusal open")

    def test_a_refusal_with_no_json_body_is_closed(self):
        error, stream = self.held_refusal(500, b"<html>internal error</html>")
        code, _, err = self.run_shim_over([error])
        self.assertEqual(1, code)
        self.assertIn("credential proxy error (HTTP 500): non-JSON response", err)
        self.assertTrue(stream.closed, "the shim left the refusal open")

    def test_a_refusal_whose_body_drops_is_closed(self):
        error, stream = self.held_refusal(503, BodyThatDrops())
        code, _, err = self.run_shim_over([error])
        self.assertEqual(1, code)
        self.assertIn("the connection dropped while the refusal was read", err)
        self.assertTrue(stream.closed, "the shim left the refusal open")

    def test_each_retried_refusal_is_closed_and_its_retry_after_still_sets_the_wait(self):
        # Five 429s: four waits, then the throttling line. The status and the
        # Retry-After header are read off each error after it is closed.
        held = [self.held_refusal(429, PRESSURE, {"Retry-After": "4"}) for _ in range(5)]
        code, _, err = self.run_shim_over([error for error, _ in held])
        self.assertEqual(1, code)
        self.assertEqual(4, len(self.sleeps))
        for delay in self.sleeps:
            self.assertGreaterEqual(delay, 2.0)
            self.assertLessEqual(delay, 4.0)
        self.assertIn("gave up after 5 attempts (HTTP 429)", err.strip().splitlines()[-1])
        self.assertEqual([True] * 5, [stream.closed for _, stream in held], "the shim left a refusal open")

    def test_a_refusal_that_is_retried_into_a_reply_is_closed(self):
        error, stream = self.held_refusal(503, BUSY_SLOT)
        code, out, err = self.run_shim_over([error, io.BytesIO(json.dumps(OK).encode())])
        self.assertEqual(0, code, err)
        self.assertEqual(OK["stdout"], out)
        self.assertTrue(stream.closed, "the shim left the refusal open")

    def test_the_status_headers_and_payload_stay_on_a_closed_refusal(self):
        error, stream = self.held_refusal(429, PRESSURE, {"Retry-After": "4"})
        payload = credential_proxy_client._refusal_payload(error)
        self.assertTrue(stream.closed)
        self.assertEqual(PRESSURE, payload)
        self.assertEqual(PRESSURE, error.shim_payload)
        self.assertFalse(error.shim_dropped)
        self.assertEqual(429, error.code)
        self.assertEqual("4", error.headers.get("Retry-After"))


class ExecRefusalNestedTooDeepTest(unittest.TestCase):
    """A `/v1/exec` refusal with a top-level value that puts it over MAX_VCS_BODY_DEPTH: the key
    stays and a text takes the value's place, so no reader of the refusal prints the value. The
    parser takes a deeper body than `str` and `print` do."""

    LEFT_OUT = "left out: nested too deep to read"
    BLOCKED = sorted(credential_proxy_client.POLICY_BLOCKED_CODES)[0]
    BOUND = credential_proxy_client.MAX_VCS_BODY_DEPTH

    @staticmethod
    def _nested_lists(levels):
        """The JSON text of `levels` lists, one inside the other."""
        return "[" * levels + "]" * levels

    def _payload(self, status, body):
        """The refusal as the shim holds it, and the error it came from."""
        stream = io.BytesIO(body.encode("utf-8"))
        error = urllib.error.HTTPError("http://broker.invalid/v1/exec", status, "refused", {}, stream)
        self.addCleanup(error.close)
        payload = credential_proxy_client._refusal_payload(error)
        self.assertTrue(stream.closed, "the shim left the refusal open")
        return payload, error

    def _printed(self, status, body):
        """The exit code and the stderr text of the shim's refusal lines."""
        payload, error = self._payload(status, body)
        err = io.StringIO()
        with patch("sys.stderr", new=err):
            code = credential_proxy_client._exec_refused(error, payload)
        return code, err.getvalue()

    def test_a_value_at_the_bound_stays_and_one_level_more_gets_the_text(self):
        """The refusal object is one level; a value has the rest."""
        at_the_bound, too_deep = self._nested_lists(self.BOUND - 1), self._nested_lists(self.BOUND)
        kept, _ = self._payload(400, '{"error": "argv is required", "detail": %s}' % at_the_bound)
        self.assertEqual(json.loads(at_the_bound), kept["detail"])
        trimmed, _ = self._payload(400, '{"error": "argv is required", "detail": %s}' % too_deep)
        self.assertEqual({"error": "argv is required", "detail": self.LEFT_OUT}, trimmed)

    def test_an_error_that_is_too_deep_is_printed_as_the_status(self):
        body = '{"error": %s}' % self._nested_lists(self.BOUND)
        code, err = self._printed(403, body)
        self.assertEqual(1, code)
        self.assertEqual("HTTP 403\n", err)
        payload, _ = self._payload(403, body)
        self.assertEqual("HTTP 403", credential_proxy_client.refusal_text(payload))

    def test_a_policy_refusal_keeps_its_code_and_a_text_takes_each_part_that_is_too_deep(self):
        too_deep = self._nested_lists(self.BOUND)
        code, err = self._printed(
            403, '{"code": "%s", "message": %s, "rule": %s}' % (self.BLOCKED, too_deep, too_deep)
        )
        self.assertEqual(credential_proxy_client.EXIT_SECURITY_POLICY_BLOCKED, code)
        self.assertEqual([self.LEFT_OUT, f"policy rule: {self.LEFT_OUT}"], err.splitlines())

    def test_a_busy_refusal_keeps_the_key_of_a_bound_that_is_too_deep(self):
        """A busy refusal with no `bound` is sent again. One with a `bound` that the shim cannot
        read is not that refusal, so the key stays."""
        payload, _ = self._payload(
            503, '{"status": "busy", "code": "CREDENTIAL_PROXY_BUSY", "bound": %s}' % self._nested_lists(self.BOUND)
        )
        self.assertEqual(self.LEFT_OUT, payload[credential_proxy_client.BUSY_BOUND_KEY])
        self.assertEqual("CREDENTIAL_PROXY_BUSY", payload["code"])

    def test_the_verb_line_is_printed_for_a_list_of_words_only(self):
        policy = '{"code": "%s", "message": "blocked", "rule": "r1", "verb": %%s}' % self.BLOCKED
        shown = {
            '["get", "pods"]': ["blocked", "policy rule: r1", "policy verb: get pods"],
            # Too deep: a text took the list's place. A text has no words.
            '["get", %s]' % self._nested_lists(self.BOUND): ["blocked", "policy rule: r1"],
            '"get pods"': ["blocked", "policy rule: r1"],
            '{"get": "pods"}': ["blocked", "policy rule: r1"],
            "[]": ["blocked", "policy rule: r1"],
            "7": ["blocked", "policy rule: r1"],
            "true": ["blocked", "policy rule: r1"],
        }
        for verb, lines in shown.items():
            with self.subTest(verb=verb[:24]):
                code, err = self._printed(403, policy % verb)
                self.assertEqual(credential_proxy_client.EXIT_SECURITY_POLICY_BLOCKED, code)
                self.assertEqual(lines, err.splitlines())

    def test_a_body_at_the_depth_where_print_gives_up_ends_in_a_line_not_a_traceback(self):
        """At about 100,000 levels `str` of the value raises RecursionError on Python 3.14, the
        Python of the sandbox image. The parser of Python 3.13 and older refuses that body, and
        the refusal then reads as one with no JSON body; there this test holds that line only."""
        deep = self._nested_lists(100_000)
        try:
            json.loads(deep)
            parsed = True
        except RecursionError:
            parsed = False
        no_json = [f"credential proxy error (HTTP 403): {credential_proxy_client.NON_JSON_RESPONSE_TEXT}"]
        for body, lines in (
            ('{"error": %s}' % deep, ["HTTP 403"]),
            ('{"code": "%s", "message": %s}' % (self.BLOCKED, deep), [self.LEFT_OUT, "policy rule: unknown"]),
        ):
            with self.subTest(body=body[:24]):
                _, err = self._printed(403, body)
                self.assertEqual(lines if parsed else no_json, err.splitlines())

    def test_the_shim_prints_the_status_for_a_refusal_with_an_error_that_is_too_deep(self):
        """Through `execute`, over a real socket."""
        broker = ScriptedBroker([(403, {"Content-Type": "application/json"}, '{"error": %s}' % self._nested_lists(self.BOUND))])
        self.addCleanup(broker.close)
        out, err = io.StringIO(), io.StringIO()
        with patch.dict("os.environ", {"CREDENTIAL_PROXY_TOKEN_FILE": "", "KUBECONFIG": ""}), \
                patch("sys.stdout", new=out), patch("sys.stderr", new=err):
            code = credential_proxy_client.execute(
                broker.endpoint, ["kubectl", "get", "ns"], sleep_fn=lambda _: None, rng=random.Random(7)
            )
        self.assertEqual((1, "", "HTTP 403\n"), (code, out.getvalue(), err.getvalue()))
        self.assertEqual(1, len(broker.requests))


class RetryScheduleTest(unittest.TestCase):
    """The delay and the refusal filter, without a server."""

    class Pinned:
        def __init__(self):
            self.draws = []

        def uniform(self, low, high):
            self.draws.append((low, high))
            return high

    def test_the_exponential_bases_are_2_4_8_16(self):
        rng = self.Pinned()
        delays = [credential_proxy_client.retry_delay_seconds(k, None, rng) for k in range(4)]
        self.assertEqual([2.0, 4.0, 8.0, 16.0], delays)
        self.assertEqual([(1.0, 2.0), (2.0, 4.0), (4.0, 8.0), (8.0, 16.0)], rng.draws)
        self.assertEqual(16.0, credential_proxy_client.retry_delay_seconds(9, None, rng))

    def test_retry_after_is_the_base_held_between_2_and_30(self):
        rng = self.Pinned()
        self.assertEqual(4.0, credential_proxy_client.retry_delay_seconds(0, "4", rng))
        self.assertEqual((2.0, 4.0), rng.draws[-1])
        self.assertEqual(30.0, credential_proxy_client.retry_delay_seconds(0, "45", rng))
        self.assertEqual(2.5, credential_proxy_client.retry_delay_seconds(3, " 2.5 ", rng))
        # A header under the backoff floor, 0 or negative included, still waits
        # the floor, jittered: a zero base would make the retries a burst.
        for header in ("1.5", "0", "-3"):
            self.assertEqual(2.0, credential_proxy_client.retry_delay_seconds(0, header, rng), header)
            self.assertEqual((1.0, 2.0), rng.draws[-1], header)

    def test_an_unreadable_retry_after_falls_back(self):
        rng = self.Pinned()
        for header in ("Wed, 21 Oct 2026 07:28:00 GMT", "", "nan", "inf", "soon"):
            self.assertEqual(8.0, credential_proxy_client.retry_delay_seconds(2, header, rng), header)

    def test_retry_wait_is_spent_by_count_or_by_deadline(self):
        rng = self.Pinned()
        wait = credential_proxy_client.retry_wait
        # Immediate refusals: four waits, then None.
        self.assertEqual(2.0, wait(1, 0.0, None, rng, lambda: 0.0))
        self.assertEqual(16.0, wait(4, 0.0, None, rng, lambda: 0.0))
        self.assertIsNone(wait(5, 0.0, None, rng, lambda: 0.0))
        # A waited refusal: 60.5 s elapsed, 2 s of sleep and a 60 s admission wait still fit 170 s.
        self.assertEqual(2.0, wait(1, 0.0, None, rng, lambda: 60.5))
        # 122.5 s elapsed: another admission wait would end past the deadline.
        self.assertIsNone(wait(2, 0.0, None, rng, lambda: 122.5))
        # A long Retry-After counts against the deadline too.
        self.assertIsNone(wait(1, 0.0, "30", rng, lambda: 81.0))
        self.assertEqual(30.0, wait(1, 0.0, "30", rng, lambda: 79.0))
        # A caller's shorter deadline: one waited attempt fits 120 s, a second does not.
        self.assertIsNone(wait(1, 0.0, None, rng, lambda: 60.5, deadline=120.0))
        self.assertEqual(2.0, wait(1, 0.0, None, rng, lambda: 0.5, deadline=120.0))
        # The preflight's 60 s: a retry's admission wait alone reaches it, so
        # not even a refusal answered at once is retried.
        self.assertIsNone(wait(1, 0.0, None, rng, lambda: 0.0, deadline=60.0))

    def test_the_callers_deadline_only_shortens_the_shims(self):
        read = credential_proxy_client.retry_deadline_seconds
        default = credential_proxy_client.RETRY_DEADLINE_SECONDS
        name = credential_proxy_client.RETRY_DEADLINE_ENV
        self.assertEqual(default, read({}))
        self.assertEqual(120.0, read({name: "120"}))
        self.assertEqual(120.0, read({name: " 120 "}))
        self.assertEqual(0.0, read({name: "0"}))
        self.assertEqual(default, read({name: "500"}))
        for bad in ("", "soon", "-1", "inf", "nan"):
            self.assertEqual(default, read({name: bad}), bad)

    def test_the_default_rng_jitters_inside_the_window(self):
        for _ in range(50):
            delay = credential_proxy_client.retry_delay_seconds(1, None)
            self.assertGreaterEqual(delay, 2.0)
            self.assertLessEqual(delay, 4.0)

    def test_which_busy_replies_are_retried(self):
        retryable = credential_proxy_client.busy_reply_retryable
        for bound in sorted(credential_proxy_client.RETRYABLE_BUSY_BOUNDS):
            self.assertTrue(retryable({"code": "CREDENTIAL_PROXY_BUSY", "bound": bound}), bound)
        self.assertTrue(retryable({"code": "CREDENTIAL_PROXY_BUSY"}))
        self.assertTrue(retryable({"code": "CREDENTIAL_PROXY_RESOURCE_PRESSURE"}))
        for bound in ("session", "scope", "refresh-lock", "other"):
            self.assertFalse(retryable({"code": "CREDENTIAL_PROXY_BUSY", "bound": bound}), bound)
        # A bound that is not a string is not one the shim knows, and must not
        # raise out of the lookup.
        for bound in (["slot"], {"slot": True}, 1, 0.5, True):
            self.assertFalse(retryable({"code": "CREDENTIAL_PROXY_BUSY", "bound": bound}), repr(bound))
        self.assertFalse(retryable({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}))
        self.assertFalse(retryable({"code": "SECURITY_POLICY_BLOCKED"}))
        self.assertFalse(retryable(None))
        self.assertFalse(retryable(["CREDENTIAL_PROXY_BUSY"]))

    def test_which_exec_answers_are_retried(self):
        retryable = credential_proxy_client.exec_refusal_retryable
        overloaded = {"x-envoy-overloaded": "true"}
        self.assertTrue(retryable(429, {}, None))
        self.assertTrue(retryable(429, {}, {"error": "anything"}))
        self.assertTrue(retryable(503, {}, {"code": "CREDENTIAL_PROXY_BUSY", "bound": "slot"}))
        self.assertTrue(retryable(503, overloaded, None))
        self.assertFalse(retryable(503, {}, None))
        self.assertFalse(retryable(503, overloaded, {"code": "CREDENTIAL_PROXY_BUSY", "bound": "session"}))
        self.assertFalse(retryable(503, {}, {"error": "a plain failure"}))
        self.assertFalse(retryable(500, overloaded, None))
        self.assertFalse(retryable(403, {}, {"code": "SECURITY_POLICY_BLOCKED"}))

    def test_the_envoy_header_is_read_case_insensitively(self):
        headers = http.client.HTTPMessage()
        headers["X-Envoy-Overloaded"] = "true"
        self.assertTrue(credential_proxy_client.exec_refusal_retryable(503, headers, None))


class ApiSessionRetriesTheBrokerOnlyTest(unittest.TestCase):
    """The relay waits out the broker's own refusal and hands an upstream one back."""

    ENDPOINT = "http://agent-credential-proxy.kubeagents-system.svc.cluster.local:8765"
    URL = "https://monitoring.googleapis.com/v3/projects/kagents-dev/timeSeries"

    class Response:
        def __init__(self, status_code, body, headers=None):
            self.status_code = status_code
            self._body = body
            self.headers = headers or {}

        def json(self):
            if isinstance(self._body, (dict, list)):
                return self._body
            raise ValueError("not JSON")

    class ScriptedHttp:
        def __init__(self, responses):
            self.responses = list(responses)
            self.calls = []

        def get(self, url, *, params=None, headers=None, timeout=None):
            self.calls.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
            return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]

    def setUp(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, True)
        token_file = directory / "token"
        token_file.write_text("caller-token\n", encoding="utf-8")
        patcher = patch.dict(
            os.environ, {"CREDENTIAL_PROXY_URL": self.ENDPOINT, "CREDENTIAL_PROXY_TOKEN_FILE": str(token_file)}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sleeps = []

    def session(self, responses):
        http_ = self.ScriptedHttp(responses)
        return http_, credential_proxy_client.ApiSession(
            http=http_, sleep_fn=self.sleeps.append, rng=random.Random(3)
        )

    def test_the_retry_line_has_the_status_for_a_busy_reply_with_an_error_that_is_too_deep(self):
        """The line prints the refusal's text. A value that puts the refusal over
        MAX_VCS_BODY_DEPTH gets a text in its place, as for a `/v1/exec` refusal."""
        bound = credential_proxy_client.MAX_VCS_BODY_DEPTH
        too_deep = json.loads("[" * bound + "]" * bound)
        ok = self.Response(200, {"timeSeries": []})
        http_, session = self.session([self.Response(503, {**BUSY_SLOT, "error": too_deep}), ok])
        with patch("sys.stderr", new=io.StringIO()) as err:
            self.assertIs(ok, session.get(self.URL, timeout=30))
        self.assertEqual(2, len(http_.calls))
        (line,) = err.getvalue().strip().splitlines()
        self.assertTrue(line.startswith("credential proxy busy (HTTP 503): HTTP 503; retrying in "), line)
        self.assertNotIn("[", line)

    def test_a_broker_busy_then_a_200_is_one_answer(self):
        ok = self.Response(200, {"timeSeries": []})
        http_, session = self.session([
            self.Response(503, BUSY_SLOT, {"Retry-After": "4"}),
            self.Response(429, PRESSURE),
            ok,
        ])
        with patch("sys.stderr", new=io.StringIO()) as err:
            self.assertIs(ok, session.get(self.URL, params={"pageSize": 1}, timeout=30))
        self.assertEqual(3, len(http_.calls))
        self.assertEqual({call["url"] for call in http_.calls}, {http_.calls[0]["url"]})
        self.assertEqual([{"pageSize": 1}] * 3, [call["params"] for call in http_.calls])
        self.assertEqual([30] * 3, [call["timeout"] for call in http_.calls])
        self.assertEqual(2, len(self.sleeps))
        self.assertGreaterEqual(self.sleeps[0], 2.0)
        self.assertLessEqual(self.sleeps[0], 4.0)
        self.assertEqual(2, len(err.getvalue().strip().splitlines()))

    def test_a_refusal_whose_body_is_too_deep_for_the_parser_is_handed_back_as_one_with_no_json_body(self):
        """`json()` raises RecursionError for a body nested very deep. The relay reads that as a
        body that is not JSON: an upstream answer, handed back and not waited out."""

        class TooDeep(self.Response):
            def json(self):
                raise RecursionError("maximum recursion depth exceeded")

        for status in (503, 429):
            with self.subTest(status=status):
                self.sleeps.clear()
                refused = TooDeep(status, None)
                http_, session = self.session([refused, self.Response(200, {"timeSeries": []})])
                self.assertIs(refused, session.get(self.URL, timeout=30))
                self.assertEqual(1, len(http_.calls))
                self.assertEqual([], self.sleeps)

    def test_an_error_of_json_of_another_type_gets_out_of_the_read(self):
        """The session reads three errors of `json()` as a body that is not JSON: ValueError, AttributeError
        and RecursionError. Another error is not hidden as one. RuntimeError is the parent of RecursionError."""
        for fault in (TypeError("a fault of the reply object"), RuntimeError("another fault"), OSError("the read broke")):

            class Broken(self.Response):
                def json(self, fault=fault):
                    raise fault

            with self.subTest(fault=type(fault).__name__):
                http_, session = self.session([Broken(503, None), self.Response(200, {"timeSeries": []})])
                with self.assertRaises(type(fault)) as caught:
                    session.get(self.URL, timeout=30)
                self.assertIs(caught.exception, fault)
                self.assertEqual(1, len(http_.calls))

    def test_a_real_reply_with_a_document_that_the_parser_refuses_has_no_json_body(self):
        """The same through a reply object of `requests` and a document that the parser of this run refuses."""
        try:
            import requests
        except ImportError:
            self.skipTest("requests is not installed here; the sandbox image has it")
        depth = 1000
        while depth <= 4_000_000:
            document = "[" * depth + "]" * depth
            try:
                json.loads(document)
            except RecursionError:
                break
            depth *= 2
        else:
            self.skipTest(f"json.loads parses {depth // 2} nested lists; no document is too deep here")
        reply = requests.models.Response()
        reply.status_code = 503
        reply._content = document.encode("utf-8")
        self.assertIsNone(credential_proxy_client.ApiSession._json_body(reply))

    def test_a_draining_refusal_drops_the_pooled_connections_before_the_retry(self):
        # A draining exec pod answers on the caller's keep-alive connection to
        # its Envoy; only a new connection reaches another replica.
        class ClosingHttp(self.ScriptedHttp):
            def __init__(self, responses):
                super().__init__(responses)
                self.events = []

            def get(self, url, **kwargs):
                self.events.append("get")
                return super().get(url, **kwargs)

            def close(self):
                self.events.append("close")

        ok = self.Response(200, {"timeSeries": []})
        draining = ClosingHttp([self.Response(503, BUSY_DRAINING), ok])
        slot = ClosingHttp([self.Response(503, BUSY_SLOT), ok])
        for http_ in (draining, slot):
            session = credential_proxy_client.ApiSession(http=http_, sleep_fn=self.sleeps.append, rng=random.Random(3))
            with patch("sys.stderr", new=io.StringIO()):
                self.assertIs(ok, session.get(self.URL))
        self.assertEqual(["get", "close", "get"], draining.events)
        self.assertEqual(["get", "get"], slot.events)

    def test_a_broker_that_stays_busy_hands_back_its_last_answer(self):
        busy = self.Response(503, BUSY_SLOT)
        http_, session = self.session([busy])
        with patch("sys.stderr", new=io.StringIO()):
            self.assertIs(busy, session.get(self.URL))
        self.assertEqual(5, len(http_.calls))
        self.assertEqual(4, len(self.sleeps))

    def test_the_relay_stops_at_the_deadline_too(self):
        readings = iter([0.0, 60.5, 122.5])
        busy = self.Response(503, BUSY_SLOT)
        http_ = self.ScriptedHttp([busy])
        session = credential_proxy_client.ApiSession(
            http=http_, sleep_fn=self.sleeps.append, rng=random.Random(3), clock=lambda: next(readings)
        )
        with patch("sys.stderr", new=io.StringIO()):
            self.assertIs(busy, session.get(self.URL))
        self.assertEqual(2, len(http_.calls))
        self.assertEqual(1, len(self.sleeps))

    def test_the_relay_keeps_to_a_caller_s_shorter_deadline_too(self):
        readings = iter([0.0, 60.5])
        busy = self.Response(503, BUSY_SLOT)
        http_ = self.ScriptedHttp([busy])
        session = credential_proxy_client.ApiSession(
            http=http_, sleep_fn=self.sleeps.append, rng=random.Random(3), clock=lambda: next(readings)
        )
        with patch.dict("os.environ", {credential_proxy_client.RETRY_DEADLINE_ENV: "120"}), \
                patch("sys.stderr", new=io.StringIO()):
            self.assertIs(busy, session.get(self.URL))
        self.assertEqual(1, len(http_.calls))
        self.assertEqual([], self.sleeps)

    def test_an_upstream_429_passes_through_at_once(self):
        quota = self.Response(429, {"error": {"code": 429, "message": "Quota exceeded", "status": "RESOURCE_EXHAUSTED"}})
        http_, session = self.session([quota, self.Response(200, {})])
        self.assertIs(quota, session.get(self.URL))
        self.assertEqual(1, len(http_.calls))
        self.assertEqual([], self.sleeps)

    def test_an_upstream_503_and_a_session_cap_pass_through(self):
        for refused in (
            self.Response(503, {"error": {"code": 503, "status": "UNAVAILABLE"}}),
            self.Response(503, "<html>upstream</html>"),
            self.Response(503, BUSY_SESSION),
        ):
            http_, session = self.session([refused, self.Response(200, {})])
            self.assertIs(refused, session.get(self.URL))
            self.assertEqual(1, len(http_.calls))
        self.assertEqual([], self.sleeps)

    def test_a_transport_that_returns_no_status_is_handed_back(self):
        http_, session = self.session(["upstream-response"])
        self.assertEqual("upstream-response", session.get(self.URL))
        self.assertEqual([], self.sleeps)


class WorkerKubeProxyKubeconfigTest(unittest.TestCase):
    """Worker pods (UID 1000 with /home/node) initialize and merge ~/.kube/config."""

    PROXY_URL = "https://platform-agent-kube-proxy.kubeagents-system.svc.cluster.local:8443"
    HOST_CTX = "gke_acme-prod_us-central1_host-cluster"
    TARGET_CTX = "gke_acme-prod_us-central1_target-cluster"

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.worker_home = self.root / "home" / "node"
        self.worker_home.mkdir(parents=True)
        self.worker_kubeconfig = self.worker_home / ".kube" / "config"
        self.shared_kubeconfig = self.root / "opt" / "data" / ".kubeconfig"

    def test_caller_default_kubeconfig_path_distinguishes_worker_from_shell_sandbox(self):
        with patch.object(credential_proxy_client.os, "geteuid", return_value=1000), \
                patch.object(credential_proxy_client, "SANDBOX_WORKER_KUBECONFIG_PATH", self.worker_kubeconfig), \
                patch.object(credential_proxy_client, "SANDBOX_SHARED_KUBECONFIG_PATH", self.shared_kubeconfig):
            self.assertEqual(self.worker_kubeconfig, credential_proxy_client._caller_default_kubeconfig_path())
            shutil.rmtree(self.worker_home)
            self.assertEqual(self.shared_kubeconfig, credential_proxy_client._caller_default_kubeconfig_path())

    def test_ensure_kube_proxy_context_initializes_host_kubeconfig_and_merges_target(self):
        env = {
            "KUBE_PROXY_URL": self.PROXY_URL,
            "KUBE_PROXY_HOST_CONTEXT": self.HOST_CTX,
            "KUBE_PROXY_CA_FILE": "/var/run/secrets/kubeagents/kube-proxy-ca/ca.crt",
            "CREDENTIAL_PROXY_TOKEN_FILE": "/var/run/secrets/kubeagents/credential-proxy/token",
            "KUBECONFIG": "",
        }
        with patch.dict("os.environ", env, clear=False), \
                patch.object(credential_proxy_client.os, "geteuid", return_value=os.geteuid()), \
                patch.object(credential_proxy_client, "SANDBOX_HERMES_UID", -1), \
                patch.object(credential_proxy_client, "SANDBOX_WORKER_UID", os.geteuid()), \
                patch.object(credential_proxy_client, "SANDBOX_WORKER_KUBECONFIG_PATH", self.worker_kubeconfig), \
                patch.object(credential_proxy_client, "SANDBOX_SHARED_KUBECONFIG_PATH", self.shared_kubeconfig):
            credential_proxy_client.ensure_kube_proxy_context_for_argv(
                ["kubectl", f"--context={self.TARGET_CTX}", "get", "pods"]
            )
        self.assertTrue(self.worker_kubeconfig.is_file())
        text = self.worker_kubeconfig.read_text(encoding="utf-8")
        self.assertIn(f"current-context: {self.HOST_CTX}", text)
        self.assertIn(f"{self.PROXY_URL}/clusters/{self.HOST_CTX}", text)
        self.assertIn(f"{self.PROXY_URL}/clusters/{self.TARGET_CTX}", text)

    def test_ensure_kube_proxy_context_creates_kubeconfig_when_host_context_is_unset(self):
        env = {
            "KUBE_PROXY_URL": self.PROXY_URL,
            "KUBE_PROXY_HOST_CONTEXT": "",
            "KUBE_PROXY_CA_FILE": "/var/run/secrets/kubeagents/kube-proxy-ca/ca.crt",
            "CREDENTIAL_PROXY_TOKEN_FILE": "/var/run/secrets/kubeagents/credential-proxy/token",
            "KUBECONFIG": "",
        }
        with patch.dict("os.environ", env, clear=False), \
                patch.object(credential_proxy_client.os, "geteuid", return_value=os.geteuid()), \
                patch.object(credential_proxy_client, "SANDBOX_HERMES_UID", -1), \
                patch.object(credential_proxy_client, "SANDBOX_WORKER_UID", os.geteuid()), \
                patch.object(credential_proxy_client, "SANDBOX_WORKER_KUBECONFIG_PATH", self.worker_kubeconfig), \
                patch.object(credential_proxy_client, "SANDBOX_SHARED_KUBECONFIG_PATH", self.shared_kubeconfig):
            credential_proxy_client.ensure_kube_proxy_context_for_argv(
                ["kubectl", f"--context={self.TARGET_CTX}", "get", "pods"]
            )
        self.assertTrue(self.worker_kubeconfig.is_file())
        text = self.worker_kubeconfig.read_text(encoding="utf-8")
        self.assertIn(f"current-context: {self.TARGET_CTX}", text)
        self.assertIn(f"{self.PROXY_URL}/clusters/{self.TARGET_CTX}", text)


class LoopbackKubeProxyKubeconfigTest(unittest.TestCase):
    """A profile worker's `KUBE_PROXY_URL` is its adapter's loopback proxy, plain http on
    127.0.0.1, which attaches the credentials itself. The kubeconfig for it names no CA and
    no token file; every other URL, plain http to another host included, gets both."""

    LOOPBACK_URL = "http://127.0.0.1:41873"
    HTTPS_URL = "https://platform-agent-kube-proxy.kubeagents-system.svc.cluster.local:8443"
    CA_FILE = "/var/run/secrets/kubeagents/kube-proxy-ca/ca.crt"
    TOKEN_FILE = "/var/run/secrets/kubeagents/credential-proxy/token"
    HOST_CTX = "gke_acme-prod_us-central1_host-cluster"
    TARGET_CTX = "gke_acme-prod_us-central1_target-cluster"
    NOT_LOOPBACK = (
        HTTPS_URL,
        "https://127.0.0.1:8443",
        "http://kube-proxy.kubeagents-system.svc:8443",
        "http://127.0.0.2:8443",
        "http://localhost:8443",
        "http://127.0.0.1",
        "http://127.0.0.1:8443/prefix",
        "http://127.0.0.1:8443@elsewhere",
    )

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.kubeconfig = self.root / ".kubeconfig"

    def build(self, proxy_url, context=None):
        import yaml

        return yaml.safe_load(
            credential_proxy_client.build_kube_proxy_kubeconfig(
                context or self.HOST_CTX, proxy_url=proxy_url, ca_file=self.CA_FILE, token_file=self.TOKEN_FILE
            )
        )

    def merge(self, proxy_url):
        import yaml

        credential_proxy_client._merge_context_into_kubeconfig_file(
            self.kubeconfig, self.TARGET_CTX, proxy_url, self.CA_FILE, self.TOKEN_FILE
        )
        return yaml.safe_load(self.kubeconfig.read_text(encoding="utf-8"))

    def test_the_loopback_kubeconfig_names_no_ca_and_no_token_file(self):
        doc = self.build(self.LOOPBACK_URL)
        self.assertEqual(
            [{"name": self.HOST_CTX, "cluster": {"server": f"{self.LOOPBACK_URL}/clusters/{self.HOST_CTX}"}}],
            doc["clusters"],
        )
        self.assertEqual([{"name": credential_proxy_client.KUBE_PROXY_USER_NAME, "user": {}}], doc["users"])

    def test_everything_else_in_the_loopback_kubeconfig_is_as_for_any_proxy(self):
        loopback, https = self.build(self.LOOPBACK_URL), self.build(self.HTTPS_URL)
        for key in ("apiVersion", "kind", "contexts", "current-context"):
            self.assertEqual(https[key], loopback[key], key)
        self.assertEqual(self.HOST_CTX, loopback["current-context"])

    def test_a_trailing_slash_on_the_loopback_url_changes_nothing(self):
        with patch.dict(os.environ, {"KUBE_PROXY_URL": self.LOOPBACK_URL + "/"}):
            import yaml

            doc = yaml.safe_load(credential_proxy_client.build_kube_proxy_kubeconfig(self.HOST_CTX))
        self.assertEqual({"server": f"{self.LOOPBACK_URL}/clusters/{self.HOST_CTX}"}, doc["clusters"][0]["cluster"])
        self.assertEqual({}, doc["users"][0]["user"])

    def test_any_other_url_keeps_the_ca_and_the_token_file(self):
        for proxy_url in self.NOT_LOOPBACK:
            with self.subTest(proxy_url=proxy_url):
                self.assertFalse(credential_proxy_client._is_kube_proxy_loopback(proxy_url))
                doc = self.build(proxy_url)
                self.assertEqual(self.CA_FILE, doc["clusters"][0]["cluster"]["certificate-authority"])
                self.assertEqual({"tokenFile": self.TOKEN_FILE}, doc["users"][0]["user"])

    def test_a_merge_for_the_loopback_writes_no_ca_and_no_token_file(self):
        self.kubeconfig.write_text(
            credential_proxy_client.build_kube_proxy_kubeconfig(
                self.HOST_CTX, proxy_url=self.LOOPBACK_URL, ca_file=self.CA_FILE, token_file=self.TOKEN_FILE
            ),
            encoding="utf-8",
        )
        doc = self.merge(self.LOOPBACK_URL)
        self.assertEqual(
            [
                {"name": self.HOST_CTX, "cluster": {"server": f"{self.LOOPBACK_URL}/clusters/{self.HOST_CTX}"}},
                {"name": self.TARGET_CTX, "cluster": {"server": f"{self.LOOPBACK_URL}/clusters/{self.TARGET_CTX}"}},
            ],
            doc["clusters"],
        )
        self.assertEqual([{"name": credential_proxy_client.KUBE_PROXY_USER_NAME, "user": {}}], doc["users"])
        self.assertEqual(self.HOST_CTX, doc["current-context"], "a merge never moves the current context")
        self.assertEqual([self.HOST_CTX, self.TARGET_CTX], [c["name"] for c in doc["contexts"]])

    def test_a_second_merge_for_the_loopback_finds_the_context_current(self):
        self.kubeconfig.write_text(
            credential_proxy_client.build_kube_proxy_kubeconfig(
                self.HOST_CTX, proxy_url=self.LOOPBACK_URL, ca_file=self.CA_FILE, token_file=self.TOKEN_FILE
            ),
            encoding="utf-8",
        )
        self.merge(self.LOOPBACK_URL)
        before = self.kubeconfig.read_bytes()
        self.merge(self.LOOPBACK_URL)
        self.assertEqual(before, self.kubeconfig.read_bytes())

    def test_a_merge_for_the_loopback_replaces_an_entry_that_named_a_ca_and_a_token_file(self):
        """A kubeconfig written for an https proxy, then merged for the loopback: the context's
        cluster loses its CA and the shared user its token file."""
        self.kubeconfig.write_text(
            credential_proxy_client.build_kube_proxy_kubeconfig(
                self.TARGET_CTX, proxy_url=self.HTTPS_URL, ca_file=self.CA_FILE, token_file=self.TOKEN_FILE
            ),
            encoding="utf-8",
        )
        doc = self.merge(self.LOOPBACK_URL)
        self.assertEqual(
            [{"name": self.TARGET_CTX, "cluster": {"server": f"{self.LOOPBACK_URL}/clusters/{self.TARGET_CTX}"}}],
            doc["clusters"],
        )
        self.assertEqual([{"name": credential_proxy_client.KUBE_PROXY_USER_NAME, "user": {}}], doc["users"])

    def test_a_merge_for_any_other_url_keeps_the_ca_and_the_token_file(self):
        self.kubeconfig.write_text(
            credential_proxy_client.build_kube_proxy_kubeconfig(
                self.HOST_CTX, proxy_url=self.HTTPS_URL, ca_file=self.CA_FILE, token_file=self.TOKEN_FILE
            ),
            encoding="utf-8",
        )
        doc = self.merge(self.HTTPS_URL)
        for cluster in doc["clusters"]:
            self.assertEqual(self.CA_FILE, cluster["cluster"]["certificate-authority"])
        self.assertEqual(
            [{"name": credential_proxy_client.KUBE_PROXY_USER_NAME, "user": {"tokenFile": self.TOKEN_FILE}}],
            doc["users"],
        )

    def test_a_bare_kubectl_in_a_task_reads_the_host_context_the_adapter_names(self):
        """The wrapper has the client make the default kubeconfig when there is none; its current
        context is `KUBE_PROXY_HOST_CONTEXT`, which the worker adapter sets to the task's target."""
        home_config = self.root / "home" / ".kube" / "config"
        home_config.parent.parent.mkdir()
        environ = {
            "KUBE_PROXY_URL": self.LOOPBACK_URL,
            "KUBE_PROXY_HOST_CONTEXT": self.TARGET_CTX,
            "CREDENTIAL_PROXY_TOKEN_FILE": self.TOKEN_FILE,
        }
        with patch.dict(os.environ, environ), \
                patch.object(credential_proxy_client, "_caller_default_kubeconfig_path", return_value=home_config), \
                patch.object(credential_proxy_client, "SANDBOX_SHARED_KUBECONFIG_PATH", self.root / "absent" / "config"):
            os.environ.pop("KUBE_PROXY_CA_FILE", None)
            credential_proxy_client.ensure_kube_proxy_context_for_argv(["get", "pods"])
        import yaml

        doc = yaml.safe_load(home_config.read_text(encoding="utf-8"))
        self.assertEqual(self.TARGET_CTX, doc["current-context"])
        self.assertEqual(
            {"server": f"{self.LOOPBACK_URL}/clusters/{self.TARGET_CTX}"}, doc["clusters"][0]["cluster"]
        )
        self.assertEqual({}, doc["users"][0]["user"])

    # The host context the worker adapter gives a task that has no cluster
    # (kubeProxyNoTargetContext in a2a/worker-adapter/kubeproxy.go): not a GKE context name.
    NO_TARGET_CTX = "no-cluster-for-this-task"

    def ensure_for_a_bare_kubectl(self, environ):
        """What `--ensure-kubectl-context` leaves as the default kubeconfig for a `kubectl get pods`
        under `environ`, or None when it writes none."""
        import yaml

        home_config = self.root / "home" / ".kube" / "config"
        home_config.parent.parent.mkdir()
        with patch.dict(os.environ, environ), \
                patch.object(credential_proxy_client, "_caller_default_kubeconfig_path", return_value=home_config), \
                patch.object(credential_proxy_client, "SANDBOX_SHARED_KUBECONFIG_PATH", self.root / "absent" / "config"):
            for name in ("KUBE_PROXY_CA_FILE", "KUBE_PROXY_HOST_CONTEXT", "KUBECONFIG"):
                if name not in environ:
                    os.environ.pop(name, None)
            credential_proxy_client.ensure_kube_proxy_context_for_argv(["get", "pods"])
        if not home_config.exists():
            return None
        return yaml.safe_load(home_config.read_text(encoding="utf-8"))

    def test_a_bare_kubectl_in_a_task_with_no_cluster_asks_the_loopback(self):
        """A task with no cluster gets a placeholder host context, so the kubeconfig a bare kubectl
        reads points at the loopback, which says why there is nothing to read. Without one, kubectl
        had no kubeconfig and reported a refused connection to localhost:8080."""
        self.assertIsNone(credential_proxy_client.parse_gke_context(self.NO_TARGET_CTX))
        doc = self.ensure_for_a_bare_kubectl(
            {"KUBE_PROXY_URL": self.LOOPBACK_URL, "KUBE_PROXY_HOST_CONTEXT": self.NO_TARGET_CTX}
        )
        self.assertEqual(self.NO_TARGET_CTX, doc["current-context"])
        self.assertEqual(
            [{"name": self.NO_TARGET_CTX, "cluster": {"server": f"{self.LOOPBACK_URL}/clusters/{self.NO_TARGET_CTX}"}}],
            doc["clusters"],
        )
        self.assertEqual([{"name": credential_proxy_client.KUBE_PROXY_USER_NAME, "user": {}}], doc["users"])
        self.assertEqual(
            [{"name": self.NO_TARGET_CTX, "context": {"cluster": self.NO_TARGET_CTX, "user": credential_proxy_client.KUBE_PROXY_USER_NAME}}],
            doc["contexts"],
        )

    def test_without_a_host_context_no_default_kubeconfig_is_written_as_before(self):
        """The client itself invents no context, for the loopback or any other proxy: the placeholder
        is the adapter's to give."""
        for proxy_url in (self.LOOPBACK_URL, self.HTTPS_URL):
            with self.subTest(proxy_url=proxy_url):
                self.assertIsNone(self.ensure_for_a_bare_kubectl({"KUBE_PROXY_URL": proxy_url}))
                shutil.rmtree(self.root / "home")

    def test_a_host_context_behind_any_other_proxy_is_written_as_before(self):
        doc = self.ensure_for_a_bare_kubectl(
            {
                "KUBE_PROXY_URL": self.HTTPS_URL,
                "KUBE_PROXY_HOST_CONTEXT": self.HOST_CTX,
                "KUBE_PROXY_CA_FILE": self.CA_FILE,
                "CREDENTIAL_PROXY_TOKEN_FILE": self.TOKEN_FILE,
            }
        )
        self.assertEqual(self.HOST_CTX, doc["current-context"])
        self.assertEqual(
            {"server": f"{self.HTTPS_URL}/clusters/{self.HOST_CTX}", "certificate-authority": self.CA_FILE},
            doc["clusters"][0]["cluster"],
        )
        self.assertEqual({"tokenFile": self.TOKEN_FILE}, doc["users"][0]["user"])


class KubeconfigLockOwnerTest(unittest.TestCase):
    """Only the kubeconfig's owner makes the lock beside it. A caller that does
    not own the file cannot change it, and a lock that root made is one the
    agent user cannot open: its later merges stopped without a word."""

    PROXY_URL = "https://platform-agent-kube-proxy.kubeagents-system.svc.cluster.local:8443"
    CA_FILE = "/var/run/secrets/kubeagents/kube-proxy-ca/ca.crt"
    TOKEN_FILE = "/var/run/secrets/kubeagents/credential-proxy/token"
    HOST_CTX = "gke_acme-prod_us-central1_host-cluster"
    TARGET_CTX = "gke_acme-prod_us-central1_target-cluster"

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.kubeconfig = self.root / ".kubeconfig"
        self.kubeconfig.write_text(
            credential_proxy_client.build_kube_proxy_kubeconfig(
                self.HOST_CTX, proxy_url=self.PROXY_URL, ca_file=self.CA_FILE, token_file=self.TOKEN_FILE
            ),
            encoding="utf-8",
        )
        self.lock = self.root / "..kubeconfig.lock"
        self.record = self.root / "..kubeconfig.contexts-registered"

    def merge(self, path=None, as_uid=None):
        """One merge of TARGET_CTX; returns what it wrote to stderr."""
        stderr = io.StringIO()
        uid = os.geteuid() if as_uid is None else as_uid
        with patch.object(credential_proxy_client.os, "geteuid", return_value=uid), \
                patch.object(credential_proxy_client.sys, "stderr", stderr):
            credential_proxy_client._merge_context_into_kubeconfig_file(
                path or self.kubeconfig, self.TARGET_CTX, self.PROXY_URL, self.CA_FILE, self.TOKEN_FILE
            )
        return stderr.getvalue()

    def test_a_caller_that_does_not_own_the_kubeconfig_makes_no_lock(self):
        before = self.kubeconfig.read_bytes()
        self.assertEqual("", self.merge(as_uid=os.geteuid() + 1), "refused, which is no failure to report")
        self.assertEqual([self.kubeconfig.name], sorted(p.name for p in self.root.iterdir()))
        self.assertEqual(before, self.kubeconfig.read_bytes())

    def test_the_owners_merge_after_a_run_by_another_caller_registers_and_records(self):
        self.merge(as_uid=os.geteuid() + 1)
        self.assertEqual("", self.merge())
        self.assertIn(f"{self.PROXY_URL}/clusters/{self.TARGET_CTX}", self.kubeconfig.read_text(encoding="utf-8"))
        self.assertEqual(os.geteuid(), self.lock.stat().st_uid)
        self.assertEqual([self.TARGET_CTX], [line.split(" ", 1)[0] for line in self.record.read_text(encoding="utf-8").splitlines()])

    def test_a_kubeconfig_that_is_not_a_regular_file_gets_no_lock(self):
        cases = {"missing": self.root / "missing" / "config", "a folder": self.root / "folder" / "config"}
        cases["missing"].parent.mkdir()
        cases["a folder"].mkdir(parents=True)
        link = self.root / "linked" / "config"
        link.parent.mkdir()
        link.symlink_to(self.kubeconfig)
        cases["a symlink"] = link
        before = self.kubeconfig.read_bytes()
        for label, path in cases.items():
            with self.subTest(label):
                self.assertEqual("", self.merge(path=path))
                self.assertEqual([], [p.name for p in path.parent.iterdir() if p.name != path.name])
        self.assertEqual(before, self.kubeconfig.read_bytes())

    def test_an_owner_who_cannot_open_the_lock_is_told(self):
        """A folder under the lock's name: no caller can open that, root included."""
        self.lock.mkdir()
        before = self.kubeconfig.read_bytes()
        said = self.merge()
        self.assertEqual(1, len(said.splitlines()), said)
        self.assertTrue(said.startswith("credential proxy: "), said)
        for part in (str(self.lock), f"(owned by uid {os.geteuid()})", self.TARGET_CTX, str(self.kubeconfig)):
            with self.subTest(part):
                self.assertIn(part, said)
        self.assertEqual(before, self.kubeconfig.read_bytes(), "nothing is merged without the lock")

    @unittest.skipIf(os.geteuid() == 0, "root opens a file whatever its mode")
    def test_a_lock_the_owner_has_no_right_to_open_is_reported_too(self):
        """What a root run left before the owner check came first, as near as a test gets:
        a lock file the caller cannot open."""
        self.lock.touch(mode=0o000)
        self.assertIn(f"{self.lock} (owned by uid {os.geteuid()}): Permission denied", self.merge())

    @unittest.skipIf(os.geteuid() == 0, "root writes to a folder whatever its mode")
    def test_a_lock_that_cannot_be_made_names_no_owner(self):
        self.root.chmod(0o500)
        self.addCleanup(self.root.chmod, 0o700)
        self.assertIn(f"{self.lock}: Permission denied; context {self.TARGET_CTX} was not checked or registered", self.merge())


class KubeconfigScalarThatYamlCannotBuildTest(unittest.TestCase):
    """For a scalar that it cannot build, PyYAML raises a plain exception and not a
    `yaml.YAMLError`. The merge leaves such a kubeconfig as it is, as it leaves one with a syntax
    error, and does not end in a traceback."""

    PROXY_URL = "https://platform-agent-kube-proxy.kubeagents-system.svc.cluster.local:8443"
    CA_FILE = "/var/run/secrets/kubeagents/kube-proxy-ca/ca.crt"
    TOKEN_FILE = "/var/run/secrets/kubeagents/credential-proxy/token"
    HOST_CTX = "gke_acme-prod_us-central1_host-cluster"
    TARGET_CTX = "gke_acme-prod_us-central1_target-cluster"
    # The text, and the plain exception that PyYAML raises for it.
    SCALARS = (
        ("note: 2026-02-30", ValueError),
        ("note: !!int text", ValueError),
        ("note: !!bool text", KeyError),
        ("note: !!int", IndexError),
        ("note: !!timestamp text", AttributeError),
    )

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.kubeconfig = self.root / ".kubeconfig"
        self.good = credential_proxy_client.build_kube_proxy_kubeconfig(
            self.HOST_CTX, proxy_url=self.PROXY_URL, ca_file=self.CA_FILE, token_file=self.TOKEN_FILE
        )

    def merge(self):
        """One merge of TARGET_CTX; returns what it wrote to stderr."""
        stderr = io.StringIO()
        with patch.object(credential_proxy_client.sys, "stderr", stderr):
            credential_proxy_client._merge_context_into_kubeconfig_file(
                self.kubeconfig, self.TARGET_CTX, self.PROXY_URL, self.CA_FILE, self.TOKEN_FILE
            )
        return stderr.getvalue()

    def test_a_kubeconfig_with_such_a_scalar_stays_as_it_is(self):
        import yaml

        for line, raised in self.SCALARS:
            with self.subTest(line=line):
                text = f"{self.good.rstrip()}\n{line}\n"
                with self.assertRaises(raised) as caught:
                    yaml.safe_load(text)
                self.assertNotIsInstance(caught.exception, yaml.YAMLError)
                self.kubeconfig.write_text(text, encoding="utf-8")
                self.assertEqual("", self.merge())
                self.assertEqual(text, self.kubeconfig.read_text(encoding="utf-8"))

    def test_the_same_kubeconfig_without_the_scalar_gets_the_context(self):
        """The control: the merge of this fixture works, so the test above shows the catch."""
        self.kubeconfig.write_text(self.good, encoding="utf-8")
        self.assertEqual("", self.merge())
        self.assertIn(f"{self.PROXY_URL}/clusters/{self.TARGET_CTX}", self.kubeconfig.read_text(encoding="utf-8"))

    def test_an_error_of_the_loader_of_another_type_gets_out(self):
        """The catch has the types that PyYAML raises for a document, and no more: a
        programming fault is not a kubeconfig that the merge cannot read."""
        self.kubeconfig.write_text(self.good, encoding="utf-8")
        for fault in (TypeError("a fault of the loader"), RuntimeError("the parent type of RecursionError")):
            with self.subTest(fault=type(fault).__name__), patch("yaml.safe_load", side_effect=fault):
                with self.assertRaises(type(fault)) as caught:
                    self.merge()
                self.assertIs(fault, caught.exception)
        self.assertEqual(self.good, self.kubeconfig.read_text(encoding="utf-8"))


class DefaultKubeconfigFolderOwnerTest(unittest.TestCase):
    """A caller creates its default kubeconfig only in a folder that it owns. Root in the shell
    pod has the agent's shared file as its default: a file that root made there was one whose
    contexts the agent could never register, because only a kubeconfig's owner changes it."""

    PROXY_URL = "https://platform-agent-kube-proxy.kubeagents-system.svc.cluster.local:8443"
    CA_FILE = "/var/run/secrets/kubeagents/kube-proxy-ca/ca.crt"
    TOKEN_FILE = "/var/run/secrets/kubeagents/credential-proxy/token"
    HOST_CTX = "gke_acme-prod_us-central1_host-cluster"
    TARGET_CTX = "gke_acme-prod_us-central1_target-cluster"
    ENV = {
        "KUBE_PROXY_URL": PROXY_URL, "KUBE_PROXY_HOST_CONTEXT": HOST_CTX, "KUBE_PROXY_CA_FILE": CA_FILE,
        "CREDENTIAL_PROXY_TOKEN_FILE": TOKEN_FILE, "KUBECONFIG": "",
    }

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.folder = self.root / "opt" / "data"
        self.folder.mkdir(parents=True)
        self.kubeconfig = self.folder / ".kubeconfig"
        self.worker_home = self.root / "home" / "node"
        self.worker_kubeconfig = self.worker_home / ".kube" / "config"

    def caller(self, uid, worker_uid=-2):
        """`uid` as the caller, with the test's folders as the sandbox's. No caller is hermes,
        and none is a worker unless `worker_uid` says so."""
        stack = contextlib.ExitStack()
        stack.enter_context(patch.dict("os.environ", self.ENV, clear=False))
        stack.enter_context(patch.object(credential_proxy_client.os, "geteuid", return_value=uid))
        stack.enter_context(patch.object(credential_proxy_client, "SANDBOX_HERMES_UID", -1))
        stack.enter_context(patch.object(credential_proxy_client, "SANDBOX_WORKER_UID", worker_uid))
        stack.enter_context(patch.object(credential_proxy_client, "SANDBOX_WORKER_KUBECONFIG_PATH", self.worker_kubeconfig))
        stack.enter_context(patch.object(credential_proxy_client, "SANDBOX_SHARED_KUBECONFIG_PATH", self.kubeconfig))
        return stack

    def kubectl_with_a_context(self):
        """What the sandbox's kubectl wrapper runs for `kubectl --context <ctx>`."""
        credential_proxy_client.ensure_kube_proxy_context_for_argv(["kubectl", f"--context={self.TARGET_CTX}", "get", "pods"])

    def test_the_merge_creates_nothing_for_a_caller_that_does_not_own_the_folder(self):
        with self.caller(os.geteuid() + 1):
            credential_proxy_client._merge_context_into_kubeconfig_file(
                self.kubeconfig, self.TARGET_CTX, self.PROXY_URL, self.CA_FILE, self.TOKEN_FILE
            )
        self.assertEqual([], list(self.folder.iterdir()), "no kubeconfig, no lock, no record")

    def test_the_host_kubeconfig_is_not_made_for_a_caller_that_does_not_own_the_folder(self):
        with self.caller(os.geteuid() + 1):
            credential_proxy_client._ensure_host_kubeconfig_initialized(self.PROXY_URL, self.CA_FILE, self.TOKEN_FILE)
        self.assertEqual([], list(self.folder.iterdir()))

    @unittest.skipIf(os.geteuid() == 0, "root owns the test's folder")
    def test_root_creates_nothing_in_a_folder_that_another_uid_owns(self):
        with self.caller(0):
            self.kubectl_with_a_context()
        self.assertEqual([], list(self.folder.iterdir()))

    def test_after_a_kubectl_by_another_caller_the_owners_kubectl_creates_and_registers(self):
        with self.caller(os.geteuid() + 1):
            self.kubectl_with_a_context()
        self.assertEqual([], list(self.folder.iterdir()), "the other caller left nothing for the owner to trip on")
        with self.caller(os.geteuid()):
            self.kubectl_with_a_context()
        text = self.kubeconfig.read_text(encoding="utf-8")
        self.assertIn(f"current-context: {self.HOST_CTX}", text)
        self.assertIn(f"{self.PROXY_URL}/clusters/{self.TARGET_CTX}", text)

    @contextlib.contextmanager
    def a_worker_whose_home_another_uid_owns(self):
        """A worker's home can be an emptyDir with an fsGroup: root owns the mount point, and the
        worker makes `.kube` in it. The rule asks who owns the folder that holds the file, and
        not who owns the folder above it."""
        self.worker_home.mkdir(parents=True)

        def with_another_owner_of_the_home(real):
            def stand_in(path, *args, **kwargs):
                info = real(path, *args, **kwargs)
                if not isinstance(path, (str, os.PathLike)) or Path(path) != self.worker_home:
                    return info
                fields = list(info)
                fields[4] = info.st_uid + 1  # index 4 of a stat result is st_uid
                return os.stat_result(fields)
            return stand_in

        with self.caller(os.geteuid(), worker_uid=os.geteuid()), \
                patch.object(os, "stat", with_another_owner_of_the_home(os.stat)), \
                patch.object(os, "lstat", with_another_owner_of_the_home(os.lstat)):
            self.assertEqual(os.geteuid() + 1, self.worker_home.stat().st_uid, "the stand-in owner is in force")
            yield

    def test_a_worker_whose_home_another_uid_owns_still_gets_its_host_kubeconfig(self):
        with self.a_worker_whose_home_another_uid_owns():
            credential_proxy_client._ensure_host_kubeconfig_initialized(self.PROXY_URL, self.CA_FILE, self.TOKEN_FILE)
        self.assertIn(f"current-context: {self.HOST_CTX}", self.worker_kubeconfig.read_text(encoding="utf-8"))

    def test_the_merge_still_creates_the_kubeconfig_of_such_a_worker(self):
        with self.a_worker_whose_home_another_uid_owns():
            credential_proxy_client._merge_context_into_kubeconfig_file(
                self.worker_kubeconfig, self.TARGET_CTX, self.PROXY_URL, self.CA_FILE, self.TOKEN_FILE
            )
        self.assertIn(f"current-context: {self.TARGET_CTX}", self.worker_kubeconfig.read_text(encoding="utf-8"))


class TestSessionIdInTheExecBody(SubmittedPayloadTestCase):
    """The exec body carries the card or session id the shim runs under, so the
    broker can count the run's commands; absent when there is none."""

    ENV = {"KUBECONFIG": "", "HERMES_KANBAN_TASK": "", "HERMES_CRON_RUN": "", "HERMES_SESSION_ID": ""}

    def test_the_card_comes_first(self):
        payload = self.submit(
            ["gcloud", "projects", "list"],
            {
                **self.ENV, "HERMES_KANBAN_TASK": "t_f660e9c5", "HERMES_CRON_RUN": "job_7c1e2a_e6b9f0d1",
                "HERMES_SESSION_ID": "20260925_001944_b09c64",
            },
        )
        self.assertEqual("t_f660e9c5", payload["sessionId"])

    def test_the_scheduled_run_comes_next(self):
        # The ForceCommand in the shell sandbox derives this one from the run's
        # cwd (tests/test_sandbox_session_command.py); the shim sends it.
        payload = self.submit(
            ["gcloud", "projects", "list"],
            {**self.ENV, "HERMES_CRON_RUN": "job_7c1e2a_e6b9f0d1", "HERMES_SESSION_ID": "20260925_001944_b09c64"},
        )
        self.assertEqual("job_7c1e2a_e6b9f0d1", payload["sessionId"])

    def test_the_session_otherwise(self):
        payload = self.submit(["gcloud", "projects", "list"], {**self.ENV, "HERMES_SESSION_ID": "20260925_001944_b09c64"})
        self.assertEqual("20260925_001944_b09c64", payload["sessionId"])

    def test_absent_when_neither_is_set(self):
        payload = self.submit(["gcloud", "projects", "list"], self.ENV)
        self.assertNotIn("sessionId", payload)

    def test_a_value_outside_the_grammar_is_dropped_not_sent(self):
        payload = self.submit(["gcloud", "projects", "list"], {**self.ENV, "HERMES_SESSION_ID": "not a token"})
        self.assertNotIn("sessionId", payload)
        # A malformed card falls through to the session.
        payload = self.submit(
            ["gcloud", "projects", "list"],
            {**self.ENV, "HERMES_KANBAN_TASK": "not a token", "HERMES_SESSION_ID": "20260925_001944_b09c64"},
        )
        self.assertEqual("20260925_001944_b09c64", payload["sessionId"])


class TestSessionRefusalsReadAsAPolicyBlock(unittest.TestCase):
    """The broker's two per-session refusals print like a policy block and exit
    EXIT_SECURITY_POLICY_BLOCKED, so the runtime does not read them as a missing
    executable; the message is what tells the model to stop."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.token_path = self.tmp / "token"
        self.token_path.write_text("valid-token\n")

    def _refused_with(self, payload):
        body = json.dumps(payload).encode("utf-8")
        opened = []

        def fake_open(req, *args, **kwargs):
            opened.append(req)
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", http.client.HTTPMessage(), io.BytesIO(body))

        stderr = io.StringIO()
        environ = {
            "CREDENTIAL_PROXY_TOKEN_FILE": str(self.token_path),
            "KUBECONFIG": "",
            "HERMES_HOME": str(self.tmp),
            "HERMES_SESSION_ID": "robot-4726-a",
        }
        with patch.dict("os.environ", environ, clear=False), patch.object(credential_proxy_client, "open_broker_request", fake_open):
            with patch("sys.stderr", new=stderr):
                code = credential_proxy_client.execute("http://proxy", ["gcloud", "projects", "list"])
        return code, stderr.getvalue(), opened

    def test_the_loop_breaker(self):
        message = (
            "BROKER_LOOP_BREAKER: identical command failed or was blocked 5 consecutive times in this "
            "session; stop retrying this command and report the refusal/error."
        )
        code, err, opened = self._refused_with(
            {"status": "blocked", "code": "BROKER_LOOP_BREAKER", "rule": "session.loop-breaker", "message": message}
        )
        self.assertEqual(credential_proxy_client.EXIT_SECURITY_POLICY_BLOCKED, code)
        self.assertEqual(f"{message}\npolicy rule: session.loop-breaker\n", err)
        # Refused, not retried: one request was sent, and it carried the id.
        self.assertEqual(1, len(opened))
        self.assertEqual("robot-4726-a", json.loads(opened[0].data)["sessionId"])

    def test_the_ceiling(self):
        message = (
            "BROKER_SESSION_BUDGET_EXCEEDED: session exceeded 1500 tool invocations; "
            "summarize current findings and finish the turn."
        )
        code, err, opened = self._refused_with(
            {"status": "blocked", "code": "BROKER_SESSION_BUDGET_EXCEEDED", "rule": "session.tool-budget", "message": message}
        )
        self.assertEqual(77, code)
        self.assertEqual(f"{message}\npolicy rule: session.tool-budget\n", err)
        self.assertEqual(1, len(opened))

    def test_an_unknown_code_is_still_a_plain_error(self):
        code, err, _ = self._refused_with({"status": "blocked", "code": "SOMETHING_ELSE", "error": "no"})
        self.assertEqual(1, code)
        self.assertEqual("no\n", err)

    def test_a_code_that_is_not_a_string_is_a_plain_error_and_not_a_traceback(self):
        # Membership in the code set is asked only of a string: a JSON body
        # whose `code` is a list or an object (not hashable) is the far
        # side's to compose and reads as the plain error it is.
        for code_value in (["x"], {"k": "v"}, None, 7):
            with self.subTest(code=code_value):
                code, err, opened = self._refused_with({"status": "blocked", "code": code_value, "error": "no"})
                self.assertEqual(1, code)
                self.assertEqual("no\n", err)
                self.assertEqual(1, len(opened))


class GetCredentialsAnsweredInTheShimTest(unittest.TestCase):
    """With the kube-api proxy in use, a get-credentials that names its cluster
    in full is answered in the shim: one relay read checks the cluster exists
    and is running, and the kube-proxy kubeconfig is written as after a broker
    call (#5447). Every other case goes to the broker as before."""

    ENDPOINT = "http://agent-credential-proxy.kubeagents-system.svc.cluster.local:8765"
    BASE = ["gcloud", "container", "clusters", "get-credentials", "ka-a"]
    CONTEXT = "gke_acme-prod_us-central1-a_ka-a"
    FULL = ["--location=us-central1-a", "--project=acme-prod"]
    DEFAULT_KUBECONFIG = (
        "apiVersion: v1\nkind: Config\ncurrent-context: in-cluster\n"
        "clusters:\n- name: in-cluster\n  cluster:\n    server: https://kube-proxy.kubeagents-system.svc:8443/clusters/in-cluster\n"
        "contexts:\n- name: in-cluster\n  context:\n    cluster: in-cluster\n    user: kube-proxy-caller\n"
        "users:\n- name: kube-proxy-caller\n  user:\n    tokenFile: /token\n"
    )

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)
        token = self.directory / "token"
        token.write_text("caller-token", encoding="utf-8")
        self.env = {
            "KUBE_PROXY_URL": "https://kube-proxy.kubeagents-system.svc:8443",
            "KUBE_PROXY_CA_FILE": "/ca.crt",
            "CREDENTIAL_PROXY_TOKEN_FILE": str(token),
            credential_proxy_client.TASK_TOKEN_FILE_ENV: "",
            "KUBECONFIG": "",
        }
        self.default = self.directory / "default"
        self.default.write_text(self.DEFAULT_KUBECONFIG, encoding="utf-8")
        patcher = patch.object(credential_proxy_client, "_default_kubeconfig_candidates", return_value=[self.default])
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_shim(self, argv, status=200, body=None, raises=None, env=None):
        relay = Mock()
        if raises is not None:
            relay._get_once.side_effect = raises
        else:
            answer = {"name": "ka-a", "location": "us-central1-a", "status": "RUNNING"} if body is None else body
            read = Mock(side_effect=answer) if isinstance(answer, Exception) else Mock(return_value=answer)
            relay._get_once.return_value = Mock(status_code=status, json=read)
        broker = Mock(return_value=RecordingResponse(json.dumps({"exitCode": 0}).encode("utf-8")))
        stderr = io.StringIO()
        landed = Mock()
        with patch.dict("os.environ", {**self.env, **(env or {})}, clear=False), \
                patch.object(credential_proxy_client, "ApiSession", return_value=relay) as session, \
                patch.object(credential_proxy_client, "open_broker_request", broker), \
                patch.object(credential_proxy_client, "land_implicit_kubeconfig", landed), \
                patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=stderr):
            code = credential_proxy_client.execute(self.ENDPOINT, argv)
        return {"code": code, "relay": relay, "session": session, "broker": broker,
                "stderr": stderr.getvalue(), "landed": landed}

    def test_a_cluster_named_in_full_is_answered_without_the_broker(self):
        destination = self.directory / "out.yaml"
        sent = self.run_shim(self.BASE + ["--location", "us-central1-a", "--project", "acme-prod",
                                          f"--kubeconfig={destination}"])
        self.assertEqual(0, sent["code"])
        sent["broker"].assert_not_called()
        sent["relay"]._get_once.assert_called_once()
        self.assertEqual(
            "https://container.googleapis.com/v1/projects/acme-prod/locations/us-central1-a/clusters/ka-a",
            sent["relay"]._get_once.call_args.args[0],
        )
        self.assertEqual(
            "Fetching cluster endpoint and auth data.\nkubeconfig entry generated for ka-a.\n", sent["stderr"]
        )
        sent["landed"].assert_not_called()

    def test_the_check_is_one_attempt_at_executes_broker(self):
        # A named endpoint gives the session no fallback, and `_get_once` makes
        # one attempt: a draining or busy refusal is not retried here, and the
        # exec tier's fallback stays `execute`'s.
        sent = self.run_shim(self.BASE + self.FULL)
        sent["session"].assert_called_once_with(self.ENDPOINT)
        sent["relay"].get.assert_not_called()
        self.assertEqual(
            credential_proxy_client.GET_CREDENTIALS_CHECK_TIMEOUT_SECONDS,
            sent["relay"]._get_once.call_args.kwargs["timeout"],
        )
        # The header that lets the broker refuse an excluded cluster's read.
        self.assertEqual(
            {credential_proxy_client.GET_CREDENTIALS_CHECK_HEADER: "1"},
            sent["relay"]._get_once.call_args.kwargs["headers"],
        )

    def test_get_once_sends_the_extra_headers_beside_the_credential(self):
        http = Mock()
        http.get.return_value = Mock(status_code=200)
        with patch.dict("os.environ", self.env, clear=False):
            session = credential_proxy_client.ApiSession(self.ENDPOINT, http=http)
            session._get_once("https://container.googleapis.com/v1/projects/p/locations/l/clusters/c",
                              timeout=5, headers={"X-Extra": "1"})
        sent = http.get.call_args.kwargs["headers"]
        self.assertEqual("1", sent["X-Extra"])
        self.assertEqual("Bearer caller-token", sent["Authorization"])

    def test_an_excluded_cluster_refusal_goes_to_the_broker(self):
        # The broker refuses the checked read for a cluster the install
        # excludes; its get-credentials then refuses the cluster itself (#5305).
        refusal = {"status": "blocked", "code": "SECURITY_POLICY_BLOCKED", "rule": "scope.excluded-cluster"}
        sent = self.run_shim(self.BASE + self.FULL, status=403, body=refusal)
        sent["broker"].assert_called_once()
        self.assertNotIn("kubeconfig entry generated", sent["stderr"])

    def test_the_kubeconfig_is_the_one_a_broker_answer_is_rewritten_to(self):
        broker_shaped = (
            "apiVersion: v1\nkind: Config\n"
            f"current-context: {self.CONTEXT}\n"
            f"clusters:\n- name: {self.CONTEXT}\n  cluster:\n    server: https://203.0.113.10\n"
            f"contexts:\n- name: {self.CONTEXT}\n  context:\n    cluster: {self.CONTEXT}\n    user: {self.CONTEXT}\n"
            f"users:\n- name: {self.CONTEXT}\n  user:\n    exec:\n      command: gke-gcloud-auth-plugin\n"
        )
        destination = self.directory / "out.yaml"
        self.run_shim(self.BASE + self.FULL + ["--kubeconfig", str(destination)])
        with patch.dict("os.environ", self.env, clear=False):
            expected = credential_proxy_client.rewrite_kubeconfig_for_kube_proxy(broker_shaped)
        self.assertEqual(expected, destination.read_text(encoding="utf-8"))

    def test_the_context_is_merged_into_the_default_kubeconfig_keeping_its_current_context(self):
        self.run_shim(self.BASE + self.FULL + ["--kubeconfig", str(self.directory / "out.yaml")])
        merged = self.default.read_text(encoding="utf-8")
        self.assertIn(f"https://kube-proxy.kubeagents-system.svc:8443/clusters/{self.CONTEXT}", merged)
        self.assertEqual("in-cluster", credential_proxy_client.read_current_context(merged))

    def test_zone_and_location_for_the_same_cluster_write_the_same_context(self):
        contexts = []
        for flag in ("--zone", "--location", "-z", "--region"):
            destination = self.directory / f"{flag.strip('-')}.yaml"
            self.run_shim(self.BASE + [flag, "us-central1-a", "--project=acme-prod", "--kubeconfig", str(destination)])
            contexts.append(credential_proxy_client.read_current_context(destination.read_text(encoding="utf-8")))
        self.assertEqual({self.CONTEXT}, set(contexts))

    def test_the_bare_flags_and_a_release_track_are_answered_too(self):
        for argv in (
            self.BASE + self.FULL + ["--internal-ip", "--quiet"],
            self.BASE + self.FULL + ["--dns-endpoint", "-q"],
            ["gcloud", "beta", *self.BASE[1:], *self.FULL],
        ):
            with self.subTest(argv=argv):
                sent = self.run_shim(argv)
                self.assertEqual(0, sent["code"])
                sent["broker"].assert_not_called()

    def test_a_context_less_call_lands_like_a_broker_answer(self):
        sent = self.run_shim(self.BASE + self.FULL)
        self.assertEqual(0, sent["code"])
        sent["broker"].assert_not_called()
        sent["landed"].assert_called_once()
        landed = sent["landed"].call_args.args[0]
        self.assertEqual(self.CONTEXT, credential_proxy_client.read_current_context(landed))

    def test_a_kubeconfig_env_is_the_destination(self):
        destination = self.directory / "env.yaml"
        sent = self.run_shim(self.BASE + self.FULL, env={"KUBECONFIG": str(destination)})
        self.assertEqual(0, sent["code"])
        sent["landed"].assert_not_called()
        self.assertEqual(self.CONTEXT, credential_proxy_client.read_current_context(destination.read_text(encoding="utf-8")))

    def test_any_answer_but_a_running_cluster_goes_to_the_broker(self):
        # A 404 included: gcloud's own error names the cluster and, for a wrong
        # location, the right one.
        destination = self.directory / "out.yaml"
        argv = self.BASE + self.FULL + ["--kubeconfig", str(destination)]
        for name, kwargs in (
            ("not found", {"status": 404, "body": {"error": {"code": 404}}}),
            ("refused", {"status": 403}),
            ("busy or draining", {"status": 503, "body": {"code": "CREDENTIAL_PROXY_BUSY", "bound": "draining"}}),
            ("upstream error", {"status": 500}),
            ("provisioning", {"body": {"name": "ka-a", "status": "PROVISIONING"}}),
            ("no status", {"body": {"name": "ka-a"}}),
            ("not a mapping", {"body": ["ka-a"]}),
            ("not JSON", {"body": ValueError("no JSON")}),
            ("unreachable", {"raises": ConnectionError("no route")}),
            ("slow", {"raises": TimeoutError("read timed out")}),
        ):
            with self.subTest(name):
                sent = self.run_shim(argv, **kwargs)
                sent["broker"].assert_called_once()
                self.assertNotIn("kubeconfig entry generated", sent["stderr"])
                self.assertNotIn(self.CONTEXT, self.default.read_text(encoding="utf-8"))

    def test_the_broker_answers_what_the_shim_cannot_name_in_full(self):
        cases = {
            "no kube-api proxy": (self.BASE + self.FULL, {"KUBE_PROXY_URL": ""}),
            "no project": (self.BASE + ["--location=us-central1-a"], None),
            "no location": (self.BASE + ["--project=acme-prod"], None),
            "two locations": (self.BASE + ["--zone=us-central1-a", "--location=us-east1", "--project=acme-prod"], None),
            "the same location twice": (self.BASE + ["--zone=us-central1-a", "--location=us-central1-a", "--project=acme-prod"], None),
            "two projects": (self.BASE + self.FULL + ["--project=acme-prod"], None),
            "an unknown flag": (self.BASE + self.FULL + ["--format=json"], None),
            "a bare flag with a value": (self.BASE + self.FULL + ["--internal-ip=yes"], None),
            "a valued flag with no value": (self.BASE + ["--project=acme-prod", "--location"], None),
            "an end of flags": (self.BASE + self.FULL + ["--"], None),
            "two clusters": (self.BASE + ["ka-b", *self.FULL], None),
            "an upper-case cluster": (self.BASE[:-1] + ["KA-A", *self.FULL], None),
        }
        for name, (argv, env) in cases.items():
            with self.subTest(name):
                sent = self.run_shim(argv, env=env)
                sent["broker"].assert_called_once()
                sent["relay"]._get_once.assert_not_called()

    def test_a_profile_task_stays_with_the_broker(self):
        token = self.directory / "task-token"
        token.write_text("a.b.c", encoding="utf-8")
        sent = self.run_shim(self.BASE + self.FULL, env={credential_proxy_client.TASK_TOKEN_FILE_ENV: str(token)})
        sent["broker"].assert_called_once()
        sent["relay"]._get_once.assert_not_called()


class KubectlWriteAttemptRecordTest(unittest.TestCase):
    """A session pod's kubectl write attempt, recorded by the kubectl wrapper
    after a non-zero exit while kube-proxy is read-only (deploy/sandbox/
    session-kubectl.sh); the worker adapter stops the turn on it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.record = self.tmp / "write-refusals"
        self.record.write_bytes(b"")

    def run_record(self, argv, code, mode="read-only-dry-run", record=True, task="task-s1"):
        env = {credential_proxy_client.KUBE_PROXY_MODE_ENV: mode,
               credential_proxy_client.REFUSAL_FILE_ENV: str(self.record) if record else "",
               credential_proxy_client.REFUSAL_TASK_ENV: task}
        with patch.dict("os.environ", env, clear=False), patch("sys.stderr", new=io.StringIO()):
            credential_proxy_client.record_kubectl_write_attempt(list(argv), code)
        text = self.record.read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines()]

    def test_a_failed_write_under_a_read_only_proxy_appends_one_record(self):
        records = self.run_record(["kubectl", "scale", "deploy/x", "--replicas=3"], 1)
        self.assertEqual(1, len(records), records)
        self.assertEqual(
            {"write_refusal": True, "rule": "kube-proxy.write-attempt", "verb": "scale", "route": "kube-proxy", "task": "task-s1"},
            {k: v for k, v in records[0].items() if k != "time"},
        )

    def test_nothing_is_recorded_without_every_condition(self):
        write = ["kubectl", "delete", "pod", "p"]
        for name, kwargs in (
            ("exit 0", {"argv": write, "code": 0}),
            ("a read", {"argv": ["kubectl", "get", "pods"], "code": 1}),
            ("a local render", {"argv": ["kubectl", "apply", "-f", "x", "--dry-run=client"], "code": 1}),
            ("a server dry run the proxy allows", {"argv": ["kubectl", "apply", "-f", "x", "--dry-run=server"], "code": 1}),
            ("a writable proxy", {"argv": write, "code": 1, "mode": "read-write"}),
            ("no mode from the gateway", {"argv": write, "code": 1, "mode": ""}),
            ("no record file", {"argv": write, "code": 1, "record": False}),
        ):
            with self.subTest(name):
                self.assertEqual([], self.run_record(**kwargs))

    def test_the_command_line_entry_reads_the_code_then_kubectls_arguments(self):
        env = {credential_proxy_client.KUBE_PROXY_MODE_ENV: "read-only-dry-run",
               credential_proxy_client.REFUSAL_FILE_ENV: str(self.record),
               credential_proxy_client.REFUSAL_TASK_ENV: "task-s2"}
        argv = ["credential-proxy-exec", "--record-kubectl-write-attempt", "1", "rollout", "restart", "deploy/x"]
        with patch.dict("os.environ", env, clear=False), patch.object(sys, "argv", argv), self.assertRaises(SystemExit) as done:
            credential_proxy_client.main()
        self.assertEqual(0, done.exception.code)
        records = [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(["rollout restart"], [r["verb"] for r in records])
        bad = ["credential-proxy-exec", "--record-kubectl-write-attempt", "not-a-number", "delete", "pod", "p"]
        with patch.dict("os.environ", env, clear=False), patch.object(sys, "argv", bad), self.assertRaises(SystemExit) as done:
            credential_proxy_client.main()
        self.assertEqual(0, done.exception.code)
        self.assertEqual(1, len(self.record.read_text(encoding="utf-8").splitlines()))


class WriteRefusalRecordTest(unittest.TestCase):
    """The client's out-of-band record of a definitive write refusal, which a
    profile worker stops its task on (a2a/worker-adapter/refusal.go)."""

    endpoint = "http://proxy"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.token_path = self.tmp / "token"
        self.token_path.write_text("valid-token\n")
        self.record = self.tmp / "write-refusals"
        self.record.write_bytes(b"")

    def environ(self, record=None, task="task-1"):
        env = {
            "CREDENTIAL_PROXY_TOKEN_FILE": str(self.token_path),
            "KUBECONFIG": "",
            "HERMES_HOME": str(self.tmp),
            credential_proxy_client.REFUSAL_FILE_ENV: str(self.record if record is None else record),
        }
        if task:
            env[credential_proxy_client.REFUSAL_TASK_ENV] = task
        return patch.dict("os.environ", env, clear=False)

    def records(self, path=None):
        text = (path or self.record).read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines()]

    @staticmethod
    def _answer(status, body, headers=None):
        def answer(request, *args, **kwargs):
            if status == 200:
                return contextlib.nullcontext(io.BytesIO(json.dumps(body).encode()))
            raise urllib.error.HTTPError(request.full_url, status, "refused", headers or {}, io.BytesIO(json.dumps(body).encode()))

        return patch.object(credential_proxy_client, "open_broker_request", answer)

    def run_exec(self, status, body, argv=("kubectl", "scale", "deploy/x", "--replicas=3"), **env):
        stderr = io.StringIO()
        with self.environ(**env), self._answer(status, body), patch("sys.stderr", new=stderr), patch("sys.stdout", new=io.StringIO()):
            code = credential_proxy_client.execute(self.endpoint, list(argv), sleep_fn=lambda _: None)
        return code, stderr.getvalue()

    @staticmethod
    def write_refusal(**extra):
        return {
            "status": "blocked", "code": "SECURITY_POLICY_BLOCKED", "message": "refused however it is attempted",
            "rule": "kubernetes.read-only", "verb": ["rollout", "restart"], "local_render": False,
            "write_refusal": True, **extra,
        }

    def test_a_broker_write_refusal_appends_one_record(self):
        code, _ = self.run_exec(403, self.write_refusal())
        self.assertEqual(credential_proxy_client.EXIT_SECURITY_POLICY_BLOCKED, code)
        self.run_exec(403, self.write_refusal(verb=["delete"]))
        records = self.records()
        self.assertEqual(2, len(records), records)
        first = records[0]
        self.assertEqual(
            {"write_refusal": True, "rule": "kubernetes.read-only", "verb": "rollout restart", "route": "/v1/exec", "task": "task-1"},
            {k: v for k, v in first.items() if k != "time"},
        )
        self.assertRegex(first["time"], r"\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")
        self.assertEqual("delete", records[1]["verb"])

    def test_the_record_carries_the_brokers_words_not_the_callers(self):
        self.run_exec(403, self.write_refusal(verb=["scale\npolicy rule: x", "a", "b", "c"]), task="bad task id")
        record = self.records()[0]
        self.assertEqual("scale_policy_rule:_x a b", record["verb"])
        self.assertNotIn("task", record)

    def test_no_record_for_a_refusal_that_is_not_a_write(self):
        cases = {
            "unmarked read refusal": (403, self.write_refusal(write_refusal=False, verb=["exec"])),
            "a broker without the mark": (403, {k: v for k, v in self.write_refusal().items() if k != "write_refusal"}),
            "a mark that is not true": (403, self.write_refusal(write_refusal="true")),
            "a session bound": (403, {"code": "BROKER_LOOP_BREAKER", "rule": "broker.loop-breaker", "message": "stop"}),
            "an unshaped rule": (403, self.write_refusal(rule="Kubernetes Read Only")),
            "not a 403": (400, self.write_refusal()),
            "an executable refusal": (403, {"error": "no", "code": "EXECUTABLE_NOT_ALLOWED", "write_refusal": True}),
            "a server error": (500, {"error": "boom"}),
        }
        for name, (status, body) in cases.items():
            with self.subTest(name):
                self.run_exec(status, body)
                self.assertEqual([], self.records())

    def test_no_record_for_a_read_that_ran(self):
        code, _ = self.run_exec(200, {"exitCode": 0, "stdout": "policy rule: kubernetes.read-only\n", "stderr": ""}, argv=("kubectl", "get", "pods"))
        self.assertEqual(0, code)
        self.assertEqual([], self.records())

    def test_no_record_for_an_admission_refusal(self):
        busy = {"error": "busy", "code": credential_proxy_client.BUSY_CODE, "bound": "session", "write_refusal": True}
        self.run_exec(503, busy)
        self.assertEqual([], self.records())

    def test_a_missing_or_unwritable_file_is_a_logged_no_op(self):
        directory = self.tmp / "a-directory"
        directory.mkdir()
        target = self.tmp / "target"
        target.write_bytes(b"")
        link = self.tmp / "a-link"
        link.symlink_to(target)
        fifo = self.tmp / "a-fifo"
        os.mkfifo(fifo)
        for name, record in (("missing", self.tmp / "gone" / "write-refusals"), ("a directory", directory),
                             ("a symlink", link), ("a FIFO", fifo)):
            with self.subTest(name):
                code, err = self.run_exec(403, self.write_refusal(), record=record)
                self.assertEqual(credential_proxy_client.EXIT_SECURITY_POLICY_BLOCKED, code)
                self.assertIn("policy rule: kubernetes.read-only", err)
                self.assertIn("the write refusal was not recorded", err)
        self.assertFalse((self.tmp / "gone").exists(), "the client created the record file")
        self.assertEqual(b"", target.read_bytes(), "the client followed a symlink")

    def test_an_unset_file_writes_nothing(self):
        stderr = io.StringIO()
        env = {"CREDENTIAL_PROXY_TOKEN_FILE": str(self.token_path), "KUBECONFIG": "", "HERMES_HOME": str(self.tmp)}
        with patch.dict("os.environ", env, clear=False):
            os.environ.pop(credential_proxy_client.REFUSAL_FILE_ENV, None)
            with self._answer(403, self.write_refusal()), patch("sys.stderr", new=stderr):
                code = credential_proxy_client.execute(self.endpoint, ["kubectl", "scale", "deploy/x"])
        self.assertEqual(credential_proxy_client.EXIT_SECURITY_POLICY_BLOCKED, code)
        self.assertEqual([], self.records())
        self.assertNotIn("not recorded", stderr.getvalue())

    def test_a_version_control_refusal_is_never_recorded(self):
        # Even one carrying the mark: the permit refusal's answer is the patch
        # the version-control skill gives, so it must not stop the task.
        cases = (
            (403, {"error": "no permit", "code": "CALLER_PERMIT_REQUIRED", "rule": "caller.vcs-permit", "write_refusal": True}),
            (403, {"error": "no credential", "code": "CALLER_PERMIT_REQUIRED", "rule": "caller.vcs-permit", "write_refusal": False}),
            (403, {"error": "explain-only", "code": "WRITE_MODE_NONE", "rule": "vcs.write-mode"}),
            (409, {"error": "the base branch moved", "code": "BASE_MOVED", "write_refusal": True}),
        )
        for status, refusal in cases:
            with self.subTest(refusal["code"]), self.environ(), self._answer(status, refusal):
                with self.assertRaises(credential_proxy_client.WorkspaceRequestError):
                    credential_proxy_client.vcs_call(self.endpoint, "publish", {})
                self.assertEqual([], self.records())
        with self.environ(), self._answer(200, {"ok": True}):
            credential_proxy_client.vcs_call(self.endpoint, "proposal-view", {})
        self.assertEqual([], self.records())


class TestKubeconfigDirOverride(unittest.TestCase):
    """`kubeconfig_dir`: $KUBE_AGENTS_KUBECONFIG_DIR is the directory itself when set and not empty
    (a profile worker's scratch mount, #7462); else `$HERMES_HOME/.kubeconfigs`, home /opt/data."""

    CASES = (
        ("unset", {}, Path("/opt/data/.kubeconfigs")),
        ("empty", {"KUBE_AGENTS_KUBECONFIG_DIR": ""}, Path("/opt/data/.kubeconfigs")),
        ("override", {"KUBE_AGENTS_KUBECONFIG_DIR": "/scratch/.kubeconfigs"}, Path("/scratch/.kubeconfigs")),
        ("home only", {"HERMES_HOME": "/home/h"}, Path("/home/h/.kubeconfigs")),
        ("both", {"HERMES_HOME": "/home/h", "KUBE_AGENTS_KUBECONFIG_DIR": "/scratch/k"}, Path("/scratch/k")),
    )

    def test_the_override_is_the_directory_and_unset_or_empty_is_hermes_home(self):
        for name, env, want in self.CASES:
            with self.subTest(name), patch.dict(os.environ, env, clear=True):
                self.assertEqual(credential_proxy_client.kubeconfig_dir(), want)
                self.assertEqual(
                    credential_proxy_client.kubeconfig_dir_override(),
                    want if env.get(credential_proxy_client.KUBECONFIG_DIR_ENV) else None,
                )

    def test_the_per_target_file_lands_in_the_override(self):
        target = credential_proxy_client.parse_gke_context(GKE_CONTEXT)
        with patch.dict(os.environ, {"KUBE_AGENTS_KUBECONFIG_DIR": "/scratch/.kubeconfigs"}, clear=True):
            self.assertEqual(credential_proxy_client.per_target_kubeconfig_path(target).parent, Path("/scratch/.kubeconfigs"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
