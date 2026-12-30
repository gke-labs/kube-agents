// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package triagesubmit

import (
	"log"
	"net/http"
	"regexp"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"golang.org/x/text/unicode/norm"
)

// What both watchers share around the flow: its wiring, the run's parameters,
// the prompt's quoting and the outcome's log line.

// StoreWatchdog is the store's triage watchdog at its default
// (TRIAGE_WATCHDOG_SECONDS, 3600 s). The watchers' environment does not carry
// the store's setting, so the record's TTL is sized from the default.
const StoreWatchdog = time.Hour

// The prompt's quoting: a fence of four backticks, which a run of three in
// the quoted text cannot close, and every run of four or more in it broken
// into runs of three.
const (
	quoteFence     = "````"
	quoteTruncated = " [truncated]"
)

var backtickRun = regexp.MustCompile("`{4,}")

// pySpace is Python's \s for a str pattern, which Go's \s (ASCII only) is not.
const pySpace = `[\t\n\v\f\r \x{1c}-\x{1f}\x{85}\p{Z}]`

// promptTokens are untrusted_text.LLM_PROMPT_DELIMITER_TOKENS
// (agents/platform/scripts/untrusted_text.py), in order, matched in any case:
// chat-template and role markers of the model families the install can run,
// each replaced with a bracketed name. A parity test holds the two lists equal.
var promptTokens = []promptToken{
	{regexp.MustCompile(`(?i)<\|im_start\|>`), "[token_start]"},
	{regexp.MustCompile(`(?i)<\|im_end\|>`), "[token_end]"},
	{regexp.MustCompile(`(?i)<\|endoftext\|>`), "[token_endoftext]"},
	{regexp.MustCompile(`(?i)<\|system\|>`), "[token_system]"},
	{regexp.MustCompile(`(?i)<\|user\|>`), "[token_user]"},
	{regexp.MustCompile(`(?i)<\|assistant\|>`), "[token_assistant]"},
	{regexp.MustCompile(`(?i)<\|start_header_id\|>`), "[token_start_header_id]"},
	{regexp.MustCompile(`(?i)<\|end_header_id\|>`), "[token_end_header_id]"},
	{regexp.MustCompile(`(?i)<\|eot_id\|>`), "[token_eot_id]"},
	{regexp.MustCompile(`(?i)<start_of_turn>`), "[token_start_of_turn]"},
	{regexp.MustCompile(`(?i)<end_of_turn>`), "[token_end_of_turn]"},
	{regexp.MustCompile(`(?i)<<SYS>>`), "[SYS_TEXT]"},
	{regexp.MustCompile(`(?i)<</SYS>>`), "[/SYS_TEXT]"},
	{regexp.MustCompile(`(?i)###` + pySpace + `*System:`), "[SYSTEM_TEXT]:"},
	{regexp.MustCompile(`(?i)###` + pySpace + `*Instruction:`), "[INSTRUCTION_TEXT]:"},
	{regexp.MustCompile(`(?i)\[INST\]`), "[INST_TEXT]"},
	{regexp.MustCompile(`(?i)\[/INST\]`), "[/INST_TEXT]"},
	{regexp.MustCompile(`(?i)\[` + pySpace + `*SECURITY` + pySpace + `+NOTICE` + pySpace + `*:`), "[SECURITY_NOTICE_TEXT:"},
}

// promptToken is one token pattern and its replacement.
type promptToken struct {
	re   *regexp.Regexp
	with string
}

// blunt replaces every prompt token in s.
func blunt(s string) string { return bluntWith(promptTokens, s) }

// bluntWith replaces every token of tokens in s.
func bluntWith(tokens []promptToken, s string) string {
	for _, t := range tokens {
		s = t.re.ReplaceAllString(s, t.with)
	}
	return s
}

// viewDroppedRune reports whether r is in the token view's dropped set
// (view_table.go).
func viewDroppedRune(r rune) bool {
	lo, hi := 0, len(viewDropped)
	for lo < hi {
		m := (lo + hi) / 2
		switch {
		case r < viewDropped[m][0]:
			hi = m
		case r > viewDropped[m][1]:
			lo = m + 1
		default:
			return true
		}
	}
	return false
}

// isPySpace reports whether r is whitespace as Python's re reads \s, the
// set pySpace spells: Go's unicode.IsSpace plus U+001C to U+001F.
func isPySpace(r rune) bool { return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f) }

// viewPiece is one character's part of the token view: its compatibility
// decomposition with the dropped set (every Mn, Me, Mc, Cf, Cc and Co code
// point, every unassigned code point, every default-ignorable one, and U+2800,
// view_table.go) removed, composed again. A dropped character's piece is empty.
func viewPiece(r rune) string {
	d := strings.Map(func(c rune) rune {
		if viewDroppedRune(c) {
			return -1
		}
		return c
	}, norm.NFKD.String(string(r)))
	return norm.NFKC.String(d)
}

// replaceSpans replaces every match of t in s's token view with t.with: each
// match covers the characters its view bytes came from, and any characters
// right after it whose pieces are empty and that are not whitespace (so a
// line break or tab after a token keeps its place). Everything else in s
// comes back byte for byte.
func replaceSpans(t promptToken, s string) string {
	return replaceSpansReading(t, s, false)
}

