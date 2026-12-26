package capability

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"slices"
	"strings"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Trigger is the unattended trigger a grant binds (#4685): Name is
// "schedule/<name>" or a bare source, Origin is "builtin" or "migrated"
// (#9880: schedule/<name>, no stream or script; a user's schedule runs at its
// creator's tier with no trigger), and
// Stream is the report stream the grant binds, which can only be the
// schedule's own name, empty when it binds none. The
// same shape travels in the envelope's authority block (TriggerFromAuthority)
// and in the task credential the dispatcher signs (taskcred.Trigger).
type Trigger struct {
	Name   string `json:"name"`
	Origin string `json:"origin"`
	Stream string `json:"stream,omitempty"`
	// Script, on a built-in schedule's run, names the profile script the run
	// executes (#5622): a label, never a path, and only on a schedule's
	// trigger. The gateway writes it from the submission's trigger.script;
	// the dispatcher's profile allowlist (#5953) resolves it to a path
	// against the profile's spec.scripts. Bound in the grant, so the whole-trigger equality the
	// verifier requires covers it. Empty on every other trigger.
	Script string `json:"script,omitempty"`
}

func (t *Trigger) validate() error {
	return lib.ValidateTrigger(t.Name, t.Origin, t.Stream, t.Script)
}

// equal reports whether t and o name the same trigger, nil equal only to nil.
func (t *Trigger) equal(o *Trigger) bool {
	if t == nil || o == nil {
		return t == nil && o == nil
	}
	return *t == *o
}

// The authority block's key for the claimed trigger, and the trigger's own keys.
const authorityTriggerKey = "trigger"

var triggerKeys = []string{"name", "origin", "stream", "script"}

// TriggerFromAuthority pulls the trigger a submission claims out of an
// envelope's authority block. The gateway writes it there on a trigger's
// submission and nowhere else (a2a/gateway/trigger_ingress.go, Track 2 of #4685);
// it is a claim, not authority, until the verifier finds it equal to the
// grant's (profile.run). nil when the block names none: the block absent or
// null, or its trigger absent or null.
//
// It reads the block strictly, the way taskcred reads a credential: no key
// twice and no key that equals "trigger" (or one of the trigger's own keys)
// only under case folding, at either level, and no null inside the trigger.
// encoding/json would accept each of those, matching keys case-insensitively
// and letting the last duplicate win, so another reader of the same block
// could see a different trigger from the one the dispatcher checked. Anything
// malformed is an error, never read as none.
func TriggerFromAuthority(raw json.RawMessage) (*Trigger, error) {
	if len(raw) == 0 {
		return nil, nil
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	tok, err := dec.Token()
	if err != nil {
		return nil, fmt.Errorf("authority block is not a JSON object")
	}
	// A null block is what every producer but the gateway's ingress sends
	// (lib.WithAuthority), and RefFromAuthority reads it as no capability:
	// it names no trigger either, so admission refuses it for the missing
	// capability rather than as a malformed trigger.
	if tok == nil {
		if _, err := dec.Token(); err != io.EOF {
			return nil, fmt.Errorf("authority block: trailing data")
		}
		return nil, nil
	}
	if tok != json.Delim('{') {
		return nil, fmt.Errorf("authority block is not a JSON object")
	}
	var found *Trigger
	seen := false
	for dec.More() {
		kt, err := dec.Token()
		if err != nil {
			return nil, fmt.Errorf("authority block: %w", err)
		}
		key, _ := kt.(string)
		if key != authorityTriggerKey {
			if strings.EqualFold(key, authorityTriggerKey) {
				return nil, fmt.Errorf("authority block carries %q, %q in another case", key, authorityTriggerKey)
			}
			var skip json.RawMessage
			if err := dec.Decode(&skip); err != nil {
				return nil, fmt.Errorf("authority block: %w", err)
			}
			continue
		}
		if seen {
			return nil, fmt.Errorf("authority block carries %q twice", authorityTriggerKey)
		}
		seen = true
		if found, err = readTrigger(dec); err != nil {
			return nil, fmt.Errorf("authority trigger: %w", err)
		}
	}
	if _, err := dec.Token(); err != nil {
		return nil, fmt.Errorf("authority block: %w", err)
	}
	if _, err := dec.Token(); err != io.EOF {
		return nil, fmt.Errorf("authority block: trailing data")
	}
	return found, nil
}

// readTrigger reads the trigger value at dec: nil for null, else an object of
// exactly the trigger's keys, each once, each a string, in a valid shape.
func readTrigger(dec *json.Decoder) (*Trigger, error) {
	tok, err := dec.Token()
	if err != nil {
		return nil, err
	}
	if tok == nil {
		return nil, nil
	}
	if tok != json.Delim('{') {
		return nil, fmt.Errorf("not a JSON object")
	}
	values := map[string]string{}
	for dec.More() {
		kt, err := dec.Token()
		if err != nil {
			return nil, err
		}
		key, _ := kt.(string)
		if !slices.Contains(triggerKeys, key) {
			for _, k := range triggerKeys {
				if strings.EqualFold(key, k) {
					return nil, fmt.Errorf("key %q is %q in another case", key, k)
				}
			}
			return nil, fmt.Errorf("unknown key %q", key)
		}
		if _, dup := values[key]; dup {
			return nil, fmt.Errorf("key %q appears twice", key)
		}
		vt, err := dec.Token()
		if err != nil {
			return nil, err
		}
		v, ok := vt.(string)
		if !ok {
			return nil, fmt.Errorf("key %q is not a string", key)
		}
		values[key] = v
	}
	if _, err := dec.Token(); err != nil {
		return nil, err
	}
	t := &Trigger{Name: values["name"], Origin: values["origin"], Stream: values["stream"], Script: values["script"]}
	if err := t.validate(); err != nil {
		return nil, err
	}
	return t, nil
}

// The authority block's key for the claimed run claims (#4685, Track 7): one
// object, so the claims never meet a key the gateway already writes there
// (its top-level requester is the ingress's AuthorityRequester, another
// shape). Inside it the claims take the keys the grant's Entry spells them
// with, and each object claim has its own keys.
const (
	authorityRunClaimsKey    = "runClaims"
	authorityRequesterKey    = "requester"
	authorityInteractiveKey  = "interactive"
	authorityScheduledRunKey = "scheduledRun"
)

var (
	runClaimKeys     = []string{authorityRequesterKey, authorityInteractiveKey, authorityScheduledRunKey}
	requesterKeys    = []string{"backend", "subject"}
	scheduledRunKeys = []string{"origin", "schedule"}
)

// RunClaimsFromAuthority pulls the run claims a submission claims out of an
// envelope's authority block: the runClaims object beside trigger, holding
// requester, interactive and scheduledRun. The gateway is the one writer
// (piece 2b of Track 7); like the trigger they are claims, not authority,
// until the verifier finds each equal to the grant's (profile.run). The zero
// RunClaims when the block names none: the block absent or null, runClaims
// absent or null, or every claim in it absent; a requester or scheduledRun of
// null names none, as a null trigger does. Every other top-level key, the
// gateway's own requester included, is skipped.
//
// It reads the block as strictly as TriggerFromAuthority: no key twice and
// no key that equals runClaims, one of its claims, or a claim's own keys only
// under case folding, at any level; no null inside a claim; interactive a JSON
// boolean and nothing else; no key in runClaims but its three claims; each
// claim in its shape. Anything malformed is an error, never read as none, so
// a block another reader would see differently never reaches the verifier,
// let alone a credential.
func RunClaimsFromAuthority(raw json.RawMessage) (RunClaims, error) {
	if len(raw) == 0 {
		return RunClaims{}, nil
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	tok, err := dec.Token()
	if err != nil {
		return RunClaims{}, fmt.Errorf("authority block is not a JSON object")
	}
	if tok == nil {
		if _, err := dec.Token(); err != io.EOF {
			return RunClaims{}, fmt.Errorf("authority block: trailing data")
		}
		return RunClaims{}, nil
	}
	if tok != json.Delim('{') {
		return RunClaims{}, fmt.Errorf("authority block is not a JSON object")
	}
	var rc RunClaims
	seen := false
	for dec.More() {
		kt, err := dec.Token()
		if err != nil {
			return RunClaims{}, fmt.Errorf("authority block: %w", err)
		}
		key, _ := kt.(string)
		if key != authorityRunClaimsKey {
			if strings.EqualFold(key, authorityRunClaimsKey) {
				return RunClaims{}, fmt.Errorf("authority block carries %q, %q in another case", key, authorityRunClaimsKey)
			}
			var skip json.RawMessage
			if err := dec.Decode(&skip); err != nil {
				return RunClaims{}, fmt.Errorf("authority block: %w", err)
			}
			continue
		}
		if seen {
			return RunClaims{}, fmt.Errorf("authority block carries %q twice", key)
		}
		seen = true
		if rc, err = readRunClaims(dec); err != nil {
			return RunClaims{}, err
		}
	}
	if _, err := dec.Token(); err != nil {
		return RunClaims{}, fmt.Errorf("authority block: %w", err)
	}
	if _, err := dec.Token(); err != io.EOF {
		return RunClaims{}, fmt.Errorf("authority block: trailing data")
	}
	return rc, nil
}

// readRunClaims reads the runClaims value at dec: the zero RunClaims for
// null, else an object whose keys are among its three claims, each once.
func readRunClaims(dec *json.Decoder) (RunClaims, error) {
	tok, err := dec.Token()
	if err != nil {
		return RunClaims{}, fmt.Errorf("authority runClaims: %w", err)
	}
	if tok == nil {
		return RunClaims{}, nil
	}
	if tok != json.Delim('{') {
		return RunClaims{}, fmt.Errorf("authority runClaims is not a JSON object")
	}
	var rc RunClaims
	seen := map[string]bool{}
	for dec.More() {
		kt, err := dec.Token()
		if err != nil {
			return RunClaims{}, fmt.Errorf("authority runClaims: %w", err)
		}
		key, _ := kt.(string)
		if !slices.Contains(runClaimKeys, key) {
			for _, k := range runClaimKeys {
				if strings.EqualFold(key, k) {
					return RunClaims{}, fmt.Errorf("authority runClaims carries %q, %q in another case", key, k)
				}
			}
			return RunClaims{}, fmt.Errorf("authority runClaims: unknown key %q", key)
		}
		if seen[key] {
			return RunClaims{}, fmt.Errorf("authority runClaims carries %q twice", key)
		}
		seen[key] = true
		switch key {
		case authorityRequesterKey:
			v, err := readClaimObject(dec, requesterKeys)
			if err != nil {
				return RunClaims{}, fmt.Errorf("authority requester: %w", err)
			}
			if v != nil {
				r := &Requester{Backend: v["backend"], Subject: v["subject"]}
				if err := r.validate(); err != nil {
					return RunClaims{}, fmt.Errorf("authority requester: %w", err)
				}
				rc.Requester = r
			}
		case authorityScheduledRunKey:
			v, err := readClaimObject(dec, scheduledRunKeys)
			if err != nil {
				return RunClaims{}, fmt.Errorf("authority scheduledRun: %w", err)
			}
			if v != nil {
				s := &ScheduledRun{Origin: v["origin"], Schedule: v["schedule"]}
				if err := s.validate(); err != nil {
					return RunClaims{}, fmt.Errorf("authority scheduledRun: %w", err)
				}
				rc.ScheduledRun = s
			}
		case authorityInteractiveKey:
			vt, err := dec.Token()
			if err != nil {
				return RunClaims{}, fmt.Errorf("authority interactive: %w", err)
			}
			b, ok := vt.(bool)
			if !ok {
				return RunClaims{}, fmt.Errorf("authority interactive is not a JSON boolean")
			}
			rc.Interactive = b
		}
	}
	if _, err := dec.Token(); err != nil {
		return RunClaims{}, fmt.Errorf("authority runClaims: %w", err)
	}
	return rc, nil
}

// readClaimObject reads an object claim at dec: nil for null, else an object
// whose keys are among keys, each once and each a string. A missing key reads
// as "", which the claim's validate refuses.
func readClaimObject(dec *json.Decoder, keys []string) (map[string]string, error) {
	tok, err := dec.Token()
	if err != nil {
		return nil, err
	}
	if tok == nil {
		return nil, nil
	}
	if tok != json.Delim('{') {
		return nil, fmt.Errorf("not a JSON object")
	}
	values := map[string]string{}
	for dec.More() {
		kt, err := dec.Token()
		if err != nil {
			return nil, err
		}
		key, _ := kt.(string)
		if !slices.Contains(keys, key) {
			for _, k := range keys {
				if strings.EqualFold(key, k) {
					return nil, fmt.Errorf("key %q is %q in another case", key, k)
				}
			}
			return nil, fmt.Errorf("unknown key %q", key)
		}
		if _, dup := values[key]; dup {
			return nil, fmt.Errorf("key %q appears twice", key)
		}
		vt, err := dec.Token()
		if err != nil {
			return nil, err
		}
		v, ok := vt.(string)
		if !ok {
			return nil, fmt.Errorf("key %q is not a string", key)
		}
		values[key] = v
	}
	if _, err := dec.Token(); err != nil {
		return nil, err
	}
	return values, nil
}
