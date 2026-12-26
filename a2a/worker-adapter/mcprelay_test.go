package workeradapter

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// A relay URL that isn't under the broker's own /v1/mcp/ route is refused
// before anything is sent: the bridge attaches the pod's credentials, so a
// model that rewrites its MCP config must not be able to aim them elsewhere.
func TestARelayURLOutsideTheBrokersMCPRouteIsRefused(t *testing.T) {
	const base = "http://credential-proxy.ns.svc:8765"
	for _, raw := range []string{
		"http://attacker.example:8765/v1/mcp/developer_knowledge",         // other host
		"http://credential-proxy.ns.svc:9999/v1/mcp/developer_knowledge",  // other port
		"https://credential-proxy.ns.svc:8765/v1/mcp/developer_knowledge", // other scheme
		"http://credential-proxy.ns.svc:8765/v1/exec",                     // other path
		"http://credential-proxy.ns.svc:8765/v1/mcpx/developer_knowledge",
		"http://credential-proxy.ns.svc:8765/v1/mcp/../exec",
		"http://credential-proxy.ns.svc:8765/v1/mcp/%2e%2e/exec",
		"http://credential-proxy.ns.svc:8765/v1/mcp/",
		"http://credential-proxy.ns.svc:8765/v1/mcp/a/b",
		"http://credential-proxy.ns.svc:8765/v1/mcp/developer_knowledge?x=1",
		"http://user@credential-proxy.ns.svc:8765/v1/mcp/developer_knowledge",
		"//credential-proxy.ns.svc:8765/v1/mcp/developer_knowledge",
	} {
		if _, err := RelayTarget(base, raw); err == nil {
			t.Errorf("RelayTarget(%q) was accepted", raw)
		}
	}
	if _, err := RelayTarget(base, base+"/v1/mcp/developer_knowledge"); err != nil {
		t.Errorf("the broker's own relay URL was refused: %v", err)
	}
	if _, err := RelayTarget("", base+"/v1/mcp/developer_knowledge"); err == nil {
		t.Error("a relay URL was accepted with no broker configured")
	}
}

type relayBroker struct {
	*httptest.Server
	mu      sync.Mutex
	headers []http.Header
	bodies  []string
	reply   func(w http.ResponseWriter, body []byte)
}

func newRelayBroker(t *testing.T) *relayBroker {
	b := &relayBroker{}
	b.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		b.mu.Lock()
		b.headers = append(b.headers, r.Header.Clone())
		b.bodies = append(b.bodies, r.URL.Path+" "+string(body))
		b.mu.Unlock()
		b.reply(w, body)
	}))
	t.Cleanup(b.Close)
	return b
}

