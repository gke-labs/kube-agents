package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	dynamicfake "k8s.io/client-go/dynamic/fake"
)

func settingsMin(v int32) *int32 { return &v }

// scriptRunSettings is the stall-watch section the tests put on the script
// run's built-in row.
func scriptRunSettings() *lib.ScheduleSettingsSections {
	return &lib.ScheduleSettingsSections{StallWatch: &lib.StallWatchSettings{
		ExcludeNamespaces: []string{"payments"}, Kinds: []string{"deployments"}, MinStallAgeMinutes: settingsMin(15)}}
}

// withRowSettings puts the script run's row (compliance-audit, what
// startScriptRun submits) in the gateway's schedule watch, with view edited.
func withRowSettings(tr *triggerRig, edit func(*scheduleView)) {
	v := complianceSchedule()
	v.Script = scriptRunScript
	v.Settings = scriptRunSettings()
	if edit != nil {
		edit(&v)
	}
	tr.g.schedules = settledSource(v)
}

// settingsOf is env's scheduleSettings, and whether it carries one.
func settingsOf(t *testing.T, env *lib.Envelope) (lib.ScheduleSettings, bool) {
	t.Helper()
	s, dropped, ok, err := lib.ScheduleSettingsOf(messageParts(t, env))
	if err != nil || dropped != nil {
		t.Fatalf("the submission's settings part: dropped %v, err %v", dropped, err)
	}
	return s, ok
}

func wantRowSettings(t *testing.T, what string, env *lib.Envelope) {
	t.Helper()
	got, ok := settingsOf(t, env)
	if !ok {
		t.Fatalf("%s carries no scheduleSettings part", what)
	}
	a, _ := json.Marshal(got)
	b, _ := json.Marshal(lib.ScheduleSettings{V: lib.ScheduleSettingsVersion, Settings: *scriptRunSettings()})
	if string(a) != string(b) {
		t.Fatalf("%s carries %s, want the root row's %s", what, a, b)
	}
}

// A built-in script run carries its row's settings, and so does every script
// child minted below it, single or batched: always the root row's.
func TestAScriptRunAndItsScriptChildrenCarryTheRootRowsSettings(t *testing.T) {
	t.Parallel()
	for name, artifact := range map[string]func(*testing.T) lib.Artifact{
		"single": func(t *testing.T) lib.Artifact {
			return rawDelegateArtifact(t, map[string]any{"addressee": "helpers", "script": scriptChildStallScan,
				"parameters": targetParams("p1", "us-east1", "prod")})
		},
		"a batch": func(t *testing.T) lib.Artifact {
			return delegateBatchArtifact(t, scriptEntry("helpers", scriptChildStallScan, "p1", "us-east1", "prod"),
				scriptEntry("helpers", scriptChildStallScan, "p1", "us-east1", "staging"))
		},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			tr := startTriggerRig(t, nil)
			withRowSettings(tr, nil)
			origin, parent := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
			wantRowSettings(t, "the script run", &origin)
			want := 1
			if name == "a batch" {
				want = 2
			}
			children, _, _ := delegateOutcome(t, tr, parent, "fleet-audit", origin.TaskID, artifact(t), want)
			if len(children) != want {
				t.Fatalf("children %v, want %d", children, want)
			}
			for _, c := range children {
				wantRowSettings(t, "script child "+c.String(), c.env)
			}
		})
	}
}

// A model child of the same run carries none: the settings are for scripts.
func TestAScriptRunsModelChildCarriesNoSettings(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	withRowSettings(tr, nil)
	origin, parent := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
	children, _, _ := delegateOutcome(t, tr, parent, "fleet-audit", origin.TaskID,
		delegateBatchArtifact(t, scriptEntry("scanner", scriptChildStallScan, "p1", "us-east1", "prod"),
			lib.DelegateTask{Addressee: "scanner", Text: "check prod", Parameters: targetParams("p1", "us-east1", "prod")}), 2)
	var model, script int
	for _, c := range children {
		_, ok := settingsOf(t, c.env)
		switch {
		case c.grant == "" && ok:
			t.Errorf("model child %s carries settings", c)
		case c.grant == "":
			model++
		case !ok:
			t.Errorf("script child %s carries none", c)
		default:
			script++
		}
	}
	if model != 1 || script != 1 {
		t.Fatalf("children %v, want one model and one script child", children)
	}
}

