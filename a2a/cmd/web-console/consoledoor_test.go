package main

import (
	"context"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
)

func startDoorServer(t *testing.T) *natsserver.Server {
	t.Helper()
	s, err := natsserver.NewServer(&natsserver.Options{Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true})
	if err != nil {
		t.Fatal(err)
	}
	go s.Start()
	if !s.ReadyForConnections(10 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(s.Shutdown)
	return s
}

// fakeGateway answers each turn frame on chat.console.*.in with frames on
// the reply subject the frame names, as the gateway's console adapter does
// (#9878). answer gets the frame and returns the frames to send.
func fakeDoorGateway(t *testing.T, url string, answer func(in consoleInFrame) []consoleOutFrame) *[]consoleInFrame {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	var mu sync.Mutex
	got := &[]consoleInFrame{}
	if _, err := nc.Subscribe("chat.console.*.in", func(m *nats.Msg) {
		var in consoleInFrame
		if err := json.Unmarshal(m.Data, &in); err != nil {
			return
		}
		mu.Lock()
		*got = append(*got, in)
		mu.Unlock()
		for _, f := range answer(in) {
			data, _ := json.Marshal(f)
			_ = nc.Publish(in.ReplySubject, data)
		}
	}); err != nil {
		t.Fatal(err)
	}
	_ = nc.Flush()
	return got
}

func testDoor(t *testing.T, url string) *consoleDoor {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	return &consoleDoor{nc: nc, firstFrame: 300 * time.Millisecond}
}

var replySubjectShape = regexp.MustCompile(`^a2a\.console\.reply\.[0-9a-f]{32}$`)

// A turn goes to its conversation with the login token and a fresh reply
// subject of the one shape the gateway takes; the gateway's lines are status,
// and the answer is the terminal frame that names this turn's frame. A
// result for another frame is not this turn's answer.
func TestADoorTurnTakesTheResultThatAnswersItsFrame(t *testing.T) {
	s := startDoorServer(t)
	got := fakeDoorGateway(t, s.ClientURL(), func(in consoleInFrame) []consoleOutFrame {
		return []consoleOutFrame{
			{MessageID: "c-1", Text: "⏳ working"},
			{MessageID: "r-other", Kind: "result", TaskID: "task-0", InReplyTo: "someone-elses-frame", Text: "not yours"},
			{MessageID: "r-task-1", Kind: "result", TaskID: "task-1", InReplyTo: in.MessageID, State: "completed", Text: "the fleet is green"},
		}
	})
	d := testDoor(t, s.ClientURL())
	var lines []string
	reply, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "how is the fleet", "Bearer tok", func(l string) { lines = append(lines, l) }, nil, nil)
	if err != nil || reply != "the fleet is green" {
		t.Fatalf("turn = %q, %v", reply, err)
	}
	if len(*got) != 1 {
		t.Fatalf("frames sent = %d", len(*got))
	}
	in := (*got)[0]
	if in.Text != "how is the fleet" || in.Token != "Bearer tok" || !replySubjectShape.MatchString(in.ReplySubject) || len(in.MessageID) != 32 {
		t.Fatalf("frame = %+v", in)
	}
	if strings.Join(lines, "|") != "⏳ working" {
		t.Fatalf("status lines = %q", lines)
	}
	// Each turn names a new reply subject.
	if _, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "again", "", func(string) {}, nil, nil); err != nil {
		t.Fatal(err)
	}
	if (*got)[1].ReplySubject == in.ReplySubject || (*got)[1].MessageID == in.MessageID {
		t.Fatal("a second turn reused the first's reply subject or frame id")
	}
}

