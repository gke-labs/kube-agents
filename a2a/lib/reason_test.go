package lib

import (
	"strings"
	"testing"
)

func TestReasonToken(t *testing.T) {
	t.Parallel()

	cases := []struct {
		name string
		in   string
		want string
	}{
		{name: "no prefix", in: "session pod exited without a terminal event", want: ""},
		{name: "bare token", in: "reason: capability-refused", want: "capability-refused"},
		{name: "token with detail", in: "reason: queue-timeout - waited 10m with stderr", want: "queue-timeout"},
		{name: "token terminated by newline", in: "reason: write-refused\nnext line", want: "write-refused"},
		{name: "token terminated by unicode space", in: "reason: deadline-exceeded\u00a0detail", want: "deadline-exceeded"},
		{name: "empty after prefix", in: "reason: ", want: ReasonTokenMalformed},
		{name: "leading space after prefix", in: "reason:  leading-space", want: ReasonTokenMalformed},
		{name: "invalid punctuation", in: "reason: bad/token!chars - detail", want: ReasonTokenMalformed},
		{name: "non-ascii token", in: "reason: ünïcode", want: ReasonTokenMalformed},
		{name: "exact cap", in: "reason: " + strings.Repeat("a", ReasonTokenCap), want: strings.Repeat("a", ReasonTokenCap)},
		{name: "over cap", in: "reason: " + strings.Repeat("a", ReasonTokenCap+1), want: ReasonTokenMalformed},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			if got := ReasonToken(tc.in); got != tc.want {
				t.Errorf("ReasonToken(%q) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}
}