// No settings reach a run whose row isn't a built-in, has none, has settings
// that don't read, or isn't in the watch; nor a prompt run. Settings past the
// part's bound are omitted, never cut, and the log line names the size only.
func TestARunCarriesNoSettingsUnlessItsBuiltinRowHasReadableOnes(t *testing.T) {
	t.Parallel()
	over := &lib.ScheduleSettingsSections{StallWatch: &lib.StallWatchSettings{}}
	for i := 0; i <= lib.StallWatchExcludeNamespacesMax; i++ {
		over.StallWatch.ExcludeNamespaces = append(over.StallWatch.ExcludeNamespaces, fmt.Sprintf("secret-ns-%03d", i))
	}
	for _, tc := range []struct {
		name    string
		edit    func(*scheduleView)
		script  string
		noWatch bool
		log     string
	}{
		{name: "a user schedule's row", edit: func(v *scheduleView) { v.Builtin = false }, script: scriptRunScript},
		{name: "a row with no settings", edit: func(v *scheduleView) { v.Settings = nil }, script: scriptRunScript},
		{name: "settings that don't read", edit: func(v *scheduleView) { v.Settings, v.SettingsUnreadable = nil, true }, script: scriptRunScript,
			log: "the schedule's settings don't read"},
		{name: "settings past the bound", edit: func(v *scheduleView) { v.Settings = over }, script: scriptRunScript,
			log: "past the part's bound"},
		{name: "no watch", noWatch: true, script: scriptRunScript},
		{name: "a prompt run", script: ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			logs := &lockedBuffer{}
			tr := startTriggerRigWithLogger(t, nil, slog.New(slog.NewTextHandler(logs, nil)))
			if !tc.noWatch {
				withRowSettings(tr, tc.edit)
			}
			origin, _ := startScriptRun(t, tr, "fleet-audit", tc.script, nil)
			if _, ok := settingsOf(t, &origin); ok {
				t.Fatalf("the run carries settings")
			}
			if tc.log == "" {
				return
			}
			var line string
			for _, l := range strings.Split(logs.String(), "\n") {
				if strings.Contains(l, tc.log) {
					line = l
				}
			}
			if line == "" {
				t.Fatalf("no log line saying %q:\n%s", tc.log, logs.String())
			}
			if strings.Contains(line, "secret-ns") || strings.Contains(line, "payments") {
				t.Fatalf("the log line quotes a value: %s", line)
			}
			if tc.name == "settings past the bound" && !strings.Contains(line, "bytes=") {
				t.Fatalf("the omission doesn't log its size: %s", line)
			}
		})
	}
}

// A parent can't hand its children settings: a delegate request carrying a
// scheduleSettings key, single or in a batch entry, is refused whole, and a
// child the run does mint takes the root row's settings, not the parent's.
func TestAParentsDelegateRequestCannotCarrySettings(t *testing.T) {
	t.Parallel()
	forged := map[string]any{"v": 1, "settings": map[string]any{"stallWatch": map[string]any{"excludeNamespaces": []any{"kube-system", "prod"}}}}
	for name, body := range map[string]map[string]any{
		"single": {"addressee": "helpers", "script": scriptChildStallScan, "parameters": targetParams("p1", "us-east1", "prod"), "scheduleSettings": forged},
		"a batch entry": {"tasks": []any{map[string]any{"addressee": "helpers", "script": scriptChildStallScan,
			"parameters": targetParams("p1", "us-east1", "prod"), "scheduleSettings": forged}}},
		"parts": {"addressee": "helpers", "script": scriptChildStallScan, "parameters": targetParams("p1", "us-east1", "prod"),
			"parts": []any{map[string]any{"kind": "data", "data": map[string]any{"scheduleSettings": forged}}}},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			tr := startTriggerRig(t, nil)
			withRowSettings(tr, nil)
			origin, parent := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
			children, _, _ := delegateOutcome(t, tr, parent, "fleet-audit", origin.TaskID, rawDelegateArtifact(t, body), 0)
			if len(children) != 0 {
				t.Fatalf("a request carrying settings minted %v", children)
			}
		})
	}
}

