package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/gateway"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// startTestServerReadyTimeout bounds how long a test waits for the embedded
// nats-server to accept connections before failing loudly instead of hanging.
const startTestServerReadyTimeout = 10 * time.Second

// unreachableNATSURL is a loopback port nothing listens on. lib.Connect
// dials once with no retry-on-failed-connect, so a refused port fails the
// dial immediately rather than waiting out a timeout.
const unreachableNATSURL = "nats://127.0.0.1:1"

// TestMain clears every door knob for the package: the cases below pin what
// changes which FromEnv error fires, and a developer's exported door pair
// (what running the gateway locally with a door needs) would otherwise skip
// the "no chat backend" refusal or add a token refusal before the dial. One
// place, so the next knob cannot reopen this per test.
func TestMain(m *testing.M) {
	for _, k := range []string{
		"A2A_DOOR_LISTEN", "A2A_DOOR_TOKEN", "A2A_DOOR_PRINCIPAL_MAP", "A2A_DOOR_PUBLIC_URL",
		"A2A_INJECT_LISTEN", "A2A_INJECT_TOKEN", "A2A_INJECT_PRINCIPAL_MAP",
		"A2A_SPAWN_SESSIONS", "A2A_SESSION_SERVICE_ACCOUNT", "A2A_DEFAULT_ADDRESSEE",
		"A2A_TEAMS_RELAY_URL",
	} {
		os.Unsetenv(k)
	}
	os.Exit(m.Run())
}

// realMain's first call is gateway.FromEnv, and every case below is refused
// there, so none of them dials NATS. Each case pins A2A_CHAT_DISPLAY_MODE to
// empty because FromEnv validates it before NATS_URL: a CI environment with
// a stray value there would otherwise change which error fires. The Slack
// pair is cleared for the same reason: a stray SLACK_BOT_TOKEN arms Slack,
// and half a pair turns any case into the half-pair refusal.
func TestRealMainRefusesBadConfigBeforeDialing(t *testing.T) {
	cases := []struct {
		name string
		env  map[string]string
		want string
	}{
		{
			name: "NATS_URL empty",
			env:  map[string]string{"NATS_URL": "", "DISCORD_TOKEN": "tok"},
			want: "NATS_URL",
		},
		{
			name: "half a slack pair",
			env: map[string]string{
				"NATS_URL":        "nats://127.0.0.1:1",
				"SLACK_BOT_TOKEN": "xoxb-tok",
			},
			want: "SLACK_BOT_TOKEN and SLACK_APP_TOKEN arm Slack together",
		},
		{
			// A door with no token never arms. The fence in front of it does
			// not govern the port-forward its caller uses, so there is no
			// unauthenticated mode to fall back to.
			name: "the door armed without a token",
			env: map[string]string{
				"NATS_URL":          "nats://127.0.0.1:1",
				"DISCORD_TOKEN":     "tok",
				"A2A_INJECT_LISTEN": ":8099",
			},
			want: "A2A_INJECT_TOKEN",
		},
		{
			name: "no backend set",
			env: map[string]string{
				"NATS_URL":            "nats://127.0.0.1:1",
				"DISCORD_TOKEN":       "",
				"A2A_GCHAT_RELAY_URL": "",
			},
			want: "no chat backend",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("A2A_CHAT_DISPLAY_MODE", "")
			t.Setenv("NATS_URL", "")
			t.Setenv("DISCORD_TOKEN", "")
			t.Setenv("A2A_GCHAT_RELAY_URL", "")
			t.Setenv("SLACK_BOT_TOKEN", "")
			t.Setenv("SLACK_APP_TOKEN", "")
			t.Setenv("A2A_INJECT_LISTEN", "")
			t.Setenv("A2A_INJECT_TOKEN", "")
			t.Setenv("A2A_DOOR_LISTEN", "")
			t.Setenv("A2A_CONSOLE_DOOR", "")
			for k, v := range tc.env {
				t.Setenv(k, v)
			}
			log := slog.New(slog.NewJSONHandler(io.Discard, nil))
			err := realMain(context.Background(), log)
			if err == nil {
				t.Fatalf("realMain returned nil, want an error naming %q", tc.want)
			}
			if !strings.Contains(err.Error(), tc.want) {
				t.Errorf("realMain error %q, want it to name %q", err, tc.want)
			}
		})
	}
}

// The dial is the first thing after FromEnv that can fail, and its error
// has to come back out of realMain as the failure exit rather than a clean
// zero. SESSION_KV_SALT is set because FromEnv refuses an empty
// NATS_PASSWORD without a salt, which would stop the case at config.
func TestRealMainReturnsDialFailure(t *testing.T) {
	t.Setenv("A2A_CHAT_DISPLAY_MODE", "")
	t.Setenv("NATS_URL", unreachableNATSURL)
	t.Setenv("NATS_USER", "")
	t.Setenv("NATS_PASSWORD", "")
	t.Setenv("SESSION_KV_SALT", "test-salt")
	t.Setenv("DISCORD_TOKEN", "tok")
	t.Setenv("A2A_GCHAT_RELAY_URL", "")
	t.Setenv("SLACK_BOT_TOKEN", "")
	t.Setenv("SLACK_APP_TOKEN", "")
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	err := realMain(context.Background(), log)
	if !errors.Is(err, nats.ErrNoServers) {
		t.Fatalf("realMain against %s returned %v, want a wrapped nats.ErrNoServers", unreachableNATSURL, err)
	}
	if got := run(); got != exitFailure {
		t.Errorf("run() = %d, want %d", got, exitFailure)
	}
}

