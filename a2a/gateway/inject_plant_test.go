package gateway

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// armPlant gives the rig's door the gateway's report keeper, as realMain does
// for an armed door (injectNotifier).
func armPlant(t *testing.T, r *injectRig) {
	t.Helper()
	keeper, ok := r.g.Conversations(r.adapter).(ReportKeeper)
	if !ok {
		t.Fatal("the gateway's conversations do not keep reports")
	}
	r.adapter.SetReportKeeper(keeper)
}

// plant POSTs a plant-report request and returns the status and the decoded
// reply.
func plant(t *testing.T, r *injectRig, conversation string, body []byte, token string) (int, plantReportResponse) {
	t.Helper()
	target := r.base + conversationsPath + conversation + plantReportSuffix
	resp, err := r.do(t, http.MethodPost, target, body, token)
	if err != nil {
		t.Fatalf("POST %s: %v", target, err)
	}
	defer resp.Body.Close()
	var out plantReportResponse
	if resp.StatusCode == http.StatusOK {
		if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
			t.Fatalf("decoding the plant reply: %v", err)
		}
	}
	return resp.StatusCode, out
}

func plantBody(t *testing.T, text string) []byte {
	t.Helper()
	b, err := json.Marshal(plantReportRequest{Text: text})
	if err != nil {
		t.Fatal(err)
	}
	return b
}

// plantAlertBody is the body of a plant that stands for the post of an alert
// route's run.
func plantAlertBody(t *testing.T, text string) []byte {
	t.Helper()
	b, err := json.Marshal(plantReportRequest{Text: text, AlertRun: true})
	if err != nil {
		t.Fatal(err)
	}
	return b
}

// A planted report is the conversation's first entry, marked as a relayed
// report the gateway keeps, and is kept under the root the door answers
// with; a turn naming that root carries it, exactly as a turn under a
// card's report does. No session or task exists on the conversation before
// the turn, so the attachment is the only way the report reaches it.
func TestAPlantedReportIsKeptAndATurnUnderItCarriesIt(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	armPlant(t, r)
	const report = "scheduled report: np-quartz-7 is at 92%, np-quartz-8 at 97%"
	status, out := plant(t, r, "eval-plant-1", plantBody(t, report), injectTestToken)
	if status != http.StatusOK || !lib.ValidSubjectToken(out.Root) || out.MessageID == "" ||
		out.Conversation != injectKeyPrefix+"eval-plant-1" {
		t.Fatalf("plant = %d %+v, want a root, a message id and the conversation", status, out)
	}
	entries, _, _ := r.adapter.snapshot(injectKeyPrefix+"eval-plant-1", 0, "")
	if len(entries) != 1 || entries[0].Kind != InjectEntryPost || entries[0].Text != report ||
		entries[0].ReplyTo != out.Root || !entries[0].Report || !entries[0].Kept || entries[0].MessageID != out.MessageID {
		t.Fatalf("transcript = %+v, want one kept report entry naming the root", entries)
	}
	if envs := streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+">"); len(envs) != 0 {
		t.Fatalf("the plant submitted %d task(s); it starts none", len(envs))
	}

	parts := injectTurnParts(t, r, injectRequest{Conversation: "eval-plant-1", Author: injectTestAuthor,
		Text: "and the other pool?", ReplyTo: out.Root})
	got, found, err := lib.PushedReportOf(parts)
	if err != nil || !found || got != (lib.PushedReport{TaskID: out.Root, Text: report}) {
		t.Fatalf("pushedReport part = %+v found=%v err=%v, want the planted report", got, found, err)
	}
}

// Two plants on one conversation get two roots, and a turn under the first
// carries the first.
func TestEachPlantHasItsOwnRoot(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	armPlant(t, r)
	_, first := plant(t, r, "eval-plant-2", plantBody(t, "first report"), injectTestToken)
	_, second := plant(t, r, "eval-plant-2", plantBody(t, "second report"), injectTestToken)
	if first.Root == "" || first.Root == second.Root {
		t.Fatalf("roots %q and %q, want two distinct", first.Root, second.Root)
	}
	parts := injectTurnParts(t, r, injectRequest{Conversation: "eval-plant-2", Author: injectTestAuthor,
		Text: "what did the first say?", ReplyTo: first.Root})
	if got, found, _ := lib.PushedReportOf(parts); !found || got.Text != "first report" {
		t.Fatalf("a turn under the first root carried %+v (found=%v), want the first report", got, found)
	}
}