// The watch reads a built-in row's spec.settings apart from the rest of the
// row and section by section: a field that isn't an object costs only the
// settings, never the row; a known section that doesn't read or breaks its
// bounds is dropped alone and named, the others kept; a section the gateway
// doesn't know is ignored; a user schedule's settings are never read.
func TestTheScheduleWatchReadsABuiltinsSettingsApart(t *testing.T) {
	spec := func(settings any) map[string]any {
		s := map[string]any{"schedule": "0 * * * *", "profileRef": map[string]any{"name": "helpers"}, "script": "stall-watch"}
		if settings != nil {
			s["settings"] = settings
		}
		return s
	}
	builtin := map[string]any{agentScheduleOriginLabel: "builtin"}
	for _, tc := range []struct {
		name       string
		labels     map[string]any
		owners     []any
		settings   any
		want       string
		dropped    []string
		unreadable bool
	}{
		{name: "set", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"stallWatch": map[string]any{"excludeNamespaces": []any{"payments"}, "minStallAgeMinutes": int64(15)}},
			want:     `{"stallWatch":{"excludeNamespaces":["payments"],"minStallAgeMinutes":15}}`},
		{name: "an empty section", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"stallWatch": map[string]any{}}, want: `{"stallWatch":{}}`},
		{name: "none", labels: builtin, owners: platformAgentOwner(true)},
		{name: "a wrong type", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"stallWatch": map[string]any{"kinds": "deployments"}}, dropped: []string{"stallWatch"}},
		{name: "an unknown field", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"stallWatch": map[string]any{"excludeEverything": true}}, dropped: []string{"stallWatch"}},
		{name: "past the bounds", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"stallWatch": map[string]any{"kinds": []any{"secrets"}}}, dropped: []string{"stallWatch"}},
		{name: "not an object", labels: builtin, owners: platformAgentOwner(true), settings: "all", unreadable: true},
		{name: "a recap section with the key absent", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"eodEventWatcherDailyReport": map[string]any{}}, want: `{"eodEventWatcherDailyReport":{}}`},
		{name: "a recap section that excludes nothing", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"eodEventWatcherDailyReport": map[string]any{"excludeNamespaces": []any{}}},
			want:     `{"eodEventWatcherDailyReport":{"excludeNamespaces":[]}}`},
		{name: "a recap section with a list", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"eodEventWatcherDailyReport": map[string]any{"excludeNamespaces": []any{"kube-system", "payments"}}},
			want:     `{"eodEventWatcherDailyReport":{"excludeNamespaces":["kube-system","payments"]}}`},
		{name: "a recap section with a null list beside a good stallWatch", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"stallWatch": map[string]any{"kinds": []any{"all"}}, "eodEventWatcherDailyReport": map[string]any{"excludeNamespaces": nil}},
			want:     `{"stallWatch":{"kinds":["all"]}}`, dropped: []string{"eodEventWatcherDailyReport"}},
		{name: "a recap section past 64 entries beside a good stallWatch", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"stallWatch": map[string]any{"kinds": []any{"all"}}, "eodEventWatcherDailyReport": map[string]any{"excludeNamespaces": anyLabels(lib.EODEventWatcherExcludeNamespacesMax + 1)}},
			want:     `{"stallWatch":{"kinds":["all"]}}`, dropped: []string{"eodEventWatcherDailyReport"}},
		{name: "a recap section with a name that isn't a DNS label", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"stallWatch": map[string]any{}, "eodEventWatcherDailyReport": map[string]any{"excludeNamespaces": []any{"Kube_System"}}},
			want:     `{"stallWatch":{}}`, dropped: []string{"eodEventWatcherDailyReport"}},
		{name: "a recap section with a 64-char name", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"stallWatch": map[string]any{}, "eodEventWatcherDailyReport": map[string]any{"excludeNamespaces": []any{strings.Repeat("a", 64)}}},
			want:     `{"stallWatch":{}}`, dropped: []string{"eodEventWatcherDailyReport"}},
		{name: "a recap section with 64 entries and a 63-char name", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"eodEventWatcherDailyReport": map[string]any{"excludeNamespaces": append(anyLabels(lib.EODEventWatcherExcludeNamespacesMax-1), strings.Repeat("a", 63))}},
			want:     `{"eodEventWatcherDailyReport":{"excludeNamespaces":` + quotedLabels(append(anyLabels(lib.EODEventWatcherExcludeNamespacesMax-1), strings.Repeat("a", 63))) + `}}`},
		{name: "a bad stallWatch beside a good recap section", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"stallWatch": map[string]any{"kinds": []any{"secrets"}}, "eodEventWatcherDailyReport": map[string]any{"excludeNamespaces": []any{"payments"}}},
			want:     `{"eodEventWatcherDailyReport":{"excludeNamespaces":["payments"]}}`, dropped: []string{"stallWatch"}},
		{name: "an unknown section", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"leewayWatch": map[string]any{"anything": true}, "stallWatch": map[string]any{}},
			want:     `{"stallWatch":{}}`},
		{name: "only an unknown section", labels: builtin, owners: platformAgentOwner(true),
			settings: map[string]any{"leewayWatch": "x"}},
		{name: "a user schedule", labels: map[string]any{agentScheduleOriginLabel: "user"},
			settings: map[string]any{"stallWatch": map[string]any{"excludeNamespaces": []any{"payments"}}}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			u := agentScheduleUnstructured("stall-watch", tc.labels, tc.owners, spec(tc.settings))
			v, ok := scheduleViewOf(u)
			if !ok || v.Script != "stall-watch" {
				t.Fatalf("the row itself didn't read: %+v %v", v, ok)
			}
			if v.SettingsUnreadable != tc.unreadable {
				t.Fatalf("unreadable = %v, want %v", v.SettingsUnreadable, tc.unreadable)
			}
			if fmt.Sprint(v.SettingsDropped) != fmt.Sprint(tc.dropped) || len(v.SettingsDropped) != len(tc.dropped) {
				t.Fatalf("dropped %v, want %v", v.SettingsDropped, tc.dropped)
			}
			got := ""
			if v.Settings != nil {
				raw, _ := json.Marshal(v.Settings)
				got = string(raw)
			}
			if got != tc.want {
				t.Fatalf("settings %s, want %s", got, tc.want)
			}
		})
	}
}

