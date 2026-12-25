package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"sync"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The gateway's own conversations store durable plants.
var _ DurableReportKeeper = gatewayConversations{}

// plantDurableBody is the body of a durable plant with source.
func plantDurableBody(t *testing.T, text, source string, alertRun bool) []byte {
	t.Helper()
	b, err := json.Marshal(plantReportRequest{Text: text, Durable: true, Source: source, AlertRun: plantMark(alertRun)})
	if err != nil {
		t.Fatal(err)
	}
	return b
}

// storedRow is the row at addr in the rig's bucket, or nil.
func storedRow(t *testing.T, r *injectRig, addr lib.ReportAddress) *lib.ReportRecord {
	t.Helper()
	rec, err := r.g.reg.GetReport(context.Background(), addr)
	if err != nil {
		t.Fatalf("GetReport(%+v): %v", addr, err)
	}
	return rec
}

// The door's prefix is lib's, its thread form is a thread whose stored
// address keeps the prefix, and every other inject key is as it was: one
// long conversation with no thread address. Each is still a door session,
// and the door still rebuilds it.
func TestAnInjectThreadKeyIsAThreadAndTheOtherInjectKeysAreUnchanged(t *testing.T) {
	t.Parallel()
	if injectKeyPrefix != lib.InjectKeyPrefix {
		t.Fatalf("the door's prefix %q is not lib's %q", injectKeyPrefix, lib.InjectKeyPrefix)
	}
	key, err := injectConversationKey("thread/t1")
	if err != nil || key != lib.InjectThreadKeyPrefix+"t1" {
		t.Fatalf("injectConversationKey(thread/t1) = %q %v", key, err)
	}
	addr, ok := lib.ReportThreadAddress(key)
	if !lib.ThreadKeyedConversation(key) || !ok || !strings.HasPrefix(addr.ChatID, injectKeyPrefix) {
		t.Fatalf("%q: thread %v, address %+v (%v), want a thread whose chat id keeps the prefix",
			key, lib.ThreadKeyedConversation(key), addr, ok)
	}
	if !isDoorSession(key) {
		t.Fatalf("%q is not a door session", key)
	}
	for _, raw := range []string{"eval-1", "inject:eval-1", "inject:dm/x", "thread", "threads/t1", "inject:thread/"} {
		key, err := injectConversationKey(raw)
		if err != nil {
			t.Fatalf("injectConversationKey(%q): %v", raw, err)
		}
		if lib.ThreadKeyedConversation(key) || lib.WholeConversationKey(key) {
			t.Errorf("%q now reads as a thread or a whole conversation", key)
		}
		if addr, ok := lib.ReportThreadAddress(key); ok {
			t.Errorf("%q now has a thread address %+v", key, addr)
		}
		if !isDoorSession(key) {
			t.Errorf("%q is no longer a door session", key)
		}
	}
}

