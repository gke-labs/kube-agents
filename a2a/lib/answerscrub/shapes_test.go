package answerscrub

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

type credentialShapeCase struct {
	ID     string   `json:"id"`
	Text   string   `json:"text"`
	Expect string   `json:"expect"`
	Secret string   `json:"secret"`
	Scope  []string `json:"scope"`
}

type credentialShapesFixture struct {
	Version int                   `json:"version"`
	Cases   []credentialShapeCase `json:"cases"`
}

// TestScrubAnswerCredentialShapes holds the answer scrubber to the shared
// credential-shapes fixture (tests/conformance/fixtures/credential-shapes.json).
//
// Every case scoped "answer" is checked against the fixture's contract:
//   - for a "redact" case: the secret and every 8-character fragment of it must
//     not survive in the scrubbed output.
//   - for a "keep" case: the text must emerge byte-identical.
func TestScrubAnswerCredentialShapes(t *testing.T) {
	const fragmentLength = 8

	fixturePath := filepath.Join("..", "..", "..", "tests", "conformance", "fixtures", "credential-shapes.json")
	data, err := os.ReadFile(fixturePath)
	if err != nil {
		t.Fatalf("read credential-shapes fixture %s: %v", fixturePath, err)
	}

	var fixture credentialShapesFixture
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatalf("unmarshal fixture %s: %v", fixturePath, err)
	}

	answerCases := 0
	for _, tc := range fixture.Cases {
		if !slices.Contains(tc.Scope, "answer") {
			continue
		}
		answerCases++

		t.Run(tc.ID, func(t *testing.T) {
			got := Scrub(tc.Text, nil)

			switch tc.Expect {
			case "keep":
				if got != tc.Text {
					t.Fatalf("keep case %q altered:\nGOT:\n%s\nWANT:\n%s", tc.ID, got, tc.Text)
				}
			case "redact":
				if tc.Secret == "" {
					t.Fatalf("redact case %q specifies no secret", tc.ID)
				}
				if strings.Contains(got, tc.Secret) {
					t.Fatalf("exact secret %q survived in scrubbed output:\n%s", tc.Secret, got)
				}
				if len(tc.Secret) < fragmentLength {
					return
				}
				for i := 0; i <= len(tc.Secret)-fragmentLength; i++ {
					frag := tc.Secret[i : i+fragmentLength]
					if strings.Contains(got, frag) {
						t.Fatalf("secret fragment %q survived in scrubbed output:\n%s", frag, got)
					}
				}
			default:
				t.Fatalf("unknown expect value %q in case %q", tc.Expect, tc.ID)
			}
		})
	}

	if answerCases == 0 {
		t.Fatal("expected at least one case scoped 'answer' in credential-shapes fixture")
	}
}
