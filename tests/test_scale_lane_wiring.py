"""The scale lane's baseline reads the proxy and the watcher by names copied from Go.

tests/scale/kwok/baseline.sh scrapes the k8s-api-proxy's metrics and audit log
and the event watcher's metrics and log by string: the health path, the audit
message, four metric families and the sync line. Each is a `readonly` in the
script and a constant or literal in a Go file, and nothing in either binary
knows the script exists. The script fails a run whose proxy `requests_total`
family or watcher `cluster_up` gauge comes back empty, so a rename of those
two turns the nightly red, but only on the nightly, and the other two are
recorded empty; this test turns the pull request that renames any of them
red instead, by reading both sides. It also holds the workflow's dispatch
choice list to the profile files, which the README says must move together.
tests/test_shellcheck_gate_wiring.py pins workflow wiring the same way.

tests/scale/kwok/saturation.sh sits beside the baseline and is held the same
way: the metric names, the cap flag and the cap's default, the wording of a
429, and the memory limit and its GOMEMLIMIT share are each compared with the
Go source they were copied from; the setup it repeats from baseline.sh is
compared with baseline.sh, so both start the proxy as the same identity; and
the workflow must run it in a job of its own, on the smoke profile only, with
its own artifact, and start on a change to the proxy's code or to the load
generator's (k8s-operator/cmd/kwok-load), which is the sweep's caller unless
`SATURATION_CALLER` says `kubectl`.

How a caller's read is classified is the one piece of the sweep's logic that
is tested and not only wired: `classify_read` is read out of the script,
each branch's tests are evaluated here against a table of exit codes, stop
and liveness flags and stderr, and a branch this file cannot read fails the
test. Bash never runs: what is checked is the rule as written, and the sweep
is still the only thing that executes it.

Two more pieces are read and evaluated the same way: the loop `stop_process`
waits in, whose longest wait is worked out for every call and held under a
ceiling set by where the call is (in `cleanup`, the stops' waits summed
against the exit trap's; a cell's anywhere else; a loop anywhere in `cleanup`,
or a stop in another function it reaches, fails, since such a stop cannot be
summed), and the jq program that reads the rows file, which is run here on a
file with a row cut short. For the generator three things are evaluated: every
flag `run_generator` passes, against the flags main.go registers; every key
the script reads from a row's `generator.result`, against the JSON tags of the
structs load.go and histogram.go print, column by column in the header's
order; and the request a worker makes, worked out from the lines that build it
as load.go joins it, against a `kubectl` caller's. Everything else is a wiring
pin: it holds the script's text and its order, says so, and does not show that
a cancelled run behaves. For the generator those are: the lines that build its
command line; its run of a cell's length under a `timeout` of that plus the
grace; every place the code holds `$GENERATOR_BIN`, each a listed mention or
that `timeout`'s command, and every place it holds the generator's name,
`GENERATOR_BINARY` or the literal, each a listed mention that runs nothing;
every place the code branches on the caller, whole, and every other use of the
setting; no token while the proxy runs the auth mode that reads none; the two
exit codes, against main.go; the order of `generator_result`'s decisions, and
the branch with a result, whole, which ends nothing; the row's `generator`
object; the form of the latency cells, shown only with 2xx answers, and of the
failures cell; that it runs in the background with its pid among the callers',
which the cell and the exit trap stop; the caller's default, in the script and
per event in the workflow; that the record names the caller for a generator
sweep only; the two notes under the table's heading and what each says; and
the cell counts of each caller's header, rule, row and skipped row. For an
interrupted sweep those are: the order the record is owed and settled in; the
signal traps, and that they are the script's only traps; the `--max-time` on
every `curl`; the `timeout`, with its length, on every `kubectl` in the
script's code that is neither a listed mention that runs nothing (the table's
text, a jq name, a log line, the `need` line) nor one of the two calls to the
cluster itself (`kubectl --kubeconfig "$KC" --context "$CTX"` in `kc_admin`,
and `kubectl config current-context --kubeconfig "$KC"`), which must name no
other kubeconfig, context or server, keep the one assignment each variable
has, and are made at the top level of setup, before the record is owed, apart
from the one inside `kc_admin`; the lines that make a caller's `timeout` run
to the cell's kill time; the job summary appended once; that both readers of
the rows file use that jq program, and how dropped lines are counted. Besides
those: the name of the RSS growth column; the readiness wait's loop, line by
line, and the health probes' count, the loop's and the one after it, and their
length, each against the README and the script's own message. Not checked:
that the record's `rows` are the readable rows; which cell
`last_finished_cell` names; how long the `wait` after the proxy's SIGKILL and
the cgroup removal take; a command run through a variable or through a
function that shadows it; a variable these pins read (`KC`, `CTX`, `kill_at`,
`deadline`, `now`) set by anything but an assignment; how long the calls to
the cluster itself take, which have no bound; the generator run through a
variable, other than `$GENERATOR_BIN`, that holds its name or its path; what
kwok-load, `timeout` and the jq programs do with the lines pinned here, since
no test runs the script, the generator or jq; and any interrupted run.
"""

import json
import pathlib
import re
import signal
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_LANE = _REPO_ROOT / "tests" / "scale" / "kwok"
_BASELINE = _LANE / "baseline.sh"
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "scale-lane.yml"
_PROXY_DIR = _REPO_ROOT / "k8s-api-proxy" / "pkg" / "k8sapiproxy"
_WATCHER_DIR = _REPO_ROOT / "k8s-operator" / "cmd" / "k8s-event-watcher"
_PROXY_SERVER = _REPO_ROOT / "k8s-api-proxy" / "pkg" / "proxyserver" / "server.go"
_SATURATION = _LANE / "saturation.sh"
_GENERATOR_DIR = _REPO_ROOT / "k8s-operator" / "cmd" / "kwok-load"
_LOAD_GENERATOR = _GENERATOR_DIR / "load.go"
_GENERATOR_MAIN = _GENERATOR_DIR / "main.go"
#: The files that declare the structs the generator prints as JSON.
_GENERATOR_RESULT_FILES = (_LOAD_GENERATOR, _GENERATOR_DIR / "histogram.go")
_KUBE_PROXY_MANIFESTS = _REPO_ROOT / "k8s-operator" / "internal" / "controller" / "kube_proxy_manifests.go"

#: `readonly NAME="value"` lines of the script, the only form its constants take.
_READONLY = re.compile(r'^readonly (?P<name>[A-Z_]+)="(?P<value>[^"]*)"', re.MULTILINE)


