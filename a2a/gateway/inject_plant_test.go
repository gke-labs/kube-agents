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
