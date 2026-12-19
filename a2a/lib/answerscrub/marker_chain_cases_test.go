package answerscrub

import (
	"strings"
	"testing"
)

// Runs glued onto a marker, after a "]": a token-shaped run after a run
// that is not one is still taken. Every value is synthetic.
func TestGluedRunsAfterAMarker(t *testing.T) {
	for _, c := range []struct {
		name, in string
		gone     []string
		kept     []string
	}{
		{"case 1", "token=[redacted]]short]Gh56Ij78Kl", []string{"Gh56Ij78Kl"}, []string{"token="}},
		{"case 3", "a=[redacted]]word]other and more", nil, []string{"word]other and more"}},
	} {
		t.Run(c.name, func(t *testing.T) {
			got := executorScrub(c.in)
			for _, g := range c.gone {
				if strings.Contains(got, g) {
					t.Errorf("%q stayed visible: %q", g, got)
				}
			}
			for _, k := range c.kept {
				if !strings.Contains(got, k) {
					t.Errorf("%q was taken: %q", k, got)
				}
			}
			if g := gatewayScrub(got); g != got {
				t.Errorf("the gateway's pass changed it: %q -> %q", got, g)
			}
		})
	}
}