#: The same, with the bare form numbers take (`readonly NAME=24`) and single quotes.
_READONLY_ANY = re.compile(r"""^readonly (?P<name>[A-Z_]+)=(?P<quote>["']?)(?P<value>[^"'\n]*)(?P=quote)$""", re.MULTILINE)
#: One `[name]="/path"` entry of the script's READ_PATHS array.
_READ_PATH = re.compile(r'^  \[(?P<name>[a-z]+)\]="(?P<path>[^"]*)"$', re.MULTILINE)
#: The job that runs saturation.sh, the profile it may run on, and the paths
#: of the proxy's code a pull request must start the lane for.
_SWEEP_JOB = "saturation"
_BASELINE_JOB = "baseline"
_SWEEP_PROFILE = "smoke"
_PROXY_CODE_PATHS = ("k8s-api-proxy/pkg/**", "k8s-api-proxy/cmd/**", "k8s-api-proxy/go.mod", "k8s-api-proxy/go.sum")
#: The load generator's code: the sweep's callers by default, so a change to it starts the lane too.
_GENERATOR_CODE_PATH = "k8s-operator/cmd/kwok-load/**"
#: What saturation.sh repeats from baseline.sh: the proxy's identity and RBAC,
#: its certificate, the caller's kubeconfig and the paths it probes.
_SHARED_WITH_BASELINE = (
    "RBAC_NAMESPACE",
    "PROXY_SA",
    "CALLER_NAME",
    "PROXY_AUTH_MODE",
    "CALLER_PLACEHOLDER_TOKEN",
    "PROXY_VIEW_BINDING",
    "PROXY_NODES_ROLE",
    "PROXY_NODES_BINDING",
    "PROXY_NODES_VERBS",
    "PROXY_NODES_RESOURCE",
    "VIEW_CLUSTERROLE",
    "PROXY_CLUSTER_ID",
    "PROXY_CERT_SUBJECT",
    "PROXY_CERT_SAN",
    "PROXY_CERT_CURVE",
    "PROXY_CONTEXT",
    "PROXY_HEALTHZ_PATH",
    "PROXY_REQUESTS_METRIC",
    "METRICS_PATH",
    "WARMUP_ARGS",
)
#: `classify_read`, whole, and the forms its body may take: the line of
#: locals, then if/elif/else branches of one READ_CLASS assignment each.
_CLASSIFIER = re.compile(r"^classify_read\(\) \{\n(?P<body>.*?)^\}\n", re.MULTILINE | re.DOTALL)
_CLASSIFIER_LOCALS = '  local rc="$1" stopping="$2" proxy_alive="$3" err="$4"\n'
_CLASSIFIER_BRANCH = re.compile(
    r'  (?:(?:if|elif) (?P<condition>.+); then|else)\n    READ_CLASS="\$(?P<result>CLASS_[A-Z_]+)"\n'
)
_CLASSIFIER_END = "  fi\n"
#: The tests a branch may make, joined by ` || `: an exit code against a
#: number or a constant, a flag against true or false, the stderr pattern.
_TERM_EXIT_CODE = re.compile(r'\[ "\$rc" -eq (?:(?P<number>\d+)|"\$(?P<constant>[A-Z_]+)") \]')
_TERM_FLAG = re.compile(r'\[ "\$(?P<flag>stopping|proxy_alive)" = (?P<value>true|false) \]')
_TERM_STDERR = re.compile(r'grep -qiE "\$(?P<constant>[A-Z_]+)" "\$err"')
#: How caller_loop makes a read, derives the two flags and calls the
#: classifier, verbatim: the exit code starts at 0 for every read, and the
#: read's stderr goes to the file the classifier greps.
_CALLER_READ_BLOCK = """\
      rc=0
      timeout -k "$CALLER_KILL_AFTER_SECONDS" "$(( kill_at - now ))" \\
        kubectl --kubeconfig "$CALLER_KUBECONFIG" --context "$PROXY_CONTEXT" get --raw "$(read_path "$read_name" "$index")" >/dev/null 2>"$err" || rc=$?
      stopping=false
      proxy_alive=true
      if [ "$rc" -ne 0 ]; then
        if [ -e "$stop_file" ]; then stopping=true; fi
        if ! kill -0 "$PROXY_PID" 2>/dev/null; then proxy_alive=false; fi
      fi
      classify_read "$rc" "$stopping" "$proxy_alive" "$err"
"""
_THROTTLED_STDERR = "Error from server (TooManyRequests): the proxy is at its in-flight limit"
#: `stop_process`, whole: its locals, then SIGTERM, a counted loop, SIGKILL
#: and the one `wait`. The loop's lines are read apart, so a line this file
#: cannot time fails the test.
_STOP_PROCESS = re.compile(r"^stop_process\(\) \{\n(?P<body>.*?)^\}\n", re.MULTILINE | re.DOTALL)
_STOP_LOCALS = re.compile(r'  local pid="\$1" grace="\$\{2:-\$(?P<default>[A-Z_]+)\}"\n')
_STOP_BODY = re.compile(
    r'  if kill -0 "\$pid" 2>/dev/null; then\n'
    r'    kill -TERM "\$pid" 2>/dev/null \|\| true\n'
    r'    for _ in \$\(seq 1 "\$(?P<passes>[a-z_]+)"\); do\n'
    r"(?P<loop>(?:      .*\n)*)"
    r"    done\n"
    r'    if kill -0 "\$pid" 2>/dev/null; then kill -KILL "\$pid" 2>/dev/null \|\| true; fi\n'
    r"  fi\n"
    r"  set \+e\n"
    r'  wait "\$pid"\n'
    r"  STOPPED_EXIT=\$\?\n"
    r"  set -e\n"
)
_STOP_LOOP_EXIT = '      kill -0 "$pid" 2>/dev/null || break\n'
_STOP_LOOP_SLEEP = re.compile(r'      sleep "\$(?P<constant>[A-Z_]+)"\n')
#: Every call of it: the proxy's pid, and the grace when it is not the default.
#: Wherever on a line it is made: what follows the name is its arguments.
_STOP_CALL = re.compile(r"\bstop_process (?P<arguments>.*)$", re.MULTILINE)
_STOP_CALL_ARGUMENTS = re.compile(r'"\$PROXY_PID"(?: "\$(?P<grace>[A-Z_]+)")?')
_STOP_FUNCTION = "stop_process"
#: The exit trap's function. A stop made in it, or in a function it reaches,
#: runs after the signal, whatever grace it passes.
_EXIT_TRAP_FUNCTION = "cleanup"
#: Every `trap` the script sets, in order: one for EXIT, the signals to an
#: exit, and both signals ignored once the exit or a signal is being handled.
_TRAP_LINE = re.compile(r"^.*(?<![\w-])trap(?![\w-]).*$", re.MULTILINE)
_TRAPS = (
    "trap '' INT TERM",
    "trap cleanup EXIT",
    "trap '' INT TERM",
    "trap 'on_signal \"$SIGNAL_INT\" \"$SIGINT_EXIT\"' INT",
    "trap 'on_signal \"$SIGNAL_TERM\" \"$SIGTERM_EXIT\"' TERM",
)
#: A top-level shell function, whole: on several lines or on one.
_FUNCTION = re.compile(r"^(?P<name>[a-z_][a-z0-9_]*)\(\) \{(?:\n[\s\S]*?^\}| .*\})$", re.MULTILINE)
#: A function definition in either syntax, at any depth, whatever its name:
#: each must be one `_FUNCTION` read whole.
_FUNCTION_DEFINITION = re.compile(r"^[ \t]*(?:function[ \t]+[\w:.-]+|[\w:.-]+[ \t]*\(\))", re.MULTILINE)
#: A loop's `do` or `done`, as a word of its own, wherever it stands. The exit
#: trap's function may hold neither: a stop in a loop runs more than once and
#: cannot be summed, and deciding where a shell command may start is bash's
#: lexer to do, not this file's. Quoted strings are not set apart, so a string
#: in cleanup that holds the word ` do ` fails too.
_LOOP_WORD = re.compile(r"(?<![\w$-])(?:do|done)(?![\w-])")
#: The longest a stop may wait before SIGKILL. In the exit trap: a cancelled
#: job is killed about ten seconds after its signal. Anywhere else: a minute,
#: which a sweep of thirty cells can afford in each.
_EXIT_STOP_CEILING_SECONDS = 10
_CELL_STOP_CEILING_SECONDS = 60
#: The longest one `curl` may take: each is one request to a loopback port.
_CURL_CEILING_SECONDS = 10
# Every place the script runs curl, however the call is written, and the one
# line that only names it as a tool the script needs.
_CURL_USE = re.compile(r"(?<![\w-])curl(?=\s)")
_CURL_NEEDED = re.compile(r"^need .*$", re.MULTILINE)
# The one form of call this file can read: the flags first, the bound among them.
_CURL_BOUND = re.compile(r'(?<![\w-])curl -\w+ --max-time "\$(?P<constant>[A-Z_]+)"')
#: The CLI's name. Every place the script's code holds it is a listed mention
#: or a use, whatever stands around it.
_KUBECTL = "kubectl"
#: The calls that go to the KWOK cluster itself, by how they start: `kc_admin`
#: and the context lookup, both on the cluster's own kubeconfig. Any other
#: `kubectl` is taken to go through the proxy and is held to the `timeout`.
_KUBECTL_DIRECT = (
    'kubectl --kubeconfig "$KC" --context "$CTX" ',
    'kubectl config current-context --kubeconfig "$KC"',
)
#: What the rest of such a call, and a call of `kc_admin`, must not carry:
#: another kubeconfig, context, cluster or server.
_KUBECTL_RETARGET = re.compile(r"--(?:kubeconfig|context|cluster|server)(?![\w-])|KUBECONFIG|(?<!\S)-s(?![\w-])")
_DIRECT_WRAPPER = "kc_admin"
_DIRECT_WRAPPER_CALL = "kc_admin "
#: The variables the direct forms name, each assigned once.
_DIRECT_VARIABLES = ("KC", "CTX")
#: Where the script's code names the CLI and runs nothing: the table's text,
#: the jq names that carry a cell's counts, and a cell's log line. The `need`
#: line, which names it as a tool, is left out the same way.
_KUBECTL_NAMED = (
    'readonly CALLER_KUBECTL="kubectl"',
    "every read is a new `kubectl` process",
    "`kubectl get -o json` commands",
    "`kubectl get --raw \\(.path)`",
    "| kubectl runs | kubectl failures |",
    "\\(.kubectl.runs) | \\(.kubectl.failures) | \\(.kubectl.throttled_after_retries) | \\(.kubectl.cut_off)",
    '--argjson kubectl "$results_json"',
    "{kubectl: ($kubectl + {other_failure_sample: $failure_sample})}",
    'caller_summary="kubectl $(jq -c . <<<"$results_json")"',
)
_KUBECTL_UNREAD = (
    "a kubectl this file cannot place: add a mention that runs nothing to _KUBECTL_NAMED, add a call to the cluster"
    " itself to _KUBECTL_DIRECT, or put the call under a `timeout -k` this file can read"
)
#: The `timeout` a call through the proxy runs under, on its line or the line
#: before. Every `timeout` in the script is read: the constant SIGKILL follows
#: after, how long the command may run, and the command's first word.
_TIMEOUT_USE = "timeout -"
_TIMEOUT_CALL = re.compile(r'timeout -k "\$(?P<kill_after>[A-Z_]+)" "(?P<duration>[^"\n]+)" (?:\\\n +)?(?P<command>\S+)')
#: The length a `timeout` has, by where it is: what is left until the cell's
#: kill time for a caller's read, a cell's for a read made once, and a cell's
#: plus the grace for the generator, whose own run is a cell's length.
_CALLER_FUNCTION = "caller_loop"
_CALLER_TIMEOUT_DURATION = "$(( kill_at - now ))"
_CELL_TIMEOUT_DURATION = "$SATURATION_CELL_SECONDS"
_GENERATOR_FUNCTION = "run_generator"
_GENERATOR_TIMEOUT_DURATION = "$(( SATURATION_CELL_SECONDS + SATURATION_GRACE_SECONDS ))"
#: The generator's binary as the script names it. Every place the code holds
#: the variable is a listed mention that runs nothing or the command of a
#: `timeout`.
_GENERATOR_BIN_USE = re.compile(r"\$\{?GENERATOR_BIN\b")
_GENERATOR_COMMAND = '"$GENERATOR_BIN"'
_GENERATOR_BIN_NAMED = (
    '[ -x "$GENERATOR_BIN" ] || die "SATURATION_SKIP_BUILD is set but $GENERATOR_BIN is missing"',
    'log "reusing $GENERATOR_BIN"',
    'go build -o "$GENERATOR_BIN" "$GENERATOR_PACKAGE"',
)
#: The generator's command line, as run_generator builds it: the fixed
#: flags, one --path per read, the distinct query under the callers' switch.
_GENERATOR_ARGUMENTS = (
    '  local -a arguments=(--base-url "$PROXY_BASE_URL" --ca-file "$PROXY_CERT" --workers "$workers"'
    ' --duration "${SATURATION_CELL_SECONDS}s")\n'
    '  for read_name in $READ_NAMES; do arguments+=(--path "$(page_path "$read_name")"); done\n'
    '  if [ "$SATURATION_DISTINCT_REQUESTS" -eq 1 ]; then arguments+=(--distinct-query "$DISTINCT_SELECTOR_PREFIX"); fi\n'
)
_GENERATOR_CALL = (
    '  timeout -k "$CALLER_KILL_AFTER_SECONDS" "$(( SATURATION_CELL_SECONDS + SATURATION_GRACE_SECONDS ))" \\\n'
    '    "$GENERATOR_BIN" "${arguments[@]}" >"$dir/$GENERATOR_RESULT_NAME" 2>"$log_file" || rc=$?\n'
    '  echo "$rc" >"$dir/$GENERATOR_EXIT_NAME"\n'
)
_GENERATOR_FLAGS = ("base-url", "ca-file", "workers", "duration", "path", "distinct-query")
#: A flag on a command line in the script, and a flag main.go registers.
_FLAG_USE = re.compile(r"(?<![\w-])--(?P<flag>[a-z][a-z-]*)")
_GO_FLAG = re.compile(r'^\tfs\.\w+\((?:&cfg\.\w+, )?"(?P<flag>[a-z-]+)", ', re.MULTILINE)
_GO_FLAG_CALL = re.compile(r"^\tfs\.(?:\w+Var|Func)\(", re.MULTILINE)
_GENERATOR_TOKEN_FLAG = "token-file"
#: The path of one read, the same for both callers, and how each makes it its own.
_PAGE_PATH = '\npage_path() { echo "${READ_PATHS[$1]}?limit=$PAGE_LIMIT"; }\n'
_READ_PATH_BODY = (
    "  local path\n"
    '  path="$(page_path "$1")"\n'
    '  if [ "$SATURATION_DISTINCT_REQUESTS" -eq 1 ]; then path="$path&$DISTINCT_SELECTOR_PREFIX$2"; fi\n'
    '  echo "$path"\n'
)
_BASE_URL = '\nPROXY_BASE_URL="https://$LOOPBACK:$SATURATION_PROXY_PORT$PROXY_CLUSTER_ROUTE_PREFIX$PROXY_CLUSTER_ID"\n'
_KUBECONFIG_SERVER = "\n    server: $PROXY_BASE_URL\n"
#: What kwok-load refuses in a request, and where it puts the distinct query (targetURL in load.go).
_FRAGMENT = "#"
_QUERY_FIRST = "?"
_QUERY_NEXT = "&"
#: How the generator is started in a cell, and that its pid joins the callers'.
_GENERATOR_START = '    run_generator "$callers" "$CELL_DIR" "$generator_log" &\n    CALLER_PIDS+=("$!")\n'
_GENERATOR_START_CALL = "run_generator "
_EXIT_TRAP_SIGNALS = "  signal_callers TERM\n  signal_callers KILL\n"
#: A Go struct and a field of it with a JSON tag.
_GO_STRUCT = r"^type {name} struct \{{\n(?P<body>.*?)^\}}\n"
_GO_JSON_FIELD = re.compile(r'^\t\w+\s+(?P<type>\S+)\s+`json:"(?P<tag>[^",`]+)"`$', re.MULTILINE)
_GENERATOR_RESULT_STRUCT = "result"
#: Every place the script's code reads the row's generator object, and the one that writes it.
_GENERATOR_ROW_READ = re.compile(r'\.generator\b(?P<path>(?:\.[a-z0-9_]+|\["[a-z0-9_]+"\])*)')
_GENERATOR_ROW_KEY = re.compile(r'\.(?P<plain>[a-z0-9_]+)|\["(?P<quoted>[a-z0-9_]+)"\]')
_GENERATOR_ROW_RESULT = "result"
#: The one form in which the result may be read whole: the test that there is one.
_GENERATOR_ROW_WHOLE = " == null"
_GENERATOR_ROW_WRITE = "then {generator: {exit_code: $generator_exit, log: $generator_log, result: $generator}}\n"
#: Where the script's code branches on the caller, each with what its branches do, whole: the launch
#: and the result in run_cell, the cell's budget and the build at the top level. Every place the code
#: holds the setting is one of these or a listed use that branches on nothing.
_CALLER_SETTING = re.compile(r"\$\{?SATURATION_CALLER\b")
_CALLER_IS_GENERATOR = 'if [ "$SATURATION_CALLER" = "$CALLER_GENERATOR" ]; then\n'
_CALLER_SITE_LAUNCH = (
    "  " + _CALLER_IS_GENERATOR
    + '    log "cell $label: one $GENERATOR_BINARY with $callers workers for ${SATURATION_CELL_SECONDS}s (log $generator_log)"\n'
    '    run_generator "$callers" "$CELL_DIR" "$generator_log" &\n'
    '    CALLER_PIDS+=("$!")\n'
    "  else\n"
    '    log "cell $label: $callers callers for ${SATURATION_CELL_SECONDS}s, then up to ${SATURATION_GRACE_SECONDS}s'
    ' for the reads in flight"\n'
    '    for index in $(seq 1 "$callers"); do\n'
    '      caller_loop "$index" "$deadline" "$kill_at" "$CELL_DIR" &\n'
    '      CALLER_PIDS+=("$!")\n'
    "    done\n"
    "  fi\n"
)
_CALLER_SITE_RESULT = (
    "  " + _CALLER_IS_GENERATOR
    + '    generator_result "$label" "$CELL_DIR" "$generator_log"\n'
    '    if [ -n "$GENERATOR_NOTE" ]; then outcome="$outcome; $GENERATOR_NOTE"; fi\n'
    '    caller_summary="generator exit $GENERATOR_EXIT $GENERATOR_JSON"\n'
    "  else\n"
    "    results_json=\"$(find \"$CELL_DIR\" -name 'caller-*.results' -exec cat {} + \\\n"
)
_CALLER_SITE_BUDGET = (
    "\n" + _CALLER_IS_GENERATOR
    + "  CELL_BUDGET_SECONDS=$(( SATURATION_CELL_SECONDS + CELL_OVERHEAD_SECONDS ))\n"
    '  CELL_BUDGET_DESCRIPTION="${SATURATION_CELL_SECONDS}s of one $GENERATOR_BINARY, a worker per caller"\n'
    "else\n"
    "  CELL_BUDGET_SECONDS=$(( SATURATION_CELL_SECONDS + SATURATION_GRACE_SECONDS + CELL_OVERHEAD_SECONDS ))\n"
)
_CALLER_SITE_BUILD = (
    "\n" + _CALLER_IS_GENERATOR
    + '  if [ -n "$SATURATION_SKIP_BUILD" ]; then\n'
    '    [ -x "$GENERATOR_BIN" ] || die "SATURATION_SKIP_BUILD is set but $GENERATOR_BIN is missing"\n'
    '    log "reusing $GENERATOR_BIN"\n'
    "  else\n"
    '    log "building $GENERATOR_BINARY into $SATURATION_BIN_DIR"\n'
    '    (cd "$GENERATOR_MODULE_DIR" && CGO_ENABLED=0 go build -o "$GENERATOR_BIN" "$GENERATOR_PACKAGE")'
    ' || die "$GENERATOR_BINARY did not build"\n'
    "  fi\n"
    "fi\n"
)
_CALLER_SITES = (_CALLER_SITE_LAUNCH, _CALLER_SITE_RESULT, _CALLER_SITE_BUDGET, _CALLER_SITE_BUILD)
#: The setting's other uses, with how often each stands in the code: its default, its check, two messages,
#: and the value handed to the jq that builds a row and to the one that builds the record.
_CALLER_OTHER_USES = {
    'readonly SATURATION_CALLER="${SATURATION_CALLER:-$CALLER_GENERATOR}"\n': 1,
    'case "$SATURATION_CALLER" in\n  "$CALLER_KUBECTL"|"$CALLER_GENERATOR") ;;\n': 1,
    '  *) die "SATURATION_CALLER=$SATURATION_CALLER must be $CALLER_GENERATOR or $CALLER_KUBECTL" ;;\n': 1,
    'log "callers: $SATURATION_CALLER"\n': 1,
    '--arg caller "$SATURATION_CALLER" --arg generator_caller "$CALLER_GENERATOR" ': 2,
}
#: The jq side of the same choice: what each program is handed to compare the caller with.
_JQ_CALLER_ARGUMENT = "--arg caller "
_JQ_GENERATOR_ARGUMENT = "--arg generator_caller "
_JQ_GENERATOR_VALUE = '--arg generator_caller "$CALLER_GENERATOR" '
#: The generator's name, as a variable and as a literal: every place the code holds either is listed
#: here and runs nothing.
_GENERATOR_NAME = re.compile(r"GENERATOR_BINARY|kwok-load")
_GENERATOR_NAME_MENTIONS = (
    'readonly GENERATOR_PACKAGE="./cmd/kwok-load/"\n',
    'readonly GENERATOR_BINARY="kwok-load"\n',
    '\nGENERATOR_BIN="$SATURATION_BIN_DIR/$GENERATOR_BINARY"\n',
    'die "cell $label: $GENERATOR_BINARY exited $GENERATOR_EXIT (its usage code, ',
    'die "cell $label: $GENERATOR_BINARY exited $GENERATOR_EXIT and printed no result, ',
    '--arg generator_binary "$GENERATOR_BINARY" \'\n',
    'log "cell $label: one $GENERATOR_BINARY with $callers workers ',
    'CELL_BUDGET_DESCRIPTION="${SATURATION_CELL_SECONDS}s of one $GENERATOR_BINARY, a worker per caller"\n',
    'log "building $GENERATOR_BINARY into $SATURATION_BIN_DIR"\n',
    ' || die "$GENERATOR_BINARY did not build"\n',
)
#: generator_result's branch for a generator that printed a result, whole: it sets the note and ends nothing.
_GENERATOR_HAS_RESULT = (
    '  if [ "$GENERATOR_JSON" != null ]; then\n'
    '    if [ "$GENERATOR_EXIT" = "$GENERATOR_FAILURE_EXIT" ]; then\n'
    '      GENERATOR_NOTE="generator: no request was answered 2xx"\n'
    '    elif [ "$GENERATOR_EXIT" = "$TIMEOUT_EXIT" ] || [ "$GENERATOR_EXIT" = "$TIMEOUT_KILLED_EXIT" ]; then\n'
    '      GENERATOR_NOTE="generator: still running ${SATURATION_GRACE_SECONDS}s past the cell, ended there'
    ' (exit $GENERATOR_EXIT); its counts are up to then"\n'
    '    elif [ "$GENERATOR_EXIT" != 0 ]; then\n'
    '      GENERATOR_NOTE="generator: exit $GENERATOR_EXIT"\n'
    "    fi\n"
    "  elif "
)
#: generator_result's decisions, in the order they are made.
_GENERATOR_RESULT_FUNCTION = "generator_result"
_GENERATOR_RESULT_ORDER = (
    '  if [ "$GENERATOR_EXIT" = "$GENERATOR_USAGE_EXIT" ]; then\n    die ',
    '  if [ "$GENERATOR_JSON" != null ]; then\n',
    '    if [ "$GENERATOR_EXIT" = "$GENERATOR_FAILURE_EXIT" ]; then\n      GENERATOR_NOTE=',
    '  elif [ -n "$CELL_STOP_REASON" ] || [ "$GENERATOR_EXIT" = null ] || [ "$GENERATOR_EXIT" = "$TIMEOUT_EXIT" ]'
    ' || [ "$GENERATOR_EXIT" = "$TIMEOUT_KILLED_EXIT" ]; then\n    GENERATOR_NOTE=',
    "  else\n    die ",
)
_GENERATOR_CAPTURE = (
    '  GENERATOR_JSON="$(jq -c -s "$GENERATOR_RESULT_JQ" "$dir/$GENERATOR_RESULT_NAME" 2>/dev/null)" || GENERATOR_JSON=null\n'
    '  [ -n "$GENERATOR_JSON" ] || GENERATOR_JSON=null\n'
)
#: The setting that picks the caller, and the workflow's value for it per event.
_CALLER_DEFAULT = '\nreadonly SATURATION_CALLER="${SATURATION_CALLER:-$CALLER_GENERATOR}"\n'
#: The table's two notes, one per caller, and what each must say.
_CALLER_BINDING = "    (.sweep.caller == $generator_caller) as $generator\n    | "
_RECORD_CALLER = "} + (if $caller == $generator_caller then {caller: $caller} else {} end) + (if $interrupted == null"
_NOTE = re.compile(
    r'^    \(if \$generator then\n      "(?P<generator>Read this first: .*)"\n    else\n      "(?P<kubectl>Read this first: .*)"\n    end\),$',
    re.MULTILINE,
)
_KUBECTL_NOTE_SAYS = ("every read is a new `kubectl` process", "They do not locate the proxy saturation point")
_GENERATOR_NOTE_SAYS = (
    "closed loop",
    "HTTP/1.1",
    "small ones on `smoke`",
    "one proxy process, not the two-replica Deployment",
    "whole-host CPU",
    "the API server behind the proxy runs on this machine too",
    "`upstream 429` and `errors and non-2xx`",
    "dial and TLS handshake",
)
#: The table's rows as write_summary prints them: a skipped cell's, a generator cell's, a CLI cell's.
_TABLE_ROW = re.compile(r'^ +(?:then|else) "(?P<row>\| \\\(\.callers\) .*\|)"$', re.MULTILINE)
_TABLE_RULE = re.compile(r'^ +"(?P<rule>\| ---: .*\|)",?$', re.MULTILINE)
#: A skipped cell's extra `n/a`s, for the columns the generator's table has more.
_SKIPPED_EXTRA = '\\(if $generator then " n/a | n/a | n/a |" else "" end)'
_SKIPPED_EXTRA_CELL = " n/a | n/a | n/a |"
#: A jq string interpolation, parentheses nested up to two deep inside it.
_JQ_INTERPOLATION = re.compile(r"\\\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)")
#: The CLI table's header, as it was before the generator had one of its own.
_KUBECTL_HEADER = (
    "| N | cap | peak slots in use | capacity | shared-cap refusals | throttled responses | kubectl runs | kubectl failures"
    " | of them 429 after retries | cut off | peak RSS MiB | VmHWM MiB | \\($column) | proxy CPU, average cores used"
    " | whole-host CPU busy % | limit mode | outcome |"
)
_KUBECTL_COLUMNS = ("kubectl runs", "kubectl failures", "of them 429 after retries", "cut off")
#: The generator's columns, in the table's order, each with the keys of the generator's result its
#: cell reads, in the cell's order; "" is the test that there is a result at all.
_GENERATOR_COLUMN_KEYS = (
    ("2xx requests per second", ("requests_per_second_2xx",)),
    ("2xx p50 ms", ("by_status_class.2xx", "latency_2xx_ms.p50")),
    ("2xx p99 ms", ("by_status_class.2xx", "latency_2xx_ms.p99")),
    ("refusals the generator got", ("refusals",)),
    ("upstream 429", ("upstream_429",)),
    ("exhausted after retries", ("exhausted_after_retries",)),
    ("errors and non-2xx", ("", "errors", "requests_completed", "by_status_class.2xx")),
)
_GENERATOR_COLUMNS = tuple(column for column, _ in _GENERATOR_COLUMN_KEYS)
#: The two forms a latency cell and the failures cell take around their reads.
_LATENCY_CELL = (
    '\\(if .generator.result.by_status_class["2xx"] > 0 then .generator.result.latency_2xx_ms.{percentile}'
    ' | one_decimal else "n/a" end)'
)
_FAILURES_CELL = (
    '\\(if .generator.result == null then "n/a" else .generator.result.errors + .generator.result.requests_completed'
    ' - .generator.result.by_status_class["2xx"] end)'
)
#: What makes that caller's length run to the cell's kill time: the clock, the
#: kill time worked out once a cell, handed to the caller as it is, and the
#: time read again straight before each read.
_CLOCK = "\nnow_seconds() { date +%s; }\n"
_CELL_KILL_TIME = (
    '  started="$(now_seconds)"\n'
    "  deadline=$(( started + SATURATION_CELL_SECONDS ))\n"
    "  kill_at=$(( deadline + SATURATION_GRACE_SECONDS ))\n"
)
_CALLER_START = '\n      caller_loop "$index" "$deadline" "$kill_at" "$CELL_DIR" &\n'
_CALLER_CALL = "caller_loop "
_CALLER_LOCALS = '  local index="$1" deadline="$2" kill_at="$3" dir="$4"\n'
_CALLER_READ_LEAD = (
    '      now="$(now_seconds)"\n'
    '      if [ -e "$stop_file" ] || [ "$now" -ge "$deadline" ]; then return 0; fi\n'
)
#: How often each is assigned in the script's code: where it is worked out,
#: and for the two a caller is handed, where the caller takes its arguments.
_ASSIGNMENTS = {"started": 1, "deadline": 2, "kill_at": 2}
#: The longest SIGKILL may follow a `timeout`'s SIGTERM.
_KILL_AFTER_CEILING_SECONDS = 10
#: The README's sentence on the readiness wait, from the loop's constant plus
#: the probes after the loop.
_README_PROBES = "{probes} probes of up to {probe} seconds, a second apart"
#: The wait itself: a counted loop, then whatever follows it. One probe of the
#: health path, and the count the script's own message gives: the loop's
#: constant plus the probes made after the loop.
_HEALTH_WAIT_FUNCTION = "wait_proxy_healthy"
_HEALTH_WAIT = re.compile(r'  for _ in \$\(seq 1 "\$(?P<passes>[A-Z_]+)"\); do\n(?P<loop>[\s\S]*?)  done\n(?P<after>[\s\S]*)')
_HEALTH_PROBE = 'curl -fsS --max-time "$HEALTH_PROBE_TIMEOUT_SECONDS"'
_HEALTH_PROBE_ARGUMENTS = ' --cacert "$PROXY_CERT" -o /dev/null "$PROXY_HEALTHZ_URL"'
#: The loop's lines, whole: one probe that ends the wait, the test that the
#: proxy still runs, one sleep. And a probe after the loop, whole.
_HEALTH_LOOP = [
    f"    {_HEALTH_PROBE}{_HEALTH_PROBE_ARGUMENTS} 2>/dev/null && return 0",
    '    kill -0 "$PROXY_PID" 2>/dev/null || break',
    '    sleep "$POLL_SECONDS"',
]
_HEALTH_PROBE_AFTER = f"  if {_HEALTH_PROBE}{_HEALTH_PROBE_ARGUMENTS}; then return 0; fi"
_HEALTH_MESSAGE_COUNT = re.compile(
    r" in \$\(\( (?P<passes>[A-Z_]+) \+ (?P<after>\d+) \)\) probes of up to \$\{HEALTH_PROBE_TIMEOUT_SECONDS\}s each, "
)
#: The jq program that reads the rows file, in the single quotes it is declared in.
_ROWS_PARSE_PROGRAM = re.compile(r"^readonly ROWS_PARSE_JQ='(?P<program>[^'\n]*)'$", re.MULTILINE)
#: Its form: `[source | filter | ...] as $name` bindings joined by ` | `.
_JQ_BINDING = re.compile(r"\[(?P<filters>.+?)\] as \$(?P<name>[a-z]+)")
_JQ_JOIN = " | "
_JQ_SPLIT_LINES = 'split("\\n")[]'
_JQ_BOUND_ITEMS = re.compile(r"\$(?P<name>[a-z]+)\[\]")
_JQ_NOT_EMPTY = "select(length > 0)"
_JQ_PARSE_OR_SKIP = "fromjson?"
_JQ_PARSE = "fromjson"
_JQ_OBJECTS = 'select(type == "object")'
#: A rows file as a kill leaves it: two rows, one cut short, an empty line
#: and a line that is JSON but not a row.
_ROWS_FILE_TEXT = '{"cap": 24, "callers": 16}\n{"cap": 24, "callers": 64}\n{"cap": 64, "call\n\n3\n'
_ROWS_FILE_LINES = 4
_ROWS_FILE_ROWS = [{"cap": 24, "callers": 16}, {"cap": 24, "callers": 64}]
#: The table's header row in the script, and the README table that explains its columns.
_README = _LANE / "README.md"
_TABLE_HEADER = re.compile(r'^ +"(?P<header>\| N \| .*\|)",$', re.MULTILINE)
_COLUMN_PLACEHOLDER = "\\($column)"
_README_COLUMNS_HEADER = "| Column "
_README_CELL_JOIN = ", "
#: A signal's exit code is 128 plus its number.
_SIGNAL_EXIT_BASE = 128
#: Binary suffixes of a Kubernetes quantity, for the operator's memory limit.
_QUANTITY_SUFFIXES = {"Ki": 1 << 10, "Mi": 1 << 20, "Gi": 1 << 30}


