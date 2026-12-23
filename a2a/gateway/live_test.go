package gateway

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"log/slog"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/slack-go/slack"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/tools/clientcmd"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// liveTestRelayDurable keeps the in-process gateway off the deployed
// gateway's durable: bound to one durable, the two would split event
// deliveries and starve each other probabilistically (observed live, 9/3).
// One fixed name, reused across runs, so the install's max_consumers
// budget pays for exactly one extra consumer rather than one per run.
const liveTestRelayDurable = "gateway-relay-livetest"

// TestLiveAgainstInstallNATS runs the gateway (fake chat adapter, real bus
// client) against a real deployment's NATS — the W6 install via
// port-forward — under the REAL gateway user's deny-by-default grants, with
// a stand-in executor on the bridge user. This is the half of the DoD unit
// tests cannot prove: that every JetStream interaction the gateway performs
// (durable consumer on TASKS, ordered replay for tasks/get, KV on
// session-state, acks, inbox traffic) survives the permission lists.
//
// Skipped unless the env is set:
//
//	A2A_LIVE_NATS_URL=tls://127.0.0.1:4222 \
//	NATS_CA_FILE=<the install's <name>-a2a-nats-ca-bundle ca.crt> \
//	NATS_TLS_SERVER_NAME=<name>-a2a-nats.<namespace>.svc \
//	A2A_LIVE_GATEWAY_PASSWORD=... A2A_LIVE_BRIDGE_PASSWORD=... \
//	go test ./gateway -run TestLive -v -count=1
func TestLiveAgainstInstallNATS(t *testing.T) {
	url := os.Getenv("A2A_LIVE_NATS_URL")
	gwPass := os.Getenv("A2A_LIVE_GATEWAY_PASSWORD")
	brPass := os.Getenv("A2A_LIVE_BRIDGE_PASSWORD")
	consolePass := os.Getenv("A2A_LIVE_CONSOLE_PASSWORD") // empty: install predates the console identity; beat 3 skips
	if url == "" || gwPass == "" || brPass == "" {
		t.Skip("live NATS env not set; see comment")
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	client, err := lib.Connect(ctx, url,
		lib.WithName("a2a-gateway-livetest"),
		lib.WithNATSOptions(
			nats.UserInfo("gateway", gwPass),
			nats.CustomInboxPrefix("_INBOX.gateway"),
		))
	if err != nil {
		t.Fatalf("gateway connect: %v", err)
	}
	defer client.Close()

	bridge, err := lib.Connect(ctx, url,
		lib.WithName("a2a-bridge-livetest"),
		lib.WithNATSOptions(
			nats.UserInfo("bridge", brPass),
			nats.CustomInboxPrefix("_INBOX.bridge"),
		))
	if err != nil {
		t.Fatalf("bridge connect: %v", err)
	}
	defer bridge.Close()

	mapFile := t.TempDir() + "/principal-map"
	if err := os.WriteFile(mapFile, []byte("1001 test:bnaylor\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	adapter := newFakeAdapter()
	var gwAdapter Adapter = adapter
	var inProcConsole *ConsoleAdapter
	if consolePass != "" {
		console, err := NewConsoleAdapter(url,
			[]nats.Option{nats.UserInfo("gateway", gwPass), nats.CustomInboxPrefix("_INBOX.gateway")}, slog.Default())
		if err != nil {
			t.Fatalf("console adapter: %v", err)
		}
		defer console.Close()
		inProcConsole = console
		gwAdapter, err = NewMultiAdapter("discord", "console", map[string]Adapter{"discord": adapter, "console": console}, nil)
		if err != nil {
			t.Fatal(err)
		}
	}
	cfg := &Config{
		NATSURL:          url,
		PrincipalMapPath: mapFile,
		DefaultAddressee: "platform",
		IdleTTL:          30 * time.Minute,
		AttributionSalt:  []byte("live-test-salt"),
	}
	g, err := New(Options{Client: client, Adapter: gwAdapter, Config: cfg, Backend: "discord", RelayDurable: liveTestRelayDurable})
	if err != nil {
		t.Fatal(err)
	}
	go func() { _ = g.Run(ctx) }()
	time.Sleep(2 * time.Second) // let the durable bind before traffic

	// Beat 1 shape: a chat message becomes a task addressed to platform; the
	// executor answers over the bus; the reply relays back.
	marker := "live grants check " + time.Now().UTC().Format(time.RFC3339)
	adapter.inbox <- InboundMessage{
		Conversation: "discord:live/thread-livetest", Kind: "group",
		AuthorID: "1001", MessageID: "live-1", Text: marker,
	}

	// The stand-in executor finds the task the way the bridge does: from the
	// stream, under the bridge user. Match on the marker so a stale task from
	// an earlier run can never satisfy this.
	var origin *lib.Envelope
	waitFor(t, "task on the real TASKS stream", func() bool {
		task, err := findLatestLiveTask("bridge", brPass, url)
		if err != nil || task == nil {
			return false
		}
		var m lib.Message
		if json.Unmarshal(task.Payload, &m) != nil || joinTextParts(m.Parts) != marker {
			return false
		}
		origin = task
		return true
	})

	exec, err := bridge.NewTaskExecution(origin, lib.Party{Session: "platform", AgentType: "livetest-executor"}, "platform")
	if err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateSubmitted, false); err != nil {
		t.Fatalf("submitted under bridge grants: %v", err)
	}
	if err := exec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactProgress, Parts: []lib.Part{{Kind: "text", Text: "live step 1"}}}); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "rolling line edit through real grants", func() bool {
		for _, e := range adapter.editTexts() {
			if strings.Contains(e, "live step 1") {
				return true
			}
		}
		return false
	})

	// Beat 2 shape: "what is it doing" answered by replay under the gateway
	// user's grants (ordered consumer + direct get on TASKS).
	adapter.inbox <- InboundMessage{
		Conversation: "discord:live/thread-livetest", Kind: "group",
		AuthorID: "1001", MessageID: "live-2", Text: "what is it doing",
	}
	waitFor(t, "status by replay", func() bool {
		for _, p := range adapter.postTexts() {
			if strings.Contains(p, "replay") && strings.Contains(p, "working") {
				return true
			}
		}
		return false
	})

	// Beat 3 shape: a console frame under the console user's real grants
	// becomes a task with backend console, and the gateway's notice lands on
	// the conversation's .out subject.
	if consolePass != "" {
		browser, err := nats.Connect(url, append(lib.TLSOptions(), nats.UserInfo("console", consolePass), nats.CustomInboxPrefix("_INBOX.console"))...)
		if err != nil {
			t.Fatalf("connect as console: %v", err)
		}
		defer browser.Close()
		token := "livetest-" + strings.ToLower(randHex(4))
		out, err := browser.SubscribeSync("chat.console." + token + ".out")
		if err != nil {
			t.Fatal(err)
		}
		_ = browser.Flush()
		consoleMarker := "console live " + time.Now().UTC().Format(time.RFC3339)
		frame, _ := json.Marshal(ConsoleInFrame{MessageID: "c1", Text: consoleMarker})
		if err := browser.Publish("chat.console."+token+".in", frame); err != nil {
			t.Fatal(err)
		}
		_ = browser.Flush()
		var consoleTask *lib.Envelope
		waitFor(t, "console task on the real TASKS stream", func() bool {
			task, err := findLatestLiveTask("bridge", brPass, url)
			if err != nil || task == nil {
				return false
			}
			var m lib.Message
			if json.Unmarshal(task.Payload, &m) != nil || joinTextParts(m.Parts) != consoleMarker {
				return false
			}
			consoleTask = task
			return true
		})
		var auth Authority
		if err := json.Unmarshal(consoleTask.Authority, &auth); err != nil || auth.Requester.Backend != consoleBackend {
			t.Errorf("console task authority = %+v (%v)", auth, err)
		}
		// The placeholder / progress notice reaches the browser on .out —
		// and it has to be THIS adapter's. `chat.console.*.in` is core NATS
		// with no queue group, so the install's own gateway holds an equal
		// subscription and answers the same frame; accepting any frame here
		// would let the deployed gateway satisfy a beat that is supposed to
		// exercise the in-process adapter's subscription under the console
		// grants. Notice ids are `c-<bootID>-<n>` with bootID minted per
		// adapter (console.go:105), so the prefix is the discriminator.
		wantPrefix := "c-" + inProcConsole.bootID + "-"
		deadline := time.Now().Add(30 * time.Second)
		sawForeign := false
		held := false
		for time.Now().Before(deadline) {
			m, err := out.NextMsg(time.Until(deadline))
			if err != nil {
				break
			}
			var f ConsoleOutFrame
			if json.Unmarshal(m.Data, &f) != nil {
				continue
			}
			if strings.HasPrefix(f.MessageID, wantPrefix) {
				held = true
				break
			}
			sawForeign = true
		}
		if !held {
			t.Errorf("no notice from the in-process console adapter on .out (saw a frame from another gateway: %v)", sawForeign)
		}
		if sawForeign {
			t.Logf("note: another gateway answered the same frame on %s — expected against an install running this branch", token)
		}
		t.Log("console beat held: frame under console grants -> task with backend console -> notice on .out from this adapter")
	}

	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "live result: grants hold"}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "result relayed", func() bool {
		for _, p := range adapter.postTexts() {
			if p == "live result: grants hold" {
				return true
			}
		}
		return false
	})
	t.Log("live DoD (bus half) held: submit under gateway grants, execute under bridge grants, relay + replay under gateway grants")
}

