"""Security gates for cron runs: read-only policy, code execution refuse, and
content checks.

Installed into the image at ``/opt/hermes/tools/cron_risk_gate.py`` and wired
into ``tools/approval.py`` by ``deploy/docker/Dockerfile``.

Addresses Issue #993 (THREAT-002, SKILL-002):
1. Terminal escape and control character injection (_ESC pattern).
2. Pure-ASCII lookalike TLD / domain evasion (e.g. kubernetes.io.evil-cdn.co).
3. Unconditional block on execute_code in autonomous cron runs.
4. Per-job risk tiers: 'high' applies a fail-closed read-only command policy
   (allowlist of inspection verbs, read from the shell syntax and from each
   tool's own command words, with the credential broker's flag and raw-path
   refusals from command_policy); 'low' retains the denylist-only floor.

Gates 1-3 are unconditional on every cron run; no configuration key opts out of them.
"""

from __future__ import annotations

import hashlib
import logging
import re
import shlex
from typing import Callable, Optional

logger = logging.getLogger(__name__)

RISK_LOW = "low"
RISK_HIGH = "high"


#: Hex digits of the SHA-256 digest a refusal log line uses to identify the
#: command in place of reproducing it; a refused command is user-authored
#: shell that can embed credentials (CodeQL py/clear-text-logging-sensitive-data,
#: alert 29). The lookalike line still names the offending host, a token
#: derived from the command, so an operator can see which domain was refused;
#: ``LOG_HOST_MAX_LEN`` bounds it.
LOG_DIGEST_LEN = 12
#: Longest host a lookalike refusal log line reproduces whole. ``_HOST_TOKEN``'s
#: capture group admits letters of either case, digits, dots and hyphens and
#: nothing else, so the ``:``, ``@``, ``/`` and ``?`` that delimit a scheme,
#: userinfo, port, path or query never cross into a captured host. The token
#: is still whatever host-shaped text the command holds -- a userinfo that is
#: itself shaped like a host is captured as one -- and it can be arbitrarily
#: long; 253 is the longest presentation-form DNS name (RFC 1035), so the cap
#: cuts nothing that could resolve.
LOG_HOST_MAX_LEN = 253
#: Appended to a host the log line cut at ``LOG_HOST_MAX_LEN``, naming how much
#: is missing. The apex can sit anywhere in the host, so a cut can hide the
#: segment that mimics it; the marker keeps a cut host from reading as a whole
#: one, and the apex is logged beside it either way.
LOG_HOST_CUT_MARKER = "...[+{cut} chars]"
#: ``str.encode`` error handler for the digest. A lone surrogate, which
#: ``json.loads`` yields for a ``\ud800``-style escape in a tool call, cannot
#: be encoded strictly; a refusal must log and return, never raise.
DIGEST_ENCODE_ERRORS = "surrogatepass"
DEFAULT_MAX_GCLOUD_COMMAND_LEN = 5
#: How many directories above this file the repository root is, in a checkout.
_REPOSITORY_ROOT_DEPTH = 3
#: Where the broker's command policy sits under the repository root, and the
#: two directories of the image that hold a copy.
_COMMAND_POLICY_REPOSITORY_PARTS = ("agents", "platform", "scripts")
_COMMAND_POLICY_IMAGE_DIRS = ("/opt/defaults/scripts", "/opt/hermes/tools")
#: The tools the checks name. Each is a key of the ``_TOOL_*`` tables
#: below; test_cron_risk_gate holds the two in step.
_KUBECTL = "kubectl"
_HELM = "helm"
_GH = "gh"
_GCLOUD = "gcloud"
#: The broker checks reused on a kubectl segment and on a gcloud segment, by
#: the name ``command_policy`` gives them.
_KUBECTL_FLAG_REFUSAL_NAMES = (
    "_refuses_impersonation",
    "_kubectl_has_kuberc",
    "_kubectl_refuses_identity_change",
    "_kubectl_refuses_file_write",
)
_KUBECTL_RAW_READER_NAMES = ("_kubectl_raw_values", "_kubectl_raw_path_problem")
_GCLOUD_FLAG_REFUSAL_NAMES = (
    "_refuses_impersonation",
    "_gcloud_has_flags_file",
    "_gcloud_refuses_identity_change",
    "_gcloud_writes_a_file",
)
#: The broker's tables and reader the gate takes by name: the gcloud read
#: allowlist, kubectl's global flags by arity, and the reading of a kubectl
#: argv with each long flag's name in the spelling kubectl looks up.
_GCLOUD_READ_COMMANDS_NAME = "GCLOUD_READ_COMMANDS"
_KUBECTL_VALUE_FLAGS_NAME = "_KUBECTL_FLAGS_WITH_VALUE"
_KUBECTL_BOOLEAN_FLAGS_NAME = "_KUBECTL_BOOLEAN_FLAGS"
_KUBECTL_CANONICAL_FLAG_NAMES_NAME = "kubectl_canonical_flag_names"
#: What a flag of known arity and its value take from the words, and how many
#: leading words name a command with a subcommand.
_FLAG_WITH_VALUE_WIDTH = 2
_COMMAND_WITH_SUBCOMMAND_WORDS = 2

MSG_EXECUTE_CODE_REFUSED = (
    "BLOCKED: execute_code is refused during autonomous cron runs "
    "(THREAT-002). Autonomous watchdogs may not execute raw code."
)
MSG_ESC_REFUSED = (
    "BLOCKED: command contains raw terminal escape or control characters "
    "(THREAT-002). Terminal escape injection is refused during cron runs."
)
MSG_LOOKALIKE_TEMPLATE = (
    "BLOCKED: command contains lookalike domain '{host}' mimicking trusted apex '{apex}' "
    "(THREAT-002). Lookalike domain evasion is refused during cron runs."
)
MSG_MUTATION_REFUSED = (
    "BLOCKED: command is not a recognized read-only inspection command and this "
    "cron job is classified read-only (risk=high, SKILL-002). Only allowlisted "
    "read commands run; the audit continues."
)

#: Characters that alter terminal state or conceal command strings:
#: C0 control characters (excluding newline \n, tab \t, carriage return \r),
#: DEL (\x7f), and C1 control characters (\x80-\x9f, including 8-bit CSI \x9b).
_ESC = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x80-\x9f]")

#: Apex domains the lookalike check protects from impersonation: a host that
#: embeds one of these at a label boundary without being it or one of its
#: subdomains is refused. Membership grants nothing -- a host outside the list
#: is not refused for being outside it -- so this is not a trust allowlist and
#: is not named as one: CodeQL's clear-text-logging heuristic treats every
#: identifier containing ``trusted`` as a secret source, and alert 32 flagged
#: the ``apex`` a lookalike refusal logs, a public suffix from this tuple.
PROTECTED_APEX_DOMAINS = (
    "kubernetes.io",
    "googleapis.com",
    "github.com",
    "githubusercontent.com",
    "k8s.io",
    "x-k8s.io",
    "google.com",
    "gke.io",
)

#: Extracts hostname candidates from URLs (any URI scheme), CLI flags (--server=...),
#: @hosts, headers/colons, quotes, or tokens. Uses fixed-width lookbehinds so chained
#: delimiters (e.g. comma, semicolon, pipes, brackets, colon) are recognized without
#: prematurely consuming the separator.
_HOST_TOKEN = re.compile(
    r"(?:(?:[a-z][a-z0-9+.-]*:)?//|--[a-z0-9_-]+=|(?<=^)|(?<=[\s@'\"=,;|([{`:]))([a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+)",
    re.IGNORECASE,
)