// A turn that handed work to cards is answered by the cards' report: the
// notify frame naming the chain's task.
func TestADoorTurnThatFiledCardsWaitsForTheReport(t *testing.T) {
	s := startDoorServer(t)
	fakeDoorGateway(t, s.ClientURL(), func(in consoleInFrame) []consoleOutFrame {
		return []consoleOutFrame{
			{MessageID: "r-task-1", Kind: "result", TaskID: "task-1", InReplyTo: in.MessageID, CardsPending: true, Text: "filed two cards"},
			{MessageID: "n-1", Kind: "notify", ReplyTo: "task-9", Report: true, Text: "another chain's report"},
			{MessageID: "n-2", Kind: "notify", ReplyTo: "task-1", Report: true, Text: "the cards' report"},
		}
	})
	d := testDoor(t, s.ClientURL())
	reply, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "audit the fleet", "", func(string) {}, nil, nil)
	if err != nil || reply != "the cards' report" {
		t.Fatalf("turn = %q, %v", reply, err)
	}
}

// In a delegated chain the gateway can post the cards' report before the
// turn's own result frame. The turn keeps it and answers with it as soon as
// the result names that task, rather than waiting out its deadline; a report
// naming another chain's task, early or late, is still not its answer.
func TestADoorTurnTakesACardReportThatCameBeforeItsResult(t *testing.T) {
	s := startDoorServer(t)
	fakeDoorGateway(t, s.ClientURL(), func(in consoleInFrame) []consoleOutFrame {
		switch in.Text {
		case "report first":
			return []consoleOutFrame{
				{MessageID: "n-0", Kind: "notify", ReplyTo: "task-9", Report: true, Text: "another chain's report"},
				{MessageID: "n-1", Kind: "notify", ReplyTo: "task-1", Report: true, Text: "the cards' report"},
				{MessageID: "n-2", Kind: "notify", ReplyTo: "task-1", Report: true, Text: "a later post on the same chain"},
				{MessageID: "r-task-1", Kind: "result", TaskID: "task-1", InReplyTo: in.MessageID, CardsPending: true, Text: "filed two cards"},
			}
		default:
			// Only another chain's report came early: the turn still
			// waits for its own.
			return []consoleOutFrame{
				{MessageID: "n-0", Kind: "notify", ReplyTo: "task-9", Report: true, Text: "another chain's report"},
				{MessageID: "r-task-1", Kind: "result", TaskID: "task-1", InReplyTo: in.MessageID, CardsPending: true, Text: "filed two cards"},
				{MessageID: "n-3", Kind: "notify", ReplyTo: "task-9", Report: true, Text: "another chain's late report"},
			}
		}
	})
	d := testDoor(t, s.ClientURL())
	d.keepaliveEvery = 50 * time.Millisecond
	// A turn that dropped the early report would wait out this bound.
	first, cancelFirst := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancelFirst()
	var lines []string
	reply, err := d.turn(first, "0123456789abcdef0123456789abcdef", "report first", "", func(l string) { lines = append(lines, l) }, nil, nil)
	if err != nil || reply != "the cards' report" {
		t.Fatalf("turn = %q, %v; want the report heard before the result, at once", reply, err)
	}
	if strings.Join(lines, "|") != "filed two cards" {
		t.Fatalf("status lines = %q", lines)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel()
	reply, err = d.turn(ctx, "0123456789abcdef0123456789abcdef", "someone else's report first", "", func(string) {}, nil, nil)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("turn = %q, %v; want it to keep waiting for its own report", reply, err)
	}
}

// An older gateway, which mirrors nothing to the reply subject, leaves the
// turn with a clear error after the first-frame bound, not a hang.
func TestADoorTurnToASilentGatewayEndsWithAClearError(t *testing.T) {
	s := startDoorServer(t)
	d := testDoor(t, s.ClientURL())
	start := time.Now()
	_, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "hello", "", func(string) {}, nil, nil)
	if !errors.Is(err, errConsoleDoorSilent) {
		t.Fatalf("err = %v, want errConsoleDoorSilent", err)
	}
	if took := time.Since(start); took > 5*time.Second {
		t.Fatalf("the silent turn took %v", took)
	}
}

