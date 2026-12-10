package capability

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"strings"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// authorityChildScriptKey is the authority block's key for the child script a
// script child's submission claims (#8282), beside the trigger's.
const authorityChildScriptKey = "childScript"

// ChildScriptFromAuthority pulls the child script a submission claims out of
// an envelope's authority block: "" when the block names none (the block
// absent or null, or no childScript key). Like the trigger, it is a claim, not
// authority, until the verifier finds it equal to the grant's (profile.run).
//
// It reads the block as strictly as TriggerFromAuthority does: the key at most
// once, no key equal to it only under case folding, and its value a string
// naming a valid script. A null or empty value is an error, never read as
// none: a block that spells "no script" two ways could be read two ways.
// Readers ship a release before anything writes the key.
func ChildScriptFromAuthority(raw json.RawMessage) (string, error) {
	if len(raw) == 0 {
		return "", nil
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	tok, err := dec.Token()
	if err != nil {
		return "", fmt.Errorf("authority block is not a JSON object")
	}
	if tok == nil {
		if _, err := dec.Token(); err != io.EOF {
			return "", fmt.Errorf("authority block: trailing data")
		}
		return "", nil
	}
	if tok != json.Delim('{') {
		return "", fmt.Errorf("authority block is not a JSON object")
	}
	found, seen := "", false
	for dec.More() {
		kt, err := dec.Token()
		if err != nil {
			return "", fmt.Errorf("authority block: %w", err)
		}
		key, _ := kt.(string)
		if key != authorityChildScriptKey {
			if strings.EqualFold(key, authorityChildScriptKey) {
				return "", fmt.Errorf("authority block carries %q, %q in another case", key, authorityChildScriptKey)
			}
			var skip json.RawMessage
			if err := dec.Decode(&skip); err != nil {
				return "", fmt.Errorf("authority block: %w", err)
			}
			continue
		}
		if seen {
			return "", fmt.Errorf("authority block carries %q twice", authorityChildScriptKey)
		}
		seen = true
		vt, err := dec.Token()
		if err != nil {
			return "", fmt.Errorf("authority block: %w", err)
		}
		v, ok := vt.(string)
		if !ok {
			return "", fmt.Errorf("authority child script is not a string")
		}
		if err := lib.ValidateChildScript(v); err != nil {
			return "", fmt.Errorf("authority %w", err)
		}
		found = v
	}
	if _, err := dec.Token(); err != nil {
		return "", fmt.Errorf("authority block: %w", err)
	}
	if _, err := dec.Token(); err != io.EOF {
		return "", fmt.Errorf("authority block: trailing data")
	}
	return found, nil
}