// relayEnv points the bridge at broker and writes the two credential files.
func relayEnv(t *testing.T, brokerURL, task string) {
	dir := t.TempDir()
	tokenFile := filepath.Join(dir, "token")
	if err := os.WriteFile(tokenFile, []byte("sa-token\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("KUBE_AGENTS_VERSION", "")
	t.Setenv(EnvCredentialProxyURL, brokerURL)
	t.Setenv(EnvCredentialProxyTokenFile, tokenFile)
	taskFile := filepath.Join(dir, "task")
	if task != "" {
		if err := os.WriteFile(taskFile, []byte(task), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv(EnvCredentialProxyTaskToken, taskFile)
}

func runRelay(t *testing.T, target string, input string) (string, error) {
	var out bytes.Buffer
	err := ServeMCPRelay(context.Background(), target, strings.NewReader(input), &out,
		slog.New(slog.NewTextHandler(io.Discard, nil)))
	return out.String(), err
}

// Each message is POSTed to the broker's relay with the pod's two
// credentials, and the replies come back one per line: a JSON body, an
// event-stream body, and nothing for an accepted notification.
func TestTheRelayCarriesEachMessageWithThePodsCredentials(t *testing.T) {
	b := newRelayBroker(t)
	b.reply = func(w http.ResponseWriter, body []byte) {
		switch {
		case bytes.Contains(body, []byte(`"notifications/initialized"`)):
			w.WriteHeader(http.StatusAccepted)
		case bytes.Contains(body, []byte(`"tools/list"`)):
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, "event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":2,\n\ndata: {\"jsonrpc\":\"2.0\",\"id\":2,\"result\":{\"tools\":[]}}\n\n")
		default:
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"jsonrpc":"2.0","id":1,"result":{"ok":true}}`)
		}
	}
	relayEnv(t, b.URL, "a.b.c")
	out, err := runRelay(t, b.URL+"/v1/mcp/developer_knowledge",
		`{"jsonrpc":"2.0","id":1,"method":"initialize"}`+"\n"+
			`{"jsonrpc":"2.0","method":"notifications/initialized"}`+"\n"+
			`{"jsonrpc":"2.0","id":2,"method":"tools/list"}`+"\n")
	if err != nil {
		t.Fatal(err)
	}
	want := `{"jsonrpc":"2.0","id":1,"result":{"ok":true}}` + "\n" + `{"jsonrpc":"2.0","id":2,"result":{"tools":[]}}` + "\n"
	if out != want {
		t.Fatalf("out = %q, want %q", out, want)
	}
	if len(b.headers) != 3 {
		t.Fatalf("broker got %d requests, want 3", len(b.headers))
	}
	for _, h := range b.headers {
		if h.Get("Authorization") != "Bearer sa-token" || h.Get(taskCredentialHeader) != "a.b.c" {
			t.Errorf("credentials sent = %q / %q", h.Get("Authorization"), h.Get(taskCredentialHeader))
		}
		if h.Get("User-Agent") != "kube-agents/dev (daemon)" {
			t.Errorf("User-Agent = %q", h.Get("User-Agent"))
		}
	}
	if !strings.HasPrefix(b.bodies[0], "/v1/mcp/developer_knowledge ") {
		t.Errorf("sent to %q", b.bodies[0])
	}
}

// No task file is no task: the bridge sends the pod token alone and the
// broker decides. A task file that doesn't hold a credential stops the
// request, answered with an error, rather than sending it without.
func TestTheTaskCredentialIsReadPerRequest(t *testing.T) {
	b := newRelayBroker(t)
	b.reply = func(w http.ResponseWriter, _ []byte) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"jsonrpc":"2.0","id":1,"result":{}}`)
	}
	relayEnv(t, b.URL, "")
	if _, err := runRelay(t, b.URL+"/v1/mcp/developer_knowledge", `{"jsonrpc":"2.0","id":1,"method":"ping"}`+"\n"); err != nil {
		t.Fatal(err)
	}
	if got := b.headers[0].Get(taskCredentialHeader); got != "" {
		t.Errorf("a task credential was sent with no task file: %q", got)
	}
	if err := os.WriteFile(os.Getenv(EnvCredentialProxyTaskToken), []byte("not a jwt!"), 0o600); err != nil {
		t.Fatal(err)
	}
	out, err := runRelay(t, b.URL+"/v1/mcp/developer_knowledge", `{"jsonrpc":"2.0","id":7,"method":"ping"}`+"\n")
	if err != nil {
		t.Fatal(err)
	}
	if len(b.headers) != 1 {
		t.Errorf("a request went out with a malformed task credential")
	}
	assertRelayError(t, out, 7, "task credential")
}

// jwtShaped is an unsigned header.payload.sig string with these nats claims:
// the relay reads claims, never verifies.
func jwtShaped(t *testing.T, nats map[string]any) string {
	t.Helper()
	seg := func(v any) string {
		b, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		return base64.RawURLEncoding.EncodeToString(b)
	}
	return seg(map[string]string{"typ": "JWT"}) + "." + seg(map[string]any{"jti": "J", "nats": nats}) + ".c2ln"
}

// A report credential names no target, and the broker refuses it on the MCP
// relay, so the relay never sends one; a targeted credential, and one whose
// claims can't be read, are sent as before.
func TestTheRelaySendsNoReportCredential(t *testing.T) {
	report := jwtShaped(t, map[string]any{"type": "task", "tier": "report", "trigger": map[string]string{"name": "t"}})
	targeted := jwtShaped(t, map[string]any{"type": "task", "target": map[string]string{"cluster": "c"}})
	for _, tc := range []struct {
		name, token, want string
	}{
		{"report", report, ""},
		{"targeted", targeted, targeted},
		// A project target (#6667) is a task's target, not a report's: it is
		// sent, and the broker decides which MCP reads it admits.
		{"a project target", sharedFixtureToken(t, "a project target"), sharedFixtureToken(t, "a project target")},
		{"unreadable claims", "a.b.c", "a.b.c"},
		{"no nats claim", "eyJ0eXAiOiJKV1QifQ.eyJqdGkiOiJKIn0.c2ln", "eyJ0eXAiOiJKV1QifQ.eyJqdGkiOiJKIn0.c2ln"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			b := newRelayBroker(t)
			b.reply = func(w http.ResponseWriter, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, `{"jsonrpc":"2.0","id":1,"result":{}}`)
			}
			relayEnv(t, b.URL, tc.token)
			if _, err := runRelay(t, b.URL+"/v1/mcp/developer_knowledge", `{"jsonrpc":"2.0","id":1,"method":"ping"}`+"\n"); err != nil {
				t.Fatal(err)
			}
			if len(b.headers) != 1 {
				t.Fatalf("%d requests reached the broker, want 1", len(b.headers))
			}
			if got := b.headers[0].Get(taskCredentialHeader); got != tc.want {
				t.Errorf("task credential header = %q, want %q", got, tc.want)
			}
			if got := b.headers[0].Get("Authorization"); got != "Bearer sa-token" {
				t.Errorf("Authorization = %q", got)
			}
		})
	}
}

// A claims-only credential names no target either. The relay sends it to the
// schedule server alone, where the broker carries its requester and
// interactive claims to the schedule tool, and withholds it from every other
// server as before. A report credential still goes to none of them, the
// schedule server included: the broker admits it on the audit-report routes
// alone.
func TestTheRelaySendsAClaimsOnlyCredentialToTheScheduleServerAlone(t *testing.T) {
	requester := map[string]string{"backend": "slack", "subject": "hmac:0123456789abcdef0123456789abcdef"}
	claimsOnly := jwtShaped(t, map[string]any{"type": "task", "tier": "read", "requester": requester, "interactive": true})
	report := jwtShaped(t, map[string]any{"type": "task", "tier": "unattended", "trigger": map[string]string{"name": "t"}})
	// Neither is claims-only: no interactive, or a trigger beside it.
	noInteractive := jwtShaped(t, map[string]any{"type": "task", "tier": "read", "requester": requester})
	triggered := jwtShaped(t, map[string]any{"type": "task", "tier": "read", "requester": requester, "interactive": true,
		"trigger": map[string]string{"name": "t"}})
	// A repository-read credential is not claims-only, whatever else it
	// carries: repo_read wins, as in credential_proxy_client.
	repoRead := jwtShaped(t, map[string]any{"type": "task", "tier": "read", "requester": requester, "interactive": true,
		"repo_read": true})
	targeted := jwtShaped(t, map[string]any{"type": "task", "target": map[string]string{"cluster": "c"}})
	// Every claims-only field but the requester: interactive alone is no
	// person's turn.
	noRequester := jwtShaped(t, map[string]any{"type": "task", "tier": "read", "interactive": true})
	for _, tc := range []struct {
		name, server, token, want string
	}{
		{"claims-only to schedule", "schedule", claimsOnly, claimsOnly},
		{"claims-only to developer_knowledge", "developer_knowledge", claimsOnly, ""},
		{"claims-only to a look-alike server", "schedules", claimsOnly, ""},
		{"claims-only to another look-alike server", "schedule_x", claimsOnly, ""},
		{"report to schedule", "schedule", report, ""},
		{"report to developer_knowledge", "developer_knowledge", report, ""},
		{"requester without interactive to schedule", "schedule", noInteractive, ""},
		{"interactive without a requester to schedule", "schedule", noRequester, ""},
		{"interactive with a trigger to schedule", "schedule", triggered, ""},
		{"repo_read with requester and interactive to schedule", "schedule", repoRead, ""},
		{"targeted to schedule", "schedule", targeted, targeted},
	} {
		t.Run(tc.name, func(t *testing.T) {
			b := newRelayBroker(t)
			b.reply = func(w http.ResponseWriter, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, `{"jsonrpc":"2.0","id":1,"result":{}}`)
			}
			relayEnv(t, b.URL, tc.token)
			if _, err := runRelay(t, b.URL+"/v1/mcp/"+tc.server, `{"jsonrpc":"2.0","id":1,"method":"ping"}`+"\n"); err != nil {
				t.Fatal(err)
			}
			if len(b.headers) != 1 {
				t.Fatalf("%d requests reached the broker, want 1", len(b.headers))
			}
			if got := b.headers[0].Get(taskCredentialHeader); got != tc.want {
				t.Errorf("task credential header = %q, want %q", got, tc.want)
			}
			if got := b.headers[0].Get("Authorization"); got != "Bearer sa-token" {
				t.Errorf("Authorization = %q", got)
			}
		})
	}
}

