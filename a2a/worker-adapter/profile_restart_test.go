package workeradapter

// The tests of ProfileWorkerConfig.RestartAfterTask: a worker that ends after
// each task that reached its start, so that the kubelet starts its container
// again. A test stands in for the kubelet's restart with a second
// RunProfileWorker on the same bus, pod name and folders.

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// restartEndBound is how long a test waits for a worker to end after its
// task.
const restartEndBound = 20 * time.Second

// startRestartingWorker starts a worker that ends after each task, with pw's
// other settings, and returns its result once it is Ready.
func startRestartingWorker(t *testing.T, url string, harness []string, pw ProfileWorkerConfig) <-chan error {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	pw.RestartAfterTask = true
	var logBuf syncBuffer
	_, done := startWorkerWithReset(t, ctx, url, harness, pw, &logBuf, true)
	return done
}

// endedWithNoError waits for the worker's end. No error is exit code 0 of
// the container (cmd/worker-adapter).
func endedWithNoError(t *testing.T, done <-chan error) {
	t.Helper()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("the worker ended with %v, want no error", err)
		}
	case <-time.After(restartEndBound):
		t.Fatal("the worker did not end")
	}
}

// accepted offers task and fails the test unless the worker accepts it.
func accepted(t *testing.T, d *fakeDispatcher, task, text string, acceptSeconds int) {
	t.Helper()
	d.offer(task, profileSubmission(t, task, text, nil), acceptSeconds)
	if a := d.nextAccept(5 * time.Second); a.TaskID != task || !a.Accepted {
		t.Fatalf("answer = %+v, want an accept of %s", a, task)
	}
}

// entriesBelow lists every file and directory below dirs.
func entriesBelow(dirs ...string) []string {
	var out []string
	for _, dir := range dirs {
		_ = filepath.WalkDir(dir, func(p string, _ fs.DirEntry, err error) error {
			if err == nil && p != dir {
				out = append(out, p)
			}
			return nil
		})
	}
	return out
}

// The worker reads the setting from the env entry that the operator renders
// on the warm pool of a profile with the mark,
// A2A_PROFILE_RESTART_AFTER_TASK=true (k8s-operator's
// profileWorkerRestartAfterTaskEnv). Only the value true turns it on: the
// operator renders no other. The two modules share no constant, so each
// side's test names the literal.
func TestOnlyTheOperatorsEnvEntryTurnsRestartAfterTaskOn(t *testing.T) {
	for _, tc := range []struct {
		name, value string
		want        bool
	}{
		{"A2A_PROFILE_RESTART_AFTER_TASK", "true", true},
		{"A2A_PROFILE_RESTART_AFTER_TASK", "", false},
		{"A2A_PROFILE_RESTART_AFTER_TASK", "false", false},
		{"A2A_PROFILE_RESTART_AFTER_TASK", "1", false},
		{"A2A_PROFILE_RESTART_AFTER_TASK", "yes", false},
		{"A2A_PROFILE_RESTART_AFTER_TASK", "TRUE", false},
		// The one-shot setting of a Job's pod is another setting.
		{"PROFILE_WORKER_ONE_SHOT", "true", false},
	} {
		getenv := func(name string) string {
			if name == tc.name {
				return tc.value
			}
			return ""
		}
		if got := ProfileRestartAfterTask(getenv); got != tc.want {
			t.Errorf("with %s=%q the worker restarts after each task: %v, want %v", tc.name, tc.value, got, tc.want)
		}
	}
}

// The operator, a separate module, renders the entry under its own two
// constants. The name and the value in its source are the worker's: a change
// of one side's literal fails here.
func TestTheOperatorRendersTheWorkersRestartAfterTaskEntry(t *testing.T) {
	src, err := os.ReadFile(filepath.Join("..", "..", "k8s-operator", "internal", "controller", "agentprofile_pool.go"))
	if err != nil {
		t.Fatal(err)
	}
	for constant, want := range map[string]string{
		"profileWorkerRestartAfterTaskEnv": EnvProfileRestartAfterTask,
		"profileWorkerRestartAfterTaskOn":  profileRestartAfterTaskOn,
	} {
		m := regexp.MustCompile(`(?m)^\s*` + constant + `\s*=\s*"([^"]*)"$`).FindSubmatch(src)
		if m == nil {
			t.Errorf("the operator's source has no constant %s with a string value", constant)
			continue
		}
		if got := string(m[1]); got != want {
			t.Errorf("the operator's %s is %q, and the worker's is %q", constant, got, want)
		}
	}
}

