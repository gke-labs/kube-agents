package lib

import (
	"strings"
	"unicode"
)

// The shared executor terminal reason parser. Executors write a terminal
// status message as `reason: <token>[ - detail]` (docs/designs/eval-next-transport.md),
// where the detail is free text that can hold stderr or tool output. Readers
// that log or export the reason extract only the bounded machine-readable
// token and discard any trailing detail.
const (
	// ReasonPrefix introduces a structured executor terminal reason token.
	ReasonPrefix = "reason: "
	// ReasonTokenCap bounds the byte length of a valid reason token (the
	// longest shipped executor token is 34 bytes).
	ReasonTokenCap = 64
	// ReasonTokenMalformed is returned when ReasonPrefix is present but the
	// token is empty, longer than ReasonTokenCap, or contains bytes outside
	// [A-Za-z0-9._-]. Its parentheses lie outside that alphabet so no valid
	// executor token can collide with it.
	ReasonTokenMalformed = "(malformed)"
)

// ReasonToken extracts the bounded machine-readable token from an executor's
// `reason: <token>[ - detail]` message, discarding any detail after the first
// Unicode whitespace character. Returns "" when ReasonPrefix is absent and
// ReasonTokenMalformed when ReasonPrefix is present with an invalid token.
func ReasonToken(reason string) string {
	rest, ok := strings.CutPrefix(reason, ReasonPrefix)
	if !ok {
		return ""
	}
	if end := strings.IndexFunc(rest, unicode.IsSpace); end >= 0 {
		rest = rest[:end]
	}
	if rest == "" || len(rest) > ReasonTokenCap {
		return ReasonTokenMalformed
	}
	for i := 0; i < len(rest); i++ {
		if !isReasonTokenByte(rest[i]) {
			return ReasonTokenMalformed
		}
	}
	return rest
}

func isReasonTokenByte(c byte) bool {
	switch {
	case c >= 'a' && c <= 'z', c >= 'A' && c <= 'Z', c >= '0' && c <= '9':
		return true
	case c == '-', c == '_', c == '.':
		return true
	}
	return false
}
