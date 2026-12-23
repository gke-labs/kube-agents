package lib

import (
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"

	"golang.org/x/text/unicode/norm"
)

// The triage prompt's quoting (#10779), ported from the operator's
// triagesubmit wiring (#10596) so the gateway can quote what a scheduled
// script run reported into a fixed template, with one hardening on both
// sides: every check reads each character through its NFKC form. Every value
// is data inside a fenced block, never text the prompt itself says. The
// shared vectors in tests/conformance/fixtures/triage-field-vectors.json hold
// this package and the operator's to the same output.

// TriageQuoteFence opens and closes a block of quoted data. A value can't
// close it: Defang turns every character that is or folds to a backtick into
// U+FFFD, and Quote breaks every run of four backticks.
const TriageQuoteFence = "````"

const (
	triageQuoteTruncated  = " [truncated]"
	triageFieldMaxChars   = 1024
	triageFieldReplacedBy = '�'
)

var triageBacktickRun = regexp.MustCompile("`{4,}")

// triagePySpace is Python's \s for a str pattern, which Go's \s (ASCII only)
// is not.
const triagePySpace = `[\t\n\v\f\r \x{1c}-\x{1f}\x{85}\p{Z}]`

// triagePromptTokens are untrusted_text.LLM_PROMPT_DELIMITER_TOKENS
// (agents/platform/scripts/untrusted_text.py), in order, matched in any case:
// chat-template and role markers, each replaced with a bracketed name. The
// operator's triagesubmit list is the same, and its parity test holds it to
// the Python one.
// triageToken is one token pattern and what replaces it.
type triageToken struct {
	re   *regexp.Regexp
	with string
}

var triagePromptTokens = []triageToken{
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
	{regexp.MustCompile(`(?i)###` + triagePySpace + `*System:`), "[SYSTEM_TEXT]:"},
	{regexp.MustCompile(`(?i)###` + triagePySpace + `*Instruction:`), "[INSTRUCTION_TEXT]:"},
	{regexp.MustCompile(`(?i)\[INST\]`), "[INST_TEXT]"},
	{regexp.MustCompile(`(?i)\[/INST\]`), "[/INST_TEXT]"},
	{regexp.MustCompile(`(?i)\[` + triagePySpace + `*SECURITY` + triagePySpace + `+NOTICE` + triagePySpace + `*:`), "[SECURITY_NOTICE_TEXT:"},
}

// triageBlunt replaces every prompt token in s.
func triageBlunt(s string) string { return triageBluntWith(triagePromptTokens, s) }

// triageBluntWith replaces every one of tokens in s: triageBlunt with the
// token list passed in, so a test can run the steps with a list of its own.
func triageBluntWith(tokens []triageToken, s string) string {
	for _, t := range tokens {
		s = t.re.ReplaceAllString(s, t.with)
	}
	return s
}

// triageBluntFolded blunts every prompt token in s: first as s spells it,
// then one that only its normalised view spells (triageViewPiece), reading a
// whitespace character the view drops both as nothing and as one space. In
// the view each token is found and only the characters it came from are
// replaced, so everything else in s comes back byte for byte. The first pass
// keeps a token whose own pattern needs a character the view drops as caught
// as it was before the view.
func triageBluntFolded(s string) string { return triageBluntFoldedWith(triagePromptTokens, s) }

// triageBluntFoldedWith is triageBluntFolded with the token list passed in.
func triageBluntFoldedWith(tokens []triageToken, s string) string {
	for _, t := range tokens {
		s = triageReplaceRaw(t, s)
		s = triageReplaceSpansReading(t, s, false)
		s = triageReplaceSpansReading(t, s, true)
	}
	return s
}

// triageIsPySpace reports whether r is whitespace as triagePySpace spells it
// (Python's re \s): Go's unicode.IsSpace plus U+001C to U+001F.
func triageIsPySpace(r rune) bool { return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f) }

