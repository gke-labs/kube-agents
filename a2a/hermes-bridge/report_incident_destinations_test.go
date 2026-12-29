package hermesbridge

import (
	"bytes"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// destinationsBridge is incidentBridge reading the schedule destinations
// table at the path it returns, which holds table when table is not "". Its
// log lines land in the returned buffer.
func destinationsBridge(t *testing.T, kv *incidentKV, table string) (*Bridge, string, *bytes.Buffer) {
	t.Helper()
	b := incidentBridge(t, kv)
	path := filepath.Join(t.TempDir(), lib.ScheduleDestinationsFileName)
	if table != "" {
		writeDestinations(t, path, table)
	}
	logs := &bytes.Buffer{}
	b.cfg.IncidentDestinationsFile = path
	b.cfg.Logger = slog.New(slog.NewTextHandler(logs, nil))
	return b, path, logs
}

func writeDestinations(t *testing.T, path, table string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(table), 0o600); err != nil {
		t.Fatal(err)
	}
}

func slackKeep(channel string) lib.IncidentKeep {
	return lib.IncidentKeep{Platform: lib.NotifyPlatformSlack, ChatID: channel, ThreadID: "1763100000.000100", Report: "x"}
}

func gchatKeep(space string) lib.IncidentKeep {
	return lib.IncidentKeep{Platform: lib.NotifyPlatformGchat, ChatID: space, ThreadID: space + "/threads/t1", Report: "x"}
}

// TestAnIncidentInAChannelTheTableNamesIsKept: a thread in a channel the
// schedule destinations table names for the request's platform is stored as
// a home-channel thread is, under the address a reply there reads; the home
// channels are served as before.
func TestAnIncidentInAChannelTheTableNamesIsKept(t *testing.T) {
	t.Parallel()
	kv := &incidentKV{}
	b, _, _ := destinationsBridge(t, kv, `{
		"compliance-audit": {"slack": "C0DEST", "googleChat": "spaces/DEST"},
		"stall-watch": {"slack": "G0PRIVATE"}
	}`)
	for name, keep := range map[string]lib.IncidentKeep{
		"a slack destination":          slackKeep("C0DEST"),
		"another schedule's":           slackKeep("G0PRIVATE"),
		"a google chat destination":    gchatKeep("spaces/DEST"),
		"the slack home, as before":    slackKeep("C0HOME"),
		"the gchat home, as before":    gchatKeep("spaces/HOME"),
		"a channel-qualified slack ts": {Platform: lib.NotifyPlatformSlack, ChatID: "C0DEST", ThreadID: "C0DEST/1763100000.000200", Report: "x"},
	} {
		if err := b.keepIncident(keepRequest(t, keep)); err != nil {
			t.Errorf("%s: refused: %v", name, err)
		}
	}
	rows := map[string]bool{}
	for _, w := range kv.writes() {
		rows[w["chat_id"].(string)+"|"+w["thread_id"].(string)] = true
	}
	for _, want := range []string{"C0DEST|1763100000.000100", "spaces/DEST|spaces/DEST/threads/t1"} {
		if !rows[want] {
			t.Errorf("no row %s; stored %v", want, rows)
		}
	}
}

// TestAChannelTheTableDoesNotNameForThePlatformIsRefused: the table widens
// the served channels by exactly the values under the request's platform
// key. A channel under another platform's key, a channel no entry names, a
// schedule's name, and any channel on a platform with no case are refused,
// and nothing is stored.
func TestAChannelTheTableDoesNotNameForThePlatformIsRefused(t *testing.T) {
	t.Parallel()
	kv := &incidentKV{}
	b, _, _ := destinationsBridge(t, kv, `{
		"compliance-audit": {"slack": "C0DEST", "googleChat": "spaces/DEST", "teams": "19:abc@thread.tacv2"},
		"C0NAME": {"googleChat": "C0CROSSED", "slack": "spaces/CROSSED"}
	}`)
	for name, keep := range map[string]lib.IncidentKeep{
		"a channel no entry names":             slackKeep("C0OTHER"),
		"a space no entry names":               gchatKeep("spaces/OTHER"),
		"a slack id under the google chat key": slackKeep("C0CROSSED"),
		"a space under the slack key":          gchatKeep("spaces/CROSSED"),
		"a schedule's name":                    slackKeep("C0NAME"),
		"a teams destination":                  {Platform: lib.NotifyPlatformTeams, ChatID: "19:abc@thread.tacv2", ThreadID: "1", Report: "x"},
		"the table's key as the platform":      {Platform: "googleChat", ChatID: "spaces/DEST", ThreadID: "spaces/DEST/threads/t1", Report: "x"},
	} {
		if err := b.keepIncident(keepRequest(t, keep)); err == nil {
			t.Errorf("%s: kept", name)
		}
	}
	// The address check refuses a Teams request before the table is read, so
	// ask the table directly too.
	if b.hostsIncidentChat(lib.NotifyPlatformTeams, "19:abc@thread.tacv2") {
		t.Error("a teams destination is served; the route has no Teams case")
	}
	if got := kv.writes(); len(got) != 0 {
		t.Fatalf("stored %v", got)
	}
}