def _script_constants() -> dict:
    return {m.group("name"): m.group("value") for m in _READONLY.finditer(_BASELINE.read_text())}


def _all_constants(path: pathlib.Path) -> dict:
    return {m.group("name"): m.group("value") for m in _READONLY_ANY.finditer(path.read_text())}


def _go_int_constant(path: pathlib.Path, name: str) -> int:
    """The value of `name = 123`, in a Go const block or as a one-line const."""
    match = re.search(rf"^\s*(?:const\s+)?{re.escape(name)}\s*=\s*(\d+)\s*$", path.read_text(), re.MULTILINE)
    if match is None:
        raise AssertionError(f"{path.relative_to(_REPO_ROOT)} no longer declares {name} as an integer")
    return int(match.group(1))


def _classifier_branches(text: str) -> list:
    """`classify_read` as (condition or None, class constant) pairs, in order; fails on any other shape."""
    function = _CLASSIFIER.search(text)
    if function is None:
        raise AssertionError("saturation.sh no longer declares classify_read() at the top level")
    body = function.group("body")
    if not body.startswith(_CLASSIFIER_LOCALS) or not body.endswith(_CLASSIFIER_END):
        raise AssertionError(f"classify_read's body is not its locals, branches and `fi`:\n{body}")
    middle = body[len(_CLASSIFIER_LOCALS) : -len(_CLASSIFIER_END)]
    branches = list(_CLASSIFIER_BRANCH.finditer(middle))
    if "".join(match.group(0) for match in branches) != middle:
        raise AssertionError(f"classify_read holds a line that is not a branch of one assignment:\n{middle}")
    return [(match.group("condition"), match.group("result")) for match in branches]