// A connection closed before the first frame (the door drained at
// shutdown) is the door's failure, not a silent gateway: the page must not
// blame an older or stopped gateway for it.
func TestADoorTurnWhoseConnectionClosesIsNotASilentGateway(t *testing.T) {
	s := startDoorServer(t)
	d := testDoor(t, s.ClientURL())
	d.firstFrame = 10 * time.Second
	go func() {
		time.Sleep(200 * time.Millisecond)
		d.nc.Close()
	}()
	start := time.Now()
	_, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "hello", "", func(string) {}, nil, nil)
	if err == nil || errors.Is(err, errConsoleDoorSilent) {
		t.Fatalf("err = %v, want the connection's own error, not errConsoleDoorSilent", err)
	}
	if !errors.Is(err, nats.ErrConnectionClosed) {
		t.Errorf("err = %v, want it to wrap nats.ErrConnectionClosed", err)
	}
	if took := time.Since(start); took > 5*time.Second {
		t.Fatalf("the closed turn took %v, want it to end when the connection closed", took)
	}
}

// With the console door on, a streamed turn goes to the gateway, not the
// agent API door: its conversation is the page's session id less the
// prefix, its status lines are status events, its answer the reply. Hermes
// sees nothing.
func TestAStreamedTurnGoesThroughTheConsoleDoor(t *testing.T) {
	s := startDoorServer(t)
	got := fakeDoorGateway(t, s.ClientURL(), func(in consoleInFrame) []consoleOutFrame {
		return []consoleOutFrame{
			{MessageID: "c-1", Text: "⏳ checking"},
			{MessageID: "r-task-1", Kind: "result", TaskID: "task-1", InReplyTo: in.MessageID, Text: "all good"},
		}
	})
	fake, srv := setupServer(t)
	srv.door = testDoor(t, s.ClientURL())
	rec := serve(srv.routes(), streamReq(`{"message":"check pods"}`))
	if rec.Code != 200 {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	events := readRelay(t, rec.Body.String())
	last := events[len(events)-1]
	if last.name != eventReply || last.data["reply"] != "all good" || last.data["session_id"] != defaultTestSessionID {
		t.Fatalf("last event = %+v", last)
	}
	var statuses []string
	for _, e := range events[:len(events)-1] {
		if e.name == eventStatus {
			statuses = append(statuses, e.data["text"].(string))
		}
	}
	if strings.Join(statuses, "|") != statusSending+"|⏳ checking" {
		t.Fatalf("statuses = %q", statuses)
	}
	if len(*got) != 1 || (*got)[0].Token != "" {
		t.Fatalf("frames = %+v; a port-forward turn carries no token", *got)
	}
	fake.mu.Lock()
	defer fake.mu.Unlock()
	if fake.streams != 0 || fake.creates != 0 {
		t.Fatalf("the agent API door was called: %d streams, %d session creates", fake.streams, fake.creates)
	}
}

// A non-streamed turn takes the door too, and a gateway that never answers
// on it gets a 502 naming that, not a hang.
func TestAPlainTurnGoesThroughTheConsoleDoor(t *testing.T) {
	s := startDoorServer(t)
	fakeDoorGateway(t, s.ClientURL(), func(in consoleInFrame) []consoleOutFrame {
		return []consoleOutFrame{{MessageID: "r-task-1", Kind: "result", TaskID: "task-1", InReplyTo: in.MessageID, Text: "all good"}}
	})
	_, srv := setupServer(t)
	srv.door = testDoor(t, s.ClientURL())
	if got := decode[chatResponse](t, serve(srv.routes(), chatReq(`{"message":"check pods"}`))); got.Reply != "all good" {
		t.Fatalf("reply = %+v", got)
	}

	silent := startDoorServer(t)
	_, srv2 := setupServer(t)
	srv2.door = testDoor(t, silent.ClientURL())
	rec := serve(srv2.routes(), chatReq(`{"message":"check pods"}`))
	if rec.Code != 502 || !strings.Contains(rec.Body.String(), "gateway_not_answering") {
		t.Fatalf("silent gateway: %d %s", rec.Code, rec.Body.String())
	}
}

// A frame the gateway refused ends the turn with its notice, and its answer
// to a stop or a status ask is the turn's reply; one naming another turn's
// frame is neither, and a status line naming another frame isn't this turn's
// progress.
func TestADoorTurnEndsOnItsRefusalOrNotice(t *testing.T) {
	s := startDoorServer(t)
	fakeDoorGateway(t, s.ClientURL(), func(in consoleInFrame) []consoleOutFrame {
		switch in.Text {
		case "refuse me":
			return []consoleOutFrame{
				{MessageID: "c-0", Text: "an earlier turn's line", InReplyTo: "someone-elses-frame"},
				{MessageID: "x-0", Kind: "refused", InReplyTo: "someone-elses-frame", Text: "not yours"},
				{MessageID: "x-1", Kind: "refused", InReplyTo: in.MessageID, Text: "This conversation belongs to someone else."},
			}
		case "stop":
			return []consoleOutFrame{
				{MessageID: "x-2", Kind: "notice", InReplyTo: "someone-elses-frame", Text: "not yours"},
				{MessageID: "x-3", Kind: "notice", InReplyTo: in.MessageID, Text: "Stopped."},
			}
		default:
			// The gateway's turn end carries no text: the answer is the
			// notice before it.
			return []consoleOutFrame{
				{MessageID: "c-4", Text: "🤷 nothing is running"},
				{MessageID: "x-4", Kind: "notice", InReplyTo: in.MessageID},
			}
		}
	})
	d := testDoor(t, s.ClientURL())
	var lines []string
	_, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "refuse me", "", func(l string) { lines = append(lines, l) }, nil, nil)
	var refused *consoleDoorRefused
	if !errors.As(err, &refused) || refused.notice != "This conversation belongs to someone else." || doorErrorCode(err) != "turn_refused" {
		t.Fatalf("err = %v, want the refusal with its notice", err)
	}
	if len(lines) != 0 {
		t.Fatalf("another turn's line was shown as progress: %q", lines)
	}
	reply, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "stop", "", func(string) {}, nil, nil)
	if err != nil || reply != "Stopped." {
		t.Fatalf("turn = %q, %v", reply, err)
	}
	reply, err = d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "any update?", "", func(string) {}, nil, nil)
	if err != nil || reply != "🤷 nothing is running" {
		t.Fatalf("a text-less turn end: turn = %q, %v; want the notice before it", reply, err)
	}
}