// A durable plant on an inject thread is stored at the thread's address
// with the plant's source, read back by GetReport, and carried by the next
// turn that opens in the thread on the session route, a chat thread's
// stored-report path: memory holds nothing for the thread, so the part
// comes from the row. A turn naming the plant's root carries it with the
// same source.
func TestADurablePlantIsReadBackAndCarriedByTheNextOpeningTurnInItsThread(t *testing.T) {
	t.Parallel()
	spawn := &fakeSpawner{}
	r := startInjectRigSpawning(t, func(c *Config) { c.DefaultAddressee = RouteSession }, spawn)
	armPlant(t, r)
	const report = "triage report: np-quartz-7 is at 92%. Option A: resize the pool."
	status, out := plant(t, r, "thread/t1", plantDurableBody(t, report, lib.IncidentSourceKanbanTriage, false), injectTestToken)
	key := lib.InjectThreadKeyPrefix + "t1"
	if status != http.StatusOK || !out.Durable || out.Source != lib.IncidentSourceKanbanTriage || out.Conversation != key {
		t.Fatalf("plant = %d %+v, want a durable plant with its source", status, out)
	}
	addr, _ := lib.ReportThreadAddress(key)
	row := storedRow(t, r, addr)
	if row == nil || row.Text != report || row.Source != lib.ReportSourceInjectPlant ||
		row.CardSource != lib.IncidentSourceKanbanTriage || row.IncidentSource != "" ||
		row.ChatID != key || row.ThreadID != key || row.Conversation != key || row.Root != out.Root {
		t.Fatalf("stored row = %+v, want the plant at its thread's address", row)
	}
	if _, _, ok := r.g.reports.latest(key); ok {
		t.Fatal("the plant was kept in the relay's memory; the turn must read the row")
	}

	answer := r.inject(t, "thread/t1", injectTestAuthor, "should I apply it?")
	if !answer.Accepted || answer.TaskID == "" {
		t.Fatalf("the opening turn = %+v, want an accepted turn", answer)
	}
	waitFor(t, "the session spawn", func() bool { return len(spawn.calls()) == 1 })
	origin := r.awaitTask(t, spawn.calls()[0].Session)
	want := lib.PushedReport{Text: report, CardSource: lib.IncidentSourceKanbanTriage}
	if got, found, err := lib.PushedReportOf(messageParts(t, origin)); err != nil || !found || got != want {
		t.Fatalf("opening turn's pushedReport = %+v found=%v err=%v, want %+v", got, found, err, want)
	}
	if rec, _ := r.g.reg.Get(context.Background(), key); rec == nil || !rec.SessionRouted {
		t.Fatalf("the thread is not on the session route: %+v", rec)
	}

	got, _, ok := r.g.relayedReport(&SessionRecord{Key: key}, out.Root, false, "")
	if !ok || got != (lib.PushedReport{TaskID: out.Root, Text: report, CardSource: lib.IncidentSourceKanbanTriage}) {
		t.Fatalf("a turn under the plant's root = %+v %v, want it with its source", got, ok)
	}
}

// A door no one armed has no plant route: a durable plant is a 404 and no
// row is written.
func TestAnUnarmedDoorWritesNoDurablePlant(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	status, _ := plant(t, r, "thread/t2", plantDurableBody(t, "report", "", false), injectTestToken)
	if status != http.StatusNotFound {
		t.Fatalf("status %d, want 404", status)
	}
	addr, _ := lib.ReportThreadAddress(lib.InjectThreadKeyPrefix + "t2")
	if row := storedRow(t, r, addr); row != nil {
		t.Fatalf("an unarmed door stored %+v", row)
	}
}

// On an armed door, a durable plant aimed anywhere but an inject thread is
// refused and writes no row: a real chat thread's key or address in any
// spelling, an inject key that is one conversation, the thread form with no
// id. So is one with a source off the apply list, or a source beside the
// alert-run mark. None keeps a plant or writes a transcript entry.
func TestAnArmedDoorRefusesADurablePlantOffAnInjectThread(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	armPlant(t, r)
	real := []lib.ReportAddress{{ChatID: "C123", ThreadID: "1700000000.000100"}}
	for _, tc := range []struct {
		conversation string
		body         []byte
	}{
		{"C123:1700000000.000100", plantDurableBody(t, "report", "", false)},
		{"slack:C123/1700000000.000100", plantDurableBody(t, "report", "", false)},
		{"slack:C123:1700000000.000100", plantDurableBody(t, "report", "", false)},
		{"gchat:spaces/AAA/threads/BBB", plantDurableBody(t, "report", "", false)},
		{"eval-plain", plantDurableBody(t, "report", "", false)},
		{"inject:dm/x", plantDurableBody(t, "report", "", false)},
		{"thread/", plantDurableBody(t, "report", "", false)},
		{"thread/t3", plantDurableBody(t, "report", "an-unknown-source", false)},
		{"thread/t3", plantDurableBody(t, "report", lib.IncidentSourceAlert, false)},
		{"thread/t3", plantDurableBody(t, "report", lib.IncidentSourceKanbanTriage, true)},
	} {
		status, _ := plant(t, r, tc.conversation, tc.body, injectTestToken)
		if status != http.StatusBadRequest {
			t.Errorf("durable plant on %q (%s): status %d, want 400", tc.conversation, tc.body, status)
		}
		key, err := injectConversationKey(tc.conversation)
		if err != nil {
			continue
		}
		if _, _, ok := r.g.planted.latest(key); ok {
			t.Errorf("a refused plant on %q was kept", key)
		}
		if entries, _, _ := r.adapter.snapshot(key, 0, ""); len(entries) != 0 {
			t.Errorf("a refused plant on %q wrote %d transcript entries", key, len(entries))
		}
		if addr, ok := lib.ReportThreadAddress(key); ok {
			real = append(real, addr)
		}
	}
	for _, addr := range append(real,
		lib.ReportAddress{ChatID: "spaces/AAA", ThreadID: "spaces/AAA/threads/BBB"},
		lib.ReportAddress{ChatID: lib.InjectThreadKeyPrefix + "t3", ThreadID: lib.InjectThreadKeyPrefix + "t3"}) {
		if row := storedRow(t, r, addr); row != nil {
			t.Errorf("a refused plant stored %+v", row)
		}
	}
}

