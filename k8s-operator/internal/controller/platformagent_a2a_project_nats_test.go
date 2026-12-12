package controller

import (
	"slices"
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

// With the curator on, the three browser identities, each with its rendered
// grants (web in APP, console and console-mcp in CONSOLE), subscribe `a2a.>`
// on the nats-server the bus ships (or A2A_BUS_NATS_SERVER_BIN) and receive no
// memory subject: the shared query, its replies, the project query, or any
// other under a2a.memory.>. A plain subscriber in each account receives every
// one, so the publishes are seen to arrive.
func TestNoBrowserReadsAMemorySubjectOnTheShippedServer(t *testing.T) {
	t.Setenv(a2aCuratorEnvVar, "true")
	agent := a2aTestAgent()
	conf := string(buildA2ANATSConfigSecret(agent, a2aFullCreds("c", "1"), a2aTestCalloutKeys(t), nil).Data["nats.conf"])
	quoted := func(subjects []string) string {
		return `["` + strings.Join(subjects, `", "`) + `"]`
	}
	browsers := []a2aIdentity{webIdentity(), consoleIdentity(), consoleMCPIdentity()}
	// A publish outside a2a.memory, one subject per account, shows each
	// browser's `a2a.>` subscription delivering a publish made in its own
	// account.
	const controlPrefix = "a2a.topics.memory-test-control."
	accounts := []string{}
	var users []string
	for _, id := range browsers {
		name := "memory-browser-" + id.user
		conf = a2aWithAccountTestUser(t, conf, id.account,
			`{ user: "`+name+`", password: "t", permissions: { subscribe: { allow: `+quoted(id.subscribe)+`, deny: `+quoted(id.denySubscribe)+` } } }`)
		users = append(users, name)
		if !slices.Contains(accounts, id.account) {
			accounts = append(accounts, id.account)
		}
	}
	for _, account := range accounts {
		conf = a2aWithAccountTestUser(t, conf, account,
			`{ user: "memory-pub-`+account+`", password: "t", permissions: { publish: { allow: ["`+a2aMemorySubjects+`", "`+controlPrefix+`>"] } } }`)
		conf = a2aWithAccountTestUser(t, conf, account,
			`{ user: "memory-sub-`+account+`", password: "t", permissions: { subscribe: { allow: ["`+a2aMemorySubjects+`"] } } }`)
		users = append(users, "memory-pub-"+account, "memory-sub-"+account)
	}
	if n := strings.Count(conf, "\n    auth_users: [ "); n != 1 {
		t.Fatalf("the rendered nats.conf has %d auth_users lines, want one", n)
	}
	conf = strings.Replace(conf, "\n    auth_users: [ ", "\n    auth_users: [ "+strings.Join(users, ", ")+", ", 1)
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
	seen := make(chan string, 64)
	controls := map[string]chan string{}
	for _, id := range browsers {
		nc := connect("memory-browser-" + id.user)
		user := id.user
		ctl := make(chan string, 16)
		controls[user] = ctl
		if _, err := nc.Subscribe("a2a.>", func(m *nats.Msg) {
			if strings.HasPrefix(m.Subject, controlPrefix) {
				select {
				case ctl <- m.Subject:
				default:
				}
				return
			}
			seen <- user + " " + m.Subject
		}); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}
	}
	subjects := []string{a2aMemoryQuerySubject, "a2a.memory.reply.agent.x", "a2a.memory.reply.x", a2aMemoryProjectSubject, "a2a.memory.anything.else"}
	for _, account := range accounts {
		got := make(chan string, len(subjects))
		sub := connect("memory-sub-" + account)
		if _, err := sub.Subscribe(a2aMemorySubjects, func(m *nats.Msg) { got <- m.Subject }); err != nil {
			t.Fatal(err)
		}
		if err := sub.Flush(); err != nil {
			t.Fatal(err)
		}
		pub := connect("memory-pub-" + account)
		for _, subj := range subjects {
			if err := pub.Publish(subj, []byte("m")); err != nil {
				t.Fatal(err)
			}
		}
		if err := pub.Flush(); err != nil {
			t.Fatal(err)
		}
		for range subjects {
			select {
			case <-got:
			case <-time.After(5 * time.Second):
				t.Fatalf("a plain subscriber in %s didn't receive every memory publish", account)
			}
		}
		control := controlPrefix + account
		if err := pub.Publish(control, []byte("c")); err != nil {
			t.Fatal(err)
		}
		if err := pub.Flush(); err != nil {
			t.Fatal(err)
		}
		for _, id := range browsers {
			if id.account != account {
				continue
			}
			// Only this account's own control counts: another account's
			// can reach it relayed through TRUSTED.
			deadline := time.After(5 * time.Second)
		wait:
			for {
				select {
				case s := <-controls[id.user]:
					if s == control {
						break wait
					}
				case <-deadline:
					t.Fatalf("%s's grants didn't receive %s: its a2a.> subscription delivers nothing", id.user, control)
				}
			}
		}
	}
	select {
	case s := <-seen:
		t.Fatalf("a browser's grants received a memory subject: %s", s)
	case <-time.After(300 * time.Millisecond):
	}
}

