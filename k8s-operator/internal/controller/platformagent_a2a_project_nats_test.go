package controller

import (
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// a2aWithAccountTestUser adds one static user to account's users list in a
// rendered nats.conf. It fails when the account or its list isn't found, so a
// renamed block can't leave the test asking nothing.
func a2aWithAccountTestUser(t *testing.T, conf, account, user string) string {
	t.Helper()
	head := "\n  " + account + " {\n"
	at := strings.Index(conf, head)
	if at < 0 {
		t.Fatalf("the rendered nats.conf has no %s account", account)
	}
	rel := strings.Index(conf[at:], "\n    users [\n")
	if rel < 0 {
		t.Fatalf("the %s account has no users list", account)
	}
	cut := at + rel + len("\n    users [\n")
	return conf[:cut] + "      " + user + "\n" + conf[cut:]
}

// The rendered bus with the curator on carries APP's export of the project
// query and TRUSTED's import of it. On the nats-server the bus ships (or the
// binary A2A_BUS_NATS_SERVER_BIN names, so on each upgrade hop), the config
// starts, and a request from TRUSTED crosses to a responder in APP holding the
// curator's rendered grants (curatorIdentity), and its answer comes back: so
// it fails if the curator loses its subscribe on the project subject or its
// publish on the service replies. The asker in TRUSTED is the test's own; the
// gateway's publish grant ships separately. A listener with web's rendered
// grants hears nothing.
func TestTheRenderedProjectQueryCrossesAccountsOnTheShippedServer(t *testing.T) {
	t.Setenv(a2aCuratorEnvVar, "true")
	agent := a2aTestAgent()
	conf := string(buildA2ANATSConfigSecret(agent, a2aFullCreds("c", "1"), a2aTestCalloutKeys(t), nil).Data["nats.conf"])
	if !strings.Contains(conf, `{ service: "`+a2aMemoryProjectSubject+`", accounts: [ TRUSTED ] }`) {
		t.Fatal("the render with the curator on has no project query export")
	}
	// A browser's read grants, as web renders them: `a2a.>` less its deny
	// list. It must never receive the query that crosses into APP.
	web := webIdentity()
	quoted := func(subjects []string) string {
		return `["` + strings.Join(subjects, `", "`) + `"]`
	}
	// The answerer holds the curator's rendered grants, so the query is
	// answered only while the curator may both subscribe the project subject
	// and publish the service replies.
	cur := curatorIdentity(agent, agent.Namespace)
	conf = a2aWithAccountTestUser(t, conf, a2aAccountApp,
		`{ user: "project-answerer", password: "t", permissions: { publish: { allow: `+quoted(cur.publish)+` }, subscribe: { allow: `+quoted(cur.subscribe)+` } } }`)
	conf = a2aWithAccountTestUser(t, conf, a2aAccountApp,
		`{ user: "project-browser", password: "t", permissions: { subscribe: { allow: `+quoted(web.subscribe)+`, deny: `+quoted(web.denySubscribe)+` } } }`)
	conf = a2aWithAccountTestUser(t, conf, a2aAccountControl,
		`{ user: "project-asker", password: "t", permissions: { publish: { allow: ["`+a2aMemoryProjectSubject+`"] }, subscribe: { allow: ["_INBOX.>"] } } }`)
	// Static users bypass the auth callout only when auth_users names them;
	// no callout runs here.
	if n := strings.Count(conf, "\n    auth_users: [ "); n != 1 {
		t.Fatalf("the rendered nats.conf has %d auth_users lines, want one", n)
	}
	conf = strings.Replace(conf, "\n    auth_users: [ ", "\n    auth_users: [ project-answerer, project-asker, project-browser, ", 1)
	routeHost := a2aNATSRoutesName(agent) + "." + agent.Namespace + ".svc:" + strconv.Itoa(a2aNATSRoutePort)
	srv := a2aStartRenderedClusterOn(t, conf, routeHost, a2aFreePort)(0, "")

	connect := func(user string) *nats.Conn {
		t.Helper()
		nc, err := nats.Connect(srv.ClientURL(), nats.UserInfo(user, "t"), a2aTestBusTLS(t))
		if err != nil {
			t.Fatalf("connect %s: %v", user, err)
		}
		t.Cleanup(nc.Close)
		return nc
	}
	browser := connect("project-browser")
	seen := make(chan string, 16)
	if _, err := browser.Subscribe("a2a.>", func(m *nats.Msg) { seen <- m.Subject }); err != nil {
		t.Fatal(err)
	}
	if err := browser.Flush(); err != nil {
		t.Fatal(err)
	}
	answerer := connect("project-answerer")
	if _, err := answerer.Subscribe(a2aMemoryProjectSubject, func(m *nats.Msg) { _ = m.Respond([]byte("answer")) }); err != nil {
		t.Fatal(err)
	}
	if err := answerer.Flush(); err != nil {
		t.Fatal(err)
	}
	// A lone seed of a three-server cluster serves its own clients; the
	// import is resolved on it, so the first request may race the
	// subscription's interest reaching the account. Retry briefly.
	asker := connect("project-asker")
	deadline := time.Now().Add(10 * time.Second)
	for {
		msg, err := asker.Request(a2aMemoryProjectSubject, []byte("q"), time.Second)
		if err == nil {
			if string(msg.Data) != "answer" {
				t.Fatalf("answer %q", msg.Data)
			}
			if err := browser.Flush(); err != nil {
				t.Fatal(err)
			}
			select {
			case subj := <-seen:
				t.Fatalf("a browser's grants received %s", subj)
			case <-time.After(200 * time.Millisecond):
			}
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("the request from TRUSTED got no answer from APP: %v", err)
		}
	}
}