// TestADestinationThatFailsItsShapeCheckIsAbsent: a value the home-channel
// shape check for its platform refuses names no channel, though the request
// names the same string, and the refusal is logged with the schedule; the
// table's other values still stand.
func TestADestinationThatFailsItsShapeCheckIsAbsent(t *testing.T) {
	t.Parallel()
	kv := &incidentKV{}
	b, _, logs := destinationsBridge(t, kv, `{
		"dm-audit": {"slack": "D0DIRECT", "googleChat": "spaces/DEST/threads/t1"},
		"lower-audit": {"slack": "c0lower", "googleChat": "spaces/GOOD"},
		"blank-audit": {"slack": ""}
	}`)
	for name, keep := range map[string]lib.IncidentKeep{
		"a direct message id": slackKeep("D0DIRECT"),
		"a lower-case id":     slackKeep("c0lower"),
	} {
		if err := b.keepIncident(keepRequest(t, keep)); err == nil {
			t.Errorf("%s: kept", name)
		}
	}
	for _, want := range []string{"dm-audit", "lower-audit", "blank-audit"} {
		if !strings.Contains(logs.String(), want) {
			t.Errorf("the log does not name %s:\n%s", want, logs)
		}
	}
	// A nested name is not a space: the address check refuses that request
	// before the table is read, so ask the table directly.
	logs.Reset()
	if b.hostsIncidentChat(lib.NotifyPlatformGchat, "spaces/DEST/threads/t1") {
		t.Error("a thread name under the googleChat key was taken as a space")
	}
	if !strings.Contains(logs.String(), "dm-audit") {
		t.Errorf("the log does not name dm-audit's googleChat value:\n%s", logs)
	}
	if got := kv.writes(); len(got) != 0 {
		t.Fatalf("stored %v", got)
	}
	if err := b.keepIncident(keepRequest(t, gchatKeep("spaces/GOOD"))); err != nil {
		t.Errorf("a well-formed value beside a malformed one was refused: %v", err)
	}
}

// TestATableThatIsMissingOrDoesNotParseReadsAsEmpty: with no table file, or
// one that is not the document, no destination is served and the reason is
// logged; the home channels are still served.
func TestATableThatIsMissingOrDoesNotParseReadsAsEmpty(t *testing.T) {
	t.Parallel()
	for name, table := range map[string]string{
		"missing":             "",
		"not json":            `{"compliance-audit": {"slack": "C0DEST"`,
		"an array":            `[{"name": "compliance-audit", "slack": "C0DEST"}]`,
		"a channel list":      `{"compliance-audit": {"slack": ["C0DEST"]}}`,
		"a flat document":     `{"compliance-audit": "C0DEST"}`,
		"two documents":       `{"compliance-audit": {"slack": "C0DEST"}} {}`,
		"over the size limit": `{"compliance-audit": {"slack": "C0DEST"}}` + strings.Repeat(" ", lib.ScheduleDestinationsMaxBytes),
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			kv := &incidentKV{}
			b, path, logs := destinationsBridge(t, kv, table)
			if err := b.keepIncident(keepRequest(t, slackKeep("C0DEST"))); err == nil {
				t.Error("kept in a channel only an unreadable table names")
			}
			if !strings.Contains(logs.String(), path) {
				t.Errorf("the log does not name the table file:\n%s", logs)
			}
			if err := b.keepIncident(keepRequest(t, slackKeep("C0HOME"))); err != nil {
				t.Errorf("the home channel was refused: %v", err)
			}
			if got := kv.writes(); len(got) != 1 || got[0]["chat_id"] != "C0HOME" {
				t.Errorf("stored %v, want the home write alone", got)
			}
		})
	}
}

