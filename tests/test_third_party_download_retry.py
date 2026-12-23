"""Third-party downloads retry, and the envtest fetch is cached (#1603).

    python3 -m unittest discover -s tests -p 'test_*.py'

Stdlib unittest, no pytest, matching the other suites in this directory.

A CDN blip fails a pull request whose diff contains none of the code the job
builds: two jobs on #1562 went red four minutes apart on a 504 from GitHub's
release-asset CDN. Nothing about that failure is visible in a normal run, and
nothing about the fix is either -- dropping `--retry` from a curl line, or the
`sleep` from the retry loop, fails no build and reports green until the next bad
minute, by which time the connection to this change is lost. The `go install`
of the tools themselves is the same kind of fetch and failed the same way once
(#3029): `GoInstallRetryTest` runs that macro against a stub `go`, and
`NatsCliInstallRetryTest` runs a2a-test.yml's nats CLI step the same way. So
did the module fetch inside the injector seam's `go test` (#4800):
`OperatorModuleDownloadRetryTest` runs python-tests.yml's download steps the
same way. So did a provider download in `terraform init` (#5142):
`TerraformInitRetryTest` runs validate.yml's Terraform step the same way.

So the loop is *run*, not read: `RetryLoopBehaviourTest` points the recipe at a
stub `setup-envtest` and counts invocations, which is what catches a backoff
deleted from the macro. Asserting the recipe text cannot -- a mutant with no
`sleep` still contains every other token. `scripts/test_ci_connectivity_retry.py`
is the same pattern.

The Dockerfile and shell guard is a pure function over text with its own
fixtures (`DownloadCheckerTest`), for the same reason: a walk that silently
matches nothing passes just as well as one that finds everything. A GitHub
release download in an image build must also keep retrying for minutes, not
seconds (`GITHUB_RELEASE_RETRY_FLOOR_SECONDS`).
"""

import functools
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

import yaml

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _run_make import run_make  # noqa: E402

REPO_ROOT = _HERE.parent
ROOT_MAKEFILE = REPO_ROOT / "Makefile"
OPERATOR_DIR = REPO_ROOT / "k8s-operator"
OPERATOR_MAKEFILE = OPERATOR_DIR / "Makefile"
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

#: The workflows that fetch the envtest binaries. Both must cache them: they
#: pull the same assets from the same CDN, and a cache in one leaves the other
#: exposed on every pull request that touches its filter paths.
ENVTEST_WORKFLOWS = ("k8s-operator-test.yml", "a2a-test.yml")

#: What the cache steps store. setup-envtest lays the binaries down in
#: <bin-dir>/k8s/<version>-<os>-<arch>; caching k8s-operator/bin wholesale would
#: also capture the go-installed tools, whose versions the key does not carry.
ENVTEST_CACHE_PATH = "k8s-operator/bin/k8s"

#: The Makefile target a workflow reads the pinned version from, so the literal
#: is declared once. A workflow that hardcodes the version instead drifts from
#: the Makefile silently. The drift is a permanent cache miss rather than wrong
#: binaries -- `use` selects by exact version out of the store, so the key only
#: decides hit or miss.
ENVTEST_VERSION_TARGET = "envtest-k8s-version"

#: Sibling constants for the oldest-supported Kubernetes CRD compatibility check
#: (`test-crds-oldest-k8s` in k8s-operator-test.yml), which caches its envtest
#: binaries under a separate path so the main `k8s-operator/bin/k8s` entry stays
#: shared with a2a-test.yml.
ENVTEST_OLDEST_WORKFLOW = "k8s-operator-test.yml"
ENVTEST_OLDEST_CACHE_PATH = "k8s-operator/bin/oldest/k8s"
ENVTEST_OLDEST_VERSION_TARGET = "envtest-oldest-k8s-version"
ENVTEST_OLDEST_PATH_TARGET = "envtest-oldest-path"
ENVTEST_OLDEST_TEST_TARGET = "test-crds-oldest-k8s"
MAIN_ENVTEST_FETCH_PATTERN = re.compile(r"make\b.*(?<![\w-])(test|envtest-path)(?![\w-])")
OLDEST_ENVTEST_FETCH_PATTERN = re.compile(
    r"make\b.*(?<![\w-])(%s|%s)(?![\w-])"
    % (re.escape(ENVTEST_OLDEST_TEST_TARGET), re.escape(ENVTEST_OLDEST_PATH_TARGET))
)

#: The Makefile targets that fetch envtest binaries. `envtest-path` and
#: `envtest-oldest-path` are on CI paths (`make test` and
#: `make test-crds-oldest-k8s`), while `setup-envtest` is what a developer runs
#: by hand (and the root coverage target's Go half sits inside the branch CI
#: skips with COVERAGE_SKIP_GO=1). All three are here because a retry that
#: covers only one CI target leaves the others to fail on the next bad second.
ENVTEST_FETCH_TARGETS = ("envtest-path", "envtest-oldest-path", "setup-envtest")
ENVTEST_OLDEST_FLOOR_TEST = "TestOldestEnvtestVersionMatchesChartKubeVersionFloor"
ENVTEST_OLDEST_ADMIT_TEST = "TestAllCRDsAdmittedByAPIServerEnvtest"

#: Build- and CI-time downloads live in these. `hack/` is here because
#: ci-env.sh fetches helm from the same host deploy/sandbox does, and a guard
#: that walks only the images cannot see it. Hand-maintained: a new file that
#: downloads something is not covered until it is added here, and nothing in
#: the repository notices that it is missing.
DOWNLOAD_SOURCES = (
    REPO_ROOT / "a2a" / "Dockerfile.worker",
    REPO_ROOT / "deploy" / "docker" / "Dockerfile",
    REPO_ROOT / "deploy" / "sandbox" / "Dockerfile",
    REPO_ROOT / "hack" / "ci-env.sh",
    REPO_ROOT / "hack" / "install-opentofu.sh",
    REPO_ROOT / "hack" / "install-terraform.sh",
    WORKFLOWS_DIR / "validate.yml",
)

#: The start of a curl command. What follows it up to the next separator is
#: that command's own text, which is what the checks below read: a line in
#: these files is usually an `&&` chain of several commands, and reading the
#: whole line attributes one command's flags to another's.
CURL_COMMAND = re.compile(r"\bcurl\b")

#: The separators that end a curl command, longest first: matched the other way
#: round, `cmd || other` reads as a pipeline and exempts the fetch above it.
COMMAND_SEPARATORS = ("||", "&&", ";", "|")

#: The separator that makes a fetch a pipeline. curl retries a transfer by
#: restarting it, so on `curl ... | consumer` the consumer has already been fed
#: the bytes of the failed attempt; a piped download has to be rewritten to
#: fetch to a file before it can retry at all, which is a change of its own.
#: The guard exempts the shape rather than naming the lines, and the cost is
#: that a piped download added later is exempt silently. DOWNLOAD_SOURCES holds
#: none today: the last, the Cloud SDK apt key going into `gpg --dearmor`, now
#: fetches to a file, and the count below keeps a new one from arriving unseen.
PIPE = "|"

#: Quotes the separator scan honours. A `;` inside `-H "Accept: ...;q=0.9"` is
#: data, and reading it as a command boundary cuts the fetch off before its URL
#: -- which makes the fetch invisible rather than merely misread.
QUOTES = "\"'"

#: A line whose first non-blank character is this is commented out in both
#: Dockerfiles and in shell. Skipping it keeps a commented-out download from
#: failing the gate; the cost is that `RUN foo # curl https://...` is read
#: whole, which is harmless -- it can only add a check, never drop one.
COMMENT = "#"

#: A fetch over the network, as opposed to `curl --version` or an `apt-get
#: install curl`. Deliberately not a search for `-o`: `--output` is the same
#: flag spelled out and `>` redirects just as well, and a guard that greps for
#: one spelling passes the other two.
NETWORK_URL = re.compile(r"https?://")

#: An `echo "..."` and whatever follows it up to the next command separator, so
#: the redirect can be read off the tail. Quote-aware on purpose: the retry
#: message contains a semicolon of its own, and splitting the recipe on `;`
#: mistakes it for a command boundary.
QUOTED_ECHO = re.compile(r'echo\s+"(?:[^"\\]|\\.)*"(?P<tail>[^;]*)')

#: `--retry N`, with the count attached however curl accepts it. A substring
#: test for `--retry` cannot stand in: `--retry-all-errors` contains it, so a
#: line carrying only the second flag would read as retrying when curl does not
#: retry it at all. A literal count has to be non-zero -- `--retry 0` is the
#: default, and spelling out the default is not a retry -- while a count held
#: in a shell variable is taken on trust, since the walk cannot evaluate one
#: and hack/ci-env.sh names its retry count the way the Bash rule asks.
RETRY_COUNT = re.compile(r"--retry[ =](?:[1-9]|[\"']?\$)")

#: Required alongside the count. Plain `--retry` covers timeouts and 5xx but
#: not a connection reset mid-transfer, which is the other half of a bad minute
#: at a CDN, so a line with the count alone is still a line that fails a build.
RETRY_ALL_ERRORS = "--retry-all-errors"

#: A line the shell continues onto the next one.
CONTINUATION = "\\"

#: The image builds, which the Docker Build job, the image publishes and Cloud
#: Build all run. A download that fails in one fails the image. Hand-maintained,
#: as DOWNLOAD_SOURCES is.
AGENT_DOCKERFILE = REPO_ROOT / "deploy" / "docker" / "Dockerfile"
SANDBOX_DOCKERFILE = REPO_ROOT / "deploy" / "sandbox" / "Dockerfile"
IMAGE_BUILDS = (AGENT_DOCKERFILE, SANDBOX_DOCKERFILE)

#: A GitHub release download. github.com redirects it to the release-asset CDN.
GITHUB_RELEASE_DOWNLOAD = re.compile(r"https://github\.com/[^/\s\"']+/[^/\s\"']+/releases/download/")