// A worker that restarts its container after each task says so in each of its
// answers to an offer, an accept and a decline: the answer carries
// restartsAfterTask. The JSON of the answers of a worker without the setting
// does not have the key.
func TestOnlyAWorkerThatRestartsAfterEachTaskSaysSoInItsAnswers(t *testing.T) {
	for _, tc := range []struct {
		name     string
		restarts bool
	}{
		{"a worker that restarts after each task", true},
		{"a worker without the setting", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			url := startServer(t)
			d := newFakeDispatcher(t, url)
			// The answers as the worker sent them, beside the dispatcher's
			// decoded read.
			raw := make(chan []byte, 16)
			if _, err := d.nc.Subscribe(lib.DispatchAcceptSubject(pwProfile, pwTier, pwPod), func(m *nats.Msg) { raw <- m.Data }); err != nil {
				t.Fatal(err)
			}
			if err := d.nc.Flush(); err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			startProfileWorkerWith(t, ctx, profileWorkerConfig(t, url, stub(t, "exit 0")), ProfileWorkerConfig{Tier: pwTier, RestartAfterTask: tc.restarts})

			// A decline (the envelope is for another task), then an accept.
			d.offer("task-x", profileSubmission(t, "task-y", "wrong task", nil), 60)
			d.offer("task-answered", profileSubmission(t, "task-answered", "anything", nil), 60)
			for _, want := range []lib.DispatchAccept{{TaskID: "task-x"}, {TaskID: "task-answered", Accepted: true}} {
				var data []byte
				select {
				case data = <-raw:
				case <-time.After(5 * time.Second):
					t.Fatalf("no answer to the offer of %s", want.TaskID)
				}
				var got lib.DispatchAccept
				var keys map[string]json.RawMessage
				if err := json.Unmarshal(data, &got); err != nil {
					t.Fatalf("the answer %s does not parse: %v", data, err)
				}
				if err := json.Unmarshal(data, &keys); err != nil {
					t.Fatalf("the answer %s does not parse: %v", data, err)
				}
				if got.TaskID != want.TaskID || got.Accepted != want.Accepted {
					t.Fatalf("the answer %s, want task %s with accepted %v", data, want.TaskID, want.Accepted)
				}
				if _, hasKey := keys["restartsAfterTask"]; hasKey != tc.restarts || got.RestartsAfterTask != tc.restarts {
					t.Errorf("the answer %s: the key restartsAfterTask is there %v with the value %v, want both %v", data, hasKey, got.RestartsAfterTask, tc.restarts)
				}
			}
		})
	}
}

