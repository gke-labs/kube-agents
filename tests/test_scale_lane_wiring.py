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
its own artifact, and start on a change to the proxy's code.

How a caller's read is classified is the one piece of the sweep's logic that
is tested and not only wired: `classify_read` is read out of the script,
each branch's tests are evaluated here against a table of exit codes, stop
and liveness flags and stderr, and a branch this file cannot read fails the
test. Bash never runs: what is checked is the rule as written, and the sweep
is still the only thing that executes it.
"""

import pathlib
import re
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
#: How caller_loop derives the two flags and calls the classifier, verbatim.
_CALLER_FLAGS_BLOCK = """\
      stopping=false
      proxy_alive=true
      if [ "$rc" -ne 0 ]; then
        if [ -e "$stop_file" ]; then stopping=true; fi
        if ! kill -0 "$PROXY_PID" 2>/dev/null; then proxy_alive=false; fi
      fi
      classify_read "$rc" "$stopping" "$proxy_alive" "$err"
"""
_THROTTLED_STDERR = "Error from server (TooManyRequests): the proxy is at its in-flight limit"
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
        self.assertIn(_CALLER_FLAGS_BLOCK, loop.group(1))
        self.assertIn('|| rc=$?\n' + _CALLER_FLAGS_BLOCK, loop.group(1))
        self.assertIn('printf \'%s %s %s\\n\' "$read_name" "$rc" "$READ_CLASS" >>"$results"', loop.group(1))
        for name in ("stopping", "proxy_alive"):
            with self.subTest(name=name):
                self.assertEqual(loop.group(1).count(f"{name}="), 2)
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
        """The one `wait` on the proxy is stop_process's, after its bounded SIGTERM and its SIGKILL."""
        text = _SATURATION.read_text()
        stop = re.search(r"^stop_process\(\) \{\n(.*?)^\}\n", text, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(stop)
        self.assertLess(stop.group(1).index('kill -KILL "$pid"'), stop.group(1).index('wait "$pid"'))
        self.assertEqual(text.count('wait "$PROXY_PID"'), 0)
        self.assertIn('stop_process "$PROXY_PID" "$EXIT_STOP_TIMEOUT_SECONDS"', text)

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

    def test_sweep_and_limit_mode_follow_the_event(self):
        """Pull requests: the small sweep, the limit demanded. Nightly and dispatch: the full one, `auto`."""
        sweep = _workflow()["jobs"][_SWEEP_JOB]
        resolve = next(step for step in sweep["steps"] if step.get("id") == "sweep")
        env = resolve["env"]
        self.assertEqual(env["PULL_REQUEST_SWEEP"], self.script["SWEEP_SMALL"])
        self.assertEqual(env["FULL_SWEEP"], self.script["SWEEP_FULL"])
        self.assertEqual(env["PULL_REQUEST_LIMIT_MODE"], self.script["MODE_CGROUP"])
        self.assertEqual(env["FULL_LIMIT_MODE"], self.script["MODE_AUTO"])
        self.assertIn('pull_request) sweep="$PULL_REQUEST_SWEEP"; limit_mode="$PULL_REQUEST_LIMIT_MODE" ;;', resolve["run"])
        self.assertIn('*) sweep="$FULL_SWEEP"; limit_mode="$FULL_LIMIT_MODE" ;;', resolve["run"])
        run = next(step for step in sweep["steps"] if _SATURATION.name in step.get("run", ""))
        self.assertEqual(run["env"]["SATURATION_SWEEP"], "${{ steps.sweep.outputs.sweep }}")
        self.assertEqual(run["env"]["SATURATION_MEMORY_LIMIT_MODE"], "${{ steps.sweep.outputs.limit_mode }}")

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

    def test_a_change_to_the_proxys_code_starts_the_lane(self):
        workflow = _workflow()
        # PyYAML reads the bare `on:` key as the boolean True.
        triggers = workflow.get("on", workflow.get(True))
        paths = triggers["pull_request"]["paths"]
        for path in _PROXY_CODE_PATHS + ("tests/scale/kwok/**",):
            with self.subTest(path=path):
                self.assertIn(path, paths)


if __name__ == "__main__":
    unittest.main()
