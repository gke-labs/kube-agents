"""hack/go_fetch_retry.sh, and the image builds that fetch Go modules through it (#9932).

The script runs a Go module fetch again when it died on Google's Go module
services answering `stream error: stream ID N; INTERNAL_ERROR`, up to three times
with a growing pause, and otherwise keeps the command's own status. A fake
command on PATH plays each attempt from a plan file, one line per call.
"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import tempfile
import textwrap
import time
import unittest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "hack" / "go_fetch_retry.sh"
_OPERATOR_COPY = _ROOT / "k8s-operator" / "hack" / "go_fetch_retry.sh"
_SANDBOX = _ROOT / "deploy" / "sandbox" / "Dockerfile"
_KUBE_PROXY = _ROOT / "deploy" / "kube-proxy" / "Dockerfile"
_OPERATOR = _ROOT / "k8s-operator" / "Dockerfile"
_AGENT = _ROOT / "deploy" / "docker" / "Dockerfile"

_SUMDB = ("github.com/kr/pretty@v0.2.1: verifying go.mod: reading https://sum.golang.org/tile/8/0/x005/726: "
          "stream error: stream ID 1851; INTERNAL_ERROR; received from peer")
_PROXY = ('read "https://proxy.golang.org/github.com/go-openapi/swag/yamlutils/@v/v0.30.0.zip": '
          "stream error: stream ID 7; INTERNAL_ERROR; received from peer")
_OTHER = "go: github.com/x/y@v1.0.0: verifying module: checksum mismatch"
_FAIL = 1

# Each plan line is "<exit code>|<stdout>|<stderr>"; call N plays line N.
_FAKE = textwrap.dedent("""\
    #!/bin/sh
    echo "$*" >> "$FAKE_CALLS"
    n=$(wc -l < "$FAKE_CALLS" | tr -d ' ')
    line=$(sed -n "${n}p" "$FAKE_PLAN")
    code=${line%%|*}; rest=${line#*|}; out=${rest%%|*}; err=${rest#*|}
    [ -z "$out" ] || printf '%s\\n' "$out"
    [ -z "$err" ] || printf '%s\\n' "$err" >&2
    exit "$code"
    """)


class GoFetchRetryTest(unittest.TestCase):
    def run_script(self, plan, script=_SCRIPT, backoff=0, retries=None):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            fake = tmp / "fakego"
            fake.write_text(_FAKE)
            fake.chmod(0o755)
            (tmp / "plan").write_text("".join(f"{line}\n" for line in plan))
            calls = tmp / "calls"
            calls.write_text("")
            env = dict(os.environ, FAKE_PLAN=str(tmp / "plan"), FAKE_CALLS=str(calls),
                       GO_FETCH_BACKOFF_SECONDS=str(backoff))
            if retries is not None:
                env["GO_FETCH_RETRIES"] = str(retries)
            result = subprocess.run(["sh", str(script), str(fake), "mod", "download"], env=env,
                                    capture_output=True, text=True, check=False, timeout=60)
            return result, calls.read_text().splitlines()

    def test_a_green_fetch_runs_once(self):
        result, calls = self.run_script(["0|ok|"])
        self.assertEqual((result.returncode, result.stdout, len(calls)), (0, "ok\n", 1))

    def test_a_transient_sumdb_or_proxy_error_is_run_again(self):
        for err in (_SUMDB, _PROXY):
            with self.subTest(err=err[:30]):
                result, calls = self.run_script([f"{_FAIL}|partial|{err}", "0|ok|"])
                self.assertEqual(result.returncode, 0)
                self.assertEqual(len(calls), 2)
                self.assertIn("retry 1 of 3", result.stderr)
                self.assertIn(err, result.stderr, "the failed attempt's stderr still reaches the log")

    def test_only_the_successful_attempts_stdout_is_printed(self):
        # A caller captures it: MODULE_SUM="$(go-fetch-retry go mod download -json ...)".
        result, _ = self.run_script([f"{_FAIL}|{{\"Sum\": \"stale\"|{_SUMDB}", '0|{"Sum": "h1:good"}|'])
        self.assertEqual(result.stdout, '{"Sum": "h1:good"}\n')

    def test_the_error_in_go_mod_download_json_on_stdout_is_retried(self):
        # `go mod download -json` reports a module's error in its JSON on stdout,
        # with nothing on stderr; only the second attempt's JSON may be printed.
        failed = '{"Path": "helm.sh/helm/v3", "Error": "' + _PROXY.replace('"', "'") + '"}'
        result, calls = self.run_script([f"{_FAIL}|{failed}|", '0|{"Sum": "h1:good"}|'])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result.stdout, '{"Sum": "h1:good"}\n')

    def test_three_retries_then_the_commands_status(self):
        result, calls = self.run_script([f"7||{_SUMDB}"] * 4 + ["0|never|"])
        self.assertEqual(result.returncode, 7)
        self.assertEqual(len(calls), 4)

    def test_any_other_failure_is_not_retried(self):
        result, calls = self.run_script([f"{_FAIL}||{_OTHER}", "0|never|"])
        self.assertEqual((result.returncode, len(calls)), (_FAIL, 1))
        self.assertNotIn("go-fetch-retry:", result.stderr)

    def test_each_retry_waits_longer(self):
        start = time.monotonic()
        result, _ = self.run_script([f"{_FAIL}||{_SUMDB}"] * 2 + ["0|ok|"], backoff=1)
        self.assertEqual(result.returncode, 0)
        self.assertGreaterEqual(time.monotonic() - start, 3, "the retries waited 1s and 2s")

    def test_the_budget_can_be_set(self):
        result, calls = self.run_script([f"{_FAIL}||{_SUMDB}"] * 2 + ["0|ok|"], retries=1)
        self.assertEqual((result.returncode, len(calls)), (_FAIL, 2))

    def test_no_arguments_is_a_usage_error(self):
        result = subprocess.run(["sh", str(_SCRIPT)], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 2)

    def test_the_operator_copy_is_identical(self):
        # k8s-operator/Dockerfile builds from k8s-operator/, so it carries a copy.
        self.assertEqual(_OPERATOR_COPY.read_bytes(), _SCRIPT.read_bytes())

    def test_the_script_sets_no_verification_setting(self):
        text = "\n".join(line for line in _SCRIPT.read_text().splitlines() if not line.lstrip().startswith("#"))
        for name in ("GOSUMDB", "GONOSUMDB", "GONOSUMCHECK", "GOFLAGS", "GOPROXY", "GOINSECURE", "GOPRIVATE"):
            with self.subTest(name=name):
                self.assertNotIn(name, text)


def _without_stage(path, stage):
    """The Dockerfile's text without one stage (FROM ... AS stage up to the next FROM)."""
    text = path.read_text()
    head, rest = text.split(f" AS {stage}\n", 1)
    head = head.rsplit("\nFROM ", 1)[0]
    return head + "\nFROM " + rest.split("\nFROM ", 1)[1]


def _run_lines(source):
    """Each RUN instruction of a Dockerfile (a path, or its text), continuation lines joined, comments dropped."""
    lines, current = [], None
    text = source.read_text() if isinstance(source, pathlib.Path) else source
    for raw in text.splitlines():
        line = raw.rstrip()
        if current is None:
            if line.startswith("RUN "):
                current = line
            else:
                continue
        else:
            if line.lstrip().startswith("#"):
                continue
            current += " " + line.strip()
        if not current.endswith("\\"):
            # One space between words, so a command split across continuation
            # lines reads as it would on one line.
            lines.append(" ".join(current.split()))
            current = None
        else:
            current = current[:-1]
    return lines


# A Go command that can fetch modules: a download or a get (with or without -C),
# an install or run of a module@version (flags allowed before it), or a build
# with -C (the go-licenses builds).
_FETCH = re.compile(r"\bgo (?:-C \S+ )?(?:mod download|get\b|(?:install|run)(?: -\S+)* \S+@)"
                    r"|\bgo -C \S+ build")


def _bare_fetches(run):
    """The module fetches in one RUN line not behind go-fetch-retry."""
    return [m.group(0) for m in re.finditer(r"(\S+ )?(?:" + _FETCH.pattern + ")", run)
            if not (m.group(1) or "").strip().endswith("go-fetch-retry")]


class ImageBuildsFetchThroughTheHelperTest(unittest.TestCase):
    """The builds #9932 named: the agent sandbox, kube-proxy and the operator."""

    def test_each_named_build_installs_the_helper(self):
        for path, source in ((_SANDBOX, "hack/go_fetch_retry.sh"), (_KUBE_PROXY, "hack/go_fetch_retry.sh"),
                             (_OPERATOR, "hack/go_fetch_retry.sh")):
            with self.subTest(path=path.name):
                self.assertIn(f"COPY --chmod=0755 {source} /usr/local/bin/go-fetch-retry", path.read_text())

    def test_every_module_fetch_goes_through_the_helper(self):
        for path in (_SANDBOX, _KUBE_PROXY, _OPERATOR):
            with self.subTest(path=path.name):
                runs = _run_lines(path if path != _SANDBOX else _without_stage(path, "yq-builder"))
                fetching = [r for r in runs if _FETCH.search(r)]
                self.assertTrue(fetching, f"{path} has no module fetch to check")
                for run in fetching:
                    self.assertEqual(_bare_fetches(run), [],
                                     f"a module fetch in {path.name} is not behind go-fetch-retry: {run[:160]}")

    def test_the_check_sees_an_unwrapped_fetch(self):
        # So the walk above cannot pass by matching nothing.
        for line in ("RUN go mod download", "RUN go -C /licenses build -o /x github.com/a/b",
                     'RUN X=1 && go get "a@v1"', "RUN GOBIN=/b go install github.com/a/b@v1",
                     # Split across a continuation line, and the -C and flag forms (#10180 review).
                     "RUN go \\\n    mod download", "RUN go -C /src mod download", 'RUN go -C /src get "a@v1"',
                     "RUN go install -trimpath github.com/a/b@v1", "RUN go run -mod=mod github.com/a/b@v1"):
            with self.subTest(line=line):
                self.assertTrue(_bare_fetches(_run_lines(line + "\n")[0]))

    def test_a_wrapped_fetch_split_across_lines_is_not_flagged(self):
        for line in ("RUN go-fetch-retry \\\n    go mod download", 'RUN GOSUMDB=off go-fetch-retry go get "a@v1"'):
            with self.subTest(line=line):
                self.assertEqual(_bare_fetches(_run_lines(line + "\n")[0]), [])

    def test_the_sandbox_builders_each_have_the_helper(self):
        text = _SANDBOX.read_text()
        # yq-builder is left out on purpose: it may take no file but its pins.
        for stage in ("helm-builder", "leeway-builder", "tofu-builder", "tool-notices"):
            with self.subTest(stage=stage):
                body = text.split(f" AS {stage}\n", 1)[1].split("\nFROM ", 1)[0]
                self.assertIn("/usr/local/bin/go-fetch-retry", body)


class AgentImageGoBuildersTest(unittest.TestCase):
    """deploy/docker/Dockerfile's two Go build stages (#9952).

    Both tries of `Build Platform Agent` died in watcher-builder's `go build`,
    which downloaded the modules itself: a failed RUN keeps no module, so the
    step retry started from nothing. Each stage now downloads through the
    helper ahead of the sources and builds with the proxy off.
    """

    # Each stage and the module directory it builds.
    _STAGES = {"watcher-builder": "k8s-operator", "a2a-builder": "a2a"}

    def stage(self, name):
        return _AGENT.read_text().split(f" AS {name}\n", 1)[1].split("\nFROM ", 1)[0]

    def test_each_stage_fetches_through_the_helper(self):
        for name in self._STAGES:
            with self.subTest(stage=name):
                body = self.stage(name)
                self.assertIn("COPY --chmod=0755 hack/go_fetch_retry.sh /usr/local/bin/go-fetch-retry", body)
                fetching = [r for r in _run_lines(body) if _FETCH.search(r)]
                self.assertIn("RUN go-fetch-retry go mod download", fetching)
                for run in fetching:
                    self.assertEqual(_bare_fetches(run), [], f"a module fetch in {name} is not behind go-fetch-retry")

    def test_the_modules_download_before_the_sources_and_the_build_has_no_proxy(self):
        for name, module in self._STAGES.items():
            with self.subTest(stage=name):
                body = self.stage(name)
                order = [body.index(step) for step in (
                    f"COPY {module}/go.mod {module}/go.sum ./\n",
                    "RUN go-fetch-retry go mod download\n",
                    "ENV GOPROXY=off\n",
                    f"COPY {module}/ /workspace/{module}/\n",
                    "go build -ldflags=",
                    "/licenses/notices.sh save",
                )]
                self.assertEqual(order, sorted(order))
                # Nothing after the download names a proxy again: one that did
                # would let a later step fetch with no retry.
                after = body.split("RUN go-fetch-retry go mod download\n", 1)[1]
                proxy_lines = [line for line in after.splitlines() if "GOPROXY" in line and not line.startswith("#")]
                self.assertEqual(proxy_lines, ["ENV GOPROXY=off"])

    def test_gh_builder_fetches_through_the_helper(self):
        body = self.stage("gh-builder")
        self.assertIn("COPY --chmod=0755 hack/go_fetch_retry.sh /usr/local/bin/go-fetch-retry", body)
        fetching = [r for r in _run_lines(body) if _FETCH.search(r)]
        self.assertTrue(fetching, "gh-builder has no module fetch to check")
        for run in fetching:
            self.assertEqual(_bare_fetches(run), [], f"a module fetch in gh-builder is not behind go-fetch-retry: {run[:160]}")


if __name__ == "__main__":
    unittest.main()