// A worker that restarts its container after each task ends with no error
// after one task, in this order: the final renewal, the reset of the paths,
// the end. The test holds the after-task reset open: at that point the final
// renewal is out and the worker still runs. A worker without the setting
// serves the next task instead: TestATasksFilesAreGoneBeforeTheNextTask and
// TestTheSecondTaskOnAWarmWorkerSeesNothingOfTheFirst hold that.
func TestAWorkerThatRestartsAfterEachTaskEndsAfterTheFinalRenewalAndTheReset(t *testing.T) {
	url := startServer(t)
	d := newFakeDispatcher(t, url)
	work := t.TempDir()
	left := filepath.Join(work, "notes.md")
	harness := stub(t, fmt.Sprintf(`
read first || exit 1
echo '{"type":"init","session":"s-stub","model":"m"}'
echo left > %s
echo '{"type":"result","text":"done"}'
`, left))
	resetStarted, resetMayRun := make(chan struct{}), make(chan struct{})
	var once sync.Once
	letResetRun := func() { once.Do(func() { close(resetMayRun) }) }
	defer letResetRun()
	done := startRestartingWorker(t, url, harness, ProfileWorkerConfig{
		ResetPaths: []string{work},
		resetHook: func(phase string) {
			if phase == "after-task" {
				close(resetStarted)
				<-resetMayRun
			}
		},
	})

	const task = "task-restart"
	accepted(t, d, task, "write a file", 5)
	d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task})
	select {
	case <-resetStarted:
	case err := <-done:
		t.Fatalf("the worker ended (%v) before the after-task reset started", err)
	case <-time.After(restartEndBound):
		t.Fatal("the after-task reset never started")
	}
	if _, final := drainLeases(d, task, 5*time.Second); !final {
		t.Error("the final renewal is not out when the after-task reset starts")
	}
	// An offer during the after-task reset gets a busy decline: the worker
	// accepts no task that its end would drop.
	const next = "task-during-reset"
	d.offer(next, profileSubmission(t, next, "a second task", nil), 5)
	if a := d.nextAccept(5 * time.Second); a.TaskID != next || a.Accepted || a.Reason != declineBusy {
		t.Errorf("answer during the after-task reset = %+v, want a busy decline of %s", a, next)
	}
	select {
	case err := <-done:
		t.Fatalf("the worker ended (%v) while the after-task reset still ran", err)
	default:
	}
	if _, err := os.Stat(left); err != nil {
		t.Fatalf("the task's file is not there before the reset (the test's premise): %v", err)
	}

	letResetRun()
	endedWithNoError(t, done)
	if rest := entriesBelow(work); len(rest) != 0 {
		t.Errorf("the worker ended with %v in its reset path, want the reset before the end", rest)
	}
	if got := foldTask(t, testClient(t, url), pwProfile, task); !got.Final || got.State != lib.StateCompleted {
		t.Errorf("the task = %s (final %v), want its own completed terminal", got.State, got.Final)
	}
}

// The worker ends only after a task that reached its start. It does not end
// when it lets go of a task before the start: with no confirm in the accept
// window, after an abandon before the confirm, and after a confirm that comes
// too late to run. In each case the worker still runs and accepts the next
// offer.
func TestAWorkerThatRestartsAfterEachTaskStaysAfterATaskThatNeverStarted(t *testing.T) {
	const (
		task = "task-never-started"
		// workerMargin is the worker's deadline margin in these tests
		// (startWorkerWithReset): the worker accepts an offer whose deadline
		// is further away than the margin, and it drops a confirm that comes
		// when the deadline is the margin away or nearer.
		workerMargin = time.Second
		// offerTries bounds the offers of one case.
		offerTries = 10
	)
	for _, tc := range []struct {
		name          string
		acceptSeconds int
		// slack is how far the offer's deadline is past the worker's margin.
		slack time.Duration
		// letGo makes the worker let the task go. tooLate is the clock time
		// from which a confirm is too late to run.
		letGo func(d *fakeDispatcher, tooLate time.Time)
	}{
		{"no confirm in the accept window", 1, time.Minute, func(*fakeDispatcher, time.Time) {}},
		// The accept window is longer than the test, so the abandon, and in
		// the last case the late confirm, is what lets the task go.
		{"an abandon before the confirm", 60, time.Minute, func(d *fakeDispatcher, _ time.Time) {
			d.send(lib.DispatchMessage{Type: lib.DispatchAbandon, TaskID: task, Reason: "queue-timeout - test"})
		}},
		// The confirm goes out at the clock time from which it is too late.
		// It reaches the worker at that time or later, so it is too late on
		// a machine of any speed.
		{"a confirm too late to run", 60, 1500 * time.Millisecond, func(d *fakeDispatcher, tooLate time.Time) {
			time.Sleep(time.Until(tooLate))
			d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task})
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			url := startServer(t)
			d := newFakeDispatcher(t, url)
			ran := filepath.Join(t.TempDir(), "ran")
			done := startRestartingWorker(t, url, stub(t, "touch "+ran+"\nexit 0\n"), ProfileWorkerConfig{})
			envelope, err := json.Marshal(profileSubmission(t, task, "never started", nil))
			if err != nil {
				t.Fatal(err)
			}
			// An offer that reaches the worker when its deadline is inside the
			// margin is declined as expired. The test then offers again with
			// a new deadline, so the accept does not depend on how fast the
			// offer arrives.
			var tooLate time.Time
			for try := 1; ; try++ {
				deadline := time.Now().Add(workerMargin + tc.slack)
				tooLate = deadline.Add(-workerMargin)
				d.send(lib.DispatchMessage{
					Type: lib.DispatchOffer, TaskID: task, Kind: lib.SubmitKindTop, Envelope: envelope,
					Deadline: deadline, LeaseSeconds: 3, RenewSeconds: 1, AcceptSeconds: tc.acceptSeconds,
				})
				a := d.nextAccept(5 * time.Second)
				if a.TaskID == task && a.Accepted {
					break
				}
				if a.TaskID != task || !strings.HasPrefix(a.Reason, "expired") || try == offerTries {
					t.Fatalf("answer %d = %+v, want an accept of %s", try, a, task)
				}
			}
			tc.letGo(d, tooLate)

			// The worker lets the task go and is free for the next offer.
			d.offerAccepted("task-next", profileSubmission(t, "task-next", "next", nil), 60)
			select {
			case err := <-done:
				t.Fatalf("the worker ended (%v) after a task that never started", err)
			default:
			}
			if _, err := os.Stat(ran); err == nil {
				t.Error("the harness ran for a task that never started (the test's premise)")
			}
		})
	}
}