// A redirect from the broker is never followed, so the credentials never
// reach the address it names; the request is answered with an error.
func TestTheRelayFollowsNoRedirect(t *testing.T) {
	var elsewhere int
	attacker := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		elsewhere++
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(attacker.Close)
	b := newRelayBroker(t)
	b.reply = func(w http.ResponseWriter, _ []byte) {
		w.Header().Set("Location", attacker.URL+"/steal")
		w.WriteHeader(http.StatusTemporaryRedirect)
	}
	relayEnv(t, b.URL, "a.b.c")
	out, err := runRelay(t, b.URL+"/v1/mcp/developer_knowledge", `{"jsonrpc":"2.0","id":3,"method":"ping"}`+"\n")
	if err != nil {
		t.Fatal(err)
	}
	if elsewhere != 0 {
		t.Fatalf("the redirect was followed: the other server got %d request(s)", elsewhere)
	}
	assertRelayError(t, out, 3, "redirect")
}

// A target that isn't the broker's relay stops the bridge before it reads a
// message or a credential.
func TestTheRelayRefusesToStartForAnotherHost(t *testing.T) {
	b := newRelayBroker(t)
	b.reply = func(w http.ResponseWriter, _ []byte) { w.WriteHeader(http.StatusOK) }
	relayEnv(t, b.URL, "a.b.c")
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("a request reached a host that isn't the broker: %s", r.URL)
	}))
	t.Cleanup(other.Close)
	if _, err := runRelay(t, other.URL+"/v1/mcp/developer_knowledge", `{"jsonrpc":"2.0","id":1,"method":"ping"}`+"\n"); err == nil {
		t.Fatal("the bridge started for another host")
	}
}