// A config error is the one path a test can reach without a bus, and run
// must report it as the failure exit rather than a clean zero.
func TestRunExitsNonZeroOnConfigError(t *testing.T) {
	t.Setenv("A2A_CHAT_DISPLAY_MODE", "")
	t.Setenv("NATS_URL", "")
	t.Setenv("DISCORD_TOKEN", "")
	t.Setenv("A2A_GCHAT_RELAY_URL", "")
	t.Setenv("SLACK_BOT_TOKEN", "")
	t.Setenv("SLACK_APP_TOKEN", "")
	if got := run(); got != exitFailure {
		t.Errorf("run() = %d, want %d", got, exitFailure)
	}
}

// startTestServer starts an embedded, no-auth nats-server on a random port
// for buildAdapters tests that need a real bus but no gateway config.
func startTestServer(t *testing.T) *natsserver.Server {
	return startTestServerWithOptions(t, false)
}

func startJetStreamTestServer(t *testing.T) *natsserver.Server {
	return startTestServerWithOptions(t, true)
}

func startTestServerWithOptions(t *testing.T, jetStream bool) *natsserver.Server {
	t.Helper()
	opts := &natsserver.Options{
		Host:      "127.0.0.1",
		Port:      -1,
		JetStream: jetStream,
		NoLog:     true,
		NoSigs:    true,
		StoreDir:  t.TempDir(),
	}
	s, err := natsserver.NewServer(opts)
	if err != nil {
		t.Fatalf("NewServer: %v", err)
	}
	go s.Start()
	if !s.ReadyForConnections(startTestServerReadyTimeout) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(s.Shutdown)
	return s
}

// fakePrimary is a gateway.Adapter stand-in for buildAdapters tests: it
// proves the primary backend is still reachable through the mux without
// standing up a real Discord or Google Chat adapter.
type fakePrimary struct{ posts []string }

func newFakePrimary() *fakePrimary { return &fakePrimary{} }

func (f *fakePrimary) Run(ctx context.Context, handler func(gateway.InboundMessage)) error {
	<-ctx.Done()
	return ctx.Err()
}

func (f *fakePrimary) Post(conversation, text string) (string, error) {
	f.posts = append(f.posts, conversation)
	return "1", nil
}

func (f *fakePrimary) Edit(conversation, messageID, text string) error {
	return nil
}

func (f *fakePrimary) PostMessage(conversation string, m gateway.OutMessage) (string, error) {
	return f.Post(conversation, m.Text)
}

func (f *fakePrimary) EditMessage(conversation, messageID string, m gateway.OutMessage) error {
	return nil
}

func (f *fakePrimary) Roster(conversation string) ([]string, bool, error) {
	return nil, true, nil
}

func (f *fakePrimary) OpenDirect(userID string) (string, error) {
	return "", nil
}

func (f *fakePrimary) React(string, string, string) error          { return nil }
func (f *fakePrimary) RemoveReaction(string, string, string) error { return nil }

