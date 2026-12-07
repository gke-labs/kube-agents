package memory

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
)

// projectBusConf is the shape the operator renders, cut down to the users
// this path involves: the gateway in TRUSTED, which imports the project query
// as a service; the curator in APP, which exports it, subscribes to it and to
// the shared query, and publishes only its reply namespace; and an APP agent
// that may ask the shared query (and, here only, the project subject too).
const projectBusConf = `
listen: "127.0.0.1:-1"
accounts {
  TRUSTED {
    users [ { user: gateway, password: g, permissions: { publish: ["a2a.memory.project"], subscribe: ["_INBOX.gateway.>"] } } ]
    imports [ { service: { account: APP, subject: "a2a.memory.project" } } ]
  }
  APP {
    users [
      { user: curator, password: c, permissions: {
          publish: ["a2a.memory.reply.>"], subscribe: ["a2a.memory.project", "a2a.memory.query"]%s } }
      { user: agent, password: a, permissions: { publish: ["a2a.memory.query", "a2a.memory.project"], subscribe: [">"] } }
    ]
    exports [ { service: "a2a.memory.project", accounts: [ TRUSTED ] } ]
  }
}
`

func startProjectBus(t *testing.T, allowResponses bool) string {
	t.Helper()
	resp := ""
	if allowResponses {
		resp = `, allow_responses: { max: 1, expires: "30s" }`
	}
	path := filepath.Join(t.TempDir(), "nats.conf")
	if err := os.WriteFile(path, []byte(strings.Replace(projectBusConf, "%s", resp, 1)), 0o600); err != nil {
		t.Fatal(err)
	}
	opts, err := server.ProcessConfigFile(path)
	if err != nil {
		t.Fatalf("config: %v", err)
	}
	opts.NoLog, opts.NoSigs = true, true
	ns, err := server.NewServer(opts)
	if err != nil {
		t.Fatalf("new nats server: %v", err)
	}
	go ns.Start()
	if !ns.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats server not ready")
	}
	t.Cleanup(func() {
		ns.Shutdown()
		ns.WaitForShutdown()
	})
	return ns.ClientURL()
}

func connectAs(t *testing.T, url, user, password string) *nats.Conn {
	t.Helper()
	nc, err := nats.Connect(url, nats.UserInfo(user, password), nats.CustomInboxPrefix("_INBOX."+user))
	if err != nil {
		t.Fatalf("connect %s: %v", user, err)
	}
	t.Cleanup(nc.Close)
	return nc
}

// serveCurator subscribes the curator's two responders on its own connection.
func serveCurator(t *testing.T, url string) {
	t.Helper()
	cur, err := NewCurator(CuratorConfig{RepoDir: t.TempDir(), RepoID: "acme/gitops"})
	if err != nil {
		t.Fatal(err)
	}
	nc := connectAs(t, url, "curator", "c")
	if _, err := nc.Subscribe(SubjectProjectQuery, func(m *nats.Msg) { cur.handleProjectQueryMsg(context.Background(), m) }); err != nil {
		t.Fatal(err)
	}
	if _, err := nc.Subscribe(SubjectMemoryQuery, func(m *nats.Msg) { cur.handleQueryMsg(context.Background(), m, SubjectMemoryQuery) }); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
}

// The gateway's request crosses from TRUSTED to the curator in APP, and the
// answer comes back only because the curator holds a response permission:
// without it, the reply subject the server minted is one the curator may not
// publish to, and the gateway hears nothing.
func TestTheProjectQueryCrossesAccountsOnlyWithAResponsePermission(t *testing.T) {
	req := projectQuery(t, nil)
	for _, allow := range []bool{true, false} {
		t.Run(map[bool]string{true: "with", false: "without"}[allow], func(t *testing.T) {
			url := startProjectBus(t, allow)
			serveCurator(t, url)
			gw := connectAs(t, url, "gateway", "g")
			msg, err := gw.Request(SubjectProjectQuery, req, 2*time.Second)
			if !allow {
				if !errors.Is(err, nats.ErrTimeout) {
					t.Fatalf("err = %v, want no answer without a response permission", err)
				}
				return
			}
			if err != nil {
				t.Fatalf("request: %v", err)
			}
			var resp MemoryQueryResponse
			if err := json.Unmarshal(msg.Data, &resp); err != nil {
				t.Fatal(err)
			}
			if resp.Schema != ProjectReplySchema || resp.Backend != "off" {
				t.Fatalf("%+v, want the project reply (off: no Hindsight here)", resp)
			}
		})
	}
}

// With a response permission the server lets the curator answer any request
// it receives once, wherever its reply subject points. The curator itself
// refuses to: a shared query is answered only in the memory reply namespace,
// and the project query only on a server-minted import reply.
func TestTheCuratorAimsNoReplyOutsideItsNamespaces(t *testing.T) {
	url := startProjectBus(t, true)
	serveCurator(t, url)
	agent := connectAs(t, url, "agent", "a")
	shared, _ := json.Marshal(MemoryQueryRequest{Action: "recall", Query: "checkout"})
	// One target per request: the server's response permission is tracked
	// per reply subject, so two requests aimed at one subject would muddle
	// what this measures.
	for _, m := range []*nats.Msg{
		{Subject: SubjectMemoryQuery, Reply: "chat.notify.slack", Data: shared},
		{Subject: SubjectProjectQuery, Reply: "chat.notify.teams", Data: projectQuery(t, nil)},
	} {
		got, err := agent.SubscribeSync(m.Reply)
		if err != nil {
			t.Fatal(err)
		}
		if err := agent.Flush(); err != nil {
			t.Fatal(err)
		}
		if err := agent.PublishMsg(m); err != nil {
			t.Fatal(err)
		}
		if msg, err := got.NextMsg(time.Second); err == nil {
			t.Fatalf("the curator answered %s onto %s: %s", m.Subject, m.Reply, msg.Data)
		}
	}
	inNS, err := agent.SubscribeSync(SubjectMemoryReplyPrefix + "agent.x")
	if err != nil {
		t.Fatal(err)
	}
	if err := agent.Flush(); err != nil {
		t.Fatal(err)
	}
	// Control: a shared query in the namespace is answered.
	if err := agent.PublishMsg(&nats.Msg{Subject: SubjectMemoryQuery, Reply: SubjectMemoryReplyPrefix + "agent.x", Data: shared}); err != nil {
		t.Fatal(err)
	}
	if _, err := inNS.NextMsg(2 * time.Second); err != nil {
		t.Fatalf("control: no answer in the reply namespace: %v", err)
	}
}