#: Seconds of backoff a GitHub release download in an image build waits through
#: before it fails. The release-asset CDN can answer HTTP 504 to one runner for
#: minutes while it serves the same file to others: on 2026-11-05 it failed the
#: leeway tarball on three runners for 146 seconds each, through both attempts
#: of the Docker Build job's sandbox step, while other runners downloaded it.
#: curl's backoff doubles from one second, so `--retry 8` waits 255 seconds;
#: `--retry 5`, which passes the flag rule above, waits 31.
GITHUB_RELEASE_RETRY_FLOOR_SECONDS = 240

#: The literal values of the three flags that set how long curl retries. A
#: count held in a variable has none, so a GitHub release download with one
#: fails the floor: the walk cannot evaluate it. `--retry-max-time` only
#: shortens the wait -- curl stops retrying once that much time has passed --
#: so it cannot stand in for a larger count.
RETRY_COUNT_VALUE = re.compile(r"--retry[ =]([0-9]+)(?![0-9])")
RETRY_DELAY_VALUE = re.compile(r"--retry-delay[ =]([0-9]+)(?![0-9])")
RETRY_MAX_TIME_VALUE = re.compile(r"--retry-max-time[ =]([0-9]+)(?![0-9])")

MAKE_TIMEOUT_SECONDS = 60

#: Attempts the behaviour tests ask the macro for. Small and explicit: the
#: assertion is that the recipe honours the number, not that the default is 4.
STUB_ATTEMPTS = 4

#: `make test`'s prerequisites, passed as `-o` so make treats them as already
#: up to date. Running them for real means regenerating manifests and sweeping
#: every Python test in the repository, which is minutes; the guard under test
#: is in the recipe, not in any of these.
TEST_PREREQUISITES = ("manifests", "generate", "fmt", "vet", "test-python")

#: Where the `go` stub records that it was asked to run tests. Read from the
#: environment by the stub rather than baked into it, so the script itself is
#: a constant.
GO_MARKER_VAR = "GO_TEST_MARKER"

#: Stands in for the Go toolchain for the length of one test. `go test` is the
#: line that must not be reached; `go list` feeds it the package list, and the
#: bare `go env` the Makefile runs while parsing has to answer something.
GO_STUB = """#!/bin/sh
case "$1" in
  test) echo ran >> "$%s" ;;
  list) echo ./... ;;
esac
exit 0
""" % GO_MARKER_VAR

#: The distinctive half of the assets guard's error in k8s-operator/Makefile.
#: Asserted on so a run that failed earlier cannot read as the guard firing.
GUARD_MESSAGE = "holds no kube-apiserver"

#: The variable k8s-operator/Makefile declares the pin in, and the declaration
#: itself. The workflows read it through the target rather than copying it.
ENVTEST_VERSION_VAR = "ENVTEST_K8S_VERSION"
ENVTEST_VERSION_DECLARATION = re.compile(r"^%s \?= (.+)$" % ENVTEST_VERSION_VAR, re.MULTILINE)
ENVTEST_OLDEST_VERSION_VAR = "ENVTEST_OLDEST_K8S_VERSION"
ENVTEST_OLDEST_VERSION_DECLARATION = re.compile(
    r"^%s \?= (.+)$" % ENVTEST_OLDEST_VERSION_VAR, re.MULTILINE
)

#: The two retry tunables as k8s-operator/Makefile declares them. The nats CLI
#: step in a2a-test.yml and the module download steps in python-tests.yml copy
#: their values, so the tests that run those steps read the schedule from here
#: rather than from a second copy of their own.
RETRY_ATTEMPTS_VAR = "ENVTEST_DOWNLOAD_ATTEMPTS"
RETRY_DELAY_VAR = "ENVTEST_RETRY_DELAY_SECONDS"
TERRAFORM_TEST_INIT_ATTEMPTS_VAR = "TERRAFORM_TEST_INIT_ATTEMPTS"
TERRAFORM_TEST_RETRY_DELAY_VAR = "TERRAFORM_TEST_RETRY_DELAY_SECONDS"
RETRY_TUNABLE_DECLARATION = r"^%s \?= (\d+)$"

#: Values `test -ge` accepts and `sleep` refuses: a trailing space and a signed
#: zero. The guard must stop on them before the first attempt.
BAD_DELAYS = ("5 ", "-0")

#: A delay the digits check passes that bash arithmetic reads as octal: `08`
#: is an error to `$(( ))` and `010` is 8. The guard reads the value as
#: decimal, so this schedule follows, not an abandoned loop.
LEADING_ZERO_DELAY = "08"
LEADING_ZERO_SCHEDULE = ["8", "16"]

#: A `sleep` that records the delay it was handed instead of waiting.
SLEEP_RECORDER_STUB = '#!/bin/sh\necho "$1" >> "%s"\n'


#: What the `go` stub below writes to stderr on a failed install: the shape of
#: the checksum-database error that failed the operator's job (#3029).
GO_INSTALL_ERROR = "verifying module: reading https://sum.golang.org/tile: stream error"

#: Stands in for the Go toolchain under go-install-tool. `go install` appends
#: a line to a calls file and fails until that file holds more lines than the
#: failure count the test asked for; on success it drops the named binary into
#: GOBIN, which is what the recipe then moves and links. Any other verb
#: answers nothing and succeeds, as the Makefile's parse-time `go env` needs.
GO_INSTALL_STUB = """#!/bin/sh
case "$1" in
  install)
    echo call >> "%(calls)s"
    if [ "$(wc -l < "%(calls)s")" -le %(failures)d ]; then
      echo "%(error)s" >&2
      exit 1
    fi
    : > "$GOBIN/%(binary)s"
    chmod +x "$GOBIN/%(binary)s"
    ;;
esac
exit 0
"""

#: More failures than any test lets the macro attempt, for the exhausted case.
NEVER_SUCCEEDS = 1000

#: The three targets that install through go-install-tool, each with the
#: variable that names its binary, so a case can read each one's recipe.
GO_INSTALL_TARGETS = (("envtest", "ENVTEST"), ("controller-gen", "CONTROLLER_GEN"), ("kustomize", "KUSTOMIZE"))

#: The step in a2a-test.yml that installs the nats CLI with a bare `go install`,
#: found by name so a renumbering of the steps does not move the test.
NATS_CLI_STEP = "Install the nats CLI"
NATS_CLI_WORKFLOW = "a2a-test.yml"

#: Stands in for `sleep` under the workflow step: records the delay it was
#: asked for and returns at once, so the backoff is observed, not waited for.
SLEEP_STUB = """#!/bin/sh
echo "$1" >> "%s"
"""

#: The workflow whose jobs run the injector seam's `go test` inside the Python
#: sweep, and the step in which each of them downloads the operator module's
#: dependencies first, found by name.
MODULE_DOWNLOAD_WORKFLOW = "python-tests.yml"
MODULE_DOWNLOAD_STEP = "Download the operator module's dependencies"

#: The action whose step marks a job that needs the download: without Go the
#: seam test skips, and with it the test fetches whatever modules are missing.
SETUP_GO_ACTION = "actions/setup-go@"

#: The commands that run the sweep: the shard jobs' is `make coverage`.
SWEEP_COMMANDS = (("make", "coverage"), ("make", "test-python"))

#: The jobs known to run the sweep with Go set up. A floor rather than the
#: list: the walk finds jobs by their setup-go step, and these must be among
#: them, so a walk that finds nothing cannot pass.
MODULE_DOWNLOAD_JOBS = ("test-shard",)

#: Stands in for the Go toolchain under the download step. `go mod download`
#: appends a line to a calls file and fails until that file holds more lines
#: than the failure count the test asked for. Any other command fails, so a
#: step that stops running `go mod download` cannot pass.
GO_MOD_DOWNLOAD_STUB = """#!/bin/sh
if [ "$1" = mod ] && [ "$2" = download ]; then
  echo call >> "%(calls)s"
  if [ "$(wc -l < "%(calls)s")" -le %(failures)d ]; then
    echo "go: k8s.io/apimachinery@v0.37.1: read: connection reset by peer" >&2
    exit 1
  fi
  exit 0
fi
echo "unexpected: go $*" >&2
exit 2
"""

#: The step in validate.yml that formats, initialises and validates every
#: Terraform directory, found by name.
TERRAFORM_WORKFLOW = "validate.yml"
TERRAFORM_STEP = "Validate Terraform Modules"
#: The terraform-floor job's copy of the loop, without the fmt check, run the
#: same way so the two cannot drift apart unnoticed.
TERRAFORM_FLOOR_STEP = "Initialise and validate on the floor"

#: The tree the step walks in place of the checkout's: a module and an example,
#: walked in that order, and a file beside them that the step skips. The root's
#: name is what the stub records for the `fmt` call made from it.
TERRAFORM_FIXTURE_ROOT = "checkout"
TERRAFORM_FIXTURE_DIRS = ("terraform/modules/alpha", "terraform/examples/beta")
TERRAFORM_FIXTURE_FILE = "terraform/modules/README.md"

#: Stands in for terraform under the step. Each call appends its verb and the
#: name of the directory it ran in to a calls file. `init` fails until that
#: directory has more init calls on record than the failure count the test
#: asked for, so each directory's attempts are counted apart; `fmt` and
#: `validate` exit with the status the test asked for. Any other verb fails,
#: so a step that stops running one of the three cannot pass.
TERRAFORM_STUB = """#!/bin/sh
dir=$(basename "$(pwd -P)")
echo "$1 $dir" >> "%(calls)s"
case "$1" in
  fmt) exit %(fmt_status)d ;;
  init)
    if [ "$(grep -cxF "init $dir" "%(calls)s")" -le %(failures)d ]; then
      echo "Error while installing hashicorp/google-beta v7.46.2: read: connection reset by peer" >&2
      exit 1
    fi
    exit 0
    ;;
  validate) exit %(validate_status)d ;;
esac
echo "unexpected: terraform $*" >&2
exit 2
"""



