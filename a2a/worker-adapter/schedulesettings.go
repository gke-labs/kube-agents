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

// scheduleSettingsOf is the submission's scheduleSettings part, and whether it
// carries a readable one. A part that doesn't parse or breaks the bounds is
// treated as absent: no file is written, and the script fails visibly on the
// missing settings rather than reading them as empty.
func scheduleSettingsOf(origin *lib.Envelope) (lib.ScheduleSettings, bool, error) {
	var m lib.Message
	if err := json.Unmarshal(origin.Payload, &m); err != nil {
		return lib.ScheduleSettings{}, false, nil
	}
	s, ok, err := lib.ScheduleSettingsOf(m.Parts)
	if err != nil {
		return lib.ScheduleSettings{}, false, err
	}
	return s, ok, nil
}

// writeScheduleSettings writes the submission's scheduleSettings to a file in a
// fresh owner-only directory under root and returns sr with
// KA_SCHEDULE_SETTINGS_FILE naming it, and an end that removes it. It runs for
// every script run, a gateway-minted child included (a child takes no delegate
// directory). With no readable part it writes nothing and sr is unchanged, so
// the variable stays unset. The file is the object verbatim, mode 0600,
// created exclusively.
func writeScheduleSettings(root string, origin *lib.Envelope, sr *scriptRun) (*scriptRun, func() error, error) {
	noop := func() error { return nil }
	s, ok, err := scheduleSettingsOf(origin)
	if err != nil {
		// Logged by the caller by its kind only; the message names no value.
		return sr, noop, fmt.Errorf("the task's schedule settings: %w", err)
	}
	if !ok {
		return sr, noop, nil
	}
	// No scratch root to put it under: the task fails rather than the file
	// landing in the working directory.
	if root == "" || root == "." {
		return nil, nil, fmt.Errorf("the script's settings directory: no scratch root")
	}
	raw, err := json.Marshal(s)
	if err != nil {
		return nil, nil, err
	}
	dir, err := os.MkdirTemp(root, scheduleSettingsDirPattern)
	if err != nil {
		return nil, nil, fmt.Errorf("the script's settings directory: %w", err)
	}
	if err := os.Chmod(dir, scriptDelegateDirMode); err != nil { // #nosec G302 -- a directory needs its search bit; 0700 is owner-only
		_ = os.RemoveAll(dir)
		return nil, nil, err
	}
	path := filepath.Join(dir, scheduleSettingsFileName)
	f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, scriptDelegateFileMode) // #nosec G304 -- a fixed name in the directory just made
	if err != nil {
		_ = os.RemoveAll(dir)
		return nil, nil, err
	}
	_, werr := f.Write(raw)
	if cerr := f.Close(); werr == nil {
		werr = cerr
	}
	if werr != nil {
		_ = os.RemoveAll(dir)
		return nil, nil, werr
	}
	run := *sr
	run.env = append(slices.Clone(sr.env), lib.EnvScheduleSettingsFile+"="+path)
	var once sync.Once
	var endErr error
	end := func() error {
		once.Do(func() { endErr = os.RemoveAll(dir) })
		return endErr
	}
	return &run, end, nil
}