// findLatestLiveTask fetches the newest message on the platform in subjects
// as the named bus user.
//
// Through lib.Connect and (*lib.Client).ReadTopicLatest, which is this exact
// read -- stream, GetLastMsgForSubject, ParseEnvelope. A hand-rolled second
// connection here would be a copy of library code that the live path does not
// exercise, so a change to how the client reads a stream would leave this test
// still passing against the old shape. The one thing it does not delegate is
// the empty case: ReadTopicLatest reports it as ErrTopicEmpty and this
// caller polls, so it becomes (nil, nil).
//
// It reads through GetLastMsgForSubject rather than a hand-rolled
// $JS.API.STREAM.MSG.GET request, because MSG.GET is granted to nobody: every
// stream the provision script creates sets --allow-direct, so nats.go picks
// DIRECT.GET from the stream's own config and the grant lists carry only that
// route. The wildcard is legal on it — the permission check reads the filter
// subject's `*` as an ordinary token under the grant's trailing `>`, measured
// for the bridge against a real server in the operator's
// TestBridgeJetStreamGrantOnARealServer.
func findLatestLiveTask(user, pass, url string) (*lib.Envelope, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	client, err := lib.Connect(ctx, url,
		lib.WithName("a2a-gateway-livefind"),
		lib.WithNATSOptions(nats.UserInfo(user, pass), nats.CustomInboxPrefix("_INBOX."+user)))
	if err != nil {
		return nil, err
	}
	defer client.Close()
	env, err := client.ReadTopicLatest(ctx, "TASKS", "a2a.tasks.platform.*.in")
	if err != nil {
		// No task on those subjects yet; the caller polls.
		if errors.Is(err, lib.ErrTopicEmpty) {
			return nil, nil
		}
		return nil, err
	}
	return env, nil
}

