package controller

import (
	"regexp"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
)

// a2aConfCrossing is one side of a cross-account route in a rendered
// nats.conf: an export from one account to another, or the import of it.
type a2aConfCrossing struct {
	kind    string // "stream" or "service"
	subject string
	from    string // the exporting account
	to      string // the importing account
}

var (
	a2aConfAccountRe = regexp.MustCompile(`^  ([A-Z$]+) \{$`)
	a2aConfExportRe  = regexp.MustCompile(`^      \{ (stream|service): "([^"]+)", accounts: \[ ([A-Z, ]+) \](?:, response_type: \w+)? \}$`)
	a2aConfImportRe  = regexp.MustCompile(`^      \{ (stream|service): \{ account: ([A-Z]+), subject: "([^"]+)" \} \}$`)
)

// a2aConfCrossings reads every export and import out of the accounts block
// the operator renders: an export once per account it names, an import from
// the account it names. A line in an exports or imports list this cannot read
// fails the test, so a change of shape cannot leave it reading nothing.
func a2aConfCrossings(t *testing.T, conf string) (exports, imports map[a2aConfCrossing]bool) {
	t.Helper()
	exports, imports = map[a2aConfCrossing]bool{}, map[a2aConfCrossing]bool{}
	account, section := "", ""
	for _, line := range strings.Split(conf, "\n") {
		if m := a2aConfAccountRe.FindStringSubmatch(line); m != nil {
			account, section = m[1], ""
			continue
		}
		switch line {
		case "    exports [", "    imports [":
			section = strings.Fields(line)[0]
			continue
		case "    ]":
			section = ""
			continue
		}
		switch section {
		case "exports":
			m := a2aConfExportRe.FindStringSubmatch(line)
			if m == nil {
				t.Fatalf("%s: unreadable export line %q", account, line)
			}
			for _, to := range strings.Split(m[3], ",") {
				exports[a2aConfCrossing{kind: m[1], subject: m[2], from: account, to: strings.TrimSpace(to)}] = true
			}
		case "imports":
			m := a2aConfImportRe.FindStringSubmatch(line)
			if m == nil {
				t.Fatalf("%s: unreadable import line %q", account, line)
			}
			imports[a2aConfCrossing{kind: m[1], subject: m[3], from: m[2], to: account}] = true
		}
	}
	if len(exports) == 0 || len(imports) == 0 {
		t.Fatal("no exports or imports read from the rendered nats.conf")
	}
	return exports, imports
}

// subjectCovers reports whether every subject narrow matches is matched by
// wide.
func subjectCovers(wide, narrow string) bool {
	w, n := strings.Split(wide, "."), strings.Split(narrow, ".")
	for i, tok := range w {
		if tok == ">" {
			return len(n) > i
		}
		if i >= len(n) {
			return false
		}
		if tok == "*" {
			if n[i] == ">" {
				return false
			}
			continue
		}
		if tok != n[i] {
			return false
		}
	}
	return len(n) == len(w)
}

// a2aConfCarries reports whether a published or subscribed subject crosses
// from one account to another as a stream: an export from `from` to `to`
// and the import of it by `to`, each covering subject.
func a2aConfCarries(exports, imports map[a2aConfCrossing]bool, from, to, subject string) bool {
	covered := func(set map[a2aConfCrossing]bool) bool {
		for c := range set {
			if c.kind == "stream" && c.from == from && c.to == to && subjectCovers(c.subject, subject) {
				return true
			}
		}
		return false
	}
	return covered(exports) && covered(imports)
}