// A plant that the request marks as the post of an alert route's run is
// answered with the mark, and a typed turn under its root carries the report
// with the alert runs' incident source: the one fixed word of the gateway.
// Without the keep of the source, or without its read, the part has none.
func TestAPlantMarkedAsAnAlertRunIsCarriedWithTheAlertRunsIncidentSource(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	armPlant(t, r)
	status, out := plant(t, r, "eval-plant-6", plantAlertBody(t, clickTestReport), injectTestToken)
	if status != http.StatusOK || !out.AlertRun || !lib.ValidSubjectToken(out.Root) {
		t.Fatalf("plant = %d %+v, want 200, a root and the mark in the answer", status, out)
	}
	parts := injectTurnParts(t, r, injectRequest{Conversation: "eval-plant-6", Author: injectTestAuthor,
		Text: "and the other pool?", ReplyTo: out.Root})
	want := lib.PushedReport{TaskID: out.Root, Text: clickTestReport, IncidentSource: lib.IncidentSourceAlert}
	if got, found, err := lib.PushedReportOf(parts); err != nil || !found || got != want {
		t.Fatalf("pushedReport part = %+v found=%v err=%v, want %+v", got, found, err, want)
	}
}

// A click on a plant marked as the post of an alert route's run carries the
// same incident source as a typed turn under it: the click reads the report
// by the root of the clicked message.
func TestAClickOnAPlantMarkedAsAnAlertRunCarriesItsIncidentSource(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	armPlant(t, r)
	_, out := plant(t, r, "eval-plant-7", plantAlertBody(t, clickTestReport), injectTestToken)
	parts := injectTurnParts(t, r, injectRequest{Conversation: "eval-plant-7", Author: injectTestAuthor,
		Text: clickTestOptionReply, Clicked: out.MessageID})
	want := lib.PushedReport{TaskID: out.Root, Text: clickTestReport, IncidentSource: lib.IncidentSourceAlert}
	if got, found, err := lib.PushedReportOf(parts); err != nil || !found || got != want {
		t.Fatalf("pushedReport part = %+v found=%v err=%v, want %+v", got, found, err, want)
	}
}

// The incident source is a plant's own, not its conversation's: a plant with
// no mark, and one whose mark is false, on a conversation that has a marked
// plant are answered with no mark and kept with no source, and a turn under
// one carries the report with none. A marked plant stands before the two
// and one more behind them, so a source kept for the conversation, or read
// from its newest plant, fails this.
func TestTheIncidentSourceOfAPlantIsItsOwn(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	armPlant(t, r)
	const conversation = "eval-plant-8"
	_, marked := plant(t, r, conversation, plantAlertBody(t, clickTestReport), injectTestToken)
	_, plain := plant(t, r, conversation, plantBody(t, "a report of no alert run"), injectTestToken)
	_, unmarked := plant(t, r, conversation, []byte(`{"text":"a report whose mark is false","alertRun":false}`), injectTestToken)
	status, newest := plant(t, r, conversation, plantAlertBody(t, "the newest report, of an alert run"), injectTestToken)
	if status != http.StatusOK || plain.AlertRun || unmarked.AlertRun || !marked.AlertRun || !newest.AlertRun {
		t.Fatalf("marks in the answers = %v, %v, %v, %v (status %d), want true, false, false, true", marked.AlertRun, plain.AlertRun, unmarked.AlertRun, newest.AlertRun, status)
	}
	for _, tc := range []struct {
		root string
		want keptReport
	}{
		{marked.Root, keptReport{text: clickTestReport, incidentSource: lib.IncidentSourceAlert}},
		{plain.Root, keptReport{text: "a report of no alert run"}},
		{unmarked.Root, keptReport{text: "a report whose mark is false"}},
		{newest.Root, keptReport{text: "the newest report, of an alert run", incidentSource: lib.IncidentSourceAlert}},
	} {
		if got, ok := r.g.planted.keptByRoot(injectKeyPrefix+conversation, tc.root); !ok || got != tc.want {
			t.Errorf("the plant kept under %s = %+v (%v), want %+v", tc.root, got, ok, tc.want)
		}
	}
	parts := injectTurnParts(t, r, injectRequest{Conversation: conversation, Author: injectTestAuthor,
		Text: "and?", ReplyTo: plain.Root})
	want := lib.PushedReport{TaskID: plain.Root, Text: "a report of no alert run"}
	if got, found, err := lib.PushedReportOf(parts); err != nil || !found || got != want {
		t.Fatalf("pushedReport part = %+v found=%v err=%v, want %+v", got, found, err, want)
	}
}