// replaceSpansReading is replaceSpans with a dropped whitespace character
// read as nothing (wsAsSpace false) or as one space (true). bluntFoldedWith
// runs both: one catches a token a dropped whitespace character splits, the
// other a token whose own pattern needs whitespace there.
func replaceSpansReading(t promptToken, s string, wsAsSpace bool) string {
	var view strings.Builder
	var owner []int  // view byte -> index into starts
	var starts []int // byte offset of each character of s
	var empty []bool // whether that character's piece is empty, and it is not whitespace
	for i, r := range s {
		piece := viewPiece(r)
		if piece == "" && wsAsSpace && isPySpace(r) {
			// A dropped whitespace character (a tab, a line break, NEL)
			// reads as one space, so a token pattern's whitespace part
			// still matches across it, folded or marked or not.
			piece = " "
		}
		starts = append(starts, i)
		empty = append(empty, piece == "" && !isPySpace(r))
		for range len(piece) {
			owner = append(owner, len(starts)-1)
		}
		view.WriteString(piece)
	}
	starts = append(starts, len(s))
	locs := t.re.FindAllStringIndex(view.String(), -1)
	if len(locs) == 0 {
		return s
	}
	var b strings.Builder
	prev := 0
	for _, loc := range locs {
		if loc[1] <= loc[0] {
			continue
		}
		first, last := owner[loc[0]], owner[loc[1]-1]
		for last+1 < len(empty) && empty[last+1] {
			last++
		}
		from, to := starts[first], starts[last+1]
		if from < prev {
			continue
		}
		b.WriteString(s[prev:from])
		b.WriteString(t.with)
		prev = to
	}
	b.WriteString(s[prev:])
	return b.String()
}

// The field defang, after the store's _defang_drift_field: prompt tokens are
// blunted, and a character that would let a value leave its line or its span
// becomes U+FFFD. Past fieldMaxChars a value is cut, with an ellipsis: room
// for an object path at Kubernetes' own limits (a 63-character namespace, a
// 253-character group and name, a kind and a subresource), so a real name is
// never cut.
const (
	fieldMaxChars    = 1024
	fieldPlaceholder = "\ufffd"
)

// bluntFolded blunts every prompt token in s: first as s spells it, then
// one that only its token view spells. In the view each token is found and
// only the characters it came from are replaced, so everything else in s
// comes back byte for byte. The first pass keeps a token whose own pattern
// needs a character the view drops (the whitespace in "[SECURITY NOTICE:"
// can be a control character) as caught as it was before the view.
func bluntFolded(s string) string { return bluntFoldedWith(promptTokens, s) }

// bluntFoldedWith is bluntFolded over tokens.
func bluntFoldedWith(tokens []promptToken, s string) string {
	for _, t := range tokens {
		s = replaceRaw(t, s)
		s = replaceSpansReading(t, s, false)
		s = replaceSpansReading(t, s, true)
	}
	return s
}

// replaceRaw replaces every match of t in s as s spells it with t.with,
// taking with it the characters right after the match whose view pieces are
// empty and that are not whitespace, as replaceSpans does.
func replaceRaw(t promptToken, s string) string {
	locs := t.re.FindAllStringIndex(s, -1)
	if len(locs) == 0 {
		return s
	}
	var b strings.Builder
	prev := 0
	for _, loc := range locs {
		if loc[1] <= loc[0] || loc[0] < prev {
			continue
		}
		end := loc[1]
		for end < len(s) {
			r, n := utf8.DecodeRuneInString(s[end:])
			if viewPiece(r) != "" || isPySpace(r) {
				break
			}
			end += n
		}
		b.WriteString(s[prev:loc[0]])
		b.WriteString(t.with)
		prev = end
	}
	b.WriteString(s[prev:])
	return b.String()
}

// fieldUnsafe reports a character a field value may not keep: a backtick, a
// control or format character, or a line or paragraph separator, read
// through the character's NFKC form, so a character that folds to one of
// those is unsafe too.
func fieldUnsafe(r rune) bool {
	for _, f := range norm.NFKC.String(string(r)) {
		if f == '`' || unicode.IsControl(f) || unicode.Is(unicode.Cf, f) || f == '\u2028' || f == '\u2029' {
			return true
		}
	}
	return false
}

// Defang makes one value the observed system chose safe to put on a line of
// its own inside a quoted block: no character that is or folds to a
// backtick, a control or format character or a line break; no prompt token,
// read through its token view; cut at fieldMaxChars characters, with an
// ellipsis. The cut comes first, so the checks read exactly what is
// returned; a replaced token's text can be longer than the token, so a value
// full of tokens can come back somewhat past fieldMaxChars. A value with none of those comes back as it was: the view is
// only what the checks read, never what is returned, unless a prompt token
// shows only through it.
func Defang(s string) string { return defangWith(promptTokens, s) }

