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

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
)

// projectBusConf is the shape the operator renders, cut down to the users
// this path involves: the gateway in TRUSTED, which imports the project query
// as a service; the curator in APP, which exports it, subscribes to it and to
// the shared query, and publishes the list each test gives (the operator's is
// curatorRendersPublish); and an APP agent that may ask the shared query (and,
// here only, the project subject too).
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
          publish: [%s], subscribe: ["a2a.memory.project", "a2a.memory.query"] } }
      { user: agent, password: a, permissions: { publish: ["a2a.memory.query", "a2a.memory.project"], subscribe: [">"] } }
    ]
    exports [ { service: "a2a.memory.project", accounts: [ TRUSTED ] } ]
  }
}
`

// The curator's publish lists these tests run: the operator's render (its
// reply namespace and the server-minted service replies), the same without
// the service replies, and a publish-anything curator whose only limit is its
// own code.
const (
	curatorRendersPublish  = `"a2a.memory.reply.>", "_R_.>"`
	curatorNoReplyPublish  = `"a2a.memory.reply.>"`
	curatorPublishAnything = `">"`
)

func startProjectBus(t *testing.T, curatorPublish string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "nats.conf")
	if err := os.WriteFile(path, []byte(strings.Replace(projectBusConf, "%s", curatorPublish, 1)), 0o600); err != nil {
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
// answer comes back only because the curator may publish the server-minted
// service replies (_R_.>): without that, the reply subject the server minted
// is one the curator may not publish to, and the gateway hears nothing.
func TestTheProjectQueryCrossesAccountsOnlyWithTheServiceReplyPublish(t *testing.T) {
	req := projectQuery(t, nil)
	for _, allow := range []bool{true, false} {
		t.Run(map[bool]string{true: "with", false: "without"}[allow], func(t *testing.T) {
			url := startProjectBus(t, map[bool]string{true: curatorRendersPublish, false: curatorNoReplyPublish}[allow])
			serveCurator(t, url)
			gw := connectAs(t, url, "gateway", "g")
			msg, err := gw.Request(SubjectProjectQuery, req, 2*time.Second)
			if !allow {
				if !errors.Is(err, nats.ErrTimeout) {
					t.Fatalf("err = %v, want no answer without the service reply publish", err)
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

// Behind the server's limit, the curator's own: given a publish-anything
// grant, it still answers a shared query only in the memory reply namespace,
// and the project query only on a server-minted service reply.
func TestTheCuratorAimsNoReplyOutsideItsNamespaces(t *testing.T) {
	url := startProjectBus(t, curatorPublishAnything)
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

// rawResponder subscribes, as the curator user, a responder with none of the
// curator's guards: it answers every request onto whatever reply it names. It
// measures what the server alone enforces on the rendered publish list.
func rawResponder(t *testing.T, url string) {
	t.Helper()
	nc := connectAs(t, url, "curator", "c")
	if _, err := nc.Subscribe(SubjectProjectQuery, func(m *nats.Msg) { _ = m.Respond([]byte(`{"steered":true}`)) }); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
}

// With the operator's publish list and no help from the curator's code, a
// request that steers the answer onto a chat subject gets none there: the
// server refuses the curator that publish. A request whose client set a reply
// under the service-reply prefix itself is never delivered, so nothing
// answers it either. The gateway's own request still gets its answer.
func TestTheServerRefusesASteeredOrForgedProjectReply(t *testing.T) {
	url := startProjectBus(t, curatorRendersPublish)
	rawResponder(t, url)
	agent := connectAs(t, url, "agent", "a")
	for _, reply := range []string{"chat.notify.slack", "_R_.forged", "_R_.AbCdEf.gHiJkL"} {
		t.Run(reply, func(t *testing.T) {
			got, err := agent.SubscribeSync(reply)
			if err != nil {
				t.Fatal(err)
			}
			if err := agent.Flush(); err != nil {
				t.Fatal(err)
			}
			if err := agent.PublishMsg(&nats.Msg{Subject: SubjectProjectQuery, Reply: reply, Data: projectQuery(t, nil)}); err != nil {
				t.Fatal(err)
			}
			if msg, err := got.NextMsg(time.Second); err == nil {
				t.Fatalf("an answer reached %s: %s", reply, msg.Data)
			}
		})
	}
	// Control: the server-minted reply is answered.
	if _, err := connectAs(t, url, "gateway", "g").Request(SubjectProjectQuery, projectQuery(t, nil), 2*time.Second); err != nil {
		t.Fatalf("control: the gateway's request went unanswered: %v", err)
	}
}

// Start subscribes the project query only with the operator's switch: an
// install whose bus config has no service reply grant (an older operator, or
// the curator off) must not get a curator taking requests it can't answer.
// A request with no subscriber fails at once with no responders; one the
// curator holds but drops (its reply isn't server-minted) times out.
func TestStartSubscribesTheProjectQueryOnlyWithTheSwitch(t *testing.T) {
	for _, on := range []bool{false, true} {
		t.Run(map[bool]string{false: "unset", true: "set"}[on], func(t *testing.T) {
			if on {
				t.Setenv(ProjectQueryEnvVar, "true")
			} else {
				t.Setenv(ProjectQueryEnvVar, "")
			}
			url := startEmbeddedJetStream(t)
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			client, err := lib.Connect(ctx, url, lib.WithName("curator-switch-test"))
			if err != nil {
				t.Fatal(err)
			}
			defer client.Close()
			cur, err := NewCurator(CuratorConfig{RepoDir: t.TempDir(), RepoID: "acme/gitops", Client: client})
			if err != nil {
				t.Fatal(err)
			}
			if err := cur.Start(ctx); err != nil {
				t.Fatal(err)
			}
			defer cur.Stop()
			asker, err := nats.Connect(url)
			if err != nil {
				t.Fatal(err)
			}
			defer asker.Close()
			// The shared query is subscribed either way; it shows Start ran.
			if _, err := asker.Request(SubjectMemoryQuery, []byte("{}"), 2*time.Second); errors.Is(err, nats.ErrNoResponders) {
				t.Fatalf("no responder on %s: Start didn't subscribe", SubjectMemoryQuery)
			}
			_, err = asker.Request(SubjectProjectQuery, projectQuery(t, nil), 2*time.Second)
			if on && errors.Is(err, nats.ErrNoResponders) {
				t.Fatalf("%s=true, but nothing subscribes %s", ProjectQueryEnvVar, SubjectProjectQuery)
			}
			// Held and dropped (its reply isn't server-minted): a timeout, and
			// nothing else, shows the curator subscribed.
			if on && !errors.Is(err, nats.ErrTimeout) {
				t.Fatalf("%s=true: err = %v, want the curator to hold the request until it times out", ProjectQueryEnvVar, err)
			}
			if !on && !errors.Is(err, nats.ErrNoResponders) {
				t.Fatalf("%s unset, but %s has a responder (err %v)", ProjectQueryEnvVar, SubjectProjectQuery, err)
			}
		})
	}
}