def _joined_commands(text):
    """(joined text, [(offset, line number)]) per backslash-continued line.

    A curl written across continuation lines is one command to the shell and to
    docker, but to a walk over physical lines it is a `curl` with no URL on it
    -- unseen rather than exempt, which is the failure mode that reports green.
    Continuation is the prevailing style in both Dockerfiles, so it is the
    natural way to write the next download.
    """
    buffer = ""
    marks = []
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.rstrip()
        if not buffer and stripped.lstrip().startswith(COMMENT):
            continue
        continued = stripped.endswith(CONTINUATION)
        marks.append((len(buffer), number))
        buffer += (stripped[: -len(CONTINUATION)] if continued else stripped) + " "
        if not continued:
            yield buffer, marks
            buffer, marks = "", []
    if buffer:
        yield buffer, marks


def _line_of(marks, offset):
    number = marks[0][1]
    for start, line_number in marks:
        if start > offset:
            break
        number = line_number
    return number


def _next_separator(text):
    """(offset, separator) of the first separator outside quotes, or None.

    A character scan rather than a regex because the regex cannot know whether
    the `;` it found is a command boundary or part of a quoted header value.
    """
    quote = None
    index = 0
    while index < len(text):
        character = text[index]
        if quote:
            if character == quote:
                quote = None
        elif character in QUOTES:
            quote = character
        else:
            for separator in COMMAND_SEPARATORS:
                if text.startswith(separator, index):
                    return index, separator
        index += 1
    return None


def network_fetches(text):
    """(line number, command text, piped) for every curl that fetches.

    Split out so the floor test can count what the walk sees: a checker that
    silently matches nothing reports success exactly as a working one does.
    """
    for command, marks in _joined_commands(text):
        for match in CURL_COMMAND.finditer(command):
            rest = command[match.end() :]
            separator = _next_separator(rest)
            own_text = rest[: separator[0]] if separator else rest
            if not NETWORK_URL.search(own_text):
                continue
            piped = separator is not None and separator[1] == PIPE
            yield _line_of(marks, match.start()), own_text, piped


def unretried_downloads(text):
    """Line numbers of curl fetches over the network that do not retry.

    A pure function so the fixtures below can exercise it against text the
    repository does not contain. Piped fetches are excluded, per PIPE; a fetch
    needs both RETRY_COUNT and RETRY_ALL_ERRORS to pass.
    """
    return [
        number
        for number, own_text, piped in network_fetches(text)
        if not piped and (not RETRY_COUNT.search(own_text) or RETRY_ALL_ERRORS not in own_text)
    ]


def curl_retry_seconds(own_text):
    """Seconds of backoff curl waits through before it gives up, or None.

    None when the retry count is missing or held in a variable. A zero
    `--retry-delay` means curl's own backoff and a zero `--retry-max-time`
    means no cap, as curl reads both.
    """
    count = RETRY_COUNT_VALUE.search(own_text)
    if not count:
        return None
    retries = int(count.group(1))
    delay = RETRY_DELAY_VALUE.search(own_text)
    if delay and int(delay.group(1)):
        total = retries * int(delay.group(1))
    else:
        # 1 + 2 + 4 + ...; curl stops doubling at ten minutes, which only a
        # count far above any floor reaches.
        total = 2**retries - 1
    cap = RETRY_MAX_TIME_VALUE.search(own_text)
    if cap and int(cap.group(1)):
        total = min(total, int(cap.group(1)))
    return total


def short_github_release_retries(text):
    """Line numbers of GitHub release downloads that retry for less than the floor.

    Piped fetches are excluded, as unretried_downloads excludes them.
    """
    return [
        number
        for number, own_text, piped in network_fetches(text)
        if not piped
        and GITHUB_RELEASE_DOWNLOAD.search(own_text)
        and (curl_retry_seconds(own_text) or 0) < GITHUB_RELEASE_RETRY_FLOOR_SECONDS
    ]


def _make(args, cwd=OPERATOR_DIR, env=None, extra_env=None):
    """Run make in k8s-operator/ and return the CompletedProcess.

    `env` becomes `VAR=value` arguments, which is how you override a Makefile
    variable; `extra_env` goes into the process environment, which is how you
    shadow a binary the recipe calls. Wraps tests/_run_make.py rather than
    reimplementing the MAKEFLAGS and MAKELEVEL scrubbing, which that module
    owns.
    """
    if env:
        args = [*args, *(f"{k}={v}" for k, v in env.items())]
    return run_make(list(args), timeout=MAKE_TIMEOUT_SECONDS, cwd=cwd, extra_env=extra_env)


def _executable(path, script):
    """Write `script` to `path` and mark it executable for everyone."""
    path.write_text(script)
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def _make_ok(args, **kwargs):
    result = _make(args, **kwargs)
    if result.returncode != 0:
        raise AssertionError(
            "make %s failed (%d):\n%s" % (" ".join(args), result.returncode, result.stderr)
        )
    return result.stdout


@functools.lru_cache(maxsize=None)
def _recipe(target):
    """The shell `make` would run for a target, without running it.

    `-n` prints the recipe rather than running it, so this reaches no network.
    Memoised because each `make` here costs about a second of Makefile parsing
    and several assertions want the same recipe; the behaviour tests above are
    deliberately not memoised, since they run the recipe for its side effects.
    """
    return _make_ok(["-n", target])


def _declared_retry_schedule(
    makefile=OPERATOR_MAKEFILE,
    tunables=(RETRY_ATTEMPTS_VAR, RETRY_DELAY_VAR),
):
    """(attempts, delay) as `makefile` declares the two retry tunables."""
    text = makefile.read_text()
    values = []
    for name in tunables:
        declared = re.search(RETRY_TUNABLE_DECLARATION % name, text, re.MULTILINE)
        if not declared:
            raise AssertionError("%s must declare %s as a whole number" % (makefile.relative_to(REPO_ROOT), name))
        values.append(int(declared.group(1)))
    return tuple(values)


def _declared_version(declaration=ENVTEST_VERSION_DECLARATION, var_name=ENVTEST_VERSION_VAR):
    """The envtest pin, read from the one file entitled to declare it."""
    declared = declaration.search(OPERATOR_MAKEFILE.read_text())
    if not declared:
        raise AssertionError(
            "k8s-operator/Makefile must declare %s; without it there is no pin to "
            "compare anything against" % var_name
        )
    return declared.group(1).strip()


def _makefile_recipe(target):
    """The recipe lines the Makefile declares for a target, read from the file.

    `_recipe` above cannot stand in for every target: `make -n` runs a recipe
    line that holds $(MAKE) rather than printing it, so asking it for `test`
    executes the sub-make and then dies on the assets guard, printing an error
    where the recipe should be.
    """
    lines = OPERATOR_MAKEFILE.read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("%s:" % target))
    recipe = []
    for line in lines[start + 1 :]:
        if line.startswith("\t"):
            recipe.append(line)
        elif line.startswith("#") or not line.strip():
            continue
        else:
            break
    if not recipe:
        raise AssertionError("no recipe found for the %s target" % target)
    return "\n".join(recipe)


def _load_workflow(name):
    return yaml.safe_load((WORKFLOWS_DIR / name).read_text())


def _steps(workflow):
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            yield step


def _cache_steps(workflow, action, path=ENVTEST_CACHE_PATH):
    return [
        step
        for step in _steps(workflow)
        if str(step.get("uses", "")).startswith("actions/cache/%s@" % action)
        and step.get("with", {}).get("path") == path
    ]


