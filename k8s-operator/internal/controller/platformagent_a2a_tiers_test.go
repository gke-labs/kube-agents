package controller

import (
	"context"
	"encoding/json"
	"errors"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func testTier(name, mode string) agentv1alpha1.Tier {
	return agentv1alpha1.Tier{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "test-ns"},
		Spec:       agentv1alpha1.TierSpec{Mode: mode},
	}
}

// The tiers file carries every Tier by name and mode, sorted, and leaves out
// one being deleted. Its shape is what capability.ParseTierFile reads: one
// key, `tiers`, of {name, mode}.
func TestTheTiersConfigMapListsEveryTierSortedByName(t *testing.T) {
	agent := a2aTestAgent()
	gone := testTier("gone", agentv1alpha1.TierModeInteractive)
	gone.DeletionTimestamp = &metav1.Time{Time: time.Now()}
	cm, err := buildA2ATiersConfigMap(agent, []agentv1alpha1.Tier{
		testTier("unattended", agentv1alpha1.TierModeUnattended),
		testTier("oncall", agentv1alpha1.TierModeInteractive),
		testTier("read", agentv1alpha1.TierModeInteractive),
		gone,
	})
	if err != nil {
		t.Fatal(err)
	}
	if cm.Name != agent.Name+"-a2a-tiers" || cm.Namespace != agent.Namespace {
		t.Fatalf("name %s/%s", cm.Namespace, cm.Name)
	}
	var f map[string][]map[string]string
	if err := json.Unmarshal([]byte(cm.Data[a2aTiersKey]), &f); err != nil {
		t.Fatal(err)
	}
	want := []map[string]string{
		{"name": "oncall", "mode": "interactive"},
		{"name": "read", "mode": "interactive"},
		{"name": "unattended", "mode": "unattended"},
	}
	if len(f) != 1 || len(f["tiers"]) != len(want) {
		t.Fatalf("file %v", f)
	}
	for i, w := range want {
		if f["tiers"][i]["name"] != w["name"] || f["tiers"][i]["mode"] != w["mode"] || len(f["tiers"][i]) != 2 {
			t.Errorf("tier %d = %v, want %v", i, f["tiers"][i], w)
		}
	}
	empty, err := buildA2ATiersConfigMap(agent, nil)
	if err != nil || empty.Data[a2aTiersKey] != "{\n  \"tiers\": []\n}\n" {
		t.Errorf("no tiers renders %q, %v; want an empty list, which serves the compiled-in tiers", empty.Data[a2aTiersKey], err)
	}
}

// The verifier, the gateway and the callout each mount the tiers ConfigMap,
// optionally and as a directory (so an edit reaches the file), and point
// A2A_TIERS_FILE at it.
// The three tier checkers, plus the broker and the dispatcher (#6091), which
// key the report credential on a tier's mode: each mounts the same tiers file
// the same way, so all of them judge a tier from one table.
func TestEveryTierReaderMountsTheTiersFile(t *testing.T) {
	agent := a2aTestAgent()
	for name, tc := range map[string]struct {
		spec      corev1.PodSpec
		container string
	}{
		"verifier":   {buildA2AVerifierDeployment(agent).Spec.Template.Spec, a2aVerifierContainerName},
		"gateway":    {buildA2AGatewayDeployment(agent).Spec.Template.Spec, a2aGatewayContainerName},
		"callout":    {buildA2ACalloutDeployment(agent, "", 1).Spec.Template.Spec, "callout"},
		"broker":     {buildCredentialProxyDeploymentForPlugins(agent, "hash", nil, allBrokerCallersOwned, credentialProxyProfileConfig{}, false).Spec.Template.Spec, credentialProxyContainerName},
		"dispatcher": {buildA2ADispatcherDeployment(agent).Spec.Template.Spec, a2aDispatcherContainerName},
	} {
		volumes := 0
		for i := range tc.spec.Volumes {
			if tc.spec.Volumes[i].Name == a2aTiersVolume {
				volumes++
			}
		}
		if volumes != 1 {
			t.Errorf("%s: %d volumes named %s, want exactly 1", name, volumes, a2aTiersVolume)
		}
		var vol *corev1.Volume
		for i := range tc.spec.Volumes {
			if tc.spec.Volumes[i].Name == a2aTiersVolume {
				vol = &tc.spec.Volumes[i]
			}
		}
		if vol == nil || vol.ConfigMap == nil || vol.ConfigMap.Name != agent.Name+"-a2a-tiers" ||
			vol.ConfigMap.Optional == nil || !*vol.ConfigMap.Optional {
			t.Errorf("%s: tiers volume %+v, want the optional %s-a2a-tiers ConfigMap", name, vol, agent.Name)
		}
		var c *corev1.Container
		for i := range tc.spec.Containers {
			if tc.spec.Containers[i].Name == tc.container {
				c = &tc.spec.Containers[i]
			}
		}
		if c == nil {
			t.Fatalf("%s: no container %s", name, tc.container)
		}
		var mount *corev1.VolumeMount
		for i := range c.VolumeMounts {
			if c.VolumeMounts[i].Name == a2aTiersVolume {
				mount = &c.VolumeMounts[i]
			}
		}
		if mount == nil || mount.MountPath != a2aTiersMountPath || mount.SubPath != "" || !mount.ReadOnly {
			t.Errorf("%s: tiers mount %+v, want %s, read-only, with no subPath", name, mount, a2aTiersMountPath)
		}
		env := ""
		for _, e := range c.Env {
			if e.Name == a2aTiersFileEnvVar {
				env = e.Value
			}
		}
		if env != a2aTiersMountPath+"/"+a2aTiersKey {
			t.Errorf("%s: %s = %q", name, a2aTiersFileEnvVar, env)
		}
	}
}