// While the gateway is quiet after its first frame, the turn ticks, so a
// streamed page's connection carries a keepalive.
func TestAQuietDoorTurnTicks(t *testing.T) {
	s := startDoorServer(t)
	nc, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	if _, err := nc.Subscribe("chat.console.*.in", func(m *nats.Msg) {
		var in consoleInFrame
		_ = json.Unmarshal(m.Data, &in)
		go func() {
			first, _ := json.Marshal(consoleOutFrame{MessageID: "r-1", Kind: "result", TaskID: "task-1", InReplyTo: in.MessageID, CardsPending: true})
			_ = nc.Publish(in.ReplySubject, first)
			time.Sleep(400 * time.Millisecond)
			report, _ := json.Marshal(consoleOutFrame{MessageID: "n-1", Kind: "notify", ReplyTo: "task-1", Report: true, Text: "done"})
			_ = nc.Publish(in.ReplySubject, report)
		}()
	}); err != nil {
		t.Fatal(err)
	}
	_ = nc.Flush()
	d := testDoor(t, s.ClientURL())
	d.keepaliveEvery = 50 * time.Millisecond
	var ticks int
	reply, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "audit", "", func(string) {}, nil, func() { ticks++ })
	if err != nil || reply != "done" {
		t.Fatalf("turn = %q, %v", reply, err)
	}
	if ticks < 2 {
		t.Fatalf("ticks = %d during a 400ms quiet wait at 50ms", ticks)
	}
}