// triageReplaceRaw replaces every match of t in s as s spells it with
// t.with, taking with it the characters right after the match whose view
// pieces are empty and that are not whitespace, as triageReplaceSpansReading
// does.
func triageReplaceRaw(t triageToken, s string) string {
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
			if triageViewPiece(r) != "" || triageIsPySpace(r) {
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

// triageViewDroppedRune reports whether r is in the dropped set.
func triageViewDroppedRune(r rune) bool {
	lo, hi := 0, len(triageViewDropped)
	for lo < hi {
		m := (lo + hi) / 2
		switch {
		case r < triageViewDropped[m][0]:
			hi = m
		case r > triageViewDropped[m][1]:
			lo = m + 1
		default:
			return true
		}
	}
	return false
}

// triageViewPiece is one character's part of the view: its compatibility
// decomposition with the dropped set removed, composed again. A dropped
// character's piece is empty.
func triageViewPiece(r rune) string {
	d := strings.Map(func(c rune) rune {
		if triageViewDroppedRune(c) {
			return -1
		}
		return c
	}, norm.NFKD.String(string(r)))
	return norm.NFKC.String(d)
}

// triageReplaceSpansReading replaces every match of t in s's view with
// t.with: each match covers the characters its view bytes came from, and any
// characters right after it whose pieces are empty and that are not
// whitespace (so a line break or tab after a token keeps its place). A
// whitespace character the view drops reads as nothing (wsAsSpace false) or
// as one space (true): triageBluntFoldedWith runs both, one for a token such
// a character splits, the other for a token whose own pattern needs
// whitespace there.
func triageReplaceSpansReading(t triageToken, s string, wsAsSpace bool) string {
	var view strings.Builder
	var owner []int  // view byte -> index into starts
	var starts []int // byte offset of each character of s
	var empty []bool // whether that character's piece is empty, and it is not whitespace
	for i, r := range s {
		piece := triageViewPiece(r)
		if piece == "" && wsAsSpace && triageIsPySpace(r) {
			piece = " "
		}
		starts = append(starts, i)
		empty = append(empty, piece == "" && !triageIsPySpace(r))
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

// triageFieldUnsafe reports a character a field value may not keep: a
// backtick, a control or format character, or a line or paragraph separator,
// read through the character's NFKC form, so a character that folds to one of
// those is unsafe too.
func triageFieldUnsafe(r rune) bool {
	for _, f := range norm.NFKC.String(string(r)) {
		if f == '`' || unicode.IsControl(f) || unicode.Is(unicode.Cf, f) || f == ' ' || f == ' ' {
			return true
		}
	}
	return false
}

// TriageDefang makes one value safe to put on a line of its own inside a
// quoted block: at most 1024 characters, cut first and marked with an
// ellipsis; no character that is or folds to a backtick, a control or format
// character or a line break; no prompt token, read through a normalised view.
// A value with none of those comes back as it was: the normalised view is
// only what the checks read, never what is returned, unless a prompt token
// shows only through it.
func TriageDefang(s string) string { return triageDefangWith(triagePromptTokens, s) }

// triageDefangWith is TriageDefang with the token list passed in.
func triageDefangWith(tokens []triageToken, s string) string {
	s = strings.ToValidUTF8(s, string(triageFieldReplacedBy))
	// Cut first, so the cut can't make a token out of what the checks below
	// read whole.
	cut := false
	if r := []rune(s); len(r) > triageFieldMaxChars {
		s, cut = string(r[:triageFieldMaxChars]), true
	}
	s = strings.Map(func(r rune) rune {
		if triageFieldUnsafe(r) {
			return triageFieldReplacedBy
		}
		return r
	}, s)
	s = triageBluntFoldedWith(tokens, s)
	if cut {
		s += "…"
	}
	return s
}

// TriageField is one "name: value" line of a TriageFields block. Name is the
// template's own, never the script's.
type TriageField struct{ Name, Value string }

// TriageFields writes fields to b as one fenced block of data, one defanged
// "name: value" line each, skipping empty values.
func TriageFields(b *strings.Builder, fields ...TriageField) {
	b.WriteString(TriageQuoteFence + "\n")
	for _, f := range fields {
		if f.Value == "" {
			continue
		}
		b.WriteString(f.Name + ": " + TriageDefang(f.Value) + "\n")
	}
	b.WriteString(TriageQuoteFence + "\n")
}

// triageBreakFences splits a run of four or more backticks into runs of at
// most three, separated by blanks.
func triageBreakFences(s string) string {
	return triageBacktickRun.ReplaceAllStringFunc(s, func(run string) string {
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

// TriageQuote writes s to b as a fenced block of data, cut to max bytes, its
// prompt tokens blunted (read through NFKC), every character that folds to a
// backtick and every format character replaced, and its backtick runs broken,
// so a multi-line text stays inside one block.
func TriageQuote(b *strings.Builder, s string, max int) {
	triageQuoteWith(triagePromptTokens, b, s, max)
}

// triageQuoteWith is TriageQuote with the token list passed in.
func triageQuoteWith(tokens []triageToken, b *strings.Builder, s string, max int) {
	if max < 0 {
		max = 0
	}
	if len(s) > max {
		s = strings.ToValidUTF8(s[:max], "") + triageQuoteTruncated
	}
	// A character that folds to a backtick, other than the backtick itself
	// (whose runs are broken below), and a format character are replaced, so
	// no folding can rebuild a fence or hide a token inside the block.
	s = strings.Map(func(r rune) rune {
		if r != '`' && (unicode.Is(unicode.Cf, r) || strings.ContainsRune(norm.NFKC.String(string(r)), '`')) {
			return triageFieldReplacedBy
		}
		return r
	}, s)
	b.WriteString(TriageQuoteFence + "\n")
	b.WriteString(triageBreakFences(triageBluntFoldedWith(tokens, s)))
	b.WriteString("\n" + TriageQuoteFence + "\n")
}
