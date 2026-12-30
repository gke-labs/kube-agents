package sessionrevoke

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// taskBeat is the heartbeat the tests' dispatcher sends: its pod name and
// its process start time.
var taskBeat = lib.TaskCredentialEndHeartbeat{At: 1, Source: "dispatcher-0", Term: 1_800_000_000_000_000_000}

// beatingTask is clock.beating for a task set, with hb arriving.
func (c *clock) beatingTask(s *Set, hb lib.TaskCredentialEndHeartbeat, d time.Duration) {
	for d > 0 {
		step := min(d, lib.SessionTurnEndHeartbeatInterval)
		c.advance(step)
		s.HeartbeatTask(hb)
		d -= step
	}
}

func connectedTaskSet(t *testing.T, c *clock) *Set {
	t.Helper()
	s := NewTaskSet(time.Hour, c.now)
	if !s.Confirm(s.Epoch()) {
		t.Fatal("confirm refused")
	}
	c.beatingTask(s, taskBeat, taskcred.Skew+time.Second)
	return s
}

// A task set refuses an ended jti and passes every other, and says why in
// its own words.
func TestTaskSetRefusesAnEndedJTIAndAcceptsOthers(t *testing.T) {
	c := newClock()
	s := connectedTaskSet(t, c)
	iat := c.now().Unix()
	mustCheck(t, s, "j", iat, true)
	if err := s.AddTaskEnd(lib.TaskCredentialEnd{JTI: "j", Exp: c.now().Add(10 * time.Minute).Unix()}); err != nil {
		t.Fatal(err)
	}
	if reason := mustCheck(t, s, "j", iat, false); reason != "its task has ended" {
		t.Fatalf("reason %q", reason)
	}
	mustCheck(t, s, "k", iat, true)
	if err := s.AddTaskEnd(lib.TaskCredentialEnd{JTI: "", Exp: 1}); err == nil {
		t.Fatal("an end with no jti was kept")
	}
}

// The task set's refusals name the dispatcher and task credential ends,
// never the gateway's subject.
func TestTaskSetReasonsNameTheDispatcher(t *testing.T) {
	c := newClock()
	s := NewTaskSet(time.Hour, c.now)
	if reason := mustCheck(t, s, "j", c.now().Unix(), false); reason != "not subscribed to task credential ends" {
		t.Fatalf("reason %q", reason)
	}
	s.Confirm(s.Epoch())
	if reason := mustCheck(t, s, "j", c.now().Unix(), false); reason != "no heartbeat from the dispatcher since subscribing to task credential ends" {
		t.Fatalf("reason %q", reason)
	}
}

// The gap rule, on a dispatcher restart (a new term). While the restart is
// under way the task check refuses every credential: first because the
// heartbeat is stale, then because the new term's first heartbeat is a gap
// that moves the confirmed-since mark. Caught up is the session set's rule:
// a credential passes once it was issued at least taskcred.Skew after that
// mark, with the new term's heartbeat still arriving. Every credential the
// old term issued stays refused.
func TestTaskSetADispatcherRestartIsAGapUntilCaughtUp(t *testing.T) {
	for name, down := range map[string]time.Duration{
		// Back inside the stale bound: the new term alone is the gap.
		"a quick restart": lib.SessionTurnEndHeartbeatInterval,
		// Back after it: the silence refuses first, then the new term.
		"a slow restart": lib.SessionTurnEndHeartbeatStale + 10*time.Second,
	} {
		t.Run(name, func(t *testing.T) {
			c := newClock()
			s := connectedTaskSet(t, c)
			oldTerm := c.now().Unix()
			mustCheck(t, s, "old", oldTerm, true)

			c.advance(down)
			if down > lib.SessionTurnEndHeartbeatStale {
				mustCheck(t, s, "old", oldTerm, false)
			}
			next := taskBeat
			next.Term++
			if !s.HeartbeatTask(next) {
				t.Fatal("the new term's first heartbeat was not a gap")
			}
			_, since := s.Connected()
			if !since.Equal(c.now()) {
				t.Fatalf("the mark is %s, want now %s", since, c.now())
			}
			// During the gap: refused, old or new.
			mustCheck(t, s, "old", oldTerm, false)
			mustCheck(t, s, "new", since.Unix(), false)
			mustCheck(t, s, "new", since.Add(taskcred.Skew-time.Second).Unix(), false)

			// Heard for long enough: the new term's credentials pass, the
			// old term's do not.
			c.beatingTask(s, next, taskcred.Skew)
			mustCheck(t, s, "new", since.Add(taskcred.Skew).Unix(), true)
			mustCheck(t, s, "old", oldTerm, false)

			// And the new term going quiet refuses them again.
			c.advance(lib.SessionTurnEndHeartbeatStale + time.Second)
			mustCheck(t, s, "new", since.Add(taskcred.Skew).Unix(), false)
		})
	}
}