#: Executables that are read-only in every invocation (text/inspection utils).
_READ_ONLY_TOOLS = frozenset({
    "grep", "egrep", "fgrep", "jq", "cut", "head",
    "tail", "wc", "cat", "tr", "column", "nl", "comm", "join", "paste", "fold",
    "rev", "echo", "printf", "date", "hostname", "pwd", "true", "test",
})

#: `printf -v NAME` sets a shell variable, which a later command of the line
#: can then expand into words the gate never read. The flag is refused
#: wherever it stands among the arguments.
_PRINTF = "printf"
_PRINTF_ASSIGN_FLAG = "-v"

#: Wrappers / interpreters whose presence makes a segment unanalyzable -> refuse.
_INDIRECTION = frozenset({
    "sh", "bash", "zsh", "ash", "dash", "ksh", "python", "python3", "perl",
    "ruby", "node", "eval", "exec", "env", "xargs", "watch", "timeout", "nohup",
    "nice", "ssh", "sudo", "su", "find", "flock", "setsid", "stdbuf", "script",
    "awk", "gawk", "mawk", "nawk", "yq",
})

#: Subcommand tools: any mutating verb refuses; else a read verb is required.
_TOOL_MUTATE_VERBS = {
    "kubectl": {
        "create", "apply", "delete", "patch", "edit", "replace", "scale",
        "autoscale", "annotate", "label", "set", "rollout", "drain", "cordon",
        "uncordon", "taint", "exec", "cp", "attach", "port-forward", "proxy",
        "run", "expose", "rollback", "wait", "debug", "reconcile", "set-context",
        "set-cluster", "set-credentials", "use-context", "delete-context",
        "delete-cluster", "delete-user", "unset", "rename-context", "dump",
    },
    "oc": {"create", "apply", "delete", "patch", "edit", "replace", "scale",
           "rollout", "set", "adm"},
    "gcloud": {"create", "delete", "update", "set", "add", "remove", "enable",
               "disable", "reset", "resize", "patch", "import", "deploy",
               "rollback", "restart", "attach", "detach", "clear", "replace",
               "abandon", "cancel", "start", "stop", "suspend", "resume",
               "write", "publish", "cp", "rm", "mv", "call", "untag",
               "add-metadata", "add-iam-policy-binding", "get-credentials"},
    "gh": {"create", "delete", "edit", "close", "merge", "comment", "clone"},
    "helm": {"install", "upgrade", "uninstall", "rollback", "delete"},
    "bq": {"insert", "mk", "rm", "update", "cp", "load"},
}
#: Standalone read commands permitted for kubectl without subcommand qualification.
_KUBECTL_STANDALONE_READ_VERBS = frozenset({
    "get", "describe", "logs", "top", "explain", "version",
    "api-resources", "api-versions", "cluster-info", "events", "diff",
})

#: Subcommand-qualified read commands permitted for kubectl.
_KUBECTL_SUBCOMMAND_READ_VERBS = {
    "auth": frozenset({"can-i", "whoami"}),
    "config": frozenset({"view", "get-contexts", "get-clusters", "get-users", "current-context"}),
    "rollout": frozenset({"status", "history"}),
}

#: Subcommand combinations that are explicitly refused even if parent verb is in read list.
_KUBECTL_REFUSED_SUBCOMMANDS = frozenset({("cluster-info", "dump")})

#: The tools built on kubectl's command tree. Each finds its command with
#: cobra and reads `_` in a long flag's name as `-` (kubectl installs
#: `WordSepNormalizeFunc` on every command's flag set), so for these the gate
#: reads a flag's name in that spelling and treats an empty word as cobra does.
_KUBECTL_FAMILY = frozenset({"kubectl", "oc"})
_FLAG_VALUE_SEPARATOR = "="
#: cobra drops an empty argument when it looks for the command and its
#: subcommand, so `kubectl cluster-info '' dump` runs `dump`. The gate reads
#: the words as written; a kubectl segment with an empty word is refused.
_EMPTY_WORD = ""

#: Flags known to consume the subsequent token as an argument value.
_TOOL_FLAGS_WITH_VALUE = {
    "kubectl": frozenset({
        "-n", "--namespace",
        "--context", "--kubeconfig",
        "-s", "--server",
        "--cluster", "--user",
        "-l", "--selector",
        "-o", "--output",
        "-f", "--filename",
        "-k", "--kustomize",
        "-c", "--container",
        "--as", "--as-group", "--as-uid", "--as-user-extra",
        "--certificate-authority", "--client-certificate", "--client-key",
        "--token", "--tls-server-name",
        "--request-timeout", "--cache-dir",
        "--field-selector",
        "-v", "--v", "--vmodule",
        "--sort-by", "--chunk-size",
        "--template",
        "--since", "--since-time", "--tail",
        "--timeout",
        "--profile", "--profile-output",
        "--password", "--username",
        "--log-flush-frequency", "--kuberc", "--proxy-url",
        "--raw", "--field-manager", "--cascade", "--resource-version",
    }),
    "oc": frozenset({
        "-n", "--namespace",
        "--context", "--kubeconfig",
        "-s", "--server",
        "--cluster", "--user",
        "-l", "--selector",
        "-o", "--output",
        "-f", "--filename",
        "-c", "--container",
        "--as", "--as-group", "--as-uid", "--as-user-extra",
        "--certificate-authority", "--client-certificate", "--client-key",
        "--token", "--tls-server-name",
        "--request-timeout", "--cache-dir",
        "--profile", "--profile-output",
        "--password", "--username",
        "--log-flush-frequency", "--kuberc",
        "--raw", "--field-manager", "--cascade", "--resource-version",
    }),
    "gcloud": frozenset({
        "--project", "--account", "--billing-project",
        "--configuration", "--format", "--filter",
        "--verbosity", "--zone", "--region",
        "--cluster", "--location", "--limit", "--sort-by",
        "--billing-account", "--order", "--start-time", "--end-time",
        "--zones", "--page-size",
    }),
    "gh": frozenset({
        "-R", "--repo",
        "-L", "--limit",
        "-X", "--method",
        "-q", "--jq",
        "-t", "--template",
        "-f", "-F", "--field", "--raw-field",
        "--input",
        "-H", "--header",
        "-s", "--state",
        "-a", "--assignee",
        "-A", "--author",
        "-l", "--label",
        "-m", "--milestone",
        "-S", "--search",
        "--order",
        "--json",
    }),
    "helm": frozenset({
        "-n", "--namespace",
        "--kube-context", "--kubeconfig",
        "--kube-apiserver", "--kube-token",
        "--kube-as-user", "--kube-as-group",
        "--kube-ca-file",
        "--registry-config", "--repository-cache", "--repository-config",
        "--post-renderer",
        "-o", "--output",
        "-f", "--values",
        "--revision",
    }),
    "bq": frozenset({
        "--project_id", "--dataset_id", "--location",
        "--format",
        "--application_default_credential_file",
        "--api", "--job_id", "--fingerprint_job_id",
        "--max_rows", "-n",
    }),
}

