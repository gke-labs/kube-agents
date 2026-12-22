---
# Claude Code loads this rule only beside files matching `paths`; Antigravity uses `trigger` and `description`.
paths:
  - "**/*_test.go"
  - "**/test_*.py"
  - "**/*_test.py"
  - "tests/**"
trigger: model_decision
description: "Writing and reviewing tests that do not fail at random: wait for the event not for time, no bound measured on an idle machine, no host state shared between tests, and the shell and fetch idioms that flake."
---

# Tests that do not fail at random

A test that fails once in a thousand runs fails on `main` several times a week: each test workflow
runs a few hundred times a day. Ten runs under `scripts/dev/repeat_under_load.sh`
([`pre_pr_review.md`](pre_pr_review.md), "Repeat a new or changed test") catch a test that fails
often and almost never one that fails that rarely, so the author and the reviewer catch the rest by
reading. Of the fixes that closed a `ci:flaky` issue through 2026-12-22, about half changed one of
the first two shapes below, and in most the fix said the same thing: the test passed on an idle
machine, where the window is a few milliseconds.

These rules bind a test you write or change, and a reviewer reads a new or changed test against
them. They do not ask for a sweep of the tests already here.

## Ask one question of every wait

**What event does the test wait for, and is that event the thing it asserts?** A test goes wrong in
two ways.

It waits for time. A `time.Sleep`, a `time.sleep`, a retry window or a deadline of a few hundred
milliseconds stands in for "the handler has run by now". On a loaded runner it has not.

- Wait for the event: a channel the code under test closes, a hook, a log line it writes after the
  step, a poll of the state with a deadline long enough that only a hang reaches it.
- A deadline in a test exists to end a hang. Give it tens of seconds. A short deadline that the
  test also depends on for its result is the bug, however generous it looked when measured.
- Do not assert an upper bound on elapsed wall clock time. Count the calls, the requests or the
  passes over the input instead. Where the claim is about growth, compare two input sizes by a
  count; where only time can show it, use process CPU time and a ratio with a wide margin, and
  measure the margin under coverage and under load, which is where the test runs.

It waits for the wrong event. The test treats one event as proof of another: a log line written
while a batch is applied as proof that the record is written, an acknowledgement as proof of the
write behind it, a bound listener as proof that the routes have formed, a `Subscribe` call as proof
that the server holds the subscription, a response as proof that the server released what the
request held. The two are a few microseconds apart on an idle machine.

- Wait for the effect the assertion reads, not for the step before it.
- A read that follows an asynchronous step is a poll with a deadline, not one read.
- Flush a client's subscription before another client publishes to it.
- A test that needs code to be inside a window (a second caller during a first caller's wait, a
  signal during a write) puts it there with a hook or a barrier. A test that relies on the
  scheduler to land in the window passes when the window is missed and proves nothing then.

## Share nothing with the host or with another test

- **Ports.** Do not pick a port by binding and closing a listener and then use the number later:
  another test takes it in between. Bind once and hand the listener over, or hold the port until
  the server under test binds it.
- **Process ids.** No fixed process id stands for "a process that does not exist".
- **Files.** A test writes under its own temporary directory, including what a tool it starts
  writes by default (a git repository's background maintenance, a cache).
- **Process-wide state.** A test that changes an environment variable, a package-level variable or
  a class attribute puts it back, and does not run in parallel with the tests that read it. A test
  that passes alone and fails after another class left state behind is this.
- **A buffer two goroutines or threads write** has a lock, in the test as in the product.

## Shell and subprocess tests

- Under `pipefail`, do not feed `grep -q` or `head` from a pipe: the reader exits early and the
  writer dies of `SIGPIPE` whenever its output does not fit one write. Read from a here-string or a
  file.
- Do not check a process and then read it (`kill -0` and then `/proc/<pid>/status`, `grep` and then
  `cat` of a file a loop rewrites). Read once and decide from what was read.
- Send a signal when the child says it is ready for it (a line it prints from inside its handler's
  scope), not after a nap.
- Bash's `SECONDS` counts whole seconds. It is not a stopwatch.

## A fetch has a retry

A step in a workflow, a `Makefile` recipe or a `Dockerfile` that fetches from another service
(`curl`, `go install`, `terraform init`, `pip install` of a VCS pin, an image pull, an artifact
download) retries, or reads from a mirror. One call with no retry fails the job on a bad second at
the other end ([`github_actions.md`](github_actions.md)).

## When the test is right

About one flaky test in seven had found a race in the product. Before changing a test that fails at
random, rule that out: read what the failing run saw, and ask whether a user could reach the same
order of events. If so the fix is in the product and the test stays as it is.
