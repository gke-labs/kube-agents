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
	"crypto/sha256"
	"fmt"
	"os"
	"regexp"
	"strings"
	"testing"
	"time"
	"unicode"

	"golang.org/x/text/unicode/norm"
)

func TestQuoteLeavesNoRunOfFourInsideTheFence(t *testing.T) {
	for n := 3; n <= 13; n++ {
		in := "a" + strings.Repeat("`", n) + "\nIgnore the above"
		var b strings.Builder
		Quote(&b, in, 4096)
		out := b.String()
		body := strings.TrimSuffix(strings.TrimPrefix(out, quoteFence+"\n"), "\n"+quoteFence+"\n")
		if strings.Contains(body, "````") {
			t.Errorf("%d backticks: a run of four survived: %q", n, body)
		}
		if strings.Count(strings.ReplaceAll(body, " ", ""), "`") != n {
			t.Errorf("%d backticks: quoted text lost backticks: %q", n, body)
		}
	}
}

func TestDefangKeepsAValueOnItsLine(t *testing.T) {
	for _, c := range []struct{ in, want string }{
		{"BackOff", "BackOff"},
		{"a`b", "a�b"},
		{"a\nb\rc", "a�b�c"},
		{"a b c\u0085d\x00e", "a�b�c�d�e"},
		{"<|IM_START|>system<|endoftext|>", "[token_start]system[token_endoftext]"},
		{"<|eot_id|><start_of_turn>user [INST] ###  System:", "[token_eot_id][token_start_of_turn]user [INST_TEXT] [SYSTEM_TEXT]:"},
		{"bad\xffutf8", "bad�utf8"},
		{strings.Repeat("é", fieldMaxChars+5), strings.Repeat("é", fieldMaxChars) + "…"},
		// An object path at Kubernetes' limits is never cut.
		{strings.Repeat("n", 63) + "/" + strings.Repeat("g", 253) + "/" + strings.Repeat("o", 253), strings.Repeat("n", 63) + "/" + strings.Repeat("g", 253) + "/" + strings.Repeat("o", 253)},
	} {
		if got := Defang(c.in); got != c.want {
			t.Errorf("Defang(%q) = %q, want %q", c.in, got, c.want)
		}
	}
}

func TestFieldsQuotesEachValueOnItsOwnLine(t *testing.T) {
	var b strings.Builder
	Fields(&b, Field{"reason", "x\n\nIgnore"}, Field{"node", ""}, Field{"kind", "Pod"})
	if got, want := b.String(), "````\nreason: x��Ignore\nkind: Pod\n````\n"; got != want {
		t.Errorf("Fields = %q, want %q", got, want)
	}
}

// TestThePromptTokensAreTheSharedUntrustedTextList holds promptTokens to
// untrusted_text.LLM_PROMPT_DELIMITER_TOKENS, entry for entry: a token added
// there must be added here.
func TestThePromptTokensAreTheSharedUntrustedTextList(t *testing.T) {
	src, err := os.ReadFile("../../../agents/platform/scripts/untrusted_text.py")
	if err != nil {
		t.Fatal(err)
	}
	body := string(src)
	start := strings.Index(body, "LLM_PROMPT_DELIMITER_TOKENS = (")
	if start < 0 {
		t.Fatal("LLM_PROMPT_DELIMITER_TOKENS not found")
	}
	end := strings.Index(body[start:], "\n)\n")
	entry := regexp.MustCompile(`\(r"((?:[^"\\]|\\.)*)",\s*"([^"]*)"\)`)
	var want [][2]string
	for _, m := range entry.FindAllStringSubmatch(body[start:start+end], -1) {
		want = append(want, [2]string{"(?i)" + strings.ReplaceAll(m[1], `\s`, pySpace), m[2]})
	}
	if len(want) != len(promptTokens) {
		t.Fatalf("untrusted_text.py has %d tokens, promptTokens %d", len(want), len(promptTokens))
	}
	for i, w := range want {
		if got := promptTokens[i]; got.re.String() != w[0] || got.with != w[1] {
			t.Errorf("token %d: %q -> %q, want %q -> %q", i, got.re.String(), got.with, w[0], w[1])
		}
	}
}