// A CR's spec.deployment.env can't repoint the broker's tier table: the name
// is reserved, so the broker keeps reading the file the operator rendered and
// a CR can't choose which tiers count as unattended (#6091).
func TestACRCannotRepointTheBrokersTiersFile(t *testing.T) {
	agent := a2aTestAgent()
	if agent.Spec.Deployment == nil {
		agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{}
	}
	agent.Spec.Deployment.Env = append(agent.Spec.Deployment.Env, corev1.EnvVar{Name: a2aTiersFileEnvVar, Value: "/tmp/chosen-tiers.json"})
	var values []string
	for _, e := range buildCredentialProxyEnv(agent) {
		if e.Name == a2aTiersFileEnvVar {
			values = append(values, e.Value)
		}
	}
	if want := a2aTiersMountPath + "/" + a2aTiersKey; len(values) != 1 || values[0] != want {
		t.Errorf("broker %s = %q, want only %q", a2aTiersFileEnvVar, values, want)
	}
}

// listFailsOnTiers fails every Tier list, as a role without the verb (or an
// informer that would never sync) does.
type listFailsOnTiers struct {
	client.Client
	lists int
}

func (c *listFailsOnTiers) List(ctx context.Context, list client.ObjectList, opts ...client.ListOption) error {
	if _, ok := list.(*agentv1alpha1.TierList); ok {
		c.lists++
		return apierrors.NewForbidden(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "tiers"}, "", errors.New("denied"))
	}
	return c.Client.List(ctx, list, opts...)
}

// A role that can't read Tiers (#1009's case: the operator deployed ahead of
// its ClusterRole) doesn't stall the reconcile: with tiersUnreadable set, the
// tiers file renders an empty list without listing. Without the flag, a
// Forbidden list is an error, not an empty file, so a role gap isn't
// mistaken for "no tiers defined".
func TestAnUnreadableTierRoleRendersAnEmptyTiersFileWithoutListing(t *testing.T) {
	agent := a2aTestAgent()
	r, cl, _ := a2aGateTestReconciler(t, agent)
	failing := &listFailsOnTiers{Client: cl}
	r.Client = failing
	r.tiersUnreadable = true
	if _, err := r.applyA2ATiers(context.Background(), agent, nil); err != nil {
		t.Fatalf("applyA2ATiers with tiersUnreadable: %v", err)
	}
	if failing.lists != 0 {
		t.Errorf("listed Tiers %d times under tiersUnreadable", failing.lists)
	}
	var cm corev1.ConfigMap
	if err := cl.Get(context.Background(), client.ObjectKey{Namespace: agent.Namespace, Name: a2aTiersName(agent)}, &cm); err != nil {
		t.Fatalf("the tiers ConfigMap: %v", err)
	}
	if cm.Data[a2aTiersKey] != "{\n  \"tiers\": []\n}\n" {
		t.Errorf("tiers file %q, want an empty list", cm.Data[a2aTiersKey])
	}
	r.tiersUnreadable = false
	if _, err := r.applyA2ATiers(context.Background(), agent, nil); err == nil {
		t.Error("a Forbidden Tier list without the flag rendered a file; it should fail the reconcile")
	}
}