// defangWith is Defang over tokens.
func defangWith(tokens []promptToken, s string) string {
	s = strings.ToValidUTF8(s, fieldPlaceholder)
	cut := false
	if r := []rune(s); len(r) > fieldMaxChars {
		s, cut = string(r[:fieldMaxChars]), true
	}
	s = strings.Map(func(r rune) rune {
		if fieldUnsafe(r) {
			return '\ufffd'
		}
		return r
	}, s)
	s = bluntFoldedWith(tokens, s)
	if cut {
		s += "…"
	}
	return s
}

// Field is one "name: value" line of a Fields block.
type Field struct{ Name, Value string }

// Fields writes fields to b as one fenced block of data, one defanged
// "name: value" line each, skipping empty values: every value the observed
// system wrote is quoted, never text the prompt itself says.
func Fields(b *strings.Builder, fields ...Field) {
	b.WriteString(quoteFence + "\n")
	for _, f := range fields {
		if f.Value == "" {
			continue
		}
		b.WriteString(f.Name + ": " + Defang(f.Value) + "\n")
	}
	b.WriteString(quoteFence + "\n")
}

// breakFences splits a run of four or more backticks into runs of at most
// three, separated by spaces.
func breakFences(s string) string {
	return backtickRun.ReplaceAllStringFunc(s, func(run string) string {
		var b strings.Builder
		for i := 0; i < len(run); i += 3 {
			if i > 0 {
				b.WriteByte(' ')
			}
			b.WriteString(run[i:min(i+3, len(run))])
		}
		return b.String()
	})
}

// The triage profile's parameters.
const (
	ParamProject  = "project"
	ParamCluster  = "cluster"
	ParamLocation = "location"
)

// NewGateClient is the gate client for a watcher's store: the store's loopback
// URL and bearer, as the watcher's inject uses them.
func NewGateClient(baseURL, bearer string, hc *http.Client) *GateClient {
	return &GateClient{BaseURL: baseURL, Bearer: bearer, Features: WatcherFeatureSubmitTriage, HTTP: hc}
}

// NewFlow is a watcher's flow: the gate, a bus connection named name, and a
// record sized past the store's watchdog.
func NewFlow(cfg Config, gate *GateClient, name string) *Flow {
	return &Flow{
		Gate:      gate,
		Submitter: &Submitter{Bus: NewBus(cfg, name)},
		Record:    NewRecord(DefaultRecordCap, RecordTTL(StoreWatchdog), nil),
	}
}

// Parameters are the triage profile's parameters for an event: its project,
// cluster and location, each only when set.
func Parameters(project, cluster, location string) map[string]string {
	p := map[string]string{}
	for k, v := range map[string]string{ParamProject: project, ParamCluster: cluster, ParamLocation: location} {
		if v != "" {
			p[k] = v
		}
	}
	return p
}

// Quote writes s to b as a fenced block of data, cut to max bytes, its prompt
// tokens blunted (read through their token view), every character that folds to a
// backtick and every format character replaced, and its backtick runs
// broken: what the observed system wrote goes into a prompt as quoted data,
// never as text the prompt itself says.
func Quote(b *strings.Builder, s string, max int) { quoteWith(promptTokens, b, s, max) }

// quoteWith is Quote over tokens.
func quoteWith(tokens []promptToken, b *strings.Builder, s string, max int) {
	if len(s) > max {
		s = strings.ToValidUTF8(s[:max], "") + quoteTruncated
	}
	// A character that folds to a backtick, other than the backtick itself
	// (whose runs are broken below), and a format character are replaced, so
	// no folding can rebuild a fence or hide a token inside the block.
	s = strings.Map(func(r rune) rune {
		if r != '`' && (unicode.Is(unicode.Cf, r) || strings.ContainsRune(norm.NFKC.String(string(r)), '`')) {
			return '\ufffd'
		}
		return r
	}, s)
	b.WriteString(quoteFence + "\n")
	b.WriteString(breakFences(bluntFoldedWith(tokens, s)))
	b.WriteString("\n" + quoteFence + "\n")
}

// LogOutcome logs what Run did; what names the event ("<who>: triage <event>").
func LogOutcome(what string, out Outcome, err error) {
	switch {
	case out.Replayed:
		log.Printf("%s row %d already submitted as %s; /started re-sent (%d)", what, out.Row, out.Entry.TaskID, out.RouteStatus)
	case out.Entry.Reply == ReplySubmitted:
		log.Printf("%s row %d submitted as %s; /started %d", what, out.Row, out.Entry.TaskID, out.RouteStatus)
	case out.Entry.Reply == ReplyNoDelivery:
		log.Printf("%s row %d: no thread to deliver into (%s), not submitted; handed back with /legacy %d", what, out.Row, out.Entry.Refusal, out.RouteStatus)
	case out.Entry.Reply == ReplyRefused:
		log.Printf("%s row %d refused (%s); handed back with /legacy %d", what, out.Row, out.Entry.Refusal, out.RouteStatus)
	default:
		log.Printf("%s row %d: no answer (%v); handed back with /legacy %d", what, out.Row, err, out.RouteStatus)
	}
	if out.RouteErr != nil {
		log.Printf("%s row %d: /%s failed, the store's expiry starts it: %v", what, out.Row, out.Route, out.RouteErr)
	}
}