class RetryLoopBehaviourTest(unittest.TestCase):
    """The recipe is executed against a stub, not read.

    `ENVTEST=<stub>` substitutes the binary the macro calls, so these run the
    real recipe out of the real Makefile with no network and no envtest.

    The stub is laid out the way go-install-tool leaves a tool it has already
    installed: the script in `<name>-<version>`, with `<name>` a symlink to it.
    That is exactly what the guard at the top of that macro tests for, so the
    rule building `$(ENVTEST)` finds nothing to do. Handed a bare file instead,
    the guard fails, and on a fresh checkout -- where `$(LOCALBIN)` is created
    in the same run and is therefore newer than the stub, so the rule does
    fire -- the recipe deletes the stub and tries to `go install` over it.
    Paths are resolved because the recipe rewrites the symlink through
    `realpath`, and an unresolved one would not match on the next run.
    """

    #: Substituted for ENVTEST_VERSION so the fixture does not have to track
    #: the real pin; only the `<name>-<version>` spelling has to agree.
    STUB_VERSION = "test-stub"

    def setUp(self):
        # mkdtemp rather than a name built from the pid: the teardown below is
        # then a single rmtree, and a test that adds a file to the fixture
        # cannot turn its own failure into a "Directory not empty" on the way
        # out. Resolved because the recipe rewrites the stub symlink through
        # `realpath`, and an unresolved path would not match on the next run.
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="envtest-retry-")).resolve()
        self.stub = self.tmp / "setup-envtest-stub"
        self.versioned = self.tmp / ("setup-envtest-stub-%s" % self.STUB_VERSION)
        self.calls = self.tmp / "calls"
        self.calls.write_text("")
        self.go_marker = self.tmp / "go-test-ran"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_stub(self, script):
        _executable(self.versioned, script)
        self.stub.unlink(missing_ok=True)
        self.stub.symlink_to(self.versioned)

    def _write_go_stub(self):
        """Put a fake `go` ahead of the real one and return the PATH to use."""
        _executable(self.tmp / "go", GO_STUB)
        return "%s%s%s" % (self.tmp, os.pathsep, os.environ["PATH"])

    def _run(self, attempts=STUB_ATTEMPTS, delay=0, extra_env=None):
        return _make(
            ["-s", "envtest-path"],
            env={
                "ENVTEST": str(self.stub),
                "ENVTEST_VERSION": self.STUB_VERSION,
                "ENVTEST_DOWNLOAD_ATTEMPTS": attempts,
                "ENVTEST_RETRY_DELAY_SECONDS": delay,
            },
            extra_env=extra_env,
        )

    def _call_count(self):
        return len(self.calls.read_text().splitlines())

    def test_a_failing_fetch_is_attempted_the_configured_number_of_times(self):
        self._write_stub(
            '#!/bin/sh\necho call >> "%s"\necho "504 from the CDN" >&2\nexit 1\n' % self.calls,
        )
        result = self._run()
        self.assertEqual(
            self._call_count(),
            STUB_ATTEMPTS,
            "the recipe should have retried up to the ceiling, stderr was:\n%s" % result.stderr,
        )
        self.assertNotEqual(result.returncode, 0, "exhausting the attempts must fail the target")
        self.assertEqual(result.stdout, "", "a failed fetch must put nothing on stdout")

    def test_it_stops_at_the_first_success_and_prints_only_the_path(self):
        """Two failures then a success: the path reaches stdout uncontaminated.

        a2a-test.yml captures this target's stdout with
        `ASSETS="$(make -C k8s-operator -s envtest-path)"` and then checks that
        `$ASSETS/kube-apiserver` is executable. A retry notice on stdout would
        land inside `$ASSETS` and fail that guard on a run that had recovered --
        turning a transient blip into the same red check this change exists to
        prevent, one step further along.
        """
        self._write_stub(
            "#!/bin/sh\n"
            'echo call >> "%s"\n'
            'if [ "$(wc -l < "%s")" -lt 3 ]; then\n'
            '  echo "504 from the CDN" >&2\n'
            "  exit 1\n"
            "fi\n"
            "echo /the/assets/path\n" % (self.calls, self.calls),
        )
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._call_count(), 3, "it should stop at the first success")
        self.assertEqual(
            result.stdout.strip(),
            "/the/assets/path",
            "stdout must carry the assets path and nothing else; got %r" % result.stdout,
        )

    def test_it_waits_between_attempts(self):
        """The backoff, which asserting on recipe text cannot see.

        Two attempts and a one-second base delay: one sleep, so the floor is
        real without making the suite wait. A macro with the sleep deleted
        returns in milliseconds and fails here.
        """
        self._write_stub('#!/bin/sh\necho call >> "%s"\nexit 1\n' % self.calls)
        started = time.monotonic()
        self._run(attempts=2, delay=1)
        elapsed = time.monotonic() - started
        self.assertEqual(self._call_count(), 2)
        self.assertGreaterEqual(
            elapsed,
            1.0,
            "two attempts with a 1s base delay must sleep at least once; "
            "took %.2fs, so the backoff is not happening" % elapsed,
        )

    def test_an_empty_ceiling_fails_instead_of_looping(self):
        """An empty tunable is a stop, not an unbounded retry.

        `?=` does not defend against one: an exported empty variable, or
        `make ... ENVTEST_DOWNLOAD_ATTEMPTS=`, reaches the recipe. Without the
        guard `[ "$attempt" -ge "" ]` errors, `if` reads the error as false, the
        ceiling never fires, and the loop retries with a doubling delay until
        something outside it gives up.
        """
        self._write_stub('#!/bin/sh\necho call >> "%s"\nexit 1\n' % self.calls)
        result = self._run(attempts="", delay=0)
        self.assertNotEqual(result.returncode, 0, "an empty ceiling must fail the target")
        self.assertEqual(
            self._call_count(), 0, "it must refuse before fetching, not after an attempt"
        )

    def test_a_padded_or_signed_delay_is_refused_before_the_first_fetch(self):
        # `test -ge` takes "5 " and "-0"; `sleep` does not, and under `-e` the
        # refused sleep would end the recipe after the first failed attempt.
        for delay in BAD_DELAYS:
            with self.subTest(delay=delay):
                self._write_stub('#!/bin/sh\necho call >> "%s"\nexit 1\n' % self.calls)
                self.calls.write_text("")
                result = self._run(delay=delay)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self._call_count(), 0, "the guard runs before the first fetch")
                self.assertIn("digits only", result.stderr)

    def test_a_leading_zero_delay_is_read_as_decimal(self):
        # `08` passes the digits check and `sleep`; the doubling arithmetic
        # would read it as a bad octal literal and end the recipe after the
        # first sleep. The guard reads it as decimal, so the loop runs its
        # schedule: 8, then 16, and the third attempt succeeds.
        self._write_stub(
            "#!/bin/sh\n"
            'echo call >> "%s"\n'
            'if [ "$(wc -l < "%s")" -lt 3 ]; then\n'
            "  exit 1\n"
            "fi\n"
            "echo /the/assets/path\n" % (self.calls, self.calls),
        )
        sleeps = self.tmp / "sleeps"
        sleeps.write_text("")
        _executable(self.tmp / "sleep", SLEEP_RECORDER_STUB % sleeps)
        result = self._run(attempts=3, delay=LEADING_ZERO_DELAY,
                           extra_env={"PATH": "%s%s%s" % (self.tmp, os.pathsep, os.environ["PATH"])})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._call_count(), 3, "the loop must survive its first doubling")
        self.assertEqual(sleeps.read_text().split(), LEADING_ZERO_SCHEDULE)

    def test_the_test_target_stops_when_the_assets_do_not_resolve(self):
        """`make test` must fail, not skip, when the fetch yields no binaries.

        This is the mode the whole change exists to prevent, one step along:
        `KUBEBUILDER_ASSETS` empty makes every envtest-backed test `t.Skip`
        (internal/controller/platformagent_observed_generation_envtest_test.go
        and platformagent_a2a_callout_rbac_test.go both key off the variable
        being unset), so `go test` reports success over a suite that did not
        run. Only the guard in the recipe turns that into a red build, and the
        rest of this file asserts the guard's *text* -- delete the `exit 1` and
        every one of those assertions still passes.

        A `go` on PATH ahead of the real one records whether the guarded line
        was reached, so the assertion does not rest on what the Go suite would
        have exited with. The prerequisites are marked old because the guard is
        in the recipe; running them would cost minutes and prove nothing.
        """
        self._write_stub("#!/bin/sh\nexit 0\n")  # succeeds, prints no path
        path = self._write_go_stub()
        old = [flag for target in TEST_PREREQUISITES for flag in ("-o", target)]
        result = _make(
            ["-s", *old, "test"],
            env={
                "ENVTEST": str(self.stub),
                "ENVTEST_VERSION": self.STUB_VERSION,
                "ENVTEST_DOWNLOAD_ATTEMPTS": 1,
                "ENVTEST_RETRY_DELAY_SECONDS": 0,
            },
            extra_env={"PATH": path, GO_MARKER_VAR: str(self.go_marker)},
        )
        self.assertFalse(
            self.go_marker.exists(),
            "the tests ran with no assets resolved, which skips them and reports "
            "success; the recipe must stop at the guard instead",
        )
        self.assertNotEqual(
            result.returncode,
            0,
            "unresolvable assets must fail the target, stderr was:\n%s" % result.stderr,
        )
        # Both assertions above hold just as well when the recipe dies before it
        # reaches the guard -- an unmirrored addition to TEST_PREREQUISITES, or
        # anything broken in envtest-path -- and the test would then pass while
        # testing nothing. The guard owns this sentence, so requiring it pins
        # which failure happened.
        self.assertIn(
            GUARD_MESSAGE,
            result.stderr,
            "the target failed somewhere other than the assets guard, so this test "
            "no longer reaches what it is aiming at; stderr was:\n%s" % result.stderr,
        )

    def test_the_oldest_crd_target_stops_when_the_assets_do_not_resolve(self):
        """`make test-crds-oldest-k8s` must fail, not skip, when the fetch yields no binaries."""
        self._write_stub("#!/bin/sh\nexit 0\n")
        path = self._write_go_stub()
        result = _make(
            ["-s", ENVTEST_OLDEST_TEST_TARGET],
            env={
                "ENVTEST": str(self.stub),
                "ENVTEST_VERSION": self.STUB_VERSION,
                "ENVTEST_OLDEST_BIN_DIR": str(self.tmp / "oldest"),
                "ENVTEST_DOWNLOAD_ATTEMPTS": 1,
                "ENVTEST_RETRY_DELAY_SECONDS": 0,
            },
            extra_env={"PATH": path, GO_MARKER_VAR: str(self.go_marker)},
        )
        self.assertFalse(
            self.go_marker.exists(),
            "the oldest-K8s CRD test ran with no assets resolved, which skips it and reports success",
        )
        self.assertNotEqual(
            result.returncode,
            0,
            "unresolvable oldest-K8s assets must fail the target, stderr was:\n%s" % result.stderr,
        )
        self.assertIn(
            GUARD_MESSAGE,
            result.stderr,
            "the oldest-K8s target failed somewhere other than the assets guard; stderr was:\n%s"
            % result.stderr,
        )