// The session and task sets keep their own heartbeat and mark: a gap in
// one leaves the other as it was.
func TestATaskGapLeavesTheSessionSetAlone(t *testing.T) {
	c := newClock()
	session := NewSet(time.Hour, c.now)
	task := NewTaskSet(time.Hour, c.now)
	session.Confirm(session.Epoch())
	task.Confirm(task.Epoch())
	for i := 0; i < 8; i++ {
		c.advance(lib.SessionTurnEndHeartbeatInterval)
		session.Heartbeat(testBeat)
		task.HeartbeatTask(taskBeat)
	}
	iat := c.now().Unix()
	mustCheck(t, session, "j", iat, true)
	mustCheck(t, task, "j", iat, true)

	// The dispatcher goes quiet and comes back in a new term; the gateway
	// keeps beating.
	for i := 0; i < 4; i++ {
		c.advance(lib.SessionTurnEndHeartbeatInterval)
		session.Heartbeat(testBeat)
	}
	mustCheck(t, task, "j", iat, false)
	mustCheck(t, session, "j", iat, true)
	next := taskBeat
	next.Term++
	task.HeartbeatTask(next)
	mustCheck(t, task, "j", iat, false)
	mustCheck(t, session, "j", iat, true)
	_, sessionSince := session.Connected()
	if _, taskSince := task.Connected(); taskSince.Equal(sessionSince) {
		t.Fatal("the task gap moved the session mark")
	}
}

func getKind(t *testing.T, h http.Handler, query string) (int, checkAnswer) {
	t.Helper()
	return get(t, h, http.MethodGet, "/check?"+query)
}

// kind picks the set: none or session is the session set, task the task
// set; any other kind, or two, is refused; a handler with no task set
// refuses every task check.
func TestHandlerKinds(t *testing.T) {
	c := newClock()
	session := NewSet(time.Hour, c.now)
	task := NewTaskSet(time.Hour, c.now)
	session.Confirm(session.Epoch())
	task.Confirm(task.Epoch())
	for i := 0; i < 8; i++ {
		c.advance(lib.SessionTurnEndHeartbeatInterval)
		session.Heartbeat(testBeat)
		task.HeartbeatTask(taskBeat)
	}
	iat := c.now().Unix()
	if err := session.Add(lib.SessionTurnEnd{JTI: "turn", Exp: c.now().Add(time.Minute).Unix()}); err != nil {
		t.Fatal(err)
	}
	if err := task.AddTaskEnd(lib.TaskCredentialEnd{JTI: "task", Exp: c.now().Add(time.Minute).Unix()}); err != nil {
		t.Fatal(err)
	}
	h := HandlerFor(session, task)
	for _, tc := range []struct {
		query string
		code  int
	}{
		{fmt.Sprintf("jti=turn&iat=%d", iat), http.StatusForbidden},
		{fmt.Sprintf("jti=task&iat=%d", iat), http.StatusOK},
		{fmt.Sprintf("kind=session&jti=turn&iat=%d", iat), http.StatusForbidden},
		{fmt.Sprintf("kind=session&jti=task&iat=%d", iat), http.StatusOK},
		{fmt.Sprintf("kind=task&jti=task&iat=%d", iat), http.StatusForbidden},
		{fmt.Sprintf("kind=task&jti=turn&iat=%d", iat), http.StatusOK},
		{fmt.Sprintf("kind=Task&jti=turn&iat=%d", iat), http.StatusBadRequest},
		{fmt.Sprintf("kind=&jti=turn&iat=%d", iat), http.StatusBadRequest},
		{fmt.Sprintf("kind=other&jti=turn&iat=%d", iat), http.StatusBadRequest},
		{fmt.Sprintf("kind=task&kind=task&jti=turn&iat=%d", iat), http.StatusBadRequest},
		{fmt.Sprintf("kind=task&kind=session&jti=turn&iat=%d", iat), http.StatusBadRequest},
		{"kind=task&jti=turn", http.StatusBadRequest},
		{"kind=task&iat=5", http.StatusBadRequest},
		// A kind ParseQuery can't read would drop out and read as the
		// session check, which passes jti=task: refused instead.
		{fmt.Sprintf("kind=%%zz&jti=task&iat=%d", iat), http.StatusBadRequest},
		{fmt.Sprintf("kind=task;x=1&jti=task&iat=%d", iat), http.StatusBadRequest},
	} {
		code, a := getKind(t, h, tc.query)
		if code != tc.code || a.OK != (tc.code == http.StatusOK) {
			t.Errorf("%s: %d %+v, want %d", tc.query, code, a, tc.code)
		}
	}
	if code, a := getKind(t, Handler(session), fmt.Sprintf("kind=task&jti=other&iat=%d", iat)); code != http.StatusForbidden || a.OK {
		t.Errorf("a task check with no task set: %d %+v", code, a)
	}
}