#: Long and short flags known to take no argument (boolean flags), preventing
#: ambiguity when determining whether the subsequent token is a flag value.
_KNOWN_BOOLEAN_FLAGS = frozenset({
    "-h", "--help",
    "--version",
    "-A", "--all-namespaces",
    "--all",
    "--show-labels",
    "-w", "--watch",
    "-R", "--recursive",
    "--ignore-not-found",
    "--disable-compression",
    "--insecure-skip-tls-verify",
    "--match-server-version",
    "--warnings-as-errors",
    "--no-headers",
    "-q", "--quiet",
    "--paginate",
    "--web",
    "--debug",
    "--force",
    "--previous",
    "--timestamps",
    "--all-containers",
    "--prefix",
    "--containers",
    "--show-events",
    "--show-kind",
    "--show-managed-fields",
    "--uri",
    "--server-print",
    "--allow-missing-template-keys",
})

#: Nouns accepted as the primary command target for gh CLI before verb inspection.
_GH_NOUNS = frozenset({
    "pr", "issue", "repo", "release", "run", "workflow", "cache",
    "ruleset", "secret", "variable",
})

#: Pure mutating verbs that must never appear as a resource type in kubectl read commands.
_STANDALONE_READ_MUTATE_TYPE_BLOCK = frozenset({
    "delete", "patch", "apply", "create", "edit", "replace", "scale",
    "drain", "cordon", "taint", "dump",
})

_TOOL_READ_VERBS = {
    "kubectl": _KUBECTL_STANDALONE_READ_VERBS,
    "oc": {"get", "describe", "logs", "status", "whoami"},
    "gcloud": {
        "list", "describe", "info", "version", "get-iam-policy", "search", "read",
        "list-usable", "get-nat-mapping-info", "get-server-config",
        # The leaf verbs the broker's read allowlist admits for the GCE fleet
        # and networking reads; a cron prompt that spells them is a read here too.
        "get-serial-port-output", "get-status", "list-nodes",
    },
    "gh": {"view", "list", "status", "diff"},
    "helm": {"list", "get", "status", "history", "show", "search", "version"},
    # 'query' omitted deliberately: `bq query` executes DML (DELETE/UPDATE/MERGE).
    "bq": {"ls", "show", "head"},
}

def _load_command_policy():
    """The broker's command policy module, or None when no copy can be imported.

    The image holds it beside this file in ``/opt/hermes/tools``; the tests
    import it from ``agents/platform/scripts``.
    """
    try:
        from tools import command_policy
        return command_policy
    except ImportError:
        pass
    import sys
    from pathlib import Path
    for candidate in _COMMAND_POLICY_DIRS:
        path = Path(candidate) if isinstance(candidate, str) else candidate
        if path.is_dir() and str(path) not in sys.path:
            sys.path.insert(0, str(path))
    try:
        import command_policy
        return command_policy
    except ImportError:
        return None


def _repository_scripts_dir():
    from pathlib import Path
    parents = Path(__file__).resolve().parents
    if len(parents) <= _REPOSITORY_ROOT_DEPTH:
        return Path(__file__).resolve().parent
    return parents[_REPOSITORY_ROOT_DEPTH].joinpath(*_COMMAND_POLICY_REPOSITORY_PARTS)


_COMMAND_POLICY_DIRS = (_repository_scripts_dir(), *_COMMAND_POLICY_IMAGE_DIRS)
_COMMAND_POLICY = _load_command_policy()
GCLOUD_READ_COMMANDS = getattr(_COMMAND_POLICY, _GCLOUD_READ_COMMANDS_NAME, frozenset())

#: The broker's readings of a kubectl argv, reused so the two gates do not
#: drift: which flags are kubectl's own global flags and their arity, and
#: which flags change the identity, write a file the caller names, or load a
#: preferences file. None of them is available when the module cannot be
#: imported, and a kubectl segment is then refused.
_KUBECTL_GLOBAL_VALUE_FLAGS = getattr(_COMMAND_POLICY, _KUBECTL_VALUE_FLAGS_NAME, None)
_KUBECTL_GLOBAL_BOOLEAN_FLAGS = getattr(_COMMAND_POLICY, _KUBECTL_BOOLEAN_FLAGS_NAME, None)
#: kubectl reads ``--dry_run=none`` as ``--dry-run=none`` and resolves a
#: repeated flag last-wins. The broker's function rewrites only the name of a
#: long flag, the part before its first ``=``, and leaves ``argv[0]`` alone.
_KUBECTL_CANONICAL_FLAG_NAMES = getattr(_COMMAND_POLICY, _KUBECTL_CANONICAL_FLAG_NAMES_NAME, None)
_KUBECTL_FLAG_REFUSALS = tuple(getattr(_COMMAND_POLICY, name, None) for name in _KUBECTL_FLAG_REFUSAL_NAMES)
#: The broker's readers of `kubectl get --raw`: every value given to the flag,
#: and why one is not a paged collection read. A raw path reaches whatever the
#: API server proxies to, a pod or a service included.
_KUBECTL_RAW_VALUES, _KUBECTL_RAW_PATH_PROBLEM = (
    getattr(_COMMAND_POLICY, name, None) for name in _KUBECTL_RAW_READER_NAMES
)
_BROKER_KUBECTL_READING = (
    _KUBECTL_GLOBAL_VALUE_FLAGS is not None
    and _KUBECTL_GLOBAL_BOOLEAN_FLAGS is not None
    and all(callable(check) for check in _KUBECTL_FLAG_REFUSALS)
    and callable(_KUBECTL_RAW_VALUES)
    and callable(_KUBECTL_RAW_PATH_PROBLEM)
    and callable(_KUBECTL_CANONICAL_FLAG_NAMES)
)
#: The broker's refusals for gcloud, by flag name wherever it stands: another
#: principal, a flags file, a credential or configuration the caller names,
#: and a flag that writes a file. A gcloud segment is refused without them.
_GCLOUD_FLAG_REFUSALS = tuple(getattr(_COMMAND_POLICY, name, None) for name in _GCLOUD_FLAG_REFUSAL_NAMES)
_BROKER_GCLOUD_READING = all(callable(check) for check in _GCLOUD_FLAG_REFUSALS)

# Include compute instances reads if not already present in GCLOUD_READ_COMMANDS
_CRON_GCLOUD_READ_COMMANDS = GCLOUD_READ_COMMANDS | frozenset({
    ("compute", "instances", "list"),
    ("compute", "instances", "describe"),
})
_LONGEST_GCLOUD_COMMAND = max((len(cmd) for cmd in _CRON_GCLOUD_READ_COMMANDS), default=DEFAULT_MAX_GCLOUD_COMMAND_LEN)

#: Common command aliases normalized before verb classification.
_ALIAS = {"k": "kubectl", "kubectl.exe": "kubectl", "gcloud.cmd": "gcloud"}

#: Read-only local writes tolerated in a read-only run.
_REDIR_OK_TARGETS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr"})

#: Command / process substitution — refused wholesale (executes even inside "double quotes").
_SUBST = re.compile(r"\$\(|`|<\(|>\(")

#: Punctuation characters recognized by shlex. Emits shell control operators as discrete tokens.
_SHLEX_PUNCTUATION_CHARS = "();<>|&\n"

#: Multi-character punctuation operators recognized in shell syntax.
_VALID_MULTI_PUNCT = frozenset({"&&", "||", ";;", ">>", ">&", "&>", "&>>", "<<", "<&"})