// The door reads the key of the mark as it reads each key of a body, with
// no regard to letter case: a body that writes the key in capitals plants a
// marked report, and the answer has the mark.
func TestTheMarkOfAPlantIsReadInAnyLetterCase(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	armPlant(t, r)
	const conversation = "eval-plant-10"
	status, out := plant(t, r, conversation, []byte(`{"text":"report","ALERTRUN":true}`), injectTestToken)
	if status != http.StatusOK || !out.AlertRun {
		t.Fatalf("plant = %d %+v, want 200 and the mark in the answer", status, out)
	}
	want := keptReport{text: "report", incidentSource: lib.IncidentSourceAlert}
	if got, ok := r.g.planted.keptByRoot(injectKeyPrefix+conversation, out.Root); !ok || got != want {
		t.Fatalf("the plant kept under %s = %+v (%v), want %+v", out.Root, got, ok, want)
	}
}

// Only the JSON value true sets the mark. Each other value is a plant with
// no mark, as on a door from before the field, which ignores the key: the
// route refuses no body that it took before, and it takes no word of the
// caller as an incident source.
func TestAPlantWhoseMarkIsNotTrueIsAPlantWithNoMark(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	armPlant(t, r)
	const conversation = "eval-plant-9"
	for _, body := range []string{
		`{"text":"report","alertRun":"a2a-alert"}`,
		`{"text":"report","alertRun":"true"}`,
		`{"text":"report","alertRun":1}`,
		`{"text":"report","alertRun":null}`,
		`{"text":"report","alertRun":[true]}`,
		`{"text":"report","alertRun":{"alertRun":true}}`,
	} {
		status, out := plant(t, r, conversation, []byte(body), injectTestToken)
		if status != http.StatusOK || out.AlertRun {
			t.Errorf("plant with the body %s: status %d, mark %v, want 200 and no mark", body, status, out.AlertRun)
			continue
		}
		want := keptReport{text: "report"}
		if got, ok := r.g.planted.keptByRoot(injectKeyPrefix+conversation, out.Root); !ok || got != want {
			t.Errorf("plant with the body %s: kept %+v (%v), want %+v", body, got, ok, want)
		}
	}
}

// Planted reports have their own cache: a plant never touches the reports
// the notify route keeps, so plants on many conversations cannot evict a
// real chat thread's kept report, and a report the notify route keeps
// under a planted-shaped root is never attached as a planted one.
func TestPlantedReportsAreKeptApartFromRelayedOnes(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	armPlant(t, r)
	const thread = "slack:C0123/1700000000.000100"
	r.g.reports.put(thread, "", "", "a real thread's report")
	for i := range pushedReportsConversationsMax + 1 {
		if status, _ := plant(t, r, fmt.Sprintf("eval-flood-%d", i), plantBody(t, "r"), injectTestToken); status != http.StatusOK {
			t.Fatalf("plant %d: status %d", i, status)
		}
	}
	if got, _, ok := r.g.reports.latest(thread); !ok || got.text != "a real thread's report" {
		t.Fatalf("the thread's kept report = %q (%v) after the plants, want it kept", got, ok)
	}
	if _, _, ok := r.g.reports.latest(injectKeyPrefix + "eval-flood-1"); ok {
		t.Fatal("a plant was kept with the notify route's reports")
	}

	r.g.reports.put(injectKeyPrefix+"eval-plant-5", plantRootPrefix+"0123abcd", "", "kept by the notify route")
	parts := injectTurnParts(t, r, injectRequest{Conversation: "eval-plant-5", Author: injectTestAuthor,
		Text: "and?", ReplyTo: plantRootPrefix + "0123abcd"})
	if got, found, _ := lib.PushedReportOf(parts); found {
		t.Fatalf("a notify-kept report under a planted root was attached: %+v", got)
	}
}