// recordingKeeper is a keeper that stores durable plants and records each
// call, so a test sees what the door let through to it.
type recordingKeeper struct {
	mu    sync.Mutex
	calls []string
}

func (k *recordingKeeper) KeepPlantedReport(string, string, string, bool) {}

func (k *recordingKeeper) KeepDurablePlantedReport(conversation, _, _, source string) error {
	k.mu.Lock()
	defer k.mu.Unlock()
	k.calls = append(k.calls, conversation+" "+source)
	return nil
}

// plainKeeper keeps plants in memory alone, as a keeper with no store.
type plainKeeper struct{}

func (plainKeeper) KeepPlantedReport(string, string, string, bool) {}

// The door's own check, apart from the store's: a durable plant reaches the
// keeper only on an inject thread, with a source from the apply list or the
// alert runs' for the mark; a keeper that stores nothing has no durable
// plant (404).
func TestTheDoorHandsTheKeeperOnlyADurablePlantOnAnInjectThread(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		key, source string
		alertRun    bool
		want        string
		status      int
	}{
		{lib.InjectThreadKeyPrefix + "t1", "", false, "", 0},
		{lib.InjectThreadKeyPrefix + "t1", lib.IncidentSourceKanbanTriage, false, lib.IncidentSourceKanbanTriage, 0},
		{lib.InjectThreadKeyPrefix + "t1", "", true, lib.IncidentSourceAlert, 0},
		{lib.InjectThreadKeyPrefix + "t1", lib.IncidentSourceKanbanTriage, true, "", http.StatusBadRequest},
		{lib.InjectThreadKeyPrefix + "t1", "other", false, "", http.StatusBadRequest},
		{lib.InjectThreadKeyPrefix, "", false, "", http.StatusBadRequest},
		{injectKeyPrefix + "eval-1", "", false, "", http.StatusBadRequest},
		{"slack:C123/1700000000.000100", "", false, "", http.StatusBadRequest},
		{"teams:19:chan@thread.tacv2;messageid=17", "", false, "", http.StatusBadRequest},
	} {
		source, status, refusal := durablePlantSource(tc.key, tc.source, tc.alertRun, &recordingKeeper{})
		if status != tc.status || (refusal == "") != (tc.status == 0) || source != tc.want {
			t.Errorf("durablePlantSource(%q, %q, %v) = %q %d %q, want %q %d", tc.key, tc.source, tc.alertRun,
				source, status, refusal, tc.want, tc.status)
		}
	}
	if _, status, _ := durablePlantSource(lib.InjectThreadKeyPrefix+"t1", "", false, plainKeeper{}); status != http.StatusNotFound {
		t.Errorf("a keeper with no store: status %d, want 404", status)
	}

	r := startInjectRig(t)
	keeper := &recordingKeeper{}
	r.adapter.SetReportKeeper(keeper)
	for _, conversation := range []string{"eval-plain", "inject:dm/x", "thread/"} {
		if status, _ := plant(t, r, conversation, plantDurableBody(t, "report", "", false), injectTestToken); status != http.StatusBadRequest {
			t.Errorf("durable plant on %q: status %d, want 400", conversation, status)
		}
	}
	if status, _ := plant(t, r, "thread/t4", plantDurableBody(t, "report", lib.IncidentSourceKanbanTriage, false), injectTestToken); status != http.StatusOK {
		t.Fatalf("durable plant on an inject thread: status %d", status)
	}
	keeper.mu.Lock()
	calls := keeper.calls
	keeper.mu.Unlock()
	if len(calls) != 1 || calls[0] != lib.InjectThreadKeyPrefix+"t4 "+lib.IncidentSourceKanbanTriage {
		t.Fatalf("the keeper got %q, want the inject thread's plant alone", calls)
	}
}

