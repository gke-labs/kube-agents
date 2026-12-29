package controller

import (
	"encoding/json"
	"reflect"
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// triageWatchersFixturePath is the map with the watchers' submit on, which the
// callout parses in its own test (a2a/authcallout: triage_watchers_contract_test.go).
const triageWatchersFixturePath = "../../../a2a/authcallout/testdata/rendered-identity-map-triage-watchers.json"

// withTriageWatcherSubmit sets spec.harness.tuning.triage.watcherSubmit.
func withTriageWatcherSubmit(agent *agentv1alpha1.PlatformAgent, on bool) {
	if agent.Spec.Harness == nil {
		agent.Spec.Harness = &agentv1alpha1.HarnessSpec{}
	}
	if agent.Spec.Harness.Tuning == nil {
		agent.Spec.Harness.Tuning = &agentv1alpha1.TuningSpec{}
	}
	agent.Spec.Harness.Tuning.Triage = &agentv1alpha1.TriageTuning{WatcherSubmit: ptr.To(on)}
}

// triageWatchersTestAgent is a2aTestAgent with the watchers' submit on.
func triageWatchersTestAgent() *agentv1alpha1.PlatformAgent {
	agent := a2aTestAgent()
	withTriageWatcherSubmit(agent, true)
	return agent
}

// triageEnv is the value of the one env entry named name, and how many there are.
func triageEnv(env []corev1.EnvVar, name string) (string, int) {
	value, n := "", 0
	for _, e := range env {
		if e.Name == name {
			value, n = e.Value, n+1
		}
	}
	return value, n
}

// mapEntry is id as the map renders it, without the render's additions.
func mapEntry(id a2aIdentity) a2aAuthMapIdentity {
	return a2aAuthMapIdentity{ServiceAccount: id.serviceAccount, Audience: id.audience, User: id.user, Account: id.account,
		Grants: a2aAuthMapGrants{Publish: id.publish, Subscribe: id.subscribe}, Narrowing: id.narrowing}
}

// triageMapEntries decodes the rendered map and returns the entries keyed on
// the agent-api-auth audience, and the whole entry list.
func triageMapEntries(t *testing.T, agent *agentv1alpha1.PlatformAgent) ([]a2aAuthMapIdentity, []a2aAuthMapIdentity, string) {
	t.Helper()
	cm, _ := singleA2AAuthMapShard(t, agent, nil)
	rendered := cm.Data[a2aAuthMapKey]
	var doc a2aAuthMapDocument
	if err := json.Unmarshal([]byte(rendered), &doc); err != nil {
		t.Fatalf("decoding the rendered map: %v", err)
	}
	var withAudience []a2aAuthMapIdentity
	for _, id := range doc.Identities {
		if id.Audience != "" {
			withAudience = append(withAudience, id)
		}
	}
	return withAudience, doc.Identities, rendered
}

// The switch off, or unset, renders none of it: no map entry, no audience key
// anywhere in the map, no callout or gateway env, and a gateway pod with no
// token volume, no agent-api-auth mount or env of the feature's. And false is
// unset: the two render the same objects, which is what holds an install that
// never set the field where it was.
func TestTheTriageWatcherSubmitSwitchOffRendersNothing(t *testing.T) {
	// Both with a harness block, so the one difference is the field.
	unset := a2aTestAgent()
	unset.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{}}
	off := a2aTestAgent()
	withTriageWatcherSubmit(off, false)
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{"unset": unset, "false": off} {
		if triageWatcherSubmitEnabled(agent) {
			t.Fatalf("%s: the switch reads on", name)
		}
		entries, _, rendered := triageMapEntries(t, agent)
		if len(entries) != 0 || strings.Contains(rendered, `"audience"`) {
			t.Errorf("%s: the map carries an audience entry or key: %v", name, entries)
		}
		for _, id := range a2aIdentities(agent) {
			if id.user == a2aTriageWatchersUser || id.user == a2aAlertWebhookUser {
				t.Errorf("%s: %s is a principal with the switch off", name, id.user)
			}
		}
		callout := buildA2ACalloutDeployment(agent, "", 1).Spec.Template.Spec.Containers[0]
		if _, n := triageEnv(callout.Env, a2aCalloutExtraAudiencesEnvVar); n != 0 {
			t.Errorf("%s: the callout carries %s", name, a2aCalloutExtraAudiencesEnvVar)
		}
		gw := containerByName(t, buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers, "gateway")
		for _, env := range []string{a2aTriggerEventKindsEnvVar, a2aTriggerThreadSourcesEnvVar} {
			if _, n := triageEnv(gw.Env, env); n != 0 {
				t.Errorf("%s: the gateway carries %s", name, env)
			}
		}
		pod := renderGatewayPod(agent)
		if slices.ContainsFunc(pod.Volumes, func(v corev1.Volume) bool { return v.Name == triageWatchersBusTokenVolume }) {
			t.Errorf("%s: the gateway pod carries %s", name, triageWatchersBusTokenVolume)
		}
		auth, _ := findContainer(pod, agentAPIAuthContainerName)
		for _, env := range []string{triageSubmitEnvVar, a2aBusTokenFileEnv, "NATS_URL", a2aNATSCAFileEnv} {
			if _, n := triageEnv(auth.Env, env); n != 0 {
				t.Errorf("%s: agent-api-auth carries %s", name, env)
			}
		}
	}
	if !reflect.DeepEqual(renderGatewayPod(unset), renderGatewayPod(off)) {
		t.Error("watcherSubmit: false renders another gateway pod than the field unset")
	}
	if !reflect.DeepEqual(buildA2AGatewayDeployment(unset), buildA2AGatewayDeployment(off)) {
		t.Error("watcherSubmit: false renders another A2A gateway than the field unset")
	}
	if !reflect.DeepEqual(buildA2ACalloutDeployment(unset, "", 1), buildA2ACalloutDeployment(off, "", 1)) {
		t.Error("watcherSubmit: false renders another callout than the field unset")
	}
}