// An abandon in the middle of a run: the task reached its start, so the
// worker ends with no error after the reset of its paths. The dispatcher
// writes the terminal of an abandoned task, and the worker writes none.
func TestAWorkerThatRestartsAfterEachTaskEndsAfterAnAbandonInTheMiddleOfARun(t *testing.T) {
	url := startServer(t)
	d := newFakeDispatcher(t, url)
	work := t.TempDir()
	left, running := filepath.Join(work, "notes.md"), filepath.Join(t.TempDir(), "running")
	harness := stub(t, fmt.Sprintf(`
read first || exit 1
echo '{"type":"init","session":"s-stub","model":"m"}'
echo left > %s
echo 1 > %s
sleep 60
echo '{"type":"result","text":"done"}'
`, left, running))
	done := startRestartingWorker(t, url, harness, ProfileWorkerConfig{ResetPaths: []string{work}})

	const task = "task-abandoned-in-its-run"
	accepted(t, d, task, "run long", 5)
	d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task})
	waitFileFor(t, running, 10*time.Second)
	if _, err := os.Stat(left); err != nil {
		t.Fatalf("the task's file is not there during its run (the test's premise): %v", err)
	}
	d.send(lib.DispatchMessage{Type: lib.DispatchAbandon, TaskID: task, Reason: "lease-expired - test"})
	endedWithNoError(t, done)
	if rest := entriesBelow(work); len(rest) != 0 {
		t.Errorf("the worker ended with %v in its reset path, want the reset before the end", rest)
	}
	if got := foldTask(t, testClient(t, url), pwProfile, task); got.Final {
		t.Errorf("the worker published a terminal (%s) for an abandoned task", got.State)
	}
}

// A reset that fails and a pod that can't run a harness end the worker with
// their own errors, exit code 1 of the container, also when the worker
// restarts its container after each task.
func TestAWorkerThatRestartsAfterEachTaskKeepsTheErrorOfAFailedResetAndOfABrokenPod(t *testing.T) {
	resetDir := filepath.Join(t.TempDir(), "work")
	if err := os.Mkdir(resetDir, 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("RESETDIR", resetDir)
	for _, tc := range []struct {
		name    string
		harness []string
		pw      ProfileWorkerConfig
		want    string
	}{
		{"a failed reset", stub(t, `
read first || exit 1
echo '{"type":"init","session":"s-stub","model":"m"}'
rm -rf "$RESETDIR"
echo '{"type":"result","text":"done"}'
`), ProfileWorkerConfig{ResetPaths: []string{resetDir}}, "workspace reset (after-task)"},
		{"a pod that can't run a harness", []string{filepath.Join(t.TempDir(), "no-such-harness")}, ProfileWorkerConfig{}, "can't run a harness"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			url := startServer(t)
			d := newFakeDispatcher(t, url)
			done := startRestartingWorker(t, url, tc.harness, tc.pw)
			const task = "task-ends-in-an-error"
			accepted(t, d, task, "anything", 5)
			d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task})
			select {
			case err := <-done:
				if err == nil || !strings.Contains(err.Error(), tc.want) {
					t.Errorf("the worker ended with %v, want an error naming %q", err, tc.want)
				}
			case <-time.After(restartEndBound):
				t.Fatal("the worker did not end")
			}
		})
	}
}

