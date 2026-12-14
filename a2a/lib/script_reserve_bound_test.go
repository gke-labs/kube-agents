package lib

import (
	"os"
	"strconv"
	"strings"
	"testing"
)

// The dispatcher refuses a config whose script share is past
// MaxScriptReserve and keeps its last good one (#9351), so the
// PlatformAgent CRD must refuse the same values: a CRD maximum above this
// one would let an install render a config no dispatcher takes.
func TestMaxScriptReserveIsTheCRDsMaximum(t *testing.T) {
	raw, err := os.ReadFile("../../k8s-operator/config/crd/bases/kubeagents.x-k8s.io_platformagents.yaml")
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(string(raw), "\n")
	found := false
	for i, line := range lines {
		if strings.TrimSpace(line) != "scriptReserve:" {
			continue
		}
		found = true
		indent := len(line) - len(strings.TrimLeft(line, " "))
		bounds := map[string]int{}
		for _, l := range lines[i+1:] {
			if strings.TrimSpace(l) != "" && len(l)-len(strings.TrimLeft(l, " ")) <= indent {
				break
			}
			for _, key := range []string{"maximum", "minimum"} {
				if v, ok := strings.CutPrefix(strings.TrimSpace(l), key+": "); ok {
					bounds[key], _ = strconv.Atoi(v)
				}
			}
		}
		if got, ok := bounds["maximum"]; !ok || got != MaxScriptReserve {
			t.Errorf("the CRD's scriptReserve maximum is %d (%v), MaxScriptReserve %d", got, ok, MaxScriptReserve)
		}
		if got, ok := bounds["minimum"]; !ok || got != 0 {
			t.Errorf("the CRD's scriptReserve minimum is %d (%v), want 0 as Validate", got, ok)
		}
	}
	if !found {
		t.Fatal("the CRD has no scriptReserve field")
	}
}