#: Decomposition regex to separate glued punctuation tokens emitted by shlex.
_PUNCT_SPLIT_RE = re.compile(r"&&|\|\||;;|&>>|>>|>&|&>|<<|<&|[();<>|&\n]")

#: Operators that end a segment or start a new command / pipeline.
_BREAK_OPERATORS = frozenset({";", "|", "&", "\n", "&&", "||", ";;"})

#: Shell redirection operators.
_REDIRECT_OPERATORS = frozenset({">", ">>", "<", "<<", ">&", "<&", "&>", "&>>"})
_FD_REDIRECT_RE = re.compile(r"^\d+(?:>>?|>&|<&)$")

#: Mutating operations that must never be bypassed by dry-run flags.
_NEVER_DRY_RUN_VERBS = frozenset({"exec", "cp", "attach", "port-forward", "proxy"})

#: Permitted dry-run flag values/prefixes for declarative kubectl commands.
_DRY_RUN_FLAG = "--dry-run"
_DRY_RUN_PREFIX = "--dry-run="
#: The only spellings of the flag that make a write a dry run for certain.
_DRY_RUN_CERTAIN = frozenset({"--dry-run=client", "--dry-run=server"})
_DOUBLE_DASH = "--"
_FLAG_PREFIX = "-"
#: Flags with which kubectl sends the request and ignores `--dry-run`:
#: `create`, `delete` and `replace` with `--raw` POST, DELETE and PUT the
#: path as given.
_DRY_RUN_IGNORED_WITH = frozenset({"--raw"})

#: kubectl registers its help flag only after it has found the command, so
#: while it looks for the command `--help` takes the next word like any flag
#: it does not know. The broker's boolean table lists the two; here they are
#: not flags of known arity in front of a command word.
_HELP_FLAGS = frozenset({"-h", "--help"})

#: Flags a tool accepts in front of its command words, by arity: (flags that
#: take the next word, flags that take none). cobra, which kubectl, oc, helm
#: and gh are built on, gives the next word to every flag in front of a
#: command that the command above does not register as boolean, so a flag
#: missing from these tables can hide the command and the segment is refused.
#: gcloud reads flags anywhere and refuses one it does not know; only the
#: arity matters there. bq is not listed and is read as before.
_HELM_GLOBAL_VALUE_FLAGS = frozenset({
    "-n", "--namespace", "--kube-context", "--kubeconfig", "--kube-apiserver",
    "--kube-token", "--kube-as-user", "--kube-as-group", "--kube-ca-file",
    "--kube-tls-server-name", "--registry-config", "--repository-cache",
    "--repository-config", "--burst-limit", "--qps",
})
#: `--kube-insecure-skip-tls-verify` is left out on purpose: a helm older
#: than the flag gives it the next word.
_HELM_GLOBAL_BOOLEAN_FLAGS = frozenset({"--debug"})
_GH_REPO_FLAGS = frozenset({"-R", "--repo"})
_GCLOUD_BOOLEAN_FLAGS = frozenset({"-q", "--quiet"})
_NO_FLAGS: frozenset[str] = frozenset()

#: Shell syntax the gate reads itself, so that the words it judges are the
#: words the shell hands the tool.
_SHELL_BLANKS = " \t"
_SHELL_NEWLINE = "\n"
_SHELL_CARRIAGE_RETURN = "\r"
_SHELL_ESCAPE = "\\"
#: A backslash and the character it escapes.
_SHELL_ESCAPE_PAIR_WIDTH = 2
_SHELL_SINGLE_QUOTE = "'"
_SHELL_DOUBLE_QUOTE = '"'
_SHELL_COMMENT = "#"
_SHELL_PARAMETER = "$"
_SHELL_BRACE_OPEN = "{"
#: At the start of a word, and after `=` or `:` in one, the shell replaces it
#: with a home directory; any unquoted one counts as an expansion here.
_SHELL_TILDE = "~"
_SHELL_SUBSTITUTION_OPEN = "("
_SHELL_GROUPING = frozenset({"(", ")"})
_SHELL_REDIRECT_CHARS = "<>"
_SHELL_BRACE_SEPARATOR = ","
_SHELL_BRACE_RANGE_DOT = "."
#: Characters a backslash escapes inside double quotes; before any other
#: character the backslash stays in the word.
_SHELL_DOUBLE_QUOTE_ESCAPABLE = '$`"\\'
#: Pathname-expansion characters: an unquoted word holding one is replaced by
#: the names of the files it matches.
_SHELL_GLOB_CHARS = "*?["
#: `$NAME` and `${NAME}`: the only parameter forms the gate lets through. A
#: default, a substring, an indirection or a positional parameter carries
#: text the gate does not see.
_SHELL_PLAIN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SHELL_BRACED_NAME = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")


class _ShellWord:
    """One word of a command as the shell builds it, and what the shell may still do to it."""

    def __init__(self) -> None:
        self.text: list[str] = []
        self.quoted = False
        self.quoted_operator = False
        self.variable = False
        self.glob_at: Optional[int] = None
        self.variable_before_glob = False
        self.brace_open = False
        self.brace_expands = False
        self.unquoted_dot_at: Optional[int] = None
        self.tilde = False

    def add(self, chars: str, *, quoted: bool) -> None:
        self.quoted = self.quoted or quoted
        if quoted and any(c in _SHLEX_PUNCTUATION_CHARS for c in chars):
            self.quoted_operator = True
        self.text.append(chars)

    def add_unquoted(self, char: str) -> None:
        position = len(self.text)
        if char == _SHELL_TILDE:
            self.tilde = True
        if char in _SHELL_GLOB_CHARS and self.glob_at is None:
            self.glob_at = position
            self.variable_before_glob = self.variable
        elif char == _SHELL_BRACE_OPEN:
            self.brace_open = True
        elif self.brace_open and char == _SHELL_BRACE_SEPARATOR:
            self.brace_expands = True
        elif char == _SHELL_BRACE_RANGE_DOT:
            if self.brace_open and self.unquoted_dot_at == position - 1:
                self.brace_expands = True
            self.unquoted_dot_at = position
        self.text.append(char)

    def refused(self) -> bool:
        """Whether the shell can turn this word into words the gate has not read."""
        word = "".join(self.text)
        # A quoted `;` or `2>` is an argument to the shell and an operator to
        # the lexer below, which would split or drop words the tool receives.
        if self.quoted_operator and all(c in _SHLEX_PUNCTUATION_CHARS or c.isdigit() for c in word):
            return True
        if self.brace_expands:
            return True
        # Every name a pattern matches starts with the text in front of its
        # first pattern character. With none, a variable there, or a flag,
        # the match can be a flag or a command word.
        if self.glob_at is not None:
            return self.glob_at == 0 or self.variable_before_glob or word.startswith(_FLAG_PREFIX)
        return False