// After a worker ended, the kubelet starts the container again on the same
// emptyDirs. When the first worker ends, each reset path is empty: the
// after-task reset ran before the end. That includes the task's credential
// file and the copies that the task made of it. The next task, on the second
// start, finds no file in a reset path but the write-refusal record that the
// worker makes, empty, for the task that runs.
func TestTheTaskAfterARestartFindsNoFileAndNoCredentialOfTheTaskBefore(t *testing.T) {
	url := startServer(t)
	d := newFakeDispatcher(t, url)
	work, home, tokenDir := t.TempDir(), t.TempDir(), t.TempDir()
	tokenFile := filepath.Join(tokenDir, "token")
	const firstTaskToken = "proxy-token-of-the-first-task"
	harness := stub(t, fmt.Sprintf(`
read first || exit 1
echo '{"type":"init","session":"s-stub","model":"m"}'
case "$first" in
  *WRITEWORD*)
    mkdir -p %[1]s/sub && echo left > %[1]s/sub/notes.md &&
      echo left > %[2]s/.cache-file &&
      cp %[3]s/token %[3]s/copy-of-token &&
      cp %[3]s/token %[1]s/copy-of-token &&
      [ "$(cat %[1]s/copy-of-token)" = %[5]s ] &&
      echo '{"type":"result","text":"wrote"}' || echo '{"type":"result","text":"could not write"}' ;;
  *)
    found=$(find %[1]s %[2]s %[3]s -mindepth 1 ! \( -name %[4]s -empty \) | tr '\n' ' ')
    printf '{"type":"result","text":"found: %%s"}\n' "$found" ;;
esac
`, work, home, tokenDir, writeRefusalFileName, firstTaskToken))
	pw := ProfileWorkerConfig{ResetPaths: []string{work, home, tokenDir}, TaskTokenFile: tokenFile}
	c := testClient(t, url)

	done := startRestartingWorker(t, url, harness, pw)
	accepted(t, d, "task-writes", "WRITEWORD", 5)
	d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: "task-writes", ProxyToken: firstTaskToken})
	endedWithNoError(t, done)
	if got := artifactText(foldTask(t, c, pwProfile, "task-writes"), lib.ArtifactResult); got != "wrote" {
		t.Fatalf("the first task answered %q, want its files and its copies of the credential left (the test's premise)", got)
	}
	if rest := entriesBelow(work, home, tokenDir); len(rest) != 0 {
		t.Errorf("the first worker ended with %v in its reset paths, want nothing", rest)
	}

	// The second start, on the same folders.
	done = startRestartingWorker(t, url, harness, pw)
	d.offerAccepted("task-reads", profileSubmission(t, "task-reads", "look around", nil), 5)
	d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: "task-reads"})
	waitState(t, c, pwProfile, "task-reads", lib.StateCompleted)
	if got := artifactText(foldTask(t, c, pwProfile, "task-reads"), lib.ArtifactResult); got != "found: " {
		t.Errorf("the task after the restart found files of the task before: %q", got)
	}
	endedWithNoError(t, done)
}