// A bus the console can't reach leaves it running, and a door turn fails at
// once saying it wasn't sent.
func TestADoorTurnWithTheBusDownIsNotSent(t *testing.T) {
	nc, err := nats.Connect("nats://127.0.0.1:1", nats.RetryOnFailedConnect(true), nats.MaxReconnects(-1))
	if err != nil {
		t.Fatalf("connect with retry on: %v", err)
	}
	t.Cleanup(nc.Close)
	d := &consoleDoor{nc: nc, firstFrame: time.Second}
	_, err = d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "hello", "", func(string) {}, nil, nil)
	if !errors.Is(err, errConsoleDoorDown) || doorErrorCode(err) != "bus_not_connected" {
		t.Fatalf("err = %v, want errConsoleDoorDown", err)
	}
}

// The door keeps dialing a bus that refuses its credential: nats.go would
// otherwise close the connection for good after the same authorization
// error twice running, and a closed connection never comes back, so every
// turn would fail errConsoleDoorDown until the pod restarted. Serial: it
// frees a port and binds it again.
func TestTheDoorKeepsDialingABusThatRefusesItsCredential(t *testing.T) {
	const good = "the-token-the-pod-holds"
	probe := startDoorServer(t)
	port := probe.Addr().(*net.TCPAddr).Port
	probe.Shutdown()
	start := func(token string) *natsserver.Server {
		s, err := natsserver.NewServer(&natsserver.Options{Host: "127.0.0.1", Port: port, NoLog: true, NoSigs: true, Authorization: token})
		if err != nil {
			t.Fatal(err)
		}
		go s.Start()
		if !s.ReadyForConnections(10 * time.Second) {
			t.Fatal("nats-server not ready")
		}
		return s
	}
	srv := start(good)
	var closed atomic.Int32
	var refusals atomic.Int32
	d := &consoleDoor{firstFrame: time.Second}
	opts := append(d.connOptions(func(error) { closed.Add(1) }), nats.Token(good),
		nats.ReconnectWait(10*time.Millisecond), nats.ReconnectJitter(0, 0),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) {
			if errors.Is(err, nats.ErrAuthorization) {
				refusals.Add(1)
			}
		}))
	nc, err := nats.Connect(srv.ClientURL(), opts...)
	if err != nil {
		t.Fatal(err)
	}
	d.nc = nc
	t.Cleanup(d.close)

	srv.Shutdown()
	other := start("a-token-the-pod-does-not-have")
	waitFor(t, "the bus to refuse the door several times", func() bool { return refusals.Load() >= 3 || nc.IsClosed() })
	other.Shutdown()
	if nc.IsClosed() || closed.Load() != 0 {
		t.Fatalf("the door closed after the bus refused its credential (closed handler ran %d times)", closed.Load())
	}
	back := start(good)
	t.Cleanup(back.Shutdown)
	waitFor(t, "the door to reconnect", nc.IsConnected)
}

// A door connection closed for good, other than by the console's own close,
// runs onClosed (the console exits so the pod restarts); the console's own
// drain at shutdown does not.
func TestADoorClosedForGoodRunsItsClosedHandler(t *testing.T) {
	s := startDoorServer(t)
	connect := func(onClosed func(error)) *consoleDoor {
		d := &consoleDoor{firstFrame: time.Second}
		nc, err := nats.Connect(s.ClientURL(), d.connOptions(onClosed)...)
		if err != nil {
			t.Fatal(err)
		}
		d.nc = nc
		return d
	}
	var closed atomic.Int32
	d := connect(func(error) { closed.Add(1) })
	d.nc.Close()
	waitFor(t, "the closed handler", func() bool { return closed.Load() == 1 })

	var drained atomic.Int32
	d2 := connect(func(error) { drained.Add(1) })
	d2.close()
	waitFor(t, "the drain to close the connection", d2.nc.IsClosed)
	time.Sleep(100 * time.Millisecond)
	if drained.Load() != 0 {
		t.Fatalf("the console's own close ran the closed handler")
	}
}