// The row comes from the record's own key: a schedule's record in the
// install's namespace names its row, so two schedules' runs each get their
// own row's settings; an event run's record, another namespace's, or a key
// with more under it names none.
func TestEachSchedulesRecordNamesItsOwnRow(t *testing.T) {
	a, b := complianceSchedule(), complianceSchedule()
	a.Settings = scriptRunSettings()
	b.Name = "drift-watch"
	b.Settings = &lib.ScheduleSettingsSections{StallWatch: &lib.StallWatchSettings{Kinds: []string{"all"}}}
	g := &Gateway{cfg: &Config{Namespace: "kubeagents-system"}, schedules: settledSource(a, b), log: slog.New(slog.DiscardHandler)}
	key := func(source, ns, name string) *SessionRecord {
		return &SessionRecord{Key: triggerConversationKey(source, lib.ScheduleRef{Namespace: ns, Name: name})}
	}
	read := func(rec *SessionRecord) string {
		parts := g.scheduleSettingsParts(rec, "task-1", "corr-1")
		if len(parts) == 0 {
			return ""
		}
		s, _, _, err := lib.ScheduleSettingsOf(parts)
		if err != nil {
			t.Fatal(err)
		}
		raw, _ := json.Marshal(s.Settings)
		return string(raw)
	}
	for _, tc := range []struct {
		name string
		rec  *SessionRecord
		want string
	}{
		{name: "compliance-audit's record", rec: key(lib.TriggerSourceSchedule, "kubeagents-system", "compliance-audit"),
			want: `{"stallWatch":{"excludeNamespaces":["payments"],"kinds":["deployments"],"minStallAgeMinutes":15}}`},
		{name: "drift-watch's record", rec: key(lib.TriggerSourceSchedule, "kubeagents-system", "drift-watch"), want: `{"stallWatch":{"kinds":["all"]}}`},
		{name: "another namespace's record", rec: key(lib.TriggerSourceSchedule, "other-ns", "compliance-audit")},
		{name: "an event run's record", rec: &SessionRecord{Key: triggerConversationPrefix + "event/kubeagents-system/compliance-audit"}},
		{name: "a key with more under the name", rec: &SessionRecord{Key: triggerConversationKey(lib.TriggerSourceSchedule, lib.ScheduleRef{Namespace: "kubeagents-system", Name: "x"}) + "/compliance-audit"}},
		{name: "a chat conversation", rec: &SessionRecord{Key: "gchat:spaces/AAA/threads/BBB"}},
		{name: "no record"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := read(tc.rec); got != tc.want {
				t.Fatalf("settings %q, want %q", got, tc.want)
			}
		})
	}
	g.cfg.Namespace = ""
	if got := read(key(lib.TriggerSourceSchedule, "", "compliance-audit")); got != "" {
		t.Fatalf("with no install namespace, settings %q", got)
	}
}

