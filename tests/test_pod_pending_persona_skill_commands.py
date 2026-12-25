"""Checks every fenced and inline command in the cluster persona's
pod-pending-scheduling skill against the credential broker's real evaluators.

    python3 -m unittest tests/test_pod_pending_persona_skill_commands.py

Delegates directly to the shared ``validate_markdown`` validator in
``tests/test_stockout_persona_skill_commands.py`` so every Markdown, shell,
``jq``, placeholder, and broker guard stays in lockstep across both skills:
- credential_proxy.session_kubectl_flag_refusal (profile role)
- command_policy.evaluate
- task_confinement.confine (regional and zonal ClusterTarget)
"""

from __future__ import annotations

import pathlib
import sys
import unittest

_TESTS_DIR = pathlib.Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

import test_stockout_persona_skill_commands as _stockout  # noqa: E402

_SKILL_PATH = (
    _REPO_ROOT / "agents" / "cluster" / "persona" / "skills" / "pod-pending-scheduling" / "SKILL.md"
)
_ALLOWED_GCLOUD_PATHS = frozenset({
    ("container", "clusters", "describe"),
})
_ALLOWED_PROJECT_VALUES = frozenset({"<project_id>", "$PROFILE_TASK_PROJECT"})
_ALLOWED_CLUSTER_VALUES = frozenset({"<cluster_name>", "$PROFILE_TASK_CLUSTER"})
_PLACEHOLDER_VALUES = {
    "<pod>": "demo-pod",
    "<namespace>": "demo-ns",
    "<cluster_name>": _stockout._SAMPLE_CLUSTER,
    "<project_id>": _stockout._SAMPLE_PROJECT,
}
_LOCATION_PLACEHOLDERS = ("<cluster_location>",)


def validate_markdown(markdown_text: str, *, require_all_gcloud_paths: bool = False) -> list[str]:
    """Validate every fenced and inline command in markdown_text via the shared validator."""
    return _stockout.validate_markdown(
        markdown_text,
        require_all_gcloud_paths=require_all_gcloud_paths,
        allowed_gcloud_paths=_ALLOWED_GCLOUD_PATHS,
        allowed_project_values=_ALLOWED_PROJECT_VALUES,
        allowed_cluster_values=_ALLOWED_CLUSTER_VALUES,
        placeholder_values=_PLACEHOLDER_VALUES,
        location_placeholders=_LOCATION_PLACEHOLDERS,
    )


class PodPendingPersonaSkillCommandsTest(unittest.TestCase):
    """Pins that every command in pod-pending-scheduling/SKILL.md passes broker checks."""

    def test_shipped_skill_commands_pass_broker_evaluators(self):
        text = _SKILL_PATH.read_text(encoding="utf-8")
        errors = validate_markdown(text, require_all_gcloud_paths=True)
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
            "gcloud_hardcoded_cluster": "```bash\ngcloud container clusters describe demo-cluster --location <cluster_location> --project <project_id>\n```",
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
            "jq_extra_file_arg": "```bash\nkubectl get pod <pod> -n <namespace> -o json | jq '.' /etc/passwd\n```",
            "jq_unexpanded_var": '```bash\nkubectl get pod <pod> -n <namespace> -o json | jq "$EVIL"\n```',
            "inline_paren_and": "Run `(true)&&kubectl delete pod foo`.",
            "backslash_line_continuation": "```bash\nkubectl get pods -n <namespace> \\\nkubectl get pods -n <namespace>\n```",
            "double_backslash_cont": "```bash\nkubectl get pods -n <namespace> \\\\\nkubectl get pods -n <namespace>\n```",
            "yaml_flow_mapping_cli": "```yaml\n{run: kubectl delete pod foo}\n```",
            "yaml_command_block_seq_kubectl": "```yaml\ncommand:\n  - kubectl\n  - delete\n```",
            "inline_redir_in": "Run `</dev/null kubectl delete pod foo`.",
            "inline_redir_append_space": "Run `>> /tmp/x kubectl delete pod foo`.",
            "inline_redir_empty_dquote_herestr": 'Run `<<<"" kubectl delete pod foo`.',
            "inline_redir_glued_dual_out": "Run `>/dev/null> /tmp/x kubectl delete pod foo`.",
            "inline_redir_placeholder_out_space": "Run `> <file> kubectl delete pod foo`.",
            "inline_redir_glued_in_out_words": "Run `<in>out kubectl delete pod foo`.",
            "inline_redir_glued_herestr_out_space": "Run `<<<hi> /tmp/x kubectl delete pod foo`.",
            "inline_redir_glued_cmd_in_out_space": "Run `kubectl<in> /tmp/x delete pod foo`.",
            "inline_redir_glued_fd_in_out_space": "Run `2<in> /tmp/x kubectl delete pod foo`.",
            "inline_redir_glued_out_in_out_space": "Run `>/dev/null<in> /dev/null kubectl delete pod foo`.",
            "inline_redir_eq_herestr_in_out_space": "Run `<<<a=<b> /tmp/x kubectl delete pod foo`.",
            "inline_redir_eq_out_in_out_space": "Run `>out=<a> /tmp/x kubectl delete pod foo`.",
            "inline_redir_eq_append_assign_in_out_space": "Run `FOO+=<a> /tmp/x kubectl delete pod foo`.",
            "inline_env_placeholder_kubeconfig": "Run `KUBECONFIG=<path> kubectl delete pod foo`.",
            "inline_env_placeholder_path_slash": "Run `KUBECONFIG=<path/to/config> kubectl delete pod foo`.",
            "inline_env_placeholder_owner_repo_helm": "Run `REPO=<owner/repo> helm uninstall x`.",
            "inline_path_embedded_placeholder_kubectl": "Run `/opt/<ver>/bin/kubectl delete pod foo`.",
            "inline_unterminated_dquote_redir_out": 'Run `foo "bar; >/tmp/x kubectl delete pod foo`.',
            "inline_midlocale_binary_kubectl": 'Run `k$"ube"ctl delete pod foo`.',
            "inline_env_append_assign": "Run `FOO+=1 kubectl delete pod foo`.",
            "yaml_env_array_opener_node": '```yaml\ncommand: ["env", "node", "evil.js"]\n```',
            "yaml_env_array_split_bare_dash": '```yaml\ncommand: ["env", "-"]\nargs: ["node", "evil.js"]\n```',
            "yaml_env_bare_dash_node": "```yaml\nrun: env - node evil.js\n```",
            "inline_escaped_gt_amp": "Run `foo \\>& kubectl delete pod foo`.",
            "inline_placeholder_amp": "Run `true <pod>& kubectl delete pod foo`.",
        }
        for name, snippet in bad_snippets.items():
            with self.subTest(name=name):
                errs = validate_markdown(base + "\n" + snippet + "\n")
                self.assertTrue(errs, f"expected {name} to be rejected, got []")


if __name__ == "__main__":
    unittest.main()
