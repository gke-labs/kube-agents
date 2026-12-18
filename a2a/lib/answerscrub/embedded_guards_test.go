package answerscrub

import (
	"fmt"
	"strings"
	"testing"
)

// brokenLineThenSecret is a broken line ending in a data key's colon (or a
// stringData key's), then a Secret on the lines after it. Scanned in one piece
// as cut-short JSON (jsonSecretScan), the Secret is an object two levels
// inside a data block, so its own kind is read as one of that block's pairs
// and its password is not taken. Only a decode that starts at the line the
// Secret opens on reads it.
func brokenLineThenSecret(t *testing.T, opening string) string {
	t.Helper()
	text := opening + "\n" + secretJSON(t, "Opaque", map[string]string{"password": synthEveryA})
	// The tests below pin the guards that make the line-by-line tries run,
	// so they mean something only while the one-piece scan misses this
	// Secret. If it learns to read it, find another input that only the tries
	// can read.
	c := toolResultCollector{set: &Seen{}}
	c.jsonSecretScan(text)
	if c.set.Has(synthEveryA) {
		t.Fatal("the one-piece scan now reads this Secret, so the test no longer holds the guard; pick an input it still misses")
	}
	return text
}

// A text that opens with a brace but isn't one JSON value is scanned whole as
// cut-short JSON, and its lines are then tried as values of their own
// (toolResultCollector.text marks it embedded). The whole-text scan misses a
// Secret after a first line ending in a data or stringData key's colon
// (brokenLineThenSecret), so only those tries read it (#8924).
func TestASecretAfterABrokenFirstLineIsReadAsAValueOfItsOwn(t *testing.T) {
	for name, opening := range map[string]string{
		"after a first line ending in a data key's colon":       "{\"data\":",
		"after a first line ending in a stringData key's colon": "{\"x\": 1, \"stringData\":",
	} {
		t.Run(name, func(t *testing.T) {
			stdout := brokenLineThenSecret(t, opening)
			var s Seen
			s.CollectToolResult(stdoutResult(t, stdout))
			if !s.Has(synthEveryA) {
				t.Errorf("the Secret's value is not tracked: the text's lines were not tried as values of their own")
			}
		})
	}
}

// embeddedJSON tries several lines that open a value, up to
// toolResultEmbeddedStarts, before it scans the rest in one piece. After a
// few lines that decode, the same broken line and Secret are read only by
// trying the line the Secret opens on (#8924). Three decoded lines as well as
// one, so a cap of two or three fails too.
func TestASecretAfterAFewDecodedLinesAndABrokenOneIsTriedOnItsOwn(t *testing.T) {
	for _, decoded := range []int{1, 3} {
		t.Run(fmt.Sprintf("after %d decoded lines", decoded), func(t *testing.T) {
			stdout := "events:\n" + strings.Repeat("{\"n\":1}\nnext\n", decoded) + brokenLineThenSecret(t, "{\"data\":")
			var s Seen
			s.CollectToolResult(stdoutResult(t, stdout))
			if !s.Has(synthEveryA) {
				t.Errorf("the Secret's value is not tracked: its line was scanned with the rest instead of tried on its own")
			}
		})
	}
}