def _scan_shell(command: str) -> Optional[tuple[str, list[str], bool]]:
    """Read ``command`` as a POSIX shell reads it, before any expansion.

    Returns ``(text, words, expands)``: the command with its comments
    removed, the words the shell would form, and whether any word holds a
    variable or a pattern the shell replaces at run time. Returns None when
    the command holds something the gate cannot follow to a certain set of
    words: a parameter expansion other than a plain name, brace expansion, a
    pattern that can match a flag, a line continuation, a carriage return, an
    unfinished quote, or a quoted operator standing as a word.
    """
    text: list[str] = []
    words: list[str] = []
    expands = False
    word: Optional[_ShellWord] = None
    # A number the shell reads as an argument and the classifier below would
    # read as the descriptor of the redirect after it: `5 >/dev/null` and
    # `'5'>/dev/null`. Only `5>/dev/null` names a descriptor to the shell.
    number_before_blanks = False
    length = len(command)
    index = 0

    def parameter(at: int, in_quotes: bool) -> Optional[int]:
        """Add the parameter at ``at`` to the word; the index after it, or None to refuse."""
        nonlocal expands
        rest = command[at + 1:]
        plain = _SHELL_PLAIN_NAME.match(rest) or _SHELL_BRACED_NAME.match(rest)
        if plain:
            word.variable = True
            expands = True
            word.add(_SHELL_PARAMETER + plain.group(0), quoted=False)
            return at + 1 + plain.end()
        following = rest[:1]
        literal = (
            not following
            or following in _SHELL_BLANKS
            or (in_quotes and following == _SHELL_DOUBLE_QUOTE)
            or (not in_quotes and following in _SHLEX_PUNCTUATION_CHARS and following != _SHELL_SUBSTITUTION_OPEN)
        )
        if not literal:
            return None
        word.add(_SHELL_PARAMETER, quoted=False)
        return at + 1

    def close_word() -> bool:
        nonlocal word, expands
        if word is None:
            return True
        if word.refused():
            return False
        expands = expands or word.glob_at is not None or word.tilde
        words.append("".join(word.text))
        word = None
        return True

    while index < length:
        char = command[index]
        if char == _SHELL_CARRIAGE_RETURN:
            return None
        if char in _SHELL_BLANKS or char in _SHLEX_PUNCTUATION_CHARS:
            number = word is not None and "".join(word.text).isdigit()
            if char in _SHELL_REDIRECT_CHARS and (number_before_blanks or (number and word.quoted)):
                return None
            if char not in _SHELL_BLANKS:
                number_before_blanks = False
            elif word is not None:
                number_before_blanks = number
            if not close_word():
                return None
            text.append(char)
            index += 1
            continue
        number_before_blanks = False
        if char == _SHELL_COMMENT and word is None:
            end = command.find(_SHELL_NEWLINE, index)
            index = length if end < 0 else end
            continue
        start = index
        if word is None:
            word = _ShellWord()
        if char == _SHELL_ESCAPE:
            if index + 1 >= length or command[index + 1] == _SHELL_NEWLINE:
                return None
            word.add(command[index + 1], quoted=True)
            index += _SHELL_ESCAPE_PAIR_WIDTH
        elif char == _SHELL_SINGLE_QUOTE:
            end = command.find(_SHELL_SINGLE_QUOTE, index + 1)
            if end < 0:
                return None
            word.add(command[index + 1:end], quoted=True)
            index = end + 1
        elif char == _SHELL_DOUBLE_QUOTE:
            index += 1
            while True:
                if index >= length:
                    return None
                inner = command[index]
                if inner == _SHELL_DOUBLE_QUOTE:
                    index += 1
                    break
                if inner == _SHELL_ESCAPE:
                    if index + 1 >= length or command[index + 1] == _SHELL_NEWLINE:
                        return None
                    escaped = command[index + 1]
                    word.add(escaped if escaped in _SHELL_DOUBLE_QUOTE_ESCAPABLE else inner + escaped, quoted=True)
                    index += _SHELL_ESCAPE_PAIR_WIDTH
                elif inner == _SHELL_PARAMETER:
                    after = parameter(index, True)
                    if after is None:
                        return None
                    index = after
                else:
                    word.add(inner, quoted=True)
                    index += 1
        elif char == _SHELL_PARAMETER:
            after = parameter(index, False)
            if after is None:
                return None
            index = after
        else:
            word.add_unquoted(char)
            index += 1
        text.append(command[start:index])
    if not close_word():
        return None
    return "".join(text), words, expands


def _split_punct_token(tok: str) -> list[str]:
    """Decompose mixed punctuation tokens (e.g. ';(' -> [';', '(']) into distinct operators."""
    if tok and all(c in _SHLEX_PUNCTUATION_CHARS for c in tok):
        if tok in _VALID_MULTI_PUNCT or len(tok) == 1:
            return [tok]
        return _PUNCT_SPLIT_RE.findall(tok)
    return [tok]


def _is_operator_token(tok: str) -> bool:
    """Whether a lexed token is made of shell operator characters only."""
    return bool(tok) and all(c in _SHLEX_PUNCTUATION_CHARS for c in tok)


#: A pure control-operator token (pipe, background, sequence, newline) ends a segment.
def _is_break(tok: str) -> bool:
    return tok in _BREAK_OPERATORS


#: A redirect operator token (e.g. '>', '>>', '2>', '>&', '&>').
def _is_redirect(tok: str) -> bool:
    return tok in _REDIRECT_OPERATORS or bool(_FD_REDIRECT_RE.match(tok))


def _load_config_readonly() -> dict:
    """Read config.yaml without taking a write lock, or ``{}``.

    Deferred import so importing approval.py at startup does not load configuration early.
    """
    try:
        from hermes_cli.config import load_config_readonly

        return load_config_readonly() or {}
    except Exception:
        return {}


def _lex_segments(command: str, expected_words: Optional[list[str]] = None) -> Optional[list[list[str]]]:
    """Tokenize a command into segments, honoring quotes and shell operators.

    Uses a single ``shlex`` pass with ``punctuation_chars`` so pipes, ``&``,
    ``&&``, ``;`` and newlines are emitted as their own tokens (and so cannot
    hide a second command), while ``|``/``;`` inside quotes stay part of the
    argument they belong to. Mixed punctuation tokens (e.g. ';(') are decomposed
    so break operators cannot be masked. Returns None if unlexable, or if
    ``expected_words`` is given and the words lexed here are not those words:
    the two readings of the command must agree before either is trusted.
    """
    lex = shlex.shlex(command, posix=True, punctuation_chars=_SHLEX_PUNCTUATION_CHARS)
    lex.whitespace_split = True
    lex.commenters = ""                       # '#' is data here, never a comment
    lex.whitespace = " \t\r"                  # newline is an operator, not whitespace
    try:
        raw_tokens = list(lex)
    except ValueError:
        return None
    tokens: list[str] = []
    for t in raw_tokens:
        tokens.extend(_split_punct_token(t))
    if expected_words is not None and [t for t in tokens if not _is_operator_token(t)] != expected_words:
        return None
    segments: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if _is_break(tok):
            segments.append(current)
            current = []
        else:
            current.append(tok)
    segments.append(current)
    return segments