// A door no one gave the gateway's report keeper refuses the plant with a
// 404 and keeps nothing: the keeper is handed over only where realMain arms
// the inject door, which is an eval install alone.
func TestADoorWithoutTheKeeperRefusesThePlant(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	status, _ := plant(t, r, "eval-plant-3", plantBody(t, "report"), injectTestToken)
	if status != http.StatusNotFound {
		t.Fatalf("status %d, want 404", status)
	}
	if _, _, ok := r.g.planted.latest(injectKeyPrefix + "eval-plant-3"); ok {
		t.Fatal("a refused plant kept a report")
	}
	if entries, _, _ := r.adapter.snapshot(injectKeyPrefix+"eval-plant-3", 0, ""); len(entries) != 0 {
		t.Fatalf("a refused plant wrote %d transcript entries", len(entries))
	}
}

// The plant is refused, and nothing kept, without the door's token, on any
// method but POST, with no text, with text past the cap a pushedReport part
// carries, or with a malformed body.
func TestThePlantRefusesWhatItCannotKeep(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	armPlant(t, r)
	for _, tc := range []struct {
		name   string
		method string
		body   []byte
		token  string
		want   int
	}{
		{"no token", http.MethodPost, plantBody(t, "report"), "", http.StatusUnauthorized},
		{"the wrong token", http.MethodPost, plantBody(t, "report"), "hunter2", http.StatusUnauthorized},
		{"a GET", http.MethodGet, nil, injectTestToken, http.StatusMethodNotAllowed},
		{"no text", http.MethodPost, plantBody(t, "  \n"), injectTestToken, http.StatusBadRequest},
		{"at the cap", http.MethodPost, plantBody(t, strings.Repeat("x", lib.PushedReportTextCap)), injectTestToken, http.StatusOK},
		{"past the cap", http.MethodPost, plantBody(t, strings.Repeat("x", lib.PushedReportTextCap+1)), injectTestToken, http.StatusBadRequest},
		{"a malformed body", http.MethodPost, []byte("{"), injectTestToken, http.StatusBadRequest},
	} {
		t.Run(tc.name, func(t *testing.T) {
			resp, err := r.do(t, tc.method, r.base+conversationsPath+"eval-plant-4"+plantReportSuffix, tc.body, tc.token)
			if err != nil {
				t.Fatal(err)
			}
			resp.Body.Close()
			if resp.StatusCode != tc.want {
				t.Fatalf("status %d, want %d", resp.StatusCode, tc.want)
			}
		})
	}
	if _, _, ok := r.g.planted.latest(injectKeyPrefix + "eval-plant-4"); !ok {
		t.Fatal("the plant at the cap was not kept")
	}
}

// The plant reaches inject conversations alone: a key naming another
// backend's conversation is refused by the door's key check, so a holder of
// the door's token cannot plant a report under a real chat thread.
func TestThePlantCannotReachAnotherBackendsConversation(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	armPlant(t, r)
	for _, key := range []string{"slack:C0123:1700000000.000100", "console:tab-1", "a2a:caller-1"} {
		status, _ := plant(t, r, key, plantBody(t, "report"), injectTestToken)
		if status != http.StatusBadRequest {
			t.Errorf("plant on %q: status %d, want 400", key, status)
		}
		if _, _, ok := r.g.planted.latest(key); ok {
			t.Errorf("a report was kept under %q", key)
		}
	}
}

