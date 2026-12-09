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

"""kubectl's preferences file in the sandbox and session worker images (deploy/sandbox/kubectl-kuberc.yaml).

kubectl 1.36 prints no Events for a describe that matches more than one object unless
--show-events is on the command line. The images ship one preferences file whose only entry
defaults `describe` to --show-events=true, and both kubectl wrappers name it in KUBERC before
they run kubectl. A preferences file can default any flag (`as` included) and define aliases, so
these tests hold three things: what the file contains, that both images install it where the
wrappers point and where the session user can read but not write it, and that every path on
which a wrapper runs the image's kubectl carries the variable, whatever the caller exported.
deploy/sandbox/test_kubectl_admit.py holds the last hop (the admission hands its environment to
kubectl), and deploy/sandbox/smoke-test.sh runs the installed binary against the installed file.
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SANDBOX = ROOT / "deploy" / "sandbox"
SOURCE = SANDBOX / "kubectl-kuberc.yaml"
SOURCE_IN_CONTEXT = "deploy/sandbox/kubectl-kuberc.yaml"
SANDBOX_DOCKERFILE = SANDBOX / "Dockerfile"
WORKER_DOCKERFILE = ROOT / "a2a" / "Dockerfile.worker"
SESSION_WRAPPER = SANDBOX / "session-kubectl.sh"
SMOKE_TEST = SANDBOX / "smoke-test.sh"
SHARE_DIR = "/usr/local/share/kube-agents"
INSTALLED = f"{SHARE_DIR}/kubectl-kuberc.yaml"
# The whole file, as kubectl reads it. Anything else in it (another command, another option, an
# alias, another entry) is a change to what every kubectl call in both images does.
EXPECTED = {
    "apiVersion": "kubectl.config.k8s.io/v1beta1",
    "kind": "Preference",
    "defaults": [{"command": "describe", "options": [{"name": "show-events", "default": "true"}]}],
}
COPY_LINE = f"COPY --chmod=0644 {SOURCE_IN_CONTEXT} {INSTALLED}"
MKDIR_LINE = f"RUN mkdir -p {SHARE_DIR}"
# The user each image's sessions run as, and so the one the build-time check reads the file as.
IMAGE_USERS = {SANDBOX_DOCKERFILE: "agent", WORKER_DOCKERFILE: "node"}
SESSION_CONSTANT = f"readonly KUBERC_FILE={INSTALLED}"
SANDBOX_EXPORT = f"export KUBERC={INSTALLED}"
# kubectl reads no preferences when this is false, and looks at it before KUBERC.
GATE = "KUBECTL_KUBERC"
UNSET_GATE = f"unset {GATE}"
# The build's last word on the file: the installed kubectl, through the installed wrapper, as the
# session user. `describe --help` needs no server and applies the file's `describe` entry.
BUILD_RUNS_KUBECTL = "/usr/local/bin/kubectl describe --help >/dev/null"
# The line after which each image's wrapper exists.
WRAPPER_INSTALLED = {SANDBOX_DOCKERFILE: "      >/usr/local/bin/kubectl && \\",
                     WORKER_DOCKERFILE: "COPY --chmod=0755 deploy/sandbox/session-kubectl.sh /usr/local/bin/kubectl"}
# Either switches preferences off inside kubectl, and the file would then do nothing, silently.
# Setting the gate, to anything, is the finding; the wrappers' `unset` of it is not.
KUBERC_OFF_RE = re.compile(r"KUBECTL_KUBERC[=:]|KUBERC=(off|false)\b")
# The sandbox wrapper is written by a printf in the Dockerfile, one quoted line per script line.
SANDBOX_WRAPPER_RE = re.compile(r"printf '%s\\n' \\\n(?P<lines>(?: +'[^'\n]*' \\\n)+) +>/usr/local/bin/kubectl")
LIBEXEC = "/usr/local/libexec/"
BROKER_LIBEXEC = "/opt/credential-proxy/libexec/"
SANDBOX_CLIENT = "/opt/defaults/scripts/credential_proxy_client.py"
FASTPATH_FILE = "/usr/local/share/kube-agents/kubectl-session-fastpath"
OSRELEASE = "/proc/sys/kernel/osrelease"
MEMORY_MAX = "/sys/fs/cgroup/memory.max"
SESSION_RUN_DIR = "/tmp/kube-agents-session/"
LINUX = "6.1.0-28-cloud-amd64"
PROXY = "https://agent-kube-proxy.ns.svc.cluster.local:8443"
CALLERS_FILE = "/home/session/own-kuberc.yaml"
UNSET = "unset"
# A list the admission charges, one it never does, and the describes this file exists for.
CHARGED = ("describe", "pods", "-A")
UNCHARGED = ("describe", "pod", "x", "-n", "y")
# What each stub appends to the log: who ran, the KUBERC and the KUBECTL_KUBERC it saw, its arguments.
STUB = ('#!/bin/sh\nprintf "%s\\t%s\\t%s\\t%s\\n" {who} "${{KUBERC-' + UNSET + '}}" "${{KUBECTL_KUBERC-' + UNSET + '}}" "$*" '
        '>>"$CALL_LOG"\nexit "${{STUB_RC:-0}}"\n')


def sandbox_wrapper() -> str:
    match = SANDBOX_WRAPPER_RE.search(SANDBOX_DOCKERFILE.read_text(encoding="utf-8"))
    assert match, "deploy/sandbox/Dockerfile no longer writes /usr/local/bin/kubectl with a printf of quoted lines"
    return "".join(line.strip()[1:-3] + "\n" for line in match.group("lines").splitlines())


class PreferencesFileTest(unittest.TestCase):
    def test_it_holds_the_one_describe_default_and_nothing_else(self):
        self.assertEqual(yaml.safe_load(SOURCE.read_text(encoding="utf-8")), EXPECTED)

    def test_it_is_one_document(self):
        # kubectl takes the first entry it can read of several; a second document is a second file.
        self.assertEqual(len(list(yaml.safe_load_all(SOURCE.read_text(encoding="utf-8")))), 1)


class ImagesInstallItTest(unittest.TestCase):
    def test_both_images_install_it_where_the_wrappers_point(self):
        for dockerfile in IMAGE_USERS:
            with self.subTest(dockerfile=dockerfile.name):
                lines = dockerfile.read_text(encoding="utf-8").splitlines()
                self.assertEqual(lines.count(COPY_LINE), 1)
                # The directory first: a COPY --chmod makes a missing directory with the file's mode.
                self.assertIn(MKDIR_LINE, lines)
                self.assertLess(lines.index(MKDIR_LINE), lines.index(COPY_LINE))

    def test_each_build_reads_it_as_the_session_user_and_finds_it_not_writable(self):
        for dockerfile, user in IMAGE_USERS.items():
            with self.subTest(dockerfile=dockerfile.name):
                lines = dockerfile.read_text(encoding="utf-8").splitlines()
                checks = [line for line in lines[lines.index(COPY_LINE):] if line.startswith(f"RUN su {user} -s /bin/sh -c ")]
                self.assertTrue(checks, f"no check as {user} after the file is copied")
                for needed in (f"test -r {INSTALLED}", f"test ! -w {INSTALLED}", f"test ! -w {SHARE_DIR}"):
                    self.assertIn(needed, checks[0])

    def test_each_build_runs_kubectl_against_it_through_the_wrapper(self):
        # Readable is not accepted: kubectl exits 1 on every command for a file it cannot decode.
        for dockerfile, user in IMAGE_USERS.items():
            with self.subTest(dockerfile=dockerfile.name):
                lines = dockerfile.read_text(encoding="utf-8").splitlines()
                after = max(lines.index(COPY_LINE), lines.index(WRAPPER_INSTALLED[dockerfile]))
                runs = [line for line in lines[after:] if line.startswith(f"RUN su {user} -s /bin/sh -c ") and BUILD_RUNS_KUBECTL in line]
                self.assertEqual(len(runs), 1, "no kubectl run as the session user once the file and the wrapper are both installed")

    def test_the_wrappers_name_the_installed_path(self):
        session = SESSION_WRAPPER.read_text(encoding="utf-8")
        self.assertEqual(session.count(SESSION_CONSTANT), 1)
        self.assertIn(SANDBOX_EXPORT, sandbox_wrapper().splitlines())
        # Every export in the session wrapper has the gate unset on the next line.
        session_lines = [line.strip() for line in session.splitlines()]
        exports = [i for i, line in enumerate(session_lines) if line == 'export KUBERC="$KUBERC_FILE"']
        self.assertEqual(len(exports), 2)
        self.assertEqual([session_lines[i + 1] for i in exports], [UNSET_GATE, UNSET_GATE])

    def test_nothing_in_either_image_switches_preferences_off(self):
        # The smoke test exports the gate itself, to prove the wrapper unsets it; no image installs it.
        sources = [WORKER_DOCKERFILE, *(p for p in SANDBOX.iterdir()
                                        if p.is_file() and not p.name.startswith("test_") and p != SMOKE_TEST)]
        for path in sources:
            with self.subTest(file=path.name):
                text = path.read_text(encoding="utf-8", errors="replace")
                hits = [line for line in text.splitlines() if KUBERC_OFF_RE.search(line) and not line.lstrip().startswith("#")]
                self.assertEqual(hits, [])

    def test_the_smoke_test_runs_the_installed_binary_against_the_installed_file(self):
        smoke = SMOKE_TEST.read_text(encoding="utf-8")
        self.assertIn("kuberc view", smoke)
        self.assertIn("--show-events=true", smoke)
        self.assertIn(f"{GATE}=false", smoke)


class WrapperHarness(unittest.TestCase):
    """Stubs for everything a wrapper can start, each logging the KUBERC it was started with."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.libexec, self.broker, self.bin, self.home = (self.root / n for n in ("libexec", "broker", "bin", "home"))
        for directory in (self.libexec, self.broker, self.bin, self.home / ".kube"):
            directory.mkdir(parents=True)
        (self.home / ".kube" / "config").write_text("")  # registered: no context ensure in these runs
        self.log = self.root / "calls.log"
        for path, who in [(self.libexec / "kubectl", "kubectl"), (self.bin / "python3", "python3"),
                          (self.broker / "credential-proxy-exec", "client")]:
            path.write_text(STUB.format(who=who))
            path.chmod(0o755)
        registered = self.libexec / "kubectl-context-registered"
        registered.write_text("#!/bin/sh\nexit 0\n")
        registered.chmod(0o755)
        self.shells = [s for s in dict.fromkeys(["/bin/sh", shutil.which("dash")]) if s]
        self.env = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.home), "CALL_LOG": str(self.log)}

    def calls(self, shell: str, argv: tuple, rc: int = 0, **env) -> list[tuple[str, str, str, str]]:
        """(who, the KUBERC it saw, the KUBECTL_KUBERC it saw, its arguments) for each process the wrapper started."""
        self.log.write_text("")
        subprocess.run([shell, str(self.wrapper), *argv], env={**self.env, "STUB_RC": str(rc), **env},
                       capture_output=True, text=True, timeout=30, check=False)
        return [tuple(line.split("\t")) for line in self.log.read_text().splitlines()]

    def assert_every_kubectl_start_names_the_file(self, argv: tuple, expect_who: str, **env):
        for shell in self.shells:
            for caller in ({}, {"KUBERC": CALLERS_FILE}, {"KUBERC": "off"}, {"KUBERC": ""}, {GATE: "false"},
                           {GATE: "false", "KUBERC": CALLERS_FILE}):
                with self.subTest(shell=shell, argv=argv, caller=caller, **env):
                    calls = self.calls(shell, argv, **env, **caller)
                    starts = [c for c in calls if c[0] == expect_who and c[3].endswith(" ".join(argv))]
                    self.assertEqual(len(starts), 1, calls)
                    self.assertEqual(starts[0][1:3], (INSTALLED, UNSET))