// TestBuildAdaptersIncludesTheConsole proves buildAdapters wires both the
// configured chat backend and the console adapter behind one mux: a post to
// either backend's prefix must reach it (spec-chatops-gateway.md, "The
// console adapter").
func TestBuildAdaptersIncludesTheConsole(t *testing.T) {
	s := startTestServer(t)
	cfg := &gateway.Config{NATSURL: s.ClientURL(), DiscordToken: "x"}
	primary := newFakePrimary()
	m, err := buildAdapters(cfg, map[string]gateway.Adapter{"discord": primary}, nil, slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := m.Post("console:tab-1", "hi"); err != nil {
		t.Errorf("console not wired: %v", err)
	}
	if _, err := m.Post("discord:g/c", "hi"); err != nil {
		t.Errorf("primary not wired: %v", err)
	}
}

// TestBuildAdaptersCarriesEveryRealBackend proves two armed backends both sit
// behind the mux beside the console: a post to each prefix reaches its own
// adapter.
func TestBuildAdaptersCarriesEveryRealBackend(t *testing.T) {
	s := startTestServer(t)
	cfg := &gateway.Config{NATSURL: s.ClientURL(), GchatRelayURL: "http://relay", SlackBotToken: "xoxb-1", SlackAppToken: "xapp-1"}
	gchat, slack := newFakePrimary(), newFakePrimary()
	m, err := buildAdapters(cfg, map[string]gateway.Adapter{"gchat": gchat, "slack": slack}, nil, slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	for _, conv := range []string{"console:tab-1", "gchat:spaces/A", "slack:C1/1.1"} {
		if _, err := m.Post(conv, "hi"); err != nil {
			t.Errorf("%s not wired: %v", conv, err)
		}
	}
	if len(gchat.posts) != 1 || len(slack.posts) != 1 {
		t.Fatalf("posts reached gchat=%d slack=%d, want one each", len(gchat.posts), len(slack.posts))
	}
}

// TestChatNotifiersArmOnePerBackend proves each real backend gets its own
// chat.notify route, in cfg.Backends() order, and that one backend's
// malformed home channel leaves the other's route armed.
func TestChatNotifiersArmOnePerBackend(t *testing.T) {
	gchat, err := gateway.NewGoogleChatAdapter("http://relay.invalid", "/nonexistent/token", slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	slack, err := gateway.NewSlackAdapter("xoxb-stub", "xapp-stub", slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	conversations := func(gateway.Adapter) gateway.NotifyConversations { return stubConversations{} }
	// The malformed-home case below logs its refusal by design; keep it out of the test output.
	quiet := slog.New(slog.NewTextHandler(io.Discard, nil))
	cfg := &gateway.Config{GchatRelayURL: "http://relay.invalid", SlackBotToken: "xoxb-stub", SlackAppToken: "xapp-stub",
		GchatHomeChannel: "spaces/AAAA", SlackHomeChannel: "C0HOME"}
	ns := chatNotifiers(cfg, map[string]gateway.Adapter{"gchat": gchat, "slack": slack}, conversations, quiet)
	if len(ns) != 2 {
		t.Fatalf("%d routes armed, want 2", len(ns))
	}
	if ns[0].Backend() != lib.NotifyPlatformGchat || ns[1].Backend() != lib.NotifyPlatformSlack {
		t.Fatalf("routes = %s, %s; want %s then %s", ns[0].Backend(), ns[1].Backend(), lib.NotifyPlatformGchat, lib.NotifyPlatformSlack)
	}
	// A malformed Slack home arms Chat's route alone.
	cfg.SlackHomeChannel = "#ops"
	if ns := chatNotifiers(cfg, map[string]gateway.Adapter{"gchat": gchat, "slack": slack}, conversations, quiet); len(ns) != 1 || ns[0].Backend() != lib.NotifyPlatformGchat {
		t.Fatalf("with a malformed Slack home: %d routes, want Chat's alone", len(ns))
	}
}

// TestTheInjectRouteArmsOnlyWithTheInjectDoor holds the gateway half of the
// inject notify gate: with no inject door (A2A_INJECT_LISTEN and its token
// unset, which is every install but an eval one) there is no route on
// chat.notify.inject, so the gateway neither subscribes to nor answers it;
// with the door armed the route is on that subject and no other.
func TestTheInjectRouteArmsOnlyWithTheInjectDoor(t *testing.T) {
	conversations := func(gateway.Adapter) gateway.NotifyConversations { return stubConversations{} }
	if n := injectNotifier(nil, conversations, slog.Default()); n != nil {
		t.Fatalf("no inject door, yet a route on %s", n.Subject())
	}
	cfg := &gateway.Config{InjectListen: "127.0.0.1:0", InjectToken: "inject-route-test-token"}
	if !cfg.InjectArmed() {
		t.Fatal("the test config does not arm the inject door")
	}
	door, err := newInjectDoor(cfg, slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	n := injectNotifier(door, conversations, slog.Default())
	if n == nil {
		t.Fatal("the inject door is armed, yet it has no route")
	}
	if n.Subject() != lib.NotifySubjectInject || n.Subject() == lib.NotifySubjectConsole {
		t.Fatalf("route subject = %q, want %q", n.Subject(), lib.NotifySubjectInject)
	}
	if !n.ServesConversations() {
		t.Fatal("the inject route does not serve conversations")
	}
}

// keepingConversations is stubConversations that also keeps planted
// reports, as the gateway's own conversations do.
type keepingConversations struct{ stubConversations }

func (keepingConversations) KeepPlantedReport(string, string, string) {}

// TestThePlantRouteArmsOnlyWithTheInjectDoor holds the gateway half of the
// plant route's gate: the door's plant route stays refused (404) until
// realMain hands an armed door the gateway's report keeper, which it does
// beside the inject notify route. A door built without that hand-over, and
// every install with no inject door, has no plant route at all.
func TestThePlantRouteArmsOnlyWithTheInjectDoor(t *testing.T) {
	cfg := &gateway.Config{InjectListen: "127.0.0.1:0", InjectToken: "inject-plant-test-token"}
	door, err := newInjectDoor(cfg, slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	if door.PlantArmed() {
		t.Fatal("a door nothing armed takes plants")
	}
	keeping := func(gateway.Adapter) gateway.NotifyConversations { return keepingConversations{} }
	if injectNotifier(door, keeping, slog.Default()) == nil || !door.PlantArmed() {
		t.Fatal("the armed inject door has no plant route")
	}
	// Conversations that keep no reports arm no plant: a plant there would
	// be kept nowhere, and no turn could carry it.
	bare, err := newInjectDoor(cfg, slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	stub := func(gateway.Adapter) gateway.NotifyConversations { return stubConversations{} }
	if injectNotifier(bare, stub, slog.Default()); bare.PlantArmed() {
		t.Fatal("a door whose conversations keep nothing takes plants")
	}
	// A production-shaped config arms no inject door, so there is no door to
	// plant on.
	if (&gateway.Config{}).InjectArmed() {
		t.Fatal("a config with no inject listen address arms the inject door")
	}
}

// TestComposeAdaptersKeepsTheDoorOnTop builds the stack realMain drives with
// both doors in it, the case nothing else exercises. The inject door has to
// sit above the mux: the gateway finds its probe and observers by type
// assertion on the top of the stack, and the mux has no key for an inject:
// conversation. Both shapes are covered, the door beside a real backend and
// the inject-only eval install, where the console is the only chat backend.
func TestComposeAdaptersKeepsTheDoorOnTop(t *testing.T) {
	s := startTestServer(t)
	for _, tc := range []struct {
		name    string
		cfg     *gateway.Config
		primary *fakePrimary
	}{
		{"beside discord", &gateway.Config{NATSURL: s.ClientURL(), DiscordToken: "x", InjectListen: "127.0.0.1:0", InjectToken: "token"}, newFakePrimary()},
		{"inject only", &gateway.Config{NATSURL: s.ClientURL(), InjectListen: "127.0.0.1:0", InjectToken: "token"}, nil},
		{"both doors beside discord", &gateway.Config{NATSURL: s.ClientURL(), DiscordToken: "x", InjectListen: "127.0.0.1:0", InjectToken: "token", A2ADoorListen: "127.0.0.1:0", A2ADoorToken: "token"}, newFakePrimary()},
		{"both doors alone", &gateway.Config{NATSURL: s.ClientURL(), InjectListen: "127.0.0.1:0", InjectToken: "token", A2ADoorListen: "127.0.0.1:0", A2ADoorToken: "token"}, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			door, err := gateway.NewInjectAdapter(tc.cfg.InjectListen, tc.cfg.InjectToken, time.Second, slog.Default())
			if err != nil {
				t.Fatal(err)
			}
			var backends map[string]gateway.Adapter
			if tc.primary != nil {
				backends = map[string]gateway.Adapter{"discord": tc.primary}
			}
			doors := []gateway.DoorSpec{gateway.InjectDoorSpec(door)}
			if tc.cfg.A2ADoorArmed() {
				a2a, err := gateway.NewA2ADoor(tc.cfg.A2ADoorListen, tc.cfg.A2ADoorToken, gateway.A2ADoorOptions{DefaultAddressee: "platform"})
				if err != nil {
					t.Fatal(err)
				}
				doors = append(doors, gateway.A2ADoorSpec(a2a))
			}
			a, err := composeAdapters(tc.cfg, backends, doors, nil, slog.Default())
			if err != nil {
				t.Fatal(err)
			}
			if _, ok := a.(gateway.ProbeSink); !ok {
				t.Error("the door's ProbeSink is hidden: the gateway cannot hand it the probe")
			}
			if _, ok := a.(gateway.TaskObserver); !ok {
				t.Error("the door's TaskObserver is hidden: its requests never see their task")
			}
			if _, ok := a.(gateway.InboundObserver); !ok {
				t.Error("the door's InboundObserver is hidden: its drops and turn ends go unreported")
			}
			id, err := a.Post("inject:case-1", "hi")
			if err != nil || !strings.HasPrefix(id, "inj-") {
				t.Errorf("inject post = %q, %v; want the door's own message id", id, err)
			}
			if _, err := a.Post("console:tab-1", "hi"); err != nil {
				t.Errorf("console not wired: %v", err)
			}
			if tc.cfg.A2ADoorArmed() {
				id, err := a.Post("a2a:caller:ctx-1", "hi")
				if err != nil || !strings.HasPrefix(id, "a2a-") {
					t.Errorf("a2a post = %q, %v; want the A2A door's own message id", id, err)
				}
			}
			if tc.primary != nil {
				if _, err := a.Post("discord:g/c", "hi"); err != nil {
					t.Errorf("primary not wired: %v", err)
				}
				if len(tc.primary.posts) != 1 || tc.primary.posts[0] != "discord:g/c" {
					t.Errorf("primary saw posts %v, want only discord:g/c", tc.primary.posts)
				}
			}
		})
	}
}

// syncBuffer is an io.Writer a logger on another goroutine can write to
// while the test reads it.
type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// alertErr returns the err attribute of the first metricsUnavailableAlert
// record in a JSON log, and whether there is one.
func alertErr(t *testing.T, logged string) (string, bool) {
	t.Helper()
	for _, line := range strings.Split(strings.TrimSpace(logged), "\n") {
		if line == "" {
			continue
		}
		var rec struct {
			Level string `json:"level"`
			Msg   string `json:"msg"`
			Err   string `json:"err"`
		}
		if err := json.Unmarshal([]byte(line), &rec); err != nil {
			t.Fatalf("log line %q is not JSON: %v", line, err)
		}
		if rec.Msg == metricsUnavailableAlert && rec.Level == "ERROR" {
			return rec.Err, true
		}
	}
	return "", false
}

// A port that will not bind costs the gateway its metrics, not the
// conversations: serve must log the ALERT line and still run the gateway,
// and return what the gateway returns rather than the listener's error.
// The port case holds the metrics port with a listener of the test's own on
// every interface, as NewMetricsServer binds, so Run's net.Listen fails with
// EADDRINUSE on its goroutine. The constructor case reaches the other
// swallowed error, a port NewMetricsServer refuses.
func TestServeKeepsTheGatewayWhenTheMetricsListenerCannotStart(t *testing.T) {
	held, err := net.Listen("tcp", ":0")
	if err != nil {
		t.Fatalf("holding a port: %v", err)
	}
	t.Cleanup(func() { held.Close() })
	heldPort := held.Addr().(*net.TCPAddr).Port

	for _, tc := range []struct {
		name    string
		port    int
		wantErr string
	}{
		{"port already bound", heldPort, fmt.Sprintf("metrics listener on :%d", heldPort)},
		{"port the constructor refuses", 70000, "metrics listener port 70000 is not in"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			var logged syncBuffer
			log := slog.New(slog.NewJSONHandler(&logged, nil))
			cfg := &gateway.Config{MetricsPort: tc.port}

			// The stub gateway runs until the ALERT is logged (or 10s pass),
			// so the listener's failure lands while the gateway is running,
			// which is the production order; then it returns nil, as gw.Run
			// does on a clean shutdown, and the checks below say which half
			// is missing.
			reached := false
			run := func(context.Context) error {
				reached = true
				deadline := time.Now().Add(10 * time.Second)
				for time.Now().Before(deadline) {
					if _, ok := alertErr(t, logged.String()); ok {
						break
					}
					time.Sleep(10 * time.Millisecond)
				}
				return nil
			}

			if err := serve(ctx, cfg, gateway.NewMetrics(), nil, log, run); err != nil {
				t.Fatalf("serve returned %v, want nil: a metrics listener that cannot start must not end the gateway", err)
			}
			if !reached {
				t.Fatal("serve returned without running the gateway")
			}
			got, ok := alertErr(t, logged.String())
			if !ok {
				t.Fatalf("no %q line logged; log:\n%s", metricsUnavailableAlert, logged.String())
			}
			if !strings.Contains(got, tc.wantErr) {
				t.Errorf("ALERT err = %q, want it to name %q", got, tc.wantErr)
			}
		})
	}
}

// serve hands the gateway's readiness to the metrics listener, so the
// kubelet's probe reads whether the relay has bound, with the reason.
func TestServeAnswersReadyzFromTheGatewaysReadiness(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := ln.Addr().(*net.TCPAddr).Port
	_ = ln.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cfg := &gateway.Config{MetricsPort: port}
	readiness := func() (bool, string) { return false, "waiting for stream TASKS" }

	var status int
	var body string
	run := func(context.Context) error {
		deadline := time.Now().Add(10 * time.Second)
		for time.Now().Before(deadline) {
			resp, err := http.Get(fmt.Sprintf("http://127.0.0.1:%d%s", port, gateway.ReadyzPath))
			if err == nil {
				b, _ := io.ReadAll(resp.Body)
				_ = resp.Body.Close()
				status, body = resp.StatusCode, string(b)
				return nil
			}
			time.Sleep(20 * time.Millisecond)
		}
		return nil
	}
	if err := serve(ctx, cfg, gateway.NewMetrics(), readiness, slog.New(slog.DiscardHandler), run); err != nil {
		t.Fatal(err)
	}
	if status != http.StatusServiceUnavailable || !strings.Contains(body, "waiting for stream TASKS") {
		t.Fatalf("GET %s = %d %q, want 503 with the gateway's reason", gateway.ReadyzPath, status, body)
	}
}

func provisionTasksStream(t *testing.T, url string) {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatalf("jetstream: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if _, err := js.CreateOrUpdateStream(ctx, jetstream.StreamConfig{
		Name:      lib.TasksStream,
		Subjects:  []string{"a2a.tasks.>"},
		Retention: jetstream.LimitsPolicy,
		MaxAge:    72 * time.Hour,
	}); err != nil {
		t.Fatalf("create TASKS: %v", err)
	}
}

func freePort(t *testing.T) int {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("free port: %v", err)
	}
	defer l.Close()
	return l.Addr().(*net.TCPAddr).Port
}

// TestRealMainWiresMetrics proves realMain threads one Metrics instance across
// the adapter, the gateway, and the metrics server: pulls performed by the
// adapter are reflected on the /metrics listener served by realMain.
func TestRealMainWiresMetrics(t *testing.T) {
	s := startJetStreamTestServer(t)
	url := s.ClientURL()
	provisionTasksStream(t, url)

	relaySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/chat/a2a/events" && r.Method == http.MethodGet {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"subscription":"projects/p/subscriptions/s"}`))
			return
		}
		http.NotFound(w, r)
	}))
	t.Cleanup(relaySrv.Close)

	tokenFile := filepath.Join(t.TempDir(), "chat-token")
	if err := os.WriteFile(tokenFile, []byte("test-token"), 0o600); err != nil {
		t.Fatal(err)
	}

	metricsPort := freePort(t)

	t.Setenv("NATS_URL", url)
	t.Setenv("SESSION_KV_SALT", "test-salt")
	t.Setenv("A2A_GCHAT_RELAY_URL", relaySrv.URL)
	t.Setenv("A2A_GCHAT_TOKEN_PATH", tokenFile)
	t.Setenv("A2A_METRICS_PORT", fmt.Sprintf("%d", metricsPort))
	t.Setenv("A2A_CHAT_DISPLAY_MODE", "")
	t.Setenv("DISCORD_TOKEN", "")
	t.Setenv("SLACK_BOT_TOKEN", "")
	t.Setenv("SLACK_APP_TOKEN", "")
	t.Setenv("A2A_SPAWN_SESSIONS", "")
	t.Setenv("A2A_SESSION_SERVICE_ACCOUNT", "")
	t.Setenv("A2A_DEFAULT_ADDRESSEE", "")

	waitForRisingMetric(t, metricsPort, "kubeagents_a2a_gateway_gchat_pulls_total{outcome=\"empty\"} ")
}

