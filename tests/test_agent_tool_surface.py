"""hack/agent_tool_surface.py and ci-deploy.sh's step 7e: the platform agent's tool list, by name only (#9065).

The script runs inside the platform-agent container against the image's Hermes.
Here Hermes is stubbed, so the tests check what the report carries (names, set or
unset, a backend type from a fixed set) and what it must never carry (a value, a
schema, an exception's text), and that the deploy step is advisory.
"""

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "hack" / "agent_tool_surface.py"
CI_DEPLOY = ROOT / "hack" / "ci-deploy.sh"
_spec = importlib.util.spec_from_file_location("agent_tool_surface", SCRIPT)
surface = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(surface)

# Synthetic values only; none may appear in the report.
SENTINEL = "sentinel-terminal-value-0001"


def _fn(name):
    return {"type": "function", "function": {"name": name, "description": "d", "parameters": {"x": SENTINEL}}}


def _stub_hermes(route_tools, env_config, requirements=True, raise_in=None, config=None):
    """sys.modules entries standing in for the four Hermes modules the script imports."""
    mods = {}
    config = {"setting": SENTINEL} if config is None else config
    run = types.ModuleType("gateway.run")
    run._load_gateway_config = lambda: config
    tools_config = types.ModuleType("hermes_cli.tools_config")
    tools_config._get_platform_tools = lambda cfg, route: {f"set-{route}"}
    model_tools = types.ModuleType("model_tools")

    def get_tool_definitions(enabled_toolsets=None, quiet_mode=False):
        print("noise from hermes startup " + SENTINEL)  # must be kept off stdout
        if raise_in == "definitions":
            raise RuntimeError("boom " + SENTINEL)
        route = enabled_toolsets[0].split("-", 1)[1]
        return [_fn(n) for n in route_tools[route]]

    model_tools.get_tool_definitions = get_tool_definitions
    terminal = types.ModuleType("tools.terminal_tool")
    terminal._get_env_config = lambda: env_config
    terminal.check_terminal_requirements = lambda: requirements
    for name, mod in (("gateway", types.ModuleType("gateway")), ("gateway.run", run),
                      ("hermes_cli", types.ModuleType("hermes_cli")), ("hermes_cli.tools_config", tools_config),
                      ("model_tools", model_tools), ("tools", types.ModuleType("tools")),
                      ("tools.terminal_tool", terminal)):
        mods[name] = mod
    return mods


def _run(mods, env, home_env_text=None):
    with tempfile.TemporaryDirectory() as home:
        if home_env_text is not None:
            pathlib.Path(home, ".env").write_text(home_env_text)
        out = io.StringIO()
        exits = []
        with mock.patch.dict(sys.modules, mods), mock.patch.dict(os.environ, {**env, "HERMES_HOME": home}, clear=True), \
                mock.patch.object(surface.os, "_exit", side_effect=exits.append), contextlib.redirect_stdout(out):
            surface.main()
        rc = exits[0] if exits else None
    lines = out.getvalue().strip().splitlines()
    return rc, lines


def _report(line):
    """The JSON object of a report line, which must carry the marker."""
    assert line.startswith(surface.REPORT_MARKER), line
    return json.loads(line[len(surface.REPORT_MARKER):])


class ToolNamesTest(unittest.TestCase):
    def test_names_come_from_function_entries_and_bare_entries(self):
        defs = [_fn("terminal"), {"name": "read_file"}, {"function": {"name": ""}}, "x", {"function": "y"}]
        self.assertEqual(["read_file", "terminal"], surface.tool_names(defs))

    def test_env_file_keys_carry_no_values(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d, ".env")
            p.write_text(f"# c\nTERMINAL_ENV=ssh\nexport TERMINAL_SSH_KEY={SENTINEL}\nnot a line\n\n")
            self.assertEqual(["TERMINAL_ENV", "TERMINAL_SSH_KEY"], surface.env_file_keys(str(p)))
        self.assertEqual([], surface.env_file_keys("/nonexistent/.env"))

    def test_an_env_file_with_bytes_that_are_not_utf8_still_gives_its_keys(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d, ".env")
            p.write_bytes(b"# caf\xe9\nTERMINAL_ENV=ssh\nTERMINAL_NOTE=\xff\xfe\n")
            self.assertEqual(["TERMINAL_ENV", "TERMINAL_NOTE"], surface.env_file_keys(str(p)))

    def test_a_backend_type_outside_the_known_set_is_other(self):
        self.assertEqual("ssh", surface.backend_type("ssh"))
        self.assertEqual("other", surface.backend_type(SENTINEL))
        self.assertEqual("other", surface.backend_type(None))