def _term_holds(term: str, constants: dict, rc: int, stopping: bool, proxy_alive: bool, stderr: str) -> bool:
    """One test of a branch, evaluated as bash would; fails on a test this file does not know."""
    match = _TERM_EXIT_CODE.fullmatch(term)
    if match:
        return rc == int(match.group("number") or constants[match.group("constant")])
    match = _TERM_FLAG.fullmatch(term)
    if match:
        flag = stopping if match.group("flag") == "stopping" else proxy_alive
        return flag == (match.group("value") == "true")
    match = _TERM_STDERR.fullmatch(term)
    if match:
        return re.search(constants[match.group("constant")], stderr, re.IGNORECASE) is not None
    raise AssertionError(f"classify_read makes a test this file cannot evaluate: {term}")


def _classify(text: str, constants: dict, rc: int, stopping: bool, proxy_alive: bool, stderr: str) -> str:
    """The class `classify_read` gives one invocation: the first branch with a test that holds."""
    for condition, result in _classifier_branches(text):
        if condition is None or any(
            _term_holds(term, constants, rc, stopping, proxy_alive, stderr) for term in condition.split(" || ")
        ):
            return constants[result]
    raise AssertionError("classify_read has no else branch")


def _function_body(text: str, name: str) -> str:
    """The body of a top-level shell function; fails when it is not declared."""
    match = re.search(rf"^{re.escape(name)}\(\) \{{\n(.*?)^\}}\n", text, re.MULTILINE | re.DOTALL)
    if match is None:
        raise AssertionError(f"saturation.sh no longer declares {name}() at the top level")
    return match.group(1)


def _code(text: str) -> str:
    """The script without its comment lines, which no parser here should read as code."""
    return "".join(line for line in text.splitlines(keepends=True) if not line.lstrip().startswith("#"))


def _function_spans(code: str) -> dict:
    """Where each top-level shell function starts and ends in the script's code, by name.

    Fails when the script defines a function this cannot read whole: nested,
    in the `function` syntax, or twice under one name.
    """
    spans = {match.group("name"): match.span() for match in _FUNCTION.finditer(code)}
    defined = len(_FUNCTION_DEFINITION.findall(code))
    if defined != len(spans):
        raise AssertionError(f"saturation.sh defines {defined} functions and this file reads {len(spans)} of them whole")
    return spans


def _command_rest(code: str, at: int) -> str:
    """From `at` to the end of the command line it is on, backslash continuations included."""
    end = code.index("\n", at)
    # An odd run of backslashes ends in one that continues the line; an even run is escaped backslashes.
    while (end - len(code[:end].rstrip("\\"))) % 2 == 1:
        end = code.index("\n", end + 1)
    return code[at:end]


def _exit_trap_spans(code: str) -> list:
    """The spans of the exit trap's function and of every function it reaches, `stop_process` aside.

    A function is reached when its name stands as a word in the body of one
    already reached: more than the calls, never fewer.
    """
    spans = _function_spans(code)
    if _EXIT_TRAP_FUNCTION not in spans:
        raise AssertionError(f"saturation.sh no longer declares {_EXIT_TRAP_FUNCTION}() at the top level")
    reached = [_EXIT_TRAP_FUNCTION]
    for name in reached:
        body = code[slice(*spans[name])]
        for other in spans:
            if other in reached or other == _STOP_FUNCTION:
                continue
            if re.search(rf"(?<![\w-]){re.escape(other)}(?![\w-])", body):
                reached.append(other)
    return [spans[name] for name in reached]


def _stop_wait_seconds(text: str, constants: dict, grace) -> float:
    """The longest `stop_process` waits between SIGTERM and SIGKILL for one call; fails on any other shape."""
    function = _STOP_PROCESS.search(text)
    if function is None:
        raise AssertionError("saturation.sh no longer declares stop_process() at the top level")
    body = _code(function.group("body"))
    local = _STOP_LOCALS.match(body)
    if local is None:
        raise AssertionError(f"stop_process no longer takes its grace as $2 with a named default:\n{body}")
    shape = _STOP_BODY.fullmatch(body[local.end() :])
    if shape is None:
        raise AssertionError(f"stop_process is not SIGTERM, one counted loop, SIGKILL, then the wait:\n{body}")
    if shape.group("passes") != "grace":
        raise AssertionError(f"stop_process's loop is counted by ${shape.group('passes')}, not by its grace")
    lines = shape.group("loop").splitlines(keepends=True)
    if lines.count(_STOP_LOOP_EXIT) != 1:
        raise AssertionError(f"stop_process's loop does not leave once the process is gone:\n{shape.group('loop')}")
    per_pass = 0.0
    for line in lines:
        if line == _STOP_LOOP_EXIT:
            continue
        sleep = _STOP_LOOP_SLEEP.fullmatch(line)
        if sleep is None:
            raise AssertionError(f"stop_process's loop holds a line this file cannot time: {line}")
        per_pass += float(constants[sleep.group("constant")])
    return int(constants[grace or local.group("default")]) * per_pass


def _jq_array(filters: str, text: str, bound: dict) -> list:
    """One `[source | filter | ...]` of the rows parse program, evaluated; fails on a filter this file does not know."""
    source, *rest = filters.split(_JQ_JOIN)
    items = _JQ_BOUND_ITEMS.fullmatch(source)
    if source == _JQ_SPLIT_LINES:
        values = text.split("\n")
    elif items:
        values = list(bound[items.group("name")])
    else:
        raise AssertionError(f"the rows parse program reads from a source this file cannot evaluate: {source}")
    for step in rest:
        if step == _JQ_NOT_EMPTY:
            values = [value for value in values if len(value) > 0]
        elif step == _JQ_PARSE_OR_SKIP:
            parsed = []
            for value in values:
                try:
                    parsed.append(json.loads(value))
                except ValueError:
                    continue
            values = parsed
        elif step == _JQ_PARSE:
            try:
                values = [json.loads(value) for value in values]
            except ValueError as error:
                raise AssertionError(f"`{_JQ_PARSE}` fails the whole program on a line that is not JSON: {error}")
        elif step == _JQ_OBJECTS:
            values = [value for value in values if isinstance(value, dict)]
        else:
            raise AssertionError(f"the rows parse program has a filter this file cannot evaluate: {step}")
    return values


def _rows_parse(program: str, text: str) -> dict:
    """What the rows parse program binds, by name, for a rows file's text; fails on any other form."""
    bound = {}
    at = 0
    while True:
        binding = _JQ_BINDING.match(program, at)
        if binding is None:
            raise AssertionError(f"the rows parse program is not `[...] as $name` bindings: {program[at:]}")
        bound[binding.group("name")] = _jq_array(binding.group("filters"), text, bound)
        at = binding.end()
        if at == len(program):
            return bound
        if not program.startswith(_JQ_JOIN, at):
            raise AssertionError(f"the rows parse program's bindings are not joined by a pipe: {program[at:]}")
        at += len(_JQ_JOIN)


def _go_flags(path: pathlib.Path) -> list:
    """The flags a Go command registers on its flag set `fs`; fails when a registration is not read."""
    text = path.read_text()
    flags = [match.group("flag") for match in _GO_FLAG.finditer(text)]
    registered = len(_GO_FLAG_CALL.findall(text))
    if not flags or len(flags) != registered:
        raise AssertionError(f"{path.relative_to(_REPO_ROOT)} registers {registered} flags and this file reads {len(flags)}")
    return flags


def _go_json_fields(name: str) -> dict:
    """The JSON tags of a struct the generator prints, each with its Go type; fails when it is not declared."""
    for path in _GENERATOR_RESULT_FILES:
        match = re.search(_GO_STRUCT.format(name=re.escape(name)), path.read_text(), re.MULTILINE | re.DOTALL)
        if match:
            return {field.group("tag"): field.group("type") for field in _GO_JSON_FIELD.finditer(match.group("body"))}
    raise AssertionError(f"kwok-load no longer declares the struct {name} among the ones it prints")


def _table_cells(template: str, generator: bool) -> int:
    """How many cells a line of the table has for one caller, its jq interpolations taken as text of one cell."""
    template = template.replace(_SKIPPED_EXTRA, _SKIPPED_EXTRA_CELL if generator else "")
    return _JQ_INTERPOLATION.sub("x", template).count("|") - 1


def _row_cells(template: str) -> list:
    """A row of the table as its cells, each with the jq interpolations it holds."""
    held = []

    def mask(found):
        held.append(found.group(0))
        return f"\0{len(held) - 1}\0"

    masked = _JQ_INTERPOLATION.sub(mask, template)
    return [re.sub(r"\0(\d+)\0", lambda at: held[int(at.group(1))], cell.strip()) for cell in masked.strip("|").split("|")]


def _generator_reads(text: str) -> list:
    """The keys of the generator's result a piece of the script reads, in order, dotted; "" for the result whole.

    Fails on a read of the row's generator object that is not of its result,
    and on the result read whole anywhere but in the test that there is one.
    """
    reads = []
    for read in _GENERATOR_ROW_READ.finditer(text):
        keys = [key.group("plain") or key.group("quoted") for key in _GENERATOR_ROW_KEY.finditer(read.group("path"))]
        if not keys or keys[0] != _GENERATOR_ROW_RESULT:
            raise AssertionError(f"a read of the row's generator object that is not of its result: {read.group(0)}")
        if len(keys) == 1 and not text.startswith(_GENERATOR_ROW_WHOLE, read.end()):
            raise AssertionError("the generator's result read whole, where this file cannot say which keys are used")
        reads.append(".".join(keys[1:]))
    return reads


def _header_columns(header: str) -> list:
    return [cell.strip() for cell in header.strip("|").split("|")]


def _readme_column_cells() -> list:
    """The first cell of every row of the README's column table."""
    lines = _README.read_text().splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith(_README_COLUMNS_HEADER)), None)
    if start is None:
        raise AssertionError(f"README.md no longer has a table headed `{_README_COLUMNS_HEADER.strip()}`")
    cells = []
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        cells.append(line.split("|")[1].strip())
    return cells


def _workflow() -> dict:
    return yaml.safe_load(_WORKFLOW.read_text())


def _runs(job: dict) -> list:
    return [step.get("run", "") for step in job["steps"]]


def _go_string_constant(path: pathlib.Path, name: str) -> str:
    """The value of `name = "..."`, in a Go const block or as a one-line const."""
    match = re.search(rf'^\s*(?:const\s+)?{re.escape(name)}\s*=\s*"([^"]*)"', path.read_text(), re.MULTILINE)
    if match is None:
        raise AssertionError(f"{path.relative_to(_REPO_ROOT)} no longer declares {name}")
    return match.group(1)