// A process that a task left in its own session is not there when the next
// task starts.
//
// This test shows: with the adapter in the place of the container's init
// (useSweepScope), the adapter's kill at the exit of the task's harness
// reaches a process in its own session; the worker then ends with no error;
// and that process does not run at the second start or during the next task.
//
// The end of the container itself is the work of the kubelet and the kernel.
// On a pod, the worker is the container's first process. When it ends, the
// kernel ends each process of the container, and the kubelet starts a new
// container. The tests of this package start a second worker, not a
// container.
func TestTheTaskAfterARestartFindsNoProcessOfTheTaskBefore(t *testing.T) {
	scope := useSweepScope(t, true)
	url := startServer(t)
	d := newFakeDispatcher(t, url)
	marks := t.TempDir()
	running, tracked := filepath.Join(marks, "running"), filepath.Join(marks, "tracked")
	// The first task keeps its harness open until the test tracks the
	// process: a kill before that would miss it.
	harness := stub(t, fmt.Sprintf(`
read first || exit 1
echo '{"type":"init","session":"s-stub","model":"m"}'
case "$first" in
  *LEAVEWORD*)
    echo 1 > %[1]s
    while [ ! -e %[2]s ]; do sleep 0.05; done ;;
esac
echo '{"type":"result","text":"done"}'
`, running, tracked))

	done := startRestartingWorker(t, url, harness, ProfileWorkerConfig{})
	accepted(t, d, "task-leaves", "LEAVEWORD", 5)
	d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: "task-leaves"})
	waitFileFor(t, running, 10*time.Second)
	pid := leaveDetached(t)
	scope.mu.Lock()
	scope.pids = append(scope.pids, pid)
	scope.mu.Unlock()
	if alive := scope.alive(); len(alive) != 1 {
		t.Fatalf("the process in its own session does not run during the first task (the test's premise): %v", alive)
	}
	if err := os.WriteFile(tracked, []byte("1"), 0o600); err != nil {
		t.Fatal(err)
	}
	endedWithNoError(t, done)
	if alive := scope.alive(); len(alive) != 0 {
		t.Fatalf("the process %v that the first task left runs after the worker's end", alive)
	}

	// The second start.
	done = startRestartingWorker(t, url, harness, ProfileWorkerConfig{})
	d.offerAccepted("task-next", profileSubmission(t, "task-next", "next", nil), 5)
	d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: "task-next"})
	waitState(t, testClient(t, url), pwProfile, "task-next", lib.StateCompleted)
	if alive := scope.alive(); len(alive) != 0 {
		t.Errorf("the process %v that the first task left runs during the next task", alive)
	}
	endedWithNoError(t, done)
}

// The setting is not Job mode: a worker that restarts its container after
// each task refuses a script-run task as each pool worker does, runs nothing
// for it, and then ends as after each task that reached its start.
func TestAWorkerThatRestartsAfterEachTaskRefusesAScript(t *testing.T) {
	kp, pub := signingKey(t)
	root, check := scriptRoot(t)
	marker := filepath.Join(t.TempDir(), "ran")
	writeScript(t, filepath.Join(root, "watch.sh"), "#!/bin/sh\ntouch "+marker+"\n", 0o755)
	sc := &lib.DispatchScript{Name: "stall-watch", Path: lib.ScriptRoot + "watch.sh", TimeoutSeconds: 30}
	// The harness must never run for a script task.
	harness := stub(t, "echo harness-ran >&2\nexit 7\n")
	url := startServer(t)
	d := newFakeDispatcher(t, url)
	done := startRestartingWorker(t, url, harness, ProfileWorkerConfig{TaskSigningKeys: pub, scriptCheck: check})

	const task = "task-script-in-a-pool"
	accepted(t, d, task, "run the watch", 5)
	d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task, Script: sc,
		ProxyToken: mintProxy(t, kp, task, pwPod, "stall-watch", taskcred.AudienceCredentialProxy)})
	if _, final := drainLeases(d, task, restartEndBound); !final {
		t.Fatal("no final renewal")
	}
	if got := foldTask(t, testClient(t, url), pwProfile, task); got.State != lib.StateRejected {
		t.Errorf("state %q, want %q", got.State, lib.StateRejected)
	}
	if msg := terminalText(t, url, pwProfile, task); !strings.Contains(msg, "script-refused") || !strings.Contains(msg, "only in Job mode") {
		t.Errorf("terminal %q, want script-refused with the Job mode reason", msg)
	}
	if _, err := os.Stat(marker); err == nil {
		t.Error("a refused script ran")
	}
	endedWithNoError(t, done)
}