// With the console door on, replies into legacy agent-owned sessions (event
// triage, scheduled checks) do not fall through to the agent API door.
func TestAnAgentSessionReplyIsRefusedWhenGatewayTurnsIsOn(t *testing.T) {
	s := startDoorServer(t)
	got := fakeDoorGateway(t, s.ClientURL(), func(in consoleInFrame) []consoleOutFrame {
		return []consoleOutFrame{{MessageID: "r", Kind: "result", InReplyTo: in.MessageID, Text: "from the gateway"}}
	})
	fake, srv := setupServer(t)
	srv.door = testDoor(t, s.ClientURL())
	fake.seed("k8s-evt-0000000a", "api_server", "Triage k8s-evt-0000000a")
	fake.mu.Lock()
	fake.stream = hermesTurnStream
	fake.mu.Unlock()
	if rec := serve(srv.routes(), chatReq(`{"message":"is it fixed?","session_id":"k8s-evt-0000000a"}`)); rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "gateway_turns_only") {
		t.Fatalf("plain: status %d: %s", rec.Code, rec.Body.String())
	}
	if rec := serve(srv.routes(), streamReq(`{"message":"is it fixed?","session_id":"k8s-evt-0000000a"}`)); rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "gateway_turns_only") {
		t.Fatalf("stream: status %d: %s", rec.Code, rec.Body.String())
	}
	if len(*got) != 0 {
		t.Fatalf("an agent-session reply went to the console door: %+v", *got)
	}
}