func checkTask(t *testing.T, cl *http.Client, jti string, iat int64) (int, checkAnswer) {
	t.Helper()
	resp, err := cl.Get(fmt.Sprintf("http://unix/check?kind=task&jti=%s&iat=%d", jti, iat))
	if err != nil {
		return 0, checkAnswer{}
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	var a checkAnswer
	_ = json.Unmarshal(body, &a)
	return resp.StatusCode, a
}

// taskHeartbeats is heartbeats for the dispatcher's subject.
func taskHeartbeats(t *testing.T, url, source string, term uint64) (stop func()) {
	t.Helper()
	nc, err := nats.Connect(url, nats.ReconnectWait(50*time.Millisecond), nats.ReconnectJitter(0, 0), nats.MaxReconnects(-1))
	if err != nil {
		t.Fatal(err)
	}
	quit := make(chan struct{})
	finished := make(chan struct{})
	go func() {
		defer close(finished)
		tick := time.NewTicker(100 * time.Millisecond)
		defer tick.Stop()
		for {
			body, _ := json.Marshal(lib.TaskCredentialEndHeartbeat{At: time.Now().Unix(), Source: source, Term: term})
			if nc.IsConnected() {
				_ = nc.Publish(lib.TaskCredentialEndSubject, body)
			}
			select {
			case <-quit:
				return
			case <-tick.C:
			}
		}
	}()
	var stopped bool
	stop = func() {
		if stopped {
			return
		}
		stopped = true
		close(quit)
		<-finished
		nc.Close()
	}
	t.Cleanup(stop)
	return stop
}

// End to end: with the gateway beating and no dispatcher, the session
// check passes and the task check refuses; once the dispatcher beats, a
// published task end refuses its jti under kind=task alone, and a session
// turn end refuses its jti under the session check alone.
func TestRunAnswersTheTaskCheck(t *testing.T) {
	srv := startServer(t, -1)
	t.Cleanup(srv.Shutdown)
	url := srv.ClientURL()
	heartbeats(t, url, "gateway-0", 1)
	cl := startRun(t, url)
	var issued int64
	waitUntil(t, "the session subscription confirmed", func() bool {
		issued = freshIAT()
		code, _ := check(t, cl, "probe", issued)
		return code == http.StatusOK
	})
	time.Sleep(500 * time.Millisecond)
	if code, a := checkTask(t, cl, "probe", issued); code != http.StatusForbidden || !strings.Contains(a.Reason, "dispatcher") {
		t.Fatalf("a task check with no dispatcher heartbeat: %d %+v", code, a)
	}
	taskHeartbeats(t, url, "dispatcher-0", 1)
	waitUntil(t, "the task check passes", func() bool {
		code, _ := checkTask(t, cl, "probe", issued)
		return code == http.StatusOK
	})

	pub, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer pub.Close()
	body, _ := json.Marshal(lib.TaskCredentialEnd{JTI: "task-ended", Exp: time.Now().Add(time.Minute).Unix()})
	if err := pub.Publish(lib.TaskCredentialEndSubject, body); err != nil {
		t.Fatal(err)
	}
	body, _ = json.Marshal(lib.SessionTurnEnd{JTI: "turn-ended", Exp: time.Now().Add(time.Minute).Unix()})
	if err := pub.Publish(lib.SessionTurnEndSubject, body); err != nil {
		t.Fatal(err)
	}
	waitUntil(t, "the task end applied", func() bool {
		code, a := checkTask(t, cl, "task-ended", issued)
		return code == http.StatusForbidden && a.Reason == "its task has ended"
	})
	waitUntil(t, "the turn end applied", func() bool {
		code, _ := check(t, cl, "turn-ended", issued)
		return code == http.StatusForbidden
	})
	if code, a := check(t, cl, "task-ended", issued); code != http.StatusOK {
		t.Fatalf("the session check of a task end's jti: %d %+v", code, a)
	}
	if code, a := checkTask(t, cl, "turn-ended", issued); code != http.StatusOK {
		t.Fatalf("the task check of a turn end's jti: %d %+v", code, a)
	}
	if code, a := checkTask(t, cl, "other", issued); code != http.StatusOK {
		t.Fatalf("another task credential: %d %+v", code, a)
	}
}

// End to end, the dispatcher restarts in a new term: the task check
// refuses the old term's credential from then on, and passes a fresh one
// once the new term's heartbeats have been heard past the skew. The
// session check passes throughout.
func TestRunADispatcherRestartIsATaskGap(t *testing.T) {
	srv := startServer(t, -1)
	t.Cleanup(srv.Shutdown)
	url := srv.ClientURL()
	heartbeats(t, url, "gateway-0", 1)
	stopOld := taskHeartbeats(t, url, "dispatcher-0", 1)
	cl := startRun(t, url)
	var issued int64
	waitUntil(t, "the task check passes", func() bool {
		issued = freshIAT()
		code, _ := checkTask(t, cl, "probe", issued)
		return code == http.StatusOK
	})
	stopOld()
	time.Sleep(1100 * time.Millisecond) // so "fresh" is a later second than "issued"
	taskHeartbeats(t, url, "dispatcher-0", 2)
	waitUntil(t, "the new term refused the old credential", func() bool {
		code, _ := checkTask(t, cl, "old", issued)
		return code == http.StatusForbidden
	})
	if code, a := check(t, cl, "old", issued); code != http.StatusOK {
		t.Fatalf("the session check during the task gap: %d %+v", code, a)
	}
	waitUntil(t, "a fresh task credential passes", func() bool {
		code, _ := checkTask(t, cl, "fresh", freshIAT())
		return code == http.StatusOK
	})
	if code, _ := checkTask(t, cl, "old", issued); code != http.StatusForbidden {
		t.Fatalf("the old term's credential after the gap: %d", code)
	}
}

// A malformed record on the task subject is a gap in the task set only.
func TestRunAMalformedTaskRecordIsATaskGap(t *testing.T) {
	srv := startServer(t, -1)
	t.Cleanup(srv.Shutdown)
	url := srv.ClientURL()
	heartbeats(t, url, "gateway-0", 1)
	taskHeartbeats(t, url, "dispatcher-0", 1)
	cl := startRun(t, url)
	var issued int64
	waitUntil(t, "the task check passes", func() bool {
		issued = freshIAT()
		code, _ := checkTask(t, cl, "probe", issued)
		return code == http.StatusOK
	})
	pub, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	defer pub.Close()
	time.Sleep(1100 * time.Millisecond)
	if err := pub.Publish(lib.TaskCredentialEndSubject, []byte(`{"jti":"a","exp":1,"extra":1}`)); err != nil {
		t.Fatal(err)
	}
	waitUntil(t, "the gap refused the earlier task credential", func() bool {
		code, _ := checkTask(t, cl, "j", issued)
		return code == http.StatusForbidden
	})
	if code, a := check(t, cl, "j", issued); code != http.StatusOK {
		t.Fatalf("the session check after a task gap: %d %+v", code, a)
	}
}

// End to end, a bus restart is a gap in the task set too: the task check
// refuses while disconnected and, once resubscribed, every task credential
// issued before that.
func TestRunABusRestartIsATaskGap(t *testing.T) {
	srv := startServer(t, -1)
	port := srv.Addr().(*net.TCPAddr).Port
	url := srv.ClientURL()
	heartbeats(t, url, "gateway-0", 1)
	taskHeartbeats(t, url, "dispatcher-0", 1)
	cl := startRun(t, url)
	var issued int64
	waitUntil(t, "the task check passes", func() bool {
		issued = freshIAT()
		code, _ := checkTask(t, cl, "probe", issued)
		return code == http.StatusOK
	})
	srv.Shutdown()
	srv.WaitForShutdown()
	// Well inside the heartbeat's stale bound: the disconnect itself refuses.
	refused := false
	for deadline := time.Now().Add(3 * time.Second); time.Now().Before(deadline); time.Sleep(20 * time.Millisecond) {
		if code, _ := checkTask(t, cl, "probe", issued); code == http.StatusForbidden {
			refused = true
			break
		}
	}
	if !refused {
		t.Fatal("the task check still passed 3s after the bus went away")
	}
	time.Sleep(1100 * time.Millisecond)
	srv2 := startServer(t, port)
	t.Cleanup(srv2.Shutdown)
	waitUntil(t, "resubscribed", func() bool {
		code, _ := checkTask(t, cl, "fresh", freshIAT())
		return code == http.StatusOK
	})
	if code, a := checkTask(t, cl, "probe", issued); code != http.StatusForbidden || a.OK {
		t.Fatalf("a task credential issued before the reconnect: %d %+v", code, a)
	}
}

// A slow-consumer drop gaps the set whose subscription dropped, alone; a
// drop the client names no subscription for gaps every set.
func TestASlowConsumerDropGapsItsOwnSet(t *testing.T) {
	for _, dropped := range []string{"session", "task", "unknown"} {
		t.Run(dropped, func(t *testing.T) {
			c := newClock()
			session := NewSet(time.Hour, c.now)
			task := NewTaskSet(time.Hour, c.now)
			session.Confirm(session.Epoch())
			task.Confirm(task.Epoch())
			for i := 0; i < 8; i++ {
				c.advance(lib.SessionTurnEndHeartbeatInterval)
				session.Heartbeat(testBeat)
				task.HeartbeatTask(taskBeat)
			}
			sessionSub, taskSub := &nats.Subscription{}, &nats.Subscription{}
			subs := &subscriptions{all: []*Set{session, task}}
			subs.add(sessionSub, session)
			subs.add(taskSub, task)
			iat := c.now().Unix()
			c.advance(time.Second)
			switch dropped {
			case "session":
				subs.dropped(sessionSub)
			case "task":
				subs.dropped(taskSub)
			default:
				subs.dropped(nil)
			}
			sessionOK, _ := session.Check("j", iat)
			taskOK, _ := task.Check("j", iat)
			if wantSession := dropped == "task"; sessionOK != wantSession {
				t.Errorf("session check %v, want %v", sessionOK, wantSession)
			}
			if wantTask := dropped == "session"; taskOK != wantTask {
				t.Errorf("task check %v, want %v", taskOK, wantTask)
			}
		})
	}
}

// startRunWith is startRun with the config edited.
func startRunWith(t *testing.T, url string, edit func(*Config)) *http.Client {
	t.Helper()
	sock := filepath.Join(t.TempDir(), "r.sock")
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	cfg := Config{
		URL: url, Socket: sock, MaxLifetime: time.Hour,
		NATSOptions: []nats.Option{nats.ReconnectWait(50 * time.Millisecond), nats.ReconnectJitter(0, 0)},
		Log:         slog.New(slog.NewTextHandler(io.Discard, nil)),
	}
	edit(&cfg)
	go func() { done <- Run(ctx, cfg) }()
	t.Cleanup(func() {
		cancel()
		<-done
	})
	return socketClient(sock)
}

// With the session half off, the session check is refused as with no
// process at all, the task check answers, and /healthz follows the task
// subscription. Both halves off is refused.
func TestRunWithTheTaskHalfAlone(t *testing.T) {
	srv := startServer(t, -1)
	t.Cleanup(srv.Shutdown)
	url := srv.ClientURL()
	heartbeats(t, url, "gateway-0", 1)
	taskHeartbeats(t, url, "dispatcher-0", 1)
	cl := startRunWith(t, url, func(c *Config) { c.SkipSession = true })
	waitUntil(t, "the task check passes", func() bool {
		code, _ := checkTask(t, cl, "probe", freshIAT())
		return code == http.StatusOK
	})
	if code, a := check(t, cl, "probe", freshIAT()); code != http.StatusForbidden || a.OK {
		t.Fatalf("the session check with the session half off: %d %+v", code, a)
	}
	resp, err := cl.Get("http://unix/healthz")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("healthz %d", resp.StatusCode)
	}
	if err := Run(context.Background(), Config{URL: url, Socket: filepath.Join(t.TempDir(), "x.sock"), SkipSession: true, SkipTask: true}); err == nil {
		t.Fatal("both halves off was accepted")
	}
}

