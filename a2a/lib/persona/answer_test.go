package persona

import (
	"strings"
	"testing"
)

// An answer contract loads as written, and a manifest without one loads
// with a nil Answer.
func TestAnAnswerContractLoads(t *testing.T) {
	dir := copyExample(t)
	p, err := Load(dir)
	if err != nil {
		t.Fatal(err)
	}
	if p.Manifest.Answer != nil {
		t.Fatalf("the example declares no contract, got %+v", p.Manifest.Answer)
	}
	replaceIn(t, dir, ManifestFile, "requires:", "answer:\n  opensWith: [\"Yes:\", \"Not that I can find\", \"Partly:\", \"[SILENT]\"]\nrequires:")
	p, err = Load(dir)
	if err != nil {
		t.Fatal(err)
	}
	if p.Manifest.Answer == nil || strings.Join(p.Manifest.Answer.OpensWith, "|") != "Yes:|Not that I can find|Partly:|[SILENT]" {
		t.Fatalf("answer = %+v", p.Manifest.Answer)
	}
}

// An opening the worker could never match is refused at load rather than
// refusing every answer at run time, and so is a contract with no openings
// or more than the limit, or an unknown key under answer.
func TestAnAnswerContractIsValidated(t *testing.T) {
	for name, c := range map[string]struct{ answer, want string }{
		"no openings":         {"answer:\n  opensWith: []\n", "answer.opensWith: is required in answer"},
		"no opensWith":        {"answer: {}\n", "answer.opensWith: is required in answer"},
		"too many":            {"answer:\n  opensWith: [a, b, c, d, e, f, g, h, i]\n", "has 9 openings; the limit is 8"},
		"empty":               {"answer:\n  opensWith: [\"\"]\n", "answer.opensWith[0]: is empty"},
		"too long":            {"answer:\n  opensWith: [\"" + strings.Repeat("x", 81) + "\"]\n", "is 81 bytes; the limit is 80"},
		"line break":          {"answer:\n  opensWith: [\"Yes:\\nNo\"]\n", "holds a line break"},
		"leading space":       {"answer:\n  opensWith: [\" Yes:\"]\n", "starts or ends with space"},
		"trailing space":      {"answer:\n  opensWith: [\"Yes: \"]\n", "starts or ends with space"},
		"byte-order mark":     {"answer:\n  opensWith: [\"\ufeffYes:\"]\n", "holds an invisible character"},
		"zero-width space":    {"answer:\n  opensWith: [\"\u200bYes:\"]\n", "holds an invisible character"},
		"trailing zero-width": {"answer:\n  opensWith: [\"Yes:\u200b\"]\n", "holds an invisible character"},
		"inner zero-width":    {"answer:\n  opensWith: [\"Not\u200b that I can find\"]\n", "holds an invisible character"},
		"emphasis":            {"answer:\n  opensWith: [\"**Yes:**\"]\n", "holds '*' or '_'"},
		"inner underscore":    {"answer:\n  opensWith: [\"not_found\"]\n", "holds '*' or '_'"},
		"straight quote":      {"answer:\n  opensWith: ['\"Yes:']\n", "starts with a mark the worker drops"},
		"curly quote":         {"answer:\n  opensWith: [\"\u201cYes:\"]\n", "starts with a mark the worker drops"},
		"repeat":              {"answer:\n  opensWith: [\"Yes:\", \"Yes:\"]\n", "answer.opensWith[1]: \"Yes:\" repeats"},
		"unknown answer key":  {"answer:\n  opensWith: [\"Yes:\"]\n  pattern: \".*\"\n", "unknown field \"pattern\""},
	} {
		t.Run(name, func(t *testing.T) {
			dir := copyExample(t)
			replaceIn(t, dir, ManifestFile, "requires:", c.answer+"requires:")
			_, err := Load(dir)
			if err == nil || !IsInvalid(err) {
				t.Fatalf("Load = %v, want a validation error", err)
			}
			if !strings.Contains(err.Error(), c.want) {
				t.Errorf("error does not say %q:\n%v", c.want, err)
			}
		})
	}
}

// OpensAsDeclared reads the first non-empty line only, trimmed and with the
// opening marks dropped from its start, and compares case-sensitively.
func TestOpensAsDeclared(t *testing.T) {
	opens := []string{"Yes:", "Not that I can find", "Partly:", "[SILENT]"}
	for answer, want := range map[string]bool{
		"Yes: it has.":                         true,
		"Not that I can find.":                 true,
		"Not that I can find: nothing here":    true,
		"Partly: one of two.":                  true,
		"[SILENT]":                             true,
		"**Yes:** it has.":                     true,
		"\"Yes: it has.\"":                     true,
		"**\"Partly: one.\"**":                 true,
		"\u201cYes: it has.\u201d":             true,
		"_Yes:_ it has.":                       true,
		"**Yes**: it has.":                     true,
		"__Partly__: one.":                     true,
		"\ufeffYes: after a byte-order mark":   true,
		"\u200b Yes: after a zero-width space": true,
		"\n \t\n  Yes: after blank lines":      true,
		"yes: it has.":                         false,
		"Here is what I found.\nYes: it is":    false,
		"I checked. Yes: it has.":              false,
		"Let's carefully verify.\nPartly:":     false,
		"> Yes: quoted as a block":             false,
		"":                                     false,
		"\n\n":                                 false,
	} {
		if got := OpensAsDeclared(answer, opens); got != want {
			t.Errorf("OpensAsDeclared(%q) = %v, want %v", answer, got, want)
		}
	}
	if OpensAsDeclared("Yes: it has.", nil) {
		t.Error("an empty contract matched an answer")
	}
}