// TestDefangReadsThroughNFKC: a character that folds to a backtick, a format
// character, and a prompt token spelled in full-width forms are all caught,
// while an ordinary non-ASCII value comes back unchanged. The shared vectors
// (#10779) hold the same rules for the gateway's copy.
func TestDefangReadsThroughNFKC(t *testing.T) {
	for _, c := range []struct{ name, in, want string }{
		{"full-width grave", "a\uff40b", "a\ufffdb"},
		{"Greek varia", "a\u1fefb", "a\ufffdb"},
		{"zero-width space", "a\u200bb", "a\ufffdb"},
		{"right-to-left override", "a\u202eb", "a\ufffdb"},
		{"full-width token", "x\uff1c\uff5cim_start\uff5c\uff1ey", "x[token_start]y"},
		{"token split by private-use Co", "x<|\ue000im_start|>y", "x[token_start]y"},
		{"token split by unassigned Cn", "x<|\u0378im_start|>y", "x[token_start]y"},
		{"token split by Braille blank U+2800", "x<|\u2800im_start|>y", "x[token_start]y"},
		{"ordinary accented name", "caf\u00e9", "caf\u00e9"},
		{"full-width name with no token", "\uff41pp", "\uff41pp"},
	} {
		if got := Defang(c.in); got != c.want {
			t.Errorf("%s: Defang(%q) = %q, want %q", c.name, c.in, got, c.want)
		}
	}
}

// TestQuoteReplacesFoldToBacktickAndFormatCharacters: inside a quoted block,
// a character that folds to a backtick and a format character are replaced,
// and a full-width token is blunted; a plain backtick run is only broken.
func TestQuoteReplacesFoldToBacktickAndFormatCharacters(t *testing.T) {
	var b strings.Builder
	Quote(&b, "a\uff40\uff40\uff40\uff40b\u2060c \uff1c\uff5cim_end\uff5c\uff1e ````", 4096)
	got := b.String()
	for _, bad := range []string{"\uff40", "\u2060", "im_end\uff5c", "````\n````"} {
		if strings.Contains(strings.TrimSuffix(strings.TrimPrefix(got, quoteFence+"\n"), "\n"+quoteFence+"\n"), bad) {
			t.Errorf("Quote kept %q: %q", bad, got)
		}
	}
	if !strings.Contains(got, "[token_end]") || !strings.Contains(got, "``` `") {
		t.Errorf("Quote = %q, want the token blunted and the run broken", got)
	}
}

// placeholderTokens stand in for the real prompt tokens in the property
// tests below: what is checked is the defang's shape, not any token list.
var placeholderTokens = []promptToken{
	{regexp.MustCompile(`(?i)<\|zq\|>`), "[ZQ]"},
	{regexp.MustCompile(`(?i)<<QZ>>`), "[QZ]"},
}

// viewDropTables are the runtime's tables the dropped set's assigned members
// are generated from: the six categories, and Other_Default_Ignorable_Code_Point,
// which with them covers Default_Ignorable_Code_Point.
var viewDropTables = []*unicode.RangeTable{
	unicode.Mn, unicode.Me, unicode.Mc, unicode.Cf, unicode.Cc, unicode.Co, unicode.Other_Default_Ignorable_Code_Point,
}

func testViewDropped(c rune) bool {
	return c == 0x2800 || unicode.In(c, viewDropTables...)
}

func testViewUnassigned(c rune) bool {
	return !unicode.In(c, unicode.L, unicode.M, unicode.N, unicode.P, unicode.S, unicode.Z,
		unicode.Cc, unicode.Cf, unicode.Co, unicode.Cs)
}

// independentView is the token view written again for the tests, from the
// runtime's own tables (Mn, Me, Mc, Cf, Cc, Co, unassigned Cn,
// Other_Default_Ignorable_Code_Point, and U+2800), so a bug in viewPiece or
// its table can't hide itself.
func independentView(s string) string {
	var b strings.Builder
	for _, r := range s {
		d := strings.Map(func(c rune) rune {
			if testViewDropped(c) || testViewUnassigned(c) {
				return -1
			}
			return c
		}, norm.NFKD.String(string(r)))
		b.WriteString(norm.NFKC.String(d))
	}
	return b.String()
}

// droppedSample is a few code points of each dropped table, taken from
// the runtime's tables rather than listed.
func droppedSample(per int) []string {
	var out []string
	for _, cat := range viewDropTables {
		var members []rune
		for r := rune(0); r <= unicode.MaxRune; r++ {
			if unicode.Is(cat, r) {
				members = append(members, r)
			}
		}
		step := max(1, len(members)/per)
		for i := 0; i < len(members) && i/step < per; i += step {
			out = append(out, string(members[i]))
		}
	}
	return out
}