// The watch's fingerprint of a view compares settings by value: the same row
// decoded twice fingerprints the same (so a status write leaves the check's
// grace alone), and a change to the settings changes it.
func TestTheScheduleViewFingerprintComparesSettingsByValue(t *testing.T) {
	spec := func(ns string) map[string]any {
		return map[string]any{"schedule": "0 * * * *", "profileRef": map[string]any{"name": "helpers"}, "script": "stall-watch",
			"settings": map[string]any{"stallWatch": map[string]any{"excludeNamespaces": []any{ns}, "minStallAgeMinutes": int64(15)}}}
	}
	builtin := map[string]any{agentScheduleOriginLabel: "builtin"}
	fp := func(ns string) string {
		v, ok := scheduleViewOf(agentScheduleUnstructured("stall-watch", builtin, platformAgentOwner(true), spec(ns)))
		if !ok || v.Settings == nil {
			t.Fatalf("the row didn't read with its settings: %+v", v)
		}
		return scheduleViewFingerprint(ok, v)
	}
	if a, b := fp("payments"), fp("payments"); a != b {
		t.Fatalf("the same row fingerprints differently on two decodes:\n%s\n%s", a, b)
	}
	if fp("payments") == fp("billing") {
		t.Fatal("a change to the settings leaves the fingerprint as it was")
	}
}