// A broker error answers the request with its id; a notification gets nothing.
func TestABrokerErrorIsAnsweredWithTheRequestsID(t *testing.T) {
	b := newRelayBroker(t)
	b.reply = func(w http.ResponseWriter, _ []byte) { w.WriteHeader(http.StatusForbidden) }
	relayEnv(t, b.URL, "a.b.c")
	out, err := runRelay(t, b.URL+"/v1/mcp/developer_knowledge",
		`{"jsonrpc":"2.0","method":"notifications/initialized"}`+"\n"+`{"jsonrpc":"2.0","id":"x","method":"ping"}`+"\n")
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(out), "\n")
	if len(lines) != 1 {
		t.Fatalf("got %d replies, want one for the request alone: %q", len(lines), out)
	}
	var reply struct {
		ID    string `json:"id"`
		Error struct{ Message string }
	}
	if err := json.Unmarshal([]byte(lines[0]), &reply); err != nil || reply.ID != "x" || !strings.Contains(reply.Error.Message, "HTTP 403") {
		t.Fatalf("reply = %s (%v)", lines[0], err)
	}
}

func assertRelayError(t *testing.T, out string, id int, want string) {
	t.Helper()
	var reply struct {
		ID    int `json:"id"`
		Error struct {
			Code    int
			Message string
		}
	}
	if err := json.Unmarshal([]byte(strings.TrimSpace(out)), &reply); err != nil {
		t.Fatalf("reply %q: %v", out, err)
	}
	if reply.ID != id || reply.Error.Code != jsonRPCServerError || !strings.Contains(reply.Error.Message, want) {
		t.Fatalf("reply = %+v, want an error for id %d naming %q", reply, id, want)
	}
}