// With the switch on, the map holds two entries with an audience, both on the
// gateway pod's ServiceAccount, in APP. The agent-api-auth audience's is
// triage-watchers, publishing on the two watchers' submit subjects and
// reading their reply namespaces. The alert-webhook audience's is
// alert-webhook, publishing on its one submit subject and reading its one
// reply namespace. Neither holds anything else (no .status or .stop, no
// chat.notify, no KV, no inbox), and neither holds a subject of the other.
// The gateway pod's bus-audience entry, the agent, is still there and
// unchanged.
func TestTheTriageWatchersEntryHoldsTheSubmitGrantsAlone(t *testing.T) {
	agent := triageWatchersTestAgent()
	entries, all, _ := triageMapEntries(t, agent)
	gatewayPodSA := a2aServiceAccountName(agent.Namespace, gatewayServiceAccountName(agent))
	want := a2aAuthMapIdentity{
		ServiceAccount: gatewayPodSA,
		Audience:       agentv1alpha1.A2AAgentAPIAuthBusTokenAudience,
		User:           "triage-watchers",
		Account:        a2aAccountApp,
		Grants: a2aAuthMapGrants{
			Publish:   []string{"a2a.trigger.event-watcher.submit", "a2a.trigger.drift-detector.submit"},
			Subscribe: []string{"a2a.trigger.reply.event-watcher.>", "a2a.trigger.reply.drift-detector.>"},
		},
	}
	wantAlert := a2aAuthMapIdentity{
		ServiceAccount: gatewayPodSA,
		Audience:       "a2a-bus-alert-webhook",
		User:           "alert-webhook",
		Account:        a2aAccountApp,
		Grants: a2aAuthMapGrants{
			Publish:   []string{"a2a.trigger.alert-webhook.submit"},
			Subscribe: []string{"a2a.trigger.reply.alert-webhook.>"},
		},
	}
	if !reflect.DeepEqual(entries, []a2aAuthMapIdentity{want, wantAlert}) {
		t.Fatalf("the map's audience entries are\n%+v\nwant\n%+v", entries, []a2aAuthMapIdentity{want, wantAlert})
	}
	// Neither principal's grants reach a subject of the other's, as the bus
	// matches them (a wildcard of one covering a subject of the other
	// counts).
	subjectsOf := func(id a2aAuthMapIdentity) []string {
		return append(slices.Clone(id.Grants.Publish), id.Grants.Subscribe...)
	}
	for _, mine := range subjectsOf(want) {
		for _, theirs := range subjectsOf(wantAlert) {
			if subjectsOverlap(mine, theirs) {
				t.Errorf("triage-watchers' %s and alert-webhook's %s overlap", mine, theirs)
			}
		}
	}
	var agentEntry *a2aAuthMapIdentity
	for i := range all {
		if all[i].User == a2aAgentBusUser {
			agentEntry = &all[i]
		}
	}
	if agentEntry == nil || agentEntry.ServiceAccount != want.ServiceAccount || agentEntry.Audience != "" {
		t.Errorf("the agent's bus-audience entry on the same ServiceAccount is %+v", agentEntry)
	}
	off := a2aTestAgent()
	_, offAll, _ := triageMapEntries(t, off)
	for _, id := range offAll {
		if id.User == a2aAgentBusUser && !reflect.DeepEqual(id, *agentEntry) {
			t.Errorf("the switch changes the agent's entry:\n%+v\nwas\n%+v", *agentEntry, id)
		}
	}
	if len(all) != len(offAll)+2 {
		t.Errorf("the switch adds %d entries, want 2", len(all)-len(offAll))
	}
}

