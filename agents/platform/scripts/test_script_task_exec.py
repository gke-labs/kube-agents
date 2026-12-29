"""script_task_exec: a script task's command gets the worker's hand-off variables and nothing else."""

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import script_task_exec


class CommandEnvTest(unittest.TestCase):
    def test_only_the_handoff_variables_cross(self):
        env = {name: f"v-{name}" for name in script_task_exec.HANDOFF_ENV}
        env.update({"GOOGLE_APPLICATION_CREDENTIALS": "/leak", "KUBECONFIG": "/kc", "KA_PARAM_PROJECT": "p"})
        with patch.dict(os.environ, env, clear=True):
            got = script_task_exec.command_env()
        self.assertEqual(got, {name: f"v-{name}" for name in script_task_exec.HANDOFF_ENV})

    def test_extra_env_is_added_but_never_kubeconfig(self):
        with patch.dict(os.environ, {"PATH": "/opt/credential-proxy/bin:/usr/bin"}, clear=True):
            got = script_task_exec.command_env({"CREDENTIAL_PROXY_RETRY_DEADLINE": "30", "KUBECONFIG": "/kc"})
        self.assertEqual(got, {"PATH": "/opt/credential-proxy/bin:/usr/bin", "CREDENTIAL_PROXY_RETRY_DEADLINE": "30"})

    def test_run_passes_stdin_and_the_filtered_env(self):
        with patch.dict(os.environ, {"PATH": os.environ.get("PATH", ""), "SECRET_THING": "x"}, clear=True):
            done = script_task_exec.run([sys.executable, "-c", "import os,sys; print(sys.stdin.read(), 'SECRET_THING' in os.environ)"],
                                        timeout=30, stdin="hello")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(done.stdout.split(), ["hello", "False"])


    def test_extra_env_reaches_a_grandchild(self):
        # A tool that shells out to kubectl itself (leeway) passes the env on:
        # it is the command's process environment, not an argument.
        grandchild = "import os; print(os.environ.get('LEEWAY_CREDENTIAL_PROXY_MODE'), 'SECRET_THING' in os.environ)"
        child = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {grandchild!r}])"
        with patch.dict(os.environ, {"PATH": os.environ.get("PATH", ""), "SECRET_THING": "x"}, clear=True):
            done = script_task_exec.run([sys.executable, "-c", child], timeout=30, extra_env={"LEEWAY_CREDENTIAL_PROXY_MODE": "kubectl"})
        self.assertEqual(done.stdout.split(), ["kubectl", "False"])


if __name__ == "__main__":
    unittest.main()
