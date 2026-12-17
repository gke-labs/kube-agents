package main

import (
	"slices"
	"testing"

	"k8s.io/client-go/kubernetes/fake"

	"github.com/gke-labs/kube-agents/a2a/authcallout"
)

// The extra-audience list reaches the validator as written: an empty or padded
// item is not tidied away here but refused there, so a typo in the rendered env
// stops the callout instead of quietly serving a different audience set.
func TestParseExtraAudiencesKeepsWhatTheValidatorRefuses(t *testing.T) {
	cases := []struct {
		raw     string
		want    []string
		refused bool
	}{
		{"", nil, false},
		{"a2a-bus-sidecar", []string{"a2a-bus-sidecar"}, false},
		{"one,two", []string{"one", "two"}, false},
		{"one, two", []string{"one", " two"}, true},
		{"one,,two", []string{"one", "", "two"}, true},
		{"one,", []string{"one", ""}, true},
	}
	for _, tc := range cases {
		got := parseExtraAudiences(tc.raw)
		if !slices.Equal(got, tc.want) {
			t.Errorf("parseExtraAudiences(%q) = %q, want %q", tc.raw, got, tc.want)
		}
		_, err := authcallout.NewTokenValidator(fake.NewSimpleClientset(), "a2a-bus", got...)
		if (err != nil) != tc.refused {
			t.Errorf("NewTokenValidator with %q: err = %v, want refused=%v", tc.raw, err, tc.refused)
		}
	}
}