// The callout accepts the two audiences, one variable with one comma and no
// space, and the gateway admits the three event kinds and thread delivery
// from the two watchers' sources, each env once. Each audience is a reserved
// one: a CR volume that projects it is a bus credential route.
func TestTheTriageWatcherSubmitSwitchConfiguresTheCalloutAndTheGateway(t *testing.T) {
	agent := triageWatchersTestAgent()
	callout := buildA2ACalloutDeployment(agent, "", 1).Spec.Template.Spec.Containers[0]
	extra, n := triageEnv(callout.Env, a2aCalloutExtraAudiencesEnvVar)
	if n != 1 || extra != "a2a-bus-agent-api-auth,a2a-bus-alert-webhook" {
		t.Errorf("callout %s = %q (%d entries), want a2a-bus-agent-api-auth,a2a-bus-alert-webhook once", a2aCalloutExtraAudiencesEnvVar, extra, n)
	}
	for _, audience := range strings.Split(extra, ",") {
		projection := corev1.Volume{Name: "any-name", VolumeSource: busSourceTokenProjection(audience)}
		if !a2aHasBusCredentialRoute(projection) {
			t.Errorf("the callout accepts the audience %q, and a CR volume that projects it is not stripped", audience)
		}
	}
	if v, _ := triageEnv(callout.Env, "A2A_TOKEN_AUDIENCE"); v != agentv1alpha1.A2ABusTokenAudience {
		t.Errorf("callout A2A_TOKEN_AUDIENCE = %q, want the bus audience", v)
	}
	gw := containerByName(t, buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers, "gateway")
	for env, want := range map[string]string{
		"A2A_TRIGGER_EVENT_KINDS":    "event-watcher/k8s-event,event-watcher/ccc-stockout,drift-detector/gitops-drift",
		"A2A_TRIGGER_THREAD_SOURCES": "event-watcher,drift-detector",
	} {
		if v, n := triageEnv(gw.Env, env); n != 1 || v != want {
			t.Errorf("gateway %s = %q (%d entries), want %q once", env, v, n, want)
		}
	}
}