class EnvtestFetchWiringTest(unittest.TestCase):
    """Every fetch in the Makefile goes through the retrying macro."""

    def test_both_targets_use_the_macro(self):
        for target in ENVTEST_FETCH_TARGETS:
            with self.subTest(target=target):
                recipe = _recipe(target)
                self.assertIn(
                    "setup-envtest use",
                    recipe,
                    "%s no longer fetches envtest; this test is watching the wrong target"
                    % target,
                )
                self.assertRegex(
                    recipe,
                    r"while\s+:;\s*do",
                    "%s must retry the fetch, not fail on the first error" % target,
                )

    def test_the_ceiling_is_overridable(self):
        self.assertIn(
            'attempts="4"', _recipe("envtest-path"), "the default ceiling should reach the recipe"
        )
        self.assertIn(
            'attempts="9"',
            _make_ok(["-n", "envtest-path", "ENVTEST_DOWNLOAD_ATTEMPTS=9"]),
            "ENVTEST_DOWNLOAD_ATTEMPTS must be overridable, so a caller can shorten "
            "the wait without editing the Makefile",
        )

    def test_the_test_target_resolves_the_assets_safely(self):
        """`make test` is what CI runs, and it used to call `use` itself.

        A third call site is a fetch that does not retry. It is also a fetch
        whose failure goes unnoticed: a command substitution resolved by
        `$(shell ...)`, or written as a prefix assignment on the `go test` line,
        has its exit status discarded either way, so an exhausted retry leaves
        KUBEBUILDER_ASSETS empty -- and every envtest-backed test then skips
        while the target reports success.

        Read rather than run: exercising this target means running the
        operator's Go suite, and `make -n` is no help either, because a recipe
        line holding $(MAKE) is executed even under -n -- it runs the sub-make
        and then fails the guard rather than printing anything to assert on.
        """
        recipe = _makefile_recipe("test")
        self.assertNotIn(
            "$(shell",
            recipe,
            "the test target must not resolve the assets with $(shell ...), which "
            "discards the exit status",
        )
        self.assertIn("envtest-path", recipe, "the test target must go through envtest-path")
        self.assertNotRegex(
            recipe,
            r"KUBEBUILDER_ASSETS=\"\$\$\(.*go test",
            "resolving the path in a prefix assignment on the go test line discards "
            "the exit status as surely as $(shell ...) does; assign on a line of its own",
        )
        self.assertRegex(
            recipe,
            r"-x \"\$\$assets/kube-apiserver\"",
            "the resolved path must be checked for the binary it is supposed to "
            "hold: a setup-envtest that fails after printing nothing leaves it "
            "empty, and a stray line of make output leaves it non-empty and wrong",
        )
        self.assertIn(
            "--no-print-directory",
            recipe,
            "-s hides only the directory banners -C turns on implicitly; an "
            "explicit -w inherited through MAKEFLAGS puts them on the sub-make's "
            "stdout and into the captured path",
        )

    def test_the_oldest_crd_target_resolves_the_assets_safely(self):
        """`make test-crds-oldest-k8s` follows the same safe asset-resolution contract as `make test`."""
        recipe = _makefile_recipe(ENVTEST_OLDEST_TEST_TARGET)
        self.assertNotIn("$(shell", recipe)
        self.assertIn(ENVTEST_OLDEST_PATH_TARGET, recipe)
        self.assertNotRegex(recipe, r"KUBEBUILDER_ASSETS=\"\$\$\(.*go test")
        self.assertRegex(recipe, r"-x \"\$\$assets/kube-apiserver\"")
        self.assertIn("--no-print-directory", recipe)
        self.assertIn(ENVTEST_OLDEST_FLOOR_TEST, recipe)
        self.assertIn(ENVTEST_OLDEST_ADMIT_TEST, recipe)

    def test_the_recipe_keeps_stdout_clean(self):
        """Static half of the stdout contract the behaviour test exercises."""
        for target in ("envtest-path", ENVTEST_OLDEST_PATH_TARGET):
            with self.subTest(target=target):
                recipe = _recipe(target)
                echoes = list(QUOTED_ECHO.finditer(recipe))
                self.assertEqual(
                    len(echoes),
                    recipe.count("echo "),
                    "every echo in the recipe must be the quoted form this test can read "
                    "the redirect of; an unquoted one would be skipped silently",
                )
                for echo in echoes:
                    with self.subTest(echo=echo.group(0)):
                        self.assertIn(">&2", echo.group("tail"))


class EnvtestVersionIsDeclaredOnceTest(unittest.TestCase):
    """The workflow cache key reads the version rather than copying it."""

    def test_the_target_prints_the_makefile_value(self):
        printed = _make_ok(["-s", ENVTEST_VERSION_TARGET]).strip()
        self.assertEqual(
            printed,
            _declared_version(),
            "%s must print the version the Makefile declares, or the workflows key "
            "the cache on a version the tests never use" % ENVTEST_VERSION_TARGET,
        )
        self.assertEqual(len(printed.splitlines()), 1, "the workflows interpolate this into a key")

    def test_the_oldest_target_prints_the_makefile_value(self):
        printed = _make_ok(["-s", ENVTEST_OLDEST_VERSION_TARGET]).strip()
        self.assertEqual(
            printed,
            _declared_version(ENVTEST_OLDEST_VERSION_DECLARATION, ENVTEST_OLDEST_VERSION_VAR),
            "%s must print the oldest version the Makefile declares" % ENVTEST_OLDEST_VERSION_TARGET,
        )
        self.assertEqual(len(printed.splitlines()), 1, "the workflow interpolates this into a key")


class EnvtestCacheTest(unittest.TestCase):
    """Restored everywhere, written only on main."""

    def test_both_workflows_restore_the_cache(self):
        for name in ENVTEST_WORKFLOWS:
            with self.subTest(workflow=name):
                self.assertEqual(
                    len(_cache_steps(_load_workflow(name), "restore")),
                    1,
                    "%s must restore %s; without it every run of every pull request "
                    "re-fetches the tarball" % (name, ENVTEST_CACHE_PATH),
                )

    def test_saving_is_confined_to_main(self):
        """A pull-request ref that writes is invisible to other refs and still
        charges the one repository cache budget, which is over its limit."""
        for name in ENVTEST_WORKFLOWS:
            with self.subTest(workflow=name):
                saves = _cache_steps(_load_workflow(name), "save")
                self.assertEqual(len(saves), 1, "%s must have exactly one save step" % name)
                condition = saves[0]["if"]
                self.assertIn("github.ref == 'refs/heads/main'", condition)
                self.assertIn("github.event_name == 'push'", condition)
                self.assertIn(
                    "cache-hit != 'true'",
                    condition,
                    "%s re-uploads the entry it just restored without this" % name,
                )

    def test_the_two_workflows_agree_on_one_key(self):
        keys = set()
        for name in ENVTEST_WORKFLOWS:
            workflow = _load_workflow(name)
            for action in ("restore", "save"):
                for step in _cache_steps(workflow, action):
                    keys.add(re.sub(r"steps\.[\w-]+\.outputs", "steps.OUTPUT", step["with"]["key"]))
        self.assertEqual(
            len(keys),
            1,
            "the jobs must share one key so one entry serves both; got %r" % sorted(keys),
        )

    def test_the_key_is_derived_from_the_makefile_not_copied(self):
        for name in ENVTEST_WORKFLOWS:
            with self.subTest(workflow=name):
                steps = list(_steps(_load_workflow(name)))
                resolvers = [
                    step
                    for step in steps
                    if ENVTEST_VERSION_TARGET in str(step.get("run", ""))
                    and "GITHUB_OUTPUT" in str(step.get("run", ""))
                ]
                self.assertEqual(
                    len(resolvers),
                    1,
                    "%s must read the version from `make -s %s`" % (name, ENVTEST_VERSION_TARGET),
                )
                run = resolvers[0]["run"]
                self.assertNotRegex(
                    run,
                    r'echo\s+"[^"]*\$\(make',
                    "a failing make inside echo's argument leaves the step green and the "
                    "key version-less; assign first, then echo",
                )
                self.assertIn(
                    "steps.%s.outputs" % resolvers[0]["id"],
                    _cache_steps(_load_workflow(name), "restore")[0]["with"]["key"],
                )

    def test_the_restore_runs_before_the_fetch(self):
        """A restore placed after the fetch restores nothing in time."""
        for name in ENVTEST_WORKFLOWS:
            with self.subTest(workflow=name):
                steps = list(_steps(_load_workflow(name)))
                # The envtest restore by its path, as _cache_steps finds it: a
                # workflow may restore other caches first (a2a-test.yml's Go
                # cache), and the first restore alone says nothing about this one.
                restore_at = next(
                    i
                    for i, step in enumerate(steps)
                    if str(step.get("uses", "")).startswith("actions/cache/restore@")
                    and step.get("with", {}).get("path") == ENVTEST_CACHE_PATH
                )
                fetch_at = next(
                    i
                    for i, step in enumerate(steps)
                    if MAIN_ENVTEST_FETCH_PATTERN.search(str(step.get("run", "")))
                    and ENVTEST_VERSION_TARGET not in str(step.get("run", ""))
                )
                self.assertLess(restore_at, fetch_at, "%s restores the cache too late" % name)

    def test_oldest_envtest_cache_is_restored_derived_saved_on_main_and_ordered_before_fetch(self):
        """The oldest-K8s CRD admission check follows the same cache invariants as main envtest."""
        workflow = _load_workflow(ENVTEST_OLDEST_WORKFLOW)
        restores = _cache_steps(workflow, "restore", path=ENVTEST_OLDEST_CACHE_PATH)
        self.assertEqual(
            len(restores),
            1,
            "%s must restore %s" % (ENVTEST_OLDEST_WORKFLOW, ENVTEST_OLDEST_CACHE_PATH),
        )
        saves = _cache_steps(workflow, "save", path=ENVTEST_OLDEST_CACHE_PATH)
        self.assertEqual(
            len(saves),
            1,
            "%s must have exactly one save step for %s"
            % (ENVTEST_OLDEST_WORKFLOW, ENVTEST_OLDEST_CACHE_PATH),
        )
        save_if = saves[0]["if"]
        self.assertIn("github.ref == 'refs/heads/main'", save_if)
        self.assertIn("github.event_name == 'push'", save_if)
        self.assertIn("cache-hit != 'true'", save_if)
        self.assertEqual(
            restores[0]["with"]["key"],
            saves[0]["with"]["key"],
            "oldest envtest restore and save steps must agree on one key",
        )

        steps = list(_steps(workflow))
        resolvers = [
            step
            for step in steps
            if ENVTEST_OLDEST_VERSION_TARGET in str(step.get("run", ""))
            and "GITHUB_OUTPUT" in str(step.get("run", ""))
        ]
        self.assertEqual(
            len(resolvers),
            1,
            "%s must read the oldest version from `make -s %s`"
            % (ENVTEST_OLDEST_WORKFLOW, ENVTEST_OLDEST_VERSION_TARGET),
        )
        self.assertNotRegex(
            resolvers[0]["run"],
            r'echo\s+"[^"]*\$\(make',
            "assign first, then echo so a failing make cannot leave the key version-less",
        )
        self.assertIn("steps.%s.outputs" % resolvers[0]["id"], restores[0]["with"]["key"])

        restore_at = next(
            i
            for i, step in enumerate(steps)
            if str(step.get("uses", "")).startswith("actions/cache/restore@")
            and step.get("with", {}).get("path") == ENVTEST_OLDEST_CACHE_PATH
        )
        fetch_at = next(
            i
            for i, step in enumerate(steps)
            if OLDEST_ENVTEST_FETCH_PATTERN.search(str(step.get("run", "")))
            and ENVTEST_OLDEST_VERSION_TARGET not in str(step.get("run", ""))
        )
        self.assertLess(
            restore_at,
            fetch_at,
            "%s restores the oldest envtest cache after %s"
            % (ENVTEST_OLDEST_WORKFLOW, ENVTEST_OLDEST_TEST_TARGET),
        )


