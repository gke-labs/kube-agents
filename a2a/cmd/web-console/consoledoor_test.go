package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strings"
	"sync"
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
	reply, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "how is the fleet", "Bearer tok", func(l string) { lines = append(lines, l) }, nil)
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
	if _, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "again", "", func(string) {}, nil); err != nil {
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
	reply, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "audit the fleet", "", func(string) {}, nil)
	if err != nil || reply != "the cards' report" {
		t.Fatalf("turn = %q, %v", reply, err)
	}
}

// An older gateway, which mirrors nothing to the reply subject, leaves the
// turn with a clear error after the first-frame bound, not a hang.
func TestADoorTurnToASilentGatewayEndsWithAClearError(t *testing.T) {
	s := startDoorServer(t)
	d := testDoor(t, s.ClientURL())
	start := time.Now()
	_, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "hello", "", func(string) {}, nil)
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
	_, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "hello", "", func(string) {}, nil)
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
	_, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "refuse me", "", func(l string) { lines = append(lines, l) }, nil)
	var refused *consoleDoorRefused
	if !errors.As(err, &refused) || refused.notice != "This conversation belongs to someone else." || doorErrorCode(err) != "turn_refused" {
		t.Fatalf("err = %v, want the refusal with its notice", err)
	}
	if len(lines) != 0 {
		t.Fatalf("another turn's line was shown as progress: %q", lines)
	}
	reply, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "stop", "", func(string) {}, nil)
	if err != nil || reply != "Stopped." {
		t.Fatalf("turn = %q, %v", reply, err)
	}
	reply, err = d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "any update?", "", func(string) {}, nil)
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
	reply, err := d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "audit", "", func(string) {}, func() { ticks++ })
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
	_, err = d.turn(context.Background(), "0123456789abcdef0123456789abcdef", "hello", "", func(string) {}, nil)
	if !errors.Is(err, errConsoleDoorDown) || doorErrorCode(err) != "bus_not_connected" {
		t.Fatalf("err = %v, want errConsoleDoorDown", err)
	}
}

// A reply into an agent-owned session (event triage, a scheduled check)
// stays on the agent API door with the console door on, streamed or not.
func TestAnAgentSessionReplyStaysOnTheAgentAPIDoor(t *testing.T) {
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
	if rec := serve(srv.routes(), chatReq(`{"message":"is it fixed?","session_id":"k8s-evt-0000000a"}`)); rec.Code != 200 {
		t.Fatalf("plain: status %d: %s", rec.Code, rec.Body.String())
	}
	events := readRelay(t, serve(srv.routes(), streamReq(`{"message":"is it fixed?","session_id":"k8s-evt-0000000a"}`)).Body.String())
	if last := events[len(events)-1]; last.name != eventReply || last.data["session_id"] != "k8s-evt-0000000a" {
		t.Fatalf("stream: final event = %+v", last)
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
