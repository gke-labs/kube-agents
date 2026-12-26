package controller

import (
	"bufio"
	"bytes"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	utilyaml "k8s.io/apimachinery/pkg/util/yaml"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Every claim the chart creates, a standalone PersistentVolumeClaim or one a
// StatefulSet template gives its Pods, is a managed claim: a PlatformAgent
// volume source may not name it. Over the chart renders
// tests/test_quota_preflight.py writes and runs this test on (chartRendersEnv),
// at least one of which enables a workload with a claim template.
func TestTheChartsClaimsAreManagedClaims(t *testing.T) {
	dir := os.Getenv(chartRendersEnv)
	if dir == "" {
		t.Skipf("%s is unset; tests/test_quota_preflight.py renders the chart and runs this test", chartRendersEnv)
	}
	cases, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	total := 0
	for _, c := range cases {
		manifest, err := os.ReadFile(filepath.Join(dir, c.Name(), "manifest.yaml"))
		if err != nil {
			t.Fatal(err)
		}
		var claims []string
		agentName := "platform-agent"
		reader := utilyaml.NewYAMLReader(bufio.NewReader(bytes.NewReader(manifest)))
		for {
			doc, err := reader.Read()
			if errors.Is(err, io.EOF) {
				break
			}
			if err != nil {
				t.Fatal(err)
			}
			var head struct {
				Kind     string `json:"kind"`
				Metadata struct {
					Name string `json:"name"`
				} `json:"metadata"`
			}
			if err := yaml.Unmarshal(doc, &head); err != nil {
				t.Fatal(err)
			}
			switch head.Kind {
			case "PlatformAgent":
				agentName = head.Metadata.Name
			case "PersistentVolumeClaim":
				claims = append(claims, head.Metadata.Name)
			case "StatefulSet":
				var s appsv1.StatefulSet
				if err := yaml.Unmarshal(doc, &s); err != nil {
					t.Fatal(err)
				}
				claims = append(claims, statefulSetClaimNames(&s)...)
			}
		}
		for _, claim := range claims {
			total++
			if !agentv1alpha1.ManagedClaimName(agentName, claim) {
				t.Errorf("%s: the chart creates the claim %q, and it is not a managed claim", c.Name(), claim)
			}
		}
	}
	if total == 0 {
		t.Fatalf("no render in %s creates a claim; the coverage has nothing to check", dir)
	}
	fmt.Printf("checked %d chart claims over %d renders\n", total, len(cases))
}