// With the curator on, the curator's outcome topic reaches APP and CONSOLE.
// The agent publishes it in APP; here it is published in TRUSTED, so it
// reaches both accounts on the a2a.topics.> stream export, and the deny,
// which applies to every delivery, is seen in each. On the nats-server the bus ships (or A2A_BUS_NATS_SERVER_BIN),
// the three browser identities, each with its rendered grants, subscribe
// `a2a.>` and receive no outcome, while a plain subscriber in each account
// receives it and each browser receives another agent topic published the
// same way, so the publishes are seen to arrive.
func TestNoBrowserReadsTheCuratorOutcomesOnTheShippedServer(t *testing.T) {
	t.Setenv(a2aCuratorEnvVar, "true")
	agent := a2aTestAgent()
	conf := string(buildA2ANATSConfigSecret(agent, a2aFullCreds("c", "1"), a2aTestCalloutKeys(t), nil).Data["nats.conf"])
	quoted := func(subjects []string) string {
		return `["` + strings.Join(subjects, `", "`) + `"]`
	}
	const control = "a2a.topics.agent.platform.outcomes-test-control"
	browsers := []a2aIdentity{webIdentity(), consoleIdentity(), consoleMCPIdentity()}
	var accounts, users []string
	for _, id := range browsers {
		name := "outcomes-browser-" + id.user
		conf = a2aWithAccountTestUser(t, conf, id.account,
			`{ user: "`+name+`", password: "t", permissions: { subscribe: { allow: `+quoted(id.subscribe)+`, deny: `+quoted(id.denySubscribe)+` } } }`)
		users = append(users, name)
		if !slices.Contains(accounts, id.account) {
			accounts = append(accounts, id.account)
		}
	}
	for _, account := range accounts {
		conf = a2aWithAccountTestUser(t, conf, account,
			`{ user: "outcomes-sub-`+account+`", password: "t", permissions: { subscribe: { allow: ["`+a2aCuratorOutcomesSubject+`"] } } }`)
		users = append(users, "outcomes-sub-"+account)
	}
	conf = a2aWithAccountTestUser(t, conf, a2aAccountControl,
		`{ user: "outcomes-pub", password: "t", permissions: { publish: { allow: ["`+a2aCuratorOutcomesSubject+`", "`+control+`"] } } }`)
	users = append(users, "outcomes-pub")
	if n := strings.Count(conf, "\n    auth_users: [ "); n != 1 {
		t.Fatalf("the rendered nats.conf has %d auth_users lines, want one", n)
	}
	conf = strings.Replace(conf, "\n    auth_users: [ ", "\n    auth_users: [ "+strings.Join(users, ", ")+", ", 1)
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
	seen := make(chan string, 16)
	controls := map[string]chan struct{}{}
	for _, id := range browsers {
		nc := connect("outcomes-browser-" + id.user)
		user := id.user
		ctl := make(chan struct{}, 4)
		controls[user] = ctl
		if _, err := nc.Subscribe("a2a.>", func(m *nats.Msg) {
			if m.Subject == control {
				ctl <- struct{}{}
				return
			}
			seen <- user + " " + m.Subject
		}); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}
	}
	got := map[string]chan struct{}{}
	for _, account := range accounts {
		ch := make(chan struct{}, 4)
		got[account] = ch
		sub := connect("outcomes-sub-" + account)
		if _, err := sub.Subscribe(a2aCuratorOutcomesSubject, func(*nats.Msg) { ch <- struct{}{} }); err != nil {
			t.Fatal(err)
		}
		if err := sub.Flush(); err != nil {
			t.Fatal(err)
		}
	}
	pub := connect("outcomes-pub")
	// A lone seed resolves the stream import on itself; the first publish may
	// race the import's interest, so publish until every plain subscriber
	// has one.
	deadline := time.Now().Add(10 * time.Second)
	for pending := slices.Clone(accounts); len(pending) > 0; {
		if time.Now().After(deadline) {
			t.Fatalf("plain subscribers in %v never received %s from TRUSTED", pending, a2aCuratorOutcomesSubject)
		}
		if err := pub.Publish(a2aCuratorOutcomesSubject, []byte("o")); err != nil {
			t.Fatal(err)
		}
		if err := pub.Flush(); err != nil {
			t.Fatal(err)
		}
		next := pending[:0]
		for _, account := range pending {
			select {
			case <-got[account]:
			case <-time.After(200 * time.Millisecond):
				next = append(next, account)
			}
		}
		pending = next
	}
	if err := pub.Publish(control, []byte("c")); err != nil {
		t.Fatal(err)
	}
	if err := pub.Flush(); err != nil {
		t.Fatal(err)
	}
	for _, id := range browsers {
		select {
		case <-controls[id.user]:
		case <-time.After(5 * time.Second):
			t.Fatalf("%s's grants didn't receive %s: its a2a.> subscription delivers nothing", id.user, control)
		}
	}
	select {
	case s := <-seen:
		t.Fatalf("a browser's grants received the curator's outcomes: %s", s)
	case <-time.After(300 * time.Millisecond):
	}
}
