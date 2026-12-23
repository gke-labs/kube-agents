package workeradapter

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

func stallWatchSettingsPart(t *testing.T, sw lib.StallWatchSettings) lib.Part {
	t.Helper()
	p, err := lib.ScheduleSettingsPart(lib.ScheduleSettings{V: lib.ScheduleSettingsVersion, Settings: lib.ScheduleSettingsSections{StallWatch: &sw}})
	if err != nil {
		t.Fatal(err)
	}
	return p
}

// A script run, a delegating parent and a gateway-minted child alike (a child
// takes no delegate directory), gets its task's settings as a 0600 file in a
// fresh 0700 directory, named by KA_SCHEDULE_SETTINGS_FILE, holding the
// object verbatim; the directory is gone when the task ends. With no part, or
// one that doesn't read, the variable is unset and no file is written, and the
// run still ends as the script does.
func TestAScriptRunGetsItsSettingsFileOnlyWhenItsTaskCarriesThem(t *testing.T) {
	min := int32(30)
	sw := lib.StallWatchSettings{ExcludeNamespaces: []string{"payments"}, Kinds: []string{"deployments"}, MinStallAgeMinutes: &min}
	bad := lib.Part{Kind: "data", Data: json.RawMessage(`{"scheduleSettings":{"v":2,"settings":{}}}`)}
	raw := func(body string) func(*testing.T) []lib.Part {
		return func(*testing.T) []lib.Part {
			return []lib.Part{{Kind: "data", Data: json.RawMessage(`{"scheduleSettings":` + body + `}`)}}
		}
	}
	for _, tc := range []struct {
		name  string
		child bool
		parts func(t *testing.T) []lib.Part
		want  string
	}{
		{name: "a delegating parent", parts: func(t *testing.T) []lib.Part { return []lib.Part{stallWatchSettingsPart(t, sw)} },
			want: `{"v":1,"settings":{"stallWatch":{"excludeNamespaces":["payments"],"kinds":["deployments"],"minStallAgeMinutes":30}}}`},
		{name: "a gateway-minted child", child: true, parts: func(t *testing.T) []lib.Part { return []lib.Part{stallWatchSettingsPart(t, sw)} },
			want: `{"v":1,"settings":{"stallWatch":{"excludeNamespaces":["payments"],"kinds":["deployments"],"minStallAgeMinutes":30}}}`},
		{name: "an install that set nothing", parts: func(t *testing.T) []lib.Part { return []lib.Part{stallWatchSettingsPart(t, lib.StallWatchSettings{})} },
			want: `{"v":1,"settings":{"stallWatch":{}}}`},
		{name: "a recap section that excludes nothing", parts: raw(`{"v":1,"settings":{"eodEventWatcherDailyReport":{"excludeNamespaces":[]}}}`),
			want: `{"v":1,"settings":{"eodEventWatcherDailyReport":{"excludeNamespaces":[]}}}`},
		{name: "a recap section that sets nothing", parts: raw(`{"v":1,"settings":{"eodEventWatcherDailyReport":{}}}`),
			want: `{"v":1,"settings":{"eodEventWatcherDailyReport":{}}}`},
		{name: "an unknown section and a bad recap section beside stallWatch",
			parts: raw(`{"v":1,"settings":{"leewayWatch":{"x":1},"stallWatch":{"kinds":["all"]},"eodEventWatcherDailyReport":{"excludeNamespaces":null}}}`),
			want:  `{"v":1,"settings":{"stallWatch":{"kinds":["all"]}}}`},
		{name: "no part", parts: func(*testing.T) []lib.Part { return nil }},
		{name: "a part that doesn't read", parts: func(*testing.T) []lib.Part { return []lib.Part{bad} }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := newScriptDelegateRig(t, fmt.Sprintf("ss%d", len(tc.name)))
			var authority json.RawMessage
			if tc.child {
				authority = authorityWithVia(t, r.c, r.taskID, r.addressee)
			}
			origin := r.submit(t, authority, tc.parts(t)...)
			sr := r.script(t, origin, `#!/bin/sh
printf '%s' "${KA_SCHEDULE_SETTINGS_FILE:-unset}" > '`+r.path("var")+`'
if [ -n "$KA_SCHEDULE_SETTINGS_FILE" ]; then
  stat -c '%a %F' "$(dirname "$KA_SCHEDULE_SETTINGS_FILE")" "$KA_SCHEDULE_SETTINGS_FILE" > '`+r.path("modes")+`'
  cat "$KA_SCHEDULE_SETTINGS_FILE" > '`+r.path("settings")+`'
fi
echo swept
`, 0o755, 30*time.Second)
			out := waitOutcome(t, r.run(context.Background(), sr, nil), 45*time.Second)
			if out.err != nil || out.res.State != lib.StateCompleted {
				t.Fatalf("run: state=%q err=%v", out.res.State, out.err)
			}
			v, err := os.ReadFile(r.path("var"))
			if err != nil {
				t.Fatal(err)
			}
			if tc.want == "" {
				if string(v) != "unset" {
					t.Fatalf("%s=%q, want it unset", lib.EnvScheduleSettingsFile, v)
				}
				for _, e := range r.rootEntries(t) {
					if strings.HasPrefix(e, scheduleSettingsDirPattern) {
						t.Fatalf("a settings directory %s was made with no settings to hold", e)
					}
				}
				return
			}
			path := string(v)
			dir := filepath.Dir(path)
			if filepath.Dir(dir) != r.root || !strings.HasPrefix(filepath.Base(dir), scheduleSettingsDirPattern) {
				t.Errorf("settings file %s, want it in a fresh directory under %s", path, r.root)
			}
			modes, err := os.ReadFile(r.path("modes"))
			if err != nil {
				t.Fatal(err)
			}
			if want := "700 directory\n600 regular file\n"; string(modes) != want {
				t.Errorf("modes %q, want %q", modes, want)
			}
			got, err := os.ReadFile(r.path("settings"))
			if err != nil {
				t.Fatal(err)
			}
			if string(got) != tc.want {
				t.Errorf("the file holds %s, want %s", got, tc.want)
			}
			if _, err := os.Stat(dir); !os.IsNotExist(err) {
				t.Errorf("the settings directory %s outlived the task: %v", dir, err)
			}
		})
	}
}

