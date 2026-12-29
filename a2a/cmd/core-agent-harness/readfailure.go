package main

import (
	"errors"
	"io/fs"
	"sync"

	"google.golang.org/adk/v2/agent"
	"google.golang.org/adk/v2/plugin"
	adktool "google.golang.org/adk/v2/tool"

	"github.com/go-steer/core-agent/v3/pkg/permissions"

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

// readFailurePluginName names the plugin that classifies a failed read_file.
const readFailurePluginName = "kube-agents-read-failure"

// readFileTool is core-agent's file-read built-in, the one tool whose
// failure the harness classifies (#9028).
const readFileTool = "read_file"

// readFailures holds each failed read_file call's error class, by the call's
// id, from the plugin that sees the tool's error until the mapper emits the
// call's result. ADK hands a plugin the tool's error before it words it for
// the model, so the class is read from the error's chain and never from its
// text.
type readFailures struct {
	mu      sync.Mutex
	classes map[string]string
}

func newReadFailures() *readFailures {
	return &readFailures{classes: map[string]string{}}
}

// record keeps the class of a failed read_file call. A call with no id has
// nothing to join its result by, and is skipped.
func (r *readFailures) record(callID, class string) {
	if r == nil || callID == "" {
		return
	}
	r.mu.Lock()
	r.classes[callID] = class
	r.mu.Unlock()
}

// take is a call's class, once: "" for a call with none.
func (r *readFailures) take(callID string) string {
	if r == nil {
		return ""
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	class := r.classes[callID]
	delete(r.classes, callID)
	return class
}

// refusalSentinels are the errors a read_file refusal wraps where it says so
// in a form errors.Is can test: core-agent's permission gate and the
// harness's own tool policy. The gate's scope and plan-mode denials class as
// other: core-agent v3.3.1 gives them sentinels (permissions.ErrOutsideScope,
// ErrPlanMode), and using them would reclassify a scope denial as refused,
// which is a change of its own, not part of a version bump.
var refusalSentinels = []error{
	fs.ErrPermission,
	errNotInGrant,
	permissions.ErrCredentialFile,
	permissions.ErrEscalationRefused,
	permissions.ErrNoPrompter,
	permissions.ErrPromptUndelivered,
	permissions.ErrPromptExpired,
}

// readErrorClass is the class of a read_file error.
func readErrorClass(err error) string {
	if errors.Is(err, fs.ErrNotExist) {
		return coreagentwire.ErrorClassMissing
	}
	for _, sentinel := range refusalSentinels {
		if errors.Is(err, sentinel) {
			return coreagentwire.ErrorClassRefused
		}
	}
	return coreagentwire.ErrorClassOther
}

// readFailurePlugin records the class of every read_file call that ends in
// an error, the tool policy's refusal included. It changes nothing: it
// returns no result and no error, so ADK keeps the call's own.
func readFailurePlugin(failures *readFailures) (*plugin.Plugin, error) {
	return plugin.New(plugin.Config{
		Name: readFailurePluginName,
		AfterToolCallback: func(ctx agent.Context, t adktool.Tool, _, _ map[string]any, err error) (map[string]any, error) {
			if err == nil || t == nil || t.Name() != readFileTool || ctx == nil {
				return nil, nil
			}
			failures.record(ctx.FunctionCallID(), readErrorClass(err))
			return nil, nil
		},
	})
}