class ScaleLaneWiringTest(unittest.TestCase):
    def setUp(self):
        self.script = _script_constants()

    def test_proxy_health_path_matches_handler(self):
        self.assertEqual(
            self.script["PROXY_HEALTHZ_PATH"],
            _go_string_constant(_PROXY_DIR / "handler.go", "HealthzPath"),
        )

    def test_proxy_audit_message_matches_audit_sink(self):
        self.assertEqual(
            self.script["PROXY_AUDIT_MESSAGE"],
            _go_string_constant(_PROXY_DIR / "audit.go", "auditMessage"),
        )

    def test_proxy_metric_families_match_metrics_go(self):
        metrics = _PROXY_DIR / "metrics.go"
        prefix = f'{_go_string_constant(metrics, "metricsNamespace")}_{_go_string_constant(metrics, "metricsSubsystem")}_'
        self.assertEqual(
            self.script["PROXY_REQUESTS_METRIC"],
            prefix + _go_string_constant(metrics, "requestsTotalName"),
        )
        self.assertEqual(
            self.script["PROXY_DURATION_METRIC"],
            prefix + _go_string_constant(metrics, "requestDurationSecondsName"),
        )

    def test_proxy_cluster_id_is_the_in_cluster_route(self):
        """The caller kubeconfig's /clusters/<id> prefix names the host-cluster route."""
        self.assertEqual(
            self.script["PROXY_CLUSTER_ID"],
            _go_string_constant(_PROXY_DIR / "policy.go", "InClusterID"),
        )

    def test_proxy_auth_mode_is_the_binarys_none_mode(self):
        """The lane runs an auth mode the binary already has, not a switch of its own."""
        self.assertEqual(self.script["PROXY_AUTH_MODE"], _go_string_constant(_PROXY_SERVER, "authModeNone"))

    def test_watcher_metric_families_are_registered(self):
        metrics = (_WATCHER_DIR / "metrics.go").read_text()
        for key in ("WATCHER_EVENTS_SEEN_METRIC", "WATCHER_CLUSTER_UP_METRIC"):
            with self.subTest(key=key):
                # gofmt aligns the field's value with its neighbours', so the whitespace is free.
                self.assertRegex(metrics, rf'Name:\s*"{re.escape(self.script[key])}"')

    def test_watcher_sync_line_is_still_logged(self):
        self.assertIn(self.script["WATCHER_SYNC_LINE"], (_WATCHER_DIR / "reload.go").read_text())

    def test_load_generator_knows_the_proxys_own_refusal(self):
        """kwok-load tells the proxy's 429 from the API server's by the prefix of the proxy's Status messages."""
        self.assertEqual(
            _go_string_constant(_LOAD_GENERATOR, "proxyMessagePrefix"),
            _go_string_constant(_PROXY_DIR / "policy.go", "messagePrefix"),
        )
        # The shared cap's refusal still opens with that prefix.
        self.assertRegex((_PROXY_DIR / "handler.go").read_text(), r'throttledMessage\s*=\s*messagePrefix \+ "')

    def test_dispatch_choices_are_the_profile_files(self):
        """A profile file without a dispatch option is silently undispatchable, and the reverse fails late."""
        workflow = yaml.safe_load(_WORKFLOW.read_text())
        # PyYAML reads the bare `on:` key as the boolean True.
        triggers = workflow.get("on", workflow.get(True))
        options = triggers["workflow_dispatch"]["inputs"]["profile"]["options"]
        stems = sorted(path.stem for path in (_LANE / "profiles").glob("*.json"))
        self.assertEqual(sorted(options), stems)