// alertWebhookRenders is every render the switch reaches, as text: the
// identity map, nats.conf (the account lines and the static users, web's deny
// among them), each principal's grants and denies, and the three workloads.
func alertWebhookRenders(t *testing.T, agent *agentv1alpha1.PlatformAgent) map[string]string {
	t.Helper()
	_, _, identityMap := triageMapEntries(t, agent)
	var grants []string
	for _, id := range a2aIdentities(agent) {
		for _, list := range [][]string{id.publish, id.subscribe, id.denyPublish, id.denySubscribe} {
			grants = append(grants, list...)
		}
	}
	asJSON := func(v any) string {
		t.Helper()
		raw, err := json.Marshal(v)
		if err != nil {
			t.Fatalf("encoding a render: %v", err)
		}
		return string(raw)
	}
	return map[string]string{
		"the identity map":           identityMap,
		"nats.conf":                  renderA2ANATSConf(agent, func(string) string { return "pw" }, a2aTestCalloutKeys(t), nil),
		"the principals' grant sets": strings.Join(grants, "\n"),
		"the callout":                asJSON(buildA2ACalloutDeployment(agent, "", 1)),
		"the A2A gateway":            asJSON(buildA2AGatewayDeployment(agent)),
		"the gateway pod":            asJSON(renderGatewayPod(agent)),
	}
}

// The alert-webhook principal, its audience and its source render only with
// the switch on. Off, or unset, no render the switch reaches names
// alert-webhook: no principal, no map entry, no audience on the callout, no
// grant, no account line, no deny on web, no env. The user, the audience and
// both subjects all hold that text, so one search covers them. On, the
// identity map, nats.conf and the grant sets name the two subjects, the map
// names the user and the audience, and the callout names the audience, so the
// search above reads the text each is spelled in.
func TestTheAlertWebhookSourceRendersOnlyWithTheSwitchOn(t *testing.T) {
	unset := a2aTestAgent()
	unset.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{}}
	off := a2aTestAgent()
	withTriageWatcherSubmit(off, false)
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{"unset": unset, "false": off} {
		for render, text := range alertWebhookRenders(t, agent) {
			if strings.Contains(text, "alert-webhook") {
				t.Errorf("%s: %s names alert-webhook with the switch off", name, render)
			}
		}
	}
	on := alertWebhookRenders(t, triageWatchersTestAgent())
	for _, render := range []string{"the identity map", "nats.conf", "the principals' grant sets"} {
		for _, subject := range []string{"a2a.trigger.alert-webhook.submit", "a2a.trigger.reply.alert-webhook.>"} {
			if !strings.Contains(on[render], subject) {
				t.Errorf("on: %s lacks %s", render, subject)
			}
		}
	}
	for render, texts := range map[string][]string{
		"the identity map": {`"user": "alert-webhook"`, `"audience": "a2a-bus-alert-webhook"`},
		"the callout":      {"a2a-bus-alert-webhook"},
	} {
		for _, text := range texts {
			if !strings.Contains(on[render], text) {
				t.Errorf("on: %s lacks %s", render, text)
			}
		}
	}
}