def _extract_command_and_subcommand(
    tokens: list[str],
    flags_with_value: frozenset[str],
    known_boolean_flags: frozenset[str] = _KNOWN_BOOLEAN_FLAGS,
) -> tuple[str, str, list[str], list[str], Optional[str]]:
    """Extract (command, subcommand, flags, positionals, ambiguous_flag)."""
    dashdash_idx = tokens.index(_DOUBLE_DASH) if _DOUBLE_DASH in tokens else len(tokens)
    pre_dash = tokens[:dashdash_idx]

    flags: list[str] = []
    positionals: list[str] = []
    ambiguous_flag: Optional[str] = None
    i = 0
    while i < len(pre_dash):
        tok = pre_dash[i]
        if tok.startswith("-"):
            flags.append(tok)
            if "=" in tok:
                i += 1
            elif tok in flags_with_value and i + 1 < len(pre_dash):
                i += 2
            elif tok in known_boolean_flags:
                i += 1
            elif tok.startswith("--"):
                # Unrecognised long flag without '=' followed by another token:
                # Ambiguous whether the next token is consumed as a flag value or is an
                # independent token (subcommand, argument, or subsequent flag like --dry-run).
                if i + 1 < len(pre_dash):
                    if ambiguous_flag is None:
                        ambiguous_flag = tok
                i += 1
            else:
                i += 1
        else:
            positionals.append(tok)
            i += 1

    cmd = positionals[0] if positionals else ""
    subcmd = positionals[1] if len(positionals) > 1 else ""
    return cmd, subcmd, flags, positionals, ambiguous_flag


def _names_refused_subcommand(tokens: list[str]) -> bool:
    """Whether a kubectl segment holds both words of a refused subcommand, anywhere.

    The (command, subcommand) the extraction reads is one guess at where
    kubectl's flags end: ``cluster-info -A x dump`` reads as ``cluster-info x``
    there, and kubectl, which does not know ``-A`` on ``cluster-info``, takes
    ``x`` as its value and runs ``dump``. No reading of a segment that holds
    neither word can form the pair, so the words are looked for in every
    token, a flag's value and what follows ``--`` included.
    """
    return any(first in tokens and second in tokens for first, second in _KUBECTL_REFUSED_SUBCOMMANDS)


def _leading_flag_tables(exe: str) -> Optional[tuple[frozenset[str], frozenset[str], frozenset[str]]]:
    """(value flags, boolean flags, value flags after the first word) for ``exe``, or None when it has no table."""
    if exe in _KUBECTL_FAMILY:
        if not _BROKER_KUBECTL_READING:
            return None
        return _KUBECTL_GLOBAL_VALUE_FLAGS, _KUBECTL_GLOBAL_BOOLEAN_FLAGS - _HELP_FLAGS, _NO_FLAGS
    if exe == _HELM:
        return _HELM_GLOBAL_VALUE_FLAGS, _HELM_GLOBAL_BOOLEAN_FLAGS, _NO_FLAGS
    if exe == _GH:
        return _NO_FLAGS, _NO_FLAGS, _GH_REPO_FLAGS
    if exe == _GCLOUD:
        return _TOOL_FLAGS_WITH_VALUE[_GCLOUD], _GCLOUD_BOOLEAN_FLAGS, _NO_FLAGS
    return None


def _certain_command_words(exe: str, tokens: list[str], count: int) -> list[str]:
    """The first ``count`` command words of ``tokens`` that are certain, in order.

    A flag in front of a command word is passed over only when it carries
    its value after ``=`` or its arity is known for ``exe``; the walk stops
    at any other flag, at ``--`` and at an
    empty word, because the tool may read what follows differently. Fewer
    words than ``count`` come back then, and the caller refuses.
    """
    tables = _leading_flag_tables(exe)
    words: list[str] = []
    if tables is None:
        return words
    value_flags, boolean_flags, later_value_flags = tables
    index = 0
    while index < len(tokens) and len(words) < count:
        token = tokens[index]
        if token == _DOUBLE_DASH or token == _EMPTY_WORD:
            break
        if token.startswith(_FLAG_PREFIX):
            name, separator, _ = token.partition(_FLAG_VALUE_SEPARATOR)
            if separator:
                # `-x=v` carries its value; no reading gives it the next word.
                index += 1
            elif name in value_flags or (words and name in later_value_flags):
                index += _FLAG_WITH_VALUE_WIDTH
            elif name in boolean_flags:
                index += 1
            else:
                break
            continue
        words.append(token)
        index += 1
    return words


def _relied_on_words(exe: str, positionals: list[str]) -> Optional[list[str]]:
    """The leading positionals whose reading decides the verdict for ``exe``; None when no walk applies."""
    if exe in _KUBECTL_FAMILY:
        has_subcommand = positionals[:1] and positionals[0] in _KUBECTL_SUBCOMMAND_READ_VERBS
        return positionals[:_COMMAND_WITH_SUBCOMMAND_WORDS] if has_subcommand else positionals[:1]
    if exe == _HELM:
        return positionals[:1]
    if exe == _GH:
        has_subcommand = positionals[:1] and positionals[0].lower() in _GH_NOUNS
        return positionals[:_COMMAND_WITH_SUBCOMMAND_WORDS] if has_subcommand else positionals[:1]
    if exe == _GCLOUD:
        return positionals[:len(_gcloud_read_path([p.lower() for p in positionals]) or ())]
    return None


def _command_words_are_certain(exe: str, tokens: list[str], positionals: list[str]) -> bool:
    """Whether the words the verdict rests on are the words ``exe`` itself reads as its command."""
    relied_on = _relied_on_words(exe, positionals)
    if relied_on is None:
        return True
    return bool(relied_on) and _certain_command_words(exe, tokens, len(relied_on)) == relied_on


def _dry_run_is_certain(tokens: list[str]) -> bool:
    """Whether a kubectl write in ``tokens`` is a dry run in every reading.

    kubectl takes the last ``--dry-run`` it parses, so each one written must
    ask for a client or server dry run. Each must also be a flag for certain:
    a flag in front of it that carries no ``=`` may take it as its value
    (``-e --dry-run=client``), and after ``--`` it is an argument. With
    ``--raw`` kubectl ignores the flag altogether.
    """
    if _DOUBLE_DASH in tokens:
        return False
    if any(token.partition(_FLAG_VALUE_SEPARATOR)[0] in _DRY_RUN_IGNORED_WITH for token in tokens):
        return False
    found = False
    for index, token in enumerate(tokens):
        if token != _DRY_RUN_FLAG and not token.startswith(_DRY_RUN_PREFIX):
            continue
        if token not in _DRY_RUN_CERTAIN:
            return False
        before = tokens[index - 1] if index else ""
        if before.startswith(_FLAG_PREFIX) and _FLAG_VALUE_SEPARATOR not in before:
            return False
        found = True
    return found


def _kubectl_flag_is_refused(tokens: list[str]) -> bool:
    """Whether a kubectl segment names a flag that changes who it runs as or writes a file.

    The broker's own checks: impersonation, a preferences file, a caller-chosen
    credential or server, and the profile, cache and dump paths. A read with
    one of them is not a read of the cluster the job was given, or it writes
    to the agent's disk without an API call. A ``--raw`` path is held to the
    broker's rule too: a paged collection or a listed endpoint, never a path
    the API server proxies to a pod or a service.
    """
    if not _BROKER_KUBECTL_READING:
        return True
    argv = [_KUBECTL, *tokens]
    if any(check(argv) for check in _KUBECTL_FLAG_REFUSALS):
        return True
    return any(_KUBECTL_RAW_PATH_PROBLEM(value) for value in _KUBECTL_RAW_VALUES(argv))


def _gcloud_flag_is_refused(tokens: list[str]) -> bool:
    """Whether a gcloud segment names a flag the broker refuses on every gcloud command.

    ``--impersonate-service-account`` and ``--account`` read as someone else,
    ``--flags-file`` brings flags the gate never sees, ``--configuration``
    and the credential files name an identity, and ``--log-http-log-file``
    and ``--output-path`` write a file without changing a resource.
    """
    if not _BROKER_GCLOUD_READING:
        return True
    argv = [_GCLOUD, *tokens]
    return any(check(argv) for check in _GCLOUD_FLAG_REFUSALS)


