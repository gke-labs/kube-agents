package workeradapter

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"sync"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	// scheduleSettingsDirPattern names a script run's per-task settings
	// directory under the same root as the delegate directory.
	scheduleSettingsDirPattern = "script-settings-"
	scheduleSettingsFileName   = "schedule-settings.json"
)

// scheduleSettingsOf is the submission's scheduleSettings part, the known
// sections it dropped, and whether it carries a readable one. A part that
// doesn't parse, or breaks the version or the byte bound, is treated as
// absent: no file is written, and the script fails visibly on the missing
// settings rather than reading them as empty. A known section that doesn't
// read is dropped alone and named, and one this build doesn't know is
// ignored, so neither is written.
func scheduleSettingsOf(origin *lib.Envelope) (lib.ScheduleSettings, []string, bool, error) {
	var m lib.Message
	if err := json.Unmarshal(origin.Payload, &m); err != nil {
		return lib.ScheduleSettings{}, nil, false, nil
	}
	s, dropped, ok, err := lib.ScheduleSettingsOf(m.Parts)
	if err != nil {
		return lib.ScheduleSettings{}, nil, false, err
	}
	return s, dropped, ok, nil
}

// writeScheduleSettings writes the submission's scheduleSettings to a file in a
// fresh owner-only directory under root and returns sr with
// KA_SCHEDULE_SETTINGS_FILE naming it, and an end that removes it. It runs for
// every script run, a gateway-minted child included (a child takes no delegate
// directory). With no readable part it writes nothing and sr is unchanged, so
// the variable stays unset. The file is the part's object as read, mode 0600,
// created exclusively: the sections that read, re-encoded. dropped names each
// known section left out, for the caller to log by name.
func writeScheduleSettings(root string, origin *lib.Envelope, sr *scriptRun) (*scriptRun, []string, func() error, error) {
	noop := func() error { return nil }
	s, dropped, ok, err := scheduleSettingsOf(origin)
	if err != nil {
		// Logged by the caller by its kind only; the message names no value.
		return sr, nil, noop, fmt.Errorf("the task's schedule settings: %w", err)
	}
	if !ok {
		return sr, nil, noop, nil
	}
	// No scratch root to put it under: the task fails rather than the file
	// landing in the working directory.
	if root == "" || root == "." {
		return nil, dropped, nil, fmt.Errorf("the script's settings directory: no scratch root")
	}
	raw, err := json.Marshal(s)
	if err != nil {
		return nil, dropped, nil, err
	}
	dir, err := os.MkdirTemp(root, scheduleSettingsDirPattern)
	if err != nil {
		return nil, dropped, nil, fmt.Errorf("the script's settings directory: %w", err)
	}
	if err := os.Chmod(dir, scriptDelegateDirMode); err != nil { // #nosec G302 -- a directory needs its search bit; 0700 is owner-only
		_ = os.RemoveAll(dir)
		return nil, dropped, nil, err
	}
	path := filepath.Join(dir, scheduleSettingsFileName)
	f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, scriptDelegateFileMode) // #nosec G304 -- a fixed name in the directory just made
	if err != nil {
		_ = os.RemoveAll(dir)
		return nil, dropped, nil, err
	}
	_, werr := f.Write(raw)
	if cerr := f.Close(); werr == nil {
		werr = cerr
	}
	if werr != nil {
		_ = os.RemoveAll(dir)
		return nil, dropped, nil, werr
	}
	run := *sr
	run.env = append(slices.Clone(sr.env), lib.EnvScheduleSettingsFile+"="+path)
	var once sync.Once
	var endErr error
	end := func() error {
		once.Do(func() { endErr = os.RemoveAll(dir) })
		return endErr
	}
	return &run, dropped, end, nil
}