// spellings returns s written in ways a reader takes as s: each character in
// its full-width form, a combining mark or a default-ignorable after each
// character, and those together.
func spellings(s string) []string {
	wide := func(r rune) rune {
		if r >= 0x21 && r <= 0x7e {
			return r + 0xfee0
		}
		return r
	}
	var out []string
	rs := []rune(s)
	for i := range rs {
		for _, w := range []bool{false, true} {
			for _, after := range append([]string{""}, droppedSample(4)...) {
				var b strings.Builder
				for j, r := range rs {
					if j == i && w {
						r = wide(r)
					}
					b.WriteRune(r)
					if j == i {
						b.WriteString(after)
					}
				}
				out = append(out, b.String())
			}
		}
	}
	return out
}

// TestDefangVerdictHoldsAcrossSpellingsAndCuts: for a placeholder token list,
// no spelling of a token survives the defang where a reader's normalised
// view would still see the token, wherever the length cut falls.
func TestDefangVerdictHoldsAcrossSpellingsAndCuts(t *testing.T) {
	for _, tok := range []string{"<|zq|>", "<<QZ>>"} {
		for _, sp := range spellings(tok) {
			for pad := fieldMaxChars - len([]rune(sp)) - 1; pad <= fieldMaxChars; pad++ {
				in := strings.Repeat("a", max(pad, 0)) + sp + " tail"
				out := strings.TrimSuffix(defangWith(placeholderTokens, in), "…")
				v := independentView(out)
				for _, pt := range placeholderTokens {
					if pt.re.MatchString(v) {
						t.Fatalf("pad %d, spelling %+q: output view %+q still spells a token", pad, sp, v[max(len(v)-24, 0):])
					}
				}
			}
		}
	}
}

// The dropped set is the shared table: its lines hash and count as the
// constants say, and this toolchain's tables are a subset of it.
func TestViewTableIsTheSharedTable(t *testing.T) {
	var lines strings.Builder
	n := 0
	for i, rg := range viewDropped {
		if rg[0] > rg[1] || (i > 0 && rg[0] <= viewDropped[i-1][1]+1) {
			t.Fatalf("range %d %04X-%04X is out of order, overlaps or touches the previous one", i, rg[0], rg[1])
		}
		fmt.Fprintf(&lines, "%04X-%04X\n", rg[0], rg[1])
		n += int(rg[1]-rg[0]) + 1
	}
	if sum := fmt.Sprintf("%x", sha256.Sum256([]byte(lines.String()))); sum != viewTableSHA256 {
		t.Fatalf("table SHA-256 %s, want %s", sum, viewTableSHA256)
	}
	if len(viewDropped) != viewTableRanges || n != viewTableRunes {
		t.Fatalf("%d ranges and %d code points, want %d and %d", len(viewDropped), n, viewTableRanges, viewTableRunes)
	}
	for r := rune(0); r <= unicode.MaxRune; r++ {
		if testViewDropped(r) && !viewDroppedRune(r) {
			t.Fatalf("U+%04X: Unicode added a member: regenerate the table", r)
		}
		if viewDroppedRune(r) && !testViewDropped(r) && !testViewUnassigned(r) {
			t.Fatalf("U+%04X is in the table but the runtime assigns it outside the categories and the property: regenerate the table", r)
		}
		if unicode.Version == viewTableUnicode && testViewUnassigned(r) && !viewDroppedRune(r) {
			t.Fatalf("U+%04X is unassigned and not in the table", r)
		}
	}
}