// The write the door calls refuses a row whose chat id, or whose
// conversation, lacks the door's prefix, whatever its caller checked: a
// real chat thread's key, given straight to the store, writes nothing.
func TestTheDurablePlantsWriteRefusesAnAddressOutsideTheDoor(t *testing.T) {
	t.Parallel()
	const thread = lib.InjectThreadKeyPrefix + "t5"
	for name, rec := range map[string]lib.ReportRecord{
		"a real chat id":      {Text: "r", ChatID: "C123", ThreadID: "1700000000.000100", Conversation: thread},
		"a real conversation": {Text: "r", ChatID: thread, ThreadID: thread, Conversation: "slack:C123/1700000000.000100"},
		"no chat id":          {Text: "r", Conversation: thread},
	} {
		store := &fakeReports{}
		if err := putInjectReport(context.Background(), store, &rec); !errors.Is(err, errReportNotInject) {
			t.Errorf("%s: err %v, want the refusal", name, err)
		}
		if len(store.rows) != 0 {
			t.Errorf("%s: wrote %+v", name, store.rows)
		}
	}

	store := &fakeReports{}
	p := &pushedReports{durable: store}
	for _, key := range []string{"slack:C123/1700000000.000100", "gchat:spaces/AAA/threads/BBB",
		"teams:19:chan@thread.tacv2;messageid=17", injectKeyPrefix + "eval-1", lib.InjectThreadKeyPrefix} {
		if err := p.storePlanted(key, plantRootPrefix+"0a", "r", ""); !errors.Is(err, errReportNotInject) {
			t.Errorf("storePlanted(%q): err %v, want the refusal", key, err)
		}
	}
	if len(store.rows) != 0 {
		t.Fatalf("refused plants wrote %+v", store.rows)
	}
	if err := (&pushedReports{}).storePlanted(thread, plantRootPrefix+"0a", "r", ""); !errors.Is(err, errReportNoStore) {
		t.Fatalf("no store: err %v", err)
	}
}

// A thread that missed its row before the plant reads the plant at once:
// the write drops the cached miss, as a relayed report's store does.
func TestADurablePlantDropsTheThreadsCachedMiss(t *testing.T) {
	t.Parallel()
	store := &fakeReports{}
	p := &pushedReports{durable: store}
	const thread = lib.InjectThreadKeyPrefix + "t6"
	if _, ok := p.current(thread); ok {
		t.Fatal("an empty bucket found a report")
	}
	if err := p.storePlanted(thread, plantRootPrefix+"0b", "the plant", lib.IncidentSourceKanbanTriage); err != nil {
		t.Fatal(err)
	}
	got, ok := p.current(thread)
	if !ok || got.text != "the plant" || got.incidentSource != lib.IncidentSourceKanbanTriage {
		t.Fatalf("after the plant: %+v %v, want the stored plant", got, ok)
	}
}