// writeScheduleSettings refuses to reuse a path: the file is created
// exclusively in a directory made for it, and its end removes the directory
// once however often it is called.
func TestWriteScheduleSettingsMakesAFreshDirectoryAndEndsOnce(t *testing.T) {
	root := t.TempDir()
	payload, err := json.Marshal(lib.Message{Role: "user", Parts: []lib.Part{stallWatchSettingsPart(t, lib.StallWatchSettings{})}})
	if err != nil {
		t.Fatal(err)
	}
	origin := &lib.Envelope{Payload: payload}
	base := &scriptRun{name: "s", env: []string{"PATH=/bin"}}
	a, _, endA, err := writeScheduleSettings(root, origin, base)
	if err != nil {
		t.Fatal(err)
	}
	b, _, endB, err := writeScheduleSettings(root, origin, base)
	if err != nil {
		t.Fatal(err)
	}
	if len(base.env) != 1 {
		t.Fatalf("the caller's scriptRun was changed: %v", base.env)
	}
	pa, pb := a.env[len(a.env)-1], b.env[len(b.env)-1]
	if pa == pb || !strings.HasPrefix(pa, lib.EnvScheduleSettingsFile+"=") {
		t.Fatalf("two runs share %q / %q", pa, pb)
	}
	dir := filepath.Dir(strings.TrimPrefix(pa, lib.EnvScheduleSettingsFile+"="))
	if err := endA(); err != nil || endA() != nil {
		t.Fatalf("end: %v", err)
	}
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Fatalf("%s left behind", dir)
	}
	_ = endB()
}