// The gateway's two trigger lists stay the two watchers'. The alert-webhook
// principal holds the alert-webhook source, and the gateway admits no event
// kind of it and takes no thread delivery from it: every admitted kind is a
// watcher source's, the thread sources are the two watcher sources, and no
// env of the gateway container names alert-webhook.
func TestTheGatewayListsDoNotNameTheAlertWebhookSource(t *testing.T) {
	agent := triageWatchersTestAgent()
	id := alertWebhookIdentity(agent, agent.Namespace)
	if !slices.Contains(id.publish, "a2a.trigger.alert-webhook.submit") {
		t.Fatalf("%s holds no alert-webhook submit grant; this test compares nothing", a2aAlertWebhookUser)
	}
	watcherSources := []string{"event-watcher", "drift-detector"}
	gw := containerByName(t, buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers, "gateway")
	kinds, n := triageEnv(gw.Env, "A2A_TRIGGER_EVENT_KINDS")
	if n != 1 {
		t.Fatalf("the gateway carries A2A_TRIGGER_EVENT_KINDS %d times, want once", n)
	}
	for _, kind := range strings.Split(kinds, ",") {
		if source, _, _ := strings.Cut(kind, "/"); !slices.Contains(watcherSources, source) {
			t.Errorf("the gateway admits the event kind %q, whose source is not a watcher's", kind)
		}
	}
	threads, n := triageEnv(gw.Env, "A2A_TRIGGER_THREAD_SOURCES")
	if n != 1 || !slices.Equal(strings.Split(threads, ","), watcherSources) {
		t.Errorf("gateway A2A_TRIGGER_THREAD_SOURCES = %q (%d entries), want the two watcher sources once", threads, n)
	}
	for _, env := range gw.Env {
		if strings.Contains(env.Name, "alert-webhook") || strings.Contains(env.Value, "alert-webhook") {
			t.Errorf("the gateway's %s names alert-webhook: %q", env.Name, env.Value)
		}
	}
}

// The process boundary, pinned: with the switch on, the gateway pod shares no
// process namespace, the token volume projects the agent-api-auth audience,
// and agent-api-auth is the one container that mounts it or anything at its
// path; the platform-agent container in particular mounts neither. The
// agent-api-auth container carries the switch and the token path.
func TestTheTriageWatchersTokenIsAgentAPIAuthsAlone(t *testing.T) {
	agent := triageWatchersTestAgent()
	pod := renderGatewayPod(agent)
	if pod.ShareProcessNamespace != nil && *pod.ShareProcessNamespace {
		t.Error("the gateway pod shares one process namespace across its containers")
	}
	var vol *corev1.Volume
	for i := range pod.Volumes {
		if pod.Volumes[i].Name == triageWatchersBusTokenVolume {
			vol = &pod.Volumes[i]
		}
	}
	if vol == nil || vol.Projected == nil || len(vol.Projected.Sources) != 1 || vol.Projected.Sources[0].ServiceAccountToken == nil ||
		vol.Projected.Sources[0].ServiceAccountToken.Audience != agentv1alpha1.A2AAgentAPIAuthBusTokenAudience {
		t.Fatalf("the token volume is %+v", vol)
	}
	var holders []string
	for _, list := range [][]corev1.Container{pod.InitContainers, pod.Containers} {
		for _, c := range list {
			for _, m := range c.VolumeMounts {
				if m.Name == triageWatchersBusTokenVolume || strings.HasPrefix(m.MountPath, triageWatchersBusTokenMountPath) {
					holders = append(holders, c.Name)
				}
			}
		}
	}
	if !slices.Equal(holders, []string{agentAPIAuthContainerName}) {
		t.Errorf("the token is mounted in %v, want agent-api-auth alone", holders)
	}
	auth, _ := findContainer(pod, agentAPIAuthContainerName)
	for env, want := range map[string]string{
		"TRIAGE_SUBMIT":      "true",
		"A2A_BUS_TOKEN_FILE": "/var/run/secrets/a2a-bus-agent-api-auth/token",
		"NATS_URL":           a2aNATSClientURL(agent),
		"NATS_CA_FILE":       a2aNATSCAFile(),
	} {
		if v, n := triageEnv(auth.Env, env); n != 1 || v != want {
			t.Errorf("agent-api-auth %s = %q (%d entries), want %q once", env, v, n, want)
		}
	}
	agentContainer, _ := findContainer(pod, a2aAgentContainerName)
	if _, n := triageEnv(agentContainer.Env, triageSubmitEnvVar); n != 0 {
		t.Errorf("the platform-agent container carries %s", triageSubmitEnvVar)
	}
}