class DownloadCheckerTest(unittest.TestCase):
    """The guard itself, against text the repository does not contain.

    Without these, a checker that silently matches nothing passes exactly as a
    working one does.
    """

    def test_it_catches_every_spelling_of_writing_to_a_file(self):
        planted = "\n".join(
            [
                'RUN curl -fL -o /tmp/a.tgz "https://example.invalid/a.tgz"',
                'RUN curl -fL --output /tmp/b.tgz "https://example.invalid/b.tgz"',
                'RUN curl -fL "https://example.invalid/c.tgz" > /tmp/c.tgz',
            ]
        )
        self.assertEqual(unretried_downloads(planted), [1, 2, 3])

    def test_it_passes_a_retried_download(self):
        self.assertEqual(
            unretried_downloads(
                'RUN curl -fL --retry 5 --retry-all-errors -o /tmp/a.tgz "https://example.invalid/a.tgz"'
            ),
            [],
        )

    def test_it_catches_a_half_retried_download(self):
        """Each flag alone, since each leaves a real failure unretried.

        A count with no `--retry-all-errors` does not survive a connection
        reset, and `--retry-all-errors` with no count retries nothing -- and
        the second is invisible to a substring test for `--retry`, which its
        own spelling satisfies.
        """
        planted = "\n".join(
            [
                'RUN curl -fL --retry 5 -o /tmp/a.tgz "https://example.invalid/a.tgz"',
                'RUN curl -fL --retry-all-errors -o /tmp/b.tgz "https://example.invalid/b.tgz"',
            ]
        )
        self.assertEqual(unretried_downloads(planted), [1, 2])

    def test_it_exempts_a_piped_download(self):
        self.assertEqual(
            unretried_downloads(
                "RUN curl -sSL https://example.invalid/key.gpg | gpg --dearmor -o /etc/k.gpg"
            ),
            [],
        )

    def test_it_accepts_a_retry_count_held_in_a_variable(self):
        """What naming the constant looks like, which ci-env.sh does."""
        self.assertEqual(
            unretried_downloads(
                'curl -fsSL --retry "$HELM_DOWNLOAD_RETRIES" --retry-all-errors '
                '"https://example.invalid/a.tgz" -o /tmp/a.tgz'
            ),
            [],
        )

    def test_it_catches_a_retry_count_of_zero(self):
        """`--retry 0` is curl's default, so it is the flag without the retry."""
        self.assertEqual(
            unretried_downloads(
                'RUN curl -fL --retry 0 --retry-all-errors -o /tmp/a.tgz "https://example.invalid/a"'
            ),
            [1],
        )

    def test_a_separator_inside_quotes_does_not_end_the_command(self):
        """A `;` in a header value is data, not a command boundary.

        Read as a boundary it cuts the command off before its URL, and the
        fetch disappears from the walk entirely -- which is worse than being
        misread, because nothing reports it.
        """
        self.assertEqual(
            unretried_downloads(
                'RUN curl -fL -H "Accept: application/json;q=0.9" '
                '-o /tmp/a.json "https://example.invalid/a"'
            ),
            [1],
        )

    def test_it_ignores_a_commented_out_download(self):
        """A commented-out fetch is not a fetch, and failing on one is noise."""
        self.assertEqual(
            unretried_downloads(
                '# RUN curl -fL -o /tmp/a.tgz "https://example.invalid/a.tgz"\n'
                '  # curl -fL "https://example.invalid/b.tgz" > /tmp/b.tgz'
            ),
            [],
        )

    def test_it_does_not_mistake_a_nearby_bar_for_a_pipeline(self):
        """The two shapes that read as a pipe but consume nothing curl wrote.

        `||` is an or-list, and a pipe further along an `&&` chain belongs to
        the command it follows. Both leave the fetch's own bytes in a file, so
        both can retry -- and the `&&` chain is the house style in these files,
        which makes waving one through the way the guard quietly stops working.
        """
        planted = "\n".join(
            [
                'RUN curl -fL -o /tmp/a.tgz "https://example.invalid/a.tgz" || exit 1',
                'RUN curl -fL -o /tmp/b.tgz "https://example.invalid/b.tgz" && '
                "sha256sum /tmp/b.tgz | tee /tmp/b.sha",
            ]
        )
        self.assertEqual(unretried_downloads(planted), [1, 2])

    def test_it_reads_a_fetch_written_across_continuations(self):
        """One command to the shell must be one command to the guard.

        Split over continuation lines, no physical line holds both `curl` and
        the URL, so a line-based walk sees no fetch at all -- and reports the
        file clean rather than reporting the fetch.
        """
        planted = "\n".join(
            [
                "RUN curl -fL \\",
                "    -o /tmp/a.tgz \\",
                '    "https://example.invalid/a.tgz"',
            ]
        )
        self.assertEqual(unretried_downloads(planted), [1])

    def test_it_checks_each_command_in_a_chain_on_its_own(self):
        """A retry on one command is not a retry on the next.

        Both Dockerfiles install several tools in one `&&` chain, so reading
        the chain whole lets the first fetch's flags cover a later one that has
        none.
        """
        planted = (
            'RUN curl -fL --retry 5 --retry-all-errors -o /tmp/a.tgz "https://example.invalid/a" && \\\n'
            '    curl -fL -o /tmp/b.tgz "https://example.invalid/b"'
        )
        self.assertEqual(unretried_downloads(planted), [2])

    def test_it_ignores_lines_that_fetch_nothing(self):
        self.assertEqual(unretried_downloads("RUN apt-get install -y curl\nRUN echo https://x"), [])


class ShippedDownloadsRetryTest(unittest.TestCase):
    """Every download in DOWNLOAD_SOURCES that writes to a file retries."""

    def test_no_unretried_downloads(self):
        for source in DOWNLOAD_SOURCES:
            with self.subTest(source=source.name):
                unretried = unretried_downloads(source.read_text())
                self.assertEqual(
                    unretried,
                    [],
                    "%s downloads without a retry at line(s) %s, so a CDN blip fails "
                    "the build or the job (#1603)" % (source, unretried),
                )

    def test_the_walk_actually_reaches_the_downloads(self):
        """A floor, so a walk that matches nothing cannot report success."""
        fetches = [
            fetch for source in DOWNLOAD_SOURCES for fetch in network_fetches(source.read_text())
        ]
        self.assertGreaterEqual(
            len(fetches),
            6,
            "expected at least the apt key, gh, uv, helm, ci-env helm and shellcheck "
            "fetches; a walk finding fewer is matching the wrong shape",
        )
        exempt = [number for number, _, piped in fetches if piped]
        self.assertEqual(
            exempt,
            [],
            "no fetch is exempt as a pipeline today (the Cloud SDK apt key was the "
            "last, and fetches to a file now); %s are, so either a download needs "
            "rewriting to fetch to a file first or the separator scan is reading a "
            "shape wrong" % (exempt,),
        )


class GitHubReleaseRetryCheckerTest(unittest.TestCase):
    """The floor check, against text the repository does not contain."""

    def test_curl_backoff_doubles_from_one_second(self):
        self.assertEqual(curl_retry_seconds("-fL --retry 5 --retry-all-errors"), 31)
        self.assertEqual(curl_retry_seconds("-fL --retry 8 --retry-all-errors"), 255)

    def test_a_fixed_delay_replaces_the_backoff(self):
        self.assertEqual(curl_retry_seconds("--retry 6 --retry-delay 40"), 240)
        self.assertEqual(curl_retry_seconds("--retry 8 --retry-delay 0"), 255)

    def test_a_max_time_only_caps_the_wait(self):
        self.assertEqual(curl_retry_seconds("--retry 8 --retry-max-time 30"), 30)
        self.assertEqual(curl_retry_seconds("--retry 5 --retry-max-time 300"), 31)
        self.assertEqual(curl_retry_seconds("--retry 8 --retry-max-time 0"), 255)

    def test_a_count_it_cannot_read_has_no_wait(self):
        self.assertIsNone(curl_retry_seconds('--retry "$RETRIES" --retry-all-errors'))
        self.assertIsNone(curl_retry_seconds("--retry-all-errors"))

    def test_it_flags_only_github_release_downloads_under_the_floor(self):
        planted = "\n".join(
            [
                'RUN curl -fL --retry 5 --retry-all-errors -o /tmp/a "https://github.com/o/r/releases/download/v1/a"',
                'RUN curl -fL --retry 8 --retry-all-errors -o /tmp/b "https://github.com/o/r/releases/download/v1/b"',
                'RUN curl -fL --retry 8 --retry-max-time 60 --retry-all-errors -o /tmp/c "https://github.com/o/r/releases/download/v1/c"',
                'RUN curl -fL --retry 5 --retry-all-errors -o /tmp/d "https://dl.k8s.io/release/v1/d"',
                'RUN curl -fL --retry "$N" --retry-all-errors -o /tmp/e "https://github.com/o/r/releases/download/v1/e"',
            ]
        )
        self.assertEqual(short_github_release_retries(planted), [1, 3, 5])