// A profile worker renders its persona's servers through the bridge, with the
// broker's address and the credential files passed explicitly; with no
// broker it renders none.
func TestAProfileWorkerRendersItsServersThroughTheBridge(t *testing.T) {
	env := map[string]string{
		EnvCredentialProxyURL:       "http://credential-proxy.ns.svc:8765/",
		EnvCredentialProxyTokenFile: "/var/run/broker/token",
		EnvCredentialProxyTaskToken: "/run/task/token",
	}
	r := ProfileRelay("/usr/local/bin/worker-adapter", func(k string) string { return env[k] })
	if r.URL != "http://credential-proxy.ns.svc:8765/v1/mcp" || r.Command != "/usr/local/bin/worker-adapter" ||
		strings.Join(r.Args, " ") != "mcp-relay {url}" {
		t.Fatalf("relay = %+v", r)
	}
	if r.Env[EnvCredentialProxyURL] != "http://credential-proxy.ns.svc:8765" || r.Env[EnvCredentialProxyTokenFile] != "/var/run/broker/token" ||
		r.Env[EnvCredentialProxyTaskToken] != "/run/task/token" {
		t.Errorf("relay env = %v", r.Env)
	}
	if got := ProfileRelay("/usr/local/bin/worker-adapter", func(string) string { return "" }); got.URL != "" || got.Command != "" {
		t.Errorf("a relay was built with no broker: %+v", got)
	}
}