// A CR can't put the token anywhere else, with the switch on: a sidecar or an
// init container mounting the operator's volume by name, extraVolumeMounts
// naming it, a CR volume under its name, and a CR volume projecting the
// reserved audience under another name (with a sidecar mounting that) are all
// stripped, and a CR entry setting TRIAGE_SUBMIT is dropped rather than set
// beside the operator's.
func TestACRCannotHandTheTriageWatchersTokenToAnotherContainer(t *testing.T) {
	agent := triageWatchersTestAgent()
	projected := corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{Sources: []corev1.VolumeProjection{{
		ServiceAccountToken: &corev1.ServiceAccountTokenProjection{Audience: agentv1alpha1.A2AAgentAPIAuthBusTokenAudience, Path: "token"},
	}}}}
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		SidecarVolumes: []corev1.Volume{
			{Name: "innocuous-cache", VolumeSource: projected},
			{Name: triageWatchersBusTokenVolume, VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}},
		},
		ExtraVolumes:      []corev1.Volume{{Name: "innocuous-extra", VolumeSource: projected}},
		ExtraVolumeMounts: []corev1.VolumeMount{{Name: triageWatchersBusTokenVolume, MountPath: "/x/extra"}},
		Sidecars: []corev1.Container{{Name: "nosy", Image: "busybox", VolumeMounts: []corev1.VolumeMount{
			{Name: triageWatchersBusTokenVolume, MountPath: "/x/by-name"},
			{Name: "innocuous-cache", MountPath: "/x/by-source"},
		}}},
		InitContainers: []corev1.Container{{Name: "nosy-init", Image: "busybox", VolumeMounts: []corev1.VolumeMount{
			{Name: triageWatchersBusTokenVolume, MountPath: "/x/init"},
			{Name: "innocuous-extra", MountPath: "/x/init-source"},
		}}},
		Env: []corev1.EnvVar{{Name: triageSubmitEnvVar, Value: "false"}},
	}
	pod := renderGatewayPod(agent)
	var audienceVolumes []string
	for _, v := range pod.Volumes {
		if v.Projected != nil {
			for _, src := range v.Projected.Sources {
				if src.ServiceAccountToken != nil && src.ServiceAccountToken.Audience == agentv1alpha1.A2AAgentAPIAuthBusTokenAudience {
					audienceVolumes = append(audienceVolumes, v.Name)
				}
			}
		}
		if v.Name == triageWatchersBusTokenVolume && v.EmptyDir != nil {
			t.Error("the CR's volume under the token's name survived the render")
		}
	}
	if !slices.Equal(audienceVolumes, []string{triageWatchersBusTokenVolume}) {
		t.Errorf("volumes projecting the agent-api-auth audience: %v, want the operator's alone", audienceVolumes)
	}
	for _, list := range [][]corev1.Container{pod.InitContainers, pod.Containers} {
		for _, c := range list {
			if c.Name == agentAPIAuthContainerName {
				continue
			}
			for _, m := range c.VolumeMounts {
				if m.Name == triageWatchersBusTokenVolume || m.Name == "innocuous-cache" || m.Name == "innocuous-extra" {
					t.Errorf("container %s mounts %s at %s", c.Name, m.Name, m.MountPath)
				}
			}
		}
	}
	auth, _ := findContainer(pod, agentAPIAuthContainerName)
	if v, n := triageEnv(auth.Env, triageSubmitEnvVar); n != 1 || v != "true" {
		t.Errorf("agent-api-auth %s = %q (%d entries), want the operator's true alone", triageSubmitEnvVar, v, n)
	}
}