// plantedTriageReport is a report in the triage persona's actionable shape,
// so a plant of it would be acted on under any source on the apply list.
const plantedTriageReport = "## What's wrong\n\nState at 09:12 UTC: web is OOMKilled at 64Mi.\n\n## What to do\n\n" +
	"- **Option A (Raise the memory limit):** set the limit to 128Mi.\n" +
	"- **Option B (Scale the deployment down):** set replicas to one.\n" +
	"- ✅ **Recommended: Option A** — it removes the cause.\n" +
	"- **To authorize:** reply **'apply'**, or name one with **'apply Option A'** / **'apply Option B'**.\n"

// A plant is never kept under a source an `apply` acts on
// (lib.IncidentApplySources) or under a2a-triage, which is held to that
// standard whether or not it is on the list yet, whatever its body asks
// for: the keeper sets the alert runs' source for the alertRun mark and no
// source otherwise, and the door takes no source word of the caller. A plant
// kept under a2a-triage would be an eval's report that an apply under it
// records and files, with no gate and no stored row behind it.
func TestAPlantIsNeverKeptUnderASourceAnApplyActsOn(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	armPlant(t, r)
	quoted, err := json.Marshal(plantedTriageReport)
	if err != nil {
		t.Fatal(err)
	}
	held := append([]string{lib.IncidentSourceTriage}, lib.IncidentApplySources()...)
	var bodies []string
	for _, mark := range []string{"", `,"alertRun":true`, `,"alertRun":false`} {
		bodies = append(bodies, `{"text":`+string(quoted)+mark+`}`)
		for _, source := range held {
			for _, field := range []string{"incidentSource", "source", "cardSource"} {
				bodies = append(bodies, `{"text":`+string(quoted)+mark+`,"`+field+`":"`+source+`"}`)
			}
		}
	}
	onList := func(source string) bool {
		for _, s := range held {
			if s == source {
				return true
			}
		}
		return false
	}
	for i, body := range bodies {
		conv := fmt.Sprintf("eval-plant-src-%d", i)
		status, out := plant(t, r, conv, []byte(body), injectTestToken)
		if status != http.StatusOK {
			t.Fatalf("plant %s = %d, want 200", body, status)
		}
		kept, _, ok := r.g.planted.latest(injectKeyPrefix + conv)
		if !ok {
			t.Fatalf("plant %s: nothing kept", body)
		}
		if kept.incidentSource != "" && kept.incidentSource != lib.IncidentSourceAlert {
			t.Fatalf("plant %s kept under %q, want the alert runs' source or none", body, kept.incidentSource)
		}
		if onList(kept.incidentSource) {
			t.Fatalf("plant %s kept under %q, a source an apply acts on", body, kept.incidentSource)
		}
		// What a turn under the plant's root carries (as
		// TestAPlantedReportIsNeverStoredAndDoesNotOutliveARestart reads it).
		got, _, found := r.g.relayedReport(&SessionRecord{Key: injectKeyPrefix + conv}, out.Root, false, "")
		if !found || got.Text != plantedTriageReport {
			t.Fatalf("plant %s: relayed %+v (%v), want the planted report", body, got, found)
		}
		if onList(got.Source()) || lib.IncidentOffersFix(got.Source(), got.Text) {
			t.Fatalf("plant %s carried under %q, a source an apply acts on", body, got.Source())
		}
	}
	// The keeper itself, with either mark.
	keeper := gatewayConversations{g: r.g}
	for _, alertRun := range []bool{false, true} {
		conv := injectKeyPrefix + fmt.Sprintf("eval-plant-keeper-%v", alertRun)
		keeper.KeepPlantedReport(conv, plantRootPrefix+"0a1b2c3d", plantedTriageReport, alertRun)
		kept, _, ok := r.g.planted.latest(conv)
		if !ok || onList(kept.incidentSource) {
			t.Fatalf("KeepPlantedReport(alertRun=%v) kept %+v (%v), want a source an apply does not act on", alertRun, kept, ok)
		}
	}
}