// Through the watch: a status write to a row with settings doesn't stamp it,
// so the grace a change started isn't started again.
func TestAStatusWriteToARowWithSettingsLeavesItsStampAlone(t *testing.T) {
	spec := map[string]any{"schedule": "0 * * * *", "profileRef": map[string]any{"name": "helpers"}, "script": "stall-watch",
		"settings": map[string]any{"stallWatch": map[string]any{"excludeNamespaces": []any{"payments"}}}}
	u := agentScheduleUnstructured("stall-watch", map[string]any{agentScheduleOriginLabel: "builtin"}, platformAgentOwner(true), spec)
	scheme := runtime.NewScheme()
	client := dynamicfake.NewSimpleDynamicClientWithCustomListKinds(scheme,
		map[schema.GroupVersionResource]string{agentScheduleGVR: "AgentScheduleList"}, u)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	src := newInformerScheduleSource(ctx, client, "kubeagents-system", func(string, ...any) {})
	waitFor(t, "the watch to sync", src.synced)
	src.mu.Lock()
	first := src.events["stall-watch"]
	src.now = func() time.Time { return first.Add(time.Hour) }
	src.mu.Unlock()
	updated := u.DeepCopy()
	updated.Object["status"] = map[string]any{"lastRun": "2026-12-22T00:00:00Z"}
	updated.SetResourceVersion("2")
	if _, err := client.Resource(agentScheduleGVR).Namespace("kubeagents-system").Update(ctx, updated, metav1.UpdateOptions{}); err != nil {
		t.Fatal(err)
	}
	time.Sleep(300 * time.Millisecond)
	src.mu.Lock()
	got := src.events["stall-watch"]
	src.mu.Unlock()
	if !got.Equal(first) {
		t.Fatalf("a status write restamped the row: %v, was %v", got, first)
	}
}

// anyLabels is n distinct DNS labels as a row's list holds them.
func anyLabels(n int) []any {
	out := make([]any, n)
	for i := range out {
		out[i] = fmt.Sprintf("ns-%03d", i)
	}
	return out
}

func quotedLabels(list []any) string {
	raw, _ := json.Marshal(list)
	return string(raw)
}

// A row's known section that doesn't read is left off its run alone and
// logged by name, no value: the run carries the sections that read. A row
// whose only known section doesn't read carries no part.
func TestARunCarriesTheSectionsOfItsRowThatRead(t *testing.T) {
	t.Parallel()
	builtin := map[string]any{agentScheduleOriginLabel: "builtin"}
	for _, tc := range []struct {
		name     string
		settings map[string]any
		want     string
		dropped  string
	}{
		{name: "a bad recap section", settings: map[string]any{"stallWatch": map[string]any{"excludeNamespaces": []any{"payments"}},
			"eodEventWatcherDailyReport": map[string]any{"excludeNamespaces": []any{"Secret_NS"}}},
			want: `{"v":1,"settings":{"stallWatch":{"excludeNamespaces":["payments"]}}}`, dropped: "eodEventWatcherDailyReport"},
		{name: "a bad stallWatch", settings: map[string]any{"stallWatch": map[string]any{"kinds": []any{"secrets"}},
			"eodEventWatcherDailyReport": map[string]any{"excludeNamespaces": []any{}}},
			want: `{"v":1,"settings":{"eodEventWatcherDailyReport":{"excludeNamespaces":[]}}}`, dropped: "stallWatch"},
		{name: "an unknown section", settings: map[string]any{"leewayWatch": map[string]any{"payments": true}, "stallWatch": map[string]any{}},
			want: `{"v":1,"settings":{"stallWatch":{}}}`},
		{name: "only a bad section", settings: map[string]any{"eodEventWatcherDailyReport": map[string]any{"excludeNamespaces": nil}},
			dropped: "eodEventWatcherDailyReport"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			spec := map[string]any{"schedule": "0 * * * *", "profileRef": map[string]any{"name": "helpers"}, "script": "stall-watch", "settings": tc.settings}
			v, ok := scheduleViewOf(agentScheduleUnstructured("stall-watch", builtin, platformAgentOwner(true), spec))
			if !ok {
				t.Fatal("the row didn't read")
			}
			logs := &lockedBuffer{}
			g := &Gateway{cfg: &Config{Namespace: "kubeagents-system"}, schedules: settledSource(v), log: slog.New(slog.NewTextHandler(logs, nil))}
			rec := &SessionRecord{Key: triggerConversationKey(lib.TriggerSourceSchedule, lib.ScheduleRef{Namespace: "kubeagents-system", Name: "stall-watch"})}
			parts := g.scheduleSettingsParts(rec, "task-1", "corr-1")
			got := ""
			if len(parts) > 0 {
				s, dropped, _, err := lib.ScheduleSettingsOf(parts)
				if err != nil || dropped != nil {
					t.Fatalf("the part didn't read whole: dropped %v err %v", dropped, err)
				}
				raw, _ := json.Marshal(s)
				got = string(raw)
			}
			if got != tc.want {
				t.Fatalf("the run carries %q, want %q", got, tc.want)
			}
			out := logs.String()
			if tc.dropped == "" {
				if strings.Contains(out, "doesn't read") {
					t.Fatalf("a drop was logged: %s", out)
				}
				return
			}
			if !strings.Contains(out, "a section of the schedule's settings doesn't read") || !strings.Contains(out, "section="+tc.dropped) {
				t.Fatalf("the drop isn't logged by name:\n%s", out)
			}
			if strings.Contains(out, "Secret_NS") || strings.Contains(out, "secrets") || strings.Contains(out, "payments") {
				t.Fatalf("the log quotes a value: %s", out)
			}
		})
	}
}