class SaturationWiringTest(unittest.TestCase):
    def setUp(self):
        self.script = _all_constants(_SATURATION)
        self.baseline = _all_constants(_BASELINE)

    def test_setup_repeated_from_the_baseline_has_not_drifted(self):
        for name in _SHARED_WITH_BASELINE:
            with self.subTest(name=name):
                self.assertEqual(self.script[name], self.baseline[name])

    def test_reads_are_one_page_of_each_collection(self):
        """One invocation is one request: a core collection path, at the page size the CLI reads at."""
        text = _SATURATION.read_text()
        paths = {m.group("name"): m.group("path") for m in _READ_PATH.finditer(text)}
        self.assertEqual(sorted(paths), sorted(self.script["READ_NAMES"].split()))
        for name, path in paths.items():
            with self.subTest(name=name):
                self.assertEqual(path, f"/api/v1/{name}")
        self.assertEqual(self.script["PAGE_LIMIT"], self.baseline["LIST_CHUNK_SIZE"])
        self.assertIn('get --raw "$(read_path "$read_name" "$index")"', text)

    def test_slot_metric_families_match_metrics_go(self):
        metrics = _PROXY_DIR / "metrics.go"
        prefix = f'{_go_string_constant(metrics, "metricsNamespace")}_{_go_string_constant(metrics, "metricsSubsystem")}_'
        for key, go_name in (
            ("PROXY_SLOTS_IN_USE_METRIC", "inFlightSlotsInUseName"),
            ("PROXY_SLOTS_CAPACITY_METRIC", "inFlightSlotsCapacityName"),
            ("PROXY_SLOTS_REFUSED_METRIC", "inFlightSlotsRefusedName"),
        ):
            with self.subTest(key=key):
                self.assertEqual(self.script[key], prefix + _go_string_constant(metrics, go_name))
        self.assertEqual(self.script["PROXY_OUTCOME_LABEL"], _go_string_constant(metrics, "labelOutcome"))

    def test_throttled_outcome_is_the_one_the_proxy_counts(self):
        self.assertRegex(
            (_PROXY_DIR / "audit.go").read_text(),
            rf'OutcomeThrottled Outcome = "{re.escape(self.script["PROXY_OUTCOME_THROTTLED"])}"',
        )

    def test_cap_flag_and_its_default_are_the_binarys(self):
        server = _PROXY_SERVER.read_text()
        self.assertIn(f'"{self.script["PROXY_MAX_IN_FLIGHT_FLAG"]}"', server)
        self.assertEqual(int(self.script["DEFAULT_MAX_IN_FLIGHT"]), _go_int_constant(_PROXY_SERVER, "defaultMaxInFlight"))

    def test_both_sweeps_start_at_the_default_cap(self):
        """The shipped configuration is every run's first rows, whatever the candidates are."""
        for key in ("SMALL_CAPS", "FULL_CAPS"):
            with self.subTest(key=key):
                self.assertEqual(self.script[key].split()[0], "$DEFAULT_MAX_IN_FLIGHT")

    def test_throttled_stderr_pattern_matches_what_the_cli_prints(self):
        """Both wordings of an exhausted 429: the proxy's own message and the Status reason."""
        pattern = re.compile(self.script["THROTTLED_STDERR_PATTERN"], re.IGNORECASE)
        handler = (_PROXY_DIR / "handler.go").read_text()
        message = re.search(r'throttledMessage\s*=\s*messagePrefix \+ "([^"]*)"', handler)
        self.assertIsNotNone(message, "handler.go no longer declares throttledMessage as messagePrefix + a literal")
        self.assertRegex(message.group(1), pattern)
        self.assertIn("writeStatus(w, http.StatusTooManyRequests, metav1.StatusReasonTooManyRequests, message)", handler)
        self.assertRegex("Error from server (TooManyRequests): " + message.group(1), pattern)
        self.assertNotRegex("Unable to connect to the server: EOF", pattern)

    def test_memory_limit_and_gomemlimit_share_are_the_operators(self):
        limit = _go_string_constant(_KUBE_PROXY_MANIFESTS, "kubeProxyMemoryLimit")
        number, suffix = re.fullmatch(r"(\d+)([A-Za-z]+)", limit).groups()
        self.assertEqual(int(self.script["PROXY_MEMORY_LIMIT_BYTES"]), int(number) * _QUANTITY_SUFFIXES[suffix])
        self.assertEqual(
            int(self.script["GOMEMLIMIT_PERCENT"]),
            _go_int_constant(_KUBE_PROXY_MANIFESTS, "kubeProxyGoMemLimitPercent"),
        )

    def test_timeout_kill_is_cut_off_not_a_failure(self):
        """`timeout -k` exits 137 when SIGTERM was not enough; that read was cut off like a 124."""
        text = _SATURATION.read_text()
        self.assertEqual(self.script["TIMEOUT_EXIT"], "124")
        self.assertEqual(self.script["TIMEOUT_KILLED_EXIT"], "137")
        self.assertIn('[ "$rc" -eq "$TIMEOUT_EXIT" ] || [ "$rc" -eq "$TIMEOUT_KILLED_EXIT" ]', text)

    def test_classifier_is_what_a_caller_writes_down(self):
        """The table below is only about the sweep if every read goes through the function, flags derived as here."""
        text = _SATURATION.read_text()
        loop = re.search(r"^caller_loop\(\) \{\n(.*?)^\}\n", text, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(loop)
        # One block, in this order: the flags are reset for every read, set
        # only for a read that failed, and handed over as they are.
        self.assertIn(_CALLER_READ_BLOCK, loop.group(1))
        self.assertIn('printf \'%s %s %s\\n\' "$read_name" "$rc" "$READ_CLASS" >>"$results"', loop.group(1))
        for name in ("stopping", "proxy_alive"):
            with self.subTest(name=name):
                self.assertEqual(loop.group(1).count(f"{name}="), 2)
        # The exit code is set in two places only: the reset and the read's own.
        self.assertEqual(len(re.findall(r"\brc=", loop.group(1))), 2)
        self.assertEqual(text.count("classify_read \""), 1)

    def test_classifier_gives_each_read_its_class(self):
        """Success first, then cut off whatever stderr says, then the 429 wording, then a failure."""
        text = _SATURATION.read_text()
        cases = (
            # exit code, cell stopping, proxy alive, stderr, class
            (0, False, True, "", "ok"),
            (0, True, False, "", "ok"),
            (1, False, True, _THROTTLED_STDERR, "throttled_after_retries"),
            (1, False, True, "error: Too Many Requests", "throttled_after_retries"),
            (1, False, True, "Unable to connect to the server: EOF", "failed"),
            (1, False, True, "", "failed"),
            (2, False, True, "error: unknown flag", "failed"),
            (124, False, True, "", "cut_off"),
            (137, False, True, "", "cut_off"),
            (124, False, True, _THROTTLED_STDERR, "cut_off"),
            (1, True, True, _THROTTLED_STDERR, "cut_off"),
            (1, True, True, "", "cut_off"),
            (1, False, False, "dial tcp 127.0.0.1:18443: connect: connection refused", "cut_off"),
            (1, False, False, _THROTTLED_STDERR, "cut_off"),
        )
        for rc, stopping, proxy_alive, stderr, expected in cases:
            with self.subTest(rc=rc, stopping=stopping, proxy_alive=proxy_alive, stderr=stderr):
                self.assertEqual(_classify(text, self.script, rc, stopping, proxy_alive, stderr), expected)

    def test_each_row_is_on_disk_before_the_next_cell(self):
        """A sweep that stops half way keeps its finished cells: rows are appended, and the record reads the file."""
        text = _SATURATION.read_text()
        self.assertEqual(self.script["ROWS_FILE_SUFFIX"], "-rows.jsonl")
        self.assertIn('append_row() { printf \'%s\\n\' "$1" >>"$ROWS_FILE"; }', text)
        for function in ("run_cell", "skip_cell"):
            with self.subTest(function=function):
                body = re.search(rf"^{function}\(\) \{{\n(.*?)^\}}\n", text, re.MULTILINE | re.DOTALL)
                self.assertIsNotNone(body)
                self.assertIn('  append_row "$row"\n', body.group(1))
        self.assertIn('--rawfile rows_text "$ROWS_FILE"', text)
        self.assertNotIn("ROWS_JSON", text)
        # A cell with its row is no longer the running cell, before anything else can be interrupted.
        self.assertIn('  append_row "$row"\n  # The cell has its row: from here it is not the cell that was running.\n  RUNNING_CELL=""\n', text)
        # The exit trap writes the record before it waits on any process.
        cleanup = re.search(r"^cleanup\(\) \{\n(.*?)^\}\n", text, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(cleanup)
        self.assertLess(cleanup.group(1).index("record_at_exit"), cleanup.group(1).index("signal_callers"))
        self.assertIn("\ntrap cleanup EXIT\n", text)

    def test_no_stop_waits_on_a_process_without_a_kill(self):
        """The one `wait` on the proxy is stop_process's, after a wait that is counted and short, and its SIGKILL.

        `stop_process` is read and its loop timed for every call: the passes
        its grace allows, each as long as the loop's sleeps. An uncounted
        loop, a line that cannot be timed, a grace over the ceiling, or a
        call this file cannot read fails. The ceiling is set by where the
        call is, not by what it passes. In `cleanup` the waits of all its
        stops together are held to the exit trap's. A stop in a loop, or in
        another function `cleanup` reaches, cannot be summed, so `cleanup`
        may hold no loop at all (no `do` or `done` as a word, a quoted one
        included) and no such stop. Anywhere else each is held to a cell's.
        That `cleanup` is the one exit trap, among the traps listed, is a
        wiring pin.
        """
        text = _SATURATION.read_text()
        self.assertEqual(text.count('wait "$PROXY_PID"'), 0)
        code = _code(text)
        self.assertEqual([line.strip() for line in _TRAP_LINE.findall(code)], list(_TRAPS))
        trap_start, trap_end = _function_spans(code)[_EXIT_TRAP_FUNCTION]
        exit_spans = _exit_trap_spans(code)
        calls = list(_STOP_CALL.finditer(code))
        self.assertGreater(len(calls), 0)
        self.assertEqual(len(calls), code.count(_STOP_FUNCTION) - 1, "a use of stop_process that is not a call this file can read")
        exit_seconds = []
        for found in calls:
            arguments = found.group("arguments")
            on_exit = any(start <= found.start() < end for start, end in exit_spans)
            with self.subTest(call=arguments, in_exit_trap=on_exit):
                call = _STOP_CALL_ARGUMENTS.fullmatch(arguments)
                self.assertIsNotNone(call, "a stop_process call this file cannot read")
                seconds = _stop_wait_seconds(text, self.script, call.group("grace"))
                self.assertGreater(seconds, 0)
                if not on_exit:
                    self.assertLessEqual(seconds, _CELL_STOP_CEILING_SECONDS)
                    continue
                self.assertTrue(
                    trap_start <= found.start() < trap_end,
                    "a stop in a function the exit trap reaches cannot be summed: make it in cleanup itself",
                )
                before = code[trap_start : found.start()]
                self.assertEqual(before.rsplit("\n", 1)[-1].strip(), "", "a stop in cleanup that is not a line of its own")
                self.assertEqual(
                    _LOOP_WORD.findall(code[trap_start:trap_end]),
                    [],
                    "cleanup holds a loop, so its stops cannot be summed: loop in a function that makes no stop",
                )
                exit_seconds.append(seconds)
        # The exit trap stops the proxy itself, and all its stops fit in what a cancelled job has left.
        self.assertGreater(len(exit_seconds), 0)
        self.assertLessEqual(sum(exit_seconds), _EXIT_STOP_CEILING_SECONDS, "the exit trap's stops together wait too long")

    def test_record_is_owed_from_before_the_first_cell_until_it_is_in_place(self):
        """A wiring pin, of text and order, not of a cancelled run: where the owed flag is raised and where it is dropped.

        Raised once, after the rows file exists and before the calibration and
        the first cell. Dropped in three places only: once the record has been
        moved to its name, by the exit trap as it takes the debt over, and
        where the last step reports its own failure.
        """
        text = _SATURATION.read_text()
        raised = '\n: >"$ROWS_FILE"\nRECORD_OWED=true\n'
        self.assertEqual(text.count("RECORD_OWED=true"), 1)
        self.assertIn(raised, text)
        for first_use in ('\nrun_calibration "${CAP_LIST[0]}"\n', '\n    run_cell "$cap" "$callers"\n'):
            with self.subTest(first_use=first_use):
                self.assertLess(text.index(raised), text.index(first_use))
        self.assertIn(
            '  mv "$RESULT_FILE$PARTIAL_SUFFIX" "$RESULT_FILE" || return 1\n  RECORD_OWED=false\n  TABLE_OWED=true\n',
            _function_body(text, "build_record"),
        )
        self.assertIn(
            '  if [ "$RECORD_OWED" = true ]; then\n    RECORD_OWED=false\n    record_at_exit "$exit_code" || true\n',
            _function_body(text, "cleanup"),
        )
        self.assertIn('\nif ! record_sweep ""; then\n  RECORD_OWED=false\n  die ', text)
        # Those three and the declaration.
        self.assertIn("\nRECORD_OWED=false\nTABLE_OWED=false\nbuild_record() {\n", text)
        self.assertEqual(text.count("RECORD_OWED=false"), 4)

    def test_a_signal_ends_the_script_through_the_exit_trap(self):
        """A wiring pin, of text and order: SIGINT and SIGTERM are trapped to an exit, and no second signal cuts it short."""
        text = _SATURATION.read_text()
        self.assertEqual(_function_body(text, "on_signal"), "  trap '' INT TERM\n  STOP_SIGNAL=\"$1\"\n  exit \"$2\"\n")
        self.assertTrue(_function_body(text, "cleanup").startswith("  local exit_code=$?\n  trap '' INT TERM\n"))
        for name, number in (("INT", signal.SIGINT), ("TERM", signal.SIGTERM)):
            with self.subTest(signal=name):
                trap = f"\ntrap 'on_signal \"$SIGNAL_{name}\" \"$SIG{name}_EXIT\"' {name}\n"
                self.assertIn(trap, text)
                # In place before the record is owed, so before any cell.
                self.assertLess(text.index(trap), text.index("\nRECORD_OWED=true\n"))
                self.assertEqual(self.script[f"SIGNAL_{name}"], f"SIG{name}")
                self.assertEqual(int(self.script[f"SIG{name}_EXIT"]), _SIGNAL_EXIT_BASE + number)

    def test_rows_file_is_read_past_a_line_that_is_not_a_row(self):
        """The jq program that reads the rows file is evaluated here on a file with a row cut short.

        Its filters are read out of the script and applied in Python to lines
        on which jq's `fromjson` and `json.loads` agree; a filter this file
        does not know fails the test, and so does a `fromjson` without its
        `?`, which fails the whole program on the cut row. jq never runs. That
        both readers of the file use this program, and how the dropped lines
        are counted, are wiring pins.
        """
        text = _SATURATION.read_text()
        program = _ROWS_PARSE_PROGRAM.search(text)
        self.assertIsNotNone(program, "saturation.sh no longer declares ROWS_PARSE_JQ in single quotes")
        bound = _rows_parse(program.group("program"), _ROWS_FILE_TEXT)
        self.assertEqual(len(bound["lines"]), _ROWS_FILE_LINES)
        self.assertEqual(bound["rows"], _ROWS_FILE_ROWS)
        self.assertEqual(text.count("$ROWS_PARSE_JQ"), 2)
        self.assertIn('    "\\$rows_text | $ROWS_PARSE_JQ | "\'{\n', text)
        self.assertIn('readable="$(jq -R -s -r "$ROWS_PARSE_JQ"\' | $rows | length\' "$ROWS_FILE")" || return 1\n', text)
        self.assertIn("rows_dropped: (($lines | length) - ($rows | length))", text)
        self.assertEqual(text.count("fromjson"), 1)

    def test_rss_growth_column_has_one_name(self):
        """A wiring pin: the column's constant is what both tables' headers print and what the README's table explains.

        The README explains every column of either caller's table, and no other.
        """
        text = _SATURATION.read_text()
        summary = _function_body(text, "write_summary")
        self.assertIn('--arg column "$RSS_GROWTH_COLUMN"', summary)
        headers = [header.group("header") for header in _TABLE_HEADER.finditer(summary)]
        self.assertEqual(len(headers), 2, "write_summary no longer prints one header row per caller, each as one string")
        columns = []
        for header in headers:
            cells = _header_columns(header)
            self.assertEqual(cells.count(_COLUMN_PLACEHOLDER), 1)
            cells[cells.index(_COLUMN_PLACEHOLDER)] = self.script["RSS_GROWTH_COLUMN"]
            columns.extend(cell for cell in cells if cell not in columns)
        # The line under the table names the column the same way, and nothing spells the name out again.
        self.assertIn(f'    "`{_COLUMN_PLACEHOLDER}` is the peak RSS less ', summary)
        self.assertEqual(text.count(self.script["RSS_GROWTH_COLUMN"]), 1)
        explained = []
        for cell in _readme_column_cells():
            explained.extend([cell] if cell in columns else cell.split(_README_CELL_JOIN))
        self.assertIn(self.script["RSS_GROWTH_COLUMN"], explained)
        self.assertEqual(sorted(explained), sorted(columns))

    def test_every_curl_and_every_cli_call_through_the_proxy_has_a_bound(self):
        """A wiring pin: every `curl` has a short `--max-time`; every `kubectl` through the proxy, and the generator, a `timeout`.

        A trap runs once the foreground command returns, so one that never
        does holds the record. This holds the flags and what they are set
        to, not a cancelled run, and not the script's other waits. Every
        place the code holds the word `kubectl` is found. A listed mention
        that runs nothing is left out. One that starts as a listed call to
        the cluster itself and names no other target after that start is
        left alone, and so is a call of `kc_admin`; each has no bound, so
        each must stand at the top level of the script, in no function,
        above the line that makes the record owed: where a line is in the
        file says when it runs only outside a function. The one inside
        `kc_admin` itself is the exception. Every other one, however it
        names the proxy, must be the command of a `timeout` read here.
        The generator is run through a variable, so the variable is what is
        counted: every place the code holds `$GENERATOR_BIN` is a listed
        mention, or the command of a `timeout` in `run_generator`; and every
        place it holds the generator's name, `GENERATOR_BINARY` or the
        literal, is a listed mention that runs nothing.
        """
        text = _code(_SATURATION.read_text())
        caller_start, caller_end = _function_spans(text)[_CALLER_FUNCTION]
        generator_start, generator_end = _function_spans(text)[_GENERATOR_FUNCTION]
        timeouts = list(_TIMEOUT_CALL.finditer(text))
        self.assertEqual(len(timeouts), text.count(_TIMEOUT_USE), "a `timeout` this file cannot read")
        for call in timeouts:
            with self.subTest(timeout=call.group(0)):
                # A caller's read ends by the cell's kill time; a read made once, within a cell's length;
                # the generator, whose run is a cell's length, within that and the grace.
                if caller_start <= call.start() < caller_end:
                    expected = _CALLER_TIMEOUT_DURATION
                elif generator_start <= call.start() < generator_end:
                    expected = _GENERATOR_TIMEOUT_DURATION
                else:
                    expected = _CELL_TIMEOUT_DURATION
                self.assertEqual(call.group("duration"), expected)
                kill_after = int(self.script[call.group("kill_after")])
                self.assertGreater(kill_after, 0)
                self.assertLessEqual(kill_after, _KILL_AFTER_CEILING_SECONDS)
        named = text
        for mention in _KUBECTL_NAMED:
            with self.subTest(mention=mention):
                self.assertIn(mention, text, "a mention the script no longer makes; drop it from _KUBECTL_NAMED")
            named = named.replace(mention, " " * len(mention))
        named = _CURL_NEEDED.sub(lambda need: " " * len(need.group(0)), named)
        uses = [use.start() for use in re.finditer(_KUBECTL, named)]
        for form in _KUBECTL_DIRECT:
            with self.subTest(direct=form):
                self.assertTrue(
                    any(text.startswith(form, at) for at in uses), "a call the script no longer makes; drop it from _KUBECTL_DIRECT"
                )
        direct = [
            at
            for at in uses
            for form in _KUBECTL_DIRECT
            if text.startswith(form, at) and not _KUBECTL_RETARGET.search(_command_rest(text, at + len(form)))
        ]
        through_proxy = [at for at in uses if at not in direct]
        self.assertGreater(len(through_proxy), 0)
        bounded = [call.start("command") for call in timeouts]
        for at in through_proxy:
            with self.subTest(kubectl=_command_rest(text, text.rindex("\n", 0, at) + 1).strip()):
                self.assertIn(at, bounded, _KUBECTL_UNREAD)
        self.assertEqual(len(through_proxy), len([at for at in bounded if at in through_proxy]))
        # The hot path: a caller's read is one of them.
        self.assertEqual(len([at for at in through_proxy if caller_start <= at < caller_end]), 1)
        # The generator goes through the proxy too, by a variable: every place the code holds it is a
        # listed mention that runs nothing, its one assignment, or the command of a `timeout` read above.
        unnamed = text
        for mention in _GENERATOR_BIN_NAMED:
            with self.subTest(mention=mention):
                self.assertEqual(text.count(mention), 1, "a mention the script no longer makes once; fix _GENERATOR_BIN_NAMED")
            unnamed = unnamed.replace(mention, " " * len(mention))
        generator_uses = [use.start() for use in _GENERATOR_BIN_USE.finditer(unnamed)]
        commands = [call for call in timeouts if call.group("command") == _GENERATOR_COMMAND]
        self.assertEqual(
            sorted(generator_uses),
            sorted(call.start("command") + 1 for call in commands),
            "a use of the generator's binary that is not the command of a `timeout -k` this file can read",
        )
        self.assertEqual(len(re.findall(r"(?<![\w$])GENERATOR_BIN=", text)), 1)
        # Its name, by which it could be run without the variable: every place the code holds it is listed.
        unnamed = text
        for mention in _GENERATOR_NAME_MENTIONS:
            with self.subTest(mention=mention.strip()):
                self.assertEqual(text.count(mention), 1, "a mention the script no longer makes once; fix _GENERATOR_NAME_MENTIONS")
            unnamed = unnamed.replace(mention, " " * len(mention))
        self.assertEqual(
            [_command_rest(unnamed, unnamed.rindex("\n", 0, use.start()) + 1).strip() for use in _GENERATOR_NAME.finditer(unnamed)],
            [],
            "the generator's name where this file cannot say it runs nothing: list the mention, or run $GENERATOR_BIN under a `timeout -k`",
        )
        self.assertEqual(len(commands), 1)
        self.assertTrue(generator_start <= commands[0].start() < generator_end)
        self.assertEqual(
            sorted(call.group("command") for call in timeouts),
            sorted([_GENERATOR_COMMAND] + [_KUBECTL] * len(through_proxy)),
            "a `timeout` whose command is neither the CLI nor the generator",
        )
        # The calls left alone go where the script's one kubeconfig and context of the cluster point, in setup.
        for name in _DIRECT_VARIABLES:
            with self.subTest(assigned=name):
                self.assertEqual(len(re.findall(rf"(?<!\w){name}=", text)), 1)
        wrapped = [call.start() for call in re.finditer(_DIRECT_WRAPPER_CALL, text)]
        self.assertEqual(len(wrapped), text.count(_DIRECT_WRAPPER) - 1, "a use of kc_admin that is not its definition or a call")
        for at in wrapped:
            with self.subTest(kc_admin=_command_rest(text, at)):
                self.assertIsNone(_KUBECTL_RETARGET.search(_command_rest(text, at)), "kc_admin handed another target")
        # A function is defined above that line and may run below it, so only a line in no function is placed by its offset.
        owed = text.index("\nRECORD_OWED=true\n")
        spans = _function_spans(text)
        wrapper_start, wrapper_end = spans[_DIRECT_WRAPPER]
        in_wrapper = [at for at in direct if wrapper_start <= at < wrapper_end]
        self.assertEqual(len(in_wrapper), 1, "kc_admin is no longer one direct call")
        for at in direct + wrapped:
            if at in in_wrapper:
                continue
            with self.subTest(unbounded=_command_rest(text, at)):
                self.assertTrue(
                    at < owed and not any(start <= at < end for start, end in spans.values()),
                    "a call to the cluster itself has no bound: move it to top-level setup before the record is owed, or bound it",
                )

        bounds = list(_CURL_BOUND.finditer(text))
        self.assertGreater(len(bounds), 0)
        self.assertEqual(
            len(bounds),
            len(_CURL_USE.findall(_CURL_NEEDED.sub("", text))),
            "a curl this file cannot read, or one without --max-time from a constant straight after its flags",
        )
        for bound in bounds:
            with self.subTest(curl=bound.group(0)):
                seconds = int(self.script[bound.group("constant")])
                # curl reads --max-time 0 as no limit.
                self.assertGreater(seconds, 0)
                self.assertLessEqual(seconds, _CURL_CEILING_SECONDS)

    def test_a_callers_timeout_runs_to_the_cells_kill_time(self):
        """A wiring pin: the two operands of a caller's `timeout` length are made by these lines and no others.

        The kill time is worked out once a cell from its start, its length
        and the grace, and handed to the caller as it is; the caller reads
        the time straight before each read, and returns once the deadline
        has passed, so the length is positive. Text and order only: nothing
        here runs a caller.
        """
        text = _code(_SATURATION.read_text())
        spans = _function_spans(text)
        cell = text[slice(*spans["run_cell"])]
        caller = text[slice(*spans[_CALLER_FUNCTION])]
        self.assertIn(_CLOCK, text)
        self.assertIn(_CELL_KILL_TIME, cell)
        self.assertIn(_CALLER_START, cell)
        self.assertEqual(text.count(_CALLER_CALL), 1)
        self.assertLess(cell.index(_CELL_KILL_TIME), cell.index(_CALLER_START))
        self.assertIn(_CALLER_LOCALS, caller)
        for name, times in _ASSIGNMENTS.items():
            with self.subTest(assigned=name):
                self.assertEqual(len(re.findall(rf"(?<!\w){name}=", text)), times)
        # The time is read once a pass, and the read follows it at once.
        self.assertIn(_CALLER_READ_LEAD + _CALLER_READ_BLOCK, caller)
        self.assertEqual(len(re.findall(r"(?<!\w)now=", caller)), 1)

    def test_readme_gives_the_readiness_wait_as_the_script_makes_it(self):
        """A wiring pin: the README and the script's own message count the loop's health probes and the one after it.

        The loop is read line by line and must be one probe, the test that
        the proxy still runs and one sleep of a second, so a pass makes one
        probe and the probes are a second apart; a probe after the loop must
        be a line of the one form counted. The message prints the loop's
        constant plus that count as written, and the README gives its value.
        """
        self.assertEqual(self.script["POLL_SECONDS"], "1")
        body = _function_body(_code(_SATURATION.read_text()), _HEALTH_WAIT_FUNCTION)
        wait = _HEALTH_WAIT.fullmatch(body[body.index("  for ") :])
        self.assertIsNotNone(wait, "wait_proxy_healthy is no longer one counted loop and what follows it")
        self.assertEqual(wait.group("loop").splitlines(), _HEALTH_LOOP, "the readiness loop holds a line this file cannot read")
        after = wait.group("after").splitlines().count(_HEALTH_PROBE_AFTER)
        self.assertEqual(body.count("curl "), 1 + after, "a probe of another form than the ones counted here")
        message = _HEALTH_MESSAGE_COUNT.findall(wait.group("after"))
        self.assertEqual(
            message,
            [(wait.group("passes"), str(after))],
            "the message's count is not the loop's constant plus the probes made after the loop",
        )
        sentence = _README_PROBES.format(
            probes=int(self.script[wait.group("passes")]) + after, probe=self.script["HEALTH_PROBE_TIMEOUT_SECONDS"]
        )
        self.assertIn(sentence, " ".join(_README.read_text().split()))

    def test_job_summary_gets_the_table_once(self):
        """A wiring pin: the append is marked as started before it is made, and is skipped when already marked."""
        text = _SATURATION.read_text()
        self.assertIn(
            '  mv "$TABLE_FILE$PARTIAL_SUFFIX" "$TABLE_FILE" || return 1\n'
            '  if [ -n "${GITHUB_STEP_SUMMARY:-}" ] && [ "$SUMMARY_APPEND_STARTED" = false ]; then\n'
            "    SUMMARY_APPEND_STARTED=true\n"
            "    printf '%s\\n' \"$summary\" >>\"$GITHUB_STEP_SUMMARY\" || return 1\n"
            "  fi\n"
            "  TABLE_OWED=false\n",
            _function_body(text, "write_summary"),
        )
        self.assertEqual(text.count('>>"$GITHUB_STEP_SUMMARY"'), 1)
        self.assertEqual(text.count("SUMMARY_APPEND_STARTED=false"), 1)
        self.assertEqual(text.count("SUMMARY_APPEND_STARTED=true"), 1)

    def test_record_is_built_from_the_arrays_and_moved_into_place(self):
        """A list with a tab or a doubled space must not fail the record after the sweep, nor empty it."""
        text = _SATURATION.read_text()
        for raw in ('--arg caps "$CAPS"', '--arg callers "$CALLERS"', "}' >\"$RESULT_FILE\"\n"):
            with self.subTest(raw=raw):
                self.assertNotIn(raw, text)
        self.assertIn('--argjson caps "$CAPS_JSON" --argjson callers "$CALLERS_JSON"', text)
        self.assertIn('CAPS_JSON="$(printf \'%s\\n\' "${CAP_LIST[@]}" | jq -s -c .)"', text)
        self.assertIn('CALLERS_JSON="$(printf \'%s\\n\' "${CALLER_LIST[@]}" | jq -s -c .)"', text)
        for name in ("RESULT_FILE", "TABLE_FILE"):
            with self.subTest(name=name):
                self.assertIn(f'mv "${name}$PARTIAL_SUFFIX" "${name}"', text)

    def test_generator_is_called_with_flags_it_has(self):
        """The generator's command line, flag by flag, against the flags main.go registers.

        Evaluated: every `--flag` in `run_generator` is one the generator
        registers, read from main.go, so a renamed flag fails here and not
        as exit code 2 in the first cell. A wiring pin for the rest: the
        lines that build the command line, verbatim; that its run is a
        cell's length; that it sends no token while the proxy runs the auth
        mode that reads none; and the exit codes the script tells apart.
        """
        text = _code(_SATURATION.read_text())
        body = _function_body(text, _GENERATOR_FUNCTION)
        registered = _go_flags(_GENERATOR_MAIN)
        used = [use.group("flag") for use in _FLAG_USE.finditer(body)]
        for flag in used:
            with self.subTest(flag=flag):
                self.assertIn(flag, registered)
        self.assertEqual(sorted(used), sorted(_GENERATOR_FLAGS))
        self.assertIn(_GENERATOR_ARGUMENTS, body)
        self.assertIn(_GENERATOR_CALL, body)
        # The arguments are built once, in those lines, and handed over whole and quoted.
        self.assertEqual(body.count("arguments"), 4)
        # No token: the proxy is started in the mode that reads none. A proxy that authenticates needs one here.
        self.assertNotIn(_GENERATOR_TOKEN_FLAG, used)
        self.assertIn(_GENERATOR_TOKEN_FLAG, registered)
        self.assertEqual(self.script["PROXY_AUTH_MODE"], _go_string_constant(_PROXY_SERVER, "authModeNone"))
        self.assertEqual(int(self.script["GENERATOR_FAILURE_EXIT"]), _go_int_constant(_GENERATOR_MAIN, "exitFailure"))
        self.assertEqual(int(self.script["GENERATOR_USAGE_EXIT"]), _go_int_constant(_GENERATOR_MAIN, "exitUsage"))
        self.assertEqual(self.script["GENERATOR_BINARY"], _go_string_constant(_GENERATOR_MAIN, "programName"))
        package = _GENERATOR_DIR.relative_to(_REPO_ROOT / "k8s-operator").as_posix()
        self.assertEqual(self.script["GENERATOR_PACKAGE"], f"./{package}/")
        self.assertIn('\nreadonly GENERATOR_MODULE_DIR="$REPO_ROOT/k8s-operator"\n', text)

    def test_generator_reads_what_the_cli_callers_read(self):
        """Worker i's requests are caller i's: the same base URL, the same pages in order, the same distinct query.

        The lines that make a request are a wiring pin: one `page_path` for
        both callers, `read_path` adding the selector and the caller's index,
        the generator handed the prefix alone, and one base URL for the
        kubeconfig's server and for `--base-url`. From those the two
        requests are worked out here for one index, the generator's as
        `targetURL` in load.go joins it, and compared; neither is sent.
        """
        text = _code(_SATURATION.read_text())
        self.assertIn(_PAGE_PATH, text)
        self.assertEqual(_function_body(text, "read_path"), _READ_PATH_BODY)
        self.assertIn(_GENERATOR_ARGUMENTS, _function_body(text, _GENERATOR_FUNCTION))
        self.assertIn(_BASE_URL, text)
        self.assertIn(_KUBECONFIG_SERVER, text)
        self.assertEqual(len(re.findall(r"(?<![\w$])PROXY_BASE_URL=", text)), 1)
        self.assertEqual(
            self.script["PROXY_CLUSTER_ROUTE_PREFIX"], f'/{_go_string_constant(_PROXY_DIR / "policy.go", "clustersSegment")}/'
        )
        prefix = self.script["DISTINCT_SELECTOR_PREFIX"]
        paths = {m.group("name"): m.group("path") for m in _READ_PATH.finditer(text)}
        index = 7
        for name in self.script["READ_NAMES"].split():
            with self.subTest(read=name):
                page = f'{paths[name]}?limit={self.script["PAGE_LIMIT"]}'
                cli = f"{page}&{prefix}{index}"
                # load.go: `&` when the path already has a query, then the distinct query, then the index.
                generator = page + (_QUERY_NEXT if _QUERY_FIRST in page else _QUERY_FIRST) + prefix + str(index)
                self.assertEqual(generator, cli)
                # What kwok-load refuses with exit code 2: a path that does not start with `/`, a fragment.
                self.assertTrue(page.startswith("/"))
                self.assertNotIn(_FRAGMENT, generator)
        self.assertIn('target + separator + c.distinctQuery + strconv.Itoa(workerIndex)', _LOAD_GENERATOR.read_text())

    def test_generator_is_one_of_the_callers_the_cell_and_the_exit_trap_stop(self):
        """A wiring pin: the generator runs in the background as a caller does, and its pid joins the callers'.

        So what watches, stops and reaps a cell's callers, and the exit
        trap's two signals, reach it with no line of their own. Text and
        order only: nothing here stops a generator.
        """
        text = _code(_SATURATION.read_text())
        cell = _function_body(text, "run_cell")
        self.assertIn(_GENERATOR_START, cell)
        self.assertEqual(text.count(_GENERATOR_START_CALL), 1)
        self.assertLess(cell.index(_CELL_KILL_TIME), cell.index(_GENERATOR_START))
        self.assertIn(_EXIT_TRAP_SIGNALS, _function_body(text, _EXIT_TRAP_FUNCTION))
        self.assertEqual(text.count("CALLER_PIDS=()"), 3)

    def test_generators_exit_code_and_result_decide_the_row(self):
        """A wiring pin, of text and order: what `generator_result` does with an exit code and a result.

        A refused command line ends the sweep before anything else is
        looked at. A result is a row whatever the exit code, so the branch
        that has one is held whole and ends nothing: exit code 1 with a result
        is a cell in which nothing was answered 2xx. No result is a row only for a
        generator something ended. The capture is read by a jq program that
        gives null for anything but one object, and a jq that fails gives
        null too. jq never runs here.
        """
        body = _function_body(_code(_SATURATION.read_text()), _GENERATOR_RESULT_FUNCTION)
        at = -1
        for step in _GENERATOR_RESULT_ORDER:
            with self.subTest(step=step):
                self.assertEqual(body.count(step), 1)
                self.assertGreater(body.index(step), at)
                at = body.index(step)
        self.assertEqual(body.count(_GENERATOR_HAS_RESULT), 1)
        self.assertEqual(body.index(_GENERATOR_HAS_RESULT), body.index(_GENERATOR_RESULT_ORDER[1]))
        self.assertEqual(
            body.index(_GENERATOR_HAS_RESULT) + len(_GENERATOR_HAS_RESULT),
            body.index(_GENERATOR_RESULT_ORDER[3]) + len("  elif "),
        )
        self.assertEqual(body.count("die "), 2)
        self.assertIn(_GENERATOR_CAPTURE, body)
        self.assertLess(body.index(_GENERATOR_CAPTURE), body.index(_GENERATOR_RESULT_ORDER[0]))
        self.assertIn(
            "\nreadonly GENERATOR_RESULT_JQ='if length == 1 and (.[0] | type) == \"object\" then .[0] else null end'\n",
            _SATURATION.read_text(),
        )

    def test_row_carries_the_generators_result_whole_and_the_table_reads_keys_it_has(self):
        """Every key the script reads from a row's generator object is one the generator prints.

        Evaluated: each `.generator.result.<path>` in the script's code is
        walked through the JSON tags of the structs kwok-load prints, read
        from load.go and histogram.go, so a renamed key fails here. A wiring
        pin: the row holds the result as jq parsed it, whole, beside the
        exit code and the log, in place of the CLI's counts and never with
        them; and every place the code reads the object is one of those.
        """
        text = _code(_SATURATION.read_text())
        self.assertEqual(text.count(_GENERATOR_ROW_WRITE), 1)
        self.assertIn(
            "    } + (if $caller == $generator_caller\n      " + _GENERATOR_ROW_WRITE
            + "      else {kubectl: ($kubectl + {other_failure_sample: $failure_sample})} end) + {\n",
            _function_body(text, "run_cell"),
        )
        self.assertIn('--argjson generator "$GENERATOR_JSON"', text)
        summary = _function_body(text, "write_summary")
        headers = [header.group("header") for header in _TABLE_HEADER.finditer(summary)]
        rows = [row.group("row") for row in _TABLE_ROW.finditer(summary)]
        self.assertEqual((len(headers), len(rows)), (2, 3))
        columns = _header_columns(headers[0])
        cells = _row_cells(rows[1])
        self.assertEqual(len(cells), len(columns))
        # Header order and cell order agree: column by column, the keys its cell reads.
        read = [(column, tuple(_generator_reads(cell))) for column, cell in zip(columns, cells)]
        self.assertEqual([(column, keys) for column, keys in read if keys], list(_GENERATOR_COLUMN_KEYS))
        self.assertEqual([column for column in columns if column in _GENERATOR_COLUMNS], list(_GENERATOR_COLUMNS))
        # Every read anywhere in the code is one of those cells'.
        self.assertEqual(sorted(_generator_reads(text)), sorted(key for _, keys in _GENERATOR_COLUMN_KEYS for key in keys))
        for path in sorted({key for _, keys in _GENERATOR_COLUMN_KEYS for key in keys if key}):
            with self.subTest(read=path):
                struct = _GENERATOR_RESULT_STRUCT
                for key in path.split("."):
                    # Fails for a key read under a value that is not one of the structs.
                    fields = _go_json_fields(struct)
                    self.assertIn(key, fields)
                    struct = fields[key]
        # A latency is shown only for a cell with 2xx answers; the failures are the errors and every other status.
        by_column = dict(zip(columns, cells))
        self.assertEqual(by_column["2xx p50 ms"], _LATENCY_CELL.format(percentile="p50"))
        self.assertEqual(by_column["2xx p99 ms"], _LATENCY_CELL.format(percentile="p99"))
        self.assertEqual(by_column["errors and non-2xx"], _FAILURES_CELL)

    def test_every_branch_on_the_caller_does_what_its_caller_needs(self):
        """A wiring pin: each place the script branches on the caller, whole, and every other use of the setting.

        The generator is launched, read, budgeted and built under the test
        that the caller is the generator, and the CLI's loops and counts
        stand in the other branch; the build is at the top level, before the
        record is owed. Every place the code holds the setting is counted:
        the four branches, or a listed use that branches on nothing. The jq
        programs are handed the setting and the generator's value under the
        names they compare. Text only: no branch runs here.
        """
        text = _code(_SATURATION.read_text())
        for site in _CALLER_SITES:
            with self.subTest(site=site.strip().splitlines()[1].strip()):
                self.assertEqual(text.count(site), 1)
        self.assertEqual(text.count(_CALLER_IS_GENERATOR), len(_CALLER_SITES))
        for use, times in _CALLER_OTHER_USES.items():
            with self.subTest(use=use.strip()):
                self.assertEqual(text.count(use), times)
        self.assertEqual(
            len(_CALLER_SETTING.findall(text)),
            len(_CALLER_SITES) + sum(times * len(_CALLER_SETTING.findall(use)) for use, times in _CALLER_OTHER_USES.items()),
            "a use of the setting that is neither one of the branches read here nor a listed use",
        )
        cell = _function_body(text, "run_cell")
        self.assertIn(_CALLER_SITE_LAUNCH, cell)
        self.assertIn(_CALLER_SITE_RESULT, cell)
        self.assertLess(text.index(_CALLER_SITE_BUILD), text.index("\nRECORD_OWED=true\n"))
        self.assertEqual(text.count(_JQ_CALLER_ARGUMENT), 2)
        self.assertEqual(text.count(_JQ_GENERATOR_ARGUMENT), 3)
        self.assertEqual(text.count(_JQ_GENERATOR_VALUE), 3)
        self.assertEqual(text.count("$caller == $generator_caller"), 2)
        self.assertEqual(text.count("$generator_caller"), 3)

    def test_table_note_and_columns_follow_the_caller(self):
        """A wiring pin: the note under the heading and the callers' columns are chosen by the record's caller.

        The record names the caller only for a generator sweep, so a CLI
        sweep's record and table are what they were. The CLI's note still
        says the table does not locate the saturation point; the
        generator's says what limits its reading and does not carry that
        sentence. Counted here, per caller: the cells of the header, of the
        rule under it, of a measured row and of a skipped one, with jq's
        interpolations taken as text. jq never runs here.
        """
        text = _code(_SATURATION.read_text())
        summary = _function_body(text, "write_summary")
        self.assertIn(_CALLER_BINDING, summary)
        self.assertEqual(_function_body(text, "build_record").count(_RECORD_CALLER), 1)
        self.assertEqual(text.count("sweep.caller"), 1)
        note = _NOTE.search(summary)
        self.assertIsNotNone(note, "write_summary no longer prints one note per caller, chosen by $generator")
        self.assertEqual(summary.count("Read this first"), 2)
        for says in _KUBECTL_NOTE_SAYS:
            with self.subTest(kubectl_note=says):
                self.assertIn(says, note.group("kubectl"))
                self.assertNotIn(says, note.group("generator"))
        for says in _GENERATOR_NOTE_SAYS:
            with self.subTest(generator_note=says):
                self.assertIn(says, note.group("generator"))
        self.assertNotIn(_KUBECTL, note.group("generator"))
        headers = [header.group("header") for header in _TABLE_HEADER.finditer(summary)]
        rules = [rule.group("rule") for rule in _TABLE_RULE.finditer(summary)]
        rows = [row.group("row") for row in _TABLE_ROW.finditer(summary)]
        self.assertEqual((len(headers), len(rules), len(rows)), (2, 2, 3))
        generator_header, kubectl_header = headers
        skipped_row, generator_row, kubectl_row = rows
        self.assertEqual(kubectl_header, _KUBECTL_HEADER)
        self.assertEqual(skipped_row.count(_SKIPPED_EXTRA), 1)
        for column in _GENERATOR_COLUMNS:
            with self.subTest(column=column):
                self.assertIn(column, _header_columns(generator_header))
                self.assertNotIn(column, _header_columns(kubectl_header))
        self.assertNotIn(_KUBECTL, generator_header + generator_row)
        self.assertNotIn(".generator", kubectl_row)
        # The columns both tables have are the same ones, in the same order.
        self.assertEqual(
            [column for column in _header_columns(generator_header) if column not in _GENERATOR_COLUMNS],
            [column for column in _header_columns(kubectl_header) if column not in _KUBECTL_COLUMNS],
        )
        tables = (
            (True, (generator_header, rules[0], generator_row, skipped_row)),
            (False, (kubectl_header, rules[1], kubectl_row, skipped_row)),
        )
        for generator, lines in tables:
            with self.subTest(generator=generator):
                cells = [_table_cells(line, generator) for line in lines]
                self.assertEqual(cells, [len(_header_columns(lines[0]))] * len(lines))
        # Which table: the branches are written generator first, in the header and in the rows.
        self.assertIn("    (if $generator then\n      \"| N | cap | ", summary)
        self.assertIn('      elif $generator\n      then "| \\(.callers) | ', summary)

    def test_calibration_has_a_proxy_of_its_own(self):
        """A cell that also served the calibration reads would start from a larger idle RSS than the rest."""
        text = _SATURATION.read_text()
        cell = re.search(r"^run_cell\(\) \{\n(.*?)^\}\n", text, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(cell)
        self.assertNotIn("calibrate", cell.group(1))
        self.assertIn('idle_rss="$(proc_mem "$PROXY_PID" VmRSS)"', cell.group(1))
        self.assertIn('\nrun_calibration "${CAP_LIST[0]}"\n', text)

    def test_sweep_runs_in_its_own_job_on_the_smoke_profile_only(self):
        """On a larger profile no read finishes inside a cell; the baseline job must not run the sweep."""
        jobs = _workflow()["jobs"]
        self.assertEqual(sorted(jobs), sorted((_BASELINE_JOB, _SWEEP_JOB)))
        self.assertFalse(any(_SATURATION.name in run for run in _runs(jobs[_BASELINE_JOB])))
        sweep = jobs[_SWEEP_JOB]
        self.assertEqual(sweep["env"]["PROFILE"], _SWEEP_PROFILE)
        self.assertTrue((_LANE / "profiles" / f"{_SWEEP_PROFILE}.json").is_file())
        self.assertEqual(self.script["SMALL_SWEEP_PROFILE"], _SWEEP_PROFILE)
        runs = _runs(sweep)
        seed = next(i for i, run in enumerate(runs) if "kwok-seed" in run)
        run_at = next(i for i, run in enumerate(runs) if _SATURATION.name in run)
        self.assertGreater(run_at, seed)
        self.assertIn("${PROFILE}.json", runs[seed])
        self.assertIn(f'{_SATURATION.name} "$CLUSTER_NAME" "$PROFILE"', runs[run_at])
        # No step may point the sweep at another profile.
        for step in sweep["steps"]:
            self.assertNotIn("PROFILE", step.get("env", {}))

    def test_sweep_job_keeps_the_fork_guard_and_the_runner(self):
        jobs = _workflow()["jobs"]
        for key in ("if", "runs-on"):
            with self.subTest(key=key):
                self.assertEqual(jobs[_SWEEP_JOB][key], jobs[_BASELINE_JOB][key])
        self.assertNotIn("permissions", jobs[_SWEEP_JOB])

    def test_sweep_limit_mode_and_caller_follow_the_event(self):
        """Pull requests: the small sweep, the limit demanded. Nightly and dispatch: the full one, `auto`.

        The caller is the generator on both, and the script's own default.
        """
        sweep = _workflow()["jobs"][_SWEEP_JOB]
        resolve = next(step for step in sweep["steps"] if step.get("id") == "sweep")
        env = resolve["env"]
        self.assertEqual(env["PULL_REQUEST_SWEEP"], self.script["SWEEP_SMALL"])
        self.assertEqual(env["FULL_SWEEP"], self.script["SWEEP_FULL"])
        self.assertEqual(env["PULL_REQUEST_LIMIT_MODE"], self.script["MODE_CGROUP"])
        self.assertEqual(env["FULL_LIMIT_MODE"], self.script["MODE_AUTO"])
        self.assertEqual(env["PULL_REQUEST_CALLER"], self.script["CALLER_GENERATOR"])
        self.assertEqual(env["FULL_CALLER"], self.script["CALLER_GENERATOR"])
        self.assertIn(
            'pull_request) sweep="$PULL_REQUEST_SWEEP"; limit_mode="$PULL_REQUEST_LIMIT_MODE"; caller="$PULL_REQUEST_CALLER" ;;',
            resolve["run"],
        )
        self.assertIn('*) sweep="$FULL_SWEEP"; limit_mode="$FULL_LIMIT_MODE"; caller="$FULL_CALLER" ;;', resolve["run"])
        self.assertIn('  echo "caller=${caller}"\n} >> "$GITHUB_OUTPUT"', resolve["run"])
        run = next(step for step in sweep["steps"] if _SATURATION.name in step.get("run", ""))
        self.assertEqual(run["env"]["SATURATION_SWEEP"], "${{ steps.sweep.outputs.sweep }}")
        self.assertEqual(run["env"]["SATURATION_MEMORY_LIMIT_MODE"], "${{ steps.sweep.outputs.limit_mode }}")
        self.assertEqual(run["env"]["SATURATION_CALLER"], "${{ steps.sweep.outputs.caller }}")
        text = _SATURATION.read_text()
        self.assertIn(_CALLER_DEFAULT, text)
        self.assertEqual(text.count("SATURATION_CALLER="), 2, "the setting is assigned somewhere but its default and a message")
        self.assertIn('  "$CALLER_KUBECTL"|"$CALLER_GENERATOR") ;;\n', text)
        self.assertNotEqual(self.script["CALLER_KUBECTL"], self.script["CALLER_GENERATOR"])

    def test_each_job_uploads_an_artifact_of_its_own(self):
        """The sweep's files are a second artifact; the baseline's is uploaded once and never overwritten."""
        jobs = _workflow()["jobs"]
        uploads = {
            name: [step for step in job["steps"] if "upload-artifact" in step.get("uses", "")] for name, job in jobs.items()
        }
        for name in (_BASELINE_JOB, _SWEEP_JOB):
            with self.subTest(job=name):
                self.assertEqual(len(uploads[name]), 1)
                self.assertEqual(uploads[name][0]["if"], "always()")
                self.assertNotIn("overwrite", uploads[name][0]["with"])
        self.assertTrue(uploads[_BASELINE_JOB][0]["with"]["name"].startswith("scale-baseline-"))
        sweep_upload = uploads[_SWEEP_JOB][0]["with"]
        self.assertEqual(
            sweep_upload["name"], "scale-saturation-${{ steps.sweep.outputs.sweep || 'unresolved' }}-${{ github.run_id }}"
        )
        self.assertEqual(sweep_upload["path"], "${{ env.SATURATION_OUT_DIR }}")
        steps = jobs[_SWEEP_JOB]["steps"]
        self.assertGreater(
            steps.index(uploads[_SWEEP_JOB][0]),
            next(i for i, step in enumerate(steps) if _SATURATION.name in step.get("run", "")),
        )

    def test_a_change_to_the_proxys_or_the_generators_code_starts_the_lane(self):
        workflow = _workflow()
        # PyYAML reads the bare `on:` key as the boolean True.
        triggers = workflow.get("on", workflow.get(True))
        paths = triggers["pull_request"]["paths"]
        for path in _PROXY_CODE_PATHS + (_GENERATOR_CODE_PATH, "tests/scale/kwok/**"):
            with self.subTest(path=path):
                self.assertIn(path, paths)
        self.assertEqual(_GENERATOR_CODE_PATH, f"{_GENERATOR_DIR.relative_to(_REPO_ROOT).as_posix()}/**")


if __name__ == "__main__":
    unittest.main()