// Every a2a.trigger subject a callout principal publishes or subscribes is
// reachable from the gateway, which serves the trigger ingress: the principal
// is in the gateway's account, or the rendered nats.conf carries the subject
// between the two accounts, an export and its import, in the direction it
// flows (a submit to the gateway's account, an answer back from it). Read off
// the render, not off a list kept here.
func TestEveryTriggerGrantReachesTheGateway(t *testing.T) {
	withOperatorBusPrincipal(t)
	agent := triageWatchersTestAgent()
	conf := renderA2ANATSConf(agent, func(string) string { return "pw" }, a2aTestCalloutKeys(t), nil)
	exports, imports := a2aConfCrossings(t, conf)
	gateway := ""
	for _, id := range a2aIdentities(agent) {
		if id.user == a2aGatewayUser {
			gateway = id.account
		}
	}
	if gateway == "" {
		t.Fatal("no gateway principal rendered")
	}
	checked := map[string]bool{}
	for _, id := range calloutIdentities(agent) {
		if id.user == a2aGatewayUser {
			continue
		}
		for _, dir := range []struct {
			subjects []string
			from, to string
		}{{id.publish, id.account, gateway}, {id.subscribe, gateway, id.account}} {
			for _, subj := range dir.subjects {
				if !strings.HasPrefix(subj, "a2a.trigger.") {
					continue
				}
				checked[id.user] = true
				if id.account != gateway && !a2aConfCarries(exports, imports, dir.from, dir.to, subj) {
					t.Errorf("%s holds %s in %s, and nats.conf carries it from %s to %s by no export and import", id.user, subj, id.account, dir.from, dir.to)
				}
			}
		}
	}
	for _, user := range []string{a2aTriageWatchersUser, a2aAlertWebhookUser} {
		if !checked[user] {
			t.Errorf("%s holds no trigger grant", user)
		}
	}
}

// The switch adds to the rendered nats.conf exactly the six crossings of its
// two principals, each an export and its import: the submit subjects of the
// two watchers' sources (triage-watchers) and of alert-webhook (the
// alert-webhook principal) from APP to TRUSTED and their three answer
// namespaces back. Nothing wider, and no other trigger subject.
// Off, nothing crosses under a2a.trigger, and the render is the one an agent
// without the field gets.
func TestTheSwitchAddsExactlyTheWatchersCrossings(t *testing.T) {
	keys := a2aTestCalloutKeys(t)
	render := func(on *bool) string {
		agent := a2aTestAgent()
		if on != nil {
			withTriageWatcherSubmit(agent, *on)
		}
		return renderA2ANATSConf(agent, func(string) string { return "pw" }, keys, nil)
	}
	off, on := false, true
	unset, offConf, onConf := render(nil), render(&off), render(&on)
	if offConf != unset {
		t.Error("the switch off renders nats.conf other than an agent without the field")
	}
	// The bus rolls onto the change by the config hash it already carries.
	offAgent, onAgent := a2aTestAgent(), triageWatchersTestAgent()
	withTriageWatcherSubmit(offAgent, false)
	creds := a2aFullCreds("c", "1")
	if a2aConfigRolloutHash(offAgent, creds, keys, "") == a2aConfigRolloutHash(onAgent, creds, keys, "") {
		t.Error("the bus's config hash does not move with the switch")
	}
	offE, offI := a2aConfCrossings(t, offConf)
	onE, onI := a2aConfCrossings(t, onConf)
	for _, set := range []map[a2aConfCrossing]bool{offE, offI} {
		for c := range set {
			if subjectsOverlap(c.subject, "a2a.trigger.>") {
				t.Errorf("off, nats.conf carries %+v", c)
			}
		}
	}
	want := map[a2aConfCrossing]bool{
		{kind: "stream", subject: "a2a.trigger.event-watcher.submit", from: "APP", to: "TRUSTED"}:   true,
		{kind: "stream", subject: "a2a.trigger.drift-detector.submit", from: "APP", to: "TRUSTED"}:  true,
		{kind: "stream", subject: "a2a.trigger.alert-webhook.submit", from: "APP", to: "TRUSTED"}:   true,
		{kind: "stream", subject: "a2a.trigger.reply.event-watcher.>", from: "TRUSTED", to: "APP"}:  true,
		{kind: "stream", subject: "a2a.trigger.reply.drift-detector.>", from: "TRUSTED", to: "APP"}: true,
		{kind: "stream", subject: "a2a.trigger.reply.alert-webhook.>", from: "TRUSTED", to: "APP"}:  true,
	}
	for name, sets := range map[string][2]map[a2aConfCrossing]bool{"export": {offE, onE}, "import": {offI, onI}} {
		for c := range sets[0] {
			if !sets[1][c] {
				t.Errorf("on, nats.conf drops the %s %+v", name, c)
			}
		}
		added := map[a2aConfCrossing]bool{}
		for c := range sets[1] {
			if !sets[0][c] {
				added[c] = true
			}
		}
		for c := range added {
			if !want[c] {
				t.Errorf("on, nats.conf adds the %s %+v", name, c)
			}
		}
		for c := range want {
			if !added[c] {
				t.Errorf("on, nats.conf lacks the %s %+v", name, c)
			}
		}
	}
}