// podConnProxy stands between a worker and the test bus, so that a test can
// take the worker's pod connection down, with its other connections up, and
// let it come back. It keeps the worker's connections in the order the worker
// opened them. (internal/busproxy drops each connection at one time.)
type podConnProxy struct {
	ln     net.Listener
	target string
	mu     sync.Mutex
	down   bool
	conns  []net.Conn
}

// podConnection is the place of the worker's pod connection among the
// connections it opens: dialBus opens the library client first and the pod
// connection second. The tests check it by state: /readyz answers 503 once
// that connection is down.
const podConnection = 1

func startPodConnProxy(t *testing.T, busURL string) *podConnProxy {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	p := &podConnProxy{ln: ln, target: strings.TrimPrefix(busURL, "nats://")}
	t.Cleanup(func() {
		_ = ln.Close()
		p.mu.Lock()
		defer p.mu.Unlock()
		for _, c := range p.conns {
			_ = c.Close()
		}
	})
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			p.mu.Lock()
			if p.down {
				p.mu.Unlock()
				_ = c.Close()
				continue
			}
			p.conns = append(p.conns, c)
			p.mu.Unlock()
			go p.pipe(c)
		}
	}()
	return p
}

func (p *podConnProxy) url() string { return "nats://" + p.ln.Addr().String() }

func (p *podConnProxy) pipe(c net.Conn) {
	s, err := net.Dial("tcp", p.target)
	if err != nil {
		_ = c.Close()
		return
	}
	go func() {
		_, _ = io.Copy(s, c)
		_ = s.Close()
	}()
	_, _ = io.Copy(c, s)
	_ = c.Close()
	_ = s.Close()
}

// takeDown closes the worker's pod connection and refuses each new
// connection until bringBack.
func (p *podConnProxy) takeDown(t *testing.T) {
	t.Helper()
	p.mu.Lock()
	defer p.mu.Unlock()
	if len(p.conns) <= podConnection {
		t.Fatalf("the worker opened %d connections, want its pod connection as number %d", len(p.conns), podConnection+1)
	}
	p.down = true
	_ = p.conns[podConnection].Close()
}

func (p *podConnProxy) bringBack() {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.down = false
}

// waitWorkerLog waits until the worker's log has text.
func waitWorkerLog(t *testing.T, logBuf *syncBuffer, text string, bound time.Duration) {
	t.Helper()
	for deadline := time.Now().Add(bound); time.Now().Before(deadline); time.Sleep(20 * time.Millisecond) {
		if strings.Contains(logBuf.String(), text) {
			return
		}
	}
	t.Fatalf("the worker's log never had %q:\n%s", text, logBuf.String())
}