def _gcloud_read_path(pos_lower: list[str]) -> Optional[tuple[str, ...]]:
    """The allowlisted gcloud read command ``pos_lower`` starts with, shortest first, or None."""
    longest = min(len(pos_lower), _LONGEST_GCLOUD_COMMAND)
    for length in range(1, longest + 1):
        candidate = tuple(pos_lower[:length])
        if candidate in _CRON_GCLOUD_READ_COMMANDS:
            return candidate
    return None


def _evaluate_command_tokens(
    exe: str,
    cmd: str,
    subcmd: str,
    flags: list[str],
    positionals: list[str],
    dry_run_certain: bool = False,
) -> bool:
    """Classify extracted command, subcommand, flags, positionals for executable.

    ``dry_run_certain`` is the caller's reading of the whole kubectl segment
    (see ``_dry_run_is_certain``); without it no write verb is approved.
    """
    pos_lower = [p.lower() for p in positionals]
    read = _TOOL_READ_VERBS.get(exe)
    mutate = _TOOL_MUTATE_VERBS.get(exe)
    if read is None:
        return False

    if exe in _KUBECTL_FAMILY:
        if not cmd:
            return False

        # kubectl skips an empty word when it finds the command, so the
        # command read here is not the one that runs.
        if _EMPTY_WORD in positionals:
            return False

        if (cmd, subcmd) in _KUBECTL_REFUSED_SUBCOMMANDS:
            return False

        # Subcommand-gated read tools (e.g. 'kubectl auth can-i', 'kubectl config view')
        if cmd in _KUBECTL_SUBCOMMAND_READ_VERBS:
            return subcmd in _KUBECTL_SUBCOMMAND_READ_VERBS[cmd]

        # Standalone read commands (e.g. 'kubectl get pods', 'kubectl describe ns')
        if cmd in _KUBECTL_STANDALONE_READ_VERBS:
            if cmd in ("get", "describe", "explain") and len(positionals) > 1 and positionals[1].lower() in _STANDALONE_READ_MUTATE_TYPE_BLOCK:
                return False
            return True

        if exe == "oc" and cmd in _TOOL_READ_VERBS["oc"]:
            return True

        # Mutating commands with valid dry-run (e.g. 'kubectl delete ns foo --dry-run=client')
        # _NEVER_DRY_RUN_VERBS must never be approved via dry-run flags.
        if cmd in mutate and cmd not in _NEVER_DRY_RUN_VERBS:
            return dry_run_certain and any(t in _DRY_RUN_CERTAIN for t in flags)

        return False

    if exe == "bq":
        if not cmd:
            return False
        cmd_lower = cmd.lower()
        if cmd_lower in _TOOL_READ_VERBS["bq"]:
            if any(p in _TOOL_MUTATE_VERBS["bq"] or p == "query" for p in pos_lower):
                return False
            return True
        return False

    if exe == "helm":
        if not cmd:
            return False
        cmd_lower = cmd.lower()
        if cmd_lower in _TOOL_READ_VERBS["helm"]:
            if any(p in _TOOL_MUTATE_VERBS["helm"] for p in pos_lower):
                return False
            return True
        return False

    if exe == "gh":
        if not cmd:
            return False
        cmd_lower = cmd.lower()
        subcmd_lower = subcmd.lower()
        if cmd_lower in _GH_NOUNS and subcmd_lower in _TOOL_READ_VERBS["gh"]:
            if any(p in _TOOL_MUTATE_VERBS["gh"] for p in pos_lower):
                return False
            return True
        if cmd_lower == "search":
            if any(p in _TOOL_MUTATE_VERBS["gh"] for p in pos_lower):
                return False
            return True
        return False

    if exe == "gcloud":
        if not pos_lower:
            return False
        if any(p in _TOOL_MUTATE_VERBS["gcloud"] for p in pos_lower):
            return False
        matched_path = _gcloud_read_path(pos_lower)
        if matched_path is None:
            return False
        if matched_path[-1] not in _TOOL_READ_VERBS["gcloud"]:
            return False
        return True

    return False


def _without_redirects(tokens: list[str]) -> Optional[list[str]]:
    """The words of a segment the tool receives, or None when a redirect writes a file."""
    cleaned: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        # Consume leading fd digit if adjacent to redirect (e.g. '2', '>', '/dev/null')
        if tok.isdigit() and i + 1 < len(tokens) and _is_redirect(tokens[i + 1]):
            tok = tokens[i + 1]
            i += 1
        if _is_redirect(tok):
            # fd dup: >&2, 2>&1, <&0, >&- (target is digit or '-')
            if (tok.endswith(">&") or tok.endswith("<&")) and i + 1 < len(tokens) and (tokens[i + 1].isdigit() or tokens[i + 1] == "-"):
                i += 2
                continue
            target = tokens[i + 1] if i + 1 < len(tokens) else ""
            if target not in _REDIR_OK_TARGETS:
                return None
            i += 2
            continue
        cleaned.append(tok)
        i += 1

    return cleaned


def _segment_is_read_only(tokens: list[str], expands: bool = False) -> bool:
    """Classify one already-tokenized segment. Unknown/unanalyzable -> False.

    ``expands`` says the command holds a variable or a pattern the shell
    replaces at run time, so the words here are not all the tool will get.
    """
    cleaned = _without_redirects(tokens)
    if not cleaned:
        return False
    # Refuse any leading VAR=value assignment (e.g. LD_PRELOAD=..., PATH=..., KUBECONFIG=...)
    if "=" in cleaned[0] and not cleaned[0].startswith(("-", "/")):
        return False

    exe = cleaned[0].rsplit("/", 1)[-1]
    exe = _ALIAS.get(exe, exe)
    if "$" in exe or exe.startswith("-"):
        return False
    if exe in _INDIRECTION:
        return False
    if exe in _READ_ONLY_TOOLS:
        assigns = exe == _PRINTF and any(word.startswith(_PRINTF_ASSIGN_FLAG) for word in cleaned[1:])
        return not assigns

    read = _TOOL_READ_VERBS.get(exe)
    if read is None:
        return False

    rest = cleaned[1:]
    # The shell replaces a parameter at run time and splits the result into
    # words, so `-n $X get pods` can run `-n default delete pod x get pods`.
    # Every rule below reads the word as written; a tool segment with a
    # parameter in any word is one the gate cannot follow.
    if any(_SHELL_PARAMETER in word for word in rest):
        return False
    if exe in _KUBECTL_FAMILY:
        # Without the broker's reading there is no canonical spelling to judge.
        if not _BROKER_KUBECTL_READING:
            return False
        if _names_refused_subcommand(rest):
            return False
        # kubectl's reading of the flag names, and the names as written. A
        # refusal of either refuses the segment: `--dry-run=client
        # --dry_run=none` is a write in kubectl's reading, and a segment
        # refused as written stays refused.
        canonical = _KUBECTL_CANONICAL_FLAG_NAMES([_KUBECTL, *rest])[1:]
        if _kubectl_flag_is_refused(canonical) or _kubectl_flag_is_refused(rest):
            return False
        # A word the shell replaces at run time can become `dump`, or a
        # second `--dry-run`, after the gate has read the segment.
        if expands and any(first in rest for first, _ in _KUBECTL_REFUSED_SUBCOMMANDS):
            return False
        dry_run_certain = not expands and _dry_run_is_certain(canonical)
        if not _arguments_are_read_only(exe, canonical, dry_run_certain):
            return False
        return canonical == rest or _arguments_are_read_only(exe, rest, dry_run_certain)
    if exe == _GCLOUD and _gcloud_flag_is_refused(rest):
        return False
    return _arguments_are_read_only(exe, rest)