class ReportTest(unittest.TestCase):
    ENV = {"TERMINAL_CWD": "/opt/data", "OTHER": SENTINEL}
    HOME_ENV = f"TERMINAL_ENV=ssh\nTERMINAL_SSH_HOST=h\nTERMINAL_SSH_KEY={SENTINEL}\nAPI_KEY={SENTINEL}\n"

    def test_the_report_is_one_json_line_of_names(self):
        mods = _stub_hermes({"api_server": ["terminal", "read_file"], "cli": ["clarify", "terminal"]},
                            {"env_type": "ssh", "ssh_host": SENTINEL, "ssh_user": "agent"})
        rc, lines = _run(mods, self.ENV, self.HOME_ENV)
        self.assertEqual(0, rc)
        self.assertEqual(1, len(lines), lines)  # Hermes's own output is kept off stdout
        report = _report(lines[0])
        self.assertEqual({"toolsets": ["set-api_server"], "tools": ["read_file", "terminal"], "terminal": True},
                         report["routes"]["api_server"])
        self.assertTrue(report["routes"]["cli"]["terminal"])
        self.assertEqual("ssh", report["terminal_backend"])
        self.assertTrue(report["terminal_ssh_host_set"])
        self.assertTrue(report["terminal_ssh_user_set"])
        self.assertTrue(report["terminal_requirements"])
        self.assertTrue(report["config_loaded"])
        self.assertEqual(["TERMINAL_CWD"], report["terminal_keys"]["process"])
        self.assertEqual(["TERMINAL_ENV", "TERMINAL_SSH_HOST", "TERMINAL_SSH_KEY"], report["terminal_keys"]["home_env"])
        self.assertNotIn(SENTINEL, lines[0])
        self.assertNotIn("parameters", lines[0])

    def test_host_and_user_are_reported_apart(self):
        # The requirement check needs both; each flag reads its own key.
        for env_config, host, user in (({"env_type": "ssh", "ssh_host": "h"}, True, False),
                                       ({"env_type": "ssh", "ssh_user": "u"}, False, True)):
            with self.subTest(env_config=env_config):
                mods = _stub_hermes({"api_server": ["terminal"], "cli": ["terminal"]}, env_config, requirements=False)
                _, lines = _run(mods, self.ENV)
                report = _report(lines[-1])
                self.assertEqual(host, report["terminal_ssh_host_set"])
                self.assertEqual(user, report["terminal_ssh_user_set"])

    def test_the_report_names_the_home_it_read(self):
        mods = _stub_hermes({"api_server": [], "cli": []}, {})
        _, lines = _run(mods, self.ENV)
        self.assertTrue(_report(lines[-1])["home"])  # the temp home's own name, not empty

    def test_the_process_exits_right_after_the_report(self):
        mods = _stub_hermes({"api_server": [], "cli": []}, {})
        rc, _ = _run(mods, self.ENV)
        self.assertEqual(0, rc)

    def test_a_route_without_terminal_says_so(self):
        mods = _stub_hermes({"api_server": ["read_file"], "cli": ["terminal"]}, {"env_type": "ssh"}, requirements=False)
        _, lines = _run(mods, self.ENV)
        report = _report(lines[-1])
        self.assertFalse(report["routes"]["api_server"]["terminal"])
        self.assertFalse(report["terminal_requirements"])
        self.assertFalse(report["terminal_ssh_host_set"])

    def test_a_config_that_did_not_load_is_reported(self):
        # Hermes returns {} when its config fails to load; the routes are then its defaults.
        mods = _stub_hermes({"api_server": ["terminal"], "cli": ["terminal"]}, {"env_type": "ssh"}, config={})
        _, lines = _run(mods, self.ENV)
        self.assertFalse(_report(lines[-1])["config_loaded"])

    def test_a_managed_modal_backend_is_named(self):
        self.assertEqual("managed_modal", surface.backend_type("managed_modal"))

    def test_a_failure_reports_its_type_only(self):
        mods = _stub_hermes({"api_server": [], "cli": []}, {}, raise_in="definitions")
        rc, lines = _run(mods, self.ENV)
        self.assertEqual(0, rc)
        report = _report(lines[-1])
        self.assertEqual("RuntimeError", report["error"])
        self.assertNotIn(SENTINEL, lines[-1])
        self.assertNotIn("boom", lines[-1])


class DeployStepTest(unittest.TestCase):
    def setUp(self):
        text = CI_DEPLOY.read_text()
        start = text.index("# ─── 7e. The tools the gateway's Hermes profiles offer the model (advisory)")
        self.step = text[start : text.index("TOTAL_DURATION=$((SECONDS - START_TIME))", start)]

    def test_the_step_is_advisory(self):
        # Every command that can fail sits in an if, or ends in || echo, so the
        # step never stops the deploy under set -e.
        self.assertIn('timeout "${AGENT_TOOL_SURFACE_TIMEOUT_SECONDS}" kubectl exec -i -n "${NAMESPACE}" "deployment/${AGENT_DEPLOYMENT_NAME}"', self.step)
        self.assertIn('.json" || true\n', self.step)
        self.assertIn('|| echo "note: the tool reports could not be merged', self.step)
        self.assertNotIn("exit 1", self.step)

    def test_the_step_writes_its_report_to_the_artifacts(self):
        self.assertIn('"${DEPLOY_ARTIFACT_DIR}/platform-agent-tools.json"', self.step)
        self.assertIn('< "${SCRIPT_DIR}/agent_tool_surface.py"', self.step)

    def test_both_homes_are_read_and_success_is_judged_by_the_report(self):
        text = CI_DEPLOY.read_text()
        self.assertIn('readonly AGENT_TOOL_SURFACE_HOMES=("default=/opt/data" "platform=/opt/data/profiles/platform")', text)
        self.assertIn('for agent_tool_surface_entry in "${AGENT_TOOL_SURFACE_HOMES[@]}"; do', self.step)
        self.assertIn('if [ ! -s "${agent_tool_surface_dir}/${agent_tool_surface_label}.json" ]; then', self.step)

    def test_only_the_marked_report_line_is_kept_and_remote_stderr_is_dropped(self):
        # Hermes prints import errors, with their text, to stderr; anything else
        # on stdout (exit handlers, threads) must not become the artifact.
        self.assertIn('< "${SCRIPT_DIR}/agent_tool_surface.py" 2>/dev/null | sed -n "s/^${AGENT_TOOL_SURFACE_MARKER}//p" | tail -n 1 >', self.step)
        text = CI_DEPLOY.read_text()
        self.assertIn(f'readonly AGENT_TOOL_SURFACE_MARKER="{surface.REPORT_MARKER}"', text)

    def test_the_read_is_bounded(self):
        self.assertIn('  timeout "${AGENT_TOOL_SURFACE_TIMEOUT_SECONDS}" kubectl exec -i', self.step)


if __name__ == "__main__":
    unittest.main()