// A settings file that can't be written fails the task before the script
// runs, naming why; it never runs the script without the settings it was
// given, which it would then misread as skew. With no scratch root at all the
// write is refused rather than landing in the working directory.
func TestAScriptRunWhoseSettingsCantBeWrittenFailsBeforeTheScriptRuns(t *testing.T) {
	r := newScriptDelegateRig(t, "ssfail")
	r.cfg.ScriptDelegateRoot = filepath.Join(r.root, "missing", "root")
	origin := r.submit(t, authorityWithVia(t, r.c, r.taskID, r.addressee), stallWatchSettingsPart(t, lib.StallWatchSettings{}))
	sr := r.script(t, origin, "#!/bin/sh\ntouch '"+r.path("ran")+"'\n", 0o755, 30*time.Second)
	out := waitOutcome(t, r.run(context.Background(), sr, nil), 45*time.Second)
	if out.res.State != lib.StateFailed {
		t.Fatalf("state %q, want failed", out.res.State)
	}
	if _, err := os.Stat(r.path("ran")); !os.IsNotExist(err) {
		t.Fatalf("the script ran without its settings file: %v", err)
	}

	payload, err := json.Marshal(lib.Message{Role: "user", Parts: []lib.Part{stallWatchSettingsPart(t, lib.StallWatchSettings{})}})
	if err != nil {
		t.Fatal(err)
	}
	wd := t.TempDir()
	t.Chdir(wd)
	for _, root := range []string{"", "."} {
		if _, _, _, err := writeScheduleSettings(root, &lib.Envelope{Payload: payload}, &scriptRun{}); err == nil {
			t.Fatalf("root %q: the write was not refused", root)
		}
	}
	if entries, _ := os.ReadDir(wd); len(entries) != 0 {
		t.Fatalf("the working directory holds %v", entries)
	}
}

// writeScheduleSettings writes the sections that read and names the known
// ones it dropped, for the caller to log; a section it doesn't know is left
// out without a name.
func TestWriteScheduleSettingsNamesTheSectionsItDropped(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name, body, want string
		dropped          []string
	}{
		{name: "a bad recap section", body: `{"v":1,"settings":{"stallWatch":{},"eodEventWatcherDailyReport":{"excludeNamespaces":["Bad"]}}}`,
			want: `{"v":1,"settings":{"stallWatch":{}}}`, dropped: []string{"eodEventWatcherDailyReport"}},
		{name: "a bad stallWatch", body: `{"v":1,"settings":{"stallWatch":{"kinds":["secrets"]},"eodEventWatcherDailyReport":{"excludeNamespaces":["payments"]}}}`,
			want: `{"v":1,"settings":{"eodEventWatcherDailyReport":{"excludeNamespaces":["payments"]}}}`, dropped: []string{"stallWatch"}},
		{name: "an unknown section", body: `{"v":1,"settings":{"leewayWatch":{},"stallWatch":{}}}`, want: `{"v":1,"settings":{"stallWatch":{}}}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			payload, err := json.Marshal(lib.Message{Role: "user", Parts: []lib.Part{{Kind: "data", Data: json.RawMessage(`{"scheduleSettings":` + tc.body + `}`)}}})
			if err != nil {
				t.Fatal(err)
			}
			run, dropped, end, err := writeScheduleSettings(t.TempDir(), &lib.Envelope{Payload: payload}, &scriptRun{})
			if err != nil {
				t.Fatal(err)
			}
			defer func() { _ = end() }()
			if fmt.Sprint(dropped) != fmt.Sprint(tc.dropped) || len(dropped) != len(tc.dropped) {
				t.Fatalf("dropped %v, want %v", dropped, tc.dropped)
			}
			got, err := os.ReadFile(strings.TrimPrefix(run.env[len(run.env)-1], lib.EnvScheduleSettingsFile+"="))
			if err != nil {
				t.Fatal(err)
			}
			if string(got) != tc.want {
				t.Fatalf("the file holds %s, want %s", got, tc.want)
			}
		})
	}
}