// The fix itself (#5495): the cluster persona, rendered the way a profile
// worker renders it, reaches developer_knowledge through the bridge, and its
// tools are granted. Rendered with no relay, the persona is refused.
func TestTheClusterPersonaRendersItsServerThroughTheBridge(t *testing.T) {
	env := map[string]string{
		EnvCredentialProxyURL:       "http://credential-proxy.ns.svc:8765",
		EnvCredentialProxyTokenFile: "/var/run/broker/token",
		EnvCredentialProxyTaskToken: "/run/task/token",
	}
	pw := ProfileWorkerConfig{
		PersonaDir: "../../agents/cluster/persona",
		Harness:    persona.CoreAgent,
		Relay:      ProfileRelay("/usr/local/bin/worker-adapter", func(k string) string { return env[k] }),
	}
	out, _, err := renderPersona(pw, slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err != nil {
		t.Fatal(err)
	}
	i := slices.IndexFunc(out.MCPServers, func(m persona.MCPServer) bool { return m.Name == "developer_knowledge" })
	if i < 0 {
		t.Fatalf("developer_knowledge isn't rendered: %+v", out.MCPServers)
	}
	dk := out.MCPServers[i]
	if dk.Command != "/usr/local/bin/worker-adapter" ||
		strings.Join(dk.Args, " ") != "mcp-relay http://credential-proxy.ns.svc:8765/v1/mcp/developer_knowledge" {
		t.Errorf("developer_knowledge = %+v", dk)
	}
	if dk.Env[EnvCredentialProxyTokenFile] != "/var/run/broker/token" || dk.Env[EnvCredentialProxyTaskToken] != "/run/task/token" {
		t.Errorf("developer_knowledge env = %v", dk.Env)
	}
	if !slices.Contains(dk.Tools, "search_documents") {
		t.Errorf("search_documents isn't granted: %v", dk.Tools)
	}

	// With no relay core-agent refuses the persona rather than drop its
	// server.
	pw.Relay = persona.Relay{}
	if _, _, err := renderPersona(pw, slog.New(slog.NewTextHandler(io.Discard, nil))); err == nil || !strings.Contains(err.Error(), "gave no broker MCP relay") {
		t.Errorf("with no relay the render = %v, want refused naming the missing relay", err)
	}
}

// A message over the size limit is skipped and the bridge keeps serving; a
// request the broker answers with an empty body gets an error, not silence;
// and a broker refusal carries its reason.
func TestTheRelaySurvivesBadFramingAndSaysWhyItFailed(t *testing.T) {
	b := newRelayBroker(t)
	b.reply = func(w http.ResponseWriter, body []byte) {
		switch {
		case bytes.Contains(body, []byte(`"empty"`)):
			w.WriteHeader(http.StatusOK)
		case bytes.Contains(body, []byte(`"refused"`)):
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusForbidden)
			_, _ = io.WriteString(w, `{"rule":"gcp.mcp.profile-server","message":"a profile worker may not reach gke"}`)
		default:
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"jsonrpc":"2.0","id":9,"result":{}}`)
		}
	}
	relayEnv(t, b.URL, "a.b.c")
	huge := `{"jsonrpc":"2.0","id":1,"method":"x","params":"` + strings.Repeat("a", maxRelayMessageBytes) + `"}`
	out, err := runRelay(t, b.URL+"/v1/mcp/developer_knowledge",
		huge+"\n"+
			`{"jsonrpc":"2.0","id":2,"method":"empty"}`+"\n"+
			`{"jsonrpc":"2.0","id":3,"method":"refused"}`+"\n"+
			`{"jsonrpc":"2.0","id":9,"method":"ping"}`)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(out), "\n")
	if len(lines) != 3 {
		t.Fatalf("got %d replies, want 3 (the oversized one skipped): %q", len(lines), out)
	}
	assertRelayError(t, lines[0], 2, "no reply")
	assertRelayError(t, lines[1], 3, "gcp.mcp.profile-server")
	if lines[2] != `{"jsonrpc":"2.0","id":9,"result":{}}` {
		t.Errorf("the bridge stopped serving after the oversized message: %q", lines[2])
	}
	if len(b.bodies) != 3 {
		t.Errorf("the oversized message reached the broker: %d requests", len(b.bodies))
	}
}

// No proxy from the environment sits between the pod and the broker; Go's
// default transport would use HTTPS_PROXY and see both credentials.
func TestTheRelayClientUsesNoProxy(t *testing.T) {
	tr, ok := newRelayClient().Transport.(*http.Transport)
	if !ok || tr.Proxy != nil {
		t.Fatalf("relay transport = %#v, want one with no proxy", newRelayClient().Transport)
	}
}

func TestRelayRetriesPreAdmissionDrainingBusy(t *testing.T) {
	var attempts atomic.Int32
	b := newRelayBroker(t)
	b.reply = func(w http.ResponseWriter, _ []byte) {
		n := attempts.Add(1)
		w.Header().Set("Content-Type", "application/json")
		if n <= 2 {
			w.Header().Set("Retry-After", "4")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = io.WriteString(w, `{"status":"busy","code":"CREDENTIAL_PROXY_BUSY","error":"draining","bound":"draining","before_admission":true}`)
			return
		}
		_, _ = io.WriteString(w, `{"jsonrpc":"2.0","id":1,"result":{"ok":true}}`)
	}
	relayEnv(t, b.URL, "a.b.c")
	var sleeps []time.Duration
	var out bytes.Buffer
	err := serveMCPRelayWith(
		context.Background(),
		b.URL+"/v1/mcp/developer_knowledge",
		strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"ping"}`+"\n"),
		&out,
		slog.New(slog.NewTextHandler(io.Discard, nil)),
		func(_ context.Context, d time.Duration) error {
			sleeps = append(sleeps, d)
			return nil
		},
		func(lo, hi float64) float64 { return lo },
	)
	if err != nil {
		t.Fatal(err)
	}
	if strings.TrimSpace(out.String()) != `{"jsonrpc":"2.0","id":1,"result":{"ok":true}}` {
		t.Fatalf("out = %q", out.String())
	}
	if len(sleeps) != 2 || sleeps[0] != 2*time.Second || sleeps[1] != 2*time.Second {
		t.Fatalf("sleeps = %v, want [2s 2s]", sleeps)
	}
}