// TestLiveEndToEndThroughBridge is the W3 DoD's bus path with no stand-ins:
// the gateway (fake chat adapter in Discord's place) submits to platform on
// the real install, W7's bridge drives the real platform agent, and the
// real answer relays back — plus "what is it doing" answered by replay
// while the task runs. Requires the same env as TestLiveAgainstInstallNATS
// (bridge password unused here but kept for the shared gate).
func TestLiveEndToEndThroughBridge(t *testing.T) {
	url := os.Getenv("A2A_LIVE_NATS_URL")
	gwPass := os.Getenv("A2A_LIVE_GATEWAY_PASSWORD")
	if url == "" || gwPass == "" || os.Getenv("A2A_LIVE_BRIDGE") != "true" {
		t.Skip("live bridge env not set (A2A_LIVE_BRIDGE=true)")
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	client, err := lib.Connect(ctx, url,
		lib.WithName("a2a-gateway-livee2e"),
		lib.WithNATSOptions(nats.UserInfo("gateway", gwPass), nats.CustomInboxPrefix("_INBOX.gateway")))
	if err != nil {
		t.Fatalf("gateway connect: %v", err)
	}
	defer client.Close()

	mapFile := t.TempDir() + "/principal-map"
	if err := os.WriteFile(mapFile, []byte("1001 test:bnaylor\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	adapter := newFakeAdapter()
	cfg := &Config{
		NATSURL:          url,
		PrincipalMapPath: mapFile,
		DefaultAddressee: "platform",
		IdleTTL:          30 * time.Minute,
		AttributionSalt:  []byte("live-test-salt"),
	}
	g, err := New(Options{Client: client, Adapter: adapter, Config: cfg, Backend: "discord", RelayDurable: liveTestRelayDurable})
	if err != nil {
		t.Fatal(err)
	}
	go func() { _ = g.Run(ctx) }()
	time.Sleep(2 * time.Second)

	conv := "discord:live/e2e-" + time.Now().UTC().Format("150405")
	adapter.inbox <- InboundMessage{
		Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "e2e-1",
		Text: "What is the upgrade readiness of the fleet? Answer from the upgrade-readiness topic.",
	}

	// Beat 2 while it runs: status by replay, never forwarded to the bridge.
	time.Sleep(8 * time.Second)
	adapter.inbox <- InboundMessage{
		Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "e2e-2",
		Text: "what is it doing",
	}
	waitFor(t, "status answered by replay", func() bool {
		for _, p := range adapter.postTexts() {
			if strings.Contains(p, "replay") {
				return true
			}
		}
		return false
	})

	// Beat 1: the real platform agent's answer, relayed back. Hermes takes
	// its time; give it the full window.
	deadline := time.Now().Add(4 * time.Minute)
	for time.Now().Before(deadline) {
		for _, p := range adapter.postTexts() {
			low := strings.ToLower(p)
			if strings.Contains(low, "readiness") && !strings.Contains(p, "replay") && !strings.HasPrefix(p, "⏳") {
				t.Logf("real answer relayed (%d chars): %.200s", len(p), p)
				return
			}
		}
		time.Sleep(3 * time.Second)
	}
	t.Fatalf("no real answer relayed; posts so far: %q", adapter.postTexts())
}

// TestLiveSessionCapOnInstall proves S8's DoD against the real install: with
// the cap set to 2, two concurrent Delegates spawn real worker pods and a
// third is refused with the honest message while the first two keep running
// — then both complete on the real bus, so the path being capped still works
// end to end. The gateway here is in-process (fake chat adapter in Discord's
// place, the W3 convention) with the REAL pod spawner pointed at the install
// through a pinned kube context. It never calls Run, so the deployed gateway
// keeps the shared relay durable and Discord delivery keeps working - though
// that gateway will drain this test's task events and log routing errors for
// the synthetic conversations (noise, not damage; the records also age out
// through its reaper). Completion is asserted by replay (TasksGet), which
// rides an ephemeral ordered consumer of its own.
//
//	kubectl --context "$CTX" -n kubeagents-system port-forward svc/platform-agent-a2a-nats 14222:4222 &
//	A2A_LIVE_NATS_URL=tls://127.0.0.1:14222 NATS_CA_FILE=<the bundle's ca.crt> \
//	NATS_TLS_SERVER_NAME=platform-agent-a2a-nats.<namespace>.svc \
//	A2A_LIVE_GATEWAY_PASSWORD=... \
//	A2A_LIVE_KUBECONTEXT=gke_bnaylor-kagents-dev_northamerica-northeast1_a2a-next-dev \
//	go test ./gateway -run TestLiveSessionCapOnInstall -v -count=1 -timeout 15m
func TestLiveSessionCapOnInstall(t *testing.T) {
	url := os.Getenv("A2A_LIVE_NATS_URL")
	gwPass := os.Getenv("A2A_LIVE_GATEWAY_PASSWORD")
	kubeCtx := os.Getenv("A2A_LIVE_KUBECONTEXT")
	if url == "" || gwPass == "" || kubeCtx == "" {
		t.Skip("live cap env not set; see comment")
	}
	ns := envOr("A2A_LIVE_NAMESPACE", "kubeagents-system")

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	client, err := lib.Connect(ctx, url,
		lib.WithName("a2a-gateway-captest"),
		lib.WithNATSOptions(
			nats.UserInfo("gateway", gwPass),
			nats.CustomInboxPrefix("_INBOX.gateway"),
		))
	if err != nil {
		t.Fatalf("gateway connect: %v", err)
	}
	defer client.Close()

	rc, err := clientcmd.NewNonInteractiveDeferredLoadingClientConfig(
		clientcmd.NewDefaultClientConfigLoadingRules(),
		&clientcmd.ConfigOverrides{CurrentContext: kubeCtx},
	).ClientConfig()
	if err != nil {
		t.Fatalf("kubeconfig for context %q: %v", kubeCtx, err)
	}
	cs, err := kubernetes.NewForConfig(rc)
	if err != nil {
		t.Fatal(err)
	}

	mapFile := t.TempDir() + "/principal-map"
	if err := os.WriteFile(mapFile, []byte("1001 test:bnaylor\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg := &Config{
		// The spawned pods dial the bus in-cluster; only this process rides
		// the port-forward.
		NATSURL: envOr("A2A_LIVE_INCLUSTER_NATS_URL", "tls://platform-agent-a2a-nats."+ns+".svc:4222"),
		// The bus requires TLS: the spawned pod mounts the install's CA bundle
		// at the path the operator renders for every client.
		NATSCAFile:            envOr("A2A_LIVE_INCLUSTER_NATS_CA_FILE", "/etc/a2a-nats-ca/ca.crt"),
		NATSCAConfigMap:       envOr("A2A_LIVE_NATS_CA_CONFIGMAP", "platform-agent-a2a-nats-ca-bundle"),
		PrincipalMapPath:      mapFile,
		DefaultAddressee:      "platform",
		MaxSessions:           2,
		IdleTTL:               30 * time.Minute,
		AttributionSalt:       []byte("live-test-salt"),
		Namespace:             ns,
		WorkerImage:           envOr("A2A_LIVE_WORKER_IMAGE", "northamerica-northeast1-docker.pkg.dev/bnaylor-kagents-dev/a2a-demo/worker-next:latest"),
		SessionServiceAccount: envOr("A2A_SESSION_SERVICE_ACCOUNT", "agent-a2a-session"),
	}
	adapter := newFakeAdapter()
	sp := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}
	g, err := New(Options{Client: client, Adapter: adapter, Config: cfg, Backend: "discord", Spawner: sp, RelayDurable: liveTestRelayDurable})
	if err != nil {
		t.Fatal(err)
	}

	if live, err := sp.SessionPods(ctx); err != nil {
		t.Fatalf("live count against the install: %v", err)
	} else if len(live) != 0 {
		t.Skipf("install busy: %d live session pods; rerun when quiet", len(live))
	}

	convA, convB, convC := "discord:livecap/s8-a", "discord:livecap/s8-b", "discord:livecap/s8-c"
	turn := func(conv, id, text string) {
		t.Helper()
		g.handleInbound(InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: id, Text: text})
	}
	// A failed run must not leave Running workers holding the bus
	// credential; a clean one retires its task indexes. (Session records
	// themselves age out through the deployed gateway's reaper.)
	t.Cleanup(func() {
		cctx, ccancel := context.WithTimeout(context.Background(), time.Minute)
		defer ccancel()
		for _, conv := range []string{convA, convB, convC} {
			rec, err := g.reg.Get(cctx, conv)
			if err != nil || rec == nil {
				continue
			}
			for _, tr := range rec.Tasks {
				_ = g.reg.DropTask(cctx, tr.ID)
			}
			if rec.PodName != "" {
				_ = sp.Delete(cctx, rec.PodName)
			}
		}
	})

	// Task identity comes from rec.Tasks, captured right after the turn:
	// the deployed gateway drains this test's events off the shared relay
	// durable and retires ActiveTask in the shared KV as terminals land, so
	// ActiveTask is not ours to read later - the Tasks history is.
	type liveTask struct{ id, addressee string }
	taskFor := func(conv string) liveTask {
		t.Helper()
		rec, err := g.reg.Get(ctx, conv)
		if err != nil || rec == nil || len(rec.Tasks) == 0 {
			t.Fatalf("no task recorded for %s: %+v (err=%v)", conv, rec, err)
		}
		tr := rec.Tasks[len(rec.Tasks)-1]
		return liveTask{id: tr.ID, addressee: tr.Addressee}
	}

	turn(convA, "s8-live-1", "Delegate: write a haiku about pod quotas")
	taskA := taskFor(convA)
	turn(convB, "s8-live-2", "Delegate: write a haiku about resource limits")
	taskB := taskFor(convB)
	waitLive(t, "two live session pods on the install", 2*time.Minute, func() bool {
		pods, err := sp.SessionPods(ctx)
		return err == nil && len(pods) == 2
	})

	turn(convC, "s8-live-3", "Delegate: write a haiku about refusals")
	refused := false
	for _, p := range adapter.postTexts() {
		if strings.Contains(p, "2 session workers") && strings.Contains(p, "(cap 2)") {
			refused = true
		}
	}
	if !refused {
		t.Fatalf("no honest refusal at the cap; posts: %q", adapter.postTexts())
	}
	if pods, err := sp.SessionPods(ctx); err != nil || len(pods) != 2 {
		t.Fatalf("third pod appeared past the cap (n=%d, err=%v)", len(pods), err)
	}
	// A refused turn changes nothing the turn did: first contact Creates
	// the bare identity record (contextId minting is create-only, per the
	// gateway design), so conversation C has a record — but no task, no
	// pod, and no route mutation.
	if rec, err := g.reg.Get(ctx, convC); err != nil || rec == nil ||
		rec.ActiveTask != nil || rec.PodName != "" || rec.BusSession != "" || len(rec.Tasks) != 0 {
		t.Fatalf("refused conversation kept turn state: %+v (err=%v)", rec, err)
	}

	// The first two keep running to completion on the real bus — the path
	// being capped still works end to end (worker pod -> LiteLLM -> result).
	for conv, lt := range map[string]liveTask{convA: taskA, convB: taskB} {
		waitLive(t, conv+" completes", 5*time.Minute, func() bool {
			task, err := g.client.TasksGet(ctx, lt.addressee, lt.id)
			return err == nil && task.Final && task.State == lib.StateCompleted
		})
	}
}

// TestLiveSaltJoinsAcrossSurfaces proves the salt half of S9's DoD on the
// real bus: a gateway configured with the install's SESSION_KV_SALT (passed
// in as A2A_LIVE_SALT, read from platform-agent-secrets by the harness)
// publishes an authority block whose requester principal is exactly
// HMAC-SHA256(salt, principal) — the digest the shipped attribution path
// produces for the same human with the same Secret, so the cross-surface
// join resolves by digest prefix (the gateway truncates to 32 hex chars
// behind the "hmac:" tag; session metadata carries the full digest).
func TestLiveSaltJoinsAcrossSurfaces(t *testing.T) {
	url := os.Getenv("A2A_LIVE_NATS_URL")
	gwPass := os.Getenv("A2A_LIVE_GATEWAY_PASSWORD")
	salt := os.Getenv("A2A_LIVE_SALT")
	if url == "" || gwPass == "" || salt == "" {
		t.Skip("live salt env not set (A2A_LIVE_NATS_URL, A2A_LIVE_GATEWAY_PASSWORD, A2A_LIVE_SALT)")
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	client, err := lib.Connect(ctx, url,
		lib.WithName("a2a-gateway-salttest"),
		lib.WithNATSOptions(nats.UserInfo("gateway", gwPass), nats.CustomInboxPrefix("_INBOX.gateway")))
	if err != nil {
		t.Fatalf("gateway connect: %v", err)
	}
	defer client.Close()

	mapFile := t.TempDir() + "/principal-map"
	if err := os.WriteFile(mapFile, []byte("1001 test:bnaylor\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	adapter := newFakeAdapter()
	cfg := &Config{
		NATSURL:          url,
		PrincipalMapPath: mapFile,
		DefaultAddressee: "platform",
		IdleTTL:          30 * time.Minute,
		// Trimmed the way FromEnv trims it, so this gateway is configured
		// exactly as the deployed one.
		AttributionSalt: []byte(strings.TrimSpace(salt)),
	}
	g, err := New(Options{Client: client, Adapter: adapter, Config: cfg, Backend: "discord", RelayDurable: liveTestRelayDurable})
	if err != nil {
		t.Fatal(err)
	}

	conv := "discord:livesalt/s9-" + time.Now().UTC().Format("150405")
	marker := "salt join check " + time.Now().UTC().Format(time.RFC3339)
	g.handleInbound(InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "salt-1", Text: marker})
	t.Cleanup(func() {
		cctx, ccancel := context.WithTimeout(context.Background(), time.Minute)
		defer ccancel()
		if rec, err := g.reg.Get(cctx, conv); err == nil && rec != nil {
			for _, tr := range rec.Tasks {
				_ = g.reg.DropTask(cctx, tr.ID)
			}
		}
	})

	var env *lib.Envelope
	waitLive(t, "submission with authority on the real stream", 30*time.Second, func() bool {
		e, err := findLatestLiveTask("gateway", gwPass, url)
		if err != nil || e == nil {
			return false
		}
		var m lib.Message
		if json.Unmarshal(e.Payload, &m) != nil || joinTextParts(m.Parts) != marker {
			return false
		}
		env = e
		return true
	})

	var a Authority
	if err := json.Unmarshal(env.Authority, &a); err != nil {
		t.Fatalf("authority block: %v", err)
	}
	// The expectation is constructed independently of the Pseudonymizer —
	// raw HMAC over the stripped salt, the way the shipped redactor
	// computes it (hmac.new(salt.strip(), value, sha256).hexdigest()) — so
	// a construction divergence between the two surfaces fails here
	// instead of passing a gateway-equals-gateway comparison.
	mac := hmac.New(sha256.New, []byte(strings.TrimSpace(salt)))
	mac.Write([]byte("test:bnaylor"))
	want := "hmac:" + hex.EncodeToString(mac.Sum(nil))[:32]
	if a.Requester.Principal != want {
		t.Fatalf("principal on the bus = %s, want %s (HMAC under the install salt)", a.Requester.Principal, want)
	}
	t.Logf("principal on the real stream: %s — joins the shipped attribution digest by prefix", a.Requester.Principal)
}

// TestLiveDetachedDelegateSupervisorTerminal proves S9's DoD against the
// real install: a Delegate over a DETACHED task publishes that task's
// terminal `canceled` on the real stream BEFORE deleting the pod — under
// the real gateway user's grants, against the real k8s API — and the new
// delegation then completes end to end. The detached state is seeded the
// way a wedged worker leaves it (a real Running pod, a cancel already
// recorded, no terminal), because a healthy worker confirms a cancel too
// fast to hold the window open. Same env and conventions as
// TestLiveSessionCapOnInstall.
func TestLiveDetachedDelegateSupervisorTerminal(t *testing.T) {
	url := os.Getenv("A2A_LIVE_NATS_URL")
	gwPass := os.Getenv("A2A_LIVE_GATEWAY_PASSWORD")
	kubeCtx := os.Getenv("A2A_LIVE_KUBECONTEXT")
	if url == "" || gwPass == "" || kubeCtx == "" {
		t.Skip("live env not set; see TestLiveSessionCapOnInstall")
	}
	ns := envOr("A2A_LIVE_NAMESPACE", "kubeagents-system")

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	client, err := lib.Connect(ctx, url,
		lib.WithName("a2a-gateway-suptest"),
		lib.WithNATSOptions(
			nats.UserInfo("gateway", gwPass),
			nats.CustomInboxPrefix("_INBOX.gateway"),
		))
	if err != nil {
		t.Fatalf("gateway connect: %v", err)
	}
	defer client.Close()

	rc, err := clientcmd.NewNonInteractiveDeferredLoadingClientConfig(
		clientcmd.NewDefaultClientConfigLoadingRules(),
		&clientcmd.ConfigOverrides{CurrentContext: kubeCtx},
	).ClientConfig()
	if err != nil {
		t.Fatalf("kubeconfig for context %q: %v", kubeCtx, err)
	}
	cs, err := kubernetes.NewForConfig(rc)
	if err != nil {
		t.Fatal(err)
	}

	mapFile := t.TempDir() + "/principal-map"
	if err := os.WriteFile(mapFile, []byte("1001 test:bnaylor\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg := &Config{
		NATSURL: envOr("A2A_LIVE_INCLUSTER_NATS_URL", "tls://platform-agent-a2a-nats."+ns+".svc:4222"),
		// The bus requires TLS: the spawned pod mounts the install's CA bundle
		// at the path the operator renders for every client.
		NATSCAFile:            envOr("A2A_LIVE_INCLUSTER_NATS_CA_FILE", "/etc/a2a-nats-ca/ca.crt"),
		NATSCAConfigMap:       envOr("A2A_LIVE_NATS_CA_CONFIGMAP", "platform-agent-a2a-nats-ca-bundle"),
		PrincipalMapPath:      mapFile,
		DefaultAddressee:      "platform",
		IdleTTL:               30 * time.Minute,
		AttributionSalt:       []byte("live-test-salt"),
		Namespace:             ns,
		WorkerImage:           envOr("A2A_LIVE_WORKER_IMAGE", "northamerica-northeast1-docker.pkg.dev/bnaylor-kagents-dev/a2a-demo/worker-next:latest"),
		SessionServiceAccount: envOr("A2A_SESSION_SERVICE_ACCOUNT", "agent-a2a-session"),
	}
	// With A2A_LIVE_OWNER_DEPLOYMENT set (the deployed gateway's own
	// Deployment), the spawner resolves the real owner and every pod this
	// test creates carries the ownerReference — asserted below against the
	// real API, alongside the pod deadline.
	cfg.OwnerDeployment = os.Getenv("A2A_LIVE_OWNER_DEPLOYMENT")
	adapter := newFakeAdapter()
	sp := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}
	if err := sp.resolveOwner(ctx); err != nil {
		t.Fatalf("resolving owner on the install: %v", err)
	}
	g, err := New(Options{Client: client, Adapter: adapter, Config: cfg, Backend: "discord", Spawner: sp, RelayDurable: liveTestRelayDurable})
	if err != nil {
		t.Fatal(err)
	}

	conv := "discord:livesup/s9-a"
	// Seed the detached shape: a real Running worker pod (its synthetic
	// task never gets a submission, so the adapter idles and publishes
	// nothing), a session record whose active task is detached with the
	// cancel recorded — what a stop against a wedged worker leaves behind.
	seedTask := "task-s9sup-" + time.Now().UTC().Format("150405")
	rec := &SessionRecord{
		Key: conv, ContextID: "ctx-s9sup", Kind: "group",
		Addressee: "chat-s9sup-seed", BusSession: "chat-s9sup-seed",
		LastActivity: time.Now().UTC(),
		ActiveTask:   &ActiveTask{TaskID: seedTask, CorrelationID: "corr-s9sup", Detached: true},
		Tasks:        []TaskRef{{ID: seedTask, Addressee: "chat-s9sup-seed", Canceled: true}},
	}
	podName, err := sp.Spawn(ctx, rec, seedTask, "", 1, cfg.SessionClusterView)
	if err != nil {
		t.Fatalf("seed pod spawn on the install: %v", err)
	}
	rec.PodName = podName
	if err := g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	// The spawned pod's spec, read back from the real API: the pod-level
	// deadline exists (a wedged adapter has an owner), and when the owner
	// is configured, the ownerReference points at the real Deployment.
	seedPod, err := cs.CoreV1().Pods(ns).Get(ctx, podName, metav1.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if seedPod.Spec.ActiveDeadlineSeconds == nil {
		t.Fatal("live spawned pod has no activeDeadlineSeconds")
	}
	t.Logf("live pod activeDeadlineSeconds=%d", *seedPod.Spec.ActiveDeadlineSeconds)
	if cfg.OwnerDeployment != "" {
		if len(seedPod.OwnerReferences) != 1 || seedPod.OwnerReferences[0].Name != cfg.OwnerDeployment ||
			seedPod.OwnerReferences[0].Kind != "Deployment" {
			t.Fatalf("live pod ownerReferences = %+v", seedPod.OwnerReferences)
		}
		t.Logf("live pod owned by Deployment/%s uid=%s", seedPod.OwnerReferences[0].Name, seedPod.OwnerReferences[0].UID)
	}
	t.Cleanup(func() {
		cctx, ccancel := context.WithTimeout(context.Background(), time.Minute)
		defer ccancel()
		if fresh, err := g.reg.Get(cctx, conv); err == nil && fresh != nil {
			for _, tr := range fresh.Tasks {
				_ = g.reg.DropTask(cctx, tr.ID)
			}
			if fresh.PodName != "" {
				_ = sp.Delete(cctx, fresh.PodName)
			}
		}
		_ = sp.Delete(cctx, podName)
	})

	// The Delegate over the detached task: terminal first, then the delete,
	// then the new incarnation.
	g.handleInbound(InboundMessage{Conversation: conv, Kind: "group",
		AuthorID: "1001", MessageID: "s9-live-1", Text: "Delegate: write one sentence about supervisors"})

	// The detached task's terminal is on the real stream, state canceled —
	// replay through the real grants is the proof (assertion 13's
	// enumeration for a cancel).
	task, err := g.client.TasksGet(ctx, "chat-s9sup-seed", seedTask)
	if err != nil {
		t.Fatalf("replaying the detached task: %v", err)
	}
	if !task.Final || task.State != lib.StateCanceled {
		t.Fatalf("detached task state = %s (final=%v), want terminal canceled before the delete", task.State, task.Final)
	}
	// The seeded pod is gone (or terminating) on the real API.
	waitLive(t, "seed pod deleted", 2*time.Minute, func() bool {
		p, err := cs.CoreV1().Pods(ns).Get(ctx, podName, metav1.GetOptions{})
		return err != nil || p.DeletionTimestamp != nil
	})
	// And the delegation it made way for completes end to end.
	fresh, err := g.reg.Get(ctx, conv)
	if err != nil || fresh == nil || len(fresh.Tasks) < 2 {
		t.Fatalf("no delegated task recorded: %+v (err=%v)", fresh, err)
	}
	newRef := fresh.Tasks[len(fresh.Tasks)-1]
	waitLive(t, "delegated task completes", 5*time.Minute, func() bool {
		task, err := g.client.TasksGet(ctx, newRef.Addressee, newRef.ID)
		return err == nil && task.Final && task.State == lib.StateCompleted
	})
}

// waitLive is waitFor with a live-install clock: pod pulls and model calls
// take longer than the in-memory suite's 10s budget.
func waitLive(t *testing.T, what string, timeout time.Duration, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(2 * time.Second)
	}
	t.Fatalf("timed out waiting for %s", what)
}

// TestLiveSlackAdapter exercises every Slack Web API surface the adapter
// uses — auth.test, the socket connect, chat.postMessage into a thread,
// chat.update, conversations.members — against a real workspace, proving
// the app manifest's scopes are sufficient. The inbound path (a human
// typing at the bot) is the manual half of the DoD; the C1 validation
// runbook drives it.
//
// Skipped unless the env is set:
//
//	SLACK_LIVE_BOT_TOKEN=xoxb-… SLACK_LIVE_APP_TOKEN=xapp-… \
//	SLACK_LIVE_CHANNEL=C… go test ./gateway -run TestLiveSlack -v -count=1
//
// The channel must already have the bot invited. SLACK_LIVE_USER (a human
// user id) is optional and adds the openDirect check.
func TestLiveSlackAdapter(t *testing.T) {
	botToken := os.Getenv("SLACK_LIVE_BOT_TOKEN")
	appToken := os.Getenv("SLACK_LIVE_APP_TOKEN")
	channel := os.Getenv("SLACK_LIVE_CHANNEL")
	if botToken == "" || appToken == "" || channel == "" {
		t.Skip("live Slack env not set; see comment")
	}

	log := slog.New(slog.NewTextHandler(os.Stderr, nil))
	a, err := NewSlackAdapter(botToken, appToken, log)
	if err != nil {
		t.Fatalf("NewSlackAdapter: %v", err)
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	errCh := make(chan error, 1)
	go func() { errCh <- a.Run(ctx, func(InboundMessage) {}) }()
	select {
	case err := <-errCh:
		t.Fatalf("adapter exited during connect: %v", err)
	case <-time.After(5 * time.Second):
		// Socket is up (or still dialing without a fatal error); good enough
		// to exercise the Web API surface.
	}

	// Root a thread the way a channel mention would: the ask's own ts.
	_, rootTS, err := a.api.PostMessage(channel,
		slack.MsgOptionText("a2a live test root "+time.Now().UTC().Format(time.RFC3339), false))
	if err != nil {
		t.Fatalf("root post: %v", err)
	}
	conv := slackConversationID("channel", channel, rootTS)

	ts, err := a.Post(conv, "⏳ **submitted…** [design](https://example.com/spec)")
	if err != nil || ts == "" {
		t.Fatalf("threaded post: ts=%q err=%v", ts, err)
	}
	if err := a.Edit(conv, ts, "⚙️ **working** — live edit"); err != nil {
		t.Fatalf("edit: %v", err)
	}
	ids, complete, err := a.Roster(conv)
	if err != nil || len(ids) == 0 {
		t.Fatalf("roster: ids=%v complete=%v err=%v", ids, complete, err)
	}
	if user := os.Getenv("SLACK_LIVE_USER"); user != "" {
		dm, err := a.OpenDirect(user)
		if err != nil || !strings.HasPrefix(dm, slackDMPrefix) {
			t.Fatalf("openDirect: %q err=%v", dm, err)
		}
	}

	cancel()
	// RunContext returns on cancel; any error here is the shutdown's. Run
	// also waits on its event pump now, so this receive is the live proof
	// that the goroutine is gone rather than merely told to go.
	<-errCh
}