// The status says which door the console's turns use, so the page can say
// what it is talking to.
func TestTheStatusNamesTheDoor(t *testing.T) {
	_, srv := setupServer(t)
	if got := decode[statusResponse](t, serve(srv.routes(), httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/status", nil))); got.Door != doorAgentAPI {
		t.Fatalf("door off: %q", got.Door)
	}
	s := startDoorServer(t)
	srv.door = testDoor(t, s.ClientURL())
	if got := decode[statusResponse](t, serve(srv.routes(), httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/status", nil))); got.Door != doorGateway {
		t.Fatalf("door on: %q", got.Door)
	}
}

// The page learns the door from the status, once: a change runs each hook,
// and the same door again runs none. Anything else reads as the agent API
// door.
func TestThePageTakesTheDoorFromTheStatus(t *testing.T) {
	script := `let consoleDoor = "agent-api"; const consoleDoorHooks = [];
` + pageJS(t, "gatewayDoor", "setConsoleDoor") + `
let runs = 0; consoleDoorHooks.push(() => runs++);
const out = [];
setConsoleDoor("gateway"); out.push(gatewayDoor(), runs);
setConsoleDoor("gateway"); out.push(runs);
setConsoleDoor("something-else"); out.push(gatewayDoor(), runs);
setConsoleDoor(undefined); out.push(runs);
console.log(out.join(","));`
	if got := runPageJS(t, script); got != "true,1,1,false,2,2" {
		t.Fatalf("got %q", got)
	}
	page := pageSource(t)
	for _, want := range []string{"let consoleDoor = \"agent-api\";", "const consoleDoorHooks = [];", "setConsoleDoor(data.door);"} {
		if !strings.Contains(page, want) {
			t.Errorf("the page lacks %q", want)
		}
	}
}

// barrierDeadline is a context with a deadline that ends as that deadline
// passing does (context.DeadlineExceeded), but when the test calls expire,
// not when the clock reaches it. A test of a turn that times out after the
// gateway answered expires it from the status callback, once the answer is
// in, so its result never depends on where a short timer lands.
type barrierDeadline struct {
	context.Context
	deadline time.Time
	done     chan struct{}
	once     sync.Once
}

func newBarrierDeadline(deadline time.Time) *barrierDeadline {
	return &barrierDeadline{Context: context.Background(), deadline: deadline, done: make(chan struct{})}
}

func (c *barrierDeadline) Deadline() (time.Time, bool) { return c.deadline, true }
func (c *barrierDeadline) Done() <-chan struct{}       { return c.done }
func (c *barrierDeadline) expire()                     { c.once.Do(func() { close(c.done) }) }
func (c *barrierDeadline) Err() error {
	select {
	case <-c.done:
		return context.DeadlineExceeded
	default:
		return nil
	}
}

// A turn the console gives up on (its deadline passes after the gateway took
// it) sends a cancel frame naming that turn and returns what the gateway
// answered; the turn frame itself carried the deadline.
func TestADoorTurnThatTimesOutCancelsItsTurn(t *testing.T) {
	s := startDoorServer(t)
	got := fakeDoorGateway(t, s.ClientURL(), func(in consoleInFrame) []consoleOutFrame {
		if in.Kind == "cancel" {
			return []consoleOutFrame{
				{MessageID: "c-2", Text: "🛑 cancel sent", InReplyTo: in.MessageID},
				{MessageID: "e-2", Kind: "notice", InReplyTo: in.MessageID},
			}
		}
		return []consoleOutFrame{{MessageID: "c-1", Text: "⏳ working"}}
	})
	d := testDoor(t, s.ClientURL())
	// The deadline passes once the gateway's first line is in (the status
	// callback), never before it: a first-frame wait that long is only a hang.
	d.firstFrame = 30 * time.Second
	deadline := time.Now().Add(time.Minute)
	ctx := newBarrierDeadline(deadline)
	_, err := d.turn(ctx, "0123456789abcdef0123456789abcdef", "a long one", "Bearer tok", func(string) { ctx.expire() }, nil, nil)
	var gaveUp *consoleTurnGaveUp
	if !errors.As(err, &gaveUp) || gaveUp.outcome != "🛑 cancel sent" || !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("turn err = %v (%T)", err, err)
	}
	if doorErrorCode(err) != "turn_timeout" {
		t.Fatalf("code = %q", doorErrorCode(err))
	}
	if len(*got) != 2 {
		t.Fatalf("frames sent = %+v, want the turn and its cancel", *got)
	}
	turn, c := (*got)[0], (*got)[1]
	if turn.Deadline != deadline.UnixMilli() {
		t.Fatalf("turn deadline = %d, want the context's (%d)", turn.Deadline, deadline.UnixMilli())
	}
	if c.Kind != "cancel" || c.Cancel != turn.MessageID || c.Text != "" || c.Token != "Bearer tok" ||
		!replySubjectShape.MatchString(c.ReplySubject) || c.ReplySubject == turn.ReplySubject || c.MessageID == turn.MessageID {
		t.Fatalf("cancel frame = %+v (turn %+v)", c, turn)
	}
}

// A cancel nobody answers returns after the bound with no outcome. Serial: it
// checks a wall clock bound, a short one injected (cancelWait) with a wide
// margin above it; the bound in production is consoleDoorCancelWait.
func TestADoorCancelNobodyAnswersEndsAtTheBound(t *testing.T) {
	s := startDoorServer(t)
	nc, err := nats.Connect(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	d := testDoor(t, s.ClientURL())
	if got := d.cancelBound(); got != consoleDoorCancelWait {
		t.Fatalf("cancel bound = %s, want consoleDoorCancelWait (%s)", got, consoleDoorCancelWait)
	}
	const bound = 2 * time.Second
	d.cancelWait = bound
	start := time.Now()
	if out, ended := d.cancelTurn("0123456789abcdef0123456789abcdef", "m-1", ""); out != "" || ended {
		t.Fatalf("outcome = %q, ended = %v, want none", out, ended)
	}
	// A timer never fires early, so the lower bound is exact; the upper one
	// only catches a wait that ignores the bound.
	if el := time.Since(start); el < bound || el > bound+30*time.Second {
		t.Fatalf("waited %s, want about %s", el, bound)
	}
	// With no end at all, the page says the turn may still be running.
	msg := (&consoleTurnGaveUp{cause: context.DeadlineExceeded}).Error()
	if !strings.Contains(msg, "heard nothing back") || strings.Contains(msg, "took the cancel") {
		t.Fatalf("no-answer message = %q", msg)
	}
}

// A cancel whose own turn ends with no line before it was still taken: on an
// unowned conversation, a turn taken out of the session cap's line gets its
// "won't run" line on that turn's reply subject, so the cancel's subject sees
// only the bare end. The page says the gateway took the cancel, not that it
// heard nothing back.
func TestADoorCancelAnsweredWithABareEndWasTaken(t *testing.T) {
	s := startDoorServer(t)
	fakeDoorGateway(t, s.ClientURL(), func(in consoleInFrame) []consoleOutFrame {
		if in.Kind == "cancel" {
			return []consoleOutFrame{{MessageID: "e-2", Kind: "notice", InReplyTo: in.MessageID}}
		}
		return []consoleOutFrame{{MessageID: "c-1", Text: "⏳ waiting for a free session"}}
	})
	d := testDoor(t, s.ClientURL())
	d.firstFrame = 30 * time.Second
	ctx := newBarrierDeadline(time.Now().Add(time.Minute))
	_, err := d.turn(ctx, "0123456789abcdef0123456789abcdef", "a long one", "", func(string) { ctx.expire() }, nil, nil)
	var gaveUp *consoleTurnGaveUp
	// ended is set only by the cancel's own end frame; the bound running out
	// leaves it false, so it shows the end, not the bound, released the tab.
	if !errors.As(err, &gaveUp) || gaveUp.outcome != "" || !gaveUp.ended {
		t.Fatalf("turn err = %v (%+v)", err, gaveUp)
	}
	if msg := err.Error(); !strings.Contains(msg, "the gateway took the cancel") || !strings.Contains(msg, "check the conversation for the outcome") || strings.Contains(msg, "heard nothing back") {
		t.Fatalf("message = %q", msg)
	}
}

// On the JSON route the turn's context is the request's: a request that ends
// (a closed tab) after the gateway answered sends the cancel as the timeout
// does.
func TestADoorTurnWhoseRequestEndsCancelsItsTurn(t *testing.T) {
	s := startDoorServer(t)
	got := fakeDoorGateway(t, s.ClientURL(), func(in consoleInFrame) []consoleOutFrame {
		if in.Kind == "cancel" {
			return []consoleOutFrame{{MessageID: "e-2", Kind: "notice", InReplyTo: in.MessageID, Text: "🛑 cancel sent"}}
		}
		return []consoleOutFrame{{MessageID: "c-1", Text: "⏳ working"}}
	})
	d := testDoor(t, s.ClientURL())
	d.firstFrame = 30 * time.Second
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	// The request ends once the gateway's first line is in.
	_, err := d.turn(ctx, "0123456789abcdef0123456789abcdef", "a long one", "", func(string) { cancel() }, nil, nil)
	var gaveUp *consoleTurnGaveUp
	if !errors.As(err, &gaveUp) || !errors.Is(err, context.Canceled) || gaveUp.outcome != "🛑 cancel sent" {
		t.Fatalf("turn err = %v", err)
	}
	if len(*got) != 2 || (*got)[1].Kind != "cancel" || (*got)[1].Cancel != (*got)[0].MessageID || (*got)[0].Deadline != 0 {
		t.Fatalf("frames = %+v, want the turn (no deadline: the context had none) and its cancel", *got)
	}
}