// The handler with no session set refuses the session check.
func TestHandlerWithNoSessionSet(t *testing.T) {
	c := newClock()
	task := NewTaskSet(time.Hour, c.now)
	task.Confirm(task.Epoch())
	for i := 0; i < 8; i++ {
		c.advance(lib.SessionTurnEndHeartbeatInterval)
		task.HeartbeatTask(taskBeat)
	}
	h := HandlerFor(nil, task)
	iat := c.now().Unix()
	if code, a := getKind(t, h, fmt.Sprintf("jti=j&iat=%d", iat)); code != http.StatusForbidden || a.OK {
		t.Errorf("session check: %d %+v", code, a)
	}
	if code, a := getKind(t, h, fmt.Sprintf("kind=task&jti=j&iat=%d", iat)); code != http.StatusOK || !a.OK {
		t.Errorf("task check: %d %+v", code, a)
	}
	if code, a := get(t, h, http.MethodGet, "/healthz"); code != http.StatusOK || !a.OK {
		t.Errorf("healthz: %d %+v", code, a)
	}
}

// The task check's ok answer echoes its kind; the session check's ok
// answer is byte for byte what it was, with no kind; a refusal carries none.
func TestTheTaskAnswerEchoesItsKind(t *testing.T) {
	c := newClock()
	session := NewSet(time.Hour, c.now)
	task := NewTaskSet(time.Hour, c.now)
	session.Confirm(session.Epoch())
	task.Confirm(task.Epoch())
	for i := 0; i < 8; i++ {
		c.advance(lib.SessionTurnEndHeartbeatInterval)
		session.Heartbeat(testBeat)
		task.HeartbeatTask(taskBeat)
	}
	iat := c.now().Unix()
	if err := task.AddTaskEnd(lib.TaskCredentialEnd{JTI: "ended", Exp: c.now().Add(time.Minute).Unix()}); err != nil {
		t.Fatal(err)
	}
	h := HandlerFor(session, task)
	body := func(query string) (int, string) {
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, httptest.NewRequest(http.MethodGet, "/check?"+query, nil))
		return rr.Code, rr.Body.String()
	}
	for _, tc := range []struct {
		query string
		code  int
		body  string
	}{
		{fmt.Sprintf("jti=j&iat=%d", iat), http.StatusOK, "{\"ok\":true}\n"},
		{fmt.Sprintf("kind=session&jti=j&iat=%d", iat), http.StatusOK, "{\"ok\":true}\n"},
		{fmt.Sprintf("kind=task&jti=j&iat=%d", iat), http.StatusOK, "{\"ok\":true,\"kind\":\"task\"}\n"},
		{fmt.Sprintf("kind=task&jti=ended&iat=%d", iat), http.StatusForbidden, "{\"ok\":false,\"reason\":\"its task has ended\"}\n"},
	} {
		if code, got := body(tc.query); code != tc.code || got != tc.body {
			t.Errorf("%s: %d %q, want %d %q", tc.query, code, got, tc.code, tc.body)
		}
	}
}

func TestRefusedCredentialsNamesTheHalvesThatRun(t *testing.T) {
	for _, tc := range []struct {
		skipSession, skipTask bool
		want                  string
	}{
		{false, false, "session and task credentials"},
		{false, true, "session credentials"},
		{true, false, "task credentials"},
	} {
		if got := refusedCredentials(Config{SkipSession: tc.skipSession, SkipTask: tc.skipTask}); got != tc.want {
			t.Errorf("skip session %v, task %v: %q, want %q", tc.skipSession, tc.skipTask, got, tc.want)
		}
	}
}