// TestAnEmptyOrUnnamedTableServesNoDestination: the document the operator
// renders today, a null document, and a bridge told of no table file serve
// the home channels alone.
func TestAnEmptyOrUnnamedTableServesNoDestination(t *testing.T) {
	t.Parallel()
	for name, table := range map[string]string{"empty": `{}`, "null": `null`, "an entry with no platform": `{"compliance-audit": {}}`} {
		kv := &incidentKV{}
		b, _, _ := destinationsBridge(t, kv, table)
		if err := b.keepIncident(keepRequest(t, slackKeep("C0DEST"))); err == nil {
			t.Errorf("%s: kept", name)
		}
		if err := b.keepIncident(keepRequest(t, slackKeep("C0HOME"))); err != nil {
			t.Errorf("%s: the home channel was refused: %v", name, err)
		}
	}
	kv := &incidentKV{}
	b, path, logs := destinationsBridge(t, kv, `{"compliance-audit": {"slack": "C0DEST"}}`)
	b.cfg.IncidentDestinationsFile = ""
	if err := b.keepIncident(keepRequest(t, slackKeep("C0DEST"))); err == nil {
		t.Error("kept with no table file configured")
	}
	if strings.Contains(logs.String(), path) {
		t.Errorf("a bridge with no table file logged a read:\n%s", logs)
	}
}

// TestTheTableIsReadOnEachRequest: an entry added, changed or removed takes
// effect on the next request, with no restart, and a table that breaks and
// is repaired is served again.
func TestTheTableIsReadOnEachRequest(t *testing.T) {
	t.Parallel()
	kv := &incidentKV{}
	b, path, _ := destinationsBridge(t, kv, `{}`)
	kept := func(channel string) bool { return b.keepIncident(keepRequest(t, slackKeep(channel))) == nil }
	if kept("C0DEST") {
		t.Fatal("kept before the table names the channel")
	}
	writeDestinations(t, path, `{"compliance-audit": {"slack": "C0DEST"}}`)
	if !kept("C0DEST") {
		t.Fatal("refused after the table named the channel")
	}
	writeDestinations(t, path, `{"compliance-audit": {"slack": "C0MOVED"}}`)
	if kept("C0DEST") || !kept("C0MOVED") {
		t.Fatal("a changed destination was not followed")
	}
	writeDestinations(t, path, `not a table`)
	if kept("C0MOVED") {
		t.Fatal("kept from a table that no longer parses")
	}
	writeDestinations(t, path, `{"compliance-audit": {"slack": "C0MOVED"}}`)
	if !kept("C0MOVED") {
		t.Fatal("refused after the table was repaired")
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if kept("C0MOVED") {
		t.Fatal("kept after the table file was removed")
	}
}

// TestTheHomeChannelNeedsNoTable: a home-channel write is answered without
// the table being opened, so an unreadable table is not logged for it.
func TestTheHomeChannelNeedsNoTable(t *testing.T) {
	t.Parallel()
	kv := &incidentKV{}
	b, _, logs := destinationsBridge(t, kv, "")
	for _, keep := range []lib.IncidentKeep{slackKeep("C0HOME"), gchatKeep("spaces/HOME")} {
		if err := b.keepIncident(keepRequest(t, keep)); err != nil {
			t.Fatalf("home write refused: %v", err)
		}
	}
	if logs.Len() != 0 {
		t.Errorf("a home write logged:\n%s", logs)
	}
}

// operatorDestinationsSource is where the operator declares the directory it
// mounts the table at in the bridge's container and the table's one key.
const operatorDestinationsSource = "../../k8s-operator/internal/controller/platformagent_schedule_destinations.go"

// TestTheDefaultTableFileIsWhereTheOperatorMountsIt: the operator is another
// module, so nothing compiles the two paths together. The daemon reads
// DefaultIncidentDestinationsFile; the operator's source must declare that
// directory and that file name.
func TestTheDefaultTableFileIsWhereTheOperatorMountsIt(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile(operatorDestinationsSource)
	if err != nil {
		t.Fatal(err)
	}
	dir, file := filepath.Split(DefaultIncidentDestinationsFile)
	if file != lib.ScheduleDestinationsFileName {
		t.Fatalf("the default table file is %q, not lib.ScheduleDestinationsFileName %q", file, lib.ScheduleDestinationsFileName)
	}
	for _, want := range []string{`"` + strings.TrimSuffix(dir, "/") + `"`, `"` + file + `"`} {
		if !strings.Contains(string(raw), want) {
			t.Errorf("%s declares no %s; the bridge would read a file the operator does not mount", operatorDestinationsSource, want)
		}
	}
}