// The Teams backend is handed the same counters: with only the Teams relay
// armed, its empty pulls rise on the metrics listener. Without the wiring in
// buildBackendAdapters every Teams series stays flat and nothing else fails.
func TestRealMainWiresTeamsMetrics(t *testing.T) {
	s := startJetStreamTestServer(t)
	url := s.ClientURL()
	provisionTasksStream(t, url)

	relaySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/chat/teams/events" && r.Method == http.MethodGet {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"event":null}`))
			return
		}
		http.NotFound(w, r)
	}))
	t.Cleanup(relaySrv.Close)

	tokenFile := filepath.Join(t.TempDir(), "teams-token")
	if err := os.WriteFile(tokenFile, []byte("test-token"), 0o600); err != nil {
		t.Fatal(err)
	}

	metricsPort := freePort(t)

	t.Setenv("NATS_URL", url)
	t.Setenv("SESSION_KV_SALT", "test-salt")
	t.Setenv("A2A_TEAMS_RELAY_URL", relaySrv.URL)
	t.Setenv("A2A_TEAMS_TOKEN_PATH", tokenFile)
	t.Setenv("A2A_GCHAT_RELAY_URL", "")
	t.Setenv("A2A_METRICS_PORT", fmt.Sprintf("%d", metricsPort))
	t.Setenv("A2A_CHAT_DISPLAY_MODE", "")
	t.Setenv("DISCORD_TOKEN", "")
	t.Setenv("SLACK_BOT_TOKEN", "")
	t.Setenv("SLACK_APP_TOKEN", "")
	t.Setenv("A2A_SPAWN_SESSIONS", "")
	t.Setenv("A2A_SESSION_SERVICE_ACCOUNT", "")
	t.Setenv("A2A_DEFAULT_ADDRESSEE", "")

	waitForRisingMetric(t, metricsPort, "kubeagents_a2a_gateway_teams_pulls_total{outcome=\"empty\"} ")
}