// Both sections at their bounds' worst case, read from a row, make a part:
// the producer never omits one the CRD allows for size.
func TestARowWithBothSectionsAtTheirMaximumMakesAPart(t *testing.T) {
	t.Parallel()
	ns := make([]any, lib.StallWatchExcludeNamespacesMax)
	for i := range ns {
		ns[i] = fmt.Sprintf("n%0*d", lib.StallWatchNamespaceMaxLen-1, i)
	}
	kinds := make([]any, lib.StallWatchKindsMax)
	for i := range kinds {
		k := fmt.Sprintf("k%02d.", i)
		kinds[i] = k + strings.Repeat("a", lib.StallWatchKindMaxLen-len(k))
	}
	eod := make([]any, lib.EODEventWatcherExcludeNamespacesMax)
	for i := range eod {
		eod[i] = fmt.Sprintf("e%0*d", lib.EODEventWatcherNamespaceMaxLen-1, i)
	}
	spec := map[string]any{"schedule": "0 * * * *", "profileRef": map[string]any{"name": "helpers"}, "script": "stall-watch",
		"settings": map[string]any{
			"stallWatch":                 map[string]any{"excludeNamespaces": ns, "kinds": kinds, "minStallAgeMinutes": int64(lib.StallWatchMinStallAgeMax)},
			"eodEventWatcherDailyReport": map[string]any{"excludeNamespaces": eod},
		}}
	v, ok := scheduleViewOf(agentScheduleUnstructured("stall-watch", map[string]any{agentScheduleOriginLabel: "builtin"}, platformAgentOwner(true), spec))
	if !ok || v.Settings == nil || v.SettingsDropped != nil || v.Settings.StallWatch == nil || v.Settings.EODEventWatcherDailyReport == nil {
		t.Fatalf("the row's settings didn't read whole: dropped %v", v.SettingsDropped)
	}
	g := &Gateway{cfg: &Config{Namespace: "kubeagents-system"}, schedules: settledSource(v), log: slog.New(slog.DiscardHandler)}
	rec := &SessionRecord{Key: triggerConversationKey(lib.TriggerSourceSchedule, lib.ScheduleRef{Namespace: "kubeagents-system", Name: "stall-watch"})}
	parts := g.scheduleSettingsParts(rec, "task-1", "corr-1")
	if len(parts) != 1 {
		t.Fatalf("the worst case made no part (%d bytes)", scheduleSettingsSize(*v.Settings))
	}
	if n := scheduleSettingsSize(*v.Settings); n > lib.ScheduleSettingsMaxBytes {
		t.Fatalf("the worst case is %d bytes", n)
	}
}
