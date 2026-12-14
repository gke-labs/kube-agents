package answerscrub

import (
	"regexp"
	"strings"
	"testing"
)

// round2AuthorizationKeyPattern is the raw-text check round 2 of #8799
// shipped, kept here only as an oracle: the normalised check that replaced
// it must accept every tail it accepted.
var round2AuthorizationKeyPattern = regexp.MustCompile("(?i)authorization[*_`]*\\\\?[\"']?[ \t*_`]*[:=][ \t*_`]*\\\\?[\"']?[ \t*_`]*$")

func round2AuthorizationKey(s string, at int) bool {
	tail := s[max(0, at-authHeaderLeadWindow):at]
	if i := strings.LastIndexByte(tail, '\n'); i >= 0 {
		tail = tail[i+1:]
	}
	return round2AuthorizationKeyPattern.MatchString(tail)
}

// authorizationKeyTails is a corpus of lines up to a scheme word: key
// spellings and leads, emphasis and code marks on each side of the key and
// of the separator, paired and unpaired, quotes and escapes, parentheticals,
// arrows and spacing.
func authorizationKeyTails() []string {
	leads := []string{"", "- ", "| ", "proxy-"}
	keys := []string{"Authorization", "authorization", "AUTHORIZATION"}
	marks := []string{"", "*", "**", "_", "__", "`", "***", "*_"}
	quotes := []string{"", `"`, `'`, `\"`}
	paren := []string{"", " (prod)", " (staging env)"}
	seps := []string{":", "=", " :", ": ", " = ", " ->", " =>", " →"}
	gaps := []string{" ", ""}
	var out []string
	for _, l := range leads {
		for _, k := range keys {
			for _, m1 := range marks {
				for _, q := range quotes {
					for _, p := range paren {
						for _, sep := range seps {
							for _, m2 := range marks {
								for _, g := range gaps {
									// The key's opening mark pairs with the
									// one after it, before or after the separator.
									out = append(out,
										l+m1+q+k+p+q+m1+sep+m2+g,
										l+m1+q+k+p+sep+q+m1+g+m2,
										// Unpaired marks: one between the key
										// and its separator, one opening the key.
										l+q+k+p+q+m1+sep+g+m2,
										l+m1+q+k+p+q+sep+g+m2,
									)
								}
							}
						}
					}
				}
			}
		}
	}
	return out
}

// Every tail round 2's raw check accepted, the normalised check accepts too.
// What it adds is a parenthetical or an arrow (what normalizeMarkdown reads
// through and round 2 did not), listed so a new addition is a decision.
//
// The whole corpus runs in a plain build. Under -race, which CI's a2a job
// uses and which slows the regexps by an order of magnitude, every 7th line
// runs instead: 7 shares no factor with the corpus's dimensions, so the
// sample still cycles through every spelling, mark, separator and gap.
func TestTheAuthorizationKeyCheckAcceptsEveryRound2Form(t *testing.T) {
	largeInput(t)
	tails := authorizationKeyTails()
	stride := 1
	if raceEnabled {
		stride = 7
	}
	lost, added, ran := 0, 0, 0
	for i := 0; i < len(tails); i += stride {
		tail := tails[i]
		ran++
		s := tail + "Bearer synthetic-wrap-"
		old, now := round2AuthorizationKey(s, len(tail)), afterAuthorizationKeyMarked(s, len(tail))
		if old && !now {
			lost++
			if lost <= 10 {
				t.Errorf("round 2 accepted %q, the normalised check refuses it", tail)
			}
		}
		if now && !old {
			added++
			if !strings.Contains(tail, "(") && !strings.ContainsAny(tail, "→") && !strings.Contains(tail, "->") && !strings.Contains(tail, "=>") {
				t.Errorf("the normalised check adds %q, which holds no parenthetical or arrow", tail)
			}
		}
	}
	if lost > 0 {
		t.Errorf("%d of %d tails round 2 accepted are refused", lost, ran)
	}
	if added == 0 {
		t.Errorf("the normalised check adds nothing over round 2: the parenthetical and arrow forms are missing")
	}
	t.Logf("%d of %d tails run; %d added (parenthetical or arrow)", ran, len(tails), added)
}

func FuzzTheAuthorizationKeyCheckAcceptsEveryRound2Form(f *testing.F) {
	for _, s := range []string{"Authorization: ", "**Authorization:** ", "`Authorization`: ", "Authorization`: ", "Authorization: *", "- **Authorization (x)** -> "} {
		f.Add(s)
	}
	f.Fuzz(func(t *testing.T, tail string) {
		if strings.ContainsAny(tail, "\n\r") {
			return
		}
		s := tail + "Bearer synthetic-wrap-"
		if round2AuthorizationKey(s, len(tail)) && !afterAuthorizationKeyMarked(s, len(tail)) {
			t.Fatalf("round 2 accepted %q, the normalised check refuses it", tail)
		}
	})
}