// On the nats-server the bus ships (or A2A_BUS_NATS_SERVER_BIN), with the
// switch on: a client in APP holding triage-watchers' rendered grants submits
// on each of the two watchers' sources, and a client in APP holding
// alert-webhook's rendered grants submits on the alert-webhook source. The
// rendered gateway user in TRUSTED receives each submission with its reply
// subject intact and answers it, and the answer comes back.
// Neither principal can use the other's source: the server refuses
// triage-watchers' grants a publish on the alert-webhook submit subject and
// alert-webhook's grants a publish on each watcher submit subject, and each a
// subscription in the other's reply namespace, and the gateway receives
// nothing of it.
// A prober in APP that may publish and read all of a2a.trigger reaches no
// other trigger subject in TRUSTED and hears no other source's answer, so it
// is the render's exports, not the grants, that hold the line. A client with
// web's rendered grants, subscribed to a2a.>, hears none of it.
func TestTheWatchersSubmitAcrossAccountsOnTheShippedServer(t *testing.T) {
	agent := triageWatchersTestAgent()
	creds := a2aFullCreds("c", "1")
	conf := string(buildA2ANATSConfigSecret(agent, creds, a2aTestCalloutKeys(t), nil).Data["nats.conf"])
	quoted := func(subjects []string) string {
		return `["` + strings.Join(subjects, `", "`) + `"]`
	}
	var watcher, alert, web a2aIdentity
	for _, id := range a2aIdentities(agent) {
		switch id.user {
		case a2aTriageWatchersUser:
			watcher = id
		case a2aAlertWebhookUser:
			alert = id
		case "web":
			web = id
		}
	}
	// Each principal's rendered grants, on a password user of its account,
	// and the sources each may use.
	standIns := []struct {
		user    string
		id      a2aIdentity
		sources []string
	}{
		{"watcher-stand-in", watcher, []string{"event-watcher", "drift-detector"}},
		{"alert-stand-in", alert, []string{"alert-webhook"}},
	}
	for _, s := range standIns {
		if s.id.account != a2aAccountApp {
			t.Fatalf("the principal behind %s is in %q; this test stands it up in APP", s.user, s.id.account)
		}
		conf = a2aWithAccountTestUser(t, conf, s.id.account,
			`{ user: "`+s.user+`", password: "t", permissions: { publish: { allow: `+quoted(s.id.publish)+` }, subscribe: { allow: `+quoted(s.id.subscribe)+` } } }`)
	}
	conf = a2aWithAccountTestUser(t, conf, a2aAccountApp,
		`{ user: "trigger-prober", password: "t", permissions: { publish: { allow: ["a2a.trigger.>"] }, subscribe: { allow: ["a2a.trigger.>"] } } }`)
	conf = a2aWithAccountTestUser(t, conf, web.account,
		`{ user: "trigger-browser", password: "t", permissions: { subscribe: { allow: `+quoted(web.subscribe)+`, deny: `+quoted(web.denySubscribe)+` } } }`)
	if n := strings.Count(conf, "\n    auth_users: [ "); n != 1 {
		t.Fatalf("the rendered nats.conf has %d auth_users lines, want one", n)
	}
	conf = strings.Replace(conf, "\n    auth_users: [ ", "\n    auth_users: [ watcher-stand-in, alert-stand-in, trigger-prober, trigger-browser, ", 1)
	routeHost := a2aNATSRoutesName(agent) + "." + agent.Namespace + ".svc:" + strconv.Itoa(a2aNATSRoutePort)
	srv := a2aStartRenderedClusterOn(t, conf, routeHost, a2aFreePort)(0, "")

	connect := func(user, pw string) *nats.Conn {
		t.Helper()
		nc, err := nats.Connect(srv.ClientURL(), nats.UserInfo(user, pw), nats.CustomInboxPrefix("_INBOX."+user), a2aTestBusTLS(t),
			nats.ErrorHandler(func(*nats.Conn, *nats.Subscription, error) {}))
		if err != nil {
			t.Fatalf("connect %s: %v", user, err)
		}
		t.Cleanup(nc.Close)
		return nc
	}
	flush := func(nc *nats.Conn) {
		t.Helper()
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}
	}

	// The gateway, by its rendered static user, on the ingress's subjects.
	var mu sync.Mutex
	var atGateway []string
	gw := connect(a2aGatewayUser, string(creds.Data[a2aGatewayPasswordKey]))
	for _, wildcard := range []string{a2aTriggerSubmitWildcard, a2aTriggerStatusWildcard, a2aTriggerStopSubjects} {
		if _, err := gw.Subscribe(wildcard, func(m *nats.Msg) {
			mu.Lock()
			atGateway = append(atGateway, m.Subject+" reply="+m.Reply)
			mu.Unlock()
			_ = m.Respond([]byte("ok"))
		}); err != nil {
			t.Fatal(err)
		}
	}
	flush(gw)

	browserSeen := make(chan string, 64)
	browser := connect("trigger-browser", "t")
	browserSub, err := browser.Subscribe("a2a.>", func(m *nats.Msg) { browserSeen <- m.Subject })
	if err != nil {
		t.Fatal(err)
	}
	flush(browser)

	// The server answers a publish no subscriber anywhere receives with a
	// no-responders status on its reply subject: counted apart, as the
	// server's own word that the subject reached nobody.
	proberSeen := make(chan string, 64)
	noResponders := make(chan string, 64)
	prober := connect("trigger-prober", "t")
	if _, err := prober.Subscribe(a2aTriggerReplySubjects, func(m *nats.Msg) {
		if a2aIsNoResponders(m) {
			noResponders <- m.Subject
			return
		}
		proberSeen <- m.Subject
	}); err != nil {
		t.Fatal(err)
	}
	flush(prober)

	// submit publishes one submission on src as nc, on the reply subject
	// ending in id, until the gateway answers it, and checks that the
	// gateway received it with that reply subject. answered counts them.
	// ownReplies holds the reply subject of each submission. submit sends a
	// submission again when its answer takes longer than one wait, so the
	// gateway can receive and answer one a second time: the checks at the end
	// are on other subjects, and they pass over these.
	answered := 0
	ownReplies := map[string]bool{}
	submit := func(nc *nats.Conn, src, id string) {
		t.Helper()
		reply := "a2a.trigger.reply." + src + "." + id
		ownReplies[reply] = true
		answers, err := nc.SubscribeSync(reply)
		if err != nil {
			t.Fatal(err)
		}
		flush(nc)
		deadline := time.Now().Add(10 * time.Second)
		for {
			if err := nc.PublishMsg(&nats.Msg{Subject: "a2a.trigger." + src + ".submit", Reply: reply, Data: []byte("{}")}); err != nil {
				t.Fatal(err)
			}
			msg, err := answers.NextMsg(time.Second)
			if err == nil && a2aIsNoResponders(msg) {
				// The gateway's interest has not reached APP yet.
				err = nats.ErrNoResponders
				time.Sleep(100 * time.Millisecond)
			}
			if err == nil {
				if string(msg.Data) != "ok" {
					t.Fatalf("answer %q", msg.Data)
				}
				break
			}
			if time.Now().After(deadline) {
				t.Fatalf("the %s submission from APP got no answer from TRUSTED: %v", src, err)
			}
		}
		answered++
		mu.Lock()
		got := strings.Join(atGateway, "\n")
		mu.Unlock()
		if want := "a2a.trigger." + src + ".submit reply=" + reply; !strings.Contains(got, want) {
			t.Fatalf("the gateway received %q, want %q among it", got, want)
		}
	}
	// refused waits for the server's permissions violation on subject, which
	// the server sends the client for a publish or a subscription its grants
	// do not allow. kind is "publish" or "subscription".
	refused := func(user string, violations <-chan error, kind, subject string) {
		t.Helper()
		want := "permissions violation for " + kind + ` to "` + subject + `"`
		select {
		case err := <-violations:
			if !strings.Contains(strings.ToLower(err.Error()), want) {
				t.Fatalf("%s: the server answered %v, want %s", user, err, want)
			}
		case <-time.After(30 * time.Second):
			t.Fatalf("%s: the server refused no %s on %s", user, kind, subject)
		}
	}

	// Each principal's submissions cross and are answered, on each source of
	// its own. Then, with the gateway's interest known to be in APP, it tries
	// each source of the other principal, and the server refuses the publish
	// and the subscription. One more submission of its own follows the
	// refused publishes on the same connection and is answered, so the
	// gateway has by then handled everything the connection sent before it.
	const crossedReplyMark = ".crossed"
	for i, s := range standIns {
		violations := make(chan error, 16)
		nc := connect(s.user, "t")
		nc.SetErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) {
			select {
			case violations <- err:
			default:
			}
		})
		for j, src := range s.sources {
			submit(nc, src, "id"+strconv.Itoa(i)+strconv.Itoa(j))
		}
		for k, other := range standIns {
			if k == i {
				continue
			}
			for _, src := range other.sources {
				subject := "a2a.trigger." + src + ".submit"
				if err := nc.PublishMsg(&nats.Msg{Subject: subject, Reply: "a2a.trigger.reply." + src + crossedReplyMark, Data: []byte("{}")}); err != nil {
					t.Fatal(err)
				}
				flush(nc)
				refused(s.user, violations, "publish", subject)
				answers := "a2a.trigger.reply." + src + crossedReplyMark
				if _, err := nc.Subscribe(answers, func(*nats.Msg) {}); err != nil {
					t.Fatal(err)
				}
				flush(nc)
				refused(s.user, violations, "subscription", answers)
			}
		}
		submit(nc, s.sources[0], "after"+strconv.Itoa(i))
		mu.Lock()
		got := strings.Join(atGateway, "\n")
		mu.Unlock()
		if strings.Contains(got, crossedReplyMark) {
			t.Fatalf("the gateway received a submission %s published on a source of the other principal: %q", s.user, got)
		}
	}
	// The prober heard the answer to each submission, which cross by design.
	for range answered {
		select {
		case <-proberSeen:
		case <-time.After(5 * time.Second):
			t.Fatal("the prober in APP did not hear a watcher answer")
		}
	}

	// web's grants heard none of it: the principal's submissions and answers,
	// published in APP, are in its deny.
	flush(browser)
	select {
	case subj := <-browserSeen:
		t.Fatalf("web's grants received %s", subj)
	case <-time.After(300 * time.Millisecond):
	}
	// Unsubscribed and flushed, not only closed: a close reaches the server
	// asynchronously, and a subscription it still holds would take the
	// publishes below and suppress their no-responders status.
	if err := browserSub.Unsubscribe(); err != nil {
		t.Fatal(err)
	}
	flush(browser)
	browser.Close()

	// No other trigger subject crosses, either way.
	mu.Lock()
	atGateway = nil
	mu.Unlock()
	others := []string{
		"a2a.trigger.schedule.submit", "a2a.trigger.other.submit",
		"a2a.trigger.event-watcher.status", "a2a.trigger.event-watcher.stop",
		"a2a.trigger.drift-detector.status", "a2a.trigger.drift-detector.stop",
		"a2a.trigger.alert-webhook.status", "a2a.trigger.alert-webhook.stop",
	}
	for _, subj := range others {
		if err := prober.PublishMsg(&nats.Msg{Subject: subj, Reply: "a2a.trigger.reply.schedule.p", Data: []byte("{}")}); err != nil {
			t.Fatal(err)
		}
	}
	flush(prober)
	for range others {
		select {
		case <-noResponders:
		case <-time.After(5 * time.Second):
			t.Fatal("the server did not report every other trigger subject as reaching no subscriber")
		}
	}
	for _, subj := range []string{"a2a.trigger.reply.schedule.g", "a2a.trigger.reply.other.g", "a2a.trigger.reply.event-watcher.g"} {
		if err := gw.Publish(subj, []byte("x")); err != nil {
			t.Fatal(err)
		}
	}
	flush(gw)
	// A second answer to one of the submissions above can still arrive here:
	// it is on one of ownReplies, which cross by design.
	lastAnswer := time.After(30 * time.Second)
	for heard := false; !heard; {
		select {
		case subj := <-proberSeen:
			if subj == "a2a.trigger.reply.event-watcher.g" {
				heard = true
			} else if !ownReplies[subj] {
				t.Fatalf("the prober in APP heard %s from TRUSTED", subj)
			}
		case <-lastAnswer:
			t.Fatal("the prober in APP did not hear the watcher answer the gateway published last")
		}
	}
	time.Sleep(300 * time.Millisecond)
	for more := true; more; {
		select {
		case subj := <-proberSeen:
			if !ownReplies[subj] {
				t.Fatalf("the prober in APP heard %s from TRUSTED", subj)
			}
		default:
			more = false
		}
	}
	mu.Lock()
	got := atGateway
	mu.Unlock()
	for _, received := range got {
		if _, reply, _ := strings.Cut(received, " reply="); !ownReplies[reply] {
			t.Fatalf("the gateway in TRUSTED received from APP: %q", got)
		}
	}
}

// a2aIsNoResponders reports whether m is the server's no-responders status
// (nats.go spells the header and code privately).
func a2aIsNoResponders(m *nats.Msg) bool {
	return len(m.Data) == 0 && m.Header.Get("Status") == "503"
}