// The Teams adapter the gateway builds takes the config's message-marks
// switch: off, a mark adds no reaction through the relay; on, it adds one.
func TestBuildBackendAdaptersWiresTheTeamsMessageMarksSwitch(t *testing.T) {
	for _, on := range []bool{false, true} {
		var calls atomic.Int32
		relaySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/v1/chat/teams/api" && r.Method == http.MethodPost {
				calls.Add(1)
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`{"response":{}}`))
				return
			}
			http.NotFound(w, r)
		}))
		tokenFile := filepath.Join(t.TempDir(), "teams-token")
		if err := os.WriteFile(tokenFile, []byte("test-token"), 0o600); err != nil {
			t.Fatal(err)
		}
		cfg := &gateway.Config{TeamsRelayURL: relaySrv.URL, TeamsTokenPath: tokenFile, TeamsAdaptiveCards: true, TeamsMessageMarks: on}
		adapters, err := buildBackendAdapters(cfg, gateway.NewMetrics(), slog.Default())
		if err != nil {
			t.Fatal(err)
		}
		teams, ok := adapters[gateway.BackendTeams]
		if !ok {
			t.Fatalf("no Teams adapter among %v", adapters)
		}
		if err := teams.React("teams:19:abc@thread.tacv2", "act-1", "question"); err != nil {
			t.Fatalf("marks %v: react: %v", on, err)
		}
		relaySrv.Close()
		want := int32(0)
		if on {
			want = 1
		}
		if got := calls.Load(); got != want {
			t.Errorf("marks %v: %d reaction calls reached the relay, want %d", on, got, want)
		}
	}
}