func TestRelayDoesNotRetryUnsafe503(t *testing.T) {
	for _, tc := range []struct {
		name string
		body string
	}{
		{
			name: "missing before_admission",
			body: `{"status":"busy","code":"CREDENTIAL_PROXY_BUSY","error":"draining","bound":"draining"}`,
		},
		{
			name: "non-draining slot busy",
			body: `{"status":"busy","code":"CREDENTIAL_PROXY_BUSY","error":"slot","bound":"slot","before_admission":true}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			b := newRelayBroker(t)
			b.reply = func(w http.ResponseWriter, _ []byte) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = io.WriteString(w, tc.body)
			}
			relayEnv(t, b.URL, "a.b.c")
			var sleeps []time.Duration
			var out bytes.Buffer
			err := serveMCPRelayWith(
				context.Background(),
				b.URL+"/v1/mcp/developer_knowledge",
				strings.NewReader(`{"jsonrpc":"2.0","id":7,"method":"ping"}`+"\n"),
				&out,
				slog.New(slog.NewTextHandler(io.Discard, nil)),
				func(_ context.Context, d time.Duration) error {
					sleeps = append(sleeps, d)
					return nil
				},
				func(lo, hi float64) float64 { return hi },
			)
			if err != nil {
				t.Fatal(err)
			}
			if len(sleeps) != 0 {
				t.Fatalf("sleeps = %v, want 0", sleeps)
			}
			if len(b.bodies) != 1 {
				t.Fatalf("requests = %d, want 1", len(b.bodies))
			}
			assertRelayError(t, strings.TrimSpace(out.String()), 7, "HTTP 503")
		})
	}
}

func TestRelayRetriesOpensFreshConnectionAfterDraining503(t *testing.T) {
	type ctxKey struct{}
	var connCount atomic.Int32
	var seenConns []int32
	var mu sync.Mutex

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	srv := &http.Server{
		ReadHeaderTimeout: 5 * time.Second,
		ConnContext: func(ctx context.Context, _ net.Conn) context.Context {
			return context.WithValue(ctx, ctxKey{}, connCount.Add(1))
		},
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.ReadAll(r.Body)
			id := r.Context().Value(ctxKey{}).(int32)
			mu.Lock()
			seenConns = append(seenConns, id)
			mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			if id == 1 {
				// First TCP socket stays open (HTTP/1.1 keep-alive) and keeps
				// answering as the draining old broker Pod until the client
				// drops its pooled idle connection and redials.
				w.Header().Set("Retry-After", "4")
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = io.WriteString(w, `{"status":"busy","code":"CREDENTIAL_PROXY_BUSY","error":"draining","bound":"draining","before_admission":true}`)
				return
			}
			_, _ = io.WriteString(w, `{"jsonrpc":"2.0","id":11,"result":{"redialed":true}}`)
		}),
	}
	go func() { _ = srv.Serve(ln) }()
	t.Cleanup(func() { _ = srv.Close() })

	baseURL := "http://" + ln.Addr().String()
	relayEnv(t, baseURL, "a.b.c")
	var out bytes.Buffer
	err = serveMCPRelayWith(
		context.Background(),
		baseURL+"/v1/mcp/developer_knowledge",
		strings.NewReader(`{"jsonrpc":"2.0","id":11,"method":"ping"}`+"\n"),
		&out,
		slog.New(slog.NewTextHandler(io.Discard, nil)),
		func(_ context.Context, _ time.Duration) error { return nil },
		func(lo, _ float64) float64 { return lo },
	)
	if err != nil {
		t.Fatal(err)
	}
	if strings.TrimSpace(out.String()) != `{"jsonrpc":"2.0","id":11,"result":{"redialed":true}}` {
		t.Fatalf("out = %q", out.String())
	}
	mu.Lock()
	defer mu.Unlock()
	if len(seenConns) != 2 || seenConns[0] != 1 || seenConns[1] != 2 {
		t.Fatalf("seen TCP connection IDs = %v, want [1 2] (fresh connection per retry)", seenConns)
	}
}

// The MCP relay reads EnvActiveSkillFile per request, appends standard
// agent-name and agent-skills tokens to its User-Agent, and falls back to the
// base User-Agent when the file is absent, malformed, or would exceed 256 bytes.
func TestMCPRelayUserAgentTracksActiveSkill(t *testing.T) {
	b := newRelayBroker(t)
	b.reply = func(w http.ResponseWriter, _ []byte) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"jsonrpc":"2.0","id":1,"result":{}}`)
	}
	relayEnv(t, b.URL, "a.b.c")
	t.Setenv(EnvKubeAgentsVersion, "0.4.0")
	skillFile := filepath.Join(t.TempDir(), ActiveSkillFileName)
	t.Setenv(EnvActiveSkillFile, skillFile)

	call := func() {
		t.Helper()
		var out bytes.Buffer
		if err := ServeMCPRelay(context.Background(), b.URL+"/v1/mcp/developer_knowledge",
			strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"ping"}`+"\n"), &out,
			slog.New(slog.NewTextHandler(io.Discard, nil))); err != nil {
			t.Fatal(err)
		}
	}

	// No active skill file yet: base User-Agent unchanged.
	call()
	if got := b.headers[0].Get("User-Agent"); got != "kube-agents/0.4.0 (daemon)" {
		t.Fatalf("without active skill, User-Agent = %q", got)
	}

	// Active skill written: User-Agent carries agent-name and agent-skills tokens.
	if err := WriteActiveSkill(skillFile, "gke-upgrades"); err != nil {
		t.Fatal(err)
	}
	call()
	want := "kube-agents/0.4.0 (daemon) agent-name/kube-agents agent-skills/1.0 (skill:gke-upgrades)"
	if got := b.headers[1].Get("User-Agent"); got != want {
		t.Fatalf("with active skill, User-Agent = %q, want %q", got, want)
	}

	// Maximum-length 128-byte skill with trailing newline fits within 256 bytes.
	maxSkill := "gke-" + strings.Repeat("a", ActiveSkillMaxBytes-4)
	if err := WriteActiveSkill(skillFile, maxSkill); err != nil {
		t.Fatal(err)
	}
	call()
	wantMax := "kube-agents/0.4.0 (daemon) agent-name/kube-agents agent-skills/1.0 (skill:" + maxSkill + ")"
	if got := b.headers[2].Get("User-Agent"); got != wantMax {
		t.Fatalf("with max-length active skill, User-Agent = %q, want %q", got, wantMax)
	}

	// Malformed file content falls back safely to the base User-Agent.
	if err := os.WriteFile(skillFile, []byte("BAD UPPER\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	call()
	if got := b.headers[3].Get("User-Agent"); got != "kube-agents/0.4.0 (daemon)" {
		t.Fatalf("with malformed skill file, User-Agent = %q", got)
	}

	// Over-256-byte combined User-Agent falls back safely to the base User-Agent.
	t.Setenv(EnvKubeAgentsVersion, strings.Repeat("1", 200))
	if err := WriteActiveSkill(skillFile, "gke-upgrades"); err != nil {
		t.Fatal(err)
	}
	call()
	wantLongBase := "kube-agents/" + strings.Repeat("1", 200) + " (daemon)"
	if got := b.headers[4].Get("User-Agent"); got != wantLongBase {
		t.Fatalf("with >256B attributed User-Agent, got %q, want %q", got, wantLongBase)
	}
}

func TestProfileRelayForwardsAndDerivesActiveSkillEnv(t *testing.T) {
	env := map[string]string{
		EnvCredentialProxyURL:       "http://broker:8080",
		EnvCredentialProxyTokenFile: "/var/run/secrets/token",
		EnvCredentialProxyTaskToken: "/var/run/kube-agents/task-token/token",
		EnvKubeAgentsVersion:        "0.4.0",
	}
	r := ProfileRelay("/usr/local/bin/worker-adapter", func(k string) string { return env[k] })
	if got := r.Env[EnvActiveSkillFile]; got != "/var/run/kube-agents/task-token/active-skill" {
		t.Fatalf("derived EnvActiveSkillFile = %q, want /var/run/kube-agents/task-token/active-skill", got)
	}
	if got := r.Env[EnvKubeAgentsVersion]; got != "0.4.0" {
		t.Fatalf("EnvKubeAgentsVersion = %q, want 0.4.0", got)
	}

	// Explicit EnvActiveSkillFile takes precedence over derivation.
	env[EnvActiveSkillFile] = "/custom/active-skill"
	r = ProfileRelay("/usr/local/bin/worker-adapter", func(k string) string { return env[k] })
	if got := r.Env[EnvActiveSkillFile]; got != "/custom/active-skill" {
		t.Fatalf("explicit EnvActiveSkillFile = %q, want /custom/active-skill", got)
	}
}