class SessionWrapperTest(WrapperHarness):
    """deploy/sandbox/session-kubectl.sh: every path that runs the image's kubectl, and the one that doesn't."""

    def setUp(self):
        super().setUp()
        self.fastpath, self.osrelease, self.memory_max = (self.root / n for n in ("fastpath", "osrelease", "memory.max"))
        script = SESSION_WRAPPER.read_text(encoding="utf-8")
        for prod, test in [(FASTPATH_FILE, str(self.fastpath)), (OSRELEASE, str(self.osrelease)),
                           (MEMORY_MAX, str(self.memory_max)), (SESSION_RUN_DIR, f"{self.root}/run/"),
                           (LIBEXEC, f"{self.libexec}/"), (BROKER_LIBEXEC, f"{self.broker}/")]:
            self.assertIn(prod, script)
            script = script.replace(prod, test)
        self.assertIn(SESSION_CONSTANT, script)  # the stubs never open the file, so the image's path stays
        self.wrapper = self.root / "kubectl"
        self.wrapper.write_text(script)
        self.session = {"KUBE_PROXY_URL": PROXY}
        self.recording = {**self.session, "KUBE_PROXY_MODE": "read-only", "CREDENTIAL_PROXY_REFUSAL_FILE": str(self.root / "refusals")}

    def make_all_fast(self) -> dict:
        self.fastpath.write_text("default 1024\n")
        self.osrelease.write_text(LINUX + "\n")
        self.memory_max.write_text("2147483648\n")
        return {**self.session, "KUBEAGENTS_KUBECTL_COST_TIER": "default"}

    def test_an_uncharged_command_runs_kubectl_directly_with_it(self):
        self.assert_every_kubectl_start_names_the_file(UNCHARGED, "kubectl", **self.session)

    def test_a_charged_read_starts_the_admission_with_it(self):
        self.assert_every_kubectl_start_names_the_file(CHARGED, "python3", **self.session)

    def test_a_pod_where_every_command_runs_directly_carries_it(self):
        self.assert_every_kubectl_start_names_the_file(CHARGED, "kubectl", **self.make_all_fast())

    def test_the_write_attempt_record_children_carry_it(self):
        self.assert_every_kubectl_start_names_the_file(UNCHARGED, "kubectl", **self.recording)
        self.assert_every_kubectl_start_names_the_file(CHARGED, "python3", **self.recording)
        self.assert_every_kubectl_start_names_the_file(CHARGED, "kubectl", **{**self.make_all_fast(), **self.recording})

    def test_a_pod_with_no_proxy_and_no_broker_runs_kubectl_with_it(self):
        self.assert_every_kubectl_start_names_the_file(CHARGED, "kubectl")

    def test_an_explicit_show_events_takes_the_path_it_took_before(self):
        # The default lives in the file, never on the argv, so the wrapper classifies as before: a
        # caller's own --show-events=false is one more flag with a value.
        for argv, who in [((*UNCHARGED, "--show-events=false"), "kubectl"), ((*CHARGED, "--show-events=false"), "python3")]:
            self.assert_every_kubectl_start_names_the_file(argv, who, **self.session)

    def test_the_brokers_path_is_left_as_the_caller_made_it(self):
        # The credential proxy runs its own kubectl with preferences off; this wrapper adds nothing there.
        for caller, seen in [({}, (UNSET, UNSET)), ({"KUBERC": CALLERS_FILE, GATE: "false"}, (CALLERS_FILE, "false"))]:
            with self.subTest(caller=caller):
                calls = self.calls("/bin/sh", CHARGED, CREDENTIAL_PROXY_URL="http://broker", **caller)
                self.assertEqual(calls, [("client", *seen, "kubectl " + " ".join(CHARGED))])