class ShippedGitHubReleaseRetryTest(unittest.TestCase):
    """Every GitHub release download in the image builds retries past the floor."""

    def test_no_short_github_release_retries(self):
        for source in IMAGE_BUILDS:
            with self.subTest(source=source.name):
                short = short_github_release_retries(source.read_text())
                self.assertEqual(
                    short,
                    [],
                    "%s downloads a GitHub release asset at line(s) %s with less than %d "
                    "seconds of curl backoff, which one runner's run of 504s outlasted "
                    "on 2026-11-05; `--retry 8` gives 255" % (source, short, GITHUB_RELEASE_RETRY_FLOOR_SECONDS),
                )

    def test_the_floor_reads_every_github_release_download(self):
        """Every release URL is on a curl line the walk reads.

        A wget loop, an ADD or a piped curl anywhere else would pass both checks
        unseen.
        """
        for source in IMAGE_BUILDS:
            with self.subTest(source=source.name):
                unread = []
                for command, marks in _joined_commands(source.read_text()):
                    curl = [own_text for _, own_text, piped in network_fetches(command) if not piped]
                    read = sum(len(GITHUB_RELEASE_DOWNLOAD.findall(own_text)) for own_text in curl)
                    if len(GITHUB_RELEASE_DOWNLOAD.findall(command)) > read:
                        unread.append(marks[0][1])
                self.assertEqual(
                    unread,
                    [],
                    "%s fetches a GitHub release asset in the instruction at line(s) %s in a way the "
                    "floor cannot read, such as wget, ADD or a piped curl: fetch it to a file with curl" % (source, unread),
                )

    def test_the_walk_actually_reaches_the_github_release_downloads(self):
        """A floor, so a walk that matches nothing cannot report success."""
        found = [
            own_text
            for source in IMAGE_BUILDS
            for _, own_text, _ in network_fetches(source.read_text())
            if GITHUB_RELEASE_DOWNLOAD.search(own_text)
        ]
        self.assertGreaterEqual(
            len(found),
            1,
            "expected at least the uv download; a walk "
            "finding fewer is matching the wrong shape",
        )


class GoInstallRetryTest(unittest.TestCase):
    """go-install-tool retries `go install`, the fetch #1603 left unretried (#3029).

    The operator's Run Tests job failed 92 seconds in, before any test ran,
    when the checksum database answered one tile read with an HTTP/2 stream
    error while `go install` verified a dependency of setup-envtest. The
    envtest binary download beside it had the retry; this fetch did not. As
    with RetryLoopBehaviourTest, the recipe is run against a stub and the
    calls counted, because a retry loop deleted from the macro fails no build.
    """

    STUB_VERSION = "test-stub"
    BINARY = "setup-envtest-stub"

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="go-install-retry-")).resolve()
        self.localbin = self.tmp / "bin"
        self.localbin.mkdir()
        self.calls = self.tmp / "calls"
        self.calls.write_text("")
        self.toolchain = self.tmp / "toolchain"
        self.toolchain.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_go(self, failures):
        _executable(self.toolchain / "go", GO_INSTALL_STUB % {"calls": self.calls, "failures": failures, "error": GO_INSTALL_ERROR, "binary": self.BINARY})

    def _run(self, attempts=STUB_ATTEMPTS, delay=0):
        return _make(
            ["-s", "envtest"],
            env={
                "ENVTEST": str(self.localbin / self.BINARY),
                "ENVTEST_VERSION": self.STUB_VERSION,
                "LOCALBIN": str(self.localbin),
                "ENVTEST_DOWNLOAD_ATTEMPTS": attempts,
                "ENVTEST_RETRY_DELAY_SECONDS": delay,
            },
            extra_env={"PATH": "%s%s%s" % (self.toolchain, os.pathsep, os.environ["PATH"])},
        )

    def _call_count(self):
        return len(self.calls.read_text().splitlines())

    def _installed(self):
        link = self.localbin / self.BINARY
        return link.is_symlink() and os.readlink(link) == str(self.localbin / ("%s-%s" % (self.BINARY, self.STUB_VERSION)))

    def test_a_failing_install_is_attempted_the_configured_number_of_times(self):
        self._write_go(NEVER_SUCCEEDS)
        result = self._run()
        self.assertEqual(self._call_count(), STUB_ATTEMPTS, "the recipe should have retried up to the ceiling, stderr was:\n%s" % result.stderr)
        self.assertNotEqual(result.returncode, 0, "exhausting the attempts must fail the target")
        self.assertFalse(self._installed(), "nothing must be linked after a failed install")

    def test_it_stops_at_the_first_success_and_links_the_binary(self):
        self._write_go(2)
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._call_count(), 3, "it should stop at the first success")
        self.assertTrue(self._installed(), "the versioned binary and its link should be in place")
        self.assertEqual(result.stdout, "", "the retry notices must stay off stdout; got %r" % result.stdout)

    def test_a_first_try_success_installs_once(self):
        self._write_go(0)
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._call_count(), 1)
        self.assertTrue(self._installed())

    def test_an_empty_ceiling_fails_before_the_first_install(self):
        self._write_go(0)
        result = self._run(attempts="")
        self.assertNotEqual(result.returncode, 0, "an empty ceiling must be refused, not read as infinite")
        self.assertEqual(self._call_count(), 0, "the guard runs before the first install")
        self.assertIn("ENVTEST_DOWNLOAD_ATTEMPTS", result.stderr)

    def test_it_waits_between_attempts(self):
        """The backoff, which asserting on recipe text cannot see: with the
        `sleep` line gone the attempts fire back to back and a stream error
        that lasts a second defeats all four."""
        self._write_go(1)
        started = time.monotonic()
        result = self._run(attempts=2, delay=1)
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._call_count(), 2)
        self.assertGreaterEqual(elapsed, 1.0, "two attempts with a 1s delay should take at least a second")

    def test_a_padded_or_signed_delay_is_refused_before_the_first_install(self):
        for delay in BAD_DELAYS:
            with self.subTest(delay=delay):
                self._write_go(1)
                self.calls.write_text("")
                result = self._run(delay=delay)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self._call_count(), 0, "the guard runs before the first install")
                self.assertIn("digits only", result.stderr)

    def test_a_leading_zero_delay_is_read_as_decimal(self):
        # As for the envtest loop: `08` must give the 8 s, 16 s schedule, not
        # a bad octal literal that ends the recipe after the first sleep.
        self._write_go(2)
        sleeps = self.tmp / "sleeps"
        sleeps.write_text("")
        _executable(self.toolchain / "sleep", SLEEP_RECORDER_STUB % sleeps)
        result = self._run(attempts=3, delay=LEADING_ZERO_DELAY)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._call_count(), 3, "the loop must survive its first doubling")
        self.assertTrue(self._installed())
        self.assertEqual(sleeps.read_text().split(), LEADING_ZERO_SCHEDULE)

    def test_every_installer_goes_through_the_retry(self):
        # Three targets share the macro; a retry added to one copy of the
        # recipe and not the macro would leave the other two as they were.
        for target, variable in GO_INSTALL_TARGETS:
            with self.subTest(target=target):
                recipe = _make(["-n", target], env={variable: str(self.tmp / target)}).stdout
                self.assertRegex(recipe, r"while ! GOBIN=.* go install", "%s does not install through the retrying macro" % target)
                self.assertIn("retrying in", recipe, "%s has the loop but not its notice" % target)


class NatsCliInstallRetryTest(unittest.TestCase):
    """a2a-test.yml's nats CLI step retries its `go install` on the Makefile's schedule.

    The step is a `run:` block, which no Makefile macro covers and
    `DOWNLOAD_SOURCES` does not read, so its loop is run here: the block is
    lifted out of the workflow and executed under the shell GitHub gives it,
    with a stub `go` that fails a set number of installs and a stub `sleep`
    that records the delay instead of waiting.
    """

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="nats-cli-retry-")).resolve()
        self.calls = self.tmp / "calls"
        self.calls.write_text("")
        self.sleeps = self.tmp / "sleeps"
        self.sleeps.write_text("")
        self.toolchain = self.tmp / "toolchain"
        self.toolchain.mkdir()
        step = next(
            step for step in _steps(_load_workflow(NATS_CLI_WORKFLOW)) if step.get("name") == NATS_CLI_STEP
        )
        self.script = self.tmp / "step.sh"
        self.script.write_text(step["run"])

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, failures):
        _executable(self.toolchain / "go", GO_INSTALL_STUB % {"calls": self.calls, "failures": failures, "error": GO_INSTALL_ERROR, "binary": "nats"})
        _executable(self.toolchain / "sleep", SLEEP_STUB % self.sleeps)
        env = dict(os.environ, PATH="%s%s%s" % (self.toolchain, os.pathsep, os.environ["PATH"]), GOBIN=str(self.tmp))
        return subprocess.run(["bash", "-e", str(self.script)], capture_output=True, text=True, env=env, timeout=MAKE_TIMEOUT_SECONDS)

    def _calls(self):
        return len(self.calls.read_text().splitlines())

    def _delays(self):
        return [int(line) for line in self.sleeps.read_text().split()]

    def test_a_failing_install_stops_at_the_makefile_ceiling_with_its_doubling_delay(self):
        # The schedule is read from k8s-operator/Makefile, not from a copy
        # here: a change to either tunable there reads red until the step
        # follows it.
        attempts, delay = _declared_retry_schedule()
        result = self._run(NEVER_SUCCEEDS)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self._calls(), attempts, result.stdout + result.stderr)
        self.assertEqual(self._delays(), [delay * 2**i for i in range(attempts - 1)], "the step's delays should follow the Makefile's")
        self.assertIn("::error::", result.stdout)

    def test_it_stops_at_the_first_success(self):
        _, delay = _declared_retry_schedule()
        result = self._run(2)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self._calls(), 3)
        self.assertEqual(self._delays(), [delay, delay * 2])


