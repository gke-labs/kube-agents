package controller

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

var updateProfileWorkerGolden = flag.Bool("update-profile-worker-golden", false, "rewrite testdata/profile-worker-templates.json from the current render")

// profileWorkerGoldenCases are the profiles the golden renders: the test
// profile as is, without model or turns, and with a tools image.
var profileWorkerGoldenCases = []struct {
	Name   string
	Mutate func(*agentv1alpha1.AgentProfile)
}{
	{"default", nil},
	{"no model or turns", func(p *agentv1alpha1.AgentProfile) { p.Spec.Harness.Model, p.Spec.Harness.MaxTurns = "", 0 }},
	{"tools", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "kubectl", Image: "registry.example/tools-kubectl:1"}}
	}},
}

type profileWorkerGolden struct {
	Name        string
	Pool        any
	JobTemplate any
}

func renderProfileWorkerGolden(t *testing.T) []profileWorkerGolden {
	t.Helper()
	agent := a2aTestAgent()
	var out []profileWorkerGolden
	for _, c := range profileWorkerGoldenCases {
		var mutate []func(*agentv1alpha1.AgentProfile)
		if c.Mutate != nil {
			mutate = append(mutate, c.Mutate)
		}
		p := testAgentProfile(agent.Namespace, "auditor", mutate...)
		out = append(out, profileWorkerGolden{
			Name:        c.Name,
			Pool:        buildProfilePool(agent, &p, "read", agentProfileServiceAccountName(&p, "read"), true),
			JobTemplate: buildProfileJobTemplateAt(agent, &p, "read", true, ""),
		})
	}
	return out
}

// TestAProfileWithoutAHarnessTypeRendersAsBefore: a profile's warm pool and
// Job template for a profile that doesn't set the harness type
// (testdata/profile-worker-templates.json), so a change to that render is
// seen. It was last regenerated when the default became core-agent, which
// added core-agent's persona render; that upgrade rolls each such warm pool
// once. Regenerate only for an intended change, with
// -update-profile-worker-golden.
func TestAProfileWithoutAHarnessTypeRendersAsBefore(t *testing.T) {
	got, err := json.MarshalIndent(renderProfileWorkerGolden(t), "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	got = append(got, '\n')
	path := filepath.Join("testdata", "profile-worker-templates.json")
	if *updateProfileWorkerGolden {
		if err := os.WriteFile(path, got, 0o644); err != nil {
			t.Fatal(err)
		}
		return
	}
	want, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != string(want) {
		t.Errorf("the profile worker render changed for a profile with no harness type; rerun with -update-profile-worker-golden only if that is intended")
	}
}

// TestProfileWorkerPodSpec_HasOneContainerAndNoSharedProcessNamespace: a
// profile worker's pod runs the worker container and no other, in the warm
// pool and in the Job template, for every profile the golden renders, with
// the persona and tools as image volumes or staged by init containers, and
// with kubectl routed through kube-proxy. No init container keeps running
// beside the worker (restartPolicy: Always), and the pod shares no process
// namespace. The bus admits one key for each profile pod, the key of the
// pod's worker container (a2a/authcallout/workerkey.go). A profile pod
// therefore runs the worker container alone.
func TestProfileWorkerPodSpec_HasOneContainerAndNoSharedProcessNamespace(t *testing.T) {
	agent := a2aTestAgent()
	for _, c := range profileWorkerGoldenCases {
		for _, imageVolumes := range []bool{true, false} {
			var mutate []func(*agentv1alpha1.AgentProfile)
			if c.Mutate != nil {
				mutate = append(mutate, c.Mutate)
			}
			p := testAgentProfile(agent.Namespace, "auditor", mutate...)
			unattended := unattendedProfile(agent, "auditor")
			if c.Mutate != nil {
				c.Mutate(&unattended)
			}
			specs := map[string]corev1.PodSpec{
				"the warm pool":               buildProfilePool(agent, &p, "read", agentProfileServiceAccountName(&p, "read"), imageVolumes).Spec.Template.Spec,
				"the Job template":            buildProfileJobTemplateAt(agent, &p, "read", imageVolumes, "").Spec,
				"the unattended Job template": buildProfileJobTemplate(agent, &unattended, imageVolumes, "a-public-key").Spec,
			}
			routed := buildProfileJobTemplateAt(agent, &p, "read", imageVolumes, "").Spec
			withProfileWorkerKubeProxy(&routed, agent, true)
			specs["the Job template routed through kube-proxy"] = routed

			for name, spec := range specs {
				where := fmt.Sprintf("%s of the %q profile (image volumes: %v)", name, c.Name, imageVolumes)
				if len(spec.Containers) != 1 || spec.Containers[0].Name != "worker" {
					names := make([]string, 0, len(spec.Containers))
					for _, container := range spec.Containers {
						names = append(names, container.Name)
					}
					t.Errorf("%s has the containers %v, want the worker container alone", where, names)
				}
				for _, init := range spec.InitContainers {
					if init.RestartPolicy != nil && *init.RestartPolicy == corev1.ContainerRestartPolicyAlways {
						t.Errorf("%s has the init container %q with restartPolicy: Always, which runs beside the worker", where, init.Name)
					}
				}
				if spec.ShareProcessNamespace != nil && *spec.ShareProcessNamespace {
					t.Errorf("%s sets shareProcessNamespace: true", where)
				}
			}
		}
	}
}