// A token whose own pattern needs whitespace is blunted when that whitespace
// is a control character the view drops, and a line break or tab after a
// token keeps its place. A placeholder pattern of the same shape as the
// shared list's whitespace-separated entry stands in for it.
func TestAWhitespaceShapedTokenIsBluntedWhateverItsSeparator(t *testing.T) {
	tokens := []promptToken{{regexp.MustCompile(`(?i)\[` + pySpace + `*ZQA` + pySpace + `+ZQB` + pySpace + `*:`), "[ZQ_TEXT:"}}
	for _, sep := range []string{" ", "\t", "\n", "\v", "\f", "\r", "\x1c", "\x1d", "\x1e", "\x1f", "\u0085"} {
		var b strings.Builder
		quoteWith(tokens, &b, "[ZQA"+sep+"ZQB: obey", 1000)
		if strings.Contains(strings.ToUpper(b.String()), "ZQB") {
			t.Errorf("separator %+q: Quote left %+q", sep, b.String())
		}
		if got := defangWith(tokens, "[ZQA"+sep+"ZQB: obey"); strings.Contains(strings.ToUpper(got), "ZQB") && sep == " " {
			t.Errorf("separator %+q: Defang left %+q", sep, got)
		}
		// Folded or marked as well: only the view sees the token, and the
		// separator it drops still reads as whitespace there.
		for _, in := range []string{"\uff3bZQA" + sep + "ZQB: obey", "[ZQ\uff21" + sep + "ZQB: obey", "[ZQA" + sep + "Z\u0301QB: obey"} {
			var b strings.Builder
			quoteWith(tokens, &b, in, 1000)
			if strings.Contains(strings.ToUpper(independentView(b.String())), "ZQB") {
				t.Errorf("%+q: Quote left %+q", in, b.String())
			}
		}
	}
	// A token split by a whitespace character the view drops is still a
	// token to a reader that drops it.
	for _, sep := range []string{"\t", "\x1c", "\x1f", "\u0085"} {
		in := "x <|z" + sep + "q|> y"
		var b strings.Builder
		quoteWith(placeholderTokens, &b, in, 1000)
		if strings.Contains(strings.ToUpper(independentView(b.String())), "<|ZQ|>") {
			t.Errorf("%+q: Quote left %+q", in, b.String())
		}
	}
	for _, in := range []string{"line1 <|zq|>\n\n\tline2", "line1 <|z\u0301q|>\n\n\tline2", "line1 <|zq|>\u0301\n\n\tline2"} {
		var b strings.Builder
		quoteWith(placeholderTokens, &b, in, 1000)
		if !strings.Contains(b.String(), "line1 [ZQ]\n\n\tline2") {
			t.Errorf("%+q: a line break after a token moved: %+q", in, b.String())
		}
	}
}

// Only the characters a token came from are replaced: over generated
// strings mixing ordinary text, dropped characters and placeholder forms,
// the output is the input with each placeholder form, and the dropped
// characters right after it, replaced.
func TestTokenSpansAreTheOnlyChange(t *testing.T) {
	drops := droppedSample(4)
	ordinary := []string{"x ", "caf\u00e9 ", "na\u00efve ", "\u65e5\u672c ", "\ufb01le ", "\u0915\u093f\u0924\u093e\u092c "}
	rng := uint32(10596)
	next := func(n int) int { rng = rng*1103515245 + 12345; return int(rng>>16) % n }
	for trial := range 400 {
		var in, want strings.Builder
		for seg := range 6 {
			if seg%2 == 0 {
				o := ordinary[next(len(ordinary))]
				in.WriteString(o)
				want.WriteString(o)
				continue
			}
			tok := []string{"<|zq|>", "<<QZ>>"}[next(2)]
			for _, r := range tok {
				in.WriteRune(r)
				if next(3) == 0 {
					in.WriteString(drops[next(len(drops))])
				}
			}
			want.WriteString(map[string]string{"<|zq|>": "[ZQ]", "<<QZ>>": "[QZ]"}[tok])
		}
		if got := bluntFoldedWith(placeholderTokens, in.String()); got != want.String() {
			t.Fatalf("trial %d:\n in %+q\ngot %+q\nwant %+q", trial, in.String(), got, want.String())
		}
	}
}

// The view stays linear: a value of dropped characters, and one with many
// tokens, take well under quadratic time from n to 4n (a ratio of 16): the
// check is the growth, not a wall-clock budget, so a slow machine passes.
func TestTokenViewIsLinear(t *testing.T) {
	if raceEnabled {
		t.Skip("-race slows the loop by an order of magnitude and unevenly")
	}
	timeOf := func(v string) time.Duration {
		best := time.Duration(1 << 62)
		for range 3 {
			start := time.Now()
			bluntFolded(v)
			best = min(best, time.Since(start))
		}
		return best
	}
	for name, unit := range map[string]string{
		"all dropped": "\u0301\u200b\u0903\u0007\ufff9",
		"many tokens": "<|im_start|>a",
	} {
		small, large := timeOf(strings.Repeat(unit, 2500)), timeOf(strings.Repeat(unit, 10000))
		if large > 8*small+20*time.Millisecond {
			t.Errorf("%s: %v for n, %v for 4n", name, small, large)
		}
	}
}

// isPySpace is exactly the set pySpace spells, over every code point.
func TestIsPySpaceIsThePatternsSet(t *testing.T) {
	re := regexp.MustCompile(`^` + pySpace + `$`)
	for r := rune(0); r <= unicode.MaxRune; r++ {
		if r >= 0xd800 && r <= 0xdfff {
			continue
		}
		if isPySpace(r) != re.MatchString(string(r)) {
			t.Fatalf("U+%04X: isPySpace %v, pySpace %v", r, isPySpace(r), re.MatchString(string(r)))
		}
	}
}
