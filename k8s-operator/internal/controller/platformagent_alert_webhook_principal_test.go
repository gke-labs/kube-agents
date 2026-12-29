package controller

import (
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// audienceVolumes names the volumes of pod that project a ServiceAccount
// token for audience, whichever source of the projection carries it.
func audienceVolumes(pod corev1.PodSpec, audience string) []string {
	var names []string
	for _, v := range pod.Volumes {
		if v.Projected == nil {
			continue
		}
		for _, src := range v.Projected.Sources {
			if src.ServiceAccountToken != nil && src.ServiceAccountToken.Audience == audience {
				names = append(names, v.Name)
			}
		}
	}
	return names
}

// The alert-webhook token is mounted in no container: with the switch on, no
// volume of the gateway pod, the A2A gateway or the callout projects the
// alert-webhook audience, and neither the gateway pod nor the A2A gateway
// names alert-webhook in a volume, a mount or an env. The callout names the
// audience in its list of extra audiences and nowhere else. The same walk
// finds the agent-api-auth audience's one volume, so it reads the field a
// projection is spelled in.
func TestNoRenderedVolumeProjectsTheAlertWebhookAudience(t *testing.T) {
	agent := triageWatchersTestAgent()
	if !slices.ContainsFunc(a2aIdentities(agent), func(id a2aIdentity) bool {
		return id.user == a2aAlertWebhookUser && id.audience == "a2a-bus-alert-webhook"
	}) {
		t.Fatalf("no %s principal on the alert-webhook audience renders; this test compares nothing", a2aAlertWebhookUser)
	}
	gatewayPod := renderGatewayPod(agent)
	if got := audienceVolumes(gatewayPod, "a2a-bus-agent-api-auth"); !slices.Equal(got, []string{triageWatchersBusTokenVolume}) {
		t.Fatalf("volumes projecting the agent-api-auth audience: %v, want %s alone; the walk reads the wrong field", got, triageWatchersBusTokenVolume)
	}
	callout := buildA2ACalloutDeployment(agent, "", 1).Spec.Template.Spec
	for name, pod := range map[string]corev1.PodSpec{
		"the gateway pod": gatewayPod,
		"the A2A gateway": buildA2AGatewayDeployment(agent).Spec.Template.Spec,
		"the callout":     callout,
	} {
		if got := audienceVolumes(pod, "a2a-bus-alert-webhook"); len(got) != 0 {
			t.Errorf("%s projects the alert-webhook audience in %v", name, got)
		}
	}
	renders := alertWebhookRenders(t, agent)
	for _, name := range []string{"the gateway pod", "the A2A gateway"} {
		if strings.Contains(renders[name], "alert-webhook") {
			t.Errorf("%s names alert-webhook", name)
		}
	}
	for _, c := range callout.Containers {
		for _, env := range c.Env {
			if env.Name != a2aCalloutExtraAudiencesEnvVar && strings.Contains(env.Value, "alert-webhook") {
				t.Errorf("the callout's %s names alert-webhook: %q", env.Name, env.Value)
			}
		}
		for _, m := range c.VolumeMounts {
			if strings.Contains(m.Name, "alert-webhook") || strings.Contains(m.MountPath, "alert-webhook") {
				t.Errorf("the callout mounts %s at %s", m.Name, m.MountPath)
			}
		}
	}
}

// A CR can't project the alert-webhook audience either, with the switch on: a
// CR volume that projects it, on either volume list and as any source of the
// projection, is stripped from the render, and so is each mount of it by a
// sidecar, an init container or extraVolumeMounts. The admission half of the
// same reservation is the webhook's
// (TestBusCredentialSourcesAreRefusedOnBothVolumeLists).
func TestACRCannotProjectTheAlertWebhookAudience(t *testing.T) {
	agent := triageWatchersTestAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		SidecarVolumes: []corev1.Volume{{Name: "innocuous-cache", VolumeSource: busSourceTokenProjection("a2a-bus-alert-webhook")}},
		ExtraVolumes: []corev1.Volume{{Name: "innocuous-extra", VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{Sources: []corev1.VolumeProjection{
			{ServiceAccountToken: &corev1.ServiceAccountTokenProjection{Audience: "vault", Path: "vault"}},
			{ServiceAccountToken: &corev1.ServiceAccountTokenProjection{Audience: "a2a-bus-alert-webhook", Path: "token"}},
		}}}}},
		ExtraVolumeMounts: []corev1.VolumeMount{{Name: "innocuous-extra", MountPath: "/x/extra"}},
		Sidecars: []corev1.Container{{Name: "nosy", Image: "busybox", VolumeMounts: []corev1.VolumeMount{
			{Name: "innocuous-cache", MountPath: "/x/by-source"},
		}}},
		InitContainers: []corev1.Container{{Name: "nosy-init", Image: "busybox", VolumeMounts: []corev1.VolumeMount{
			{Name: "innocuous-extra", MountPath: "/x/init-source"},
		}}},
	}
	for _, list := range [][]corev1.Volume{agent.Spec.Deployment.SidecarVolumes, agent.Spec.Deployment.ExtraVolumes} {
		for _, v := range list {
			if !a2aHasBusCredentialRoute(v) {
				t.Errorf("CR volume %q projects the alert-webhook audience and is not a bus credential route", v.Name)
			}
		}
	}
	pod := renderGatewayPod(agent)
	if got := audienceVolumes(pod, "a2a-bus-alert-webhook"); len(got) != 0 {
		t.Errorf("volumes projecting the alert-webhook audience survived the render: %v", got)
	}
	for _, v := range pod.Volumes {
		if v.Name == "innocuous-cache" || v.Name == "innocuous-extra" {
			t.Errorf("the CR's volume %s survived the render", v.Name)
		}
	}
	for _, list := range [][]corev1.Container{pod.InitContainers, pod.Containers} {
		for _, c := range list {
			for _, m := range c.VolumeMounts {
				if m.Name == "innocuous-cache" || m.Name == "innocuous-extra" {
					t.Errorf("container %s mounts %s at %s", c.Name, m.Name, m.MountPath)
				}
			}
		}
	}
	// The sidecar and the init container themselves render, so the loop
	// above walked the containers the CR sent the volumes to.
	for _, name := range []string{"nosy", "nosy-init"} {
		if _, ok := findContainer(pod, name); !ok {
			t.Errorf("the CR's container %s is not in the render; the mount check compared nothing for it", name)
		}
	}
}
