---
# Claude Code loads this rule only beside files matching `paths`; Antigravity uses `trigger` and `description`.
paths:
  - "**/*_test.go"
  - "**/test_*.py"
  - "**/*_test.py"
  - "tests/**"
trigger: model_decision
description: "Writing and reviewing tests that do not fail at random: wait for the event not for time, no bound measured on an idle machine, no host state shared between tests, and the shell idioms that flake."
---

# Tests that do not fail at random

A test that fails once in a thousand runs fails in CI several times a week, on other people's pull requests and in the merge queue: each test workflow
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
- Count the calls, the requests or the passes over the input instead of asserting an upper bound
  on elapsed wall clock time. Where the claim is about growth, compare two input sizes by a count.
  Where only time can show it, the test is serial and says so in a `// Serial:` comment
  ([`pre_pr_review.md`](pre_pr_review.md), "Repeat a new or changed test"), and the bound has a
  wide margin measured under coverage and under load, which is where the test runs; process CPU
  time and a ratio hold better than a wall clock figure.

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

- **Ports.** A port picked by binding and closing a listener is free for another test to take
  before its use. Bind once and hand the listener over, or hold the port until the server under
  test binds it (`holdPort` in `a2a`). A test that has to free a port and bind it again is serial
  and says so in a `// Serial:` comment.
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

## When the test is right

About one flaky test in seven had found a race in the product. Before changing a test that fails at
random, rule that out: read what the failing run saw, and ask whether a user could reach the same
order of events. If so the fix is in the product and the test stays as it is.