def _arguments_are_read_only(exe: str, rest: list[str], dry_run_certain: bool = False) -> bool:
    """Classify the arguments of one segment for a subcommand tool, flag names as given."""
    flags_with_val = _TOOL_FLAGS_WITH_VALUE.get(exe, frozenset())
    cmd, subcmd, flags, positionals, amb_flag = _extract_command_and_subcommand(rest, flags_with_val)

    if amb_flag is None:
        return _evaluate_command_tokens(
            exe, cmd, subcmd, flags, positionals, dry_run_certain
        ) and _command_words_are_certain(exe, rest, positionals)

    # Dual-hypothesis evaluation: test ambiguous flag as value-taking and as boolean
    cmd_v, subcmd_v, flags_v, pos_v, amb_v = _extract_command_and_subcommand(
        rest, flags_with_val | {amb_flag}
    )
    cmd_b, subcmd_b, flags_b, pos_b, amb_b = _extract_command_and_subcommand(
        rest, flags_with_val, _KNOWN_BOOLEAN_FLAGS | {amb_flag}
    )
    if amb_v is not None or amb_b is not None:
        # Multiple cascading ambiguous flags: fail closed
        return False

    res_value = _evaluate_command_tokens(
        exe, cmd_v, subcmd_v, flags_v, pos_v, dry_run_certain
    ) and _command_words_are_certain(exe, rest, pos_v)
    res_bool = _evaluate_command_tokens(
        exe, cmd_b, subcmd_b, flags_b, pos_b, dry_run_certain
    ) and _command_words_are_certain(exe, rest, pos_b)
    # Refuse unless both hypotheses agree that the command is read-only
    return res_value and res_bool


def _log_host(host: str) -> str:
    """Return ``host`` as a lookalike refusal log line reproduces it.

    Whole up to ``LOG_HOST_MAX_LEN``; past that, the head with
    ``LOG_HOST_CUT_MARKER`` naming how many characters were cut.
    """
    if len(host) <= LOG_HOST_MAX_LEN:
        return host
    return host[:LOG_HOST_MAX_LEN] + LOG_HOST_CUT_MARKER.format(cut=len(host) - LOG_HOST_MAX_LEN)


def _command_digest(command: str) -> str:
    """Return a truncated SHA-256 hex digest identifying ``command`` in a log line.

    Refusal log lines carry this digest and the command's length instead of the
    command text, which is user-authored shell and can embed credentials.
    """
    digest = hashlib.sha256(command.encode("utf-8", DIGEST_ENCODE_ERRORS))
    return digest.hexdigest()[:LOG_DIGEST_LEN]


def cron_command_policy_block(command: str, risk: str | None) -> Optional[dict]:
    """Refuse anything not provably read-only when the job is 'high' risk.

    'low' keeps the denylist-only floor (returns None). 'high' (and the
    fail-closed unannotated default) requires every shell segment to be an
    allowlisted read-only command; unknown, mutating, or unanalyzable commands
    are refused while the run continues.
    """
    if (risk or RISK_HIGH).strip().lower() == RISK_LOW:
        return None
    if not command or not isinstance(command, str):
        return None

    # Two readings of the command must agree: the gate's own scan of the
    # shell syntax, and the lexer the segments come from. A command either
    # cannot follow, or that they split into different words, is refused.
    scanned = None if _SUBST.search(command) else _scan_shell(command)
    segments = None
    expands = False
    if scanned is not None:
        text, words, expands = scanned
        segments = _lex_segments(text, words)
    commands = [seg for seg in segments or () if seg]
    refused = (
        not commands
        # A parenthesis the lexer hands over is the shell's: a subshell or a
        # function, never an argument.
        or any(token in _SHELL_GROUPING for seg in commands for token in seg)
        or not all(_segment_is_read_only(seg, expands) for seg in commands)
    )
    if refused:
        logger.warning(
            "Cron risk gate block [read-only]: refused non-read command (sha256=%s len=%d)",
            _command_digest(command),
            len(command),
        )
        return {"approved": False, "message": MSG_MUTATION_REFUSED}
    return None


def cron_execute_code_block() -> Optional[dict]:
    """Refuse execute_code unconditionally during autonomous cron runs.

    Autonomous watchdogs have no human operator present and must perform their
    actions using declared tools and read-only commands rather than running
    arbitrary embedded scripts.
    """
    logger.warning("Cron risk gate block [execute_code]: %s", MSG_EXECUTE_CODE_REFUSED)
    return {
        "approved": False,
        "message": MSG_EXECUTE_CODE_REFUSED,
    }


def find_lookalike_domain(command: str) -> Optional[tuple[str, str]]:
    """Detect whether any host token in the command mimics a protected apex domain.

    Returns (detected_host, matched_apex) if a lookalike is detected, else None.
    Legitimate exact matches (e.g. 'k8s.io') and proper subdomains (e.g.
    'storage.googleapis.com', 'raw.githubusercontent.com', 'kubeagents.x-k8s.io')
    pass cleanly.
    """
    if not command or not isinstance(command, str):
        return None

    for match in _HOST_TOKEN.finditer(command):
        raw = match.group(1).lower().rstrip(".:/'\"")
        for apex in PROTECTED_APEX_DOMAINS:
            # Legitimate apex or proper subdomain of apex
            if raw == apex or raw.endswith("." + apex):
                continue
            # Lookalike evasion: token contains the apex at a dot/label boundary
            # (e.g. 'kubernetes.io.evil-cdn.co' or 'sub.kubernetes.io.attacker.com')
            # rather than terminating at the apex.
            if raw.startswith(apex + ".") or ("." + apex + ".") in raw:
                return raw, apex
    return None


def cron_content_block(
    command: str,
    *,
    load_config: Optional[Callable[[], dict]] = None,
) -> Optional[dict]:
    """Refuse escape/control-char injection and lookalike-domain evasion.

    Unconditional on every cron run: no configuration key opts out of these
    THREAT-002 evasion classes. ``load_config`` is accepted for
    backward-compatible call sites and ignored.
    """
    if not command or not isinstance(command, str):
        return None

    if _ESC.search(command):
        logger.warning(
            "Cron risk gate block [escape]: command contains raw control/escape characters (sha256=%s len=%d)",
            _command_digest(command),
            len(command),
        )
        return {
            "approved": False,
            "message": MSG_ESC_REFUSED,
        }

    lookalike = find_lookalike_domain(command)
    if lookalike is not None:
        host, apex = lookalike
        logger.warning(
            "Cron risk gate block [lookalike]: command contains lookalike domain '%s' mimicking apex '%s' (sha256=%s len=%d)",
            _log_host(host),
            apex,
            _command_digest(command),
            len(command),
        )
        return {
            "approved": False,
            "message": MSG_LOOKALIKE_TEMPLATE.format(host=host, apex=apex),
        }

    return None
