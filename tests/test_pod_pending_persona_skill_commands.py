"""Checks every fenced and inline command in the cluster persona's
pod-pending-scheduling skill against the credential broker's real evaluators.

    python3 -m unittest tests/test_pod_pending_persona_skill_commands.py

Reuses the Markdown extractor and pipe/flag helpers from
tests/test_stockout_persona_skill_commands.py and evaluates every parsed argv
against:
- credential_proxy.session_kubectl_flag_refusal (profile role)
- command_policy.evaluate
- task_confinement.confine (regional and zonal ClusterTarget)
"""

from __future__ import annotations

import pathlib
import re
import shlex
import sys
import unittest

_TESTS_DIR = pathlib.Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
_SCRIPTS_DIR = _REPO_ROOT / "agents" / "platform" / "scripts"
for _p in (str(_TESTS_DIR), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import command_policy  # noqa: E402
import credential_proxy  # noqa: E402
import task_confinement  # noqa: E402
import test_stockout_persona_skill_commands as _stockout  # noqa: E402

_SKILL_PATH = (
    _REPO_ROOT / "agents" / "cluster" / "persona" / "skills" / "pod-pending-scheduling" / "SKILL.md"
)
_ALLOWED_GCLOUD_PATHS = frozenset({
    ("container", "clusters", "describe"),
})
_SAMPLE_PROJECT = "demo-proj"
_SAMPLE_CLUSTER = "demo-cluster"
_SAMPLE_REGION = "europe-west4"
_SAMPLE_ZONE = "europe-west4-a"
_PLACEHOLDER_RE = re.compile(r"<[A-Za-z][A-Za-z0-9_-]*>")
_ALLOWED_PROJECT_VALUES = frozenset({"<project_id>", "$PROFILE_TASK_PROJECT"})


def _has_project_flag(raw_tokens: list[str]) -> bool:
    vals = _stockout._flag_values(raw_tokens, "--project")
    return len(vals) == 1 and vals[0] in _ALLOWED_PROJECT_VALUES


def _substitute(stage: str, location: str) -> tuple[str, str | None]:
    # Preserve double-quote parity when substituting `"$PROFILE_TASK_*"` so an
    # escaped quote (`\"`) cannot flip quote state before checking variables.
    replacements = {
        "<pod>": "demo-pod",
        "<namespace>": "demo-ns",
        "<cluster_name>": _SAMPLE_CLUSTER,
        "<cluster_location>": location,
        "<project_id>": _SAMPLE_PROJECT,
        '"$PROFILE_TASK_PROJECT"': f'"{_SAMPLE_PROJECT}"',
        '"$PROFILE_TASK_LOCATION"': f'"{location}"',
        '"$PROFILE_TASK_CLUSTER"': f'"{_SAMPLE_CLUSTER}"',
    }
    out = stage
    for placeholder, value in replacements.items():
        out = out.replace(placeholder, value)
    leftover = _PLACEHOLDER_RE.search(out)
    if leftover:
        return "", f"unknown placeholder {leftover.group(0)}"
    unquoted = _stockout._strip_single_quoted_outside_double(out)
    var = _stockout._UNEXPANDED_VAR_RE.search(unquoted)
    if var:
        return "", f"unexpanded variable near {var.group(0)!r}"
    return out, None


def validate_markdown(markdown_text: str) -> list[str]:
    """Validate every fenced and inline command in markdown_text."""
    commands, errors = _stockout._extract_shell_lines(markdown_text)
    t_reg = task_confinement.ClusterTarget(
        project=_SAMPLE_PROJECT, location=_SAMPLE_REGION, cluster=_SAMPLE_CLUSTER
    )
    t_zon = task_confinement.ClusterTarget(
        project=_SAMPLE_PROJECT, location=_SAMPLE_ZONE, cluster=_SAMPLE_CLUSTER
    )
    kubectl_count = 0
    gcloud_count = 0

    for origin, line in commands:
        stages, split_err = _stockout._split_top_level_pipes(line)
        if split_err:
            errors.append(f"{origin}: {split_err}: {line!r}")
            continue
        if len(stages) > 1:
            for tail in stages[1:]:
                try:
                    tail_tokens = shlex.split(tail, posix=True)
                except ValueError as exc:
                    errors.append(f"{origin}: unparseable pipe stage ({exc}): {line!r}")
                    continue
                if not tail_tokens:
                    continue
                if tail_tokens[0] not in _stockout._ALLOWED_PIPE_TAILS:
                    errors.append(f"{origin}: pipe stage {tail_tokens[0]!r} is forbidden: {line!r}")
                    continue
                for flag in tail_tokens[1:]:
                    if flag.startswith("-") and flag not in _stockout._ALLOWED_JQ_FLAGS:
                        errors.append(f"{origin}: jq flag {flag!r} is forbidden: {line!r}")
        head = stages[0]
        try:
            raw_tokens = shlex.split(head, posix=True)
        except ValueError as exc:
            errors.append(f"{origin}: unparseable shell line ({exc}): {line!r}")
            continue
        if not raw_tokens:
            continue
        binary = raw_tokens[0]
        if binary not in ("kubectl", "gcloud"):
            errors.append(f"{origin}: binary {binary!r} is forbidden (only kubectl/gcloud): {line!r}")
            continue

        sub_reg, sub_err = _substitute(head, _SAMPLE_REGION)
        if sub_err:
            errors.append(f"{origin}: {sub_err}: {line!r}")
            continue
        sub_zon, _ = _substitute(head, _SAMPLE_ZONE)
        argv_reg = shlex.split(sub_reg, posix=True)
        argv_zon = shlex.split(sub_zon, posix=True)

        pol_failed = False
        for label, argv in (("regional", argv_reg), ("zonal", argv_zon)):
            pol = command_policy.evaluate(argv)
            if not pol.allowed:
                errors.append(f"{origin}: command_policy ({label}) refused ({pol!r}): {line!r}")
                pol_failed = True
        if pol_failed:
            continue

        if binary == "kubectl":
            kubectl_count += 1
            if len(argv_reg) < 2 or argv_reg[1] not in _stockout._ALLOWED_KUBECTL_VERBS:
                errors.append(f"{origin}: kubectl verb not allowed: {line!r}")
            for label, argv in (("regional", argv_reg), ("zonal", argv_zon)):
                flag_refusal = credential_proxy.session_kubectl_flag_refusal(
                    credential_proxy.CALLER_ROLE_PROFILE, argv
                )
                if flag_refusal is not None:
                    errors.append(
                        f"{origin}: session_kubectl_flag_refusal ({label}) rejected {flag_refusal!r}: {line!r}"
                    )
            if _stockout._is_kubectl_configmap_list(argv_reg):
                errors.append(f"{origin}: unscoped ConfigMap list is forbidden: {line!r}")
        else:
            gcloud_count += 1
            if not _has_project_flag(raw_tokens):
                errors.append(
                    f"{origin}: gcloud command must pass --project <project_id> or "
                    f'--project "$PROFILE_TASK_PROJECT": {line!r}'
                )
            path = _stockout._gcloud_path(argv_reg)
            if path not in _ALLOWED_GCLOUD_PATHS:
                errors.append(f"{origin}: gcloud path {path!r} is not in allowed reads: {line!r}")

        for label, argv, target in (("regional", argv_reg, t_reg), ("zonal", argv_zon, t_zon)):
            try:
                task_confinement.confine(argv, None, target)
            except task_confinement.ConfinementRefusal as exc:
                errors.append(f"{origin}: task_confinement ({label}) refused ({exc}): {line!r}")

    if kubectl_count == 0 or gcloud_count == 0:
        errors.append(f"expected both kubectl and gcloud commands, saw kubectl={kubectl_count} gcloud={gcloud_count}")
    return errors


class PodPendingPersonaSkillCommandsTest(unittest.TestCase):
    """Pins that every command in pod-pending-scheduling/SKILL.md passes broker checks."""

    def test_shipped_skill_commands_pass_broker_evaluators(self):
        text = _SKILL_PATH.read_text(encoding="utf-8")
        errors = validate_markdown(text)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_guard_rejects_disallowed_forms(self):
        base = (
            "```bash\n"
            "kubectl get events -n <namespace> --field-selector involvedObject.name=<pod>\n"
            "gcloud container clusters describe <cluster_name> --location <cluster_location> --project <project_id>\n"
            "```\n"
        )
        self.assertEqual(validate_markdown(base), [])

        bad_snippets = {
            "kubectl_secrets": "```bash\nkubectl get secrets -A -o yaml\n```",
            "gcloud_projects_list": "```bash\ngcloud projects list\n```",
            "gcloud_get_credentials": "```bash\ngcloud container clusters get-credentials <cluster_name> --location <cluster_location> --project <project_id>\n```",
            "gcloud_missing_project": "```bash\ngcloud container clusters describe <cluster_name> --location <cluster_location>\n```",
            "gcloud_hardcoded_project": "```bash\ngcloud container clusters describe <cluster_name> --location <cluster_location> --project demo-proj\n```",
            "gcloud_hardcoded_region": "```bash\ngcloud container clusters describe <cluster_name> --location us-central1 --project <project_id>\n```",
            "kubectl_watch": "```bash\nkubectl get pods -n <namespace> --watch\n```",
            "kubectl_delete_chain": "```bash\nkubectl get pods -n <namespace> && kubectl delete pod <pod>\n```",
            "sh_fence": "```sh\nkubectl get pods -n <namespace>\n```",
            "indented_code_block": "    kubectl delete pod foo -n prod",
            "inline_delete": "Run `kubectl delete pod foo -n default`.",
            "escaped_single_quote_chain": "```bash\nkubectl get pods -n <namespace> \\' ; kubectl delete pod foo \\'\n```",
            "ansi_c_quote_chain": "```bash\nkubectl get pods -n <namespace> $'\\'' ; kubectl delete pod foo \\'\n```",
            "double_quoted_single_var": "```bash\nkubectl get pods -n \"'$EVIL_NS'\"\n```",
            "double_quoted_escaped_single_var": '```bash\nkubectl get pods -n "\\"\'$EVIL_NS\'\\""\n```',
            "escaped_quote_parity_flip": '```bash\nkubectl get pods -n "\\"$PROFILE_TASK_PROJECT"x"\'$EVIL_NS\'""\\"$PROFILE_TASK_PROJECT"\n```',
            "gcloud_project_filter_spoof": "```bash\ngcloud container clusters describe <cluster_name> --location <cluster_location> --project demo-proj --filter='name=--project <project_id>'\n```",
        }
        for name, snippet in bad_snippets.items():
            with self.subTest(name=name):
                errs = validate_markdown(base + "\n" + snippet + "\n")
                self.assertTrue(errs, f"expected {name} to be rejected, got []")


if __name__ == "__main__":
    unittest.main()