// The operator's copy of the callout's duplicate rule is keyed on
// (ServiceAccount, audience): the gateway pod's bus-audience entry, its
// agent-api-auth-audience entry and its alert-webhook-audience entry pass
// together, and two entries on one (ServiceAccount, audience) fail, whichever
// audience. An extra audience's entry narrows on nothing and is unpadded, as
// the callout requires.
func TestTheRenderedMapIsKeyedOnServiceAccountAndAudience(t *testing.T) {
	agent := triageWatchersTestAgent()
	primary := mapEntry(agentIdentity(agent, agent.Namespace))
	extra := mapEntry(triageWatchersIdentity(agent, agent.Namespace))
	alert := mapEntry(alertWebhookIdentity(agent, agent.Namespace))
	if primary.ServiceAccount != extra.ServiceAccount || primary.ServiceAccount != alert.ServiceAccount {
		t.Fatalf("the three entries are on %q, %q and %q, want one ServiceAccount", primary.ServiceAccount, extra.ServiceAccount, alert.ServiceAccount)
	}
	if err := validateA2AAuthMapIdentities([]a2aAuthMapIdentity{primary, extra, alert}); err != nil {
		t.Errorf("a bus-audience, an agent-api-auth-audience and an alert-webhook-audience entry on one ServiceAccount: %v", err)
	}
	twin := extra
	twin.User = "triage-watchers-twin"
	if err := validateA2AAuthMapIdentities([]a2aAuthMapIdentity{primary, extra, twin}); err == nil ||
		!strings.Contains(err.Error(), "duplicate serviceAccount") {
		t.Errorf("two entries on one (ServiceAccount, audience): %v, want a duplicate refusal", err)
	}
	alertTwin := alert
	alertTwin.User = "alert-webhook-twin"
	if err := validateA2AAuthMapIdentities([]a2aAuthMapIdentity{primary, extra, alert, alertTwin}); err == nil ||
		!strings.Contains(err.Error(), "duplicate serviceAccount") {
		t.Errorf("two entries on one (ServiceAccount, alert-webhook audience): %v, want a duplicate refusal", err)
	}
	other := primary
	other.User = "agent-twin"
	if err := validateA2AAuthMapIdentities([]a2aAuthMapIdentity{primary, other}); err == nil ||
		!strings.Contains(err.Error(), "duplicate serviceAccount") {
		t.Errorf("two bus-audience entries on one ServiceAccount: %v, want a duplicate refusal", err)
	}
	padded := extra
	padded.Audience = " " + extra.Audience
	if err := validateA2AAuthMapIdentities([]a2aAuthMapIdentity{primary, padded}); err == nil {
		t.Error("a padded audience was accepted")
	}
	narrowed := mapEntry(sessionIdentity(agent, agent.Namespace))
	narrowed.Audience = triageWatchersBusTokenAudience
	if err := validateA2AAuthMapIdentities([]a2aAuthMapIdentity{primary, narrowed}); err == nil {
		t.Error("an extra audience's entry that narrows was accepted")
	}
}

// The map with the switch on, as the callout reads it
// (a2a/authcallout: triage_watchers_contract_test.go).
func TestRenderedTriageWatchersFixture(t *testing.T) {
	agent := authMapTestAgent()
	withTriageWatcherSubmit(agent, true)
	_, _, rendered := triageMapEntries(t, agent)
	checkFixture(t, triageWatchersFixturePath, rendered)
}

// The triage AgentProfile the switch renders (charts/kube-agents/templates/profiles.yaml)
// is no built-in schedule's profile. The unattended write opt-in names a
// built-in schedule (docs/designs/unattended-write-permit.md, row 3), so no
// opt-in can reach a triage run, and the gateway refuses a schedule's run on
// the profile anyway (a2a/gateway, triageProfileTriggers).
func TestNoBuiltinScheduleRunsOnTheTriageProfile(t *testing.T) {
	const triageProfile = "triage"
	for _, on := range []bool{false, true} {
		agent := a2aTestAgent()
		withTriageWatcherSubmit(agent, on)
		for _, row := range builtinSchedules(agent) {
			if row.Spec.ProfileRef.Name == triageProfile {
				t.Errorf("watcherSubmit %v: built-in schedule %s runs on the %s profile", on, row.Name, triageProfile)
			}
		}
	}
}