// waitForRisingMetric runs realMain under the environment the caller set and
// waits for the series named by metricPrefix to leave zero on the metrics
// listener, then cancels and checks realMain returned cleanly.
func waitForRisingMetric(t *testing.T, metricsPort int, metricPrefix string) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	errCh := make(chan error, 1)
	go func() {
		errCh <- realMain(ctx, slog.Default())
	}()

	metricsURL := fmt.Sprintf("http://127.0.0.1:%d/metrics", metricsPort)
	client := &http.Client{Timeout: 1 * time.Second}

	deadline := time.Now().Add(10 * time.Second)
	found := false
	for time.Now().Before(deadline) {
		select {
		case err := <-errCh:
			t.Fatalf("realMain exited early while polling /metrics: %v", err)
		default:
		}
		resp, err := client.Get(metricsURL)
		if err == nil {
			body, _ := io.ReadAll(resp.Body)
			resp.Body.Close()
			bodyStr := string(body)
			if resp.StatusCode == http.StatusOK && strings.Contains(bodyStr, metricPrefix) && !strings.Contains(bodyStr, metricPrefix+"0\n") {
				found = true
				break
			}
		}
		select {
		case err := <-errCh:
			t.Fatalf("realMain exited early while polling /metrics: %v", err)
		case <-time.After(25 * time.Millisecond):
		}
	}

	cancel()
	select {
	case err := <-errCh:
		if err != nil && !errors.Is(err, context.Canceled) {
			t.Fatalf("realMain returned unexpected error: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("realMain did not exit after context cancellation")
	}

	if !found {
		t.Fatal("timed out waiting for /metrics to reflect adapter pulls")
	}
}

type stubConversations struct{}

func (stubConversations) ConversationContext(context.Context, string) (string, error) { return "", nil }
func (stubConversations) Post(string, string) (string, error)                         { return "", nil }
func (stubConversations) PostMessage(string, gateway.OutMessage) (string, error)      { return "", nil }
func (stubConversations) EditMessage(string, string, gateway.OutMessage) error        { return nil }

// A chat backend with no home channel drops every proactive post while
// conversations keep working, so the startup line saying so is a warning
// (#3320): at Info it was the only trace, and nobody reads Info. With a home
// channel the line is absent.
func TestNoHomeChannelIsLoggedAsAWarning(t *testing.T) {
	gchat, err := gateway.NewGoogleChatAdapter("http://relay.invalid", "/nonexistent/token", slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	slackBackend, err := gateway.NewSlackAdapter("xoxb-stub", "xapp-stub", slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	conversations := func(gateway.Adapter) gateway.NotifyConversations { return stubConversations{} }
	for _, tc := range []struct {
		name    string
		backend gateway.Adapter
		cfg     *gateway.Config
		warned  bool
	}{
		{"chat with no home channel", gchat, &gateway.Config{}, true},
		{"slack with no home channel", slackBackend, &gateway.Config{}, true},
		{"chat with a home channel", gchat, &gateway.Config{GchatHomeChannel: "spaces/AAAA"}, false},
		{"slack with a home channel", slackBackend, &gateway.Config{SlackHomeChannel: "C0HOME"}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var logged syncBuffer
			chatNotifier(tc.cfg, tc.backend, conversations, slog.New(slog.NewJSONHandler(&logged, nil)))
			var found map[string]any
			for _, line := range strings.Split(strings.TrimSpace(logged.buf.String()), "\n") {
				var rec map[string]any
				if json.Unmarshal([]byte(line), &rec) == nil && strings.HasPrefix(fmt.Sprint(rec["msg"]), "chat.notify home posts not armed") {
					found = rec
				}
			}
			if !tc.warned {
				if found != nil {
					t.Fatalf("logged %v with a home channel set", found)
				}
				return
			}
			if found == nil {
				t.Fatalf("no \"home posts not armed\" line; log: %s", logged.buf.String())
			}
			if found["level"] != "WARN" {
				t.Errorf("level = %v, want WARN", found["level"])
			}
		})
	}
}

// TestARouteArmedToLearnIsLoggedAsWaiting: with no home channel and the learn
// armed, the startup line says the route waits for a mention, at Info, and
// the "not armed" warning is absent: the gateway will get a home without a
// configuration change.
func TestARouteArmedToLearnIsLoggedAsWaiting(t *testing.T) {
	gchat, err := gateway.NewGoogleChatAdapter("http://relay.invalid", "/nonexistent/token", slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	slackBackend, err := gateway.NewSlackAdapter("xoxb-stub", "xapp-stub", slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	conversations := func(gateway.Adapter) gateway.NotifyConversations { return stubConversations{} }
	for _, tc := range []struct {
		name    string
		backend gateway.Adapter
		cfg     *gateway.Config
	}{
		{"chat", gchat, &gateway.Config{GchatRelayURL: "http://relay.invalid", HomeChannelRecord: "agent-home-channel", HomeChannelLearn: true}},
		{"slack", slackBackend, &gateway.Config{SlackBotToken: "xoxb-stub", HomeChannelRecord: "agent-home-channel", HomeChannelLearn: true}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var logged syncBuffer
			chatNotifier(tc.cfg, tc.backend, conversations, slog.New(slog.NewJSONHandler(&logged, nil)))
			waiting := false
			for _, line := range strings.Split(strings.TrimSpace(logged.buf.String()), "\n") {
				var rec map[string]any
				if json.Unmarshal([]byte(line), &rec) != nil {
					continue
				}
				msg := fmt.Sprint(rec["msg"])
				if strings.HasPrefix(msg, "chat.notify home posts not armed") {
					t.Fatalf("logged %v for a route armed to learn", rec)
				}
				if strings.HasPrefix(msg, "chat.notify home posts use a learned home channel") {
					waiting = rec["level"] == "INFO"
				}
			}
			if !waiting {
				t.Fatalf("no Info \"home posts wait\" line; log: %s", logged.buf.String())
			}
		})
	}
}

// The chat.notify route arms for a Google Chat or Slack backend with or without a home
// channel, always with the gateway's conversations behind it (a kanban
// card's report back to its conversation needs them, and with no home channel
// they are all the route serves); a malformed home channel or another backend
// arms nothing.
func TestTheChatNotifyRouteArmsWithConversations(t *testing.T) {
	gchat, err := gateway.NewGoogleChatAdapter("http://relay.invalid", "/nonexistent/token", slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	slackBackend, err := gateway.NewSlackAdapter("xoxb-stub", "xapp-stub", slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	conversations := func(gateway.Adapter) gateway.NotifyConversations { return stubConversations{} }
	for _, tc := range []struct {
		name    string
		backend gateway.Adapter
		home    string
		armed   bool
	}{
		{"chat with a home channel", gchat, "spaces/AAAA", true},
		{"chat with no home channel", gchat, "", true},
		{"chat with a malformed home channel", gchat, "spaces/A/threads/B", false},
		{"another backend", nil, "spaces/AAAA", false},
		{"slack with a home channel", slackBackend, "C0HOME", true},
		{"slack with no home channel", slackBackend, "", true},
		{"slack with a malformed home channel", slackBackend, "#ops", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := &gateway.Config{GchatHomeChannel: tc.home}
			if tc.backend == slackBackend {
				cfg = &gateway.Config{SlackHomeChannel: tc.home}
			}
			n := chatNotifier(cfg, tc.backend, conversations, slog.Default())
			if (n != nil) != tc.armed {
				t.Fatalf("armed = %v, want %v", n != nil, tc.armed)
			}
			if n != nil && !n.ServesConversations() {
				t.Fatal("the route armed without the gateway's conversations: every card report would be refused")
			}
			if n != nil && !n.TakesDestinations() {
				t.Fatal("the route armed without the platform's destination check: every report to a schedule's destination would fail")
			}
		})
	}
}

// TestALeaderCanBindTheDoorTheStandbyAnsweredOn: the standby answers on the
// doors' addresses until its replica leads, and the doors bind those same
// addresses inside lead, so the wrapper closes the standby first. Without
// it every elected leader's doors would fail to listen and the replica
// would crash-loop.
func TestALeaderCanBindTheDoorTheStandbyAnsweredOn(t *testing.T) {
	cfg := &gateway.Config{InjectListen: "127.0.0.1:0", InjectToken: "t"}
	standby, err := gateway.StartStandbyDoors(standbyListens(cfg), "kubeagents-system", &gateway.LeaseView{}, slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	defer standby.Stop()
	addr := standby.Addrs()[0]
	lead := leadAfterStandby(standby, func(context.Context, gateway.RunOptions) error {
		door, err := net.Listen("tcp", addr)
		if err != nil {
			return err
		}
		return door.Close()
	})
	if err := lead(context.Background(), gateway.RunOptions{}); err != nil {
		t.Fatalf("the door couldn't bind where the standby answered: %v", err)
	}
}

// TestTheStandbyAnswersOnEveryArmedDoor: the inject door and the A2A door,
// whichever are armed, and nothing when neither is.
func TestTheStandbyAnswersOnEveryArmedDoor(t *testing.T) {
	if got := standbyListens(&gateway.Config{}); len(got) != 0 {
		t.Fatalf("no doors armed, standby listens %v", got)
	}
	got := standbyListens(&gateway.Config{InjectListen: "127.0.0.1:8099", InjectToken: "t", A2ADoorListen: "127.0.0.1:8100", A2ADoorToken: "u"})
	if strings.Join(got, ",") != "127.0.0.1:8099,127.0.0.1:8100" {
		t.Fatalf("standby listens %v", got)
	}
}

// The inject door takes intent "confirm" exactly when the config says so:
// realMain builds it through newInjectDoor, which must arm AllowConfirm for
// A2A_INJECT_CONFIRM=true and leave it off otherwise.
func TestNewInjectDoorArmsConfirmOnlyUnderItsFlag(t *testing.T) {
	for _, confirm := range []bool{false, true} {
		cfg := &gateway.Config{InjectListen: "127.0.0.1:0", InjectToken: "tok", InjectConfirm: confirm}
		door, err := newInjectDoor(cfg, slog.New(slog.NewTextHandler(io.Discard, nil)))
		if err != nil {
			t.Fatalf("InjectConfirm=%v: %v", confirm, err)
		}
		if got := door.ConfirmAllowed(); got != confirm {
			t.Errorf("InjectConfirm=%v: door ConfirmAllowed = %v, want %v", confirm, got, confirm)
		}
	}
}

// A gateway that gave its term up because the bus was down mid-term exits
// with a termination message naming ErrTermBusLost and how long the bus was
// down, so the restart reads as that in kubectl describe; another failure
// writes none.
func TestServeExplainsABusLostExit(t *testing.T) {
	path := filepath.Join(t.TempDir(), "termination-log")
	old := terminationLogPath
	terminationLogPath = path
	t.Cleanup(func() { terminationLogPath = old })
	cfg := &gateway.Config{}
	log := slog.New(slog.DiscardHandler)

	lost := fmt.Errorf("%w for 1m0s, so the lease goes to a replica whose bus may", gateway.ErrTermBusLost)
	if err := serve(context.Background(), cfg, gateway.NewMetrics(), nil, log, func(context.Context) error { return lost }); !errors.Is(err, gateway.ErrTermBusLost) {
		t.Fatalf("serve = %v, want the bus-lost error back", err)
	}
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("termination message: %v", err)
	}
	if msg := string(b); !strings.HasPrefix(msg, "ErrTermBusLost: ") || !strings.Contains(msg, "1m0s") {
		t.Fatalf("termination message = %q, want ErrTermBusLost and the duration", msg)
	}

	_ = os.Remove(path)
	if err := serve(context.Background(), cfg, gateway.NewMetrics(), nil, log, func(context.Context) error { return errors.New("something else") }); err == nil {
		t.Fatal("serve swallowed the error")
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatalf("another failure wrote a termination message: %v", err)
	}
}

// TestA2ADoorOptionsCarryEverySignInClass: the door is armed from what the
// config read, class by class. A class the config reads but the options do
// not carry is a door that refuses every one of that class's tokens on a
// real install while every test, which builds the options directly, passes.
func TestA2ADoorOptionsCarryEverySignInClass(t *testing.T) {
	cfg := &gateway.Config{
		A2ADoorPublicURL: "https://x/a2a", DefaultAddressee: "platform", TaskDeadline: time.Minute,
		A2ADoorGoogleClientID: "client", A2ADoorAllowedUsers: []string{"dev@example.com"},
		A2ADoorEntraTenantID: "tenant", A2ADoorEntraClientID: "app", A2ADoorEntraAllowedUsers: []string{"oid"},
	}
	o := a2aDoorOptions(cfg, slog.Default())
	if o.PublicURL != cfg.A2ADoorPublicURL || o.DefaultAddressee != cfg.DefaultAddressee || o.TaskDeadline != cfg.TaskDeadline {
		t.Errorf("door options = %+v", o)
	}
	if o.GoogleClientID != cfg.A2ADoorGoogleClientID || len(o.GoogleAllowedUsers) != 1 {
		t.Errorf("the Google class is not carried: %+v", o)
	}
	if o.EntraTenantID != cfg.A2ADoorEntraTenantID || o.EntraClientID != cfg.A2ADoorEntraClientID || len(o.EntraAllowedUsers) != 1 {
		t.Errorf("the Entra class is not carried: %+v", o)
	}
	if o.Logger == nil {
		t.Error("no logger")
	}
}

// The eval switch reaches the door's caller echo, and its absence leaves the
// echo off.
func TestA2ADoorOptionsCarryTheEvalCallerEcho(t *testing.T) {
	if a2aDoorOptions(&gateway.Config{}, slog.Default()).EvalCallerEcho {
		t.Fatal("the echo is on without the eval switch")
	}
	if !a2aDoorOptions(&gateway.Config{EvalMemoryCallers: true}, slog.Default()).EvalCallerEcho {
		t.Fatal("the eval switch doesn't reach the door")
	}
}
