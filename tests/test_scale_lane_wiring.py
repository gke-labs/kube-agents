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