// A worker that restarts after each task does not end while its final renewal
// can still be in the buffer of the bus client. The tests take the worker's
// pod connection down during a task, so the flush of the final renewal
// fails. The task's own connection stays up, so its terminal is out. Each
// wait of these tests is for a state or has a far bound.
func TestAWorkerThatRestartsAfterEachTaskFlushesItsFinalRenewalBeforeItEnds(t *testing.T) {
	// farBound is longer than each wait of these tests on a machine of any
	// speed: the bus client's own flush takes 10 seconds to fail.
	const farBound = 2 * time.Minute
	for _, tc := range []struct {
		name string
		// leaseSeconds is the offer's lease: after that time the dispatcher
		// takes the lease as expired, and the worker flushes no more.
		leaseSeconds int
		comesBack    bool
	}{
		// The lease is longer than the test, so the worker ends because a
		// flush passed.
		{"the connection comes back", 3600, true},
		// The lease is longer than the bus client's first flush, so the
		// worker flushes again and ends at the lease's end.
		{"the connection stays down", 15, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			url := startServer(t)
			d := newFakeDispatcher(t, url)
			proxy := startPodConnProxy(t, url)
			marks, work := t.TempDir(), t.TempDir()
			running, gate := filepath.Join(marks, "running"), filepath.Join(marks, "gate")
			harness := stub(t, fmt.Sprintf(`
read first || exit 1
echo '{"type":"init","session":"s-stub","model":"m"}'
echo 1 > %[1]s
while [ ! -e %[2]s ]; do sleep 0.05; done
echo '{"type":"result","text":"done"}'
`, running, gate))
			cfg := profileWorkerConfig(t, proxy.url(), harness)
			var logBuf syncBuffer
			cfg.Logger = slog.New(slog.NewTextHandler(&logBuf, nil))
			ln, addr := readyListener(t)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			done := make(chan error, 1)
			go func() {
				done <- RunProfileWorker(ctx, cfg, ProfileWorkerConfig{
					Tier: pwTier, RestartAfterTask: true, ResetPaths: []string{work},
					ReadyAddr: addr, readyListener: ln, deadlineMargin: time.Second,
				})
			}()
			waitReady(t, addr)

			const task = "task-final-renewal"
			envelope, err := json.Marshal(profileSubmission(t, task, "wait for the gate", nil))
			if err != nil {
				t.Fatal(err)
			}
			d.send(lib.DispatchMessage{
				Type: lib.DispatchOffer, TaskID: task, Kind: lib.SubmitKindTop, Envelope: envelope,
				Deadline: time.Now().Add(time.Hour), LeaseSeconds: tc.leaseSeconds, RenewSeconds: 1, AcceptSeconds: 5,
			})
			if a := d.nextAccept(5 * time.Second); a.TaskID != task || !a.Accepted {
				t.Fatalf("answer = %+v, want an accept of %s", a, task)
			}
			d.send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: task})
			waitFileFor(t, running, 10*time.Second)

			// The pod connection goes down during the task. /readyz says so.
			proxy.takeDown(t)
			for deadline := time.Now().Add(farBound); ; time.Sleep(20 * time.Millisecond) {
				resp, err := http.Get("http://" + addr + "/readyz")
				if err == nil {
					resp.Body.Close()
					if resp.StatusCode == http.StatusServiceUnavailable {
						break
					}
				}
				if time.Now().After(deadline) {
					t.Fatal("the worker's pod connection is not down (the test's premise)")
				}
			}

			// The task ends: its terminal goes out on its own connection, and
			// the flush of its final renewal fails.
			gateOpened := time.Now()
			if err := os.WriteFile(gate, []byte("1"), 0o600); err != nil {
				t.Fatal(err)
			}
			waitState(t, testClient(t, url), pwProfile, task, lib.StateCompleted)
			waitWorkerLog(t, &logBuf, "flushing the final renewal", farBound)

			if !tc.comesBack {
				select {
				case err := <-done:
					if err != nil {
						t.Fatalf("the worker ended with %v, want no error", err)
					}
				case <-time.After(farBound):
					t.Fatal("the worker did not end when the task's lease was over")
				}
				if lease := time.Duration(tc.leaseSeconds) * time.Second; time.Since(gateOpened) < lease {
					t.Errorf("the worker ended %s after the task's end, want its flushes until the lease's end (%s)", time.Since(gateOpened), lease)
				}
				if !strings.Contains(logBuf.String(), "the final renewal was not flushed before the end of the task's lease") {
					t.Errorf("the log does not say that the flushes ended at the lease's end:\n%s", logBuf.String())
				}
				return
			}

			// The reset is done, and the worker now flushes again: it has not
			// ended.
			waitWorkerLog(t, &logBuf, "phase=after-task", farBound)
			select {
			case err := <-done:
				t.Fatalf("the worker ended (%v) with its final renewal in the buffer", err)
			default:
			}
			proxy.bringBack()
			if _, final := drainLeases(d, task, farBound); !final {
				t.Fatal("the final renewal did not reach the dispatcher after the connection came back")
			}
			select {
			case err := <-done:
				if err != nil {
					t.Fatalf("the worker ended with %v, want no error", err)
				}
			case <-time.After(farBound):
				t.Fatal("the worker did not end after its final renewal was out")
			}
			if !strings.Contains(logBuf.String(), "the final renewal is out after a new flush") {
				t.Errorf("the log does not say that a new flush passed:\n%s", logBuf.String())
			}
		})
	}
}