class OperatorModuleDownloadRetryTest(unittest.TestCase):
    """python-tests.yml downloads the operator module's dependencies first, retried (#4800).

    The injector seam's `go test` fetched the watcher package's modules from
    the module proxy inside the test, and one failed fetch failed it with
    nothing but "[setup failed]" on stdout. Every job that sets Go up now
    downloads the operator module's dependencies first, in a step of its own,
    on the Makefile's retry schedule. A job without the step, or a step without
    its loop, fails no build and reports green until the next bad minute, so
    the step is found in every such job and each copy's loop is run the way
    NatsCliInstallRetryTest runs the nats CLI step.
    """

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="module-download-retry-")).resolve()
        self.calls = self.tmp / "calls"
        self.sleeps = self.tmp / "sleeps"
        self.toolchain = self.tmp / "toolchain"
        self.toolchain.mkdir()
        jobs = _load_workflow(MODULE_DOWNLOAD_WORKFLOW)["jobs"]
        self.go_jobs = {
            name: job.get("steps", [])
            for name, job in jobs.items()
            if any(str(step.get("uses", "")).startswith(SETUP_GO_ACTION) for step in job.get("steps", []))
        }

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _download_step(self, steps):
        found = [step for step in steps if step.get("name") == MODULE_DOWNLOAD_STEP]
        self.assertEqual(len(found), 1, "the job should have exactly one %r step" % MODULE_DOWNLOAD_STEP)
        return found[0]

    def _run(self, step, failures):
        self.calls.write_text("")
        self.sleeps.write_text("")
        _executable(self.toolchain / "go", GO_MOD_DOWNLOAD_STUB % {"calls": self.calls, "failures": failures})
        _executable(self.toolchain / "sleep", SLEEP_STUB % self.sleeps)
        script = self.tmp / "step.sh"
        script.write_text(step["run"])
        env = dict(os.environ, PATH="%s%s%s" % (self.toolchain, os.pathsep, os.environ["PATH"]))
        return subprocess.run(["bash", "-e", str(script)], capture_output=True, text=True, env=env, timeout=MAKE_TIMEOUT_SECONDS)

    def _calls(self):
        return len(self.calls.read_text().splitlines())

    def _delays(self):
        return [int(line) for line in self.sleeps.read_text().split()]

    def test_every_job_that_sets_go_up_downloads_in_the_operator_module_before_its_sweep(self):
        missing = sorted(set(MODULE_DOWNLOAD_JOBS) - set(self.go_jobs))
        self.assertEqual(missing, [], "jobs that run the sweep no longer set Go up: %s" % ", ".join(missing))
        for name, steps in self.go_jobs.items():
            with self.subTest(job=name):
                download = steps.index(self._download_step(steps))
                setup_go = [i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith(SETUP_GO_ACTION)]
                sweep = [i for i, step in enumerate(steps) if tuple(str(step.get("run", "")).split()[:2]) in SWEEP_COMMANDS]
                self.assertEqual(len(sweep), 1, "the job should run the sweep in exactly one step")
                self.assertLess(max(setup_go), download, "the download runs before Go is set up")
                self.assertLess(download, sweep[0], "the download runs after the sweep whose seam test needs it")
                self.assertEqual(
                    steps[download].get("working-directory"),
                    OPERATOR_DIR.relative_to(REPO_ROOT).as_posix(),
                    "the download runs outside the operator module the seam test builds in",
                )

    def test_no_job_skips_its_download_or_runs_on_past_a_failed_one(self):
        for name, steps in self.go_jobs.items():
            with self.subTest(job=name):
                step = self._download_step(steps)
                self.assertNotIn("if", step, "a job that skips the download can save a cache entry with no modules")
                self.assertNotIn("continue-on-error", step, "a failed download must fail its job, not leave the fetch to the seam test")

    def test_a_failing_download_stops_at_the_makefile_ceiling_with_its_doubling_delay(self):
        attempts, delay = _declared_retry_schedule()
        for name, steps in self.go_jobs.items():
            with self.subTest(job=name):
                result = self._run(self._download_step(steps), NEVER_SUCCEEDS)
                self.assertNotEqual(result.returncode, 0, "exhausting the attempts must fail the step")
                self.assertEqual(self._calls(), attempts, result.stdout + result.stderr)
                self.assertEqual(self._delays(), [delay * 2**i for i in range(attempts - 1)], "the step's delays should follow the Makefile's")
                self.assertIn("::error::", result.stdout)

    def test_it_stops_at_the_first_success_with_a_warning_per_retry(self):
        _, delay = _declared_retry_schedule()
        for name, steps in self.go_jobs.items():
            with self.subTest(job=name):
                result = self._run(self._download_step(steps), 2)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self._calls(), 3, "it should stop at the first success")
                self.assertEqual(self._delays(), [delay, delay * 2])
                self.assertEqual(result.stdout.count("::warning::"), 2, "each retry should leave a warning, the record of a rescued attempt")


class TerraformInitRetryTest(unittest.TestCase):
    """validate.yml's Terraform step retries `terraform init` alone, on the Makefile's schedule (#5142).

    No directory the step walks commits a lock file, so each `terraform init`
    downloads its providers, and one connection reset during a download failed
    the step on main. The step is a `run:` block, so its loop is run the way
    NatsCliInstallRetryTest runs the nats CLI step: lifted out of the workflow
    and executed under `bash -e` in a fixture tree, with a stub `terraform` and
    a stub `sleep`. fmt and validate make no network call, so a failure in
    either is a verdict, and each still runs once.
    """

    STEP = TERRAFORM_STEP
    #: The calls the step makes before the first init: the validate job's
    #: step checks formatting first, the floor job's does not.
    LEADING = ["fmt checkout"]

    def setUp(self):
        steps = [step for step in _steps(_load_workflow(TERRAFORM_WORKFLOW)) if step.get("name") == self.STEP]
        self.assertEqual(len(steps), 1, "%s should have exactly one %r step" % (TERRAFORM_WORKFLOW, self.STEP))
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="terraform-init-retry-")).resolve()
        self.calls = self.tmp / "calls"
        self.sleeps = self.tmp / "sleeps"
        self.toolchain = self.tmp / "toolchain"
        self.toolchain.mkdir()
        self.checkout = self.tmp / TERRAFORM_FIXTURE_ROOT
        for directory in TERRAFORM_FIXTURE_DIRS:
            (self.checkout / directory).mkdir(parents=True)
        (self.checkout / TERRAFORM_FIXTURE_FILE).write_text("")
        self.script = self.tmp / "step.sh"
        self.script.write_text(steps[0]["run"])

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, init_failures, fmt_status=0, validate_status=0):
        self.calls.write_text("")
        self.sleeps.write_text("")
        _executable(
            self.toolchain / "terraform",
            TERRAFORM_STUB % {"calls": self.calls, "failures": init_failures, "fmt_status": fmt_status, "validate_status": validate_status},
        )
        _executable(self.toolchain / "sleep", SLEEP_STUB % self.sleeps)
        env = dict(os.environ, PATH="%s%s%s" % (self.toolchain, os.pathsep, os.environ["PATH"]))
        return subprocess.run(["bash", "-e", str(self.script)], cwd=self.checkout, capture_output=True, text=True, env=env, timeout=MAKE_TIMEOUT_SECONDS)

    def _calls(self):
        return self.calls.read_text().splitlines()

    def _delays(self):
        return [int(line) for line in self.sleeps.read_text().split()]

    def test_a_failing_init_stops_at_the_makefile_ceiling_with_its_doubling_delay(self):
        attempts, delay = _declared_retry_schedule()
        result = self._run(NEVER_SUCCEEDS)
        self.assertNotEqual(result.returncode, 0, "exhausting the attempts must fail the step")
        self.assertEqual(self._calls(), self.LEADING + ["init alpha"] * attempts, result.stdout + result.stderr)
        self.assertEqual(self._delays(), [delay * 2**i for i in range(attempts - 1)], "the step's delays should follow the Makefile's")
        self.assertIn("::error::", result.stdout)

    def test_each_directory_starts_its_schedule_afresh_and_stops_at_its_first_success(self):
        _, delay = _declared_retry_schedule()
        result = self._run(2)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self._calls(),
            self.LEADING + ["init alpha"] * 3 + ["validate alpha"] + ["init beta"] * 3 + ["validate beta"],
        )
        self.assertEqual(self._delays(), [delay, delay * 2] * 2)
        self.assertEqual(result.stdout.count("::warning::"), 4, "each retry should leave a warning, the record of a rescued attempt")

    def test_a_failing_fmt_or_validate_fails_the_step_without_a_retry(self):
        cases = [("validate", self.LEADING + ["init alpha", "validate alpha"])]
        if self.LEADING:
            cases.insert(0, ("fmt", self.LEADING))
        for verb, calls in cases:
            with self.subTest(verb=verb):
                result = self._run(0, **{"%s_status" % verb: 1})
                self.assertNotEqual(result.returncode, 0, "a failed %s must fail the step" % verb)
                self.assertEqual(self._calls(), calls, "%s makes no network call, so it runs once" % verb)
                self.assertEqual(self._delays(), [])


class TerraformFloorInitRetryTest(TerraformInitRetryTest):
    """The terraform-floor job's loop retries init on the same schedule."""

    STEP = TERRAFORM_FLOOR_STEP
    LEADING = []


class TerraformTestInitRetryScheduleTest(unittest.TestCase):
    """Makefile's `terraform-test` init retry tunables stay aligned with k8s-operator/Makefile's schedule (#9018)."""

    def test_root_makefile_declares_the_same_retry_schedule(self):
        self.assertEqual(
            _declared_retry_schedule(
                ROOT_MAKEFILE,
                (TERRAFORM_TEST_INIT_ATTEMPTS_VAR, TERRAFORM_TEST_RETRY_DELAY_VAR),
            ),
            _declared_retry_schedule(),
            "Makefile's %s and %s must stay aligned with k8s-operator/Makefile's %s and %s"
            % (
                TERRAFORM_TEST_INIT_ATTEMPTS_VAR,
                TERRAFORM_TEST_RETRY_DELAY_VAR,
                RETRY_ATTEMPTS_VAR,
                RETRY_DELAY_VAR,
            ),
        )


if __name__ == "__main__":
    unittest.main()