class SandboxWrapperTest(WrapperHarness):
    """The /usr/local/bin/kubectl the sandbox image's Dockerfile writes: it always starts the admission."""

    def setUp(self):
        super().setUp()
        script = sandbox_wrapper()
        self.assertTrue(script.startswith("#!/bin/sh\n"))
        self.assertIn(SANDBOX_CLIENT, script)
        self.wrapper = self.root / "kubectl"
        self.wrapper.write_text(script.replace(LIBEXEC, f"{self.libexec}/").replace(SANDBOX_CLIENT, str(self.root / "client.py")))

    def test_the_admission_starts_with_it_whatever_the_session_exported(self):
        for argv in (CHARGED, UNCHARGED, ("get", "pods"), ("version", "--client")):
            self.assert_every_kubectl_start_names_the_file(argv, "python3")
            self.assert_every_kubectl_start_names_the_file(argv, "python3", KUBE_PROXY_URL=PROXY)

    def test_it_is_the_last_thing_before_the_exec(self):
        lines = sandbox_wrapper().splitlines()
        self.assertEqual(lines[-3:], [SANDBOX_EXPORT, UNSET_GATE, 'exec python3 -I /usr/local/libexec/kubectl-admit "$@"'])


if __name__ == "__main__":
    unittest.main()
